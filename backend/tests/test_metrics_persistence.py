"""Tests for issue #48: stored Phase 1B.2 metrics must come back from history exactly
as they were produced, and records without trustworthy metrics must say so.
"""

import copy
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models.models import AnalysisResult
from app.schemas.analysis import AnalyzeRequest
from app.schemas.metrics import METRICS_SCHEMA_VERSION
from app.services.analysis_service import AnalysisService
from app.services.metrics_persistence import classify_stored_metrics

# Module, class body, method and function scopes, with enough varied procedural
# scopes to produce correlation pairs.
SAMPLE_CODE = """class Stack:
    def __init__(self):
        self.items = []

    def push(self, item):
        if item is not None:
            self.items.append(item)

def scan(rows, limit):
    total = 0
    for row in rows:
        for cell in row:
            if cell > limit and cell % 2:
                total += cell
    return total

def pick(a, b, c):
    if a > b:
        return a if a > c else c
    return b
"""


@pytest.fixture
def saved(client: TestClient) -> dict:
    """The live analysis response for a record that is now in history."""
    response = client.post("/api/analyze", json={"title": "Metrics", "code": SAMPLE_CODE})
    assert response.status_code == 200
    body = response.json()
    assert body["persistence_status"] == "saved"
    return body


def _record(db: Session, submission_id: str) -> AnalysisResult:
    return db.query(AnalysisResult).filter_by(submission_id=submission_id).one()


def _detail(client: TestClient, submission_id: str) -> dict:
    response = client.get(f"/api/history/{submission_id}")
    assert response.status_code == 200
    return response.json()


def test_history_returns_the_metrics_the_analysis_produced(client: TestClient, saved: dict):
    detail = _detail(client, saved["submission_id"])

    assert detail["metrics_status"] == "AVAILABLE"
    assert detail["metrics_schema_version"] == METRICS_SCHEMA_VERSION
    assert detail["metrics_status_reason"] is None

    # Guard against a vacuous comparison: the sample must exercise nested content.
    assert {s["scope_type"] for s in saved["scope_metrics"]} == {
        "module", "class_body", "method", "function",
    }
    dimensions = saved["project_metrics"]["correlation"]["dimensions"]
    assert any(d["pairs"] for d in dimensions.values())

    for stored in (detail["comparison_snapshot"], detail["analysis_snapshot"]["analysis"]):
        assert stored["scope_metrics"] == saved["scope_metrics"]
        assert stored["project_metrics"] == saved["project_metrics"]


def test_history_retrieval_never_runs_the_analyzer(client: TestClient, saved: dict):
    failure = AssertionError("history retrieval must not analyze code")
    with (
        patch("app.analyzers.complexity_analyzer.ComplexityAnalyzer.analyze", side_effect=failure),
        patch("app.analyzers.metrics_pipeline.UnifiedMetricsPipeline.run", side_effect=failure),
    ):
        detail = _detail(client, saved["submission_id"])

    assert detail["comparison_snapshot"]["scope_metrics"] == saved["scope_metrics"]


def test_history_returns_stored_values_rather_than_fresh_ones(
    client: TestClient, db_session: Session, saved: dict
):
    """A valid stored value wins even where the current analyzer would disagree."""
    record = _record(db_session, saved["submission_id"])
    snapshot = copy.deepcopy(record.comparison_snapshot)
    snapshot["scope_metrics"][0]["structural"]["statement_count"] = 4242
    record.comparison_snapshot = snapshot
    db_session.commit()

    detail = _detail(client, saved["submission_id"])
    assert detail["metrics_status"] == "AVAILABLE"
    stored_scope = detail["comparison_snapshot"]["scope_metrics"][0]
    assert stored_scope["structural"]["statement_count"] == 4242


@pytest.mark.parametrize("keep_snapshot", [True, False], ids=["with-snapshot", "without-snapshot"])
def test_record_without_a_schema_version_is_reported_as_legacy(
    client: TestClient, db_session: Session, saved: dict, keep_snapshot: bool
):
    record = _record(db_session, saved["submission_id"])
    record.provenance = None
    if not keep_snapshot:
        record.comparison_snapshot = None
        record.analysis_snapshot = None
    db_session.commit()

    detail = _detail(client, saved["submission_id"])
    assert detail["metrics_status"] == "UNAVAILABLE_LEGACY"
    assert detail["metrics_schema_version"] is None
    assert detail["metrics_status_reason"]
    # The record stays readable, and nothing is invented in place of the metrics.
    assert detail["time_complexity"] == saved["time_complexity"]
    if not keep_snapshot:
        assert detail["comparison_snapshot"] is None


def test_unknown_schema_version_is_not_reinterpreted(
    client: TestClient, db_session: Session, saved: dict
):
    record = _record(db_session, saved["submission_id"])
    record.provenance = {**record.provenance, "metrics_schema_version": "2.0.0"}
    db_session.commit()

    detail = _detail(client, saved["submission_id"])
    assert detail["metrics_status"] == "UNSUPPORTED_VERSION"
    assert detail["metrics_schema_version"] == "2.0.0"
    assert detail["metrics_status_reason"]


@pytest.mark.parametrize(
    "damage",
    [
        lambda s: s.pop("scope_metrics"),
        lambda s: s.update(project_metrics=None),
        lambda s: s["scope_metrics"][0].pop("halstead"),
        lambda s: s["scope_metrics"][0].update(future_field=1),
        lambda s: s["scope_metrics"][0]["structural"].pop("diagnostics"),
        lambda s: s["scope_metrics"][0]["structural"].update(statement_count="3"),
    ],
    ids=["scopes-missing", "project-missing", "section-missing", "unknown-key", "defaulted-key", "coerced-type"],
)
def test_payload_the_schema_would_change_is_malformed(
    client: TestClient, db_session: Session, saved: dict, damage
):
    record = _record(db_session, saved["submission_id"])
    snapshot = copy.deepcopy(record.comparison_snapshot)
    damage(snapshot)
    record.comparison_snapshot = snapshot
    db_session.commit()

    detail = _detail(client, saved["submission_id"])
    assert detail["metrics_status"] == "MALFORMED"
    assert detail["metrics_status_reason"]


@pytest.mark.parametrize(
    "provenance", ["1.0.0", [], {}, {"metrics_schema_version": None}, {"metrics_schema_version": 1}]
)
def test_unreadable_schema_version_is_malformed(provenance):
    state = classify_stored_metrics({}, provenance)
    assert state.status == "MALFORMED"
    assert state.schema_version is None


def test_metrics_are_saved_in_the_same_commit_as_the_result(db_session: Session):
    with patch.object(db_session, "commit", wraps=db_session.commit) as commit:
        response = AnalysisService().analyze_code(AnalyzeRequest(code=SAMPLE_CODE), db=db_session)

    assert commit.call_count == 1
    record = _record(db_session, response.submission_id)
    state = classify_stored_metrics(record.comparison_snapshot, record.provenance)
    assert state.status == "AVAILABLE"

"""Versioned persistence of Phase 1B.2 metrics on analysis history (issue #48).

Covers the round trip through POST /api/analyze and GET /api/history/{id},
legacy/unsupported/invalid records, atomic writes, the guarantee that history
retrieval never recomputes or reshapes stored metrics, and the Alembic
migration on SQLite (and PostgreSQL when PYCODE_TEST_POSTGRES_URL is set).
"""

import copy
import os
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.models import AnalysisResult, CodeSubmission
from app.services import analysis_service as analysis_service_module
from app.services.metrics_persistence import (
    METRICS_CONTRACT_VERSION,
    SUPPORTED_METRICS_CONTRACT_VERSIONS,
    load_persisted_metrics,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
PREVIOUS_REVISION = "d8912ef54321"
METRICS_REVISION = "a4f2c6e81b93"
METRIC_COLUMNS = {"scope_metrics", "project_metrics", "metrics_contract_version"}

SAMPLE_CODE = """
def find_pairs(arr):
    n = len(arr)
    for i in range(n):
        for j in range(i + 1, n):
            if arr[i] + arr[j] == 0:
                return True
    return False

class Searcher:
    def search(self, items, target):
        lo, hi = 0, len(items) - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if items[mid] < target:
                lo = mid + 1
            else:
                hi = mid - 1
        return lo
"""


def _analyze(client: TestClient, title: str = "Metrics Round Trip", code: str = SAMPLE_CODE) -> dict:
    response = client.post("/api/analyze", json={"title": title, "code": code})
    assert response.status_code == 200
    data = response.json()
    assert data["persistence_status"] == "saved"
    return data


def _insert_record(db: Session, **result_fields) -> str:
    submission = CodeSubmission(title="Inserted", code="def f():\n    return 1\n")
    db.add(submission)
    db.flush()
    fields = dict(
        submission_id=submission.id,
        time_complexity="O(1)",
        space_complexity="O(1)",
        confidence="HIGH",
        complexity_reasoning="Constant time",
        statistics={},
        structure={},
        graph_data={},
        detected_patterns=[],
        optimization_suggestions=[],
    )
    fields.update(result_fields)
    db.add(AnalysisResult(**fields))
    db.commit()
    return submission.id


def _stored_payload(client: TestClient, db: Session) -> tuple:
    data = _analyze(client)
    record = db.query(AnalysisResult).filter(AnalysisResult.submission_id == data["submission_id"]).one()
    return data, record


# ------------------------------------------------------------------------------
# Round trip through the API
# ------------------------------------------------------------------------------


def test_history_detail_returns_metrics_identical_to_original_analysis(client: TestClient):
    live = _analyze(client)
    assert live["scope_metrics"], "fixture must produce scope metrics"
    assert live["project_metrics"] is not None

    detail = client.get(f"/api/history/{live['submission_id']}")
    assert detail.status_code == 200
    data = detail.json()

    assert data["metrics_status"] == "AVAILABLE"
    assert data["metrics_contract_version"] == METRICS_CONTRACT_VERSION
    assert data["metrics_status_reason"] is None
    assert data["scope_metrics"] == live["scope_metrics"]
    assert data["project_metrics"] == live["project_metrics"]


def test_round_trip_preserves_scope_identity_nested_values_and_correlations(client: TestClient):
    live = _analyze(client)
    data = client.get(f"/api/history/{live['submission_id']}").json()

    assert [s["scope_id"] for s in data["scope_metrics"]] == [s["scope_id"] for s in live["scope_metrics"]]
    for stored, original in zip(data["scope_metrics"], live["scope_metrics"]):
        for section in ("cyclomatic", "structural", "halstead"):
            assert stored[section] == original[section]
        assert stored["structural"]["diagnostics"] == original["structural"]["diagnostics"]
        assert stored["halstead"]["unclassified_syntax_nodes"] == original["halstead"]["unclassified_syntax_nodes"]

    correlation = data["project_metrics"]["correlation"]
    assert correlation == live["project_metrics"]["correlation"]
    assert any(dim["pairs"] for dim in correlation["dimensions"].values())


def test_metrics_are_written_atomically_with_the_analysis_result(client: TestClient, db_session: Session):
    data, record = _stored_payload(client, db_session)

    assert record.metrics_contract_version == METRICS_CONTRACT_VERSION
    assert record.scope_metrics == data["scope_metrics"]
    assert record.project_metrics == data["project_metrics"]
    # The comparison snapshot used by /history/compare carries the same payload.
    assert record.comparison_snapshot["scope_metrics"] == record.scope_metrics
    assert record.comparison_snapshot["project_metrics"] == record.project_metrics


def test_failed_metric_serialization_persists_nothing(client: TestClient, db_session: Session, monkeypatch):
    def boom(_response):
        raise RuntimeError("serialization failure")

    monkeypatch.setattr(analysis_service_module, "serialize_metrics", boom)
    response = client.post("/api/analyze", json={"title": "Atomic Failure", "code": SAMPLE_CODE})
    assert response.status_code == 200
    assert response.json()["persistence_status"] == "failed"

    assert db_session.query(CodeSubmission).filter(CodeSubmission.title == "Atomic Failure").count() == 0
    assert db_session.query(AnalysisResult).count() == 0


def test_history_retrieval_does_not_recompute_metrics(client: TestClient, monkeypatch):
    live = _analyze(client)

    def fail(*_args, **_kwargs):
        raise AssertionError("history retrieval must not re-run analysis")

    from app.analyzers.complexity_analyzer import ComplexityAnalyzer
    from app.analyzers.metrics_pipeline import UnifiedMetricsPipeline

    monkeypatch.setattr(ComplexityAnalyzer, "analyze", fail)
    monkeypatch.setattr(UnifiedMetricsPipeline, "run", fail)

    data = client.get(f"/api/history/{live['submission_id']}").json()
    assert data["metrics_status"] == "AVAILABLE"
    assert data["scope_metrics"] == live["scope_metrics"]


def test_history_retrieval_returns_stored_values_not_current_engine_values(
    client: TestClient, db_session: Session
):
    """A stored (still contract-valid) value is returned as stored, even if the
    current analyzer would compute something else for the same source."""
    data, record = _stored_payload(client, db_session)
    tampered = copy.deepcopy(record.scope_metrics)
    tampered[0]["structural"]["statement_count"] += 1000
    record.scope_metrics = tampered
    db_session.commit()

    detail = client.get(f"/api/history/{data['submission_id']}").json()
    assert detail["metrics_status"] == "AVAILABLE"
    assert detail["scope_metrics"][0]["structural"]["statement_count"] == (
        data["scope_metrics"][0]["structural"]["statement_count"] + 1000
    )


# ------------------------------------------------------------------------------
# Legacy, unsupported and invalid records
# ------------------------------------------------------------------------------


def test_legacy_record_reports_metrics_unavailable_without_placeholders(client: TestClient, db_session: Session):
    # Legacy row created before versioned persistence: no contract version, even
    # though its comparison snapshot embeds metrics.
    submission_id = _insert_record(
        db_session,
        comparison_snapshot={"schema_version": "1.0.0", "scope_metrics": [{"scope_id": "module"}]},
    )

    data = client.get(f"/api/history/{submission_id}").json()
    assert data["metrics_status"] == "LEGACY_UNAVAILABLE"
    assert data["metrics_contract_version"] is None
    assert data["scope_metrics"] is None
    assert data["project_metrics"] is None
    assert "before Phase 1B.2 metrics were persisted" in data["metrics_status_reason"]
    # Existing legacy fields stay readable and unchanged.
    assert data["time_complexity"] == "O(1)"
    assert data["comparison_snapshot"]["scope_metrics"] == [{"scope_id": "module"}]


def test_unsupported_contract_version_is_not_reinterpreted(client: TestClient, db_session: Session):
    data, record = _stored_payload(client, db_session)
    record.metrics_contract_version = "99.0.0"
    db_session.commit()

    detail = client.get(f"/api/history/{data['submission_id']}").json()
    assert detail["metrics_status"] == "UNSUPPORTED_CONTRACT_VERSION"
    assert detail["metrics_contract_version"] == "99.0.0"
    assert detail["scope_metrics"] is None
    assert detail["project_metrics"] is None
    assert "99.0.0" in detail["metrics_status_reason"]


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda r: setattr(r, "scope_metrics", None), id="missing-scope-metrics"),
        pytest.param(lambda r: setattr(r, "scope_metrics", [{"scope_id": "broken"}]), id="schema-violation"),
        pytest.param(lambda r: setattr(r, "project_metrics", {"total_scopes": "many"}), id="bad-project-metrics"),
    ],
)
def test_invalid_payload_is_reported_not_returned(client: TestClient, db_session: Session, mutate):
    data, record = _stored_payload(client, db_session)
    mutate(record)
    db_session.commit()

    detail = client.get(f"/api/history/{data['submission_id']}").json()
    assert detail["metrics_status"] == "INVALID_PAYLOAD"
    assert detail["scope_metrics"] is None
    assert detail["project_metrics"] is None
    assert detail["metrics_status_reason"]


def test_payload_that_would_be_reshaped_is_reported_invalid(client: TestClient, db_session: Session):
    """Unknown keys would be silently dropped by validation, so the record is
    reported invalid instead of returned altered."""
    data, record = _stored_payload(client, db_session)
    altered = copy.deepcopy(record.scope_metrics)
    altered[0]["unexpected_field"] = 1
    record.scope_metrics = altered
    db_session.commit()

    detail = client.get(f"/api/history/{data['submission_id']}").json()
    assert detail["metrics_status"] == "INVALID_PAYLOAD"
    assert "round-trip" in detail["metrics_status_reason"]


def test_load_persisted_metrics_status_matrix():
    assert METRICS_CONTRACT_VERSION in SUPPORTED_METRICS_CONTRACT_VERSIONS
    assert load_persisted_metrics(None, None, None).status == "LEGACY_UNAVAILABLE"
    assert load_persisted_metrics("0.0.1", [], None).status == "UNSUPPORTED_CONTRACT_VERSION"
    assert load_persisted_metrics(METRICS_CONTRACT_VERSION, "nope", None).status == "INVALID_PAYLOAD"
    empty = load_persisted_metrics(METRICS_CONTRACT_VERSION, [], None)
    assert empty.status == "AVAILABLE"
    assert empty.scope_metrics == []
    assert empty.project_metrics is None


def test_history_list_and_compare_remain_compatible(client: TestClient, db_session: Session):
    legacy_id = _insert_record(db_session)
    live = _analyze(client)

    listed = {item["submission_id"] for item in client.get("/api/history").json()}
    assert {legacy_id, live["submission_id"]} <= listed

    compare = client.post(
        "/api/history/compare",
        json={"base_submission_id": legacy_id, "target_submission_id": live["submission_id"]},
    )
    assert compare.status_code == 200
    assert compare.json()["base_is_legacy"] is True


# ------------------------------------------------------------------------------
# Alembic migration
# ------------------------------------------------------------------------------


def _alembic_config() -> Config:
    # No ini file: keeps alembic's fileConfig() from reconfiguring test logging.
    config = Config()
    config.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return config


def _metric_columns(engine: sa.engine.Engine) -> dict:
    columns = sa.inspect(engine).get_columns("analysis_results")
    return {c["name"]: c for c in columns if c["name"] in METRIC_COLUMNS}


def _current_revision(engine: sa.engine.Engine) -> str:
    with engine.connect() as conn:
        return conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()


def _insert_legacy_rows(engine: sa.engine.Engine) -> str:
    submission_id = str(uuid.uuid4())
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO code_submissions (id, title, code, created_at) "
                "VALUES (:id, 'Legacy', 'x = 1', CURRENT_TIMESTAMP)"
            ),
            {"id": submission_id},
        )
        conn.execute(
            sa.text(
                "INSERT INTO analysis_results (id, submission_id, time_complexity, space_complexity, "
                "confidence, complexity_reasoning, statistics, structure, graph_data, detected_patterns, "
                "optimization_suggestions, comparison_snapshot, created_at) VALUES (:id, :sid, 'O(1)', 'O(1)', "
                "'HIGH', 'legacy', '{}', '{}', '{}', '[]', '[]', '{\"schema_version\": \"1.0.0\"}', CURRENT_TIMESTAMP)"
            ),
            {"id": str(uuid.uuid4()), "sid": submission_id},
        )
    return submission_id


def _exercise_migration(url: str, monkeypatch) -> None:
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    config = _alembic_config()
    engine = sa.create_engine(url)
    try:
        # Existing database at the previous head, holding legacy data.
        command.upgrade(config, PREVIOUS_REVISION)
        assert _metric_columns(engine) == {}
        submission_id = _insert_legacy_rows(engine)

        command.upgrade(config, "head")
        assert _current_revision(engine) == METRICS_REVISION
        columns = _metric_columns(engine)
        assert set(columns) == METRIC_COLUMNS
        assert all(c["nullable"] for c in columns.values())

        with engine.connect() as conn:
            row = conn.execute(
                sa.text(
                    "SELECT scope_metrics, project_metrics, metrics_contract_version, comparison_snapshot "
                    "FROM analysis_results WHERE submission_id = :sid"
                ),
                {"sid": submission_id},
            ).one()
        # No backfill: the legacy row keeps NULL metrics and its snapshot untouched.
        assert row[0] is None and row[1] is None and row[2] is None
        assert row[3] is not None
        assert load_persisted_metrics(row[2], row[0], row[1]).status == "LEGACY_UNAVAILABLE"

        # Rollback removes only the new columns and keeps existing data.
        command.downgrade(config, PREVIOUS_REVISION)
        assert _current_revision(engine) == PREVIOUS_REVISION
        assert _metric_columns(engine) == {}
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT COUNT(*) FROM analysis_results")).scalar_one() == 1

        # Re-applying after rollback works.
        command.upgrade(config, "head")
        assert set(_metric_columns(engine)) == METRIC_COLUMNS
    finally:
        engine.dispose()


def test_migration_on_fresh_sqlite_database(tmp_path, monkeypatch):
    url = f"sqlite+pysqlite:///{tmp_path / 'fresh.db'}"
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    engine = sa.create_engine(url)
    try:
        command.upgrade(_alembic_config(), "head")
        assert _current_revision(engine) == METRICS_REVISION
        assert set(_metric_columns(engine)) == METRIC_COLUMNS
    finally:
        engine.dispose()


def test_migration_upgrade_and_rollback_on_existing_sqlite_database(tmp_path, monkeypatch):
    _exercise_migration(f"sqlite+pysqlite:///{tmp_path / 'existing.db'}", monkeypatch)


@pytest.mark.skipif(
    not os.environ.get("PYCODE_TEST_POSTGRES_URL"),
    reason="Set PYCODE_TEST_POSTGRES_URL to an empty, disposable PostgreSQL database to run",
)
def test_migration_upgrade_and_rollback_on_postgresql(monkeypatch):
    url = os.environ["PYCODE_TEST_POSTGRES_URL"]
    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            assert not sa.inspect(conn).has_table("analysis_results"), "database must be empty"
        _exercise_migration(url, monkeypatch)
        columns = sa.inspect(engine).get_columns("analysis_results")
        types = {c["name"]: str(c["type"]) for c in columns if c["name"] in METRIC_COLUMNS}
        assert types == {
            "scope_metrics": "JSON",
            "project_metrics": "JSON",
            "metrics_contract_version": "VARCHAR(32)",
        }
    finally:
        command.downgrade(_alembic_config(), "base")
        engine.dispose()

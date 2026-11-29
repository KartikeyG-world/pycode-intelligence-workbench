import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.core.config import settings


@pytest.fixture(autouse=True)
def local_test_identity(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "AUTH_LOCAL_DEV_ENABLED", True)


def test_health_endpoint(client: TestClient):
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] in ("healthy", "degraded")
    assert "database" in data


def test_analyze_valid_code(client: TestClient):
    payload = {"title": "Pair Finder", "code": """def find_pairs(arr):
    n = len(arr)
    for i in range(n):
        for j in range(i + 1, n):
            print(arr[i], arr[j])
    return True
"""}
    response = client.post("/api/analyze", json=payload)
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True
    assert data["persistence_status"] == "saved"
    assert data["persistence_warning"] is None
    assert isinstance(data["submission_id"], str) and len(data["submission_id"]) > 0
    assert data["time_complexity"] == "O(n²)"
    assert data["confidence"] == "HIGH"
    assert "Two nested loops" in data["complexity_reasoning"]
    assert len(data["structure"]["nodes"]) > 0
    assert len(data["graph"]["growth_points"]) > 0


def test_analyze_syntax_error(client: TestClient):
    response = client.post("/api/analyze", json={
        "title": "Syntax Bug", "code": "def foo(\n   print('missing parenthesis'"
    })
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False
    assert data["error"] is not None
    assert data["error"]["line"] >= 1


def test_analyze_empty_code(client: TestClient):
    response = client.post("/api/analyze", json={"title": "Empty Code", "code": "   "})
    assert response.status_code == 400


def test_history_endpoint(client: TestClient):
    response = client.get("/api/history")
    assert response.status_code == 200
    assert isinstance(response.json(), list)


def test_auth_required_when_local_mode_disabled(client: TestClient, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_LOCAL_DEV_ENABLED", False)
    assert client.get("/api/history").status_code == 401


def test_local_identity_cannot_be_enabled_in_production(client: TestClient, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "AUTH_LOCAL_DEV_ENABLED", True)
    assert client.get("/api/history").status_code == 401


def test_history_does_not_expose_ownerless_legacy_records(client: TestClient, db_session):
    from app.models.models import CodeSubmission, AnalysisResult
    from app.services.analysis_service import AnalysisService
    from app.schemas.analysis import AnalyzeRequest

    analyzed = AnalysisService().analyze_code(AnalyzeRequest(code="def old():\n    return 1"), db=None)
    submission = CodeSubmission(title="Legacy", code="def old(): return 1", user_id=None)
    db_session.add(submission)
    db_session.flush()
    db_session.add(AnalysisResult(
        submission_id=submission.id, time_complexity=analyzed.time_complexity,
        space_complexity=analyzed.space_complexity, confidence=analyzed.confidence,
        complexity_reasoning=analyzed.complexity_reasoning,
        statistics=analyzed.statistics.model_dump(), structure=analyzed.structure.model_dump(),
        graph_data=analyzed.graph.model_dump(), detected_patterns=analyzed.detected_patterns,
        optimization_suggestions=analyzed.optimization_suggestions,
    ))
    db_session.commit()
    assert client.get("/api/history").json() == []


def test_submission_rejects_another_users_project(client: TestClient, db_session):
    from app.models.models import User, Project

    other = User(oidc_issuer="https://issuer.example", oidc_subject="other-user")
    db_session.add(other)
    db_session.flush()
    project = Project(user_id=other.id, name="Private project")
    db_session.add(project)
    db_session.commit()

    response = client.post("/api/analyze", json={
        "title": "Cross-user attempt",
        "code": "def sample():\\n    return 1",
        "project_id": project.id,
    })
    assert response.status_code == 404

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.models.models import User
from app.schemas.analysis import AnalyzeRequest
from app.services.analysis_service import AnalysisService


def _analyze(db_session, user, title):
    result = AnalysisService().analyze_code(
        AnalyzeRequest(code=f"def {title.lower().replace('-', '_')}():\n    return 1\n", title=title),
        db=db_session,
        user=user,
    )
    return result.submission_id


def _comparison_payload(base_id, target_id):
    return {"base_submission_id": base_id, "target_submission_id": target_id}


def test_comparison_endpoints_allow_authenticated_owner(
    client: TestClient, db_session, test_user
):
    base_id = _analyze(db_session, test_user, "OwnedBase")
    target_id = _analyze(db_session, test_user, "OwnedTarget")
    payload = _comparison_payload(base_id, target_id)

    post_response = client.post("/api/history/compare", json=payload)
    get_response = client.get(
        "/api/history/compare",
        params={"base_id": base_id, "target_id": target_id},
    )

    assert post_response.status_code == 200
    assert get_response.status_code == 200


@pytest.mark.parametrize("method", ["post", "get"])
def test_comparison_endpoints_reject_unauthenticated_requests(
    client: TestClient, monkeypatch, method
):
    monkeypatch.setattr(settings, "AUTH_LOCAL_DEV_ENABLED", False)
    if method == "post":
        response = client.post(
            "/api/history/compare",
            json=_comparison_payload("base-id", "target-id"),
        )
    else:
        response = client.get(
            "/api/history/compare",
            params={"base_id": "base-id", "target_id": "target-id"},
        )

    assert response.status_code == 401


@pytest.mark.parametrize("method", ["post", "get"])
@pytest.mark.parametrize("foreign_side", ["base", "target"])
def test_comparison_endpoints_reject_cross_user_records(
    client: TestClient, db_session, test_user, method, foreign_side
):
    foreign_user = User(
        oidc_issuer="https://issuer.example.test/",
        oidc_subject=f"foreign-{foreign_side}",
        email=f"{foreign_side}@example.test",
    )
    db_session.add(foreign_user)
    db_session.commit()
    db_session.refresh(foreign_user)

    own_id = _analyze(db_session, test_user, "OwnRecord")
    foreign_id = _analyze(db_session, foreign_user, "ForeignRecord")
    base_id = foreign_id if foreign_side == "base" else own_id
    target_id = foreign_id if foreign_side == "target" else own_id

    if method == "post":
        response = client.post(
            "/api/history/compare",
            json=_comparison_payload(base_id, target_id),
        )
    else:
        response = client.get(
            "/api/history/compare",
            params={"base_id": base_id, "target_id": target_id},
        )

    # A 404 deliberately avoids disclosing whether another user's record exists.
    assert response.status_code == 404


def test_history_list_detail_and_delete_are_scoped_to_authenticated_owner(
    client: TestClient, db_session, test_user
):
    from app.models.models import AnalysisResult, CodeSubmission

    own_id = _analyze(db_session, test_user, "VisibleRecord")
    foreign_user = User(
        oidc_issuer="https://issuer.example.test/",
        oidc_subject="history-foreign-user",
        email="history-foreign@example.test",
    )
    db_session.add(foreign_user)
    db_session.commit()
    db_session.refresh(foreign_user)
    foreign_id = _analyze(db_session, foreign_user, "HiddenRecord")

    history_response = client.get("/api/history")
    assert history_response.status_code == 200
    visible_ids = {item["submission_id"] for item in history_response.json()}
    assert own_id in visible_ids
    assert foreign_id not in visible_ids

    assert client.get(f"/api/history/{own_id}").status_code == 200
    assert client.get(f"/api/history/{foreign_id}").status_code == 404
    assert client.delete(f"/api/history/{foreign_id}").status_code == 404

    # A rejected cross-user delete must leave the foreign record intact.
    assert db_session.query(CodeSubmission).filter(
        CodeSubmission.id == foreign_id,
        CodeSubmission.user_id == foreign_user.id,
    ).first() is not None


def test_history_routes_require_authentication(client: TestClient, monkeypatch):
    monkeypatch.setattr(settings, "AUTH_LOCAL_DEV_ENABLED", False)

    assert client.get("/api/history").status_code == 401
    assert client.get("/api/history/unknown-submission").status_code == 401
    assert client.delete("/api/history/unknown-submission").status_code == 401


def test_analysis_rejects_another_users_project(
    db_session, test_user
):
    from fastapi import HTTPException

    from app.models.models import Project

    foreign_user = User(
        oidc_issuer="https://issuer.example.test/",
        oidc_subject="project-owner",
        email="project-owner@example.test",
    )
    db_session.add(foreign_user)
    db_session.commit()
    db_session.refresh(foreign_user)

    foreign_project = Project(
        user_id=foreign_user.id,
        name="Private project",
        description="Owned by another account",
    )
    db_session.add(foreign_project)
    db_session.commit()
    db_session.refresh(foreign_project)

    with pytest.raises(HTTPException) as error:
        AnalysisService().analyze_code(
            AnalyzeRequest(
                code="def safe_function():\n    return 1\n",
                title="Spoofed project association",
                project_id=foreign_project.id,
            ),
            db=db_session,
            user=test_user,
        )

    assert error.value.status_code == 404

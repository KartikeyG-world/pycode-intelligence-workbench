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

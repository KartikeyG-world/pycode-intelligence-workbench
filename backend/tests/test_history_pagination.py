import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.models.models import AnalysisResult, CodeSubmission
from tests.auth_test_utils import bearer, make_token, oidc_config  # noqa: F401


def _encode_raw_cursor(payload_obj) -> str:
    raw = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _insert_record(
    db_session,
    *,
    user_id: str,
    title: str,
    created_at: datetime,
    result_id: str | None = None,
    code: str = "x = 1\n",
) -> tuple[str, str]:
    submission = CodeSubmission(
        title=title,
        code=code,
        user_id=user_id,
    )
    db_session.add(submission)
    db_session.flush()

    kwargs = {
        "submission_id": submission.id,
        "time_complexity": "O(1)",
        "space_complexity": "O(1)",
        "confidence": "HIGH",
        "complexity_reasoning": "Constant time.",
        "statistics": {},
        "structure": {},
        "graph_data": {},
        "detected_patterns": [],
        "optimization_suggestions": [],
        "created_at": created_at,
    }
    if result_id is not None:
        kwargs["id"] = result_id

    result = AnalysisResult(**kwargs)
    db_session.add(result)
    db_session.commit()
    return submission.id, result.id


def test_history_pagination_empty_history(client: TestClient):
    response = client.get("/api/history", params={"limit": 10})

    assert response.status_code == 200
    assert response.json() == {"items": [], "next_cursor": None}


def test_history_pagination_multiple_pages_distinct_timestamps(
    client: TestClient,
    db_session,
    dev_user_id: str,
):
    base_time = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    for index in range(5):
        _insert_record(
            db_session,
            user_id=dev_user_id,
            title=f"Item {index}",
            created_at=base_time + timedelta(minutes=index),
        )

    page1 = client.get("/api/history", params={"limit": 2})
    assert page1.status_code == 200
    p1_data = page1.json()
    assert [item["title"] for item in p1_data["items"]] == ["Item 4", "Item 3"]
    assert p1_data["next_cursor"] is not None

    page2 = client.get(
        "/api/history",
        params={"limit": 2, "cursor": p1_data["next_cursor"]},
    )
    assert page2.status_code == 200
    p2_data = page2.json()
    assert [item["title"] for item in p2_data["items"]] == ["Item 2", "Item 1"]
    assert p2_data["next_cursor"] is not None

    page3 = client.get(
        "/api/history",
        params={"limit": 2, "cursor": p2_data["next_cursor"]},
    )
    assert page3.status_code == 200
    p3_data = page3.json()
    assert [item["title"] for item in p3_data["items"]] == ["Item 0"]
    assert p3_data["next_cursor"] is None


def test_history_pagination_exact_multiple_ends_without_extra_page(
    client: TestClient,
    db_session,
    dev_user_id: str,
):
    base_time = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    for index in range(4):
        _insert_record(
            db_session,
            user_id=dev_user_id,
            title=f"Exact {index}",
            created_at=base_time + timedelta(seconds=index),
        )

    page1 = client.get("/api/history", params={"limit": 2}).json()
    assert [item["title"] for item in page1["items"]] == ["Exact 3", "Exact 2"]
    assert page1["next_cursor"] is not None

    page2 = client.get(
        "/api/history",
        params={"limit": 2, "cursor": page1["next_cursor"]},
    ).json()
    assert [item["title"] for item in page2["items"]] == ["Exact 1", "Exact 0"]
    assert page2["next_cursor"] is None


def test_history_pagination_equal_timestamps_uses_id_tie_breaker(
    client: TestClient,
    db_session,
    dev_user_id: str,
):
    tied_time = datetime(2026, 12, 10, 15, 30, 0, tzinfo=timezone.utc)
    for suffix in ("a", "b", "c", "d", "e"):
        _insert_record(
            db_session,
            user_id=dev_user_id,
            title=f"Tied {suffix}",
            created_at=tied_time,
            result_id=f"00000000-0000-0000-0000-00000000000{suffix}",
        )

    collected_titles = []
    cursor = None
    pages = 0
    while True:
        params = {"limit": 2}
        if cursor is not None:
            params["cursor"] = cursor
        resp = client.get("/api/history", params=params)
        assert resp.status_code == 200
        data = resp.json()
        collected_titles.extend(item["title"] for item in data["items"])
        pages += 1
        cursor = data["next_cursor"]
        if cursor is None:
            break

    assert pages == 3
    assert collected_titles == ["Tied e", "Tied d", "Tied c", "Tied b", "Tied a"]


def test_history_pagination_stable_when_records_inserted_between_pages(
    client: TestClient,
    db_session,
    dev_user_id: str,
):
    base_time = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    for index in range(4):
        _insert_record(
            db_session,
            user_id=dev_user_id,
            title=f"Initial {index}",
            created_at=base_time + timedelta(minutes=index),
        )

    page1 = client.get("/api/history", params={"limit": 2}).json()
    assert [item["title"] for item in page1["items"]] == ["Initial 3", "Initial 2"]
    cursor = page1["next_cursor"]
    assert cursor is not None

    # Insert newer records while the client is between page 1 and page 2.
    _insert_record(
        db_session,
        user_id=dev_user_id,
        title="Inserted newer 1",
        created_at=base_time + timedelta(minutes=10),
    )
    _insert_record(
        db_session,
        user_id=dev_user_id,
        title="Inserted newer 2",
        created_at=base_time + timedelta(minutes=11),
    )

    page2 = client.get(
        "/api/history",
        params={"limit": 2, "cursor": cursor},
    ).json()
    assert [item["title"] for item in page2["items"]] == ["Initial 1", "Initial 0"]
    assert page2["next_cursor"] is None


def test_history_pagination_stable_when_boundary_record_deleted_between_pages(
    client: TestClient,
    db_session,
    dev_user_id: str,
):
    base_time = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    sub_ids = []
    for index in range(4):
        sub_id, _ = _insert_record(
            db_session,
            user_id=dev_user_id,
            title=f"Record {index}",
            created_at=base_time + timedelta(minutes=index),
        )
        sub_ids.append(sub_id)

    page1 = client.get("/api/history", params={"limit": 2}).json()
    assert [item["title"] for item in page1["items"]] == ["Record 3", "Record 2"]

    # Delete the boundary record returned at the end of page 1.
    deleted = client.delete(f"/api/history/{sub_ids[2]}")
    assert deleted.status_code == 204

    page2 = client.get(
        "/api/history",
        params={"limit": 2, "cursor": page1["next_cursor"]},
    ).json()
    assert [item["title"] for item in page2["items"]] == ["Record 1", "Record 0"]
    assert page2["next_cursor"] is None


@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "not-a-valid-cursor",
        "☃",
        "e30==",
        base64.urlsafe_b64encode(b"not-json").decode("ascii").rstrip("="),
        _encode_raw_cursor(["not", "an", "object"]),
        _encode_raw_cursor("just-a-string"),
        _encode_raw_cursor({"id": "only-id"}),
        _encode_raw_cursor({"created_at": "2026-12-10T12:00:00+00:00"}),
        _encode_raw_cursor({"created_at": "2026-12-10T12:00:00", "id": "rec-1"}),
        _encode_raw_cursor({"created_at": "2026-12-10", "id": "rec-1"}),
        _encode_raw_cursor({"created_at": 1733832000, "id": "rec-1"}),
        _encode_raw_cursor({"created_at": "2026-12-10T12:00:00+00:00", "id": ""}),
        _encode_raw_cursor({"created_at": "2026-12-10T12:00:00+00:00", "id": 123}),
    ],
)
def test_history_pagination_rejects_malformed_cursors(
    client: TestClient,
    cursor: str,
):
    response = client.get("/api/history", params={"cursor": cursor})

    assert response.status_code == 422
    assert response.json()["detail"] == "Invalid history cursor."


def test_history_pagination_respects_filters_and_owner_scope(
    client: TestClient,
    db_session,
    oidc_config,
):
    from app.core.auth import get_or_create_user
    from tests.auth_test_utils import TEST_ISSUER

    user_a = get_or_create_user(db_session, issuer=TEST_ISSUER, subject="user-a")
    user_b = get_or_create_user(db_session, issuer=TEST_ISSUER, subject="user-b")
    base_time = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)

    for index in range(3):
        _insert_record(
            db_session,
            user_id=user_a.id,
            title=f"Alpha match {index}",
            created_at=base_time + timedelta(minutes=index),
        )
        _insert_record(
            db_session,
            user_id=user_b.id,
            title=f"Alpha foreign {index}",
            created_at=base_time + timedelta(minutes=index, seconds=30),
        )
    _insert_record(
        db_session,
        user_id=user_a.id,
        title="Beta skipped",
        created_at=base_time + timedelta(minutes=10),
    )

    headers_a = bearer(make_token(sub="user-a"))
    page1 = client.get(
        "/api/history",
        params={"q": "Alpha", "limit": 2},
        headers=headers_a,
    )
    assert page1.status_code == 200
    p1 = page1.json()
    assert [item["title"] for item in p1["items"]] == [
        "Alpha match 2",
        "Alpha match 1",
    ]
    assert p1["next_cursor"] is not None

    page2 = client.get(
        "/api/history",
        params={"q": "Alpha", "limit": 2, "cursor": p1["next_cursor"]},
        headers=headers_a,
    )
    assert page2.status_code == 200
    p2 = page2.json()
    assert [item["title"] for item in p2["items"]] == ["Alpha match 0"]
    assert p2["next_cursor"] is None

    # Replaying user A's cursor as user B must never expose user A's rows.
    headers_b = bearer(make_token(sub="user-b"))
    foreign_page = client.get(
        "/api/history",
        params={"q": "Alpha", "limit": 2, "cursor": p1["next_cursor"]},
        headers=headers_b,
    )
    assert foreign_page.status_code == 200
    assert all(
        item["title"].startswith("Alpha foreign")
        for item in foreign_page.json()["items"]
    )

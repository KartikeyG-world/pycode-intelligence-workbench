from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.models.models import AnalysisResult, CodeSubmission


def _add_history_record(db_session, record_id: str, created_at: datetime) -> None:
    submission = CodeSubmission(title=record_id, code="value = 1")
    db_session.add(submission)
    db_session.flush()
    db_session.add(
        AnalysisResult(
            id=record_id,
            submission_id=submission.id,
            time_complexity="O(1)",
            space_complexity="O(1)",
            confidence="HIGH",
            complexity_reasoning="Constant work.",
            statistics={},
            structure={},
            graph_data={},
            detected_patterns=[],
            optimization_suggestions=[],
            created_at=created_at,
        )
    )
    db_session.commit()


def test_paginated_history_returns_empty_page(client: TestClient):
    response = client.get("/api/history?paginated=true")

    assert response.status_code == 200
    assert response.json() == {"items": [], "next_cursor": None}


def test_history_cursor_paginates_equal_timestamps_without_duplicates(client, db_session):
    timestamp = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    for record_id in ("result-a", "result-b", "result-c"):
        _add_history_record(db_session, record_id, timestamp)

    first = client.get("/api/history?paginated=true&limit=2")
    assert first.status_code == 200
    first_page = first.json()
    assert [item["id"] for item in first_page["items"]] == ["result-c", "result-b"]
    assert first_page["next_cursor"]

    second = client.get(
        "/api/history",
        params={"paginated": "true", "limit": 2, "cursor": first_page["next_cursor"]},
    )
    assert second.status_code == 200
    second_page = second.json()
    assert [item["id"] for item in second_page["items"]] == ["result-a"]
    assert second_page["next_cursor"] is None
    assert not ({item["id"] for item in first_page["items"]} & {item["id"] for item in second_page["items"]})


def test_newer_insert_does_not_shift_an_existing_cursor(client, db_session):
    base = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    _add_history_record(db_session, "oldest", base)
    _add_history_record(db_session, "middle", base + timedelta(minutes=1))
    _add_history_record(db_session, "newest", base + timedelta(minutes=2))

    first_page = client.get("/api/history?paginated=true&limit=2").json()
    assert [item["id"] for item in first_page["items"]] == ["newest", "middle"]

    _add_history_record(db_session, "inserted-later", base + timedelta(minutes=3))
    next_page = client.get(
        "/api/history",
        params={"paginated": "true", "limit": 2, "cursor": first_page["next_cursor"]},
    )
    assert next_page.status_code == 200
    assert [item["id"] for item in next_page.json()["items"]] == ["oldest"]


def test_invalid_history_cursor_returns_422(client: TestClient):
    response = client.get("/api/history?paginated=true&cursor=not-a-valid-cursor")

    assert response.status_code == 422
    assert response.json()["detail"] == "Invalid history cursor."


def test_history_limit_is_bounded(client: TestClient):
    assert client.get("/api/history?limit=0").status_code == 422
    assert client.get("/api/history?limit=-1").status_code == 422
    assert client.get("/api/history?limit=101").status_code == 422
    assert client.get("/api/history?limit=1&paginated=true").status_code == 200
    assert client.get("/api/history?limit=100&paginated=true").status_code == 200


def test_history_legacy_response_remains_a_list(client: TestClient, db_session):
    _add_history_record(
        db_session,
        "legacy-record",
        datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
    )

    response = client.get("/api/history")

    assert response.status_code == 200
    assert isinstance(response.json(), list)
    assert response.json()[0]["id"] == "legacy-record"

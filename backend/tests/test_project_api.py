"""API and schema validation tests for POST /api/analyze/project (Issue #51)."""

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.api.routes.analyze import analyze_project
from app.models.models import AnalysisResult, CodeSubmission
from app.schemas.project_analysis import (
    MAX_PROJECT_BYTES,
    MAX_PROJECT_FILES,
    MAX_PROJECT_LINES,
    ProjectAnalyzeRequest,
    ProjectFileInput,
)


# ---------------------------------------------------------------------------
# Request validation & strict path / empty-file rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        "/pkg/main.py",
        "pkg\\main.py",
        "C:/pkg/main.py",
        "C:main.py",
        "./main.py",
        "../main.py",
        "pkg/./main.py",
        "pkg/../main.py",
        "pkg//main.py",
        "pkg/main.py/",
        "main.txt",
        ".py",
        " main.py",
    ],
)
def test_project_endpoint_rejects_invalid_posix_paths(client: TestClient, bad_path: str):
    response = client.post(
        "/api/analyze/project",
        json={
            "project_id": "proj-1",
            "files": [{"path": bad_path, "code": "x = 1\n"}],
        },
    )
    assert response.status_code == 422


def test_project_endpoint_rejects_duplicate_paths(client: TestClient):
    response = client.post(
        "/api/analyze/project",
        json={
            "project_id": "proj-1",
            "files": [
                {"path": "pkg/a.py", "code": "def f():\n    return 1\n"},
                {"path": "pkg/a.py", "code": "def g():\n    return 2\n"},
            ],
        },
    )
    assert response.status_code == 422


@pytest.mark.parametrize("bad_project_id", ["", "   ", "\t\n"])
def test_project_endpoint_rejects_empty_project_id(client: TestClient, bad_project_id: str):
    response = client.post(
        "/api/analyze/project",
        json={
            "project_id": bad_project_id,
            "files": [{"path": "main.py", "code": "x = 1\n"}],
        },
    )
    assert response.status_code == 422


def test_project_endpoint_rejects_empty_file_list(client: TestClient):
    response = client.post(
        "/api/analyze/project",
        json={"project_id": "proj-1", "files": []},
    )
    assert response.status_code == 422


def test_project_endpoint_allows_empty_init_but_rejects_empty_ordinary_file(client: TestClient):
    ok_resp = client.post(
        "/api/analyze/project",
        json={
            "project_id": "proj-init",
            "files": [
                {"path": "pkg/__init__.py", "code": ""},
                {"path": "pkg/mod.py", "code": "def fn():\n    return 1\n"},
            ],
        },
    )
    assert ok_resp.status_code == 200
    ok_data = ok_resp.json()
    assert ok_data["success"] is True
    assert ok_data["files"][0]["is_package_init"] is True
    assert ok_data["files"][0]["is_empty_init"] is True

    bad_resp = client.post(
        "/api/analyze/project",
        json={
            "project_id": "proj-empty-ord",
            "files": [
                {"path": "pkg/__init__.py", "code": ""},
                {"path": "pkg/mod.py", "code": "   \n"},
            ],
        },
    )
    assert bad_resp.status_code == 422


def test_endpoint_function_direct_call_enforces_validation_even_if_schema_bypassed():
    """Defense-in-depth: bypassing Pydantic validators still hits endpoint validation."""
    bypassed = ProjectAnalyzeRequest.model_construct(
        project_id="proj-bypass",
        files=[ProjectFileInput.model_construct(path="pkg\\bad.py", code="")],
    )
    with pytest.raises(HTTPException) as exc_info:
        analyze_project(bypassed)
    assert exc_info.value.status_code == 400

    bypassed_empty = ProjectAnalyzeRequest.model_construct(
        project_id="proj-bypass-2",
        files=[ProjectFileInput.model_construct(path="main.py", code="   ")],
    )
    with pytest.raises(HTTPException) as exc_info_2:
        analyze_project(bypassed_empty)
    assert exc_info_2.value.status_code == 400
    assert "Ordinary Python file" in exc_info_2.value.detail


# ---------------------------------------------------------------------------
# Aggregate limits (files, bytes, lines, AST nodes) & per-file limits
# ---------------------------------------------------------------------------


def test_project_endpoint_rejects_more_than_50_files(client: TestClient):
    files = [{"path": f"mod_{i}.py", "code": "x = 1\n"} for i in range(MAX_PROJECT_FILES + 1)]
    response = client.post(
        "/api/analyze/project",
        json={"project_id": "proj-too-many", "files": files},
    )
    assert response.status_code == 422


def test_project_endpoint_rejects_aggregate_bytes_over_limit(client: TestClient):
    # Each file is under 100k per-file limit, combined > 1,000,000 bytes
    chunk_code = "# " + ("a" * 89_900) + "\nx = 1\n"  # ~89,908 bytes, 2 lines
    assert len(chunk_code.encode("utf-8")) < 100_000
    files = [{"path": f"f_{i}.py", "code": chunk_code} for i in range(12)]
    assert sum(len(f["code"].encode("utf-8")) for f in files) > MAX_PROJECT_BYTES

    response = client.post(
        "/api/analyze/project",
        json={"project_id": "proj-too-big", "files": files},
    )
    assert response.status_code == 422


def test_project_endpoint_rejects_aggregate_lines_over_limit(client: TestClient):
    # Each file <= 2,000 lines (< 3,000 per-file limit), combined 16,000 > 15,000 lines
    line_code = "x = 1\n" * 2_000
    files = [{"path": f"l_{i}.py", "code": line_code} for i in range(8)]
    assert sum(len(f["code"].splitlines()) for f in files) > MAX_PROJECT_LINES

    response = client.post(
        "/api/analyze/project",
        json={"project_id": "proj-too-long", "files": files},
    )
    assert response.status_code == 422


def test_project_endpoint_rejects_aggregate_ast_nodes_with_400(client: TestClient):
    single_file_code = "x = [" + ", ".join(["1"] * 8500) + "]\n"
    files = [{"path": f"ast_{i}.py", "code": single_file_code} for i in range(13)]
    response = client.post(
        "/api/analyze/project",
        json={"project_id": "proj-ast-over", "files": files},
    )
    assert response.status_code == 400
    assert "aggregate AST node limit" in response.json()["detail"]


def test_project_endpoint_preserves_per_file_size_and_line_limits(client: TestClient):
    # > 100,000 bytes in one file (under aggregate 1MB & 15k lines)
    oversized_bytes = "# " + ("a" * 105_000) + "\nx = 1\n"
    resp_bytes = client.post(
        "/api/analyze/project",
        json={
            "project_id": "proj-per-file-bytes",
            "files": [{"path": "big_bytes.py", "code": oversized_bytes}],
        },
    )
    assert resp_bytes.status_code == 200
    data_bytes = resp_bytes.json()
    assert data_bytes["success"] is False
    assert data_bytes["analysis_status"] == "FAILED"
    assert "exceeds maximum allowed size" in data_bytes["files"][0]["error"]["message"]

    # > 3,000 lines in one file (under aggregate 15,000 lines)
    oversized_lines = "x = 1\n" * 3_500
    resp_lines = client.post(
        "/api/analyze/project",
        json={
            "project_id": "proj-per-file-lines",
            "files": [{"path": "big_lines.py", "code": oversized_lines}],
        },
    )
    assert resp_lines.status_code == 200
    data_lines = resp_lines.json()
    assert data_lines["success"] is False
    assert data_lines["analysis_status"] == "FAILED"
    assert "exceeds maximum allowed line count" in data_lines["files"][0]["error"]["message"]


def test_project_endpoint_lone_surrogate_returns_structured_error_without_500(client: TestClient):
    raw_body = b'{"project_id": "proj-utf8", "files": [{"path": "a.py", "code": "\\ud800"}]}'
    response = client.post(
        "/api/analyze/project",
        content=raw_body,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False
    assert data["analysis_status"] == "FAILED"
    assert "cannot be encoded as UTF-8" in data["files"][0]["error"]["message"]
    assert "UnicodeEncodeError" not in response.text
    assert "\ud800" not in response.text


# ---------------------------------------------------------------------------
# Full project response structure, no project Big-O, and stateless persistence
# ---------------------------------------------------------------------------


def test_project_endpoint_returns_verified_calls_per_file_analysis_and_no_project_bigo(
    client: TestClient, db_session
):
    payload = {
        "project_id": "opaque-project-id-not-in-db",
        "files": [
            {"path": "pkg/__init__.py", "code": ""},
            {
                "path": "pkg/helpers.py",
                "code": (
                    "def work(arr):\n"
                    "    total = 0\n"
                    "    for i in arr:\n"
                    "        for j in arr:\n"
                    "            total += i + j\n"
                    "    return total\n"
                ),
            },
            {
                "path": "app.py",
                "code": (
                    "import pkg.helpers as helpers\n\n"
                    "def run_valid(items):\n"
                    "    return helpers.work(items)\n\n"
                    "def run_shadowed(helpers):\n"
                    "    return helpers.work()\n"
                ),
            },
        ],
    }

    response = client.post("/api/analyze/project", json=payload)
    assert response.status_code == 200
    data = response.json()

    assert data["success"] is True
    assert data["project_id"] == "opaque-project-id-not-in-db"
    assert data["persistence_status"] == "skipped"
    assert data["project_complexity_computed"] is False
    assert "time_complexity" not in data
    assert "space_complexity" not in data

    # Per-file independent analysis is preserved
    by_path = {f["path"]: f for f in data["files"]}
    assert by_path["pkg/helpers.py"]["analysis"]["time_complexity"] == "O(n²)"
    assert by_path["app.py"]["analysis"]["success"] is True

    # Valid call resolved; shadowed call remained unresolved
    assert len(data["verified_calls"]) == 1
    assert data["verified_calls"][0]["caller_scope"] == "run_valid"
    assert data["verified_calls"][0]["target_symbol"] == "work"
    assert data["verified_calls"][0]["target_time_complexity"] == "O(n²)"

    assert len(data["unresolved_calls"]) == 1
    assert data["unresolved_calls"][0]["caller_scope"] == "run_shadowed"
    assert data["unresolved_calls"][0]["category"] == "shadowed"
    assert data["analysis_status"] == "PARTIAL"
    assert data["analysis_complete"] is False

    # Stateless guarantee: zero rows written to DB
    assert db_session.query(CodeSubmission).count() == 0
    assert db_session.query(AnalysisResult).count() == 0
    assert client.get("/api/history").json() == []


def test_project_endpoint_local_reassignment_blocks_cross_module_resolution(
    client: TestClient, db_session
):
    payload = {
        "project_id": "proj-api-local-reassignment",
        "files": [
            {"path": "pkg/__init__.py", "code": ""},
            {"path": "pkg/helpers.py", "code": "def work():\n    return 42\n"},
            {
                "path": "app.py",
                "code": (
                    "import pkg.helpers as helpers\n\n"
                    "def run():\n"
                    "    helpers = object()\n"
                    "    return helpers.work()\n"
                ),
            },
        ],
    }

    response = client.post("/api/analyze/project", json=payload)
    assert response.status_code == 200
    data = response.json()

    assert data["success"] is True
    assert data["persistence_status"] == "skipped"
    assert data["verified_calls"] == []
    assert data["analysis_status"] == "PARTIAL"
    assert data["analysis_complete"] is False
    assert len(data["unresolved_calls"]) == 1
    assert data["unresolved_calls"][0]["caller_scope"] == "run"
    assert data["unresolved_calls"][0]["call_expression"] == "helpers.work"
    assert data["unresolved_calls"][0]["category"] == "reassigned"

    # Stateless guarantee: zero rows written to DB
    assert db_session.query(CodeSubmission).count() == 0
    assert db_session.query(AnalysisResult).count() == 0


def test_single_file_analyze_endpoint_persistence_remains_intact(client: TestClient, db_session):
    single = client.post(
        "/api/analyze",
        json={"title": "Single File Check", "code": "def f(n):\n    return n + 1\n"},
    )
    assert single.status_code == 200
    data = single.json()
    assert data["success"] is True
    assert data["persistence_status"] == "saved"
    assert db_session.query(CodeSubmission).count() == 1
    assert db_session.query(AnalysisResult).count() == 1

import builtins

import pytest
from fastapi.testclient import TestClient

from app.analyzers.project_analyzer import ProjectAnalyzer, ProjectInputError


def analyze(files):
    return ProjectAnalyzer().analyze(files, project_id="demo")


def test_resolves_relative_from_import_and_cross_module_call():
    result = analyze([
        {"path": "pkg/__init__.py", "code": ""},
        {"path": "pkg/main.py", "code": "from .helpers import work as run\ndef entry(x):\n    return run(x)\n"},
        {"path": "pkg/helpers.py", "code": "def work(x):\n    return x + 1\n"},
    ])
    assert {"source": "pkg.main", "target": "pkg.helpers.work", "line": 3} in result["inter_module_calls"]
    assert any(item["resolution"] == "internal" for item in result["imports"])


def test_resolves_package_module_import_and_attribute_call():
    result = analyze([
        {"path": "app/__init__.py", "code": ""},
        {"path": "app/main.py", "code": "import app.helpers as helpers\ndef run(x):\n    return helpers.work(x)\n"},
        {"path": "app/helpers.py", "code": "def work(x):\n    return x\n"},
    ])
    assert {"source": "app.main", "target": "app.helpers.work", "line": 3} in result["inter_module_calls"]


def test_resolves_unaliased_dotted_module_import():
    result = analyze([
        {"path": "pkg/__init__.py", "code": ""},
        {"path": "pkg/main.py", "code": "import pkg.helpers\ndef run(x):\n    return pkg.helpers.work(x)\n"},
        {"path": "pkg/helpers.py", "code": "def work(x):\n    return x\n"},
    ])
    assert any(edge["target"] == "pkg.helpers.work" for edge in result["inter_module_calls"])


def test_cycles_are_reported_as_static_edges_without_execution():
    result = analyze([
        {"path": "a.py", "code": "from b import second\ndef first():\n    return second()\n"},
        {"path": "b.py", "code": "from a import first\ndef second():\n    return first()\n"},
    ])
    assert {(edge["source"], edge["target"]) for edge in result["inter_module_calls"]} == {
        ("a", "b.second"), ("b", "a.first")
    }


def test_ambiguous_and_missing_exports_remain_unresolved():
    result = analyze([
        {"path": "pkg/__init__.py", "code": ""},
        {"path": "pkg/client.py", "code": "def send():\n    return 1\n"},
        {"path": "pkg/server.py", "code": "def send():\n    return 2\n"},
        {"path": "main.py", "code": "from pkg import send\ndef run():\n    return send()\n"},
    ])
    assert result["inter_module_calls"] == []
    assert result["analysis_complete"] is False


def test_missing_and_external_imports_remain_unresolved():
    result = analyze([{"path": "main.py", "code": "import missing_package\nimport requests\n"}])
    assert result["analysis_complete"] is False
    assert all(item["resolution"] == "external_or_missing" for item in result["imports"])


@pytest.mark.parametrize("path", [
    "../escape.py", "/absolute.py", "folder\\escape.py", "folder/a.txt",
    "C:/escape.py", "./main.py", "folder//main.py",
])
def test_rejects_unsafe_or_non_python_paths(path):
    with pytest.raises(ProjectInputError):
        analyze([{"path": path, "code": "x = 1"}])


def test_rejects_duplicate_paths():
    with pytest.raises(ProjectInputError, match="Duplicate"):
        analyze([
            {"path": "main.py", "code": "x = 1"},
            {"path": "main.py", "code": "y = 2"},
        ])


def test_rejects_aggregate_file_count_and_source_limits():
    with pytest.raises(ProjectInputError, match="between 1"):
        analyze([{"path": f"f{i}.py", "code": "x=1"} for i in range(51)])
    with pytest.raises(ProjectInputError, match="aggregate source bytes"):
        analyze([{"path": "large.py", "code": "x = '" + ("a" * 1_000_001) + "'"}])


def test_rejects_aggregate_line_limit():
    source = "\n".join("x = 1" for _ in range(15_001))
    with pytest.raises(ProjectInputError, match="aggregate lines"):
        analyze([{"path": "large.py", "code": source}])


def test_function_local_imports_are_not_promoted_to_module_scope():
    result = analyze([
        {"path": "pkg/main.py", "code": "def run():\n    from .helpers import work\n    return work()\n"},
        {"path": "pkg/helpers.py", "code": "def work():\n    return 1\n"},
    ])
    assert result["inter_module_calls"] == []
    assert any(item["reason"] == "scoped_import_not_resolved" for item in result["unresolved"])


def test_submitted_modules_are_never_imported_or_executed(monkeypatch, tmp_path):
    marker = tmp_path / "executed"
    source = (
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('executed')\n"
    )
    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name == "submitted_project":
            raise AssertionError("submitted module must never be imported")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    result = analyze([{"path": "submitted_project/__init__.py", "code": source}])
    assert result["success"] is True
    assert not marker.exists()


def test_returns_project_wide_statistics():
    result = analyze([
        {"path": "one.py", "code": "def first():\n    for x in range(3):\n        pass\n"},
        {"path": "two.py", "code": "def second():\n    return 1\n"},
    ])
    assert result["project_statistics"]["file_count"] == 2
    assert result["project_statistics"]["function_count"] == 2

def test_resolves_relative_import_from_package_initializer():
    result = analyze([
        {"path": "pkg/__init__.py", "code": "from .helpers import work as run\n\ndef entry():\n    return run()\n"},
        {"path": "pkg/helpers.py", "code": "def work():\n    return 1\n"},
    ])
    assert any(edge["target"] == "pkg.helpers.work" for edge in result["inter_module_calls"])


def test_project_request_rejects_excessive_file_count_before_analysis():
    with pytest.raises(ProjectInputError, match="between 1"):
        analyze([{"path": f"module_{i}.py", "code": "x = 1"} for i in range(51)])

def test_rejects_aggregate_ast_node_limit():
    # Each file stays below SafeASTParser's per-file limit, while the project
    # total exceeds the project-wide AST node ceiling.
    files = [
        {"path": f"pkg_{i}.py", "code": "values = [" + ",".join(["0"] * 9_000) + "]"}
        for i in range(12)
    ]
    with pytest.raises(ProjectInputError, match="aggregate AST nodes"):
        analyze(files)


def test_dynamic_imports_are_reported_as_unresolved():
    result = analyze([
        {"path": "main.py", "code": "import importlib\nmod = importlib.import_module('plugin')\nother = __import__('plugin')\n"}
    ])
    assert any(item["reason"] == "dynamic_import" for item in result["unresolved"])


def test_namespace_package_imports_remain_unresolved():
    result = analyze([
        {"path": "namespace/main.py", "code": "import namespace.helpers\n"},
        {"path": "namespace/helpers.py", "code": "def work():\n    return 1\n"},
    ])
    assert result["imports"][0]["resolution"] == "external_or_missing"
    assert result["unresolved"][0]["reason"] == "namespace_package_unresolved"



def _create_owned_project(db_session, user, name="Project analysis test"):
    from app.models.models import Project

    project = Project(user_id=user.id, name=name)
    db_session.add(project)
    db_session.commit()
    db_session.refresh(project)
    return project


def test_project_endpoint_accepts_empty_package_initializer(
    client: TestClient, db_session, test_user
):
    project = _create_owned_project(db_session, test_user)
    response = client.post("/api/analyze/project", json={
        "project_id": project.id,
        "files": [
            {"path": "pkg/__init__.py", "code": ""},
            {"path": "pkg/main.py", "code": "def run():\\n    return 1\\n"},
        ],
    })

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["file_count"] == 2


def test_project_endpoint_rejects_unauthenticated_requests(client: TestClient, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "AUTH_LOCAL_DEV_ENABLED", False)
    response = client.post("/api/analyze/project", json={
        "project_id": "not-visible",
        "files": [{"path": "main.py", "code": "x = 1"}],
    })
    assert response.status_code == 401


def test_project_endpoint_rejects_cross_user_project_association(
    client: TestClient, db_session, test_user
):
    from app.models.models import Project, User

    foreign_user = User(
        oidc_issuer="https://issuer.example.test/",
        oidc_subject="project-analysis-foreign-owner",
        email="foreign-project-owner@example.test",
    )
    db_session.add(foreign_user)
    db_session.commit()
    db_session.refresh(foreign_user)
    foreign_project = Project(user_id=foreign_user.id, name="Private project")
    db_session.add(foreign_project)
    db_session.commit()
    db_session.refresh(foreign_project)

    response = client.post("/api/analyze/project", json={
        "project_id": foreign_project.id,
        "files": [{"path": "main.py", "code": "def run():\\n    return 1\\n"}],
    })
    assert response.status_code == 404


def test_project_endpoint_rejects_unknown_project(client: TestClient, test_user):
    response = client.post("/api/analyze/project", json={
        "project_id": "00000000-0000-0000-0000-000000000000",
        "files": [{"path": "main.py", "code": "x = 1"}],
    })
    assert response.status_code == 404


@pytest.mark.parametrize("path", ["main.py", "pkg/module.py", "pkg/__init__.py/child.py"])
def test_project_endpoint_rejects_empty_non_initializer_files(
    client: TestClient, db_session, test_user, path: str
):
    project = _create_owned_project(db_session, test_user)
    response = client.post("/api/analyze/project", json={
        "project_id": project.id,
        "files": [{"path": path, "code": "  \\n"}],
    })
    assert response.status_code == 422


@pytest.mark.parametrize("path", [
    "../escape.py", "/absolute.py", "folder\\\\escape.py", "folder/a.txt",
    "C:/escape.py", "./main.py", "folder//main.py",
])
def test_project_endpoint_rejects_unsafe_paths(
    client: TestClient, db_session, test_user, path: str
):
    project = _create_owned_project(db_session, test_user)
    response = client.post("/api/analyze/project", json={
        "project_id": project.id,
        "files": [{"path": path, "code": "x = 1"}],
    })
    assert response.status_code == 422


def test_project_endpoint_rejects_file_count_over_limit(
    client: TestClient, db_session, test_user
):
    project = _create_owned_project(db_session, test_user)
    response = client.post("/api/analyze/project", json={
        "project_id": project.id,
        "files": [
            {"path": f"module_{index}.py", "code": "x = 1"}
            for index in range(51)
        ],
    })
    assert response.status_code == 422

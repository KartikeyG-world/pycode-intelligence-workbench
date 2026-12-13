"""Unit and regression tests for ProjectAnalyzer (Issue #51)."""

import sys
import textwrap
from pathlib import Path

import pytest

from app.analyzers.project_analyzer import ProjectAnalyzer
from app.schemas.project_analysis import (
    MAX_PROJECT_AST_NODES,
    ProjectFileInput,
    ProjectValidationError,
)


def _file(path: str, code: str) -> ProjectFileInput:
    return ProjectFileInput(path=path, code=textwrap.dedent(code).lstrip("\n"))


@pytest.fixture
def analyzer() -> ProjectAnalyzer:
    return ProjectAnalyzer()


# ---------------------------------------------------------------------------
# Mandatory maintainer scope & shadowing regression cases
# ---------------------------------------------------------------------------


def test_mandatory_parameter_shadowing_blocks_cross_module_resolution(analyzer: ProjectAnalyzer):
    files = [
        _file("pkg/__init__.py", ""),
        _file(
            "pkg/helpers.py",
            """
            def work(items):
                total = 0
                for x in items:
                    total += x
                return total
            """,
        ),
        _file(
            "main.py",
            """
            import pkg.helpers as helpers

            def run(helpers):
                return helpers.work()
            """,
        ),
    ]

    result = analyzer.analyze("proj-shadow-param", files)

    assert result.success is True
    assert result.verified_calls == []
    assert result.analysis_status == "PARTIAL"
    assert result.analysis_complete is False
    assert len(result.unresolved_calls) == 1
    assert result.unresolved_calls[0].call_expression == "helpers.work"
    assert result.unresolved_calls[0].category == "shadowed"


def test_mandatory_local_reassignment_blocks_cross_module_resolution(analyzer: ProjectAnalyzer):
    files = [
        _file("pkg/__init__.py", ""),
        _file(
            "pkg/helpers.py",
            """
            def work():
                return 42
            """,
        ),
        _file(
            "main.py",
            """
            import pkg.helpers as helpers

            def run():
                helpers = object()
                return helpers.work()
            """,
        ),
    ]

    result = analyzer.analyze("proj-local-reassign", files)

    assert result.success is True
    assert result.verified_calls == []
    assert result.analysis_status == "PARTIAL"
    assert any(
        c.call_expression == "helpers.work" and c.category == "reassigned"
        for c in result.unresolved_calls
    )


def test_mandatory_valid_module_level_alias_resolves(analyzer: ProjectAnalyzer):
    files = [
        _file("pkg/__init__.py", ""),
        _file(
            "pkg/helpers.py",
            """
            def work(arr):
                for x in arr:
                    print(x)
            """,
        ),
        _file(
            "main.py",
            """
            import pkg.helpers as helpers

            def run(data):
                return helpers.work(data)
            """,
        ),
    ]

    result = analyzer.analyze("proj-valid-alias", files)

    assert result.success is True
    assert result.analysis_status == "COMPLETE"
    assert result.analysis_complete is True
    assert result.project_complexity_computed is False
    assert len(result.verified_calls) == 1
    call = result.verified_calls[0]
    assert call.caller_file == "main.py"
    assert call.caller_scope == "run"
    assert call.target_file == "pkg/helpers.py"
    assert call.target_module == "pkg.helpers"
    assert call.target_symbol == "work"
    assert call.target_kind == "function"
    assert call.target_time_complexity == "O(n)"


# ---------------------------------------------------------------------------
# Additional lexical scope, class, lambda, comprehension, nonlocal & del tests
# ---------------------------------------------------------------------------


def test_assignment_after_call_in_function_still_shadows(analyzer: ProjectAnalyzer):
    """In Python, binding a name anywhere in a function makes it local for the entire scope."""
    files = [
        _file("helpers.py", "def work():\n    return 1\n"),
        _file(
            "main.py",
            """
            import helpers

            def run():
                val = helpers.work()
                helpers = None
                return val
            """,
        ),
    ]
    result = analyzer.analyze("proj-late-bind", files)
    assert result.verified_calls == []
    assert any(c.call_expression == "helpers.work" and c.category == "reassigned" for c in result.unresolved_calls)


def test_module_level_alias_reassignment_blocks_resolution(analyzer: ProjectAnalyzer):
    files = [
        _file("helpers.py", "def work():\n    return 1\n"),
        _file(
            "main.py",
            """
            import helpers
            helpers = object()

            def run():
                return helpers.work()
            """,
        ),
    ]
    result = analyzer.analyze("proj-mod-reassign", files)
    assert result.verified_calls == []
    assert any(c.call_expression == "helpers.work" and c.category == "reassigned" for c in result.unresolved_calls)


def test_deleted_alias_at_module_and_function_scope_blocks_resolution(analyzer: ProjectAnalyzer):
    files = [
        _file("helpers.py", "def work():\n    return 1\n"),
        _file(
            "main.py",
            """
            import helpers
            del helpers

            def run():
                return helpers.work()
            """,
        ),
    ]
    result = analyzer.analyze("proj-del-mod", files)
    assert result.verified_calls == []
    assert any(c.call_expression == "helpers.work" and c.category == "deleted" for c in result.unresolved_calls)


def test_global_mutation_in_function_blocks_resolution(analyzer: ProjectAnalyzer):
    files = [
        _file("helpers.py", "def work():\n    return 1\n"),
        _file(
            "main.py",
            """
            import helpers

            def mutate():
                global helpers
                helpers = None

            def run():
                return helpers.work()
            """,
        ),
    ]
    result = analyzer.analyze("proj-global-mut", files)
    assert result.verified_calls == []
    assert any(c.call_expression == "helpers.work" and c.category == "reassigned" for c in result.unresolved_calls)


def test_nested_function_outer_shadowing_and_nonlocal_mutation(analyzer: ProjectAnalyzer):
    files = [
        _file("helpers.py", "def work():\n    return 1\n"),
        _file(
            "main.py",
            """
            import helpers

            def outer_shadow(helpers):
                def inner():
                    return helpers.work()
                return inner()

            def outer_local_import():
                import helpers as h
                def inner():
                    return h.work()
                return inner()

            def outer_nonlocal_mut():
                import helpers as h2
                def inner():
                    nonlocal h2
                    h2 = None
                return h2.work()
            """,
        ),
    ]
    result = analyzer.analyze("proj-nested", files)
    assert len(result.verified_calls) == 1
    assert result.verified_calls[0].caller_scope == "outer_local_import.<locals>.inner"
    assert result.verified_calls[0].expression == "h.work"

    unresolved_scopes = {c.caller_scope: c.category for c in result.unresolved_calls}
    assert unresolved_scopes["outer_shadow.<locals>.inner"] == "shadowed"
    assert unresolved_scopes["outer_nonlocal_mut"] == "reassigned"


def test_class_scope_not_enclosing_for_methods_but_enclosing_for_class_body(analyzer: ProjectAnalyzer):
    files = [
        _file("helpers.py", "def work():\n    return 1\n"),
        _file(
            "main.py",
            """
            import helpers

            class ClassShadowsAttribute:
                helpers = object()
                body_call = helpers.work()

                def method(self):
                    return helpers.work()

            class ImportInsideClass:
                import helpers as h

                def method(self):
                    return h.work()
            """,
        ),
    ]
    result = analyzer.analyze("proj-class-scope", files)

    # `ClassShadowsAttribute.method` skips ClassShadowsAttribute body and resolves module-level `helpers`!
    assert len(result.verified_calls) == 1
    assert result.verified_calls[0].caller_scope == "ClassShadowsAttribute.method"
    assert result.verified_calls[0].target_symbol == "work"

    # `ClassShadowsAttribute` body sees local `helpers = object()` (reassigned),
    # and `ImportInsideClass.method` skips class body so `h` is NOT in lexical scope.
    by_scope = {c.caller_scope: c.category for c in result.unresolved_calls}
    assert by_scope["ClassShadowsAttribute"] == "reassigned"
    assert by_scope["ImportInsideClass.method"] == "class_scope_not_enclosing"


def test_lambda_and_comprehension_scoping(analyzer: ProjectAnalyzer):
    files = [
        _file("helpers.py", "def work(x=0):\n    return x\ndef items():\n    return [1, 2]\n"),
        _file(
            "main.py",
            """
            import helpers

            def run(seq, x=helpers.work(), helpers_shadow=None):
                a = (lambda helpers: helpers.work())(seq)
                b = [helpers.work() for helpers in seq]
                c = [item for item in helpers.items()]
                return a, b, c
            """,
        ),
    ]
    result = analyzer.analyze("proj-lambda-comp", files)

    verified_exprs = {(v.caller_scope, v.expression, v.target_symbol) for v in result.verified_calls}
    assert ("<module>", "helpers.work", "work") in verified_exprs  # default arg evaluates in <module>
    assert ("run", "helpers.items", "items") in verified_exprs  # outer comprehension iter evaluates in run

    unresolved_cats = sorted(c.category for c in result.unresolved_calls)
    assert unresolved_cats == ["shadowed", "shadowed"]  # lambda param & comprehension target


def test_conditional_imports_remain_unresolved(analyzer: ProjectAnalyzer):
    files = [
        _file("helpers.py", "def work():\n    return 1\n"),
        _file(
            "main.py",
            """
            flag = True
            if flag:
                from helpers import work

            def run():
                return work()
            """,
        ),
    ]
    result = analyzer.analyze("proj-conditional", files)
    assert result.verified_calls == []
    assert any(c.call_expression == "work" and c.category == "conditional" for c in result.unresolved_calls)


# ---------------------------------------------------------------------------
# Imports, packages, collisions, cycles, namespace, dynamic & wildcard tests
# ---------------------------------------------------------------------------


def test_regular_package_relative_imports_and_reexports(analyzer: ProjectAnalyzer):
    files = [
        _file("pkg/__init__.py", "from .sub.ops import compute\n"),
        _file("pkg/sub/__init__.py", ""),
        _file(
            "pkg/sub/ops.py",
            """
            def compute(n):
                s = 0
                for i in range(n):
                    s += i
                return s
            """,
        ),
        _file(
            "pkg/runner.py",
            """
            from . import compute
            from .sub import ops

            def run(n):
                return compute(n) + ops.compute(n)
            """,
        ),
        _file(
            "pkg/sub/nested_runner.py",
            """
            from .. import compute

            def nested_run(n):
                return compute(n)
            """,
        ),
    ]
    result = analyzer.analyze("proj-pkg", files)
    assert result.success is True
    assert result.analysis_status == "COMPLETE"
    assert result.analysis_complete is True
    assert result.statistics.package_count == 2
    assert result.statistics.initializer_count == 2
    assert len(result.verified_calls) == 3
    assert all(vc.target_file == "pkg/sub/ops.py" and vc.target_symbol == "compute" for vc in result.verified_calls)


def test_relative_import_from_root_module_and_beyond_top_package_rejected(analyzer: ProjectAnalyzer):
    root_files = [
        _file("helpers.py", "def work():\n    return 1\n"),
        _file(
            "main.py",
            """
            from .helpers import work

            def run():
                return work()
            """,
        ),
    ]
    root_res = analyzer.analyze("proj-rel-root", root_files)
    assert root_res.verified_calls == []
    assert root_res.analysis_status == "PARTIAL"
    assert any(u.category == "relative_beyond_top_level" for u in root_res.unresolved_imports)

    pkg_files = [
        _file("pkg/__init__.py", ""),
        _file("pkg/sub.py", "def compute():\n    return 1\n"),
        _file(
            "pkg/runner.py",
            """
            from ..pkg import compute

            def run():
                return compute()
            """,
        ),
    ]
    pkg_res = analyzer.analyze("proj-rel-beyond", pkg_files)
    assert pkg_res.verified_calls == []
    assert pkg_res.analysis_status == "PARTIAL"
    assert any(u.category == "relative_beyond_top_level" for u in pkg_res.unresolved_imports)


def test_aliased_dotted_import_colliding_with_root_package_name(analyzer: ProjectAnalyzer):
    files = [
        _file("pkg/__init__.py", ""),
        _file("pkg/helpers.py", "def work():\n    return 1\n"),
        _file(
            "main.py",
            """
            import pkg.helpers as pkg

            def run():
                return pkg.helpers.work()

            def run2():
                return pkg.work()
            """,
        ),
    ]
    result = analyzer.analyze("proj-alias-collide", files)
    assert len(result.verified_calls) == 1
    assert result.verified_calls[0].caller_scope == "run2"
    assert result.verified_calls[0].target_module == "pkg.helpers"
    assert result.verified_calls[0].target_symbol == "work"
    assert result.analysis_status == "PARTIAL"
    assert any(
        c.caller_scope == "run" and c.call_expression == "pkg.helpers.work" and c.category == "missing_symbol"
        for c in result.unresolved_calls
    )


def test_unaliased_dotted_import_in_package_init_binds_root_not_submodule(analyzer: ProjectAnalyzer):
    files = [
        _file("pkg/__init__.py", "import pkg.helpers\n"),
        _file("pkg/helpers.py", "def work():\n    return 1\n"),
        _file(
            "main.py",
            """
            import pkg
            import pkg.helpers as helpers

            def bad():
                return pkg.pkg.work()

            def good():
                return helpers.work()
            """,
        ),
    ]
    result = analyzer.analyze("proj-init-dotted", files)
    assert len(result.verified_calls) == 1
    assert result.verified_calls[0].caller_scope == "good"
    assert result.verified_calls[0].target_symbol == "work"
    assert result.analysis_status == "PARTIAL"
    assert any(
        c.caller_scope == "bad" and c.call_expression == "pkg.pkg.work" and c.category == "missing_symbol"
        for c in result.unresolved_calls
    )


@pytest.mark.parametrize(
    "overwrite_stmt",
    [
        "with resource() as work:\n    pass\n",
        "try:\n    pass\nexcept Exception as work:\n    pass\n",
        "match val:\n    case work:\n        pass\n",
        "if (work := 123):\n    pass\n",
    ],
    ids=["with_as", "except_as", "match_capture", "walrus"],
)
def test_module_level_binding_constructs_mark_exported_symbol_ambiguous(
    analyzer: ProjectAnalyzer, overwrite_stmt: str
):
    files = [
        _file(
            "helpers.py",
            f"def work():\n    return 1\n\ndef resource():\n    return None\n\nval = 1\n{overwrite_stmt}",
        ),
        _file(
            "main.py",
            """
            from helpers import work

            def run():
                return work()
            """,
        ),
    ]
    result = analyzer.analyze("proj-mod-overwrite", files)
    assert result.verified_calls == []
    assert result.analysis_status == "PARTIAL"
    assert result.analysis_complete is False
    assert any(u.imported_name == "work" and u.category == "ambiguous_symbol" for u in result.unresolved_imports)


def test_nested_function_binding_does_not_mark_module_export_ambiguous(analyzer: ProjectAnalyzer):
    files = [
        _file(
            "helpers.py",
            """
            def work():
                return 1

            def unrelated(resource):
                with resource() as work:
                    return work
            """,
        ),
        _file(
            "main.py",
            """
            from helpers import work

            def run():
                return work()
            """,
        ),
    ]
    result = analyzer.analyze("proj-nested-non-polluting", files)
    assert result.analysis_status == "COMPLETE"
    assert len(result.verified_calls) == 1
    assert result.verified_calls[0].target_symbol == "work"


def test_import_dotted_module_requires_submodule_import(analyzer: ProjectAnalyzer):
    files = [
        _file("pkg/__init__.py", ""),
        _file("pkg/a.py", "def fa():\n    return 1\n"),
        _file("pkg/b.py", "def fb():\n    return 2\n"),
        _file(
            "main.py",
            """
            import pkg.a

            def run():
                return pkg.a.fa() + pkg.b.fb()
            """,
        ),
    ]
    result = analyzer.analyze("proj-dotted", files)
    assert len(result.verified_calls) == 1
    assert result.verified_calls[0].expression == "pkg.a.fa"
    assert len(result.unresolved_calls) == 1
    assert result.unresolved_calls[0].call_expression == "pkg.b.fb"


def test_namespace_package_without_init_remains_unresolved(analyzer: ProjectAnalyzer):
    files = [
        _file("ns/mod.py", "def fn():\n    return 1\n"),
        _file(
            "main.py",
            """
            from ns.mod import fn

            def run():
                return fn()
            """,
        ),
    ]
    result = analyzer.analyze("proj-ns", files)
    assert result.verified_calls == []
    assert result.analysis_status == "PARTIAL"
    assert any(u.category == "namespace_package" for u in result.unresolved_imports)
    assert any(c.call_expression == "fn" and c.category == "namespace_package" for c in result.unresolved_calls)


def test_module_and_package_collision_is_unresolved(analyzer: ProjectAnalyzer):
    files = [
        _file("pkg.py", "def work():\n    return 1\n"),
        _file("pkg/__init__.py", ""),
        _file("pkg/helpers.py", "def work():\n    return 2\n"),
        _file(
            "main.py",
            """
            from pkg import work

            def run():
                return work()
            """,
        ),
    ]
    result = analyzer.analyze("proj-collision", files)
    assert result.verified_calls == []
    assert result.analysis_status == "PARTIAL"
    assert any(u.category == "module_package_collision" for u in result.unresolved_imports)


def test_missing_module_external_dependency_wildcard_and_dynamic_imports(analyzer: ProjectAnalyzer):
    files = [
        _file("pkg/__init__.py", ""),
        _file("pkg/helpers.py", "def work():\n    return 1\n"),
        _file(
            "main.py",
            """
            import json
            import importlib
            from pkg.missing_sub import x
            from pkg.helpers import *
            from ..outside import nope

            def run():
                m = importlib.import_module("pkg.helpers")
                n = __import__("json")
                return json.dumps({}), x(), nope(), unknown_star()
            """,
        ),
    ]
    result = analyzer.analyze("proj-unresolved-mix", files)
    assert result.verified_calls == []
    assert result.analysis_status == "PARTIAL"
    categories = {u.category for u in result.unresolved_imports}
    assert "external_dependency" in categories
    assert "missing_module" in categories
    assert "wildcard_import" in categories
    assert "dynamic_import" in categories
    assert "relative_beyond_top_level" in categories
    assert result.statistics.external_dependency_count == 2  # json + importlib


def test_ambiguous_module_export_and_missing_symbol(analyzer: ProjectAnalyzer):
    files = [
        _file(
            "helpers.py",
            """
            flag = True
            if flag:
                def maybe():
                    return 1
            else:
                def maybe():
                    return 2
            """,
        ),
        _file(
            "main.py",
            """
            from helpers import maybe, nonexistent

            def run():
                return maybe(), nonexistent()
            """,
        ),
    ]
    result = analyzer.analyze("proj-ambig", files)
    assert result.verified_calls == []
    import_cats = {u.imported_name: u.category for u in result.unresolved_imports}
    assert import_cats["maybe"] == "ambiguous_symbol"
    assert import_cats["nonexistent"] == "missing_symbol"
    assert len(result.unresolved_symbols) >= 2


def test_cyclic_imports_detected_without_infinite_loop(analyzer: ProjectAnalyzer):
    files = [
        _file(
            "a.py",
            """
            from b import fb
            val = fb()
            def fa():
                return 1
            """,
        ),
        _file(
            "b.py",
            """
            from a import fa
            def fb():
                return 2
            """,
        ),
    ]
    result = analyzer.analyze("proj-cycle", files)
    assert result.success is True
    assert result.analysis_status == "PARTIAL"
    assert result.statistics.cyclic_import_groups == [["a", "b"]]
    assert any(u.category == "cyclic_or_unproven" for u in result.unresolved_imports)
    assert result.verified_calls == []


# ---------------------------------------------------------------------------
# Safety, resource limits & zero-execution boundary
# ---------------------------------------------------------------------------


def test_syntax_error_aborts_cross_module_analysis_cleanly(analyzer: ProjectAnalyzer):
    files = [
        _file("helpers.py", "def work():\n    return 1\n"),
        _file("broken.py", "def oops(:\n    pass\n"),
    ]
    result = analyzer.analyze("proj-syntax-fail", files)
    assert result.success is False
    assert result.analysis_status == "FAILED"
    assert result.analysis_complete is False
    assert result.verified_calls == []
    assert result.statistics.failed_files == 1
    assert any(f.path == "broken.py" and f.error is not None for f in result.files)
    assert all(f.analysis is None for f in result.files)


def test_per_file_parser_limits_preserved(analyzer: ProjectAnalyzer):
    # > 200 AST nesting depth inside one file must fail safely via SafeASTParser
    deep = "def f():\n    return " + " + ".join(["1"] * 220) + "\n"
    result = analyzer.analyze("proj-deep", [_file("deep.py", deep)])
    assert result.success is False
    assert result.analysis_status == "FAILED"
    assert len(result.errors) == 1
    assert "nesting depth" in result.errors[0]["message"].lower()


def test_lone_surrogate_handled_safely_by_safe_parser(analyzer: ProjectAnalyzer):
    result = analyzer.analyze("proj-surrogate", [{"path": "a.py", "code": "x = '\ud800'\n"}])
    assert result.success is False
    assert result.analysis_status == "FAILED"
    assert len(result.errors) == 1
    assert "cannot be encoded as UTF-8" in result.errors[0]["message"]


def test_aggregate_ast_node_limit_rejected(analyzer: ProjectAnalyzer):
    # Each file has ~8,505 AST nodes (< 10,000 per-file limit); 13 files exceed 100,000 aggregate nodes
    single_file_code = "x = [" + ", ".join(["1"] * 8500) + "]\n"
    files = [_file(f"mod_{i}.py", single_file_code) for i in range(13)]
    with pytest.raises(ProjectValidationError, match="aggregate AST node limit"):
        analyzer.analyze("proj-ast-limit", files)
    assert MAX_PROJECT_AST_NODES == 100_000


def test_zero_execution_and_no_disk_or_sys_modules_leak(analyzer: ProjectAnalyzer, tmp_path: Path):
    marker = tmp_path / "should_not_exist.txt"
    evil_module = "evil_runtime_probe_mod_51"
    files = [
        _file(
            f"{evil_module}.py",
            f"""
            from pathlib import Path
            Path({str(marker)!r}).write_text("executed")
            raise RuntimeError("Should never execute submitted code")
            """,
        ),
        _file(
            "main.py",
            f"""
            import {evil_module}
            def run():
                return {evil_module}.missing()
            """,
        ),
    ]
    result = analyzer.analyze("proj-zero-exec", files)
    assert result.success is True
    assert not marker.exists()
    assert evil_module not in sys.modules


def test_class_method_unknown_decorator_and_annassign_rebind_remain_unresolved(analyzer: ProjectAnalyzer):
    files = [
        _file(
            "helpers.py",
            """
            def custom(fn):
                return lambda: 99

            class C:
                @staticmethod
                @custom
                def m():
                    return 1

                @staticmethod
                def m2():
                    return 2

                m2: int = 5
            """,
        ),
        _file(
            "main.py",
            """
            from helpers import C

            def run():
                return C.m(), C.m2()
            """,
        ),
    ]
    result = analyzer.analyze("proj-class-method-safe", files)
    assert result.verified_calls == []
    assert result.analysis_status == "PARTIAL"
    assert len(result.unresolved_calls) == 2


def test_module_comprehension_before_import_and_attr_mutation_and_global_import(analyzer: ProjectAnalyzer):
    comp_res = analyzer.analyze(
        "proj-comp-order",
        [
            _file("helpers.py", "def work():\n    return 1\n"),
            _file("main.py", "res = [helpers.work() for _ in range(3)]\nimport helpers\n"),
        ],
    )
    assert comp_res.verified_calls == []
    assert comp_res.analysis_status == "PARTIAL"

    mut_res = analyzer.analyze(
        "proj-attr-mut",
        [
            _file("helpers.py", "def work():\n    return 1\n"),
            _file("main.py", "import helpers\nhelpers.work = lambda: 2\ndef run():\n    return helpers.work()\n"),
        ],
    )
    assert mut_res.verified_calls == []
    assert mut_res.analysis_status == "PARTIAL"
    assert any(c.category == "reassigned" for c in mut_res.unresolved_calls)

    glob_res = analyzer.analyze(
        "proj-global-import",
        [
            _file("helpers.py", "def work():\n    return 1\n"),
            _file("main.py", "def init():\n    global helpers\n    import helpers\ndef run():\n    return helpers.work()\n"),
        ],
    )
    assert glob_res.verified_calls == []
    assert glob_res.analysis_status == "PARTIAL"
    assert len(glob_res.unresolved_imports) == 1
    assert len(glob_res.unresolved_calls) == 1


def test_root_init_collision_with_init_directory_is_unresolved(analyzer: ProjectAnalyzer):
    files = [
        _file("__init__.py", "def f():\n    return 1\n"),
        _file("__init__/sub.py", "def g():\n    return 2\n"),
        _file("main.py", "import __init__\ndef run():\n    return __init__.f()\n"),
    ]
    result = analyzer.analyze("proj-root-init-collision", files)
    assert result.verified_calls == []
    assert result.analysis_status == "PARTIAL"
    assert any(u.category == "module_package_collision" for u in result.unresolved_imports)

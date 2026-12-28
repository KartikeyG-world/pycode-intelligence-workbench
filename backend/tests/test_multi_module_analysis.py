import pytest
from pydantic import ValidationError

from app.analyzers.project_analyzer import ProjectAnalyzer
from app.schemas.multi_module import (
    MAX_PROJECT_FILES,
    MAX_PROJECT_TOTAL_BYTES,
    ProjectAnalyzeRequest,
    ProjectFileInput,
)


def test_package_and_relative_imports_compose_cross_module_complexity():
    req = ProjectAnalyzeRequest(
        title="Package Project",
        entrypoint="app.py",
        files=[
            ProjectFileInput(
                path="pkg/__init__.py",
                code="from .helpers import linear_scan\n",
            ),
            ProjectFileInput(
                path="pkg/helpers.py",
                code=(
                    "def linear_scan(items):\n"
                    "    total = 0\n"
                    "    for x in items:\n"
                    "        total += x\n"
                    "    return total\n"
                ),
            ),
            ProjectFileInput(
                path="pkg/sub/__init__.py",
                code="",
            ),
            ProjectFileInput(
                path="pkg/sub/worker.py",
                code=(
                    "from ..helpers import linear_scan\n"
                    "def run_worker(items):\n"
                    "    return linear_scan(items)\n"
                ),
            ),
            ProjectFileInput(
                path="app.py",
                code=(
                    "from pkg import linear_scan\n"
                    "from pkg.sub import worker\n"
                    "def main(items):\n"
                    "    a = linear_scan(items)\n"
                    "    b = worker.run_worker(items)\n"
                    "    return a + b\n"
                ),
            ),
        ],
    )

    res = ProjectAnalyzer().analyze_project(req)
    assert res.success is True
    assert res.analysis_status == "COMPLETE"
    assert res.confidence == "HIGH"
    assert res.time_complexity == "O(n)"
    assert res.circular_imports == []
    assert res.unresolved_calls == []
    resolved_edges = [e for e in res.cross_module_edges if e.is_resolved]
    assert len(resolved_edges) == 3
    assert all(e.resolution_kind == "cross_module" for e in resolved_edges)


def test_import_aliases_and_same_named_functions_across_modules():
    req = ProjectAnalyzeRequest(
        entrypoint="main.py",
        files=[
            ProjectFileInput(
                path="fast.py",
                code=(
                    "def process(items: list):\n"
                    "    return len(items)\n"
                ),
            ),
            ProjectFileInput(
                path="slow.py",
                code=(
                    "def process(items):\n"
                    "    s = 0\n"
                    "    for i in items:\n"
                    "        for j in items:\n"
                    "            s += i + j\n"
                    "    return s\n"
                ),
            ),
            ProjectFileInput(
                path="main.py",
                code=(
                    "import fast as fast_mod\n"
                    "from slow import process as slow_process\n"
                    "def entry(items):\n"
                    "    return fast_mod.process(items) + slow_process(items)\n"
                ),
            ),
        ],
    )

    res = ProjectAnalyzer().analyze_project(req)
    assert res.success is True
    assert res.analysis_status == "COMPLETE"
    assert res.time_complexity == "O(n²)"
    callees = {(e.callee_module, e.callee_name) for e in res.cross_module_edges if e.is_resolved}
    assert ("fast", "process") in callees
    assert ("slow", "process") in callees


def test_circular_imports_are_detected_conservatively():
    req = ProjectAnalyzeRequest(
        files=[
            ProjectFileInput(
                path="a.py",
                code="import b\ndef fa(x):\n    return b.fb(x)\n",
            ),
            ProjectFileInput(
                path="b.py",
                code="import a\ndef fb(x):\n    return x\n",
            ),
        ],
    )
    res = ProjectAnalyzer().analyze_project(req)
    assert res.success is True
    assert res.circular_imports == [["a", "b"]]
    assert res.analysis_status == "PARTIAL"
    assert any("Circular local imports" in lim for lim in res.limitations)


def test_unresolved_external_and_wildcard_imports_remain_explicit():
    req = ProjectAnalyzeRequest(
        files=[
            ProjectFileInput(
                path="helpers.py",
                code="def helper(x):\n    return x\n",
            ),
            ProjectFileInput(
                path="main.py",
                code=(
                    "import numpy as np\n"
                    "from helpers import *\n"
                    "def run(items):\n"
                    "    return np.sum(items)\n"
                ),
            ),
        ],
    )
    res = ProjectAnalyzer().analyze_project(req)
    assert res.success is True
    assert res.analysis_status == "PARTIAL"
    assert any(u["resolution_kind"] == "external" for u in res.unresolved_calls)
    main_mod = next(m for m in res.modules if m.module_name == "main")
    assert "numpy" in main_mod.imported_external_modules
    assert any(u["reason"] == "wildcard_import_ambiguous" for u in main_mod.unresolved_imports)


def test_shadowed_local_parameter_does_not_resolve_to_imported_function():
    req = ProjectAnalyzeRequest(
        files=[
            ProjectFileInput(
                path="helpers.py",
                code="def compute(x):\n    return x\n",
            ),
            ProjectFileInput(
                path="main.py",
                code=(
                    "from helpers import compute\n"
                    "def run(compute, val):\n"
                    "    return compute(val)\n"
                ),
            ),
        ],
    )
    res = ProjectAnalyzer().analyze_project(req)
    assert res.success is True
    assert res.analysis_status == "PARTIAL"
    assert not any(e.is_resolved for e in res.cross_module_edges)


def test_zero_execution_boundary_never_imports_or_executes_submitted_code():
    req = ProjectAnalyzeRequest(
        files=[
            ProjectFileInput(
                path="danger.py",
                code=(
                    "raise RuntimeError('must never execute')\n"
                    "def f(x):\n"
                    "    return x\n"
                ),
            ),
            ProjectFileInput(
                path="caller.py",
                code="from danger import f\ndef g(x):\n    return f(x)\n",
            ),
        ],
    )
    res = ProjectAnalyzer().analyze_project(req)
    assert res.success is True
    assert any(e.is_resolved and e.callee_module == "danger" for e in res.cross_module_edges)


@pytest.mark.parametrize(
    "bad_path",
    [
        "../secret.py",
        "pkg/../../secret.py",
        "/etc/passwd.py",
        "C:\\evil.py",
        "pkg\\mod.py",
        "readme.md",
        "bad-name.py",
        "__init__.py",
        "",
    ],
)
def test_unsafe_or_invalid_paths_are_rejected(bad_path):
    with pytest.raises(ValidationError):
        ProjectFileInput(path=bad_path, code="x = 1\n")


def test_duplicate_paths_duplicate_modules_and_limits_rejected():
    with pytest.raises(ValidationError):
        ProjectAnalyzeRequest(
            files=[
                ProjectFileInput(path="dup.py", code="x = 1\n"),
                ProjectFileInput(path="dup.py", code="x = 2\n"),
            ]
        )

    with pytest.raises(ValidationError):
        ProjectAnalyzeRequest(
            files=[
                ProjectFileInput(path="pkg.py", code="x = 1\n"),
                ProjectFileInput(path="pkg/__init__.py", code="x = 2\n"),
            ]
        )

    with pytest.raises(ValidationError):
        ProjectAnalyzeRequest(
            files=[ProjectFileInput(path=f"m_{i}.py", code="x = 1\n") for i in range(MAX_PROJECT_FILES + 1)]
        )

    with pytest.raises(ValidationError):
        ProjectAnalyzeRequest(
            files=[ProjectFileInput(path="big.py", code="x" * (MAX_PROJECT_TOTAL_BYTES + 1))]
        )

    with pytest.raises(ValidationError):
        ProjectAnalyzeRequest(
            schema_version="99.0.0",
            files=[ProjectFileInput(path="a.py", code="x = 1\n")],
        )


def test_api_analyze_project_and_single_file_backward_compatibility(client):
    project_resp = client.post(
        "/api/analyze/project",
        json={
            "title": "API Project",
            "files": [
                {"path": "lib.py", "code": "def scan(xs):\n    return sum(xs)\n"},
                {"path": "main.py", "code": "from lib import scan\ndef run(xs):\n    return scan(xs)\n"},
            ],
        },
    )
    assert project_resp.status_code == 200
    body = project_resp.json()
    assert body["success"] is True
    assert body["analysis_status"] == "COMPLETE"
    assert body["time_complexity"] == "O(n)"

    bad_path_resp = client.post(
        "/api/analyze/project",
        json={
            "files": [{"path": "../escape.py", "code": "x = 1\n"}],
        },
    )
    assert bad_path_resp.status_code == 422

    single_resp = client.post(
        "/api/analyze",
        json={"code": "def f(n):\n    return n\n"},
    )
    assert single_resp.status_code == 200
    assert single_resp.json()["success"] is True


def test_cross_module_call_inside_loop_multiplies_complexity():
    req = ProjectAnalyzeRequest(
        entrypoint="main.py",
        files=[
            ProjectFileInput(
                path="helpers.py",
                code="def scan(xs):\n    return sum(xs)\n",
            ),
            ProjectFileInput(
                path="main.py",
                code=(
                    "from helpers import scan\n"
                    "def run(items):\n"
                    "    total = 0\n"
                    "    for x in items:\n"
                    "        total += scan(items)\n"
                    "    return total\n"
                ),
            ),
        ],
    )
    res = ProjectAnalyzer().analyze_project(req)
    assert res.success is True
    assert res.analysis_status == "COMPLETE"
    assert res.time_complexity == "O(n²)"


def test_fixed_and_logarithmic_loops_use_proven_iteration_bounds():
    req = ProjectAnalyzeRequest(
        entrypoint="main.py",
        files=[
            ProjectFileInput(
                path="helpers.py",
                code="def scan(xs):\n    return sum(xs)\n",
            ),
            ProjectFileInput(
                path="main.py",
                code=(
                    "from helpers import scan\n"
                    "def fixed_repeat(xs):\n"
                    "    total = 0\n"
                    "    for _ in range(5):\n"
                    "        total += scan(xs)\n"
                    "    return total\n"
                    "def log_repeat(n, xs):\n"
                    "    total = 0\n"
                    "    while n > 1:\n"
                    "        total += scan(xs)\n"
                    "        n //= 2\n"
                    "    return total\n"
                ),
            ),
        ],
    )
    res = ProjectAnalyzer().analyze_project(req)
    assert res.success is True
    assert res.analysis_status == "COMPLETE"
    main_mod = next(m for m in res.modules if m.module_name == "main")
    fa_by_name = {fa["name"]: fa for fa in main_mod.analysis.function_analyses}
    assert fa_by_name["fixed_repeat"]["known_time_complexity"] == "O(n)"
    assert fa_by_name["log_repeat"]["known_time_complexity"] == "O(n log n)"
    assert res.time_complexity == "O(n log n)"


def test_incomplete_module_analysis_propagates_partial_status_and_limitations():
    req = ProjectAnalyzeRequest(
        files=[
            ProjectFileInput(
                path="helpers.py",
                code=(
                    "def dynamic_step(expr):\n"
                    "    return eval(expr)\n"
                ),
            ),
            ProjectFileInput(
                path="main.py",
                code=(
                    "def clean(xs):\n"
                    "    return len(xs)\n"
                ),
            ),
        ],
    )
    res = ProjectAnalyzer().analyze_project(req)
    assert res.success is True
    assert res.analysis_status in ("PARTIAL", "UNSUPPORTED")
    assert res.confidence != "HIGH"
    assert any("[helpers]" in lim for lim in res.limitations)


def _analyze(files, entrypoint=None):
    return ProjectAnalyzer().analyze_project(
        ProjectAnalyzeRequest(
            entrypoint=entrypoint,
            files=[ProjectFileInput(path=p, code=c) for p, c in files],
        )
    )


def _mod(res, name):
    return next(m for m in res.modules if m.module_name == name)


def _funcs(mod):
    return {fa["name"]: fa for fa in mod.analysis.function_analyses}


def _cycle_lims(limitations):
    return [lim for lim in limitations if "Cross-module recursive call cycle detected" in lim]


_MIXED_CYCLE_FILES = [
    (
        "module_a.py",
        "from module_b import recurse_b\n\n"
        "def entry(n):\n"
        "    if n <= 0:\n"
        "        return 0\n"
        "    return helper(n - 1)\n\n"
        "def helper(n):\n"
        "    return recurse_b(n)\n",
    ),
    (
        "module_b.py",
        "from module_a import entry\n\n"
        "def recurse_b(n):\n"
        "    return entry(n - 1)\n",
    ),
]


def test_mixed_local_and_cross_module_recursive_cycle_is_detected():
    """Issue #277: local edge entry -> helper completes a cross-module cycle."""
    res = _analyze(
        [
            (
                "module_a.py",
                _MIXED_CYCLE_FILES[0][1] + "\ndef clean(items):\n    return sum(items)\n",
            ),
            _MIXED_CYCLE_FILES[1],
        ],
        entrypoint="module_a.py",
    )

    assert res.success is True
    assert res.analysis_status == "PARTIAL"
    assert res.confidence == "MEDIUM"
    assert res.time_complexity == "Unknown (contains unresolved operations; known lower bound: O(n))"
    assert res.circular_imports == [["module_a", "module_b"]]
    assert {
        (e.caller_module, e.caller_qualified_name, e.callee_module, e.callee_name)
        for e in res.cross_module_edges
        if e.is_resolved
    } == {
        ("module_a", "helper", "module_b", "recurse_b"),
        ("module_b", "recurse_b", "module_a", "entry"),
    }

    lims = _cycle_lims(res.limitations)
    assert len(lims) == 1
    assert "module_a::entry@3, module_a::helper@8, module_b::recurse_b@3" in lims[0]
    assert "module_a::clean" not in lims[0]

    for name in ("module_a", "module_b"):
        mod = _mod(res, name)
        assert mod.analysis.analysis_status == "PARTIAL"
        assert mod.analysis.analysis_complete is False
        assert _cycle_lims(mod.analysis.limitations)

    fa_a, fa_b = _funcs(_mod(res, "module_a")), _funcs(_mod(res, "module_b"))
    for fa in (fa_a["entry"], fa_a["helper"], fa_b["recurse_b"]):
        assert fa["time_complexity"].startswith("Unknown")
        assert fa["known_time_complexity"] == "O(1)"
    assert fa_a["clean"]["analysis_status"] == "COMPLETE"
    assert fa_a["clean"]["time_complexity"] == "O(n)"


def test_callers_reaching_cross_module_cycle_stay_partial_and_conservative():
    """Callers outside the SCC that reach it must not be promoted to COMPLETE/finite time."""
    res = _analyze(
        [
            (
                "module_a.py",
                _MIXED_CYCLE_FILES[0][1]
                + "\ndef calls_cycle(n):\n    return entry(n)\n"
                + "\ndef local_clean(xs):\n    return sum(xs)\n",
            ),
            _MIXED_CYCLE_FILES[1],
            (
                "caller.py",
                "from module_a import entry\n\n"
                "def wrap(n):\n    return entry(n)\n\n"
                "def top(n):\n    return wrap(n)\n\n"
                "def loop_call(items):\n"
                "    total = 0\n"
                "    for x in items:\n"
                "        total += entry(x)\n"
                "    return total\n",
            ),
            ("clean_mod.py", "def double(x):\n    return x * 2\n"),
        ],
        entrypoint="caller.py",
    )

    assert res.success is True
    assert res.analysis_status == "PARTIAL"
    assert res.time_complexity == "Unknown (contains unresolved operations; known lower bound: O(n))"

    caller_mod = _mod(res, "caller")
    assert caller_mod.analysis.analysis_status == "PARTIAL"
    assert caller_mod.analysis.analysis_complete is False
    assert any("Calls into a cross-module recursive call cycle" in lim for lim in caller_mod.analysis.limitations)
    caller_fa = _funcs(caller_mod)
    assert caller_fa["wrap"]["time_complexity"].startswith("Unknown")
    assert caller_fa["top"]["time_complexity"].startswith("Unknown")
    assert caller_fa["loop_call"]["time_complexity"].startswith("Unknown")
    assert caller_fa["loop_call"]["known_time_complexity"] == "O(n)"

    mod_a_fa = _funcs(_mod(res, "module_a"))
    assert mod_a_fa["calls_cycle"]["time_complexity"].startswith("Unknown")
    assert mod_a_fa["local_clean"]["analysis_status"] == "COMPLETE"
    assert mod_a_fa["local_clean"]["time_complexity"] == "O(n)"

    clean_mod = _mod(res, "clean_mod")
    assert clean_mod.analysis.analysis_status == "COMPLETE"
    assert clean_mod.analysis.analysis_complete is True


def test_cross_module_only_cycle_and_space_lower_bound():
    res = _analyze(
        [
            (
                "module_a.py",
                "from module_b import b\n\ndef a(n):\n    return 0 if n <= 0 else b(n - 1)\n",
            ),
            (
                "module_b.py",
                "from module_a import a\n\ndef b(n):\n    buf = [0] * n\n    return a(n - 1) + sum(buf)\n",
            ),
        ],
        entrypoint="module_a.py",
    )

    assert res.success is True
    assert res.analysis_status == "PARTIAL"
    assert res.confidence == "MEDIUM"
    assert res.time_complexity == "Unknown (contains unresolved operations; known lower bound: O(n))"
    assert res.space_complexity == "O(n)"
    lims = _cycle_lims(res.limitations)
    assert len(lims) == 1
    assert "module_a::a@3, module_b::b@3" in lims[0]
    for name in ("module_a", "module_b"):
        mod = _mod(res, name)
        assert mod.analysis.analysis_status == "PARTIAL"
        assert mod.analysis.analysis_complete is False
        assert _cycle_lims(mod.analysis.limitations)
        for fa in mod.analysis.function_analyses:
            assert fa["time_complexity"].startswith("Unknown")
            assert fa["known_time_complexity"] == "O(n)"
            assert fa["known_space_complexity"] == "O(n)"


@pytest.mark.parametrize(
    "lib_name,lib_code,fn_name,caller_code,expected_fns",
    [
        (
            "helpers",
            "def is_even(n):\n    return True if n == 0 else is_odd(n - 1)\n\n"
            "def is_odd(n):\n    return False if n == 0 else is_even(n - 1)\n",
            "is_even",
            "from helpers import is_even\n\ndef entry(n):\n    return is_even(n)\n",
            ("is_even", "is_odd"),
        ),
        (
            "math_ops",
            "def fact(n):\n    return 1 if n <= 1 else n * fact(n - 1)\n",
            "fact",
            "from math_ops import fact\n\ndef run(n):\n    return fact(n)\n",
            ("fact",),
        ),
    ],
)
def test_local_only_recursion_retains_single_module_behavior(lib_name, lib_code, fn_name, caller_code, expected_fns):
    res = _analyze([(f"{lib_name}.py", lib_code), ("main.py", caller_code)], entrypoint="main.py")
    assert res.success is True
    assert res.analysis_status == "COMPLETE"
    assert res.confidence == "HIGH"
    assert res.time_complexity == "O(n)"
    assert res.space_complexity == "O(n)"
    assert _cycle_lims(res.limitations) == []
    fa = _funcs(_mod(res, lib_name))
    for name in expected_fns:
        assert fa[name]["is_recursive"] is True
        assert fa[name]["time_complexity"] == "O(n)"
        assert fa[name]["space_complexity"] == "O(n)"


def test_acyclic_mixed_and_circular_imports_without_recursion():
    acyclic = _analyze(
        [
            ("lib.py", "def scan(xs):\n    return sum(xs)\n"),
            (
                "main.py",
                "from lib import scan\n\n"
                "def local_double(x):\n    return x * 2\n\n"
                "def entry(xs):\n    return local_double(scan(xs))\n",
            ),
        ],
        entrypoint="main.py",
    )
    assert acyclic.success is True
    assert acyclic.analysis_status == "COMPLETE"
    assert acyclic.confidence == "HIGH"
    assert acyclic.circular_imports == []
    assert _cycle_lims(acyclic.limitations) == []

    circ = _analyze(
        [
            ("a.py", "import b\n\ndef entry(x):\n    return local_step(x)\n\ndef local_step(x):\n    return b.leaf(x)\n"),
            ("b.py", "import a\n\ndef leaf(x):\n    return x + 1\n"),
        ],
        entrypoint="a.py",
    )
    assert circ.circular_imports == [["a", "b"]]
    assert circ.analysis_status == "PARTIAL"
    assert any("Circular local imports detected" in lim for lim in circ.limitations)
    assert _cycle_lims(circ.limitations) == []

    self_imp = _analyze(
        [("module_a.py", "import module_a\n\ndef f(n):\n    return 0 if n <= 0 else module_a.f(n - 1)\n")],
        entrypoint="module_a.py",
    )
    assert self_imp.circular_imports == [["module_a"]]
    assert self_imp.analysis_status == "PARTIAL"
    assert _cycle_lims(self_imp.limitations) == []


def test_identical_function_names_across_modules_do_not_collide():
    acyclic = _analyze(
        [
            ("alpha.py", "from beta import helper\n\ndef work(n):\n    return helper(n)\n"),
            ("beta.py", "def helper(n):\n    return work(n)\n\ndef work(n):\n    return n + 1\n"),
        ],
        entrypoint="alpha.py",
    )
    assert acyclic.analysis_status == "COMPLETE"
    assert acyclic.confidence == "HIGH"
    assert _cycle_lims(acyclic.limitations) == []

    cyclic = _analyze(
        [
            ("alpha.py", "import beta\n\ndef process(n):\n    return helper(n - 1)\n\ndef helper(n):\n    return beta.process(n)\n"),
            ("beta.py", "import alpha\n\ndef process(n):\n    return alpha.process(n - 1)\n"),
        ],
        entrypoint="alpha.py",
    )
    assert cyclic.analysis_status == "PARTIAL"
    lims = _cycle_lims(cyclic.limitations)
    assert len(lims) == 1
    assert "alpha::helper@6, alpha::process@3, beta::process@3" in lims[0]


@pytest.mark.parametrize(
    "module_a_code",
    [
        "from module_b import *\n\ndef entry(n):\n    return 0 if n <= 0 else helper(n - 1)\n\ndef helper(n):\n    return recurse_b(n)\n",
        "from module_b import recurse_b\n\ndef entry(n):\n    return 0 if n <= 0 else helper(n - 1, recurse_b)\n\ndef helper(n, recurse_b):\n    return recurse_b(n)\n",
    ],
)
def test_unresolved_or_ambiguous_calls_never_fabricate_recursive_cycles(module_a_code):
    res = _analyze([("module_a.py", module_a_code), _MIXED_CYCLE_FILES[1]], entrypoint="module_a.py")
    assert res.success is True
    assert res.analysis_status == "PARTIAL"
    assert _cycle_lims(res.limitations) == []
    assert not any(
        e.is_resolved and e.caller_module == "module_a" and e.callee_module == "module_b"
        for e in res.cross_module_edges
    )


def test_multiple_components_and_file_order_determinism():
    files = [
        *_MIXED_CYCLE_FILES,
        ("cross_x.py", "from cross_y import cy\n\ndef cx(n):\n    return cy(n - 1)\n"),
        ("cross_y.py", "from cross_x import cx\n\ndef cy(n):\n    return cx(n - 1)\n"),
        (
            "local_only.py",
            "def even(n):\n    return True if n == 0 else odd(n - 1)\n\n"
            "def odd(n):\n    return False if n == 0 else even(n - 1)\n\n"
            "def fact(n):\n    return 1 if n <= 1 else n * fact(n - 1)\n",
        ),
        ("clean_mod.py", "def double(x):\n    return x * 2\n"),
    ]
    forward = _analyze(files)
    rev = _analyze(list(reversed(files)))
    rotated = _analyze([files[3], files[0], files[5], files[2], files[4], files[1]])

    lims = _cycle_lims(forward.limitations)
    assert len(lims) == 1
    assert "cross_x::cx@3, cross_y::cy@3" in lims[0]
    assert "module_a::entry@3, module_a::helper@8, module_b::recurse_b@3" in lims[0]
    assert "local_only::" not in lims[0]
    assert "clean_mod::" not in lims[0]
    for name in ("clean_mod", "local_only"):
        mod = _mod(forward, name)
        assert mod.analysis.analysis_status == "COMPLETE"
        assert mod.analysis.analysis_complete is True

    for other in (rev, rotated):
        assert other.analysis_status == forward.analysis_status
        assert other.confidence == forward.confidence
        assert other.time_complexity == forward.time_complexity
        assert other.space_complexity == forward.space_complexity
        assert other.circular_imports == forward.circular_imports
        assert _cycle_lims(other.limitations) == lims


def test_deep_local_call_chain_does_not_exhaust_recursion_limit():
    import sys

    chain_len = max(1200, sys.getrecursionlimit() + 100)
    lines = [f"def f{i}(): return f{i + 1}()" for i in range(chain_len)]
    lines.append(f"def f{chain_len}(): return 0")
    res = _analyze(
        [
            ("deep.py", "\n".join(lines) + "\n"),
            ("entry.py", "from deep import f0\n\ndef main():\n    return f0()\n"),
        ],
        entrypoint="entry.py",
    )
    assert res.success is True
    assert _cycle_lims(res.limitations) == []


def _project(files, entrypoint="main.py"):
    return ProjectAnalyzeRequest(
        title="Module scope totals",
        entrypoint=entrypoint,
        files=[ProjectFileInput(path=path, code=code) for path, code in files],
    )


def test_module_only_loop_is_counted_in_project_totals():
    res = ProjectAnalyzer().analyze_project(
        _project([("main.py", "for _ in range(n):\n    pass\n")])
    )
    assert res.success is True
    assert "O(n)" in res.time_complexity


def test_function_only_module_keeps_function_cost():
    res = ProjectAnalyzer().analyze_project(
        _project([("main.py", "def helper():\n    return 1\n")])
    )
    assert res.success is True
    assert "O(1)" in res.time_complexity


def test_module_loop_is_kept_when_helper_function_exists():
    loop_only = ProjectAnalyzer().analyze_project(
        _project([("main.py", "for _ in range(n):\n    pass\n")])
    )
    with_helper = ProjectAnalyzer().analyze_project(
        _project(
            [
                (
                    "main.py",
                    "for _ in range(n):\n    pass\n\ndef helper():\n    return 1\n",
                )
            ]
        )
    )
    assert "O(n)" in loop_only.time_complexity
    assert "O(n)" in with_helper.time_complexity
    main_mod = next(mod for mod in with_helper.modules if mod.path == "main.py")
    assert main_mod.analysis.analysis_scope == "module"
    assert main_mod.analysis.function_analyses


def test_module_call_and_function_costs_are_both_considered():
    res = ProjectAnalyzer().analyze_project(
        _project(
            [
                (
                    "main.py",
                    "def scan(items):\n    for item in items:\n        pass\n\nscan(n)\n",
                )
            ]
        )
    )
    assert res.success is True
    assert "O(n)" in res.time_complexity


def test_entrypoint_aggregation_ignores_other_modules_module_scope():
    res = ProjectAnalyzer().analyze_project(
        _project(
            [
                ("main.py", "def helper():\n    return 1\n"),
                ("other.py", "for _ in range(n):\n    pass\n\ndef other():\n    return 2\n"),
            ],
            entrypoint="main.py",
        )
    )
    assert "O(1)" in res.time_complexity
    assert "O(n)" not in res.time_complexity


def _analyze(files, entrypoint=None):
    return ProjectAnalyzer().analyze_project(
        ProjectAnalyzeRequest(
            entrypoint=entrypoint,
            files=[ProjectFileInput(path=p, code=c) for p, c in files],
        )
    )


def _mod(res, name):
    return next(m for m in res.modules if m.module_name == name)


def _funcs(mod):
    return {fa["name"]: fa for fa in mod.analysis.function_analyses}


def _cycle_lims(limitations):
    return [lim for lim in limitations if "Cross-module recursive call cycle detected" in lim]


_MIXED_CYCLE_FILES = [
    (
        "module_a.py",
        "from module_b import recurse_b\n\n"
        "def entry(n):\n"
        "    if n <= 0:\n"
        "        return 0\n"
        "    return helper(n - 1)\n\n"
        "def helper(n):\n"
        "    return recurse_b(n)\n",
    ),
    (
        "module_b.py",
        "from module_a import entry\n\n"
        "def recurse_b(n):\n"
        "    return entry(n - 1)\n",
    ),
]


def test_mixed_local_and_cross_module_recursive_cycle_is_detected():
    """Issue #277: local edge entry -> helper completes a cross-module cycle."""
    res = _analyze(
        [
            (
                "module_a.py",
                _MIXED_CYCLE_FILES[0][1] + "\ndef clean(items):\n    return sum(items)\n",
            ),
            _MIXED_CYCLE_FILES[1],
        ],
        entrypoint="module_a.py",
    )

    assert res.success is True
    assert res.analysis_status == "PARTIAL"
    assert res.confidence == "MEDIUM"
    assert res.time_complexity == "Unknown (contains unresolved operations; known lower bound: O(n))"
    assert res.circular_imports == [["module_a", "module_b"]]
    assert {
        (e.caller_module, e.caller_qualified_name, e.callee_module, e.callee_name)
        for e in res.cross_module_edges
        if e.is_resolved
    } == {
        ("module_a", "helper", "module_b", "recurse_b"),
        ("module_b", "recurse_b", "module_a", "entry"),
    }

    lims = _cycle_lims(res.limitations)
    assert len(lims) == 1
    assert "module_a::entry@3, module_a::helper@8, module_b::recurse_b@3" in lims[0]
    assert "module_a::clean" not in lims[0]

    for name in ("module_a", "module_b"):
        mod = _mod(res, name)
        assert mod.analysis.analysis_status == "PARTIAL"
        assert mod.analysis.analysis_complete is False
        assert _cycle_lims(mod.analysis.limitations)

    fa_a, fa_b = _funcs(_mod(res, "module_a")), _funcs(_mod(res, "module_b"))
    for fa in (fa_a["entry"], fa_a["helper"], fa_b["recurse_b"]):
        assert fa["time_complexity"].startswith("Unknown")
        assert fa["known_time_complexity"] == "O(1)"
    assert fa_a["clean"]["analysis_status"] == "COMPLETE"
    assert fa_a["clean"]["time_complexity"] == "O(n)"


def test_callers_reaching_cross_module_cycle_stay_partial_and_conservative():
    """Callers outside the SCC that reach it must not be promoted to COMPLETE/finite time."""
    res = _analyze(
        [
            (
                "module_a.py",
                _MIXED_CYCLE_FILES[0][1]
                + "\ndef calls_cycle(n):\n    return entry(n)\n"
                + "\ndef local_clean(xs):\n    return sum(xs)\n",
            ),
            _MIXED_CYCLE_FILES[1],
            (
                "caller.py",
                "from module_a import entry\n\n"
                "def wrap(n):\n    return entry(n)\n\n"
                "def top(n):\n    return wrap(n)\n\n"
                "def loop_call(items):\n"
                "    total = 0\n"
                "    for x in items:\n"
                "        total += entry(x)\n"
                "    return total\n",
            ),
            ("clean_mod.py", "def double(x):\n    return x * 2\n"),
        ],
        entrypoint="caller.py",
    )

    assert res.success is True
    assert res.analysis_status == "PARTIAL"
    assert res.time_complexity == "Unknown (contains unresolved operations; known lower bound: O(n))"

    caller_mod = _mod(res, "caller")
    assert caller_mod.analysis.analysis_status == "PARTIAL"
    assert caller_mod.analysis.analysis_complete is False
    assert any("Calls into a cross-module recursive call cycle" in lim for lim in caller_mod.analysis.limitations)
    caller_fa = _funcs(caller_mod)
    assert caller_fa["wrap"]["time_complexity"].startswith("Unknown")
    assert caller_fa["top"]["time_complexity"].startswith("Unknown")
    assert caller_fa["loop_call"]["time_complexity"].startswith("Unknown")
    assert caller_fa["loop_call"]["known_time_complexity"] == "O(n)"

    mod_a_fa = _funcs(_mod(res, "module_a"))
    assert mod_a_fa["calls_cycle"]["time_complexity"].startswith("Unknown")
    assert mod_a_fa["local_clean"]["analysis_status"] == "COMPLETE"
    assert mod_a_fa["local_clean"]["time_complexity"] == "O(n)"

    clean_mod = _mod(res, "clean_mod")
    assert clean_mod.analysis.analysis_status == "COMPLETE"
    assert clean_mod.analysis.analysis_complete is True


def test_cross_module_only_cycle_and_space_lower_bound():
    res = _analyze(
        [
            (
                "module_a.py",
                "from module_b import b\n\ndef a(n):\n    return 0 if n <= 0 else b(n - 1)\n",
            ),
            (
                "module_b.py",
                "from module_a import a\n\ndef b(n):\n    buf = [0] * n\n    return a(n - 1) + sum(buf)\n",
            ),
        ],
        entrypoint="module_a.py",
    )

    assert res.success is True
    assert res.analysis_status == "PARTIAL"
    assert res.confidence == "MEDIUM"
    assert res.time_complexity == "Unknown (contains unresolved operations; known lower bound: O(n))"
    assert res.space_complexity == "O(n)"
    lims = _cycle_lims(res.limitations)
    assert len(lims) == 1
    assert "module_a::a@3, module_b::b@3" in lims[0]
    for name in ("module_a", "module_b"):
        mod = _mod(res, name)
        assert mod.analysis.analysis_status == "PARTIAL"
        assert mod.analysis.analysis_complete is False
        assert _cycle_lims(mod.analysis.limitations)
        for fa in mod.analysis.function_analyses:
            assert fa["time_complexity"].startswith("Unknown")
            assert fa["known_time_complexity"] == "O(n)"
            assert fa["known_space_complexity"] == "O(n)"


@pytest.mark.parametrize(
    "lib_name,lib_code,fn_name,caller_code,expected_fns",
    [
        (
            "helpers",
            "def is_even(n):\n    return True if n == 0 else is_odd(n - 1)\n\n"
            "def is_odd(n):\n    return False if n == 0 else is_even(n - 1)\n",
            "is_even",
            "from helpers import is_even\n\ndef entry(n):\n    return is_even(n)\n",
            ("is_even", "is_odd"),
        ),
        (
            "math_ops",
            "def fact(n):\n    return 1 if n <= 1 else n * fact(n - 1)\n",
            "fact",
            "from math_ops import fact\n\ndef run(n):\n    return fact(n)\n",
            ("fact",),
        ),
    ],
)
def test_local_only_recursion_retains_single_module_behavior(lib_name, lib_code, fn_name, caller_code, expected_fns):
    res = _analyze([(f"{lib_name}.py", lib_code), ("main.py", caller_code)], entrypoint="main.py")
    assert res.success is True
    assert res.analysis_status == "COMPLETE"
    assert res.confidence == "HIGH"
    assert res.time_complexity == "O(n)"
    assert res.space_complexity == "O(n)"
    assert _cycle_lims(res.limitations) == []
    fa = _funcs(_mod(res, lib_name))
    for name in expected_fns:
        assert fa[name]["is_recursive"] is True
        assert fa[name]["time_complexity"] == "O(n)"
        assert fa[name]["space_complexity"] == "O(n)"


def test_acyclic_mixed_and_circular_imports_without_recursion():
    acyclic = _analyze(
        [
            ("lib.py", "def scan(xs):\n    return sum(xs)\n"),
            (
                "main.py",
                "from lib import scan\n\n"
                "def local_double(x):\n    return x * 2\n\n"
                "def entry(xs):\n    return local_double(scan(xs))\n",
            ),
        ],
        entrypoint="main.py",
    )
    assert acyclic.success is True
    assert acyclic.analysis_status == "COMPLETE"
    assert acyclic.confidence == "HIGH"
    assert acyclic.circular_imports == []
    assert _cycle_lims(acyclic.limitations) == []

    circ = _analyze(
        [
            ("a.py", "import b\n\ndef entry(x):\n    return local_step(x)\n\ndef local_step(x):\n    return b.leaf(x)\n"),
            ("b.py", "import a\n\ndef leaf(x):\n    return x + 1\n"),
        ],
        entrypoint="a.py",
    )
    assert circ.circular_imports == [["a", "b"]]
    assert circ.analysis_status == "PARTIAL"
    assert any("Circular local imports detected" in lim for lim in circ.limitations)
    assert _cycle_lims(circ.limitations) == []

    self_imp = _analyze(
        [("module_a.py", "import module_a\n\ndef f(n):\n    return 0 if n <= 0 else module_a.f(n - 1)\n")],
        entrypoint="module_a.py",
    )
    assert self_imp.circular_imports == [["module_a"]]
    assert self_imp.analysis_status == "PARTIAL"
    assert _cycle_lims(self_imp.limitations) == []


def test_identical_function_names_across_modules_do_not_collide():
    acyclic = _analyze(
        [
            ("alpha.py", "from beta import helper\n\ndef work(n):\n    return helper(n)\n"),
            ("beta.py", "def helper(n):\n    return work(n)\n\ndef work(n):\n    return n + 1\n"),
        ],
        entrypoint="alpha.py",
    )
    assert acyclic.analysis_status == "COMPLETE"
    assert acyclic.confidence == "HIGH"
    assert _cycle_lims(acyclic.limitations) == []

    cyclic = _analyze(
        [
            ("alpha.py", "import beta\n\ndef process(n):\n    return helper(n - 1)\n\ndef helper(n):\n    return beta.process(n)\n"),
            ("beta.py", "import alpha\n\ndef process(n):\n    return alpha.process(n - 1)\n"),
        ],
        entrypoint="alpha.py",
    )
    assert cyclic.analysis_status == "PARTIAL"
    lims = _cycle_lims(cyclic.limitations)
    assert len(lims) == 1
    assert "alpha::helper@6, alpha::process@3, beta::process@3" in lims[0]


@pytest.mark.parametrize(
    "module_a_code",
    [
        "from module_b import *\n\ndef entry(n):\n    return 0 if n <= 0 else helper(n - 1)\n\ndef helper(n):\n    return recurse_b(n)\n",
        "from module_b import recurse_b\n\ndef entry(n):\n    return 0 if n <= 0 else helper(n - 1, recurse_b)\n\ndef helper(n, recurse_b):\n    return recurse_b(n)\n",
    ],
)
def test_unresolved_or_ambiguous_calls_never_fabricate_recursive_cycles(module_a_code):
    res = _analyze([("module_a.py", module_a_code), _MIXED_CYCLE_FILES[1]], entrypoint="module_a.py")
    assert res.success is True
    assert res.analysis_status == "PARTIAL"
    assert _cycle_lims(res.limitations) == []
    assert not any(
        e.is_resolved and e.caller_module == "module_a" and e.callee_module == "module_b"
        for e in res.cross_module_edges
    )


def test_multiple_components_and_file_order_determinism():
    files = [
        *_MIXED_CYCLE_FILES,
        ("cross_x.py", "from cross_y import cy\n\ndef cx(n):\n    return cy(n - 1)\n"),
        ("cross_y.py", "from cross_x import cx\n\ndef cy(n):\n    return cx(n - 1)\n"),
        (
            "local_only.py",
            "def even(n):\n    return True if n == 0 else odd(n - 1)\n\n"
            "def odd(n):\n    return False if n == 0 else even(n - 1)\n\n"
            "def fact(n):\n    return 1 if n <= 1 else n * fact(n - 1)\n",
        ),
        ("clean_mod.py", "def double(x):\n    return x * 2\n"),
    ]
    forward = _analyze(files)
    rev = _analyze(list(reversed(files)))
    rotated = _analyze([files[3], files[0], files[5], files[2], files[4], files[1]])

    lims = _cycle_lims(forward.limitations)
    assert len(lims) == 1
    assert "cross_x::cx@3, cross_y::cy@3" in lims[0]
    assert "module_a::entry@3, module_a::helper@8, module_b::recurse_b@3" in lims[0]
    assert "local_only::" not in lims[0]
    assert "clean_mod::" not in lims[0]
    for name in ("clean_mod", "local_only"):
        mod = _mod(forward, name)
        assert mod.analysis.analysis_status == "COMPLETE"
        assert mod.analysis.analysis_complete is True

    for other in (rev, rotated):
        assert other.analysis_status == forward.analysis_status
        assert other.confidence == forward.confidence
        assert other.time_complexity == forward.time_complexity
        assert other.space_complexity == forward.space_complexity
        assert other.circular_imports == forward.circular_imports
        assert _cycle_lims(other.limitations) == lims


def test_deep_local_call_chain_does_not_exhaust_recursion_limit():
    import sys

    chain_len = max(1200, sys.getrecursionlimit() + 100)
    lines = [f"def f{i}(): return f{i + 1}()" for i in range(chain_len)]
    lines.append(f"def f{chain_len}(): return 0")
    res = _analyze(
        [
            ("deep.py", "\n".join(lines) + "\n"),
            ("entry.py", "from deep import f0\n\ndef main():\n    return f0()\n"),
        ],
        entrypoint="entry.py",
    )
    assert res.success is True
    assert _cycle_lims(res.limitations) == []

def test_imported_class_dispatch_composes_inherited_method_cost():
    result = ProjectAnalyzer().analyze_project(_project([
        ("pkg/__init__.py", "from .workers import Worker as Public\n"),
        ("pkg/workers.py", """
class Base:
    def scan(self, items):
        for item in items:
            pass

class Worker(Base):
    @classmethod
    def build(cls):
        pass

    @staticmethod
    def ready():
        return True

class Other:
    def scan(self, items):
        pass
"""),
        ("main.py", """
from pkg import Public as W
import pkg.workers as workers
import pkg

def run(items):
    worker = W()
    W.build()
    pkg.Public.build()
    workers.Worker.ready()
    workers.Other().scan(items)
    for item in items:
        worker.scan(items)
"""),
    ]))
    assert result.success
    assert not result.unresolved_calls
    assert result.time_complexity == "O(n²)"
    assert len(result.cross_module_edges) == 5
    assert {(e.callee_module, e.callee_name) for e in result.cross_module_edges} == {
        ("pkg.workers", "Base.scan"), ("pkg.workers", "Worker.build"),
        ("pkg.workers", "Worker.ready"), ("pkg.workers", "Other.scan"),
    }


def test_imported_class_constructor_and_override_are_never_executed():
    result = ProjectAnalyzer().analyze_project(_project([
        ("workers.py", """
raise RuntimeError("never import submitted code")
class Base:
    def run(self): pass
class Worker(Base):
    def __init__(self, value): self.value = value
    def run(self): return self.value
"""),
        ("main.py", "import workers\nw = workers.Worker(1)\nw.run()\n"),
    ]))
    assert result.success
    assert {e.callee_name for e in result.cross_module_edges if e.is_resolved} == {
        "Worker.__init__", "Worker.run",
    }


@pytest.mark.parametrize("body", [
    "def f(w): return w.run()",
    "def f(W): return W().run()",
    "def f(): return W.run()",
    "def f(items): return [W().run() for W in items]",
    "def f():\n    w = W()\n    setattr(w, 'run', other)\n    w.run()",
    "def f():\n    w = W()\n    w = other\n    w.run()",
    "def f(flag):\n    if flag: w = W()\n    w.run()",
    "def f():\n    w.run()\n    w = W()",
    "def f():\n    w = W()\n    w.run = other\n    w.run()",
    "from other import Worker as W\nW().run()",
    "from other import *\nW().run()",
    "def f(): return getattr(W(), 'run')()",
])
def test_imported_method_requires_proven_receiver(body):
    code = "class Worker:\n    def run(self): pass\n"
    result = ProjectAnalyzer().analyze_project(_project([
        ("workers.py", code), ("other.py", code),
        ("main.py", "from workers import Worker as W\n" + body + "\n"),
    ]))
    assert result.success and result.unresolved_calls
    assert not any(e.is_resolved and e.callee_name.endswith(".run") for e in result.cross_module_edges)


@pytest.mark.parametrize("declaration", [
    "class Worker(Unknown):\n    def run(self): pass",
    "class Worker:\n    @property\n    def run(self): pass",
    "class Worker:\n    def __new__(cls): return other\n    def run(self): pass",
    "class Worker:\n    def __getattribute__(self, key): pass\n    def run(self): pass",
    "class Worker:\n    def run(self): pass\n    def run(self): pass",
])
def test_imported_method_rejects_dynamic_dispatch(declaration):
    result = ProjectAnalyzer().analyze_project(_project([
        ("workers.py", declaration + "\n"),
        ("main.py", "from workers import Worker\nWorker().run()\n"),
    ]))
    assert result.success and result.unresolved_calls
    assert not any(e.is_resolved and e.callee_name.endswith(".run") for e in result.cross_module_edges)

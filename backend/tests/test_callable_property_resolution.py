"""Two-stage resolution of calls through statically proven callable property values (issue #328).

Covers:
1. Properties returning a local/module function or bound method.
2. Getter and callable costs each appearing once in evaluation order.
3. Overrides, mutation, ambiguous/path-dependent returns, and dynamic factories staying unresolved.
4. Returned lambdas only where scope/captures are proven.
5. No unsupported recursive recurrence inferred from the callable.
6. AST immutability and zero execution.
"""
import ast
import textwrap

import pytest

from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.call_graph import CallGraph
from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.function_index import FunctionIndex


def _tree(code: str) -> ast.Module:
    tree, err = SafeASTParser().parse_code(textwrap.dedent(code))
    assert err is None
    return tree


def _build(code: str):
    tree = _tree(code)
    index = FunctionIndex.from_ast(tree)
    return tree, index, CallGraph(index)


def _analysis(code: str, name: str = "probe"):
    res = ComplexityAnalyzer().analyze(_tree(code))
    return res, next(f for f in res.function_analyses if f["name"] == name)


def _sites_for(index: FunctionIndex, graph: CallGraph, caller: str = "probe"):
    cid = next(f.func_id for f in index.functions.values() if f.qualified_name == caller)
    return [s for s in graph.call_sites if s.caller_id == cid]


# ------------------------------------------------------------------ 1. Local function & bound method
def test_property_returning_module_function_resolves_both_stages():
    code = """
def work(xs):
    for x in xs:
        pass

class Box:
    @property
    def callback(self):
        return work

def probe(box: Box, xs):
    return box.callback(xs)
"""
    _, index, graph = _build(code)
    sites = _sites_for(index, graph)
    assert len(sites) == 2
    assert [index.functions[s.callee_id].qualified_name for s in sites] == [
        "Box.callback",
        "work",
    ]
    assert sites[0].property_access == "getter"
    assert sites[1].property_access is None
    assert sites[1].via_property_callable is True

    res, fa = _analysis(code)
    assert res.analysis_status == "COMPLETE"
    assert fa["time_complexity"] == "O(n)"


def test_property_returning_nested_local_function_resolves():
    code = """
class Box:
    @property
    def callback(self):
        def inner(xs):
            return sum(xs)
        return inner

def probe(box: Box, xs):
    return box.callback(xs)
"""
    _, index, graph = _build(code)
    sites = _sites_for(index, graph)
    assert [index.functions[s.callee_id].qualified_name for s in sites] == [
        "Box.callback",
        "Box.callback.inner",
    ]
    res, fa = _analysis(code)
    assert res.analysis_status == "COMPLETE"
    assert fa["time_complexity"] == "O(n)"


def test_property_returning_bound_method_resolves():
    code = """
class Box:
    def _run(self, xs):
        for x in xs:
            for y in xs:
                pass

    @property
    def callback(self):
        return self._run

def probe(box: Box, xs):
    return box.callback(xs)
"""
    _, index, graph = _build(code)
    sites = _sites_for(index, graph)
    assert [index.functions[s.callee_id].qualified_name for s in sites] == [
        "Box.callback",
        "Box._run",
    ]
    res, fa = _analysis(code)
    assert res.analysis_status == "COMPLETE"
    assert fa["time_complexity"] == "O(n²)"


def test_property_returning_staticmethod_and_classmethod_resolves():
    code = """
class Helper:
    @staticmethod
    def s_work(xs):
        return sum(xs)

    @classmethod
    def c_work(cls, xs):
        return sorted(xs)

class Box:
    @property
    def s_cb(self):
        return Helper.s_work

    @property
    def c_cb(self):
        return Helper.c_work

def probe(box: Box, xs):
    return box.s_cb(xs) + len(box.c_cb(xs))
"""
    _, index, graph = _build(code)
    sites = _sites_for(index, graph)
    resolved_names = [index.functions[s.callee_id].qualified_name for s in sites if s.is_resolved]
    assert resolved_names == ["Box.s_cb", "Helper.s_work", "Box.c_cb", "Helper.c_work"]


# ------------------------------------------------------------------ 2. Costs appear once & evaluation order
def test_getter_and_callable_costs_each_appear_once_and_scale_in_loops():
    code = """
def work(xs):
    for x in xs:
        pass

class Box:
    @property
    def callback(self):
        for item in self.items:
            pass
        return work

def seq_probe(box: Box, xs):
    return box.callback(xs)

def loop_probe(box: Box, xs, n):
    for i in range(n):
        box.callback(xs)
"""
    _, index, graph = _build(code)
    seq_sites = _sites_for(index, graph, "seq_probe")
    assert [index.functions[s.callee_id].qualified_name for s in seq_sites] == [
        "Box.callback",
        "work",
    ]

    res = ComplexityAnalyzer().analyze(_tree(code))
    by_name = {f["name"]: f for f in res.function_analyses}
    assert by_name["seq_probe"]["time_complexity"] == "O(n)"
    assert by_name["loop_probe"]["time_complexity"] == "O(n*m)"
    assert res.analysis_status == "COMPLETE"

    # Evidence records appear in evaluation order: getter before callable, once each.
    seq_ev = [e for e in res.cost_evidence if e.scope_name == "seq_probe" and e.operation_kind == "call"]
    assert [e.operation for e in seq_ev] == ["callback", "work"]


# ------------------------------------------------------------------ 3. Overrides, mutation, ambiguous, dynamic
@pytest.mark.parametrize(
    "extra,caller_body",
    [
        ("class Child(Box):\n    @property\n    def callback(self):\n        return other", "box.callback(xs)"),
        ("class Child(Box):\n    def _run(self, xs):\n        return 1", "box.callback(xs)"),
        ("Box.callback = lambda self: other", "box.callback(xs)"),
        ("Box._run = other", "box.callback(xs)"),
        ("def touch(b):\n    b._run = other", "box.callback(xs)"),
        ("work = other", "box.work_cb(xs)"),
    ],
    ids=[
        "override-property",
        "override-bound-method",
        "patched-property",
        "patched-method",
        "instance-attr-shadows-method",
        "rebound-module-function",
    ],
)
def test_overrides_and_mutations_stay_unresolved(extra, caller_body):
    code = f"""
def work(xs):
    return sum(xs)

def other(xs):
    return 1

class Box:
    def _run(self, xs):
        return sum(xs)

    @property
    def callback(self):
        return self._run

    @property
    def work_cb(self):
        return work

{extra}

def probe(box: Box, xs):
    return {caller_body}
"""
    res, fa = _analysis(code)
    assert fa["analysis_status"] == "PARTIAL"
    assert fa["time_complexity"].startswith("Unknown")
    assert res.analysis_status == "PARTIAL"


@pytest.mark.parametrize(
    "getter_body",
    [
        "if self.flag:\n            return work\n        return other",
        "if self.flag:\n            return work",
        "for _ in self.items:\n            return work",
        "return make_callback()",
        "return self._cb",
        "return work if self.flag else other",
    ],
    ids=[
        "ambiguous-branches",
        "missing-else-return",
        "loop-may-not-return",
        "dynamic-factory",
        "instance-attribute-callable",
        "ternary-return",
    ],
)
def test_ambiguous_returns_and_dynamic_factories_stay_unresolved(getter_body):
    code = f"""
def work(xs):
    return sum(xs)

def other(xs):
    return 1

class Box:
    @property
    def callback(self):
        {getter_body}

def probe(box: Box, xs):
    return box.callback(xs)
"""
    res, fa = _analysis(code)
    assert fa["analysis_status"] == "PARTIAL"
    assert fa["time_complexity"].startswith("Unknown")
    assert res.call_graph_complete is False


# ------------------------------------------------------------------ 4. Returned lambdas & captures
def test_returned_lambda_with_proven_captures_resolves():
    code = """
def helper(xs):
    for x in xs:
        pass

class Box:
    def _work(self, xs):
        for x in xs:
            pass

    @property
    def sum_cb(self):
        return lambda xs: sum(xs)

    @property
    def helper_cb(self):
        return lambda xs: helper(xs)

    @property
    def self_cb(self):
        return lambda xs: self._work(xs)

def probe_sum(box: Box, xs):
    return box.sum_cb(xs)

def probe_helper(box: Box, xs):
    helper = 99
    return box.helper_cb(xs)

def probe_self(box: Box, xs):
    return box.self_cb(xs)
"""
    res = ComplexityAnalyzer().analyze(_tree(code))
    by_name = {f["name"]: f for f in res.function_analyses}
    assert by_name["probe_sum"]["time_complexity"] == "O(n)"
    assert by_name["probe_sum"]["analysis_status"] == "COMPLETE"
    assert by_name["probe_helper"]["time_complexity"] == "O(n)"
    assert by_name["probe_helper"]["analysis_status"] == "COMPLETE"
    assert by_name["probe_self"]["time_complexity"] == "O(n)"
    assert by_name["probe_self"]["analysis_status"] == "COMPLETE"
    assert res.analysis_status == "COMPLETE"


def test_returned_lambda_with_unproven_closure_capture_stays_unresolved():
    code = """
def cb(x):
    return 1

def make_box(cb):
    class Box:
        @property
        def fn(self):
            return lambda x: cb(x)
    return Box()

def probe(x):
    b = make_box(lambda y: y)
    return b.fn(x)
"""
    _, index, graph = _build(code)
    cb_func = next(f for f in index.functions.values() if f.qualified_name == "cb")
    probe_id = next(f.func_id for f in index.functions.values() if f.qualified_name == "probe")
    assert cb_func.func_id not in graph.adj_list[probe_id]
    res = ComplexityAnalyzer().analyze(_tree(code))
    assert res.analysis_status == "PARTIAL"


# ------------------------------------------------------------------ 5. No unsupported recursive recurrence
def test_direct_and_mutual_recursion_through_callable_property_stay_unresolved():
    direct_code = """
class Box:
    @property
    def callback(self):
        return self.step

    def step(self, n):
        if n <= 0:
            return 0
        return self.callback(n - 1)
"""
    res_direct, fa_direct = _analysis(direct_code, "step")
    assert fa_direct["analysis_status"] != "COMPLETE"
    assert fa_direct["time_complexity"].startswith("Unknown")
    assert res_direct.analysis_status != "COMPLETE"

    mutual_code = """
class Box:
    @property
    def callback(self):
        return self.b

    def a(self, n):
        if n <= 0:
            return 0
        return self.callback(n - 1)

    def b(self, n):
        if n <= 0:
            return 0
        return self.a(n - 1)
"""
    res_mutual, fa_a = _analysis(mutual_code, "a")
    assert fa_a["analysis_status"] == "UNSUPPORTED"
    fa_b = next(f for f in res_mutual.function_analyses if f["name"] == "b")
    assert fa_b["analysis_status"] == "UNSUPPORTED"


# ------------------------------------------------------------------ 6. AST immutability & zero execution
def test_ast_immutability_and_zero_execution(tmp_path):
    marker = tmp_path / "executed"
    code = f"""
open({str(marker)!r}, "w")

def work(xs):
    open({str(marker)!r}, "w")
    return sum(xs)

class Box:
    @property
    def cb(self):
        open({str(marker)!r}, "w")
        return work

    @property
    def lam(self):
        return lambda xs: open({str(marker)!r}, "w")

def probe(box: Box, xs):
    box.cb(xs)
    box.lam(xs)
"""
    tree = _tree(code)
    before = ast.dump(tree)
    ComplexityAnalyzer().analyze(tree)
    after = ast.dump(tree)
    assert before == after
    assert not marker.exists()

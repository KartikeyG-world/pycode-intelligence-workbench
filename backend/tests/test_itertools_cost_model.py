"""Regression tests for provenance-gated itertools cost modeling (#293)."""

import ast
import textwrap

import pytest

from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.itertools_cost_model import estimate_itertools_call


def analyze(source: str):
    tree, error = SafeASTParser().parse_code(textwrap.dedent(source))
    assert error is None
    result = ComplexityAnalyzer().analyze(tree)
    return next(row for row in result.function_analyses if row["name"] == "run")


def _call_node(expr: str) -> ast.Call:
    node = ast.parse(expr, mode="eval").body
    assert isinstance(node, ast.Call)
    return node


def test_cardinality_formulas_for_supported_itertools_operations():
    assert estimate_itertools_call("itertools.chain", _call_node("chain([1, 2], (3, 4, 5))")).yielded_cardinality == 5
    assert estimate_itertools_call("itertools.product", _call_node("product([1, 2], [3, 4, 5])")).yielded_cardinality == 6
    assert estimate_itertools_call("itertools.product", _call_node("product([1, 2], repeat=3)")).yielded_cardinality == 8
    assert estimate_itertools_call("itertools.combinations", _call_node("combinations([1, 2, 3, 4], 2)")).yielded_cardinality == 6
    assert estimate_itertools_call("itertools.permutations", _call_node("permutations([1, 2, 3, 4], 2)")).yielded_cardinality == 12
    assert estimate_itertools_call("itertools.islice", _call_node("islice(items, 5)")).yielded_cardinality == 5
    assert estimate_itertools_call("itertools.islice", _call_node("islice(items, 1, 7, 2)")).yielded_cardinality == 3
    assert estimate_itertools_call("itertools.repeat", _call_node("repeat('x', 4)")).yielded_cardinality == 4
    assert estimate_itertools_call("itertools.accumulate", _call_node("accumulate([1, 2, 3], initial=0)")).yielded_cardinality == 4


def test_unbounded_repeat_leaves_materialization_unresolved():
    est = estimate_itertools_call("itertools.repeat", _call_node("repeat('x')"), is_materialized=True)
    assert est is not None
    assert est.construction_time.big_o == "O(1)"
    assert est.yielded_cardinality is None
    assert est.materialization_time is None


@pytest.mark.parametrize(
    ("expr", "expected_snippet"),
    [
        ("itertools.chain(a, b)", "lazy construction"),
        ("itertools.product(a, b)", "lazy construction"),
        ("itertools.combinations(a, 2)", "lazy construction"),
        ("itertools.permutations(a, 2)", "lazy construction"),
        ("itertools.islice(a, 5)", "lazy construction"),
        ("itertools.repeat(1, 3)", "lazy construction"),
        ("itertools.accumulate(a)", "lazy construction"),
    ],
)
def test_lazy_itertools_construction_is_constant_time(expr, expected_snippet):
    row = analyze(f"""
        import itertools
        def run(a: list[int], b: list[int]):
            return {expr}
    """)
    assert row["time_complexity"] == "O(1)"
    assert row["unresolved_costs"] == []
    assert any("itertools." in p and expected_snippet in p for p in row["patterns"])


def test_from_import_alias_and_lazy_vs_materialized_product():
    row = analyze("""
        def run(a: list[int], b: list[int]):
            from itertools import product as prod
            return list(prod(a, b))
    """)
    assert any("itertools.product: materialized in O(n²)" in p for p in row["patterns"])
    assert row["unresolved_costs"] == []


@pytest.mark.parametrize("source", [
    """
    import itertools
    def run(a, fn):
        return itertools.accumulate(a, func=fn)
    """,
    """
    import itertools
    def run(items):
        return itertools.chain(*items)
    """,
    """
    from itertools import repeat
    def run(x, n):
        return repeat(x, n)
    """,
    """
    import itertools
    def run(a, b):
        eval("1")
        return itertools.chain(a, b)
    """,
])
def test_unsupported_or_opaque_itertools_calls_stay_unresolved(source):
    row = analyze(source)
    assert row["time_complexity"].startswith("Unknown") or row["unresolved_costs"] or row["unresolved_calls"]


def test_for_loop_over_product_composes_quadratic_complexity():
    row = analyze("""
    import itertools
    def run(a, b):
        total = 0
        for x, y in itertools.product(a, b):
            total += 1
        return total
    """)
    assert row["time_complexity"] in ("O(n^2)", "O(n²)")
    assert any("for-loop consumes itertools.product" in p for p in row["patterns"])


def test_for_loop_over_chain_composes_linear_complexity():
    row = analyze("""
    import itertools
    def run(a, b):
        total = 0
        for item in itertools.chain(a, b):
            total += 1
        return total
    """)
    assert row["time_complexity"] == "O(n)"
    assert any("for-loop consumes itertools.chain" in p for p in row["patterns"])


def test_for_loop_over_finite_repeat_composes_constant_complexity():
    row = analyze("""
    import itertools
    def run(x):
        total = 0
        for item in itertools.repeat(x, 5):
            total += 1
        return total
    """)
    assert row["time_complexity"] == "O(1)"
    assert any("for-loop consumes itertools.repeat" in p for p in row["patterns"])


def test_for_loop_over_unbounded_repeat_stays_unresolved():
    row = analyze("""
    import itertools
    def run(x):
        total = 0
        for item in itertools.repeat(x):
            total += 1
        return total
    """)
    assert row["time_complexity"].startswith("Unknown")
    assert row["unresolved_costs"]


def test_shadowed_materializer_is_not_treated_as_builtin_list():
    row = analyze("""
    import itertools
    def list(seq):
        return seq
    def run(a, b):
        return list(itertools.product(a, b))
    """)
    assert not any("itertools.product: materialized" in p for p in row["patterns"])

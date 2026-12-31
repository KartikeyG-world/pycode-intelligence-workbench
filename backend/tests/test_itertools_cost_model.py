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
        ("itertools.chain(a, b)", "O(1) lazy construction"),
        ("itertools.islice(a, 5)", "O(1) lazy construction"),
        ("itertools.repeat(1, 3)", "O(1) lazy construction"),
        ("itertools.accumulate(a)", "O(1) lazy construction"),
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


@pytest.mark.parametrize(
    "expr",
    [
        "itertools.product(a, b)",
        "itertools.combinations(a, 2)",
        "itertools.permutations(a, 2)",
        "itertools.combinations(a, 0)",
        "itertools.product(a, repeat=0)",
    ],
)
def test_input_pooling_itertools_construction_charges_linear_time_and_space(expr):
    row = analyze(f"""
        import itertools
        def run(a: list[int], b: list[int]):
            return {expr}
    """)
    assert row["time_complexity"] == "O(n)"
    assert row["unresolved_costs"] == []
    assert any("O(n) input-pooling construction, O(n) auxiliary space" in p for p in row["patterns"])


def test_constant_output_combinatorial_materialization_still_pays_pooling_cost():
    row = analyze("""
        import itertools
        def run(a: list[int]):
            return list(itertools.combinations(a, 0))
    """)
    assert row["time_complexity"] == "O(n)"
    assert any("O(n) construction, O(n) auxiliary space" in p for p in row["patterns"])


def test_dynamic_or_unannotated_sources_are_not_assumed_finite():
    assert estimate_itertools_call("itertools.chain", _call_node("chain(a, b)")) is None
    assert estimate_itertools_call("itertools.product", _call_node("product(obj.items, arr[0])")) is None
    assert estimate_itertools_call("itertools.combinations", _call_node("combinations(stream, 2)")) is None
    assert estimate_itertools_call("itertools.accumulate", _call_node("accumulate(gen)")) is None

    row_loop = analyze("""
        import itertools
        def run(a, b):
            total = 0
            for x, y in itertools.product(a, b):
                total += 1
            return total
    """)
    assert row_loop["unresolved_costs"]
    assert row_loop["time_complexity"].startswith("Unknown")

    row_mat = analyze("""
        import itertools
        def run(a, b):
            return list(itertools.chain(a, b))
    """)
    assert row_mat["unresolved_costs"] or row_mat["time_complexity"].startswith("Unknown")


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
    def run(a: list[int], b: list[int]):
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
    def run(a: list[int], b: list[int]):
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


def test_uncalled_nested_helper_itertools_loop_does_not_leak_to_enclosing_function():
    row = analyze("""
    import itertools
    def run(a: list[int], b: list[int]):
        def unused_helper():
            total = 0
            for x, y in itertools.product(a, b):
                total += 1
            return total
        return 0
    """)
    assert row["time_complexity"] == "O(1)"
    assert not any("for-loop consumes itertools.product" in p for p in row["patterns"])


def test_shadowed_materializer_is_not_treated_as_builtin_list():
    row = analyze("""
    import itertools
    def list(seq):
        return seq
    def run(a: list[int], b: list[int]):
        return list(itertools.product(a, b))
    """)
    assert not any("itertools.product: materialized" in p for p in row["patterns"])


def test_product_outer_loop_propagates_to_nested_loop_cubic():
    row = analyze("""
    import itertools
    def run(a: list[int], b: list[int], rows: list[int]):
        total = 0
        for pair in itertools.product(a, b):
            for row in rows:
                total += 1
        return total
    """)
    assert "n^3" in row["time_complexity"] or "n³" in row["time_complexity"], row["time_complexity"]


def test_product_loop_propagates_to_linear_helper_call():
    row = analyze("""
    import itertools
    def scan(items: list[int]):
        total = 0
        for x in items:
            total += x
        return total
    def run(a: list[int], b: list[int], items: list[int]):
        total = 0
        for pair in itertools.product(a, b):
            total += scan(items)
        return total
    """)
    assert "n^3" in row["time_complexity"] or "n³" in row["time_complexity"], row["time_complexity"]


def test_unbounded_itertools_outer_loop_with_nested_loop_stays_partial():
    row = analyze("""
    import itertools
    def run(rows: list[int]):
        total = 0
        for i in itertools.count():
            for row in rows:
                total += 1
        return total
    """)
    assert row["unresolved_costs"]
    assert row.get("analysis_status") == "PARTIAL" or not row.get("cost_model_complete", True)

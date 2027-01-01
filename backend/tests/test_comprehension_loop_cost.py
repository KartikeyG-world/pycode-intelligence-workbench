"""Regression tests: comprehensions repeated by enclosing loops (#163).

The composer combined loop cost and comprehension cost with ``dominant_of``,
so a comprehension evaluated once per iteration was charged only once. It must
cost what the equivalent nested ``for`` loops would, while peak space must not
grow with the number of times a temporary list is rebuilt.
"""

import ast
import textwrap

import pytest

from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.complexity_analyzer import ComplexityAnalyzer


def _analyze(source: str, name: str = "f"):
    tree, error = SafeASTParser().parse_code(textwrap.dedent(source))
    assert error is None
    before = ast.dump(tree)
    result = ComplexityAnalyzer().analyze(tree)
    assert ast.dump(tree) == before
    return next(item for item in result.function_analyses if item["name"] == name)


def _costs(source: str, name: str = "f"):
    item = _analyze(source, name)
    return item["time_complexity"], item["space_complexity"]


ISSUE_SOURCE = """
def one_loop(n):
    for i in range(n):
        x = [j for j in range(n)]

def two_loops(n):
    for i in range(n):
        for k in range(n):
            x = [j for j in range(n)]
"""


@pytest.mark.parametrize("name,time", [("one_loop", "O(n²)"), ("two_loops", "O(n³)")])
def test_issue_reproduction(name, time):
    item = _analyze(ISSUE_SOURCE, name)
    assert (item["time_complexity"], item["space_complexity"]) == (time, "O(n)")
    assert item["known_time_complexity"] == time
    assert (item["confidence"], item["analysis_status"]) == ("HIGH", "COMPLETE")
    assert item["unresolved_costs"] == []


@pytest.mark.parametrize("comprehension", [
    "[j for j in range(n)]",
    "{j for j in range(n)}",
    "{j: j for j in range(n)}",
    "[j for j in range(n) if j % 2]",
])
def test_every_eager_comprehension_kind_is_repeated(comprehension):
    assert _costs(f"""
        def f(n):
            for i in range(n):
                x = {comprehension}
    """) == ("O(n²)", "O(n)")


def test_three_enclosing_loops():
    assert _costs("""
        def f(n):
            for a in range(n):
                for b in range(n):
                    for c in range(n):
                        x = [j for j in range(n)]
    """) == ("O(n^4)", "O(n)")


def test_several_comprehensions_in_one_body_add_instead_of_multiplying():
    assert _costs("""
        def f(n):
            for i in range(n):
                x = [j for j in range(n)]
                y = {j for j in range(n)}
    """) == ("O(n²)", "O(n)")


def test_sequential_loops_do_not_multiply_each_other():
    assert _costs("""
        def f(n):
            for i in range(n):
                x = [j for j in range(n)]
            for i in range(n):
                y = [j for j in range(n)]
    """) == ("O(n²)", "O(n)")


@pytest.mark.parametrize("loop,comprehension", [
    ("range(n)", "range(n)"),
    ("range(n)", "range(m)"),
    ("range(m + 1)", "range(n)"),
    ("range(m + 1)", "range(m + 1)"),
    ("range(n * n)", "range(m)"),
    ("range(5)", "range(n)"),
    ("range(n)", "range(5)"),
    ("range(n)", "range(i)"),
    ("range(n)", "range(n - i)"),
    ("range(n)", "range(i * i)"),
])
def test_cost_matches_equivalent_nested_loop(loop, comprehension):
    repeated = _costs(f"""
        def f(n, m):
            for i in {loop}:
                x = [j for j in {comprehension}]
    """)[0]
    nested = _costs(f"""
        def f(n, m):
            for i in {loop}:
                for j in {comprehension}:
                    pass
    """)[0]
    assert repeated == nested


def test_no_factor_is_lost_when_loops_and_clauses_share_several_variables():
    repeated = _costs("""
        def f(n, m):
            for a in range(n):
                for b in range(m):
                    x = [0 for c in range(n) for d in range(m)]
    """)[0]
    nested = _costs("""
        def f(n, m):
            for a in range(n):
                for b in range(m):
                    for c in range(n):
                        for d in range(m):
                            pass
    """)[0]
    assert repeated == nested == "O(n²*m²)"


@pytest.mark.parametrize("loop,comprehension,time", [
    ("range(n)", "range(m)", "O(n*m)"),
    ("range(m + 1)", "range(m + 1)", "O(m²)"),
    ("range(5)", "range(n)", "O(n)"),
    ("range(n)", "range(5)", "O(n)"),
    ("range(n)", "(n, m)", "O(n)"),
    ("range(5)", "range(5)", "O(1)"),
])
def test_symbolic_and_constant_bounds(loop, comprehension, time):
    assert _costs(f"""
        def f(n, m):
            for i in {loop}:
                x = [j for j in {comprehension}]
    """)[0] == time


def test_logarithmic_loop():
    assert _costs("""
        def f(n, items):
            while n > 0:
                x = [item for item in items]
                n //= 2
    """) == ("O(n log n)", "O(n)")


def test_unproven_comprehension_bound_keeps_the_linear_model():
    item = _analyze("""
        def f(n):
            for i in range(n):
                x = [j for j in range(n // 2)]
    """)
    assert item["time_complexity"] == "O(n²)"
    assert (item["confidence"], item["analysis_status"]) == ("HIGH", "COMPLETE")


def test_unknown_enclosing_bound_stays_unknown_and_keeps_the_known_part():
    item = _analyze("""
        def f(n):
            for i in range(n):
                for k in range(n // 2):
                    x = [j for j in range(n)]
    """)
    assert item["time_complexity"].startswith("Unknown")
    assert item["known_time_complexity"] == "O(n²)"
    assert item["space_complexity"] == "O(n)"
    assert (item["confidence"], item["analysis_status"]) == ("MEDIUM", "PARTIAL")


def test_unknown_async_loop_stays_unknown():
    item = _analyze("""
        async def f(stream, n):
            async for i in stream:
                x = [j for j in range(n)]
    """)
    assert item["time_complexity"].startswith("Unknown")
    assert item["known_time_complexity"] == "O(n)"
    assert item["analysis_status"] == "PARTIAL"


def test_only_expressions_the_loop_repeats_are_multiplied():
    """An iterable and an ``else`` block run once; a ``while`` test repeats."""
    assert _costs("""
        def f(n):
            for i in [j for j in range(n)]:
                pass
            else:
                x = [j for j in range(n)]
            y = [j for j in range(n)]
    """)[0] == "O(n)"
    assert _costs("""
        def f(n, items):
            while [item for item in items]:
                n -= 1
    """)[0] == "O(n²)"


@pytest.mark.parametrize("comprehension,time,space", [
    # Nested comprehension: the inner one repeats for every outer element.
    ("[[j for j in range(n)] for k in range(n)]", "O(n³)", "O(n²)"),
    # Several clauses are several nested loops.
    ("[j for j in range(n) for k in range(n)]", "O(n³)", "O(n)"),
    # Element that allocates a row.
    ("[[0] * n for k in range(n)]", "O(n³)", "O(n²)"),
    ("[[0] * n for k in range(3)]", "O(n²)", "O(n)"),
    # The first iterable of a comprehension runs once per evaluation.
    ("[y for y in [j for j in range(n)]]", "O(n²)", "O(n)"),
    # A temporary consumed immediately.
    ("sum([j for j in range(n)])", "O(n²)", "O(n)"),
])
def test_comprehension_structure_inside_a_loop(comprehension, time, space):
    assert _costs(f"""
        def f(n):
            for i in range(n):
                x = {comprehension}
    """) == (time, space)


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_repetition_does_not_increase_peak_space(depth):
    lines = ["def f(n):"]
    lines += [f"{'    ' * (level + 1)}for v{level} in range(n):" for level in range(depth)]
    lines.append(f"{'    ' * (depth + 1)}x = [j for j in range(n)]")
    assert _costs("\n".join(lines))[1] == "O(n)"


def test_accumulated_helper_results_keep_their_space():
    source = """
        def build(n):
            return [j for j in range(n)]

        def f(n):
            rows = []
            for i in range(n):
                rows.append(build(n))
            return rows

        def overwrite(n):
            for i in range(n):
                row = build(n)
    """
    assert _costs(source) == ("O(n²)", "O(n²)")
    assert _costs(source, "overwrite") == ("O(n²)", "O(n)")


def test_helper_called_from_a_repeated_comprehension_is_charged_once():
    assert _costs("""
        def build(n):
            return [j for j in range(n)]

        def f(n):
            for i in range(n):
                x = [build(n) for j in range(n)]
    """)[0] == "O(n³)"


@pytest.mark.parametrize("body,time,space", [
    ("for i in range(n):\n        pass", "O(n)", "O(1)"),
    ("for i in range(n):\n        for j in range(n):\n            pass", "O(n²)", "O(1)"),
    ("return [j for j in range(n)]", "O(n)", "O(n)"),
    ("return [[j for j in range(n)] for k in range(n)]", "O(n²)", "O(n²)"),
    ("for i in range(n):\n        g = (j for j in range(n))", "O(n)", "O(1)"),
])
def test_code_without_a_repeated_comprehension_is_unchanged(body, time, space):
    assert _costs(f"def f(n):\n    {body}\n") == (time, space)


def test_module_level_loop():
    tree, _ = SafeASTParser().parse_code(
        "n = 10\nfor i in range(n):\n    x = [j for j in range(n)]\n"
    )
    result = ComplexityAnalyzer().analyze(tree)
    assert (result.time_complexity, result.space_complexity) == ("O(n²)", "O(n)")


def test_analysis_is_deterministic():
    assert _analyze(ISSUE_SOURCE, "two_loops") == _analyze(ISSUE_SOURCE, "two_loops")

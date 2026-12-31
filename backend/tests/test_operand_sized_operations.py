"""Unpacking, set operators and list equality cost what their operands' size says (issue #346)."""

import ast
import textwrap

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.complexity_classes import ComplexityClass

SIGNATURE = "def f(a: list, b: list, s: set, u: set, n: int, m: int):"


def _analyze(source):
    return ComplexityAnalyzer().analyze(ast.parse(textwrap.dedent(source)))


def _body(body, signature=SIGNATURE):
    return _analyze(f"{signature}\n{textwrap.indent(textwrap.dedent(body).strip(), '    ')}\n")


def _bounds(result):
    return result.time_complexity, result.space_complexity


@pytest.mark.parametrize("body, time, space", [
    ("return [*a]", "O(n)", "O(n)"),
    ("return [*a, *b]", "O(n + m)", "O(n + m)"),
    ("return (*a,)", "O(n)", "O(n)"),
    ("return {*a}", "O(n)", "O(n)"),
    ("return s | u", "O(n + m)", "O(n + m)"),
    ("return s & u", "O(min(n, m))", "O(min(n, m))"),
    ("return s - u", "O(n)", "O(n)"),
    ("return s ^ u", "O(n + m)", "O(n + m)"),
    ("s |= u", "O(m)", "O(m)"),
    ("return a == b", "O(min(n, m))", "O(1)"),
])
def test_reported_cases(body, time, space):
    result = _body(body)
    assert _bounds(result) == (time, space)
    assert result.confidence == "HIGH"
    assert result.analysis_status == "COMPLETE"


@pytest.mark.parametrize("body, time, space", [
    ("return a != b", "O(min(n, m))", "O(1)"),
    ("s &= u", "O(min(n, m))", "O(min(n, m))"),
    ("s -= u", "O(m)", "O(1)"),
    ("s ^= u", "O(m)", "O(m)"),
    ("x = s | u\nreturn x | s", "O(n + m)", "O(n + m)"),
    ("return [*range(n)]", "O(n)", "O(n)"),
    ("for x in [*a]:\n    pass", "O(n)", "O(n)"),
])
def test_related_forms(body, time, space):
    assert _bounds(_body(body)) == (time, space)


@pytest.mark.parametrize("body, time", [
    ("return [*a, *a]", "O(n)"),
    ("return a == a", "O(n)"),
    ("x = a\nreturn x == b", "O(min(n, m))"),
    ("x = [*a]\nreturn [*x, *b]", "O(n + m)"),
    # A rebound input no longer has the size of the argument, nor of 'b'.
    ("a = a[1:]\nreturn [*a, *b]", "O(n + m)"),
])
def test_operands_are_sized_by_the_input_they_come_from(body, time):
    assert _body(body).time_complexity == time


@pytest.mark.parametrize("body", [
    "return [*(1, 2), 3]",
    "return [*range(3)]",
    "return a == [1, 2]",
    "return s & {1}",
    "return {1, 2} | {3}",
    "return set('ab') | {'c'}",
    "x = [1, 2]\nreturn [*x]",
])
def test_fixed_size_operands_stay_constant(body):
    assert _bounds(_body(body)) == ("O(1)", "O(1)")


@pytest.mark.parametrize("body, signature", [
    ("return s | u", "def f(s, u):"),
    ("return s | u", "def f(s: set, u):"),
    ("return s | u", "def f(s: int, u: int):"),
    ("return a == b", "def f(a: list, b):"),
    ("return a == b", "def f(a: int, b: int):"),
    ("s |= u\nreturn s & s", "def f(s: set, u):"),
    ("return a == b", "list = make\ndef f(a: list, b: list):"),
    ("return a == b", "from typing import List\nList = make\ndef f(a: List[int], b: List[int]):"),
])
def test_unproven_operands_are_not_priced(body, signature):
    # An unknown operand may define the operator itself.
    result = _body(body, signature)
    assert "O(min" not in result.known_time_complexity
    assert result.known_time_complexity == "O(1)"


@pytest.mark.parametrize("signature", [
    "def f(s: set[int], u: 'set[int]'):",
    "from typing import Set\ndef f(s: Set[int], u: Set[int]):",
])
def test_generic_annotations_are_evidence(signature):
    assert _body("return s | u", signature).time_complexity == "O(n + m)"


@pytest.mark.parametrize("use", ["x.append(n)", "x += a", "fill(x)", "y = x", "x[0:0] = a"])
def test_local_that_may_grow_is_not_fixed_size(use):
    assert _body(f"x = [1, 2]\n{use}\nreturn [*x]").known_time_complexity == "O(n)"


def test_unpacking_needs_no_type_evidence():
    assert _body("return [*x, *y]", "def f(x, y):").time_complexity == "O(n + m)"
    assert _body("return [*args]", "def f(*args):").time_complexity == "O(n)"


def test_syntax_that_does_not_build_a_container_is_not_priced():
    assert _body("first, *rest = 1, 2").time_complexity == "O(1)"
    assert _body("x: tuple[*a] = 1").time_complexity == "O(1)"


@pytest.mark.parametrize("body, time, space", [
    ("for x in a:\n    c = [*a]", "O(n²)", "O(n)"),
    ("for x in a:\n    c = [*b]", "O(n*m)", "O(m)"),
    ("for x in a:\n    c = [*a, *b]", "O(n² + n*m)", "O(n + m)"),
    ("for x in a:\n    for y in b:\n        c = [*a]", "O(n³)", "O(n)"),
    ("for i in range(m):\n    c = [*a]", "O(n*m)", "O(n)"),
    ("for i in range(5):\n    c = [*a]", "O(n)", "O(n)"),
    ("while n > 0:\n    c = [*a]\n    n //= 2", "O(m*log n)", "O(m)"),
    ("for x in a:\n    s |= u", "O(n*m)", "O(m)"),
    ("for x in a:\n    if a == b:\n        return x", "O(n*min(n, m))", "O(1)"),
    ("return [x for x in a if a == b]", "O(n*min(n, m))", "O(n)"),
])
def test_loops_multiply_the_operation(body, time, space):
    assert _bounds(_body(body)) == (time, space)


def test_loop_iterable_and_else_run_once():
    assert _body("for x in [*a]:\n    y = x").time_complexity == "O(n)"
    assert _body("for x in a:\n    pass\nelse:\n    c = [*a]").time_complexity == "O(n)"


@pytest.mark.parametrize("body, time, space", [
    ("res = []\nfor x in a:\n    res = [*res, x]\nreturn res", "O(n²)", "O(n)"),
    ("res = []\nfor x in a:\n    res = [*res, *b]\nreturn res", "O(n²*m)", "O(n*m)"),
    # The outer loop starts the list again, so only the inner loop grows it.
    ("for x in a:\n    r = []\n    for y in a:\n        r = [*r, y]", "O(n³)", "O(n)"),
    ("seen = set()\nfor x in a:\n    seen |= {x}", "O(n)", "O(1)"),
])
def test_growing_accumulator(body, time, space):
    assert _bounds(_body(body)) == (time, space)


@pytest.mark.parametrize("operator, time", [
    ("|", "O(n² + n*m)"),
    ("&", "O(n*min(n, m))"),
])
def test_helper_cost_composes_into_the_calling_loop(operator, time):
    result = _analyze(f"""
        def g(s: set, u: set):
            return s {operator} u

        def f(items, s: set, u: set):
            for _ in items:
                g(s, u)
    """)
    function = next(item for item in result.function_analyses if item["name"] == "f")
    assert function["time_complexity"] == time


def test_deferred_lambda_body_is_disclosed_not_charged():
    result = _body("k = lambda: [*a]\nreturn k")
    assert result.analysis_status == "PARTIAL"
    assert any("unpacking" in entry.reason for entry in result.unresolved_costs)


def test_evidence_names_the_input_behind_each_symbol():
    result = _body("for x in a:\n    c = [*b]")
    record = next(item for item in result.cost_evidence if item.operation == "unpacking")
    assert record.operation_bound == "O(m)"
    assert record.loop_multiplier == "n"
    assert "m = size of 'b'" in record.receiver_evidence[0]


def test_worst_case_bounds_are_not_reported_as_tight():
    assert _body("return a == b").tight_bound == "Unknown"
    assert _body("return [*a, *b]").tight_bound == "Θ(n + m)"


def test_analysis_leaves_the_tree_unchanged_and_runs_nothing():
    tree = ast.parse("def f(a: list):\n    raise SystemExit([*a, *a] == a)\n")
    before = ast.dump(tree, include_attributes=True)
    ComplexityAnalyzer().analyze(tree)
    assert ast.dump(tree, include_attributes=True) == before


def test_long_chains_of_locals_are_followed_without_recursion_errors():
    lines = [f"v{i} = v{i + 1} | u" for i in range(400)]
    assert _body("\n".join(["for x in a:"] + [f"    {line}" for line in lines])).success


@pytest.mark.parametrize("left, right, product", [
    ("O(n)", "O(n + m)", "O(n² + n*m)"),
    ("O(n + m)", "O(n + m)", "O(n² + n*m + m²)"),
    ("O(n)", "O(min(n, m))", "O(n*min(n, m))"),
    ("O(n*m)", "O(min(n, m))", "O(n*m*min(n, m))"),
])
def test_products_distribute_over_sums_and_keep_minimums(left, right, product):
    factors = ComplexityClass.from_big_o(left), ComplexityClass.from_big_o(right)
    assert ComplexityClass.multiply(*factors).big_o == product


@pytest.mark.parametrize("first, second, total", [
    ("O(n)", "O(min(n, m))", "O(n)"),
    ("O(m)", "O(min(n, m))", "O(m)"),
    ("O(1)", "O(min(n, m))", "O(min(n, m))"),
    ("O(k)", "O(min(n, m))", "O(min(n, m) + k)"),
    ("O(log n)", "O(min(n, m))", "O(min(n, m) + log n)"),
])
def test_minimum_is_absorbed_only_by_a_bound_on_one_of_its_sizes(first, second, total):
    classes = ComplexityClass.from_big_o(first), ComplexityClass.from_big_o(second)
    assert ComplexityClass.dominant_of(*classes).big_o == total

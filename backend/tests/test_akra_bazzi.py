"""Unequal divide-and-conquer recurrences solved with Akra-Bazzi (issue #322)."""

import ast
import math
from fractions import Fraction

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.complexity_classes import ComplexityClass
from app.analyzers.recurrence_solver import RecurrenceRelation, RecurrenceSolver
from app.analyzers.recursion_analyzer import RecursionAnalyzer


def function(calls, work="", base="if n <= 1:\n        return 1", params="n"):
    return f"def f({params}):\n    {base}\n    {work}\n    return {calls}\n"


LINEAR = "for i in range(n):\n        pass"


def relation(code):
    tree = ast.parse(code)
    before = ast.dump(tree)
    result = RecursionAnalyzer().analyze(tree)[0]
    assert ast.dump(tree) == before
    return result


def solve(fractions, work):
    return RecurrenceSolver.solve(RecurrenceRelation(
        "f", len(fractions), len(fractions), "unequal_divide",
        local_work=work, subproblem_fractions=fractions,
    ))


def test_thirds_with_linear_work_is_n_log_n():
    rel = relation(function("f(n // 3) + f(2 * n // 3)", LINEAR))

    assert rel.is_solved
    assert rel.solved_complexity.big_o == "O(n log n)"
    assert rel.recurrence_str.startswith("T(n) = T(n/3) + T(2n/3) + ")


@pytest.mark.parametrize(
    "calls, work, expected",
    [
        ("f(n // 5) + f(7 * n // 10)", LINEAR, "O(n)"),
        ("f(n / 2) + f(n / 4) + f(n / 4)", LINEAR, "O(n log n)"),
        ("f(n // 2) + f(n // 3) + f(n // 6)", "", "O(n)"),
    ],
)
def test_hand_solved_recurrences(calls, work, expected):
    assert relation(function(calls, work)).solved_complexity.big_o == expected


def test_irrational_exponent_matches_the_golden_ratio_case():
    # (1/2)^p + (1/4)^p = 1 gives p = log2 of the golden ratio.
    rel = solve([Fraction(1, 2), Fraction(1, 4)], ComplexityClass.constant())

    assert rel.solved_complexity.poly_degree == pytest.approx(math.log2((1 + 5**0.5) / 2))


def test_call_order_does_not_change_the_bound():
    one = relation(function("f(n // 3) + f(2 * n // 3)", LINEAR))
    other = relation(function("f(n * 2 // 3) + f(n // 3)", LINEAR))

    assert one.solved_complexity.big_o == other.solved_complexity.big_o


@pytest.mark.parametrize(
    "code",
    [
        function("f(n // 3) + f(2 * n // 3)", base="pass"),
        function("f(n // 3) + f(2 * n // 3)", base="if n == 0:\n        return 1"),
        function("f(n // 3) + f(2 * n // 3)", "n = n + 1"),
        function("f(n // 3) + f(2 * n // 3)", "helper(n)"),
        function("f(n // 3, m) + f(2 * n // 3, m)", params="n, m"),
        "def f(n):\n    if n <= 1:\n        return 1\n    if flag:\n        return f(n // 3)\n    return f(2 * n // 3)\n",
        function("f(n // 3) + f(2 * n // 3)", "x = [0] * n"),
        function("f(n // 3) + f(2 * n // 3)", "if n > 5:\n        return 0"),
    ],
)
def test_outside_the_preconditions_is_unsupported(code):
    rel = relation(code)

    assert not rel.is_solved
    assert rel.confidence == "UNSUPPORTED"


@pytest.mark.parametrize("calls", ["f(n // 2) + f(n // 2)", "f(n - 1) + f(n - 2)"])
def test_other_recurrence_families_are_unchanged(calls):
    assert relation(function(calls)).reduction_type not in {"unequal_divide", "unsupported_unequal"}


@pytest.mark.parametrize(
    "code, expected",
    [(function("f(n // 3) + f(2 * n // 3)", LINEAR), "O(n log n)")],
)
def test_bound_reaches_the_function_report(code, expected):
    report = ComplexityAnalyzer().analyze(ast.parse(code))

    assert report.function_analyses[0]["time_complexity"] == expected


@pytest.mark.parametrize("first", [2, 3, 5, 7])
@pytest.mark.parametrize("second", [3, 4, 9])
@pytest.mark.parametrize("degree", [0, 1, 2])
def test_case_agrees_with_the_numeric_exponent(first, second, degree):
    fractions = [Fraction(1, first), Fraction(1, second)]
    work = ComplexityClass.constant() if degree == 0 else ComplexityClass.polynomial(float(degree), "n")
    # p is below d exactly when the fractions raised to d sum to less than one.
    total = sum(f**degree for f in fractions)
    solved = solve(fractions, work).solved_complexity

    if total < 1:
        assert solved.poly_degree == degree and solved.log_degree == 0
    elif total == 1:
        assert solved.poly_degree == degree and solved.log_degree == 1
    else:
        assert solved.poly_degree > degree
        assert sum(float(f) ** solved.poly_degree for f in fractions) == pytest.approx(1, abs=1e-6)

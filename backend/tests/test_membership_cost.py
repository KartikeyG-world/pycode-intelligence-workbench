"""Membership tests on proven lists and tuples outside loops (issue #345)."""

import ast
import copy

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer

HEADER = "def f(a: list, c: tuple, s: set, d: dict, n: int):\n"


def _analyze(body: str):
    lines = "".join("    " + line + "\n" for line in body.splitlines())
    tree = ast.parse(HEADER + lines)
    before = ast.dump(tree)
    result = ComplexityAnalyzer().analyze(copy.deepcopy(tree))
    assert ast.dump(tree) == before
    return result


@pytest.mark.parametrize(
    "body",
    [
        "return n in a",
        "return n not in a",
        "return n in c",
        "found = n in a\nreturn found",
        "if n in a:\n    return 1\nreturn 0",
        "b = [n, n + 1]\nreturn n in b",
        "b = a\nreturn n in b",
    ],
)
def test_list_or_tuple_membership_is_linear(body):
    result = _analyze(body)
    assert str(result.time_complexity) == "O(n)"
    assert str(result.space_complexity) == "O(1)"


@pytest.mark.parametrize(
    "body",
    [
        "return n in s",
        "return n not in s",
        "return n in d",
        "return n in [1, 2, 3]",
        "return n in (1, 2)",
        "return n in range(10)",
        "return n == 1",
    ],
)
def test_constant_membership_stays_constant(body):
    assert str(_analyze(body).time_complexity) == "O(1)"


def test_membership_in_loop_is_still_quadratic():
    result = _analyze("for i in range(n):\n    if i in a:\n        pass")
    assert str(result.time_complexity) == "O(n²)"


def test_unannotated_container_is_not_made_linear():
    tree = ast.parse("def f(x, n):\n    return n in x\n")
    assert str(ComplexityAnalyzer().analyze(tree).time_complexity) != "O(n)"


def test_membership_inside_lambda_is_not_charged_to_caller():
    result = _analyze("cb = lambda: n in a\nreturn cb")
    assert str(result.time_complexity) != "O(n)"

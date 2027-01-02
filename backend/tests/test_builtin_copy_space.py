"""Space of built-in calls that copy their input (issue #341)."""

import ast
import copy

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer

HEADER = "def f(a: list, c: tuple, d: dict, s: set, n: int):\n"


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
        "return list(a)",
        "return tuple(a)",
        "return set(a)",
        "return frozenset(a)",
        "return dict(d)",
        "return sorted(a)",
        "return a.copy()",
        "return d.copy()",
        "return s.copy()",
        "b = list(a)\nreturn len(b)",
        "return list(range(n))",
        "return list(reversed(a))",
        "return dict(zip(a, a))",
        "return list(enumerate(a))",
        "return list(d.values())",
    ],
)
def test_copying_builtin_uses_linear_space(body):
    assert str(_analyze(body).space_complexity) == "O(n)"


@pytest.mark.parametrize(
    "body",
    [
        "return list()",
        "return list((1, 2))",
        "return set([1, 2])",
        "return list(range(3))",
        "return sorted([3, 1])",
        "return tuple(c)",
        "return len(a)",
        "return iter(a)",
        "return zip(a, a)",
        "return reversed(a)",
        "return d.values()",
        "return range(n)",
    ],
)
def test_constant_or_lazy_result_keeps_constant_space(body):
    assert str(_analyze(body).space_complexity) == "O(1)"


def test_time_is_unchanged():
    assert str(_analyze("return list(a)").time_complexity) == "O(n)"
    assert str(_analyze("return sorted(a)").time_complexity) == "O(n log n)"


def test_shadowed_builtin_is_not_a_copy():
    src = "def list(x):\n    return 0\n\ndef f(a: list):\n    return list(a)\n"
    tree = ast.parse(src)
    result = ComplexityAnalyzer().analyze(tree)
    assert str(result.space_complexity) == "O(1)"


def test_uncalled_lambda_is_not_charged():
    assert str(_analyze("cb = lambda: list(a)\nreturn cb").space_complexity) == "O(1)"


def test_matrix_allocation_still_wins():
    body = "b = list(a)\ngrid = [[0] * n for _ in range(n)]\nreturn grid"
    assert str(_analyze(body).space_complexity) == "O(n²)"


def _analyze_module(source: str):
    return ComplexityAnalyzer().analyze(ast.parse(source))


FROM_IMPORT = "from collections import deque\n"


@pytest.mark.parametrize(
    "imports, body",
    [
        (FROM_IMPORT, "return deque(a)"),
        (FROM_IMPORT, "q = deque(a)\n    return q"),
        (FROM_IMPORT, "q = deque(iterable=a)\n    return q"),
        (FROM_IMPORT, "return deque(range(n))"),
        (FROM_IMPORT, "return deque(a, maxlen=n)"),
        (FROM_IMPORT, "return deque(a, maxlen=None)"),
        ("from collections import deque as dq\n", "return dq(a)"),
        ("import collections\n", "return collections.deque(a)"),
        ("import collections as col\n", "q = col.deque(a)\n    return q"),
    ],
)
def test_proven_deque_uses_linear_space(imports, body):
    result = _analyze_module(f"{imports}def f(a: list, n: int):\n    {body}\n")
    assert str(result.space_complexity) == "O(n)"
    assert str(result.time_complexity) == "O(n)"


@pytest.mark.parametrize(
    "body",
    [
        "return deque()",
        "return deque([1, 2])",
        "return deque(range(3))",
        "return deque(maxlen=n)",
        "return deque(a, 5)",
        "return deque(a, maxlen=5)",
        "cb = lambda: deque(a)\n    return cb",
    ],
)
def test_empty_or_bounded_deque_keeps_constant_space(body):
    result = _analyze_module(f"{FROM_IMPORT}def f(a: list, n: int):\n    {body}\n")
    assert str(result.space_complexity) == "O(1)"


@pytest.mark.parametrize(
    "source",
    [
        "def f(a: list):\n    return deque(a)\n",
        "from mylib import deque\ndef f(a: list):\n    return deque(a)\n",
        "def deque(x):\n    return 0\n\ndef f(a: list):\n    return deque(a)\n",
        FROM_IMPORT + "deque = len\ndef f(a: list):\n    return deque(a)\n",
        FROM_IMPORT + "def f(a: list, deque):\n    return deque(a)\n",
    ],
)
def test_unproven_deque_is_not_charged(source):
    assert str(_analyze_module(source).space_complexity) == "O(1)"

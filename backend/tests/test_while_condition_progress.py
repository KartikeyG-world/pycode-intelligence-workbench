"""Regression tests for while-loop condition-variable progress (issue #81)."""

import ast
import textwrap

from fastapi.testclient import TestClient

from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.loop_analyzer import LoopAnalyzer
from app.main import app


def _analyze(source: str):
    tree = ast.parse(textwrap.dedent(source))
    return ComplexityAnalyzer().analyze(tree)


def _first_loop(source: str):
    tree = ast.parse(textwrap.dedent(source))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef))
    return LoopAnalyzer().analyze(fn, skip_nested_functions=True)[0]


def test_unrelated_halving_not_classified_logarithmic():
    source = """
    def run(flag, n):
        while flag:
            n //= 2
    """
    loop = _first_loop(source)
    assert loop.is_halving is False
    assert loop.complexity_class != "O(log n)"
    assert "does not control loop condition" in loop.reasoning

    res = _analyze(source)
    assert res.time_complexity != "O(log n)"


def test_unrelated_doubling_and_shift_not_classified_logarithmic():
    for stmt in ("x *= 2", "x = x * 2", "x <<= 1", "x >>= 1", "x = x // 2"):
        source = f"""
        def run(flag, x):
            while flag:
                {stmt}
        """
        loop = _first_loop(source)
        assert loop.is_halving is False
        assert loop.is_doubling is False
        assert loop.complexity_class != "O(log n)"


def test_unrelated_binary_search_pointers_not_classified_logarithmic():
    source = """
    def run(flag, low, high):
        while flag:
            mid = (low + high) // 2
            low = mid + 1
    """
    loop = _first_loop(source)
    assert loop.is_binary_search is False
    assert loop.is_halving is False
    assert loop.complexity_class != "O(log n)"


def test_genuine_halving_doubling_and_binary_search_remain_logarithmic():
    halving = """
    def halve(n):
        while n > 1:
            n //= 2
    """
    doubling = """
    def double(limit):
        i = 1
        while i < limit:
            i *= 2
    """
    bsearch = """
    def binary_search(arr, target):
        low, high = 0, len(arr) - 1
        while low <= high:
            mid = (low + high) // 2
            if arr[mid] < target:
                low = mid + 1
            else:
                high = mid - 1
    """
    assert _first_loop(halving).is_halving is True
    assert _first_loop(halving).complexity_class == "O(log n)"
    assert _first_loop(doubling).is_doubling is True
    assert _first_loop(doubling).complexity_class == "O(log n)"
    assert _first_loop(bsearch).is_binary_search is True
    assert _first_loop(bsearch).complexity_class == "O(log n)"


def test_mixed_condition_and_unrelated_halving_keeps_condition_bound():
    source = """
    def process(n, helper):
        while n > 1:
            n //= 2
            helper //= 2
    """
    loop = _first_loop(source)
    assert loop.is_halving is True
    assert loop.variable == "n"
    assert loop.complexity_class == "O(log n)"


def test_divergent_update_direction_not_classified_logarithmic():
    growing_away = """
    def grow(n):
        while n > 1:
            n *= 2
    """
    shrinking_away = """
    def shrink(n):
        while n < 100:
            n //= 2
    """
    reversed_cmp_grow = """
    def rev_grow(n):
        while 1 < n:
            n <<= 1
    """
    reversed_cmp_shrink = """
    def rev_shrink(n):
        while 100 > n:
            n >>= 1
    """
    for src in (growing_away, shrinking_away, reversed_cmp_grow, reversed_cmp_shrink):
        loop = _first_loop(src)
        assert loop.is_halving is False
        assert loop.is_doubling is False
        assert loop.complexity_class != "O(log n)"
        assert _analyze(src).time_complexity != "O(log n)"


def test_while_else_suite_excluded_from_progress_detection():
    source = """
    def run(n):
        while n > 1:
            n -= 1
        else:
            n //= 2
    """
    loop = _first_loop(source)
    assert loop.is_halving is False
    assert loop.is_doubling is False
    assert loop.complexity_class != "O(log n)"
    assert _analyze(source).time_complexity != "O(log n)"


def test_analyze_endpoint_rejects_unrelated_while_log_bound():
    source = "def run(flag, n):\n    while flag:\n        n //= 2\n"
    with TestClient(app) as client:
        resp = client.post("/api/analyze", json={"title": "Issue 81", "code": source})
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["time_complexity"] != "O(log n)"
    assert all(not lp["is_halving"] for lp in data["loops"])


def test_noteq_halving_unreachable_targets_not_classified_logarithmic():
    non_terminating_const = """
    def loop_neq_three(n):
        while n != 3:
            n //= 2
    """
    reversed_neq = """
    def loop_rev_neq(n):
        while 3 != n:
            n >>= 1
    """
    symbolic_neq = """
    def loop_sym_neq(n, target):
        while n != target:
            n //= 2
    """
    negated_eq = """
    def loop_neg_eq(n):
        while not (n == 3):
            n //= 2
    """
    for src in (non_terminating_const, reversed_neq, symbolic_neq, negated_eq):
        loop = _first_loop(src)
        assert loop.is_halving is False
        assert loop.is_doubling is False
        assert loop.complexity_class != "O(log n)"
        assert _analyze(src).time_complexity != "O(log n)"

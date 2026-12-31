"""Regression tests for issue #177.

Operation scanning classified calls by callee spelling alone: list() and any
.copy() counted as a container copy, and sorted/.sort() counted as sorting.
Inside a loop that produced a quadratic classification even for constant-size
construction such as list() and for user-defined copy() methods.
"""

import ast
import textwrap

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.operation_analyzer import OperationAnalyzer


def _analyze(source: str):
    return ComplexityAnalyzer().analyze(ast.parse(textwrap.dedent(source)))


def _ops(source: str):
    return OperationAnalyzer().analyze_all_scopes(ast.parse(textwrap.dedent(source)))


def _function(result, name: str):
    return next(f for f in result.function_analyses if f["name"] == name)


# --------------------------------------------------------------------------
# Empty or fixed-size construction repeated in a loop stays linear.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("body", [
    "list()",
    "list([])",
    "list([1, 2, 3])",
    "list(range(3))",
    "[1, 2].copy()",
    "{}.copy()",
])
def test_constant_sized_construction_in_loop_is_linear(body):
    source = f"""
        def f(n):
            for _ in range(n):
                {body}
    """
    res = _analyze(source)
    assert res.time_complexity == "O(n)"
    assert res.analysis_status == "COMPLETE"
    assert "Container copy inside loop (O(n²))" not in res.detected_patterns
    assert _ops(source).has_copy_in_loop is False


def test_copy_of_fixed_size_local_list_in_loop_is_linear():
    res = _analyze("""
        def f(n):
            xs = [1, 2]
            for _ in range(n):
                xs.copy()
    """)
    assert res.time_complexity == "O(n)"
    assert res.analysis_status == "COMPLETE"


def test_issue_empty_lists_reproduction():
    res = _analyze("""
        def empty_lists(n):
            for _ in range(n):
                list()
    """)
    fn = _function(res, "empty_lists")
    assert fn["time_complexity"] == "O(n)"
    assert fn["analysis_status"] == "COMPLETE"


# --------------------------------------------------------------------------
# Proven built-in container copies repeated in a loop stay quadratic.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("source", [
    """
    def copy_list(n, items: list):
        for _ in range(n):
            items.copy()
    """,
    """
    def f(n, d: dict):
        for _ in range(n):
            d.copy()
    """,
    """
    def f(n, items):
        xs = list(items)
        for _ in range(n):
            xs.copy()
    """,
    """
    def f(n, items):
        for _ in range(n):
            list(items)
    """,
    """
    def f(n):
        for _ in range(n):
            list(range(n))
    """,
])
def test_proven_builtin_copy_in_loop_is_quadratic(source):
    res = _analyze(source)
    assert res.analysis_status == "COMPLETE"
    assert res.time_complexity in ("O(n²)", "O(n*m)")


def test_issue_copy_list_reproduction_stays_quadratic():
    source = """
        def copy_list(n, items: list):
            for _ in range(n):
                items.copy()
    """
    fn = _function(_analyze(source), "copy_list")
    assert fn["time_complexity"] == "O(n²)"
    assert fn["analysis_status"] == "COMPLETE"
    assert _ops(source).has_copy_in_loop is True


def test_nested_proven_copy_is_cubic():
    res = _analyze("""
        def f(n, items: list):
            for _ in range(n):
                for _ in range(n):
                    items.copy()
    """)
    assert res.time_complexity == "O(n³)"


# --------------------------------------------------------------------------
# Custom or unresolved .copy() is partial/unknown, never a quadratic copy.
# --------------------------------------------------------------------------

def test_custom_copy_method_uses_resolved_method_cost():
    res = _analyze("""
        class ConstantCopy:
            def copy(self):
                return 1

        def custom_copy(n):
            item = ConstantCopy()
            for _ in range(n):
                item.copy()
    """)
    fn = _function(res, "custom_copy")
    # The ConstantCopy() constructor call is an unresolved external call, so
    # the function is PARTIAL; the resolved copy() method itself is O(1) and
    # is not charged as a container copy.
    assert fn["time_complexity"] != "O(n²)"
    assert "O(n²)" not in str(fn.get("known_time_complexity"))
    assert "Container copy inside loop (O(n²))" not in res.detected_patterns
    assert not any("copy" in p and "O(n²)" in p for p in fn.get("detected_patterns") or [])


@pytest.mark.parametrize("source", [
    """
    class ConstantCopy:
        def copy(self):
            return 1

    def custom_copy(n, item):
        for _ in range(n):
            item.copy()
    """,
    """
    def copy_untyped(n, items):
        for _ in range(n):
            items.copy()
    """,
    """
    def f(n, obj):
        for _ in range(n):
            obj.data.copy()
    """,
    """
    def f(n, rows):
        for r in rows:
            r.copy()
    """,
])
def test_unresolved_copy_receiver_is_partial_not_quadratic(source):
    res = _analyze(source)
    assert res.analysis_status == "PARTIAL"
    assert "O(n²)" not in res.time_complexity
    assert "Container copy inside loop (O(n²))" not in res.detected_patterns
    report = _ops(source)
    assert report.has_copy_in_loop is False
    assert any(op["name"] == "copy" and op["cost"] == "unknown" for op in report.operations)


def test_unresolved_copy_outside_loop_is_partial():
    res = _analyze("""
        def f(items):
            return items.copy()
    """)
    assert res.analysis_status == "PARTIAL"


# --------------------------------------------------------------------------
# Sorting: origin and receiver evidence.
# --------------------------------------------------------------------------

_USER_SORTED = """
    def sorted(x):
        return 1

    def f(n, items):
        for _ in range(n):
            sorted(items)
"""


def test_user_defined_sorted_function_is_not_builtin_sorting():
    res = _analyze(_USER_SORTED)
    assert res.time_complexity == "O(n)"
    assert _ops(_USER_SORTED).has_sorting is False


def test_user_defined_list_function_is_not_a_copy():
    res = _analyze("""
        def list(x=None):
            return 1

        def f(n):
            for _ in range(n):
                list()
    """)
    assert res.time_complexity == "O(n)"


def test_proven_list_sort_in_loop_keeps_repeated_sort_hint():
    report = _ops("""
        def f(items: list):
            for _ in items:
                items.sort()
    """)
    assert report.has_sorting is True
    assert report.has_repeated_sort_in_loop is True
    assert any("Repeated sorting" in h for h in report.optimization_hints)


def test_builtin_sorted_still_linearithmic():
    res = _analyze("""
        def f(items):
            return sorted(items)
    """)
    assert res.time_complexity == "O(n log n)"


def test_variable_names_are_not_type_evidence():
    res = _analyze("""
        def f(n, my_list):
            for _ in range(n):
                my_list.copy()
    """)
    assert res.analysis_status == "PARTIAL"
    assert "Container copy inside loop (O(n²))" not in res.detected_patterns


# --------------------------------------------------------------------------
# Annotation evidence is withdrawn when a later binding can replace the name.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("source", [
    """
    def process(items: list, other, n):
        items = other
        for _ in range(n):
            items.copy()
    """,
    """
    def process(items: list, other, n):
        for _ in range(n):
            items = other
            items.copy()
    """,
    """
    def process(items: list, other, n, flag):
        if flag:
            items = other
        for _ in range(n):
            items.copy()
    """,
    """
    def process(other, n):
        items: list = []
        items = other
        for _ in range(n):
            items.copy()
    """,
    """
    def process(other, n):
        items: list = other
        for _ in range(n):
            items.copy()
    """,
])
def test_reassigned_annotated_receiver_is_not_a_proven_copy(source):
    res = _analyze(source)
    fn = _function(res, "process")
    assert fn["time_complexity"] != "O(n²)"
    assert "O(n²)" not in str(fn.get("known_time_complexity"))
    assert fn["analysis_status"] == "PARTIAL"
    assert "Container copy inside loop (O(n²))" not in res.detected_patterns
    report = _ops(source)
    assert report.has_copy_in_loop is False
    assert any(op["name"] == "copy" and op["cost"] == "unknown" for op in report.operations)


def test_annotated_parameter_reassigned_to_list_literal_stays_proven():
    source = """
        def process(items: list, n):
            items = [1, 2, 3]
            for _ in range(n):
                items.copy()
    """
    res = _analyze(source)
    fn = _function(res, "process")
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] in ("O(n)", "O(n²)")
    assert _ops(source).has_copy_in_loop is True


# --------------------------------------------------------------------------
# Annotated fixed-size locals copy in O(1); later replacement withdraws that.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("annotation, initializer", [
    ("list", "[1, 2, 3]"),
    ("dict", "{'a': 1, 'b': 2}"),
    ("set", "{1, 2, 3}"),
])
def test_annotated_fixed_size_local_copy_in_loop_is_linear(annotation, initializer):
    source = f"""
        def repeated_copies(n):
            items: {annotation} = {initializer}
            for _ in range(n):
                items.copy()
    """
    res = _analyze(source)
    fn = _function(res, "repeated_copies")
    assert fn["time_complexity"] == "O(n)"
    assert fn["analysis_status"] == "COMPLETE"
    assert "Container copy inside loop (O(n²))" not in res.detected_patterns
    report = _ops(source)
    assert report.has_copy_in_loop is False
    assert any(op["name"] == "copy" and op["cost"] == "O(1)" for op in report.operations)


def test_review_repeated_copies_annotated_list_stays_linear():
    source = """
        def repeated_copies(n):
            items: list = [1, 2, 3]

            for _ in range(n):
                items.copy()
    """
    res = _analyze(source)
    fn = _function(res, "repeated_copies")
    assert fn["time_complexity"] == "O(n)"
    assert fn["analysis_status"] == "COMPLETE"
    assert _ops(source).has_copy_in_loop is False


@pytest.mark.parametrize("source", [
    """
    def repeated_copies(n, other):
        items: list = [1, 2, 3]
        items = other
        for _ in range(n):
            items.copy()
    """,
    """
    def repeated_copies(n, source):
        items: list = list(source)
        for _ in range(n):
            items.copy()
    """,
    """
    def repeated_copies(n, extra):
        items: list = [1, *extra]
        for _ in range(n):
            items.copy()
    """,
    """
    def repeated_copies(n):
        items: list = [1, 2, 3]
        items.append(4)
        for _ in range(n):
            items.copy()
    """,
    """
    def repeated_copies(n, other):
        items: dict = {'a': 1}
        items = other
        for _ in range(n):
            items.copy()
    """,
    """
    def repeated_copies(n, other):
        items: set = {1, 2}
        items = other
        for _ in range(n):
            items.copy()
    """,
])
def test_annotated_fixed_size_evidence_is_invalidated(source):
    res = _analyze(source)
    fn = _function(res, "repeated_copies")
    report = _ops(source)
    if "items = other" in source:
        assert fn["analysis_status"] == "PARTIAL"
        assert report.has_copy_in_loop is False
        assert any(op["name"] == "copy" and op["cost"] == "unknown" for op in report.operations)
    else:
        assert fn["time_complexity"] == "O(n²)"
        assert fn["analysis_status"] == "COMPLETE"
        assert report.has_copy_in_loop is True
        assert not any(op["name"] == "copy" and op["cost"] == "O(1)" for op in report.operations)

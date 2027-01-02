"""Tests for receiver-aware collections.deque indexing, rotation, and mutation costs (issue #369)."""

import ast
import textwrap

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer


def _analyze(source: str):
    return ComplexityAnalyzer().analyze(ast.parse(textwrap.dedent(source)))


def _scope(result, name: str = "use"):
    matches = [fa for fa in result.function_analyses if fa["name"] == name]
    assert len(matches) == 1, f"expected one scope named {name!r}, got {len(matches)}"
    return matches[0]


# ---------------------------------------------------------------------------
# 1. Endpoint operations: append, appendleft, pop, popleft
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stmt",
    [
        "d.append(1)",
        "d.appendleft(1)",
        "d.pop()",
        "d.popleft()",
    ],
)
def test_deque_endpoint_methods_are_constant_time(stmt):
    result = _analyze(
        f"""
        from collections import deque

        def use(d: deque):
            {stmt}
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == "O(1)"


@pytest.mark.parametrize(
    "stmt",
    [
        "return d[0]",
        "return d[-1]",
        "return d[len(d) - 1]",
        "d[0] = 42",
        "d[-1] = 42",
        "del d[0]",
    ],
)
def test_deque_endpoint_subscripts_are_constant_time(stmt):
    result = _analyze(
        f"""
        from collections import deque

        def use(d: deque):
            {stmt}
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == "O(1)"
    ev = [e for e in result.cost_evidence if e.scope_name == "use" and e.operation == "deque_subscript"]
    assert len(ev) == 1
    assert ev[0].operation_bound == "O(1)"
    assert any("collections.deque" in item for item in ev[0].receiver_evidence)


# ---------------------------------------------------------------------------
# 2. Middle / non-endpoint indexing and assignment
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stmt",
    [
        "return d[len(d) // 2]",
        "d[len(d) // 2] = 99",
        "del d[len(d) // 2]",
        "return d[idx]",
        "d[idx] = 99",
        "return d[5]",
    ],
)
def test_deque_middle_or_arbitrary_subscript_is_linear(stmt):
    result = _analyze(
        f"""
        from collections import deque

        def use(d: deque, idx: int):
            {stmt}
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == "O(n)"
    ev = [e for e in result.cost_evidence if e.scope_name == "use" and e.operation == "deque_subscript"]
    assert len(ev) == 1
    assert ev[0].operation_bound == "O(n)"
    assert any("collections.deque" in item for item in ev[0].receiver_evidence)


def test_deque_middle_indexing_inside_loop_is_quadratic():
    result = _analyze(
        """
        from collections import deque

        def use(d: deque):
            total = 0
            for i in range(len(d)):
                total += d[i]
            return total
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == "O(n²)"


# ---------------------------------------------------------------------------
# 3. rotate, insert, remove, index, count
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stmt,expected",
    [
        ("d.rotate()", "O(1)"),
        ("d.rotate(1)", "O(1)"),
        ("d.rotate(-2)", "O(1)"),
        ("d.rotate(0)", "O(1)"),
        ("d.rotate(k)", "O(n)"),
        ("d.insert(0, 1)", "O(1)"),
        ("d.insert(-1, 1)", "O(1)"),
        ("d.insert(len(d) - 1, 1)", "O(1)"),
        ("d.insert(len(d) // 2, 1)", "O(n)"),
        ("d.insert(k, 1)", "O(n)"),
        ("d.remove(k)", "O(n)"),
        ("d.index(k)", "O(n)"),
        ("d.count(k)", "O(n)"),
    ],
)
def test_deque_rotate_insert_remove_index_count_bounds(stmt, expected):
    result = _analyze(
        f"""
        from collections import deque

        def use(d: deque, k: int):
            {stmt}
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == expected


def test_deque_dynamic_rotate_inside_loop_is_quadratic():
    result = _analyze(
        """
        from collections import deque

        def use(d: deque, steps: list):
            for k in steps:
                d.rotate(k)
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == "O(n²)"


# ---------------------------------------------------------------------------
# 4. Reject shadowed deque, subclass overrides, and ambiguous aliases
# ---------------------------------------------------------------------------


def test_shadowed_deque_is_rejected_as_partial():
    result = _analyze(
        """
        def use(deque):
            d = deque()
            d.rotate(1)
            return d[0]
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "PARTIAL"


def test_deque_subclass_invalidates_annotated_subscript_and_rotate():
    result = _analyze(
        """
        from collections import deque

        class TrackedDeque(deque):
            def __getitem__(self, idx):
                return super().__getitem__(idx)

        def use(d: deque):
            return d[0]
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "PARTIAL"
    assert any(u["operation"] == "deque_subscript" for u in fn["unresolved_costs"])


def test_deque_subclass_instance_subscript_is_partial():
    result = _analyze(
        """
        from collections import deque

        class TrackedDeque(deque):
            pass

        def use():
            d = TrackedDeque()
            return d[0]
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "PARTIAL"
    assert any(u["operation"] == "deque_subscript" for u in fn["unresolved_costs"])


def test_ambiguous_deque_alias_is_partial():
    result = _analyze(
        """
        from collections import deque

        def use(flag, other):
            d = deque()
            if flag:
                d = other
            return d[0]
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "PARTIAL"
    assert any(u["operation"] == "deque_subscript" for u in fn["unresolved_costs"])


# ---------------------------------------------------------------------------
# 5. Direct deque vs. list comparisons
# ---------------------------------------------------------------------------


def test_compare_deque_and_list_access_and_endpoint_patterns():
    result = _analyze(
        """
        from collections import deque

        def deque_middle(d: deque):
            return d[len(d) // 2]

        def list_middle(items: list):
            return items[len(items) // 2]

        def deque_loop_index(d: deque):
            total = 0
            for i in range(len(d)):
                total += d[i]
            return total

        def list_loop_index(items: list):
            total = 0
            for i in range(len(items)):
                total += items[i]
            return total

        def deque_left_push(d: deque):
            d.appendleft(1)

        def list_left_push(items: list):
            items.insert(0, 1)
        """
    )
    assert _scope(result, "deque_middle")["time_complexity"] == "O(n)"
    assert _scope(result, "list_middle")["time_complexity"] == "O(1)"
    assert _scope(result, "deque_loop_index")["time_complexity"] == "O(n²)"
    assert _scope(result, "list_loop_index")["time_complexity"] == "O(n)"
    assert _scope(result, "deque_left_push")["time_complexity"] == "O(1)"
    assert _scope(result, "list_left_push")["time_complexity"] == "O(n)"


# ---------------------------------------------------------------------------
# 6. Receiver provenance evidence via API
# ---------------------------------------------------------------------------


def test_api_deque_provenance_evidence(client):
    source = textwrap.dedent(
        """
        from collections import deque

        def inspect(d: deque, k: int):
            mid = d[len(d) // 2]
            d.rotate(k)
            return mid
        """
    )
    response = client.post("/api/analyze", json={"title": "Deque provenance", "code": source})
    assert response.status_code == 200
    data = response.json()
    fn = next(x for x in data["function_analyses"] if x["name"] == "inspect")
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == "O(n)"
    sub_ev = next(
        e for e in data["cost_evidence"]
        if e["scope_name"] == "inspect" and e["operation"] == "deque_subscript"
    )
    assert sub_ev["target"] == "collections.deque.__getitem__"
    assert sub_ev["operation_bound"] == "O(n)"
    assert any("collections.deque" in item for item in sub_ev["receiver_evidence"])
    assert any("CPython" in item or "collections.deque" in item for item in sub_ev["assumptions"])
    rot_ev = next(
        e for e in data["cost_evidence"]
        if e["scope_name"] == "inspect" and e["operation"] == "rotate"
    )
    assert rot_ev["operation_bound"] == "O(n)"

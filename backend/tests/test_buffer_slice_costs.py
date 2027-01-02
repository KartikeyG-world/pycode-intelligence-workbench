"""Tests for receiver-aware bytes, bytearray, and memoryview slicing costs (issue #371)."""

import ast
import textwrap

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer


def _analyze(source: str):
    return ComplexityAnalyzer().analyze(ast.parse(textwrap.dedent(source)))


def _scope(result, name: str = "process"):
    matches = [fa for fa in result.function_analyses if fa["name"] == name]
    assert len(matches) == 1, f"expected one scope named {name!r}, got {len(matches)}"
    return matches[0]


# ---------------------------------------------------------------------------
# 1. bytes and bytearray slices as copying, input-sized operations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("annotation", ["bytes", "bytearray"])
def test_bytes_and_bytearray_slices_are_linear_copy_time_and_space(annotation):
    result = _analyze(
        f"""
        def process(buf: {annotation}, k: int):
            return buf[:k]
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == "O(n)"
    assert fn["space_complexity"] == "O(n)"


@pytest.mark.parametrize("annotation", ["bytes", "bytearray"])
def test_bytes_and_bytearray_slice_inside_loop_is_quadratic_time(annotation):
    result = _analyze(
        f"""
        def process(buf: {annotation}, n: int):
            out = None
            for i in range(n):
                out = buf[i:]
            return out
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == "O(n²)"
    assert fn["space_complexity"] == "O(n)"


# ---------------------------------------------------------------------------
# 2. memoryview slices as O(1) view creation with O(1) auxiliary space
# ---------------------------------------------------------------------------


def test_memoryview_parameter_slice_is_constant_time_and_space():
    result = _analyze(
        """
        def process(mv: memoryview, k: int):
            return mv[:k]
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == "O(1)"
    assert fn["space_complexity"] == "O(1)"
    ev = [e for e in result.cost_evidence if e.scope_name == "process" and e.operation == "memoryview_slice"]
    assert len(ev) == 1
    assert ev[0].target == "memoryview.__getitem__"
    assert ev[0].operation_bound == "O(1)"
    assert any("retaining" in item.lower() or "retained" in item.lower() for item in ev[0].receiver_evidence)
    assert any("source buffer" in item.lower() or "exporter" in item.lower() for item in ev[0].assumptions)


# ---------------------------------------------------------------------------
# 3. memoryview over bytearray and nested views
# ---------------------------------------------------------------------------


def test_memoryview_over_bytearray_and_nested_view_slicing():
    result = _analyze(
        """
        def process(buf: bytearray, start: int, end: int):
            mv = memoryview(buf)
            sub = mv[start:end]
            nested = sub[1:]
            return nested
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == "O(1)"
    assert fn["space_complexity"] == "O(1)"
    ev = [e for e in result.cost_evidence if e.scope_name == "process" and e.operation == "memoryview_slice"]
    assert len(ev) == 2
    assert all(e.operation_bound == "O(1)" for e in ev)


def test_memoryview_slice_in_loop_stays_linear_vs_bytearray_quadratic():
    result = _analyze(
        """
        def loop_bytearray(buf: bytearray, n: int):
            last = None
            for i in range(n):
                last = buf[i:]
            return last

        def loop_memoryview(buf: bytearray, n: int):
            mv = memoryview(buf)
            last = None
            for i in range(n):
                last = mv[i:]
            return last
        """
    )
    ba_fn = _scope(result, "loop_bytearray")
    mv_fn = _scope(result, "loop_memoryview")
    assert ba_fn["analysis_status"] == "COMPLETE"
    assert ba_fn["time_complexity"] == "O(n²)"
    assert ba_fn["space_complexity"] == "O(n)"

    assert mv_fn["analysis_status"] == "COMPLETE"
    assert mv_fn["time_complexity"] == "O(n)"
    assert mv_fn["space_complexity"] == "O(1)"


# ---------------------------------------------------------------------------
# 4. Reject custom exporters, subclasses, shadowed builtins, and ambiguous provenance
# ---------------------------------------------------------------------------


def test_memoryview_over_unknown_or_custom_exporter_is_rejected_as_partial():
    result = _analyze(
        """
        class CustomExporter:
            pass

        def process(raw: CustomExporter, k: int):
            mv = memoryview(raw)
            return mv[:k]
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "PARTIAL"


def test_memoryview_over_untyped_parameter_is_partial():
    result = _analyze(
        """
        def process(raw, k: int):
            mv = memoryview(raw)
            return mv[:k]
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "PARTIAL"


def test_bytearray_subclass_invalidates_annotated_slice():
    result = _analyze(
        """
        class TrackedByteArray(bytearray):
            def __getitem__(self, item):
                return super().__getitem__(item)

        def process(buf: bytearray, k: int):
            return buf[:k]
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "PARTIAL"


def test_ambiguous_buffer_provenance_is_partial():
    result = _analyze(
        """
        def process(flag: bool, buf: bytearray, other, k: int):
            target = memoryview(buf) if flag else other
            return target[:k]
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "PARTIAL"


def test_shadowed_memoryview_is_partial():
    result = _analyze(
        """
        def process(memoryview, buf: bytearray, k: int):
            mv = memoryview(buf)
            return mv[:k]
        """
    )
    fn = _scope(result)
    assert fn["analysis_status"] == "PARTIAL"


# ---------------------------------------------------------------------------
# 5. Source-buffer retention caveats in API cost_evidence
# ---------------------------------------------------------------------------


def test_api_memoryview_retention_caveat_evidence(client):
    source = textwrap.dedent(
        """
        def slice_view(buf: bytearray, n: int):
            mv = memoryview(buf)
            return mv[:n]
        """
    )
    response = client.post("/api/analyze", json={"title": "Buffer view evidence", "code": source})
    assert response.status_code == 200
    data = response.json()
    fn = next(x for x in data["function_analyses"] if x["name"] == "slice_view")
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["time_complexity"] == "O(1)"
    assert fn["space_complexity"] == "O(1)"
    ev = next(
        e for e in data["cost_evidence"]
        if e["scope_name"] == "slice_view" and e["operation"] == "memoryview_slice"
    )
    assert ev["target"] == "memoryview.__getitem__"
    assert ev["operation_bound"] == "O(1)"
    assert any("source buffer" in item.lower() or "exporter" in item.lower() for item in ev["receiver_evidence"])
    assert any("not freed" in item.lower() or "retaining" in item.lower() for item in ev["assumptions"])

"""Regression tests for repeated string concatenation in loop cost composition (issue #176).

Verifies that:
- Proven growing immutable string accumulators in non-constant loops compose
  cumulative prefix-copying cost (O(n^2) / Theta(n^2) for a single linear loop,
  scaled appropriately for nested loops and loop-local resets).
- Optimized list-plus-join and typed str.join() implementations stay linear.
- Proven non-string accumulators (numeric and list) are not promoted to
  quadratic string concatenation.
- Untyped/dynamic accumulators in non-constant loops are reported as PARTIAL
  via the unresolved-cost convention rather than assigned an unsupported bound.
- Constant-bounded loops and per-iteration local resets do not trigger false
  quadratic costs.
"""

import ast
import textwrap

import pytest
from fastapi.testclient import TestClient

from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.operation_analyzer import OperationAnalyzer
from app.main import app


def _analyze(source: str):
    return ComplexityAnalyzer().analyze(ast.parse(textwrap.dedent(source)))


def _ops(source: str):
    return OperationAnalyzer().analyze_all_scopes(ast.parse(textwrap.dedent(source)))


def _scope(result, name: str):
    matches = [fa for fa in result.function_analyses if fa["name"] == name]
    assert len(matches) == 1, f"expected one scope named {name!r}, got {len(matches)}"
    return matches[0]


# --------------------------------------------------------------------------
# 1. Bounded string accumulator in input-sized loops -> quadratic copying
# --------------------------------------------------------------------------

def test_bounded_string_accumulator_in_loop_is_quadratic():
    source = """
        def build(parts):
            result = ""
            for part in parts:
                result += part
            return result
    """
    res = _analyze(source)
    fn = _scope(res, "build")

    assert fn["time_complexity"] == "O(n²)"
    assert fn["known_time_complexity"] == "O(n²)"
    assert fn["tight_bound"] == "Θ(n²)"
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["analysis_complete"] is True
    assert fn["cost_model_complete"] is True
    assert "Repeated string concatenation inside loop (O(n²))" in fn["patterns"]
    assert fn["unresolved_costs"] == []
    assert any("string concatenation" in h.lower() for h in res.optimization_suggestions)
    assert _ops(source).has_string_concat_in_loop is True


def test_string_binop_reassignment_in_loop_is_quadratic():
    source = """
        def build_binop(parts):
            result = ""
            for part in parts:
                result = result + part
            return result
    """
    res = _analyze(source)
    fn = _scope(res, "build_binop")

    assert fn["time_complexity"] == "O(n²)"
    assert fn["known_time_complexity"] == "O(n²)"
    assert fn["tight_bound"] == "Θ(n²)"
    assert fn["analysis_status"] == "COMPLETE"
    assert "Repeated string concatenation inside loop (O(n²))" in fn["patterns"]


def test_annotated_str_parameter_accumulator_is_quadratic():
    source = """
        def extend_prefix(result: str, parts):
            for part in parts:
                result += part
            return result
    """
    res = _analyze(source)
    fn = _scope(res, "extend_prefix")

    assert fn["time_complexity"] == "O(n²)"
    assert fn["known_time_complexity"] == "O(n²)"
    assert fn["analysis_status"] == "COMPLETE"
    assert "Repeated string concatenation inside loop (O(n²))" in fn["patterns"]


def test_nested_loop_string_concat_scales_with_growth_scope():
    outer_acc = _analyze("""
        def nested_outer(n):
            result = ""
            for i in range(n):
                for j in range(n):
                    result += "a"
            return result
    """)
    fn_outer = _scope(outer_acc, "nested_outer")
    assert fn_outer["time_complexity"] == "O(n^4)"
    assert fn_outer["analysis_status"] == "COMPLETE"

    inner_reset = _analyze("""
        def nested_inner_reset(n):
            rows = []
            for i in range(n):
                line = ""
                for j in range(n):
                    line += "a"
                rows.append(line)
            return rows
    """)
    fn_inner = _scope(inner_reset, "nested_inner_reset")
    assert fn_inner["time_complexity"] == "O(n³)"
    assert fn_inner["analysis_status"] == "COMPLETE"


def test_early_break_string_concat_keeps_upper_bound_not_tight():
    res = _analyze("""
        def build_until_empty(parts):
            result = ""
            for part in parts:
                if not part:
                    break
                result += part
            return result
    """)
    fn = _scope(res, "build_until_empty")
    assert fn["time_complexity"] == "O(n²)"
    assert fn["tight_bound"] == "Unknown"
    assert fn["analysis_status"] == "COMPLETE"


# --------------------------------------------------------------------------
# 2. List-plus-join and typed ''.join() stay linear
# --------------------------------------------------------------------------

def test_list_plus_join_stays_linear():
    source = """
        def build_list_join(parts):
            out = []
            for part in parts:
                out.append(part)
            return "".join(out)
    """
    res = _analyze(source)
    fn = _scope(res, "build_list_join")

    assert fn["time_complexity"] == "O(n + k + t)"
    assert fn["analysis_status"] == "COMPLETE"
    assert not any("Repeated string concatenation" in p for p in fn["patterns"])
    assert _ops(source).has_string_concat_in_loop is False


def test_typed_direct_join_stays_linear():
    source = """
        def build_join(parts: list[str]):
            return "".join(parts)
    """
    res = _analyze(source)
    fn = _scope(res, "build_join")

    assert fn["time_complexity"] == "O(k + t)"
    assert fn["analysis_status"] == "COMPLETE"
    assert not any("Repeated string concatenation" in p for p in fn["patterns"])


# --------------------------------------------------------------------------
# 3. Non-string accumulators remain linear and complete
# --------------------------------------------------------------------------

@pytest.mark.parametrize("source,func_name", [
    (
        """
        def sum_ints(nums):
            total = 0
            for x in nums:
                total += x
            return total
        """,
        "sum_ints",
    ),
    (
        """
        def sum_floats(nums):
            total = 0.0
            for x in nums:
                total += x
            return total
        """,
        "sum_floats",
    ),
    (
        """
        def extend_list(items):
            out = []
            for item in items:
                out += [item]
            return out
        """,
        "extend_list",
    ),
])
def test_non_string_accumulators_remain_linear(source, func_name):
    res = _analyze(source)
    fn = _scope(res, func_name)

    assert fn["time_complexity"] == "O(n)"
    assert fn["known_time_complexity"] == "O(n)"
    assert fn["tight_bound"] == "Θ(n)"
    assert fn["analysis_status"] == "COMPLETE"
    assert fn["unresolved_costs"] == []
    assert _ops(source).has_string_concat_in_loop is False


# --------------------------------------------------------------------------
# 4. Untyped / dynamic accumulators are reported as PARTIAL / unknown
# --------------------------------------------------------------------------

def test_untyped_dynamic_accumulator_is_partial():
    source = """
        def accumulate(acc, parts):
            for part in parts:
                acc += part
            return acc
    """
    res = _analyze(source)
    fn = _scope(res, "accumulate")

    assert fn["time_complexity"].startswith("Unknown")
    assert fn["known_time_complexity"] == "O(n)"
    assert fn["tight_bound"] == "Unknown"
    assert fn["analysis_status"] == "PARTIAL"
    assert fn["analysis_complete"] is False
    assert fn["cost_model_complete"] is False
    assert fn["confidence"] == "LOW"
    acc_entries = [u for u in fn["unresolved_costs"] if u["operation"] == "loop_accumulator_add"]
    assert len(acc_entries) == 1
    assert acc_entries[0]["context"] == "loop"
    assert any("accumulator" in lim.lower() for lim in fn["limitations"])
    assert not any("string concatenation" in h.lower() for h in res.optimization_suggestions)


def test_branch_mixed_type_accumulator_is_partial():
    source = """
        def mixed_accumulate(flag, parts):
            if flag:
                acc = ""
            else:
                acc = 0
            for part in parts:
                acc += part
            return acc
    """
    res = _analyze(source)
    fn = _scope(res, "mixed_accumulate")

    assert fn["time_complexity"].startswith("Unknown")
    assert fn["known_time_complexity"] == "O(n)"
    assert fn["analysis_status"] == "PARTIAL"
    assert any(u["operation"] == "loop_accumulator_add" for u in fn["unresolved_costs"])


# --------------------------------------------------------------------------
# 5. Constant loops, per-iteration resets, and async loops
# --------------------------------------------------------------------------

def test_constant_bounded_loop_string_concat_stays_constant():
    source = """
        def fixed_concat():
            result = ""
            for _ in range(5):
                result += "a"
            return result
    """
    res = _analyze(source)
    fn = _scope(res, "fixed_concat")

    assert fn["time_complexity"] == "O(1)"
    assert fn["analysis_status"] == "COMPLETE"
    assert _ops(source).has_string_concat_in_loop is False


def test_per_iteration_reset_does_not_grow_across_loop():
    source = """
        def per_iter(parts):
            last = ""
            for part in parts:
                last = ""
                last += part
            return last
    """
    res = _analyze(source)
    fn = _scope(res, "per_iter")

    assert fn["time_complexity"] == "O(n)"
    assert fn["analysis_status"] == "COMPLETE"
    assert _ops(source).has_string_concat_in_loop is False


def test_async_stream_string_concat_remains_partial_unknown():
    source = """
        async def collect(stream):
            result = ""
            async for chunk in stream:
                result += chunk
            return result
    """
    res = _analyze(source)
    fn = _scope(res, "collect")

    assert fn["time_complexity"].startswith("Unknown")
    assert fn["analysis_status"] == "PARTIAL"
    assert "Repeated string concatenation inside async loop" in fn["patterns"]


# --------------------------------------------------------------------------
# 6. End-to-end POST /api/analyze reproduction
# --------------------------------------------------------------------------

def test_api_analyze_string_concat_vs_list_join():
    client = TestClient(app)

    concat_resp = client.post(
        "/api/analyze",
        json={
            "code": textwrap.dedent("""
                def build(parts):
                    result = ""
                    for part in parts:
                        result += part
                    return result
            """).strip(),
        },
    )
    assert concat_resp.status_code == 200
    concat_data = concat_resp.json()
    concat_fn = next(f for f in concat_data["function_analyses"] if f["name"] == "build")
    assert concat_fn["time_complexity"] == "O(n²)"
    assert concat_fn["known_time_complexity"] == "O(n²)"
    assert concat_fn["analysis_status"] == "COMPLETE"
    assert "Repeated string concatenation inside loop (O(n²))" in concat_fn["patterns"]

    join_resp = client.post(
        "/api/analyze",
        json={
            "code": textwrap.dedent("""
                def build_list_join(parts):
                    out = []
                    for part in parts:
                        out.append(part)
                    return "".join(out)
            """).strip(),
        },
    )
    assert join_resp.status_code == 200
    join_data = join_resp.json()
    join_fn = next(f for f in join_data["function_analyses"] if f["name"] == "build_list_join")
    assert join_fn["time_complexity"] == "O(n + k + t)"
    assert join_fn["analysis_status"] == "COMPLETE"

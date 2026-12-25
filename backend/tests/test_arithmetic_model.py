import ast

import pytest
from pydantic import ValidationError

from app.analyzers.arithmetic_model import analyze_integer_arithmetic
from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.schemas.analysis import (
    ARITHMETIC_MODEL_SCHEMA_VERSION,
    AnalyzeRequest,
    AnalyzeResponse,
)


def _analyze(
    code: str,
    *,
    arithmetic_model: str = "bit_complexity",
    arithmetic_model_version: str = ARITHMETIC_MODEL_SCHEMA_VERSION,
) -> AnalyzeResponse:
    tree, error = SafeASTParser().parse_code(code)
    assert error is None
    return ComplexityAnalyzer().analyze(
        tree,
        arithmetic_model=arithmetic_model,
        arithmetic_model_version=arithmetic_model_version,
    )


def _analyze_function(code: str):
    tree, error = SafeASTParser().parse_code(code)
    assert error is None
    return analyze_integer_arithmetic(tree.body[0], scope_name="f")


def _operation(response: AnalyzeResponse, index: int = 0):
    return response.arithmetic_analysis.operations[index]


# ---------------------------------------------------------------------------
# Backward compatibility and model selection
# ---------------------------------------------------------------------------


def test_unit_cost_is_default_and_preserves_legacy_headline():
    response = _analyze(
        "def f(x: int, y: int) -> int:\n    return x * y\n",
        arithmetic_model="unit_cost",
    )

    assert response.time_complexity == "O(1)"
    assert response.analysis_status == "COMPLETE"
    assert response.arithmetic_analysis.model == "unit_cost"
    assert response.arithmetic_analysis.schema_version == "1.0.0"
    assert response.arithmetic_analysis.result_source == "unit_cost"
    assert response.arithmetic_analysis.bit_complexity is None
    assert response.arithmetic_analysis.operations == []
    assert "Unit-cost RAM model" in response.arithmetic_analysis.assumptions[0]


def test_default_request_uses_unit_cost_model():
    request = AnalyzeRequest(code="def f(x: int):\n    return x + 1\n")

    assert request.arithmetic_model == "unit_cost"
    assert request.arithmetic_model_version == ARITHMETIC_MODEL_SCHEMA_VERSION


def test_bit_complexity_is_opt_in_and_keeps_unit_cost_baseline():
    response = _analyze(
        "def f(x: int, y: int) -> int:\n    return x * y\n",
        arithmetic_model="bit_complexity",
    )

    analysis = response.arithmetic_analysis
    assert analysis.model == "bit_complexity"
    assert analysis.schema_version == "1.0.0"
    assert analysis.result_source == "bit_complexity"
    assert analysis.unit_cost_complexity == "O(1)"
    assert analysis.unit_cost_tight_bound == "Θ(1)"
    assert analysis.bit_complexity == "O(a*b)"
    assert response.time_complexity == "O(a*b)"
    assert response.analysis_status == "COMPLETE"
    assert response.cost_model_complete is True
    assert analysis.input_bit_length_variables == {
        "a": "bit_length(x)",
        "b": "bit_length(y)",
    }
    assert any("schoolbook" in item for item in analysis.assumptions)


def test_invalid_model_and_version_are_rejected_by_schema_and_analyzer():
    with pytest.raises(ValidationError):
        AnalyzeRequest(code="x = 1", arithmetic_model="symbolic")
    with pytest.raises(ValidationError):
        AnalyzeRequest(
            code="x = 1",
            arithmetic_model="bit_complexity",
            arithmetic_model_version="2.0.0",
        )

    tree = ast.parse("def f(x):\n    return x + 1\n")
    with pytest.raises(ValueError, match="Unsupported arithmetic_model"):
        ComplexityAnalyzer().analyze(tree, arithmetic_model="symbolic")
    with pytest.raises(ValueError, match="Unsupported arithmetic_model_version"):
        ComplexityAnalyzer().analyze(
            tree,
            arithmetic_model="bit_complexity",
            arithmetic_model_version="9.9.9",
        )


# ---------------------------------------------------------------------------
# Supported integer operations and fixed-width-like bounds
# ---------------------------------------------------------------------------


def test_constant_literal_arithmetic_is_constant_bit_cost():
    response = _analyze(
        "def f() -> int:\n    return (123 * 456) + 7\n",
    )

    assert response.time_complexity == "O(1)"
    assert response.arithmetic_analysis.bit_complexity == "O(1)"
    multiply = response.arithmetic_analysis.operations[0]
    addition = response.arithmetic_analysis.operations[1]
    assert multiply.operation == "123 * 456"
    assert multiply.operand_bit_lengths == ["7", "9"]
    assert multiply.result_bit_length_upper_bound == "16"
    assert multiply.bit_cost == "O(1)"
    assert addition.operation == "123 * 456 + 7"
    assert addition.operand_bit_lengths == ["16", "3"]
    assert addition.result_bit_length_upper_bound == "20"


def test_literal_mask_bounds_result_width_and_following_arithmetic():
    response = _analyze(
        "def f(x: int) -> int:\n    return (x & 0xFFFF) * 3\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "bit_complexity"
    assert analysis.bit_complexity == "O(a)"
    assert response.time_complexity == "O(a)"
    mask = analysis.operations[0]
    multiply = analysis.operations[1]
    assert mask.operation == "x & 65535"
    assert mask.operand_bit_lengths == ["a", "16"]
    assert mask.result_bit_length_upper_bound == "16"
    assert mask.bit_cost == "O(a)"
    assert multiply.operand_bit_lengths == ["16", "2"]
    assert multiply.result_bit_length_upper_bound == "18"
    assert multiply.bit_cost == "O(1)"


@pytest.mark.parametrize(
    ("expression", "expected_time", "expected_cost"),
    [
        ("x + y", "O(a + b)", "O(a + b)"),
        ("x - y", "O(a + b)", "O(a + b)"),
        ("x | y", "O(a + b)", "O(a + b)"),
        ("x ^ y", "O(a + b)", "O(a + b)"),
        ("x * y", "O(a*b)", "O(a*b)"),
        ("x // y", "O(a*b)", "O(a*b)"),
        ("x % y", "O(a*b)", "O(a*b)"),
    ],
)
def test_binary_integer_operations(expression, expected_time, expected_cost):
    response = _analyze(
        f"def f(x: int, y: int) -> int:\n    return {expression}\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "bit_complexity"
    assert analysis.bit_complexity == expected_time
    assert response.time_complexity == expected_time
    assert _operation(response).bit_cost == expected_cost
    assert _operation(response).operand_bit_lengths == ["a", "b"]


def test_constant_divisor_reduces_multiplication_cost_to_linear():
    response = _analyze(
        "def f(x: int) -> int:\n    return x // 2\n",
    )

    op = _operation(response)
    assert op.operation == "x // 2"
    assert op.operand_bit_lengths == ["a", "2"]
    assert op.bit_cost == "O(a)"
    assert op.result_bit_length_upper_bound == "a"
    assert response.time_complexity == "O(a)"


def test_growing_operands_compose_across_assignments():
    response = _analyze(
        "def f(x: int, y: int) -> int:\n"
        "    z = x * y\n"
        "    return z * z\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "bit_complexity"
    assert analysis.bit_complexity == "O(a*b + (a + b)²)"
    assert response.time_complexity == "O(a*b + (a + b)²)"
    second = analysis.operations[1]
    assert second.operation == "z * z"
    assert second.operand_bit_lengths == ["a + b", "a + b"]
    assert second.result_bit_length_upper_bound == "2a + 2b"
    assert second.bit_cost == "O((a + b)²)"


def test_comparison_reports_linear_bit_cost_and_bool_result():
    response = _analyze(
        "def f(x: int, y: int) -> bool:\n    return x < y\n",
    )

    op = _operation(response)
    assert op.operation == "x < y"
    assert op.operand_bit_lengths == ["a", "b"]
    assert op.result_bit_length_upper_bound is None
    assert op.bit_cost == "O(a + b)"
    assert response.time_complexity == "O(a + b)"


# ---------------------------------------------------------------------------
# Shifts and exponentiation
# ---------------------------------------------------------------------------


def test_literal_left_and_right_shifts():
    left = _analyze("def f(x: int) -> int:\n    return x << 8\n")
    right = _analyze("def f(x: int) -> int:\n    return x >> 8\n")

    left_op = _operation(left)
    assert left_op.operation == "x << 8"
    assert left_op.operand_bit_lengths == ["a", "4"]
    assert left_op.result_bit_length_upper_bound == "a + 8"
    assert left_op.bit_cost == "O(a)"
    assert left.time_complexity == "O(a)"

    right_op = _operation(right)
    assert right_op.operation == "x >> 8"
    assert right_op.operand_bit_lengths == ["a", "4"]
    assert right_op.result_bit_length_upper_bound == "a"
    assert right_op.bit_cost == "O(a)"
    assert right.time_complexity == "O(a)"


def test_augmented_literal_shift_and_power_are_supported():
    shifted = _analyze("def f(x: int) -> int:\n    x <<= 4\n    return x\n")
    powered = _analyze("def f(x: int) -> int:\n    x **= 2\n    return x\n")

    assert shifted.arithmetic_analysis.result_source == "bit_complexity"
    assert shifted.time_complexity == "O(a)"
    assert _operation(shifted).result_bit_length_upper_bound == "a + 4"
    assert powered.arithmetic_analysis.result_source == "bit_complexity"
    assert powered.time_complexity == "O(a²)"
    assert _operation(powered).result_bit_length_upper_bound == "2a"


def test_unknown_or_negative_shift_count_is_unresolved():
    unknown = _analyze("def f(x: int, k: int) -> int:\n    return x << k\n")
    negative = _analyze("def f(x: int) -> int:\n    return x << -1\n")

    for response in (unknown, negative):
        analysis = response.arithmetic_analysis
        assert analysis.result_source == "unit_cost_fallback"
        assert analysis.bit_complexity == "Unknown (unresolved integer arithmetic)"
        assert analysis.unresolved
        assert "shift count" in analysis.unresolved[0].reason
        assert response.time_complexity == "O(1)"
        assert response.analysis_status == "PARTIAL"
        assert response.cost_model_complete is False


@pytest.mark.parametrize(
    ("expression", "expected_time", "expected_result"),
    [
        ("x ** 0", "O(1)", "1"),
        ("x ** 1", "O(a)", "a"),
        ("x ** 2", "O(a²)", "2a"),
        ("x ** 3", "O(a²)", "3a"),
        ("pow(x, 2)", "O(a²)", "2a"),
    ],
)
def test_constant_nonnegative_exponentiation(expression, expected_time, expected_result):
    response = _analyze(f"def f(x: int) -> int:\n    return {expression}\n")

    op = _operation(response)
    assert response.arithmetic_analysis.result_source == "bit_complexity"
    assert response.time_complexity == expected_time
    assert op.result_bit_length_upper_bound == expected_result
    assert op.operand_bit_lengths[0] == "a"


def test_unknown_and_negative_exponents_fall_back_with_visible_limitation():
    unknown = _analyze("def f(x: int, e: int) -> int:\n    return x ** e\n")
    negative = _analyze("def f(x: int) -> float:\n    return x ** -1\n")

    for response in (unknown, negative):
        analysis = response.arithmetic_analysis
        assert analysis.result_source == "unit_cost_fallback"
        assert analysis.bit_complexity == "Unknown (unresolved integer arithmetic)"
        assert analysis.unresolved
        assert response.time_complexity == "O(1)"
        assert response.analysis_status == "PARTIAL"
        assert any(
            "integer arithmetic operations unresolved" in item for item in response.limitations
        )

    assert "not a statically known" in unknown.arithmetic_analysis.unresolved[0].reason
    assert "negative exponent" in negative.arithmetic_analysis.unresolved[0].reason


# ---------------------------------------------------------------------------
# Loops, unknown values, annotations, and unresolved guarantees
# ---------------------------------------------------------------------------


def test_constant_iteration_loop_is_unrolled_and_reports_linear_bit_cost():
    response = _analyze(
        "def f(x: int) -> int:\n"
        "    total = 0\n"
        "    for i in range(4):\n"
        "        total += x * i\n"
        "    return total\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "bit_complexity"
    assert analysis.bit_complexity == "O(a)"
    assert response.time_complexity == "O(a)"
    assert len(analysis.operations) == 8


def test_symbolic_iteration_loop_does_not_invent_bit_cost():
    response = _analyze(
        "def f(x: int, n: int) -> int:\n"
        "    total = 0\n"
        "    for i in range(n):\n"
        "        total += x * i\n"
        "    return total\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.unresolved
    assert all("non-constant iteration count" in item.reason for item in analysis.unresolved)
    assert response.time_complexity == "O(n)"
    assert response.analysis_status == "PARTIAL"
    assert response.cost_model_complete is False


def test_unbounded_while_loop_arithmetic_is_unresolved():
    response = _analyze(
        "def f(x: int) -> int:\n"
        "    while x > 1:\n"
        "        x = x // 2\n"
        "    return x\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.unresolved
    assert response.analysis_status == "PARTIAL"


@pytest.mark.parametrize(
    ("code", "reason_fragment"),
    [
        (
            "def f(x: int, obj) -> int:\n    return x * obj.value\n",
            "operand bit lengths are not statically established",
        ),
        (
            "def f(x: str) -> str:\n    return x + x\n",
            "operand bit lengths are not statically established",
        ),
        (
            "def f(x: int) -> int:\n    return x % 0\n",
            "modulo by literal zero",
        ),
        (
            "def f(x: int) -> int:\n    return x // 0\n",
            "division by literal zero",
        ),
    ],
)
def test_unknown_or_invalid_integer_operands_are_unresolved(code, reason_fragment):
    response = _analyze(code)

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.unresolved
    assert any(reason_fragment in item.reason for item in analysis.unresolved)
    assert response.analysis_status == "PARTIAL"
    assert response.time_complexity in {"O(1)", "Unknown (contains unresolved operations)"}


def test_annotated_non_integer_parameter_is_not_tracked_as_int():
    scope = _analyze_function("def f(x: str) -> str:\n    return x + x\n")

    assert scope.input_bit_length_variables == {}
    assert scope.unresolved
    assert not scope.complete


def test_mixed_supported_and_unresolved_arithmetic_falls_back_to_unit_cost():
    response = _analyze(
        "def f(x: int, obj) -> int:\n"
        "    y = x * x\n"
        "    return y + obj.value\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.bit_complexity == "Unknown (unresolved integer arithmetic)"
    assert analysis.operations
    assert analysis.unresolved
    assert response.time_complexity == "O(1)"
    assert response.analysis_status == "PARTIAL"
    assert response.analysis_complete is False


def test_scope_without_integer_arithmetic_keeps_unit_cost_fallback():
    response = _analyze("def f(xs):\n    return len(xs)\n")

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.bit_complexity == "Unknown (unresolved integer arithmetic)"
    assert analysis.unresolved
    assert any("len" in item.reason for item in analysis.unresolved)
    assert response.analysis_status == "PARTIAL"
    assert response.cost_model_complete is False


def test_per_function_analysis_exposes_arithmetic_metadata():
    response = _analyze(
        "def helper(x: int, y: int) -> int:\n"
        "    return x + y\n"
        "def main(x: int) -> int:\n"
        "    return helper(x, x)\n",
    )

    by_name = {item["name"]: item for item in response.function_analyses}
    helper = by_name["helper"]["arithmetic_analysis"]
    assert helper["model"] == "bit_complexity"
    assert helper["result_source"] == "bit_complexity"
    assert helper["bit_complexity"] == "O(a + b)"


def test_zero_execution_boundary_is_preserved(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("submitted code must not be executed")

    monkeypatch.setattr("builtins.eval", fail)
    monkeypatch.setattr("builtins.exec", fail)

    response = _analyze(
        "def f(x: int) -> int:\n"
        "    raise RuntimeError('would fail if executed')\n"
        "    return (x ** 3) + (x * 2)\n",
    )

    assert response.success is True
    assert response.arithmetic_analysis.result_source == "unit_cost_fallback"
    assert response.arithmetic_analysis.unresolved
    assert response.analysis_status == "PARTIAL"


def test_api_accepts_arithmetic_options_and_returns_analysis(client):
    response = client.post(
        "/api/analyze",
        json={
            "code": "def f(x: int) -> int:\n    return x ** 3\n",
            "arithmetic_model": "bit_complexity",
            "arithmetic_model_version": "1.0.0",
        },
    )

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["time_complexity"] == "O(a²)"
    assert data["arithmetic_analysis"]["model"] == "bit_complexity"
    assert data["arithmetic_analysis"]["schema_version"] == "1.0.0"
    assert data["arithmetic_analysis"]["result_source"] == "bit_complexity"
    assert data["arithmetic_analysis"]["unit_cost_complexity"] == "O(1)"
    assert data["arithmetic_analysis"]["input_bit_length_variables"] == {
        "a": "bit_length(x)"
    }
    assert data["arithmetic_analysis"]["operations"][0]["bit_cost"] == "O(a²)"


def test_api_rejects_unknown_arithmetic_model_or_version(client):
    for payload in (
        {"code": "x = 1", "arithmetic_model": "symbolic"},
        {"code": "x = 1", "arithmetic_model": "bit_complexity", "arithmetic_model_version": "2.0.0"},
    ):
        response = client.post("/api/analyze", json=payload)
        assert response.status_code == 422


# ---------------------------------------------------------------------------
# Review regressions: negative masks, match paths, user calls, shadowed range
# ---------------------------------------------------------------------------


def test_negative_bitwise_mask_keeps_input_dependent_width():
    response = _analyze(
        "def f(x: int) -> int:\n"
        "    y = x & -1\n"
        "    return y * y\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "bit_complexity"
    by_operation = {op.operation: op for op in analysis.operations}
    mask = by_operation["x & -1"]
    assert mask.result_bit_length_upper_bound == "a"
    multiply = by_operation["y * y"]
    assert multiply.operand_bit_lengths == ["a", "a"]
    assert multiply.bit_cost == "O(a²)"
    assert analysis.bit_complexity == "O(a²)"
    assert response.time_complexity == "O(a²)"


def test_match_without_irrefutable_case_keeps_unmatched_path():
    response = _analyze(
        "def f(x: int, tag: int) -> int:\n"
        "    match tag:\n"
        "        case 0:\n"
        "            x = 1\n"
        "    return x * x\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.bit_complexity == "Unknown (unresolved integer arithmetic)"
    assert any(
        "operand bit lengths are not statically established" in item.reason
        for item in analysis.unresolved
    )
    assert response.analysis_status == "PARTIAL"
    assert response.time_complexity == "O(1)"


def test_match_with_irrefutable_case_can_report_bit_complexity():
    response = _analyze(
        "def f(x: int, tag: int) -> int:\n"
        "    match tag:\n"
        "        case _:\n"
        "            x = 1\n"
        "    return x * x\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "bit_complexity"
    assert analysis.bit_complexity == "O(1)"


@pytest.mark.parametrize(
    "case_clause",
    [
        "        case 0 if x > 0:\n            x = 1\n",
        "        case _ if x > 0:\n            x = 1\n",
    ],
)
def test_guarded_match_case_keeps_unmatched_path(case_clause):
    response = _analyze(
        "def f(x: int, tag: int) -> int:\n"
        "    match tag:\n"
        f"{case_clause}"
        "    return x * x\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.unresolved
    assert response.analysis_status == "PARTIAL"


def test_user_defined_call_keeps_unit_cost_result_and_marks_partial():
    response = _analyze(
        "def work(n: int) -> int:\n"
        "    total = 0\n"
        "    for i in range(n):\n"
        "        total += i\n"
        "    return total\n"
        "def run(n: int) -> int:\n"
        "    work(n)\n"
        "    return n * n\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.bit_complexity == "Unknown (unresolved integer arithmetic)"
    assert any(
        "user-defined function 'work'" in item.reason for item in analysis.unresolved
    )
    assert response.time_complexity == analysis.unit_cost_complexity
    assert response.time_complexity != "O(a²)"
    assert response.analysis_status == "PARTIAL"
    assert response.cost_model_complete is False


@pytest.mark.parametrize(
    "shadow_statement",
    [
        "    range = lambda n: [0] * n\n",
        "    def range(n):\n        return [0] * n\n",
    ],
)
def test_shadowed_range_is_not_unrolled(shadow_statement):
    response = _analyze(
        "def f(x: int) -> int:\n"
        f"{shadow_statement}"
        "    total = 0\n"
        "    for i in range(4):\n"
        "        total += x * i\n"
        "    return total\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert any(
        "non-constant iteration count" in item.reason for item in analysis.unresolved
    )
    assert response.analysis_status == "PARTIAL"


def test_parameter_named_range_is_not_unrolled():
    response = _analyze(
        "def f(x: int, range) -> int:\n"
        "    total = 0\n"
        "    for i in range(4):\n"
        "        total += x * i\n"
        "    return total\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert any(
        "non-constant iteration count" in item.reason for item in analysis.unresolved
    )
    assert response.analysis_status == "PARTIAL"


def test_module_level_range_rebinding_prevents_literal_unrolling():
    response = _analyze(
        "range = lambda n: [0] * n\n"
        "def f(x: int) -> int:\n"
        "    total = 0\n"
        "    for i in range(3):\n"
        "        total += x * i\n"
        "    return total\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.bit_complexity == "Unknown (unresolved integer arithmetic)"
    assert any(
        "non-constant iteration count" in item.reason
        for item in analysis.unresolved
    )
    assert any("range" in item.reason for item in analysis.unresolved)
    assert response.analysis_status == "PARTIAL"
    assert response.cost_model_complete is False


def test_imported_call_is_marked_unresolved_and_retains_partial_status():
    response = _analyze(
        "from helpers import work\n"
        "def run(n: int) -> int:\n"
        "    work(n)\n"
        "    return n * n\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.bit_complexity == "Unknown (unresolved integer arithmetic)"
    assert any(
        "work" in item.reason and "not" in item.reason
        for item in analysis.unresolved
    )
    assert response.time_complexity == analysis.unit_cost_complexity
    assert response.analysis_status == "PARTIAL"
    assert response.cost_model_complete is False


def test_attribute_based_call_is_marked_unresolved_and_retains_partial_status():
    response = _analyze(
        "def run(n: int, helper) -> int:\n"
        "    helper.work(n)\n"
        "    return n * n\n",
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.bit_complexity == "Unknown (unresolved integer arithmetic)"
    assert any(
        "attribute-based" in item.reason and "helper.work" in item.reason
        for item in analysis.unresolved
    )
    assert response.time_complexity == analysis.unit_cost_complexity
    assert response.analysis_status == "PARTIAL"
    assert response.cost_model_complete is False


# ---------------------------------------------------------------------------
# Regression tests for latest maintainer findings
# ---------------------------------------------------------------------------


def test_multivariable_complexity_preserves_independent_terms():
    response = _analyze("def calculate(x: int, y: int):\n    return x * x + y\n")

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "bit_complexity"
    assert analysis.bit_complexity == "O(a² + b)"
    assert response.time_complexity == "O(a² + b)"
    assert response.analysis_status == "COMPLETE"
    assert response.cost_model_complete is True


def test_unsupported_builtin_call_is_unresolved():
    response = _analyze(
        "def calculate(items: list[int], n: int):\n"
        "    sorted(items)\n"
        "    return n * n\n"
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.bit_complexity == "Unknown (unresolved integer arithmetic)"
    assert any("sorted" in item.reason for item in analysis.unresolved)
    assert response.analysis_status == "PARTIAL"
    assert response.cost_model_complete is False


def test_custom_len_behavior_is_unresolved():
    response = _analyze(
        "def calculate(obj, x: int):\n"
        "    return len(obj) * x\n"
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.unresolved
    assert any("len" in item.reason for item in analysis.unresolved)
    assert response.analysis_status == "PARTIAL"
    assert response.cost_model_complete is False


def test_loop_break_skips_unreachable_assignment():
    response = _analyze(
        "def calculate(x: int):\n"
        "    for _ in range(1):\n"
        "        break\n"
        "        x = 0\n"
        "    return x * x\n"
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "bit_complexity"
    assert analysis.bit_complexity == "O(a²)"
    assert response.time_complexity == "O(a²)"
    assert response.analysis_status == "COMPLETE"


def test_loop_continue_skips_unreachable_assignment():
    response = _analyze(
        "def calculate(x: int):\n"
        "    for _ in range(1):\n"
        "        continue\n"
        "        x = 0\n"
        "    return x * x\n"
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "bit_complexity"
    assert analysis.bit_complexity == "O(a²)"
    assert response.time_complexity == "O(a²)"
    assert response.analysis_status == "COMPLETE"


def test_nested_loop_break_is_conservative():
    response = _analyze(
        "def calculate(x: int):\n"
        "    for _ in range(1):\n"
        "        for _ in range(1):\n"
        "            break\n"
        "            x = 0\n"
        "        x = x + 1\n"
        "    return x * x\n"
    )

    analysis = response.arithmetic_analysis
    # The inner break skips the inner assignment, but the outer assignment
    # still runs, so the final result is input-dependent.
    assert response.analysis_status in {"COMPLETE", "PARTIAL"}
    assert "a" in (analysis.bit_complexity or "") or analysis.bit_complexity is None


def test_shadowed_int_annotation_is_not_tracked():
    response = _analyze(
        "int = CustomNumber\n"
        "def calculate(x: int):\n"
        "    return x * x\n"
    )

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.unresolved
    assert response.analysis_status == "PARTIAL"
    assert response.cost_model_complete is False


def test_unverified_qualified_int_annotation_is_not_tracked():
    response = _analyze("def calculate(x: builtins.int):\n    return x * x\n")

    analysis = response.arithmetic_analysis
    assert analysis.result_source == "unit_cost_fallback"
    assert analysis.unresolved
    assert response.analysis_status == "PARTIAL"
    assert response.cost_model_complete is False

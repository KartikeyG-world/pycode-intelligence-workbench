"""Issue #342: slices, concatenation and repetition of proven lists and tuples."""

import ast

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer

HEADER = "def f(a: list, b: list, c: tuple, n: int, k: int):\n"


def analyze(body):
    tree = ast.parse(HEADER + "    " + body + "\n")
    before = ast.dump(tree, include_attributes=True)
    result = ComplexityAnalyzer().analyze(tree)
    assert ast.dump(tree, include_attributes=True) == before
    return result


@pytest.mark.parametrize("body", [
    "return a[:]",
    "return a[1:]",
    "return a[::2]",
    "return a[:n]",
    "return c[1:]",
    "return a + [1]",
    "return c + c",
    "return a * 2",
    "return a + a",
    "return 2 * a",
])
def test_input_sized_copy_is_linear_time_and_space(body):
    result = analyze(body)
    assert result.time_complexity == "O(n)"
    assert result.space_complexity == "O(n)"
    assert result.confidence == "HIGH"


@pytest.mark.parametrize("body", [
    "return a[:3]",
    "return a[1:4]",
    "return [1, 2] * 3",
    "return [1] + [2]",
    "return [] * n",
    "return [*[]] * n",
    "return len(a)",
])
def test_constant_sized_or_empty_results_stay_constant(body):
    result = analyze(body)
    assert result.time_complexity == "O(1)"
    assert result.space_complexity == "O(1)"


@pytest.mark.parametrize("body, bound", [
    ("return a + b", "O(n + m)"),
    ("joined = a + b\n    return joined", "O(n + m)"),
    ("return a[1:] + b", "O(n + m)"),
    ("return a * k", "O(n*m)"),
    ("return k * a", "O(n*m)"),
    ("return a * (k + 1)", "O(n*m)"),
    ("return c * k", "O(n*m)"),
    ("return a * len(a)", "O(n²)"),
    ("return (a + b) * k", "O(n*k + m*k)"),
])
def test_independent_operand_sizes_are_kept(body, bound):
    result = analyze(body)
    assert result.time_complexity == bound
    assert result.space_complexity == bound
    assert result.confidence == "HIGH"


def test_in_place_extension_costs_only_the_added_elements():
    in_place = analyze("a += b\n    return a")
    assert in_place.time_complexity == "O(m)"
    assert in_place.space_complexity == "O(1)"
    allocating = analyze("a = a + b\n    return a")
    assert allocating.space_complexity != "O(1)"


def test_each_symbol_is_explained():
    result = analyze("return a + b")
    patterns = " ".join(str(f) for f in result.function_analyses)
    assert "n = size of 'a'" in patterns
    assert "m = size of 'b'" in patterns


def test_extension_by_a_literal_stays_constant():
    result = analyze("a += [1]\n    return a")
    assert result.time_complexity == "O(1)"


def test_list_repetition_allocation_is_not_counted_twice():
    result = analyze("return [0] * n")
    assert result.time_complexity == "O(n)"
    assert result.space_complexity == "O(n)"
    assert "sequence_operator" not in str(result.function_analyses)


def test_concatenation_inside_a_loop_is_charged_per_iteration():
    result = analyze("for x in a:\n        joined = a + b")
    assert result.time_complexity == "O(n² + n*m)"
    assert result.space_complexity == "O(n + m)"


def test_growing_concatenation_in_a_loop():
    result = analyze("res = []\n    for x in a:\n        res = res + b\n    return res")
    assert result.time_complexity == "O(n²*m)"
    assert result.space_complexity == "O(n*m)"
    one_at_a_time = analyze("res = []\n    for x in a:\n        res = res + [x]\n    return res")
    assert one_at_a_time.time_complexity == "O(n²)"
    assert one_at_a_time.space_complexity == "O(n)"


def test_recursive_slice_keeps_the_recurrence_symbol():
    code = "def f(a: list):\n    if not a:\n        return 0\n    return 1 + f(a[1:])\n"
    assert ComplexityAnalyzer().analyze(ast.parse(code)).time_complexity == "O(a)"


def test_unannotated_receiver_is_not_treated_as_a_list():
    tree = ast.parse("def f(items):\n    return items[:]\n")
    result = ComplexityAnalyzer().analyze(tree)
    assert result.time_complexity != "O(n)"


def test_custom_getitem_receiver_is_not_priced_as_a_list_copy():
    code = (
        "class View:\n"
        "    def __getitem__(self, key):\n"
        "        return 1\n"
        "def f(v: View):\n"
        "    return v[:]\n"
    )
    result = ComplexityAnalyzer().analyze(ast.parse(code))
    fn = next(x for x in result.function_analyses if x["name"] == "f")
    assert fn["space_complexity"] == "O(1)"


def test_copies_inside_deferred_lambdas_are_not_charged_eagerly():
    tree = ast.parse("def register(cb):\n    pass\n\ndef f(a: list, b: list):\n    register(lambda: a + b)\n")
    result = ComplexityAnalyzer().analyze(tree)
    fn = next(x for x in result.function_analyses if x["name"] == "f")
    assert fn["space_complexity"] == "O(1)"


def test_sequence_copy_is_not_executed(tmp_path):
    marker = tmp_path / "executed"
    code = f"open({str(marker)!r}, 'w').close()\n" + HEADER + "    return a + b\n"
    result = ComplexityAnalyzer().analyze(ast.parse(code))
    fn = next(x for x in result.function_analyses if x["name"] == "f")
    assert fn["time_complexity"] == "O(n + m)"
    assert not marker.exists()

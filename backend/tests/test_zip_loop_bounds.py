"""Iteration bounds of loops over the built-in ``zip`` (issue #378)."""
import ast

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.loop_analyzer import LoopAnalyzer


def analyze(source: str):
    return ComplexityAnalyzer().analyze(ast.parse(source))


def loop_over(iterable: str, params: str = "", prefix: str = ""):
    """The analysis and its only loop, for one counting loop over ``iterable``."""
    result = analyze(
        f"{prefix}def f({params}):\n    total = 0\n    for item in {iterable}:\n        total += 1\n    return total\n"
    )
    return result, result.loops[0]


@pytest.mark.parametrize("iterable, count", [
    ("zip([1, 2, 3], (4, 5))", 2),
    ("zip([1, 2, 3], (4, 5, 6), range(7))", 3),
    ("zip(range(2, 10, 3), 'abcdef')", 3),
    ("zip({1, 1, 2}, [1, 2, 3])", 2),
    ("zip({'a': 1, 'b': 2}.items(), range(9))", 2),
    ("zip(enumerate([1, 2, 3], 5), reversed([1, 2, 3, 4]))", 3),
    ("zip(zip([1, 2], [3]), range(5))", 1),
    ("zip(*[[1, 2], [3, 4, 5]])", 2),
    ("zip([], [1])", 0),
    ("zip()", 0),
])
def test_known_lengths_give_the_exact_shortest_length(iterable, count):
    result, loop = loop_over(iterable)
    assert (loop["bound_status"], loop["iteration_bound"]) == ("exact", count)
    assert loop["bound_limitations"] == []
    assert result.time_complexity == "O(1)"
    assert result.analysis_status == "COMPLETE"


@pytest.mark.parametrize("iterable, actual", [
    ("zip([1, 2, 3], (4, 5))", zip([1, 2, 3], (4, 5))),
    ("zip(range(2, 10, 3), 'abcdef')", zip(range(2, 10, 3), "abcdef")),
    ("zip(range(5, 0, -2), range(9))", zip(range(5, 0, -2), range(9))),
])
def test_exact_counts_match_python(iterable, actual):
    assert loop_over(iterable)[1]["iteration_bound"] == len(list(actual))


@pytest.mark.parametrize("params, iterable", [
    ("a: list, b: list", "zip(a, b)"),
    ("a: list, b: tuple, n", "zip(a, b, range(n))"),
    ("n", "zip(range(n), range(n))"),
    ("a: list", "zip(a, a[1:])"),
    ("d: dict", "zip(d.keys(), d.values())"),
])
def test_proven_symbolic_inputs_are_linear(params, iterable):
    result, loop = loop_over(iterable, params)
    assert loop["bound_status"] == "bounded"
    assert loop["iteration_bound"] is None
    assert result.time_complexity == "O(n)"
    assert result.analysis_status == "COMPLETE"


def test_lower_degree_input_wins():
    assert loop_over("zip(range(n * n), a)", "n, a: list")[0].time_complexity == "O(n)"
    assert loop_over("zip(range(n * n), range(n * n))", "n")[0].time_complexity == "O(n²)"


@pytest.mark.parametrize("other", ["unknown", "(x for x in unknown)", "load()", "*unknown"])
def test_one_fixed_input_bounds_an_unknown_one(other):
    result, loop = loop_over(f"zip([1, 2], {other})", "unknown")
    assert (loop["bound_status"], loop["iteration_bound"]) == ("bounded", 2)
    assert "no proven length" in loop["bound_limitations"][0]
    assert loop["complexity_class"] == "O(1)"


def test_an_upper_bound_is_not_reported_as_tight():
    result, loop = loop_over("zip(a, (x for x in b))", "a: list, b")
    assert loop["bound_status"] == "bounded"
    assert result.time_complexity == "O(n)"
    assert not (result.tight_bound or "").startswith("Θ")


@pytest.mark.parametrize("iterable, count, status, note", [
    ("zip([1, 2], (3, 4), strict=True)", 2, "exact", None),
    ("zip([1, 2, 3], (3, 4), strict=False)", 2, "exact", None),
    ("zip([1, 2, 3], strict=True)", 3, "exact", None),
    ("zip([1, 2, 3], (3, 4), strict=True)", 2, "bounded", "raises ValueError here"),
    ("zip([1, 2, 3], a, strict=True)", 3, "bounded", "which is not proven"),
    ("zip(a, b, strict=True)", None, "bounded", "which is not proven"),
    ("zip([1], [2, 3], strict=flag)", 1, "bounded", "A true 'strict' argument"),
])
def test_strict_mode_reports_unproven_equality(iterable, count, status, note):
    result, loop = loop_over(iterable, "a: list, b: list, flag")
    assert (loop["iteration_bound"], loop["bound_status"]) == (count, status)
    if note is None:
        assert loop["bound_limitations"] == []
        assert not any("strict" in text for text in result.limitations)
    else:
        assert any(note in text for text in loop["bound_limitations"])
        assert any(note in text for text in result.limitations)


@pytest.mark.parametrize("iterable", [
    "zip(*rows)",
    "zip((x for x in rows))",
    "zip(load(rows), load(rows))",
    "zip([1, 2], **rows)",
])
def test_unproven_inputs_stay_unresolved(iterable):
    result, loop = loop_over(iterable, "rows")
    assert loop["bound_status"] == "unresolved"
    assert loop["complexity_class"] == "Unknown"
    assert result.analysis_status == "PARTIAL"


def test_invalid_range_is_not_a_bound():
    result, loop = loop_over("zip(range(0, n, 0))", "n")
    assert loop["complexity_class"] == "Unknown"
    assert result.analysis_status == "PARTIAL"


@pytest.mark.parametrize("params, prefix", [
    ("a: list, b: list", "def zip(a, b):\n    return a\n"),
    ("a: list, b: list", "from other import zip\n"),
    ("a: list, b: list, zip", ""),
])
def test_shadowed_zip_gets_no_zip_evidence(params, prefix):
    assert "bound_status" not in loop_over("zip(a, b)", params, prefix)[1]


@pytest.mark.parametrize("params, prefix", [("a, b", ""), ("a, b", "class Rows(list):\n    pass\n")])
def test_unproven_names_keep_the_general_input_model(params, prefix):
    """Like ``for x in a``, a bare parameter is modelled as input-sized without a proof."""
    result, loop = loop_over("zip(a, b)", params, prefix)
    assert "bound_status" not in loop
    assert result.time_complexity == "O(n)"


def test_rebound_name_is_not_proven():
    result = analyze(
        "def f(flag, other):\n    a = [1]\n    if flag:\n        a = other\n"
        "    for x in zip(a, a):\n        print(x)\n"
    )
    assert "bound_status" not in result.loops[0]


def test_nested_loops_compose():
    nested = "def f({}):\n    total = 0\n    for i in {}:\n        for x in {}:\n            total += 1\n    return total\n"
    both = analyze(nested.format("a: list, b: list", "zip(a, b)", "zip(a, b)"))
    assert both.time_complexity == "O(n²)"
    fixed_inner = analyze(nested.format("a: list, b: list", "zip(a, b)", "zip(a, [1, 2])"))
    assert fixed_inner.time_complexity == "O(n)"
    triangular = analyze(nested.format("n", "range(n)", "zip(range(i), range(i))"))
    assert triangular.time_complexity == "O(n²)"


def test_early_exit_makes_a_count_an_upper_bound():
    result = analyze("def f():\n    for x in zip([1, 2], [3, 4]):\n        break\n")
    loop = result.loops[0]
    assert (loop["bound_status"], loop["iteration_bound"]) == ("bounded", 2)
    assert loop["bound_limitations"] == ["The consumer may exit early."]


def test_cost_evidence_carries_the_bound_and_its_limits():
    result, _ = loop_over("zip([1, 2, 3], a, strict=True)", "a: list")
    record = next(e for e in result.cost_evidence if e.operation_kind == "loop")
    assert record.operation_bound == "O(1)"
    assert any("strict=True raises ValueError" in text for text in record.limitations)


def test_loop_analyzer_alone_collects_its_own_evidence():
    loops = LoopAnalyzer().analyze(ast.parse("for x in zip([1, 2, 3], [4]):\n    print(x)\n"))
    assert loops[0].zip_bound.count == 1


def test_analysis_does_not_change_the_tree():
    tree = ast.parse("def f(a: list):\n    return [x for x in zip(a, *[[1, 2], a], strict=True)]\n")
    before = ast.dump(tree, include_attributes=True)
    ComplexityAnalyzer().analyze(tree)
    assert ast.dump(tree, include_attributes=True) == before

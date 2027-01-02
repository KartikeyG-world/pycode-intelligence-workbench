"""While-loop progress made through local helper calls (issue #319)."""

import ast
import textwrap

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.loop_analyzer import LoopAnalyzer


def _analyze(source: str):
    """The response, its while loop and the analysis of ``process``."""
    result = ComplexityAnalyzer().analyze(ast.parse(textwrap.dedent(source)))
    process = {fa["name"]: fa for fa in result.function_analyses}["process"]
    loop, = [entry for entry in result.loops if entry["type"] == "while"]
    return result, loop, process


def _nonlocal(update: str, test: str = "n > 1", call: str = "shrink()", start: str = "") -> str:
    return (
        "def process(n, limit, flag, items):\n"
        "    total = 0\n"
        f"    {start or 'pass'}\n"
        "    def shrink():\n"
        "        nonlocal n, total\n"
        f"        {update}\n"
        f"    while {test}:\n"
        f"        {call}\n"
    )


def _assert_unproven(source: str, reason: str = ""):
    result, loop, process = _analyze(source)
    assert loop["complexity_class"] == "Unknown"
    assert loop["bound_symbol"] == "unknown"
    assert loop["is_halving"] is False
    assert "helper_updates" not in loop
    assert "no proven iteration bound" in loop["reasoning"]
    assert reason in loop["reasoning"]
    assert process["time_complexity"] != "O(log n)"
    assert result.analysis_status == "PARTIAL"


# ------------------------------------------------------------------------------
# Proven progress
# ------------------------------------------------------------------------------

@pytest.mark.parametrize("update", [
    "n //= 2", "n >>= 1", "n = n // 3", "n /= 2", "n = n >> 2",
    "'''docstring'''; n //= 2; return",
    "total += 1; n //= 2; return n",
    "n //= 2; n -= 1",
    "n //= 2; return; n *= 4",  # the last statement is unreachable
])
def test_nonlocal_helper_that_divides_the_variable_is_logarithmic(update):
    result, loop, process = _analyze(_nonlocal(update))
    assert loop["complexity_class"] == "O(log n)"
    assert loop["is_halving"] is True
    assert loop["variable"] == "n"
    assert process["time_complexity"] == "O(log n)"
    assert result.analysis_status == "COMPLETE"


@pytest.mark.parametrize("update", ["n -= 1", "n = n - 3", "n += -1", "n = -2 + n"])
def test_nonlocal_helper_that_decrements_the_variable_is_linear(update):
    result, loop, process = _analyze(_nonlocal(update, "n > 0"))
    assert loop["complexity_class"] == "O(n)"
    assert loop["variable"] == "n"
    assert "linear O(n)" in loop["reasoning"]
    assert process["time_complexity"] == "O(n)"
    assert result.analysis_status == "COMPLETE"


@pytest.mark.parametrize("test", ["n > 1", "1 < n", "n >= 1", "n > 0", "n > 1 and flag", "0 < n < limit"])
def test_conditions_that_division_must_end(test):
    assert _analyze(_nonlocal("n //= 2", test))[1]["complexity_class"] == "O(log n)"


def test_counter_that_grows_to_an_unchanged_limit():
    source = """
        def process(limit):
            i = {start}
            def step():
                nonlocal i
                i {op} 2
            while i < limit:
                step()
    """
    doubled = _analyze(source.format(start=1, op="*="))[1]
    assert (doubled["complexity_class"], doubled["variable"]) == ("O(log n)", "i")
    added = _analyze(source.format(start=0, op="+="))[1]
    assert (added["complexity_class"], added["bound_symbol"]) == ("O(n)", "limit")


def test_global_variable_with_a_unique_binding():
    source = """
        n = 1024
        def shrink():
            global n
            n //= 2
        def process():
            while n > 1:
                shrink()
    """
    assert _analyze(source)[1]["complexity_class"] == "O(log n)"


def test_module_level_loop():
    source = "n = 64\ndef shrink():\n    global n\n    n //= 2\nwhile n > 1:\n    shrink()\n"
    result = ComplexityAnalyzer().analyze(ast.parse(source))
    assert result.loops[0]["complexity_class"] == "O(log n)"
    assert result.time_complexity == "O(log n)"


def test_loop_in_a_sibling_helper_shares_the_binding():
    source = """
        def outer(n):
            def shrink():
                nonlocal n
                n //= 2
            def process():
                while n > 1:
                    shrink()
            process()
    """
    assert _analyze(source)[1]["complexity_class"] == "O(log n)"


def test_other_calls_are_allowed_when_only_the_helper_can_write_the_variable():
    source = _nonlocal("n //= 2", call="print(n); items.append(n); shrink()")
    assert _analyze(source)[1]["complexity_class"] == "O(log n)"


# ------------------------------------------------------------------------------
# Composition of several updates
# ------------------------------------------------------------------------------

TWO_HELPERS = """
def process(n, flag):
    def first():
        nonlocal n
        {first}
    def second():
        nonlocal n
        {second}
    while n > 1:
        {body}
"""


@pytest.mark.parametrize("first, second, body, expected", [
    ("n -= 1", "n //= 2", "first(); second()", "O(log n)"),
    ("n -= 1", "n -= 2", "first(); second()", "O(n)"),
    # the division may never run, so only the subtraction counts
    ("n -= 1", "n //= 2", "first()\n        if flag: second()", "O(n)"),
    ("n //= 2", "n -= 1", "first(); n -= 1", "O(log n)"),
])
def test_updates_in_one_direction_compose(first, second, body, expected):
    source = TWO_HELPERS.format(first=first, second=second, body=body)
    assert _analyze(source)[1]["complexity_class"] == expected


@pytest.mark.parametrize("first, second, body", [
    ("n //= 2", "n *= 2", "first(); second()"),
    ("n //= 2", "n += 1", "first()\n        if flag: second()"),
    ("n //= 2", "n = 100", "first(); second()"),
    ("n //= 2", "n = 100", "first(); print(flag)"),  # print could reach second
    ("n //= 2", "n *= 2", "n //= 2; second()"),  # the loop's own update is undone
    ("n //= 2", "n //= 2", "first(); n += 5"),
])
def test_any_update_in_the_wrong_direction_blocks_the_bound(first, second, body):
    _assert_unproven(TWO_HELPERS.format(first=first, second=second, body=body))


# ------------------------------------------------------------------------------
# Unproven progress
# ------------------------------------------------------------------------------

@pytest.mark.parametrize("update, test, reason", [
    ("total //= 2", "n > 1", "no helper called directly by the loop updates 'n'"),
    ("n *= 2", "n > 1", "away from the limit"),
    ("n += 1", "n > 1", "away from the limit"),
    ("n //= 2", "n < limit", "away from the limit"),
    ("pass", "n > 1", "no helper called directly"),
    ("n //= 1", "n > 1", "not proven"),
    ("n -= 0", "n > 1", "not proven"),
    ("n = n", "n > 1", "not proven"),
    ("n //= total", "n > 1", "not proven"),
    ("n -= limit", "n > 1", "not proven"),
    ("n = 0", "n > 1", "not proven"),
    ("n = total = 5", "n > 1", "not proven"),
    ("n //= -2", "n > 1", "not proven"),
    ("n -= True", "n > 1", "not proven"),
    ("del n", "n > 1", "not a simple unconditional update"),
    # division stops at 0, which must end the loop
    ("n //= 2", "n >= 0", "stops at 0"),
    ("n //= 2", "n > -5", "stops at 0"),
    ("n //= 2", "n > limit", "stops at 0"),
    ("n /= 2", "n > 0", "true division"),
    # growth from an unknown start: 0 * 2 stays 0
    ("n *= 2", "n < 100", "positive start"),
    ("n //= 2", "n", "not a comparison"),
    ("n //= 2", "n != 1", "not a comparison"),
    ("n //= 2", "n > 1 or flag", "not a comparison"),
    ("n -= 1", "n > len(items)", "not a number or a plain variable"),
])
def test_unproven_updates_leave_the_loop_partial(update, test, reason):
    _assert_unproven(_nonlocal(update, test), reason)


@pytest.mark.parametrize("update", [
    "if flag: n //= 2",
    "for _ in items: n //= 2",
    "items.pop(); n //= 2",
    "n //= 2; shrink()",  # recursion
    "total = items[0]; n //= 2",
    "yield; n //= 2",
    "return shrink()",
])
def test_helper_with_control_flow_or_calls_is_rejected(update):
    _assert_unproven(_nonlocal(update))


@pytest.mark.parametrize("call", [
    "if flag: shrink()",
    "flag and shrink()",
    "for _ in items: shrink()",
    "if flag: continue\n        shrink()",
    "[shrink() for _ in items]",
    "try: shrink()\n        except ValueError: pass",
    "map(shrink, items)",  # callback
    "(lambda: shrink())()",
    "other = shrink; other()",  # alias
    "shrink(); n = len(items)",
])
def test_helper_that_may_not_run_on_every_iteration_is_rejected(call):
    _assert_unproven(_nonlocal("n //= 2", call=call))


def test_mutual_recursion_is_rejected():
    _assert_unproven("""
        def process(n):
            def a():
                nonlocal n
                n //= 2
                b()
            def b():
                a()
            while n > 1:
                a()
    """)


@pytest.mark.parametrize("definition", [
    "@decorate\n    def shrink():\n        nonlocal n\n        n //= 2",
    "async def shrink():\n        nonlocal n\n        n //= 2",
    "def shrink():\n        nonlocal n\n        n //= 2\n    def shrink():\n        nonlocal n\n        n //= 3",
    "def shrink():\n        nonlocal n\n        n //= 2\n    shrink = decorate(shrink)",
    "def shrink():\n        nonlocal n\n        n //= 2\n    shrink.__code__ = decorate.__code__",
    "def shrink():\n        nonlocal n\n        n //= 2\n    def swap():\n        nonlocal shrink\n        shrink = print",
])
def test_helper_that_is_not_one_plain_function_is_rejected(definition):
    _assert_unproven(
        f"def decorate(f):\n    return f\n\ndef process(n):\n    {definition}\n    while n > 1:\n        shrink()\n"
    )


def test_same_name_in_another_scope_is_not_the_condition_variable():
    # shrink updates outer's n; the loop reads process's own n.
    _assert_unproven("""
        def outer(n):
            def shrink():
                nonlocal n
                n //= 2
            def process(n):
                while n > 1:
                    shrink()
            process(n)
    """, "no helper called directly by the loop updates 'n'")


def test_copy_of_the_variable_is_not_the_condition_variable():
    _assert_unproven(_nonlocal("n //= 2", "copy > 1", start="copy = n"), "no helper called directly")


@pytest.mark.parametrize("extra, body", [
    ("", "shrink(); report()"),  # unknown code could rebind the module variable
    ("globals()['shrink'] = print", "shrink()"),
    ("from settings import *", "shrink()"),
    ("shrink = print", "shrink()"),
])
def test_global_state_that_cannot_be_attributed_is_rejected(extra, body):
    _assert_unproven(f"""
n = 1024
def shrink():
    global n
    n //= 2
{extra}
def process():
    while n > 1:
        {body}
""")


def test_limit_that_a_helper_moves_is_rejected():
    _assert_unproven("""
        def process(limit):
            i = 0
            def step():
                nonlocal i, limit
                i += 1
                limit += 1
            while i < limit:
                step()
    """, "the limit 'limit' can change")


@pytest.mark.parametrize("source", [
    "class Box:\n    def process(self):\n        while self.n > 1:\n            self.shrink()\n",
    "def process(box):\n    def shrink():\n        box.n //= 2\n    while box.n > 1:\n        shrink()\n",
    "def process(box):\n    def shrink():\n        setattr(box, 'n', 0)\n    while box.n > 1:\n        shrink()\n",
])
def test_attribute_updates_never_prove_a_bound(source):
    _, loop, _ = _analyze(source)
    assert loop["complexity_class"] != "O(log n)"
    assert loop["is_halving"] is False
    assert "helper_updates" not in loop


# ------------------------------------------------------------------------------
# Loops the helper analysis must leave alone
# ------------------------------------------------------------------------------

@pytest.mark.parametrize("source, expected", [
    ("def process(n):\n    while n > 1:\n        n //= 2\n        print(n)\n", "O(log n)"),
    ("def process(n):\n    while n > 1:\n        n //= 2\n        process(n)\n", "O(log n)"),
    ("def process(q):\n    while q:\n        visit(q)\ndef visit(q):\n    q.pop()\n", "O(n)"),
    ("def process(n):\n    seen = 0\n    def note():\n        nonlocal seen\n        seen += 1\n"
     "    while n > 0:\n        n -= 1\n        note()\n", "O(n)"),
    ("def process(n):\n    def reset():\n        nonlocal n\n        n = 9\n"
     "    while n > 1:\n        n //= 2\n        print(n)\n    reset()\n", "O(log n)"),
])
def test_loops_without_helper_progress_are_unchanged(source, expected):
    _, loop, _ = _analyze(source)
    assert loop["complexity_class"] == expected
    assert "helper" not in loop["reasoning"]


# ------------------------------------------------------------------------------
# Evidence and safety
# ------------------------------------------------------------------------------

def test_evidence_names_the_helper_and_the_update():
    result, loop, process = _analyze("""
        def process(n):
            def shrink():
                nonlocal n
                n //= 2
            while n > 1:
                shrink()
    """)
    assert loop["helper_updates"] == [{
        "helper": "shrink", "helper_line": 3, "update": "n //= 2", "update_line": 5, "every_iteration": True,
    }]
    assert "helper 'shrink' (line 3) applies 'n //= 2' on line 5" in loop["reasoning"]
    record = next(r for r in result.cost_evidence if r.operation_kind == "loop" and r.scope_name == "process")
    assert record.operation_bound == "O(log n)"
    assert "helper update: shrink() on line 3 applies 'n //= 2' on line 5" in record.receiver_evidence


def test_analysis_neither_runs_nor_changes_the_source():
    source = _nonlocal("n //= 2", call="shrink(); raise_if_executed()") + "\nraise SystemExit('executed')\n"
    tree = ast.parse(source)
    before = ast.dump(tree, include_attributes=True)
    loops = LoopAnalyzer().analyze(tree)
    assert loops[0].complexity_class == "O(log n)"
    ComplexityAnalyzer().analyze(tree)
    assert ast.dump(tree, include_attributes=True) == before


def test_result_is_deterministic():
    tree = ast.parse(TWO_HELPERS.format(first="n -= 1", second="n //= 2", body="first(); second()"))
    runs = [LoopAnalyzer().analyze(tree)[0].to_dict() for _ in range(3)]
    assert runs[0] == runs[1] == runs[2]

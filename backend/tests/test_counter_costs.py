"""Costs of ``collections.Counter`` operations (issue #370)."""
import ast
import textwrap

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer

IMPORT = "from collections import Counter\n"


def analyze(source: str, name: str = "run"):
    tree = ast.parse(textwrap.dedent(source))
    before = ast.dump(tree, include_attributes=True)
    result = ComplexityAnalyzer().analyze(tree)
    assert ast.dump(tree, include_attributes=True) == before
    return next(row for row in result.function_analyses if row["name"] == name)


def run(body: str, params: str = "", prefix: str = IMPORT):
    return analyze(f"{prefix}def run({params}):\n" + textwrap.indent(textwrap.dedent(body).strip(), "    ") + "\n")


def bounds(row):
    return row["time_complexity"], row["space_complexity"], row["analysis_status"]


@pytest.mark.parametrize("prefix, call", [
    ("from collections import Counter\n", "Counter"),
    ("from collections import Counter as Tally\n", "Tally"),
    ("import collections\n", "collections.Counter"),
    ("import collections as c\n", "c.Counter"),
])
def test_constructor_scans_its_input_and_stores_it(prefix, call):
    row = run(f"return {call}(items)", "items: list", prefix)
    assert bounds(row) == ("O(n)", "O(n)", "COMPLETE")
    assert any("Counter storage" in pattern for pattern in row["patterns"])


def test_import_inside_the_function():
    assert bounds(run("from collections import Counter\nreturn Counter(items)", "items", "")) == ("O(n)", "O(n)", "COMPLETE")


@pytest.mark.parametrize("call", ["Counter()", "Counter([1, 2, 1])", "Counter('abc')", "Counter(a=1, b=2)", "Counter({'a': 3})"])
def test_fixed_input_is_constant(call):
    assert bounds(run(f"return {call}")) == ("O(1)", "O(1)", "COMPLETE")


@pytest.mark.parametrize("params, argument", [
    ("items", "items"), ("text: str", "text"), ("d: dict", "d.values()"), ("items: list", "sorted(items)[1:]"),
    ("n: int", "range(n)"), ("items: list", "[x for x in items]"), ("items: list", "(x for x in items)"),
    ("items: list", "[*items, 1]"),
])
def test_input_forms(params, argument):
    row = run(f"return Counter({argument})", params)
    assert row["analysis_status"] == "COMPLETE"
    assert row["time_complexity"] in ("O(n)", "O(n log n)")
    assert row["space_complexity"] == "O(n)"


def test_double_star_mapping_is_input_sized():
    assert bounds(run("return Counter(**counts)", "counts: dict"))[:2] == ("O(n)", "O(n)")


def test_nested_generator_counts_every_element():
    row = run("return Counter(c for word in words for c in word)", "words: list")
    assert row["time_complexity"] == "O(n²)"
    assert row["space_complexity"] == "O(n²)"


@pytest.mark.parametrize("method", ["update", "subtract"])
@pytest.mark.parametrize("params, setup", [("items: list", "c = Counter()\n"), ("c: Counter, items: list", "")])
def test_counting_methods_scan_the_argument(method, params, setup):
    assert bounds(run(f"{setup}c.{method}(items)\nreturn c", params)) == ("O(n)", "O(n)", "COMPLETE")


def test_update_in_a_loop_scales_time_and_storage():
    row = run("c = Counter()\nfor row in rows:\n    c.update(row)\nreturn c", "rows: list")
    assert bounds(row) == ("O(n²)", "O(n²)", "COMPLETE")
    row = run("c = Counter()\nfor x in rows:\n    c.update([x])\nreturn c", "rows: list")
    assert row["time_complexity"] == "O(n)"


@pytest.mark.parametrize("call, time, space", [
    ("most_common()", "O(n log n)", "O(n)"),
    ("most_common(None)", "O(n log n)", "O(n)"),
    ("most_common(3)", "O(n)", "O(1)"),
    ("most_common(n=3)", "O(n)", "O(1)"),
    ("most_common(k)", "O(n log n)", "O(n)"),
])
def test_most_common_separates_full_and_fixed_ordering(call, time, space):
    assert bounds(run(f"return c.{call}", "c: Counter, k: int")) == (time, space, "COMPLETE")


@pytest.mark.parametrize("call", ["most_common('3')", "most_common(1, 2)", "most_common(k=3)", "most_common(*args)", "update(a, b)", "update(*args)"])
def test_unsupported_argument_forms_stay_unresolved(call):
    assert run(f"return c.{call}", "c: Counter, a, b, args")["analysis_status"] == "PARTIAL"


@pytest.mark.parametrize("method", ["get('a')", "items()", "keys()", "values()", "pop('a')", "setdefault('a', 1)"])
def test_inherited_dictionary_methods(method):
    assert bounds(run(f"return c.{method}", "c: Counter")) == ("O(1)", "O(1)", "COMPLETE")


@pytest.mark.parametrize("operator, time", [("+", "O(n + m)"), ("-", "O(n + m)"), ("|", "O(n + m)"), ("&", "O(n)")])
def test_arithmetic_walks_its_operands(operator, time):
    row = run(f"return a {operator} b", "a: Counter, b: Counter")
    assert row["time_complexity"] == time
    assert row["space_complexity"] == time
    assert any("Counter arithmetic" in pattern for pattern in row["patterns"])


def test_arithmetic_result_is_a_counter():
    row = run("c = Counter(a) + Counter(b)\nreturn c.most_common()", "a: list, b: list")
    assert bounds(row) == ("O(n log n)", "O(n)", "COMPLETE")


@pytest.mark.parametrize("step", ["total += Counter(row)", "total = total + Counter(row)"])
def test_repeated_addition_rescans_the_growing_total(step):
    """Each pass walks everything accumulated so far, unlike ``total.update(row)``."""
    added = run(f"total = Counter()\nfor row in rows:\n    {step}\nreturn total", "rows: list")
    updated = run("total = Counter()\nfor row in rows:\n    total.update(row)\nreturn total", "rows: list")
    assert added["time_complexity"] == "O(n³)"
    assert updated["time_complexity"] == "O(n²)"


@pytest.mark.parametrize("body, params", [("return a + b", "a: Counter, b"), ("return a + b", "a, b"), ("return a * b", "a: Counter, b: Counter")])
def test_arithmetic_needs_two_proven_counters(body, params):
    assert not any("Counter arithmetic" in pattern for pattern in run(body, params)["patterns"])


def test_running_total_with_an_unproven_operand_stays_unresolved():
    row = run("total = Counter()\nfor row in rows:\n    total = total + row\nreturn total", "rows: list")
    assert row["analysis_status"] == "PARTIAL"
    assert not any("Counter arithmetic" in pattern for pattern in row["patterns"])


def test_comprehension_names_do_not_borrow_the_parameter_type():
    row = run("return [c + c for c in values]", "c: Counter, values: list")
    assert not any("Counter arithmetic" in pattern for pattern in row["patterns"])


@pytest.mark.parametrize("prefix", [
    "",
    "from other import Counter\n",
    "from collections import Counter\nfrom other import Counter\n",
    "from collections import Counter\nCounter = make()\n",
    "def elsewhere():\n    from collections import Counter\n",
    "import collections\ncollections.Counter = custom\nfrom collections import Counter\n",
    "from collections import Counter\nclass Counter(Counter):\n    pass\n",
])
def test_unproven_origin_is_not_priced(prefix):
    row = run("return Counter(items)", "items: list", prefix)
    assert row["analysis_status"] == "PARTIAL"
    assert not any("Counter" in pattern for pattern in row["patterns"])


def test_parameter_named_counter_is_not_the_class():
    assert run("return Counter(items)", "Counter, items: list")["analysis_status"] == "PARTIAL"


@pytest.mark.parametrize("prefix, params, setup", [
    (IMPORT, "c, items: list", ""),
    (IMPORT + "class Tally(Counter):\n    def update(self, x):\n        pass\n", "c: Counter, items: list", ""),
    (IMPORT + "Counter.update = custom\n", "c: Counter, items: list", ""),
    (IMPORT, "flag, other, items: list", "c = Counter()\nif flag:\n    c = other\n"),
])
def test_unproven_receiver_is_not_priced(prefix, params, setup):
    assert run(f"{setup}c.update(items)", params, prefix)["analysis_status"] == "PARTIAL"


KEY = IMPORT + "class Key:\n    def __hash__(self):\n        return sum(range(1000))\n"


@pytest.mark.parametrize("params, argument", [
    ("", "[Key()]"), ("items: list", "[Key() for x in items]"), ("items: list[Key]", "items"),
    ("items: 'list[Key]'", "items"), ("items: list[Key]", "(k for k in items)"), ("", "[(1, Key())]"),
])
def test_custom_key_semantics_stay_unresolved(params, argument):
    row = run(f"return Counter({argument})", params, KEY)
    assert row["analysis_status"] == "PARTIAL"
    assert any("hashing and equality cost of 'Key'" in str(item) for item in row["unresolved_costs"])


def test_custom_keys_through_a_local_name():
    assert run("keys = [Key()]\nreturn Counter(keys)", "", KEY)["analysis_status"] == "PARTIAL"


def test_identity_hashed_class_is_a_constant_cost_key():
    row = run("return Counter(items)", "items: list[Plain]", IMPORT + "class Plain:\n    pass\n")
    assert bounds(row) == ("O(n)", "O(n)", "COMPLETE")


@pytest.mark.parametrize("argument", ["load(items)", "map(load, items)", "Bag()", "gen(items)", "stored", "3"])
def test_unproven_inputs_stay_unresolved(argument):
    prefix = IMPORT + "class Bag:\n    def __iter__(self):\n        return iter([])\ndef gen(items):\n    for x in items:\n        yield x\n"
    assert run(f"stored = gen(items)\nreturn Counter({argument})", "load, items: list", prefix)["analysis_status"] == "PARTIAL"


def test_evidence_states_the_hashing_assumption():
    result = ComplexityAnalyzer().analyze(ast.parse(IMPORT + "def run(items: list):\n    return Counter(items)\n"))
    assert any("average O(1) hashing" in str(record) for record in result.cost_evidence)

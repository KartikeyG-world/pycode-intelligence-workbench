"""Issue #204: collections.abc annotations are contracts, not data structures.

An interface annotation proves that an operation exists. It never proves the
structure behind it, so the cost model claims no bound for any of them and the
call graph does not call the call unresolved. These tests assert the whole
response, not one call site, so a change that moves the evidence to another
field still fails.
"""
import ast
import textwrap

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer


def response(source):
    """Analyze one module and return the response with the ``use`` function."""
    tree = ast.parse(textwrap.dedent(source))
    original = ast.dump(tree, include_attributes=True)
    result = ComplexityAnalyzer().analyze(tree)
    assert ast.dump(tree, include_attributes=True) == original
    use = next(x for x in result.function_analyses if x["name"] == "use")
    return result, use


def unresolved_costs(use):
    return [(entry["operation"], str(entry.get("reason") or "")) for entry in use["unresolved_costs"]]


def unresolved_calls(result):
    return [(call["callee_name"], str(call.get("unresolved_reason") or "")) for call in result.unresolved_calls]


@pytest.mark.parametrize("interface,expression,method", [
    ("Sequence", "x.count(1)", "count"),
    ("Sequence", "x.index(1)", "index"),
    ("MutableSequence", "x.insert(0, 1)", "insert"),
    ("MutableSequence", "x.remove(1)", "remove"),
    ("MutableSequence", "x.reverse()", "reverse"),
    ("MutableSequence", "x.append(1)", "append"),
    ("Mapping", "x.get(0)", "get"),
    ("Mapping", "x.keys()", "keys"),
    ("MutableMapping", "x.setdefault(0, 1)", "setdefault"),
    ("MutableMapping", "x.pop(0)", "pop"),
    ("MutableSet", "x.add(1)", "add"),
])
def test_interface_operations_are_recognised_but_never_priced(interface, expression, method):
    """The interface proves the operation exists, never what it costs."""
    result, use = response(
        f"from collections.abc import {interface}\ndef use(x: {interface}):\n    {expression}"
    )
    # The whole response: nothing here may look complete.
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert use["analysis_status"] == "PARTIAL"
    assert use["time_complexity"].startswith("Unknown")
    # The call graph names the interface, so the gap is visible where calls are listed.
    assert unresolved_calls(result) == [(method, f"abstract_interface:abc.{interface}.{method}")]
    # And so does the cost evidence.
    costs = unresolved_costs(use)
    assert [operation for operation, _ in costs] == [method]
    assert interface in costs[0][1]


@pytest.mark.parametrize("interface,expression,method", [
    ("Sequence", "x.count(1)", "count"),
    ("MutableMapping", "x.get(0)", "get"),
    ("MutableSequence", "x.insert(0, 1)", "insert"),
])
def test_typing_aliases_match_collections_abc(interface, expression, method):
    """A ``typing`` alias reaches the same contract as its ``collections.abc`` name."""
    result, use = response(
        f"from typing import {interface}\ndef use(x: {interface}):\n    {expression}"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert interface in unresolved_costs(use)[0][1]


def test_aliased_import_resolves_to_the_same_contract():
    result, use = response(
        "from collections.abc import Sequence as Seq\ndef use(x: Seq):\n    x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert "Sequence" in unresolved_costs(use)[0][1]


def test_an_annotated_value_does_not_prove_the_structure():
    """``xs: MutableSequence[int] = []`` is still only the contract, not a list."""
    result, use = response(
        "from collections.abc import MutableSequence\n"
        "def use():\n"
        "    xs: MutableSequence[int] = []\n"
        "    xs.append(1)\n"
        "    return xs"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert use["time_complexity"].startswith("Unknown")
    assert [operation for operation, _ in unresolved_costs(use)] == ["append"]


@pytest.mark.parametrize("source,method", [
    ("def use(x: list):\n    x.append(1)", "append"),
    ("def use(x: dict):\n    x.get(0)", "get"),
    ("def use(x: set):\n    x.add(1)", "add"),
])
def test_builtin_generics_keep_their_concrete_bounds(source, method):
    result, use = response(source)
    assert result.analysis_status == "COMPLETE"
    assert result.call_graph_complete is True
    assert use["time_complexity"] == "O(1)"
    assert unresolved_costs(use) == []


def test_method_outside_the_interface_is_not_evidence():
    result, use = response(
        "from collections.abc import Mapping\ndef use(x: Mapping):\n    x.append(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert unresolved_costs(use)[0][0] == "append"
    # The interface must not be the reason: that would mean the member was taken
    # as evidence, which is what the membership check prevents.
    assert not any("Mapping" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


@pytest.mark.parametrize("interface", ["Set", "MutableSet"])
def test_copy_is_not_an_interface_member(interface):
    """``collections.abc`` Set declares no copy, so a conforming Set has none."""
    result, use = response(
        f"from collections.abc import {interface}\ndef use(x: {interface}):\n    x.copy()"
    )
    assert result.analysis_status == "PARTIAL"
    # Not interface evidence at all: the call is just an unresolved dispatch.
    assert [name for name, _ in unresolved_calls(result)] == ["copy"]
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))
    assert not any(interface in reason for _, reason in unresolved_costs(use))


def test_a_binding_in_another_scope_is_not_the_interface():
    """``helper`` imports Sequence as int; that says nothing about ``use``."""
    result, use = response(
        "def helper():\n"
        "    from collections.abc import Sequence as int\n"
        "def use(x: int):\n    x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert [operation for operation, _ in unresolved_costs(use)] == ["count"]
    # Pinned in both fields: neither reason may name the interface.
    assert not any("Sequence" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


def test_a_method_annotation_keeps_its_own_scope():
    """A method's annotation is evaluated in its class body, not in some helper."""
    result, use = response(
        "def helper():\n"
        "    from collections.abc import Sequence as int\n"
        "class C:\n"
        "    def use(self, x: int):\n"
        "        x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert [operation for operation, _ in unresolved_costs(use)] == ["count"]
    assert not any("Sequence" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


def test_a_method_in_a_nested_class_keeps_its_own_scope():
    """The same shape one level deeper: a class inside a function."""
    result, use = response(
        "def helper():\n"
        "    from collections.abc import Sequence as int\n"
        "def outer():\n"
        "    class C:\n"
        "        def use(self, x: int):\n"
        "            x.count(1)\n"
        "    return C"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert [operation for operation, _ in unresolved_costs(use)] == ["count"]
    assert not any("Sequence" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


def test_a_method_annotation_uses_the_scope_it_is_evaluated_in():
    """A class body at module level sees the module import, so the interface is proven."""
    result, use = response(
        "from collections.abc import Sequence\n"
        "class C:\n"
        "    def use(self, x: Sequence):\n"
        "        x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert unresolved_calls(result) == [("count", "abstract_interface:abc.Sequence.count")]
    assert "Sequence" in unresolved_costs(use)[0][1]


def test_a_method_in_a_class_nested_in_a_function_uses_the_module_import():
    """The class body sits in a function, and the function sits in the module."""
    result, use = response(
        "from collections.abc import Sequence\n"
        "def outer():\n"
        "    class C:\n"
        "        def use(self, x: Sequence):\n"
        "            x.count(1)\n"
        "    return C"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert unresolved_calls(result) == [("count", "abstract_interface:abc.Sequence.count")]
    assert "Sequence" in unresolved_costs(use)[0][1]


def test_a_class_body_rebinding_the_name_is_not_evidence():
    """``Sequence = int`` in the class body is what the method annotation means."""
    result, use = response(
        "from collections.abc import Sequence\n"
        "class C:\n"
        "    Sequence = int\n"
        "    def use(self, x: Sequence):\n"
        "        x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert [operation for operation, _ in unresolved_costs(use)] == ["count"]
    assert not any("Sequence" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


def test_an_import_in_the_enclosing_class_body_is_followed():
    """A method's annotation is evaluated in its class body, so that import counts."""
    result, use = response(
        "class C:\n"
        "    from collections.abc import Sequence as Seq\n"
        "    def use(self, x: Seq):\n"
        "        x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert unresolved_calls(result) == [("count", "abstract_interface:abc.Sequence.count")]
    assert "Sequence" in unresolved_costs(use)[0][1]


def test_a_qualified_annotation_root_is_shadowed_in_its_own_scope():
    """``t.Sequence`` is decided by ``t``, and ``t`` here is a class attribute."""
    result, use = response(
        "import typing as t\n"
        "class Other:\n"
        "    Sequence = int\n"
        "class C:\n"
        "    t = Other\n"
        "    def use(self, x: t.Sequence):\n"
        "        x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert [operation for operation, _ in unresolved_costs(use)] == ["count"]
    assert not any("Sequence" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


def test_a_qualified_annotation_uses_the_scope_it_is_evaluated_in():
    result, use = response(
        "import typing as t\n"
        "class C:\n"
        "    def use(self, x: t.Sequence):\n"
        "        x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert unresolved_calls(result) == [("count", "abstract_interface:abc.Sequence.count")]
    assert "Sequence" in unresolved_costs(use)[0][1]


def test_a_subscripted_qualified_annotation_root_is_shadowed_in_its_own_scope():
    """The subscript is peeled, so ``t`` is still the name that decides it."""
    result, use = response(
        "import typing as t\n"
        "class Other:\n"
        "    Sequence = int\n"
        "class C:\n"
        "    t = Other\n"
        "    def use(self, x: t.Sequence[int]):\n"
        "        x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert [operation for operation, _ in unresolved_costs(use)] == ["count"]
    assert not any("Sequence" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


def test_a_subscripted_qualified_annotation_uses_the_scope_it_is_evaluated_in():
    result, use = response(
        "import typing as t\n"
        "class C:\n"
        "    def use(self, x: t.Sequence[int]):\n"
        "        x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert unresolved_calls(result) == [("count", "abstract_interface:abc.Sequence.count")]
    assert "Sequence" in unresolved_costs(use)[0][1]


def test_a_deeply_qualified_annotation_is_followed_to_its_root():
    result, use = response(
        "import collections.abc\n"
        "def use(x: collections.abc.Sequence):\n"
        "    x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert unresolved_calls(result) == [("count", "abstract_interface:abc.Sequence.count")]


def test_a_method_body_binding_does_not_shadow_its_own_annotation():
    """The annotation runs in the class body; a later local rebind cannot reach it."""
    result, use = response(
        "import typing as t\n"
        "class Other:\n"
        "    Sequence = int\n"
        "class C:\n"
        "    def use(self, x: t.Sequence):\n"
        "        t = Other\n"
        "        x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert unresolved_calls(result) == [("count", "abstract_interface:abc.Sequence.count")]


@pytest.mark.parametrize("annotation", ['"Sequence"', "Sequence[int] | None"])
def test_an_annotation_shape_this_model_does_not_follow_proves_nothing(annotation):
    """A quoted reference or a union is refused, never guessed at."""
    result, use = response(
        "from collections.abc import Sequence\n"
        f"def use(x: {annotation}):\n"
        "    x.count(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert [operation for operation, _ in unresolved_costs(use)] == ["count"]
    assert not any("Sequence" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


def test_a_class_body_annotation_of_the_name_does_not_reach_the_enclosing_function():
    """``S: object`` binds nothing, but the name stays local to the class body.

    Python resolves this annotation to the module's ``S``, which is ``int``: the
    class body never falls back to the function that contains it.
    """
    result, use = response(
        "S = int\n"
        "def outer():\n"
        "    from collections.abc import Sequence as S\n"
        "    class C:\n"
        "        S: object\n"
        "        def use(self, x: S):\n"
        "            x.count(1)\n"
        "    return C"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert [operation for operation, _ in unresolved_costs(use)] == ["count"]
    assert not any("Sequence" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


def test_a_nested_class_in_a_function_keeps_the_same_class_body_rule():
    """The same shape one class deeper: the inner class body still owns the name."""
    result, use = response(
        "S = int\n"
        "def outer():\n"
        "    from collections.abc import Sequence as S\n"
        "    class Wrapper:\n"
        "        class C:\n"
        "            S: object\n"
        "            def use(self, x: S):\n"
        "                x.count(1)\n"
        "    return Wrapper"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert [operation for operation, _ in unresolved_costs(use)] == ["count"]
    assert not any("Sequence" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


def test_a_class_body_that_does_not_mention_the_name_closes_over_the_function():
    """With no class-body mention, Python looks the name up in the enclosing function."""
    result, use = response(
        "def outer():\n"
        "    from collections.abc import Sequence as S\n"
        "    class C:\n"
        "        def use(self, x: S):\n"
        "            x.count(1)\n"
        "    return C"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert unresolved_calls(result) == [("count", "abstract_interface:abc.Sequence.count")]
    assert "Sequence" in unresolved_costs(use)[0][1]


def test_a_name_the_class_body_only_annotates_is_resolved_in_the_module():
    """The class namespace binds nothing, so the module decides - not the function."""
    result, use = response(
        "from collections.abc import Sequence as S\n"
        "def outer():\n"
        "    S = int\n"
        "    class C:\n"
        "        S: object\n"
        "        def use(self, x: S):\n"
        "            x.count(1)\n"
        "    return C"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert unresolved_calls(result) == [("count", "abstract_interface:abc.Sequence.count")]
    assert "Sequence" in unresolved_costs(use)[0][1]


def test_shadowed_interface_name_is_not_evidence():
    """``Sequence`` is rebound where the annotation is evaluated, so nothing is proven."""
    result, use = response(
        "from collections.abc import Sequence\n"
        "def outer():\n"
        "    Sequence = int\n"
        "    def use(x: Sequence):\n"
        "        x.count(1)\n"
        "    return use"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert [operation for operation, _ in unresolved_costs(use)] == ["count"]
    # Without the shadowing guard the annotation would name the interface.
    assert not any("Sequence" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


@pytest.mark.parametrize("source", [
    # A plain subclass of the interface.
    "from collections.abc import Sequence\n"
    "class Window(Sequence):\n"
    "    def count(self, value):\n"
    "        return 0\n"
    "def use(x: Sequence):\n    x.count(1)",
    # Through an import alias and a generic base.
    "from collections.abc import Sequence as S\n"
    "class Window(S[int]):\n"
    "    def count(self, value):\n"
    "        return 0\n"
    "def use(x: S):\n    x.count(1)",
    # A subclass of a narrower interface of the same family.
    "from collections.abc import Sequence, MutableSequence\n"
    "class Window(MutableSequence[int]):\n"
    "    def insert(self, i, v): ...\n"
    "    def __getitem__(self, i): ...\n"
    "    def __setitem__(self, i, v): ...\n"
    "    def __delitem__(self, i): ...\n"
    "    def __len__(self): return 0\n"
    "def use(x: Sequence):\n    x.count(1)",
])
def test_visible_subclass_withdraws_interface_evidence(source):
    """A source subclass may override the operation with unknown work."""
    result, use = response(source)
    assert result.analysis_status == "PARTIAL"
    assert [operation for operation, _ in unresolved_costs(use)] == ["count"]
    # No interface is named, because the annotation no longer proves one.
    assert not any("Sequence" in reason for _, reason in unresolved_costs(use))
    assert not any("abstract_interface" in reason for _, reason in unresolved_calls(result))


def test_conditional_reassignment_is_not_a_proven_value():
    """A value that may not be the list must not publish the list's bound."""
    result, use = response(
        "from collections.abc import MutableSequence\n"
        "def use(xs: MutableSequence[int], reset):\n"
        "    if reset:\n"
        "        xs = []\n"
        "    xs.append(1)"
    )
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert use["time_complexity"].startswith("Unknown")
    assert [operation for operation, _ in unresolved_costs(use)] == ["append"]


def test_unknown_implementation_stays_partial():
    result, use = response("def use(x):\n    x.count(1)")
    assert result.analysis_status == "PARTIAL"
    assert result.call_graph_complete is False
    assert use["known_time_complexity"] == "O(1)"

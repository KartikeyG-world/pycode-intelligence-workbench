"""Property setter and deleter costs (issue #287).

``obj.value = x`` and ``del obj.value`` run a property's setter or deleter, and
``obj.value += x`` runs the getter and then the setter. They join the call graph
only under the same receiver proof the getter needs (issue #118); everything
else stays a partial result. Nothing here executes the analysed source.
"""
import textwrap
from typing import List, Tuple

import pytest

from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.call_graph import CallGraph
from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.function_index import FunctionIndex

BOX = """
class Box:
    @property
    def value(self):
        return 1

    @value.setter
    def value(self, items):
        for a in items:
            for b in items:
                pass

    @value.deleter
    def value(self):
        for a in self.items:
            pass
"""
GET, SET, DEL = ("getter", "value"), ("setter", "value"), ("deleter", "value")


def _tree(code: str):
    tree, err = SafeASTParser().parse_code(textwrap.dedent(code))
    assert err is None
    return tree


def accesses(code: str, caller: str = "probe") -> List[Tuple[str, str]]:
    """(accessor kind, callee name or unresolved reason code) for each property site."""
    index = FunctionIndex.from_ast(_tree(code))
    graph = CallGraph(index)
    caller_id = next(f.func_id for f in index.functions.values() if f.qualified_name == caller)
    return [
        (s.property_access, s.callee_name if s.is_resolved else s.unresolved_reason.rsplit(":", 1)[-1])
        for s in graph.call_sites
        if s.caller_id == caller_id and s.property_access
    ]


def analysis(code: str, name: str = "probe"):
    result = ComplexityAnalyzer().analyze(_tree(code))
    return next(f for f in result.function_analyses if f["name"] == name)


def probe(body: str, params: str = "box: Box, items") -> str:
    return BOX + f"\ndef probe({params}):\n" + textwrap.indent(textwrap.dedent(body), "    ") + "\n"


# ------------------------------------------------------------------ positive
@pytest.mark.parametrize(
    "body, expected, time",
    [
        ("box.value = items", [SET], "O(n²)"),
        ("box.value: int = items", [SET], "O(n²)"),
        ("box.value, other = items, 1", [SET], "O(n²)"),
        ("del box.value", [DEL], "O(n)"),
        ("box.value += items", [GET, SET], "O(n²)"),
        ("for item in items:\n    box.value = item", [SET], "O(n³)"),
        ("for item in items:\n    del box.value", [DEL], "O(n²)"),
        ("for box.value in items:\n    pass", [SET], "O(n³)"),
        ("return [1 for box.value in items]", [SET], "O(n³)"),
    ],
)
def test_proven_accessor_cost_reaches_the_caller(body, expected, time):
    assert accesses(probe(body)) == expected
    result = analysis(probe(body))
    assert result["time_complexity"] == time
    assert result["analysis_status"] == "COMPLETE"


def test_evidence_names_the_resolved_accessor():
    result = ComplexityAnalyzer().analyze(_tree(probe("box.value = items\ndel box.value")))
    receivers = [
        text
        for record in result.cost_evidence
        if record.scope_name == "probe" and record.operation_kind == "call"
        for text in record.receiver_evidence
    ]
    assert receivers == [
        "Resolved to property setter 'value'",
        "Resolved to property deleter 'value'",
    ]


def test_accessor_scope_is_not_an_unknown_decorator():
    index = FunctionIndex.from_ast(_tree(BOX))
    assert not any(f.has_unknown_decorator for f in index.functions.values())


def test_constructor_and_inherited_receivers_resolve():
    code = BOX + """
class Child(Box):
    pass

def probe(items):
    child = Child()
    child.value = items
    del Box().value
"""
    assert accesses(code) == [SET, DEL]


def test_self_assignment_in_init_runs_the_setter():
    code = """
class Store:
    def __init__(self, items):
        self.data = items

    @property
    def data(self):
        return self._data

    @data.setter
    def data(self, items):
        for item in items:
            pass
        self._data = items
"""
    assert accesses(code, "Store.__init__") == [("setter", "data")]
    assert analysis(code, "__init__")["time_complexity"] == "O(n)"


# ----------------------------------------------------------------- near misses
@pytest.mark.parametrize(
    "body",
    [
        "box.other = items",
        "del box.other",
        "box.other += items",
        "box.value: int",
        "Box.value = items",
    ],
)
def test_access_that_runs_no_instance_accessor(body):
    assert [a for a in accesses(probe(body)) if a[1] in ("value", "other")] == []


def test_ordinary_class_write_does_not_run_another_classes_setter():
    code = BOX + """
class Plain:
    value = 0

def probe(plain: Plain):
    plain.value = 1
    del plain.value
"""
    assert accesses(code) == []
    assert analysis(code)["time_complexity"] == "O(1)"


def test_property_without_the_accessor_runs_nothing():
    code = """
class Box:
    @property
    def value(self):
        return 1

def probe(box: Box, other):
    box.value = 1
    del box.value
    other.value = 1
"""
    assert accesses(code) == []


def test_super_assignment_runs_nothing():
    code = BOX + """
class Child(Box):
    def probe(self, items):
        super().value = items
        del super().value
"""
    assert accesses(code, "Child.probe") == []


@pytest.mark.parametrize("body", ["box.value = items", "del box.value"])
def test_unproven_receiver_stays_partial(body):
    code = probe(body, "box, items")
    assert [reason for _, reason in accesses(code)] == ["unproven_receiver"]
    assert analysis(code)["analysis_status"] == "PARTIAL"


@pytest.mark.parametrize(
    "header, member, body, reason",
    [
        ("@dataclass(frozen=True)", "pass", "box.value = 1", "custom_setattr"),
        ("", "value = make()", "box.value = 1", "dynamic_member"),
    ],
)
def test_overridden_attribute_access_is_unresolved(header, member, body, reason):
    code = f"""
from dataclasses import dataclass
{BOX}
{header}
class Child(Box):
    {member}

def probe(box: Child):
    {body}
"""
    assert accesses(code) == [("deleter" if body.startswith("del") else "setter", reason)]


@pytest.mark.parametrize(
    "member, body, hook",
    [
        ("def __setattr__(self, name, value):\n        pass", "box.value = 1", "__setattr__"),
        ("def __delattr__(self, name):\n        pass", "del box.value", "__delattr__"),
    ],
)
def test_proven_interception_hook_resolves_distinct_from_property_accessor(member, body, hook):
    code = f"""
{BOX}
class Child(Box):
    {member}

def probe(box: Child):
    {body}
"""
    assert accesses(code) == [(hook, hook)]


@pytest.mark.parametrize(
    "header, member",
    [
        ("@dataclass(frozen=False)", "pass"),
        ("@dataclass", "pass"),
        ("", "def __delattr__(self, name):\n        pass"),
    ],
)
def test_hooks_that_do_not_intercept_assignment_keep_the_setter(header, member):
    code = f"""
from dataclasses import dataclass
{BOX}
{header}
class Child(Box):
    {member}

def probe():
    Child().value = []
"""
    assert accesses(code) == [SET]


@pytest.mark.parametrize("member", ["value = 0", "def __setattr__(self, name, value):\n        pass"])
def test_subclass_override_makes_a_declared_receiver_ambiguous(member):
    code = probe("box.value = items") + f"\nclass Child(Box):\n    {member}\n"
    assert accesses(code) == [("setter", "possible_override")]


def test_custom_descriptor_setter_is_not_trusted():
    code = """
def lazy(func):
    return func

class Box:
    @property
    def other(self):
        return 1

class Lazy:
    @lazy
    def other(self):
        return 1

    @other.setter
    def other(self, value):
        pass

def probe(box: Lazy):
    box.other = 1
"""
    assert accesses(code) == [("setter", "custom_descriptor")]
    index = FunctionIndex.from_ast(_tree(code))
    assert all(f.has_unknown_decorator for f in index.functions.values() if f.qualified_name == "Lazy.other")


@pytest.mark.parametrize(
    "definition",
    [
        "    other = property\n    @other.setter\n    def value(self, v):\n        pass",
        "    @property\n    def value(self):\n        return 1\n    value = make()\n"
        "    @value.setter\n    def value(self, v):\n        pass",
    ],
    ids=["different-name", "rebound-before-setter"],
)
def test_setter_decorator_without_a_proven_property_stays_unknown(definition):
    index = FunctionIndex.from_ast(_tree(f"class Box:\n{definition}\n"))
    setter = max((f for f in index.functions.values() if f.name == "value"), key=lambda f: f.lineno)
    assert setter.has_unknown_decorator


def test_twice_defined_setter_is_unresolved():
    code = BOX + """
    @value.setter
    def value(self, items):
        pass

def probe(box: Box):
    box.value = 1
"""
    assert accesses(code) == [("setter", "redefined_member")]


def test_recursive_setter_is_not_reported_as_complete():
    code = """
class Box:
    @property
    def value(self):
        return 1

    @value.setter
    def value(self, n):
        self.value = n - 1

def probe(box: Box):
    box.value = 5
"""
    assert analysis(code)["analysis_status"] != "COMPLETE"


def test_mutual_recursion_through_a_setter_is_not_bounded():
    code = """
class Box:
    @property
    def value(self):
        return 1

    @value.setter
    def value(self, n):
        self.step(n - 1)

    def step(self, n):
        self.value = n - 1
"""
    assert analysis(code, "step")["analysis_status"] != "COMPLETE"


def test_unresolved_message_names_the_access():
    code = probe("box.value = items\ndel box.value", "box, items")
    reasons = [u["reason"] for u in analysis(code)["unresolved_costs"]]
    assert any(r.startswith("unresolved property assignment 'box.value'") for r in reasons)
    assert any(r.startswith("unresolved property deletion 'box.value'") for r in reasons)

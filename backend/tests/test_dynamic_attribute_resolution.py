"""Statically proven dynamic attribute lookups in the call graph (issue #288).

Covers ``__getattr__``, custom descriptors and ``getattr(obj, "literal")``. An
edge exists only when both the receiver and what the lookup runs are proven;
every near miss stays unresolved or silent. Nothing executes the analysed source.
"""
import textwrap

import pytest

from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.call_graph import CallGraph
from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.function_index import FunctionIndex


def _tree(code: str):
    tree, err = SafeASTParser().parse_code(textwrap.dedent(code))
    assert err is None
    return tree


def sites(code: str, caller: str = "probe"):
    """One entry per call site of ``caller``: the callee's qualified name, or the reason."""
    index = FunctionIndex.from_ast(_tree(code))
    graph = CallGraph(index)
    (cid,) = [f.func_id for f in index.functions.values() if f.qualified_name == caller]
    return sorted(
        index.functions[s.callee_id].qualified_name if s.is_resolved else s.unresolved_reason
        for s in graph.call_sites
        if s.caller_id == cid
    )


def time_of(code: str, name: str = "probe") -> str:
    analyses = ComplexityAnalyzer().analyze(_tree(code)).function_analyses
    return {f["name"]: f for f in analyses}[name]["time_complexity"]


PROXY = """
class Proxy:
    def __init__(self, target):
        self.target = target

    def __getattr__(self, name):
        return name

    def known(self):
        return 1
"""

LAZY = """
class Lazy:
    def __get__(self, obj, owner):
        return 1

class Box:
    value = Lazy()
"""

RUNNER = """
class Runner:
    def run(self, xs):
        for x in xs:
            pass
"""


# ------------------------------------------------------------------ __getattr__
def test_missing_attribute_runs_getattr():
    assert sites(PROXY + "def probe(p: Proxy):\n    return p.missing\n") == ["Proxy.__getattr__"]


def test_inherited_getattr_is_found_through_the_mro():
    code = PROXY + "class Child(Proxy):\n    pass\ndef probe():\n    return Child(1).missing\n"
    assert sites(code).count("Proxy.__getattr__") == 1


def test_calling_a_missing_attribute_keeps_the_call_unresolved():
    got = sites(PROXY + "def probe(p: Proxy):\n    return p.missing()\n")
    assert "Proxy.__getattr__" in got
    assert len(got) == 2 and any(entry.startswith("dynamic_dispatch") for entry in got)


@pytest.mark.parametrize("read", ["p.target", "p.known", "p.__class__"])
def test_attributes_that_normal_lookup_finds_do_not_run_getattr(read):
    assert sites(PROXY + f"def probe(p: Proxy):\n    return {read}\n") == []


@pytest.mark.parametrize(
    "probe",
    [
        "def probe(p):\n    return p.missing\n",
        "class Other:\n    pass\ndef probe(o: Other):\n    return o.missing\n",
    ],
    ids=["unproven", "unrelated"],
)
def test_receivers_that_cannot_reach_getattr_stay_silent(probe):
    assert sites(PROXY + probe) == []


@pytest.mark.parametrize(
    "extra",
    [
        "def touch(o):\n    o.missing = 1\n",
        "def touch(o, name):\n    setattr(o, name, 1)\n",
        "def touch(o, data):\n    o.__dict__.update(data)\n",
    ],
)
def test_possible_instance_attribute_is_not_guessed(extra):
    code = PROXY + extra + "def probe(p: Proxy):\n    return p.missing\n"
    assert sites(code) == ["unresolved_property:missing:instance_attribute"]


def test_subclass_that_may_override_getattr_is_unresolved():
    code = PROXY + """
class Child(Proxy):
    def __getattr__(self, name):
        return 2

def probe(p: Proxy):
    return p.missing
"""
    assert sites(code) == ["unresolved_property:missing:possible_override"]


def test_ambiguous_receiver_is_unresolved():
    code = PROXY + """
class Other:
    pass

def probe(flag):
    if flag:
        obj = Proxy(1)
    else:
        obj = Other()
    return obj.missing
"""
    got = sites(code)
    assert "unresolved_property:missing:ambiguous_receiver" in got
    assert "Proxy.__getattr__" not in got


def test_getattribute_override_blocks_the_fallback():
    code = PROXY + """
class Child(Proxy):
    def __getattribute__(self, name):
        return 0

def probe():
    return Child(1).missing
"""
    assert "unresolved_property:missing:dynamic_attribute" in sites(code)


def test_decorated_getattr_is_not_trusted():
    code = """
class Proxy:
    @some_decorator
    def __getattr__(self, name):
        return name

def probe(p: Proxy):
    return p.missing
"""
    assert sites(code) == ["unresolved_property:missing:dynamic_member"]


# ------------------------------------------------------------------ descriptors
def test_non_data_descriptor_read_runs_get():
    assert sites(LAZY + "def probe(b: Box):\n    return b.value\n") == ["Lazy.__get__"]


def test_class_level_read_runs_get():
    assert sites(LAZY + "def probe():\n    return Box.value\n") == ["Lazy.__get__"]


def test_inherited_get_is_resolved():
    code = """
class Base:
    def __get__(self, obj, owner):
        return 1

class Lazy(Base):
    pass

class Box:
    value = Lazy()

def probe(b: Box):
    return b.value
"""
    assert sites(code) == ["Base.__get__"]


def test_instance_write_shadows_a_non_data_descriptor():
    code = LAZY + "def touch(b: Box):\n    b.value = 2\ndef probe(b: Box):\n    return b.value\n"
    assert sites(code) == ["unresolved_property:value:instance_attribute"]


def test_data_descriptor_wins_over_the_owners_own_writes():
    code = """
class Field:
    def __get__(self, obj, owner):
        return 1

    def __set__(self, obj, value):
        pass

class Box:
    value = Field()

    def __init__(self):
        self.value = 2

def probe(b: Box):
    return b.value
"""
    assert sites(code) == ["Field.__get__"]


def test_patched_descriptor_is_unresolved():
    code = LAZY + "Box.value = 3\ndef probe(b: Box):\n    return b.value\n"
    assert sites(code) == ["unresolved_property:value:class_patched"]


def test_unproven_receiver_of_a_descriptor_name_is_unresolved():
    assert sites(LAZY + "def probe(b):\n    return b.value\n") == [
        "unresolved_property:value:unproven_receiver"
    ]


def test_class_value_without_get_is_an_ordinary_attribute():
    code = """
class Plain:
    pass

class Box:
    value = Plain()

def probe(b: Box):
    return b.value
"""
    assert sites(code) == []


# ------------------------------------------------------- aliases and rebinding
def test_receiver_alias_keeps_the_evidence():
    code = LAZY + "def probe(b: Box):\n    c = b\n    return c.value\n"
    assert sites(code) == ["Lazy.__get__"]


@pytest.mark.parametrize(
    "body",
    [
        "Alias = Lazy\nclass Box:\n    value = Alias()\n",
        "shared = Lazy()\nclass Box:\n    value = shared\n",
        "Alias1 = Lazy\nAlias2 = Alias1\nd1 = Alias2()\nd2 = d1\nclass Box:\n    value = d2\n",
    ],
    ids=["class-alias", "shared-instance", "alias-chain"],
)
def test_aliased_descriptor_resolves_get(body):
    code = "class Lazy:\n    def __get__(self, obj, owner):\n        return 1\n" + body
    assert sites(code + "def probe(b: Box):\n    return b.value\n") == ["Lazy.__get__"]
    assert sites(code + "def probe():\n    return Box.value\n") == ["Lazy.__get__"]


def test_function_scoped_descriptor_alias_resolves():
    code = """
def build():
    class LocalDesc:
        def __get__(self, obj, owner):
            return 1

    Alias = LocalDesc
    shared = Alias()

    class Box:
        value = shared

    return Box().value
"""
    assert "build.LocalDesc.__get__" in sites(code, caller="build")


@pytest.mark.parametrize(
    "body",
    [
        "a = b = Lazy()\nclass Box:\n    value = a\n",
        "a, b = Lazy(), Lazy()\nclass Box:\n    value = a\n",
        "shared = Lazy()\nshared = 1\nclass Box:\n    value = shared\n",
        "shared = Lazy()\ndel shared\nclass Box:\n    value = shared\n",
        "if True:\n    shared = Lazy()\nclass Box:\n    value = shared\n",
        "shared = Lazy()\nglobals()['shared'] = 1\nclass Box:\n    value = shared\n",
        "shared = Lazy()\nsetattr(shared, 'x', 1)\nclass Box:\n    value = shared\n",
        "shared = Lazy()\nexec('shared = 1')\nclass Box:\n    value = shared\n",
        "def make():\n    return Lazy()\nshared = make()\nclass Box:\n    value = shared\n",
        "from ext import Imported\nAlias = Imported\nclass Box:\n    value = Alias()\n",
    ],
    ids=[
        "multiple-targets",
        "tuple-unpacking",
        "rebound",
        "deleted",
        "conditional",
        "globals-reflection",
        "setattr-reflection",
        "exec-reflection",
        "dynamic-factory",
        "imported-class-alias",
    ],
)
def test_invalid_or_dynamic_descriptor_aliases_are_rejected(body):
    code = "class Lazy:\n    def __get__(self, obj, owner):\n        return 1\n" + body
    assert sites(code + "def probe(b: Box):\n    return b.value\n") == []


@pytest.mark.parametrize(
    "header",
    [
        "class Lazy:\n    def __new__(cls):\n        return super().__new__(cls)\n    def __get__(self, obj, owner):\n        return 1",
        "class Lazy(metaclass=Meta):\n    def __get__(self, obj, owner):\n        return 1",
        "@custom_dec\nclass Lazy:\n    def __get__(self, obj, owner):\n        return 1",
    ],
    ids=["custom-new", "custom-metaclass", "unknown-decorator"],
)
def test_aliased_descriptor_with_dynamic_allocation_or_modifiers_stays_unresolved(header):
    code = header + "\nAlias = Lazy\nshared = Alias()\nclass Box:\n    value = shared\n"
    assert sites(code + "def probe(b: Box):\n    return b.value\n") == [
        "unresolved_property:value:custom_descriptor"
    ]


def test_aliased_descriptor_preserves_inheritance_and_shadowing():
    code = """
class BaseDesc:
    def __get__(self, obj, owner):
        return 1

class SubDesc(BaseDesc):
    pass

shared = SubDesc()

class Base:
    value = shared

class Child(Base):
    pass

def read_child(c: Child):
    return c.value
"""
    assert sites(code, caller="read_child") == ["BaseDesc.__get__"]

    shadowed = code + "def touch(c: Child):\n    c.value = 2\n"
    assert sites(shadowed, caller="read_child") == ["unresolved_property:value:instance_attribute"]


def test_aliased_data_descriptor_wins_over_owners_own_writes():
    code = """
class Field:
    def __get__(self, obj, owner):
        return 1

    def __set__(self, obj, value):
        pass

Alias = Field
shared = Alias()

class Box:
    value = shared

    def __init__(self):
        self.value = 2

def probe(b: Box):
    return b.value
"""
    assert sites(code) == ["Field.__get__"]


def test_aliased_descriptor_is_never_instantiated_or_executed(tmp_path):
    marker = tmp_path / "executed"
    code = f"""
class Lazy:
    def __init__(self):
        open({str(marker)!r}, "w")

    def __get__(self, obj, owner):
        open({str(marker)!r}, "w")

Alias = Lazy
shared = Alias()

class Box:
    value = shared

def probe(b: Box):
    return b.value
"""
    ComplexityAnalyzer().analyze(_tree(code))
    assert not marker.exists()


@pytest.mark.parametrize(
    ("rebinding", "reason"),
    [
        ("A = Lazy\nA.__get__ = None\n", "class_patched"),
        ("setattr(Box, 'value', 3)\n", "class_patched"),
        ("A = Box\nA.value = 3\n", "instance_attribute"),
        ("class Box:\n    value = 1\n", "unproven_receiver"),
    ],
    ids=["get-patched-through-alias", "setattr", "written-through-alias", "class-redefined"],
)
def test_rebound_members_and_classes_are_unresolved(rebinding, reason):
    code = LAZY + rebinding + "def probe(b: Box):\n    return b.value\n"
    assert sites(code) == [f"unresolved_property:value:{reason}"]


# ---------------------------------------------------------------------- getattr
def test_literal_getattr_call_reaches_the_method():
    code = RUNNER + 'def probe(r: Runner, xs):\n    getattr(r, "run")(xs)\n'
    assert sites(code) == ["Runner.run", "builtin:getattr"]
    assert time_of(code) == "O(n)"


def test_literal_getattr_of_a_property_runs_the_getter():
    code = """
class Box:
    @property
    def value(self):
        return 1

def probe(b: Box):
    return getattr(b, "value")
"""
    assert sites(code) == ["Box.value", "builtin:getattr"]


def test_literal_getattr_with_a_default_is_constant():
    code = RUNNER + 'def probe(r: Runner):\n    return getattr(r, "missing", None)\n'
    assert sites(code) == ["builtin:getattr"]
    assert time_of(code) == "O(1)"


@pytest.mark.parametrize(
    "probe",
    [
        "def probe(r: Runner, name, xs):\n    getattr(r, name)(xs)\n",
        'def probe(r, xs):\n    getattr(r, "run")(xs)\n',
        'def probe(r: Runner, getattr, xs):\n    getattr(r, "run")(xs)\n',
        'def touch(o):\n    o.run = None\ndef probe(r: Runner, xs):\n    getattr(r, "run")(xs)\n',
        "class Child(Runner):\n    def run(self, xs):\n        pass\n"
        'def probe(r: Runner, xs):\n    getattr(r, "run")(xs)\n',
    ],
    ids=["dynamic-name", "unproven-receiver", "shadowed-getattr", "rebound", "overridden"],
)
def test_near_miss_getattr_calls_get_no_edge(probe):
    assert "Runner.run" not in sites(RUNNER + probe)


# -------------------------------------------------------------- cost and safety
@pytest.mark.parametrize("hook", ["__getattr__", "__get__"])
def test_cost_of_the_hook_reaches_the_reading_loop(hook):
    params = "self, name" if hook == "__getattr__" else "self, obj, owner"
    owner, read = ("Hook", "missing") if hook == "__getattr__" else ("Box", "value")
    code = f"""
class Hook:
    def {hook}({params}):
        for row in self.rows:
            pass

class Box:
    value = Hook()

def probe(o: {owner}, items):
    for item in items:
        o.{read}
"""
    assert time_of(code) not in ("O(1)", "O(n)")


def test_analysed_hooks_are_never_executed(tmp_path):
    marker = tmp_path / "executed"
    code = f"""
open({str(marker)!r}, "w")

class Lazy:
    def __get__(self, obj, owner):
        open({str(marker)!r}, "w")

class Box:
    value = Lazy()

    def __getattr__(self, name):
        open({str(marker)!r}, "w")

def probe(b: Box):
    getattr(b, "value")
    return b.missing
"""
    ComplexityAnalyzer().analyze(_tree(code))
    assert not marker.exists()

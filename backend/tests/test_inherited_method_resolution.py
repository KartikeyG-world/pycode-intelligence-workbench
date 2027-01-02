"""Regression tests for conservative inherited-method call resolution."""

import pytest

from app.analyzers.call_graph import CallGraph
from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.function_index import FunctionIndex


def _method(index, qualified_name):
    return next(
        info for info in index.functions.values()
        if info.qualified_name == qualified_name
    )


def _site_for(graph, caller, method):
    caller_info = _method(graph.index, caller)
    return next(
        site for site in graph.call_sites
        if site.caller_id == caller_info.func_id and site.callee_name == method
    )


def test_inherited_self_method_resolves_through_single_inheritance():
    tree = __import__("ast").parse("""
class Base:
    def run(self):
        return 1

class Child(Base):
    def execute(self):
        return self.run()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    site = _site_for(graph, "Child.execute", "run")
    assert site.is_resolved
    assert site.callee_id == _method(index, "Base.run").func_id


def test_typed_instance_receiver_resolves_inherited_method():
    tree = __import__("ast").parse("""
class Base:
    def run(self):
        return 1

class Child(Base):
    pass

def invoke(value: Child):
    return value.run()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    site = _site_for(graph, "invoke", "run")
    assert site.is_resolved
    assert site.callee_id == _method(index, "Base.run").func_id


def test_c3_mro_selects_first_method_in_multiple_inheritance():
    tree = __import__("ast").parse("""
class Root:
    def run(self):
        return 0

class Left(Root):
    def run(self):
        return 1

class Right(Root):
    def run(self):
        return 2

class Child(Left, Right):
    def execute(self):
        return self.run()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    site = _site_for(graph, "Child.execute", "run")
    assert site.is_resolved
    assert site.callee_id == _method(index, "Left.run").func_id


def test_override_wins_over_inherited_method():
    tree = __import__("ast").parse("""
class Base:
    def run(self):
        return 1

class Child(Base):
    def run(self):
        return 2

    def execute(self):
        return self.run()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    site = _site_for(graph, "Child.execute", "run")
    assert site.is_resolved
    assert site.callee_id == _method(index, "Child.run").func_id


def test_unrelated_same_named_method_is_not_selected():
    tree = __import__("ast").parse("""
class First:
    def run(self):
        return 1

class Second:
    def run(self):
        return 2

class Caller:
    def execute(self):
        return self.run()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    site = _site_for(graph, "Caller.execute", "run")
    assert not site.is_resolved
    assert site.unresolved_reason == "dynamic_dispatch:run"


def test_unknown_receiver_type_stays_unresolved():
    tree = __import__("ast").parse("""
class Base:
    def run(self):
        return 1

def invoke(value):
    return value.run()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    site = _site_for(graph, "invoke", "run")
    assert not site.is_resolved
    assert site.unresolved_reason == "dynamic_dispatch:run"


def test_inconsistent_or_dynamic_hierarchy_stays_unresolved():
    tree = __import__("ast").parse("""
def make_base():
    return object

DynamicBase = make_base()

class Child(DynamicBase):
    def run(self):
        return 1

class Caller:
    def execute(self):
        return self.run()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    site = _site_for(graph, "Caller.execute", "run")
    assert not site.is_resolved


def test_nested_class_hierarchy_resolves_within_lexical_factory_scope():
    tree = __import__("ast").parse("""
def factory():
    class Base:
        def run(self):
            return 1

    class Child(Base):
        def execute(self):
            return self.run()

    return Child
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    site = _site_for(graph, "factory.Child.execute", "run")
    assert site.is_resolved
    assert site.callee_id == _method(index, "factory.Base.run").func_id


def test_instance_call_resolves_static_and_class_methods():
    tree = __import__("ast").parse("""
class Base:
    @staticmethod
    def static_run():
        return 1

    @classmethod
    def class_run(cls):
        return 2

class Child(Base):
    def execute(self):
        self.static_run()
        self.class_run()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    static_site = _site_for(graph, "Child.execute", "static_run")
    class_site = _site_for(graph, "Child.execute", "class_run")
    assert static_site.is_resolved
    assert static_site.callee_id == _method(index, "Base.static_run").func_id
    assert class_site.is_resolved
    assert class_site.callee_id == _method(index, "Base.class_run").func_id


def test_module_level_monkey_patch_blocks_inherited_method_resolution():
    tree = __import__("ast").parse("""
class Base:
    def run(self):
        return 1

class Child(Base):
    def execute(self):
        return self.run()

def replacement(self):
    return 2

Base.run = replacement
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    site = _site_for(graph, "Child.execute", "run")
    assert not site.is_resolved
    assert site.unresolved_reason == "dynamic_dispatch:run"


def test_class_body_rebinding_blocks_method_resolution():
    tree = __import__("ast").parse("""
class Base:
    def run(self):
        return 1
    run = replacement

class Child(Base):
    def execute(self):
        return self.run()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    site = _site_for(graph, "Child.execute", "run")
    assert not site.is_resolved
    assert site.unresolved_reason == "dynamic_dispatch:run"


def test_class_receiver_resolves_classmethod_but_not_instance_method():
    tree = __import__("ast").parse("""
class Base:
    def instance_run(self):
        return 1

    @classmethod
    def class_run(cls):
        return 2

def invoke():
    Base.class_run()
    Base.instance_run()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    class_site = _site_for(graph, "invoke", "class_run")
    instance_site = _site_for(graph, "invoke", "instance_run")
    assert class_site.is_resolved
    assert class_site.callee_id == _method(index, "Base.class_run").func_id
    assert not instance_site.is_resolved
    assert instance_site.unresolved_reason == "dynamic_dispatch:instance_run"


def test_custom_getattribute_keeps_inherited_dispatch_dynamic():
    tree = __import__("ast").parse("""
class Base:
    def run(self):
        return 1

class Child(Base):
    def __getattribute__(self, name):
        return object.__getattribute__(self, name)

    def execute(self):
        return self.run()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    site = _site_for(graph, "Child.execute", "run")
    assert not site.is_resolved
    assert site.unresolved_reason == "dynamic_dispatch:run"


def test_inherited_container_named_methods_keep_source_targets():
    tree = __import__("ast").parse("""
class Base:
    def append(self, value):
        return value

    def clear(self):
        pass

class Child(Base):
    pass

def invoke(value: Child):
    value.append(1)
    value.clear()
""")
    index = FunctionIndex.from_ast(tree)
    graph = CallGraph(index)

    for name in ("append", "clear"):
        site = _site_for(graph, "invoke", name)
        assert site.is_resolved
        assert not site.is_builtin
        assert site.callee_id == _method(index, f"Base.{name}").func_id


_EXPLICIT_SUPER = """
class Base:
    def run(self):
        return 1

class Middle(Base):
    def run(self):
        return 2

class Child(Middle):
    def run(self):
        return {call}.run()
"""


def _super_site(source, caller="Child.run"):
    index = FunctionIndex.from_ast(__import__("ast").parse(source))
    return index, _site_for(CallGraph(index), caller, "run")


@pytest.mark.parametrize("call", ["super()", "super(Child, self)"])
def test_explicit_super_resolves_like_zero_argument_super(call):
    index, site = _super_site(_EXPLICIT_SUPER.format(call=call))

    assert site.is_resolved
    assert site.callee_id == _method(index, "Middle.run").func_id


def test_explicit_super_resolves_in_a_classmethod():
    index, site = _super_site("""
class Base:
    @classmethod
    def run(cls):
        return 1

class Child(Base):
    @classmethod
    def run(cls):
        return super(Child, cls).run()
""")

    assert site.is_resolved
    assert site.callee_id == _method(index, "Base.run").func_id


def test_explicit_super_leaves_no_call_site_for_super_itself():
    index = FunctionIndex.from_ast(
        __import__("ast").parse(_EXPLICIT_SUPER.format(call="super(Child, self)"))
    )

    assert all(site.callee_name != "super" for site in CallGraph(index).call_sites)


@pytest.mark.parametrize(
    "call",
    [
        "super(Middle, self)",
        "super(Base, self)",
        "super(Other, self)",
        "super(Child, other)",
        "super(type(self), self)",
        "super(Child)",
        "super(Child, *args)",
    ],
)
def test_unsupported_explicit_super_stays_unresolved(call):
    _, site = _super_site(_EXPLICIT_SUPER.format(call=call))

    assert not site.is_resolved


@pytest.mark.parametrize(
    "body",
    [
        "self = other\n        return super(Child, self).run()",
        "Child = Middle\n        return super(Child, self).run()",
        "return [super(Child, self).run() for self in other]",
        "return (lambda self: super(Child, self).run())(other)",
    ],
)
def test_explicit_super_with_a_rebound_name_stays_unresolved(body):
    _, site = _super_site(f"""
class Base:
    def run(self):
        return 1

class Child(Base):
    def run(self, other=None):
        {body}
""")

    assert not site.is_resolved


@pytest.mark.parametrize(
    "prefix, bases",
    [
        ("super = object\n", "Base"),
        ("from elsewhere import Mixin\n", "Base, Mixin"),
    ],
)
def test_explicit_super_respects_shadowing_and_multiple_inheritance(prefix, bases):
    _, site = _super_site(prefix + f"""
class Base:
    def run(self):
        return 1

class Child({bases}):
    def run(self):
        return super(Child, self).run()
""")

    assert not site.is_resolved


@pytest.mark.parametrize("call", ["super()", "super(Child, self)"])
def test_explicit_super_composes_the_same_cost(call):
    tree = __import__("ast").parse(f"""
class Base:
    def run(self, items):
        total = 0
        for item in items:
            total += item
        return total

class Child(Base):
    def run(self, items):
        return {call}.run(items)
""")
    result = ComplexityAnalyzer().analyze(tree)
    costs = [f["time_complexity"] for f in result.function_analyses if f["name"] == "run"]

    assert costs == ["O(n)", "O(n)"]


@pytest.mark.parametrize("call", ["super()", "super(Child, self)"])
def test_explicit_super_property_read_resolves_to_the_base_getter(call):
    index = FunctionIndex.from_ast(__import__("ast").parse(f"""
class Base:
    @property
    def size(self):
        return 1

class Child(Base):
    def run(self):
        return {call}.size
"""))
    graph = CallGraph(index)
    caller = _method(index, "Child.run").func_id
    sites = [s for s in graph.call_sites if s.caller_id == caller]

    assert [(s.is_resolved, s.property_access) for s in sites] == [(True, "getter")]

"""Post-definition class patches and their effect on method resolution (issue #314)."""

import ast

import pytest

from app.analyzers.call_graph import CallGraph
from app.analyzers.function_index import FunctionIndex

CLASSES = """
class Base:
    def work(self):
        return 1

class Child(Base):
    pass

class Other:
    def work(self):
        return 2

def replacement(self):
    return 3
"""


def work_sites(code):
    tree = ast.parse(CLASSES + code)
    before = ast.dump(tree)
    graph = CallGraph(FunctionIndex.from_ast(tree))
    assert ast.dump(tree) == before
    return [s for s in graph.call_sites if s.callee_name == "work"]


def resolved(code):
    return [s.is_resolved for s in work_sites(code)]


@pytest.mark.parametrize(
    "patch",
    [
        "Base.work = replacement",
        "Base.work = Other.work",
        "del Base.work",
        "Alias = Base\nAlias.work = replacement",
        "First = Base\nSecond = First\nSecond.work = replacement",
        "setattr(Base, 'work', replacement)",
        "setattr(Base, name, replacement)",
        "delattr(Base, name)",
        "Alias = Base\nsetattr(Alias, 'work', replacement)",
        "type.__setattr__(Base, 'work', replacement)",
    ],
)
@pytest.mark.parametrize("receiver", ["Base", "Child"])
def test_patched_method_is_not_resolved_for_the_class_or_its_subclass(patch, receiver):
    code = f"{patch}\ndef go(value: {receiver}):\n    value.work()\n"

    assert resolved(code) == [False]


def test_computed_patch_also_covers_super():
    code = """
setattr(Base, name, replacement)

class Grandchild(Base):
    def run(self):
        return super().work()
"""

    assert resolved(code) == [False]


@pytest.mark.parametrize(
    "patch",
    ["setattr(Other, name, replacement)", "setattr(unknown, name, 1)", "Other.extra = replacement"],
)
def test_write_to_something_else_leaves_base_resolved(patch):
    code = f"{patch}\ndef go(value: Base):\n    value.work()\n"

    assert resolved(code) == [True]


def test_call_in_a_function_written_before_the_patch_stays_unresolved():
    code = """
def go(value: Base):
    value.work()

Base.work = replacement
"""

    assert resolved(code) == [False]


# Module statements run once and in order, so their calls can be told apart.
STATIC = """
class Base:
    @staticmethod
    def work():
        return 1

class Child(Base):
    pass

def replacement():
    return 3
"""


def module_results(code):
    graph = CallGraph(FunctionIndex.from_ast(ast.parse(STATIC + code)))
    return [s.is_resolved for s in graph.call_sites if s.callee_name == "work"]


@pytest.mark.parametrize(
    "patch",
    [
        "Base.work = replacement",
        "del Base.work",
        "Alias = Base\nAlias.work = replacement",
        "setattr(Base, 'work', replacement)",
        "setattr(Base, name, replacement)",
        "Alias = Base\ndelattr(Alias, name)",
        "if flag:\n    Base.work = replacement",
        "def install():\n    Base.work = replacement\ninstall()",
    ],
)
@pytest.mark.parametrize("receiver", ["Base", "Child"])
def test_module_calls_before_and_after_a_patch_differ(patch, receiver):
    code = f"{receiver}.work()\n{patch}\n{receiver}.work()\n"

    assert module_results(code) == [True, False]


@pytest.mark.parametrize(
    "code",
    [
        "for _ in items:\n    Base.work()\n    Base.work = replacement\n",
        "later = lambda: Base.work()\nBase.work = replacement\n",
        "later = (Base.work() for _ in items)\nBase.work = replacement\n",
        "def go():\n    Base.work()\ngo()\nBase.work = replacement\n",
        "def install():\n    Base.work = replacement\ninstall()\nBase.work()\n",
    ],
)
def test_calls_without_a_proven_order_stay_unresolved(code):
    # Deferred bodies may record no call site at all; none may ever resolve.
    assert not any(module_results(code))


def test_each_call_is_judged_against_the_first_patch_that_covers_it():
    code = """
Base.work()
setattr(Base, name, replacement)
Base.work()
Base.work = replacement
"""

    assert module_results(code) == [True, False]


@pytest.mark.parametrize(
    "code",
    [
        "Base = load()\nBase.work()\n",
        "for Base in items:\n    pass\nBase.work()\n",
        "[Base.work() for Base in items]\n",
        "class Holder:\n    Base = load()\n    Base.work()\n",
    ],
)
def test_module_call_on_an_uncertain_class_name_stays_unresolved(code):
    assert module_results(code) == [False]


def test_module_call_to_an_instance_method_through_the_class_stays_unresolved():
    code = """
class Plain:
    def work(self):
        return 1

Plain.work(None)
"""

    assert module_results(code) == [False]

"""Finite bounds for local iterator state machines."""
import ast
import builtins
import textwrap

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer

COUNTER = """
class Counter:
    def __init__(self, limit=3):
        self.i = 0
        self.limit = limit
    def __iter__(self):
        return self
    def __next__(self):
        if self.i >= self.limit:
            raise StopIteration
        value = self.i
        self.i += 1
        return value
"""

SEQUENCE = """
class Items:
    def __init__(self):
        self.items = (1, 2, 3, 4)
        self.i = 0
    def __iter__(self):
        return self
    def __next__(self):
        if self.i >= len(self.items):
            raise StopIteration
        value = self.items[self.i]
        self.i += 1
        return value
"""


def analyze(source):
    return ComplexityAnalyzer().analyze(ast.parse(textwrap.dedent(source)))


def function(result, name):
    return next(f for f in result.function_analyses if f["name"] == name)


def consume(cls, call, body="pass"):
    return analyze(f"{cls}\ndef f():\n    for x in {call}:\n        {body}\n")


@pytest.mark.parametrize("cls,call,count", [
    (SEQUENCE, "Items()", 4),
    (COUNTER, "Counter()", 3),
    (COUNTER, "Counter(10)", 10),
    (COUNTER, "Counter(limit=0)", 0),
    (COUNTER.replace("self.i += 1", "self.i += 2"), "Counter(5)", 3),
    (COUNTER.replace(">= self.limit", "> self.limit"), "Counter(5)", 6),
    (COUNTER.replace("self.i = 0", "self.i = 10").replace(">= self.limit", "<= 0")
     .replace("self.i += 1", "self.i -= 1"), "Counter()", 10),
])
def test_exact_bounds(cls, call, count):
    loop = consume(cls, call).loops[0]
    assert (loop["bound_status"], loop["iteration_bound"]) == ("exact", count)
    assert loop["complexity_class"] == "O(1)"


def test_early_exit_is_bounded():
    loop = consume(COUNTER, "Counter()", "break").loops[0]
    assert (loop["bound_status"], loop["iteration_bound"]) == ("bounded", 3)
    assert loop["bound_limitations"]


@pytest.mark.parametrize("old,new", [
    ("value = self.i\n", "value = input()\n"),
    ("class Counter:", "class Counter(External):"),
    ("self.i += 1", "self.i += self.step()"),
    ("self.i += 1", "self.i -= 1"),
    (">= self.limit:", "== -1:"),
    ("return self\n", "return iter([])\n"),
])
def test_unsupported_classes_are_unresolved(old, new):
    result = consume(COUNTER.replace(old, new), "Counter()")
    assert result.loops[0]["bound_status"] == "unresolved"
    assert function(result, "f")["time_complexity"] not in ("O(1)", "O(n)")


@pytest.mark.parametrize("extra", [
    "Counter.__next__ = other",
    "Alias = Counter",
    "setattr(Counter, '__next__', other)",
    "globals()['Counter'] = other",
    "StopIteration = ValueError",
])
def test_mutation_and_reflection_are_unresolved(extra):
    result = consume(f"{COUNTER}\n{extra}\n", "Counter()")
    assert result.loops[0]["bound_status"] == "unresolved"


def test_shadowed_len_is_unresolved_for_sequences():
    result = consume(f"{SEQUENCE}\nlen = other\n", "Items()")
    assert result.loops[0]["bound_status"] == "unresolved"


@pytest.mark.parametrize("body", [
    "it = Counter()\n    it.i = -100\n    for x in it:\n        pass",
    "for x in Counter(n):\n        pass",
])
def test_unproven_receiver_is_unresolved(body):
    result = analyze(f"{COUNTER}\ndef f(n):\n    {body}\n")
    assert result.loops[0]["bound_status"] == "unresolved"


@pytest.mark.parametrize("body", [
    "for x in Counter():\n        for y in data:\n            pass",
    "for y in data:\n        for x in Counter():\n            pass",
    "for x in Counter():\n        helper(data)",
    "for x in Counter():\n        for z in Counter():\n            helper(data)",
])
def test_nested_loops_and_helpers_compose(body):
    helper = "def helper(data):\n    for v in data:\n        pass\n"
    result = analyze(f"{COUNTER}\n{helper}\ndef f(data):\n    {body}\n")
    assert function(result, "f")["time_complexity"] == "O(n)"


def test_iterator_is_never_executed(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("analyzed code was executed")

    tree = ast.parse(f"{COUNTER}\nfor x in Counter():\n    pass\n")
    monkeypatch.setattr(builtins, "eval", forbidden)
    monkeypatch.setattr(builtins, "exec", forbidden)
    assert ComplexityAnalyzer().analyze(tree).loops[0]["iteration_bound"] == 3

@pytest.mark.parametrize("method", ["__init__", "__iter__", "__next__"])
def test_executable_method_defaults_are_unresolved(method):
    source = COUNTER.replace(
        f"def {method}(self",
        f"def {method}(self, unused=callback()",
    )

    source = "def callback():\n    return 3\n\n" + source

    result = consume(source, "Counter()")

    assert result.loops[0]["bound_status"] == "unresolved"

def test_executable_method_annotations_are_unresolved():
    source = COUNTER.replace(
        "def __iter__(self):",
        "def __iter__(self: callback()):",
    )

    source = "def callback():\n    return object\n\n" + source

    result = consume(source, "Counter()")

    assert result.loops[0]["bound_status"] == "unresolved"

def test_stored_iterator_instance_is_unresolved():
    result = analyze(
        f"""
        {COUNTER}

        def f():
            original = Counter()
            for item in original:
                pass
        """
    )

    assert result.loops[0]["bound_status"] == "unresolved"

def test_chained_iterator_aliases_are_unresolved():
    result = analyze(
        f"""
        {COUNTER}

        def f():
            original = Counter()
            first_alias = original
            second_alias = first_alias

            for item in second_alias:
                pass
        """
    )

    assert result.loops[0]["bound_status"] == "unresolved"
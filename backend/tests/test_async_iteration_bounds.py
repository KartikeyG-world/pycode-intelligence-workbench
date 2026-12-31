"""Issue #201: static cardinality is separate from generator advancement."""

import ast
from textwrap import indent

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.loop_analyzer import LoopAnalyzer


SOURCE = """\
async def source(n):
    for i in range(n):
        yield i
"""


def analyze(code):
    return ComplexityAnalyzer().analyze(ast.parse(code))


def consumer(code, name="drain"):
    return next(f for f in analyze(code).function_analyses if f["name"] == name)


def drain(expr, body="pass"):
    return f"\nasync def drain(stream):\n    async for x in {expr}:\n{indent(body, '        ')}\n"


@pytest.mark.parametrize(("body", "args", "count"), [
    ("yield 1\nyield 'two'\nyield", "", 3),
    ("for x in range(8, -2, -3): yield x", "", 4),
    ("for x in range(9, 0): yield x", "", 0),
    ("for x in range(100000000000000000000): yield x", "", 10**20),
    ("for x in [1, 2, 2]: yield x", "", 3),
    ("for x in (0,): yield x", "", 1),
    ("for x in range(items): yield x", "4", 4),
    ("for x in items: yield x", "('a', 'b')", 2),
    ("for x in items: yield x", "[]", 0),
])
def test_exact_sources_and_literal_wrappers(body, args, count):
    params = "items" if args else ""
    code = f"async def source({params}):\n{indent(body, '    ')}\n" + drain(f"source({args})")
    tree = ast.parse(code)
    before = ast.dump(tree, include_attributes=True)
    loop = LoopAnalyzer().analyze(tree)[-1]
    data = loop.to_dict()
    assert data["bound_status"] == "exact"
    assert data["iteration_bound"] == count
    assert "source@" in data["bound_provenance"]
    assert data["bound_limitations"] == []
    assert loop.compute_tree_complexity().big_o == "O(1)"
    result = ComplexityAnalyzer().analyze(tree)
    assert result.loops[-1] == data
    assert result.time_complexity == "O(1)"
    assert result.analysis_status == "COMPLETE"
    assert ast.dump(tree, include_attributes=True) == before


@pytest.mark.parametrize("exit_stmt", ["break", "return", "raise ValueError"])
def test_consumer_can_stop_before_exhaustion(exit_stmt):
    loop = analyze(SOURCE + drain("source(4)", exit_stmt)).loops[-1]
    assert loop["bound_status"] == "bounded"
    assert loop["iteration_bound"] == 4
    assert "exit" in loop["bound_limitations"][0]


def test_filter_is_an_upper_bound_not_an_exact_count():
    code = """\
async def source():
    for x in (0, 1, 2):
        if x:
            yield x
""" + drain("source()")
    result = analyze(code)
    assert result.time_complexity == "O(1)"
    loop = result.loops[-1]
    assert loop["bound_status"] == "bounded"
    assert loop["iteration_bound"] == 3
    assert "filter" in loop["bound_limitations"][0]


@pytest.mark.parametrize(("prefix", "expr"), [
    ("", "stream"),
    ("", "network.read_stream()"),
    ("", "queue"),
    ("", "unknown()"),
    ("class Stream:\n    def __aiter__(self): return self\n    async def __anext__(self): return 1", "Stream()"),
    ("async def source():\n    while True: yield 1", "source()"),
    ("async def source():\n    yield await queue.get()", "source()"),
    ("async def source():\n    async for x in network: yield x", "source()"),
    ("async def source():\n    for x in range(1, 5, 0): yield x", "source()"),
    ("async def source():\n    for x in [1, *stream]: yield x", "source()"),
    ("async def source():\n    for x in range(4):\n        yield x\n        yield x", "source()"),
    ("async def source():\n    def inner(): yield 1\n    return stream", "source()"),
    ("def source(): return stream", "source()"),
    ("@decorate\n" + SOURCE, "source(3)"),
    ("if flag:\n" + indent(SOURCE, "    "), "source(3)"),
    (SOURCE + "source = other", "source(3)"),
    (SOURCE + "source.__code__ = other", "source(3)"),
    (SOURCE + "source.__globals__['source'] = other", "source(3)"),
    (SOURCE + "import sys\nsys.modules[__name__].source = other", "source(3)"),
    (SOURCE + "from builtins import setattr as change\nchange(source, '__code__', other)", "source(3)"),
    (SOURCE + "change = setattr\nchange(source, '__code__', other)", "source(3)"),
    (SOURCE + "import builtins\nbuiltins.range = other", "source(3)"),
    ("async def source():\n    async for x in source(): yield x", "source()"),
    (SOURCE + "from external import *", "source(3)"),
    (SOURCE + "range = other", "source(3)"),
    (SOURCE + "def change():\n    global source\n    source = other", "source(3)"),
    (SOURCE, "source(stream)"),
    (SOURCE, "source(size())"),
    (SOURCE, "source()"),
    (SOURCE, "source(*args)"),
    (SOURCE, "source(3.5)"),
    (SOURCE, "source(3) if flag else stream"),
])
def test_no_static_proof_is_unknown_and_partial(prefix, expr):
    result = analyze(prefix + drain(expr))
    loop = result.loops[-1]
    assert loop["bound_status"] == "unresolved"
    assert loop["iteration_bound"] is None
    assert loop["bound_provenance"] is None
    assert loop["bound_limitations"]
    assert loop["bound_symbol"] == "unknown"
    assert loop["complexity_class"] == "Unknown"
    fn = next(f for f in result.function_analyses if f["name"] == "drain")
    assert fn["analysis_status"] == "PARTIAL"
    assert fn["time_complexity"].startswith("Unknown")
    assert any(u["context"] == "async_loop" for u in fn["unresolved_costs"])


def test_local_forwarder_retains_provenance_and_filter_limit():
    code = SOURCE + """
async def relay():
    async for x in source(5):
        if x:
            yield x
""" + drain("relay()")
    result = analyze(code)
    relay, outer = result.loops[-2:]
    assert relay["bound_status"] == "exact"
    assert outer["bound_status"] == "bounded"
    assert outer["iteration_bound"] == 5
    assert "relay@" in outer["bound_provenance"] and "source@" in outer["bound_provenance"]
    assert result.time_complexity == "O(1)"


def test_lexical_visibility_and_shadowing():
    code = """\
async def local():
    async def source():
        yield 1
    async for x in source(): pass

async def unrelated():
    async for x in source(): pass
"""
    local, unrelated = analyze(code).loops
    assert local["iteration_bound"] == 1
    assert unrelated["bound_status"] == "unresolved"
    shadowed = SOURCE + """
def outer(source):
    async def inner():
        async for x in source(2): pass
"""
    assert analyze(shadowed).loops[-1]["bound_status"] == "unresolved"


def test_nested_multipliers_include_only_input_sized_loops():
    code = SOURCE + """
async def work(n):
    for i in range(n): pass

async def drain(n):
    async for x in source(2):
        async for y in source(3):
            await work(n)
"""
    result = analyze(code)
    outer = result.loops[-1]
    inner, = outer["children"]
    assert inner["parent_id"] == outer["loop_id"]
    assert (outer["iteration_bound"], inner["iteration_bound"]) == (2, 3)
    assert result.time_complexity == "O(n)"
    work = next(e for e in result.cost_evidence if e.operation == "work")
    assert work.loop_multiplier == "1"
    assert work.operation_bound == "O(n)"
    mixed = code.replace("async for x in source(2)", "for x in range(n)")
    assert consumer(mixed)["time_complexity"] == "O(n²)"


@pytest.mark.parametrize("outer, inner", [("source(2)", "stream"), ("stream", "source(2)")])
def test_unresolved_level_dominates_the_whole_nest(outer, inner):
    code = SOURCE + drain(outer, f"async for y in {inner}: pass")
    result = analyze(code)
    assert result.analysis_status == "PARTIAL"
    assert result.time_complexity.startswith("Unknown")
    assert result.tight_bound == "Unknown"
    unknown_depth = 1 if outer == "stream" else 2
    assert any(u["loop_depth"] == unknown_depth for u in result.unresolved_costs)


@pytest.mark.parametrize("expr", [
    "[x async for x in source(3)]",
    "{x async for x in source(3) if x}",
    "{x: x async for x in source(3)}",
])
def test_eager_comprehensions_have_fixed_iteration_and_allocation_cost(expr):
    result = analyze(SOURCE + f"async def collect(): return {expr}")
    assert result.time_complexity == result.space_complexity == "O(1)"
    assert result.analysis_status == "COMPLETE"
    assert any("at most 3" in p for p in result.detected_patterns)
    assert any(s["generator_consumption"] == "full" for s in result.call_graph["call_sites"])


def test_creation_one_step_and_exhaustion_stay_distinct():
    code = SOURCE + """
def make(): return source(3)
async def first(): return await anext(source(3))
async def lazy(): return (x async for x in source(3))
""" + drain("source(3)")
    result = analyze(code)
    modes = {s["caller_id"].split("@")[0]: s["generator_consumption"]
             for s in result.call_graph["call_sites"] if s["callee_name"] == "source"}
    assert modes == {"make": "deferred", "first": "one", "lazy": "deferred", "drain": "full"}
    funcs = {f["name"]: f for f in result.function_analyses}
    assert funcs["make"]["time_complexity"] == "O(1)"
    assert funcs["source"]["time_complexity"] == "O(n)"
    assert funcs["drain"]["time_complexity"] == "O(1)"
    assert not any("Sequential call to 'source'" in p for p in funcs["lazy"]["patterns"])


def test_unresolved_body_does_not_erase_source_evidence_or_become_complete():
    result = analyze(SOURCE + drain("source(3)", "unknown(x)"))
    assert result.loops[-1]["iteration_bound"] == 3
    assert result.analysis_status == "PARTIAL"
    assert result.time_complexity.startswith("Unknown")
    assert any(u["operation"] == "unknown" for u in result.unresolved_costs)


def test_empty_or_filtered_source_cannot_prove_a_tight_body_cost():
    code = SOURCE + drain("source(0)", "sorted(stream)")
    result = analyze(code)
    assert result.loops[-1]["iteration_bound"] == 0
    assert result.tight_bound == "Unknown"


def test_static_analysis_does_not_run_the_source(tmp_path):
    marker = tmp_path / "executed"
    code = f"open({str(marker)!r}, 'w').close()\n" + SOURCE + drain("source(3)")
    assert analyze(code).loops[-1]["iteration_bound"] == 3
    assert not marker.exists()


def test_api_metadata_and_synchronous_contract(client):
    code = SOURCE + """
async def drain(stream, n):
    while n > 1: n //= 2
    async for x in source(2): pass
    async for x in source(5): break
    async for x in stream: pass
"""
    response = client.post("/api/analyze", json={"code": code, "title": "Async bounds"})
    assert response.status_code == 200
    data = response.json()
    sync, halving, exact, bounded, unknown = data["loops"]
    assert (sync["complexity_class"], halving["complexity_class"]) == ("O(n)", "O(log n)")
    assert "bound_status" not in sync and "iteration_bound" not in halving
    assert [x["bound_status"] for x in (exact, bounded, unknown)] == ["exact", "bounded", "unresolved"]
    assert [x["iteration_bound"] for x in (exact, bounded, unknown)] == [2, 5, None]
    assert exact["bound_provenance"] and bounded["bound_limitations"] and unknown["bound_limitations"]
    evidence = next(e for e in data["cost_evidence"] if e["operation"] == "async_for" and e["line"] == exact["lineno"])
    assert evidence["loop_multiplier"] == "1"
    assert evidence["operation_bound"] == "O(1)"
    assert not evidence["limitations"]
    assert data["analysis_status"] == "PARTIAL"


# Issue #318: a sequence of literal-yield and simple-loop segments.

@pytest.mark.parametrize(("body", "args", "count"), [
    ("for x in range(3): yield x\nfor y in range(2): yield y", "", 5),
    ("yield 1\nyield 2\nfor x in range(3): yield x", "", 5),
    ("for x in (1, 2): yield x\nyield 'end'", "", 3),
    ("for x in range(5, 0): yield x\nfor y in [7]: yield y", "", 1),
    ("for x in range(10, 0, -3): yield x\nyield", "", 5),
    ("for x in range(0, 10, 4): yield x\nfor y in range(2): yield y", "", 5),
    ("for x in items: yield x\nfor y in items: yield y", "(1, 2)", 4),
])
def test_sequential_segments_sum_to_an_exact_count(body, args, count):
    params = "items" if args else ""
    code = f"async def source({params}):\n{indent(body, '    ')}\n" + drain(f"source({args})")
    tree = ast.parse(code)
    before = ast.dump(tree, include_attributes=True)
    result = ComplexityAnalyzer().analyze(tree)
    loop = result.loops[-1]
    assert loop["bound_status"] == "exact"
    assert loop["iteration_bound"] == count
    assert "sequential yield segments" in loop["bound_provenance"]
    assert loop["bound_limitations"] == []
    assert result.time_complexity == "O(1)"
    assert result.analysis_status == "COMPLETE"
    assert ast.dump(tree, include_attributes=True) == before


def test_filtered_segment_makes_the_sum_an_upper_bound():
    code = """\
async def source():
    for x in (0, 1):
        yield x
    for y in (0, 1, 2):
        if y:
            yield y
""" + drain("source()")
    loop = analyze(code).loops[-1]
    assert loop["bound_status"] == "bounded"
    assert loop["iteration_bound"] == 5
    assert "filter" in loop["bound_limitations"][0]


@pytest.mark.parametrize("body", [
    "for x in range(2): yield x\nwhile True: yield 1",
    "for x in range(2): yield x\nn = 1",
    "for x in range(2): yield x\nif flag: yield 1",
    "for x in range(2): yield x\nasync for z in network: yield z",
    "for x in range(2): yield x\nyield await queue.get()",
    "for x in range(2): yield x\nfor y in stream: yield y",
    "for x in range(2): yield x\nreturn",
    "for x in range(2): yield x\nfor y in range(2):\n    yield y\n    yield y",
    "for x in range(2): yield x\nfor y in range(1, 5, 0): yield y",
    "for range in (1, 2): yield range\nfor x in range(3): yield x",
])
def test_one_unproven_segment_leaves_the_whole_source_unresolved(body):
    code = f"async def source():\n{indent(body, '    ')}\n" + drain("source()")
    result = analyze(code)
    loop = result.loops[-1]
    assert loop["bound_status"] == "unresolved"
    assert loop["iteration_bound"] is None
    fn = next(f for f in result.function_analyses if f["name"] == "drain")
    assert fn["analysis_status"] == "PARTIAL"


def test_sequential_segments_are_not_executed(tmp_path):
    marker = tmp_path / "executed"
    code = (f"open({str(marker)!r}, 'w').close()\n"
            "async def source():\n    yield 1\n    for x in range(2): yield x\n" + drain("source()"))
    assert analyze(code).loops[-1]["iteration_bound"] == 3
    assert not marker.exists()

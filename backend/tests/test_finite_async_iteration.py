"""End-to-end cardinality proofs and conservative fallbacks for issue #201."""

import ast

import pytest

from app.analyzers.complexity_analyzer import ComplexityAnalyzer

SOURCE = """
async def finite():
    yield 0
    for item in (1, 2, 3):
        yield item
"""


def function(code, name="drain"):
    result = ComplexityAnalyzer().analyze(ast.parse(code))
    data = next(f for f in result.function_analyses if f["name"] == name)
    data["async_loop_trees"] = [
        loop for loop in result.loops
        if "async_cardinality" in loop or any("async_cardinality" in child for child in loop["children"])
    ]
    return data


def test_direct_literal_source_reports_exact_count_and_constant_cost():
    drain = function(SOURCE + """
async def drain():
    async for value in finite():
        pass
""")
    assert drain["time_complexity"] == "O(1)"
    assert drain["analysis_status"] == "COMPLETE"
    bound = drain["async_loop_trees"][0]["async_cardinality"]
    assert bound == {
        "status": "exact", "count": 4, "provenance": "local literal-yield source 'finite'",
    }


def test_filtered_local_wrapper_preserves_only_an_upper_bound():
    drain = function(SOURCE + """
async def drain():
    async for value in (x async for x in finite() if x):
        pass
""")
    assert drain["time_complexity"] == "O(1)"
    assert drain["analysis_status"] == "COMPLETE"
    bound = drain["async_loop_trees"][0]["async_cardinality"]
    assert bound["status"] == "bounded"
    assert bound["count"] == 4
    assert "async generator expression" in bound["provenance"]


def test_fixed_outer_loop_does_not_scale_linear_helper():
    drain = function(SOURCE + """
def helper(n):
    for _ in range(n):
        pass

async def drain(n):
    async for value in finite():
        helper(n)
""")
    assert drain["time_complexity"] == "O(n)"
    assert drain["analysis_status"] == "COMPLETE"


def test_fixed_nested_loop_does_not_add_a_variable_dimension():
    drain = function(SOURCE + """
async def drain(n):
    for _ in range(n):
        async for value in finite():
            pass
""")
    assert drain["time_complexity"] == "O(n)"
    child = drain["async_loop_trees"][0]["children"][0]
    assert child["async_cardinality"]["count"] == 4


def test_fixed_outer_loop_preserves_retained_inner_outputs():
    drain = function(SOURCE + """
def helper(n):
    return [0] * n

async def drain(n):
    outputs = []
    async for _ in finite():
        for value in range(n):
            outputs.append(helper(n))
    return outputs
""")
    assert drain["time_complexity"] == "O(n²)"
    assert drain["space_complexity"] == "O(n²)"


@pytest.mark.parametrize("expr", [
    "[x async for x in finite()]",
    "{x async for x in finite()}",
    "{x: x async for x in finite()}",
])
def test_eager_finite_collection_comprehensions(expr):
    drain = function(SOURCE + f"""
async def drain():
    return {expr}
""")
    assert drain["time_complexity"] == "O(1)"
    assert drain["space_complexity"] == "O(1)"
    assert drain["analysis_status"] == "COMPLETE"
    assert drain["async_loop_trees"][0]["async_cardinality"]["count"] == 4


@pytest.mark.parametrize("tail", [
    """
async def drain(finite):
    async for _ in finite():
        pass
""",
    """
finite = replacement
async def drain():
    async for _ in finite():
        pass
""",
    """
async def drain(stream):
    async for _ in stream:
        pass
""",
    """
async def drain(n, stream):
    for _ in range(n):
        async for _ in stream:
            pass
""",
    """
async def drain(stream):
    return [x async for x in stream]
""",
    """
async def rebind():
    global finite
    finite = external_source

async def drain():
    async for _ in finite():
        pass
""",
    """
async def drain():
    async for value in finite():
        async for _ in external_stream:
            pass
""",
])
def test_dynamic_shadowed_and_nested_sources_stay_unknown(tail):
    drain = function(SOURCE + tail)
    assert "Unknown" in drain["time_complexity"]
    assert drain["analysis_status"] == "PARTIAL"


def test_deferred_one_step_and_eager_consumption_stay_distinct():
    parsed = ComplexityAnalyzer().analyze(ast.parse(SOURCE + """
def make():
    return finite()

async def lazy():
    return (x async for x in finite())

async def first():
    return await anext(finite())

async def drain():
    return [x async for x in finite()]
"""))
    sites = {
        site["caller_id"]: site
        for site in parsed.call_graph["call_sites"] if site["callee_name"] == "finite"
    }
    for routine, consumption in (("make", "deferred"), ("lazy", "deferred"), ("first", "one"), ("drain", "full")):
        analysis = next(f for f in parsed.function_analyses if f["name"] == routine)
        assert sites[analysis["func_id"]]["generator_consumption"] == consumption
        assert analysis["time_complexity"] == "O(1)"


def test_api_exposes_static_bound_provenance(client):
    response = client.post("/api/analyze", json={"title": "Fixed async source", "code": SOURCE + """
async def drain():
    async for value in finite():
        pass
"""})
    assert response.status_code == 200
    data = response.json()
    drain = next(f for f in data["function_analyses"] if f["name"] == "drain")
    assert drain["time_complexity"] == "O(1)"
    assert data["loops"][-1]["async_cardinality"]["count"] == 4
    assert data["loops"][-1]["async_cardinality"]["status"] == "exact"

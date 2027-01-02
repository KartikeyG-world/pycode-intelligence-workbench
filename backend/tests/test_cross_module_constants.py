"""Unit and scoping tests for conservative cross-module constant resolution (#326)."""

import ast

from app.analyzers.call_graph import CallGraph
from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.cross_module_constants import (
    UNRESOLVED,
    ScopedConstantEnv,
    extract_module_constants,
    is_constant_bounded_single_range_call,
    resolve_cross_module_constants,
)
from app.analyzers.function_index import FunctionIndex
from app.analyzers.project_analyzer import _resolve_relative_module


def test_extract_module_constants_literals_and_rejections():
    code = """
MAX_ITEMS = 12
PI_APPROX = 3.14
LABEL = "ok"
ENABLED = True
NEG = -5
PAIR = (1, "a", False)
ANNOTATED: int = 8
DOUBLE = MAX_ITEMS * 2
REBOUND = 1
REBOUND = 2
AUG = 1
AUG += 1
MUTABLE = [1, 2, 3]
DYNAMIC = len("abc")
if ENABLED:
    CONDITIONAL = 99
"""
    tree = ast.parse(code)
    consts = extract_module_constants(tree)
    assert consts == {
        "MAX_ITEMS": 12,
        "PI_APPROX": 3.14,
        "LABEL": "ok",
        "ENABLED": True,
        "NEG": -5,
        "PAIR": (1, "a", False),
        "ANNOTATED": 8,
        "DOUBLE": 24,
    }


def test_extract_rejects_global_mutation_delete_shadowing_and_dynamic_namespace():
    code_with_global = """
LIMIT = 10
FLAG = True
def mutate():
    global LIMIT
    LIMIT = 99
def shadow_def():
    return 1
shadow_def = 5
DEL_ME = 7
del DEL_ME
"""
    consts = extract_module_constants(ast.parse(code_with_global))
    assert consts == {"FLAG": True}

    code_with_exec = """
LIMIT = 10
exec("LIMIT = 99")
"""
    assert extract_module_constants(ast.parse(code_with_exec)) == {}


def test_resolve_cross_module_constants_named_aliased_reexported_and_cycles():
    mod_a = ast.parse("MAX_ITEMS = 12\nFLAG = True\n")
    mod_pkg = ast.parse("from .a import MAX_ITEMS\n")
    mod_b = ast.parse("from pkg import MAX_ITEMS\nfrom a import FLAG as IS_ENABLED\n")
    mod_c = ast.parse("from d import X\n")
    mod_d = ast.parse("from c import X\n")

    trees = {
        "a": (mod_a, False),
        "pkg": (mod_pkg, True),
        "pkg.a": (mod_a, False),
        "b": (mod_b, False),
        "c": (mod_c, False),
        "d": (mod_d, False),
    }
    resolved = resolve_cross_module_constants(trees, _resolve_relative_module)
    assert resolved["a"] == {}
    assert resolved["pkg"] == {"MAX_ITEMS": 12}
    assert resolved["b"] == {"MAX_ITEMS": 12, "IS_ENABLED": True}
    assert resolved["c"] == {}
    assert resolved["d"] == {}


def test_resolve_rejects_ambiguous_rebound_wildcard_and_external_mutations():
    mod_a = ast.parse("LIMIT = 10\nSAFE = 'abc'\nOTHER = 4\n")
    mod_b = ast.parse("LIMIT = 20\n")
    mod_star = ast.parse("SAFE = 1\n")

    consumer_ambig = ast.parse("from a import LIMIT\nfrom b import LIMIT\n")
    consumer_rebound = ast.parse("from a import LIMIT\nLIMIT = 5\n")
    consumer_wild = ast.parse("from a import SAFE\nfrom star_mod import *\nfrom a import OTHER\n")
    mutator = ast.parse("import a\na.LIMIT = 99\n")

    trees = {
        "a": (mod_a, False),
        "b": (mod_b, False),
        "star_mod": (mod_star, False),
        "consumer_ambig": (consumer_ambig, False),
        "consumer_rebound": (consumer_rebound, False),
        "consumer_wild": (consumer_wild, False),
        "mutator": (mutator, False),
    }
    resolved = resolve_cross_module_constants(trees, _resolve_relative_module)
    assert resolved["consumer_ambig"] == {}
    assert resolved["consumer_rebound"] == {}
    assert resolved["consumer_wild"] == {"OTHER": 4}


def test_scoped_constant_env_respects_python_legb_and_class_scope_rules():
    code = """
from cfg import LIMIT, TAG

def outer(LIMIT):
    def inner():
        return LIMIT
    return inner()

def uses_module_const():
    a = [LIMIT for LIMIT in range(3)]
    b = (lambda LIMIT: LIMIT)(1)
    return LIMIT, a, b

class Box:
    LIMIT = 99
    def method(self):
        return LIMIT
    def shadowed_method(self, LIMIT):
        return LIMIT
"""
    tree = ast.parse(code)
    env = ScopedConstantEnv(tree, {"LIMIT": 5, "TAG": "ok"})

    resolved_sites = []
    unresolved_sites = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "LIMIT" and isinstance(node.ctx, ast.Load):
            val = env.resolve_name(node)
            if val is UNRESOLVED:
                unresolved_sites.append(node.lineno)
            else:
                resolved_sites.append(node.lineno)

    # Line 6 (outer->inner closure over param LIMIT), 10 (comp elt LIMIT),
    # 11 (lambda body LIMIT), 19 (shadowed_method param LIMIT) are shadowed.
    # Line 12 (uses_module_const return LIMIT) and line 17 (Box.method return LIMIT)
    # resolve to module-level imported LIMIT per Python LEGB scoping.
    assert sorted(resolved_sites) == [12, 17]
    assert sorted(unresolved_sites) == [6, 10, 11, 19]


def test_is_constant_bounded_single_range_call_respects_env_and_bools():
    callee = ast.parse("def work(n):\n    for _ in range(n):\n        pass\n").body[0]
    caller_const = ast.parse("work(LIMIT)\n")
    caller_bool = ast.parse("work(FLAG)\n")
    call_const = caller_const.body[0].value
    call_bool = caller_bool.body[0].value
    env_const = ScopedConstantEnv(caller_const, {"LIMIT": 8})
    env_bool = ScopedConstantEnv(caller_bool, {"FLAG": True})

    assert is_constant_bounded_single_range_call(callee, call_const, env_const) is True
    assert is_constant_bounded_single_range_call(callee, call_bool, env_bool) is False


def test_call_graph_and_complexity_analyzer_classify_constant_arguments_without_ast_mutation():
    code = """
from cfg import CAP

def spin(n):
    total = 0
    for i in range(n):
        total += i
    return total

def run(n):
    return spin(CAP) + spin(n)
"""
    tree = ast.parse(code)
    before_dump = ast.dump(tree)

    index = FunctionIndex.from_ast(tree)
    env = ScopedConstantEnv(tree, {"CAP": 10})
    cg = CallGraph(index, constant_env=env)
    run_id = next(fid for fid, info in index.functions.items() if info.name == "run")
    run_sites = [s for s in cg.call_sites if s.caller_id == run_id]
    assert len(run_sites) == 2
    by_arg = {s.arg_descriptions[0]: s.arg_classifications[0]["category"] for s in run_sites}
    assert by_arg == {
        "constant:10": "CONSTANT",
        "var:n": "SAME_INPUT_SIZE",
    }

    res = ComplexityAnalyzer().analyze(tree, module_constants={"CAP": 10})
    by_name = {fa["name"]: fa for fa in res.function_analyses}
    assert by_name["spin"]["time_complexity"] == "O(n)"
    assert by_name["run"]["time_complexity"] == "O(n)"

    only_const_code = """
from cfg import CAP

def spin(n):
    for _ in range(n):
        pass

def fixed():
    return spin(CAP)
"""
    only_const_tree = ast.parse(only_const_code)
    res_fixed = ComplexityAnalyzer().analyze(only_const_tree, module_constants={"CAP": 10})
    by_fixed = {fa["name"]: fa for fa in res_fixed.function_analyses}
    assert by_fixed["fixed"]["time_complexity"] == "O(1)"
    assert ast.dump(tree) == before_dump

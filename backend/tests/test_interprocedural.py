import ast
import pytest
from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.call_graph import CallGraph
from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.function_index import FunctionIndex


@pytest.fixture
def analyzer():
    return ComplexityAnalyzer()


@pytest.fixture
def parser():
    return SafeASTParser()


# ==============================================================================
# TEST GROUP A: INTERPROCEDURAL CALLS
# ==============================================================================

def test_helper_called_once_linear(analyzer, parser):
    """1. O(n) helper called once sequentially in caller yields O(n)."""
    code = """
def helper(arr):
    total = 0
    for x in arr:
        total += x
    return total

def main_func(arr):
    result = helper(arr)
    return result
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n)"
    assert res.analysis_scope == "function"
    assert res.analysis_target == "main_func"


def test_helper_called_n_times_quadratic(analyzer, parser):
    """2. O(n) helper called inside an O(n) loop multiplies to O(n²)."""
    code = """
def helper(arr):
    total = 0
    for x in arr:
        total += x
    return total

def main_func(arr):
    result = 0
    for i in range(len(arr)):
        result += helper(arr)
    return result
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n²)"
    assert "Two nested loops" in res.complexity_reasoning or "multiplies iteration cost" in res.complexity_reasoning or "scaling" in res.complexity_reasoning


def test_linearithmic_helper_called_n_times(analyzer, parser):
    """3. O(n log n) sorting helper called n times scales to O(n² log n)."""
    code = """
def sort_helper(arr):
    return sorted(arr)

def process_all(matrix):
    n = len(matrix)
    for i in range(n):
        sort_helper(matrix[i])
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert "log" in res.time_complexity and ("n²" in res.time_complexity or "n^2" in res.time_complexity)


def test_two_sequential_helpers(analyzer, parser):
    """4. Two sequential O(n) function calls yield O(max(n, n)) = O(n)."""
    code = """
def step_one(arr):
    for x in arr:
        pass

def step_two(arr):
    for x in arr:
        pass

def run(arr):
    step_one(arr)
    step_two(arr)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n)"


def test_multiple_callers_of_shared_helper(analyzer, parser):
    """5. Multiple callers invoke a shared helper function."""
    code = """
def shared_helper(arr):
    for x in arr:
        pass

def caller_a(arr):
    shared_helper(arr)

def caller_b(arr):
    for i in range(len(arr)):
        shared_helper(arr)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.analysis_scope == "function_collection"
    # Dominant is caller_b with O(n²)
    assert res.time_complexity == "O(n²)"
    # Both callers analyzed in function_analyses
    analyses = {f["name"]: f for f in res.function_analyses}
    assert analyses["caller_a"]["time_complexity"] == "O(n)"
    assert analyses["caller_b"]["time_complexity"] == "O(n²)"


def test_unreachable_helper_not_executed(analyzer, parser):
    """6. An uncalled helper function does not inflate top-level module execution cost."""
    code = """
def dead_exponential_helper(n):
    if n <= 1:
        return 1
    return dead_exponential_helper(n - 1) + dead_exponential_helper(n - 1)

total = 0
for i in range(n):
    total += i
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.analysis_scope == "module"
    assert res.time_complexity == "O(n)"


def test_nested_helper_invocation(analyzer, parser):
    """7. Caller invokes helper_a, which in turn invokes helper_b."""
    code = """
def helper_b(arr):
    for x in arr:
        pass

def helper_a(arr):
    for y in arr:
        helper_b(arr)

def top_func(arr):
    helper_a(arr)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n²)"
    assert res.analysis_target == "top_func"


def test_shadowed_function_name(analyzer, parser):
    """8. A local variable shadows a function name; caller executes as O(1) without resolving helper."""
    code = """
def helper(x):
    for i in range(x):
        pass

def caller(n):
    helper = 123
    return helper
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    analyses = {f["name"]: f for f in res.function_analyses}
    assert analyses["caller"]["time_complexity"] == "O(1)"


def test_unresolved_external_call(analyzer, parser):
    """9. Unresolved external call lowers confidence and documents limitation."""
    code = """
def process(data):
    result = external_unresolved_service(data)
    return result
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.confidence in ("MEDIUM", "LOW")
    assert len(res.unresolved_calls) > 0
    assert res.analysis_complete is False


def test_multiple_independent_function_targets(analyzer, parser):
    """10. Multiple independent functions without callers are identified as collection."""
    code = """
def func_linear(arr):
    for x in arr:
        pass

def func_quadratic(arr):
    for i in range(len(arr)):
        for j in range(len(arr)):
            pass
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.analysis_scope == "function_collection"
    assert res.time_complexity == "O(n²)"
    assert "func_linear" in res.analysis_target and "func_quadratic" in res.analysis_target


# ==============================================================================
# TEST GROUP B: MIXED RECURSION AND ITERATION
# ==============================================================================

def test_recursion_plus_nested_loop_no_preemption(analyzer, parser):
    """1. Recursive function plus independent nested loop maintains O(n²), fixing preemption defect."""
    code = """
def recursive_step(n):
    if n <= 1:
        return 1
    return recursive_step(n - 1)

def loop_and_recurse(n):
    for i in range(n):
        for j in range(n):
            pass
    return recursive_step(n)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    # Must be O(n²), NOT O(n)!
    assert res.time_complexity == "O(n²)"


def test_recursive_function_called_in_linear_loop(analyzer, parser):
    """2. O(n) recursive function called inside an O(n) loop multiplies to O(n²)."""
    code = """
def recursive_step(n):
    if n <= 1:
        return 1
    return recursive_step(n - 1)

def caller(n):
    total = 0
    for i in range(n):
        total += recursive_step(n)
    return total
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n²)"


def test_recursive_function_called_in_nested_loop(analyzer, parser):
    """3. O(n) recursive function called inside nested loops multiplies to O(n³)."""
    code = """
def rec_linear(n):
    if n <= 1:
        return 1
    return rec_linear(n - 1)

def outer(n):
    for i in range(n):
        for j in range(n):
            rec_linear(n)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n³)"


def test_sequential_recursive_and_iterative(analyzer, parser):
    """4. Sequential O(n) loop and O(n) recursion sum to O(n)."""
    code = """
def rec(n):
    if n <= 1:
        return 1
    return rec(n - 1)

def both(n):
    for i in range(n):
        pass
    rec(n)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n)"


def test_multiple_independent_recursions(analyzer, parser):
    """5. Multiple independent recursive functions are both analyzed; dominant determines headline."""
    code = """
def linear_rec(n):
    if n <= 1:
        return 1
    return linear_rec(n - 1)

def exp_rec(n):
    if n <= 1:
        return 1
    return exp_rec(n - 1) + exp_rec(n - 1)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.analysis_scope == "function_collection"
    assert res.time_complexity == "O(2^n)"
    analyses = {f["name"]: f for f in res.function_analyses}
    assert analyses["linear_rec"]["time_complexity"] == "O(n)"
    assert analyses["exp_rec"]["time_complexity"] == "O(2^n)"


def test_mutual_recursion_cycle_detection(analyzer, parser):
    """8. Detects mutual recursion cycle across functions using Tarjan's SCC."""
    code = """
def is_even(n):
    if n == 0:
        return True
    return is_odd(n - 1)

def is_odd(n):
    if n == 0:
        return False
    return is_even(n - 1)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n)"
    assert len(res.call_graph.get("recursion_components", [])) > 0
    rec_comp = res.call_graph["recursion_components"][0]
    assert rec_comp["is_mutual"] is True


def test_unreachable_recursive_function(analyzer, parser):
    """9. Unreachable recursive function does not affect reachable module execution."""
    code = """
def unused_exp(n):
    if n <= 1:
        return 1
    return unused_exp(n - 1) + unused_exp(n - 1)

def main_loop(n):
    for i in range(n):
        pass

main_loop(100)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.analysis_scope == "module"
    assert res.time_complexity != "O(2^n)"


def test_memoized_fibonacci_linear(analyzer, parser):
    """10. Memoized recursive function achieves linear time."""
    code = """
def fib_memo(n, memo={}):
    if n in memo:
        return memo[n]
    if n <= 1:
        return n
    memo[n] = fib_memo(n - 1, memo) + fib_memo(n - 2, memo)
    return memo[n]
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n)"


# ==============================================================================
# TEST GROUP C: ANALYSIS TARGET SEMANTICS
# ==============================================================================

def test_single_function_no_invocation(analyzer, parser):
    """1. Single function without module calls is inferred as target."""
    code = """
def binary_search(arr, target):
    low = 0
    high = len(arr) - 1
    while low <= high:
        mid = (low + high) // 2
        if arr[mid] == target:
            return mid
        elif arr[mid] < target:
            low = mid + 1
        else:
            high = mid - 1
    return -1
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.analysis_scope == "function"
    assert res.analysis_target == "binary_search"
    assert res.time_complexity == "O(log n)"


def test_top_level_executable_calling_function(analyzer, parser):
    """4. Executable top-level code calling a function has module scope."""
    code = """
def compute(n):
    for i in range(n):
        pass

compute(100)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.analysis_scope == "module"
    assert res.analysis_target == "<module>"


def test_main_guard_entrypoint(analyzer, parser):
    """5. if __name__ == '__main__': entrypoint is evaluated under module scope."""
    code = """
def main_task(n):
    for i in range(n):
        for j in range(n):
            pass

if __name__ == '__main__':
    main_task(10)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.analysis_scope == "module"
    assert res.analysis_target == "<module>"


def test_linear_and_exp_rec_semantic_verification(analyzer, parser):
    """7. Verifies Section 16 Group C exact requirement:
    - Module execution: O(1)
    - linear_rec: O(n)
    - exp_rec: O(2ⁿ)
    - Function collection: correctly labelled, not falsely presented as module execution.
    """
    code = """
def linear_rec(n):
    if n <= 1:
        return 1
    return linear_rec(n - 1)

def exp_rec(n):
    if n <= 1:
        return 1
    return exp_rec(n - 1) + exp_rec(n - 1)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)

    # 1. Function collection correctly labelled
    assert res.analysis_scope == "function_collection"
    assert "linear_rec" in res.analysis_target
    assert "exp_rec" in res.analysis_target

    # 2. Per-function analyses verified
    analyses = {f["name"]: f for f in res.function_analyses}
    assert analyses["linear_rec"]["time_complexity"] == "O(n)"
    assert analyses["exp_rec"]["time_complexity"] == "O(2^n)"

    # 3. Explicit disclosure that module level execution without calls is O(1)
    assert "Module-level execution without invocations is O(1)" in res.complexity_reasoning


# ==============================================================================
# TEST GROUP D: OPERATION DIAGNOSTICS & TYPE AWARENESS
# ==============================================================================

def test_integer_accumulation_no_warning(analyzer, parser):
    """1. Integer addition += in loop must NOT trigger string concatenation warning."""
    code = """
def sum_numbers(n):
    total = 0
    for i in range(n):
        total += i
    return total
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    # Zero string concatenation warnings
    assert not any("string" in hint.lower() and "concat" in hint.lower() for hint in res.optimization_suggestions)


def test_annotated_int_accumulation_no_warning(analyzer, parser):
    """2. Explicitly annotated int accumulation does NOT trigger warning."""
    code = """
def sum_values(values):
    result: int = 0
    for x in values:
        result += x
    return result
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert not any("string" in hint.lower() and "concat" in hint.lower() for hint in res.optimization_suggestions)


def test_float_accumulation_no_warning(analyzer, parser):
    """3. Float accumulation does NOT trigger warning."""
    code = """
def sum_floats(arr):
    val = 0.0
    for x in arr:
        val += x
    return val
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert not any("string" in hint.lower() and "concat" in hint.lower() for hint in res.optimization_suggestions)


def test_string_accumulation_triggers_diagnostic(analyzer, parser):
    """4. String concatenation += in loop DOES trigger optimization diagnostic."""
    code = """
def build_string(parts):
    text = ""
    for part in parts:
        text += part
    return text
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert any("string concatenation" in hint.lower() for hint in res.optimization_suggestions)
    assert any("join" in hint.lower() for hint in res.optimization_suggestions)


def test_annotated_string_accumulation_triggers_diagnostic(analyzer, parser):
    """5. Explicitly annotated str accumulation DOES trigger optimization diagnostic."""
    code = """
def build_annotated(parts):
    text: str = ""
    for part in parts:
        text += part
    return text
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert any("string concatenation" in hint.lower() for hint in res.optimization_suggestions)


def test_unknown_type_accumulation_no_false_claim(analyzer, parser):
    """6. Unknown dynamic value does NOT assert string concatenation."""
    code = """
def process_dynamic(values):
    result = fetch_unknown_data()
    for x in values:
        result += x
    return result
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert not any("string concatenation" in hint.lower() for hint in res.optimization_suggestions)


# ======================================================================
# TEST GROUP: ISSUE #42 - ALL PYTHON PARAMETER KINDS
# ======================================================================
# FunctionIndex._index_scope() used to build function parameters from
# stmt.args.args only, so positional-only (posonlyargs), keyword-only
# (kwonlyargs), *args (vararg) and **kwargs (kwarg) were dropped and then
# misclassified as non-parameter aliases by the call graph, corrupting
# input-size propagation. These tests fail before the fix and pass after.


def _build_index_and_graph(code):
    """Parse code and return the (FunctionIndex, CallGraph) pair for it."""
    index = FunctionIndex.from_ast(ast.parse(code))
    return index, CallGraph(index)


def _function_info(index, name):
    """Return the single FunctionInfo with the given name, or fail."""
    matches = [info for info in index.functions.values() if info.name == name]
    assert len(matches) == 1, f"expected exactly one function named {name!r}"
    return matches[0]


def _call_site_categories(graph, caller_name, callee_name):
    """Map call-site argument detail -> category for one caller/callee pair."""
    caller_id = next(
        fid for fid, info in graph.index.functions.items() if info.name == caller_name
    )
    callee_id = next(
        fid for fid, info in graph.index.functions.items() if info.name == callee_name
    )
    categories = {}
    for site in graph.call_sites:
        if site.caller_id == caller_id and site.callee_id == callee_id:
            for classification in site.arg_classifications:
                categories[classification["detail"]] = classification["category"]
    return categories


def test_issue_42_all_parameter_kinds_are_indexed_with_category():
    """Repro (issue #42): every parameter kind is indexed, with its kind."""
    code = """
def process(x, y, /, z, *args, k, **kwargs):
    return x
"""
    index, _graph = _build_index_and_graph(code)
    info = _function_info(index, "process")
    # Declaration order, with all five categories preserved (not flattened).
    assert info.parameters == ["x", "y", "z", "args", "k", "kwargs"]
    assert info.parameter_kinds == {
        "x": "positional_only",
        "y": "positional_only",
        "z": "positional_or_keyword",
        "args": "var_positional",
        "k": "keyword_only",
        "kwargs": "var_keyword",
    }
    # Positional index mapping: posonlyargs + args, in order.
    assert info.positional_parameters == ["x", "y", "z"]
    assert {"x", "y", "z", "args", "k", "kwargs"} <= info.local_variables
    assert info.param_annotations == {}
    assert info.parameter_defaults == {name: None for name in info.parameters}
    serialized = info.to_dict()
    assert serialized["parameter_kinds"] == info.parameter_kinds
    assert serialized["positional_parameters"] == ["x", "y", "z"]
    assert serialized["parameter_defaults"] == info.parameter_defaults


def test_issue_42_all_parameter_kinds_propagate_input_size():
    """Repro (issue #42): each parameter kind propagates input size to callees."""
    code = """
def helper(v):
    return v

def process(x, y, /, z, *args, k, **kwargs):
    helper(x)
    helper(y)
    helper(z)
    helper(k)
    helper(*args)
    helper(**kwargs)
    helper(1)
"""
    index, graph = _build_index_and_graph(code)
    assert _function_info(index, "process").parameters == [
        "x", "y", "z", "args", "k", "kwargs",
    ]
    # No parameter may be misclassified as a non-parameter alias (or unknown).
    assert _call_site_categories(graph, "process", "helper") == {
        "x": "SAME_INPUT_SIZE",
        "y": "SAME_INPUT_SIZE",
        "z": "SAME_INPUT_SIZE",
        "k": "SAME_INPUT_SIZE",
        "args": "SAME_INPUT_SIZE",
        "kwargs": "SAME_INPUT_SIZE",
        "1": "CONSTANT",
    }


def test_issue_42_parameter_kind_markers_are_cost_neutral(analyzer, parser):
    """Metamorphic: '/' and '*' markers must not change edges or costs."""
    plain = """
def helper(arr):
    total = 0
    for item in arr:
        total += item
    return total

def fn(a, b, c):
    helper(a)
    helper(b)
    helper(c)
"""
    marked = plain.replace("def fn(a, b, c):", "def fn(a, /, b, *, c):")
    plain_index, plain_graph = _build_index_and_graph(plain)
    marked_index, marked_graph = _build_index_and_graph(marked)
    plain_fn = _function_info(plain_index, "fn")
    marked_fn = _function_info(marked_index, "fn")
    assert plain_fn.parameters == marked_fn.parameters == ["a", "b", "c"]
    # 'c' stops being positional once it is keyword-only; that is the point
    # of the marker, so only the edge classifications and costs must match.
    assert plain_fn.positional_parameters == ["a", "b", "c"]
    assert marked_fn.positional_parameters == ["a", "b"]
    # ... while the category of each name still differs, i.e. kinds are kept.
    assert plain_fn.parameter_kinds["a"] != marked_fn.parameter_kinds["a"]
    assert plain_fn.parameter_kinds["c"] != marked_fn.parameter_kinds["c"]

    def _edges(graph):
        return sorted(
            (
                site.caller_id,
                site.callee_id,
                tuple(c["category"] for c in site.arg_classifications),
            )
            for site in graph.call_sites
        )

    assert _edges(plain_graph) == _edges(marked_graph)
    plain_tree, plain_err = parser.parse_code(plain)
    assert plain_err is None
    plain_res = analyzer.analyze(plain_tree)
    marked_tree, marked_err = parser.parse_code(marked)
    assert marked_err is None
    marked_res = analyzer.analyze(marked_tree)
    assert plain_res.time_complexity == marked_res.time_complexity == "O(n)"


def test_issue_42_parameter_kind_edge_cases():
    """Edge cases: bare '*', self/cls as positional-only, async def, defaults."""
    bare_star = """
def fn(a, *, b):
    return a
"""
    index, _graph = _build_index_and_graph(bare_star)
    info = _function_info(index, "fn")
    assert info.parameters == ["a", "b"]
    assert info.parameter_kinds == {
        "a": "positional_or_keyword",
        "b": "keyword_only",
    }
    assert info.positional_parameters == ["a"]

    methods = """
class Worker:
    def method(self, /, x):
        return x

    @classmethod
    def create(cls, /, name):
        return cls(name)
"""
    index, _graph = _build_index_and_graph(methods)
    method = _function_info(index, "method")
    assert method.parameters == ["self", "x"]
    assert method.parameter_kinds == {
        "self": "positional_only",
        "x": "positional_or_keyword",
    }
    assert method.func_type == "method"
    create = _function_info(index, "create")
    assert create.parameters == ["cls", "name"]
    assert create.parameter_kinds["cls"] == "positional_only"

    async_and_defaults = """
async def fetch(url, *args, timeout=5, **kwargs):
    return url

def with_defaults(a, b=1, /, c=2, *args, d=3, e, **kwargs):
    return a
"""
    index, _graph = _build_index_and_graph(async_and_defaults)
    fetch = _function_info(index, "fetch")
    assert fetch.is_async is True
    assert fetch.parameters == ["url", "args", "timeout", "kwargs"]
    assert fetch.parameter_kinds == {
        "url": "positional_or_keyword",
        "args": "var_positional",
        "timeout": "keyword_only",
        "kwargs": "var_keyword",
    }
    assert fetch.parameter_defaults == {
        "url": None,
        "args": None,
        "timeout": "5",
        "kwargs": None,
    }
    # defaults align to the tail of posonlyargs + args; kw_defaults align
    # one-to-one with kwonlyargs, with None where a keyword-only arg has
    # no default (e has none, even though it follows defaulted d).
    with_defaults = _function_info(index, "with_defaults")
    assert with_defaults.parameters == ["a", "b", "c", "args", "d", "e", "kwargs"]
    assert with_defaults.parameter_defaults == {
        "a": None,
        "b": "1",
        "c": "2",
        "args": None,
        "d": "3",
        "e": None,
        "kwargs": None,
    }

    annotated = """
def fn(x: int, /, *args: str, k: float, **kwargs: bool) -> None:
    return None
"""
    index, _graph = _build_index_and_graph(annotated)
    info = _function_info(index, "fn")
    assert info.parameters == ["x", "args", "k", "kwargs"]
    assert info.param_annotations == {
        "x": "int",
        "args": "str",
        "k": "float",
        "kwargs": "bool",
    }


def test_property_getter_uses_receiver_context_and_marks_ambiguous(analyzer, parser):
    """Property getter resolution narrows candidates using receiver type annotations
    and marks untyped multi-class property reads as ambiguous (issue #118).
    """
    code = """
class Expensive:
    @property
    def value(self):
        total = 0
        for item in self.items:
            total += item
        return total

class Cheap:
    @property
    def value(self):
        return 1

def read_cheap(obj: Cheap):
    return obj.value

def read_unknown(obj):
    return obj.value
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    fa = {f["name"]: f for f in res.function_analyses}
    assert fa["read_cheap"]["time_complexity"] == "O(1)"

    index, graph = _build_index_and_graph(code)
    cheap_fn = _function_info(index, "read_cheap")
    assert len(cheap_fn.call_sites) == 1
    assert cheap_fn.call_sites[0].is_resolved is True
    assert "Cheap" in cheap_fn.call_sites[0].callee_id

    unknown_fn = _function_info(index, "read_unknown")
    assert len(unknown_fn.call_sites) == 1
    assert unknown_fn.call_sites[0].is_resolved is False
    assert unknown_fn.call_sites[0].unresolved_reason == "ambiguous_property:value"


def test_property_getter_inheritance_self_assignment_and_unresolved(analyzer, parser):
    """Property getter resolution walks class inheritance, tracks self and local
    receiver assignments, and records unresolved call sites when a known receiver
    has no matching property (issue #118).
    """
    code = """
class Base:
    @property
    def value(self):
        return 100

class Child(Base):
    def get_self_value(self):
        return self.value

class Other:
    pass

def read_inherited(obj: Child):
    return obj.value

def read_assigned():
    local_child = Child()
    return local_child.value

def read_annotated_assign(raw):
    local_child: Child = raw
    return local_child.value

def read_other(obj: Other):
    return obj.value
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    fa = {f["name"]: f for f in res.function_analyses}
    assert fa["read_inherited"]["time_complexity"] == "O(1)"
    assert fa["read_annotated_assign"]["time_complexity"] == "O(1)"

    index, _graph = _build_index_and_graph(code)

    inherited_fn = _function_info(index, "read_inherited")
    assert len(inherited_fn.call_sites) == 1
    assert inherited_fn.call_sites[0].is_resolved is True
    assert "Base.value" in inherited_fn.call_sites[0].callee_id

    self_fn = _function_info(index, "get_self_value")
    assert len(self_fn.call_sites) == 1
    assert self_fn.call_sites[0].is_resolved is True
    assert "Base.value" in self_fn.call_sites[0].callee_id

    assigned_fn = _function_info(index, "read_assigned")
    assert any(
        cs.is_resolved and cs.callee_id and "Base.value" in cs.callee_id
        for cs in assigned_fn.call_sites
    )

    other_fn = _function_info(index, "read_other")
    assert len(other_fn.call_sites) == 1
    assert other_fn.call_sites[0].is_resolved is False
    assert other_fn.call_sites[0].unresolved_reason == "unresolved_property:Other.value"


def test_branched_conflicting_receiver_types_do_not_pick_single_property():
    """Control-flow branch joins with conflicting receiver types must stay ambiguous/unresolved."""
    code = """
class Cheap:
    @property
    def value(self):
        return 1

class Expensive:
    @property
    def value(self):
        return sum(range(100))

def read_value(flag):
    if flag:
        obj = Cheap()
    else:
        obj = Expensive()

    return obj.value
"""
    index, _graph = _build_index_and_graph(code)
    read_fn = _function_info(index, "read_value")

    prop_sites = [cs for cs in read_fn.call_sites if cs.callee_name == "value"]
    assert len(prop_sites) == 1
    assert prop_sites[0].is_resolved is False
    assert prop_sites[0].callee_id is None
    assert prop_sites[0].unresolved_reason == "ambiguous_property:Cheap|Expensive.value"
    assert not any(
        cs.is_resolved and cs.callee_id and ("Cheap.value" in cs.callee_id or "Expensive.value" in cs.callee_id)
        for cs in read_fn.call_sites
    )


def test_branched_compatible_subclass_receivers_resolve_shared_inherited_property():
    """Branch join across subclasses sharing an inherited property resolves safely to Base.value."""
    code = """
class Base:
    @property
    def value(self):
        return 42

class ChildA(Base):
    pass

class ChildB(Base):
    pass

def read_shared(flag):
    if flag:
        obj = ChildA()
    else:
        obj = ChildB()
    return obj.value
"""
    index, _graph = _build_index_and_graph(code)
    read_fn = _function_info(index, "read_shared")
    prop_sites = [cs for cs in read_fn.call_sites if cs.callee_name == "value"]
    assert len(prop_sites) == 1
    assert prop_sites[0].is_resolved is True
    assert prop_sites[0].callee_id is not None
    assert "Base.value" in prop_sites[0].callee_id


def test_loop_with_and_except_target_rebinding_invalidates_stale_receiver_type():
    """Rebinding via for/async for, with, or except targets must invalidate prior receiver types."""
    code = """
class Cheap:
    @property
    def value(self):
        return 1

class Expensive:
    @property
    def value(self):
        return sum(range(100))

def read_after_for(objects):
    obj = Cheap()
    for obj in objects:
        pass
    return obj.value

def read_after_with(ctx):
    obj = Cheap()
    with ctx() as obj:
        return obj.value

def read_in_except():
    obj = Cheap()
    try:
        risky()
    except Exception as obj:
        return obj.value
"""
    index, _graph = _build_index_and_graph(code)
    for fn_name in ("read_after_for", "read_after_with", "read_in_except"):
        fn = _function_info(index, fn_name)
        prop_sites = [cs for cs in fn.call_sites if cs.callee_name == "value"]
        assert len(prop_sites) == 1
        assert prop_sites[0].is_resolved is False
        assert prop_sites[0].callee_id is None
        assert not any(
            cs.is_resolved and cs.callee_id and "Cheap.value" in cs.callee_id
            for cs in fn.call_sites
        )




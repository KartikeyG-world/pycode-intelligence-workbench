import ast
import pytest
from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.recursion_analyzer import RecursionAnalyzer


@pytest.fixture
def analyzer():
    return ComplexityAnalyzer()


@pytest.fixture
def parser():
    return SafeASTParser()


# ========================================================
# KNOWN REGRESSION FAILURE CASES
# ========================================================

def test_power_set_regression(analyzer, parser):
    """Case 1: Power Set must be recognized as exponential, with n*2^n materialization/output."""
    code = """
def generate_power_set(arr, index=0, current=None, result=None):
    if result is None:
        result = []
    if current is None:
        current = []

    if index == len(arr):
        result.append(list(current))
        return result

    current.append(arr[index])
    generate_power_set(arr, index + 1, current, result)

    current.pop()
    generate_power_set(arr, index + 1, current, result)

    return result
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    # Both 2^n and n * 2^n reflect the exponential recurrence
    assert "2^n" in res.time_complexity
    assert res.recurrence.present is True
    assert res.recurrence.branching_factor == 2
    assert res.confidence == "HIGH"
    # Space breakdown separates auxiliary stack from stored output
    assert res.space_breakdown.recursion_stack in ("O(n)", "O(arr)")
    assert "2^n" in res.space_breakdown.output


def test_knapsack_regression(analyzer, parser):
    """Case 2: Naive Knapsack worst-case recursive computation is exponential in item dimension."""
    code = """
def knapsack(capacity, weights, values, n):
    if n == 0 or capacity == 0:
        return 0

    if weights[n - 1] <= capacity:
        include_item = values[n - 1] + knapsack(
            capacity - weights[n - 1],
            weights,
            values,
            n - 1
        )

        exclude_item = knapsack(
            capacity,
            weights,
            values,
            n - 1
        )

        return max(include_item, exclude_item)

    else:
        return knapsack(
            capacity,
            weights,
            values,
            n - 1
        )
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(2^n)"
    assert res.recurrence.present is True
    assert res.recurrence.branching_factor == 2
    assert res.confidence == "HIGH"


def test_3way_combinations_regression(analyzer, parser):
    """Case 3: 3-Way combinations generator branches into 3 subproblems per invocation -> O(3^n)."""
    code = """
def generate_combinations(n, current_string=""):
    if len(current_string) == n:
        print(current_string)
        return

    generate_combinations(n, current_string + "A")
    generate_combinations(n, current_string + "B")
    generate_combinations(n, current_string + "C")
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(3^n)"
    assert res.recurrence.present is True
    assert res.recurrence.branching_factor == 3
    assert res.confidence == "HIGH"


# ========================================================
# RECURSIVE PATTERNS & MASTER THEOREM
# ========================================================

def test_single_recursion_step_3(analyzer, parser):
    """T(n) = T(n-3) + O(1) -> O(n)"""
    code = """
def countdown_by_3(n):
    if n <= 0:
        return 0
    return 1 + countdown_by_3(n - 3)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n)"
    assert res.recurrence.branching_factor == 1


def test_half_size_logarithmic(analyzer, parser):
    """T(n) = T(n/2) + O(1) -> O(log n)"""
    code = """
def recursive_halve(n):
    if n <= 1:
        return 1
    return 1 + recursive_halve(n // 2)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(log n)"
    assert res.space_breakdown.recursion_stack == "O(log n)"


def test_binary_divide_conquer_linear(analyzer, parser):
    """T(n) = 2T(n/2) + O(1) -> O(n)"""
    code = """
def divide_and_conquer_count(arr):
    if len(arr) <= 1:
        return 1
    mid = len(arr) // 2
    return divide_and_conquer_count(arr[:mid]) + divide_and_conquer_count(arr[mid:])
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n)"


def test_merge_sort_recurrence(analyzer, parser):
    """T(n) = 2T(n/2) + O(n) -> O(n log n)"""
    code = """
def merge_sort(arr):
    if len(arr) <= 1:
        return arr
    mid = len(arr) // 2
    left = merge_sort(arr[:mid])
    right = merge_sort(arr[mid:])
    
    # Linear merge work
    merged = []
    i = 0
    while i < len(left):
        merged.append(left[i])
        i += 1
    return merged
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n log n)"


def test_divide_conquer_4_parts_quadratic(analyzer, parser):
    """T(n) = 4T(n/2) + O(1) -> O(n^2)"""
    code = """
def quad_tree(n):
    if n <= 1:
        return 1
    return quad_tree(n // 2) + quad_tree(n // 2) + quad_tree(n // 2) + quad_tree(n // 2)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n²)"


def test_multi_term_fibonacci(analyzer, parser):
    """T(n) = T(n-1) + T(n-2) + O(1) -> O(2^n)"""
    code = """
def fib(n):
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(2^n)"


def test_recursion_inside_loop_factorial(analyzer, parser):
    """for i in range(n): f(n-1) -> O(n!)"""
    code = """
def generate_permutations(n):
    if n <= 1:
        return 1
    total = 0
    for i in range(n):
        total += generate_permutations(n - 1)
    return total
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n!)"
    assert res.recurrence.is_solved
    assert res.recurrence.expression.startswith("T(n) = n * T(n - 1) +")


@pytest.mark.parametrize(
    "loop, multiplier, complexity",
    [
        ("range(1)", 1, "n"),
        ("range(2)", 2, "2^n"),
        ("range(3)", 3, "3^n"),
        ("range(5, 0, -2)", 3, "3^n"),
        ("range(0)", 0, "1"),
    ],
)
def test_recursion_inside_fixed_range(analyzer, parser, loop, multiplier, complexity):
    tree, err = parser.parse_code(f"""
def repeat(n):
    if n <= 0:
        return 0
    for _ in {loop}:
        repeat(n - 1)
    return 0
""")
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == f"O({complexity})"
    assert res.tight_bound == f"Θ({complexity})"
    assert res.recurrence.is_solved
    assert res.recurrence.branching_factor == multiplier
    if multiplier:
        term = "T(n - 1)" if multiplier == 1 else f"{multiplier}T(n - 1)"
        assert res.recurrence.expression == f"T(n) = {term} + Θ(1)"
    else:
        assert res.recurrence.expression == "T(n) = Θ(1)"
        assert res.space_breakdown.recursion_stack == "O(1)"


@pytest.mark.parametrize("loop", ["range(m)", "range(n - m)", "range(0, n, 2)", "items"])
def test_recursion_inside_unresolved_loop_is_partial(analyzer, parser, loop):
    tree, err = parser.parse_code(f"""
def repeat(n, m, items):
    if n <= 0:
        return 0
    for _ in {loop}:
        repeat(n - 1, m, items)
    return 0
""")
    assert err is None
    res = analyzer.analyze(tree)
    assert res.analysis_status == "PARTIAL"
    assert res.time_complexity.startswith("Unknown")
    assert res.tight_bound == "Unknown"
    assert not res.recurrence.is_solved
    assert "n!" not in res.recurrence.expression


def test_recursive_range_counts_multiple_calls_per_iteration(analyzer, parser):
    tree, err = parser.parse_code("""
def repeat(k):
    if k <= 0:
        return 0
    for _ in range(2):
        repeat(k - 1)
        repeat(k - 1)
""")
    assert err is None
    res = analyzer.analyze(tree)
    assert res.recurrence.branching_factor == 4
    assert res.recurrence.expression == "T(k) = 4T(k - 1) + Θ(1)"
    assert res.time_complexity == "O(4^k)"


@pytest.mark.parametrize("body", ["return repeat(n - 1)", "repeat(n // 2)"])
def test_recursive_range_with_unproven_call_paths_is_partial(analyzer, parser, body):
    tree, err = parser.parse_code(f"""
def repeat(n):
    if n <= 0:
        return 0
    for _ in range(3):
        {body}
""")
    assert err is None
    res = analyzer.analyze(tree)
    assert res.analysis_status == "PARTIAL"
    assert not res.recurrence.is_solved


# ========================================================
# LOOP & DEPENDENT BOUND PATTERNS
# ========================================================

def test_dependent_triangular_loop(analyzer, parser):
    """for i in range(n): for j in range(i): -> O(n^2)"""
    code = """
def triangular(n):
    count = 0
    for i in range(n):
        for j in range(i):
            count += 1
    return count
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n²)"


def test_dependent_quadratic_loop(analyzer, parser):
    """for i in range(n): for j in range(i * i): -> O(n^3)"""
    code = """
def quadratic_inner(n):
    count = 0
    for i in range(n):
        for j in range(i * i):
            count += 1
    return count
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n³)"


def test_quartic_loop_nesting(analyzer, parser):
    """4 nested loops -> O(n^4)"""
    code = """
def four_loops(n):
    count = 0
    for a in range(n):
        for b in range(n):
            for c in range(n):
                for d in range(n):
                    count += 1
    return count
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n^4)"


def test_multi_variable_sum_range(analyzer, parser):
    """range(n + m) -> O(n+m)"""
    code = """
def sum_bounds(n, m):
    count = 0
    for i in range(n + m):
        count += 1
    return count
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert "n+m" in res.time_complexity


# ========================================================
# MEMOIZATION & DYNAMIC PROGRAMMING
# ========================================================

def test_memoized_fibonacci(analyzer, parser):
    """Fibonacci with explicit memo dictionary -> O(n)"""
    code = """
memo = {}
def fib_memo(n):
    if n in memo:
        return memo[n]
    if n <= 1:
        return n
    memo[n] = fib_memo(n - 1) + fib_memo(n - 2)
    return memo[n]
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n)"
    assert res.recurrence.is_solved is True


# ========================================================
# PROPERTY & METAMORPHIC TESTS
# ========================================================

def test_metamorphic_variable_renaming(analyzer, parser):
    """Renaming variables must not change derived complexity."""
    code1 = """
def f(n):
    for i in range(n):
        for j in range(n):
            x = i + j
"""
    code2 = """
def f(total_size):
    for outer_idx in range(total_size):
        for inner_idx in range(total_size):
            accumulator = outer_idx + inner_idx
"""
    res1 = analyzer.analyze(parser.parse_code(code1)[0])
    res2 = analyzer.analyze(parser.parse_code(code2)[0])
    assert res1.time_complexity == res2.time_complexity == "O(n²)"


def test_metamorphic_whitespace_and_comments(analyzer, parser):
    """Adding comments and whitespace must not change derived complexity."""
    code1 = """def f(n):\n    return n * 2"""
    code2 = """
# This is a comment
def f(n):

    # Another comment inside
    return n * 2

"""
    res1 = analyzer.analyze(parser.parse_code(code1)[0])
    res2 = analyzer.analyze(parser.parse_code(code2)[0])
    assert res1.time_complexity == res2.time_complexity == "O(1)"


def test_metamorphic_second_recursive_call_exponential(analyzer, parser):
    """Adding a second recursive call must transform O(n) linear recursion into O(2^n)."""
    single_call = """
def f(n):
    if n <= 1:
        return 1
    return f(n - 1)
"""
    two_calls = """
def f(n):
    if n <= 1:
        return 1
    return f(n - 1) + f(n - 1)
"""
    res1 = analyzer.analyze(parser.parse_code(single_call)[0])
    res2 = analyzer.analyze(parser.parse_code(two_calls)[0])
    assert res1.time_complexity == "O(n)"
    assert res2.time_complexity == "O(2^n)"


def test_metamorphic_n_minus_1_to_n_div_2(analyzer, parser):
    """Changing parameter transformation from n-1 to n//2 transforms O(n) into O(log n)."""
    linear_call = """
def f(n):
    if n <= 1:
        return 1
    return 1 + f(n - 1)
"""
    halving_call = """
def f(n):
    if n <= 1:
        return 1
    return 1 + f(n // 2)
"""
    res1 = analyzer.analyze(parser.parse_code(linear_call)[0])
    res2 = analyzer.analyze(parser.parse_code(halving_call)[0])
    assert res1.time_complexity == "O(n)"
    assert res2.time_complexity == "O(log n)"


# ========================================================
# LOOP-BODY VS ITER / TEST / ELSE / NESTED SCOPE (ISSUE #113)
# ========================================================

ISSUE_113_REPRO_SOURCE = """
def descend(n):
    if n <= 0:
        return []
    for _ in descend(n - 1):
        pass
    return []

def descend_else(n):
    if n <= 0:
        return 0
    for _ in range(0):
        pass
    else:
        descend_else(n - 1)
    return 0
"""


def test_for_iter_recursive_call_is_not_in_loop(analyzer, parser):
    """Call in For.iter runs once before looping, not once per iteration."""
    code = """
def descend(n):
    if n <= 0:
        return []
    for _ in descend(n - 1):
        pass
    return []
"""
    tree, err = parser.parse_code(code)
    assert err is None

    rels = RecursionAnalyzer().analyze(tree)
    assert len(rels) == 1
    assert rels[0].reduction_type == "linear_decrement"
    assert rels[0].branching_factor == 1
    assert rels[0].solved_complexity.big_o == "O(n²)"
    assert rels[0].recurrence_str == "T(n) = T(n - 1) + O(n)"

    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n²)"
    assert res.recurrence.expression == "T(n) = T(n - 1) + O(n)"


def test_for_else_recursive_call_is_not_in_loop(analyzer, parser):
    """Call in For.orelse runs at most once after loop completion, not per iteration."""
    code = """
def descend_else(n):
    if n <= 0:
        return 0
    for _ in range(0):
        pass
    else:
        descend_else(n - 1)
    return 0
"""
    tree, err = parser.parse_code(code)
    assert err is None

    rels = RecursionAnalyzer().analyze(tree)
    assert len(rels) == 1
    assert rels[0].reduction_type == "linear_decrement"
    assert rels[0].branching_factor == 1
    assert rels[0].solved_complexity.big_o == "O(n)"
    assert rels[0].recurrence_str == "T(n) = T(n - 1) + Θ(1)"

    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n)"
    assert res.recurrence.expression == "T(n) = T(n - 1) + Θ(1)"


def test_for_body_recursive_call_remains_in_loop(analyzer, parser):
    """Only calls inside the repeated loop body multiply by the loop bound."""
    code = """
def descend_body(n):
    if n <= 0:
        return 0
    for _ in range(n):
        descend_body(n - 1)
    return 0
"""
    tree, err = parser.parse_code(code)
    assert err is None

    rels = RecursionAnalyzer().analyze(tree)
    assert len(rels) == 1
    assert rels[0].reduction_type == "in_loop"
    assert rels[0].solved_complexity.big_o == "O(n!)"

    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n!)"


def test_nested_function_inside_loop_body_is_not_repeated_recursion(analyzer, parser):
    """An uncalled nested function inside a loop body does not make the outer loop recursive."""
    deferred_only = """
def outer(n):
    if n <= 0:
        return 0
    for _ in range(n):
        def helper():
            return outer(n - 1)
    return 0
"""
    tree1, err1 = parser.parse_code(deferred_only)
    assert err1 is None
    assert RecursionAnalyzer().analyze(tree1) == []
    res1 = analyzer.analyze(tree1)
    assert res1.time_complexity == "O(n)"
    assert res1.recurrence.present is False

    # Even when the outer function also recurses sequentially after the loop,
    # the uncalled nested helper inside the loop body does not trigger O(n!).
    with_outer_tail_call = """
def outer(n):
    if n <= 0:
        return 0
    for _ in range(n):
        def helper():
            return outer(n - 1)
    return outer(n - 1)
"""
    tree2, err2 = parser.parse_code(with_outer_tail_call)
    assert err2 is None
    rels2 = RecursionAnalyzer().analyze(tree2)
    assert len(rels2) == 1
    assert rels2[0].reduction_type == "linear_decrement"
    assert rels2[0].branching_factor == 1
    assert rels2[0].solved_complexity.big_o == "O(n²)"

    res2 = analyzer.analyze(tree2)
    assert res2.time_complexity == "O(n²)"


def test_while_condition_else_body_and_nested_function(analyzer, parser):
    """While.test and While.body execute repeatedly; While.orelse and nested defs do not."""
    while_cond = """
def while_cond(n):
    if n <= 0:
        return False
    while while_cond(n - 1):
        pass
    return False
"""
    cond_rels = RecursionAnalyzer().analyze(ast.parse(while_cond))
    assert len(cond_rels) == 1
    assert cond_rels[0].reduction_type == "in_loop"
    assert cond_rels[0].solved_complexity.big_o == "O(n!)"
    assert analyzer.analyze(ast.parse(while_cond)).time_complexity == "O(n!)"

    while_body = """
def while_body(n):
    if n <= 0:
        return 0
    while n > 0:
        while_body(n - 1)
        n -= 1
    return 0
"""
    body_rels = RecursionAnalyzer().analyze(ast.parse(while_body))
    assert len(body_rels) == 1
    assert body_rels[0].reduction_type == "in_loop"
    assert body_rels[0].solved_complexity.big_o == "O(n!)"

    while_else = """
def while_else(n):
    if n <= 0:
        return 0
    while False:
        pass
    else:
        while_else(n - 1)
    return 0
"""
    else_rels = RecursionAnalyzer().analyze(ast.parse(while_else))
    assert len(else_rels) == 1
    assert else_rels[0].reduction_type == "linear_decrement"
    assert else_rels[0].branching_factor == 1
    assert else_rels[0].solved_complexity.big_o == "O(n²)"
    assert analyzer.analyze(ast.parse(while_else)).time_complexity == "O(n²)"

    while_nested = """
def while_nested(n):
    if n <= 0:
        return 0
    while n > 0:
        def helper():
            return while_nested(n - 1)
        n -= 1
    return 0
"""
    assert RecursionAnalyzer().analyze(ast.parse(while_nested)) == []
    assert analyzer.analyze(ast.parse(while_nested)).time_complexity == "O(n)"


def test_async_for_iter_else_body_and_nested_function(analyzer, parser):
    """AsyncFor.iter and AsyncFor.orelse are non-repeated; only AsyncFor.body is repeated."""
    async_iter = """
async def async_iter(n):
    if n <= 0:
        return []
    async for _ in await async_iter(n - 1):
        pass
    return []
"""
    iter_rels = RecursionAnalyzer().analyze(ast.parse(async_iter))
    assert len(iter_rels) == 1
    assert iter_rels[0].reduction_type == "linear_decrement"
    assert iter_rels[0].branching_factor == 1
    iter_res = analyzer.analyze(ast.parse(async_iter))
    assert "Unknown" in iter_res.time_complexity
    assert iter_res.known_time_complexity == "O(1)"

    async_else = """
async def async_else(n, stream):
    if n <= 0:
        return 0
    async for _ in stream:
        pass
    else:
        await async_else(n - 1, stream)
    return 0
"""
    else_rels = RecursionAnalyzer().analyze(ast.parse(async_else))
    assert len(else_rels) == 1
    assert else_rels[0].reduction_type == "linear_decrement"
    assert else_rels[0].branching_factor == 1
    else_res = analyzer.analyze(ast.parse(async_else))
    assert "Unknown" in else_res.time_complexity
    assert else_res.known_time_complexity == "O(1)"

    async_body = """
async def async_body(n, stream):
    if n <= 0:
        return 0
    async for _ in stream:
        await async_body(n - 1, stream)
    return 0
"""
    body_rels = RecursionAnalyzer().analyze(ast.parse(async_body))
    assert len(body_rels) == 1
    assert body_rels[0].reduction_type == "in_loop"
    assert body_rels[0].solved_complexity.big_o == "O(n!)"
    body_res = analyzer.analyze(ast.parse(async_body))
    assert "Unknown" in body_res.time_complexity
    assert body_res.known_time_complexity == "O(n!)"

    async_nested = """
async def async_nested(n, stream):
    if n <= 0:
        return 0
    async for _ in stream:
        def helper():
            return async_nested(n - 1, stream)
    return 0
"""
    assert RecursionAnalyzer().analyze(ast.parse(async_nested)) == []
    nested_res = analyzer.analyze(ast.parse(async_nested))
    nested_fa = {fa["name"]: fa for fa in nested_res.function_analyses}
    assert "Unknown" in nested_fa["async_nested"]["time_complexity"]
    assert nested_fa["async_nested"]["is_recursive"] is False
    assert nested_fa["helper"]["is_recursive"] is False

    async_nested_with_outer = """
async def async_nested_outer(n, stream):
    if n <= 0:
        return 0
    async for _ in stream:
        def helper():
            return async_nested_outer(n - 1, stream)
    return await async_nested_outer(n - 1, stream)
"""
    nested_outer_rels = RecursionAnalyzer().analyze(ast.parse(async_nested_with_outer))
    assert len(nested_outer_rels) == 1
    assert nested_outer_rels[0].reduction_type == "linear_decrement"
    assert nested_outer_rels[0].branching_factor == 1
    nested_outer_res = analyzer.analyze(ast.parse(async_nested_with_outer))
    nested_outer_fa = {fa["name"]: fa for fa in nested_outer_res.function_analyses}
    assert "Unknown" in nested_outer_fa["async_nested_outer"]["time_complexity"]
    assert nested_outer_fa["async_nested_outer"]["known_time_complexity"] == "O(1)"


def test_loop_branching_factor_counts_iter_and_orelse_paths(parser):
    """Worst-case branching counts calls in iter and mutually exclusive branches in orelse."""
    both_iter_and_else = """
def both(n):
    if n <= 0:
        return []
    for _ in both(n - 1):
        pass
    else:
        both(n - 1)
    return []
"""
    rels1 = RecursionAnalyzer().analyze(ast.parse(both_iter_and_else))
    assert len(rels1) == 1
    assert rels1[0].reduction_type == "linear_decrement"
    assert rels1[0].branching_factor == 2
    assert rels1[0].solved_complexity.big_o == "O(2^n)"

    exclusive_in_else = """
def branched_else(n, flag):
    if n <= 0:
        return 0
    for _ in range(0):
        pass
    else:
        if flag:
            return branched_else(n - 1, flag)
        else:
            return branched_else(n - 1, flag)
"""
    rels2 = RecursionAnalyzer().analyze(ast.parse(exclusive_in_else))
    assert len(rels2) == 1
    assert rels2[0].reduction_type == "linear_decrement"
    assert rels2[0].total_call_sites == 2
    assert rels2[0].branching_factor == 1
    assert rels2[0].solved_complexity.big_o == "O(n)"


def test_issue_113_reproduction_via_analyze_endpoint():
    """Confirm POST /api/analyze classifies descend and descend_else without factorial blowup."""
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        response = client.post("/api/analyze", json={"title": "Issue 113", "code": ISSUE_113_REPRO_SOURCE})
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is True

    by_func = {f["func_name"]: f for f in data["functions"]}
    assert set(by_func) == {"descend", "descend_else"}
    assert by_func["descend"]["reduction_type"] == "linear_decrement"
    assert by_func["descend"]["solved_time"] == "O(n²)"
    assert by_func["descend_else"]["reduction_type"] == "linear_decrement"
    assert by_func["descend_else"]["solved_time"] == "O(n)"

    fa_by_name = {fa["name"]: fa for fa in data["function_analyses"]}
    assert fa_by_name["descend"]["time_complexity"] == "O(n²)"
    assert fa_by_name["descend_else"]["time_complexity"] == "O(n)"
    assert data["time_complexity"] == "O(n²)"
def test_memoization_decorator_provenance_verified(analyzer, parser):
    """Only functools.cache / functools.lru_cache with proven origin enable memoized
    recurrence solving; local or unimported cache-named decorators must not (issue #117).
    """
    local_cache_code = """
def cache(function):
    return function

@cache
def fib(n):
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
"""
    custom_cache_code = """
def cache_control(ttl=60):
    return lambda fn: fn

@cache_control(ttl=60)
def fib(n):
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
"""
    stdlib_cache_code = """
from functools import cache

@cache
def fib(n):
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
"""
    stdlib_lru_code = """
import functools

@functools.lru_cache(maxsize=None)
def fib(n):
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
"""
    from app.analyzers.recursion_analyzer import RecursionAnalyzer

    rec = RecursionAnalyzer()
    assert analyzer.analyze(parser.parse_code(local_cache_code)[0]).time_complexity == "O(2^n)"
    local_rel = rec.analyze(parser.parse_code(local_cache_code)[0])[0]
    custom_rel = rec.analyze(parser.parse_code(custom_cache_code)[0])[0]
    stdlib_rel = rec.analyze(parser.parse_code(stdlib_cache_code)[0])[0]
    lru_rel = rec.analyze(parser.parse_code(stdlib_lru_code)[0])[0]

    assert local_rel.has_memoization is False
    assert custom_rel.has_memoization is False
    assert stdlib_rel.has_memoization is True
    assert lru_rel.has_memoization is True
    assert analyzer.analyze(parser.parse_code(stdlib_cache_code)[0]).time_complexity == "O(n)"
    assert analyzer.analyze(parser.parse_code(stdlib_lru_code)[0]).time_complexity == "O(n)"

    # Aliased imports of functools.cache and functools.lru_cache
    aliased_cache_code = """
from functools import cache as memo

@memo
def fib(n):
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
"""
    aliased_lru_code = """
from functools import lru_cache as lru_memo

@lru_memo(maxsize=None)
def fib(n):
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
"""
    assert rec.analyze(parser.parse_code(aliased_cache_code)[0])[0].has_memoization is True
    assert rec.analyze(parser.parse_code(aliased_lru_code)[0])[0].has_memoization is True
    assert analyzer.analyze(parser.parse_code(aliased_cache_code)[0]).time_complexity == "O(n)"
    assert analyzer.analyze(parser.parse_code(aliased_lru_code)[0]).time_complexity == "O(n)"

    # Rebound imported decorator name must not activate memoization
    rebound_cache_code = """
from functools import cache
cache = lambda fn: fn

@cache
def fib(n):
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
"""
    assert rec.analyze(parser.parse_code(rebound_cache_code)[0])[0].has_memoization is False

    # Unresolved external cache-like decorator must mark analysis PARTIAL
    external_cache_code = """
from custom_cache import cache_control

@cache_control
def fib(n):
    if n <= 1:
        return n
    return fib(n - 1) + fib(n - 2)
"""
    assert rec.analyze(parser.parse_code(external_cache_code)[0])[0].has_memoization is False
    ext_res = analyzer.analyze(parser.parse_code(external_cache_code)[0])
    fib_analysis = next(f for f in ext_res.function_analyses if f["name"] == "fib")
    assert fib_analysis["analysis_status"] == "PARTIAL"
    assert fib_analysis["analysis_complete"] is False



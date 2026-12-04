import pytest
from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.complexity_analyzer import ComplexityAnalyzer


@pytest.fixture
def analyzer():
    return ComplexityAnalyzer()


@pytest.fixture
def parser():
    return SafeASTParser()


def test_constant_time(analyzer, parser):
    code = """
def add(a, b):
    result = a + b
    return result
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(1)"
    assert res.space_complexity == "O(1)"
    assert res.confidence == "HIGH"


def test_single_loop_linear(analyzer, parser):
    code = """
def sum_array(arr):
    total = 0
    for x in arr:
        total += x
    return total
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n)"
    assert res.space_complexity == "O(1)"
    assert res.confidence == "HIGH"


def test_nested_loops_quadratic(analyzer, parser):
    code = """
def find_pairs(arr):
    n = len(arr)
    for i in range(n):
        for j in range(i + 1, n):
            print(arr[i], arr[j])
    return True
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n²)"
    assert res.confidence == "HIGH"

def test_preparse_bracket_nesting_guard():
    from app.analyzers.ast_parser import SafeASTParser

    limit = SafeASTParser.MAX_BRACKET_NESTING_DEPTH
    below_expr = "(" * (limit - 1) + "1" + ")" * (limit - 1)
    at_expr = "(" * limit + "1" + ")" * limit
    above_expr = "(" * (limit + 1) + "1" + ")" * (limit + 1)

    tree_below, err_below = SafeASTParser.parse_code(f"x = {below_expr}\n")
    assert err_below is None and tree_below is not None

    tree_at, err_at = SafeASTParser.parse_code(f"x = {at_expr}\n")
    assert err_at is None and tree_at is not None

    tree_above, err_above = SafeASTParser.parse_code(f"x = {above_expr}\n")
    assert tree_above is None and err_above is not None

    literals_ok = (
        "s1 = '(((((((((('\n"
        's2 = "[[[[[[[[[["\n'
        's3 = """{{{{{{{{{{\n'
        "nested inside string\n"
        '((((((((((("""\n'
        "# ((((((((((((((\n"
        "x = 1 + 2\n"
    )
    tree_lit, err_lit = SafeASTParser.parse_code(literals_ok)
    assert err_lit is None and tree_lit is not None

    _, err_unmatched = SafeASTParser.parse_code("x = (1 + 2\n")
    assert err_unmatched is not None      


def test_triple_nested_loops_cubic(analyzer, parser):
    code = """
def matrix_mult(n):
    for i in range(n):
        for j in range(n):
            for k in range(n):
                c = i + j + k
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n³)"


def test_sequential_independent_loops(analyzer, parser):
    code = """
def process_data(n):
    for i in range(n):
        print(i)
    for j in range(n):
        print(j)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    # Sequential loops sum to max: O(n) + O(n) = O(n), NOT O(n²)
    assert res.time_complexity == "O(n)"


def test_halving_while_loop_logarithmic(analyzer, parser):
    code = """
def halve(n):
    count = 0
    while n > 1:
        n = n // 2
        count += 1
    return count
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(log n)"


def test_binary_search(analyzer, parser):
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
    assert res.time_complexity == "O(log n)"
    assert res.space_complexity == "O(1)"


def test_linear_recursion(analyzer, parser):
    code = """
def factorial(n):
    if n <= 1:
        return 1
    return n * factorial(n - 1)
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.time_complexity == "O(n)"
    assert res.space_complexity == "O(n)"
    assert res.statistics.recursion_detected is True


def test_exponential_recursion(analyzer, parser):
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
    assert res.space_complexity == "O(n)"


def test_linear_space_allocation(analyzer, parser):
    code = """
def create_buffer(n):
    arr = [0] * n
    return arr
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.space_complexity == "O(n)"


def test_matrix_space_allocation(analyzer, parser):
    code = """
def create_grid(n):
    matrix = [[0] * n for _ in range(n)]
    return matrix
"""
    tree, err = parser.parse_code(code)
    assert err is None
    res = analyzer.analyze(tree)
    assert res.space_complexity == "O(n²)"


def test_syntax_error_handling(parser):
    invalid_code = "def broken_func(:\n    return 42"
    tree, err = parser.parse_code(invalid_code)
    assert tree is None
    assert err is not None
    assert err.line == 1
    assert "syntax" in err.message.lower() or "expected" in err.message.lower()


def test_preparse_bracket_nesting_guard():
    from app.analyzers.ast_parser import SafeASTParser

    limit = SafeASTParser.MAX_BRACKET_NESTING_DEPTH
    below_expr = "(" * (limit - 1) + "1" + ")" * (limit - 1)
    at_expr = "(" * limit + "1" + ")" * limit
    above_expr = "(" * (limit + 1) + "1" + ")" * (limit + 1)

    tree_below, err_below = SafeASTParser.parse_code(f"x = {below_expr}\n")
    assert err_below is None and tree_below is not None

    tree_at, err_at = SafeASTParser.parse_code(f"x = {at_expr}\n")
    assert err_at is None and tree_at is not None

    tree_above, err_above = SafeASTParser.parse_code(f"x = {above_expr}\n")
    assert tree_above is None and err_above is not None

    literals_ok = (
        "s1 = '(((((((((('\n"
        "s2 = \"[[[[[[[[[[\"\n"
        "s3 = \"\"\"{{{{{{{{{{\n"
        "nested inside string\n"
        "(((((((((((\"\"\"\n"
        "# ((((((((((((((\n"
        "x = 1 + 2\n"
    )
    tree_lit, err_lit = SafeASTParser.parse_code(literals_ok)
    assert err_lit is None and tree_lit is not None

    _, err_unmatched = SafeASTParser.parse_code("x = (1 + 2\n")
    assert err_unmatched is not None

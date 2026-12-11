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


def test_preparse_bracket_nesting_threshold_boundaries(parser, monkeypatch):
    from app.core.config import settings

    limit = settings.MAX_BRACKET_NESTING

    # limit - 1 and exactly limit should parse successfully
    for depth in (limit - 1, limit):
        # Keep AST depth within MAX_AST_DEPTH using shallow tuple/call mix? Note: 128 nested
        # parens around a literal is only AST depth ~130 (< 200 MAX_AST_DEPTH).
        code = "x = " + ("(" * depth) + "1" + (")" * depth)
        tree, err = parser.parse_code(code)
        assert err is None, f"Expected depth {depth} to succeed, got {err}"
        assert tree is not None

    # limit + 1 must be rejected BEFORE ast.parse() is ever called
    called = False

    def fail_if_called(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("ast.parse should not be called when pre-parse nesting fails")

    import ast as _ast
    monkeypatch.setattr(_ast, "parse", fail_if_called)

    over_code = "x = " + ("(" * (limit + 1)) + "1" + (")" * (limit + 1))
    tree, err = parser.parse_code(over_code)
    assert tree is None
    assert err is not None
    assert called is False
    assert "bracket nesting depth" in err.message.lower()


def test_preparse_nesting_ignores_strings_and_comments(parser):
    from app.core.config import settings

    excess = settings.MAX_BRACKET_NESTING + 40
    brackets = "(" * excess + ")" * excess
    code = (
        f"s1 = '{brackets}'\n"
        f's2 = "{brackets}"\n'
        f's3 = """\n{brackets}\n"""\n'
        f"# comment with many brackets: {brackets}\n"
        "def ok(x):\n"
        "    return [\n"
        "        x + 1,\n"
        "        (x * 2),\n"
        "    ]\n"
    )
    tree, err = parser.parse_code(code)
    assert err is None
    assert tree is not None


def test_preparse_nesting_unmatched_and_malformed_inputs(parser):
    from app.core.config import settings

    for bad_code in [
        "x = (\n    1 + 2\n",
        's = """unclosed string\n' + "(" * (settings.MAX_BRACKET_NESTING + 5),
        "x = ([)]\n",
    ]:
        tree, err = parser.parse_code(bad_code)
        assert tree is None
        assert err is not None


def test_preparse_nesting_detects_excessive_fstring_expression_nesting(parser, monkeypatch):
    from app.core.config import settings
    import ast as _ast

    limit = settings.MAX_BRACKET_NESTING

    # Literal braces inside an f-string ({{...}}) and plain strings must remain allowed
    safe_fstring = 'msg = f"{{' + ("(" * (limit + 20)) + (")" * (limit + 20)) + '}}"'
    tree, err = parser.parse_code(safe_fstring)
    assert err is None
    assert tree is not None

    # Excessive nesting inside an f-string replacement expression must be rejected before ast.parse()
    called = False

    def fail_if_called(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("ast.parse should not be called for over-nested f-string expression")

    monkeypatch.setattr(_ast, "parse", fail_if_called)

    over_fstring = 'msg = f"{' + ("(" * limit) + "1" + (")" * limit) + '}"'
    tree, err = parser.parse_code(over_fstring)
    assert tree is None
    assert err is not None
    assert called is False
    assert "bracket nesting depth" in err.message.lower()

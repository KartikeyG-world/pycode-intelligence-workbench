import ast
import textwrap

import pytest

from app.analyzers.recursion_analyzer import RecursionAnalyzer


@pytest.mark.parametrize(("suite", "expected"), [
    ("match mode:\n    case 0: return walk(n-1, mode)\n    case _: return walk(n-1, mode)", 1),
    ("match mode:\n    case 0: return walk(n-1, mode) + walk(n-1, mode)\n    case _: return walk(n-1, mode)", 2),
    ("match mode:\n    case _ if walk(n-1, mode): return 0\n    case _: return walk(n-1, mode)", 2),
    ("match mode:\n    case _ if walk(n-1, mode): return 0\n    case _ if walk(n-1, mode): return 0\n    case _: return walk(n-1, mode)", 3),
    ("try:\n    walk(n-1, mode)\n    raise ValueError()\nexcept ValueError:\n    walk(n-1, mode)\nexcept TypeError:\n    walk(n-1, mode)", 2),
    ("try:\n    raise ValueError()\nexcept ValueError:\n    walk(n-1, mode)\nexcept TypeError:\n    walk(n-1, mode)\nfinally:\n    walk(n-1, mode)", 2),
    ("try:\n    raise ExceptionGroup('errors', [ValueError(), TypeError()])\nexcept* ValueError:\n    walk(n-1, mode)\nexcept* TypeError:\n    walk(n-1, mode)", 2),
])
def test_alternative_path_counts(suite, expected):
    source = "def walk(n, mode):\n    if n <= 0: return 0\n" + textwrap.indent(suite, "    ")
    tree = ast.parse(source)
    analyzer = RecursionAnalyzer()
    assert analyzer._calculate_worst_case_branches(tree.body[0].body, "walk") == expected


def test_match_linear_recurrence():
    tree = ast.parse("""
def walk(n, mode):
    if n <= 0:
        return 0
    match mode:
        case 0:
            return walk(n - 1, mode)
        case _:
            return walk(n - 1, mode)
""")
    relation = RecursionAnalyzer().analyze(tree)[0]
    assert relation.branching_factor == 1


@pytest.mark.parametrize(("suite", "expected"), [
    ("try:\n    raise ValueError()\n    walk(n-1, mode)\nexcept ValueError:\n    walk(n-1, mode)", 1),
    ("try:\n    return 0\n    walk(n-1, mode)\nfinally:\n    walk(n-1, mode)", 1),
    ("match mode:\n    case 0 if walk(n-1, mode): return 0\n    case 1 if walk(n-1, mode): return 0\n    case _: return walk(n-1, mode)", 2),
    ("match walk(n-1, mode):\n    case _: return walk(n-1, mode)", 2),
    ("try:\n    raise ValueError()\nexcept walk(n-1, mode):\n    return walk(n-1, mode)", 2),
])
def test_review_path_regressions(suite, expected):
    tree = ast.parse("def walk(n, mode):\n    if n <= 0: return 0\n" + textwrap.indent(suite, "    "))
    analyzer = RecursionAnalyzer()
    assert analyzer._calculate_worst_case_branches(tree.body[0].body, "walk") == expected
    assert analyzer.analyze(tree)[0].branching_factor == expected



def test_try_else_excludes_recursive_calls_after_early_return():
    source = """
def walk(n, flag):
    if n <= 0:
        return 0
    try:
        if flag:
            return walk(n - 1, flag)
    except ValueError:
        pass
    else:
        walk(n - 1, flag)
"""
    tree = ast.parse(source)
    analyzer = RecursionAnalyzer()

    assert analyzer._calculate_worst_case_branches(tree.body[0].body, "walk") == 1
    relation = analyzer.analyze(tree)[0]
    assert relation.branching_factor == 1
    assert relation.is_solved is True
    assert relation.solved_complexity.big_o == "O(n)"


@pytest.mark.parametrize(
    ("source", "expected_branches", "expected_complexity"),
    [
        (
            """
def walk(n):
    if n <= 0:
        return 0
    try:
        raise ValueError()
    except ValueError:
        return walk(n - 1)
""",
            1,
            "O(n)",
        ),
        (
            """
def walk(n):
    if n <= 0:
        return 0
    try:
        raise ValueError()
    except walk(n - 1):
        return walk(n - 1)
""",
            2,
            "O(2^n)",
        ),
        (
            """
def walk(n):
    if n <= 0:
        return 0
    try:
        raise ExceptionGroup("errors", [ValueError(), TypeError()])
    except* ValueError:
        walk(n - 1)
    except* TypeError:
        walk(n - 1)
""",
            2,
            "O(2^n)",
        ),
        (
            """
def walk(n):
    if n <= 0:
        return 0
    match walk(n - 1):
        case _:
            return walk(n - 1)
""",
            2,
            "O(2^n)",
        ),
    ],
)
def test_analyzer_reports_recurrence_for_match_and_exception_paths(
    source, expected_branches, expected_complexity
):
    relation = RecursionAnalyzer().analyze(ast.parse(source))[0]

    assert relation.branching_factor == expected_branches
    assert relation.is_solved is True
    assert "T(n)" in relation.recurrence_str
    assert relation.solved_complexity.big_o == expected_complexity

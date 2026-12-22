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

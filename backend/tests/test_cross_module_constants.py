"""Tests for conservative cross-module constant resolution (#326)."""

import ast

from app.analyzers.cross_module_constants import (
    extract_module_constants,
    resolve_cross_module_constants,
)
from app.analyzers.project_analyzer import _resolve_relative_module


def test_extract_module_constants_literals_and_rejections():
    code = """
MAX_ITEMS = 12
PI_APPROX = 3.14
LABEL = "ok"
ENABLED = True
NEG = -5
PAIR = (1, "a", False)
REBOUND = 1
REBOUND = 2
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
    }


def test_resolve_cross_module_constants_named_aliased_and_cycles():
    mod_a = ast.parse("MAX_ITEMS = 12\nFLAG = True\n")
    mod_b = ast.parse("from a import MAX_ITEMS, FLAG as IS_ENABLED\n")
    mod_c = ast.parse("from d import X\n")
    mod_d = ast.parse("from c import X\n")

    trees = {
        "a": (mod_a, False),
        "b": (mod_b, False),
        "c": (mod_c, False),
        "d": (mod_d, False),
    }
    resolved = resolve_cross_module_constants(trees, _resolve_relative_module)
    assert resolved["b"] == {"MAX_ITEMS": 12, "IS_ENABLED": True}
    assert resolved["c"] == {}
    assert resolved["d"] == {}

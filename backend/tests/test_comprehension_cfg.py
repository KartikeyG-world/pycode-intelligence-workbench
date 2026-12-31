"""Regression tests for explicit comprehension CFG construction (#291)."""

import ast
import textwrap

import pytest

from app.analyzers.cfg_builder import CFGBuilder


def _build_fn_cfg(source: str, name: str = "run"):
    tree = ast.parse(textwrap.dedent(source))
    cfgs = CFGBuilder.build_all(tree)
    return next(cfg for key, cfg in cfgs.items() if key.startswith(f"{name}@"))


@pytest.mark.parametrize(
    ("expr", "expected_kind", "expected_lazy"),
    [
        ("[x * 2 for x in items]", "list_comp", False),
        ("{x for x in items}", "set_comp", False),
        ("{x: x * 2 for x in items}", "dict_comp", False),
        ("(x * 2 for x in items)", "generator_expr", True),
    ],
)
def test_comprehension_kinds_and_eager_vs_lazy_mode(expr, expected_kind, expected_lazy):
    cfg = _build_fn_cfg(f"""
        def run(items):
            return {expr}
    """)
    assert len(cfg.comprehension_cfgs) == 1
    comp = cfg.comprehension_cfgs[0]
    assert comp["kind"] == expected_kind
    assert comp["is_lazy"] is expected_lazy
    assert comp["evaluation_mode"] == ("lazy" if expected_lazy else "eager")
    assert comp["status"] == "COMPLETE"
    assert comp["all_nodes_reachable"] is True
    assert comp["cyclomatic_complexity"] == len(comp["edges"]) - len(comp["nodes"]) + 2
    assert comp["generator_count"] == 1
    assert comp["filter_count"] == 0
    assert comp in cfg.to_dict()["comprehension_cfgs"]


def test_multiple_generators_and_filters_preserve_order_and_paths():
    cfg = _build_fn_cfg("""
        def run(matrix):
            return [x for row in matrix if row for x in row if x > 0 if x < 10]
    """)
    comp = cfg.comprehension_cfgs[0]
    assert comp["generator_count"] == 2
    assert comp["filter_count"] == 3
    assert comp["all_nodes_reachable"] is True

    iters = [n for n in comp["nodes"] if n["kind"] == "comp_iter"]
    filters = [n for n in comp["nodes"] if n["kind"] == "comp_filter"]
    assert [n["generator_index"] for n in iters] == [0, 1]
    assert [(n["generator_index"], n["filter_index"]) for n in filters] == [
        (0, 0),
        (1, 0),
        (1, 1),
    ]
    # Every filter has a false_branch edge back to its own generator header.
    for flt in filters:
        header = iters[flt["generator_index"]]["id"]
        assert any(
            e["source"] == flt["id"] and e["target"] == header and e["type"] == "false_branch"
            for e in comp["edges"]
        )


def test_async_and_nested_comprehensions_stay_partial():
    async_cfg = _build_fn_cfg("""
        async def run(stream):
            return [x async for x in stream if x]
    """)
    async_comp = async_cfg.comprehension_cfgs[0]
    assert async_comp["status"] == "PARTIAL"
    assert any("Async comprehension" in note for note in async_comp["limitations"])
    assert async_comp["all_nodes_reachable"] is True

    nested_cfg = _build_fn_cfg("""
        def run(rows):
            return [[x for x in row] for row in rows]
    """)
    outer = next(c for c in nested_cfg.comprehension_cfgs if "rows" in str(c["nodes"]))
    assert outer["status"] == "PARTIAL"
    assert any("Nested comprehension" in note for note in outer["limitations"])

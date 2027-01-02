import ast

import pytest

from app.analyzers.cfg_builder import CFGBuilder


def build_generator(source):
    tree = ast.parse(source)
    cfgs = CFGBuilder.build_all(tree)
    function_name = next(
        node.name for node in tree.body if isinstance(node, ast.FunctionDef)
    )
    return tree, cfgs[f"{function_name}@2"]


def edge_types(cfg):
    return [edge.edge_type for edge in cfg.edges]


def test_single_yield_has_suspend_and_resume_edges():
    _, cfg = build_generator("""
def gen():
    yield 1
""")

    assert cfg.cyclomatic_status == "COMPLETE"
    assert edge_types(cfg).count("yield_suspend") == 1
    assert edge_types(cfg).count("yield_resume") == 1
    suspension_blocks = [
        node for node in cfg.nodes.values()
        if node.block_type == "yield_suspension"
    ]
    assert len(suspension_blocks) == 1
    assert all(not node.is_unreachable for node in suspension_blocks)
    assert cfg.decision_points == {}


def test_multiple_yields_have_separate_suspension_points():
    _, cfg = build_generator("""
def gen():
    yield 1
    yield 2
    yield 3
""")

    assert cfg.cyclomatic_status == "COMPLETE"
    assert edge_types(cfg).count("yield_suspend") == 3
    assert edge_types(cfg).count("yield_resume") == 3


def test_yield_in_branch_preserves_branch_decision():
    _, cfg = build_generator("""
def gen(flag):
    if flag:
        yield 1
    else:
        yield 2
""")

    assert cfg.cyclomatic_status == "COMPLETE"
    assert cfg.decision_points == {"if": 1}
    assert edge_types(cfg).count("yield_suspend") == 2
    assert edge_types(cfg).count("yield_resume") == 2
    assert "branch_true" in edge_types(cfg)
    assert "branch_false" in edge_types(cfg)


def test_yield_in_loop_preserves_loop_edges():
    _, cfg = build_generator("""
def gen(items):
    for item in items:
        yield item
""")

    assert cfg.cyclomatic_status == "COMPLETE"
    assert edge_types(cfg).count("yield_suspend") == 1
    assert edge_types(cfg).count("yield_resume") == 1
    assert "loop_back" in edge_types(cfg)
    assert "loop_exit" in edge_types(cfg)


def test_yield_from_has_conservative_delegation_model():
    _, cfg = build_generator("""
def gen(items):
    yield from items
""")

    assert cfg.cyclomatic_status == "PARTIAL"
    assert edge_types(cfg).count("yield_suspend") == 1
    assert edge_types(cfg).count("yield_resume") == 1
    assert any("yield from delegation" in item for item in cfg.limitations)


def test_yield_expression_inside_return_resumes_before_return():
    _, cfg = build_generator("""
def gen():
    return (yield 1)
""")

    assert cfg.cyclomatic_status == "COMPLETE"
    assert "yield_suspend" in edge_types(cfg)
    assert "yield_resume" in edge_types(cfg)
    assert "return" in edge_types(cfg)


def test_generator_return_after_yield_preserves_return_exit():
    _, cfg = build_generator("""
def gen():
    yield 1
    return 42
""")

    assert cfg.cyclomatic_status == "COMPLETE"
    assert "yield_resume" in edge_types(cfg)
    assert "return" in edge_types(cfg)


def test_generator_raise_after_yield_preserves_raise_exit():
    _, cfg = build_generator("""
def gen():
    yield 1
    raise RuntimeError("stop")
""")

    assert cfg.cyclomatic_status == "COMPLETE"
    assert "yield_resume" in edge_types(cfg)
    assert "raise" in edge_types(cfg)


def test_yield_analysis_does_not_mutate_source_ast():
    tree = ast.parse("""
def gen():
    value = (yield 1)
    yield value
""")
    before = ast.dump(tree, include_attributes=True)

    CFGBuilder.build_all(tree)

    after = ast.dump(tree, include_attributes=True)
    assert after == before


def test_generator_source_is_never_executed():
    tree = ast.parse("""
def gen():
    raise AssertionError("source must not execute")
    yield 1
""")

    cfgs = CFGBuilder.build_all(tree)

    assert cfgs["gen@2"].cyclomatic_status == "COMPLETE"

@pytest.mark.parametrize("statement, suspensions", [
    ('result = (yield "a") and (yield "b")', 2),
    ('result = (yield "a") or (yield "b")', 2),
    ('return ready or (yield "b")', 1),
    ('consume(ready and (yield "b"))', 1),
    ('result = (yield "a") and ((yield "b") or (yield "c"))', 3),
    ('result = ready and (yield "b") and (yield "c")', 2),
])
def test_short_circuit_boolean_yields_are_modeled(statement, suspensions):
    _, cfg = build_generator(f"\ndef gen():\n    {statement}\n")

    assert cfg.cyclomatic_status == "COMPLETE"
    assert len(edges_of(cfg, "yield_suspend")) == suspensions
    assert len(edges_of(cfg, "yield_resume")) == suspensions


@pytest.mark.parametrize("operator", ["and", "or"])
def test_short_circuit_path_skips_the_later_yield(operator):
    _, cfg = build_generator(f"\ndef gen():\n    result = ready {operator} (yield 1)\n")

    (suspension,) = [n for n, b in cfg.nodes.items() if b.block_type == "yield_suspension"]
    seen, stack = set(), [cfg.entry_id]
    while stack:
        current = stack.pop()
        if current != suspension and current not in seen:
            seen.add(current)
            stack.extend(e.target for e in cfg.edges if e.source == current)
    assert cfg.exit_id in seen


@pytest.mark.parametrize("statement", [
    'assert ready, fallback or (yield "why")',
    'result = low < value < (ready or (yield "high"))',
])
def test_skippable_boolean_yields_stay_partial(statement):
    _, cfg = build_generator(f"\ndef gen():\n    {statement}\n")

    assert cfg.cyclomatic_status == "PARTIAL"


def test_short_circuit_boolean_yields_in_if_condition_mark_cfg_partial():
    _, cfg = build_generator("""
def gen():
    if (yield "first") and (yield "second"):
        process()
""")

    assert cfg.cyclomatic_status == "PARTIAL"
    assert "yield_suspend" not in edge_types(cfg)
    assert "yield_resume" not in edge_types(cfg)
    assert any(
        "short-circuit Boolean expressions" in item
        for item in cfg.limitations
    )


def edges_of(cfg, edge_type):
    return [edge for edge in cfg.edges if edge.edge_type == edge_type]


def suspensions_after(cfg, block_id):
    """Count the suspensions reachable from a block."""
    seen, stack = set(), [block_id]
    while stack:
        current = stack.pop()
        if current not in seen:
            seen.add(current)
            stack.extend(edge.target for edge in cfg.edges if edge.source == current)
    return sum(cfg.nodes[nid].block_type == "yield_suspension" for nid in seen)


def assert_complete(cfg, suspensions, complexity):
    assert cfg.cyclomatic_status == "COMPLETE", cfg.limitations
    assert len(edges_of(cfg, "yield_suspend")) == suspensions
    assert len(edges_of(cfg, "yield_resume")) == suspensions
    assert cfg.graph_cyclomatic == cfg.decision_cyclomatic == complexity
    assert cfg.unreachable_basic_blocks == 0


@pytest.mark.parametrize("expression, taken, skipped", [
    ('(yield "a") if flag else "b"', 1, 0),
    ('"a" if flag else (yield "b")', 0, 1),
    ('(yield "a") if flag else (yield "b")', 1, 1),
])
def test_conditional_expression_suspends_only_in_the_selected_branch(expression, taken, skipped):
    _, cfg = build_generator(f"""
def gen(flag):
    value = {expression}
""")

    assert_complete(cfg, suspensions=taken + skipped, complexity=2)
    assert cfg.decision_points == {"if_exp": 1}
    assert suspensions_after(cfg, edges_of(cfg, "branch_true")[0].target) == taken
    assert suspensions_after(cfg, edges_of(cfg, "branch_false")[0].target) == skipped


@pytest.mark.parametrize("statement", [
    "return (yield 1) if flag else 2",
    "(yield 1) if flag else 2",
    "value: int = (yield 1) if flag else 2",
    "value += (yield 1) if flag else 2",
    "assert (yield 1) if flag else 2",
    "call((yield 1) if flag else 2)",
])
def test_conditional_expression_yield_in_supported_statements(statement):
    _, cfg = build_generator(f"""
def gen(flag, value):
    {statement}
""")

    assert cfg.cyclomatic_status == "COMPLETE", cfg.limitations
    assert len(edges_of(cfg, "yield_suspend")) == 1
    assert suspensions_after(cfg, edges_of(cfg, "branch_false")[0].target) == 0


def test_nested_conditional_expressions_keep_each_suspension_on_its_path():
    _, cfg = build_generator("""
def gen(a, b):
    value = ((yield 1) if a else 2) if b else (yield 3)
""")

    assert_complete(cfg, suspensions=2, complexity=3)


def test_boolean_condition_is_evaluated_before_the_yielding_branch():
    _, cfg = build_generator("""
def gen(a, b):
    value = (yield 1) if a and b else 2
""")

    assert_complete(cfg, suspensions=1, complexity=3)
    assert cfg.decision_points == {"and": 1, "if_exp": 1}


def test_yield_in_condition_of_conditional_expression_precedes_the_branch():
    _, cfg = build_generator("""
def gen(a, b):
    value = a if (yield 1) else b
""")

    assert_complete(cfg, suspensions=1, complexity=2)
    assert suspensions_after(cfg, edges_of(cfg, "branch_true")[0].target) == 0
    assert suspensions_after(cfg, edges_of(cfg, "branch_false")[0].target) == 0


@pytest.mark.parametrize("statement, suspensions", [
    ("call(a if flag else b, (yield 1))", 1),
    ("value = [a, (yield 1) if flag else b, (yield 2)]", 2),
])
def test_yield_after_conditional_expression_is_modeled_once(statement, suspensions):
    _, cfg = build_generator(f"""
def gen(flag, a, b):
    {statement}
""")

    assert_complete(cfg, suspensions=suspensions, complexity=2)
    # The later yield runs after the branches join, not before the condition.
    assert suspensions_after(cfg, edges_of(cfg, "branch_false")[0].target) == 1


def test_yield_of_a_conditional_value_is_an_unconditional_suspension():
    # Only the yielded value is conditional, so no branch is added around it.
    _, cfg = build_generator("""
def gen(flag):
    yield "a" if flag else "b"
""")

    assert_complete(cfg, suspensions=1, complexity=1)


def test_conditional_expression_as_if_test_models_branch_yields():
    _, cfg = build_generator("""
def gen(flag):
    if (yield 1) if flag else (yield 2):
        process()
""")

    assert_complete(cfg, suspensions=2, complexity=4)


def assert_test_is_repeated(cfg):
    """The back edge re-enters the path that suspends before testing again."""
    back = edges_of(cfg, "loop_back")[0].target
    assert back == edges_of(cfg, "yield_suspend")[0].source
    header = edges_of(cfg, "loop_exit")[0].source
    assert edges_of(cfg, "loop_body")[0].source == header
    assert header != back
    assert suspensions_after(cfg, edges_of(cfg, "yield_resume")[0].target) >= 1


def test_yield_in_while_condition_is_on_the_repeated_test_path():
    _, cfg = build_generator("""
def gen():
    while (yield "continue?"):
        process()
""")

    assert_complete(cfg, suspensions=1, complexity=2)
    assert cfg.decision_points == {"while": 1}
    assert_test_is_repeated(cfg)


def test_multiple_yields_in_while_condition_repeat_in_order():
    _, cfg = build_generator("""
def gen():
    while (yield 1) > (yield 2):
        process()
""")

    assert_complete(cfg, suspensions=2, complexity=2)
    assert_test_is_repeated(cfg)
    first, second = edges_of(cfg, "yield_suspend")
    assert suspensions_after(cfg, first.source) == 2
    assert first.source != second.source


def test_while_condition_yield_keeps_continue_break_and_else():
    _, cfg = build_generator("""
def gen(a, b):
    while (yield 1):
        if a:
            continue
        if b:
            break
    else:
        finish()
""")

    assert_complete(cfg, suspensions=1, complexity=4)
    entry = edges_of(cfg, "yield_suspend")[0].source
    assert edges_of(cfg, "continue")[0].target == entry
    assert cfg.nodes[edges_of(cfg, "loop_exit")[0].target].label == "Loop Else"
    assert cfg.nodes[edges_of(cfg, "break")[0].target].label == "Loop Exit Join"


def test_conditional_expression_yield_in_while_condition():
    _, cfg = build_generator("""
def gen(flag, done):
    while (yield 1) if flag else done:
        process()
""")

    assert_complete(cfg, suspensions=1, complexity=3)
    entry = edges_of(cfg, "branch_true")[0].source
    assert edges_of(cfg, "loop_back")[0].target == entry
    assert suspensions_after(cfg, edges_of(cfg, "branch_true")[0].target) >= 1


def test_yield_from_in_while_condition_stays_partial():
    _, cfg = build_generator("""
def gen(items):
    while (yield from items):
        process()
""")

    assert cfg.cyclomatic_status == "PARTIAL"
    assert len(edges_of(cfg, "yield_suspend")) == 1
    assert any("yield from delegation" in item for item in cfg.limitations)


@pytest.mark.parametrize("statement, limitation", [
    ("value = ((yield) and a) if flag else b", "conditional-expression branches"),
    ("value = f'{(yield) if flag else a}'", "conditional-expression branches"),
    ("assert a, ((yield) if flag else b)", "conditional-expression branches"),
    ("value = a < b < ((yield) if flag else a)", "conditional-expression branches"),
    ("for item in ((yield) if flag else a): pass", "conditional-expression branches"),
    ("while a and (yield): pass", "while conditions"),
    ("while a < (yield) < b: pass", "while conditions"),
])
def test_unsupported_yield_contexts_stay_partial(statement, limitation):
    _, cfg = build_generator(f"""
def gen(flag, a, b):
    {statement}
""")

    assert cfg.cyclomatic_status == "PARTIAL"
    assert any(limitation in item for item in cfg.limitations)


@pytest.mark.parametrize("statement", [
    "value = (lambda: (yield)) if flag else a",
    "while check(lambda: (yield)): pass",
])
def test_nested_scope_yields_are_not_suspensions_of_the_outer_scope(statement):
    _, cfg = build_generator(f"""
def gen(flag, a):
    {statement}
""")

    assert cfg.cyclomatic_status == "COMPLETE"
    assert not edges_of(cfg, "yield_suspend")
    assert all(node.label != "Loop Test" for node in cfg.nodes.values())


def test_suspending_conditions_are_not_mutated_or_executed():
    tree = ast.parse("""
def gen(flag):
    raise_if_run = (yield boom()) if flag else 1 / 0
    while (yield boom()) if flag else boom():
        pass
""")
    before = ast.dump(tree, include_attributes=True)

    CFGBuilder.build_all(tree)

    assert ast.dump(tree, include_attributes=True) == before

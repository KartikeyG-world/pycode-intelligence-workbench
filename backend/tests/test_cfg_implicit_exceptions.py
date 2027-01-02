"""Regression tests for statement-level implicit exception sources (issue #199)."""

import ast
from textwrap import dedent

import pytest

from app.analyzers.cfg_builder import CFGBuilder
from app.analyzers.implicit_exceptions import (
    IMPLICIT_EXCEPTION_TABLE,
    IMPLICIT_EXCEPTION_TABLE_VERSION,
    ImplicitExceptionAnalyzer,
)


def build(source):
    tree = ast.parse(dedent(source).strip())
    original = ast.dump(tree, include_attributes=True)
    cfg = next(cfg for cfg in CFGBuilder.build_all(tree).values() if cfg.name == "subject")
    assert ast.dump(tree, include_attributes=True) == original
    return cfg


def implicit_edges(cfg):
    return [e for e in cfg.edges if e.label and "implicit " in e.label and not e.label.startswith("except (implicit")]


def implicit_targets(cfg):
    """(source block label, edge type, target block label, edge label) for implicit edges."""
    return [
        (cfg.nodes[e.source].label, e.edge_type, cfg.nodes[e.target].label, e.label)
        for e in implicit_edges(cfg)
    ]


def handler_targets(cfg):
    return sorted({
        cfg.nodes[e.target].label
        for e in implicit_edges(cfg)
        if cfg.nodes[e.target].block_type == "except_handler"
    })


def kinds(statement):
    node = ast.parse(statement).body[0]
    sources, uncovered = ImplicitExceptionAnalyzer(set()).statement_sources(node)
    return sorted({s.kind for s in sources}), sorted(set(uncovered)), sources


# -- table ------------------------------------------------------------------

def test_table_is_versioned_and_documents_unknown_candidates():
    assert IMPLICIT_EXCEPTION_TABLE_VERSION == "1.4"
    for kind in (
        "subscription", "attribute", "iteration", "async_iterator_acquisition", "async_iteration", "unpacking",
        "call", "context_entry", "async_context_entry", "async_context_exit",
    ):
        assert kind in IMPLICIT_EXCEPTION_TABLE
    assert IMPLICIT_EXCEPTION_TABLE["call"] is None
    assert IMPLICIT_EXCEPTION_TABLE["context_entry"] is None
    assert IMPLICIT_EXCEPTION_TABLE["async_iterator_acquisition"] is None
    assert IMPLICIT_EXCEPTION_TABLE["async_iteration"] is None
    assert IMPLICIT_EXCEPTION_TABLE["async_context_entry"] is None
    assert IMPLICIT_EXCEPTION_TABLE["async_context_exit"] is None
    assert "IndexError" in IMPLICIT_EXCEPTION_TABLE["subscription"]
    assert IMPLICIT_EXCEPTION_TABLE["attribute"] == ("AttributeError",)


@pytest.mark.parametrize(
    "statement, expected",
    [
        ("x = a[0]", ["subscription"]),
        ("x = a.b", ["attribute"]),
        ("x = a / b", ["binary_arithmetic"]),
        ("x = a << b", ["binary_shift"]),
        ("x = -a", ["unary"]),
        ("x = a < b", ["comparison"]),
        ("x = f(a)", ["call"]),
        ("for i in xs:\n    pass", ["iteration"]),
        ("a, b = xs", ["unpacking"]),
        ("with cm:\n    pass", ["context_entry"]),
        ("x = 1 + 2", []),
        ("x = [1, 2][0]", []),
        ("x = [1, 2][-2]", []),
        ("x = 'abc'[1]", []),
        ("x = len([1, 2])", []),
        ("x = [1, 2][1:]", []),
        ("for i in [1, 2]:\n    pass", []),
        ("for i in range(3):\n    pass", []),
        ("a, b = 1, 2", []),
        ("x = not a", []),
        ("x = a == b", []),
        ("pass", []),
    ],
)
def test_statement_source_classification(statement, expected):
    found, _, _ = kinds(statement.replace("\\n", "\n"))
    assert found == expected


def test_async_protocol_sources_are_explicit_unknown_candidates():
    assert kinds("async for item in stream:\n    pass")[0] == [
        "async_iteration", "async_iterator_acquisition",
    ]
    assert kinds("async with manager:\n    pass")[0] == ["async_context_entry"]
    found, uncovered, sources = kinds("return [item async for item in stream]")
    assert found == ["async_iteration", "async_iterator_acquisition"]
    assert uncovered == []
    assert all(source.exceptions is None for source in sources)


def test_unconsumed_async_generator_expression_models_eager_acquisition_only():
    cfg = build("""
async def subject(stream):
    try:
        pending = (1 / item async for item in stream)
    except RuntimeError:
        handled = True
""")
    handler = next(b for b in cfg.nodes.values() if b.label == "except RuntimeError")
    acquisition_edges = [
        e for e in implicit_edges(cfg) if "async_iterator_acquisition" in (e.label or "")
    ]
    assert any(e.target == handler.block_id and "candidate" in e.label for e in acquisition_edges)
    assert not any("async_iteration" in (e.label or "") for e in implicit_edges(cfg))
    assert not any("binary_arithmetic" in (e.label or "") for e in implicit_edges(cfg))
    assert not handler.is_unreachable
    assert cfg.graph_cyclomatic == max(1, cfg.reachable_edges - cfg.reachable_nodes + 2)


def test_sync_consumer_does_not_advance_async_generator_expression():
    for expression in (
        "list(1 / item async for item in stream)",
        "list(await transform(item) for item in stream)",
    ):
        cfg = build(f"""
async def subject(stream):
    try:
        values = {expression}
    except RuntimeError:
        handled = True
""")
        if "async for" in expression:
            assert any(
                "async_iterator_acquisition" in (e.label or "") for e in implicit_edges(cfg)
            )
            assert not any("binary_arithmetic" in (e.label or "") for e in implicit_edges(cfg))
        assert not any("async_iteration" in (e.label or "") for e in implicit_edges(cfg))
        assert not any("implicit await" in (e.label or "") for e in implicit_edges(cfg))
        assert cfg.graph_cyclomatic == max(1, cfg.reachable_edges - cfg.reachable_nodes + 2)


def test_async_consumption_models_async_generator_expression_advancement():
    cfg = build("""
async def subject(stream):
    try:
        async for item in (1 / value async for value in stream):
            pass
    except ZeroDivisionError:
        handled = True
""")
    handler = next(b for b in cfg.nodes.values() if b.label == "except ZeroDivisionError")
    advancement_edges = [
        e for e in implicit_edges(cfg) if "async_iteration" in (e.label or "")
    ]
    assert any(e.target == handler.block_id and "candidate" in e.label for e in advancement_edges)
    assert any("binary_arithmetic" in (e.label or "") for e in implicit_edges(cfg))
    assert any(
        e.edge_type == "loop_exit" and "StopAsyncIteration (exhausted)" in (e.label or "")
        for e in cfg.edges
    )
    assert not handler.is_unreachable
    assert cfg.graph_cyclomatic == max(1, cfg.reachable_edges - cfg.reachable_nodes + 2)


def test_literal_failures_are_still_sources():
    assert kinds("x = 1 / 0")[0] == ["binary_arithmetic"]
    assert kinds("x = [1][5]")[0] == ["subscription"]
    assert kinds("x = int('abc')")[0] == ["builtin_call"]


def test_rebound_builtin_names_are_not_trusted():
    node = ast.parse("x = len(items)").body[0]
    sources, _ = ImplicitExceptionAnalyzer({"len"}).statement_sources(node)
    assert [s.kind for s in sources] == ["call"]


def test_uncovered_operations_are_reported():
    assert kinds("import os")[1] == ["import statement"]
    assert kinds("match x:\n    case 1:\n        pass".replace("\\n", "\n"))[1] == ["match pattern evaluation"]


# -- caught / uncaught pairs ------------------------------------------------

PAIRS = {
    "subscription": ("value = data[0]", "except IndexError:", "except KeyError:"),
    "attribute": ("value = data.attr", "except AttributeError:", "except KeyError:"),
    "arithmetic": ("value = 1 / data", "except ZeroDivisionError:", "except KeyError:"),
    "iteration": ("for item in data:\n            pass", "except TypeError:", "except KeyError:"),
    "unpacking": ("first, second = data", "except ValueError:", "except KeyError:"),
    "call": ("value = data()", "except KeyError:", "except TypeError:"),
}


def _wrap(statement, clause):
    statement = statement.replace("\\n", "\n")
    return f"""
def subject(data):
    try:
        {statement}
    {clause}
        handled = True
"""


@pytest.mark.parametrize("kind", sorted(PAIRS))
def test_caught_implicit_source_reaches_matching_handler(kind):
    statement, matching, _ = PAIRS[kind]
    cfg = build(_wrap(statement, matching))
    assert handler_targets(cfg) == [matching.rstrip(":")]
    # Edges originate at the statement's own block, not only at the try entry.
    owners = {cfg.nodes[e.source].label for e in implicit_edges(cfg)}
    assert owners and "Try Body" in owners or kind == "iteration"
    assert all(not b.is_unreachable for b in cfg.nodes.values() if b.block_type == "except_handler")


@pytest.mark.parametrize("kind", sorted(PAIRS))
def test_uncaught_implicit_source_keeps_unhandled_path(kind):
    statement, matching, other = PAIRS[kind]
    cfg = build(_wrap(statement, other))
    targets = implicit_targets(cfg)
    assert any(edge_type == "raise" and target == "EXIT" for _, edge_type, target, _ in targets)
    # Unproven receivers and protocols stay unknown candidates, so a handler
    # for a type outside the built-in table remains reachable.
    assert handler_targets(cfg) == [other.rstrip(":")]
    dispatched = [label for _, _, target, label in targets if target == other.rstrip(":")]
    assert dispatched and all("candidate" in label for label in dispatched)


def test_dynamic_calls_do_not_claim_exception_types():
    cfg = build("""
def subject(data):
    try:
        data()
    except ValueError:
        pass
""")
    labels = [e.label for e in implicit_edges(cfg)]
    assert labels
    assert all("candidate" in label and "possible" not in label for label in labels)


def test_possible_types_are_listed_for_known_operations():
    cfg = build("""
def subject(data):
    try:
        value = [1][5]
    except IndexError:
        pass
""")
    labels = [e.label for e in implicit_edges(cfg)]
    assert any("possible IndexError/KeyError/TypeError" in label for label in labels)
    # IndexError handler catches only part of the possible set: candidate, and
    # the unhandled path remains.
    assert any("-> except (candidate)" in label for label in labels)
    assert any("-> unhandled" in label for label in labels)


def test_base_handler_catches_every_possible_type():
    cfg = build("""
def subject(data):
    try:
        value = [1][5]
        other = 'abc'.missing
    except Exception:
        pass
""")
    assert handler_targets(cfg) == ["except Exception"]
    assert not any(e.edge_type == "raise" and "implicit" in (e.label or "") for e in cfg.edges)


def test_unproven_receivers_keep_unknown_candidates_even_for_exception():
    cfg = build("""
def subject(data):
    try:
        value = data[0]
        other = data.attr
    except Exception:
        pass
""")
    labels = [e.label for e in implicit_edges(cfg)]
    assert labels
    assert all("candidate" in label and "possible" not in label for label in labels)
    assert handler_targets(cfg) == ["except Exception"]
    assert any(e.edge_type == "raise" and "implicit" in (e.label or "") for e in cfg.edges)


def test_tuple_handler_and_subclass_matching():
    cfg = build("""
def subject(data):
    try:
        value = 'abc'.missing
    except (KeyError, AttributeError):
        pass
""")
    assert handler_targets(cfg) == ["except (KeyError, AttributeError)"]
    assert not any("unhandled" in e.label for e in implicit_edges(cfg))

    cfg = build("""
def subject(data):
    try:
        value = 1 / 0
    except ArithmeticError:
        pass
""")
    # Proven arithmetic may raise TypeError, which ArithmeticError does not catch.
    assert any("unhandled" in e.label for e in implicit_edges(cfg))
    assert handler_targets(cfg) == ["except ArithmeticError"]


def test_unresolved_handler_type_is_candidate():
    cfg = build("""
def subject(data, dynamic):
    try:
        value = data.attr
    except dynamic:
        pass
""")
    assert any("candidate" in e.label for e in implicit_edges(cfg) if cfg.nodes[e.target].block_type == "except_handler")


# -- owning block -----------------------------------------------------------

def test_edges_originate_from_the_statement_block_after_branches():
    cfg = build("""
def subject(data, flag):
    try:
        if flag:
            first = 1
        value = data[0]
    except IndexError:
        pass
""")
    owners = {cfg.nodes[e.source].label for e in implicit_edges(cfg)}
    assert "Try Body" not in owners
    owner = next(b for b in cfg.nodes.values() if any(getattr(s, "lineno", None) and ast.unparse(s) == "value = data[0]" for s in b.statements))
    assert any(e.source == owner.block_id for e in implicit_edges(cfg))


def test_condition_sources_attach_to_branch_and_loop_headers():
    cfg = build("""
def subject(data):
    try:
        if data[0]:
            pass
        while data[1]:
            break
    except LookupError:
        pass
""")
    owners = {cfg.nodes[e.source].label for e in implicit_edges(cfg)}
    assert any(label.startswith("if ") for label in owners)
    assert any(label.startswith("while ") for label in owners)


def test_statements_outside_exception_constructs_keep_normal_flow():
    cfg = build("""
def subject(data):
    value = data[0]
    return value
""")
    assert implicit_edges(cfg) == []
    assert cfg.cyclomatic_status == "COMPLETE"


# -- cleanup routing and order ---------------------------------------------

def test_finally_runs_before_unhandled_implicit_exception_leaves():
    cfg = build("""
def subject(data):
    try:
        value = data[0]
    finally:
        cleanup_done = True
""")
    cleanup = [e for e in implicit_edges(cfg) if e.edge_type == "finally_cleanup"]
    assert cleanup
    for edge in cleanup:
        block = cfg.nodes[edge.target]
        assert block.block_type == "finally_block"
        outgoing = [e for e in cfg.edges if e.source == block.block_id]
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in outgoing)


def test_finally_runs_before_outer_handler():
    cfg = build("""
def subject(data):
    try:
        try:
            value = data.attr
        finally:
            cleanup_done = True
    except AttributeError:
        pass
""")
    inner = [e for e in implicit_edges(cfg) if e.edge_type == "finally_cleanup"]
    assert inner
    handler_cleanups = [
        edge for edge in inner
        if any(
            cfg.nodes[e.target].label == "except AttributeError"
            for e in cfg.edges if e.source == edge.target
        )
    ]
    assert handler_cleanups
    # The inner statement does not jump straight to the outer handler.
    source_ids = {e.source for e in inner}
    assert not any(
        e.source in source_ids and cfg.nodes[e.target].label == "except AttributeError"
        for e in cfg.edges
    )


def test_with_cleanup_precedes_handler_for_body_sources():
    cfg = build("""
def subject(data):
    try:
        with manager:
            value = data[0]
    except IndexError:
        pass
""")
    body = [e for e in implicit_edges(cfg) if e.edge_type == "with_cleanup" and "subscription" in e.label]
    assert body
    for edge in body:
        outgoing = [e for e in cfg.edges if e.source == edge.target]
        assert outgoing
        assert all(e.edge_type in ("except_dispatch", "raise") for e in outgoing)


def test_async_iteration_failure_reaches_enclosing_handler_as_candidate():
    cfg = build("""
async def subject(stream):
    try:
        async for item in stream:
            pass
    except RuntimeError:
        handled = True
""")
    edges = [e for e in implicit_edges(cfg) if "async_iteration" in e.label]
    assert any(cfg.nodes[e.target].label == "except RuntimeError" and "candidate" in e.label for e in edges)
    assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in edges)
    assert all("StopAsyncIteration" not in e.label for e in edges)
    assert any(
        e.edge_type == "loop_exit" and "StopAsyncIteration (exhausted)" in e.label
        for e in cfg.edges
    )


def test_stop_async_iteration_from_aiter_reaches_enclosing_handler():
    cfg = build("""
class StopsDuringAcquisition:
    def __aiter__(self):
        raise StopAsyncIteration
    async def __anext__(self):
        raise StopAsyncIteration

async def subject():
    try:
        async for item in StopsDuringAcquisition():
            pass
    except StopAsyncIteration:
        handled = True
""")
    handler = next(b for b in cfg.nodes.values() if b.label == "except StopAsyncIteration")
    acquisition_edges = [
        e for e in implicit_edges(cfg) if "async_iterator_acquisition" in e.label
    ]
    assert any(
        e.target == handler.block_id and "candidate" in e.label
        for e in acquisition_edges
    )
    assert not handler.is_unreachable


def test_stop_async_iteration_from_anext_is_consumed_as_loop_exhaustion():
    cfg = build("""
class StopsDuringAdvancement:
    def __aiter__(self):
        return self
    async def __anext__(self):
        raise StopAsyncIteration

async def subject():
    try:
        async for item in StopsDuringAdvancement():
            pass
    except StopAsyncIteration:
        handled = True
""")
    handler = next(b for b in cfg.nodes.values() if b.label == "except StopAsyncIteration")
    advancement_edges = [e for e in implicit_edges(cfg) if "async_iteration" in e.label]
    assert not any(e.target == handler.block_id for e in advancement_edges)
    assert any(
        e.edge_type == "loop_exit" and "StopAsyncIteration (exhausted)" in e.label
        for e in cfg.edges
    )
    assert any(
        e.edge_type == "raise" and e.target == cfg.exit_id
        for e in advancement_edges
    )


def test_async_comprehension_advancement_reaches_enclosing_handler():
    cfg = build("""
async def subject(stream):
    try:
        values = [item async for item in stream]
    except RuntimeError:
        handled = True
""")
    edges = [e for e in implicit_edges(cfg) if "async_iteration" in e.label]
    assert any(cfg.nodes[e.target].label == "except RuntimeError" and "candidate" in e.label for e in edges)
    assert cfg.comprehension_cfgs[0]["status"] == "PARTIAL"
    assert cfg.graph_cyclomatic == max(1, cfg.reachable_edges - cfg.reachable_nodes + 2)


def test_async_context_entry_failure_does_not_run_same_cleanup():
    cfg = build("""
async def subject(manager):
    try:
        async with manager:
            pass
    except RuntimeError:
        handled = True
""")
    entry = [e for e in implicit_edges(cfg) if "async_context_entry" in e.label]
    assert any(cfg.nodes[e.target].label == "except RuntimeError" for e in entry)
    assert not any(e.edge_type == "with_cleanup" for e in entry)


def test_async_with_target_unpacking_failure_runs_current_cleanup():
    cfg = build("""
async def subject(manager):
    try:
        async with manager as (left, right):
            pass
    except RuntimeError:
        handled = True
""")
    target_failure = [e for e in implicit_edges(cfg) if "unpacking" in e.label]
    cleanup_ids = {e.target for e in target_failure if e.edge_type == "with_cleanup"}
    handler = next(b for b in cfg.nodes.values() if b.label == "except RuntimeError")
    assert any(
        e.source in cleanup_ids
        and e.target == handler.block_id
        and e.edge_type == "except_dispatch"
        and "unpacking" in (e.label or "")
        for e in cfg.edges
    )


def test_async_context_exit_failure_routes_out_and_replaces_return():
    cfg = build("""
async def subject(manager):
    try:
        async with manager:
            return 1
    except RuntimeError:
        return 2
""")
    exit_edges = [e for e in implicit_edges(cfg) if "async_context_exit" in e.label]
    return_cleanup = next(b for b in cfg.nodes.values() if b.label == "AsyncWith Cleanup (return)")
    assert any(e.source == return_cleanup.block_id and cfg.nodes[e.target].label == "except RuntimeError" for e in exit_edges)
    # A successful exit keeps the pending return; a failing exit takes the handler edge.
    assert any(e.source == return_cleanup.block_id and e.edge_type == "return" for e in cfg.edges)
    assert all("StopAsyncIteration" not in e.label for e in exit_edges)
    assert cfg.graph_cyclomatic == max(1, cfg.reachable_edges - cfg.reachable_nodes + 2)


def test_async_context_exit_failure_routes_through_enclosing_finally():
    cfg = build("""
async def subject(manager):
    try:
        async with manager:
            pass
    finally:
        cleanup()
""")
    exit_edges = [e for e in implicit_edges(cfg) if "async_context_exit" in e.label]
    cleanup = next(b for b in cfg.nodes.values() if b.label == "AsyncWith Cleanup")
    fin_edges = [e for e in exit_edges if e.source == cleanup.block_id and e.edge_type == "finally_cleanup"]
    assert fin_edges
    fin = cfg.nodes[fin_edges[0].target]
    assert fin.label.startswith("Finally (implicit async_context_exit")
    assert any(e.source == fin.block_id and e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)


def test_async_with_items_unwind_in_reverse_order_after_partial_entry():
    cfg = build("""
async def subject(first, second):
    try:
        async with first, second:
            return 1
    except RuntimeError:
        return 2
""")
    headers = [b for b in cfg.nodes.values() if b.label.startswith("async with ")]
    assert len(headers) == 2
    first_entry, second_entry = [
        [e for e in implicit_edges(cfg) if "async_context_entry" in e.label and e.source == header.block_id]
        for header in headers
    ]
    assert first_entry and second_entry
    assert not any(e.edge_type == "with_cleanup" for e in first_entry)
    assert any(e.edge_type == "with_cleanup" for e in second_entry)

    cleanup_blocks = [b for b in cfg.nodes.values() if b.label == "AsyncWith Cleanup (return)"]
    assert len(cleanup_blocks) == 2
    inner_to_outer = [
        e for e in cfg.edges
        if e.edge_type == "with_cleanup"
        and e.source in {b.block_id for b in cleanup_blocks}
        and e.target in {b.block_id for b in cleanup_blocks}
    ]
    assert len(inner_to_outer) == 1
    assert any(e.source == inner_to_outer[0].target and e.edge_type == "return" for e in cfg.edges)
    assert cfg.graph_cyclomatic == max(1, cfg.reachable_edges - cfg.reachable_nodes + 2)


def test_async_protocol_implementations_are_not_executed():
    build("""
class Manager:
    async def __aenter__(self):
        raise AssertionError("user async code executed")
    async def __aexit__(self, *exc):
        raise AssertionError("user async code executed")
    def __aiter__(self):
        raise AssertionError("user async code executed")
    async def __anext__(self):
        raise AssertionError("user async code executed")

async def subject(manager):
    async with manager:
        async for item in manager:
            pass
""")


def test_nested_finally_blocks_are_visited_inside_out():
    cfg = build("""
def subject(data):
    try:
        try:
            value = data[0]
        finally:
            inner_cleanup = True
    finally:
        outer_cleanup = True
""")
    stmt_block = next(
        b for b in cfg.nodes.values()
        if any(ast.unparse(s) == "value = data[0]" for s in b.statements)
    )
    first = [e for e in implicit_edges(cfg) if e.edge_type == "finally_cleanup" and e.source == stmt_block.block_id]
    assert first
    for edge in first:
        assert "inner_cleanup" in " ".join(ast.unparse(s) for s in cfg.nodes[edge.target].statements)
        nxt = [e for e in cfg.edges if e.source == edge.target and e.edge_type == "finally_cleanup"]
        assert nxt
        assert "outer_cleanup" in " ".join(ast.unparse(s) for s in cfg.nodes[nxt[0].target].statements)


# -- nested tries, except*, reachability, status ----------------------------

def test_inner_matching_handler_stops_propagation():
    cfg = build("""
def subject(data):
    try:
        try:
            value = 'abc'.missing
        except AttributeError:
            pass
    except Exception:
        pass
""")
    assert handler_targets(cfg) == ["except AttributeError"]


def test_inner_non_matching_handler_propagates_outward():
    cfg = build("""
def subject(data):
    try:
        try:
            value = 'abc'.missing
        except KeyError:
            pass
    except AttributeError:
        pass
""")
    assert handler_targets(cfg) == ["except AttributeError"]


def test_except_star_keeps_candidate_dispatch():
    cfg = build("""
def subject(data):
    try:
        value = data[0]
    except* IndexError:
        pass
""")
    assert handler_targets(cfg) == ["except* IndexError"]
    assert cfg.cyclomatic_status == "PARTIAL"


def test_coarse_candidate_is_kept_when_body_has_only_unmodeled_operations():
    cfg = build("""
def subject():
    try:
        import os
    except ImportError:
        pass
""")
    assert any(e.label == "except (implicit candidate)" for e in cfg.edges)
    assert any(
        l.startswith("Exception flow does not represent all statement-level implicit exceptions")
        and "import statement" in l
        for l in cfg.limitations
    )


def test_modeled_try_reports_versioned_conservative_limitation():
    cfg = build("""
def subject(data):
    try:
        value = data[0]
    except IndexError:
        pass
""")
    assert cfg.cyclomatic_status == "PARTIAL"
    assert any(l.startswith("Statement-level implicit exception edges (table v1.4)") for l in cfg.limitations)
    assert not any(l.startswith("Exception flow does not represent") for l in cfg.limitations)


def test_try_without_raising_statements_has_unreachable_handler():
    cfg = build("""
def subject():
    try:
        value = 1 + 2
    except TypeError:
        pass
""")
    handlers = [b for b in cfg.nodes.values() if b.block_type == "except_handler"]
    assert handlers and all(b.is_unreachable for b in handlers)


def test_explicit_raise_dispatch_is_not_duplicated_by_constructor_call():
    cfg = build("""
def subject():
    try:
        raise ValueError()
    except TypeError:
        pass
    except ValueError:
        pass
""")
    assert implicit_edges(cfg) == []


def test_custom_property_keeps_unknown_candidate_for_non_attribute_errors():
    cfg = build("""
class Box:
    @property
    def attr(self):
        raise KeyError("missing")

def subject(data):
    try:
        value = data.attr
    except KeyError:
        handled = True
""")
    labels = [e.label for e in implicit_edges(cfg)]
    assert labels
    assert all("candidate" in label and "possible AttributeError" not in label for label in labels)
    assert handler_targets(cfg) == ["except KeyError"]
    assert any("-> unhandled" in label for label in labels)


def test_custom_protocols_keep_unknown_candidates_outside_builtin_table():
    cases = [
        ("value = left + right", "except KeyError:"),
        ("value = data[0]", "except ValueError:"),
        ("for item in data:\n            pass", "except KeyError:"),
    ]
    for statement, clause in cases:
        cfg = build(_wrap(statement, clause))
        labels = [e.label for e in implicit_edges(cfg)]
        assert labels
        assert all("candidate" in label and "possible" not in label for label in labels)
        assert handler_targets(cfg) == [clause.rstrip(":")]
        assert any(edge_type == "raise" and target == "EXIT" for _, edge_type, target, _ in implicit_targets(cfg))


def test_proven_builtin_receivers_still_use_table_exception_classes():
    _, _, sources = kinds("x = 'abc'.missing")
    assert sources[0].exceptions == ("AttributeError",)
    _, _, sources = kinds("x = [1][5]")
    assert sources[0].exceptions == ("IndexError", "KeyError", "TypeError")
    _, _, sources = kinds("x = 1 / 0")
    assert "ZeroDivisionError" in sources[0].exceptions
    _, _, sources = kinds("x = data.attr")
    assert sources[0].exceptions is None
    _, _, sources = kinds("x = left + right")
    assert sources[0].exceptions is None
    _, _, sources = kinds("x = data[0]")
    assert sources[0].exceptions is None
    _, _, sources = kinds("for item in data:\n    pass".replace("\\n", "\n"))
    assert sources[0].exceptions is None


def _reachable_handlers(cfg):
    return sorted(
        b.label for b in cfg.nodes.values()
        if b.block_type == "except_handler" and not b.is_unreachable
    )


def test_len_of_generator_expression_keeps_typeerror_handler_reachable():
    found, _, sources = kinds("x = len(item for item in data)")
    assert "builtin_call" in found
    assert any(s.exceptions == ("TypeError",) for s in sources)

    cfg = build("""
def subject(data):
    try:
        len(item for item in data)
    except TypeError:
        handled = True
""")
    assert "except TypeError" in _reachable_handlers(cfg)
    assert cfg.cyclomatic_status == "PARTIAL"
    assert cfg.is_provisional is True
    labels = [e.label for e in implicit_edges(cfg)]
    assert labels
    assert any("TypeError" in (label or "") or "candidate" in (label or "") for label in labels)


def test_consumed_generator_expression_models_deferred_division():
    found, _, sources = kinds("for item in (1 / value for value in data):\n    pass")
    assert "binary_arithmetic" in found
    assert any(s.kind == "binary_arithmetic" for s in sources)

    cfg = build("""
def subject(data):
    try:
        for item in (1 / value for value in data):
            pass
    except ZeroDivisionError:
        handled = True
""")
    assert "except ZeroDivisionError" in _reachable_handlers(cfg)
    assert cfg.cyclomatic_status == "PARTIAL"
    assert cfg.is_provisional is True
    assert implicit_edges(cfg)


def test_consumed_generator_expression_inspects_filters_and_nested_generators():
    found, uncovered, sources = kinds(
        "values = list(1 / y for x in data if x for y in (z for z in x))"
    )
    assert "binary_arithmetic" in found
    assert any(s.kind == "binary_arithmetic" for s in sources)
    assert "deferred generator expression execution" not in uncovered

    cfg = build("""
def subject(data):
    try:
        values = list(1 / y for x in data if x for y in (z for z in x))
    except ZeroDivisionError:
        handled = True
""")
    assert "except ZeroDivisionError" in _reachable_handlers(cfg)
    assert cfg.cyclomatic_status == "PARTIAL"
    assert cfg.is_provisional is True


def test_assigned_generator_expression_reports_deferred_execution():
    found, uncovered, sources = kinds("pending = (1 / value for value in data)")
    assert "deferred generator expression execution" in uncovered
    assert any(s.exceptions is None for s in sources)

    cfg = build("""
def subject(data):
    try:
        pending = (1 / value for value in data)
    except ZeroDivisionError:
        handled = True
""")
    assert "except ZeroDivisionError" in _reachable_handlers(cfg)
    assert cfg.cyclomatic_status == "PARTIAL"
    assert cfg.is_provisional is True
    assert any(
        "deferred generator expression execution" in limitation
        or limitation.startswith("Exception flow does not represent all statement-level implicit exceptions")
        or limitation.startswith("Statement-level implicit exception edges")
        for limitation in cfg.limitations
    )


def test_generator_and_async_sources_do_not_break_graph():
    cfg = build("""
async def subject(data):
    try:
        value = await data
    except TypeError:
        pass
""")
    assert cfg.entry_id in cfg.nodes


def test_async_iteration_with_a_handler_for_a_source_defined_exception():
    cfg = build("""
class MyError(Exception):
    pass

async def subject(stream):
    try:
        async for item in stream:
            seen = 1
    except MyError:
        handled = 1
""")
    assert "except MyError" in handler_targets(cfg)


# -- async protocol sources inside source-defined managers (issues #321, #325) --

def _async_guard(result, check=""):
    return f"""
class Guard:
    async def __aenter__(self):
        return self
    async def __aexit__(self, exc_type, exc, tb):
        {check}return {result}
"""


def _label_targets(cfg, kind):
    """Final targets of the edges labelled with one implicit source kind."""
    return {
        cfg.nodes[e.target].label
        for e in implicit_edges(cfg)
        if e.label.startswith(f"implicit {kind} ") and e.edge_type != "with_cleanup"
    }


@pytest.mark.parametrize("result", ["True", "False"])
def test_aexit_proven_not_to_raise_adds_no_exit_failure(result):
    cfg = build(_async_guard(result) + """
async def subject():
    try:
        async with Guard():
            work()
    except ValueError:
        handled = 1
""")
    assert not any("async_context_exit" in (e.label or "") for e in cfg.edges)


@pytest.mark.parametrize("result", ["True", "False"])
def test_aexit_that_may_raise_keeps_the_exit_failure(result):
    cfg = build(_async_guard(result, check="check(); ") + """
async def subject():
    try:
        async with Guard():
            work()
    except ValueError:
        handled = 1
""")
    assert "except ValueError" in _label_targets(cfg, "async_context_exit")


def test_suppressing_aexit_stops_async_iteration_failures():
    cfg = build(_async_guard("True") + """
async def subject(stream):
    try:
        async with Guard():
            async for item in stream:
                seen = 1
        after = 1
    except ValueError:
        handled = 1
""")
    assert _label_targets(cfg, "async_iteration") == set()
    assert any(e.label == "suppressed by Guard.__aexit__ (line 4)" for e in cfg.edges)


def test_propagating_aexit_still_consumes_stop_async_iteration():
    cfg = build(_async_guard("False") + """
async def subject(stream):
    try:
        async with Guard():
            async for item in stream:
                seen = 1
    except StopAsyncIteration:
        stopped = 1
    except ValueError:
        handled = 1
""")
    targets = _label_targets(cfg, "async_iteration")
    assert "except ValueError" in targets
    assert "except StopAsyncIteration" not in targets


def test_raising_aexit_can_replace_a_loop_failure_with_stop_async_iteration():
    cfg = build(_async_guard("True", check="check(); ") + """
async def subject(stream):
    try:
        async with Guard():
            async for item in stream:
                seen = 1
    except StopAsyncIteration:
        stopped = 1
""")
    assert "except StopAsyncIteration" in _label_targets(cfg, "async_iteration")


def test_later_async_item_entry_is_protected_once_by_an_earlier_manager():
    cfg = build(_async_guard("True", check="check(); ") + """
async def subject(other):
    async with Guard(), other:
        raise ValueError()
    after = 1
""")
    later_entry = next(b for b in cfg.nodes.values() if b.label == "async with other")
    entry_labels = [
        e.label for e in cfg.edges
        if e.source == later_entry.block_id and "context_entry" in (e.label or "")
    ]
    assert entry_labels == ["implicit async_context_entry (candidate) -> unhandled -> cleanup"]
    after = next(b for b in cfg.nodes.values() if "after = 1" in b.statement_snippets())
    assert not after.is_unreachable


def test_sync_with_items_unwind_in_reverse_order_after_partial_entry():
    cfg = build("""
class SafeFirst:
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc, tb):
        return False

class RaisingSecond:
    def __enter__(self):
        raise ValueError("second failed")
    def __exit__(self, exc_type, exc, tb):
        return False

def subject():
    try:
        with SafeFirst(), RaisingSecond():
            return 1
    except ValueError:
        return 2
""")
    headers = [b for b in cfg.nodes.values() if b.label.startswith("with ")]
    assert len(headers) == 2
    first_entry = [e for e in implicit_edges(cfg) if "context_entry" in e.label and e.source == headers[0].block_id]
    second_entry = [e for e in implicit_edges(cfg) if "context_entry" in e.label and e.source == headers[1].block_id]
    assert first_entry == []
    assert second_entry
    assert any(e.edge_type == "with_cleanup" for e in second_entry)
    assert any("RaisingSecond.__enter__" in e.label for e in second_entry)


def test_sync_with_target_unpacking_failure_runs_current_cleanup():
    cfg = build("""
class SafeManager:
    def __enter__(self):
        return (1, 2)
    def __exit__(self, exc_type, exc, tb):
        return False

def subject():
    try:
        with SafeManager() as (left, right):
            pass
    except ValueError:
        handled = 1
""")
    target_failure = [e for e in implicit_edges(cfg) if "unpacking" in e.label]
    cleanup_ids = {e.target for e in target_failure if e.edge_type == "with_cleanup"}
    handler = next(b for b in cfg.nodes.values() if b.label == "except ValueError")
    assert any(
        e.source in cleanup_ids
        and e.target == handler.block_id
        and e.edge_type == "except_dispatch"
        and "unpacking" in (e.label or "")
        for e in cfg.edges
    )


def test_async_local_aenter_and_aexit_failures_are_attributed():
    cfg = build("""
class AsyncRaisingBoth:
    async def __aenter__(self):
        raise ValueError("aenter")
    async def __aexit__(self, exc_type, exc, tb):
        raise RuntimeError("aexit")

async def subject():
    try:
        async with AsyncRaisingBoth():
            pass
    except ValueError:
        return 1
    except RuntimeError:
        return 2
""")
    entry_edges = [e for e in implicit_edges(cfg) if "async_context_entry" in e.label]
    exit_edges = [e for e in implicit_edges(cfg) if "async_context_exit" in e.label]
    assert any("AsyncRaisingBoth.__aenter__" in e.label for e in entry_edges)
    assert not any(e.edge_type == "with_cleanup" for e in entry_edges)
    assert any("AsyncRaisingBoth.__aexit__" in e.label for e in exit_edges)


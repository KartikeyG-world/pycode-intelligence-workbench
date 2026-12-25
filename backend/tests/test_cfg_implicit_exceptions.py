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
    assert IMPLICIT_EXCEPTION_TABLE_VERSION == "1.2"
    for kind in ("subscription", "attribute", "iteration", "unpacking", "call", "context_entry"):
        assert kind in IMPLICIT_EXCEPTION_TABLE
    assert IMPLICIT_EXCEPTION_TABLE["call"] is None
    assert IMPLICIT_EXCEPTION_TABLE["context_entry"] is None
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
    assert any(l.startswith("Statement-level implicit exception edges (table v1.2)") for l in cfg.limitations)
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

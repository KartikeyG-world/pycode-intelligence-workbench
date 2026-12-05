import ast

from app.analyzers.cfg_builder import CFGBuilder


def build_function_cfg(code, function_name):
    cfgs = CFGBuilder.build_all(ast.parse(code))
    key = next(key for key in cfgs if key.startswith(f"{function_name}@"))
    return cfgs[key]


def handler_blocks(cfg):
    return {
        node.label: node
        for node in cfg.nodes.values()
        if node.block_type == "except_handler"
    }


def raise_dispatch_targets(cfg):
    raise_block = next(
        node
        for node in cfg.nodes.values()
        if any(isinstance(stmt, ast.Raise) for stmt in node.statements)
    )
    return {
        edge.target
        for edge in cfg.edges
        if edge.source == raise_block.block_id
        and edge.edge_type == "except_dispatch"
    }


def test_local_exception_inheritance_routes_to_first_compatible_handler():
    cfg = build_function_cfg(
        """
class ParentError(Exception):
    pass

class ChildError(ParentError):
    pass

def example():
    try:
        raise ChildError()
    except ParentError:
        pass
    except Exception:
        pass
""",
        "example",
    )

    handlers = handler_blocks(cfg)
    assert raise_dispatch_targets(cfg) == {
        handlers["except ParentError"].block_id
    }
    assert not handlers["except ParentError"].is_unreachable
    assert handlers["except Exception"].is_unreachable


def test_builtin_exception_routes_to_first_compatible_handler():
    cfg = build_function_cfg(
        """
def example():
    try:
        raise ValueError()
    except Exception:
        pass
    except ValueError:
        pass
""",
        "example",
    )

    handlers = handler_blocks(cfg)
    assert raise_dispatch_targets(cfg) == {
        handlers["except Exception"].block_id
    }
    assert handlers["except ValueError"].is_unreachable


def test_dynamic_raise_keeps_conservative_handler_candidates():
    cfg = build_function_cfg(
        """
def example(error):
    try:
        raise error
    except ValueError:
        pass
    except TypeError:
        pass
""",
        "example",
    )

    handlers = handler_blocks(cfg)
    assert raise_dispatch_targets(cfg) == {
        handlers["except ValueError"].block_id,
        handlers["except TypeError"].block_id,
    }
    assert any(
        "Explicit raise type could not be resolved statically" in limitation
        for limitation in cfg.limitations
    )


def test_non_exception_local_class_is_not_statically_resolved():
    cfg = build_function_cfg(
        """
class Ordinary:
    pass

def example():
    try:
        raise Ordinary()
    except ValueError:
        pass
    except TypeError:
        pass
""",
        "example",
    )

    handlers = handler_blocks(cfg)
    assert raise_dispatch_targets(cfg) == {
        handlers["except ValueError"].block_id,
        handlers["except TypeError"].block_id,
    }

def test_unmatched_inner_raise_reaches_outer_handler():
    cfg = build_function_cfg(
        """
def example():
    try:
        try:
            raise ValueError()
        except TypeError:
            pass
    except ValueError:
        pass
""",
        "example",
    )

    handlers = handler_blocks(cfg)

    assert raise_dispatch_targets(cfg) == {
        handlers["except ValueError"].block_id
    }
    assert handlers["except ValueError"].is_unreachable is False
    assert handlers["except TypeError"].is_unreachable is True


def test_inner_handler_takes_precedence_over_outer_handler():
    cfg = build_function_cfg(
        """
def example():
    try:
        try:
            raise ValueError()
        except ValueError:
            pass
    except Exception:
        pass
""",
        "example",
    )

    handlers = handler_blocks(cfg)

    assert raise_dispatch_targets(cfg) == {
        handlers["except ValueError"].block_id
    }

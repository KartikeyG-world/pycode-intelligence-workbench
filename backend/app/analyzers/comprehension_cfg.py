"""Explicit control-flow subgraph builder for Python comprehensions (#291).

Builds ordered, self-contained CFG structures for:
- ``ast.ListComp`` (eager)
- ``ast.SetComp`` (eager)
- ``ast.DictComp`` (eager)
- ``ast.GeneratorExp`` (lazy)

Each comprehension generator becomes an explicit iteration header node with exit and
back edges, and each ``if`` clause becomes a conditional filter node preserving source
evaluation order. Async comprehensions and nested comprehensions are flagged
conservatively as ``PARTIAL``.
"""

import ast
from collections import deque
from typing import Any, Dict, List, Literal, Optional, Tuple


ComprehensionNode = ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp


def _comp_kind(node: ComprehensionNode) -> Tuple[str, bool]:
    if isinstance(node, ast.ListComp):
        return "list_comp", False
    if isinstance(node, ast.SetComp):
        return "set_comp", False
    if isinstance(node, ast.DictComp):
        return "dict_comp", False
    return "generator_expr", True


def _safe_unparse(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return type(node).__name__


def _contains_nested_comp(expr: ast.AST) -> bool:
    return any(
        isinstance(child, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp))
        for child in ast.walk(expr)
    )


def _reachable_ids(entry_id: str, edges: List[Dict[str, str]]) -> set[str]:
    adj: Dict[str, List[str]] = {}
    for edge in edges:
        adj.setdefault(edge["source"], []).append(edge["target"])
    visited: set[str] = {entry_id}
    queue = deque([entry_id])
    while queue:
        curr = queue.popleft()
        for nxt in adj.get(curr, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return visited


def build_comprehension_cfg(
    node: ComprehensionNode,
    comp_index: int = 0,
) -> Dict[str, Any]:
    """Build an explicit control-flow representation for a comprehension expression."""
    kind, is_lazy = _comp_kind(node)
    prefix = f"comp_{comp_index}"
    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, str]] = []
    limitations: List[str] = []
    status: Literal["COMPLETE", "PARTIAL"] = "COMPLETE"
    counter = 0

    def add_node(node_kind: str, label: str, lineno: Optional[int], **extra: Any) -> str:
        nonlocal counter
        counter += 1
        nid = f"{prefix}_{node_kind}_{counter}"
        entry: Dict[str, Any] = {
            "id": nid,
            "kind": node_kind,
            "label": label,
            "lineno": lineno,
        }
        entry.update(extra)
        nodes.append(entry)
        return nid

    def add_edge(source: str, target: str, edge_type: str, label: str = "") -> None:
        edges.append({
            "source": source,
            "target": target,
            "type": edge_type,
            "label": label,
        })

    base_line = getattr(node, "lineno", None)
    entry_id = add_node(
        "comp_entry",
        f"{kind} ({'lazy' if is_lazy else 'eager'})",
        base_line,
        evaluation_mode="lazy" if is_lazy else "eager",
    )
    exit_id = add_node(
        "comp_exit",
        "yield generator object" if is_lazy else f"materialize {kind}",
        getattr(node, "end_lineno", base_line),
    )

    if isinstance(node, ast.DictComp):
        emit_expr = f"{_safe_unparse(node.key)}: {_safe_unparse(node.value)}"
        has_nested = _contains_nested_comp(node.key) or _contains_nested_comp(node.value)
    else:
        emit_expr = _safe_unparse(node.elt)
        has_nested = _contains_nested_comp(node.elt)

    if has_nested:
        status = "PARTIAL"
        limitations.append("Nested comprehension inside element expression is summarized conservatively")

    gen_headers: List[str] = []
    prev_entry = entry_id

    for gen_idx, gen in enumerate(node.generators):
        is_async = bool(getattr(gen, "is_async", 0))
        if is_async:
            status = "PARTIAL"
            limitations.append("Async comprehension suspension and cardinality are modeled conservatively")
        if _contains_nested_comp(gen.iter):
            status = "PARTIAL"
            limitations.append("Nested comprehension inside generator iterable is summarized conservatively")

        iter_label = (
            f"{'async ' if is_async else ''}for {_safe_unparse(gen.target)} in {_safe_unparse(gen.iter)}"
        )
        header_id = add_node(
            "comp_iter",
            iter_label,
            getattr(gen.iter, "lineno", base_line),
            generator_index=gen_idx,
            target=_safe_unparse(gen.target),
            iterable=_safe_unparse(gen.iter),
            is_async=is_async,
        )
        gen_headers.append(header_id)

        if gen_idx == 0:
            add_edge(prev_entry, header_id, "fallthrough", "enter")
            add_edge(header_id, exit_id, "loop_exit", "exhausted")
        else:
            add_edge(prev_entry, header_id, "loop_body", "next_item")
            add_edge(header_id, gen_headers[gen_idx - 1], "loop_back", "exhausted")

        curr_from = header_id
        for if_idx, cond in enumerate(gen.ifs):
            if _contains_nested_comp(cond):
                status = "PARTIAL"
                limitations.append("Nested comprehension inside filter condition is summarized conservatively")
            filter_id = add_node(
                "comp_filter",
                f"if {_safe_unparse(cond)}",
                getattr(cond, "lineno", base_line),
                generator_index=gen_idx,
                filter_index=if_idx,
                condition=_safe_unparse(cond),
            )
            add_edge(curr_from, filter_id, "loop_body" if curr_from == header_id else "true_branch", "next_item" if curr_from == header_id else "true")
            add_edge(filter_id, header_id, "false_branch", "skip")
            curr_from = filter_id

        prev_entry = curr_from

    emit_id = add_node(
        "comp_emit",
        f"yield {emit_expr}" if is_lazy else f"emit {emit_expr}",
        base_line,
        expression=emit_expr,
    )
    add_edge(
        prev_entry,
        emit_id,
        "loop_body" if prev_entry == gen_headers[-1] else "true_branch",
        "next_item" if prev_entry == gen_headers[-1] else "true",
    )
    add_edge(emit_id, gen_headers[-1], "loop_back", "continue")

    reachable = _reachable_ids(entry_id, edges)
    node_ids = {n["id"] for n in nodes}
    cyclomatic = len(edges) - len(nodes) + 2

    return {
        "id": prefix,
        "kind": kind,
        "evaluation_mode": "lazy" if is_lazy else "eager",
        "is_lazy": is_lazy,
        "status": status,
        "lineno": base_line,
        "entry_id": entry_id,
        "exit_id": exit_id,
        "generator_count": len(node.generators),
        "filter_count": sum(len(g.ifs) for g in node.generators),
        "nodes": nodes,
        "edges": edges,
        "all_nodes_reachable": reachable == node_ids,
        "cyclomatic_complexity": cyclomatic,
        "limitations": limitations,
    }

"""Conservative, zero-execution cross-module constant resolution."""

from __future__ import annotations

import ast
from typing import Any

_UNRESOLVED = object()


def _eval_literal_expr(node: ast.AST) -> Any:
    """Evaluate a strictly bounded immutable literal expression without execution."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float, str, bool)) or node.value is None:
            return node.value
        return _UNRESOLVED

    if isinstance(node, ast.UnaryOp):
        operand = _eval_literal_expr(node.operand)
        if operand is _UNRESOLVED:
            return _UNRESOLVED
        if isinstance(node.op, ast.USub) and isinstance(operand, (int, float)) and not isinstance(operand, bool):
            return -operand
        if isinstance(node.op, ast.UAdd) and isinstance(operand, (int, float)) and not isinstance(operand, bool):
            return +operand
        if isinstance(node.op, ast.Not):
            return not operand
        return _UNRESOLVED

    if isinstance(node, ast.BinOp):
        left = _eval_literal_expr(node.left)
        right = _eval_literal_expr(node.right)
        if left is _UNRESOLVED or right is _UNRESOLVED:
            return _UNRESOLVED
        if isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool) and not isinstance(right, bool):
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.FloorDiv) and right != 0:
                return left // right
            if isinstance(node.op, ast.Mod) and right != 0:
                return left % right
        return _UNRESOLVED

    if isinstance(node, ast.Tuple):
        items = []
        for elt in node.elts:
            val = _eval_literal_expr(elt)
            if val is _UNRESOLVED:
                return _UNRESOLVED
            items.append(val)
        return tuple(items)

    return _UNRESOLVED


def _collect_assigned_names(node: ast.AST, out: set[str]) -> None:
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
            out.add(child.id)


def extract_module_constants(tree: ast.AST) -> dict[str, Any]:
    """Extract unambiguous, non-rebound module-level immutable constants."""
    if not isinstance(tree, ast.Module):
        return {}

    bindings: dict[str, Any] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                _collect_assigned_names(stmt, set())
                for t in stmt.targets:
                    names: set[str] = set()
                    _collect_assigned_names(t, names)
                    for n in names:
                        bindings[n] = _UNRESOLVED
                continue
            name = stmt.targets[0].id
            if name in bindings:
                bindings[name] = _UNRESOLVED
            else:
                bindings[name] = _eval_literal_expr(stmt.value)
        elif isinstance(stmt, ast.AnnAssign):
            if not isinstance(stmt.target, ast.Name):
                continue
            name = stmt.target.id
            if name in bindings or stmt.value is None:
                bindings[name] = _UNRESOLVED
            else:
                bindings[name] = _eval_literal_expr(stmt.value)
        else:
            nested_names: set[str] = set()
            _collect_assigned_names(stmt, nested_names)
            for n in nested_names:
                bindings[n] = _UNRESOLVED

    return {k: v for k, v in bindings.items() if v is not _UNRESOLVED}


def resolve_cross_module_constants(
    module_trees: dict[str, tuple[ast.AST, bool]],
    resolve_relative_fn: Any,
) -> dict[str, dict[str, Any]]:
    """Resolve imported literal constants across local project modules.

    Args:
        module_trees: Mapping of module_name -> (ast.AST, is_package).
        resolve_relative_fn: Callable(current_module, is_package, target_module, level) -> Optional[str].

    Returns:
        Mapping of module_name -> {local_name: constant_value} for proven imported constants.
    """
    own_constants: dict[str, dict[str, Any]] = {
        mod: extract_module_constants(tree)
        for mod, (tree, _) in module_trees.items()
    }

    # Collect explicit ImportFrom bindings: mod -> {local_name: (target_mod, orig_name)}
    from_imports: dict[str, dict[str, tuple[str, str] | None]] = {}
    for mod, (tree, is_pkg) in module_trees.items():
        if not isinstance(tree, ast.Module):
            continue
        mod_imports: dict[str, tuple[str, str] | None] = {}
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom):
                target_mod = resolve_relative_fn(mod, is_pkg, stmt.module, stmt.level)
                for alias in stmt.names:
                    if alias.name == "*":
                        continue
                    local_name = alias.asname or alias.name
                    if local_name in mod_imports or local_name in own_constants.get(mod, {}):
                        mod_imports[local_name] = None  # shadowed or ambiguous
                    elif target_mod and target_mod in module_trees:
                        mod_imports[local_name] = (target_mod, alias.name)
                    else:
                        mod_imports[local_name] = None
        from_imports[mod] = mod_imports

    def _resolve_symbol(mod: str, name: str, visiting: set[tuple[str, str]]) -> Any:
        if (mod, name) in visiting:
            return _UNRESOLVED
        if name in own_constants.get(mod, {}):
            return own_constants[mod][name]
        imp = from_imports.get(mod, {}).get(name)
        if imp is None:
            return _UNRESOLVED
        target_mod, orig_name = imp
        visiting.add((mod, name))
        res = _resolve_symbol(target_mod, orig_name, visiting)
        visiting.remove((mod, name))
        return res

    resolved: dict[str, dict[str, Any]] = {}
    for mod, imps in from_imports.items():
        mod_resolved: dict[str, Any] = {}
        for local_name in imps:
            val = _resolve_symbol(mod, local_name, set())
            if val is not _UNRESOLVED:
                mod_resolved[local_name] = val
        resolved[mod] = mod_resolved
    return resolved

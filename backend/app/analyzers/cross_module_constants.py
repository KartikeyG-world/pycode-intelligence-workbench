"""Conservative, zero-execution cross-module constant resolution."""

from __future__ import annotations

import ast
from typing import Any, Callable, Optional

from app.analyzers.function_index import (
    annotations_evaluated_eagerly,
    bound_names,
    iter_binding_nodes,
    iter_scope_nodes,
)

UNRESOLVED = object()
_UNRESOLVED = UNRESOLVED
_DYNAMIC_NAMESPACE_EXEC_NAMES = frozenset({"exec", "eval"})
_DICT_MUTATING_METHODS = frozenset({"update", "setdefault", "pop", "popitem", "clear"})


def _eval_literal_expr(
    node: ast.AST,
    env: Optional[dict[str, Any]] = None,
) -> Any:
    """Evaluate a strictly bounded immutable literal expression without execution."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float, str, bytes, bool)) or node.value is None:
            return node.value
        return _UNRESOLVED

    if isinstance(node, ast.Name) and env is not None:
        return env.get(node.id, _UNRESOLVED)

    if isinstance(node, ast.UnaryOp):
        operand = _eval_literal_expr(node.operand, env)
        if operand is _UNRESOLVED:
            return _UNRESOLVED
        if (
            isinstance(node.op, ast.USub)
            and isinstance(operand, (int, float))
            and not isinstance(operand, bool)
        ):
            return -operand
        if (
            isinstance(node.op, ast.UAdd)
            and isinstance(operand, (int, float))
            and not isinstance(operand, bool)
        ):
            return +operand
        if isinstance(node.op, ast.Not):
            return not operand
        return _UNRESOLVED

    if isinstance(node, ast.BinOp):
        left = _eval_literal_expr(node.left, env)
        right = _eval_literal_expr(node.right, env)
        if left is _UNRESOLVED or right is _UNRESOLVED:
            return _UNRESOLVED
        if (
            isinstance(left, (int, float))
            and isinstance(right, (int, float))
            and not isinstance(left, bool)
            and not isinstance(right, bool)
        ):
            if isinstance(node.op, ast.Add):
                result = left + right
            elif isinstance(node.op, ast.Sub):
                result = left - right
            elif isinstance(node.op, ast.Mult):
                result = left * right
            elif isinstance(node.op, ast.FloorDiv) and right != 0:
                result = left // right
            elif isinstance(node.op, ast.Mod) and right != 0:
                result = left % right
            else:
                return _UNRESOLVED
            if isinstance(result, int) and result.bit_length() > 256:
                return _UNRESOLVED
            return result
        return _UNRESOLVED

    if isinstance(node, ast.Tuple):
        items = []
        for elt in node.elts:
            if isinstance(elt, ast.Starred):
                return _UNRESOLVED
            val = _eval_literal_expr(elt, env)
            if val is _UNRESOLVED:
                return _UNRESOLVED
            items.append(val)
        return tuple(items)

    return _UNRESOLVED


def _iter_target_names(target: ast.AST) -> list[str]:
    names: list[str] = []
    if isinstance(target, ast.Name):
        names.append(target.id)
    elif isinstance(target, ast.Starred):
        names.extend(_iter_target_names(target.value))
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.extend(_iter_target_names(elt))
    return names


def _walrus_names(node: ast.AST) -> set[str]:
    return {
        sub.target.id
        for sub in ast.walk(node)
        if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name)
    }


def _has_module_namespace_tampering(tree: ast.Module) -> bool:
    """True when reflection/exec may mutate module globals outside lexical bindings."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _DYNAMIC_NAMESPACE_EXEC_NAMES:
                return True
            if (
                isinstance(node.func, ast.Name)
                and node.func.id in ("setattr", "delattr")
                and node.args
                and isinstance(node.args[0], ast.Call)
                and isinstance(node.args[0].func, ast.Name)
                and node.args[0].func.id in ("globals", "vars")
            ):
                return True
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in _DICT_MUTATING_METHODS
                and isinstance(node.func.value, ast.Call)
                and isinstance(node.func.value.func, ast.Name)
                and node.func.value.func.id in ("globals", "vars")
            ):
                return True
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if (
                isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id in ("globals", "vars")
            ):
                return True
            if (
                isinstance(node.value, ast.Attribute)
                and node.value.attr == "__dict__"
                and isinstance(node.value.value, ast.Subscript)
            ):
                return True
        elif isinstance(node, ast.Name) and node.id == "__builtins__" and isinstance(node.ctx, (ast.Store, ast.Del)):
            return True
    return False


def _collect_global_rebound_names(tree: ast.Module) -> set[str]:
    """Names targeted by `global` declarations inside nested scopes that bind them."""
    tainted: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        declared_globals: set[str] = set()
        bound_in_scope: set[str] = set()
        for child in iter_binding_nodes(node.body, eager_annotations=True):
            if isinstance(child, ast.Global):
                declared_globals.update(child.names)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound_in_scope.add(child.name)
            else:
                bound_in_scope.update(bound_names(child))
        tainted.update(declared_globals & bound_in_scope)
    return tainted


def _analyze_module_bindings(
    tree: ast.Module,
    module_name: str = "",
    is_package: bool = False,
    resolve_relative_fn: Optional[Callable[[str, bool, Optional[str], int], Optional[str]]] = None,
    known_modules: Optional[set[str]] = None,
) -> tuple[dict[str, Any], dict[str, int], dict[str, Optional[tuple[str, str, int]]], list[tuple[str, int]]]:
    """Track module-level constant definitions and ImportFrom bindings in source order."""
    if _has_module_namespace_tampering(tree):
        return {}, {}, {}, []

    eager = annotations_evaluated_eagerly(tree)
    own_bindings: dict[str, Any] = {}
    own_exprs: dict[str, ast.expr] = {}
    own_order: list[str] = []
    tainted_names: set[str] = set()
    own_def_lines: dict[str, int] = {}
    import_bindings: dict[str, Optional[tuple[str, str, int]]] = {}
    local_import_lines: list[tuple[str, int]] = []
    wildcard_in_loop = False

    def taint_name(name: str) -> None:
        tainted_names.add(name)
        own_bindings[name] = _UNRESOLVED
        import_bindings[name] = None

    def invalidate_prior_bindings() -> None:
        for k in list(own_bindings):
            tainted_names.add(k)
            own_bindings[k] = _UNRESOLVED
        for k in list(import_bindings):
            import_bindings[k] = None

    for stmt in tree.body:
        lineno = getattr(stmt, "lineno", 1)

        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                local_name = alias.asname or alias.name.split(".")[0]
                taint_name(local_name)
                if known_modules is not None:
                    if alias.name in known_modules:
                        local_import_lines.append((alias.name, lineno))
                    root_pkg = alias.name.split(".")[0]
                    if root_pkg in known_modules and alias.asname is None:
                        local_import_lines.append((root_pkg, lineno))

        elif isinstance(stmt, ast.ImportFrom):
            target_mod = (
                resolve_relative_fn(module_name, is_package, stmt.module, stmt.level)
                if resolve_relative_fn is not None
                else None
            )
            if target_mod and known_modules is not None and target_mod in known_modules:
                local_import_lines.append((target_mod, lineno))
            for alias in stmt.names:
                if alias.name == "*":
                    invalidate_prior_bindings()
                    continue
                local_name = alias.asname or alias.name
                if local_name in own_bindings or local_name in import_bindings:
                    taint_name(local_name)
                else:
                    own_bindings[local_name] = _UNRESOLVED
                    if target_mod and (known_modules is None or target_mod in known_modules):
                        import_bindings[local_name] = (target_mod, alias.name, lineno)
                    else:
                        import_bindings[local_name] = None

        elif isinstance(stmt, ast.Assign):
            for w in _walrus_names(stmt.value):
                taint_name(w)
            if len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                name = stmt.targets[0].id
                if name in own_bindings or name in import_bindings:
                    taint_name(name)
                else:
                    own_bindings[name] = _UNRESOLVED
                    own_exprs[name] = stmt.value
                    own_order.append(name)
                    own_def_lines[name] = lineno
                    import_bindings[name] = None
            else:
                for t in stmt.targets:
                    for n in _iter_target_names(t):
                        taint_name(n)

        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                for w in _walrus_names(stmt.value):
                    taint_name(w)
            if eager:
                for w in _walrus_names(stmt.annotation):
                    taint_name(w)
            if isinstance(stmt.target, ast.Name):
                name = stmt.target.id
                if stmt.value is None or name in own_bindings or name in import_bindings:
                    taint_name(name)
                else:
                    own_bindings[name] = _UNRESOLVED
                    own_exprs[name] = stmt.value
                    own_order.append(name)
                    own_def_lines[name] = lineno
                    import_bindings[name] = None
            else:
                for n in _iter_target_names(stmt.target):
                    taint_name(n)

        elif isinstance(stmt, ast.AugAssign):
            for w in _walrus_names(stmt.value):
                taint_name(w)
            for n in _iter_target_names(stmt.target):
                taint_name(n)

        elif isinstance(stmt, ast.Delete):
            for t in stmt.targets:
                for n in _iter_target_names(t):
                    taint_name(n)

        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            taint_name(stmt.name)
            for sub in iter_binding_nodes([stmt], eager_annotations=eager):
                for n in bound_names(sub):
                    taint_name(n)

        else:
            in_loop = isinstance(stmt, (ast.For, ast.AsyncFor, ast.While))
            for sub in iter_binding_nodes([stmt], eager_annotations=eager):
                sub_line = getattr(sub, "lineno", lineno)
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    taint_name(sub.name)
                elif isinstance(sub, ast.ImportFrom):
                    if any(a.name == "*" for a in sub.names):
                        invalidate_prior_bindings()
                        if in_loop:
                            wildcard_in_loop = True
                    target_mod = (
                        resolve_relative_fn(module_name, is_package, sub.module, sub.level)
                        if resolve_relative_fn is not None
                        else None
                    )
                    if target_mod and known_modules is not None and target_mod in known_modules:
                        local_import_lines.append((target_mod, sub_line))
                elif isinstance(sub, ast.Import) and known_modules is not None:
                    for alias in sub.names:
                        if alias.name in known_modules:
                            local_import_lines.append((alias.name, sub_line))
                        root_pkg = alias.name.split(".")[0]
                        if root_pkg in known_modules and alias.asname is None:
                            local_import_lines.append((root_pkg, sub_line))
                for n in bound_names(sub):
                    taint_name(n)

    if wildcard_in_loop:
        invalidate_prior_bindings()

    for tainted in _collect_global_rebound_names(tree):
        taint_name(tainted)

    resolved_local: dict[str, Any] = {}
    for name in own_order:
        if name in tainted_names:
            continue
        val = _eval_literal_expr(own_exprs[name], resolved_local)
        if val is not _UNRESOLVED:
            resolved_local[name] = val

    return resolved_local, own_def_lines, import_bindings, local_import_lines


def extract_module_constants(tree: ast.AST) -> dict[str, Any]:
    """Extract unambiguous, non-rebound module-level immutable constants."""
    if not isinstance(tree, ast.Module):
        return {}
    own_constants, _, _, _ = _analyze_module_bindings(tree)
    return own_constants


def _collect_external_module_mutations(
    module_trees: dict[str, tuple[ast.AST, bool]],
    resolve_relative_fn: Any,
) -> tuple[dict[str, set[str]], set[str]]:
    """Detect mutations like `mod.CONST = ...` or `setattr(mod, 'CONST', ...)` across modules."""
    mutated_attrs: dict[str, set[str]] = {}
    mutated_whole_modules: set[str] = set()
    known_modules = set(module_trees)

    for mod, (tree, is_pkg) in module_trees.items():
        if not isinstance(tree, ast.Module):
            continue
        # Map simple top-level module aliases in `mod` -> target_mod
        mod_aliases: dict[str, Optional[str]] = {}
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    local_name = alias.asname or alias.name.split(".")[0]
                    target = alias.name if alias.asname else alias.name.split(".")[0]
                    if local_name in mod_aliases:
                        mod_aliases[local_name] = None
                    elif target in known_modules:
                        mod_aliases[local_name] = target
                    else:
                        mod_aliases[local_name] = None
            elif isinstance(stmt, ast.ImportFrom):
                base_mod = resolve_relative_fn(mod, is_pkg, stmt.module, stmt.level)
                for alias in stmt.names:
                    if alias.name == "*":
                        continue
                    local_name = alias.asname or alias.name
                    sub_mod = f"{base_mod}.{alias.name}" if base_mod else None
                    if local_name in mod_aliases:
                        mod_aliases[local_name] = None
                    elif sub_mod and sub_mod in known_modules:
                        mod_aliases[local_name] = sub_mod
                    else:
                        mod_aliases[local_name] = None

        for node in ast.walk(tree):
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            elif isinstance(node, ast.Delete):
                targets = list(node.targets)
            for target in targets:
                if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
                    target_mod = mod_aliases.get(target.value.id)
                    if target_mod:
                        mutated_attrs.setdefault(target_mod, set()).add(target.attr)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("setattr", "delattr")
                and node.args
                and isinstance(node.args[0], ast.Name)
            ):
                target_mod = mod_aliases.get(node.args[0].id)
                if target_mod:
                    attr_node = node.args[1] if len(node.args) > 1 else None
                    if isinstance(attr_node, ast.Constant) and isinstance(attr_node.value, str):
                        mutated_attrs.setdefault(target_mod, set()).add(attr_node.value)
                    else:
                        mutated_whole_modules.add(target_mod)
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.ctx, (ast.Store, ast.Del))
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "__dict__"
                and isinstance(node.value.value, ast.Name)
            ):
                target_mod = mod_aliases.get(node.value.value.id)
                if target_mod:
                    if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                        mutated_attrs.setdefault(target_mod, set()).add(node.slice.value)
                    else:
                        mutated_whole_modules.add(target_mod)

    return mutated_attrs, mutated_whole_modules


def _cyclic_module_sccs(import_adj: dict[str, set[str]]) -> dict[str, set[str]]:
    """Return mapping of module -> cyclic SCC members for modules in import cycles."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    scc_members: dict[str, set[str]] = {}

    for root in sorted(import_adj):
        if root in indices:
            continue
        work: list[tuple[str, Any]] = []

        def start(v: str) -> tuple[str, Any]:
            nonlocal index_counter
            indices[v] = index_counter
            lowlink[v] = index_counter
            index_counter += 1
            stack.append(v)
            on_stack.add(v)
            return v, iter(sorted(import_adj.get(v, ())))

        work.append(start(root))
        while work:
            v, neighbors = work[-1]
            descended = False
            for w in neighbors:
                if w not in indices:
                    work.append(start(w))
                    descended = True
                    break
                if w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            if descended:
                continue
            work.pop()
            if lowlink[v] == indices[v]:
                scc: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack.remove(w)
                    scc.append(w)
                    if w == v:
                        break
                if len(scc) > 1 or (len(scc) == 1 and scc[0] in import_adj.get(scc[0], ())):
                    scc_set = set(scc)
                    for m in scc:
                        scc_members[m] = scc_set
            if work:
                parent = work[-1][0]
                lowlink[parent] = min(lowlink[parent], lowlink[v])

    return scc_members


def resolve_cross_module_constant_bindings(
    module_trees: dict[str, tuple[ast.AST, bool]],
    resolve_relative_fn: Any,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, tuple[str, str, int]]]]:
    """Resolve imported literal constants and their source provenance across local modules."""
    known_modules = set(module_trees)
    own_constants: dict[str, dict[str, Any]] = {}
    own_def_lines: dict[str, dict[str, int]] = {}
    from_imports: dict[str, dict[str, Optional[tuple[str, str, int]]]] = {}
    local_import_lines: dict[str, list[tuple[str, int]]] = {}
    import_adj: dict[str, set[str]] = {mod: set() for mod in module_trees}

    for mod, (tree, is_pkg) in module_trees.items():
        if not isinstance(tree, ast.Module):
            own_constants[mod] = {}
            own_def_lines[mod] = {}
            from_imports[mod] = {}
            local_import_lines[mod] = []
            continue
        consts, def_lines, imps, imp_lines = _analyze_module_bindings(
            tree,
            module_name=mod,
            is_package=is_pkg,
            resolve_relative_fn=resolve_relative_fn,
            known_modules=known_modules,
        )
        own_constants[mod] = consts
        own_def_lines[mod] = def_lines
        from_imports[mod] = imps
        local_import_lines[mod] = imp_lines
        for target_mod, _ in imp_lines:
            if target_mod in known_modules:
                import_adj[mod].add(target_mod)

    mutated_attrs, mutated_whole_modules = _collect_external_module_mutations(
        module_trees, resolve_relative_fn
    )
    for bad_mod in mutated_whole_modules:
        own_constants[bad_mod] = {}
    for target_mod, attrs in mutated_attrs.items():
        consts = own_constants.get(target_mod)
        if consts:
            for attr in attrs:
                consts.pop(attr, None)

    cyclic_sccs = _cyclic_module_sccs(import_adj)

    def _has_prior_cyclic_import(src_mod: str, target_mod: str, def_line: int) -> bool:
        cycle = cyclic_sccs.get(target_mod)
        if not cycle or src_mod not in cycle:
            return False
        return any(
            imp_target in cycle and imp_line <= def_line
            for imp_target, imp_line in local_import_lines.get(target_mod, ())
        )

    def _resolve_symbol(
        mod: str, name: str, visiting: set[tuple[str, str]]
    ) -> tuple[Any, Optional[tuple[str, str]]]:
        if (mod, name) in visiting:
            return _UNRESOLVED, None
        if name in own_constants.get(mod, {}):
            return own_constants[mod][name], (mod, name)
        imp = from_imports.get(mod, {}).get(name)
        if imp is None:
            return _UNRESOLVED, None
        target_mod, orig_name, _ = imp
        if target_mod in mutated_whole_modules or orig_name in mutated_attrs.get(target_mod, ()):
            return _UNRESOLVED, None

        visiting.add((mod, name))
        val, origin = _resolve_symbol(target_mod, orig_name, visiting)
        visiting.remove((mod, name))
        if val is _UNRESOLVED or origin is None:
            return _UNRESOLVED, None

        origin_mod, origin_name = origin
        if origin_mod == target_mod:
            def_line = own_def_lines.get(target_mod, {}).get(origin_name, 0)
            if _has_prior_cyclic_import(mod, target_mod, def_line):
                return _UNRESOLVED, None
        else:
            reexport_imp = from_imports.get(target_mod, {}).get(orig_name)
            reexport_line = reexport_imp[2] if reexport_imp is not None else 0
            if _has_prior_cyclic_import(mod, target_mod, reexport_line):
                return _UNRESOLVED, None

        return val, origin

    resolved_values: dict[str, dict[str, Any]] = {}
    resolved_origins: dict[str, dict[str, tuple[str, str, int]]] = {}
    for mod, imps in from_imports.items():
        mod_resolved: dict[str, Any] = {}
        mod_origins: dict[str, tuple[str, str, int]] = {}
        for local_name, imp in imps.items():
            if imp is None:
                continue
            val, origin = _resolve_symbol(mod, local_name, set())
            if val is not _UNRESOLVED and origin is not None:
                mod_resolved[local_name] = val
                mod_origins[local_name] = (origin[0], origin[1], imp[2])
        resolved_values[mod] = mod_resolved
        resolved_origins[mod] = mod_origins
    return resolved_values, resolved_origins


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
    resolved_values, _ = resolve_cross_module_constant_bindings(
        module_trees, resolve_relative_fn
    )
    return resolved_values


def _comp_target_names(target: ast.AST) -> set[str]:
    return {
        n.id for n in ast.walk(target)
        if isinstance(n, ast.Name)
    }


def _scope_bound_names(statements: list[ast.stmt], eager_annotations: bool) -> set[str]:
    shadowed: set[str] = set()
    for node in iter_binding_nodes(statements, eager_annotations=eager_annotations):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            shadowed.add(node.name)
        else:
            shadowed.update(bound_names(node))
    return shadowed


def _fn_param_names(args: ast.arguments) -> set[str]:
    names = {a.arg for a in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs)}
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


class ScopedConstantEnv:
    """Scope-aware lookup for proven module-level imported constants without mutating the AST."""

    def __init__(self, tree: ast.AST, module_constants: dict[str, Any]) -> None:
        self.module_constants = dict(module_constants)
        self._name_values: dict[int, Any] = {}
        if isinstance(tree, ast.Module) and self.module_constants:
            self._index_module(tree)

    def _index_module(self, tree: ast.Module) -> None:
        eager = annotations_evaluated_eagerly(tree)
        base_visible = dict(self.module_constants)
        stack: list[tuple[ast.AST, dict[str, Any], dict[str, Any]]] = [
            (stmt, base_visible, base_visible) for stmt in tree.body
        ]
        while stack:
            node, visible, nonclass_visible = stack.pop()
            if not visible and not nonclass_visible:
                continue

            if isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load) and node.id in visible:
                    self._name_values[id(node)] = visible[node.id]
                continue

            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # Definition-time expressions evaluate in enclosing scope.
                for child in (
                    list(node.decorator_list)
                    + list(node.args.defaults)
                    + [d for d in node.args.kw_defaults if d is not None]
                ):
                    stack.append((child, visible, nonclass_visible))

                type_param_names = {p.name for p in getattr(node, "type_params", ())}
                ann_visible = (
                    {k: v for k, v in visible.items() if k not in type_param_names}
                    if type_param_names
                    else visible
                )
                ann_nonclass = (
                    {k: v for k, v in nonclass_visible.items() if k not in type_param_names}
                    if type_param_names
                    else nonclass_visible
                )
                params = list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs)
                for p in (node.args.vararg, node.args.kwarg):
                    if p is not None:
                        params.append(p)
                for p in params:
                    if p.annotation is not None:
                        stack.append((p.annotation, ann_visible, ann_nonclass))
                if node.returns is not None:
                    stack.append((node.returns, ann_visible, ann_nonclass))

                shadowed = (
                    _fn_param_names(node.args)
                    | type_param_names
                    | _scope_bound_names(node.body, eager)
                )
                fn_visible = {
                    k: v for k, v in nonclass_visible.items() if k not in shadowed
                }
                for stmt in node.body:
                    stack.append((stmt, fn_visible, fn_visible))
                continue

            if isinstance(node, ast.ClassDef):
                for dec in node.decorator_list:
                    stack.append((dec, visible, nonclass_visible))
                type_param_names = {p.name for p in getattr(node, "type_params", ())}
                hdr_visible = (
                    {k: v for k, v in visible.items() if k not in type_param_names}
                    if type_param_names
                    else visible
                )
                hdr_nonclass = (
                    {k: v for k, v in nonclass_visible.items() if k not in type_param_names}
                    if type_param_names
                    else nonclass_visible
                )
                for base in node.bases:
                    stack.append((base, hdr_visible, hdr_nonclass))
                for kw in node.keywords:
                    stack.append((kw.value, hdr_visible, hdr_nonclass))

                cls_shadowed = type_param_names | _scope_bound_names(node.body, eager)
                cls_visible = {
                    k: v for k, v in visible.items() if k not in cls_shadowed
                }
                for stmt in node.body:
                    stack.append((stmt, cls_visible, nonclass_visible))
                continue

            if isinstance(node, ast.Lambda):
                for child in list(node.args.defaults) + [
                    d for d in node.args.kw_defaults if d is not None
                ]:
                    stack.append((child, visible, nonclass_visible))
                lam_shadowed = _fn_param_names(node.args) | {
                    sub.target.id
                    for sub in iter_scope_nodes([node.body])
                    if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name)
                }
                lam_visible = {k: v for k, v in visible.items() if k not in lam_shadowed}
                stack.append((node.body, lam_visible, nonclass_visible))
                continue

            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                comp_visible = dict(visible)
                for gen in node.generators:
                    stack.append((gen.iter, comp_visible, nonclass_visible))
                    target_names = _comp_target_names(gen.target)
                    if target_names:
                        comp_visible = {
                            k: v for k, v in comp_visible.items() if k not in target_names
                        }
                    for if_expr in gen.ifs:
                        stack.append((if_expr, comp_visible, nonclass_visible))
                if isinstance(node, ast.DictComp):
                    stack.append((node.key, comp_visible, nonclass_visible))
                    stack.append((node.value, comp_visible, nonclass_visible))
                else:
                    stack.append((node.elt, comp_visible, nonclass_visible))
                continue

            for child in ast.iter_child_nodes(node):
                stack.append((child, visible, nonclass_visible))

    def resolve_name(self, node: ast.AST) -> Any:
        """Return the resolved constant value for `node` if it is a proven unshadowed Name."""
        if isinstance(node, ast.Name):
            return self._name_values.get(id(node), _UNRESOLVED)
        return _UNRESOLVED

    def eval_expr(self, node: ast.AST) -> Any:
        """Evaluate a literal or proven constant expression without executing code."""
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float, str, bytes, bool)) or node.value is None:
                return node.value
            return _UNRESOLVED

        if isinstance(node, ast.Name):
            return self.resolve_name(node)

        if isinstance(node, ast.UnaryOp):
            operand = self.eval_expr(node.operand)
            if operand is _UNRESOLVED:
                return _UNRESOLVED
            if (
                isinstance(node.op, ast.USub)
                and isinstance(operand, (int, float))
                and not isinstance(operand, bool)
            ):
                return -operand
            if (
                isinstance(node.op, ast.UAdd)
                and isinstance(operand, (int, float))
                and not isinstance(operand, bool)
            ):
                return +operand
            if isinstance(node.op, ast.Not):
                return not operand
            return _UNRESOLVED

        if isinstance(node, ast.BinOp):
            left = self.eval_expr(node.left)
            right = self.eval_expr(node.right)
            if left is _UNRESOLVED or right is _UNRESOLVED:
                return _UNRESOLVED
            if (
                isinstance(left, (int, float))
                and isinstance(right, (int, float))
                and not isinstance(left, bool)
                and not isinstance(right, bool)
            ):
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
                if isinstance(elt, ast.Starred):
                    return _UNRESOLVED
                val = self.eval_expr(elt)
                if val is _UNRESOLVED:
                    return _UNRESOLVED
                items.append(val)
            return tuple(items)

        return _UNRESOLVED

    def eval_int(self, node: ast.AST) -> Optional[int]:
        """Return integer value (excluding bool) if `node` resolves to a proven int constant."""
        val = self.eval_expr(node)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        return None


def is_constant_bounded_single_range_call(
    callee_node: Optional[ast.AST],
    call_node: Optional[ast.Call],
    constant_env: Optional[ScopedConstantEnv] = None,
) -> bool:
    """True when `call_node` passes a proven integer constant to `def f(k): for _ in range(k): pass`."""
    if call_node is None or not isinstance(callee_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return False
    parameters = list(callee_node.args.posonlyargs) + list(callee_node.args.args)
    if (
        len(parameters) != 1
        or callee_node.args.vararg
        or callee_node.args.kwarg
        or callee_node.args.kwonlyargs
        or len(callee_node.body) != 1
        or not isinstance(callee_node.body[0], ast.For)
    ):
        return False

    parameter_name = parameters[0].arg
    loop = callee_node.body[0]
    argument: Optional[ast.expr] = None
    if len(call_node.args) == 1 and not call_node.keywords:
        argument = call_node.args[0]
    elif (
        not call_node.args
        and len(call_node.keywords) == 1
        and call_node.keywords[0].arg == parameter_name
    ):
        argument = call_node.keywords[0].value
    if argument is None:
        return False

    is_const_int = False
    if (
        isinstance(argument, ast.Constant)
        and isinstance(argument.value, int)
        and not isinstance(argument.value, bool)
    ):
        is_const_int = True
    elif constant_env is not None and constant_env.eval_int(argument) is not None:
        is_const_int = True

    if not is_const_int:
        return False

    return (
        isinstance(loop.iter, ast.Call)
        and isinstance(loop.iter.func, ast.Name)
        and loop.iter.func.id == "range"
        and len(loop.iter.args) == 1
        and not loop.iter.keywords
        and isinstance(loop.iter.args[0], ast.Name)
        and loop.iter.args[0].id == parameter_name
        and len(loop.body) == 1
        and isinstance(loop.body[0], ast.Pass)
        and not loop.orelse
    )

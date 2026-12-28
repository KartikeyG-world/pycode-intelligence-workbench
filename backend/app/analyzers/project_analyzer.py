"""Bounded, zero-execution multi-module static analyzer for local Python projects."""

import ast
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.call_graph import CallGraph, CallSite
from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.complexity_classes import ComplexityClass
from app.analyzers.function_index import FunctionIndex, bound_names, iter_binding_nodes
from app.analyzers.provenance import collect_analysis_provenance
from app.core.config import settings
from app.core.python_version import format_target_python_version, validate_target_python_version
from app.schemas.analysis import AnalyzeResponse, SyntaxErrorInfo
from app.schemas.multi_module import (
    MAX_PROJECT_AST_NODES,
    MAX_PROJECT_GRAPH_EDGES,
    CrossModuleCallEdge,
    ModuleAnalysisSummary,
    ProjectAnalyzeRequest,
    ProjectAnalyzeResponse,
    path_to_module_name,
)


@dataclass(frozen=True)
class _SymbolBinding:
    kind: str  # class, function, module, implicit_constructor or external
    module_name: Optional[str] = None
    func_id: Optional[str] = None
    qualified_name: Optional[str] = None


def _unique_bindings(body: List[ast.stmt]) -> Dict[str, Optional[ast.AST]]:
    """Only a single unconditional binding can prove a receiver or import."""
    direct = set(body)
    bindings: Dict[str, Optional[ast.AST]] = {}
    for node in iter_binding_nodes(body):
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            return {}
        names = bound_names(node)
        if isinstance(node, ast.comprehension):
            names = [item.id for item in ast.walk(node.target) if isinstance(item, ast.Name)]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [node.name]
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names = node.names
        for name in names:
            bindings[name] = node if node in direct and name not in bindings else None
    return bindings


@dataclass
class _ModuleRecord:
    path: str
    module_name: str
    is_package: bool
    tree: ast.AST
    ast_nodes: int
    index: FunctionIndex
    call_graph: CallGraph
    analysis: AnalyzeResponse
    imported_local_modules: Set[str] = field(default_factory=set)
    imported_external_modules: Set[str] = field(default_factory=set)
    unresolved_imports: List[Dict[str, Any]] = field(default_factory=list)
    resolved_import_lines: Set[int] = field(default_factory=set)
    symbol_bindings: Dict[str, _SymbolBinding] = field(default_factory=dict)
    bindings_by_scope: Dict[str, Dict[str, Optional[ast.AST]]] = field(default_factory=dict)
    proven_classes: Set[ast.ClassDef] = field(default_factory=set)
    implicit_constructors: List[CallSite] = field(default_factory=list)
    changed_attributes: Set[str] = field(default_factory=set)
    raw_from_exports: Dict[str, Tuple[str, str, int]] = field(default_factory=dict)


def _count_ast_nodes(tree: ast.AST) -> int:
    count = 0
    stack: List[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        count += 1
        stack.extend(ast.iter_child_nodes(node))
    return count


def _resolve_relative_module(
    current_module: str,
    is_package: bool,
    target_module: Optional[str],
    level: int,
) -> Optional[str]:
    """Resolve an ImportFrom module name and relative level to a dotted module name."""
    if level == 0:
        return target_module
    parts = current_module.split(".")
    pkg_parts = parts if is_package else parts[:-1]
    if level - 1 > len(pkg_parts):
        return None
    base = pkg_parts[: len(pkg_parts) - (level - 1)]
    if target_module:
        return ".".join([*base, target_module]) if base else target_module
    return ".".join(base) if base else None


def _dotted_call_parts(expr: ast.AST) -> Optional[List[str]]:
    parts: List[str] = []
    curr = expr
    while isinstance(curr, ast.Attribute):
        parts.append(curr.attr)
        curr = curr.value
    if isinstance(curr, ast.Name):
        parts.append(curr.id)
        parts.reverse()
        return parts
    return None


def _index_loops(loops: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Index nested LoopInfo dicts by loop_id and 'loop@lineno' for parent-chain lookup."""
    by_id: Dict[str, Dict[str, Any]] = {}
    stack: List[Dict[str, Any]] = list(loops)
    while stack:
        item = stack.pop()
        lid = item.get("loop_id")
        if isinstance(lid, str):
            by_id[lid] = item
        lineno = item.get("lineno")
        if isinstance(lineno, int):
            by_id.setdefault(f"loop@{lineno}", item)
        children = item.get("children")
        if isinstance(children, list):
            stack.extend(children)
    return by_id


def _proven_enclosing_loop_factor(
    loop_index: Dict[str, Dict[str, Any]],
    enclosing_loop_id: Optional[str],
) -> Tuple[ComplexityClass, bool]:
    """Compute the proven iteration multiplier along the enclosing loop's parent chain.

    Returns ``(factor, is_proven)``. Never infers polynomial complexity from nesting
    depth alone; unknown/unsupported loop bounds return ``is_proven=False``.
    """
    if not enclosing_loop_id or enclosing_loop_id not in loop_index:
        return ComplexityClass.constant(), False

    factor = ComplexityClass.constant()
    visited: Set[str] = set()
    curr_id: Optional[str] = enclosing_loop_id

    while curr_id is not None:
        if curr_id in visited or curr_id not in loop_index:
            return ComplexityClass.constant(), False
        visited.add(curr_id)
        loop_dict = loop_index[curr_id]
        raw_comp = str(loop_dict.get("complexity_class") or "")
        if not raw_comp or raw_comp.startswith(("Unknown", "Unsupported")):
            return ComplexityClass.constant(), False
        loop_cls = ComplexityClass.from_big_o(raw_comp)
        if loop_cls.category in ("unknown", "unsupported"):
            return ComplexityClass.constant(), False
        factor = ComplexityClass.multiply(factor, loop_cls)
        parent_id = loop_dict.get("parent_id")
        curr_id = parent_id if isinstance(parent_id, str) else None

    return factor, True


def _tarjan_cycles(nodes: List[str], adj: Dict[str, Set[str]]) -> List[List[str]]:
    """Return all cyclic SCCs (size > 1 or self-loop) in deterministic sorted order.

    Uses an explicit work stack rather than Python call-stack recursion so deep
    call chains within accepted project AST limits cannot hit RecursionError.
    """
    index_counter = 0
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    on_stack: Set[str] = set()
    stack: List[str] = []
    cycles: List[List[str]] = []

    def visit(v: str) -> Tuple[str, Iterator[str]]:
        nonlocal index_counter
        indices[v] = index_counter
        lowlink[v] = index_counter
        index_counter += 1
        stack.append(v)
        on_stack.add(v)
        return v, iter(sorted(adj.get(v, ())))

    for node in sorted(nodes):
        if node in indices:
            continue
        work: List[Tuple[str, Iterator[str]]] = [visit(node)]
        while work:
            v, neighbors = work[-1]
            descended = False
            for w in neighbors:
                if w not in indices:
                    work.append(visit(w))
                    descended = True
                    break
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            if descended:
                continue

            work.pop()
            if lowlink[v] == indices[v]:
                scc: List[str] = []
                while True:
                    w = stack.pop()
                    on_stack.remove(w)
                    scc.append(w)
                    if w == v:
                        break
                scc.sort()
                if len(scc) > 1 or (len(scc) == 1 and scc[0] in adj.get(scc[0], ())):
                    cycles.append(scc)
            if work:
                parent = work[-1][0]
                lowlink[parent] = min(lowlink[parent], lowlink[v])

    cycles.sort()
    return cycles


class ProjectAnalyzer:
    """Coordinates bounded, zero-execution static analysis across multiple local Python modules."""

    def __init__(self) -> None:
        self.parser = SafeASTParser()
        self.complexity_analyzer = ComplexityAnalyzer()

    def _top_level_function(self, mod: _ModuleRecord, symbol_name: str) -> Optional[Tuple[str, str]]:
        """Return (func_id, qualified_name) for an unambiguous top-level function in mod."""
        matches = [
            (fid, finfo.qualified_name)
            for fid, finfo in mod.index.functions.items()
            if finfo.qualified_name == symbol_name and fid != "<module>"
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def _collect_module_imports(
        self,
        mod: _ModuleRecord,
        local_modules: Dict[str, _ModuleRecord],
    ) -> None:
        """Populate local/external imports and symbol bindings in lexical module order."""
        if not isinstance(mod.tree, ast.Module):
            return

        mod.bindings_by_scope["<module>"] = _unique_bindings(mod.tree.body)
        for node in ast.walk(mod.tree):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                mod.changed_attributes.add(node.attr)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"setattr", "delattr"}:
                attr = node.args[1] if len(node.args) > 1 else None
                mod.changed_attributes.add(attr.value if isinstance(attr, ast.Constant) and isinstance(attr.value, str) else "*")

        for stmt in mod.tree.body:
            lineno = getattr(stmt, "lineno", 1)
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    imported_name = alias.name
                    bound_name = alias.asname or imported_name.split(".")[0]
                    is_local = (
                        imported_name in local_modules
                        or any(m == imported_name or m.startswith(f"{imported_name}.") for m in local_modules)
                    )
                    if is_local:
                        if imported_name in local_modules:
                            mod.imported_local_modules.add(imported_name)
                        root_pkg = imported_name.split(".")[0]
                        if root_pkg in local_modules and alias.asname is None:
                            mod.imported_local_modules.add(root_pkg)
                        target_mod = imported_name if alias.asname else root_pkg
                        mod.symbol_bindings[bound_name] = _SymbolBinding(
                            kind="module",
                            module_name=target_mod,
                        )
                        mod.resolved_import_lines.add(lineno)
                    else:
                        mod.imported_external_modules.add(imported_name)
                        mod.symbol_bindings[bound_name] = _SymbolBinding(
                            kind="external",
                            module_name=imported_name,
                        )

            elif isinstance(stmt, ast.ImportFrom):
                resolved_mod = _resolve_relative_module(
                    mod.module_name,
                    mod.is_package,
                    stmt.module,
                    stmt.level,
                )
                if resolved_mod is None:
                    mod.unresolved_imports.append(
                        {
                            "module": stmt.module or "",
                            "level": stmt.level,
                            "line": lineno,
                            "reason": "relative_import_beyond_top_level",
                        }
                    )
                    continue

                if resolved_mod in local_modules:
                    mod.imported_local_modules.add(resolved_mod)
                    target_mod = local_modules[resolved_mod]
                    all_aliases_ok = True
                    for alias in stmt.names:
                        if alias.name == "*":
                            all_aliases_ok = False
                            mod.unresolved_imports.append(
                                {
                                    "module": resolved_mod,
                                    "symbol": "*",
                                    "line": lineno,
                                    "reason": "wildcard_import_ambiguous",
                                }
                            )
                            continue
                        bound_name = alias.asname or alias.name
                        fn_match = self._top_level_function(target_mod, alias.name)
                        if fn_match is not None:
                            func_id, qname = fn_match
                            mod.symbol_bindings[bound_name] = _SymbolBinding(
                                kind="function",
                                module_name=resolved_mod,
                                func_id=func_id,
                                qualified_name=qname,
                            )
                            continue
                        submod_name = f"{resolved_mod}.{alias.name}"
                        if submod_name in local_modules:
                            mod.imported_local_modules.add(submod_name)
                            mod.symbol_bindings[bound_name] = _SymbolBinding(
                                kind="module",
                                module_name=submod_name,
                            )
                            continue
                        mod.raw_from_exports[bound_name] = (resolved_mod, alias.name, lineno)
                    if all_aliases_ok:
                        mod.resolved_import_lines.add(lineno)
                else:
                    mod.imported_external_modules.add(resolved_mod)
                    for alias in stmt.names:
                        if alias.name != "*":
                            bound_name = alias.asname or alias.name
                            mod.symbol_bindings[bound_name] = _SymbolBinding(
                                kind="external",
                                module_name=f"{resolved_mod}.{alias.name}",
                            )

            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                mod.symbol_bindings.pop(stmt.name, None)
                mod.raw_from_exports.pop(stmt.name, None)
            elif isinstance(stmt, ast.Assign):
                for t in stmt.targets:
                    for n in ast.walk(t):
                        if isinstance(n, ast.Name):
                            mod.symbol_bindings.pop(n.id, None)
                            mod.raw_from_exports.pop(n.id, None)
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                mod.symbol_bindings.pop(stmt.target.id, None)
                mod.raw_from_exports.pop(stmt.target.id, None)
            elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.Match)):
                for sub in ast.walk(stmt):
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        mod.symbol_bindings.pop(sub.name, None)
                        mod.raw_from_exports.pop(sub.name, None)
                    elif isinstance(sub, ast.Import):
                        for alias in sub.names:
                            bound = alias.asname or alias.name.split(".")[0]
                            mod.symbol_bindings.pop(bound, None)
                            mod.raw_from_exports.pop(bound, None)
                    elif isinstance(sub, ast.ImportFrom):
                        for alias in sub.names:
                            if alias.name != "*":
                                bound = alias.asname or alias.name
                                mod.symbol_bindings.pop(bound, None)
                                mod.raw_from_exports.pop(bound, None)

    def _class_binding(self, mod: _ModuleRecord, name: str) -> Optional[_SymbolBinding]:
        declaration = mod.bindings_by_scope["<module>"].get(name)
        if not isinstance(declaration, ast.ClassDef):
            return None
        cls = mod.index.resolve_visible_class("<module>", name)
        if cls and cls.node is declaration:
            return _SymbolBinding("class", mod.module_name, qualified_name=name)
        return None

    def _resolve_reexports(
        self,
        local_modules: Dict[str, _ModuleRecord],
    ) -> None:
        """Resolve unambiguous re-exported symbols (e.g. package __init__.py)."""
        for mod in local_modules.values():
            for bound_name, (target_mod_name, orig_symbol, lineno) in list(mod.raw_from_exports.items()):
                visited: Set[Tuple[str, str]] = set()
                curr_mod_name = target_mod_name
                curr_sym = orig_symbol
                resolved: Optional[_SymbolBinding] = None

                while True:
                    if (curr_mod_name, curr_sym) in visited or curr_mod_name not in local_modules:
                        break
                    visited.add((curr_mod_name, curr_sym))
                    curr_mod = local_modules[curr_mod_name]
                    fn_match = self._top_level_function(curr_mod, curr_sym)
                    if fn_match is not None:
                        resolved = _SymbolBinding(
                            kind="function",
                            module_name=curr_mod_name,
                            func_id=fn_match[0],
                            qualified_name=fn_match[1],
                        )
                        break
                    resolved = self._class_binding(curr_mod, curr_sym)
                    if resolved:
                        break
                    if curr_sym in curr_mod.symbol_bindings:
                        b = curr_mod.symbol_bindings[curr_sym]
                        if b.kind == "function" or (
                            b.kind == "class" and isinstance(curr_mod.bindings_by_scope["<module>"].get(curr_sym), ast.ImportFrom)
                        ):
                            resolved = b
                        break
                    if curr_sym in curr_mod.raw_from_exports:
                        if not isinstance(curr_mod.bindings_by_scope["<module>"].get(curr_sym), ast.ImportFrom):
                            break
                        next_mod, next_sym, _ = curr_mod.raw_from_exports[curr_sym]
                        curr_mod_name, curr_sym = next_mod, next_sym
                        continue
                    break

                if resolved is not None:
                    mod.symbol_bindings[bound_name] = resolved
                else:
                    mod.unresolved_imports.append(
                        {
                            "module": target_mod_name,
                            "symbol": orig_symbol,
                            "line": lineno,
                            "reason": "symbol_not_found_in_local_module",
                        }
                    )

    def _imported_class(
        self, mod: _ModuleRecord, expr: ast.expr, modules: Dict[str, _ModuleRecord],
        scope_id: str,
    ) -> Optional[_SymbolBinding]:
        parts = _dotted_call_parts(expr)
        if not parts:
            return None
        root = parts[0]
        caller = mod.index.functions[scope_id]
        if scope_id != "<module>" and (root in mod.bindings_by_scope[scope_id] or root in caller.parameters):
            return None
        source = mod.bindings_by_scope["<module>"].get(root)
        if not isinstance(source, (ast.Import, ast.ImportFrom)):
            return None
        if scope_id == "<module>" and source.lineno >= expr.lineno:
            return None
        binding = mod.symbol_bindings.get(root)
        if not binding or not binding.module_name:
            return None
        if binding.kind == "class" and len(parts) == 1:
            return binding
        if binding.kind == "module" and len(parts) >= 2:
            owner = modules.get(".".join([binding.module_name, *parts[1:-1]]))
            if owner and parts[-1] not in mod.changed_attributes:
                name = parts[-1]
                exported = owner.symbol_bindings.get(name)
                if (exported and exported.kind == "class"
                        and isinstance(owner.bindings_by_scope["<module>"].get(name), ast.ImportFrom)):
                    return exported
                return self._class_binding(owner, name)
        return None

    def _project_method(
        self, mod: _ModuleRecord, site: CallSite, modules: Dict[str, _ModuleRecord]
    ) -> Optional[_SymbolBinding]:
        """Follow a direct class reference or a single dominating construction."""
        caller = mod.index.functions.get(site.caller_id)
        if not caller or not site.call_node:
            return None
        func = site.call_node.func
        if site.caller_id not in mod.bindings_by_scope:
            if not isinstance(caller.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return None
            if caller.parent_scope_id in mod.index.functions and caller.parent_scope_id != "<module>":
                return None
            mod.bindings_by_scope[site.caller_id] = _unique_bindings(caller.node.body)
        scope = mod.bindings_by_scope[site.caller_id]
        binding = self._imported_class(mod, func, modules, site.caller_id)
        constructor = binding is not None
        if constructor:
            receiver = site.call_node
            attr = "__init__"
        elif isinstance(func, ast.Attribute):
            receiver = func.value
            attr = func.attr
        else:
            return None
        if isinstance(receiver, ast.Name):
            if receiver.id in caller.parameters:
                return None
            assignment = scope.get(receiver.id)
            if isinstance(assignment, (ast.Assign, ast.AnnAssign)):
                targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
                if (
                    not any(isinstance(t, ast.Name) and t.id == receiver.id for t in targets)
                    or (assignment.end_lineno or assignment.lineno) >= receiver.lineno
                    or not isinstance(assignment.value, ast.Call)
                ):
                    return None
                receiver = assignment.value
        instance = isinstance(receiver, ast.Call)
        if not constructor:
            expr = receiver.func if isinstance(receiver, ast.Call) else receiver
            binding = self._imported_class(mod, expr, modules, site.caller_id)
        if not binding or binding.kind != "class" or not binding.module_name:
            return None
        owner = modules[binding.module_name]
        cls = owner.index.resolve_visible_class("<module>", binding.qualified_name or "")
        if not cls or owner is mod:
            return None
        unsafe = {"*", attr, "__getattribute__", "__new__", "__class__", "__bases__", cls.name}
        if unsafe & mod.changed_attributes or unsafe & owner.changed_attributes:
            return None
        mro = owner.index.static_class_mro(cls)
        if not mro:
            return None
        owner.proven_classes.update(base.node for base in mro)
        if instance:
            if any(
                owner.index.class_methods.get((base.class_id, "__new__"))
                or "__new__" in base.rebound_attributes for base in mro
            ):
                return None
            if constructor and not any(
                owner.index.class_methods.get((base.class_id, "__init__"))
                or "__init__" in base.rebound_attributes for base in mro
            ):
                if not site.call_node.args and not site.call_node.keywords:
                    return _SymbolBinding("implicit_constructor", owner.module_name)
                return None
        target = owner.index.resolve_method_in_mro(cls, attr)
        if not target or (not instance and target.func_type not in {"class_method", "static_method"}):
            return None
        return _SymbolBinding("function", owner.module_name, target.func_id, target.qualified_name)

    def _resolve_call_site(
        self,
        mod: _ModuleRecord,
        site: CallSite,
        local_modules: Dict[str, _ModuleRecord],
    ) -> Optional[CrossModuleCallEdge]:
        if site.is_resolved or site.is_builtin or site.call_node is None:
            return None

        caller_info = mod.index.functions.get(site.caller_id)
        caller_qname = caller_info.qualified_name if caller_info else site.caller_id
        shadowed_locals: Set[str] = set()
        if caller_info is not None and site.caller_id != "<module>":
            shadowed_locals = set(getattr(caller_info, "parameters", [])) | set(
                getattr(caller_info, "local_variables", set())
            )

        method = self._project_method(mod, site, local_modules)
        if method and method.kind == "implicit_constructor":
            mod.implicit_constructors.append(site)
            return None
        if method:
            return CrossModuleCallEdge(
                caller_module=mod.module_name,
                caller_id=site.caller_id,
                caller_qualified_name=caller_qname,
                callee_module=method.module_name,
                callee_id=method.func_id,
                callee_name=method.qualified_name,
                lineno=site.lineno,
                col_offset=site.col_offset,
                is_resolved=True,
                resolution_kind="cross_module",
            )

        func_node = site.call_node.func
        if isinstance(func_node, ast.Name):
            name = func_node.id
            if name in shadowed_locals or name not in mod.symbol_bindings:
                return CrossModuleCallEdge(
                    caller_module=mod.module_name,
                    caller_id=site.caller_id,
                    caller_qualified_name=caller_qname,
                    callee_name=site.callee_name,
                    lineno=site.lineno,
                    col_offset=site.col_offset,
                    is_resolved=False,
                    resolution_kind="unresolved",
                    unresolved_reason=site.unresolved_reason or "unresolved_symbol",
                )
            binding = mod.symbol_bindings[name]
            if binding.kind == "function" and binding.module_name and binding.func_id:
                return CrossModuleCallEdge(
                    caller_module=mod.module_name,
                    caller_id=site.caller_id,
                    caller_qualified_name=caller_qname,
                    callee_module=binding.module_name,
                    callee_id=binding.func_id,
                    callee_name=binding.qualified_name or name,
                    lineno=site.lineno,
                    col_offset=site.col_offset,
                    is_resolved=True,
                    resolution_kind="cross_module",
                )
            return CrossModuleCallEdge(
                caller_module=mod.module_name,
                caller_id=site.caller_id,
                caller_qualified_name=caller_qname,
                callee_module=binding.module_name,
                callee_name=site.callee_name,
                lineno=site.lineno,
                col_offset=site.col_offset,
                is_resolved=False,
                resolution_kind="external" if binding.kind == "external" else "unresolved",
                unresolved_reason="external_import" if binding.kind == "external" else site.unresolved_reason,
            )

        parts = _dotted_call_parts(func_node)
        if parts and len(parts) >= 2:
            root = parts[0]
            if root not in shadowed_locals and root in mod.symbol_bindings:
                binding = mod.symbol_bindings[root]
                if binding.kind == "module" and binding.module_name:
                    target_mod_name = (
                        binding.module_name
                        if len(parts) == 2
                        else f"{binding.module_name}.{'.'.join(parts[1:-1])}"
                    )
                    fn_name = parts[-1]
                    if target_mod_name in local_modules:
                        fn_match = self._top_level_function(local_modules[target_mod_name], fn_name)
                        if fn_match is not None:
                            return CrossModuleCallEdge(
                                caller_module=mod.module_name,
                                caller_id=site.caller_id,
                                caller_qualified_name=caller_qname,
                                callee_module=target_mod_name,
                                callee_id=fn_match[0],
                                callee_name=fn_match[1],
                                lineno=site.lineno,
                                col_offset=site.col_offset,
                                is_resolved=True,
                                resolution_kind="cross_module",
                            )
                elif binding.kind == "external":
                    return CrossModuleCallEdge(
                        caller_module=mod.module_name,
                        caller_id=site.caller_id,
                        caller_qualified_name=caller_qname,
                        callee_module=binding.module_name,
                        callee_name=site.callee_name,
                        lineno=site.lineno,
                        col_offset=site.col_offset,
                        is_resolved=False,
                        resolution_kind="external",
                        unresolved_reason="external_import",
                    )

        return CrossModuleCallEdge(
            caller_module=mod.module_name,
            caller_id=site.caller_id,
            caller_qualified_name=caller_qname,
            callee_name=site.callee_name,
            lineno=site.lineno,
            col_offset=site.col_offset,
            is_resolved=False,
            resolution_kind="unresolved",
            unresolved_reason=site.unresolved_reason or "dynamic_or_unresolved_call",
        )

    def analyze_project(self, request: ProjectAnalyzeRequest) -> ProjectAnalyzeResponse:
        total_bytes = sum(len(f.code.encode("utf-8")) for f in request.files)
        total_ast_nodes = 0
        local_modules: Dict[str, _ModuleRecord] = {}

        effective_target_version = (
            request.target_python_version
            if request.target_python_version is not None
            else settings.DEFAULT_TARGET_PYTHON_VERSION
        )
        if effective_target_version is not None:
            try:
                parsed_target = validate_target_python_version(effective_target_version)
                effective_target_version = (
                    format_target_python_version(parsed_target)
                    if parsed_target is not None
                    else None
                )
            except ValueError as e:
                return ProjectAnalyzeResponse(
                    success=False,
                    title=request.title or "Untitled Project",
                    file_count=len(request.files),
                    total_bytes=total_bytes,
                    total_ast_nodes=0,
                    time_complexity="N/A",
                    space_complexity="N/A",
                    confidence="LOW",
                    analysis_status="UNSUPPORTED",
                    limitations=[f"Unsupported target Python syntax version: {e}"],
                    provenance=collect_analysis_provenance(),
                    error=SyntaxErrorInfo(
                        line=1,
                        column=1,
                        message=str(e),
                        snippet=None,
                    ),
                )

        # 1. Parse every file safely with bounded AST node count
        for f in request.files:
            tree, syntax_error = self.parser.parse_code(
                f.code,
                target_python_version=effective_target_version,
            )
            if syntax_error is not None or tree is None:
                return ProjectAnalyzeResponse(
                    success=False,
                    title=request.title or "Untitled Project",
                    file_count=len(request.files),
                    total_bytes=total_bytes,
                    total_ast_nodes=total_ast_nodes,
                    time_complexity="N/A",
                    space_complexity="N/A",
                    confidence="LOW",
                    analysis_status="UNSUPPORTED",
                    limitations=[f"Failed to parse '{f.path}': {syntax_error.message if syntax_error else 'Unknown error'}"],
                    provenance=collect_analysis_provenance(
                        target_python_syntax_version=effective_target_version
                    ),
                    error=syntax_error,
                )

            node_count = _count_ast_nodes(tree)
            total_ast_nodes += node_count
            if total_ast_nodes > MAX_PROJECT_AST_NODES:
                return ProjectAnalyzeResponse(
                    success=False,
                    title=request.title or "Untitled Project",
                    file_count=len(request.files),
                    total_bytes=total_bytes,
                    total_ast_nodes=total_ast_nodes,
                    time_complexity="N/A",
                    space_complexity="N/A",
                    confidence="LOW",
                    analysis_status="UNSUPPORTED",
                    limitations=[
                        f"Total project AST node count ({total_ast_nodes}) exceeded limit ({MAX_PROJECT_AST_NODES})."
                    ],
                    provenance=collect_analysis_provenance(
                        target_python_syntax_version=effective_target_version
                    ),
                    error=SyntaxErrorInfo(
                        line=1,
                        column=1,
                        message=f"Total project AST node count exceeded limit ({MAX_PROJECT_AST_NODES} nodes).",
                    ),
                )

            mod_name, is_package = path_to_module_name(f.path)
            index = FunctionIndex.from_ast(tree)
            call_graph = CallGraph(index)
            analysis = self.complexity_analyzer.analyze(tree)
            analysis.provenance = collect_analysis_provenance(
                target_python_syntax_version=effective_target_version
            )

            local_modules[mod_name] = _ModuleRecord(
                path=f.path,
                module_name=mod_name,
                is_package=is_package,
                tree=tree,
                ast_nodes=node_count,
                index=index,
                call_graph=call_graph,
                analysis=analysis,
            )

        # 2. Build static import tables and detect circular imports
        for mod in local_modules.values():
            self._collect_module_imports(mod, local_modules)
        self._resolve_reexports(local_modules)

        import_adj: Dict[str, Set[str]] = {
            name: set(mod.imported_local_modules) for name, mod in local_modules.items()
        }
        circular_imports = _tarjan_cycles(list(local_modules.keys()), import_adj)

        # 3. Resolve cross-module call sites (bounded by MAX_PROJECT_GRAPH_EDGES)
        cross_module_edges: List[CrossModuleCallEdge] = []
        unresolved_calls: List[Dict[str, Any]] = []
        resolved_edges_with_sites: List[Tuple[CrossModuleCallEdge, CallSite]] = []

        for mod in local_modules.values():
            for site in mod.call_graph.call_sites:
                if len(cross_module_edges) >= MAX_PROJECT_GRAPH_EDGES:
                    return ProjectAnalyzeResponse(
                        success=False,
                        title=request.title or "Untitled Project",
                        file_count=len(request.files),
                        total_bytes=total_bytes,
                        total_ast_nodes=total_ast_nodes,
                        time_complexity="N/A",
                        space_complexity="N/A",
                        confidence="LOW",
                        analysis_status="UNSUPPORTED",
                        limitations=[
                            f"Cross-module graph edge count exceeded limit ({MAX_PROJECT_GRAPH_EDGES})."
                        ],
                        provenance=collect_analysis_provenance(
                            target_python_syntax_version=effective_target_version
                        ),
                    )
                edge = self._resolve_call_site(mod, site, local_modules)
                if edge is None:
                    continue
                cross_module_edges.append(edge)
                if edge.is_resolved:
                    resolved_edges_with_sites.append((edge, site))
                else:
                    unresolved_calls.append(
                        {
                            "module": mod.module_name,
                            "caller_id": edge.caller_id,
                            "callee_name": edge.callee_name,
                            "line": edge.lineno,
                            "resolution_kind": edge.resolution_kind,
                            "reason": edge.unresolved_reason,
                        }
                    )

        # 4. Compose cross-module complexity costs
        fn_time_costs: Dict[Tuple[str, str], ComplexityClass] = {}
        fn_space_costs: Dict[Tuple[str, str], ComplexityClass] = {}
        for mod_name, mod in local_modules.items():
            for fa in mod.analysis.function_analyses:
                fid = fa.get("func_id")
                if not fid:
                    continue
                t_str = fa.get("known_time_complexity") or fa.get("time_complexity") or "O(1)"
                s_str = fa.get("known_space_complexity") or fa.get("space_complexity") or "O(1)"
                fn_time_costs[(mod_name, fid)] = ComplexityClass.from_big_o(t_str)
                fn_space_costs[(mod_name, fid)] = ComplexityClass.from_big_o(s_str)

        call_adj: Dict[str, Set[str]] = {}
        for mod_name, mod in local_modules.items():
            for caller_id, callees in mod.call_graph.adj_list.items():
                if not callees:
                    continue
                src = f"{mod_name}::{caller_id}"
                dsts = call_adj.setdefault(src, set())
                for callee_id in callees:
                    dsts.add(f"{mod_name}::{callee_id}")
        for edge, _ in resolved_edges_with_sites:
            if not edge.callee_module or not edge.callee_id:
                continue
            src = f"{edge.caller_module}::{edge.caller_id}"
            dst = f"{edge.callee_module}::{edge.callee_id}"
            call_adj.setdefault(src, set()).add(dst)
        all_call_cycles = _tarjan_cycles(list(call_adj.keys()), call_adj)
        cross_module_call_cycles = [
            cycle
            for cycle in all_call_cycles
            if len({node.split("::", 1)[0] for node in cycle}) > 1
        ]
        cycle_node_ids: Set[str] = {
            node for cycle in cross_module_call_cycles for node in cycle
        }
        cycle_modules: Set[str] = {
            node.split("::", 1)[0] for node in cycle_node_ids
        }
        cycle_reaching_nodes: Set[str] = set(cycle_node_ids)
        if cycle_node_ids:
            reverse_call_adj: Dict[str, Set[str]] = {}
            for src, dsts in call_adj.items():
                for dst in dsts:
                    reverse_call_adj.setdefault(dst, set()).add(src)
            queue: deque[str] = deque(cycle_node_ids)
            while queue:
                curr = queue.popleft()
                for caller in reverse_call_adj.get(curr, ()):
                    if caller not in cycle_reaching_nodes:
                        cycle_reaching_nodes.add(caller)
                        queue.append(caller)
        cycle_affected_funcs: Set[Tuple[str, str]] = {
            (mod_id, func_id)
            for node in cycle_reaching_nodes
            for mod_id, func_id in (node.split("::", 1),)
        }
        cycle_affected_modules: Set[str] = {
            mod_id for mod_id, _ in cycle_affected_funcs
        }

        loop_indexes: Dict[str, Dict[str, Dict[str, Any]]] = {
            mod_name: _index_loops(mod.analysis.loops)
            for mod_name, mod in local_modules.items()
        }
        has_unresolved_loop_bound = False

        # Propagate callee costs to callers (bounded passes for acyclic chains)
        for pass_idx in range(len(resolved_edges_with_sites) + 1):
            changed = False
            for edge, site in resolved_edges_with_sites:
                caller_key = (edge.caller_module, edge.caller_id)
                callee_key = (edge.callee_module or "", edge.callee_id or "")
                callee_t = fn_time_costs.get(callee_key, ComplexityClass.constant())
                callee_s = fn_space_costs.get(callee_key, ComplexityClass.constant())
                if site.is_in_loop:
                    loop_factor, loop_proven = _proven_enclosing_loop_factor(
                        loop_indexes.get(edge.caller_module, {}),
                        site.enclosing_loop_id,
                    )
                    if loop_proven:
                        call_t = ComplexityClass.multiply(loop_factor, callee_t)
                    else:
                        call_t = callee_t
                        if pass_idx == 0:
                            has_unresolved_loop_bound = True
                            unresolved_calls.append(
                                {
                                    "module": edge.caller_module,
                                    "caller_id": edge.caller_id,
                                    "callee_name": edge.callee_name,
                                    "line": edge.lineno,
                                    "resolution_kind": "unresolved",
                                    "reason": "unresolved_enclosing_loop_bound",
                                }
                            )
                else:
                    call_t = callee_t

                prev_t = fn_time_costs.get(caller_key, ComplexityClass.constant())
                new_t = ComplexityClass.dominant_of(prev_t, call_t)
                if new_t.big_o != prev_t.big_o:
                    fn_time_costs[caller_key] = new_t
                    changed = True

                prev_s = fn_space_costs.get(caller_key, ComplexityClass.constant())
                new_s = ComplexityClass.dominant_of(prev_s, callee_s)
                if new_s.big_o != prev_s.big_o:
                    fn_space_costs[caller_key] = new_s
                    changed = True
            if not changed:
                break

        # Reflect resolved cross-module edges back into each module's summary
        resolved_keys_by_mod: Dict[str, Set[Tuple[str, int, int]]] = {}
        resolved_cost_keys_by_mod: Dict[str, Set[Tuple[int, str]]] = {}
        for edge, site in resolved_edges_with_sites:
            resolved_keys_by_mod.setdefault(edge.caller_module, set()).add(
                (site.caller_id, site.lineno, site.col_offset)
            )
            resolved_cost_keys_by_mod.setdefault(edge.caller_module, set()).add(
                (site.lineno, site.callee_name)
            )

        module_summaries: List[ModuleAnalysisSummary] = []
        all_time_classes: List[ComplexityClass] = []
        all_space_classes: List[ComplexityClass] = []
        limitations: List[str] = []

        if circular_imports:
            limitations.append(
                f"Circular local imports detected: {', '.join(' -> '.join(c) for c in circular_imports)}."
            )
        if cross_module_call_cycles:
            cycle_desc = "; ".join(", ".join(cycle) for cycle in cross_module_call_cycles)
            limitations.append(
                f"Cross-module recursive call cycle detected ({cycle_desc}); complexity bound is conservative."
            )
        if has_unresolved_loop_bound:
            limitations.append("Cross-module call inside loop with unproven iteration bound; lower bound only.")

        for mod_name in sorted(local_modules.keys()):
            mod = local_modules[mod_name]
            resolved_sites = resolved_keys_by_mod.get(mod_name, set())
            resolved_cost_keys = resolved_cost_keys_by_mod.get(mod_name, set())

            # Default object construction has no user function to add to the graph.
            for site in mod.implicit_constructors:
                resolved_sites.add((site.caller_id, site.lineno, site.col_offset))
                resolved_cost_keys.add((site.lineno, site.callee_name))

            # Plain class declarations have no unmodelled definition-time cost.
            safe_classes = {
                f"Unsupported construct: ClassDef at line {node.lineno}"
                for node in mod.proven_classes
                if not node.decorator_list and not node.keywords
                and not mod.index.class_definition_has_work(node)
            }
            mod.analysis.unsupported_patterns = [
                pat for pat in mod.analysis.unsupported_patterns if pat not in safe_classes
            ]

            if mod.resolved_import_lines:
                mod.analysis.unsupported_patterns = [
                    pat
                    for pat in mod.analysis.unsupported_patterns
                    if not any(
                        pat in (
                            f"Unsupported construct: Import at line {ln}",
                            f"Unsupported construct: ImportFrom at line {ln}",
                        )
                        for ln in mod.resolved_import_lines
                    )
                ]

            if resolved_sites:
                mod.analysis.unresolved_calls = [
                    u
                    for u in mod.analysis.unresolved_calls
                    if (u.get("caller_id"), u.get("lineno"), u.get("col_offset")) not in resolved_sites
                ]
                mod.analysis.unresolved_costs = [
                    u
                    for u in mod.analysis.unresolved_costs
                    if (u.line, u.operation) not in resolved_cost_keys
                ]
                resolved_lines = {ln for _, ln, _ in resolved_sites}
                remaining_lines = (
                    {u.get("lineno") for u in mod.analysis.unresolved_calls}
                    | {u.line for u in mod.analysis.unresolved_costs}
                )
                mod.analysis.limitations = [
                    lim
                    for lim in mod.analysis.limitations
                    if not any(
                        f"line {ln}" in lim and ln not in remaining_lines
                        for ln in resolved_lines
                    )
                ]
                for fa in mod.analysis.function_analyses:
                    fid = fa.get("func_id")
                    if (mod_name, fid) in fn_time_costs:
                        t_cls = fn_time_costs[(mod_name, fid)]
                        s_cls = fn_space_costs[(mod_name, fid)]
                        fa["known_time_complexity"] = t_cls.big_o
                        fa["known_space_complexity"] = s_cls.big_o
                        if (
                            (mod_name, fid) not in cycle_affected_funcs
                            and not any(
                                u.get("caller_id") == fid for u in mod.analysis.unresolved_calls
                            )
                            and fa.get("analysis_status") == "PARTIAL"
                        ):
                            fa["time_complexity"] = t_cls.big_o
                            fa["space_complexity"] = s_cls.big_o
                if (
                    mod_name not in cycle_affected_modules
                    and mod.analysis.analysis_status == "PARTIAL"
                    and not mod.analysis.unresolved_calls
                    and not mod.analysis.unresolved_costs
                    and not mod.analysis.unsupported_patterns
                    and not mod.unresolved_imports
                ):
                    mod.analysis.analysis_status = "COMPLETE"
                    mod.analysis.analysis_complete = True

            if mod.unresolved_imports:
                limitations.append(
                    f"Module '{mod_name}' has {len(mod.unresolved_imports)} unresolved/ambiguous import(s)."
                )
            for mod_lim in mod.analysis.limitations:
                tagged = f"[{mod_name}] {mod_lim}"
                if tagged not in limitations:
                    limitations.append(tagged)
            if mod_name in cycle_modules:
                mod_cycles = [
                    cycle
                    for cycle in cross_module_call_cycles
                    if any(node.split("::", 1)[0] == mod_name for node in cycle)
                ]
                mod_cycle_desc = "; ".join(", ".join(cycle) for cycle in mod_cycles)
                mod_cycle_lim = (
                    f"Cross-module recursive call cycle detected ({mod_cycle_desc}); "
                    "complexity bound is conservative."
                )
                if mod_cycle_lim not in mod.analysis.limitations:
                    mod.analysis.limitations.append(mod_cycle_lim)
            elif mod_name in cycle_affected_modules:
                caller_cycle_lim = (
                    "Calls into a cross-module recursive call cycle; complexity bound is conservative."
                )
                if caller_cycle_lim not in mod.analysis.limitations:
                    mod.analysis.limitations.append(caller_cycle_lim)

            module_summaries.append(
                ModuleAnalysisSummary(
                    path=mod.path,
                    module_name=mod.module_name,
                    is_package=mod.is_package,
                    imported_local_modules=sorted(mod.imported_local_modules),
                    imported_external_modules=sorted(mod.imported_external_modules),
                    unresolved_imports=mod.unresolved_imports,
                    analysis=mod.analysis,
                )
            )

        # Aggregate project-level time/space complexity
        if request.entrypoint is not None:
            entry_mod_name, _ = path_to_module_name(request.entrypoint)
            target_mods = [entry_mod_name]
        else:
            target_mods = list(local_modules.keys())

        for m_name in target_mods:
            mod = local_modules[m_name]
            for fa in mod.analysis.function_analyses:
                fid = fa.get("func_id")
                if (m_name, fid) in fn_time_costs:
                    all_time_classes.append(fn_time_costs[(m_name, fid)])
                    all_space_classes.append(fn_space_costs[(m_name, fid)])
            # Module-scope execution is independent of function costs. When a
            # module has both top-level work and function definitions, the
            # known module complexity is the module-scope result and must still
            # enter the project aggregate.
            if (
                not mod.analysis.function_analyses
                or mod.analysis.analysis_scope == "module"
            ):
                all_time_classes.append(ComplexityClass.from_big_o(mod.analysis.known_time_complexity or "O(1)"))
                all_space_classes.append(ComplexityClass.from_big_o(mod.analysis.known_space_complexity or "O(1)"))

        dom_time = ComplexityClass.dominant_of(*all_time_classes) if all_time_classes else ComplexityClass.constant()
        dom_space = ComplexityClass.dominant_of(*all_space_classes) if all_space_classes else ComplexityClass.constant()

        any_module_unsupported = any(
            m.analysis.analysis_status == "UNSUPPORTED" for m in local_modules.values()
        )
        any_module_incomplete = any(
            m.analysis.analysis_status in ("PARTIAL", "UNSUPPORTED")
            or bool(m.analysis.unresolved_calls)
            or bool(m.analysis.unresolved_costs)
            or bool(m.analysis.unsupported_patterns)
            for m in local_modules.values()
        )
        has_unresolved = (
            bool(unresolved_calls)
            or any(bool(m.unresolved_imports) for m in local_modules.values())
            or bool(circular_imports)
            or bool(cross_module_call_cycles)
            or has_unresolved_loop_bound
            or any_module_incomplete
        )
        if any_module_unsupported:
            analysis_status: str = "UNSUPPORTED"
            confidence = "LOW"
            time_str = f"Unknown (contains unsupported operations; known lower bound: {dom_time.big_o})"
        elif has_unresolved:
            analysis_status = "PARTIAL"
            confidence = "MEDIUM" if dom_time.category != "unknown" else "LOW"
            time_str = f"Unknown (contains unresolved operations; known lower bound: {dom_time.big_o})"
        else:
            analysis_status = "COMPLETE"
            confidence = "HIGH"
            time_str = dom_time.big_o

        return ProjectAnalyzeResponse(
            success=True,
            title=request.title or "Untitled Project",
            file_count=len(request.files),
            total_bytes=total_bytes,
            total_ast_nodes=total_ast_nodes,
            time_complexity=time_str,
            space_complexity=dom_space.big_o,
            confidence=confidence,
            analysis_status=analysis_status,
            circular_imports=circular_imports,
            cross_module_edges=cross_module_edges,
            unresolved_calls=unresolved_calls,
            modules=module_summaries,
            limitations=limitations,
            provenance=collect_analysis_provenance(
                target_python_syntax_version=effective_target_version
            ),
        )

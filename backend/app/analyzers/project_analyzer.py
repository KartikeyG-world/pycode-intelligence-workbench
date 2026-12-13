import ast
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.complexity_analyzer import ComplexityAnalyzer
from app.analyzers.function_index import (
    _extract_parameters,
    _iter_alias_names,
    _iter_target_names,
    annotations_evaluated_eagerly,
    bound_names,
)
from app.analyzers.project_index import (
    ClassMethodExport,
    ExportSymbol,
    ModuleEntry,
    ModuleIndex,
    ParsedProjectFile,
    detect_import_cycles,
    iter_scope_binding_nodes,
    parse_project_files,
)
from app.schemas.analysis import AnalyzeResponse
from app.schemas.project_analysis import (
    ModuleDependencyEdge,
    ProjectAggregateStatistics,
    ProjectAnalyzeResponse,
    ProjectFileResult,
    ProjectResourceUsage,
    UnresolvedImportItem,
    UnresolvedProjectCallItem,
    UnresolvedSymbolItem,
    VerifiedCrossModuleCall,
    validate_project_request_data,
)


@dataclass
class ImportBinding:
    local_name: str
    is_from: bool
    raw_module: Optional[str]
    imported_name: Optional[str]  # For `from ... import x`, stores `x`; for `import a.b`, stores `a.b`
    level: int
    lineno: int
    col_offset: int
    stmt_text: str
    is_conditional: bool
    has_asname: bool = False
    target_module: Optional[str] = None
    resolution_kind: Literal[
        "pending",
        "module",
        "package_root",
        "symbol",
        "unresolved",
    ] = "pending"
    resolved_symbol: Optional[ExportSymbol] = None
    error_category: Optional[str] = None
    error_reason: Optional[str] = None
    dotted_imports: Set[str] = field(default_factory=set)  # Full module paths imported via bound root


@dataclass
class LexicalScope:
    scope_id: str
    qualname: str
    kind: Literal["module", "class", "function", "lambda", "comprehension"]
    parent: Optional["LexicalScope"]
    lineno: int
    parameters: Set[str] = field(default_factory=set)
    declared_globals: Set[str] = field(default_factory=set)
    declared_nonlocals: Set[str] = field(default_factory=set)
    local_bound_names: Set[str] = field(default_factory=set)
    import_bindings: Dict[str, List[ImportBinding]] = field(default_factory=dict)
    non_import_bindings: Dict[str, List[Tuple[int, str, bool]]] = field(default_factory=dict)
    has_wildcard_import: bool = False
    wildcard_lines: List[int] = field(default_factory=list)
    wildcard_events: List[Tuple[int, int, str]] = field(default_factory=list)
    nonlocal_mutations: Set[str] = field(default_factory=set)
    external_global_mutations: Set[str] = field(default_factory=set)
    external_global_import_names: Set[str] = field(default_factory=set)

    def module_scope(self) -> "LexicalScope":
        curr = self
        while curr.parent is not None:
            curr = curr.parent
        return curr


@dataclass
class NameResolutionOutcome:
    status: Literal[
        "not_imported",
        "resolved_module",
        "resolved_package_root",
        "resolved_symbol",
        "unresolved",
    ]
    binding: Optional[ImportBinding] = None
    category: Optional[str] = None
    reason: Optional[str] = None
    shadowing_scope: Optional[str] = None


def _is_future_import(stmt: ast.ImportFrom) -> bool:
    return stmt.level == 0 and stmt.module == "__future__"


def _format_import_stmt(stmt: ast.stmt) -> str:
    try:
        return ast.unparse(stmt)
    except Exception:
        if isinstance(stmt, ast.ImportFrom):
            dots = "." * stmt.level
            return f"from {dots}{stmt.module or ''} import ..."
        return "import ..."


class _ScopeTreeBuilder:
    """Build exact lexical scope hierarchy and per-scope bindings for a parsed module."""

    def __init__(self, module_entry: ModuleEntry):
        self.entry = module_entry
        self.tree = module_entry.parsed_file.tree
        self.eager_annotations = (
            annotations_evaluated_eagerly(self.tree) if self.tree is not None else True
        )
        self.node_to_scope: Dict[int, LexicalScope] = {}
        self.all_scopes: List[LexicalScope] = []
        self.all_import_bindings: List[Tuple[LexicalScope, ImportBinding]] = []

    def build(self) -> LexicalScope:
        assert isinstance(self.tree, ast.Module)
        root = LexicalScope(
            scope_id="<module>",
            qualname="<module>",
            kind="module",
            parent=None,
            lineno=1,
        )
        self.node_to_scope[id(self.tree)] = root
        self.all_scopes.append(root)
        self._populate_scope_bindings(root, self.tree.body)
        self._discover_child_scopes(root, self.tree.body)
        self._propagate_nonlocal_mutations()
        return root

    def _record_non_import(
        self, scope: LexicalScope, name: str, lineno: int, tag: str, conditional: bool
    ) -> None:
        scope.non_import_bindings.setdefault(name, []).append((lineno, tag, conditional))

    def _populate_scope_bindings(self, scope: LexicalScope, body: List[ast.stmt]) -> None:
        at_module_or_class = scope.kind in ("module", "class")
        raw_bound: Set[str] = set()

        for node, conditional in iter_scope_binding_nodes(
            body, eager_annotations=self.eager_annotations
        ):
            if isinstance(node, ast.Global):
                scope.declared_globals.update(node.names)
                continue
            if isinstance(node, ast.Nonlocal):
                scope.declared_nonlocals.update(node.names)
                continue
            if (
                at_module_or_class
                and isinstance(node, ast.AnnAssign)
                and node.value is None
            ):
                continue

            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                raw_bound.add(node.name)
                self._record_non_import(scope, node.name, node.lineno, "def", conditional)
                continue
            if isinstance(node, ast.ClassDef):
                raw_bound.add(node.name)
                self._record_non_import(scope, node.name, node.lineno, "class", conditional)
                continue

            if isinstance(node, ast.Import):
                stmt_text = _format_import_stmt(node)
                for alias in node.names:
                    for bname in _iter_alias_names(node, alias):
                        raw_bound.add(bname)
                        binding = ImportBinding(
                            local_name=bname,
                            is_from=False,
                            raw_module=alias.name,
                            imported_name=alias.name,
                            level=0,
                            lineno=node.lineno,
                            col_offset=node.col_offset,
                            stmt_text=stmt_text,
                            is_conditional=conditional,
                            has_asname=bool(alias.asname),
                        )
                        scope.import_bindings.setdefault(bname, []).append(binding)
                        self.all_import_bindings.append((scope, binding))
                continue

            if isinstance(node, ast.ImportFrom):
                if _is_future_import(node):
                    continue
                stmt_text = _format_import_stmt(node)
                for alias in node.names:
                    if alias.name == "*":
                        scope.has_wildcard_import = True
                        scope.wildcard_lines.append(node.lineno)
                        scope.wildcard_events.append((node.lineno, node.col_offset, stmt_text))
                        continue
                    for bname in _iter_alias_names(node, alias):
                        raw_bound.add(bname)
                        binding = ImportBinding(
                            local_name=bname,
                            is_from=True,
                            raw_module=node.module,
                            imported_name=alias.name,
                            level=node.level,
                            lineno=node.lineno,
                            col_offset=node.col_offset,
                            stmt_text=stmt_text,
                            is_conditional=conditional,
                            has_asname=bool(alias.asname),
                        )
                        scope.import_bindings.setdefault(bname, []).append(binding)
                        self.all_import_bindings.append((scope, binding))
                continue

            names = bound_names(node)
            if names:
                tag = "deleted_binding" if isinstance(node, ast.Delete) else "assignment"
                lineno = getattr(node, "lineno", scope.lineno)
                for bname in names:
                    raw_bound.add(bname)
                    self._record_non_import(scope, bname, lineno, tag, conditional)

        # Resolve global/nonlocal effects
        if scope.kind == "module":
            scope.declared_globals.clear()
        local_names = (raw_bound | scope.parameters) - scope.declared_globals - scope.declared_nonlocals
        scope.local_bound_names.update(local_names)

        mod_scope = scope.module_scope()
        if scope is not mod_scope:
            mod_scope.external_global_mutations.update(raw_bound & scope.declared_globals)
            mod_scope.external_global_import_names.update(
                set(scope.import_bindings.keys()) & scope.declared_globals
            )

    def _propagate_nonlocal_mutations(self) -> None:
        for scope in self.all_scopes:
            if scope.kind in ("module", "class") or not scope.declared_nonlocals:
                continue
            for name in scope.declared_nonlocals:
                if name not in scope.non_import_bindings and name not in scope.import_bindings:
                    continue
                parent = scope.parent
                while parent is not None and parent.kind != "module":
                    if parent.kind == "class":
                        parent = parent.parent
                        continue
                    if name in parent.local_bound_names:
                        parent.nonlocal_mutations.add(name)
                        break
                    parent = parent.parent

    def _discover_child_scopes(self, scope: LexicalScope, stmts: List[ast.stmt]) -> None:
        for stmt in stmts:
            self._discover_in_node(scope, stmt)

    def _discover_in_node(self, scope: LexicalScope, node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Default/decorator expressions run in `scope`
            for dec in node.decorator_list:
                self._discover_in_node(scope, dec)
            for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                self._discover_in_node(scope, d)

            prefix = "" if scope.kind == "module" else f"{scope.qualname}."
            qual = f"{prefix}{node.name}" if scope.kind in ("module", "class") else f"{scope.qualname}.<locals>.{node.name}"
            child_scope = LexicalScope(
                scope_id=f"{qual}@{node.lineno}",
                qualname=qual,
                kind="function",
                parent=scope,
                lineno=node.lineno,
            )
            params = _extract_parameters(node.args)["parameters"]
            child_scope.parameters.update(params)
            child_scope.local_bound_names.update(params)
            for p in params:
                self._record_non_import(child_scope, p, node.lineno, "parameter", False)

            self.node_to_scope[id(node)] = child_scope
            self.all_scopes.append(child_scope)
            self._populate_scope_bindings(child_scope, node.body)
            self._discover_child_scopes(child_scope, node.body)
            return

        if isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                self._discover_in_node(scope, dec)
            for base in node.bases:
                self._discover_in_node(scope, base)
            for kw in node.keywords:
                self._discover_in_node(scope, kw.value)

            prefix = "" if scope.kind == "module" else f"{scope.qualname}."
            qual = f"{prefix}{node.name}"
            child_scope = LexicalScope(
                scope_id=f"class:{qual}@{node.lineno}",
                qualname=qual,
                kind="class",
                parent=scope,
                lineno=node.lineno,
            )
            self.node_to_scope[id(node)] = child_scope
            self.all_scopes.append(child_scope)
            self._populate_scope_bindings(child_scope, node.body)
            self._discover_child_scopes(child_scope, node.body)
            return

        if isinstance(node, ast.Lambda):
            for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                self._discover_in_node(scope, d)

            child_scope = LexicalScope(
                scope_id=f"{scope.qualname}.<lambda>@{node.lineno}",
                qualname=f"{scope.qualname}.<lambda>",
                kind="lambda",
                parent=scope,
                lineno=node.lineno,
            )
            params = _extract_parameters(node.args)["parameters"]
            child_scope.parameters.update(params)
            child_scope.local_bound_names.update(params)
            for p in params:
                self._record_non_import(child_scope, p, node.lineno, "parameter", False)

            # Scan lambda body for any walrus binding inside lambda's own scope
            for sub in self._iter_non_nested_exprs(node.body):
                if isinstance(sub, ast.NamedExpr) and isinstance(sub.target, ast.Name):
                    child_scope.local_bound_names.add(sub.target.id)
                    self._record_non_import(child_scope, sub.target.id, sub.lineno, "assignment", False)

            self.node_to_scope[id(node)] = child_scope
            self.all_scopes.append(child_scope)
            self._discover_in_node(child_scope, node.body)
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            # Outer generator's iter executes in parent `scope`
            if node.generators:
                self._discover_in_node(scope, node.generators[0].iter)

            comp_kind = type(node).__name__.lower()
            child_scope = LexicalScope(
                scope_id=f"{scope.qualname}.<{comp_kind}>@{node.lineno}",
                qualname=f"{scope.qualname}.<{comp_kind}>",
                kind="comprehension",
                parent=scope,
                lineno=node.lineno,
            )
            for gen in node.generators:
                for tname in _iter_target_names(gen.target):
                    child_scope.local_bound_names.add(tname)
                    self._record_non_import(
                        child_scope, tname, getattr(node, "lineno", scope.lineno), "comprehension_target", False
                    )

            self.node_to_scope[id(node)] = child_scope
            self.all_scopes.append(child_scope)

            for idx, gen in enumerate(node.generators):
                if idx > 0:
                    self._discover_in_node(child_scope, gen.iter)
                for if_expr in gen.ifs:
                    self._discover_in_node(child_scope, if_expr)
            if isinstance(node, ast.DictComp):
                self._discover_in_node(child_scope, node.key)
                self._discover_in_node(child_scope, node.value)
            else:
                self._discover_in_node(child_scope, node.elt)
            return

        for child in ast.iter_child_nodes(node):
            self._discover_in_node(scope, child)

    @staticmethod
    def _iter_non_nested_exprs(root: ast.AST) -> List[ast.AST]:
        nodes: List[ast.AST] = []
        stack: List[ast.AST] = [root]
        while stack:
            cur = stack.pop()
            nodes.append(cur)
            if isinstance(cur, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            stack.extend(ast.iter_child_nodes(cur))
        return nodes


class ProjectAnalyzer:
    """Stateless static analyzer for multi-module Python projects."""

    def __init__(
        self,
        parser: Optional[SafeASTParser] = None,
        complexity_analyzer: Optional[ComplexityAnalyzer] = None,
    ):
        self.parser = parser or SafeASTParser()
        self.complexity_analyzer = complexity_analyzer or ComplexityAnalyzer()

    def analyze(self, project_id: str, files: Sequence[Any]) -> ProjectAnalyzeResponse:
        # Enforce all validation invariants even when called outside Pydantic HTTP routes
        validate_project_request_data(project_id, files)

        parsed_files, total_bytes, total_lines, total_ast_nodes = parse_project_files(
            files, parser=self.parser
        )

        usage = ProjectResourceUsage(
            file_count=len(parsed_files),
            total_bytes=total_bytes,
            total_lines=total_lines,
            total_ast_nodes=total_ast_nodes,
        )

        failed_files = [pf for pf in parsed_files if pf.error is not None]
        if failed_files:
            file_results = [
                ProjectFileResult(
                    path=pf.path,
                    module_name=pf.module_name,
                    is_package_init=pf.is_package_init,
                    is_empty_init=pf.is_empty_init,
                    bytes=pf.byte_count,
                    lines=pf.line_count,
                    ast_nodes=pf.ast_node_count,
                    success=(pf.error is None),
                    error=pf.error,
                    analysis=None,
                )
                for pf in parsed_files
            ]
            errors = [
                {
                    "path": pf.path,
                    "line": pf.error.line,
                    "column": pf.error.column,
                    "message": pf.error.message,
                }
                for pf in failed_files
                if pf.error is not None
            ]
            return ProjectAnalyzeResponse(
                success=False,
                project_id=project_id,
                analysis_status="FAILED",
                analysis_complete=False,
                project_complexity_computed=False,
                persistence_status="skipped",
                resource_usage=usage,
                files=file_results,
                statistics=ProjectAggregateStatistics(
                    total_files=len(parsed_files),
                    parsed_files=len(parsed_files) - len(failed_files),
                    failed_files=len(failed_files),
                ),
                limitations=[
                    "Project analysis aborted because one or more files failed safe AST parsing; "
                    "partial cross-module relationships are suppressed to prevent misleading results."
                ],
                errors=errors,
            )

        index = ModuleIndex(parsed_files)

        # Run independent per-file analysis using existing ComplexityAnalyzer
        file_analyses: Dict[str, AnalyzeResponse] = {}
        file_results: List[ProjectFileResult] = []
        for pf in parsed_files:
            assert pf.tree is not None
            single_result = self.complexity_analyzer.analyze(pf.tree)
            file_analyses[pf.path] = single_result
            file_results.append(
                ProjectFileResult(
                    path=pf.path,
                    module_name=pf.module_name,
                    is_package_init=pf.is_package_init,
                    is_empty_init=pf.is_empty_init,
                    bytes=pf.byte_count,
                    lines=pf.line_count,
                    ast_nodes=pf.ast_node_count,
                    success=True,
                    error=None,
                    analysis=single_result,
                )
            )

        # Build lexical scope trees across all modules
        scope_builders: Dict[str, _ScopeTreeBuilder] = {}
        module_roots: Dict[str, LexicalScope] = {}
        for pf in parsed_files:
            entry = ModuleEntry(parsed_file=pf)
            if pf.module_name in index.modules and index.modules[pf.module_name].parsed_file.path == pf.path:
                entry = index.modules[pf.module_name]
            builder = _ScopeTreeBuilder(entry)
            module_roots[pf.path] = builder.build()
            scope_builders[pf.path] = builder

        # Pass 1: Build module dependency edges and detect cyclic import SCCs
        module_dependencies: List[ModuleDependencyEdge] = []
        internal_edges: List[Tuple[str, str]] = []
        dep_seen: Set[Tuple[str, str, int, str]] = set()

        for pf in parsed_files:
            builder = scope_builders[pf.path]
            for _, binding in builder.all_import_bindings:
                resolved_mod, err_cat, _ = index.resolve_relative_module(
                    pf, binding.level, binding.raw_module
                )
                target_label = resolved_mod or (binding.raw_module or "")
                target_entry = index.modules.get(target_label) if err_cat is None else None
                key = (pf.path, target_label, binding.lineno, "from_import" if binding.is_from else "import")
                if key not in dep_seen:
                    dep_seen.add(key)
                    module_dependencies.append(
                        ModuleDependencyEdge(
                            source_file=pf.path,
                            source_module=pf.module_name,
                            target_file=target_entry.parsed_file.path if target_entry else None,
                            target_module=target_label,
                            line=binding.lineno,
                            import_kind="from_import" if binding.is_from else "import",
                            resolved=(target_entry is not None),
                        )
                    )
                if target_entry is not None:
                    internal_edges.append((pf.module_name, target_entry.parsed_file.module_name))

        cyclic_groups = detect_import_cycles(internal_edges)
        scc_by_module: Dict[str, int] = {}
        for scc_idx, group in enumerate(cyclic_groups):
            for mod_name in group:
                scc_by_module[mod_name] = scc_idx

        # Pass 2: Resolve all import bindings and collect unresolved imports/symbols
        unresolved_imports: List[UnresolvedImportItem] = []
        unresolved_symbols: List[UnresolvedSymbolItem] = []

        for pf in parsed_files:
            builder = scope_builders[pf.path]
            # Wildcard imports per scope
            for scope in builder.all_scopes:
                for wline, wcol, wstmt in scope.wildcard_events:
                    unresolved_imports.append(
                        UnresolvedImportItem(
                            source_file=pf.path,
                            source_module=pf.module_name,
                            line=wline,
                            col_offset=wcol,
                            import_statement=wstmt,
                            target_module=None,
                            imported_name="*",
                            category="wildcard_import",
                            reason="Wildcard import introduces runtime-dependent bindings that cannot be statically enumerated.",
                        )
                    )

            for scope, binding in builder.all_import_bindings:
                self._resolve_import_binding(
                    pf=pf,
                    scope=scope,
                    binding=binding,
                    index=index,
                    scc_by_module=scc_by_module,
                    unresolved_imports=unresolved_imports,
                    unresolved_symbols=unresolved_symbols,
                )

            # Aggregate dotted imports on unaliased package bindings (`import pkg.a` + `import pkg.b`)
            for scope in builder.all_scopes:
                for bname, bindings in scope.import_bindings.items():
                    for binding in bindings:
                        if not binding.is_from and binding.resolution_kind in ("package_root", "module"):
                            if binding.imported_name:
                                binding.dotted_imports.add(binding.imported_name)

        # Pass 3: Collect module attribute mutations (`mod.attr = ...`, `del mod.attr`, `setattr(...)`)
        mutated_module_attrs = self._collect_mutated_module_attrs(
            parsed_files=parsed_files,
            scope_builders=scope_builders,
            module_roots=module_roots,
            index=index,
        )

        # Pass 4: Scope-aware call & dynamic-import resolution
        verified_calls: List[VerifiedCrossModuleCall] = []
        unresolved_calls: List[UnresolvedProjectCallItem] = []

        for pf in parsed_files:
            assert pf.tree is not None
            builder = scope_builders[pf.path]
            root_scope = module_roots[pf.path]
            self._walk_calls_in_node(
                node=pf.tree,
                current_scope=root_scope,
                pf=pf,
                node_to_scope=builder.node_to_scope,
                index=index,
                file_analyses=file_analyses,
                scc_by_module=scc_by_module,
                mutated_module_attrs=mutated_module_attrs,
                verified_calls=verified_calls,
                unresolved_imports=unresolved_imports,
                unresolved_symbols=unresolved_symbols,
                unresolved_calls=unresolved_calls,
            )

        stats = self._compute_aggregate_statistics(
            parsed_files=parsed_files,
            file_results=file_results,
            index=index,
            verified_calls=verified_calls,
            unresolved_imports=unresolved_imports,
            unresolved_symbols=unresolved_symbols,
            unresolved_calls=unresolved_calls,
            cyclic_groups=cyclic_groups,
        )

        limitations = self._build_limitations(
            index=index,
            unresolved_imports=unresolved_imports,
            unresolved_symbols=unresolved_symbols,
            unresolved_calls=unresolved_calls,
            cyclic_groups=cyclic_groups,
        )

        is_complete = (
            len(unresolved_imports) == 0
            and len(unresolved_symbols) == 0
            and len(unresolved_calls) == 0
            and len(cyclic_groups) == 0
            and len(index.colliding_names) == 0
            and len(index.namespace_packages) == 0
        )

        return ProjectAnalyzeResponse(
            success=True,
            project_id=project_id,
            analysis_status="COMPLETE" if is_complete else "PARTIAL",
            analysis_complete=is_complete,
            project_complexity_computed=False,
            persistence_status="skipped",
            resource_usage=usage,
            files=file_results,
            module_dependencies=module_dependencies,
            verified_calls=verified_calls,
            unresolved_imports=unresolved_imports,
            unresolved_symbols=unresolved_symbols,
            unresolved_calls=unresolved_calls,
            statistics=stats,
            limitations=limitations,
            errors=[],
        )

    def _resolve_export_symbol(
        self,
        index: ModuleIndex,
        module_name: str,
        symbol_name: str,
        visited: Optional[Set[Tuple[str, str]]] = None,
    ) -> Tuple[Optional[ExportSymbol], Optional[ModuleEntry], Optional[str], Optional[str]]:
        """Resolve `(module_name, symbol_name)` across unambiguous exports/submodules/reexports.

        Returns `(export_symbol, submodule_entry, error_category, error_reason)`.
        """
        seen = visited or set()
        if (module_name, symbol_name) in seen:
            return None, None, "cyclic_or_unproven", f"Cyclic re-export detected for '{module_name}.{symbol_name}'."
        seen.add((module_name, symbol_name))

        entry = index.modules.get(module_name)
        if entry is None:
            return None, None, "missing_module", f"Module '{module_name}' not found."

        sym = entry.exports.get(symbol_name)
        submodule_candidate = f"{module_name}.{symbol_name}"
        sub_entry = (
            index.modules.get(submodule_candidate)
            if entry.parsed_file.is_package_init
            and entry.parsed_file.path != "__init__.py"
            and index.has_collision_on_path(submodule_candidate) is None
            and index.has_namespace_ancestor(submodule_candidate) is None
            else None
        )

        if sym is not None and sym.kind == "ambiguous":
            return None, None, "ambiguous_symbol", (
                f"Symbol '{symbol_name}' in '{module_name}' is ambiguous or conditionally bound ({sym.reason})."
            )

        if sym is not None and sub_entry is not None:
            if sym.kind == "reexport" and sym.reexport_target is not None:
                # `from . import sub` inside pkg/__init__.py cleanly surfaces submodule
                t_mod, t_orig, t_level, _ = sym.reexport_target
                if t_level == 1 and not t_mod and t_orig == symbol_name:
                    return None, sub_entry, None, None
            return None, None, "ambiguous_symbol", (
                f"Name '{symbol_name}' in package '{module_name}' collides between an __init__.py symbol and submodule '{submodule_candidate}'."
            )

        if sym is None and sub_entry is not None:
            return None, sub_entry, None, None

        if sym is None:
            if entry.has_wildcard_import:
                return None, None, "ambiguous_symbol", (
                    f"Symbol '{symbol_name}' cannot be verified in '{module_name}' due to wildcard import."
                )
            return None, None, "missing_symbol", f"Symbol '{symbol_name}' is not exported by '{module_name}'."

        if sym.kind == "reexport" and sym.reexport_target is not None:
            raw_mod, orig_name, level, _ = sym.reexport_target
            target_mod, err_cat, err_reason = index.resolve_relative_module(
                entry.parsed_file, level, raw_mod or None
            )
            if err_cat is not None or target_mod is None:
                return None, None, err_cat or "missing_module", err_reason
            if orig_name is None:
                # Re-exported module (`import sub as alias` or `import sub`)
                mod_target = index.modules.get(target_mod)
                return None, mod_target, None, None
            return self._resolve_export_symbol(index, target_mod, orig_name, seen)

        return sym, None, None, None

    def _resolve_import_binding(
        self,
        pf: ParsedProjectFile,
        scope: LexicalScope,
        binding: ImportBinding,
        index: ModuleIndex,
        scc_by_module: Dict[str, int],
        unresolved_imports: List[UnresolvedImportItem],
        unresolved_symbols: List[UnresolvedSymbolItem],
    ) -> None:
        if scope.kind != "module" and binding.local_name in scope.declared_globals:
            binding.resolution_kind = "unresolved"
            binding.error_category = "conditional"
            binding.error_reason = (
                f"Function-scoped 'global {binding.local_name}' import depends on runtime call order."
            )
            unresolved_imports.append(
                UnresolvedImportItem(
                    source_file=pf.path,
                    source_module=pf.module_name,
                    line=binding.lineno,
                    col_offset=binding.col_offset,
                    import_statement=binding.stmt_text,
                    target_module=binding.raw_module,
                    imported_name=binding.imported_name if binding.is_from else None,
                    category="cyclic_or_unproven",
                    reason=binding.error_reason,
                )
            )
            return

        if binding.is_from:
            target_mod, err_cat, err_reason = index.resolve_relative_module(
                pf, binding.level, binding.raw_module
            )
            if err_cat is not None or target_mod is None:
                binding.resolution_kind = "unresolved"
                binding.error_category = err_cat
                binding.error_reason = err_reason
                unresolved_imports.append(
                    UnresolvedImportItem(
                        source_file=pf.path,
                        source_module=pf.module_name,
                        line=binding.lineno,
                        col_offset=binding.col_offset,
                        import_statement=binding.stmt_text,
                        target_module=target_mod,
                        imported_name=binding.imported_name,
                        category=err_cat or "missing_module",  # type: ignore[arg-type]
                        reason=err_reason or "Target module could not be resolved.",
                    )
                )
                return

            binding.target_module = target_mod

            # Check import-cycle hazard on module-level `from ... import ...`
            src_scc = scc_by_module.get(pf.module_name)
            dst_scc = scc_by_module.get(target_mod)
            if src_scc is not None and src_scc == dst_scc and scope.kind == "module":
                binding.resolution_kind = "unresolved"
                binding.error_category = "cyclic_or_unproven"
                binding.error_reason = (
                    f"Module-level 'from {target_mod} import {binding.imported_name}' lies on an import cycle "
                    f"and depends on import initialization order."
                )
                unresolved_imports.append(
                    UnresolvedImportItem(
                        source_file=pf.path,
                        source_module=pf.module_name,
                        line=binding.lineno,
                        col_offset=binding.col_offset,
                        import_statement=binding.stmt_text,
                        target_module=target_mod,
                        imported_name=binding.imported_name,
                        category="cyclic_or_unproven",
                        reason=binding.error_reason,
                    )
                )
                return

            assert binding.imported_name is not None
            exp_sym, sub_entry, sym_cat, sym_reason = self._resolve_export_symbol(
                index, target_mod, binding.imported_name
            )
            if sym_cat is not None:
                binding.resolution_kind = "unresolved"
                binding.error_category = sym_cat
                binding.error_reason = sym_reason
                unresolved_imports.append(
                    UnresolvedImportItem(
                        source_file=pf.path,
                        source_module=pf.module_name,
                        line=binding.lineno,
                        col_offset=binding.col_offset,
                        import_statement=binding.stmt_text,
                        target_module=target_mod,
                        imported_name=binding.imported_name,
                        category=sym_cat,  # type: ignore[arg-type]
                        reason=sym_reason or "Imported symbol could not be resolved.",
                    )
                )
                unresolved_symbols.append(
                    UnresolvedSymbolItem(
                        source_file=pf.path,
                        source_module=pf.module_name,
                        line=binding.lineno,
                        col_offset=binding.col_offset,
                        scope=scope.qualname,
                        symbol=binding.imported_name,
                        target_module=target_mod,
                        reason=sym_reason or "Imported symbol could not be resolved.",
                    )
                )
                return

            if sub_entry is not None:
                binding.resolution_kind = "module"
                binding.target_module = sub_entry.parsed_file.module_name
                return

            assert exp_sym is not None
            binding.resolution_kind = "symbol"
            binding.resolved_symbol = exp_sym
            binding.target_module = exp_sym.module_name
            return

        # `import target_mod [as alias]`
        full_mod = binding.raw_module or ""
        target_mod, err_cat, err_reason = index.resolve_relative_module(pf, 0, full_mod)
        if err_cat is not None or target_mod is None:
            binding.resolution_kind = "unresolved"
            binding.error_category = err_cat
            binding.error_reason = err_reason
            unresolved_imports.append(
                UnresolvedImportItem(
                    source_file=pf.path,
                    source_module=pf.module_name,
                    line=binding.lineno,
                    col_offset=binding.col_offset,
                    import_statement=binding.stmt_text,
                    target_module=target_mod,
                    imported_name=None,
                    category=err_cat or "missing_module",  # type: ignore[arg-type]
                    reason=err_reason or "Imported module could not be resolved.",
                )
            )
            return

        if not binding.has_asname and "." in full_mod:
            # Unaliased `import pkg.helpers` binds root package `pkg` in scope
            root_pkg = full_mod.split(".", 1)[0]
            root_mod, root_cat, root_reason = index.resolve_relative_module(pf, 0, root_pkg)
            if root_cat is not None or root_mod is None:
                binding.resolution_kind = "unresolved"
                binding.error_category = root_cat
                binding.error_reason = root_reason
                unresolved_imports.append(
                    UnresolvedImportItem(
                        source_file=pf.path,
                        source_module=pf.module_name,
                        line=binding.lineno,
                        col_offset=binding.col_offset,
                        import_statement=binding.stmt_text,
                        target_module=full_mod,
                        imported_name=None,
                        category=root_cat or "namespace_package",  # type: ignore[arg-type]
                        reason=root_reason or "Root package could not be resolved.",
                    )
                )
                return
            binding.resolution_kind = "package_root"
            binding.target_module = root_mod
            binding.dotted_imports.add(full_mod)
            return

        binding.resolution_kind = "module"
        binding.target_module = target_mod

    def _resolve_base_name(
        self, start_scope: LexicalScope, name: str, lineno: int
    ) -> NameResolutionOutcome:
        """Resolve `name` referenced at `lineno` inside `start_scope` via conservative Python LEGB."""
        curr: Optional[LexicalScope] = start_scope
        skipped_class_has_binding = False

        while curr is not None:
            # Python class bodies are NOT enclosing lexical scopes for nested functions/methods/lambdas
            if curr.kind == "class" and curr is not start_scope:
                if name in curr.local_bound_names:
                    skipped_class_has_binding = True
                curr = curr.parent
                continue

            if curr.kind != "module" and name in curr.declared_globals:
                curr = curr.module_scope()
                continue

            if curr.kind != "module" and name in curr.declared_nonlocals:
                curr = curr.parent
                continue

            is_bound_here = (
                name in curr.local_bound_names
                or name in curr.import_bindings
                or name in curr.non_import_bindings
                or (curr.kind == "module" and name in curr.external_global_import_names)
            )

            if is_bound_here:
                non_imp = curr.non_import_bindings.get(name, [])
                imp_list = curr.import_bindings.get(name, [])

                if curr.kind != "module":
                    if name in curr.parameters:
                        return NameResolutionOutcome(
                            status="unresolved" if self._has_outer_import(curr, name) else "not_imported",
                            category="shadowed",
                            reason=f"Imported name '{name}' is shadowed by parameter in '{curr.qualname}'.",
                            shadowing_scope=curr.qualname,
                        )
                    if name in curr.nonlocal_mutations:
                        return NameResolutionOutcome(
                            status="unresolved" if imp_list or self._has_outer_import(curr, name) else "not_imported",
                            category="reassigned",
                            reason=f"Alias '{name}' in '{curr.qualname}' is mutated via 'nonlocal'.",
                            shadowing_scope=curr.qualname,
                        )
                    if non_imp:
                        tag = non_imp[0][1]
                        if tag == "comprehension_target":
                            cat, msg = "shadowed", f"Imported name '{name}' is shadowed by comprehension target in '{curr.qualname}'."
                        elif tag == "deleted_binding":
                            cat, msg = "deleted", f"Name '{name}' is deleted in '{curr.qualname}'."
                        elif tag in ("def", "class"):
                            cat, msg = "shadowed", f"Imported name '{name}' is shadowed by local {tag} '{name}' in '{curr.qualname}'."
                        else:
                            cat, msg = "reassigned", f"Name '{name}' is locally assigned or rebound in '{curr.qualname}'."
                        has_any_imp = bool(imp_list or self._has_outer_import(curr, name))
                        return NameResolutionOutcome(
                            status="unresolved" if has_any_imp else "not_imported",
                            category=cat,
                            reason=msg,
                            shadowing_scope=curr.qualname,
                        )
                    if len(imp_list) != 1:
                        return NameResolutionOutcome(
                            status="unresolved",
                            category="reassigned",
                            reason=f"Alias '{name}' has multiple import bindings in '{curr.qualname}'.",
                            shadowing_scope=curr.qualname,
                        )
                    binding = imp_list[0]
                    if curr.wildcard_lines and any(wl >= binding.lineno for wl in curr.wildcard_lines):
                        return NameResolutionOutcome(
                            status="unresolved",
                            category="wildcard",
                            reason=f"Alias '{name}' may be overwritten by wildcard import in '{curr.qualname}'.",
                            shadowing_scope=curr.qualname,
                        )
                    if binding.is_conditional:
                        return NameResolutionOutcome(
                            status="unresolved",
                            category="conditional",
                            reason=f"Import '{binding.stmt_text}' for '{name}' is conditional.",
                            shadowing_scope=curr.qualname,
                        )
                    if self._is_referenced_before_import(start_scope, curr, lineno, binding.lineno):
                        return NameResolutionOutcome(
                            status="unresolved",
                            category="unproven",
                            reason=f"'{name}' is referenced before local import executes on line {binding.lineno}.",
                            shadowing_scope=curr.qualname,
                        )
                    return self._outcome_from_binding(binding)

                # Module scope
                if name in curr.external_global_mutations:
                    if imp_list or name in curr.external_global_import_names:
                        return NameResolutionOutcome(
                            status="unresolved",
                            category="reassigned",
                            reason=f"Module-level alias '{name}' is mutated via 'global' in a function.",
                            shadowing_scope="<module>",
                        )
                    return NameResolutionOutcome(status="not_imported")

                if non_imp:
                    if imp_list:
                        if any(t == "deleted_binding" for _, t, _ in non_imp):
                            cat = "deleted"
                            msg = f"Module-level alias '{name}' is deleted with 'del'."
                        elif any(t in ("def", "class") for _, t, _ in non_imp):
                            cat = "shadowed"
                            msg = f"Module-level alias '{name}' is overwritten by module {non_imp[0][1]} '{name}'."
                        else:
                            cat = "reassigned"
                            msg = f"Module-level alias '{name}' is reassigned in module scope."
                        return NameResolutionOutcome(
                            status="unresolved",
                            category=cat,
                            reason=msg,
                            shadowing_scope="<module>",
                        )
                    return NameResolutionOutcome(status="not_imported")

                if not imp_list:
                    return NameResolutionOutcome(status="not_imported")

                if len(imp_list) > 1:
                    # Wait: allow multiple identical-root dotted package imports (`import pkg.a` + `import pkg.b`)
                    if all(b.resolution_kind == "package_root" for b in imp_list) and not any(
                        b.is_conditional for b in imp_list
                    ):
                        combined_dotted: Set[str] = set()
                        for b in imp_list:
                            combined_dotted.update(b.dotted_imports)
                        earliest = min(b.lineno for b in imp_list)
                        if curr.wildcard_lines and any(wl >= earliest for wl in curr.wildcard_lines):
                            return NameResolutionOutcome(
                                status="unresolved",
                                category="wildcard",
                                reason=f"Package binding '{name}' may be overwritten by wildcard import.",
                                shadowing_scope="<module>",
                            )
                        if self._is_referenced_before_import(start_scope, curr, lineno, earliest):
                            return NameResolutionOutcome(
                                status="unresolved",
                                category="unproven",
                                reason=f"'{name}' is referenced before import executes.",
                                shadowing_scope="<module>",
                            )
                        merged = ImportBinding(
                            local_name=imp_list[0].local_name,
                            is_from=False,
                            raw_module=imp_list[0].raw_module,
                            imported_name=imp_list[0].imported_name,
                            level=0,
                            lineno=earliest,
                            col_offset=imp_list[0].col_offset,
                            stmt_text=imp_list[0].stmt_text,
                            is_conditional=False,
                            target_module=imp_list[0].target_module,
                            resolution_kind="package_root",
                            has_asname=False,
                            dotted_imports=combined_dotted,
                        )
                        return NameResolutionOutcome(status="resolved_package_root", binding=merged)

                    return NameResolutionOutcome(
                        status="unresolved",
                        category="reassigned",
                        reason=f"Alias '{name}' has multiple module-level import bindings.",
                        shadowing_scope="<module>",
                    )

                binding = imp_list[0]
                if curr.wildcard_lines and any(wl >= binding.lineno for wl in curr.wildcard_lines):
                    return NameResolutionOutcome(
                        status="unresolved",
                        category="wildcard",
                        reason=f"Module-level alias '{name}' may be overwritten by wildcard import.",
                        shadowing_scope="<module>",
                    )
                if binding.is_conditional:
                    return NameResolutionOutcome(
                        status="unresolved",
                        category="conditional",
                        reason=f"Module-level import '{binding.stmt_text}' for '{name}' is conditional.",
                        shadowing_scope="<module>",
                    )
                if self._is_referenced_before_import(start_scope, curr, lineno, binding.lineno):
                    return NameResolutionOutcome(
                        status="unresolved",
                        category="unproven",
                        reason=f"'{name}' is referenced before module import executes on line {binding.lineno}.",
                        shadowing_scope="<module>",
                    )
                return self._outcome_from_binding(binding)

            curr = curr.parent

        if skipped_class_has_binding:
            return NameResolutionOutcome(
                status="unresolved",
                category="class_scope_not_enclosing",
                reason=f"Binding '{name}' in enclosing class body is not in the lexical scope of method '{start_scope.qualname}'.",
            )
        return NameResolutionOutcome(status="not_imported")

    @staticmethod
    def _is_referenced_before_import(
        start_scope: LexicalScope,
        binding_scope: LexicalScope,
        lineno: int,
        import_lineno: int,
    ) -> bool:
        if binding_scope is start_scope:
            return lineno <= import_lineno
        if binding_scope.kind == "module" and start_scope.kind in ("comprehension", "lambda"):
            curr: Optional[LexicalScope] = start_scope
            while curr is not None and curr.kind in ("comprehension", "lambda"):
                curr = curr.parent
            if curr is binding_scope:
                return lineno <= import_lineno
        return False

    def _collect_mutated_module_attrs(
        self,
        parsed_files: Sequence[ParsedProjectFile],
        scope_builders: Dict[str, _ScopeTreeBuilder],
        module_roots: Dict[str, LexicalScope],
        index: ModuleIndex,
    ) -> Set[Tuple[str, Optional[str]]]:
        mutated: Set[Tuple[str, Optional[str]]] = set()

        def resolve_module_chain(scope: LexicalScope, parts: List[str], lineno: int) -> Optional[str]:
            if not parts:
                return None
            outcome = self._resolve_base_name(scope, parts[0], lineno)
            if outcome.binding is None or outcome.status not in ("resolved_module", "resolved_package_root"):
                return None
            curr_mod = outcome.binding.target_module
            if curr_mod is None:
                return None
            for idx in range(1, len(parts)):
                _, sub_entry, sym_cat, _ = self._resolve_export_symbol(index, curr_mod, parts[idx])
                if sym_cat is not None or sub_entry is None:
                    return None
                curr_mod = sub_entry.parsed_file.module_name
            return curr_mod

        def walk_expr(node: ast.AST, scope: LexicalScope, node_to_scope: Dict[int, LexicalScope]) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    walk_expr(dec, scope, node_to_scope)
                for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                    walk_expr(d, scope, node_to_scope)
                fn_scope = node_to_scope.get(id(node), scope)
                for stmt in node.body:
                    walk_expr(stmt, fn_scope, node_to_scope)
                return
            if isinstance(node, ast.ClassDef):
                for expr in list(node.decorator_list) + list(node.bases) + [kw.value for kw in node.keywords]:
                    walk_expr(expr, scope, node_to_scope)
                cls_scope = node_to_scope.get(id(node), scope)
                for stmt in node.body:
                    walk_expr(stmt, cls_scope, node_to_scope)
                return
            if isinstance(node, ast.Lambda):
                for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                    walk_expr(d, scope, node_to_scope)
                lam_scope = node_to_scope.get(id(node), scope)
                walk_expr(node.body, lam_scope, node_to_scope)
                return
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                if node.generators:
                    walk_expr(node.generators[0].iter, scope, node_to_scope)
                comp_scope = node_to_scope.get(id(node), scope)
                for idx, gen in enumerate(node.generators):
                    if idx > 0:
                        walk_expr(gen.iter, comp_scope, node_to_scope)
                    for if_expr in gen.ifs:
                        walk_expr(if_expr, comp_scope, node_to_scope)
                if isinstance(node, ast.DictComp):
                    walk_expr(node.key, comp_scope, node_to_scope)
                    walk_expr(node.value, comp_scope, node_to_scope)
                else:
                    walk_expr(node.elt, comp_scope, node_to_scope)
                return

            if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                parts = self._extract_attr_chain(node)
                if parts and len(parts) >= 2:
                    target_mod = resolve_module_chain(scope, parts[:-1], node.lineno)
                    if target_mod is not None:
                        mutated.add((target_mod, parts[-1]))
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("setattr", "delattr")
                and not self._is_shadowed_local_name(scope, node.func.id)
                and node.args
            ):
                parts = self._extract_attr_chain(node.args[0])
                if parts:
                    target_mod = resolve_module_chain(scope, parts, node.lineno)
                    if target_mod is not None:
                        if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                            mutated.add((target_mod, node.args[1].value))
                        else:
                            mutated.add((target_mod, None))

            for child in ast.iter_child_nodes(node):
                walk_expr(child, scope, node_to_scope)

        for pf in parsed_files:
            if pf.tree is None:
                continue
            walk_expr(pf.tree, module_roots[pf.path], scope_builders[pf.path].node_to_scope)

        return mutated

    def _has_outer_import(self, scope: LexicalScope, name: str) -> bool:
        curr = scope.parent
        while curr is not None:
            if curr.kind == "class":
                curr = curr.parent
                continue
            if name in curr.import_bindings:
                return True
            curr = curr.parent
        return False

    @staticmethod
    def _outcome_from_binding(binding: ImportBinding) -> NameResolutionOutcome:
        if binding.resolution_kind == "module":
            return NameResolutionOutcome(status="resolved_module", binding=binding)
        if binding.resolution_kind == "package_root":
            return NameResolutionOutcome(status="resolved_package_root", binding=binding)
        if binding.resolution_kind == "symbol":
            return NameResolutionOutcome(status="resolved_symbol", binding=binding)
        return NameResolutionOutcome(
            status="unresolved",
            binding=binding,
            category=binding.error_category or "missing_module",
            reason=binding.error_reason or "Import target could not be resolved.",
        )

    @staticmethod
    def _extract_attr_chain(expr: ast.AST) -> Optional[List[str]]:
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

    @staticmethod
    def _lookup_target_complexity(
        file_analyses: Dict[str, AnalyzeResponse],
        target_file: str,
        symbol_name: str,
    ) -> Tuple[Optional[str], Optional[str]]:
        analysis = file_analyses.get(target_file)
        if analysis is None:
            return None, None
        for func_dict in analysis.function_analyses:
            if func_dict.get("name") == symbol_name or func_dict.get("qualified_name") == symbol_name:
                return func_dict.get("time_complexity"), func_dict.get("space_complexity")
        return None, None

    def _detect_dynamic_import_call(
        self, scope: LexicalScope, call_node: ast.Call
    ) -> Optional[str]:
        if isinstance(call_node.func, ast.Name) and call_node.func.id == "__import__":
            if not self._is_shadowed_local_name(scope, "__import__"):
                return "__import__(...)"
        parts = self._extract_attr_chain(call_node.func)
        if len(parts or []) == 2 and parts[1] == "import_module":
            res = self._resolve_base_name(scope, parts[0], call_node.lineno)
            if res.binding is not None and not res.binding.is_from and (res.binding.raw_module or "") == "importlib":
                return f"{parts[0]}.import_module(...)"
        if len(parts or []) == 1:
            name = parts[0]  # type: ignore[index]
            res = self._resolve_base_name(scope, name, call_node.lineno)
            if (
                res.binding is not None
                and res.binding.is_from
                and res.binding.raw_module == "importlib"
                and res.binding.imported_name == "import_module"
            ):
                return f"{name}(...)"
        return None

    @staticmethod
    def _is_shadowed_local_name(scope: LexicalScope, name: str) -> bool:
        curr: Optional[LexicalScope] = scope
        while curr is not None:
            if curr.kind == "class" and curr is not scope:
                curr = curr.parent
                continue
            if name in curr.local_bound_names:
                return True
            curr = curr.parent
        return False

    def _walk_calls_in_node(
        self,
        node: ast.AST,
        current_scope: LexicalScope,
        pf: ParsedProjectFile,
        node_to_scope: Dict[int, LexicalScope],
        index: ModuleIndex,
        file_analyses: Dict[str, AnalyzeResponse],
        scc_by_module: Dict[str, int],
        mutated_module_attrs: Set[Tuple[str, Optional[str]]],
        verified_calls: List[VerifiedCrossModuleCall],
        unresolved_imports: List[UnresolvedImportItem],
        unresolved_symbols: List[UnresolvedSymbolItem],
        unresolved_calls: List[UnresolvedProjectCallItem],
    ) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                self._walk_calls_in_node(
                    dec, current_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                    mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                )
            for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                self._walk_calls_in_node(
                    d, current_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                    mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                )
            fn_scope = node_to_scope.get(id(node), current_scope)
            for stmt in node.body:
                self._walk_calls_in_node(
                    stmt, fn_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                    mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                )
            return

        if isinstance(node, ast.ClassDef):
            for expr in list(node.decorator_list) + list(node.bases) + [kw.value for kw in node.keywords]:
                self._walk_calls_in_node(
                    expr, current_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                    mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                )
            cls_scope = node_to_scope.get(id(node), current_scope)
            for stmt in node.body:
                self._walk_calls_in_node(
                    stmt, cls_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                    mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                )
            return

        if isinstance(node, ast.Lambda):
            for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                self._walk_calls_in_node(
                    d, current_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                    mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                )
            lam_scope = node_to_scope.get(id(node), current_scope)
            self._walk_calls_in_node(
                node.body, lam_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
            )
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            if node.generators:
                self._walk_calls_in_node(
                    node.generators[0].iter, current_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                    mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                )
            comp_scope = node_to_scope.get(id(node), current_scope)
            for idx, gen in enumerate(node.generators):
                if idx > 0:
                    self._walk_calls_in_node(
                        gen.iter, comp_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                        mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                    )
                for if_expr in gen.ifs:
                    self._walk_calls_in_node(
                        if_expr, comp_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                        mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                    )
            if isinstance(node, ast.DictComp):
                self._walk_calls_in_node(
                    node.key, comp_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                    mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                )
                self._walk_calls_in_node(
                    node.value, comp_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                    mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                )
            else:
                self._walk_calls_in_node(
                    node.elt, comp_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                    mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
                )
            return

        if isinstance(node, ast.Call):
            self._analyze_call_site(
                node=node,
                scope=current_scope,
                pf=pf,
                index=index,
                file_analyses=file_analyses,
                scc_by_module=scc_by_module,
                mutated_module_attrs=mutated_module_attrs,
                verified_calls=verified_calls,
                unresolved_imports=unresolved_imports,
                unresolved_symbols=unresolved_symbols,
                unresolved_calls=unresolved_calls,
            )

        for child in ast.iter_child_nodes(node):
            self._walk_calls_in_node(
                child, current_scope, pf, node_to_scope, index, file_analyses, scc_by_module,
                mutated_module_attrs, verified_calls, unresolved_imports, unresolved_symbols, unresolved_calls,
            )

    def _analyze_call_site(
        self,
        node: ast.Call,
        scope: LexicalScope,
        pf: ParsedProjectFile,
        index: ModuleIndex,
        file_analyses: Dict[str, AnalyzeResponse],
        scc_by_module: Dict[str, int],
        mutated_module_attrs: Set[Tuple[str, Optional[str]]],
        verified_calls: List[VerifiedCrossModuleCall],
        unresolved_imports: List[UnresolvedImportItem],
        unresolved_symbols: List[UnresolvedSymbolItem],
        unresolved_calls: List[UnresolvedProjectCallItem],
    ) -> None:
        dyn = self._detect_dynamic_import_call(scope, node)
        if dyn is not None:
            try:
                stmt_expr = ast.unparse(node)
            except Exception:
                stmt_expr = dyn
            unresolved_imports.append(
                UnresolvedImportItem(
                    source_file=pf.path,
                    source_module=pf.module_name,
                    line=node.lineno,
                    col_offset=node.col_offset,
                    import_statement=stmt_expr,
                    target_module=None,
                    imported_name=None,
                    category="dynamic_import",
                    reason="Dynamic import call cannot be resolved statically without executing code.",
                )
            )
            unresolved_calls.append(
                UnresolvedProjectCallItem(
                    source_file=pf.path,
                    source_module=pf.module_name,
                    line=node.lineno,
                    col_offset=node.col_offset,
                    caller_scope=scope.qualname,
                    call_expression=stmt_expr,
                    category="dynamic_import",
                    reason="Dynamic import invocation is unsupported for static cross-module resolution.",
                )
            )
            return

        parts = self._extract_attr_chain(node.func)
        if parts is None:
            return

        base_name = parts[0]
        outcome = self._resolve_base_name(scope, base_name, node.lineno)

        if outcome.status == "not_imported":
            return

        expr_text = ".".join(parts)

        if outcome.status == "unresolved":
            unresolved_calls.append(
                UnresolvedProjectCallItem(
                    source_file=pf.path,
                    source_module=pf.module_name,
                    line=node.lineno,
                    col_offset=node.col_offset,
                    caller_scope=scope.qualname,
                    call_expression=expr_text,
                    category=outcome.category or "unproven",
                    reason=outcome.reason or "Call target cannot be safely resolved across modules.",
                )
            )
            return

        def _is_mutated_attr(target_mod: str, attr_name: str) -> bool:
            return (target_mod, attr_name) in mutated_module_attrs or (target_mod, None) in mutated_module_attrs

        # Cyclic module-level call check
        def _is_cyclic_module_level_call(target_mod: str) -> bool:
            src_scc = scc_by_module.get(pf.module_name)
            dst_scc = scc_by_module.get(target_mod)
            return (
                src_scc is not None
                and src_scc == dst_scc
                and target_mod != pf.module_name
                and scope.kind == "module"
            )

        if outcome.status == "resolved_symbol":
            assert outcome.binding is not None and outcome.binding.resolved_symbol is not None
            sym = outcome.binding.resolved_symbol
            if sym.file_path == pf.path:
                return
            if _is_cyclic_module_level_call(sym.module_name):
                unresolved_calls.append(
                    UnresolvedProjectCallItem(
                        source_file=pf.path,
                        source_module=pf.module_name,
                        line=node.lineno,
                        col_offset=node.col_offset,
                        caller_scope=scope.qualname,
                        call_expression=expr_text,
                        category="cyclic_or_unproven",
                        reason=f"Module-level call to '{sym.module_name}.{sym.name}' participates in an import cycle.",
                    )
                )
                return

            if _is_mutated_attr(sym.module_name, sym.name):
                unresolved_calls.append(
                    UnresolvedProjectCallItem(
                        source_file=pf.path,
                        source_module=pf.module_name,
                        line=node.lineno,
                        col_offset=node.col_offset,
                        caller_scope=scope.qualname,
                        call_expression=expr_text,
                        category="reassigned",
                        reason=f"Module attribute '{sym.module_name}.{sym.name}' is reassigned or mutated.",
                    )
                )
                return

            if len(parts) == 1:
                if sym.kind in ("function", "async_function", "generator", "async_generator", "class"):
                    t_comp, s_comp = self._lookup_target_complexity(file_analyses, sym.file_path, sym.name)
                    verified_calls.append(
                        VerifiedCrossModuleCall(
                            caller_file=pf.path,
                            caller_module=pf.module_name,
                            caller_scope=scope.qualname,
                            caller_line=node.lineno,
                            caller_col=node.col_offset,
                            expression=expr_text,
                            target_file=sym.file_path,
                            target_module=sym.module_name,
                            target_symbol=sym.name,
                            target_kind=sym.kind,
                            target_line=sym.lineno,
                            resolution_kind="imported_symbol_call",
                            target_time_complexity=t_comp,
                            target_space_complexity=s_comp,
                        )
                    )
                else:
                    unresolved_calls.append(
                        UnresolvedProjectCallItem(
                            source_file=pf.path,
                            source_module=pf.module_name,
                            line=node.lineno,
                            col_offset=node.col_offset,
                            caller_scope=scope.qualname,
                            call_expression=expr_text,
                            category="unproven",
                            reason=f"Imported symbol '{sym.name}' from '{sym.module_name}' is not statically proven callable.",
                        )
                    )
                return

            # `ImportedClass.static_or_class_method(...)`
            if sym.kind == "class" and len(parts) == 2:
                method_name = parts[1]
                m_exp: Optional[ClassMethodExport] = sym.class_methods.get(method_name)
                if m_exp is not None and not m_exp.is_ambiguous and not m_exp.is_conditional and m_exp.kind in (
                    "static_method",
                    "class_method",
                ):
                    qual_target = f"{sym.name}.{method_name}"
                    t_comp, s_comp = self._lookup_target_complexity(file_analyses, sym.file_path, qual_target)
                    verified_calls.append(
                        VerifiedCrossModuleCall(
                            caller_file=pf.path,
                            caller_module=pf.module_name,
                            caller_scope=scope.qualname,
                            caller_line=node.lineno,
                            caller_col=node.col_offset,
                            expression=expr_text,
                            target_file=sym.file_path,
                            target_module=sym.module_name,
                            target_symbol=qual_target,
                            target_kind=m_exp.kind,
                            target_line=m_exp.lineno,
                            resolution_kind="class_method_call",
                            target_time_complexity=t_comp,
                            target_space_complexity=s_comp,
                        )
                    )
                    return

            unresolved_calls.append(
                UnresolvedProjectCallItem(
                    source_file=pf.path,
                    source_module=pf.module_name,
                    line=node.lineno,
                    col_offset=node.col_offset,
                    caller_scope=scope.qualname,
                    call_expression=expr_text,
                    category="dynamic",
                    reason=f"Attribute call '{expr_text}' on imported symbol '{sym.name}' cannot be resolved statically.",
                )
            )
            return

        # `resolved_module` or `resolved_package_root`
        assert outcome.binding is not None and outcome.binding.target_module is not None
        if len(parts) == 1:
            unresolved_calls.append(
                UnresolvedProjectCallItem(
                    source_file=pf.path,
                    source_module=pf.module_name,
                    line=node.lineno,
                    col_offset=node.col_offset,
                    caller_scope=scope.qualname,
                    call_expression=expr_text,
                    category="unproven",
                    reason=f"Module '{outcome.binding.target_module}' is not directly callable.",
                )
            )
            return

        # Walk package submodule chain if `resolved_package_root` or package `__init__.py`
        curr_module = outcome.binding.target_module
        attr_idx = 1

        while attr_idx < len(parts):
            attr = parts[attr_idx]
            curr_entry = index.modules.get(curr_module)
            if curr_entry is None:
                break

            candidate_sub = f"{curr_module}.{attr}"
            exp_sym, sub_entry, sym_cat, sym_reason = self._resolve_export_symbol(
                index, curr_module, attr
            )

            # Check if attr is a submodule (either re-exported in __init__ or explicitly imported via dotted import)
            can_access_submodule = (
                sub_entry is not None
                and (
                    outcome.status == "resolved_package_root"
                    and (
                        candidate_sub in outcome.binding.dotted_imports
                        or any(d.startswith(f"{candidate_sub}.") for d in outcome.binding.dotted_imports)
                    )
                    or attr in curr_entry.exports
                )
            )

            if sub_entry is not None and sym_cat is None:
                if not can_access_submodule and attr not in curr_entry.exports:
                    unresolved_calls.append(
                        UnresolvedProjectCallItem(
                            source_file=pf.path,
                            source_module=pf.module_name,
                            line=node.lineno,
                            col_offset=node.col_offset,
                            caller_scope=scope.qualname,
                            call_expression=expr_text,
                            category="unproven",
                            reason=f"Submodule '{candidate_sub}' was not imported by '{pf.module_name}' or re-exported by '{curr_module}'.",
                        )
                    )
                    return
                if attr_idx == len(parts) - 1:
                    unresolved_calls.append(
                        UnresolvedProjectCallItem(
                            source_file=pf.path,
                            source_module=pf.module_name,
                            line=node.lineno,
                            col_offset=node.col_offset,
                            caller_scope=scope.qualname,
                            call_expression=expr_text,
                            category="unproven",
                            reason=f"Target '{candidate_sub}' is a module and is not directly callable.",
                        )
                    )
                    return
                curr_module = sub_entry.parsed_file.module_name
                attr_idx += 1
                continue

            if sym_cat is not None:
                unresolved_symbols.append(
                    UnresolvedSymbolItem(
                        source_file=pf.path,
                        source_module=pf.module_name,
                        line=node.lineno,
                        col_offset=node.col_offset,
                        scope=scope.qualname,
                        symbol=attr,
                        target_module=curr_module,
                        reason=sym_reason or "Target symbol is unresolved.",
                    )
                )
                unresolved_calls.append(
                    UnresolvedProjectCallItem(
                        source_file=pf.path,
                        source_module=pf.module_name,
                        line=node.lineno,
                        col_offset=node.col_offset,
                        caller_scope=scope.qualname,
                        call_expression=expr_text,
                        category=sym_cat,
                        reason=sym_reason or "Target symbol could not be resolved.",
                    )
                )
                return

            assert exp_sym is not None
            if exp_sym.file_path == pf.path:
                return
            if _is_cyclic_module_level_call(exp_sym.module_name):
                unresolved_calls.append(
                    UnresolvedProjectCallItem(
                        source_file=pf.path,
                        source_module=pf.module_name,
                        line=node.lineno,
                        col_offset=node.col_offset,
                        caller_scope=scope.qualname,
                        call_expression=expr_text,
                        category="cyclic_or_unproven",
                        reason=f"Module-level call to '{exp_sym.module_name}.{exp_sym.name}' participates in an import cycle.",
                    )
                )
                return

            if _is_mutated_attr(exp_sym.module_name, exp_sym.name):
                unresolved_calls.append(
                    UnresolvedProjectCallItem(
                        source_file=pf.path,
                        source_module=pf.module_name,
                        line=node.lineno,
                        col_offset=node.col_offset,
                        caller_scope=scope.qualname,
                        call_expression=expr_text,
                        category="reassigned",
                        reason=f"Module attribute '{exp_sym.module_name}.{exp_sym.name}' is reassigned or mutated.",
                    )
                )
                return

            if attr_idx == len(parts) - 1:
                if exp_sym.kind in ("function", "async_function", "generator", "async_generator", "class"):
                    res_kind = (
                        "qualified_module_call"
                        if outcome.status == "resolved_package_root"
                        else "module_alias_attribute"
                    )
                    t_comp, s_comp = self._lookup_target_complexity(
                        file_analyses, exp_sym.file_path, exp_sym.name
                    )
                    verified_calls.append(
                        VerifiedCrossModuleCall(
                            caller_file=pf.path,
                            caller_module=pf.module_name,
                            caller_scope=scope.qualname,
                            caller_line=node.lineno,
                            caller_col=node.col_offset,
                            expression=expr_text,
                            target_file=exp_sym.file_path,
                            target_module=exp_sym.module_name,
                            target_symbol=exp_sym.name,
                            target_kind=exp_sym.kind,
                            target_line=exp_sym.lineno,
                            resolution_kind=res_kind,
                            target_time_complexity=t_comp,
                            target_space_complexity=s_comp,
                        )
                    )
                    return

            if attr_idx == len(parts) - 2 and exp_sym.kind == "class":
                method_name = parts[-1]
                m_exp = exp_sym.class_methods.get(method_name)
                if m_exp is not None and not m_exp.is_ambiguous and not m_exp.is_conditional and m_exp.kind in (
                    "static_method",
                    "class_method",
                ):
                    qual_target = f"{exp_sym.name}.{method_name}"
                    t_comp, s_comp = self._lookup_target_complexity(
                        file_analyses, exp_sym.file_path, qual_target
                    )
                    verified_calls.append(
                        VerifiedCrossModuleCall(
                            caller_file=pf.path,
                            caller_module=pf.module_name,
                            caller_scope=scope.qualname,
                            caller_line=node.lineno,
                            caller_col=node.col_offset,
                            expression=expr_text,
                            target_file=exp_sym.file_path,
                            target_module=exp_sym.module_name,
                            target_symbol=qual_target,
                            target_kind=m_exp.kind,
                            target_line=m_exp.lineno,
                            resolution_kind="class_method_call",
                            target_time_complexity=t_comp,
                            target_space_complexity=s_comp,
                        )
                    )
                    return

            unresolved_calls.append(
                UnresolvedProjectCallItem(
                    source_file=pf.path,
                    source_module=pf.module_name,
                    line=node.lineno,
                    col_offset=node.col_offset,
                    caller_scope=scope.qualname,
                    call_expression=expr_text,
                    category="dynamic",
                    reason=f"Call expression '{expr_text}' cannot be statically verified across module boundaries.",
                )
            )
            return

    def _compute_aggregate_statistics(
        self,
        parsed_files: Sequence[ParsedProjectFile],
        file_results: Sequence[ProjectFileResult],
        index: ModuleIndex,
        verified_calls: Sequence[VerifiedCrossModuleCall],
        unresolved_imports: Sequence[UnresolvedImportItem],
        unresolved_symbols: Sequence[UnresolvedSymbolItem],
        unresolved_calls: Sequence[UnresolvedProjectCallItem],
        cyclic_groups: Sequence[List[str]],
    ) -> ProjectAggregateStatistics:
        total_functions = 0
        total_classes = 0
        total_loops = 0
        total_conditionals = 0
        total_operations = 0
        total_comprehensions = 0

        for pf, fr in zip(parsed_files, file_results):
            if pf.tree is not None:
                total_classes += sum(1 for n in ast.walk(pf.tree) if isinstance(n, ast.ClassDef))
            if fr.analysis is not None:
                st = fr.analysis.statistics
                total_functions += st.function_count
                total_loops += st.loop_count
                total_conditionals += st.conditional_count
                total_operations += st.operation_count
                total_comprehensions += st.comprehension_count

        external_count = sum(1 for item in unresolved_imports if item.category == "external_dependency")

        return ProjectAggregateStatistics(
            total_files=len(parsed_files),
            parsed_files=len(parsed_files),
            failed_files=0,
            package_count=len(index.regular_packages),
            initializer_count=sum(1 for pf in parsed_files if pf.is_package_init),
            total_functions=total_functions,
            total_classes=total_classes,
            total_loops=total_loops,
            total_conditionals=total_conditionals,
            total_operations=total_operations,
            total_comprehensions=total_comprehensions,
            verified_cross_module_call_count=len(verified_calls),
            unresolved_import_count=len(unresolved_imports),
            unresolved_symbol_count=len(unresolved_symbols),
            unresolved_call_count=len(unresolved_calls),
            external_dependency_count=external_count,
            cyclic_import_groups=[list(g) for g in cyclic_groups],
        )

    @staticmethod
    def _build_limitations(
        index: ModuleIndex,
        unresolved_imports: Sequence[UnresolvedImportItem],
        unresolved_symbols: Sequence[UnresolvedSymbolItem],
        unresolved_calls: Sequence[UnresolvedProjectCallItem],
        cyclic_groups: Sequence[List[str]],
    ) -> List[str]:
        limitations = [
            "Project-wide Big-O complexity is not composed across module boundaries; inspect individual file results."
        ]
        if index.namespace_packages:
            pkgs = ", ".join(sorted(index.namespace_packages))
            limitations.append(
                f"Directories without __init__.py ({pkgs}) are treated as ambiguous namespace packages and not resolved statically."
            )
        if index.colliding_names:
            cols = ", ".join(sorted(index.colliding_names))
            limitations.append(
                f"Module/package path collisions detected ({cols}); conflicting imports remain unresolved."
            )
        if cyclic_groups:
            cycles = "; ".join(" -> ".join(g) for g in cyclic_groups)
            limitations.append(
                f"Cyclic import groups detected ({cycles}); order-dependent module-level bindings remain unresolved."
            )
        if unresolved_imports or unresolved_symbols or unresolved_calls:
            limitations.append(
                "One or more imports, symbols, or cross-module calls could not be proven statically and remain unresolved."
            )
        return limitations

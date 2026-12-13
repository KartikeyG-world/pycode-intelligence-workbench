import ast
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.function_index import (
    _function_annotations,
    annotations_evaluated_eagerly,
    bound_names,
    iter_compound_suites,
)
from app.schemas.analysis import SyntaxErrorInfo
from app.schemas.project_analysis import (
    MAX_PROJECT_AST_NODES,
    ProjectValidationError,
    is_initializer_path,
)

STDLIB_MODULES: frozenset[str] = frozenset(getattr(sys, "stdlib_module_names", ()))


def iter_scope_binding_nodes(
    statements: List[ast.stmt], *, eager_annotations: bool
) -> List[Tuple[ast.AST, bool]]:
    """Collect ``(node, is_conditional)`` staying inside one lexical scope."""
    collected: List[Tuple[ast.AST, bool]] = []

    def walk_expr_tree(expr: ast.AST, conditional: bool) -> None:
        stack: List[ast.AST] = [expr]
        while stack:
            cur = stack.pop()
            collected.append((cur, conditional))
            if isinstance(cur, ast.Lambda):
                children: List[ast.AST] = list(cur.args.defaults)
                children.extend(d for d in cur.args.kw_defaults if d is not None)
                stack.extend(children)
            else:
                stack.extend(ast.iter_child_nodes(cur))

    def walk_stmt_list(stmts: List[ast.stmt], conditional: bool) -> None:
        for stmt in stmts:
            collected.append((stmt, conditional))
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                exprs: List[ast.AST] = list(stmt.decorator_list) + list(stmt.args.defaults)
                exprs.extend(d for d in stmt.args.kw_defaults if d is not None)
                if eager_annotations:
                    exprs.extend(_function_annotations(stmt))
                for expr in exprs:
                    walk_expr_tree(expr, conditional)
            elif isinstance(stmt, ast.ClassDef):
                exprs = list(stmt.decorator_list) + list(stmt.bases) + [kw.value for kw in stmt.keywords]
                for expr in exprs:
                    walk_expr_tree(expr, conditional)
            elif isinstance(stmt, (ast.If, ast.While, ast.For, ast.AsyncFor)):
                if isinstance(stmt, ast.If):
                    walk_expr_tree(stmt.test, conditional)
                elif isinstance(stmt, ast.While):
                    walk_expr_tree(stmt.test, conditional)
                else:
                    walk_expr_tree(stmt.target, conditional)
                    walk_expr_tree(stmt.iter, conditional)
                for suite in iter_compound_suites(stmt):
                    walk_stmt_list(suite, conditional=True)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                for item in stmt.items:
                    walk_expr_tree(item.context_expr, conditional)
                    if item.optional_vars is not None:
                        walk_expr_tree(item.optional_vars, conditional)
                for suite in iter_compound_suites(stmt):
                    walk_stmt_list(suite, conditional=conditional)
            elif isinstance(stmt, ast.Match):
                walk_expr_tree(stmt.subject, conditional)
                for case in stmt.cases:
                    walk_expr_tree(case.pattern, True)
                    if case.guard is not None:
                        walk_expr_tree(case.guard, True)
                    walk_stmt_list(case.body, conditional=True)
            elif isinstance(stmt, ast.AnnAssign):
                walk_expr_tree(stmt.target, conditional)
                if eager_annotations:
                    walk_expr_tree(stmt.annotation, conditional)
                if stmt.value is not None:
                    walk_expr_tree(stmt.value, conditional)
            else:
                suites = list(iter_compound_suites(stmt))
                if suites:
                    if hasattr(stmt, "handlers"):
                        for handler in getattr(stmt, "handlers", []):
                            if getattr(handler, "type", None) is not None:
                                walk_expr_tree(handler.type, True)
                            collected.append((handler, True))
                    for suite in suites:
                        walk_stmt_list(suite, conditional=True)
                else:
                    for child in ast.iter_child_nodes(stmt):
                        walk_expr_tree(child, conditional)

    walk_stmt_list(statements, conditional=False)
    return collected


def count_ast_nodes_iterative(tree: ast.AST) -> int:
    """Count AST nodes iteratively to avoid recursion-depth issues."""
    count = 0
    stack: List[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        count += 1
        stack.extend(ast.iter_child_nodes(node))
    return count


def module_name_from_path(path: str) -> Tuple[str, str, bool]:
    """Derive (module_name, package_name, is_package_init) from a validated POSIX path."""
    parts = path.split("/")
    filename = parts[-1]
    if filename == "__init__.py":
        pkg_parts = parts[:-1]
        if not pkg_parts:
            return "__init__", "", True
        mod_name = ".".join(pkg_parts)
        return mod_name, mod_name, True

    stem = filename[:-3]
    pkg_parts = parts[:-1]
    pkg_name = ".".join(pkg_parts)
    mod_name = ".".join([*pkg_parts, stem]) if pkg_parts else stem
    return mod_name, pkg_name, False


@dataclass
class ParsedProjectFile:
    path: str
    code: str
    module_name: str
    package_name: str
    is_package_init: bool
    is_empty_init: bool
    byte_count: int
    line_count: int
    ast_node_count: int
    tree: Optional[ast.AST] = None
    error: Optional[SyntaxErrorInfo] = None


def parse_project_files(
    files: Sequence[Any],
    parser: Optional[SafeASTParser] = None,
) -> Tuple[List[ParsedProjectFile], int, int, int]:
    """Safely parse all submitted project files in memory without disk or execution access.

    Preserves SafeASTParser per-file limits (bytes, lines, AST nodes, depth, UTF-8,
    syntax errors) and enforces the aggregate project AST-node limit across parsed files.
    """
    ast_parser = parser or SafeASTParser()
    parsed: List[ParsedProjectFile] = []
    total_bytes = 0
    total_lines = 0
    total_ast_nodes = 0

    for item in files:
        if isinstance(item, dict):
            path = item["path"]
            code = item["code"]
        else:
            path = item.path
            code = item.code

        try:
            byte_count = len(code.encode("utf-8"))
        except UnicodeEncodeError:
            byte_count = 0
        line_count = len(code.splitlines())
        total_bytes += byte_count
        total_lines += line_count

        mod_name, pkg_name, is_init = module_name_from_path(path)
        is_empty_init = is_init and not code.strip()

        tree, syntax_error = ast_parser.parse_code(code)
        node_count = 0
        if tree is not None:
            node_count = count_ast_nodes_iterative(tree)
            total_ast_nodes += node_count
            if total_ast_nodes > MAX_PROJECT_AST_NODES:
                raise ProjectValidationError(
                    f"Project exceeds maximum aggregate AST node limit "
                    f"({total_ast_nodes} > {MAX_PROJECT_AST_NODES} nodes)."
                )

        parsed.append(
            ParsedProjectFile(
                path=path,
                code=code,
                module_name=mod_name,
                package_name=pkg_name,
                is_package_init=is_init,
                is_empty_init=is_empty_init,
                byte_count=byte_count,
                line_count=line_count,
                ast_node_count=node_count,
                tree=tree,
                error=syntax_error,
            )
        )

    return parsed, total_bytes, total_lines, total_ast_nodes


@dataclass
class ExportSymbol:
    name: str
    kind: Literal[
        "function",
        "async_function",
        "generator",
        "async_generator",
        "class",
        "reexport",
        "value",
        "ambiguous",
    ]
    module_name: str
    file_path: str
    lineno: int
    class_methods: Dict[str, "ClassMethodExport"] = field(default_factory=dict)
    reexport_target: Optional[Tuple[str, Optional[str], int, int]] = None  # (target_module, orig_name, level, lineno)
    reason: Optional[str] = None


@dataclass
class ClassMethodExport:
    name: str
    class_name: str
    kind: Literal["method", "static_method", "class_method", "property"]
    lineno: int
    is_conditional: bool = False
    is_ambiguous: bool = False


@dataclass
class ModuleEntry:
    parsed_file: ParsedProjectFile
    exports: Dict[str, ExportSymbol] = field(default_factory=dict)
    has_wildcard_import: bool = False
    wildcard_lines: List[int] = field(default_factory=list)
    global_mutated_names: Set[str] = field(default_factory=set)
    static_all: Optional[List[str]] = None
    reassigned_names: Set[str] = field(default_factory=set)
    conditional_names: Set[str] = field(default_factory=set)


class ModuleIndex:
    """In-memory index of modules, regular packages, namespace packages, collisions, and exports."""

    def __init__(self, parsed_files: Sequence[ParsedProjectFile]):
        self.files_by_path: Dict[str, ParsedProjectFile] = {pf.path: pf for pf in parsed_files}
        self.regular_packages: Set[str] = set()
        self.namespace_packages: Set[str] = set()
        self.colliding_names: Set[str] = set()
        self.modules: Dict[str, ModuleEntry] = {}
        self.all_dir_prefixes: Set[str] = set()

        self._build_package_topology(parsed_files)
        self._build_module_entries(parsed_files)

    def _build_package_topology(self, parsed_files: Sequence[ParsedProjectFile]) -> None:
        dir_prefixes_with_files: Set[str] = set()
        dir_with_init: Set[str] = set()
        non_init_module_names: Set[str] = set()

        for pf in parsed_files:
            parts = pf.path.split("/")
            if pf.is_package_init and len(parts) > 1:
                pkg = ".".join(parts[:-1])
                dir_with_init.add(pkg)
            else:
                non_init_module_names.add(pf.module_name)

            # Record all ancestor directories containing submitted files
            for depth in range(1, len(parts)):
                prefix = ".".join(parts[:depth])
                dir_prefixes_with_files.add(prefix)

        self.all_dir_prefixes = dir_prefixes_with_files
        self.regular_packages = dir_with_init - non_init_module_names

        for prefix in dir_prefixes_with_files:
            if prefix in non_init_module_names:
                # Both foo.py and foo/... exist in submitted files
                self.colliding_names.add(prefix)
            elif prefix not in dir_with_init:
                self.namespace_packages.add(prefix)

    def has_namespace_ancestor(self, module_name: str) -> Optional[str]:
        """Return the first namespace package prefix blocking unambiguous resolution, if any."""
        if not module_name:
            return None
        parts = module_name.split(".")
        # For a package __init__.py itself (`mod_name == prefix`), check all prefixes up to self;
        # for a leaf module `pkg.sub.mod`, check `pkg` and `pkg.sub`.
        for depth in range(1, len(parts)):
            prefix = ".".join(parts[:depth])
            if prefix in self.namespace_packages:
                return prefix
        if module_name in self.namespace_packages:
            return module_name
        return None

    def has_collision_on_path(self, module_name: str) -> Optional[str]:
        """Return colliding module/package prefix if module_name or any ancestor collides."""
        if not module_name:
            return None
        parts = module_name.split(".")
        for depth in range(1, len(parts) + 1):
            prefix = ".".join(parts[:depth])
            if prefix in self.colliding_names:
                return prefix
        return None

    def is_in_project_namespace(self, module_name: str) -> bool:
        """True if top-level name corresponds to any module, package, collision, or namespace dir in project."""
        if not module_name:
            return False
        top = module_name.split(".", 1)[0]
        if top in self.all_dir_prefixes or top in self.colliding_names:
            return True
        return any(mod == top or mod.startswith(f"{top}.") for mod in self.modules)

    def _build_module_entries(self, parsed_files: Sequence[ParsedProjectFile]) -> None:
        for pf in parsed_files:
            # Do not index root bare __init__.py or files blocked by collision/namespace as clean modules
            entry = ModuleEntry(parsed_file=pf)
            if pf.tree is not None and isinstance(pf.tree, ast.Module):
                self._populate_exports(entry, pf.tree)
            # Only register non-colliding, non-namespace modules in addressable module lookup,
            # while still keeping parsed_file accessible for analysis and diagnostics.
            if not self.has_collision_on_path(pf.module_name):
                self.modules[pf.module_name] = entry

    @staticmethod
    def _has_yield_in_body(node: ast.AST) -> bool:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(child, (ast.Yield, ast.YieldFrom)):
                return True
            if ModuleIndex._has_yield_in_body(child):
                return True
        return False

    @staticmethod
    def _decorator_names(decorator_list: List[ast.expr]) -> List[str]:
        names: List[str] = []
        for dec in decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            if isinstance(target, ast.Name):
                names.append(target.id)
            elif isinstance(target, ast.Attribute):
                names.append(target.attr)
        return names

    def _collect_class_methods(
        self,
        class_node: ast.ClassDef,
        *,
        eager_annotations: bool = True,
        module_rebound_names: Optional[Set[str]] = None,
    ) -> Dict[str, ClassMethodExport]:
        methods: Dict[str, ClassMethodExport] = {}
        rebound: Set[str] = set()
        class_has_modifiers = bool(
            class_node.decorator_list
            or any(kw.arg == "metaclass" or kw.arg is None for kw in class_node.keywords)
        )
        class_has_wildcard = False
        mod_rebound = module_rebound_names or set()

        for node, conditional in iter_scope_binding_nodes(
            class_node.body, eager_annotations=eager_annotations
        ):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # Only treat a method as static/class method when it has a single,
                # unshadowed @staticmethod or @classmethod decorator (no stacked custom decorators).
                decs = self._decorator_names(node.decorator_list)
                kind: Literal["method", "static_method", "class_method", "property"] = "method"
                has_trusted_single_dec = False
                if (
                    len(node.decorator_list) == 1
                    and isinstance(node.decorator_list[0], ast.Name)
                    and node.decorator_list[0].id in ("staticmethod", "classmethod", "property")
                ):
                    dec_id = node.decorator_list[0].id
                    if dec_id not in mod_rebound:
                        has_trusted_single_dec = True
                        if dec_id == "staticmethod":
                            kind = "static_method"
                        elif dec_id == "classmethod":
                            kind = "class_method"
                        elif dec_id == "property":
                            kind = "property"
                elif "staticmethod" in decs:
                    kind = "static_method"
                elif "classmethod" in decs:
                    kind = "class_method"
                elif "property" in decs:
                    kind = "property"

                has_unknown_dec = bool(node.decorator_list) and not has_trusted_single_dec
                if (
                    node.name in methods
                    or conditional
                    or node.name in rebound
                    or has_unknown_dec
                    or class_has_modifiers
                ):
                    methods[node.name] = ClassMethodExport(
                        name=node.name,
                        class_name=class_node.name,
                        kind=kind,
                        lineno=node.lineno,
                        is_conditional=conditional,
                        is_ambiguous=True,
                    )
                else:
                    methods[node.name] = ClassMethodExport(
                        name=node.name,
                        class_name=class_node.name,
                        kind=kind,
                        lineno=node.lineno,
                        is_conditional=False,
                        is_ambiguous=False,
                    )
            elif isinstance(node, ast.ClassDef):
                rebound.add(node.name)
            elif isinstance(node, ast.AnnAssign) and node.value is None:
                continue
            elif isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
                class_has_wildcard = True
            else:
                rebound.update(bound_names(node))

        for name in rebound:
            if name in methods:
                methods[name].is_ambiguous = True
        if class_has_wildcard:
            for method in methods.values():
                method.is_ambiguous = True
        for dec_name in ("staticmethod", "classmethod", "property"):
            if dec_name in rebound:
                for method in methods.values():
                    if method.kind in ("static_method", "class_method", "property"):
                        method.is_ambiguous = True
        return methods

    @staticmethod
    def _collect_global_mutations(tree: ast.Module) -> Set[str]:
        """Collect module global names bound/deleted inside functions via `global`."""
        mutated: Set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                declared: Set[str] = set()
                bound: Set[str] = set()
                # Walk statements in this function without crossing nested functions/classes
                stack: List[ast.AST] = list(node.body)
                while stack:
                    cur = stack.pop()
                    if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            bound.add(cur.name)
                        continue
                    if isinstance(cur, ast.Global):
                        declared.update(cur.names)
                        continue
                    if isinstance(cur, (ast.Assign, ast.Delete)):
                        for t in cur.targets:
                            for sub in ast.walk(t):
                                if isinstance(sub, ast.Name):
                                    bound.add(sub.id)
                    elif isinstance(cur, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                        for sub in ast.walk(cur.target):
                            if isinstance(sub, ast.Name):
                                bound.add(sub.id)
                    elif isinstance(cur, (ast.For, ast.AsyncFor)):
                        for sub in ast.walk(cur.target):
                            if isinstance(sub, ast.Name):
                                bound.add(sub.id)
                    elif isinstance(cur, (ast.With, ast.AsyncWith)):
                        for item in cur.items:
                            if item.optional_vars is not None:
                                for sub in ast.walk(item.optional_vars):
                                    if isinstance(sub, ast.Name):
                                        bound.add(sub.id)
                    elif isinstance(cur, ast.ExceptHandler) and cur.name:
                        bound.add(cur.name)
                    elif isinstance(cur, (ast.Import, ast.ImportFrom)):
                        for alias in cur.names:
                            if alias.asname:
                                bound.add(alias.asname)
                            elif alias.name != "*":
                                bound.add(
                                    alias.name if isinstance(cur, ast.ImportFrom) else alias.name.split(".", 1)[0]
                                )
                    stack.extend(ast.iter_child_nodes(cur))
                mutated.update(declared & bound)
        return mutated

    def _populate_exports(self, entry: ModuleEntry, tree: ast.Module) -> None:
        pf = entry.parsed_file
        entry.global_mutated_names = self._collect_global_mutations(tree)
        seen_bindings: Dict[str, List[ExportSymbol]] = {}
        eager_annotations = annotations_evaluated_eagerly(tree)
        module_binding_nodes = iter_scope_binding_nodes(
            tree.body, eager_annotations=eager_annotations
        )

        # Pre-collect module-level bound names so class decorator shadowing can be checked
        prebound_module_names: Set[str] = set(entry.global_mutated_names)
        for node, _ in module_binding_nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                prebound_module_names.add(node.name)
            elif isinstance(node, ast.AnnAssign) and node.value is None:
                continue
            else:
                prebound_module_names.update(bound_names(node))

        def record(sym: ExportSymbol, conditional: bool) -> None:
            if conditional:
                entry.conditional_names.add(sym.name)
            seen_bindings.setdefault(sym.name, []).append(sym)

        for node, conditional in module_binding_nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                has_yield = self._has_yield_in_body(node)
                if isinstance(node, ast.AsyncFunctionDef):
                    fkind: Literal["async_generator", "async_function", "generator", "function"] = (
                        "async_generator" if has_yield else "async_function"
                    )
                else:
                    fkind = "generator" if has_yield else "function"
                record(
                    ExportSymbol(
                        name=node.name,
                        kind=fkind,
                        module_name=pf.module_name,
                        file_path=pf.path,
                        lineno=node.lineno,
                    ),
                    conditional,
                )
            elif isinstance(node, ast.ClassDef):
                record(
                    ExportSymbol(
                        name=node.name,
                        kind="class",
                        module_name=pf.module_name,
                        file_path=pf.path,
                        lineno=node.lineno,
                        class_methods=self._collect_class_methods(
                            node,
                            eager_annotations=eager_annotations,
                            module_rebound_names=prebound_module_names,
                        ),
                    ),
                    conditional,
                )
            elif isinstance(node, ast.ImportFrom):
                if any(alias.name == "*" for alias in node.names):
                    entry.has_wildcard_import = True
                    entry.wildcard_lines.append(node.lineno)
                    continue
                for alias in node.names:
                    bound = alias.asname or alias.name
                    record(
                        ExportSymbol(
                            name=bound,
                            kind="reexport",
                            module_name=pf.module_name,
                            file_path=pf.path,
                            lineno=node.lineno,
                            reexport_target=(node.module or "", alias.name, node.level, node.lineno),
                        ),
                        conditional,
                    )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    root_pkg = alias.name.split(".", 1)[0]
                    bound = alias.asname or root_pkg
                    target_mod = alias.name if alias.asname else root_pkg
                    record(
                        ExportSymbol(
                            name=bound,
                            kind="reexport",
                            module_name=pf.module_name,
                            file_path=pf.path,
                            lineno=node.lineno,
                            reexport_target=(target_mod, None, 0, node.lineno),
                        ),
                        conditional,
                    )
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                continue
            elif isinstance(node, ast.AnnAssign) and node.value is None:
                continue
            else:
                if (
                    not conditional
                    and isinstance(node, ast.Assign)
                    and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == "__all__"
                    and isinstance(node.value, (ast.List, ast.Tuple))
                    and all(
                        isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                        for elt in node.value.elts
                    )
                ):
                    entry.static_all = [elt.value for elt in node.value.elts]  # type: ignore[misc]

                names = bound_names(node)
                if names:
                    lineno = getattr(node, "lineno", 1)
                    is_del = isinstance(node, ast.Delete)
                    for bname in names:
                        entry.reassigned_names.add(bname)
                        record(
                            ExportSymbol(
                                name=bname,
                                kind="ambiguous" if is_del else "value",
                                module_name=pf.module_name,
                                file_path=pf.path,
                                lineno=lineno,
                                reason="deleted_at_module_level" if is_del else None,
                            ),
                            conditional,
                        )

        for name, defs in seen_bindings.items():
            last_def = defs[-1]
            if name in entry.global_mutated_names:
                entry.exports[name] = ExportSymbol(
                    name=name,
                    kind="ambiguous",
                    module_name=pf.module_name,
                    file_path=pf.path,
                    lineno=last_def.lineno,
                    reason="reassigned_via_global",
                )
            elif name in entry.conditional_names:
                entry.exports[name] = ExportSymbol(
                    name=name,
                    kind="ambiguous",
                    module_name=pf.module_name,
                    file_path=pf.path,
                    lineno=last_def.lineno,
                    reason="conditional_module_export",
                )
            elif len(defs) > 1:
                entry.exports[name] = ExportSymbol(
                    name=name,
                    kind="ambiguous",
                    module_name=pf.module_name,
                    file_path=pf.path,
                    lineno=last_def.lineno,
                    reason="rebound_module_export",
                )
            elif entry.wildcard_lines and any(wl > last_def.lineno for wl in entry.wildcard_lines):
                entry.exports[name] = ExportSymbol(
                    name=name,
                    kind="ambiguous",
                    module_name=pf.module_name,
                    file_path=pf.path,
                    lineno=last_def.lineno,
                    reason="wildcard_import_may_rebind_export",
                )
            else:
                entry.exports[name] = last_def

    def resolve_relative_module(
        self,
        caller_file: ParsedProjectFile,
        level: int,
        sub_module: Optional[str],
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Resolve a relative or absolute import module string.

        Returns `(target_module, error_category, error_reason)`.
        """
        if level == 0:
            target = sub_module or ""
        else:
            if caller_file.is_package_init:
                if caller_file.path == "__init__.py":
                    return None, "relative_beyond_top_level", "Relative import from root __init__.py has no parent package."
                pkg_parts = caller_file.module_name.split(".")
            else:
                pkg_parts = caller_file.module_name.split(".")[:-1]

            if not pkg_parts or level > len(pkg_parts):
                return (
                    None,
                    "relative_beyond_top_level",
                    f"Relative import with level {level} goes beyond top-level package.",
                )
            steps_up = level - 1
            anchor_parts = pkg_parts[: len(pkg_parts) - steps_up]
            if sub_module:
                target = ".".join([*anchor_parts, *sub_module.split(".")])
            else:
                target = ".".join(anchor_parts)

            if not target:
                return (
                    None,
                    "relative_beyond_top_level",
                    "Relative import resolved above top-level package boundary.",
                )

        if (colliding := self.has_collision_on_path(target)) is not None:
            return (
                target,
                "module_package_collision",
                f"Path '{colliding}' has both a module file and package directory.",
            )

        if (ns_pkg := self.has_namespace_ancestor(target)) is not None:
            return (
                target,
                "namespace_package",
                f"Package '{ns_pkg}' has no __init__.py and is treated as an ambiguous namespace package.",
            )

        if target in self.modules:
            return target, None, None

        if level > 0:
            return (
                target,
                "missing_module",
                f"Relative import target '{target}' was not found among submitted project files.",
            )

        if self.is_in_project_namespace(target):
            return (
                target,
                "missing_module",
                f"Project module '{target}' was not found among submitted project files.",
            )

        return (
            target,
            "external_dependency",
            f"Module '{target}' is external to the submitted project files.",
        )


def detect_import_cycles(edges: Sequence[Tuple[str, str]]) -> List[List[str]]:
    """Find strongly connected import cycles (size >= 2 or self-loop) deterministically using Tarjan SCC."""
    adj: Dict[str, List[str]] = {}
    nodes: Set[str] = set()
    self_loops: Set[str] = set()

    for src, dst in edges:
        nodes.add(src)
        nodes.add(dst)
        adj.setdefault(src, []).append(dst)
        if src == dst:
            self_loops.add(src)

    index_counter = 0
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    stack: List[str] = []
    on_stack: Set[str] = set()
    sccs: List[List[str]] = []

    for start in sorted(nodes):
        if start in indices:
            continue
        call_stack: List[Tuple[str, int]] = [(start, 0)]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, neighbor_idx = call_stack[-1]
            neighbors = sorted(set(adj.get(v, ())))
            if neighbor_idx < len(neighbors):
                call_stack[-1] = (v, neighbor_idx + 1)
                w = neighbors[neighbor_idx]
                if w not in indices:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[v])
                if lowlink[v] == indices[v]:
                    comp: List[str] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) > 1 or comp[0] in self_loops:
                        sccs.append(sorted(comp))

    return sorted(sccs)

"""Bounded, non-executing analysis of a supplied Python source set."""
import ast
from pathlib import PurePosixPath
from typing import Any

from app.analyzers.ast_parser import SafeASTParser
from app.analyzers.complexity_analyzer import ComplexityAnalyzer

MAX_PROJECT_FILES = 50
MAX_PROJECT_BYTES = 1_000_000
MAX_PROJECT_LINES = 15_000
MAX_PROJECT_AST_NODES = 100_000


class ProjectInputError(ValueError):
    """Raised when project input violates a safety or resource boundary."""


def _normalize_path(raw: str) -> str:
    if (not raw or "\\" in raw or raw.startswith("/")
            or (len(raw) > 1 and raw[1] == ":")
            or any(part in ("", ".", "..") for part in raw.split("/"))):
        raise ProjectInputError("File paths must be normalized relative POSIX paths.")
    path = PurePosixPath(raw)
    if path.suffix != ".py":
        raise ProjectInputError(f"Only Python source files are accepted: {raw}")
    return path.as_posix()


def _module_name(path: str) -> str:
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _relative_module(
    current: str, level: int, imported: str | None, is_package: bool = False
) -> str | None:
    package = current.split(".") if is_package else current.split(".")[:-1]
    if not package or level < 1 or level > len(package):
        return None
    prefix = package[:len(package) - level + 1]
    return ".".join(prefix + (imported.split(".") if imported else []))


def _dotted_name(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


class ProjectAnalyzer:
    """Analyze files independently and resolve only statically proven local calls."""

    def __init__(self):
        self.parser = SafeASTParser()
        self.analyzer = ComplexityAnalyzer()

    def analyze(self, files: list[dict[str, str]], project_id: str) -> dict[str, Any]:
        if not files or len(files) > MAX_PROJECT_FILES:
            raise ProjectInputError(f"Project must contain between 1 and {MAX_PROJECT_FILES} files.")

        sources: dict[str, str] = {}
        total_bytes = total_lines = 0
        for item in files:
            path = _normalize_path(item["path"])
            if path in sources:
                raise ProjectInputError(f"Duplicate project path: {path}")
            code = item["code"]
            # Empty __init__.py files are valid regular-package markers.
            if not code.strip() and PurePosixPath(path).name != "__init__.py":
                raise ProjectInputError(f"Source file is empty: {path}")
            sources[path] = code
            total_bytes += len(code.encode("utf-8"))
            total_lines += len(code.splitlines())

        if total_bytes > MAX_PROJECT_BYTES:
            raise ProjectInputError(f"Project exceeds {MAX_PROJECT_BYTES} aggregate source bytes.")
        if total_lines > MAX_PROJECT_LINES:
            raise ProjectInputError(f"Project exceeds {MAX_PROJECT_LINES} aggregate lines.")

        trees: dict[str, ast.AST] = {}
        results = []
        total_nodes = 0
        for path, code in sorted(sources.items()):
            tree, error = self.parser.parse_code(code)
            if error is not None:
                raise ProjectInputError(f"{path}:{error.line}:{error.column}: {error.message}")
            total_nodes += sum(1 for _ in ast.walk(tree))
            if total_nodes > MAX_PROJECT_AST_NODES:
                raise ProjectInputError(f"Project exceeds {MAX_PROJECT_AST_NODES} aggregate AST nodes.")
            trees[path] = tree
            analysis = ComplexityAnalyzer().analyze(tree)
            results.append({
                "path": path,
                "module": _module_name(path),
                "analysis": analysis.model_dump(mode="json"),
            })

        module_paths: dict[str, list[str]] = {}
        for path in trees:
            module_paths.setdefault(_module_name(path), []).append(path)
        modules = {name: paths[0] for name, paths in module_paths.items() if len(paths) == 1}
        package_modules = {
            _module_name(path) for path in trees
            if PurePosixPath(path).name == "__init__.py"
        }

        def has_regular_package(module_name: str) -> bool:
            parents = module_name.split(".")[:-1]
            return all(".".join(parents[:index]) in package_modules
                       for index in range(1, len(parents) + 1))

        def resolve_local_module(module_name: str) -> str | None:
            if module_name not in modules or not has_regular_package(module_name):
                return None
            return modules[module_name]

        exports: dict[str, dict[str, list[str]]] = {}
        functions: set[tuple[str, str]] = set()
        for path, tree in trees.items():
            module = _module_name(path)
            exports.setdefault(module, {})
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    exports[module].setdefault(node.name, []).append(f"{module}.{node.name}")
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        functions.add((module, node.name))

        imports: list[dict[str, Any]] = []
        calls: list[dict[str, Any]] = []
        unresolved: list[dict[str, Any]] = []
        for path, tree in trees.items():
            module = _module_name(path)
            aliases: dict[str, tuple[str, str | None]] = {}

            module_level_imports = {
                id(statement) for statement in tree.body
                if isinstance(statement, (ast.Import, ast.ImportFrom))
            }
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)) and id(node) not in module_level_imports:
                    unresolved.append({
                        "module": module, "line": node.lineno,
                        "reason": "scoped_import_not_resolved",
                    })
                    continue
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        target = alias.name
                        local_path = resolve_local_module(target)
                        imports.append({
                            "source": module, "target": target, "kind": "import",
                            "resolution": "internal" if local_path else "external_or_missing",
                            "reason": (
                                "namespace_package_unresolved"
                                if target in modules and local_path is None
                                else None
                            ),
                            "path": local_path,
                        })
                        local = target if local_path else None
                        if local:
                            bound = alias.asname or target.split(".")[0]
                            aliases[bound] = (local if alias.asname else target.split(".")[0], None)
                elif isinstance(node, ast.ImportFrom):
                    target = (
                        _relative_module(
                            module, node.level, node.module,
                            is_package=PurePosixPath(path).name == "__init__.py",
                        )
                        if node.level else (node.module or "")
                    )
                    local_path = resolve_local_module(target) if target else None
                    local_target = target if local_path else None
                    imports.append({
                        "source": module, "target": target or node.module or "",
                        "kind": "from", "resolution": "internal" if local_target else "external_or_missing",
                        "reason": (
                            "namespace_package_unresolved"
                            if target in modules and local_path is None
                            else None
                        ),
                        "path": local_path,
                    })
                    for alias in node.names:
                        if alias.name == "*":
                            unresolved.append({"module": module, "line": node.lineno,
                                               "reason": "wildcard_import"})
                            continue
                        submodule = f"{target}.{alias.name}" if target else alias.name
                        if submodule in modules:
                            aliases[alias.asname or alias.name] = (submodule, None)
                        elif local_target:
                            aliases[alias.asname or alias.name] = (target, alias.name)
                        elif node.level:
                            unresolved.append({"module": module, "line": node.lineno,
                                               "symbol": submodule, "reason": "unresolved_relative_import"})
                elif isinstance(node, ast.Call):
                    dynamic = (
                        isinstance(node.func, ast.Name) and node.func.id == "__import__"
                    ) or (
                        isinstance(node.func, ast.Attribute)
                        and _dotted_name(node.func) == "importlib.import_module"
                    )
                    if dynamic:
                        unresolved.append({"module": module, "line": node.lineno,
                                           "reason": "dynamic_import"})

            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                dotted = _dotted_name(node.func)
                if not dotted:
                    continue
                root, *tail = dotted.split(".")
                target_module, imported_name = aliases.get(root, (None, None))
                if target_module is None:
                    continue
                if imported_name:
                    target_name = imported_name if not tail else None
                    if tail:
                        unresolved.append({"module": module, "line": node.lineno,
                                           "symbol": dotted, "reason": "dynamic_or_ambiguous_attribute"})
                        continue
                elif tail:
                    target_module = ".".join([target_module] + tail[:-1])
                    target_name = tail[-1]
                else:
                    continue

                candidates = exports.get(target_module, {}).get(target_name, [])
                if len(candidates) == 1 and (target_module, target_name) in functions:
                    calls.append({"source": module, "target": candidates[0], "line": node.lineno})
                else:
                    unresolved.append({
                        "module": module, "line": node.lineno,
                        "symbol": f"{target_module}.{target_name}",
                        "reason": "ambiguous_or_non_function_export" if candidates else "unresolved_symbol",
                    })

        aggregate = {
            "function_count": 0, "loop_count": 0, "for_loop_count": 0,
            "while_loop_count": 0, "conditional_count": 0,
            "operation_count": 0, "comprehension_count": 0,
        }
        for item in results:
            statistics = item["analysis"].get("statistics", {})
            for key in aggregate:
                aggregate[key] += int(statistics.get(key, 0) or 0)
        aggregate.update({
            "file_count": len(sources),
            "module_count": len(modules),
            "internal_import_count": sum(item["resolution"] == "internal" for item in imports),
            "unresolved_import_count": sum(item["resolution"] != "internal" for item in imports),
            "inter_module_call_count": len(calls),
        })
        unresolved.extend({
            "module": item["source"], "target": item["target"],
            "reason": item.get("reason") or "external_or_missing_import",
        } for item in imports if item["resolution"] != "internal")

        complete = not unresolved
        return {
            "success": True,
            "project_id": project_id,
            "file_count": len(sources),
            "resource_usage": {
                "source_bytes": total_bytes, "lines": total_lines, "ast_nodes": total_nodes,
            },
            "project_statistics": aggregate,
            "files": results,
            "imports": imports,
            "inter_module_calls": calls,
            "unresolved": unresolved,
            "analysis_complete": complete,
            "analysis_status": "COMPLETE" if complete else "PARTIAL",
            "limitations": [
                "Each module is analyzed independently; cross-module complexity costs are not composed.",
                "Namespace packages and dynamic import targets are not resolved.",
                "Only unambiguous top-level function exports are linked; wildcard and dynamic attribute resolution remain conservative.",
            ],
        }

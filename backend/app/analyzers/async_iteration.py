"""Static cardinality proof for a deliberately small family of async sources."""

import ast
from dataclasses import dataclass
from typing import Iterable, Optional

from app.analyzers.function_index import FunctionIndex, bound_names, iter_binding_nodes


@dataclass(frozen=True)
class AsyncBound:
    count: int
    provenance: str
    exact: bool = True

    def to_dict(self) -> dict:
        return {
            "status": "exact" if self.exact else "bounded",
            "count": self.count,
            "provenance": self.provenance,
        }


def iteration_names(target: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}


class FiniteAsyncBounds:
    """Prove bounds without running code or guessing external iterator behavior."""

    def __init__(self, index: FunctionIndex) -> None:
        self.index = index
        self.scope_ids = {id(info.node): fid for fid, info in index.functions.items()}
        self.sources: dict[str, tuple[ast.AsyncFunctionDef, int]] = {}
        module = index.module_func
        statements = getattr(module.node, "body", []) if module else []
        # Ordinary static identifier resolution does not attempt to predict
        # runtime namespace mutation. Reject explicit rebinding/deletion and
        # any wildcard import rather than assuming the earlier source survives.
        rebound: set[str] = set()
        definitions: dict[str, int] = {}
        for node in iter_binding_nodes(statements, eager_annotations=index.eager_annotations):
            if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
                return
            rebound.update(bound_names(node))
            if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef, ast.ClassDef)):
                definitions[node.name] = definitions.get(node.name, 0) + 1
        # A nested function with a global declaration can replace a module
        # binding even if none of the module statements does.
        if module is not None:
            for nested in ast.walk(module.node):
                if isinstance(nested, ast.Global):
                    rebound.update(nested.names)
        for stmt in statements:
            if not isinstance(stmt, ast.AsyncFunctionDef):
                continue
            if stmt.name in rebound or definitions[stmt.name] != 1:
                continue
            count = self._literal_yield_count(stmt)
            if count is not None:
                self.sources[stmt.name] = stmt, count

    @staticmethod
    def _literal_yield_count(node: ast.AsyncFunctionDef) -> Optional[int]:
        args = node.args
        if node.decorator_list or args.posonlyargs or args.args or args.vararg or args.kwonlyargs or args.kwarg:
            return None
        body = node.body
        if ast.get_docstring(node, clean=False) is not None:
            body = body[1:]
        if body and isinstance(body[-1], ast.Return) and body[-1].value is None:
            body = body[:-1]
        count = 0
        for stmt in body:
            if (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Yield)
                and (stmt.value.value is None or isinstance(stmt.value.value, ast.Constant))
            ):
                count += 1
                continue
            if (
                isinstance(stmt, ast.For)
                and isinstance(stmt.target, ast.Name)
                and isinstance(stmt.iter, (ast.Tuple, ast.List))
                and all(isinstance(elt, ast.Constant) for elt in stmt.iter.elts)
                and not stmt.orelse
                and len(stmt.body) == 1
                and isinstance(stmt.body[0], ast.Expr)
                and isinstance(yield_expr := stmt.body[0].value, ast.Yield)
                and isinstance(yield_expr.value, ast.Name)
                and yield_expr.value.id == stmt.target.id
            ):
                count += len(stmt.iter.elts)
                continue
            return None
        # A function with no syntactic yield is a coroutine, not a source.
        return count if body else None

    def collection_bound(self, caller_id: str, expr: ast.AST) -> Optional[AsyncBound]:
        """An eager, single-clause collection of constant-sized primitive values."""
        if not isinstance(expr, (ast.ListComp, ast.SetComp, ast.DictComp)) or len(expr.generators) != 1:
            return None
        clause = expr.generators[0]
        if not clause.is_async or not isinstance(clause.target, ast.Name):
            return None

        def primitive(node: ast.AST) -> bool:
            return isinstance(node, ast.Constant) or (isinstance(node, ast.Name) and node.id == clause.target.id)

        elements = (expr.key, expr.value) if isinstance(expr, ast.DictComp) else (expr.elt,)
        if not all(primitive(node) for node in (*elements, *clause.ifs)):
            return None
        bound = self.bound(caller_id, clause.iter)
        if bound is None:
            return None
        return AsyncBound(bound.count, bound.provenance, bound.exact and not clause.ifs)

    def bound(
        self, caller_id: str, expr: ast.AST, shadowed: Iterable[str] = (), depth: int = 0
    ) -> Optional[AsyncBound]:
        if depth > 8:
            return None
        if isinstance(expr, ast.GeneratorExp) and len(expr.generators) == 1:
            clause = expr.generators[0]
            if (
                clause.is_async
                and isinstance(clause.target, ast.Name)
                and isinstance(expr.elt, ast.Name)
                and expr.elt.id == clause.target.id
                and all(
                    isinstance(pred, ast.Constant)
                    or (isinstance(pred, ast.Name) and pred.id == clause.target.id)
                    for pred in clause.ifs
                )
            ):
                inner = self.bound(caller_id, clause.iter, shadowed, depth + 1)
                if inner is not None:
                    return AsyncBound(
                        inner.count,
                        f"async generator expression over {inner.provenance}",
                        inner.exact and not clause.ifs,
                    )
        if not (
            isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
            and not expr.args and not expr.keywords and expr.func.id not in shadowed
        ):
            return None
        source = self.sources.get(expr.func.id)
        if source is None:
            return None
        node, count = source
        info, _ = self.index.resolve_call(caller_id, expr)
        if info is None or info.node is not node or not info.is_async_generator:
            return None
        caller = self.index.functions.get(caller_id)
        # Restrict the whitelist to module and flat function scope. This
        # excludes class execution/bindings and closed-over callable names.
        if caller is None:
            return None
        if caller_id == "<module>":
            before = expr.lineno
        elif caller.parent_scope_id == "<module>":
            before = caller.lineno
        else:
            return None
        if node.lineno >= before:
            return None
        return AsyncBound(count, f"local literal-yield source '{node.name}'")

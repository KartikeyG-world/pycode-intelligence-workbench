"""Static exception suppression by source-defined context managers (issue #321).

``with Guard():`` swallows an exception exactly when ``Guard.__exit__`` returns
a true value (``__aexit__`` for ``async with``). This module establishes that
truth value from the syntax of the method alone. Nothing here imports,
instantiates or executes the analysed source.

A result is produced only when every link is proven:

* the managed object is an exact instance of one source class (a direct
  constructor call, or a name bound only to such calls);
* its whole class hierarchy is known, and no decorator, metaclass, ``__new__``,
  rebinding, patch or namespace write can replace the class or its methods;
* the entry and exit methods are plain ``def`` (``async def`` for ``async
  with``) methods that accept the arguments the interpreter passes; and
* every ``return`` of the exit method, and falling off its end, has the same
  literal truth value.

Everything else yields ``None`` and stays a conservative candidate in the CFG.
"""
import ast
from dataclasses import dataclass
from typing import Collection, Dict, List, Optional, Set

from app.analyzers.function_index import FunctionIndex, FunctionInfo, iter_scope_nodes
from app.analyzers.implicit_exceptions import ImplicitExceptionAnalyzer
from app.analyzers.property_resolution import PropertyResolver

_TRY_NODES = (ast.Try,) + ((ast.TryStar,) if hasattr(ast, "TryStar") else ())
_PROTOCOL_METHODS = ("__enter__", "__exit__", "__aenter__", "__aexit__")
# Built-in calls that receive a class without being able to change it.
_CLASS_READERS = frozenset({"isinstance", "issubclass", "super"})


@dataclass(frozen=True)
class ExitBehavior:
    """The proven effect of a context manager's exit method on an exception."""

    suppresses: bool
    may_raise: bool  # the method body may replace the exception with its own
    provenance: str  # e.g. "Guard.__exit__ (line 4)"


class SourceContextManagers:
    """Resolves ``with`` items to the exit behavior of their source class."""

    def __init__(
        self,
        index: FunctionIndex,
        implicit_analyzer: ImplicitExceptionAnalyzer,
        dynamically_bound: Collection[str] = frozenset(),
    ):
        """``dynamically_bound``: names written through ``globals()``, ``exec``
        and similar (``ExceptionTypes.externally_bound``); ``"*"`` means any."""
        self._index = index
        self._implicit = implicit_analyzer
        self._dynamically_bound = dynamically_bound
        self._resolver: Optional[PropertyResolver] = None
        self._behaviors: Dict[str, Optional[ExitBehavior]] = {}
        self._names_in_strings: Set[str] = set()
        self._escaping_names: Set[str] = set()

    def resolve(self, caller_id: str, expr: ast.expr, is_async: bool) -> Optional[ExitBehavior]:
        """The proven exit behavior of ``with expr`` in scope ``caller_id``, else ``None``."""
        if not self._index.classes or "*" in self._dynamically_bound:
            return None
        if self._resolver is None:
            self._resolver = PropertyResolver(self._index)
            self._scan_module()
        names = ("__aenter__", "__aexit__") if is_async else ("__enter__", "__exit__")
        if self._names_in_strings.intersection(names):
            return None
        if isinstance(expr, ast.Name) and expr.id in self._dynamically_bound:
            return None  # e.g. rebound by a nested function through ``nonlocal``

        hierarchy = self._resolver.constructed_hierarchy(caller_id, expr)
        class_names = {klass.name for klass in hierarchy}
        if class_names & self._escaping_names or class_names.intersection(self._dynamically_bound):
            return None
        entry_method, exit_method = (self._resolver.special_method(hierarchy, name) for name in names)
        if entry_method is None or exit_method is None:
            return None
        if not _dispatches(entry_method.node, 1, is_async) or not _dispatches(exit_method.node, 4, is_async):
            return None
        return self._exit_behavior(exit_method)

    def _scan_module(self) -> None:
        """Collects ways to patch a class that attribute writes do not show.

        A protocol method named in a string can be patched by a helper
        (``mock.patch.object(Guard, "__exit__", ...)``), and any call that
        receives the class object could rewrite it.
        """
        for node in ast.walk(self._index.module_func.node):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                name = node.value.rsplit(".", 1)[-1]
                if name in _PROTOCOL_METHODS:
                    self._names_in_strings.add(name)
            elif isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Name)
                    and func.id in _CLASS_READERS
                    and func.id not in self._index.name_origins
                ):
                    continue
                for argument in [*node.args, *(keyword.value for keyword in node.keywords)]:
                    if isinstance(argument, ast.Name):
                        self._escaping_names.add(argument.id)

    def _exit_behavior(self, method: FunctionInfo) -> Optional[ExitBehavior]:
        if method.func_id not in self._behaviors:
            truth = _return_truth(method.node.body)
            self._behaviors[method.func_id] = None if truth is None else ExitBehavior(
                suppresses=truth,
                may_raise=self._may_raise(method.node.body),
                provenance=f"{method.qualified_name} (line {method.node.lineno})",
            )
        return self._behaviors[method.func_id]

    def _may_raise(self, body: List[ast.stmt]) -> bool:
        """Whether the exit method contains an operation the implicit-exception table lists."""
        for node in iter_scope_nodes(body):
            if isinstance(node, (ast.Raise, ast.Assert)):
                return True
            if isinstance(node, ast.stmt) and any(self._implicit.statement_sources(node)):
                return True
        return False


def _dispatches(node: ast.AST, argument_count: int, is_async: bool) -> bool:
    """Whether the interpreter's protocol call runs ``node``'s body to its return value.

    An ``async def`` under ``with`` returns a coroutine, a plain ``def`` under
    ``async with`` may return any awaitable, and a wrong parameter count raises
    ``TypeError``; in each case the ``return`` statements say nothing about
    suppression. (Generator methods never resolve as plain methods.)
    """
    if not isinstance(node, ast.AsyncFunctionDef if is_async else ast.FunctionDef):
        return False
    args = node.args
    positional = len(args.posonlyargs) + len(args.args)
    return (
        positional - len(args.defaults) <= argument_count
        and (args.vararg is not None or argument_count <= positional)
        and all(default is not None for default in args.kw_defaults)
    )


def _literal_truth(expr: Optional[ast.expr]) -> Optional[bool]:
    """Truth value of a bare ``return``, a constant, or ``not`` of one; else ``None``."""
    if expr is None:
        return False
    if isinstance(expr, ast.Constant):
        return bool(expr.value)
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not):
        operand = _literal_truth(expr.operand)
        return None if operand is None else not operand
    return None


def _return_truth(body: List[ast.stmt]) -> Optional[bool]:
    """The one truth value every completion of ``body`` returns, or ``None``."""
    outcomes = {_literal_truth(node.value) for node in iter_scope_nodes(body) if isinstance(node, ast.Return)}
    if _may_fall_through(body):
        outcomes.add(False)  # an implicit ``return None``
    return outcomes.pop() if len(outcomes) == 1 else None


def _may_fall_through(body: List[ast.stmt]) -> bool:
    """False only when every path through ``body`` provably returns or raises."""
    for stmt in body:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            return False
        if isinstance(stmt, ast.If):
            if stmt.orelse and not _may_fall_through(stmt.body) and not _may_fall_through(stmt.orelse):
                return False
        elif isinstance(stmt, _TRY_NODES):
            if stmt.finalbody and not _may_fall_through(stmt.finalbody):
                return False
            if not _may_fall_through(stmt.body + stmt.orelse) and not any(
                _may_fall_through(handler.body) for handler in stmt.handlers
            ):
                return False
    return True

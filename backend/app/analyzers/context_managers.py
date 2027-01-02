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
class EntryBehavior:
    """The proven effect of a context manager's entry method."""

    may_raise: bool  # the method body may raise
    provenance: str  # e.g. "Guard.__enter__ (line 2)"


@dataclass(frozen=True)
class ExitBehavior:
    """The proven effect of a context manager's exit method on an exception."""

    suppresses: Optional[bool]  # True/False when literally proven, None when unproven
    may_raise: bool  # the method body may replace the exception with its own
    provenance: str  # e.g. "Guard.__exit__ (line 4)"


@dataclass(frozen=True)
class ContextManagerProtocol:
    """Resolved local protocol methods for a source-defined context manager."""

    entry: EntryBehavior
    exit: ExitBehavior
    init_may_raise: bool = True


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
        self._entries: Dict[str, EntryBehavior] = {}
        self._behaviors: Dict[str, ExitBehavior] = {}
        self._names_in_strings: Set[str] = set()
        self._init_in_strings: bool = False
        self._escaping_names: Set[str] = set()

    def resolve(self, caller_id: str, expr: ast.expr, is_async: bool) -> Optional[ExitBehavior]:
        """The proven exit behavior of ``with expr`` in scope ``caller_id``, else ``None``."""
        protocol = self.resolve_protocol(caller_id, expr, is_async)
        if protocol is None or protocol.exit.suppresses is None:
            return None
        return protocol.exit

    def resolve_protocol(
        self, caller_id: str, expr: ast.expr, is_async: bool
    ) -> Optional[ContextManagerProtocol]:
        """Resolve local entry, exit, and constructor behavior for ``with expr``, else ``None``."""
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
        return ContextManagerProtocol(
            entry=self._entry_behavior(entry_method),
            exit=self._exit_behavior(exit_method),
            init_may_raise=self._init_may_raise(hierarchy, expr),
        )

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
                elif name == "__init__":
                    self._init_in_strings = True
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

    def _entry_behavior(self, method: FunctionInfo) -> EntryBehavior:
        if method.func_id not in self._entries:
            self._entries[method.func_id] = EntryBehavior(
                may_raise=self._may_raise(method.node.body),
                provenance=f"{method.qualified_name} (line {method.node.lineno})",
            )
        return self._entries[method.func_id]

    def _exit_behavior(self, method: FunctionInfo) -> ExitBehavior:
        if method.func_id not in self._behaviors:
            truth = _return_truth(method.node.body)
            self._behaviors[method.func_id] = ExitBehavior(
                suppresses=truth,
                may_raise=self._may_raise(method.node.body),
                provenance=f"{method.qualified_name} (line {method.node.lineno})",
            )
        return self._behaviors[method.func_id]

    def _init_may_raise(self, hierarchy: List, expr: ast.expr) -> bool:
        if not isinstance(expr, ast.Call):
            return False  # e.g. a Name already bound to an instance
        if self._init_in_strings or self._resolver is None:
            return True
        access = self._resolver._special_method(hierarchy, "__init__", ("method",))
        if access.reason is not None:
            return True
        if access.accessor is None:
            # object.__init__ accepts no extra arguments.
            return bool(expr.args or expr.keywords)
        if not _call_dispatches(expr, access.accessor.node):
            return True
        return self._may_raise(access.accessor.node.body)

    def _may_raise(self, body: List[ast.stmt]) -> bool:
        """Whether the exit method contains an operation the implicit-exception table lists."""
        for node in iter_scope_nodes(body):
            if isinstance(node, (ast.Raise, ast.Assert)):
                return True
            if isinstance(node, ast.stmt) and any(self._implicit.statement_sources(node)):
                return True
        return False


def _call_dispatches(call: ast.Call, fn: ast.AST) -> bool:
    """Whether ``call`` binds cleanly to ``fn``'s signature without raising TypeError."""
    if not isinstance(fn, ast.FunctionDef):
        return False
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        return False
    if any(kw.arg is None for kw in call.keywords):
        return False

    args = fn.args
    pos_params = list(args.posonlyargs) + list(args.args)
    if not pos_params and args.vararg is None:
        return False  # missing self parameter
    # Bind ``self`` as the first positional argument.
    total_pos = 1 + len(call.args)
    if total_pos > len(pos_params) and args.vararg is None:
        return False

    pos_names = {p.arg for p in args.args}
    kwonly_names = {p.arg for p in args.kwonlyargs}
    bound_pos = min(total_pos, len(pos_params))
    bound_names = {pos_params[i].arg for i in range(1, bound_pos)}
    for kw in call.keywords:
        name = kw.arg
        if name in bound_names:
            return False  # duplicate argument
        if name in pos_names or name in kwonly_names:
            bound_names.add(name)
        elif args.kwarg is None:
            return False  # unexpected keyword argument

    # Every parameter without a default must be bound.
    num_pos_defaults = len(args.defaults)
    first_default_pos = len(pos_params) - num_pos_defaults
    for idx in range(1, first_default_pos):
        if pos_params[idx].arg not in bound_names:
            return False
    for kw_param, default in zip(args.kwonlyargs, args.kw_defaults):
        if default is None and kw_param.arg not in bound_names:
            return False
    return True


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

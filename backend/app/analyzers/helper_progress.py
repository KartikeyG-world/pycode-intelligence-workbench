"""Proves ``while``-loop progress that is made by a local helper function.

    def process(n):
        def shrink():
            nonlocal n
            n //= 2
        while n > 1:
            shrink()

The loop body never assigns ``n`` itself, so the loop's own statements prove
nothing. This module resolves ``shrink`` and ``n`` to their exact bindings and
reads the helper's statements. A bound is reported only when every write that
can happen while the loop runs moves the condition variable towards the end of
the loop and at least one such write runs on every iteration.

The analysis only reads the AST. Like the rest of the loop analyzer, it assumes
that a counter behaves like an ordinary number and that no other thread writes
to it.
"""

import ast
import builtins
import math
from dataclasses import dataclass, replace
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from app.analyzers.function_index import bound_names, iter_binding_nodes, iter_scope_nodes

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = _FUNCTIONS + (ast.ClassDef,)

# A name's exact binding: the scope that owns it, and the name.
Key = Tuple[ast.AST, str]

# Ways to change a function or a closure variable without a visible assignment.
_HIDDEN_WRITE_ATTRIBUTES = frozenset({"__code__", "cell_contents", "f_locals"})
# Ways to change a module variable without a visible assignment.
_DYNAMIC_GLOBAL_NAMES = frozenset({
    "globals", "locals", "vars", "exec", "eval", "setattr", "delattr", "__import__",
})
_DYNAMIC_GLOBAL_ATTRIBUTES = frozenset({"__dict__", "modules"})

# The only syntax a loop may contain when nothing but its helpers may run code.
_CLOSED_LOOP_NODES = (
    ast.Expr, ast.Assign, ast.AugAssign, ast.If, ast.While, ast.Pass, ast.Break,
    ast.Continue, ast.Return, ast.FunctionDef, ast.Name, ast.Constant, ast.BinOp,
    ast.UnaryOp, ast.BoolOp, ast.Compare, ast.IfExp, ast.Tuple, ast.Call, ast.keyword,
    ast.expr_context, ast.operator, ast.unaryop, ast.boolop, ast.cmpop,
)
_PLAIN_VALUE_NODES = (
    ast.Name, ast.Constant, ast.BinOp, ast.UnaryOp, ast.Tuple,
    ast.expr_context, ast.operator, ast.unaryop,
)


@dataclass(frozen=True)
class Update:
    """One supported change of a variable, such as ``n //= 2``."""

    shrinks: bool
    geometric: bool  # divides or multiplies; otherwise adds or subtracts
    text: str
    line: int
    true_division: bool = False
    helper: Optional[str] = None  # None for a statement of the loop itself
    helper_line: Optional[int] = None
    every_iteration: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "helper": self.helper,
            "helper_line": self.helper_line,
            "update": self.text,
            "update_line": self.line,
            "every_iteration": self.every_iteration,
        }


@dataclass(frozen=True)
class HelperProgress:
    """The verdict for a loop whose condition variable depends on helpers.

    ``variable`` is None when no bound is proven; ``reason`` then says why.
    """

    reason: str
    variable: Optional[str] = None
    bound_symbol: str = "unknown"
    shrinks: bool = False
    logarithmic: bool = False
    updates: Tuple[Update, ...] = ()

    @property
    def proven(self) -> bool:
        return self.variable is not None


class _Unproven(Exception):
    """Raised with the reason as soon as one step of the proof fails."""


@dataclass(frozen=True)
class _Condition:
    """``variable > limit`` (or >=, <, <=) that must hold for the loop to go on."""

    variable: str
    shrinks: bool  # the direction that makes the condition false
    inclusive: bool
    limit: ast.expr


def _number(node: ast.AST) -> Optional[float]:
    """Value of a finite numeric literal, with an optional sign."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _number(node.operand)
        return -value if value is not None and isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.Constant) and type(node.value) in (int, float) and math.isfinite(node.value):
        return node.value
    return None


def _parse_update(stmt: ast.AST, name: str) -> Optional[Update]:
    """Reads ``name op= literal`` or ``name = name op literal``, else None."""
    if isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name):
        target, op, amount = stmt.target.id, stmt.op, stmt.value
    elif (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
          and isinstance(stmt.targets[0], ast.Name) and isinstance(stmt.value, ast.BinOp)):
        target, op = stmt.targets[0].id, stmt.value.op
        left, amount = stmt.value.left, stmt.value.right
        if isinstance(op, (ast.Add, ast.Mult)) and not isinstance(left, ast.Name):
            left, amount = amount, left  # n = 2 * n
        if not (isinstance(left, ast.Name) and left.id == name):
            return None
    else:
        return None
    value = _number(amount)
    if target != name or not isinstance(value, int):
        return None

    if isinstance(op, (ast.Add, ast.Sub)) and value != 0:
        shrinks, geometric = isinstance(op, ast.Sub) == (value > 0), False
    elif isinstance(op, (ast.FloorDiv, ast.Div)) and value >= 2:
        shrinks, geometric = True, True
    elif isinstance(op, ast.RShift) and value >= 1:
        shrinks, geometric = True, True
    elif (isinstance(op, ast.Mult) and value >= 2) or (isinstance(op, ast.LShift) and value >= 1):
        shrinks, geometric = False, True
    else:
        return None  # no change (n -= 0), or a direction that is not proven
    return Update(shrinks, geometric, ast.unparse(stmt), stmt.lineno, isinstance(op, ast.Div))


def _conditions(test: ast.expr) -> Iterator[_Condition]:
    """Comparisons that must all hold for another iteration to start."""
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        for value in test.values:
            yield from _conditions(value)
    elif isinstance(test, ast.Compare):
        operands = [test.left] + test.comparators
        for left, op, right in zip(operands, test.ops, operands[1:]):
            if not isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                continue
            greater = isinstance(op, (ast.Gt, ast.GtE))
            inclusive = isinstance(op, (ast.GtE, ast.LtE))
            if isinstance(left, ast.Name):
                yield _Condition(left.id, greater, inclusive, right)
            if isinstance(right, ast.Name):
                yield _Condition(right.id, not greater, inclusive, left)


class HelperProgressResolver:
    """Resolves helper calls and bindings inside one module (or one function)."""

    def __init__(self, root: ast.AST):
        self.root = root
        self._parents: Dict[ast.AST, Optional[ast.AST]] = {root: None}
        self._globals: Dict[ast.AST, Set[str]] = {}
        self._nonlocals: Dict[ast.AST, Set[str]] = {}
        self._own_names: Dict[ast.AST, Set[str]] = {}
        self._loop_scopes: Dict[ast.While, ast.AST] = {}
        # Every write of a binding, with the scope whose code performs it.
        self._writes: Dict[Key, List[Tuple[ast.AST, ast.AST]]] = {}
        self._hidden_writes = False
        self._dynamic_globals = False
        self._collect()

    # -- Building the binding table -------------------------------------------

    def _collect(self) -> None:
        found: List[Tuple[ast.AST, str, ast.AST]] = []
        pending = [self.root]
        while pending:
            scope = pending.pop()
            declared_global = self._globals.setdefault(scope, set())
            declared_nonlocal = self._nonlocals.setdefault(scope, set())
            names: Set[str] = set()

            def bind(name: str, node: ast.AST) -> None:
                names.add(name)
                found.append((scope, name, node))

            if isinstance(scope, _FUNCTIONS):
                args = scope.args
                for arg in args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg]:
                    if arg is not None:
                        bind(arg.arg, arg)
            for param in getattr(scope, "type_params", []):
                bind(param.name, param)
            body = getattr(scope, "body", [])
            for node in iter_binding_nodes(body):
                if isinstance(node, ast.Global):
                    declared_global.update(node.names)
                elif isinstance(node, ast.Nonlocal):
                    declared_nonlocal.update(node.names)
                elif isinstance(node, _SCOPES):
                    bind(node.name, node)
                    self._parents[node] = scope
                    pending.append(node)
                elif isinstance(node, ast.While):
                    self._loop_scopes[node] = scope
                for name in bound_names(node):
                    bind(name, node)
            if scope is self.root:
                self._own_names[scope] = names
            else:
                self._own_names[scope] = names - declared_global - declared_nonlocal
        for scope, name, _node in found:
            if name in self._globals[scope]:
                self._own_names[self.root].add(name)  # ``global n; n = 1`` creates it
        for scope, name, node in found:
            key = self._resolve(scope, name)
            if key is not None:
                self._writes.setdefault(key, []).append((node, scope))

        for node in ast.walk(self.root):
            if isinstance(node, ast.Attribute):
                self._hidden_writes |= node.attr in _HIDDEN_WRITE_ATTRIBUTES
                self._dynamic_globals |= node.attr in _DYNAMIC_GLOBAL_ATTRIBUTES
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                self._hidden_writes |= node.value in _HIDDEN_WRITE_ATTRIBUTES
            elif isinstance(node, ast.Name):
                self._dynamic_globals |= node.id in _DYNAMIC_GLOBAL_NAMES
            elif isinstance(node, ast.ImportFrom):
                self._dynamic_globals |= any(alias.name == "*" for alias in node.names)

    def _resolve(self, scope: ast.AST, name: str) -> Optional[Key]:
        """The binding that ``name`` denotes in ``scope``, following Python's scope rules."""
        current: Optional[ast.AST] = scope
        while current is not None and current is not self.root:
            # A class body's names are not visible inside its methods.
            if current is scope or not isinstance(current, ast.ClassDef):
                if name in self._globals[current]:
                    return (self.root, name) if isinstance(self.root, ast.Module) else None
                if name in self._own_names[current]:
                    return current, name
            current = self._parents[current]
        return (self.root, name) if name in self._own_names[self.root] else None

    # -- Reading helpers --------------------------------------------------------

    def _helper(self, scope: ast.AST, name: str) -> ast.FunctionDef:
        """The one plain function that a call of ``name`` in ``scope`` must reach."""
        key = self._resolve(scope, name)
        writes = self._writes.get(key, []) if key is not None else []
        if len(writes) != 1 or not isinstance(writes[0][0], _FUNCTIONS):
            raise _Unproven(f"'{name}' does not resolve to exactly one local function")
        node = writes[0][0]
        if isinstance(node, ast.AsyncFunctionDef) or node.decorator_list:
            raise _Unproven(f"'{name}' is async or decorated, so its call may not run its body")
        self._check_visible_writes(key)
        return node

    def _check_visible_writes(self, key: Key) -> None:
        if isinstance(key[0], ast.Module) and (self._dynamic_globals or hasattr(builtins, key[1])):
            raise _Unproven(f"global '{key[1]}' could be bound to something else at run time")

    def _straight_line_updates(self, func: ast.AST, key: Key) -> List[Update]:
        """Updates of ``key`` made by one full run of ``func``.

        Only straight-line statements that cannot run other code are accepted.
        Anything after a ``return`` is unreachable and is not read.
        """
        if not isinstance(func, _FUNCTIONS):
            raise _Unproven(f"'{key[1]}' is also written outside a function")
        updates: List[Update] = []
        for stmt in func.body:
            if isinstance(stmt, (ast.Global, ast.Nonlocal, ast.Pass)):
                continue
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
                continue  # docstring
            if isinstance(stmt, ast.Return) and (stmt.value is None or self._is_plain(stmt.value)):
                break
            targets = (
                stmt.targets if isinstance(stmt, ast.Assign)
                else [stmt.target] if isinstance(stmt, ast.AugAssign) else []
            )
            if not targets or not all(isinstance(t, ast.Name) for t in targets) or not self._is_plain(stmt.value):
                raise _Unproven(
                    f"helper '{func.name}' has a statement on line {stmt.lineno} that is not a "
                    "simple unconditional update"
                )
            if any(self._resolve(func, t.id) == key for t in targets):
                updates.append(self._supported_update(stmt, key[1], func))
        return updates

    @staticmethod
    def _is_plain(value: ast.expr) -> bool:
        return all(isinstance(node, _PLAIN_VALUE_NODES) for node in ast.walk(value))

    @staticmethod
    def _supported_update(stmt: ast.AST, name: str, func: Optional[ast.AST] = None) -> Update:
        update = _parse_update(stmt, name)
        if update is None:
            where = f"helper '{func.name}'" if func is not None else "the loop"
            raise _Unproven(
                f"{where} writes '{name}' on line {getattr(stmt, 'lineno', 0)} in a way whose "
                "direction and size are not proven"
            )
        if func is None:
            return update
        return replace(update, helper=func.name, helper_line=func.lineno)

    # -- The loop ---------------------------------------------------------------

    def analyze(self, loop: ast.While) -> Optional[HelperProgress]:
        """None when helpers play no part in the loop's progress."""
        scope = self._loop_scopes.get(loop)
        if scope is None or not self._depends_on_helper(loop, scope):
            return None
        best: Optional[HelperProgress] = None
        reason = None
        for condition in _conditions(loop.test):
            try:
                progress = self._prove(loop, scope, condition)
            except _Unproven as failure:
                reason = reason or str(failure)
                continue
            if best is None or progress.logarithmic:
                best = progress
        if best is not None:
            return best
        return HelperProgress(reason or "its condition is not a comparison of a plain variable with a limit")

    def _depends_on_helper(self, loop: ast.While, scope: ast.AST) -> bool:
        """Whether a helper used by the loop is what should end the loop.

        True when such a helper can write a variable of the condition. Also
        true when the loop never writes its counter itself and only calls
        helpers that update some other nonlocal or global state.
        """
        used = self._used_functions(loop, scope)
        if not used:
            return False
        keys = {self._resolve(scope, n.id) for n in ast.walk(loop.test) if isinstance(n, ast.Name)}
        if any(writer in used for key in keys if key for _node, writer in self._writes.get(key, [])):
            return True
        counters = {self._resolve(scope, c.variable) for c in _conditions(loop.test)} - {None}
        written = {self._resolve(scope, name) for name, _node in self._loop_writes(loop)}
        return (
            bool(counters) and not counters & written
            and any(self._globals[func] or self._nonlocals[func] for func in used)
        )

    def _used_functions(self, loop: ast.While, scope: ast.AST) -> Set[ast.AST]:
        """Local functions the loop names, directly or through helpers and aliases."""
        used: Set[ast.AST] = set()
        seen: Set[Key] = set()
        pending: List[Tuple[ast.AST, Iterable[ast.AST]]] = [(scope, [loop.test] + loop.body)]
        while pending:
            current, nodes = pending.pop()
            stack = list(nodes)
            while stack:
                node = stack.pop()
                if isinstance(node, _SCOPES):
                    continue  # defining a function does not run it
                stack.extend(ast.iter_child_nodes(node))
                if not (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)):
                    continue
                key = self._resolve(current, node.id)
                if key is None or key in seen:
                    continue
                seen.add(key)
                for source, writer in self._writes.get(key, []):
                    if isinstance(source, _FUNCTIONS) and source is not scope:
                        used.add(source)
                        pending.append((source, source.body))
                    elif isinstance(source, ast.Assign) and isinstance(source.value, ast.Name):
                        pending.append((writer, [source.value]))
        return used

    @staticmethod
    def _loop_writes(loop: ast.While) -> Iterator[Tuple[str, ast.AST]]:
        """Names written by the loop's own statements, with the writing node."""
        for node in iter_binding_nodes([loop.test] + loop.body):
            if isinstance(node, _SCOPES):
                yield node.name, node
            for name in bound_names(node):
                yield name, node

    def _prove(self, loop: ast.While, scope: ast.AST, condition: _Condition) -> HelperProgress:
        name = condition.variable
        key = self._resolve(scope, name)
        if isinstance(scope, ast.ClassDef) or key is None:
            raise _Unproven(f"the binding of '{name}' is not known here")
        if self._hidden_writes:
            raise _Unproven("the source can change functions or closure variables indirectly")
        self._check_visible_writes(key)

        certain = self._statements_run_every_iteration(loop)
        updates = [
            replace(self._supported_update(node, name), every_iteration=node in certain)
            for written, node in self._loop_writes(loop) if self._resolve(scope, written) == key
        ]
        helpers, closed = self._called_helpers(loop, scope, key)
        for call, helper in helpers:
            always = any(call is getattr(stmt, "value", None) for stmt in certain)
            updates += [replace(u, every_iteration=always) for u in self._straight_line_updates(helper, key)]
        called = {helper for _call, helper in helpers}
        self._check_other_code(loop, scope, key, called, closed, condition.shrinks)
        self._check_limit(loop, scope, key, condition, called, closed)

        for update in updates:
            if update.shrinks != condition.shrinks:
                raise _Unproven(f"'{update.text}' on line {update.line} moves '{name}' away from the limit")
        if not updates:
            raise _Unproven(f"no helper called directly by the loop updates '{name}'")
        if not any(update.every_iteration for update in updates):
            raise _Unproven(f"no update of '{name}' is certain to run on every iteration")
        if any(update.geometric for update in updates):
            self._check_geometric(key, condition, updates)

        # Updates that are certain first: they carry the proof.
        ordered = sorted(dict.fromkeys(updates), key=lambda u: (not u.every_iteration, not u.geometric))
        logarithmic = any(u.geometric and u.every_iteration for u in updates)
        limit = condition.limit
        symbol = name if condition.shrinks or logarithmic else limit.id if isinstance(limit, ast.Name) else "n"
        steps = "; ".join(
            (f"helper '{u.helper}' (line {u.helper_line}) applies" if u.helper else "the loop applies")
            + f" '{u.text}' on line {u.line}" + ("" if u.every_iteration else " on some iterations")
            for u in ordered
        )
        return HelperProgress(
            reason=f"{steps}. Every update moves the same variable '{name}' towards the limit",
            variable=name, bound_symbol=symbol, shrinks=condition.shrinks,
            logarithmic=logarithmic, updates=tuple(ordered),
        )

    @staticmethod
    def _statements_run_every_iteration(loop: ast.While) -> List[ast.stmt]:
        """Top-level statements that no earlier ``continue`` can skip.

        ``break``, ``return`` and exceptions end the loop, so they need no check.
        """
        certain: List[ast.stmt] = []
        for stmt in loop.body:
            if any(isinstance(node, ast.Continue) for node in iter_scope_nodes([stmt])):
                break
            certain.append(stmt)
        return certain

    def _called_helpers(
        self, loop: ast.While, scope: ast.AST, key: Key
    ) -> Tuple[List[Tuple[ast.Call, ast.FunctionDef]], bool]:
        """Helpers the loop calls, and whether nothing else can run during the loop."""
        helpers: List[Tuple[ast.Call, ast.FunctionDef]] = []
        closed = True
        for node in iter_scope_nodes([loop.test] + loop.body):
            closed &= isinstance(node, _CLOSED_LOOP_NODES)
            if isinstance(node, ast.FunctionDef):
                closed &= self._definition_runs_nothing(node)
            elif isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else None
                if name is not None and self._writes_key(scope, name, key):
                    helpers.append((node, self._helper(scope, name)))
                    continue
                try:
                    if name is None:
                        raise _Unproven("not a call by name")
                    helper = self._helper(scope, name)
                    self._straight_line_updates(helper, key)
                    helpers.append((node, helper))
                except _Unproven:
                    closed = False  # it does not write the variable, but it may run anything
        return helpers, closed

    @staticmethod
    def _definition_runs_nothing(func: ast.FunctionDef) -> bool:
        args = func.args
        every_arg = args.posonlyargs + args.args + args.kwonlyargs + [args.vararg, args.kwarg]
        return not (
            func.decorator_list or args.defaults or any(args.kw_defaults) or func.returns
            or any(arg is not None and arg.annotation for arg in every_arg)
        )

    def _writes_key(self, scope: ast.AST, name: str, key: Key) -> bool:
        """Whether a function bound to ``name`` writes ``key``.

        A recursive call of the function that owns the variable does not count:
        every call has its own variable.
        """
        name_key = self._resolve(scope, name)
        functions = {node for node, _scope in self._writes.get(name_key, [])} if name_key else set()
        return any(writer in functions and writer is not key[0] for _node, writer in self._writes[key])

    def _check_other_code(
        self, loop: ast.While, scope: ast.AST, key: Key, called: Set[ast.AST], closed: bool, shrinks: bool
    ) -> None:
        """Rules out writes by code the loop may reach in a way that is not visible.

        A closed loop runs only its own statements and its helpers. Otherwise
        some other call may reach any function that can write the variable, so
        each of them has to move it in the right direction too. That list is
        complete only for a variable owned by the function running the loop.
        """
        if closed:
            return
        if key[0] is not scope or isinstance(scope, ast.Module):
            raise _Unproven(
                f"the loop runs other code that could change '{key[1]}', which is shared with other functions"
            )
        for _node, writer in self._writes[key]:
            if writer is scope or writer in called:
                continue
            for update in self._straight_line_updates(writer, key):
                if update.shrinks != shrinks:
                    raise _Unproven(f"function '{writer.name}' can move '{key[1]}' away from the limit")

    def _check_limit(
        self, loop: ast.While, scope: ast.AST, key: Key, condition: _Condition,
        called: Set[ast.AST], closed: bool,
    ) -> None:
        """The limit has to be a number, or a variable nothing changes during the loop."""
        limit = condition.limit
        if _number(limit) is not None:
            return
        limit_key = self._resolve(scope, limit.id) if isinstance(limit, ast.Name) else None
        if limit_key is None or limit_key == key:
            raise _Unproven(f"the limit '{ast.unparse(limit)}' is not a number or a plain variable")
        self._check_visible_writes(limit_key)
        inside = {id(node) for _name, node in self._loop_writes(loop)}
        for node, writer in self._writes[limit_key]:
            outside_loop = writer is scope and id(node) not in inside
            if closed:
                safe = outside_loop or (writer is not scope and writer not in called)
            else:
                safe = outside_loop and limit_key[0] is scope
            if not safe:
                raise _Unproven(f"the limit '{limit.id}' can change while the loop runs")

    def _check_geometric(self, key: Key, condition: _Condition, updates: List[Update]) -> None:
        """Dividing or multiplying only helps on the right side of zero."""
        name = key[1]
        if condition.shrinks:
            limit = _number(condition.limit)
            if limit is None or limit < 0 or (condition.inclusive and limit == 0):
                raise _Unproven(f"dividing '{name}' is not proven to pass the limit, because it stops at 0")
            if limit == 0 and any(update.true_division for update in updates):
                raise _Unproven(f"true division brings '{name}' close to 0 without a proven step count")
            return
        for node, _writer in self._writes[key]:
            value = getattr(node, "value", None)
            start = _number(value) if isinstance(node, (ast.Assign, ast.AnnAssign)) and value is not None else None
            if start is not None and start > 0:
                continue
            update = _parse_update(node, name)
            if update is None or update.shrinks:
                raise _Unproven(f"multiplying '{name}' makes progress only from a positive start, which is not proven")

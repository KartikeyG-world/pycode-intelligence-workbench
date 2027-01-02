"""Static iteration bounds for small local iterator state machines.

Only syntax and the existing function index are inspected. No iterator is
constructed or advanced. Anything outside the documented grammar is unresolved.
"""
import ast
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from app.analyzers.function_index import ClassInfo, FunctionIndex, iter_scope_nodes
from app.analyzers.generator_delegation import (
    DelegationResolver, _integer, _scalar_literal, fixed_range_count,
)

_PROTOCOL = ("__init__", "__iter__", "__next__")


@dataclass(frozen=True)
class IteratorBound:
    """Items produced by a fresh local iterator; ``count is None`` is unresolved."""
    count: Optional[int]
    provenance: Optional[str]
    limitations: Tuple[str, ...] = ()

    @property
    def status(self) -> str:
        if self.count is None:
            return "unresolved"
        return "bounded" if self.limitations else "exact"


def _unresolved(reason: str) -> IteratorBound:
    return IteratorBound(None, None, (reason,))


def _body(fn: ast.FunctionDef) -> List[ast.stmt]:
    return fn.body[1:] if ast.get_docstring(fn, clean=False) is not None else fn.body


def _field(node: ast.AST, receiver: str) -> Optional[str]:
    """``name`` for ``<receiver>.name``; mangled and dunder names are refused."""
    if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == receiver and not node.attr.startswith("__")):
        return node.attr
    return None


def _literal(node: ast.AST) -> bool:
    return _integer(node) is not None or (
        isinstance(node, (ast.List, ast.Tuple)) and all(_scalar_literal(x) for x in node.elts)
    )


def _plain_signature(
    fn: ast.FunctionDef,
    *,
    allow_literal_defaults: bool = False,
) -> bool:
    """Accept only simple method signatures without executable expressions."""
    args = fn.args

    if not args.args or (
        args.posonlyargs
        or args.kwonlyargs
        or args.vararg
        or args.kwarg
    ):
        return False

    defaults = list(args.defaults) + [
        default for default in args.kw_defaults if default is not None
    ]

    if defaults:
        if not allow_literal_defaults:
            return False
        if not all(_literal(default) for default in defaults):
            return False

    # Reject annotations regardless of evaluation semantics. They may
    # contain executable code, and the recognizer never evaluates them.
    annotations = [
        arg.annotation
        for arg in (
            args.posonlyargs
            + args.args
            + args.kwonlyargs
        )
        if arg.annotation is not None
    ]

    if args.vararg and args.vararg.annotation:
        annotations.append(args.vararg.annotation)

    if args.kwarg and args.kwarg.annotation:
        annotations.append(args.kwarg.annotation)

    if fn.returns is not None:
        annotations.append(fn.returns)

    if annotations:
        return False

    return True


def _is_candidate(info: ClassInfo) -> bool:
    """A class whose iteration behaviour is user-defined or inherited."""
    return bool(info.node.bases) or any(
        isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name in ("__iter__", "__next__")
        for s in info.node.body
    )


class IteratorRecognizer:
    def __init__(self, index: FunctionIndex, resolver: DelegationResolver):
        self.index = index
        self.resolver = resolver
        self._escaped: Dict[str, bool] = {}

    def _name_escapes(self, name: str) -> bool:
        """True if the class name is used for anything but direct construction."""
        if name not in self._escaped:
            nodes = list(ast.walk(self.index.module_func.node))
            constructors = {id(n.func) for n in nodes if isinstance(n, ast.Call)}
            self._escaped[name] = any(
                (isinstance(n, ast.Name) and n.id == name and id(n) not in constructors)
                or (isinstance(n, ast.arg) and n.arg == name)
                or (isinstance(n, ast.alias) and (n.asname or n.name) == name)
                or (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
                for n in nodes
            )
        return self._escaped[name]

    def _methods(self, info: ClassInfo) -> Optional[Dict[str, ast.FunctionDef]]:
        node = info.node
        if (info.is_conditional or info.parent_scope_id != "<module>" or node.decorator_list
                or node.keywords or getattr(node, "type_params", None)):
            return None
        if node.bases and not (
            len(node.bases) == 1 and isinstance(node.bases[0], ast.Name)
            and node.bases[0].id == "object" and self.resolver._builtin("object")
        ):
            return None
        methods: Dict[str, ast.FunctionDef] = {}
        for position, stmt in enumerate(node.body):
            if isinstance(stmt, ast.Pass) or (
                position == 0 and isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)
            ):
                continue
            if (not isinstance(stmt, ast.FunctionDef) or stmt.name not in _PROTOCOL
                    or stmt.name in methods
                    or stmt.decorator_list
                    or not _plain_signature(
                        stmt,
                        allow_literal_defaults=stmt.name == "__init__",
                    )):
                return None
            methods[stmt.name] = stmt
        return methods if len(methods) == len(_PROTOCOL) else None

    def _fields(self, init: ast.FunctionDef, call: ast.Call) -> Optional[Dict[str, ast.expr]]:
        """Bind literal constructor arguments and read the initial state."""
        params = [a.arg for a in init.args.args]
        receiver, params = params[0], params[1:]
        defaults = init.args.defaults
        if len(call.args) > len(params) or len(defaults) > len(params):
            return None
        values = dict(zip(params[len(params) - len(defaults):], defaults))
        positional = dict(zip(params, call.args))
        values.update(positional)
        for kw in call.keywords:
            if kw.arg not in params or kw.arg in positional:
                return None
            values[kw.arg] = kw.value
        if set(values) != set(params) or not all(_literal(v) for v in values.values()):
            return None

        fields: Dict[str, ast.expr] = {}
        for stmt in _body(init):
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                target, value = stmt.targets[0], stmt.value
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                target, value = stmt.target, stmt.value
            else:
                return None
            name = _field(target, receiver)
            if name is None or name in fields:
                return None
            if isinstance(value, ast.Name) and value.id != receiver:
                value = values.get(value.id)
            if value is None or not _literal(value):
                return None
            fields[name] = value
        return fields

    def _count(self, fn: ast.FunctionDef, fields: Dict[str, ast.expr]) -> Optional[Tuple[int, str]]:
        """Match guard, optional read, one update and return, in that order."""
        if len(fn.args.args) != 1 or fn.args.defaults:
            return None
        receiver = fn.args.args[0].arg
        body = _body(fn)
        if len(body) not in (3, 4):
            return None
        guard, update, result = body[0], body[-2], body[-1]
        read = body[1] if len(body) == 4 else None

        # if self.index <op> <limit>: raise StopIteration
        if not (isinstance(guard, ast.If) and not guard.orelse and len(guard.body) == 1
                and isinstance(guard.body[0], ast.Raise) and guard.body[0].cause is None
                and isinstance(guard.test, ast.Compare) and len(guard.test.ops) == 1):
            return None
        raised = guard.body[0].exc
        if isinstance(raised, ast.Call) and not raised.args and not raised.keywords:
            raised = raised.func
        if not (isinstance(raised, ast.Name) and raised.id == "StopIteration"
                and self.resolver._builtin("StopIteration")):
            return None
        index = _field(guard.test.left, receiver)
        start = _integer(fields[index]) if index in fields else None
        if start is None:
            return None

        # self.index += <literal>  /  self.index -= <literal>
        if not (isinstance(update, ast.AugAssign) and _field(update.target, receiver) == index
                and isinstance(update.op, (ast.Add, ast.Sub))):
            return None
        step = _integer(update.value)
        if not step:
            return None
        if isinstance(update.op, ast.Sub):
            step = -step

        limit_node, sequence, sequence_name = guard.test.comparators[0], None, None
        if (isinstance(limit_node, ast.Call) and isinstance(limit_node.func, ast.Name)
                and limit_node.func.id == "len" and self.resolver._builtin("len")
                and len(limit_node.args) == 1 and not limit_node.keywords):
            sequence_name = _field(limit_node.args[0], receiver)
            sequence = fields.get(sequence_name)
            if not isinstance(sequence, (ast.List, ast.Tuple)):
                return None
            limit = len(sequence.elts)
        else:
            name = _field(limit_node, receiver)
            limit = _integer(fields[name] if name in fields and name != index else limit_node)
        if limit is None:
            return None

        returned = result.value if isinstance(result, ast.Return) else None
        if returned is None:
            return None
        local = None
        if read is not None:
            if not (isinstance(read, ast.Assign) and len(read.targets) == 1
                    and isinstance(read.targets[0], ast.Name) and read.targets[0].id != receiver
                    and isinstance(returned, ast.Name) and returned.id == read.targets[0].id):
                return None
            local = read.value

        if sequence is not None:
            # The element must be read before the index moves.
            if not (isinstance(local, ast.Subscript) and step > 0 and start >= 0
                    and _field(local.value, receiver) == sequence_name
                    and _field(local.slice, receiver) == index):
                return None
        elif local is not None:
            if _field(local, receiver) != index:
                return None
        elif not (_field(returned, receiver) == index or _scalar_literal(returned)):
            return None

        operator = type(guard.test.ops[0])
        if operator is ast.Eq:
            distance = limit - start
            if distance % step or distance // step < 0:
                return None  # steps over the limit and never terminates
            count = distance // step
        elif sequence is not None and operator is not ast.GtE:
            return None  # '>' would index past the end
        elif step > 0 and operator in (ast.GtE, ast.Gt):
            count = fixed_range_count(start, limit + (operator is ast.Gt), step)
        elif step < 0 and operator in (ast.LtE, ast.Lt):
            count = fixed_range_count(start, limit - (operator is ast.Lt), step)
        else:
            return None  # update does not move towards the limit
        return count, "literal sequence" if sequence is not None else "literal-bound counter"

    def _construction(self, call: ast.AST) -> Optional[ClassInfo]:
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
            infos = self.index.name_to_classes.get(call.func.id, [])
            if any(_is_candidate(info) for info in infos):
                return infos[0]
        return None

    def _stored_iterator_alias(
    self,
    caller_id: str,
    source_name: str,
) -> bool:
        """Detect stored iterator instances, including simple assignment aliases."""
        caller = self.index.functions[caller_id]

        statements = list(getattr(caller.node, "body", []))

        if caller_id != "<module>" and self.index.module_func is not None:
            statements += self.index.module_func.node.body

        bindings: Dict[str, List[ast.expr]] = {}

        for node in iter_scope_nodes(statements):
            if isinstance(node, ast.Assign):
                targets = node.targets
                value = node.value

            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
                value = node.value

            elif isinstance(node, ast.NamedExpr):
                targets = [node.target]
                value = node.value

            else:
                continue

            if value is None:
                continue

            for target in targets:
                if isinstance(target, ast.Name):
                    bindings.setdefault(target.id, []).append(value)

        def reaches_constructor(name: str, visited: set) -> bool:
            if name in visited:
                return False

            visited = visited | {name}

            for value in bindings.get(name, []):
                if self._construction(value) is not None:
                    return True

                if isinstance(value, ast.Name):
                    if reaches_constructor(value.id, visited):
                        return True

            return False

        return reaches_constructor(source_name, set())

    def bound(self, caller_id: str, source: ast.expr) -> Optional[IteratorBound]:
        """None means the source is not a local custom iterator."""
        caller = self.index.functions[caller_id]
        if isinstance(source, ast.Name):
            if self._stored_iterator_alias(caller_id, source.id):
                return _unresolved(
                "A stored iterator instance or alias has no proven state at loop entry."
            )
            return None

        info = self._construction(source)
        if info is None:
            return None
        name = info.name
        self.resolver._scan_namespace()
        patched = self.resolver._unsafe_async_names & {name, "len", "StopIteration", *_PROTOCOL}
        if (self.resolver._dynamic_namespace or self.resolver._async_reflection
                or self.index.wildcard_import_positions or patched):
            return _unresolved("Reflection or namespace mutation prevents a proof.")
        if (len(self.index.name_to_classes[name]) != 1 or name.startswith("__")
                or self._name_escapes(name)
                or (caller_id == "<module>" and info.node.end_lineno >= source.lineno)):
            return _unresolved(f"The constructor '{name}' is not unambiguous.")
        methods = self._methods(info)
        if methods is None:
            return _unresolved(f"Class '{name}' has unsupported bases, decorators or members.")

        iterate = methods["__iter__"]
        statements = _body(iterate)
        if not (len(iterate.args.args) == 1 and len(statements) == 1
                and isinstance(statements[0], ast.Return)
                and isinstance(statements[0].value, ast.Name)
                and statements[0].value.id == iterate.args.args[0].arg):
            return _unresolved(f"'{name}.__iter__' must only return self.")
        fields = self._fields(methods["__init__"], source)
        if fields is None:
            return _unresolved(f"Initial state of '{name}' is not literal.")
        proof = self._count(methods["__next__"], fields)
        if proof is None:
            return _unresolved(f"'{name}.__next__' is outside the supported state-machine grammar.")
        return IteratorBound(proof[0], f"{info.class_id}: {proof[1]}")


def collect_iterator_bounds(
    index: FunctionIndex, resolver: DelegationResolver
) -> Dict[ast.expr, IteratorBound]:
    """Evidence for every synchronous ``for`` statement over a local iterator."""
    bounds: Dict[ast.expr, IteratorBound] = {}
    if not index.classes:
        return bounds
    recognizer = IteratorRecognizer(index, resolver)
    for func_id, info in index.functions.items():
        for node in iter_scope_nodes(info.node.body):
            if not isinstance(node, ast.For):
                continue
            bound = recognizer.bound(func_id, node.iter)
            if bound is None:
                continue
            if bound.count is not None and any(
                isinstance(n, (ast.Break, ast.Return, ast.Raise))
                for n in iter_scope_nodes(node.body)
            ):
                bound = IteratorBound(bound.count, bound.provenance, ("The consumer may exit early.",))
            bounds[node.iter] = bound
    return bounds

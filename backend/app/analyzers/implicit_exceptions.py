"""Versioned, AST-only summary of statement-level implicit exception sources.

IMPLICIT_EXCEPTION_TABLE lists the Python operations whose implicit failure
modes the CFG builder models, with the conservative set of built-in exception
classes each operation may raise when the receiver and operands are proven to
use built-in semantics. Nothing here executes analyzed code: exception classes
are looked up in the trusted builtins module and every decision is based on
syntax and literal values only.

exceptions is None marks a candidate source whose type cannot be established
statically (dynamic calls, unproven receivers, and custom protocols such as
properties, descriptors, or dunder overrides). Such sources are never assigned
a fabricated exception type.
"""

import ast
import builtins
import operator
from dataclasses import dataclass
from typing import Callable, List, Optional, Set, Tuple

IMPLICIT_EXCEPTION_TABLE_VERSION = "1.4"

# kind -> conservative built-in exception class names, or None when unknown.
IMPLICIT_EXCEPTION_TABLE = {
    "subscription": ("IndexError", "KeyError", "TypeError"),
    "slice": ("TypeError",),
    "attribute": ("AttributeError",),
    "binary_arithmetic": ("TypeError", "ZeroDivisionError", "OverflowError", "ValueError"),
    "binary_shift": ("TypeError", "ValueError"),
    "unary": ("TypeError",),
    "comparison": ("TypeError",),
    "membership": None,
    "builtin_call": None,
    "call": None,
    "iteration": ("TypeError",),
    "async_iterator_acquisition": None,
    "async_iteration": None,
    "unpacking": ("TypeError", "ValueError"),
    "context_entry": None,
    "async_context_entry": None,
    "async_context_exit": None,
    "delete_target": None,
    "await": None,
}

_SEQUENCE_BUILDERS = {"list", "tuple", "set", "frozenset", "sorted", "reversed", "enumerate"}
_GENEXP_CONSUMERS = {
    "list", "tuple", "set", "frozenset", "sorted", "dict",
    "sum", "any", "all", "min", "max", "next",
}
_GENEXP_NONCONSUMERS = {"len", "bool"}
_LITERAL_SAFE_BUILTINS = {"int", "float", "str", "repr", "abs", "ord", "chr", "round"}
_INERT_STATEMENTS = (ast.Pass, ast.Break, ast.Continue, ast.Global, ast.Nonlocal)
_SAFE_LITERAL_TYPES = (int, float, complex, str, bytes, bool, type(None))
_MAX_FOLD_SIZE = 4096
_BUILTIN_VALUE_KINDS = {
    list: "list",
    tuple: "tuple",
    set: "set",
    dict: "dict",
    str: "str",
    bytes: "bytes",
    int: "int",
    float: "float",
    complex: "complex",
    bool: "bool",
    type(None): "none",
}
_BUILTIN_CONSTRUCTOR_KINDS = {
    "list": "list",
    "tuple": "tuple",
    "dict": "dict",
    "set": "set",
    "frozenset": "set",
    "str": "str",
    "bytes": "bytes",
    "int": "int",
    "float": "float",
    "complex": "complex",
    "bool": "bool",
    "range": "range",
}
_SEQUENCE_KINDS = {"list", "tuple", "str", "bytes", "range"}
_SUBSCRIPTABLE_KINDS = _SEQUENCE_KINDS | {"dict"}


@dataclass(frozen=True)
class ImplicitSource:
    kind: str
    exceptions: Optional[Tuple[str, ...]]
    description: str

    def ancestors(self) -> Optional[Set[type]]:
        """Union of exception classes in the MRO of every possible exception."""
        if self.exceptions is None:
            return None
        result: Set[type] = set()
        for name in self.exceptions:
            cls = getattr(builtins, name)
            result.update(base for base in cls.__mro__ if issubclass(base, BaseException))
        return result


def literal_value(node: ast.AST) -> Tuple[bool, object]:
    """Return (True, value) for side-effect-free literal syntax."""
    if isinstance(node, ast.Constant) and isinstance(node.value, _SAFE_LITERAL_TYPES):
        return True, node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        ok, value = literal_value(node.operand)
        if ok and isinstance(value, (int, float, complex)) and not isinstance(value, bool):
            return True, (-value if isinstance(node.op, ast.USub) else value)
    if isinstance(node, (ast.List, ast.Tuple)) and all(literal_value(e)[0] for e in node.elts):
        values = [literal_value(e)[1] for e in node.elts]
        return True, values if isinstance(node, ast.List) else tuple(values)
    return False, None


def _is_sized_display(node: ast.AST) -> bool:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.ListComp, ast.SetComp, ast.DictComp)):
        return True
    if isinstance(node, ast.Dict):
        return all(k is not None for k in node.keys)
    return isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))


class ImplicitExceptionAnalyzer:
    """Collects implicit exception sources for the expressions one statement evaluates."""

    def __init__(self, bound_names: Set[str]):
        # A built-in spelling bound anywhere in the module is not trusted.
        self.bound_names = bound_names

    def _builtin_name(self, node: ast.AST) -> Optional[str]:
        if (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Load)
            and node.id not in self.bound_names
            and hasattr(builtins, node.id)
        ):
            return node.id
        return None

    def _proven_sized(self, node: ast.AST) -> bool:
        """True when measuring node cannot fail because it is a sized object."""
        if _is_sized_display(node):
            return True
        if isinstance(node, ast.Call):
            name = self._builtin_name(node.func)
            if name in _SEQUENCE_BUILDERS | {"dict", "range"}:
                return True
        return False

    def _proven_iterable(self, node: ast.AST) -> bool:
        """True when iterating node cannot fail on type."""
        if self._proven_sized(node) or isinstance(node, ast.GeneratorExp):
            return True
        if isinstance(node, ast.Call):
            name = self._builtin_name(node.func)
            if name in {"zip", "map", "filter", "enumerate", "reversed"}:
                return True
        return False

    def _proven_builtin_kind(self, node: ast.AST) -> Optional[str]:
        """Return a built-in kind when syntax proves the value uses built-in semantics."""
        ok, value = literal_value(node)
        if ok:
            return _BUILTIN_VALUE_KINDS.get(type(value))
        if isinstance(node, ast.Constant):
            return _BUILTIN_VALUE_KINDS.get(type(node.value))
        if isinstance(node, (ast.List, ast.ListComp)):
            return "list"
        if isinstance(node, ast.Tuple):
            return "tuple"
        if isinstance(node, (ast.Set, ast.SetComp)):
            return "set"
        if isinstance(node, (ast.Dict, ast.DictComp)):
            return "dict"
        if isinstance(node, ast.JoinedStr):
            return "str"
        if isinstance(node, ast.Call):
            return _BUILTIN_CONSTRUCTOR_KINDS.get(self._builtin_name(node.func) or "")
        return None

    def _proven_builtin(self, node: ast.AST) -> bool:
        return self._proven_builtin_kind(node) is not None

    def _proven_index(self, node: ast.AST) -> bool:
        ok, value = literal_value(node)
        return ok and type(value) is int

    def _proven_slice_bound(self, node: Optional[ast.AST]) -> bool:
        if node is None:
            return True
        ok, value = literal_value(node)
        return ok and (value is None or type(value) is int)

    def _table_or_unknown(self, kind: str, proven: bool):
        return IMPLICIT_EXCEPTION_TABLE[kind] if proven else None

    def statement_sources(
        self, stmt: ast.stmt,
        protocol_yield_modeled: Optional[Callable[[ast.AST], bool]] = None,
    ) -> Tuple[List[ImplicitSource], List[str]]:
        """Return (sources, uncovered operation descriptions) for one statement."""
        self.protocol_yield_modeled = protocol_yield_modeled
        self.sources: List[ImplicitSource] = []
        self.uncovered: List[str] = []
        if isinstance(stmt, _INERT_STATEMENTS):
            return [], []

        if isinstance(stmt, (ast.Return, ast.Expr)):
            if stmt.value is not None:
                self.visit(stmt.value)
        elif isinstance(stmt, ast.Raise):
            # The explicit raise itself is dispatched separately.
            if stmt.exc is not None:
                self.visit(stmt.exc)
            if stmt.cause is not None:
                self.visit(stmt.cause)
        elif isinstance(stmt, ast.Assign):
            self.visit(stmt.value)
            display = isinstance(stmt.value, (ast.Tuple, ast.List))
            for target in stmt.targets:
                self._target(target, display, value=stmt.value)
        elif isinstance(stmt, ast.AnnAssign):
            if stmt.value is not None:
                self.visit(stmt.value)
                self._target(stmt.target, isinstance(stmt.value, (ast.Tuple, ast.List)), value=stmt.value)
        elif isinstance(stmt, ast.AugAssign):
            self.visit(stmt.value)
            self.visit(stmt.target)
            if isinstance(stmt.target, ast.Subscript):
                self._subscription(stmt.target, store=True)
            self._binary(stmt.op, stmt.target, stmt.value)
        elif isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                self._target(target, False, delete=True)
        elif isinstance(stmt, (ast.If, ast.While)):
            self.visit(stmt.test)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            self.visit(
                stmt.iter,
                consume_genexp=isinstance(stmt.iter, ast.GeneratorExp),
                async_consumer=isinstance(stmt, ast.AsyncFor),
            )
            if isinstance(stmt, ast.AsyncFor):
                self._add("async_iterator_acquisition", "async iterator acquisition")
                self._add("async_iteration", "async iterator advancement")
            else:
                self._iteration(stmt.iter)
            self._target(stmt.target, False)
        elif isinstance(stmt, ast.Assert):
            self.visit(stmt.test)
            if stmt.msg is not None:
                self.visit(stmt.msg)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self.visit(item.context_expr)
                kind = "async_context_entry" if isinstance(stmt, ast.AsyncWith) else "context_entry"
                description = "async context manager entry" if isinstance(stmt, ast.AsyncWith) else "context manager entry"
                self._add(kind, description)
                if item.optional_vars is not None:
                    self._target(item.optional_vars, False)
        elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            self.visit(stmt.subject)
            self.uncovered.append("match pattern evaluation")
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            self.uncovered.append("import statement")
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.decorator_list:
                for decorator in stmt.decorator_list:
                    self.visit(decorator)
                self.uncovered.append("decorator application")
            args = getattr(stmt, "args", None)
            if args is not None:
                for default in list(args.defaults) + list(args.kw_defaults):
                    if default is not None:
                        self.visit(default)
            for base in getattr(stmt, "bases", []):
                self.visit(base)
        return self.sources, self.uncovered

    def _add(self, kind: str, description: str, exceptions="table"):
        if exceptions == "table":
            exceptions = IMPLICIT_EXCEPTION_TABLE[kind]
        self.sources.append(
            ImplicitSource(kind, tuple(exceptions) if exceptions is not None else None, description)
        )

    def _target(self, target: ast.AST, display: bool, delete: bool = False, value=None):
        if isinstance(target, ast.Name):
            return
        if isinstance(target, ast.Attribute):
            self.visit(target.value)
            self._add(
                "attribute",
                "attribute store/delete",
                self._table_or_unknown("attribute", self._proven_builtin(target.value)),
            )
            return
        if isinstance(target, ast.Subscript):
            self.visit(target.value)
            self.visit(target.slice)
            self._subscription(target, store=True)
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            starred = any(isinstance(e, ast.Starred) for e in target.elts)
            if not delete:
                safe = False
                if display and not starred and value is not None:
                    safe = len(value.elts) == len(target.elts) and not any(
                        isinstance(e, ast.Starred) for e in value.elts
                    )
                if not safe:
                    proven = value is not None and self._proven_builtin_kind(value) in _SEQUENCE_KINDS | {"set", "dict"}
                    self._add("unpacking", "iterable unpacking", self._table_or_unknown("unpacking", proven))
            for elt in target.elts:
                self._target(elt.value if isinstance(elt, ast.Starred) else elt, False, delete=delete)
            return
        if isinstance(target, ast.Starred):
            self._target(target.value, False, delete=delete)

    def _subscription(self, node: ast.Subscript, store: bool = False):
        writing = store or isinstance(node.ctx, ast.Del)
        if isinstance(node.slice, ast.Slice):
            if writing:
                self._add("slice", "slice store/delete", None)
                return
            proven_container = self._proven_builtin_kind(node.value) in _SEQUENCE_KINDS
            proven_bounds = all(
                self._proven_slice_bound(bound)
                for bound in (node.slice.lower, node.slice.upper, node.slice.step)
            )
            if proven_container and proven_bounds:
                return
            self._add("slice", "slice", self._table_or_unknown("slice", proven_container and proven_bounds))
            return
        ok_container, container = literal_value(node.value)
        ok_index, index = literal_value(node.slice)
        if ok_container and ok_index and isinstance(node.value, (ast.List, ast.Tuple, ast.Constant)):
            try:
                container[index]
                return
            except Exception:
                pass
        if (
            not writing
            and isinstance(node.slice, ast.Constant)
            and type(node.slice.value) is int
            and isinstance(node.value, (ast.List, ast.Tuple))
            and -len(node.value.elts) <= node.slice.value < len(node.value.elts)
        ):
            return
        proven = (
            self._proven_builtin_kind(node.value) in _SUBSCRIPTABLE_KINDS
            and (self._proven_index(node.slice) or self._proven_builtin(node.slice))
        )
        self._add(
            "subscription",
            "subscript store/delete" if writing else "subscription",
            self._table_or_unknown("subscription", proven),
        )

    def _binary(self, op, left, right):
        shift = isinstance(op, (ast.LShift, ast.RShift))
        if left is not None:
            lok, lv = literal_value(left)
            rok, rv = literal_value(right)
            if lok and rok:
                try:
                    self._fold(op, lv, rv)
                    return
                except Exception:
                    pass
        proven = left is not None and self._proven_builtin(left) and self._proven_builtin(right)
        kind = "binary_shift" if shift else "binary_arithmetic"
        self._add(kind, "shift" if shift else "arithmetic", self._table_or_unknown(kind, proven))

    @staticmethod
    def _fold(op, lv, rv):
        table = {
            ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
            ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
            ast.Pow: operator.pow, ast.BitOr: operator.or_, ast.BitAnd: operator.and_,
            ast.BitXor: operator.xor, ast.LShift: operator.lshift, ast.RShift: operator.rshift,
        }
        fn = table.get(type(op))
        if fn is None:
            raise TypeError("unfoldable operator")
        numeric = (int, float, complex)
        if isinstance(op, ast.Pow) and isinstance(rv, numeric) and abs(rv) > 64:
            raise ValueError("power too large to fold")
        if isinstance(op, ast.Mult):
            if isinstance(lv, (str, bytes, list, tuple)) and isinstance(rv, int) and abs(rv) > _MAX_FOLD_SIZE:
                raise ValueError("repetition too large to fold")
            if isinstance(rv, (str, bytes, list, tuple)) and isinstance(lv, int) and abs(lv) > _MAX_FOLD_SIZE:
                raise ValueError("repetition too large to fold")
        if isinstance(op, ast.LShift) and isinstance(rv, int) and rv > _MAX_FOLD_SIZE:
            raise ValueError("shift too large to fold")
        fn(lv, rv)

    def _iteration(self, iterable: ast.AST):
        if isinstance(iterable, ast.GeneratorExp) or self._proven_iterable(iterable):
            return
        self._add(
            "iteration",
            "iteration",
            self._table_or_unknown("iteration", self._proven_builtin_kind(iterable) in _SEQUENCE_KINDS | {"set", "dict"}),
        )

    def _call(self, node: ast.Call):
        name = self._builtin_name(node.func)
        if name is None:
            self._add("call", "dynamic call")
            return
        args_literal = not node.keywords and all(literal_value(a)[0] for a in node.args)
        if name == "len" and len(node.args) == 1 and not node.keywords:
            if isinstance(node.args[0], ast.GeneratorExp):
                # Generator expressions produce generator objects, which have no length.
                self._add("builtin_call", "len() of generator expression", ("TypeError",))
                return
            if self._proven_sized(node.args[0]):
                return
        if name == "bool" and len(node.args) <= 1 and not node.keywords and not any(
            isinstance(a, ast.Starred) for a in node.args
        ):
            return
        if name in _LITERAL_SAFE_BUILTINS and args_literal and len(node.args) == 1:
            try:
                getattr(builtins, name)(literal_value(node.args[0])[1])
                return
            except Exception:
                pass
        if (
            name == "range"
            and args_literal
            and 1 <= len(node.args) <= 3
            and all(type(literal_value(a)[1]) is int for a in node.args)
        ):
            return
        if (
            name in _SEQUENCE_BUILDERS
            and len(node.args) == 1
            and not node.keywords
            and self._proven_sized(node.args[0])
        ):
            return
        if name in _SEQUENCE_BUILDERS | {"dict"} and not node.args and not node.keywords:
            return
        self._add("builtin_call", "built-in call")

    def visit(self, node: ast.AST, consume_genexp: bool = False, async_consumer: bool = False):
        if node is None or isinstance(node, ast.Lambda):
            return
        if getattr(node, "is_synthetic", False) and isinstance(node, ast.Name):
            return

        if isinstance(node, ast.GeneratorExp):
            self._visit_generator_exp(node, consumed=consume_genexp, async_consumer=async_consumer)
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)):
            for gen in node.generators:
                self.visit(
                    gen.iter,
                    consume_genexp=isinstance(gen.iter, ast.GeneratorExp),
                    async_consumer=gen.is_async,
                )
                if gen.is_async:
                    self._add("async_iterator_acquisition", "async comprehension iterator acquisition")
                    self._add("async_iteration", "async comprehension iterator advancement")
                else:
                    self._iteration(gen.iter)
                self._target(gen.target, False)
                for cond in gen.ifs:
                    self.visit(cond)
            if isinstance(node, ast.DictComp):
                self.visit(node.key)
                self.visit(node.value)
            else:
                self.visit(node.elt)
            return

        if isinstance(node, ast.Subscript):
            self.visit(node.value)
            self.visit(node.slice)
            self._subscription(node)
            return

        if isinstance(node, ast.Attribute):
            self.visit(node.value)
            self._add(
                "attribute",
                "attribute access",
                self._table_or_unknown("attribute", self._proven_builtin(node.value)),
            )
            return

        if isinstance(node, ast.BinOp):
            self.visit(node.left)
            self.visit(node.right)
            self._binary(node.op, node.left, node.right)
            return

        if isinstance(node, ast.UnaryOp):
            self.visit(node.operand)
            if not isinstance(node.op, ast.Not) and not literal_value(node)[0]:
                self._add(
                    "unary",
                    "unary operation",
                    self._table_or_unknown("unary", self._proven_builtin(node.operand)),
                )
            return

        if isinstance(node, ast.Compare):
            self.visit(node.left)
            for comp in node.comparators:
                self.visit(comp)
            operands = [node.left, *node.comparators]
            if all(literal_value(o)[0] for o in operands):
                try:
                    for left, op, right in zip(operands, node.ops, operands[1:]):
                        lv, rv = literal_value(left)[1], literal_value(right)[1]
                        if isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                            lv < rv
                        elif isinstance(op, (ast.In, ast.NotIn)):
                            lv in rv
                    return
                except Exception:
                    pass
            if any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
                self._add("membership", "membership test")
            if any(
                not isinstance(op, (ast.Eq, ast.NotEq, ast.Is, ast.IsNot, ast.In, ast.NotIn))
                for op in node.ops
            ):
                proven = all(self._proven_builtin(operand) for operand in operands)
                self._add("comparison", "ordering comparison", self._table_or_unknown("comparison", proven))
            return

        if isinstance(node, ast.Call):
            self.visit(node.func)
            consumer = self._consumes_generator_arguments(node)
            nonconsumer = self._builtin_name(node.func) in _GENEXP_NONCONSUMERS
            for arg in node.args:
                value = arg.value if isinstance(arg, ast.Starred) else arg
                if isinstance(value, ast.GeneratorExp):
                    self._visit_generator_exp(
                        value,
                        consumed=consumer and not isinstance(arg, ast.Starred),
                        report_deferred=not consumer and not nonconsumer,
                    )
                else:
                    self.visit(value)
            for kw in node.keywords:
                self.visit(kw.value)
            self._call(node)
            return

        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            if node.value is not None:
                self.visit(node.value)
            if not (
                isinstance(node, ast.Yield)
                and self.protocol_yield_modeled is not None
                and self.protocol_yield_modeled(node)
            ):
                self.uncovered.append("exception injection at yield suspension")
            return

        if isinstance(node, ast.Await):
            self.visit(node.value)
            self._add("await", "await")
            return

        if isinstance(node, ast.FormattedValue):
            self.visit(node.value)
            if node.format_spec is not None:
                self.visit(node.format_spec)
            if node.conversion and node.conversion > 0:
                self._add("builtin_call", "f-string conversion")
            return

        for child in ast.iter_child_nodes(node):
            self.visit(child)

    def _consumes_generator_arguments(self, node: ast.Call) -> bool:
        return self._builtin_name(node.func) in _GENEXP_CONSUMERS and not node.keywords

    def _is_async_generator_exp(self, node: ast.GeneratorExp) -> bool:
        expressions = (
            node.elt,
            *(condition for gen in node.generators for condition in gen.ifs),
            *(gen.iter for gen in node.generators[1:]),
        )
        return any(gen.is_async for gen in node.generators) or any(
            self._contains_await(expression) for expression in expressions
        )

    def _contains_await(self, node: ast.AST) -> bool:
        if isinstance(node, (ast.Lambda, ast.GeneratorExp)):
            return False
        if isinstance(node, ast.Await):
            return True
        return any(self._contains_await(child) for child in ast.iter_child_nodes(node))

    def _visit_generator_exp(
        self,
        node: ast.GeneratorExp,
        consumed: bool,
        report_deferred: bool = True,
        async_consumer: bool = False,
    ):
        """Model generator-expression creation and, when consumed, its deferred body."""
        if not node.generators:
            return
        is_async_generator = self._is_async_generator_exp(node)
        consumed = consumed and is_async_generator == async_consumer
        outer = node.generators[0]
        # Creating a generator expression evaluates only the outermost iterable.
        self.visit(
            outer.iter,
            consume_genexp=consumed and isinstance(outer.iter, ast.GeneratorExp),
            async_consumer=outer.is_async,
        )
        if outer.is_async:
            self._add("async_iterator_acquisition", "async generator expression iterator acquisition")
            if consumed:
                self._add("async_iteration", "async generator expression iterator advancement")
        elif not outer.is_async:
            self._iteration(outer.iter)
        if not consumed:
            if report_deferred:
                # The body may still run later; keep an unknown candidate so
                # handlers remain reachable and report the deferred path.
                self._add("call", "deferred generator expression execution")
                self.uncovered.append("deferred generator expression execution")
            return
        self._target(outer.target, False)
        for cond in outer.ifs:
            self.visit(cond)
        for gen in node.generators[1:]:
            self.visit(
                gen.iter,
                consume_genexp=isinstance(gen.iter, ast.GeneratorExp),
                async_consumer=gen.is_async,
            )
            if gen.is_async:
                self._add("async_iterator_acquisition", "async generator expression iterator acquisition")
                self._add("async_iteration", "async generator expression iterator advancement")
            else:
                self._iteration(gen.iter)
            self._target(gen.target, False)
            for cond in gen.ifs:
                self.visit(cond)
        self.visit(node.elt)

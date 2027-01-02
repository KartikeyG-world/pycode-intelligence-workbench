"""Static, provenance-gated costs for ``collections.Counter`` (issue #370).

A Counter is a hash table, so each counted element costs one average
constant-time hash and lookup. That holds for built-in keys of bounded size. It
is not assumed for a source class with its own ``__hash__`` or ``__eq__``.
"""
import ast
import re
from dataclasses import dataclass
from typing import Optional, Tuple

from app.analyzers.complexity_classes import ComplexityClass
from app.analyzers.container_receivers import CONTAINER_METHODS, ContainerReceivers
from app.analyzers.function_index import FunctionIndex

COUNTING_METHODS = frozenset({"update", "subtract"})
_HASHING = "assumes average O(1) hashing and equality of keys"
# Built-ins whose result has one item per item of the first argument.
_SAME_ITEMS = frozenset({"list", "tuple", "set", "sorted", "reversed", "iter"})
# Methods that return a container or string as large as their receiver.
_SIZED_METHODS = frozenset({"split", "splitlines", "rsplit", "lower", "upper", "casefold", "strip",
                            "keys", "values", "items", "copy"})
_MAX_DEPTH = 8


@dataclass(frozen=True)
class CounterCost:
    """``time`` is None when the operation is recognised but not priced."""
    time: Optional[ComplexityClass]
    space: ComplexityClass
    description: str
    # The keys stay in the receiver after the call.
    retains: bool = False


class _Unpriced(Exception):
    """The input gives no basis for a bound; the message says why."""


class CounterCostModel:
    def __init__(self, index: FunctionIndex, receivers: ContainerReceivers):
        self.index = index
        self.receivers = receivers

    def constructor(self, scope: str, call: ast.Call) -> CounterCost:
        return self._counting(scope, call, "Counter()", "builds a hash table of its input's elements", False)

    def method(self, scope: str, call: ast.Call, name: str) -> Optional[CounterCost]:
        """The cost of a method specific to Counter, or None for an inherited one."""
        if name in COUNTING_METHODS:
            return self._counting(scope, call, f"Counter.{name}()", "visits every input element once", True)
        return self._most_common(call) if name == "most_common" else None

    def _counting(self, scope: str, call: ast.Call, label: str, effect: str, retains: bool) -> CounterCost:
        try:
            if len(call.args) > 1 or any(isinstance(arg, ast.Starred) for arg in call.args):
                raise _Unpriced("unsupported argument form")
            # Explicit keywords are a fixed number of keys; ``**counts`` is not.
            degree = int(any(keyword.arg is None for keyword in call.keywords))
            if call.args:
                degree = max(degree, self._input_degree(scope, call.args[0]))
        except _Unpriced as reason:
            return CounterCost(None, ComplexityClass.constant(), f"collections.{label}: {reason}", retains)
        size = ComplexityClass.polynomial(float(degree)) if degree else ComplexityClass.constant()
        return CounterCost(
            size, size,
            f"collections.{label} {effect}: {size.big_o} time and up to {size.big_o} new entries; {_HASHING}",
            retains,
        )

    @staticmethod
    def _most_common(call: ast.Call) -> CounterCost:
        limit: Optional[ast.expr] = None
        supported = len(call.args) + len(call.keywords) <= 1
        if supported and call.args:
            limit = call.args[0]
        elif supported and call.keywords:
            limit = call.keywords[0].value
            supported = call.keywords[0].arg == "n"
        constant = isinstance(limit, ast.Constant)
        if (not supported or isinstance(limit, ast.Starred)
                or constant and limit.value is not None and type(limit.value) is not int):
            return CounterCost(None, ComplexityClass.constant(),
                               "collections.Counter.most_common(): unsupported argument form")
        if constant and limit.value is not None:
            return CounterCost(
                ComplexityClass.linear(), ComplexityClass.constant(),
                f"collections.Counter.most_common({limit.value}) scans every entry and keeps a fixed number: O(n) time",
            )
        description = "collections.Counter.most_common() sorts every entry by count: O(n log n) time, O(n) result"
        if limit is not None and not constant:
            description = (
                "collections.Counter.most_common(k) with k not fixed: O(n log k) for k below the number of "
                "entries, bounded by O(n log n); up to O(n) result"
            )
        return CounterCost(ComplexityClass.linearithmic(), ComplexityClass.linear(), description)

    def _input_degree(self, scope: str, node: ast.expr, depth: int = 0) -> int:
        """Polynomial degree of the number of counted elements."""
        if depth > _MAX_DEPTH:
            raise _Unpriced("the input is bound through too many names to follow")
        if isinstance(node, ast.Constant):
            if node.value is None or isinstance(node.value, (str, bytes)):
                return 0
            raise _Unpriced("the input is not iterable")
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            degree = 0
            for element in node.elts:
                if isinstance(element, ast.Starred):
                    degree = max(degree, self._input_degree(scope, element.value, depth + 1), 1)
                else:
                    self._check_key(scope, element)
            return degree
        if isinstance(node, ast.Dict):
            degree = 0
            for key, value in zip(node.keys, node.values):
                if key is None:
                    degree = max(degree, self._input_degree(scope, value, depth + 1), 1)
                else:
                    self._check_key(scope, key)
            return degree
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            self._check_key(scope, node.key if isinstance(node, ast.DictComp) else node.elt)
            if any(generator.is_async for generator in node.generators):
                raise _Unpriced("the input is an asynchronous comprehension")
            for generator in node.generators:
                self._check_names(scope, generator.iter)
            return len(node.generators)
        if isinstance(node, ast.Name):
            return self._name_degree(scope, node, depth)
        if isinstance(node, ast.Subscript):
            self._check_names(scope, node.value)
            return 1
        if isinstance(node, ast.Attribute):
            return 1
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.BitOr, ast.BitAnd)):
            return max(self._input_degree(scope, side, depth + 1) for side in (node.left, node.right))
        if isinstance(node, ast.Call):
            return self._call_degree(scope, node, depth)
        raise _Unpriced("the input has no established size")

    def _call_degree(self, scope: str, node: ast.Call, depth: int) -> int:
        if self.receivers.is_counter_constructor(scope, node):
            return self._input_degree(scope, node.args[0], depth + 1) if len(node.args) == 1 else 1
        if isinstance(node.func, ast.Attribute) and node.func.attr in _SIZED_METHODS:
            # The call itself is priced, or left unresolved, at its own site.
            self._check_names(scope, node.func.value)
            return 1
        _, reason = self.index.resolve_call(scope, node)
        name = reason.removeprefix("builtin:") if reason and reason.startswith("builtin:") else None
        if name in _SAME_ITEMS and len(node.args) == 1 and not isinstance(node.args[0], ast.Starred):
            return self._input_degree(scope, node.args[0], depth + 1)
        if name in ("range", "enumerate", "zip"):
            for arg in node.args:
                self._check_names(scope, arg)
            return 1
        raise _Unpriced("the input comes from a call whose result size is not established")

    def _name_degree(self, scope: str, node: ast.Name, depth: int) -> int:
        self._check_names(scope, node)
        receiver = self.receivers.expression(scope, node)
        if receiver is not None and receiver.kind not in CONTAINER_METHODS:
            raise _Unpriced("iterating the input runs code of a custom or abstract collection")
        degree = 1
        for value in self._values(scope, node.id):
            if isinstance(value, ast.GeneratorExp):
                raise _Unpriced("the work of a stored generator is not established")
            if isinstance(value, ast.Call):
                target, _ = self.index.resolve_call(scope, value)
                if target is not None and target.is_generator:
                    raise _Unpriced("the work of a stored generator is not established")
            elif isinstance(value, (ast.ListComp, ast.SetComp, ast.DictComp)):
                degree = max(degree, self._input_degree(scope, value, depth + 1))
        return degree

    def _values(self, scope: str, name: str) -> Tuple[ast.expr, ...]:
        """Values assigned to a name in its own scope."""
        return tuple(
            node.value for node in self.receivers.scope_bindings(scope).get(name, ())
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
        )

    def _check_names(self, scope: str, node: ast.AST) -> None:
        """Reject inputs whose visible annotation or value holds custom keys."""
        arguments = getattr(self.index.functions[scope].node, "args", None)
        for child in ast.walk(node):
            if not isinstance(child, ast.Name):
                continue
            if arguments is not None:
                for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs):
                    if arg.arg == child.id and arg.annotation is not None:
                        self._check_annotation(arg.annotation)
            for binding in self.receivers.scope_bindings(scope).get(child.id, ()):
                if isinstance(binding, ast.AnnAssign):
                    self._check_annotation(binding.annotation)
            for value in self._values(scope, child.id):
                if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                    for element in value.elts:
                        self._check_key(scope, element)
                elif isinstance(value, (ast.ListComp, ast.SetComp)):
                    self._check_key(scope, value.elt)

    def _check_annotation(self, annotation: ast.expr) -> None:
        # Quoted annotations name classes too, so read the words of the source.
        for word in re.findall(r"\w+", ast.unparse(annotation)):
            self._check_class(word)

    def _check_key(self, scope: str, key: ast.expr) -> None:
        if isinstance(key, ast.Tuple):
            for element in key.elts:
                self._check_key(scope, element)
        elif isinstance(key, ast.Call) and isinstance(key.func, ast.Name):
            self._check_class(key.func.id)
        elif isinstance(key, ast.Name):
            self._check_names(scope, key)

    def _check_class(self, name: str) -> None:
        for cls in self.index.name_to_classes.get(name, ()):
            node = cls.node
            plain = all(isinstance(base, ast.Name) and base.id == "object" for base in node.bases)
            # A decorator such as ``dataclass`` may generate both methods.
            if (not plain or node.keywords or node.decorator_list
                    or any(cls.is_rebound(method) or self.index.class_methods.get((cls.class_id, method))
                           for method in ("__hash__", "__eq__"))):
                raise _Unpriced(f"the hashing and equality cost of '{name}' keys is not established")

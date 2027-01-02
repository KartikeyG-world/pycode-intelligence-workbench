"""Static iteration bounds for loops and comprehension clauses over ``zip``.

``zip`` stops with its shortest input, so one proven input bounds the whole
iteration, whatever the others are. Only syntax and existing provenance are
inspected; nothing is iterated.
"""
import ast
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Tuple

from app.analyzers.container_receivers import CONTAINER_METHODS, ContainerReceivers
from app.analyzers.function_index import FunctionIndex, iter_scope_nodes
from app.analyzers.generator_delegation import _integer, _scalar_literal, fixed_range_count

# Built-ins that yield one item per item of their first argument.
_SAME_LENGTH = frozenset({"enumerate", "iter", "list", "reversed", "sorted", "tuple"})
_DICT_VIEWS = frozenset({"items", "keys", "values"})


@dataclass(frozen=True)
class ZipBound:
    """Items produced by one ``zip`` call.

    ``count`` is a fixed bound. Otherwise ``sized`` holds the proven inputs,
    each of which bounds the iteration, and an empty ``sized`` is unresolved.
    """
    count: Optional[int]
    sized: Tuple[ast.expr, ...]
    provenance: Optional[str]
    limitations: Tuple[str, ...] = ()
    strict_note: Optional[str] = None

    @property
    def status(self) -> str:
        if self.count is None and not self.sized:
            return "unresolved"
        return "exact" if self.count is not None and not self.limitations else "bounded"


@dataclass(frozen=True)
class _Input:
    """Length evidence for one argument; neither ``count`` nor ``sized`` is unproven."""
    count: Optional[int] = None
    exact: bool = False
    sized: Tuple[ast.expr, ...] = ()
    # An unproven name or attribute, which loops already model as input-sized.
    plain: bool = False


class ZipRecognizer:
    def __init__(self, index: FunctionIndex, receivers: ContainerReceivers):
        self.index = index
        self.receivers = receivers

    def _builtin(self, node: ast.AST, scope_node: ast.AST) -> Optional[str]:
        if not isinstance(node, ast.Name):
            return None
        origin = self.index.resolve_origin(node, scope_node)
        return origin.split(".", 1)[1] if origin and origin.startswith("builtins.") else None

    def bound(self, scope: str, call: ast.AST) -> Optional[ZipBound]:
        """The bound of a proven built-in ``zip``; None leaves the loop to the general rules."""
        scope_node = self.index.functions[scope].node
        if not isinstance(call, ast.Call) or self._builtin(call.func, scope_node) != "zip":
            return None
        strict = next((kw.value for kw in call.keywords if kw.arg == "strict"), ast.Constant(value=False))
        if len(call.keywords) > 1 or any(kw.arg != "strict" for kw in call.keywords):
            return ZipBound(None, (), None, ("The keyword arguments of zip() cannot be read statically.",))

        args: List[ast.expr] = []
        for arg in call.args:
            # A starred display has a visible number of arguments.
            if (isinstance(arg, ast.Starred) and isinstance(arg.value, (ast.List, ast.Tuple))
                    and not any(isinstance(e, ast.Starred) for e in arg.value.elts)):
                args.extend(arg.value.elts)
            else:
                args.append(arg)
        inputs = [self._input(scope, scope_node, arg) for arg in args]

        counts = [i.count for i in inputs if i.count is not None]
        all_exact = all(i.exact for i in inputs)
        limitations: List[str] = []
        strict_note = None
        if len(inputs) > 1 and not (isinstance(strict, ast.Constant) and not strict.value):
            if not all_exact:
                strict_note = "strict=True raises ValueError unless every input has the same length, which is not proven."
            elif len(set(counts)) > 1:
                strict_note = "strict=True raises ValueError here, because the input lengths differ."
            if strict_note and not isinstance(strict, ast.Constant):
                strict_note = "A true 'strict' argument raises ValueError unless every input has the same length."

        if counts or not inputs:
            if not all_exact:
                limitations.append("An input may be shorter than this, or has no proven length.")
            bound = (min(counts, default=0), (), "shortest proven input length")
        else:
            sized = tuple(node for i in inputs for node in i.sized)
            if not sized:
                if any(i.plain for i in inputs):
                    return None
                return ZipBound(None, (), None, ("No zip() input has a proven finite length.",))
            if any(not i.sized for i in inputs):
                limitations.append("Another input has no proven length, but it can only end the loop sooner.")
            bound = (None, sized, "a proven sized input")
        if strict_note:
            limitations.append(strict_note)
        return ZipBound(*bound, tuple(limitations), strict_note)

    def _input(self, scope: str, scope_node: ast.AST, node: ast.expr) -> _Input:
        if isinstance(node, (ast.List, ast.Tuple)):
            if any(isinstance(e, ast.Starred) for e in node.elts):
                return _Input()
            return _Input(len(node.elts), True)
        if isinstance(node, ast.Set):
            # Equal elements collapse, so the display length is an upper bound.
            if any(isinstance(e, ast.Starred) for e in node.elts):
                return _Input()
            distinct = all(_scalar_literal(e) for e in node.elts)
            return _Input(len({e.value for e in node.elts}) if distinct else len(node.elts), distinct)
        if isinstance(node, ast.Dict):
            if any(key is None for key in node.keys):
                return _Input()
            distinct = all(_scalar_literal(key) for key in node.keys)
            return _Input(len({key.value for key in node.keys}) if distinct else len(node.keys), distinct)
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            return _Input(len(node.value), True)
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
            # A slice is never longer than what it reads.
            inner = self._input(scope, scope_node, node.value)
            return _Input(inner.count, False, inner.sized, inner.plain)
        if isinstance(node, ast.Call):
            return self._call(scope, scope_node, node)
        if isinstance(node, ast.Name):
            receiver = self.receivers.expression(scope, node)
            if receiver is not None and receiver.kind in CONTAINER_METHODS:
                return _Input(sized=(node,))
        if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)):
            return _Input(plain=True)
        return _Input()

    def _call(self, scope: str, scope_node: ast.AST, node: ast.Call) -> _Input:
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr in _DICT_VIEWS and not node.args and not node.keywords):
            receiver = self.receivers.expression(scope, func.value)
            if receiver is None:
                return _Input(plain=isinstance(func.value, (ast.Name, ast.Attribute, ast.Subscript)))
            return self._input(scope, scope_node, func.value) if receiver.kind == "dict" else _Input()

        name = self._builtin(func, scope_node)
        if name == "range":
            values = [_integer(arg) for arg in node.args]
            if (not node.keywords and len(values) in (1, 2, 3) and None not in values
                    and (len(values) < 3 or values[2] != 0)):
                return _Input(fixed_range_count(*values), True)
            # The loop rules classify symbolic ranges, and refuse invalid ones.
            return _Input(sized=(node,))
        if name == "zip":
            inner = self.bound(scope, node)
            if inner is None:
                return _Input(plain=True)
            return _Input(inner.count, inner.status == "exact", inner.sized)
        if (name in _SAME_LENGTH and node.args and not isinstance(node.args[0], ast.Starred)
                and (len(node.args) == 1 or name == "enumerate")):
            return self._input(scope, scope_node, node.args[0])
        return _Input()


def collect_zip_bounds(index: FunctionIndex, receivers: ContainerReceivers) -> Dict[ast.expr, ZipBound]:
    """Evidence for every ``for`` statement and comprehension clause over ``zip``."""
    recognizer = ZipRecognizer(index, receivers)
    bounds: Dict[ast.expr, ZipBound] = {}
    for scope, info in index.functions.items():
        for node in iter_scope_nodes(info.node.body):
            if isinstance(node, (ast.For, ast.comprehension)):
                bound = recognizer.bound(scope, node.iter)
                if bound is None:
                    continue
                if bound.count is not None and isinstance(node, ast.For) and any(
                    isinstance(n, (ast.Break, ast.Return, ast.Raise)) for n in iter_scope_nodes(node.body)
                ):
                    bound = replace(bound, limitations=bound.limitations + ("The consumer may exit early.",))
                bounds[node.iter] = bound
    return bounds

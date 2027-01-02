"""Costs of syntax that walks or copies its operands (issues #342 and #346).

``[*a]``, ``s | u`` and ``a == b`` contain no call, so no call-site model
prices them, yet each does work proportional to the size of its operands.
``OperationAnalyzer`` records these nodes with an ``OperandSize`` for time and
for the new storage they need; ``CostComposer`` turns the sizes into bounds and
multiplies them by the loops that repeat the operation.

Sizes are symbolic because the operands are independent inputs: ``[*a, *b]``
is O(n + m), while ``[*a, *a]`` is O(n).
"""

import ast
from dataclasses import dataclass
from typing import Callable, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from app.analyzers.complexity_classes import ComplexityClass

UNPACKING = "unpacking"
SET_OPERATOR = "set_operator"
LIST_EQUALITY = "list_equality"
SEQUENCE_OPERATOR = "sequence_operator"
COUNTER_ARITHMETIC = "counter_arithmetic"
OPERAND_SIZED_OPERATIONS = frozenset({UNPACKING, SET_OPERATOR, LIST_EQUALITY, SEQUENCE_OPERATOR, COUNTER_ARITHMETIC})

SET_OPERATORS = {ast.BitOr: "|", ast.BitAnd: "&", ast.Sub: "-", ast.BitXor: "^"}

# "n" and "m" first, matching the bounds reported for loops over two inputs.
_SYMBOLS = ("n", "m", "k", "p", "q", "r", "t", "u", "v", "w", "x", "y", "z")
GENERIC_SYMBOL = "n"
# Locals followed from one to the next while looking for an input.
_MAX_LOCAL_CHAIN = 16


@dataclass(frozen=True)
class OperandSize:
    """Number of elements in an operand, before symbols are chosen."""

    kind: str  # "constant", "parameter", "local", "sum", "product" or "min"
    name: Optional[str] = None
    parts: Tuple["OperandSize", ...] = ()

    def names(self) -> Iterable[str]:
        """Parameter names in this size, in source order."""
        if self.kind == "parameter" and self.name is not None:
            yield self.name
        for part in self.parts:
            yield from part.names()

    def has_local(self) -> bool:
        """True when part of this size is not tied to an input."""
        return self.kind == "local" or any(part.has_local() for part in self.parts)


CONSTANT_SIZE = OperandSize("constant")
UNNAMED_SIZE = OperandSize("local")


@dataclass
class SizedOperation:
    """One operation whose cost depends on the size of its operands."""

    kind: str
    node: ast.AST
    line: int
    column: int
    time: OperandSize
    space: OperandSize
    description: str
    # Operand sizes in source order; they decide which symbol each input gets.
    operands: Tuple[OperandSize, ...]
    # An early exit makes the bound a worst case, not a tight one.
    is_tight: bool = True
    # ``res`` in ``res = [*res, x]``: it grows each time the operation runs.
    accumulator: Optional[str] = None
    # Loops and comprehension clauses that repeat the node, outermost first.
    enclosing: Tuple[ast.AST, ...] = ()
    # How many of the innermost loops grow the accumulator before it is reset.
    growing_loops: int = 0
    # The accumulator starts empty or at a fixed size.
    starts_fixed: bool = False
    # The comprehension stores this result for every iteration.
    is_comprehension_element: bool = False

    def added_size(self) -> OperandSize:
        """What one pass adds to the accumulator."""
        accumulator = OperandSize("local", self.accumulator)
        return combine("sum", (size for size in self.operands if size != accumulator))


def combine(kind: str, parts: Iterable[OperandSize]) -> OperandSize:
    """Combine sizes, dropping the parts that cannot affect the result."""
    unique: List[OperandSize] = []
    for part in parts:
        for item in part.parts if part.kind == kind else (part,):
            if item not in unique or kind == "product":
                unique.append(item)
    if kind == "min":
        if CONSTANT_SIZE in unique:
            return CONSTANT_SIZE
    else:
        unique = [part for part in unique if part != CONSTANT_SIZE]
    if not unique:
        return CONSTANT_SIZE
    return unique[0] if len(unique) == 1 else OperandSize(kind, parts=tuple(unique))


class OperandSizer:
    """Describes the size of an operand expression in one lexical scope."""

    def __init__(
        self,
        parameters: Set[str],
        shadowed_names: Set[str],
        is_constant_sized: Callable[[ast.AST], bool],
        is_fixed_size_local: Callable[[str], bool],
        local_value: Callable[[str], Optional[ast.AST]],
        scalar_parameters: FrozenSet[str] = frozenset(),
    ):
        self._parameters = parameters
        self._shadowed = shadowed_names
        self._is_constant_sized = is_constant_sized
        self._is_fixed_size_local = is_fixed_size_local
        self._local_value = local_value
        self._resolving: Set[str] = set()
        self._local_sizes: Dict[str, OperandSize] = {}
        self._scalars = scalar_parameters

    def size(self, node: ast.AST, hidden: Set[str]) -> OperandSize:
        """``hidden`` holds comprehension and lambda names that shadow the scope."""
        if self._is_constant_sized(node):
            return CONSTANT_SIZE
        if isinstance(node, ast.Name):
            if node.id in hidden:
                return UNNAMED_SIZE
            if node.id in self._parameters:
                return OperandSize("parameter", node.id)
            return self._local_size(node.id)
        if isinstance(node, ast.NamedExpr):
            return self.size(node.value, hidden)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return self.unpacked_size(node, hidden)
        if isinstance(node, ast.IfExp):
            return combine("sum", (self.size(node.body, hidden), self.size(node.orelse, hidden)))
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            targets = {
                child.id
                for generator in node.generators
                for child in ast.walk(generator.target)
                if isinstance(child, ast.Name)
            }
            return combine(
                "product", (self.size(generator.iter, hidden | targets) for generator in node.generators)
            )
        if isinstance(node, ast.BinOp):
            left, right = self.size(node.left, hidden), self.size(node.right, hidden)
            if isinstance(node.op, (ast.Add, ast.BitOr, ast.BitXor)):
                return combine("sum", (left, right))
            if isinstance(node.op, ast.Sub):
                return left
            if isinstance(node.op, ast.BitAnd):
                return combine("min", (left, right))
        return self._size_from_inputs(node, hidden)

    def _local_size(self, name: str) -> OperandSize:
        """Size of a local, taken from the one value it is bound to if possible."""
        if name in self._local_sizes:
            return self._local_sizes[name]
        size = OperandSize("local", name)
        if name in self._resolving or len(self._resolving) >= _MAX_LOCAL_CHAIN:
            return size
        if self._is_fixed_size_local(name):
            size = CONSTANT_SIZE
        else:
            value = self._local_value(name)
            if value is not None:
                self._resolving.add(name)
                resolved = self.size(value, set())
                self._resolving.discard(name)
                if resolved not in (CONSTANT_SIZE, UNNAMED_SIZE):
                    size = resolved
        self._local_sizes[name] = size
        return size

    def unpacked_size(self, display: ast.AST, hidden: Set[str]) -> OperandSize:
        """Elements that ``*`` entries add to a list, tuple or set display."""
        elements = getattr(display, "elts", [])
        return combine(
            "sum", (self.size(element.value, hidden) for element in elements if isinstance(element, ast.Starred))
        )

    def repetition_count(self, node: ast.AST, hidden: Set[str]) -> OperandSize:
        """How often ``seq * node`` repeats the sequence (issue #342)."""
        if isinstance(node, ast.UnaryOp):
            return self.repetition_count(node.operand, hidden)
        if isinstance(node, ast.Constant):
            return CONSTANT_SIZE
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
            # ``n + 1`` and ``n - 1`` grow like ``n``.
            sides = (node.left, node.right)
            return combine("sum", (self.repetition_count(side, hidden) for side in sides))
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len"
                and node.func.id not in self._shadowed and len(node.args) == 1):
            return self.size(node.args[0], hidden)
        if isinstance(node, ast.Name):
            return self.size(node, hidden)
        return UNNAMED_SIZE

    def _size_from_inputs(self, node: ast.AST, hidden: Set[str]) -> OperandSize:
        """``a[1:]``, ``sorted(a)`` or ``range(n)`` is sized by its one input."""
        names = {
            child.id
            for child in ast.walk(node)
            if isinstance(child, ast.Name) and child.id in self._parameters and child.id not in hidden
        }
        containers = names - self._scalars
        candidates = containers or names
        if len(candidates) == 1 and self._keeps_input_size(node):
            return OperandSize("parameter", next(iter(candidates)))
        return UNNAMED_SIZE

    def _keeps_input_size(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Subscript):
            return isinstance(node.slice, ast.Slice)
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                return node.func.id not in self._shadowed and node.func.id in (
                    "list", "tuple", "set", "frozenset", "sorted", "reversed", "enumerate", "range",
                )
            return isinstance(node.func, ast.Attribute) and node.func.attr in ("copy", "keys", "values", "items")
        return False


def operator_costs(
    operator: ast.operator, left: OperandSize, right: OperandSize, in_place: bool
) -> Tuple[OperandSize, OperandSize]:
    """``(time, space)`` of a built-in set operator."""
    if isinstance(operator, ast.BitAnd):
        # Both forms build the intersection by probing with the smaller set.
        smaller = combine("min", (left, right))
        return smaller, smaller
    if in_place:
        # The left set is updated by walking the right one.
        return right, CONSTANT_SIZE if isinstance(operator, ast.Sub) else right
    if isinstance(operator, ast.Sub):
        return left, left
    both = combine("sum", (left, right))
    return both, both


def counter_operator_costs(
    operator: ast.operator, left: OperandSize, right: OperandSize
) -> Tuple[OperandSize, OperandSize]:
    """``(time, space)`` of ``collections.Counter`` arithmetic (issue #370).

    ``&`` walks the left Counter only. The others walk both. The in-place forms
    cost the same, because they scan the result for counts that are not positive.
    """
    if isinstance(operator, ast.BitAnd):
        return left, left
    both = combine("sum", (left, right))
    return both, both


def choose_symbols(names: Iterable[str], fixed: Dict[str, str], reserved: Set[str]) -> Dict[str, str]:
    """Give each input a size symbol in order of first use.

    ``fixed`` keeps the symbol of an input that a loop already iterates, and
    ``reserved`` keeps other loop bounds from being reused for a new input.
    """
    symbols = dict(fixed)
    free = [symbol for symbol in _SYMBOLS if symbol not in reserved and symbol not in fixed.values()]
    for name in names:
        if name not in symbols:
            symbols[name] = free.pop(0) if free else GENERIC_SYMBOL
    return symbols


def resolve_size(size: OperandSize, symbols: Dict[str, str], generic: str = GENERIC_SYMBOL) -> ComplexityClass:
    """Turn a size into a bound; ``generic`` stands for sizes with no input name."""
    if size.kind == "constant":
        return ComplexityClass.constant()
    if size.kind == "parameter":
        return ComplexityClass.linear(symbols.get(size.name or "", generic))
    if size.kind == "local":
        return ComplexityClass.linear(generic)
    parts = [resolve_size(part, symbols, generic) for part in size.parts]
    if size.kind == "sum":
        return ComplexityClass.dominant_of(*parts)
    if size.kind == "product":
        total = ComplexityClass.constant()
        for part in parts:
            total = ComplexityClass.multiply(total, part)
        return total
    simple = list(dict.fromkeys(part.big_o for part in parts if part.category == "linear"))
    if len(simple) == len(parts) > 1:
        return ComplexityClass.minimum(*(name[2:-1] for name in simple))
    # Any single operand bounds the minimum; prefer the simplest one.
    return ComplexityClass.from_big_o(simple[0] if simple else parts[0].big_o, is_tight=False)

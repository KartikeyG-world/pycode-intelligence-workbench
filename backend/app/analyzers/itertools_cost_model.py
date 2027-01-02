"""Static, provenance-gated cost model for selected ``itertools`` operations (#293).

Distinguishes:
1. Iterator construction time and auxiliary space (O(1) for lazy streaming adapters like
   ``chain``/``islice``/``repeat``/``accumulate``; O(n) input pooling for ``product``,
   ``combinations``, and ``permutations`` when consuming symbolic finite inputs).
2. Proven yielded cardinality (finite literal counts, statically proven finite sources,
   or combinatorial formulas).
3. Eager materialization when immediately wrapped in ``list``/``tuple``/``set``/``frozenset``.

Dynamic/unannotated sources, starred unpacking, custom ``accumulate`` callbacks, unbounded
``repeat``, and unverified import origins intentionally remain unresolved.
"""

import ast
import math
from dataclasses import dataclass
from typing import Callable, Optional

from app.analyzers.complexity_classes import ComplexityClass
from app.analyzers.function_index import FunctionIndex, bound_names


ITERTOOLS_OPERATIONS = frozenset({
    "itertools.chain",
    "itertools.product",
    "itertools.combinations",
    "itertools.permutations",
    "itertools.islice",
    "itertools.repeat",
    "itertools.accumulate",
})

_INPUT_POOLING_OPERATIONS = frozenset({
    "itertools.product",
    "itertools.combinations",
    "itertools.permutations",
})

_MATERIALIZERS = frozenset({"list", "tuple", "set", "frozenset"})


@dataclass(frozen=True)
class ItertoolsCostEstimate:
    """Conservative static summary for a single provenance-verified ``itertools`` call."""

    origin: str
    construction_time: ComplexityClass
    construction_space: ComplexityClass
    yielded_cardinality: Optional[int]
    yielded_bound: Optional[str]
    materialization_time: Optional[ComplexityClass]
    is_materialized: bool
    effect: str
    detail: str


def _literal_nonneg_int(node: Optional[ast.expr]) -> Optional[int]:
    if isinstance(node, ast.Constant) and type(node.value) is int and node.value >= 0:
        return node.value
    return None


def _literal_seq_len(node: ast.expr) -> Optional[int]:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        if any(isinstance(elt, ast.Starred) for elt in node.elts):
            return None
        return len(node.elts)
    if isinstance(node, ast.Dict):
        if any(key is None for key in node.keys):
            return None
        return len(node.keys)
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        return len(node.value)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "range"
        and not node.keywords
        and not any(isinstance(a, ast.Starred) for a in node.args)
    ):
        vals = [_literal_nonneg_int(a) for a in node.args]
        if len(vals) == 1 and vals[0] is not None:
            return vals[0]
        if len(vals) == 2 and all(v is not None for v in vals):
            return max(0, vals[1] - vals[0])  # type: ignore[operator]
        if len(vals) == 3 and all(v is not None for v in vals) and vals[2] > 0:  # type: ignore[operator]
            return len(range(vals[0], vals[1], vals[2]))  # type: ignore[arg-type]
    return None


def _format_cardinality_bound(count: Optional[int], symbolic: Optional[str]) -> Optional[str]:
    if count is not None:
        return "O(1)"
    return symbolic


def _is_proven_finite(
    node: ast.expr,
    finite_source_predicate: Optional[Callable[[ast.expr], bool]],
) -> bool:
    if _literal_seq_len(node) is not None:
        return True
    if finite_source_predicate is None:
        return False
    return bool(finite_source_predicate(node))


def estimate_itertools_call(
    origin: str,
    call: ast.Call,
    *,
    is_materialized: bool = False,
    finite_source_predicate: Optional[Callable[[ast.expr], bool]] = None,
) -> Optional[ItertoolsCostEstimate]:
    """Build a conservative estimate for a verified ``itertools`` call.

    Returns ``None`` when the argument shape is unsupported (e.g. starred args,
    dynamic/unproven finite sources, dynamic callbacks, or invalid keyword arguments)
    so the caller leaves cost unresolved.
    """
    if origin not in ITERTOOLS_OPERATIONS:
        return None
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        return None
    if any(kw.arg is None for kw in call.keywords):
        return None

    kw_map = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
    construction = ComplexityClass.constant()
    construction_space = ComplexityClass.constant()

    card: Optional[int] = None
    symbolic: Optional[str] = None
    effect = ""

    if origin == "itertools.chain":
        if kw_map:
            return None
        lens = [_literal_seq_len(a) for a in call.args]
        if not call.args:
            card = 0
            effect = "creates an empty chained iterator"
        elif all(n is not None for n in lens):
            card = sum(n for n in lens if n is not None)
            effect = f"lazily chains {len(call.args)} literal iterables ({card} yielded items)"
        elif all(_is_proven_finite(a, finite_source_predicate) for a in call.args):
            symbolic = "O(n)"
            effect = f"lazily chains {len(call.args)} finite iterables (yields sum of input lengths)"
        else:
            return None

    elif origin == "itertools.product":
        if set(kw_map) - {"repeat"}:
            return None
        repeat = _literal_nonneg_int(kw_map["repeat"]) if "repeat" in kw_map else 1
        if repeat is None:
            return None
        if not call.args:
            card = 1
            effect = "lazily yields a single empty tuple"
        else:
            lens = [_literal_seq_len(a) for a in call.args]
            all_literal = all(n is not None for n in lens)
            all_finite = all_literal or all(_is_proven_finite(a, finite_source_predicate) for a in call.args)
            if not all_finite:
                return None
            if not all_literal:
                # CPython pools every input into a tuple during product() construction, even if repeat == 0.
                construction = ComplexityClass.linear()
                construction_space = ComplexityClass.linear()
            if all_literal:
                base = math.prod(n for n in lens if n is not None)
                card = base ** repeat
                effect = f"pools inputs and yields Cartesian product ({card} tuples)"
            elif repeat == 0:
                card = 1
                effect = "pools inputs before yielding a single empty tuple (repeat=0)"
            elif repeat > 0 and len(call.args) * repeat <= 4:
                power = len(call.args) * repeat
                symbolic = "O(n)" if power == 1 else f"O(n^{power})"
                effect = f"pools inputs and yields Cartesian product (repeat={repeat})"
            else:
                return None

    elif origin in ("itertools.combinations", "itertools.permutations"):
        if kw_map or len(call.args) not in ((2,) if origin == "itertools.combinations" else (1, 2)):
            return None
        seq = call.args[0]
        n = _literal_seq_len(seq)
        r = _literal_nonneg_int(call.args[1]) if len(call.args) == 2 else n
        if r is None and len(call.args) == 2:
            return None
        kind = "combinations" if origin == "itertools.combinations" else "permutations"
        if n is not None and r is not None:
            card = math.comb(n, r) if origin == "itertools.combinations" else math.perm(n, r)
            effect = f"pools {n} literal item(s) and yields {card} {kind} of size {r}"
        elif _is_proven_finite(seq, finite_source_predicate) and r is not None:
            # CPython calls tuple(iterable) up front even when r == 0 (constant output count).
            construction = ComplexityClass.linear()
            construction_space = ComplexityClass.linear()
            symbolic = "O(1)" if r == 0 else ("O(n)" if r == 1 else f"O(n^{r})")
            effect = f"pools input and yields {kind} of fixed size {r} (symbolic upper bound {symbolic})"
        else:
            return None

    elif origin == "itertools.islice":
        if kw_map or len(call.args) not in (2, 3, 4):
            return None
        if len(call.args) == 2:
            stop = call.args[1]
            start_val, step_val = 0, 1
        else:
            start = call.args[1]
            stop = call.args[2]
            step = call.args[3] if len(call.args) == 4 else None
            start_val = 0 if isinstance(start, ast.Constant) and start.value is None else _literal_nonneg_int(start)
            step_val = 1 if step is None or (isinstance(step, ast.Constant) and step.value is None) else _literal_nonneg_int(step)
            if start_val is None or step_val is None or step_val == 0:
                return None
        if isinstance(stop, ast.Constant) and stop.value is None:
            # Unbounded slice inherits the source cardinality (unresolved if source is unknown).
            seq_len = _literal_seq_len(call.args[0])
            if seq_len is None:
                return None
            card = max(0, math.ceil(max(0, seq_len - start_val) / step_val))
        else:
            stop_val = _literal_nonneg_int(stop)
            if stop_val is None:
                return None
            card = max(0, math.ceil(max(0, stop_val - start_val) / step_val))
        effect = f"lazily yields at most {card} sliced items"

    elif origin == "itertools.repeat":
        if set(kw_map) - {"times"} or len(call.args) not in (1, 2):
            return None
        times_node = call.args[1] if len(call.args) == 2 else kw_map.get("times")
        if times_node is None:
            effect = "lazily creates an unbounded repeat iterator (finite only when externally bounded)"
            return ItertoolsCostEstimate(
                origin=origin,
                construction_time=construction,
                construction_space=construction_space,
                yielded_cardinality=None,
                yielded_bound=None,
                materialization_time=None,
                is_materialized=is_materialized,
                effect=effect,
                detail=(
                    f"{origin}: O(1) lazy construction, O(1) auxiliary space; {effect} "
                    "(unbounded cardinality prevents automatic materialization cost)"
                ),
            )
        times = _literal_nonneg_int(times_node)
        if times is None:
            return None
        card = times
        effect = f"lazily repeats value {card} time(s)"

    elif origin == "itertools.accumulate":
        if set(kw_map) - {"func", "initial"} or len(call.args) not in (1, 2):
            return None
        # Non-default callbacks can carry arbitrary cost; leave unresolved conservatively.
        if len(call.args) == 2 or "func" in kw_map:
            func_node = call.args[1] if len(call.args) == 2 else kw_map.get("func")
            if not (isinstance(func_node, ast.Constant) and func_node.value is None):
                return None
        seq_len = _literal_seq_len(call.args[0])
        if seq_len is not None:
            extra = 1 if "initial" in kw_map else 0
            card = seq_len + extra
            effect = f"lazily yields {card} prefix-sum values"
        elif _is_proven_finite(call.args[0], finite_source_predicate):
            symbolic = "O(n)"
            effect = "lazily yields one prefix-sum value per input item"
        else:
            return None

    yielded_bound = _format_cardinality_bound(card, symbolic)
    yield_class = ComplexityClass.from_big_o(yielded_bound) if yielded_bound else None
    mat_time = (
        ComplexityClass.dominant_of(construction, yield_class)
        if yield_class is not None
        else None
    )

    if is_materialized and mat_time is not None:
        detail = (
            f"{origin}: materialized in {mat_time.big_o} time "
            f"({construction.big_o} construction, {construction_space.big_o} auxiliary space); {effect} "
            "(eager consumer drains the iterator; assumes unit-cost element steps)"
        )
    else:
        yield_note = (
            f"yields {card} item(s)"
            if card is not None
            else (f"yields {yielded_bound} item(s)" if yielded_bound else "yielded cardinality unresolved")
        )
        if origin in _INPUT_POOLING_OPERATIONS and construction.big_o != "O(1)":
            mode_note = f"{construction.big_o} input-pooling construction, {construction_space.big_o} auxiliary space"
        else:
            mode_note = f"{construction.big_o} lazy construction, {construction_space.big_o} auxiliary space"
        detail = (
            f"{origin}: {mode_note}; {effect} ({yield_note}; "
            "iteration/materialization work is charged when consumed)"
        )

    return ItertoolsCostEstimate(
        origin=origin,
        construction_time=construction,
        construction_space=construction_space,
        yielded_cardinality=card,
        yielded_bound=yielded_bound,
        materialization_time=mat_time,
        is_materialized=is_materialized,
        effect=effect,
        detail=detail,
    )


class ItertoolsOrigins:
    """Require a visible, prior unconditional ``itertools`` import without conflicts."""

    _OPAQUE_NAMES = frozenset({
        "exec", "eval", "globals", "locals", "vars", "setattr", "delattr", "__builtins__", "__import__"
    })

    def __init__(self, index: FunctionIndex):
        self.index = index
        module = index.module_func.node if index.module_func else None
        self.module = module if isinstance(module, ast.Module) else None
        self._bindings: Optional[dict[str, list[ast.AST]]] = None
        self._parents: dict[int, ast.AST] = {}
        self._opaque = False
        self._escaped_module = False

    def _collect_bindings(self) -> dict[str, list[ast.AST]]:
        if self._bindings is not None:
            return self._bindings
        self._bindings = {}
        if self.module is None:
            return self._bindings
        self._parents = {id(child): node for node in ast.walk(self.module) for child in ast.iter_child_nodes(node)}
        for node in ast.walk(self.module):
            names = bound_names(node)
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                names = [node.name]
            elif isinstance(node, ast.arg):
                names = [node.arg]
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                names = node.names
            elif isinstance(node, ast.comprehension):
                names = [n.id for n in ast.walk(node.target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)]
            elif isinstance(node, ast.Name) and node.id in self._OPAQUE_NAMES:
                self._opaque = True
            elif isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
                if isinstance(node.value, ast.Attribute) and node.value.attr in ("__dict__", "modules"):
                    self._opaque = True
            for name in names:
                self._bindings.setdefault(name, []).append(node)
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                parent = self._parents.get(id(node))
                if not isinstance(parent, ast.Attribute) or parent.value is not node:
                    if "itertools" in self.index.name_origins.get(node.id, ()):
                        self._escaped_module = True
        return self._bindings

    def is_immediately_materialized(
        self,
        call: ast.Call,
        shadowed_names: Optional[set[str]] = None,
    ) -> bool:
        self._collect_bindings()
        parent = self._parents.get(id(call))
        if not (
            isinstance(parent, ast.Call)
            and isinstance(parent.func, ast.Name)
            and parent.func.id in _MATERIALIZERS
            and len(parent.args) == 1
            and parent.args[0] is call
            and not parent.keywords
        ):
            return False
        name = parent.func.id
        if shadowed_names is not None and name in shadowed_names:
            return False
        # Also guard against module-level/local rebinding even when shadowed_names isn't passed.
        if self._bindings and name in self._bindings:
            return False
        return True

    def is_consumed_by_for_loop(self, call: ast.Call) -> bool:
        self._collect_bindings()
        parent = self._parents.get(id(call))
        return isinstance(parent, ast.For) and parent.iter is call

    def resolve(self, caller_id: str, call: ast.Call) -> Optional[str]:
        target = call.func.value if isinstance(call.func, ast.Attribute) else call.func
        if self.module is None or not isinstance(target, ast.Name):
            return None
        origin = self.index.resolve_origin(call.func)
        if origin not in ITERTOOLS_OPERATIONS:
            return None
        candidates = self._collect_bindings().get(target.id, [])
        if self._opaque or self._escaped_module or len(candidates) != 1:
            return None
        binding = candidates[0]
        if not isinstance(binding, (ast.Import, ast.ImportFrom)):
            return None
        if isinstance(binding, ast.Import) and not any(
            alias.name == "itertools" and (alias.asname or alias.name) == target.id
            for alias in binding.names
        ):
            return None
        caller = self.index.functions.get(caller_id)
        scope = caller.node if caller else None
        if binding in self.module.body:
            boundary = call if scope is self.module or scope is None else scope
        elif isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) and binding in scope.body:
            boundary = call
        else:
            return None
        return origin if (binding.end_lineno, binding.end_col_offset) <= (boundary.lineno, boundary.col_offset) else None

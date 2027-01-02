import ast
import weakref
from functools import partial
from typing import Collection, Callable, FrozenSet, Iterator, List, Dict, Any, Tuple, Set, Optional

from app.analyzers.container_receivers import DEQUE_CONSTRUCTOR
from app.analyzers.function_index import (
    IMMEDIATE_KEY_CALLBACK_FUNCTIONS,
    IMMEDIATE_KEY_CALLBACK_METHODS,
    annotations_evaluated_eagerly,
    bound_names,
    iter_binding_nodes,
    iter_execution_nodes,
    iter_scope_nodes,
)
from app.analyzers.generator_delegation import fixed_range_count
from app.analyzers.operand_costs import (
    CONSTANT_SIZE,
    LIST_EQUALITY,
    SEQUENCE_OPERATOR,
    SET_OPERATOR,
    SET_OPERATORS,
    UNPACKING,
    OperandSizer,
    SizedOperation,
    combine,
    operator_costs,
)

Walker = Callable[..., Iterator[ast.AST]]


def _merge_type_environments(envs: List[Dict[str, str]]) -> Dict[str, str]:
    """Merge inferred local types, making disagreements conservative."""
    if not envs:
        return {}

    keys = set().union(*(env.keys() for env in envs))
    merged: Dict[str, str] = {}
    for key in keys:
        types = [env.get(key, "unknown") for env in envs]
        merged[key] = types[0] if all(t == types[0] for t in types) else "unknown"
    return merged


def _constant_iter_size(node: ast.AST, shadowed_names: Set[str]) -> Optional[int]:
    """Return a proven literal iteration count, or None when unknown."""
    if isinstance(node, ast.List):
        if any(isinstance(element, ast.Starred) for element in node.elts):
            return None
        return len(node.elts)
    if isinstance(node, ast.Tuple):
        if any(isinstance(element, ast.Starred) for element in node.elts):
            return None
        return len(node.elts)
    if isinstance(node, ast.Set):
        if any(isinstance(element, ast.Starred) for element in node.elts):
            return None
        # Repeated literal values can make the runtime set size smaller than
        # len(node.elts), so only an empty set literal is provably exact here.
        if not node.elts:
            return 0
        return None
    if isinstance(node, ast.Dict):
        # None keys represent dictionary unpacking (**mapping).  Those entries
        # may contribute zero or many runtime keys, so the count is unknown.
        if any(key is None for key in node.keys):
            return None
        return len(node.keys)
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        return len(node.value)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "range":
        if node.func.id in shadowed_names:
            return None
        args = [_constant_int_value(arg) for arg in node.args]
        if len(node.keywords) != 0 or any(arg is None for arg in args):
            return None
        if 1 <= len(args) <= 3 and (len(args) < 3 or args[2] != 0):
            return fixed_range_count(*args)
    return None


def _constant_bool_value(node: Optional[ast.AST]) -> Optional[bool]:
    """Return a proven boolean condition value, or None when unknown."""
    if node is None:
        return None
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return node.value
        if node.value is None:
            return False
        if isinstance(node.value, (int, float, str, bytes)):
            return bool(node.value)
    return None


class OperationReport:
    def __init__(self):
        self.operations: List[Dict[str, Any]] = []
        self.max_operation_cost: str = "O(1)"
        self.has_sorting: bool = False
        self.has_linear_search_in_loop: bool = False
        # A membership test on a proven list or tuple at function scope
        # (issue #345): one linear scan, charged as linear time.
        self.has_linear_search: bool = False
        self.has_quadratic_insert: bool = False
        self.has_repeated_sort_in_loop: bool = False
        self.has_string_concat_in_loop: bool = False
        self.string_concat_in_loops: List[Dict[str, Any]] = []
        self.unresolved_loop_accumulators: List[Dict[str, Any]] = []
        self.has_list_copy: bool = False
        self.has_slice_in_loop: bool = False
        self.has_copy_in_loop: bool = False
        # Slice expressions whose receiver is not established as a built-in
        # list/str/tuple/bytes (issue #181). Their cost is not modelled as
        # the built-in O(k) copy: cost composition reports each one through
        # the unresolved-cost convention instead, so the scope is PARTIAL
        # and the loop multiplier composes only the proven per-iteration
        # work.
        self.unresolved_slices: List[Dict[str, Any]] = []
        # Unpacking, set operators and list equality (issue #346), priced by
        # cost composition from the size of their operands.
        self.sized_operations: List[SizedOperation] = []
        self.detected_allocations: List[Dict[str, Any]] = []
        self.space_complexity_from_allocations: str = "O(1)"
        # Size bound of every allocating expression of this scope.
        self.allocation_bounds: Dict[ast.expr, str] = {}
        self.space_reasoning: List[str] = []
        self.optimization_hints: List[str] = []
        # Lambdas created in this scope whose body has cost-relevant work but
        # is not invoked in a recognised way; their cost is not charged here.
        self.deferred_callbacks: List[Dict[str, Any]] = []
        # key= lambdas of sorted/min/max/.sort: their body runs once per
        # element, which the operation scan alone does not multiply.
        self.repeated_callbacks: List[Dict[str, Any]] = []


# Built-in sequence types whose slicing is the modelled O(k) copy. A slice
# receiver must be established as exactly one of these before that cost is
# assigned (issue #181); any other receiver may dispatch to a user-defined
# ``__getitem__`` whose cost this inventory does not establish.
BUILTIN_SLICE_RECEIVER_TYPES = frozenset({"list", "str", "tuple", "bytes", "bytearray"})
BUFFER_COPY_TYPES = frozenset({"bytes", "bytearray"})
BUILTIN_ZERO_COPY_VIEW_TYPES = frozenset({"memoryview"})
# Sequence types whose function-scope slices, concatenation and repetition
# are charged as copies (issue #342). Strings keep their own cost model.
SEQUENCE_COPY_TYPES = frozenset({"list", "tuple"})


def _declared_class_name(annotation: Optional[ast.AST]) -> Optional[str]:
    """Custom class name declared by an annotation, or None.

    Handles ``View``, ``Annotated[View, ...]`` and the quoted forms.
    Subscripted generics other than ``Annotated`` and attribute paths
    (``module.View``) are not resolved here and stay unproven.
    """
    if annotation is None:
        return None
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        declared = annotation.value.strip().strip("'\"").split("[", 1)[0].strip()
        return declared if declared.isidentifier() else None
    if isinstance(annotation, ast.Name):
        return annotation.id
    if (
        isinstance(annotation, ast.Subscript)
        and isinstance(annotation.value, ast.Name)
        and annotation.value.id == "Annotated"
        and isinstance(annotation.slice, ast.Tuple)
        and annotation.slice.elts
    ):
        return _declared_class_name(annotation.slice.elts[0])
    return None


class LocalTypeInference:
    """Conservative, scope-aware local type inference for operation diagnostics."""

    @staticmethod
    def infer_expr_type(
        node: Optional[ast.AST],
        env: Dict[str, str],
        shadowed_names: Optional[Set[str]] = None,
    ) -> str:
        shadowed = shadowed_names or set()
        if node is None:
            return "unknown"
        if isinstance(node, ast.Constant):
            # Check bool before int because bool subclasses int in Python
            if isinstance(node.value, bool):
                return "bool"
            if isinstance(node.value, int):
                return "int"
            if isinstance(node.value, float):
                return "float"
            if isinstance(node.value, str):
                return "str"
            if isinstance(node.value, bytes):
                return "bytes"
            return "unknown"
        if isinstance(node, ast.JoinedStr):
            return "str"
        if isinstance(node, (ast.List, ast.ListComp)):
            return "list"
        if isinstance(node, (ast.Dict, ast.DictComp)):
            return "dict"
        if isinstance(node, (ast.Set, ast.SetComp)):
            return "set"
        if isinstance(node, ast.Tuple):
            return "tuple"
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                fname = node.func.id
                # A rebound constructor name no longer proves a built-in
                # result type: ``list = make_custom`` then ``list(data)``
                # may build any object.
                if fname in shadowed:
                    return "unknown"
                if fname in ("str", "repr", "chr", "format"):
                    return "str"
                if fname in ("int", "len", "ord"):
                    return "int"
                if fname in ("float",):
                    return "float"
                if fname in ("bool",):
                    return "bool"
                if fname in ("list", "sorted"):
                    return "list"
                if fname in ("tuple",):
                    return "tuple"
                if fname in ("bytes",):
                    return "bytes"
                if fname in ("bytearray",):
                    return "bytearray"
                if fname == "memoryview":
                    if (
                        len(node.args) == 1
                        and not node.keywords
                        and not isinstance(node.args[0], ast.Starred)
                    ):
                        exporter_type = LocalTypeInference.infer_expr_type(
                            node.args[0], env, shadowed
                        )
                        if exporter_type in ("bytes", "bytearray", "memoryview"):
                            return "memoryview"
                    return "unknown"
                if fname in ("dict",):
                    return "dict"
                if fname in ("set",):
                    return "set"
            return "unknown"
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
            # Slicing a proven built-in sequence returns the same built-in
            # type, so ``items[:]`` can itself be sliced as a built-in.
            receiver_type = LocalTypeInference.infer_expr_type(node.value, env, shadowed)
            return receiver_type if (receiver_type in BUILTIN_SLICE_RECEIVER_TYPES or receiver_type in BUILTIN_ZERO_COPY_VIEW_TYPES) else "unknown"
        if isinstance(node, ast.IfExp):
            body_type = LocalTypeInference.infer_expr_type(node.body, env, shadowed)
            else_type = LocalTypeInference.infer_expr_type(node.orelse, env, shadowed)
            return body_type if body_type == else_type else "unknown"
        if isinstance(node, ast.Name):
            return env.get(node.id, "unknown")
        if isinstance(node, ast.BinOp):
            left_t = LocalTypeInference.infer_expr_type(node.left, env, shadowed)
            right_t = LocalTypeInference.infer_expr_type(node.right, env, shadowed)
            if isinstance(node.op, ast.Add):
                if left_t == "str" or right_t == "str":
                    return "str"
                if left_t == right_t and left_t in BUILTIN_SLICE_RECEIVER_TYPES:
                    return left_t
                if left_t == "int" and right_t == "int":
                    return "int"
                if left_t in ("int", "float") and right_t in ("int", "float"):
                    return "float"
            if type(node.op) in SET_OPERATORS and left_t == right_t == "set":
                return "set"
            if isinstance(node.op, ast.Mult):
                # Sequence repetition keeps the built-in sequence type:
                # ``[0] * n`` is a list however large ``n`` is. An
                # unproven multiplier is assumed to be the integer count
                # the repetition idiom requires, matching how the
                # allocation analysis already reads ``[0] * n``.
                if left_t in BUILTIN_SLICE_RECEIVER_TYPES and right_t in ("int", "unknown"):
                    return left_t
                if right_t in BUILTIN_SLICE_RECEIVER_TYPES and left_t in ("int", "unknown"):
                    return right_t
            return "unknown"
        if isinstance(node, ast.UnaryOp):
            sub_t = LocalTypeInference.infer_expr_type(node.operand, env)
            if isinstance(node.op, (ast.UAdd, ast.USub)):
                return sub_t if sub_t in ("int", "float") else "unknown"
            if isinstance(node.op, ast.Not):
                return "bool"
        return "unknown"

    @staticmethod
    def infer_annotation_type(
        ann: Optional[ast.AST], shadowed_names: Optional[Set[str]] = None
    ) -> str:
        """Built-in container/scalar type named by an annotation, else 'unknown'.

        When ``shadowed_names`` is given, an annotation whose root name is
        rebound in this scope or an enclosing one (for example a parameter or
        local named ``list``) is not treated as the built-in type.
        """
        if ann is None:
            return "unknown"
        if shadowed_names:
            root: Optional[ast.AST] = ann
            while isinstance(root, ast.Subscript):
                root = root.value
            if isinstance(root, ast.Attribute):
                root = root.value
            if isinstance(root, ast.Name) and root.id in shadowed_names:
                return "unknown"
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            # A quoted annotation (``items: "list[int]"``) carries the same
            # declared-type evidence as the unquoted form.
            declared = ann.value.strip().strip("'\"").split("[", 1)[0].strip()
            if shadowed_names and declared.split(".")[0] in shadowed_names:
                return "unknown"
            if declared in ("str", "int", "float", "bool", "list", "dict", "set", "tuple", "bytes", "bytearray", "memoryview"):
                return declared
            if declared in ("List", "Dict", "Set", "Tuple"):
                return declared.lower()
            return "unknown"
        if isinstance(ann, ast.Name):
            if ann.id in ("str", "int", "float", "bool", "list", "dict", "set", "tuple", "bytes", "bytearray", "memoryview"):
                return ann.id
        elif isinstance(ann, ast.Subscript):
            if isinstance(ann.value, ast.Name):
                if ann.value.id == "Annotated" and isinstance(ann.slice, ast.Tuple) and ann.slice.elts:
                    return LocalTypeInference.infer_annotation_type(ann.slice.elts[0])
                if ann.value.id in ("List", "list"):
                    return "list"
                if ann.value.id in ("Dict", "dict"):
                    return "dict"
                if ann.value.id in ("Set", "set"):
                    return "set"
                if ann.value.id in ("Tuple", "tuple"):
                    return "tuple"
        return "unknown"


def _scope_body(node: ast.AST) -> Tuple[List[ast.AST], str]:
    """The statements that run when ``node``'s scope executes, and the scope kind."""
    if isinstance(node, ast.Module):
        return list(node.body), "module"
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return list(node.body), "function"
    if isinstance(node, ast.Lambda):
        return [node.body], "function"
    return [node], "function"


def _is_collection_literal_or_comp(node: ast.AST) -> bool:
    """Return True when ``node`` is a collection literal or a comprehension.

    Literals are List/Tuple/Set/Dict displays; comprehensions are
    ListComp/SetComp/DictComp. A Name, Attribute or Call is not a collection
    even when it happens to evaluate to one at runtime.
    """
    return isinstance(
        node,
        (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.ListComp, ast.SetComp, ast.DictComp),
    )


def _is_constant_int(node: ast.AST) -> bool:
    """Return True when ``node`` is an integer literal (not a bool).

    Any integer literal is a compile-time constant, so a collection scaled
    by one allocates a fixed number of elements, independent of the input.
    """
    return isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool)


def _may_yield_items(node: ast.AST) -> bool:
    """Return False only when iterating ``node`` provably yields nothing.

    Literals are inspected, including starred unpacking inside them
    (``[*[]]`` and ``[*(), *""]`` are empty). Any other iterable, such as
    a name or a call, may yield items.
    """
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return any(
            _may_yield_items(elt.value) if isinstance(elt, ast.Starred) else True
            for elt in node.elts
        )
    if isinstance(node, ast.Dict):
        # A None key is ``**mapping`` unpacking; iterating a dict yields its keys.
        return any(key is not None or _may_yield_items(value) for key, value in zip(node.keys, node.values))
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        return len(node.value) > 0
    return True


def _is_nonempty_list_literal(node: ast.AST) -> bool:
    """Return True when ``node`` is a list literal that is not provably empty.

    ``[0]`` and ``[*items]`` count; ``[]`` and ``[*[]]`` do not.
    """
    return isinstance(node, ast.List) and _may_yield_items(node)


def _is_nonempty_collection_operand(node: ast.AST) -> bool:
    """Return True when ``node`` is a non-empty collection usable as a
    multiplication operand.

    A literal is non-empty when it holds at least one element; a string or
    bytes literal is non-empty when its value is not empty. A comprehension
    is a collection whose size is only known at runtime, so it counts as a
    collection operand here. An empty literal (``[]``) does not count:
    ``[[]] * n`` only aliases one shared inner list, so it is O(n).
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        return len(node.value) > 0
    if not _is_collection_literal_or_comp(node):
        return False
    if isinstance(node, ast.Dict):
        return len(node.keys) > 0
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)):
        return True
    return len(node.elts) > 0


MATERIALIZING_COLLECTION_CONSTRUCTORS: FrozenSet[str] = frozenset({
    "list",
    "set",
    "dict",
    "tuple",
})


def _is_constant_sized_iter(node: ast.AST, shadowed_names: Optional[Set[str]] = None) -> bool:
    """Return True when iterating ``node`` runs a provably constant number
    of times.

    ``range`` with only integer-literal arguments (and unshadowed ``range``),
    a collection literal without dynamic unpacking (fixed element count), and
    a string/bytes literal (fixed length) are constant-sized. Anything else
    (a Name, a Call, an Attribute, a Subscript, ...) may depend on the input,
    so it is not provably constant.
    """
    shadowed = shadowed_names or set()
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "range":
        if "range" in shadowed or node.keywords or not (1 <= len(node.args) <= 3):
            return False
        return all(_constant_int_value(arg) is not None for arg in node.args)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(
            _is_constant_sized_iter(elt.value, shadowed) if isinstance(elt, ast.Starred) else True
            for elt in node.elts
        )
    if isinstance(node, ast.Dict):
        return all(
            _is_constant_sized_iter(val, shadowed) if key is None else True
            for key, val in zip(node.keys, node.values)
        )
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
        return True
    return False


def _constant_int_value(node: Optional[ast.AST]) -> Optional[int]:
    """Return the integer value when ``node`` is an integer literal.

    A leading unary minus or plus is unwrapped (``-3`` is a UnaryOp in
    the AST, not a Constant). Booleans are not integers here, matching
    :func:`_is_constant_int`.
    """
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _constant_int_value(node.operand)
        if value is None:
            return None
        return -value if isinstance(node.op, ast.USub) else value
    return None


def _is_empty_sequence_literal(node: ast.AST) -> bool:
    """A literal that provably yields nothing (``[]``, ``()``, ``[*[]]``): repeating it stays empty."""
    return isinstance(node, (ast.List, ast.Tuple)) and not _may_yield_items(node)


def _is_static_sequence_literal(node: ast.AST) -> bool:
    """A constant, or a list/tuple literal of constants: copying it is O(1)."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.List, ast.Tuple)):
        return all(isinstance(e, ast.Constant) for e in node.elts)
    return False


def _is_constant_bounded_slice(slice_node: ast.Slice) -> bool:
    """Return True when a slice copies at most a constant number of elements.

    The size of ``seq[lower:upper:step]`` is bounded by a constant
    independent of the sequence length when a constant bound pins the
    slice's extent: ``row[:10]`` and ``row[2:5]`` end at a fixed index,
    ``row[-3:]`` and ``row[-10:-3]`` start (and end) at fixed offsets
    from the end. In contrast ``row[:n]``, ``row[:]``, ``row[::2]`` and
    ``row[:-3]`` all grow with the row. A non-constant step makes the
    direction unknown, so the slice is not provably bounded. A negative
    step mirrors the rule: the slice runs downward, so a fixed offset
    from the end (``row[:-3:-1]``) or a fixed starting index
    (``row[10::-1]``) bounds it instead.
    """
    lower = _constant_int_value(slice_node.lower)
    upper = _constant_int_value(slice_node.upper)
    step = _constant_int_value(slice_node.step)
    if slice_node.step is not None and step is None:
        # A variable step may reverse the slice, so the direction — and
        # therefore the size — cannot be bounded from the bounds alone.
        return False
    if step is not None and step < 0:
        # Downward slice: bounded when it stops at a fixed offset from
        # the end, or starts at a fixed index.
        return (upper is not None and upper < 0) or (lower is not None and lower >= 0)
    # Upward slice (or no step): bounded when it ends at a fixed index,
    # or starts at a fixed offset from the end.
    return (upper is not None and upper >= 0) or (lower is not None and lower < 0)


def _membership_target_is_static(node: Optional[ast.AST]) -> bool:
    """A list/tuple literal of constants: scanning it is O(1) (issue #345)."""
    return isinstance(node, (ast.List, ast.Tuple)) and all(isinstance(e, ast.Constant) for e in node.elts)


def _inside_deferred_or_comprehension(target: ast.AST, root: ast.AST) -> bool:
    """True when ``target`` sits inside a lambda or comprehension under ``root``."""
    for outer in ast.walk(root):
        if outer is not target and isinstance(
            outer, (ast.Lambda, ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp)
        ):
            if any(inner is target for inner in ast.walk(outer)):
                return True
    return False


def _collect_target_names(target: ast.AST) -> Set[str]:
    names: Set[str] = set()
    for node in ast.walk(target):
        if isinstance(node, ast.Name):
            names.add(node.id)
    return names


def _collect_comprehension_shadows(nodes: List[ast.AST]) -> Dict[int, Set[str]]:
    """Map AST node ids inside comprehensions/generators to enclosing comprehension targets.

    Follows Python comprehension scoping: ``generators[0].iter`` runs in the
    outer scope, while ``gen.ifs``, subsequent ``gen.iter`` expressions, and
    the element/key/value expressions see all preceding ``gen.target`` bindings.
    Nested ``def``/``lambda`` bodies are skipped because they open a new scope.
    """
    shadows: Dict[int, Set[str]] = {}
    stack: List[Tuple[ast.AST, FrozenSet[str]]] = [(n, frozenset()) for n in nodes]
    while stack:
        node, active = stack.pop()
        if active:
            shadows[id(node)] = set(active)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in (
                list(node.decorator_list)
                + list(node.args.defaults)
                + [d for d in node.args.kw_defaults if d is not None]
            ):
                stack.append((child, active))
            continue
        if isinstance(node, ast.Lambda):
            for child in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                stack.append((child, active))
            continue
        if isinstance(node, ast.ClassDef):
            for child in (
                list(node.decorator_list)
                + list(node.bases)
                + [kw.value for kw in node.keywords]
                + list(node.body)
            ):
                stack.append((child, active))
            continue
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            comp_active = set(active)
            for gen in node.generators:
                stack.append((gen.iter, frozenset(comp_active)))
                comp_active.update(_collect_target_names(gen.target))
                frozen = frozenset(comp_active)
                for if_expr in gen.ifs:
                    stack.append((if_expr, frozen))
            final_active = frozenset(comp_active)
            if isinstance(node, ast.DictComp):
                stack.append((node.key, final_active))
                stack.append((node.value, final_active))
            else:
                stack.append((node.elt, final_active))
            continue
        for child in ast.iter_child_nodes(node):
            stack.append((child, active))
    return shadows


def _classify_starred_call_args(
    args: List[ast.AST],
    shadowed_names: Set[str],
) -> Tuple[List[str], bool]:
    """Classify positional call arguments, expanding starred sequence literals.

    Returns ``(arg_sizes, has_opaque_starred)``, where ``arg_sizes`` holds the
    ``_classify_iterable_size`` classification for each statically visible
    positional argument, and ``has_opaque_starred`` is True when an argument
    unpacks a non-literal expression whose element sizes cannot be unpacked
    statically.
    """
    arg_sizes: List[str] = []
    has_opaque_starred = False

    def _visit_arg(arg: ast.AST, unpacked: bool) -> None:
        nonlocal has_opaque_starred
        if isinstance(arg, ast.Starred):
            _visit_arg(arg.value, unpacked=True)
            return
        if unpacked:
            if isinstance(arg, (ast.List, ast.Tuple, ast.Set)):
                for elt in arg.elts:
                    if isinstance(elt, ast.Starred):
                        _visit_arg(elt.value, unpacked=True)
                    else:
                        arg_sizes.append(_classify_iterable_size(elt, shadowed_names))
                return
            if isinstance(arg, ast.Constant) and isinstance(arg.value, (str, bytes)):
                for _ in arg.value:
                    arg_sizes.append("constant")
                return
            has_opaque_starred = True
            arg_sizes.append(_classify_iterable_size(arg, shadowed_names))
            return
        arg_sizes.append(_classify_iterable_size(arg, shadowed_names))

    for arg in args:
        _visit_arg(arg, unpacked=False)
    return arg_sizes, has_opaque_starred


def _classify_materializing_call_size(node: ast.Call, shadowed_names: Set[str]) -> str:
    """Classify the element count of a materializing built-in call as
    ``'constant'``, ``'dynamic'``, or ``'unknown'``.
    """
    if not isinstance(node.func, ast.Name):
        return "unknown"
    fname = node.func.id
    if fname in shadowed_names or fname not in MATERIALIZING_COLLECTION_CONSTRUCTORS:
        return "unknown"

    pos_sizes, _ = _classify_starred_call_args(node.args, shadowed_names)
    pos_size = (
        "constant"
        if not pos_sizes
        else (
            "dynamic"
            if "dynamic" in pos_sizes
            else ("constant" if all(s == "constant" for s in pos_sizes) else "unknown")
        )
    )

    if fname == "dict":
        kw_sizes = [
            _classify_iterable_size(kw.value, shadowed_names)
            for kw in node.keywords
            if kw.arg is None
        ]
        all_sizes = [pos_size] + kw_sizes
        if "dynamic" in all_sizes:
            return "dynamic"
        if "unknown" in all_sizes:
            return "unknown"
        return "constant"

    return pos_size


# Built-in calls that build a new container from their argument (issue #341).
COPYING_BUILTIN_CALLS: FrozenSet[str] = frozenset({
    "list", "tuple", "set", "frozenset", "dict", "sorted",
})


def _copying_call_size(node: ast.Call, shadowed_names: Set[str]) -> str:
    """Size class of the container a copying built-in call creates (issue #341)."""
    fname = node.func.id if isinstance(node.func, ast.Name) else ""
    if fname in MATERIALIZING_COLLECTION_CONSTRUCTORS:
        return _classify_materializing_call_size(node, shadowed_names)
    if not node.args:
        return "constant"
    return _classify_iterable_size(node.args[0], shadowed_names)


def _deque_size(node: ast.Call, shadowed_names: Set[str]) -> str:
    """Size class of the deque a proven ``collections.deque(...)`` call builds."""
    keywords = {keyword.arg: keyword.value for keyword in node.keywords}
    maxlen = node.args[1] if len(node.args) > 1 else keywords.get("maxlen")
    if maxlen is not None and _constant_int_value(maxlen) is not None:
        return "constant"
    if None in keywords:
        return "unknown"  # ``**options`` may supply the iterable
    iterable = node.args[0] if node.args else keywords.get("iterable")
    if iterable is None:
        return "constant"
    return _classify_iterable_size(iterable, shadowed_names)


def _is_in_lambda_or_comprehension(target: ast.AST, root: ast.AST) -> bool:
    """True when ``target`` is inside a lambda or comprehension under ``root``."""
    nested = (ast.Lambda, ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp)
    for outer in ast.walk(root):
        if outer is not target and isinstance(outer, nested):
            if any(inner is target for inner in ast.walk(outer)):
                return True
    return False


def _record_copy_allocation(report: "OperationReport", what: str, lineno: int) -> None:
    """A copy of an input-sized container: O(n) auxiliary space (issue #341)."""
    report.detected_allocations.append({
        "type": "Container Copy",
        "complexity": "O(n)",
        "line": lineno,
        "snippet": what,
    })
    if report.space_complexity_from_allocations != "O(n²)":
        report.space_complexity_from_allocations = "O(n)"
    report.space_reasoning.append(
        f"'{what}' builds a new container as large as its input, "
        "requiring O(n) auxiliary space."
    )


def _is_identity_copy(node: ast.Call, env_map: Dict[str, str]) -> bool:
    """``tuple(t)`` or ``frozenset(f)`` on the same type returns its argument."""
    if not isinstance(node.func, ast.Name):
        return False
    if node.func.id not in ("tuple", "frozenset"):
        return False
    if len(node.args) != 1 or node.keywords:
        return False
    return LocalTypeInference.infer_expr_type(node.args[0], env_map) == node.func.id


def _classify_iterable_size(node: ast.AST, shadowed_names: Set[str]) -> str:
    """Classify the size of an iterable expression as ``'constant'``,
    ``'dynamic'`` (evidently input-sized), or ``'unknown'``.
    """
    if isinstance(node, ast.NamedExpr):
        return _classify_iterable_size(node.value, shadowed_names)

    if isinstance(node, ast.IfExp):
        left = _classify_iterable_size(node.body, shadowed_names)
        right = _classify_iterable_size(node.orelse, shadowed_names)
        if "dynamic" in (left, right):
            return "dynamic"
        if left == "constant" and right == "constant":
            return "constant"
        return "unknown"

    if isinstance(node, ast.Constant):
        return "constant" if isinstance(node.value, (str, bytes)) else "unknown"

    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        starred = [elt.value for elt in node.elts if isinstance(elt, ast.Starred)]
        if not starred:
            return "constant"
        sizes = [_classify_iterable_size(val, shadowed_names) for val in starred]
        if "dynamic" in sizes:
            return "dynamic"
        return "constant" if all(s == "constant" for s in sizes) else "unknown"

    if isinstance(node, ast.Dict):
        unpacked = [val for key, val in zip(node.keys, node.values) if key is None]
        if not unpacked:
            return "constant"
        sizes = [_classify_iterable_size(val, shadowed_names) for val in unpacked]
        if "dynamic" in sizes:
            return "dynamic"
        return "constant" if all(s == "constant" for s in sizes) else "unknown"

    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        comp_shadowed = set(shadowed_names)
        gen_sizes: List[str] = []
        for gen in node.generators:
            gen_sizes.append(_classify_iterable_size(gen.iter, comp_shadowed))
            comp_shadowed.update(_collect_target_names(gen.target))
        if "dynamic" in gen_sizes:
            return "dynamic"
        return "constant" if all(s == "constant" for s in gen_sizes) else "unknown"

    if isinstance(node, ast.Subscript):
        if isinstance(node.slice, ast.Slice):
            if _is_constant_bounded_slice(node.slice):
                return "constant"
            base_size = _classify_iterable_size(node.value, shadowed_names)
            if base_size in ("constant", "unknown"):
                return base_size
            return "dynamic"
        return "unknown" if _classify_iterable_size(node.value, shadowed_names) == "unknown" else "dynamic"

    if isinstance(node, (ast.Name, ast.Attribute)):
        return "dynamic"

    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Mult):
            for collection, other in ((node.left, node.right), (node.right, node.left)):
                if _is_nonempty_collection_operand(collection):
                    return "constant" if _constant_int_value(other) is not None else "dynamic"
                if isinstance(collection, ast.List) and not _may_yield_items(collection):
                    return "constant"
            return "unknown"
        if isinstance(node.op, ast.Add):
            left = _classify_iterable_size(node.left, shadowed_names)
            right = _classify_iterable_size(node.right, shadowed_names)
            if "dynamic" in (left, right):
                return "dynamic"
            if left == "constant" and right == "constant":
                return "constant"
            return "unknown"
        return "unknown"

    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id not in shadowed_names:
            fname = node.func.id
            if fname == "range":
                return "constant" if _is_constant_sized_iter(node, shadowed_names) else "dynamic"
            if fname in MATERIALIZING_COLLECTION_CONSTRUCTORS:
                return _classify_materializing_call_size(node, shadowed_names)
            if fname in ("enumerate", "reversed", "iter", "filter"):
                return _classify_iterable_size(node.args[0], shadowed_names) if node.args else "unknown"
            if fname == "map":
                if len(node.args) >= 2:
                    iter_sizes, _ = _classify_starred_call_args(node.args[1:], shadowed_names)
                    if "constant" in iter_sizes:
                        return "constant"
                    if "dynamic" in iter_sizes:
                        return "dynamic"
                return "unknown"
            if fname == "zip":
                if not node.args:
                    return "constant"
                arg_sizes, _ = _classify_starred_call_args(node.args, shadowed_names)
                if not arg_sizes:
                    return "constant"
                if "constant" in arg_sizes:
                    return "constant"
                if "dynamic" in arg_sizes:
                    return "dynamic"
                return "unknown"
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in ("keys", "values", "items", "copy")
            and not node.args
            and not node.keywords
        ):
            return _classify_iterable_size(node.func.value, shadowed_names)
        return "unknown"

    return "unknown"


def is_constant_sized_materializing_call(node: ast.AST, shadowed_names: Optional[Set[str]] = None) -> bool:
    """Return True when ``node`` is a non-shadowed materializing built-in call
    whose materialized container has a provably constant element count.
    """
    if not isinstance(node, ast.Call):
        return False
    return _classify_materializing_call_size(node, shadowed_names or set()) == "constant"


def _has_dynamic_inner_allocation(elt: ast.AST, shadowed_names: Optional[Set[str]] = None) -> bool:
    """Return True when evaluating ``elt`` once per outer iteration allocates
    non-constant, input-sized space.

    This is the per-iteration matrix test for a comprehension element: it
    is True only when each outer iteration allocates a collection whose
    size grows with the input. Whether that makes the whole comprehension
    a matrix also depends on the outer iteration bound, which the caller
    (:meth:`OperationAnalyzer._inspect_allocations`) checks separately: a
    fixed number of iterations caps the total at O(n), so the whole
    comprehension allocates O(n²) only when the element is dynamic and
    the outer comprehension itself iterates an input-sized number of
    times. Scalar values, constant-sized collections, fixed-size
    constructors (e.g. ``list(range(10))``), lazy iterator calls
    (e.g. ``range(n)``), and calls with an unknown return type are not
    dynamic here (an unknown call is conservatively O(n) for the outer
    comprehension, never assumed to allocate an input-sized matrix).
    Statically modeled materializing constructors (``list``, ``set``,
    ``dict``, ``tuple``) are dynamic when their materialized
    input grows with the input (e.g. ``list(range(n))``, ``list(row)``,
    ``set(row)``). A slice is dynamic only when its size can grow with
    the input; a constant-bounded slice such as ``row[:10]`` is not.
    """
    shadowed = shadowed_names or set()
    # Walrus: the allocated value is the wrapped expression.
    if isinstance(elt, ast.NamedExpr):
        return _has_dynamic_inner_allocation(elt.value, shadowed)
    # Conditional: dynamic when either branch is dynamic.
    if isinstance(elt, ast.IfExp):
        return _has_dynamic_inner_allocation(elt.body, shadowed) or _has_dynamic_inner_allocation(elt.orelse, shadowed)
    # A nested comprehension is dynamic unless every generator iterates a
    # provably constant-sized collection (e.g. range(<int_const>)).
    if isinstance(elt, (ast.ListComp, ast.SetComp, ast.DictComp)):
        comp_shadowed = set(shadowed)
        for gen in elt.generators:
            if not _is_constant_sized_iter(gen.iter, comp_shadowed):
                return True
            comp_shadowed.update(_collect_target_names(gen.target))
        if isinstance(elt, ast.DictComp):
            return _has_dynamic_inner_allocation(elt.key, comp_shadowed) or _has_dynamic_inner_allocation(elt.value, comp_shadowed)
        return _has_dynamic_inner_allocation(elt.elt, comp_shadowed)
    # A collection literal is dynamic when one of its elements is (or unpacks
    # a dynamic iterable).
    if isinstance(elt, (ast.List, ast.Tuple, ast.Set)):
        for element in elt.elts:
            if isinstance(element, ast.Starred):
                if _classify_iterable_size(element.value, shadowed) == "dynamic" or _has_dynamic_inner_allocation(element.value, shadowed):
                    return True
            elif _has_dynamic_inner_allocation(element, shadowed):
                return True
        return False
    if isinstance(elt, ast.Dict):
        for key, value in zip(elt.keys, elt.values):
            if key is None:
                if _classify_iterable_size(value, shadowed) == "dynamic" or _has_dynamic_inner_allocation(value, shadowed):
                    return True
            elif _has_dynamic_inner_allocation(key, shadowed) or _has_dynamic_inner_allocation(value, shadowed):
                return True
        return False
    # Scalar multiplication is a matrix only when a non-empty collection (or
    # string) is scaled by a non-constant factor: [0] * n is O(n²) per
    # iteration, [0] * 3 is a fixed size, and value * 2 is a scalar.
    if isinstance(elt, ast.BinOp) and isinstance(elt.op, ast.Mult):
        for collection, other in ((elt.left, elt.right), (elt.right, elt.left)):
            if _is_nonempty_collection_operand(collection) and not _is_constant_int(other):
                return True
        return False
    # A slice copies the sliced value, so it is dynamic when the slice
    # itself is input-dependent or when the value being sliced allocates
    # dynamically (e.g. row[:n][2:4] still copies the whole row first).
    # A constant-bounded slice (row[:10], row[2:5], row[-3:]) copies at
    # most a fixed number of elements per iteration.
    if isinstance(elt, ast.Subscript) and isinstance(elt.slice, ast.Slice):
        if _has_dynamic_inner_allocation(elt.value, shadowed):
            return True
        if _is_constant_bounded_slice(elt.slice):
            return False
        return _classify_iterable_size(elt.value, shadowed) == "dynamic"
    # Materializing built-in collection constructors allocate input-sized
    # storage when given an input-sized iterable (or dynamic inner elements),
    # while fixed-size calls (list(range(10))), scalar constructors (int(i)),
    # lazy iterators (range(n)), and unknown calls remain non-matrix.
    if isinstance(elt, ast.Call):
        if (
            isinstance(elt.func, ast.Name)
            and elt.func.id not in shadowed
            and elt.func.id in MATERIALIZING_COLLECTION_CONSTRUCTORS
        ):
            if _classify_materializing_call_size(elt, shadowed) == "dynamic":
                return True
            for arg in elt.args:
                target = arg.value if isinstance(arg, ast.Starred) else arg
                if isinstance(target, ast.GeneratorExp):
                    gen_shadowed = set(shadowed)
                    for gen in target.generators:
                        gen_shadowed.update(_collect_target_names(gen.target))
                    if _has_dynamic_inner_allocation(target.elt, gen_shadowed):
                        return True
                elif _has_dynamic_inner_allocation(target, shadowed):
                    return True
            for kw in elt.keywords:
                if _has_dynamic_inner_allocation(kw.value, shadowed):
                    return True
        return False
    # Names, attributes, constants, scalar BinOps and generator expressions
    # allocate at most O(1) per iteration (a generator is a lazy frame), so
    # they are not a matrix.
    return False


def _is_established_subscript_receiver(node: ast.AST, active: FrozenSet[str]) -> bool:
    """Return True when ``node`` is a receiver whose ``__getitem__`` result
    size is statically established for :func:`_is_proven_constant_element`.

    Established receivers are collection/string literals, unshadowed
    ``range`` and constant-sized materializing-constructor calls, and
    subscripts of established receivers (``[[1, 2], [3]][0][0]``). Any
    other receiver -- a name, attribute, call result, or slice of an
    unproven value -- may dispatch to a custom ``__getitem__`` that
    returns an input-sized allocation, so it proves nothing.
    """
    if isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
        return True
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (str, bytes))
    if isinstance(node, ast.Call):
        if not (isinstance(node.func, ast.Name) and node.func.id not in active):
            return False
        if node.func.id == "range":
            return True
        return (
            node.func.id in MATERIALIZING_COLLECTION_CONSTRUCTORS
            and _classify_materializing_call_size(node, set(active)) == "constant"
        )
    if isinstance(node, ast.Subscript):
        return _is_established_subscript_receiver(node.value, active)
    return False


def comprehension_work(
    node: ast.expr, shadowed_names: Set[str], comp_shadows: Dict[int, Set[str]]
) -> Tuple[List[bool], bool]:
    """Whether each clause has a fixed size, and whether an element does O(n) work.

    An element that is itself a comprehension is not reported: it is a
    comprehension of the same scope, so its own cost already covers it.
    """
    assert isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp))

    def names(child: ast.AST) -> Set[str]:
        return shadowed_names | comp_shadows.get(id(child), set())

    fixed = [_classify_iterable_size(gen.iter, names(gen.iter)) == "constant" for gen in node.generators]
    elements = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
    linear_element = any(
        _has_dynamic_inner_allocation(element, names(element))
        for element in elements
        if not isinstance(element, (ast.ListComp, ast.SetComp, ast.DictComp))
    )
    return fixed, linear_element


def _is_proven_constant_element(elt: ast.AST, shadowed_names: Optional[Set[str]] = None) -> bool:
    """Return True when evaluating ``elt`` once is proven to allocate O(1) space.

    This is stricter than "not a dynamic inner allocation": an unproven call
    (``transform(x)``, ``data.copy()``, or a shadowed ``list(...)``) may
    return an input-sized collection, so a fixed number of such elements
    cannot be claimed constant and stays conservative. Only calls the
    analyzer models exactly are proven: an unshadowed ``range`` (a lazy
    iterator) and an unshadowed materializing constructor whose element
    count is constant (``list(range(10))``).

    Indexed and attribute access are implicit calls, so they get the same
    treatment: ``view[index]`` may dispatch to a custom ``__getitem__``
    and ``obj.payload`` may invoke a property/descriptor, either of which
    can return an input-sized allocation even when the outer comprehension
    runs a fixed number of times. A subscript is therefore proven only
    when its receiver is statically established -- a collection/string
    literal, an unshadowed constant-sized materializing constructor or
    ``range``, or a subscript of one of those -- and attribute access is
    never proven here. Lambda and generator-expression bodies do not run
    when the element is created, so they are not inspected; nested
    comprehension targets shadow built-ins for the expressions that see
    them, following comprehension scoping.
    """
    shadowed = shadowed_names or set()
    if _has_dynamic_inner_allocation(elt, shadowed):
        return False
    stack: List[Tuple[ast.AST, FrozenSet[str]]] = [(elt, frozenset(shadowed))]
    while stack:
        node, active = stack.pop()
        if isinstance(node, (ast.Lambda, ast.GeneratorExp)):
            continue
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)):
            comp_active = set(active)
            for gen in node.generators:
                stack.append((gen.iter, frozenset(comp_active)))
                comp_active.update(_collect_target_names(gen.target))
                for if_expr in gen.ifs:
                    stack.append((if_expr, frozenset(comp_active)))
            if isinstance(node, ast.DictComp):
                stack.append((node.key, frozenset(comp_active)))
                stack.append((node.value, frozenset(comp_active)))
            else:
                stack.append((node.elt, frozenset(comp_active)))
            continue
        if isinstance(node, ast.Attribute):
            # Property/descriptor access is an implicit call whose result
            # size is not established by the attribute name alone.
            return False
        if isinstance(node, ast.Subscript):
            # Indexed access is an implicit __getitem__ call: only a
            # statically established receiver (see docstring) proves the
            # result size. The receiver/index children are still visited
            # below, so an unproven access nested inside a literal
            # receiver (``[view[0], 2][0]``) is rejected too.
            if not _is_established_subscript_receiver(node.value, active):
                return False
        if isinstance(node, ast.Call):
            if not (isinstance(node.func, ast.Name) and node.func.id not in active):
                return False
            if node.func.id == "range":
                pass
            elif node.func.id in MATERIALIZING_COLLECTION_CONSTRUCTORS:
                if _classify_materializing_call_size(node, set(active)) != "constant":
                    return False
            else:
                return False
        for child in ast.iter_child_nodes(node):
            stack.append((child, active))
    return True


def _collect_expr_named_exprs(expr: Optional[ast.AST], shadowed: Set[str]) -> None:
    """Collect ``ast.NamedExpr`` targets inside ``expr`` without entering nested scopes.

    Per PEP 572, walrus targets inside expressions (including comprehensions
    and generator expressions) bind in the enclosing non-comprehension scope.
    """
    if expr is None:
        return
    stack: List[ast.AST] = [expr]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(node, ast.NamedExpr):
            shadowed.update(_collect_target_names(node.target))
        stack.extend(ast.iter_child_nodes(node))


def _collect_pattern_names(pattern: ast.AST, shadowed: Set[str]) -> None:
    """Collect names bound by a ``match`` pattern."""
    for node in ast.walk(pattern):
        name = getattr(node, "name", None)
        if isinstance(name, str):
            shadowed.add(name)
        rest = getattr(node, "rest", None)
        if isinstance(rest, str):
            shadowed.add(rest)


def _collect_shadowed_names(scope_node: Optional[ast.AST], statements: List[ast.stmt]) -> Set[str]:
    """Names that may shadow built-ins in this lexical scope."""
    shadowed: Set[str] = set()

    if isinstance(scope_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        args = scope_node.args
        for arg in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
            shadowed.add(arg.arg)
        if args.vararg:
            shadowed.add(args.vararg.arg)
        if args.kwarg:
            shadowed.add(args.kwarg.arg)
        if isinstance(scope_node, ast.Lambda):
            _collect_expr_named_exprs(scope_node.body, shadowed)
            return shadowed

    def collect_target(target: ast.AST):
        shadowed.update(_collect_target_names(target))

    def visit(sequence: List[ast.stmt]):
        for statement in sequence:
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    collect_target(target)
                _collect_expr_named_exprs(statement.value, shadowed)
            elif isinstance(statement, ast.AnnAssign):
                collect_target(statement.target)
                _collect_expr_named_exprs(statement.value, shadowed)
            elif isinstance(statement, ast.AugAssign):
                collect_target(statement.target)
                _collect_expr_named_exprs(statement.value, shadowed)
            elif isinstance(statement, ast.NamedExpr):
                collect_target(statement.target)
                _collect_expr_named_exprs(statement.value, shadowed)
            elif isinstance(statement, ast.For):
                collect_target(statement.target)
                _collect_expr_named_exprs(statement.iter, shadowed)
                visit(statement.body)
                visit(statement.orelse)
            elif isinstance(statement, ast.AsyncFor):
                collect_target(statement.target)
                _collect_expr_named_exprs(statement.iter, shadowed)
                visit(statement.body)
                visit(statement.orelse)
            elif isinstance(statement, ast.With):
                for item in statement.items:
                    _collect_expr_named_exprs(item.context_expr, shadowed)
                    if item.optional_vars:
                        collect_target(item.optional_vars)
                visit(statement.body)
            elif isinstance(statement, ast.AsyncWith):
                for item in statement.items:
                    _collect_expr_named_exprs(item.context_expr, shadowed)
                    if item.optional_vars:
                        collect_target(item.optional_vars)
                visit(statement.body)
            elif isinstance(statement, ast.If):
                _collect_expr_named_exprs(statement.test, shadowed)
                visit(statement.body)
                visit(statement.orelse)
            elif isinstance(statement, ast.While):
                _collect_expr_named_exprs(statement.test, shadowed)
                visit(statement.body)
                visit(statement.orelse)
            elif isinstance(statement, ast.Try) or (hasattr(ast, "TryStar") and isinstance(statement, ast.TryStar)):
                visit(statement.body)
                for handler in statement.handlers:
                    if handler.name:
                        shadowed.add(handler.name)
                    _collect_expr_named_exprs(handler.type, shadowed)
                    visit(handler.body)
                visit(statement.orelse)
                visit(statement.finalbody)
            elif hasattr(ast, "Match") and isinstance(statement, ast.Match):
                _collect_expr_named_exprs(statement.subject, shadowed)
                for case in statement.cases:
                    _collect_pattern_names(case.pattern, shadowed)
                    _collect_expr_named_exprs(case.guard, shadowed)
                    visit(case.body)
            elif isinstance(statement, ast.Import):
                for alias in statement.names:
                    shadowed.add(alias.asname or alias.name.split('.')[0])
            elif isinstance(statement, ast.ImportFrom):
                for alias in statement.names:
                    shadowed.add(alias.asname or alias.name)
            elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                shadowed.add(statement.name)
                for expr in (
                    list(statement.decorator_list)
                    + list(statement.args.defaults)
                    + [d for d in statement.args.kw_defaults if d is not None]
                ):
                    _collect_expr_named_exprs(expr, shadowed)
            elif isinstance(statement, ast.ClassDef):
                shadowed.add(statement.name)
                for expr in (
                    list(statement.decorator_list)
                    + list(statement.bases)
                    + [kw.value for kw in statement.keywords]
                ):
                    _collect_expr_named_exprs(expr, shadowed)
            else:
                _collect_expr_named_exprs(statement, shadowed)

    visit(statements)
    return shadowed


COPYABLE_BUILTIN_CONTAINERS = ("list", "dict", "set")


def _annotation_root_name(ann: Optional[ast.AST]) -> Optional[str]:
    root: Optional[ast.AST] = ann
    while isinstance(root, ast.Subscript):
        root = root.value
    if isinstance(root, ast.Attribute):
        root = root.value
    return root.id if isinstance(root, ast.Name) else None


def _annotation_scope_statements(scope: Optional[ast.AST]) -> List[ast.stmt]:
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
        return list(scope.body)
    return []


def _is_scope_parameter(scope: Optional[ast.AST], name: str) -> bool:
    if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return False
    args = scope.args
    return any(
        arg is not None and arg.arg == name
        for arg in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs) + [args.vararg, args.kwarg]
    )


def _declared_container_annotation(
    scope: Optional[ast.AST], name: str, shadowed_names: Set[str]
) -> Optional[str]:
    """Built-in container type declared for parameter/local ``name``, if any.

    This is the raw annotation only. Callers that need live receiver evidence
    must still check whether a later binding replaced the annotated value.
    """
    annotations: List[ast.AST] = []
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        args = scope.args
        for arg in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
            if arg.arg == name and arg.annotation is not None:
                annotations.append(arg.annotation)
    body = _annotation_scope_statements(scope)
    for node in iter_binding_nodes(body):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            annotations.append(node.annotation)
    if not annotations:
        return None
    types = set()
    for ann in annotations:
        root = _annotation_root_name(ann)
        if root is not None and root in shadowed_names:
            return None
        types.add(LocalTypeInference.infer_annotation_type(ann))
    if len(types) == 1:
        only = types.pop()
        return only if only != "unknown" else None
    return None


def _expression_proves_container_type(
    node: Optional[ast.AST], expected: str, shadowed_names: Set[str]
) -> bool:
    """True when ``node`` is an expression form that yields ``expected``."""
    if node is None:
        return False
    kind, _ = builtin_container_evidence(node, {}, None, shadowed_names)
    return kind == expected


def _binding_preserves_container_type(
    node: ast.AST, name: str, expected: str, shadowed_names: Set[str]
) -> bool:
    """True when this binding cannot replace ``name`` with an unknown type."""
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and node.targets[0].id == name:
        return _expression_proves_container_type(node.value, expected, shadowed_names)
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
        if node.value is None:
            return True
        return _expression_proves_container_type(node.value, expected, shadowed_names)
    return False


def _annotation_survives_bindings(
    scope: Optional[ast.AST], name: str, declared: str, shadowed_names: Set[str]
) -> bool:
    """Keep annotation evidence only while every binding preserves that type.

    A parameter annotation is withdrawn by any later assignment, loop/branch
    rebinding, or other replacement with an unknown or different value. An
    annotated local is withdrawn when its initializer or a later binding is
    not proven to be the same built-in container.
    """
    if scope is None or declared not in COPYABLE_BUILTIN_CONTAINERS:
        return False
    body = _annotation_scope_statements(scope)
    if isinstance(scope, ast.Lambda):
        return _is_scope_parameter(scope, name)
    for node in iter_binding_nodes(body):
        if isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
            return False
        bound = bound_names(node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound = [node.name]
        if name not in bound:
            continue
        if not _binding_preserves_container_type(node, name, declared, shadowed_names):
            return False
    return True


def _bindings_prove_container_type(
    scope: Optional[ast.AST], name: str, expected: str, shadowed_names: Set[str]
) -> bool:
    """True when every binding of ``name`` is a proven ``expected`` container."""
    if scope is None or expected not in COPYABLE_BUILTIN_CONTAINERS:
        return False
    if _is_scope_parameter(scope, name):
        return False
    proven = False
    for node in iter_binding_nodes(_annotation_scope_statements(scope)):
        if isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
            return False
        bound = bound_names(node)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound = [node.name]
        if name not in bound:
            continue
        if not _binding_preserves_container_type(node, name, expected, shadowed_names):
            return False
        proven = True
    return proven


def _in_place_container_evidence(
    scope: Optional[ast.AST], name: str, env: Dict[str, str], shadowed_names: Set[str]
) -> Optional[str]:
    """Container type of a name that in-place operators update but never replace.

    ``s |= u`` binds ``s`` again, which withdraws its annotation evidence, yet
    the built-in operator returns the same set. A set operator counts only with
    a proven set on the right: anything else could answer through ``__ror__``.
    """
    declared = _declared_container_annotation(scope, name, shadowed_names)
    kind = declared or env.get(name)
    if scope is None or kind not in ("list", "set"):
        return None
    proven = _is_scope_parameter(scope, name) and declared == kind
    for node in iter_binding_nodes(_annotation_scope_statements(scope)):
        if isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
            return None
        if name not in bound_names(node):
            continue
        if isinstance(node, ast.AugAssign):
            if kind == "list" and isinstance(node.op, (ast.Add, ast.Mult)):
                continue
            if (
                kind == "set" and type(node.op) in SET_OPERATORS
                and builtin_container_evidence(node.value, env, scope, shadowed_names)[0] == "set"
            ):
                continue
            return None
        if not _binding_preserves_container_type(node, name, kind, shadowed_names):
            return None
        proven = True
    return kind if proven else None


def _annotated_container_type(
    scope: Optional[ast.AST], name: str, shadowed_names: Set[str]
) -> Optional[str]:
    """Built-in container type declared for ``name``, if it still holds."""
    declared = _declared_container_annotation(scope, name, shadowed_names)
    if declared not in COPYABLE_BUILTIN_CONTAINERS:
        return None
    if not _annotation_survives_bindings(scope, name, declared, shadowed_names):
        return None
    return declared


def _fixed_size_literal(node: Optional[ast.AST]) -> bool:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return not any(isinstance(e, ast.Starred) for e in node.elts)
    if isinstance(node, ast.Dict):
        return not any(k is None for k in node.keys)
    return False


# Methods that cannot increase a built-in container's size. Growth or any
# other untracked use leaves a local's size unproven, matching CostComposer.
_NON_GROWING_CONTAINER_METHODS = frozenset({
    "clear", "pop", "popitem", "remove", "discard", "get", "copy",
    "index", "count", "keys", "values", "items", "sort", "reverse",
})


def _binds_name_without_name_node(node: ast.AST, name: str) -> bool:
    if isinstance(node, (getattr(ast, "MatchAs", ()), getattr(ast, "MatchStar", ()))):
        return getattr(node, "name", None) == name
    if isinstance(node, getattr(ast, "MatchMapping", ())):
        return getattr(node, "rest", None) == name
    if isinstance(node, ast.ExceptHandler):
        return node.name == name
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return any((alias.asname or alias.name.split(".")[0]) == name for alias in node.names)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return node.name == name
    return False


def _name_is_fixed_size_local(scope: Optional[ast.AST], name: str) -> bool:
    """True when ``name`` is a local bound only to fixed-size container literals.

    Annotated and unannotated locals share the same safety rules: every
    binding must be a plain or annotated assignment of a fixed-size list,
    dict or set literal, and every other use must be ``len(name)`` or a
    non-growing method such as ``copy()``. Parameters, later reassignment to
    an unknown or non-fixed value, growth/mutation, aliasing, and other
    binding forms leave the size unproven.
    """
    if scope is None or not name or _is_scope_parameter(scope, name):
        return False

    accepted: Set[int] = set()
    bound = False
    scope_nodes = list(iter_scope_nodes(_annotation_scope_statements(scope)))
    for node in scope_nodes:
        if isinstance(node, (ast.Global, ast.Nonlocal)) and name in node.names:
            return False
        if _binds_name_without_name_node(node, name):
            return False
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            if len(node.targets) != 1 or not _fixed_size_literal(node.value):
                return False
            accepted.add(id(node.targets[0]))
            bound = True
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
            if node.value is None or not _fixed_size_literal(node.value):
                return False
            accepted.add(id(node.target))
            bound = True
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == name
            and node.func.attr in _NON_GROWING_CONTAINER_METHODS
        ):
            accepted.add(id(node.func.value))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "len"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == name
        ):
            accepted.add(id(node.args[0]))

    if not bound:
        return False
    return all(
        id(node) in accepted
        for node in scope_nodes
        if isinstance(node, ast.Name) and node.id == name
    )


def builtin_container_evidence(
    receiver: Optional[ast.AST],
    env: Dict[str, str],
    scope: Optional[ast.AST],
    shadowed_names: Set[str],
) -> Tuple[Optional[str], bool]:
    """Evidence that ``receiver`` is a built-in list/dict/set.

    Returns ``(type_name, fixed_size)``. ``type_name`` is ``None`` when the
    analysed source does not establish a built-in container type; identifier
    spelling is never used as evidence. Evidence comes from the expression
    form (displays, comprehensions, ``[x] * n``), unrebound constructor calls
    (``list()``, ``dict()``, ``set()``, ``sorted()``), local assignments and
    aliases recorded in ``env``, and ``list``/``dict``/``set`` annotations.
    """
    if receiver is None:
        return None, False
    if isinstance(receiver, (ast.List, ast.ListComp)):
        return "list", _fixed_size_literal(receiver)
    if isinstance(receiver, (ast.Dict, ast.DictComp)):
        return "dict", _fixed_size_literal(receiver)
    if isinstance(receiver, (ast.Set, ast.SetComp)):
        return "set", _fixed_size_literal(receiver)
    if isinstance(receiver, ast.BinOp):
        if type(receiver.op) in SET_OPERATORS:
            # Built-in set operators return a new set.
            operands = (receiver.left, receiver.right)
            if all(builtin_container_evidence(o, env, scope, shadowed_names)[0] == "set" for o in operands):
                return "set", False
            return None, False
        if isinstance(receiver.op, ast.Mult):
            for a, b in ((receiver.left, receiver.right), (receiver.right, receiver.left)):
                if isinstance(a, (ast.List, ast.ListComp)):
                    fixed = _fixed_size_literal(a) and isinstance(b, ast.Constant) and isinstance(b.value, int)
                    return "list", bool(fixed)
        if isinstance(receiver.op, ast.Add) and isinstance(receiver.left, (ast.List, ast.ListComp)):
            return "list", False
        return None, False
    if isinstance(receiver, ast.Call):
        if isinstance(receiver.func, ast.Name):
            fname = receiver.func.id
            if fname in shadowed_names:
                return None, False
            if fname in ("list", "dict", "set"):
                return fname, _classify_materializing_call_size(receiver, shadowed_names) == "constant"
            if fname == "sorted":
                return "list", False
            return None, False
        if (
            isinstance(receiver.func, ast.Attribute)
            and receiver.func.attr == "copy"
            and not receiver.args
            and not receiver.keywords
        ):
            return builtin_container_evidence(receiver.func.value, env, scope, shadowed_names)
        return None, False
    if isinstance(receiver, ast.Name):
        declared = _annotated_container_type(scope, receiver.id, shadowed_names)
        if declared in COPYABLE_BUILTIN_CONTAINERS:
            return declared, _name_is_fixed_size_local(scope, receiver.id)
        withdrawn = _declared_container_annotation(scope, receiver.id, shadowed_names)
        inferred = env.get(receiver.id, "unknown")
        if inferred in COPYABLE_BUILTIN_CONTAINERS:
            # AnnAssign currently seeds the environment from the annotation
            # even when the initializer is unknown. After a withdrawn
            # annotation, trust the environment only when the bindings
            # themselves prove the container type.
            if withdrawn in COPYABLE_BUILTIN_CONTAINERS and not _bindings_prove_container_type(
                scope, receiver.id, inferred, shadowed_names
            ):
                return None, False
            return inferred, _name_is_fixed_size_local(scope, receiver.id)
        return None, False
    return None, False


def proven_list_evidence(
    receiver: Optional[ast.AST],
    env: Dict[str, str],
    scope: Optional[ast.AST],
    shadowed_names: Set[str],
) -> bool:
    kind, _ = builtin_container_evidence(receiver, env, scope, shadowed_names)
    return kind == "list"


def _find_typing_imports(module_tree: ast.Module) -> Set[str]:
    """``List`` and ``Set`` when their only binding is ``from typing import ...``."""
    imported = {
        alias.name
        for node in module_tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "typing" and node.level == 0
        for alias in node.names
        if alias.name in ("List", "Set") and alias.asname in (None, alias.name)
    }
    if not imported:
        return imported
    bindings: Dict[str, int] = {}
    for node in ast.walk(module_tree):
        names = [node.arg] if isinstance(node, ast.arg) else list(bound_names(node))
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            names.append(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.append(node.id)
        for name in set(names) & imported:
            bindings[name] = bindings.get(name, 0) + 1
    return {name for name in imported if bindings.get(name, 0) == 1}


class _ScopeBindings:
    """Bindings of one scope indexed by name, so each lookup is not a rescan."""

    def __init__(self, scope: Optional[ast.AST]):
        self._scope = scope
        self._bindings: Dict[str, List[ast.AST]] = {}
        self._growing: Set[str] = set()
        self._escaping: Set[str] = set()
        self.annotated: Set[str] = set()
        if scope is None:
            return
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            arguments = scope.args
            self.annotated.update(
                arg.arg for arg in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
                if arg.annotation is not None
            )
        for node in iter_scope_nodes(_annotation_scope_statements(scope)):
            names = set(bound_names(node))
            if isinstance(node, (ast.Global, ast.Nonlocal)):
                names.update(node.names)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            for name in names:
                self._bindings.setdefault(name, []).append(node)
                if isinstance(node, ast.AnnAssign):
                    self.annotated.add(name)
            if (
                isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.attr not in _NON_GROWING_CONTAINER_METHODS
            ):
                self._growing.add(node.value.id)
            if not self._only_reads(node):
                self._escaping.update(
                    child.id for child in ast.iter_child_nodes(node)
                    if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)
                )

    @staticmethod
    def _only_reads(node: ast.AST) -> bool:
        """True when using a container directly in ``node`` cannot make it grow."""
        if isinstance(node, ast.Subscript):
            return isinstance(node.ctx, ast.Load)
        if isinstance(node, ast.Call):
            return isinstance(node.func, ast.Name) and node.func.id == "len"
        return isinstance(node, (ast.Attribute, ast.Starred, ast.Compare, ast.BinOp, ast.Return))

    def is_fixed_size(self, name: str) -> bool:
        """True for a local bound only to fixed-size literals that nothing can grow."""
        bindings = self._bindings.get(name, [])
        return (
            bool(bindings)
            and name not in self._growing
            and name not in self._escaping
            and not _is_scope_parameter(self._scope, name)
            and all(
                isinstance(node, (ast.Assign, ast.AnnAssign)) and _fixed_size_literal(node.value)
                for node in bindings
            )
        )

    def single_value(self, name: str) -> Optional[ast.AST]:
        """The value of a local that is bound once and never grows, else None."""
        bindings = self._bindings.get(name, [])
        if name in self._growing or len(bindings) != 1 or _is_scope_parameter(self._scope, name):
            return None
        node = bindings[0]
        if isinstance(node, ast.AnnAssign):
            return node.value
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            return node.value
        return None


def _reads_accumulator(node: ast.AST, name: str) -> bool:
    """True when a growing display, union or concatenation includes its own target."""
    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, (ast.BitOr, ast.BitXor, ast.Add)):
            return False
        return any(
            _reads_accumulator(operand, name) or (isinstance(operand, ast.Name) and operand.id == name)
            for operand in (node.left, node.right)
        )
    return any(
        isinstance(element, ast.Starred) and isinstance(element.value, ast.Name) and element.value.id == name
        for element in getattr(node, "elts", [])
    )


def _enclosing_iterations(node: ast.AST, parents: Dict[int, ast.AST]) -> Tuple[ast.AST, ...]:
    """Loops and comprehension clauses that repeat ``node``, outermost first."""
    found: List[ast.AST] = []
    child, parent = node, parents.get(id(node))
    while parent is not None:
        if isinstance(parent, (ast.For, ast.AsyncFor)):
            # The iterable runs once, and so does the else block.
            if child is not parent.iter and child not in parent.orelse:
                found.append(parent)
        elif isinstance(parent, ast.While):
            if child not in parent.orelse:
                found.append(parent)
        elif isinstance(parent, ast.comprehension):
            # A condition repeats with its own clause; an iterable does not.
            if child is not parent.iter:
                found.append(parent)
        elif isinstance(parent, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            generators = parent.generators
            if child in generators:
                generators = generators[:generators.index(child)]
            found.extend(reversed(generators))
        child, parent = parent, parents.get(id(parent))
    return tuple(reversed(found))


def _is_comprehension_element(node: ast.AST, parents: Dict[int, ast.AST]) -> bool:
    """True when a comprehension keeps ``node``'s result for each iteration."""
    parent = parents.get(id(node))
    if isinstance(parent, (ast.ListComp, ast.SetComp)):
        return node is parent.elt
    return isinstance(parent, ast.DictComp) and (node is parent.key or node is parent.value)


def _accumulator_growth(
    operation: SizedOperation, resets: List[Any], parents: Dict[int, ast.AST]
) -> Tuple[int, bool]:
    """How ``res`` grows in ``res = [*res, x]``: ``(growing loops, starts fixed)``.

    A loop that also contains a reset starts it over, so only the loops inside
    that one add to its size.
    """
    reset_loops = {id(loop) for reset in resets for loop in _enclosing_iterations(reset, parents)}
    growing = 0
    for loop in reversed(operation.enclosing):
        if id(loop) in reset_loops:
            break
        growing += 1
    starts_fixed = bool(resets) and all(
        _fixed_size_literal(reset.value)
        or (
            isinstance(reset.value, ast.Call)
            and isinstance(reset.value.func, ast.Name)
            and reset.value.func.id in ("list", "tuple", "set")
            and not reset.value.args
        )
        for reset in resets
    )
    return growing, starts_fixed


class OperationAnalyzer:
    """Analyzes built-in operations, container allocations, performance pitfalls, and Python cost model."""

    def __init__(self):
        # Caches are keyed by id(owner) but store only a weakref to the
        # owner, verify identity on lookup, and evict the entry when the
        # owner dies. Identity verification matters because a freed tree's
        # id can be reused by an unrelated tree in a later analysis on the
        # same analyzer, and a bare id hit would then return the previous
        # tree's shadows. Weak ownership plus eviction matters because the
        # analyzer outlives individual analyses (ComplexityAnalyzer retains
        # its OperationAnalyzer across requests): strong owner references
        # would retain every analyzed AST for the life of the server.
        self._module_shadow_cache: Dict[int, Tuple[Any, Set[str]]] = {}
        self._scope_shadow_cache: Dict[int, Tuple[Any, Set[str]]] = {}
        # Enclosing-scope values are weakrefs to ancestor nodes for the
        # same reason: storing the ancestor nodes themselves would retain
        # the analyzed tree even with a weak owner reference.
        self._module_enclosing_cache: Dict[int, Tuple[Any, Dict[int, List[Any]]]] = {}
        self._comp_shadow_cache: Dict[int, Tuple[Any, Dict[int, Set[str]]]] = {}
        self._typing_import_cache: Dict[int, Tuple[Any, Set[str]]] = {}

    @staticmethod
    def _cache_get(cache: Dict[int, Tuple[Any, Any]], owner: Any) -> Optional[Any]:
        entry = cache.get(id(owner))
        if entry is not None and entry[0]() is owner:
            return entry[1]
        return None

    @staticmethod
    def _cache_put(cache: Dict[int, Tuple[Any, Any]], owner: Any, value: Any) -> Any:
        key = id(owner)

        def _evict(ref: Any, _cache: Dict[int, Tuple[Any, Any]] = cache, _key: int = key) -> None:
            entry = _cache.get(_key)
            if entry is not None and entry[0] is ref:
                _cache.pop(_key, None)

        try:
            ref = weakref.ref(owner, _evict)
        except TypeError:
            # Owners that cannot be weak-referenced (e.g. a bare statement
            # list when no tree is supplied) are not cached at all rather
            # than retained strongly.
            cache.pop(key, None)
            return value
        cache[key] = (ref, value)
        return value

    def _get_enclosing_scopes(self, module_tree: ast.Module) -> Dict[int, List[ast.AST]]:
        """Map each function/lambda node id to its enclosing function/lambda ancestors."""
        cached = self._cache_get(self._module_enclosing_cache, module_tree)
        if cached is not None:
            return {
                node_id: [ancestor for ancestor in (ref() for ref in refs) if ancestor is not None]
                for node_id, refs in cached.items()
            }

        enclosing_map: Dict[int, List[Any]] = {}
        stack: List[Tuple[ast.AST, Tuple[ast.AST, ...]]] = [(module_tree, ())]
        while stack:
            node, ancestors = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                enclosing_map[id(node)] = [weakref.ref(ancestor) for ancestor in ancestors]
                child_ancestors = ancestors + (node,)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for def_child in (
                        list(node.decorator_list)
                        + list(node.args.defaults)
                        + [d for d in node.args.kw_defaults if d is not None]
                    ):
                        stack.append((def_child, ancestors))
                    for stmt in node.body:
                        stack.append((stmt, child_ancestors))
                else:
                    for def_child in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                        stack.append((def_child, ancestors))
                    stack.append((node.body, child_ancestors))
                continue
            for child in ast.iter_child_nodes(node):
                stack.append((child, ancestors))

        self._cache_put(self._module_enclosing_cache, module_tree, enclosing_map)
        return {
            node_id: [ancestor for ancestor in (ref() for ref in refs) if ancestor is not None]
            for node_id, refs in enclosing_map.items()
        }

    def _typing_imports(self, module_tree: Optional[ast.Module]) -> Set[str]:
        if module_tree is None:
            return set()
        cached = self._cache_get(self._typing_import_cache, module_tree)
        if cached is None:
            cached = self._cache_put(self._typing_import_cache, module_tree, _find_typing_imports(module_tree))
        return cached

    def get_comprehension_shadows(
        self,
        statements: List[ast.AST],
        tree: Optional[ast.AST] = None,
    ) -> Dict[int, Set[str]]:
        """Return cached map of node id -> comprehension-local target bindings."""
        owner = tree if tree is not None else statements
        cached = self._cache_get(self._comp_shadow_cache, owner)
        if cached is None:
            cached = self._cache_put(
                self._comp_shadow_cache, owner, _collect_comprehension_shadows(list(statements))
            )
        return cached

    def get_shadowed_names(
        self,
        statements: List[ast.stmt],
        tree: Optional[ast.AST] = None,
        module_tree: Optional[ast.Module] = None,
        target_node: Optional[ast.AST] = None,
    ) -> Set[str]:
        """Return cached names that may shadow built-ins in this scope, enclosing
        function/module scopes, or enclosing comprehensions at ``target_node``.
        """
        owner = tree if tree is not None else statements
        cached_scope = self._cache_get(self._scope_shadow_cache, owner)
        if cached_scope is not None:
            shadowed_names = set(cached_scope)
        else:
            shadowed_names = _collect_shadowed_names(tree, statements)
            self._cache_put(self._scope_shadow_cache, owner, set(shadowed_names))

        if module_tree is not None:
            cached_module = self._cache_get(self._module_shadow_cache, module_tree)
            if cached_module is None:
                cached_module = self._cache_put(
                    self._module_shadow_cache,
                    module_tree,
                    _collect_shadowed_names(module_tree, module_tree.body),
                )
            shadowed_names.update(cached_module)

            if tree is not None:
                for ancestor in self._get_enclosing_scopes(module_tree).get(id(tree), ()):
                    cached_ancestor = self._cache_get(self._scope_shadow_cache, ancestor)
                    if cached_ancestor is None:
                        anc_body, _ = _scope_body(ancestor)
                        cached_ancestor = self._cache_put(
                            self._scope_shadow_cache,
                            ancestor,
                            _collect_shadowed_names(ancestor, anc_body),
                        )
                    shadowed_names.update(cached_ancestor)

        if target_node is not None:
            comp_shadows = self.get_comprehension_shadows(statements, tree=tree)
            shadowed_names.update(comp_shadows.get(id(target_node), ()))

        return shadowed_names

    def analyze(
        self, tree: ast.AST, eager_annotations: Optional[bool] = None,
        module_tree: Optional[ast.Module] = None, container_calls: Optional[Dict[int, str]] = None,
        fixed_async_sources: Collection[ast.expr] = (),
    ) -> OperationReport:
        """Report for one lexical execution scope.

        ``tree`` is a module (its top-level code) or a function (its own
        body). Execution follows ``iter_execution_nodes``: nested function
        bodies are deferred (charged to callers through the call graph),
        definition-time expressions, eagerly evaluated annotations and class
        bodies run here, and lambda bodies run here only when invoked in a
        recognised way. ``eager_annotations`` defaults to the semantics of
        ``tree`` when it is a module, otherwise to eager evaluation; callers
        analysing a function pass the value for its module.
        """
        if eager_annotations is None:
            eager_annotations = annotations_evaluated_eagerly(tree)
        report = OperationReport()
        body, kind = _scope_body(tree)
        walk = partial(iter_execution_nodes, scope=kind, eager_annotations=eager_annotations)
        shadowed_names = self.get_shadowed_names(body, tree=tree, module_tree=module_tree)
        comp_shadows = self.get_comprehension_shadows(body, tree=tree)
        self._inspect_allocations(body, report, walk, shadowed_names=shadowed_names,
                                  comp_shadows=comp_shadows, fixed_async_sources=fixed_async_sources)
        self._inspect_calls_and_operations(body, report, walk, tree, module_tree, shadowed_names=shadowed_names, comp_shadows=comp_shadows, container_calls=container_calls)
        self._record_deferred_callbacks(body, report, kind, eager_annotations)
        return report

    def _callback_work(self, lam: ast.Lambda, eager_annotations: bool) -> Tuple[List[str], List[str]]:
        """Cost-relevant work in a lambda body: (operations, called names)."""
        inner = self.analyze(lam, eager_annotations=eager_annotations)
        operations = sorted({op["name"] for op in inner.operations})
        operations += [a["type"] for a in inner.detected_allocations]
        if any(isinstance(n, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp))
               for n in iter_execution_nodes([lam.body])):
            operations.append("comprehension")
        operations += [f"deferred lambda ({c['line']})" for c in inner.deferred_callbacks]
        calls = []
        for n in iter_execution_nodes([lam.body]):
            if isinstance(n, ast.Call):
                if isinstance(n.func, ast.Name):
                    calls.append(n.func.id)
                elif isinstance(n.func, ast.Attribute):
                    calls.append(n.func.attr)
                else:
                    calls.append("<dynamic>")
        return list(dict.fromkeys(operations)), list(dict.fromkeys(calls))

    def _record_deferred_callbacks(self, body, report: OperationReport, kind: str, eager_annotations: bool):
        """Reports deferred lambdas and repeatedly invoked key= callbacks."""
        deferred: List[ast.Lambda] = []
        repeated: List[Tuple[ast.Lambda, str]] = []
        for node in iter_execution_nodes(body, scope=kind, eager_annotations=eager_annotations,
                                         deferred_lambdas=deferred):
            if isinstance(node, ast.Call):
                func = node.func
                invoked_by = None
                if isinstance(func, ast.Name) and func.id in IMMEDIATE_KEY_CALLBACK_FUNCTIONS:
                    invoked_by = func.id
                elif isinstance(func, ast.Attribute) and func.attr in IMMEDIATE_KEY_CALLBACK_METHODS:
                    invoked_by = func.attr
                if invoked_by:
                    repeated.extend((kw.value, invoked_by) for kw in node.keywords
                                    if kw.arg == "key" and isinstance(kw.value, ast.Lambda))
        for lam in deferred:
            operations, calls = self._callback_work(lam, eager_annotations)
            if operations or calls:
                report.deferred_callbacks.append({
                    "line": getattr(lam, "lineno", 0),
                    "operations": operations,
                    "calls": calls,
                    # The lambda itself, so cost composition can judge a call
                    # in the body from the object it is applied to: the names
                    # in ``calls`` cannot express a receiver (issue #125).
                    "node": lam,
                })
        for lam, invoked_by in repeated:
            operations, calls = self._callback_work(lam, eager_annotations)
            if operations or calls:
                report.repeated_callbacks.append({
                    "line": getattr(lam, "lineno", 0),
                    "invoked_by": invoked_by,
                    "operations": operations,
                    "calls": calls,
                    "node": lam,
                })

    def analyze_all_scopes(self, tree: ast.AST, container_calls: Optional[Dict[int, str]] = None) -> OperationReport:
        """File-wide diagnostics: every scope analysed separately, then merged.

        Used for whole-file optimization suggestions. Each scope (the module
        and every function or method, at any nesting depth) is reported once,
        in module-then-``ast.walk`` order.
        """
        scopes: List[ast.AST] = [tree] if isinstance(tree, ast.Module) else []
        scopes.extend(n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)))
        merged = OperationReport()
        rank = {"O(1)": 0, "O(n)": 1, "O(n²)": 2}
        eager = annotations_evaluated_eagerly(tree) if isinstance(tree, ast.Module) else None
        module_tree = tree if isinstance(tree, ast.Module) else None
        for scope in scopes:
            part = self.analyze(scope, eager_annotations=eager, module_tree=module_tree, container_calls=container_calls)
            merged.has_linear_search = merged.has_linear_search or part.has_linear_search
            merged.operations.extend(part.operations)
            merged.unresolved_slices.extend(part.unresolved_slices)
            merged.string_concat_in_loops.extend(part.string_concat_in_loops)
            merged.unresolved_loop_accumulators.extend(part.unresolved_loop_accumulators)
            merged.sized_operations.extend(part.sized_operations)
            merged.deferred_callbacks.extend(part.deferred_callbacks)
            merged.repeated_callbacks.extend(part.repeated_callbacks)
            merged.detected_allocations.extend(part.detected_allocations)
            merged.allocation_bounds.update(part.allocation_bounds)
            merged.space_reasoning.extend(part.space_reasoning)
            merged.optimization_hints.extend(part.optimization_hints)
            for flag in ("has_sorting", "has_linear_search_in_loop", "has_quadratic_insert",
                         "has_repeated_sort_in_loop", "has_string_concat_in_loop", "has_list_copy",
                         "has_slice_in_loop", "has_copy_in_loop"):
                if getattr(part, flag):
                    setattr(merged, flag, True)
            if rank.get(part.space_complexity_from_allocations, 0) > rank.get(merged.space_complexity_from_allocations, 0):
                merged.space_complexity_from_allocations = part.space_complexity_from_allocations
        return merged

    def _inspect_allocations(
        self,
        body: List[ast.AST],
        report: OperationReport,
        walk: Walker = iter_execution_nodes,
        shadowed_names: Optional[Set[str]] = None,
        comp_shadows: Optional[Dict[int, Set[str]]] = None,
        fixed_async_sources: Collection[ast.expr] = (),
    ):
        """Detects data structure creations like [0]*n, [[0]*n for _ in range(n)] and set/dict comprehensions."""
        shadowed = shadowed_names or set()
        comp_shadow_map = comp_shadows if comp_shadows is not None else _collect_comprehension_shadows(body)
        for node in walk(body):
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)):
                # For a dict comprehension both key and value can allocate
                # per-entry; for list/set comprehensions it is the element.
                if isinstance(node, ast.DictComp):
                    key_shadowed = shadowed | comp_shadow_map.get(id(node.key), set())
                    val_shadowed = shadowed | comp_shadow_map.get(id(node.value), set())
                    has_dynamic_inner = (
                        _has_dynamic_inner_allocation(node.key, key_shadowed)
                        or _has_dynamic_inner_allocation(node.value, val_shadowed)
                    )
                    element_is_constant = (
                        _is_proven_constant_element(node.key, key_shadowed)
                        and _is_proven_constant_element(node.value, val_shadowed)
                    )
                else:
                    elt_shadowed = shadowed | comp_shadow_map.get(id(node.elt), set())
                    has_dynamic_inner = _has_dynamic_inner_allocation(node.elt, elt_shadowed)
                    element_is_constant = _is_proven_constant_element(node.elt, elt_shadowed)
                # The element test alone is not enough: a comprehension
                # that runs a fixed number of times allocates at most a
                # constant multiple of the per-iteration size, so
                # [[0] * n for _ in range(10)] is O(n) space, while
                # [[0] * n for _ in range(n)] stays O(n²). Every
                # generator must iterate a provably constant-sized
                # collection for the cap to apply; a single
                # input-dependent generator keeps the matrix.
                all_generators_constant = all(
                    gen.iter in fixed_async_sources
                    or _is_constant_sized_iter(gen.iter, shadowed | comp_shadow_map.get(id(gen.iter), set()))
                    for gen in node.generators
                )
                is_matrix = has_dynamic_inner and not all_generators_constant
                report.allocation_bounds[node] = (
                    "O(n²)" if is_matrix
                    else "O(1)" if all_generators_constant and element_is_constant
                    else "O(n)"
                )

                if is_matrix:
                    report.detected_allocations.append({
                        "type": "2D Matrix / Grid",
                        "complexity": "O(n²)",
                        "line": getattr(node, "lineno", 0),
                        "snippet": "Nested list comprehension / matrix allocation"
                    })
                    report.space_complexity_from_allocations = "O(n²)"
                    report.space_reasoning.append(
                        "Allocates a 2D matrix / nested list proportional to n × n, requiring O(n²) auxiliary space."
                    )
                else:
                    if report.space_complexity_from_allocations != "O(n²)":
                        if isinstance(node, ast.SetComp):
                            comp_kind = "Set"
                        elif isinstance(node, ast.DictComp):
                            comp_kind = "Dict"
                        else:
                            comp_kind = "List"
                        if all_generators_constant and element_is_constant:
                            # Every generator iterates a provably
                            # fixed-size source and each element is proven
                            # constant-sized, so the whole collection is
                            # O(1) auxiliary space: record it as such
                            # without raising the allocation bound (a
                            # larger allocation elsewhere still wins).
                            # A fixed number of input-sized or unproven
                            # elements stays O(n) below, as does an
                            # unprovable generator size.
                            report.detected_allocations.append({
                                "type": f"1D {comp_kind} Comprehension",
                                "complexity": "O(1)",
                                "line": getattr(node, "lineno", 0),
                                "snippet": f"{comp_kind} comprehension allocation"
                            })
                            report.space_reasoning.append(
                                f"{comp_kind} comprehension iterates only fixed-size sources, "
                                "so it creates a constant-sized collection requiring O(1) auxiliary space."
                            )
                        else:
                            report.detected_allocations.append({
                                "type": f"1D {comp_kind} Comprehension",
                                "complexity": "O(n)",
                                "line": getattr(node, "lineno", 0),
                                "snippet": f"{comp_kind} comprehension allocation"
                            })
                            report.space_complexity_from_allocations = "O(n)"
                            report.space_reasoning.append(
                                f"{comp_kind} comprehension creates a new collection sized proportionally to input, requiring O(n) auxiliary space."
                            )

            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
                is_list_mult = False
                var_operand = "n"

                # Only a non-empty literal grows with the multiplier: [] * n is
                # always [], while [[]] * n holds n references to one shared list.
                if _is_nonempty_list_literal(node.left) and isinstance(node.right, (ast.Name, ast.Call)):
                    is_list_mult = True
                    var_operand = ast.unparse(node.right) if hasattr(ast, "unparse") else "n"
                elif _is_nonempty_list_literal(node.right) and isinstance(node.left, (ast.Name, ast.Call)):
                    is_list_mult = True
                    var_operand = ast.unparse(node.left) if hasattr(ast, "unparse") else "n"

                if is_list_mult:
                    report.allocation_bounds[node] = "O(n)"
                if is_list_mult and report.space_complexity_from_allocations != "O(n²)":
                    report.detected_allocations.append({
                        "type": "Linear Array Allocation",
                        "complexity": "O(n)",
                        "line": getattr(node, "lineno", 0),
                        "snippet": f"[...] * {var_operand}"
                    })
                    report.space_complexity_from_allocations = "O(n)"
                    report.space_reasoning.append(
                        f"List multiplication '[...] * {var_operand}' allocates an array proportional to {var_operand}, requiring O(n) auxiliary space."
                    )

    def _inspect_calls_and_operations(
        self,
        body: List[ast.AST],
        report: OperationReport,
        walk: Walker = iter_execution_nodes,
        scope_node: Optional[ast.AST] = None,
        module_tree: Optional[ast.Module] = None,
        shadowed_names: Optional[Set[str]] = None,
        container_calls: Optional[Dict[int, str]] = None,
        comp_shadows: Optional[Dict[int, Set[str]]] = None,
    ):
        # 1. Identify all nodes located inside loops of this scope and their depth.
        nodes = list(walk(body))
        parents: Dict[int, ast.AST] = {}
        for parent in nodes:
            for child in ast.iter_child_nodes(parent):
                parents[id(child)] = parent
        loop_depths: Dict[int, int] = {}
        for node in nodes:
            if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                loop_targets: List[ast.AST] = list(node.body)
                if isinstance(node, ast.While):
                    loop_targets.append(node.test)
                for target in loop_targets:
                    for descendant in walk([target]):
                        depth = 0
                        current: Optional[ast.AST] = descendant
                        while current is not None:
                            if isinstance(current, (ast.For, ast.AsyncFor, ast.While)):
                                depth += 1
                            current = parents.get(id(current))
                        loop_depths[id(descendant)] = max(
                            loop_depths.get(id(descendant), 0), max(1, depth)
                        )

        # 2. Local type inference over this scope's own statements only
        self._analyze_scope_operations(body, loop_depths, report, walk, scope_node, module_tree, shadowed_names=shadowed_names, comp_shadows=comp_shadows, container_calls=container_calls)

        # 3. Loops that repeat each operand-sized operation
        # Assignments that give a name a value not built from the name itself.
        resets: Dict[str, List[Any]] = {
            operation.accumulator: [] for operation in report.sized_operations if operation.accumulator is not None
        }
        for node in nodes if resets else ():
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                targets = [name for name in bound_names(node) if name in resets]
                read = {child.id for child in ast.walk(node.value) if isinstance(child, ast.Name)} if targets else set()
                for name in targets:
                    if name not in read:
                        resets[name].append(node)
        for operation in report.sized_operations:
            operation.enclosing = _enclosing_iterations(operation.node, parents)
            operation.is_comprehension_element = _is_comprehension_element(operation.node, parents)
            if operation.accumulator is not None:
                operation.growing_loops, operation.starts_fixed = _accumulator_growth(
                    operation, resets[operation.accumulator], parents
                )

    def _analyze_scope_operations(
        self,
        statements: List[ast.stmt],
        loop_nodes: Dict[int, int],
        report: OperationReport,
        walk: Walker = iter_execution_nodes,
        tree: Optional[ast.AST] = None,
        module_tree: Optional[ast.Module] = None,
        shadowed_names: Optional[Set[str]] = None,
        comp_shadows: Optional[Dict[int, Set[str]]] = None,
        container_calls: Optional[Dict[int, str]] = None,
    ):
        if shadowed_names is None:
            shadowed_names = self.get_shadowed_names(statements, tree=tree, module_tree=module_tree)
        comp_shadow_map = comp_shadows if comp_shadows is not None else _collect_comprehension_shadows(list(statements))

        # Names bound by a form the environment below does not track (tuple
        # unpacking, ``with``/``except``/``match`` bindings, imports, nested
        # ``def``/``class`` names, walrus targets, ``del``, ``global`` /
        # ``nonlocal``). A slice receiver mentioning such a name cannot
        # borrow type evidence recorded for a different binding of it, so it
        # stays unproven however the tracked assignments read (issue #181).
        untracked_bound_names: Set[str] = set()

        def collect_untracked(node: ast.AST):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                untracked_bound_names.add(node.name)
                # Definition-time expressions run in this scope; the body
                # is a separate scope whose bindings do not leak out here.
                for expr in list(node.decorator_list) + list(getattr(node, "bases", [])):
                    collect_untracked(expr)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for expr in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                        collect_untracked(expr)
                return
            if isinstance(node, ast.Lambda):
                for expr in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                    collect_untracked(expr)
                return
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    # Only unpacking targets bind names here; a subscript
                    # or attribute target mutates an object, it does not
                    # rebind the name it is reached through.
                    if isinstance(target, (ast.Tuple, ast.List)):
                        untracked_bound_names.update(_collect_target_names(target))
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, (ast.Tuple, ast.List)):
                    untracked_bound_names.update(_collect_target_names(node.target))
            elif isinstance(node, ast.NamedExpr):
                untracked_bound_names.update(_collect_target_names(node.target))
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if isinstance(item.optional_vars, (ast.Name, ast.Tuple, ast.List)):
                        untracked_bound_names.update(_collect_target_names(item.optional_vars))
            elif isinstance(node, ast.ExceptHandler):
                if node.name:
                    untracked_bound_names.add(node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    untracked_bound_names.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                untracked_bound_names.update(node.names)
            elif isinstance(node, ast.Delete):
                for target in node.targets:
                    if isinstance(target, (ast.Name, ast.Tuple, ast.List)):
                        untracked_bound_names.update(_collect_target_names(target))
            elif hasattr(ast, "Match") and isinstance(node, ast.Match):
                for case in node.cases:
                    _collect_pattern_names(case.pattern, untracked_bound_names)
            for child in ast.iter_child_nodes(node):
                collect_untracked(child)

        for stmt in statements:
            collect_untracked(stmt)

        # Lambda bodies that run in this scope (immediately invoked or a
        # ``key=`` callback) bind their parameters over the enclosing
        # environment, so a slice receiver naming a lambda parameter
        # cannot borrow the enclosing binding's type evidence either.
        lambda_shadow_map: Dict[int, Set[str]] = {}

        def collect_lambda_shadows(node: ast.AST, active: FrozenSet[str]):
            if active:
                lambda_shadow_map[id(node)] = set(active)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for expr in (
                    list(node.decorator_list)
                    + list(node.args.defaults)
                    + [d for d in node.args.kw_defaults if d is not None]
                ):
                    collect_lambda_shadows(expr, active)
                return
            if isinstance(node, ast.ClassDef):
                for expr in list(node.decorator_list) + list(node.bases) + [kw.value for kw in node.keywords]:
                    collect_lambda_shadows(expr, active)
                for stmt in node.body:
                    collect_lambda_shadows(stmt, active)
                return
            if isinstance(node, ast.Lambda):
                for expr in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                    collect_lambda_shadows(expr, active)
                params = {
                    argument.arg
                    for argument in (
                        list(node.args.posonlyargs)
                        + list(node.args.args)
                        + list(node.args.kwonlyargs)
                    )
                }
                if node.args.vararg is not None:
                    params.add(node.args.vararg.arg)
                if node.args.kwarg is not None:
                    params.add(node.args.kwarg.arg)
                collect_lambda_shadows(node.body, frozenset(active | params))
                return
            for child in ast.iter_child_nodes(node):
                collect_lambda_shadows(child, active)

        for stmt in statements:
            collect_lambda_shadows(stmt, frozenset())

        def declared_type(annotation: Optional[ast.AST]) -> str:
            """Annotation evidence, withdrawn when the built-in name is rebound.

            A custom class annotation (``view: View``) is recorded under the
            class name: it is not built-in slice evidence, but it is the
            receiver evidence cost composition needs to resolve a custom
            ``__getitem__`` statically (issue #181). Whether that name
            really identifies one class in this source is verified there,
            where the function index is available.
            """
            ann_type = LocalTypeInference.infer_annotation_type(annotation, shadowed_names)
            if (ann_type in BUILTIN_SLICE_RECEIVER_TYPES or ann_type in BUILTIN_ZERO_COPY_VIEW_TYPES) and ann_type in shadowed_names:
                return "unknown"
            if ann_type != "unknown":
                return ann_type
            declared = _declared_class_name(annotation)
            # A rebound built-in name (``container: set`` with ``set``
            # shadowed) is not custom-class evidence either: recording it
            # as the class "set" would let membership price it as a set.
            if declared in shadowed_names and declared in (
                "str", "int", "float", "bool", "list", "dict", "set", "tuple", "bytes", "bytearray", "memoryview",
            ):
                return "unknown"
            return declared or "unknown"

        def constructed_class_name(node: Optional[ast.AST]) -> Optional[str]:
            """Class name when ``node`` constructs it directly (``View(...)``).

            A constructor call on a name that is not a known built-in type
            is exact receiver evidence: the object is an instance of that
            class, not merely annotated as one. A locally rebound name
            (untracked binding) is excluded; whether the name identifies a
            single class defined in this source -- and is not rebound at
            module level -- is verified in cost composition, where the
            function index is available.
            """
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id not in untracked_bound_names
                and node.func.id
                not in (
                    "list", "str", "tuple", "bytes", "dict", "set", "frozenset",
                    "int", "float", "bool", "bytearray", "memoryview",
                )
            ):
                return node.func.id
            return None

        def value_type(node: Optional[ast.AST], env_map: Dict[str, str]) -> str:
            """Local type evidence for an assigned value.

            Constructed custom-class instances are encoded ``Name()`` so
            exact evidence survives aliasing and environment merges
            distinctly from annotation evidence (plain ``Name``).
            """
            constructed = constructed_class_name(node)
            if constructed is not None:
                return f"{constructed}()"
            return LocalTypeInference.infer_expr_type(node, env_map, shadowed_names)

        # Seed the environment from the scope's own parameters: an annotated
        # parameter carries the same declared-type evidence as an annotated
        # assignment, ``*args`` is always a tuple and ``**kwargs`` a dict.
        # Unannotated parameters start unproven.
        env: Dict[str, str] = {}
        if isinstance(tree, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            arguments = tree.args
            for argument in list(arguments.posonlyargs) + list(arguments.args) + list(arguments.kwonlyargs):
                env[argument.arg] = declared_type(argument.annotation)
            if arguments.vararg is not None:
                env[arguments.vararg.arg] = "tuple"
            if arguments.kwarg is not None:
                env[arguments.kwarg.arg] = "dict"

        def proven_slice_receiver_type(node: ast.AST, env_map: Dict[str, str], comp_shadowed: Set[str]) -> Optional[str]:
            """The proven built-in type of a slice receiver, or None.

            Evidence comes only from the local type environment, literals
            and unrebound built-in constructors. A receiver mentioning a
            comprehension target or an untracked binding of the same name
            is a different object from the one the environment describes.
            """
            for child in ast.walk(node):
                if isinstance(child, ast.Name) and (
                    child.id in comp_shadowed or child.id in untracked_bound_names
                ):
                    return None
            receiver_type = LocalTypeInference.infer_expr_type(
                node, env_map, shadowed_names | comp_shadowed
            )
            if receiver_type in BUILTIN_ZERO_COPY_VIEW_TYPES:
                return receiver_type
            if receiver_type in BUILTIN_SLICE_RECEIVER_TYPES:
                if receiver_type in BUFFER_COPY_TYPES and module_tree is not None and isinstance(node, ast.Name):
                    # Conservatively reject annotated bytes/bytearray if a visible subclass exists in module_tree
                    has_sub = any(
                        isinstance(n, ast.ClassDef) and any(
                            (isinstance(b, ast.Name) and b.id == receiver_type)
                            or (isinstance(b, ast.Attribute) and b.attr == receiver_type)
                            for b in n.bases
                        )
                        for n in ast.walk(module_tree)
                    )
                    if has_sub and _is_scope_parameter(tree, node.id):
                        return None
                return receiver_type
            return None

        def split_repetition(
            node: ast.BinOp, env_map: Dict[str, str], shadowed: Set[str]
        ) -> Tuple[ast.expr, ast.expr]:
            """``(sequence, count)`` of ``seq * count`` or ``count * seq``."""
            left_type = LocalTypeInference.infer_expr_type(node.left, env_map, shadowed_names | shadowed)
            if left_type in BUILTIN_SLICE_RECEIVER_TYPES:
                return node.left, node.right
            return node.right, node.left

        def sequence_operator_type(node: ast.BinOp, env_map: Dict[str, str], shadowed: Set[str]) -> Optional[str]:
            """Built-in sequence type of ``a + b`` / ``a * k`` when it copies input-sized data."""
            if not isinstance(node.op, (ast.Add, ast.Mult)):
                return None
            for child in ast.walk(node):
                if isinstance(child, ast.Name) and (child.id in shadowed or child.id in untracked_bound_names):
                    return None
            result_type = LocalTypeInference.infer_expr_type(node, env_map, shadowed_names | shadowed)
            if result_type not in SEQUENCE_COPY_TYPES:
                return None
            if _classify_iterable_size(node, shadowed_names | shadowed) == "constant":
                return None
            if isinstance(node.op, ast.Mult):
                # ``[0] * n`` is already an allocation; ``[1, 2] * 3`` and
                # ``"ab" * 2`` copy a fixed amount of data.
                if _is_nonempty_list_literal(node.left) or _is_nonempty_list_literal(node.right):
                    return None
                seq, count = split_repetition(node, env_map, shadowed)
                if _is_empty_sequence_literal(seq):
                    return None  # [] * n, () * n and "" * n are always empty
                if _is_static_sequence_literal(seq) and _constant_int_value(count) is not None:
                    return None
                return result_type
            left, right = node.left, node.right
            if _is_static_sequence_literal(left) and _is_static_sequence_literal(right):
                return None
            return result_type

        # An input that is never rebound keeps one size for the whole scope.
        # ``s |= u`` updates the same object, so ``s`` is still the input.
        parameters: Set[str] = {name for name in env if _is_scope_parameter(tree, name)} - untracked_bound_names - {
            target.id
            for stmt in statements
            for child in walk([stmt])
            if not isinstance(child, ast.AugAssign)
            for target in ast.iter_child_nodes(child)
            if isinstance(target, ast.Name) and isinstance(target.ctx, (ast.Store, ast.Del))
        }
        bindings = _ScopeBindings(tree)
        sizer = OperandSizer(
            parameters=parameters,
            shadowed_names=shadowed_names,
            is_constant_sized=lambda operand: (
                _is_constant_sized_iter(operand, shadowed_names)
                or is_constant_sized_materializing_call(operand, shadowed_names)
            ),
            is_fixed_size_local=bindings.is_fixed_size,
            local_value=bindings.single_value,
            scalar_parameters=frozenset(name for name in parameters if env[name] in ("int", "float", "bool")),
        )

        # An import binds ``List``, but it still names the built-in type.
        operand_shadows = shadowed_names - self._typing_imports(module_tree)
        name_evidence: Dict[Tuple[str, str], Optional[str]] = {}

        def evidence_for_name(name: str, env_map: Dict[str, str]) -> Optional[str]:
            key = (name, env_map.get(name, "unknown"))
            if name not in bindings.annotated:
                return key[1] if key[1] in COPYABLE_BUILTIN_CONTAINERS else None
            if key not in name_evidence:
                kind, _ = builtin_container_evidence(
                    ast.Name(id=name, ctx=ast.Load()), env_map, tree, operand_shadows
                )
                name_evidence[key] = kind or _in_place_container_evidence(tree, name, env_map, operand_shadows)
            return name_evidence[key]

        def operand_evidence(operand: ast.AST, env_map: Dict[str, str], hidden: Set[str]) -> Optional[str]:
            """Built-in container type of an operand, or None when unproven."""
            if isinstance(operand, ast.Name):
                if operand.id in hidden or operand.id in untracked_bound_names:
                    return None
                return evidence_for_name(operand.id, env_map)
            if isinstance(operand, ast.BinOp) and type(operand.op) in SET_OPERATORS:
                sides = (operand.left, operand.right)
                return "set" if all(operand_evidence(side, env_map, hidden) == "set" for side in sides) else None
            for name in ast.walk(operand):
                if isinstance(name, ast.Name) and (name.id in hidden or name.id in untracked_bound_names):
                    return None
            return builtin_container_evidence(operand, env_map, tree, operand_shadows | hidden)[0]

        def append_sized_operation(
            child: Any, kind: str, time: Any, space: Any, description: str,
            is_tight: bool, operands: Tuple[Any, ...], name: Optional[str],
        ) -> None:
            operation = SizedOperation(
                kind=kind,
                node=child,
                line=getattr(child, "lineno", 0),
                column=getattr(child, "col_offset", 0) + 1,
                time=time,
                space=space,
                description=description,
                operands=operands,
                is_tight=is_tight,
                accumulator=name if name is not None and _reads_accumulator(child, name) else None,
            )
            report.sized_operations.append(operation)
            loop_depth = loop_nodes.get(id(child), 0)
            report.operations.append({
                "name": kind,
                "cost": "O(n)",  # replaced by the composed bound
                "line": operation.line,
                "column": operation.column,
                "in_loop": loop_depth > 0,
                "loop_depth": loop_depth,
                "basis": description,
                "sized_operation": operation,
            })

        def record_sized_operation(child: ast.AST, env_map: Dict[str, str], assigned: Dict[int, str]):
            """Record unpacking, set operators and list equality (issue #346)."""
            hidden = comp_shadow_map.get(id(child), set()) | lambda_shadow_map.get(id(child), set())
            size = partial(sizer.size, hidden=hidden)
            found: List[Tuple[str, Any, Any, str, bool, Tuple[Any, ...]]] = []
            if isinstance(child, (ast.List, ast.Tuple, ast.Set)) and isinstance(getattr(child, "ctx", ast.Load()), ast.Load):
                # The size also tells whether any entry is starred at all.
                copied = sizer.unpacked_size(child, hidden)
                found.append((UNPACKING, copied, copied, "copies every unpacked element into a new container", True,
                              copied.parts if copied.kind == "sum" else (copied,)))
            elif isinstance(child, (ast.BinOp, ast.AugAssign)) and type(child.op) in SET_OPERATORS:
                in_place = isinstance(child, ast.AugAssign)
                left, right = (child.target, child.value) if in_place else (child.left, child.right)
                if all(operand_evidence(operand, env_map, hidden) == "set" for operand in (left, right)):
                    time, space = operator_costs(child.op, size(left), size(right), in_place)
                    symbol = SET_OPERATORS[type(child.op)] + ("=" if in_place else "")
                    found.append((SET_OPERATOR, time, space, f"set '{symbol}' walks its operands", True,
                                  (size(left), size(right))))
            elif isinstance(child, ast.Compare):
                operands = [child.left, *child.comparators]
                for op, left, right in zip(child.ops, operands, operands[1:]):
                    if isinstance(op, (ast.Eq, ast.NotEq)) and all(
                        operand_evidence(operand, env_map, hidden) == "list" for operand in (left, right)
                    ):
                        time = combine("min", (size(left), size(right)))
                        found.append((LIST_EQUALITY, time, CONSTANT_SIZE,
                                      "list equality compares elements until they differ", False,
                                      (size(left), size(right))))
            for kind, time, space, description, is_tight, operands in found:
                if time == CONSTANT_SIZE and space == CONSTANT_SIZE:
                    continue
                append_sized_operation(child, kind, time, space, description, is_tight, operands,
                                       assigned.get(id(child)))

        def record_sequence_operator(
            node: Any, what: str, env_map: Dict[str, str], name: Optional[str] = None
        ) -> None:
            """Price a slice, ``a + b``, ``a * k`` or ``a += b`` by operand size (issue #342)."""
            hidden = comp_shadow_map.get(id(node), set()) | lambda_shadow_map.get(id(node), set())
            if isinstance(node, ast.Subscript):
                time = space = sizer.size(node, hidden)
                operands: Tuple[Any, ...] = (time,)
            elif isinstance(node, ast.AugAssign):
                # The list grows in place, so only the added elements are copied.
                left, right = sizer.size(node.target, hidden), sizer.size(node.value, hidden)
                time, space = right, CONSTANT_SIZE
                operands = (left, right) if left.kind == "parameter" else (right,)
            elif isinstance(node.op, ast.Mult):
                sequence, count = split_repetition(node, env_map, hidden)
                left, right = sizer.size(sequence, hidden), sizer.repetition_count(count, hidden)
                time = space = combine("product", (left, right))
                operands = (left, right)
            else:
                left, right = sizer.size(node.left, hidden), sizer.size(node.right, hidden)
                time = space = combine("sum", (left, right))
                operands = (left, right)
            if time == CONSTANT_SIZE:
                return
            append_sized_operation(
                node, SEQUENCE_OPERATOR, time, space, f"{what} copies its operands' elements", True, operands, name
            )

        def inspect_node_operations(node: ast.AST, env_map: Dict[str, str]):
            # Nested def/class bodies are deferred: only their definition-time
            # expressions (decorators, defaults, bases) run in this scope.
            # Sequence copies inside lambdas and comprehensions are left to
            # the existing deferred/comprehension models (issue #342).
            nested_ids = {
                id(inner)
                for outer in ast.walk(node)
                if isinstance(outer, (ast.Lambda, ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp))
                for inner in ast.walk(outer)
                if inner is not outer
            }

            assigned: Dict[int, str] = {}
            subscript_indexes: Set[int] = set()
            for child in walk([node]):
                if isinstance(child, ast.Assign) and len(child.targets) == 1 and isinstance(child.targets[0], ast.Name):
                    assigned[id(child.value)] = child.targets[0].id
                elif isinstance(child, ast.Subscript):
                    # ``tuple[*Ts]`` is a type expression, not a container copy.
                    subscript_indexes.add(id(child.slice))
                if id(child) not in subscript_indexes:
                    record_sized_operation(child, env_map, assigned)
                loop_depth = loop_nodes.get(id(child), 0)
                in_loop = loop_depth > 0
                lineno = getattr(child, "lineno", 0)
                column = getattr(child, "col_offset", 0) + 1

                # Concatenation / repetition of a proven built-in sequence
                # builds a new sequence (issue #342).
                if isinstance(child, ast.BinOp) and id(child) not in nested_ids:
                    seq_type = sequence_operator_type(
                        child,
                        env_map,
                        comp_shadow_map.get(id(child), set()) | lambda_shadow_map.get(id(child), set()),
                    )
                    if seq_type is not None:
                        op_word = "concatenation" if isinstance(child.op, ast.Add) else "repetition"
                        record_sequence_operator(
                            child, f"{seq_type} {op_word}", env_map, assigned.get(id(child))
                        )

                # Slicing detection: lst[1:], s[:k]. The built-in O(k)
                # copy model applies only to a receiver established as a
                # built-in list/str/tuple/bytes (issue #181). A custom or
                # unknown receiver may dispatch to a user-defined
                # ``__getitem__``, so it is recorded as unresolved instead
                # of silently receiving built-in semantics, and it never
                # sets ``has_slice_in_loop`` for the loop composer.
                if isinstance(child, ast.Subscript) and isinstance(child.slice, ast.Slice):
                    receiver_type = proven_slice_receiver_type(
                        child.value,
                        env_map,
                        comp_shadow_map.get(id(child), set())
                        | lambda_shadow_map.get(id(child), set()),
                    )
                    if receiver_type == "memoryview":
                        report.operations.append({
                            "name": "memoryview_slice",
                            "target": "memoryview.__getitem__",
                            "cost": "O(1)",
                            "line": lineno,
                            "column": column,
                            "in_loop": in_loop,
                            "loop_depth": loop_depth,
                            "basis": (
                                "Zero-copy view slice on proven built-in memoryview: creates a new "
                                "memoryview header in O(1) time and O(1) auxiliary allocation while "
                                "retaining a reference to the underlying source buffer (exporter is not freed)."
                            ),
                            "receiver_type": "memoryview",
                        })
                    elif receiver_type is not None:
                        slice_basis = (
                            f"Copying buffer slice on proven built-in {receiver_type}: allocates a new {receiver_type} object and copies up to k bytes."
                            if receiver_type in BUFFER_COPY_TYPES
                            else "Slice syntax on a subscript; built-in sequence slicing is modeled as copying up to k elements."
                        )
                        report.operations.append({
                            "name": "slice",
                            "cost": "O(k)",
                            "line": lineno,
                            "column": column,
                            "in_loop": in_loop,
                            "loop_depth": loop_depth,
                            "basis": slice_basis,
                            "receiver_type": receiver_type,
                        })
                        if in_loop:
                            report.has_slice_in_loop = True
                            if receiver_type in BUFFER_COPY_TYPES and not _is_constant_bounded_slice(child.slice):
                                _record_copy_allocation(report, f"{receiver_type} slice", lineno)
                        elif (id(child) not in nested_ids
                              and (receiver_type in SEQUENCE_COPY_TYPES or receiver_type in BUFFER_COPY_TYPES)
                              and not _is_constant_bounded_slice(child.slice)
                              and _classify_iterable_size(child, shadowed_names) != "constant"):
                            record_sequence_operator(child, f"{receiver_type} slice", env_map)
                    else:
                        # Custom receiver evidence for cost composition: a
                        # name whose environment entry is a custom class
                        # (annotation evidence, or exact ``Name()``
                        # constructed evidence), or a direct constructor
                        # call. Comprehension/lambda targets and untracked
                        # bindings shadow the environment, as for built-in
                        # evidence. The operation inventory itself does not
                        # price the custom ``__getitem__``; composition
                        # resolves it against the function index or leaves
                        # the slice unresolved.
                        receiver_class: Optional[str] = None
                        receiver_exact = False
                        shadowed_here = (
                            comp_shadow_map.get(id(child), set())
                            | lambda_shadow_map.get(id(child), set())
                        )
                        receiver_node = child.value
                        if isinstance(receiver_node, ast.Name) and (
                            receiver_node.id not in shadowed_here
                            and receiver_node.id not in untracked_bound_names
                        ):
                            env_type = env_map.get(receiver_node.id, "unknown")
                            if env_type.endswith("()"):
                                receiver_class = env_type[:-2]
                                receiver_exact = True
                            elif env_type not in (
                                "unknown", "list", "str", "tuple", "bytes",
                                "dict", "set", "int", "float", "bool",
                            ):
                                receiver_class = env_type
                        elif isinstance(receiver_node, ast.Call):
                            receiver_class = constructed_class_name(receiver_node)
                            receiver_exact = receiver_class is not None
                        reason = (
                            f"slice on line {lineno} has no established built-in "
                            "list/str/tuple/bytes receiver, so its cost is unresolved "
                            "instead of the built-in O(k) slice model"
                        )
                        report.operations.append({
                            "name": "slice",
                            "cost": "Unknown",
                            "line": lineno,
                            "column": column,
                            "in_loop": in_loop,
                            "loop_depth": loop_depth,
                            "receiver_class": receiver_class,
                        })
                        report.unresolved_slices.append({
                            "line": lineno,
                            "col_offset": getattr(child, "col_offset", 0),
                            "in_loop": in_loop,
                            "reason": reason,
                            "receiver_class": receiver_class,
                            "receiver_exact": receiver_exact,
                        })

                # List copying & sorting & inserts
                elif isinstance(child, ast.Call):
                    func_name = ""
                    if isinstance(child.func, ast.Name):
                        func_name = child.func.id
                    elif isinstance(child.func, ast.Attribute):
                        func_name = child.func.attr

                    if (isinstance(child.func, ast.Name)
                            and func_name in COPYING_BUILTIN_CALLS
                            and func_name not in shadowed_names
                            and not in_loop
                            and not isinstance(tree, ast.Lambda)
                            and _copying_call_size(child, shadowed_names) != "constant"
                            and not _is_identity_copy(child, env_map)
                            and not _is_in_lambda_or_comprehension(child, node)):
                        # A new container as large as its input (issue #341).
                        _record_copy_allocation(report, f"{func_name}()", lineno)

                    proven_call = (container_calls or {}).get(id(child))
                    if (proven_call == DEQUE_CONSTRUCTOR
                            and not in_loop
                            and not isinstance(tree, ast.Lambda)
                            and _deque_size(child, shadowed_names) != "constant"
                            and not _is_in_lambda_or_comprehension(child, node)):
                        # Origin proven by the call graph (issue #341).
                        _record_copy_allocation(report, "collections.deque()", lineno)

                    if (container_calls is not None and isinstance(child.func, ast.Attribute)
                            and func_name in ("copy", "sort", "insert")
                            and id(child) not in container_calls):
                        continue

                    if isinstance(child.func, ast.Name) and func_name == "list" and func_name not in shadowed_names:
                        # Built-in list(): copying an iterable, unless the
                        # constructed list is provably constant-sized
                        # (list(), list([1, 2]), list(range(3))).
                        size = _classify_materializing_call_size(child, shadowed_names)
                        if size == "constant":
                            report.operations.append({
                                "name": "list_construction",
                                "cost": "O(1)",
                                "line": lineno,
                                "column": column,
                                "in_loop": in_loop,
                                "loop_depth": loop_depth,
                                "basis": "Built-in list() over a provably constant-sized (or empty) input.",
                            })
                        else:
                            report.has_list_copy = True
                            if in_loop:
                                report.has_copy_in_loop = True
                            report.operations.append({
                                "name": "list_copy",
                                "cost": "O(n)",
                                "line": lineno,
                                "column": column,
                                "in_loop": in_loop,
                                "loop_depth": loop_depth,
                                "basis": "Built-in list() materializes its iterable; input size is not provably constant.",
                            })

                    elif isinstance(child.func, ast.Attribute) and func_name == "copy":
                        kind, fixed = builtin_container_evidence(
                            child.func.value, env_map, tree, shadowed_names
                        )
                        if kind is None:
                            report.operations.append({
                                "name": "copy",
                                "cost": "unknown",
                                "line": lineno,
                                "column": column,
                                "in_loop": in_loop,
                                "loop_depth": loop_depth,
                                "basis": (
                                    "'.copy()' receiver is not established as a built-in list, dict or set; "
                                    "a user-defined copy() may have any cost."
                                ),
                            })
                        elif fixed:
                            report.operations.append({
                                "name": "copy",
                                "cost": "O(1)",
                                "line": lineno,
                                "column": column,
                                "in_loop": in_loop,
                                "loop_depth": loop_depth,
                                "basis": f"Built-in {kind}.copy() on a provably fixed-size {kind}.",
                            })
                        else:
                            report.has_list_copy = True
                            if in_loop:
                                report.has_copy_in_loop = True
                            report.operations.append({
                                "name": "list_copy",
                                "cost": "O(n)",
                                "line": lineno,
                                "column": column,
                                "in_loop": in_loop,
                                "loop_depth": loop_depth,
                                "basis": f"Receiver established as a built-in {kind}; copy() traverses its elements.",
                            })
                            nested = _is_in_lambda_or_comprehension(child, node)
                            if not (in_loop or nested or isinstance(tree, ast.Lambda)):
                                # The copy is as large as the receiver (issue #341).
                                what = f"{kind}.copy()"
                                _record_copy_allocation(report, what, lineno)

                    elif (
                        (isinstance(child.func, ast.Name) and func_name == "sorted" and func_name not in shadowed_names)
                        or (
                            isinstance(child.func, ast.Attribute)
                            and func_name == "sort"
                            and proven_list_evidence(child.func.value, env_map, tree, shadowed_names)
                        )
                    ):
                        report.has_sorting = True
                        report.operations.append({
                            "name": func_name,
                            "cost": "O(n log n)",
                            "line": lineno,
                            "column": column,
                            "in_loop": in_loop,
                            "loop_depth": loop_depth,
                            "basis": "Built-in sorting operation established by callee origin and receiver evidence.",
                        })
                        if in_loop:
                            report.has_repeated_sort_in_loop = True
                            report.optimization_hints.append(
                                f"Repeated sorting '{func_name}' detected inside a loop on line {lineno}. "
                                "Sorting repeatedly inside an iteration can degrade performance to O(n² log n); "
                                "consider sorting once before the loop."
                            )

                    elif (func_name == "insert" and isinstance(child.func, ast.Attribute)
                          and (container_calls is None or container_calls.get(id(child)) == "list")):
                        if child.args and isinstance(child.args[0], ast.Constant) and child.args[0].value == 0:
                            report.has_quadratic_insert = True
                            if in_loop:
                                report.optimization_hints.append(
                                    f"List insert at index 0 ('insert(0, ...)') detected inside a loop on line {lineno}. "
                                    "Inserting at the beginning shifts all elements (O(n) per call); "
                                    "consider using 'collections.deque' for O(1) appends to the left."
                                )

                    elif func_name in ("min", "max", "sum"):
                        report.operations.append({
                            "name": func_name,
                            "cost": "O(n)",
                            "line": lineno,
                            "column": column,
                            "in_loop": in_loop,
                            "loop_depth": loop_depth,
                            "basis": "Named aggregation operation detected by the operation scan.",
                        })

                # Membership test: 'x in lst'
                elif isinstance(child, ast.Compare):
                    for idx, op in enumerate(child.ops):
                        if isinstance(op, (ast.In, ast.NotIn)):
                            comparator = child.comparators[idx] if idx < len(child.comparators) else None
                            comp_type = LocalTypeInference.infer_expr_type(comparator, env_map)
                            # Membership cost relies only on type/binding evidence
                            # (literals, constructors, assignments, aliases and
                            # parameter annotations). Identifier spelling is not
                            # evidence of the container type.
                            is_list_or_unknown = comp_type not in ("set", "dict")
                            basis = f"Local type inference classified the container as '{comp_type}'."

                            report.operations.append({
                                "name": "membership",
                                "cost": "O(1)" if not is_list_or_unknown else "O(n)",
                                "line": lineno,
                                "column": column,
                                "in_loop": in_loop,
                                "loop_depth": loop_depth,
                                "basis": basis,
                            })
                            if (not in_loop and comp_type in ("list", "tuple")
                                    and not _membership_target_is_static(comparator)
                                    and not _inside_deferred_or_comprehension(child, node)):
                                # One scan of a proven list or tuple (issue #345).
                                report.has_linear_search = True
                            if in_loop and is_list_or_unknown:
                                report.has_linear_search_in_loop = True
                                report.optimization_hints.append(
                                    f"Membership check ('in' operator) detected inside a loop on line {lineno}. "
                                    "If the container is a list, each check takes O(n), creating an O(n²) bottleneck. "
                                    "Consider converting the container to a 'set' or 'dict' for average O(1) lookups."
                                )

        loop_stack: List[Dict[str, Any]] = []

        def _norm_type(t: str) -> str:
            return t[:-2] if t.endswith("()") else t

        def _expr_reads_name(expr: Optional[ast.AST], name: str) -> bool:
            if expr is None:
                return False
            return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(expr))

        def _record_loop_accumulator_add(
            stmt_node: ast.stmt,
            target_name: Optional[str],
            rhs_expr: ast.AST,
            current_env: Dict[str, str],
        ) -> None:
            if not loop_stack:
                return
            lineno = getattr(stmt_node, "lineno", 0)

            # Determine which enclosing loops the accumulator actually persists
            # across (i.e. was not unconditionally reset at the top level of
            # that loop's body before this addition).
            reset_idx = -1
            if target_name is not None:
                for idx, frame in enumerate(loop_stack):
                    if target_name in frame["reset_names"]:
                        reset_idx = idx
            growing_loops = loop_stack[reset_idx + 1:]
            outer_loops = loop_stack[:reset_idx + 1]
            if not growing_loops:
                return

            growing_non_const = [f for f in growing_loops if not f["is_constant"]]
            if not growing_non_const:
                return

            if target_name is not None and target_name not in untracked_bound_names:
                target_type = _norm_type(current_env.get(target_name, "unknown"))
            else:
                target_type = "unknown"
            val_type = _norm_type(LocalTypeInference.infer_expr_type(rhs_expr, current_env, shadowed_names))

            if target_type == "str":
                report.has_string_concat_in_loop = True
                report.string_concat_in_loops.append({
                    "line": lineno,
                    "target": target_name,
                    "growing_loop_lines": [f["lineno"] for f in growing_loops],
                    "outer_loop_lines": [f["lineno"] for f in outer_loops],
                    "loop_depth": len(loop_stack),
                })
                report.optimization_hints.append(
                    f"Potential repeated string concatenation ('+=') inside a loop on line {lineno}. "
                    "In Python, repeatedly appending to an immutable string can lead to repeated memory reallocation "
                    "and copying (O(n²)); consider accumulating parts in a list and using ''.join(...) for linear O(n) performance."
                )
            elif target_type in ("int", "float", "bool", "list", "dict", "set", "frozenset", "tuple", "bytes") or val_type in ("int", "float", "bool"):
                # Proven non-string accumulator (numeric addition or in-place
                # list extension): not quadratic string concatenation.
                return
            else:
                target_label = target_name or "<expression>"
                report.unresolved_loop_accumulators.append({
                    "line": lineno,
                    "target": target_label,
                    "loop_lines": [f["lineno"] for f in growing_non_const],
                    "loop_depth": len(growing_non_const),
                    "reason": (
                        f"Loop accumulator '{target_label}' on line {lineno} uses repeated addition "
                        "without an established accumulator type; repeated immutable string concatenation "
                        "cost cannot be proven or ruled out statically."
                    ),
                })

        def process_statement(
            stmt: ast.stmt,
            current_env: Dict[str, str],
            top_level_of_loop: Optional[Dict[str, Any]] = None,
        ):
            """Process one statement and return (fallthrough outcomes, exit envs).

            Exit environments are used for control-flow-sensitive loop merges.
            The normal outcome is represented as a mutation of ``current_env``.
            """
            # Track variable types from assignments
            if isinstance(stmt, ast.AnnAssign):
                # The value is evaluated before the target is bound, so a
                # slice in it still sees the receiver's previous evidence.
                inspect_node_operations(stmt, current_env)
                ann_type = declared_type(stmt.annotation)
                val_type = value_type(stmt.value, current_env)
                # Exact constructed evidence for the annotated class wins
                # over annotation evidence; otherwise the annotation is
                # the declared type.
                chosen = (
                    val_type
                    if val_type == f"{ann_type}()" or ann_type == "unknown"
                    else ann_type
                )
                if isinstance(stmt.target, ast.Name):
                    if (
                        top_level_of_loop is not None
                        and stmt.value is not None
                        and not _expr_reads_name(stmt.value, stmt.target.id)
                    ):
                        top_level_of_loop["reset_names"].add(stmt.target.id)
                    current_env[stmt.target.id] = chosen
                return {"normal"}, {}

            if isinstance(stmt, ast.Assign):
                if (
                    id(stmt) in loop_nodes
                    and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                    and isinstance(stmt.value, ast.BinOp)
                    and isinstance(stmt.value.op, ast.Add)
                ):
                    target_name = stmt.targets[0].id
                    if isinstance(stmt.value.left, ast.Name) and stmt.value.left.id == target_name:
                        _record_loop_accumulator_add(stmt, target_name, stmt.value.right, current_env)
                    elif isinstance(stmt.value.right, ast.Name) and stmt.value.right.id == target_name:
                        _record_loop_accumulator_add(stmt, target_name, stmt.value.left, current_env)
                inspect_node_operations(stmt, current_env)
                val_type = value_type(stmt.value, current_env)
                for t in stmt.targets:
                    if isinstance(t, ast.Name):
                        if top_level_of_loop is not None and not _expr_reads_name(stmt.value, t.id):
                            top_level_of_loop["reset_names"].add(t.id)
                        current_env[t.id] = val_type
                    elif isinstance(t, (ast.Tuple, ast.List)):
                        # Unpacking binds each element separately; none of
                        # them inherits the whole value's type evidence.
                        # Subscript/attribute targets only mutate the
                        # object, so they keep the name's evidence.
                        for name in _collect_target_names(t):
                            current_env[name] = "unknown"
                return {"normal"}, {}

            if isinstance(stmt, ast.AugAssign):
                in_loop = id(stmt) in loop_nodes
                if not in_loop and isinstance(stmt.op, ast.Add) and isinstance(stmt.target, ast.Name):
                    # ``items += other`` extends a proven list in place: time
                    # linear in the right operand, no new sequence (issue #342).
                    if (current_env.get(stmt.target.id, "unknown") == "list"
                            and stmt.target.id not in untracked_bound_names
                            and LocalTypeInference.infer_expr_type(stmt.value, current_env, shadowed_names)
                            in SEQUENCE_COPY_TYPES
                            and not _is_static_sequence_literal(stmt.value)):
                        record_sequence_operator(stmt, "in-place list extension", current_env)

                if in_loop and isinstance(stmt.op, ast.Add):
                    target_name = stmt.target.id if isinstance(stmt.target, ast.Name) else None
                    _record_loop_accumulator_add(stmt, target_name, stmt.value, current_env)
                inspect_node_operations(stmt, current_env)
                return {"normal"}, {}

            if isinstance(stmt, ast.If):
                inspect_node_operations(stmt.test, current_env)

                then_env = current_env.copy()
                then_outcomes, then_exits = process_statements(stmt.body, then_env)

                else_env = current_env.copy()
                else_outcomes, else_exits = process_statements(stmt.orelse, else_env)

                outcomes = set()
                exits: Dict[str, Dict[str, str]] = {}

                if "normal" in then_outcomes:
                    outcomes.add("normal")
                if "normal" in else_outcomes:
                    outcomes.add("normal")

                normal_envs = []
                if "normal" in then_outcomes:
                    normal_envs.append(then_env)
                if "normal" in else_outcomes:
                    normal_envs.append(else_env)
                if normal_envs:
                    merged_normal = _merge_type_environments(normal_envs)
                    current_env.clear()
                    current_env.update(merged_normal)

                for kind in ("break", "continue", "return"):
                    kind_envs = []
                    if kind in then_exits:
                        kind_envs.append(then_exits[kind])
                    if kind in else_exits:
                        kind_envs.append(else_exits[kind])
                    if kind_envs:
                        exits[kind] = _merge_type_environments(kind_envs)
                        outcomes.add(kind)
                return outcomes, exits

            if isinstance(stmt, (ast.Break, ast.Continue, ast.Return)):
                inspect_node_operations(stmt, current_env)
                if isinstance(stmt, ast.Break):
                    return set(), {"break": current_env.copy()}
                if isinstance(stmt, ast.Continue):
                    return set(), {"continue": current_env.copy()}
                return set(), {"return": current_env.copy()}

            if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                pre_env = current_env.copy()

                if isinstance(stmt, (ast.For, ast.AsyncFor)):
                    inspect_node_operations(stmt.iter, current_env)
                    iter_count = _constant_iter_size(stmt.iter, shadowed_names)
                    body_entry = pre_env.copy()
                    # Assigning the loop target overwrites the previous local type.
                    # An unrebound range(...) iterator always yields int values.
                    is_builtin_range = (
                        isinstance(stmt.iter, ast.Call)
                        and isinstance(stmt.iter.func, ast.Name)
                        and stmt.iter.func.id == "range"
                        and "range" not in shadowed_names
                    )
                    if isinstance(stmt.target, ast.Name):
                        body_entry[stmt.target.id] = "int" if is_builtin_range else "unknown"
                    elif isinstance(stmt.target, (ast.Tuple, ast.List)):
                        for target in ast.walk(stmt.target):
                            if isinstance(target, ast.Name):
                                body_entry[target.id] = "unknown"
                else:
                    inspect_node_operations(stmt.test, current_env)
                    iter_count = None
                    body_entry = pre_env.copy()
                    while_constant = _constant_bool_value(stmt.test)

                body_env = body_entry.copy()
                loop_frame = {
                    "lineno": getattr(stmt, "lineno", 0),
                    "col_offset": getattr(stmt, "col_offset", 0),
                    "is_constant": (iter_count is not None) if isinstance(stmt, (ast.For, ast.AsyncFor)) else (while_constant is False),
                    "is_async": isinstance(stmt, ast.AsyncFor),
                    "reset_names": set(),
                }
                loop_stack.append(loop_frame)
                try:
                    body_outcomes, body_exits = process_statements(stmt.body, body_env, top_level_of_loop=loop_frame)
                finally:
                    loop_stack.pop()

                break_envs = []
                if "break" in body_exits:
                    break_envs.append(body_exits["break"])

                continue_envs = []
                if "continue" in body_exits:
                    continue_envs.append(body_exits["continue"])

                normal_loop_envs = []
                if "normal" in body_outcomes:
                    normal_loop_envs.append(body_env)
                normal_loop_envs.extend(continue_envs)

                post_loop_envs = []
                if isinstance(stmt, (ast.For, ast.AsyncFor)):
                    if iter_count != 0:
                        # Unknown iteration counts retain the pre-loop path; literals
                        # with a proven positive count do not.
                        if iter_count is None:
                            post_loop_envs.append(pre_env)
                        post_loop_envs.extend(normal_loop_envs)
                        post_loop_envs.extend(break_envs)
                    else:
                        post_loop_envs.append(pre_env)

                    no_break_envs = []
                    if iter_count == 0:
                        no_break_envs.append(pre_env)
                    elif iter_count is not None:
                        no_break_envs.extend(normal_loop_envs)
                    else:
                        no_break_envs.append(pre_env)
                        no_break_envs.extend(normal_loop_envs)

                    else_env = _merge_type_environments(no_break_envs) if no_break_envs else pre_env.copy()
                    else_outcomes, else_exits = process_statements(stmt.orelse, else_env)
                    if "normal" in else_outcomes:
                        post_loop_envs.append(else_env)

                else:
                    if while_constant is False:
                        post_loop_envs.append(pre_env)
                        else_env = pre_env.copy()
                        else_outcomes, else_exits = process_statements(stmt.orelse, else_env)
                        if "normal" in else_outcomes:
                            post_loop_envs.append(else_env)
                    elif while_constant is True:
                        post_loop_envs.extend(normal_loop_envs)
                        post_loop_envs.extend(break_envs)
                        else_env = pre_env.copy()
                        else_outcomes, else_exits = {"normal"}, {}
                        # A literal-True while never reaches orelse unless it breaks;
                        # that path is represented by break_envs above.
                        if break_envs:
                            else_outcomes = set()
                    else:
                        post_loop_envs.append(pre_env)
                        post_loop_envs.extend(normal_loop_envs)
                        post_loop_envs.extend(break_envs)
                        no_break_envs = [pre_env]
                        no_break_envs.extend(normal_loop_envs)
                        else_env = _merge_type_environments(no_break_envs)
                        else_outcomes, else_exits = process_statements(stmt.orelse, else_env)
                        if "normal" in else_outcomes:
                            post_loop_envs.append(else_env)

                if post_loop_envs:
                    merged_post = _merge_type_environments(post_loop_envs)
                else:
                    merged_post = pre_env
                current_env.clear()
                current_env.update(merged_post)

                exits = {}
                if isinstance(stmt, (ast.For, ast.AsyncFor)):
                    if "return" in body_exits:
                        exits["return"] = body_exits["return"]
                    if stmt.orelse and "return" in else_exits:
                        exits["return"] = else_exits["return"]
                else:
                    if "return" in body_exits:
                        exits["return"] = body_exits["return"]
                    if 'else_outcomes' in locals() and stmt.orelse and "return" in else_exits:
                        exits["return"] = else_exits["return"]

                return {"normal"}, exits

            inspect_node_operations(stmt, current_env)
            return {"normal"}, {}

        def process_statements(
            statements: List[ast.stmt],
            current_env: Dict[str, str],
            top_level_of_loop: Optional[Dict[str, Any]] = None,
        ):
            """Process a statement list and collect normal/control-flow exit states."""
            outcomes = {"normal"}
            exits: Dict[str, Dict[str, str]] = {}

            for sub in statements:
                if "normal" not in outcomes:
                    break
                sub_outcomes, sub_exits = process_statement(sub, current_env, top_level_of_loop=top_level_of_loop)

                outcomes = set(sub_outcomes)
                for kind, env in sub_exits.items():
                    if kind in exits:
                        exits[kind] = _merge_type_environments([exits[kind], env])
                    else:
                        exits[kind] = env.copy()
                    outcomes.add(kind)

            if "normal" not in outcomes:
                # There is no fallthrough path after a terminating statement.
                return outcomes, exits
            return {"normal"}, exits

        for stmt in statements:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                # Deferred scopes: only definition-time expressions run here.
                inspect_node_operations(stmt, env)
                continue
            process_statement(stmt, env)

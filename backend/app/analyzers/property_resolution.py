"""Receiver-aware resolution of the user code an attribute access runs (issues #118, #287, #288).

A non-call attribute read ``obj.value`` runs a getter only when ``obj`` is an
instance of a class whose lookup order reaches a built-in ``@property`` named
``value``. Matching the attribute name alone connects unrelated classes'
getters to one read, so this module resolves the receiver first and then looks
the member up through that receiver's class hierarchy. ``obj.value = x`` and
``del obj.value`` run the property's setter and deleter under the same proof.

The same evidence covers a source class's custom descriptor (``__get__``), its
``__getattr__`` fallback and ``getattr(obj, "literal")``.

The contract is conservative and nothing here executes or imports the
analysed source:

* An accessor is returned only when both the receiver class and the member are
  established statically.
* When the source defines a same-named accessor of the needed kind but the
  receiver or member cannot be established, the access is reported as
  *unresolved* (one site, never one per candidate).
* Class-level access and ordinary attributes do not run an instance accessor,
  so they yield nothing. Neither does ``super().value = x``, which raises.

Receiver evidence is flow-insensitive per scope: a name has an established
class only if *every* binding of it in the scope agrees on that class. Any
other binding form (destructuring, loop/with/except targets, imports,
augmented assignment, walrus, ``del``, match captures, nested ``def``/
``class``, ``global``/``nonlocal``) removes the evidence instead of guessing
which assignment was last.
"""
import ast
from dataclasses import dataclass
from typing import Dict, FrozenSet, List, Optional, Set, Tuple

from app.analyzers.function_index import (
    BUILTIN_OPERATIONS,
    ClassInfo,
    FunctionIndex,
    FunctionInfo,
    bound_names,
    iter_binding_nodes,
    iter_scope_nodes,
)

_MAX_HIERARCHY_DEPTH = 32
_MAX_ANNOTATION_TEXT = 200
_MAX_ALIAS_DEPTH = 16
_DEF_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
# Methods whose first parameter is the class rather than an instance.
_IMPLICIT_CLASS_FIRST_PARAMETER = frozenset({"__new__", "__init_subclass__", "__class_getitem__"})
_SAFE_LAMBDA_BUILTINS = BUILTIN_OPERATIONS | frozenset({
    "True", "False", "None", "isinstance", "issubclass", "getattr", "hasattr",
    "callable", "Exception", "ValueError", "TypeError", "KeyError",
    "IndexError", "AttributeError", "RuntimeError", "StopIteration", "slice",
    "property", "object", "bytes", "bytearray", "frozenset", "complex",
    "divmod", "pow", "bin", "hex", "oct", "ascii", "format",
})

UNRESOLVED_PREFIX = "unresolved_property"

REASON_TEXT: Dict[str, str] = {
    "unproven_receiver": "the receiver's class is not established statically",
    "ambiguous_receiver": "the receiver is bound to more than one possible class",
    "possible_override": (
        "a source subclass may override the member, and the receiver may be an instance of it"
    ),
    "incomplete_hierarchy": (
        "the class hierarchy is not fully known (imported, computed or inconsistent base classes)"
    ),
    "dynamic_member": "the member is bound by something other than a plain def in a class body",
    "custom_descriptor": (
        "the member is wrapped by a decorator that is not the built-in property, so it may be "
        "an arbitrary descriptor"
    ),
    "redefined_member": "the member is defined more than once in the class body",
    "dynamic_attribute": "a class in the hierarchy overrides __getattribute__",
    "dynamic_class": "a class in the hierarchy has an unknown class decorator or custom metaclass",
    "class_patched": "the source replaces or deletes this member on a class after definition",
    "instance_attribute": (
        "an instance attribute of this name may exist, which would take precedence"
    ),
    "custom_setattr": (
        "a class in the hierarchy overrides attribute assignment or deletion "
        "(__setattr__, __delattr__ or a frozen dataclass)"
    ),
}

# The special method that intercepts each access before a property is consulted.
_ACCESS_HOOKS = {"getter": "__getattribute__", "setter": "__setattr__", "deleter": "__delattr__"}


@dataclass(frozen=True)
class PropertyAccess:
    """Outcome of resolving one attribute read, assignment or deletion.

    ``accessor`` set: the access runs that function (a property getter, setter
    or deleter, ``__get__`` or ``__getattr__``). ``reason`` set: user code may
    run but cannot be established. Neither: the access runs no user code.
    """

    accessor: Optional[FunctionInfo] = None
    reason: Optional[str] = None

    @property
    def is_resolved(self) -> bool:
        return self.accessor is not None

    @property
    def is_unresolved(self) -> bool:
        return self.reason is not None


NO_ACCESSOR = PropertyAccess()


@dataclass(frozen=True)
class CallablePropertyReturn:
    """Two-stage resolution of ``obj.prop(...)`` where ``prop`` returns a callable."""

    getter: FunctionInfo
    target_func: Optional[FunctionInfo] = None
    target_lambda: Optional[ast.Lambda] = None
    receiver_cls: Optional[ClassInfo] = None
    receiver_exact: bool = False
    self_name: Optional[str] = None


def unresolved_reason_code(attr: str, code: str) -> str:
    """The ``CallSite.unresolved_reason`` recorded for an unprovable property access."""
    return f"{UNRESOLVED_PREFIX}:{attr}:{code}"


def describe_unresolved_reason(reason: str) -> str:
    """Human-readable explanation for a reason produced by ``unresolved_reason_code``."""
    code = reason.rsplit(":", 1)[-1]
    return REASON_TEXT.get(code, "the accessor cannot be established statically")


@dataclass(frozen=True)
class _Receiver:
    """What is known about the object whose attribute is accessed."""

    kind: str  # "instance", "class" or "unknown"
    cls: Optional[ClassInfo] = None
    exact: bool = False  # constructor evidence: exactly ``cls``, never a subclass
    reason: str = "unproven_receiver"
    candidates: Tuple[ClassInfo, ...] = ()  # the classes of an ambiguous receiver


_UNKNOWN = _Receiver("unknown")


class PropertyResolver:
    """Resolves the user code attribute accesses run, against a ``FunctionIndex``."""

    def __init__(self, index: FunctionIndex):
        self.index = index
        self._tree: Optional[ast.AST] = index.module_func.node if index.module_func else None
        self._property_names: Set[str] = {
            f.name for f in index.functions.values() if f.func_type == "property"
        }
        # Names for which the source writes an accessor of each kind.
        self._accessor_names: Dict[str, Set[str]] = {
            "getter": self._property_names,
            "setter": set(),
            "deleter": set(),
        }
        for func in index.functions.values():
            for decorator in getattr(func.node, "decorator_list", []):
                if (
                    isinstance(decorator, ast.Attribute)
                    and decorator.attr in ("setter", "deleter")
                    and func.name in self._property_names
                ):
                    self._accessor_names[decorator.attr].add(func.name)
        self._global_names: Set[str] = set()
        self._mutated_globals: Set[str] = set()
        self._patched_names: Set[str] = set()
        self._patched_all = False
        self._scope_bindings: Dict[str, Dict[str, List[ast.AST]]] = {}
        self._scope_decls_cache: Dict[str, Tuple[Set[str], Set[str]]] = {}
        self._nonlocal_mutations_cache: Dict[str, Set[str]] = {}
        self._class_bindings: Dict[str, Dict[str, List[Tuple[ast.AST, bool]]]] = {}
        self._scope_alias_tables: Dict[
            str, Tuple[Dict[str, List[Tuple[ast.AST, bool]]], Set[str], Set[str]]
        ] = {}
        self._nonlocal_mutated: Dict[str, Set[str]] = {}
        self._reflected_bindings: Set[Tuple[str, str]] = set()
        self._reflection_all = False
        self._descriptor_class_patches: Dict[str, Set[str]] = {}
        self._descriptor_class_patched_all: Set[str] = set()
        self._hierarchies: Dict[str, Tuple[List[ClassInfo], bool]] = {}
        self._override_cache: Dict[Tuple[str, str], bool] = {}
        self._derive_cache: Dict[Tuple[str, str], bool] = {}
        self._intercept_cache: Dict[Tuple[str, str, str], bool] = {}
        self._stored_names: Set[str] = set()  # attributes written on any object
        self._foreign_stores: Set[str] = set()  # ... on something other than ``self``
        self._dynamic_state = False  # instance attributes written under unknown names
        self._descriptor_names: Set[str] = set()
        self._getattr_classes: List[ClassInfo] = []
        if index.classes:
            self._scan_module()
            for klass in index.classes.values():
                table = self._bindings_in_class(klass)
                if "__getattr__" in table:
                    self._getattr_classes.append(klass)
                self._descriptor_names.update(
                    name
                    for name, bindings in table.items()
                    if any(self._descriptor_class(klass, node) for node, _ in bindings)
                )
        else:
            self._scan_module()
        for fn in index.functions.values():
            if fn.func_id != "<module>":
                self._mutated_globals.update(
                    n for n in fn.shadowed_names if n not in fn.local_variables
                )

    # ------------------------------------------------------------ public API
    def resolve(
        self,
        caller_id: str,
        node: ast.Attribute,
        shadowed: FrozenSet[str] = frozenset(),
        *,
        as_read: bool = False,
    ) -> PropertyAccess:
        """What the attribute expression ``node`` runs when evaluated in ``caller_id``.

        The node's context selects the accessor. ``as_read`` marks the read
        half of an augmented assignment, whose context is ``Store`` although the
        current value is read first.
        """
        attr = node.attr
        access = self.access_kind(node, as_read=as_read)
        read = access == "getter"
        # Custom descriptors and ``__getattr__`` are modelled for reads only.
        wrapped = read and attr in self._descriptor_names
        named = wrapped or attr in self._accessor_names[access]
        if not named and not (read and self._getattr_classes):
            return NO_ACCESSOR

        if self.index.is_canonical_builtin_super_receiver(caller_id, node.value):
            if not read or not named:
                return NO_ACCESSOR  # ``super`` objects reject assignment and deletion
            return self._resolve_super(caller_id, attr)

        receiver = self._receiver(caller_id, node.value, shadowed, frozenset())
        if receiver.kind == "class":
            # ``Class.prop`` acts on the property object itself, but a custom
            # descriptor still runs its ``__get__``.
            if not wrapped or receiver.cls is None:
                return NO_ACCESSOR
            found = self._resolve_member(receiver.cls, attr, access, exact=True)
            if found.accessor is not None and found.accessor.name != "__get__":
                return NO_ACCESSOR
            return found
        if not named:
            # Only the fallback can run: stay silent for unrelated receivers.
            classes = (receiver.cls,) if receiver.cls is not None else receiver.candidates
            if not any(self._may_reach_getattr(cls, receiver.exact) for cls in classes):
                return NO_ACCESSOR
        if receiver.kind == "unknown" or receiver.cls is None:
            return PropertyAccess(reason=receiver.reason)
        return self._resolve_member(receiver.cls, attr, access, exact=receiver.exact, strict=named)

    def literal_getattr(
        self, caller_id: str, call: ast.AST, shadowed: FrozenSet[str] = frozenset()
    ) -> Optional[Tuple[ast.expr, str]]:
        """``(receiver, name)`` when ``call`` is the built-in ``getattr`` with a literal name."""
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "getattr"
            and len(call.args) in (2, 3)
            and not call.keywords
            and not any(isinstance(a, ast.Starred) for a in call.args)
        ):
            return None
        name = call.args[1]
        if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
            return None
        caller = self.index.functions.get(caller_id)
        module = self.index.module_func
        if (
            "getattr" in shadowed
            or "getattr" in self.index.name_origins
            or "builtins.getattr" in self.index.reassigned_origins
            or (caller is not None and caller.has_wildcard_import)
            or (module is not None and module.has_wildcard_import)
        ):
            return None
        return call.args[0], name.value

    def resolve_getattr(
        self, caller_id: str, expr: ast.expr, attr: str, shadowed: FrozenSet[str] = frozenset()
    ) -> Optional[PropertyAccess]:
        """What ``getattr(expr, attr)`` runs; ``None`` when that is not established."""
        receiver = self._receiver(caller_id, expr, shadowed, frozenset())
        if receiver.cls is None:
            return None
        if receiver.kind == "class":
            hierarchy, complete = self._hierarchy(receiver.cls)
            # An absent name would be looked up on the metaclass.
            if not complete or not any(self._bindings_in_class(k).get(attr) for k in hierarchy):
                return None
        access = self._resolve_member(receiver.cls, attr, "getter", exact=receiver.exact)
        if receiver.kind == "class" and access.accessor is not None and access.accessor.name != "__get__":
            access = NO_ACCESSOR
        return None if access.is_unresolved else access

    def resolve_getattr_method(
        self, caller_id: str, expr: ast.expr, attr: str, shadowed: FrozenSet[str] = frozenset()
    ) -> Optional[FunctionInfo]:
        """The method ``getattr(expr, attr)(...)`` calls, when exactly one is proven."""
        access = self.resolve_getattr(caller_id, expr, attr, shadowed)
        if access is None or access.accessor is not None:
            return None
        if self._dynamic_state or attr in self._stored_names:
            return None
        receiver = self._receiver(caller_id, expr, shadowed, frozenset())
        hierarchy, _ = self._hierarchy(receiver.cls)
        for klass in hierarchy:
            bindings = self._bindings_in_class(klass).get(attr)
            if not bindings:
                continue
            infos = self.index.class_methods.get((klass.class_id, attr), [])
            if len(bindings) != 1 or not bindings[0][1] or len(infos) != 1:
                return None
            target = infos[0]
            if target.node is not bindings[0][0] or target.has_unknown_decorator:
                return None
            if receiver.kind == "class" and target.func_type not in ("static_method", "class_method"):
                return None
            return target
        return None

    def constructed_hierarchy(self, caller_id: str, expr: ast.expr) -> List[ClassInfo]:
        """The complete lookup order of ``expr``'s class, or ``[]`` unless it is exactly proven.

        Only constructor evidence counts: an annotation or ``self`` may denote
        an instance of a subclass. A source that writes ``__class__`` or
        ``__bases__``, or writes attributes under unknown names, can change what
        the type provides, so it proves nothing.
        """
        if self._dynamic_state or self._stored_names & {"__class__", "__bases__"}:
            return []
        receiver = self._receiver(caller_id, expr, frozenset(), frozenset())
        if receiver.kind != "instance" or receiver.cls is None or not receiver.exact:
            return []
        hierarchy, complete = self._hierarchy(receiver.cls)
        return hierarchy if complete else []

    def special_method(self, hierarchy: List[ClassInfo], name: str) -> Optional[FunctionInfo]:
        """The plain, unpatched method an implicit lookup of ``name`` on the type finds."""
        return self._special_method(hierarchy, name, ("method", "async_function")).accessor

    @staticmethod
    def access_kind(node: ast.Attribute, *, as_read: bool = False) -> str:
        """The accessor an attribute expression needs: getter, setter or deleter."""
        if as_read or isinstance(node.ctx, ast.Load):
            return "getter"
        return "deleter" if isinstance(node.ctx, ast.Del) else "setter"

    def resolve_on_receiver(
        self,
        cls: Optional[ClassInfo],
        attr: str,
        *,
        exact: bool,
        kind: str = "getter",
    ) -> PropertyAccess:
        """Resolve an attribute access on an already-established receiver class."""
        if cls is None:
            return NO_ACCESSOR
        read = kind == "getter"
        wrapped = read and attr in self._descriptor_names
        named = wrapped or attr in self._accessor_names[kind]
        if not named and not (read and self._getattr_classes):
            return NO_ACCESSOR
        if not named and not self._may_reach_getattr(cls, exact):
            return NO_ACCESSOR
        return self._resolve_member(cls, attr, kind, exact=exact, strict=named)

    def resolve_callable_return(
        self,
        caller_id: str,
        node: ast.Attribute,
        shadowed: FrozenSet[str] = frozenset(),
    ) -> Optional[CallablePropertyReturn]:
        """Two-stage resolution for ``obj.prop(...)`` returning a proven callable."""
        access = self.resolve(caller_id, node, shadowed, as_read=False)
        getter = access.accessor
        if (
            getter is None
            or getter.func_type != "property"
            or not isinstance(getter.node, ast.FunctionDef)
            or getter.is_generator
            or getter.is_async
            or getter.is_async_generator
            or getter.has_unknown_decorator
        ):
            return None

        if self.index.is_canonical_builtin_super_receiver(caller_id, node.value):
            caller = self.index.functions.get(caller_id)
            if caller is None or not caller.parent_scope_id:
                return None
            outer_cls = self.index.classes.get(caller.parent_scope_id)
            if outer_cls is None:
                return None
            outer_exact = False
        else:
            receiver = self._receiver(caller_id, node.value, shadowed, frozenset())
            if receiver.kind != "instance" or receiver.cls is None:
                return None
            outer_cls = receiver.cls
            outer_exact = receiver.exact

        if not self._definitely_terminates(getter.node.body):
            return None
        returns = [n for n in iter_scope_nodes(getter.node.body) if isinstance(n, ast.Return)]
        if not returns or any(ret.value is None for ret in returns):
            return None

        positional = getter.node.args.posonlyargs + getter.node.args.args
        self_name = positional[0].arg if positional else None
        getter_globals, getter_nonlocals = self._scope_declarations(getter)
        self_unmodified = (
            self_name is not None
            and self_name not in self._bindings(getter.func_id)
            and self_name not in getter_globals
            and self_name not in getter_nonlocals
            and self_name not in self._enclosing_nonlocal_mutations(getter.func_id)
        )
        effective_self = self_name if self_unmodified else None

        resolved_func: Optional[FunctionInfo] = None
        resolved_lambda: Optional[ast.Lambda] = None
        for ret in returns:
            assert ret.value is not None
            target_func, target_lambda = self._resolve_callable_expr(
                getter,
                ret.value,
                outer_cls,
                outer_exact,
                effective_self,
                frozenset(),
            )
            if target_func is None and target_lambda is None:
                return None
            if target_lambda is not None:
                if len(returns) != 1 or resolved_func is not None:
                    return None
                resolved_lambda = target_lambda
            else:
                if resolved_lambda is not None:
                    return None
                if resolved_func is None:
                    resolved_func = target_func
                elif resolved_func.func_id != target_func.func_id:
                    return None

        return CallablePropertyReturn(
            getter=getter,
            target_func=resolved_func,
            target_lambda=resolved_lambda,
            receiver_cls=outer_cls,
            receiver_exact=outer_exact,
            self_name=effective_self,
        )

    def resolve_callable_return_on_receiver(
        self,
        cls: Optional[ClassInfo],
        attr: str,
        *,
        exact: bool,
    ) -> Optional[CallablePropertyReturn]:
        """Two-stage resolution for ``self.attr(...)`` on an already-proven receiver."""
        if cls is None:
            return None
        access = self.resolve_on_receiver(cls, attr, exact=exact, kind="getter")
        getter = access.accessor
        if (
            getter is None
            or getter.func_type != "property"
            or not isinstance(getter.node, ast.FunctionDef)
            or getter.is_generator
            or getter.is_async
            or getter.is_async_generator
            or getter.has_unknown_decorator
        ):
            return None
        if not self._definitely_terminates(getter.node.body):
            return None
        returns = [n for n in iter_scope_nodes(getter.node.body) if isinstance(n, ast.Return)]
        if not returns or any(ret.value is None for ret in returns):
            return None
        positional = getter.node.args.posonlyargs + getter.node.args.args
        self_name = positional[0].arg if positional else None
        getter_globals, getter_nonlocals = self._scope_declarations(getter)
        self_unmodified = (
            self_name is not None
            and self_name not in self._bindings(getter.func_id)
            and self_name not in getter_globals
            and self_name not in getter_nonlocals
            and self_name not in self._enclosing_nonlocal_mutations(getter.func_id)
        )
        effective_self = self_name if self_unmodified else None
        resolved_func: Optional[FunctionInfo] = None
        resolved_lambda: Optional[ast.Lambda] = None
        for ret in returns:
            assert ret.value is not None
            target_func, target_lambda = self._resolve_callable_expr(
                getter, ret.value, cls, exact, effective_self, frozenset()
            )
            if target_func is None and target_lambda is None:
                return None
            if target_lambda is not None:
                if len(returns) != 1 or resolved_func is not None:
                    return None
                resolved_lambda = target_lambda
            else:
                if resolved_lambda is not None:
                    return None
                if resolved_func is None:
                    resolved_func = target_func
                elif resolved_func.func_id != target_func.func_id:
                    return None
        return CallablePropertyReturn(
            getter=getter,
            target_func=resolved_func,
            target_lambda=resolved_lambda,
            receiver_cls=cls,
            receiver_exact=exact,
            self_name=effective_self,
        )

    @classmethod
    def _definitely_terminates(cls, stmts: List[ast.stmt]) -> bool:
        for stmt in stmts:
            if isinstance(stmt, (ast.Return, ast.Raise)):
                return True
            if isinstance(stmt, ast.If) and stmt.orelse:
                if cls._definitely_terminates(stmt.body) and cls._definitely_terminates(stmt.orelse):
                    return True
        return False

    def _scope_declarations(self, func: FunctionInfo) -> Tuple[Set[str], Set[str]]:
        cached = self._scope_decls_cache.get(func.func_id)
        if cached is not None:
            return cached
        globals_set: Set[str] = set()
        nonlocals_set: Set[str] = set()
        if isinstance(func.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in iter_scope_nodes(func.node.body):
                if isinstance(node, ast.Global):
                    globals_set.update(node.names)
                elif isinstance(node, ast.Nonlocal):
                    nonlocals_set.update(node.names)
        result = (globals_set, nonlocals_set)
        self._scope_decls_cache[func.func_id] = result
        return result

    def _enclosing_nonlocal_mutations(self, scope_id: str) -> Set[str]:
        cached = self._nonlocal_mutations_cache.get(scope_id)
        if cached is not None:
            return cached
        mutated: Set[str] = set()
        if scope_id != "<module>":
            owner = self.index.functions.get(scope_id)
            if owner is not None and isinstance(owner.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for node in ast.walk(owner.node):
                    if node is owner.node:
                        continue
                    if isinstance(node, ast.Nonlocal):
                        mutated.update(node.names)
        self._nonlocal_mutations_cache[scope_id] = mutated
        return mutated

    def _is_module_name_mutated(self, name: str) -> bool:
        if (
            self.index._has_module_wildcard_import
            or self.index._has_dynamic_globals_mutation
            or self.index._has_dynamic_sys_modules_mutation
            or name in self.index.wildcard_uncertain_globals
            or name in self.index._module_rebound_names
            or name in self._mutated_globals
            or name in self._global_names
        ):
            return True
        if self.index.module_func is not None and name in self.index.module_func.local_variables:
            return True
        if any(c.parent_scope_id == "<module>" for c in self.index.name_to_classes.get(name, [])):
            return True
        return False

    def resolve_proven_function(self, scope_id: str, name: str) -> Optional[FunctionInfo]:
        """Resolve ``name`` from ``scope_id`` to one unambiguous, unmutated source function."""
        curr_id: Optional[str] = scope_id
        while curr_id is not None:
            if curr_id.startswith("class:"):
                cls_info = self.index.classes.get(curr_id)
                curr_id = cls_info.parent_scope_id if cls_info else None
                continue

            if curr_id == "<module>":
                if self._is_module_name_mutated(name):
                    return None
                candidates = [
                    f
                    for f in self.index.name_to_funcs.get(name, [])
                    if f.parent_scope_id == "<module>"
                ]
                if len(candidates) != 1:
                    return None
                target = candidates[0]
                if target.is_conditional or target.has_unknown_decorator:
                    return None
                return target

            fn_info = self.index.functions.get(curr_id)
            if fn_info is None or fn_info.has_wildcard_import:
                return None
            globals_set, nonlocals_set = self._scope_declarations(fn_info)
            if name in globals_set:
                curr_id = "<module>"
                continue
            if name in nonlocals_set:
                return None
            if any(
                c.parent_scope_id == curr_id for c in self.index.name_to_classes.get(name, [])
            ):
                return None
            if name in fn_info.parameters or name in fn_info.local_variables:
                return None
            if name in self._enclosing_nonlocal_mutations(curr_id):
                return None

            candidates = [
                f
                for f in self.index.functions.values()
                if f.parent_scope_id == curr_id and f.name == name
            ]
            if candidates:
                if len(candidates) != 1:
                    return None
                target = candidates[0]
                if target.is_conditional or target.has_unknown_decorator:
                    return None
                bindings = self._bindings(curr_id).get(name, [])
                if len(bindings) != 1 or bindings[0] is not target.node:
                    return None
                if not self._nested_function_captures_proven(target):
                    return None
                return target

            curr_id = fn_info.parent_scope_id
        return None

    def resolve_proven_method_on_class(
        self,
        cls: ClassInfo,
        attr: str,
        *,
        exact: bool,
        kind: str = "instance",
    ) -> Optional[FunctionInfo]:
        """Resolve a statically proven method / staticmethod / classmethod on ``cls``."""
        if (
            self._patched_all
            or attr in self._patched_names
            or "__getattribute__" in self._patched_names
            or self._dynamic_state
            or attr in self._stored_names
        ):
            return None
        if not exact and (
            self._may_be_overridden(cls, attr)
            or self._may_be_overridden(cls, "__getattribute__")
        ):
            return None
        hierarchy, complete = self._hierarchy(cls)
        if not exact and self._is_structural(hierarchy):
            return None
        for klass in hierarchy:
            if self.index.has_dynamic_class_creation(klass) or klass.has_wildcard_import:
                return None
            if self._bindings_in_class(klass).get("__getattribute__"):
                return None
            bindings = self._bindings_in_class(klass).get(attr)
            if not bindings:
                continue
            if len(bindings) != 1 or not bindings[0][1]:
                return None
            infos = self.index.class_methods.get((klass.class_id, attr), [])
            if len(infos) != 1 or infos[0].node is not bindings[0][0]:
                return None
            target = infos[0]
            if target.has_unknown_decorator or target.is_conditional or target.func_type == "property":
                return None
            if kind == "class" and target.func_type not in ("static_method", "class_method"):
                return None
            return target
        if not complete:
            return None
        return None

    def _is_proven_visible_class_name(self, scope_id: str, name: str) -> bool:
        cls = self.index.resolve_visible_class(scope_id, name)
        return cls is not None and not self.index.has_dynamic_class_creation(cls)

    def _is_unshadowed_safe_builtin(self, scope_id: str, name: str) -> bool:
        if name not in _SAFE_LAMBDA_BUILTINS:
            return False
        if f"builtins.{name}" in self.index.reassigned_origins:
            return False
        curr_id: Optional[str] = scope_id
        while curr_id is not None:
            if curr_id.startswith("class:"):
                cls_info = self.index.classes.get(curr_id)
                curr_id = cls_info.parent_scope_id if cls_info else None
                continue
            if curr_id == "<module>":
                if self._is_module_name_mutated(name):
                    return False
                if name in self.index.name_to_funcs:
                    if any(f.parent_scope_id == "<module>" for f in self.index.name_to_funcs[name]):
                        return False
                return True
            fn_info = self.index.functions.get(curr_id)
            if fn_info is None or fn_info.has_wildcard_import:
                return False
            if (
                name in fn_info.local_variables
                or name in fn_info.shadowed_names
                or any(
                    f.parent_scope_id == curr_id and f.name == name
                    for f in self.index.functions.values()
                )
                or any(
                    c.parent_scope_id == curr_id and c.name == name
                    for c in self.index.classes.values()
                )
            ):
                return False
            curr_id = fn_info.parent_scope_id
        return False

    def _is_proven_constant_binding(self, scope_id: str, name: str) -> bool:
        curr_id: Optional[str] = scope_id
        while curr_id is not None:
            if curr_id.startswith("class:"):
                cls_info = self.index.classes.get(curr_id)
                curr_id = cls_info.parent_scope_id if cls_info else None
                continue
            if curr_id == "<module>":
                if (
                    self.index._has_module_wildcard_import
                    or self.index._has_dynamic_globals_mutation
                    or self.index._has_dynamic_sys_modules_mutation
                    or name in self.index.wildcard_uncertain_globals
                    or name in self._mutated_globals
                    or name in self._global_names
                ):
                    return False
                bindings = self._bindings("<module>").get(name, [])
                if len(bindings) != 1:
                    return False
                stmt = bindings[0]
                if not any(s is stmt for s in self.index.module_statements):
                    return False
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                    return isinstance(stmt.value, ast.Constant)
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                    return isinstance(stmt.value, ast.Constant)
                return False

            fn_info = self.index.functions.get(curr_id)
            if fn_info is None or fn_info.has_wildcard_import:
                return False
            globals_set, nonlocals_set = self._scope_declarations(fn_info)
            if name in globals_set:
                curr_id = "<module>"
                continue
            if name in nonlocals_set or name in fn_info.parameters:
                return False
            if name in self._enclosing_nonlocal_mutations(curr_id):
                return False
            bindings = self._bindings(curr_id).get(name, [])
            if bindings:
                if len(bindings) != 1:
                    return False
                stmt = bindings[0]
                if not isinstance(fn_info.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return False
                if not any(s is stmt for s in fn_info.node.body):
                    return False
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                    return isinstance(stmt.value, ast.Constant)
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                    return isinstance(stmt.value, ast.Constant)
                return False
            curr_id = fn_info.parent_scope_id
        return False

    @staticmethod
    def _lambda_param_names(lam: ast.Lambda) -> Set[str]:
        names = {a.arg for a in lam.args.posonlyargs + lam.args.args + lam.args.kwonlyargs}
        if lam.args.vararg is not None:
            names.add(lam.args.vararg.arg)
        if lam.args.kwarg is not None:
            names.add(lam.args.kwarg.arg)
        return names

    @staticmethod
    def _walrus_names_in_expr(expr: ast.AST) -> Set[str]:
        names: Set[str] = set()
        stack: List[ast.AST] = [expr]
        while stack:
            node = stack.pop()
            if isinstance(node, ast.Lambda):
                for d in node.args.defaults + [kd for kd in node.args.kw_defaults if kd is not None]:
                    stack.append(d)
                continue
            if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
                names.add(node.target.id)
            stack.extend(ast.iter_child_nodes(node))
        return names

    @classmethod
    def _collect_free_names_in_expr(cls, expr: ast.AST, initial_bound: FrozenSet[str]) -> Set[str]:
        free: Set[str] = set()

        def walk_target(target: ast.AST, bound: FrozenSet[str], added: Set[str]) -> None:
            if isinstance(target, ast.Name):
                if isinstance(target.ctx, ast.Store):
                    added.add(target.id)
            elif isinstance(target, ast.Starred):
                walk_target(target.value, bound, added)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for elt in target.elts:
                    walk_target(elt, bound, added)
            elif isinstance(target, ast.Attribute):
                walk(target.value, bound)
            elif isinstance(target, ast.Subscript):
                walk(target.value, bound)
                walk(target.slice, bound)

        def walk(node: ast.AST, bound: FrozenSet[str]) -> None:
            if isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load) and node.id not in bound:
                    free.add(node.id)
                return
            if isinstance(node, ast.Lambda):
                for d in node.args.defaults + [kd for kd in node.args.kw_defaults if kd is not None]:
                    walk(d, bound)
                inner_bound = bound | frozenset(cls._lambda_param_names(node) | cls._walrus_names_in_expr(node.body))
                walk(node.body, inner_bound)
                return
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                comp_bound = set(bound)
                for gen in node.generators:
                    walk(gen.iter, frozenset(comp_bound))
                    added: Set[str] = set()
                    walk_target(gen.target, frozenset(comp_bound), added)
                    comp_bound.update(added)
                    frozen_comp = frozenset(comp_bound)
                    for if_expr in gen.ifs:
                        walk(if_expr, frozen_comp)
                final_bound = frozenset(comp_bound)
                if isinstance(node, ast.DictComp):
                    walk(node.key, final_bound)
                    walk(node.value, final_bound)
                else:
                    walk(node.elt, final_bound)
                return
            for child in ast.iter_child_nodes(node):
                walk(child, bound)

        walk(expr, initial_bound)
        return free

    def _is_proven_lambda_capture(
        self,
        getter: FunctionInfo,
        name: str,
        self_name: Optional[str],
    ) -> bool:
        if self_name is not None and name == self_name:
            return True
        if self.resolve_proven_function(getter.func_id, name) is not None:
            return True
        if self._is_proven_visible_class_name(getter.func_id, name):
            return True
        if self._is_unshadowed_safe_builtin(getter.func_id, name):
            return True
        if self._is_proven_constant_binding(getter.func_id, name):
            return True
        return False

    def _nested_function_captures_proven(self, func: FunctionInfo) -> bool:
        """Verify a returned nested ``def`` does not capture unproven enclosing variables."""
        if not isinstance(func.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        globals_set, nonlocals_set = self._scope_declarations(func)
        if nonlocals_set:
            return False
        nested_funcs = {
            f.name
            for f in self.index.functions.values()
            if f.parent_scope_id == func.func_id
        }
        nested_classes = {
            c.name
            for c in self.index.classes.values()
            if c.parent_scope_id == func.func_id
        }
        local_bound = frozenset(
            set(func.parameters)
            | func.local_variables
            | nested_funcs
            | nested_classes
        )
        parent_id = func.parent_scope_id or "<module>"
        for node in iter_scope_nodes(func.node.body):
            if isinstance(node, ast.Lambda):
                for d in node.args.defaults + [kd for kd in node.args.kw_defaults if kd is not None]:
                    free = self._collect_free_names_in_expr(d, local_bound)
                    if not all(self._check_nested_capture_name(func, parent_id, n, globals_set) for n in free):
                        return False
                inner_bound = local_bound | frozenset(
                    self._lambda_param_names(node) | self._walrus_names_in_expr(node.body)
                )
                free = self._collect_free_names_in_expr(node.body, inner_bound)
                if not all(self._check_nested_capture_name(func, parent_id, n, globals_set) for n in free):
                    return False
                continue
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                free = self._collect_free_names_in_expr(node, local_bound)
                if not all(self._check_nested_capture_name(func, parent_id, n, globals_set) for n in free):
                    return False
                continue
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in local_bound:
                if not self._check_nested_capture_name(func, parent_id, node.id, globals_set):
                    return False
        return True

    def _check_nested_capture_name(
        self,
        func: FunctionInfo,
        parent_id: str,
        name: str,
        globals_set: Set[str],
    ) -> bool:
        scope_id = "<module>" if name in globals_set else parent_id
        if self.resolve_proven_function(scope_id, name) is not None:
            return True
        if self._is_proven_visible_class_name(scope_id, name):
            return True
        if self._is_unshadowed_safe_builtin(scope_id, name):
            return True
        if self._is_proven_constant_binding(scope_id, name):
            return True
        return False

    def _resolve_callable_expr(
        self,
        getter: FunctionInfo,
        expr: ast.expr,
        outer_cls: ClassInfo,
        outer_exact: bool,
        self_name: Optional[str],
        visiting_names: FrozenSet[str],
    ) -> Tuple[Optional[FunctionInfo], Optional[ast.Lambda]]:
        if isinstance(expr, ast.Name):
            name = expr.id
            if len(visiting_names) >= _MAX_ALIAS_DEPTH or name in visiting_names:
                return None, None
            getter_globals, getter_nonlocals = self._scope_declarations(getter)
            if name in getter_nonlocals:
                return None, None
            if name not in getter_globals and (
                name in getter.local_variables or name in self._bindings(getter.func_id)
            ):
                if name in getter.parameters or name in self._enclosing_nonlocal_mutations(getter.func_id):
                    return None, None
                bindings = self._bindings(getter.func_id).get(name, [])
                if len(bindings) != 1:
                    return None, None
                binding = bindings[0]
                if isinstance(binding, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    nested = [
                        f
                        for f in self.index.functions.values()
                        if f.parent_scope_id == getter.func_id and f.node is binding
                    ]
                    if len(nested) != 1:
                        return None, None
                    target = nested[0]
                    if (
                        target.is_conditional
                        or target.has_unknown_decorator
                        or not self._nested_function_captures_proven(target)
                    ):
                        return None, None
                    return target, None
                if not any(s is binding for s in getter.node.body):
                    return None, None
                if (getattr(binding, "lineno", 0), getattr(binding, "col_offset", 0)) >= (
                    getattr(expr, "lineno", 0),
                    getattr(expr, "col_offset", 0),
                ):
                    return None, None
                rhs: Optional[ast.expr] = None
                if isinstance(binding, ast.Assign) and len(binding.targets) == 1 and isinstance(binding.targets[0], ast.Name):
                    rhs = binding.value
                elif isinstance(binding, ast.AnnAssign) and isinstance(binding.target, ast.Name) and binding.value is not None:
                    rhs = binding.value
                if rhs is None:
                    return None, None
                return self._resolve_callable_expr(
                    getter, rhs, outer_cls, outer_exact, self_name, visiting_names | {name}
                )
            scope_id = "<module>" if name in getter_globals else (getter.parent_scope_id or "<module>")
            target = self.resolve_proven_function(scope_id, name)
            return (target, None) if target is not None else (None, None)

        if isinstance(expr, ast.Attribute):
            attr = expr.attr
            if self.index.is_canonical_builtin_super_receiver(getter.func_id, expr.value):
                if self._patched_all or attr in self._patched_names:
                    return None, None
                target = self.index._resolve_super_method(getter, attr)
                return (target, None) if target is not None else (None, None)
            if isinstance(expr.value, ast.Name) and self_name is not None and expr.value.id == self_name:
                target = self.resolve_proven_method_on_class(
                    outer_cls, attr, exact=outer_exact, kind="instance"
                )
                return (target, None) if target is not None else (None, None)
            rec = self._receiver(getter.func_id, expr.value, frozenset(), frozenset())
            if rec.kind == "unknown" or rec.cls is None:
                return None, None
            target = self.resolve_proven_method_on_class(
                rec.cls, attr, exact=rec.exact, kind=rec.kind
            )
            return (target, None) if target is not None else (None, None)

        if isinstance(expr, ast.Lambda):
            for node in iter_scope_nodes([expr.body]):
                if isinstance(node, (ast.Yield, ast.YieldFrom)):
                    return None, None
            bound = frozenset(self._lambda_param_names(expr) | self._walrus_names_in_expr(expr.body))
            free_names = self._collect_free_names_in_expr(expr.body, bound)
            if not all(
                self._is_proven_lambda_capture(getter, fname, self_name)
                for fname in free_names
            ):
                return None, None
            return None, expr

        return None, None

    # ------------------------------------------------- module-wide pre-scans
    def _scan_module(self) -> None:
        """Collects ``global`` declarations, member patching and attribute writes."""
        if self._tree is None:
            return
        class_names = set(self.index.name_to_classes)
        cls_params: Set[str] = set()
        for func in self.index.functions.values():
            node = func.node
            if (
                func.func_type == "class_method"
                and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and (node.args.posonlyargs or node.args.args)
            ):
                cls_params.add((node.args.posonlyargs + node.args.args)[0].arg)

        def class_like(expr: ast.AST) -> bool:
            if isinstance(expr, ast.Name):
                return expr.id in class_names or expr.id in cls_params
            if isinstance(expr, ast.Attribute):
                return expr.attr == "__class__"
            if isinstance(expr, ast.Call):
                return isinstance(expr.func, ast.Name) and expr.func.id == "type"
            return False

        own_writes: Set[int] = set()  # ``self.name = ...`` targets
        for func in self.index.functions.values():
            node = func.node
            if (
                not (func.parent_scope_id or "").startswith("class:")
                or func.func_type in ("static_method", "class_method")
                or not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                or not (node.args.posonlyargs or node.args.args)
            ):
                continue
            first = (node.args.posonlyargs + node.args.args)[0].arg
            own_writes.update(
                id(n)
                for n in ast.walk(node)
                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == first
            )

        for node in ast.walk(self._tree):
            if isinstance(node, ast.Attribute):
                if isinstance(node.ctx, (ast.Store, ast.Del)):
                    self._stored_names.add(node.attr)
                    if id(node) not in own_writes:
                        self._foreign_stores.add(node.attr)
                if node.attr in ("__dict__", "__setattr__"):
                    self._dynamic_state = True
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == "vars" and node.args:
                    self._dynamic_state = True
                elif node.func.id in ("setattr", "delattr") and len(node.args) >= 2:
                    name_arg = node.args[1]
                    if isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str):
                        self._stored_names.add(name_arg.value)
                        self._foreign_stores.add(name_arg.value)
                    else:
                        self._dynamic_state = True
            if isinstance(node, ast.Global):
                self._global_names.update(node.names)
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                if class_like(node.value):
                    self._patched_names.add(node.attr)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("setattr", "delattr")
                and len(node.args) >= 2
                and class_like(node.args[0])
            ):
                name_arg = node.args[1]
                if isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str):
                    self._patched_names.add(name_arg.value)
                else:
                    self._patched_all = True

        self._compute_nonlocal_mutations()
        self._scan_alias_reflection()

    def _scope_statements(self, scope_id: str) -> List[ast.stmt]:
        if scope_id == "<module>":
            return list(self._tree.body) if isinstance(self._tree, ast.Module) else []
        if scope_id.startswith("class:"):
            klass = self.index.classes.get(scope_id)
            return list(klass.node.body) if klass is not None else []
        func = self.index.functions.get(scope_id)
        if func is not None and isinstance(func.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return list(func.node.body)
        return []

    def _alias_scope_table(
        self, scope_id: str
    ) -> Tuple[Dict[str, List[Tuple[ast.AST, bool]]], Set[str], Set[str]]:
        """All bindings in ``scope_id`` (including nested defs/classes), plus global/nonlocal names."""
        cached = self._scope_alias_tables.get(scope_id)
        if cached is not None:
            return cached
        statements = self._scope_statements(scope_id)
        direct = {id(stmt) for stmt in statements}
        table: Dict[str, List[Tuple[ast.AST, bool]]] = {}
        globals_in_scope: Set[str] = set()
        nonlocals_in_scope: Set[str] = set()
        at_module_or_class = scope_id == "<module>" or scope_id.startswith("class:")
        for node in iter_binding_nodes(statements, eager_annotations=self.index.eager_annotations):
            if isinstance(node, ast.Global):
                globals_in_scope.update(node.names)
                continue
            if isinstance(node, ast.Nonlocal):
                nonlocals_in_scope.update(node.names)
                continue
            if isinstance(node, _DEF_NODES):
                table.setdefault(node.name, []).append((node, id(node) in direct))
                continue
            if at_module_or_class and isinstance(node, ast.AnnAssign) and node.value is None:
                continue  # bare module/class annotations bind nothing
            for bound in bound_names(node):
                table.setdefault(bound, []).append((node, id(node) in direct))
        result = (table, globals_in_scope, nonlocals_in_scope)
        self._scope_alias_tables[scope_id] = result
        return result

    def _parent_non_class_scope(
        self, scope_id: str
    ) -> Tuple[Optional[str], Optional[Tuple[int, int]]]:
        """Nearest enclosing function/module scope above ``scope_id``, skipping class scopes."""
        if scope_id == "<module>":
            return None, None
        if scope_id.startswith("class:"):
            cls = self.index.classes.get(scope_id)
            if cls is None:
                return None, None
            pid = cls.parent_scope_id
            pos: Tuple[int, int] = (cls.lineno, cls.node.col_offset)
        else:
            fn = self.index.functions.get(scope_id)
            if fn is None:
                return None, None
            pid = fn.parent_scope_id
            pos = (fn.lineno, fn.col_offset)
        while pid is not None and pid.startswith("class:"):
            enc_cls = self.index.classes.get(pid)
            if enc_cls is None:
                return None, None
            pos = (enc_cls.lineno, enc_cls.node.col_offset)
            pid = enc_cls.parent_scope_id
        return pid, pos

    def _compute_nonlocal_mutations(self) -> None:
        """Marks enclosing function bindings targeted by ``nonlocal`` in any nested scope."""
        scope_ids = [fid for fid in self.index.functions if fid != "<module>"] + list(
            self.index.classes
        )
        for scope_id in scope_ids:
            _, _, nonlocals_in_scope = self._alias_scope_table(scope_id)
            if not nonlocals_in_scope:
                continue
            for name in nonlocals_in_scope:
                cur, _ = self._parent_non_class_scope(scope_id)
                while cur is not None and cur != "<module>":
                    enc_fn = self.index.functions.get(cur)
                    if enc_fn is None:
                        break
                    enc_table, _, _ = self._alias_scope_table(cur)
                    if name in enc_fn.parameters or name in enc_table:
                        self._nonlocal_mutated.setdefault(cur, set()).add(name)
                        break
                    cur, _ = self._parent_non_class_scope(cur)

    def _owning_scope_for_name(self, scope_id: str, name: str) -> str:
        """The scope that owns ``name`` when referenced from ``scope_id``."""
        if name in self._global_names or scope_id == "<module>":
            return "<module>"
        cur: Optional[str] = scope_id
        while cur is not None and cur != "<module>":
            if cur.startswith("class:"):
                cur, _ = self._parent_non_class_scope(cur)
                continue
            fn = self.index.functions.get(cur)
            if fn is None:
                break
            table, globals_in_scope, nonlocals_in_scope = self._alias_scope_table(cur)
            if name in globals_in_scope:
                return "<module>"
            if name not in nonlocals_in_scope and (name in fn.parameters or name in table):
                return cur
            cur, _ = self._parent_non_class_scope(cur)
        return "<module>"

    def _scan_alias_reflection(self) -> None:
        """Collects reflective namespace/attribute mutations that invalidate descriptor aliases."""
        if self._tree is None:
            return
        if (
            self.index._has_dynamic_globals_mutation
            or self.index._has_dynamic_sys_modules_mutation
        ):
            self._reflection_all = True

        func_nodes = {
            id(f.node): f.func_id
            for f in self.index.functions.values()
            if f.func_id != "<module>"
        }
        class_nodes = {id(c.node): c.class_id for c in self.index.classes.values()}
        dict_mutators = frozenset({"update", "setdefault", "pop", "popitem", "clear"})
        ns_aliases: Dict[Tuple[str, str], str] = {}

        def ns_kind(expr: ast.AST, scope_id: str) -> Optional[str]:
            if isinstance(expr, ast.Name):
                owner = self._owning_scope_for_name(scope_id, expr.id)
                return ns_aliases.get((owner, expr.id)) or ns_aliases.get(("<module>", expr.id))
            if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
                fname = expr.func.id
                if not expr.args and not expr.keywords and fname in ("globals", "locals", "vars"):
                    if fname == "globals" or scope_id == "<module>":
                        return "globals"
                    return f"locals:{scope_id}"
            if (
                isinstance(expr, ast.Attribute)
                and expr.attr == "modules"
                and self.index.resolve_origin(expr) == "sys.modules"
            ):
                return "sys_modules"
            return None

        def is_sys_modules_entry(expr: ast.AST, scope_id: str) -> bool:
            return isinstance(expr, ast.Subscript) and ns_kind(expr.value, scope_id) == "sys_modules"

        def record_ns_mutation(kind: str, const_key: Optional[str]) -> None:
            if kind == "sys_modules":
                self._reflection_all = True
                return
            target_scope = "<module>" if kind == "globals" else kind.split(":", 1)[1]
            if const_key is not None:
                self._reflected_bindings.add((target_scope, const_key))
            else:
                self._reflection_all = True

        def record_dict_target(target: ast.AST, scope_id: str) -> None:
            if is_sys_modules_entry(target, scope_id):
                self._reflection_all = True
                return
            if not isinstance(target, ast.Name):
                return
            cls = self._resolve_descriptor_class_ref(
                scope_id, target, None, frozenset(), check_reflection=False
            )
            if cls is not None:
                self._descriptor_class_patched_all.add(cls.class_id)
                self._patched_all = True
                return
            owner = self._owning_scope_for_name(scope_id, target.id)
            self._reflected_bindings.add((owner, target.id))

        def walk(node: ast.AST, scope_id: str) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                child_scope = (
                    class_nodes.get(id(node))
                    if isinstance(node, ast.ClassDef)
                    else func_nodes.get(id(node))
                )
                for field, value in ast.iter_fields(node):
                    target_scope = (child_scope or scope_id) if field == "body" else scope_id
                    if isinstance(value, ast.AST):
                        walk(value, target_scope)
                    elif isinstance(value, list):
                        for item in value:
                            if isinstance(item, ast.AST):
                                walk(item, target_scope)
                return

            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        kind = ns_kind(node.value, scope_id)
                        if kind is not None:
                            owner = self._owning_scope_for_name(scope_id, target.id)
                            ns_aliases[(owner, target.id)] = kind
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                if isinstance(node.target, ast.Name):
                    kind = ns_kind(node.value, scope_id)
                    if kind is not None:
                        owner = self._owning_scope_for_name(scope_id, node.target.id)
                        ns_aliases[(owner, node.target.id)] = kind

            if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                if is_sys_modules_entry(node.value, scope_id):
                    self._reflected_bindings.add(("<module>", node.attr))
                elif isinstance(node.value, ast.Name):
                    if node.attr == "__class__":
                        owner = self._owning_scope_for_name(scope_id, node.value.id)
                        self._reflected_bindings.add((owner, node.value.id))
                    cls = self._resolve_descriptor_class_ref(
                        scope_id, node.value, None, frozenset(), check_reflection=False
                    )
                    if cls is not None:
                        self._descriptor_class_patches.setdefault(cls.class_id, set()).add(
                            node.attr
                        )
                elif node.attr == "__class__":
                    self._reflection_all = True
            elif isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
                kind = ns_kind(node.value, scope_id)
                const_key = (
                    node.slice.value
                    if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str)
                    else None
                )
                if kind is not None:
                    record_ns_mutation(kind, const_key)
                elif isinstance(node.value, ast.Attribute) and node.value.attr == "__dict__":
                    record_dict_target(node.value.value, scope_id)
                elif (
                    isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == "vars"
                    and len(node.value.args) == 1
                ):
                    record_dict_target(node.value.args[0], scope_id)
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id in ("eval", "exec"):
                    self._reflection_all = True
                elif (
                    isinstance(node.func, ast.Name)
                    and node.func.id in ("setattr", "delattr")
                    and len(node.args) >= 2
                ):
                    target = node.args[0]
                    name_arg = node.args[1]
                    const_attr = (
                        name_arg.value
                        if isinstance(name_arg, ast.Constant) and isinstance(name_arg.value, str)
                        else None
                    )
                    if is_sys_modules_entry(target, scope_id):
                        if const_attr is not None:
                            self._reflected_bindings.add(("<module>", const_attr))
                        else:
                            self._reflection_all = True
                    elif isinstance(target, ast.Name):
                        cls = self._resolve_descriptor_class_ref(
                            scope_id, target, None, frozenset(), check_reflection=False
                        )
                        if cls is not None:
                            if const_attr is not None:
                                self._descriptor_class_patches.setdefault(
                                    cls.class_id, set()
                                ).add(const_attr)
                                if target.id != cls.name:
                                    self._patched_names.add(const_attr)
                            else:
                                self._descriptor_class_patched_all.add(cls.class_id)
                                self._patched_all = True
                        else:
                            owner = self._owning_scope_for_name(scope_id, target.id)
                            self._reflected_bindings.add((owner, target.id))
                elif (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in dict_mutators
                ):
                    kind = ns_kind(node.func.value, scope_id)
                    if kind is not None:
                        record_ns_mutation(kind, None)
                    elif (
                        isinstance(node.func.value, ast.Attribute)
                        and node.func.value.attr == "__dict__"
                    ):
                        record_dict_target(node.func.value.value, scope_id)
                    elif (
                        isinstance(node.func.value, ast.Call)
                        and isinstance(node.func.value.func, ast.Name)
                        and node.func.value.func.id == "vars"
                        and len(node.func.value.args) == 1
                    ):
                        record_dict_target(node.func.value.args[0], scope_id)
                for arg in list(node.args) + [kw.value for kw in node.keywords]:
                    if ns_kind(arg, scope_id) is not None:
                        self._reflection_all = True

            for child in ast.iter_child_nodes(node):
                walk(child, scope_id)

        walk(self._tree, "<module>")

    # ------------------------------------------------------- receiver evidence
    def _receiver(
        self,
        caller_id: str,
        expr: ast.AST,
        shadowed: FrozenSet[str],
        visiting: FrozenSet[str],
    ) -> _Receiver:
        if isinstance(expr, ast.Name):
            return self._name_receiver(caller_id, expr.id, shadowed, visiting)
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id not in shadowed:
            constructed = self._constructed_class(caller_id, expr.func.id)
            if constructed is not None:
                return _Receiver("instance", constructed, exact=True)
        return _UNKNOWN

    def _name_receiver(
        self,
        caller_id: str,
        name: str,
        shadowed: FrozenSet[str],
        visiting: FrozenSet[str],
    ) -> _Receiver:
        if name in shadowed or name in visiting:
            return _UNKNOWN
        caller = self.index.functions.get(caller_id)
        if caller is None:
            return _UNKNOWN
        at_module = caller_id == "<module>"

        if name not in caller.local_variables:
            # A free variable: only a source class name is established, and
            # then it denotes the class object, not an instance.
            if name in self._global_names:
                return _UNKNOWN
            cls = self.index.resolve_visible_class(caller_id, name)
            if cls is not None and not self.index.has_dynamic_class_creation(cls):
                return _Receiver("class", cls)
            return _UNKNOWN
        if at_module and name in self._global_names:
            return _UNKNOWN

        evidence: List[_Receiver] = []
        unproven = False

        if isinstance(caller.node, (ast.FunctionDef, ast.AsyncFunctionDef)) and name in caller.parameters:
            param = self._parameter_evidence(caller, name)
            if param is None:
                unproven = True
            else:
                evidence.append(param)

        for binding in self._bindings(caller_id).get(name, []):
            found = self._binding_evidence(caller_id, name, binding, shadowed, visiting | {name})
            if found is None:
                unproven = True
            elif found.kind != "none":
                evidence.append(found)

        if unproven or not evidence:
            return _UNKNOWN
        if any(e.cls is None for e in evidence) or len({e.kind for e in evidence}) != 1:
            return _UNKNOWN
        first = evidence[0].cls
        if any(e.cls is not first for e in evidence):
            return _Receiver("unknown", reason="ambiguous_receiver", candidates=tuple(e.cls for e in evidence))
        return _Receiver(evidence[0].kind, first, exact=all(e.exact for e in evidence))

    def _parameter_evidence(self, caller: FunctionInfo, name: str) -> Optional[_Receiver]:
        node = caller.node
        assert isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        args = node.args
        positional = args.posonlyargs + args.args
        in_class = bool(caller.parent_scope_id and caller.parent_scope_id.startswith("class:"))

        is_first = in_class and bool(positional) and positional[0].arg == name
        if is_first and caller.has_unknown_decorator:
            return None  # an unknown decorator may change what the first argument is
        owner = self.index.classes.get(caller.parent_scope_id) if is_first else None
        if is_first and owner is not None and (
            caller.func_type != "static_method" or caller.name in _IMPLICIT_CLASS_FIRST_PARAMETER
        ):
            if caller.func_type == "class_method" or caller.name in _IMPLICIT_CLASS_FIRST_PARAMETER:
                if self.index.has_dynamic_class_creation(owner):
                    return None
                return _Receiver("class", owner)
            return _Receiver("instance", owner, exact=False)

        for arg in positional + args.kwonlyargs:
            if arg.arg == name and arg.annotation is not None:
                cls = self._annotation_class(caller.func_id, arg.annotation)
                if cls is not None:
                    return _Receiver("instance", cls, exact=False)
        return None

    def _annotation_class(self, scope_id: str, annotation: ast.AST) -> Optional[ClassInfo]:
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            text = annotation.value.strip()
            if not text or len(text) > _MAX_ANNOTATION_TEXT:
                return None
            try:
                parsed = ast.parse(text, mode="eval").body
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                return None
            annotation = parsed
        if not isinstance(annotation, ast.Name) or annotation.id in self._global_names:
            return None
        return self.index.resolve_visible_class(scope_id, annotation.id)

    def _binding_evidence(
        self,
        caller_id: str,
        name: str,
        binding: ast.AST,
        shadowed: FrozenSet[str],
        visiting: FrozenSet[str],
    ) -> Optional[_Receiver]:
        """Evidence one binding gives ``name``; ``None`` when it removes all evidence."""
        if isinstance(binding, ast.Assign):
            if not all(isinstance(t, ast.Name) for t in binding.targets):
                return None
            value = self._receiver(caller_id, binding.value, shadowed, visiting)
            if value.kind == "instance" and value.cls is not None:
                return value
            return None
        if isinstance(binding, ast.AnnAssign):
            if not isinstance(binding.target, ast.Name):
                return None
            declared = self._annotation_class(caller_id, binding.annotation)
            if declared is None:
                return None
            if binding.value is None:
                return _Receiver("instance", declared, exact=False)
            value = self._receiver(caller_id, binding.value, shadowed, visiting)
            if value.kind == "instance" and value.cls is not declared:
                return None
            return _Receiver("instance", declared, exact=False)
        return None

    def _bindings(self, caller_id: str) -> Dict[str, List[ast.AST]]:
        """Every node that binds a name directly in ``caller_id``'s own scope."""
        cached = self._scope_bindings.get(caller_id)
        if cached is not None:
            return cached
        caller = self.index.functions.get(caller_id)
        if caller_id == "<module>":
            statements = self.index.module_statements
        elif caller is not None and isinstance(caller.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            statements = caller.node.body
        else:
            statements = []
        table: Dict[str, List[ast.AST]] = {}
        for node in iter_binding_nodes(statements, eager_annotations=self.index.eager_annotations):
            if isinstance(node, _DEF_NODES):
                table.setdefault(node.name, []).append(node)
                continue
            if isinstance(node, ast.AnnAssign) and node.value is None and caller_id == "<module>":
                continue  # a bare module-level annotation binds nothing
            for bound in bound_names(node):
                table.setdefault(bound, []).append(node)
        self._scope_bindings[caller_id] = table
        return table

    def _constructed_class(self, caller_id: str, name: str) -> Optional[ClassInfo]:
        """The class ``name(...)`` instantiates, only when no hook can substitute another object."""
        cls = self.index.resolve_visible_class(caller_id, name)
        if cls is None or name in self._global_names:
            return None
        hierarchy, complete = self._hierarchy(cls)
        if not complete:
            return None
        for klass in hierarchy:
            if self.index.has_dynamic_class_creation(klass) or klass.has_wildcard_import:
                return None
            if self._bindings_in_class(klass).get("__new__"):
                return None
        return cls

    # ------------------------------------------------------------- hierarchy
    def _hierarchy(self, cls: ClassInfo, depth: int = 0) -> Tuple[List[ClassInfo], bool]:
        """The statically known head of ``cls``'s method resolution order and whether it is complete.

        The head always starts with ``cls``. ``complete`` is False when a base
        is imported, computed, shadowed, redefined or the C3 merge fails, in
        which case members of the unknown part cannot be ruled out.
        """
        cached = self._hierarchies.get(cls.class_id)
        if cached is not None:
            return cached
        result = self._compute_hierarchy(cls, depth)
        self._hierarchies[cls.class_id] = result
        return result

    def _compute_hierarchy(self, cls: ClassInfo, depth: int) -> Tuple[List[ClassInfo], bool]:
        if depth >= _MAX_HIERARCHY_DEPTH or cls.is_conditional:
            return [cls], False
        bases: List[ClassInfo] = []
        for base_expr in cls.node.bases:
            if isinstance(base_expr, ast.Name) and base_expr.id == "object" and self._object_is_builtin():
                continue
            base = self.index.resolve_base_class(cls, base_expr, allow_dynamic_modifiers=True)
            if base is None or base.class_id == cls.class_id:
                return [cls], False
            bases.append(base)
        if not bases:
            return [cls], True
        sequences: List[List[ClassInfo]] = []
        for base in bases:
            head, complete = self._hierarchy(base, depth + 1)
            if not complete:
                return [cls], False
            sequences.append(list(head))
        sequences.append(list(bases))
        merged = self._c3_merge(sequences)
        if merged is None:
            return [cls], False
        return [cls] + merged, True

    @staticmethod
    def _c3_merge(sequences: List[List[ClassInfo]]) -> Optional[List[ClassInfo]]:
        result: List[ClassInfo] = []
        sequences = [list(s) for s in sequences if s]
        while sequences:
            for seq in sequences:
                candidate = seq[0]
                if not any(candidate in other[1:] for other in sequences):
                    break
            else:
                return None
            result.append(candidate)
            for seq in sequences:
                if seq[0] is candidate:
                    del seq[0]
            sequences = [s for s in sequences if s]
        return result

    def _is_external_base(self, expr: ast.AST) -> bool:
        """True when ``expr`` can never evaluate to a class this source defines.

        That holds for a built-in or never-bound name, an imported name or
        attribute, and a subscript or call of one (``Generic[T]``,
        ``namedtuple(...)``). A name the source binds itself (an alias) or a
        call of a source function may evaluate to one of its classes.
        """
        if isinstance(expr, ast.Subscript):
            return self._is_external_base(expr.value)
        if isinstance(expr, ast.Call):
            return self._is_external_base(expr.func)
        if isinstance(expr, ast.Name) and expr.id not in self.index.name_origins:
            return True
        return self.index.resolve_origin(expr) is not None

    def _object_is_builtin(self) -> bool:
        return "object" not in self.index.name_origins and "object" not in self.index.name_to_classes

    # --------------------------------------------------------- member lookup
    def _resolve_member(
        self, cls: ClassInfo, attr: str, access: str, *, exact: bool, strict: bool = True
    ) -> PropertyAccess:
        """``strict`` is off for a name no class wraps in a property or descriptor:
        any class binding of it is then an ordinary attribute."""
        hook = _ACCESS_HOOKS[access]
        if self._patched_all or attr in self._patched_names:
            return PropertyAccess(reason="class_patched")
        if access != "getter" and hook in self._patched_names:
            return PropertyAccess(reason="class_patched")
        if not exact and self._may_be_overridden(cls, attr):
            return PropertyAccess(reason="possible_override")
        if not exact and access != "getter" and self._may_be_overridden(cls, hook):
            return PropertyAccess(reason="possible_override")
        hierarchy, complete = self._hierarchy(cls)
        if not exact and self._is_structural(hierarchy):
            return PropertyAccess(reason="incomplete_hierarchy")
        bound = any(self._bindings_in_class(k).get(attr) for k in hierarchy)
        if bound and not strict:
            return NO_ACCESSOR
        if access != "getter" and any(self._is_frozen_dataclass(k) for k in hierarchy):
            return PropertyAccess(reason="custom_setattr")
        found = self._search(hierarchy, complete, attr, access, hook=hook)
        if access != "getter" or bound or found.is_unresolved:
            return found
        return self._getattr_fallback(cls, hierarchy, attr, exact=exact)

    def _is_frozen_dataclass(self, klass: ClassInfo) -> bool:
        """True unless a ``dataclass`` decorator provably leaves ``frozen`` off."""
        return any(
            isinstance(decorator, ast.Call)
            and self.index.resolve_origin(decorator.func) == "dataclasses.dataclass"
            and any(
                kw.arg is None
                or (kw.arg == "frozen" and not (isinstance(kw.value, ast.Constant) and not kw.value.value))
                for kw in decorator.keywords
            )
            for decorator in klass.node.decorator_list
        )

    # -------------------------------------------- __getattr__ and descriptors
    def _may_reach_getattr(self, cls: ClassInfo, exact: bool) -> bool:
        return any(
            owner is cls
            or self._may_derive_from(cls, owner, 0)
            or (not exact and self._may_derive_from(owner, cls, 0))
            for owner in self._getattr_classes
        )

    def _getattr_fallback(
        self, cls: ClassInfo, hierarchy: List[ClassInfo], attr: str, *, exact: bool
    ) -> PropertyAccess:
        """What runs for a name that no class in the complete ``hierarchy`` binds."""
        if attr.startswith("__") and attr.endswith("__"):
            return NO_ACCESSOR  # ``object`` supplies these
        if not exact and self._may_be_overridden(cls, "__getattr__"):
            return PropertyAccess(reason="possible_override")
        if not any(self._bindings_in_class(k).get("__getattr__") for k in hierarchy):
            return NO_ACCESSOR
        if self._set_by_init(hierarchy, attr):
            return NO_ACCESSOR
        if self._dynamic_state or attr in self._stored_names:
            return PropertyAccess(reason="instance_attribute")
        return self._special_method(hierarchy, "__getattr__")

    def _set_by_init(self, hierarchy: List[ClassInfo], attr: str) -> bool:
        """Whether the effective ``__init__`` always assigns ``self.attr``."""
        for klass in hierarchy:
            if not self._bindings_in_class(klass).get("__init__"):
                continue
            infos = self.index.class_methods.get((klass.class_id, "__init__"), [])
            if len(infos) != 1 or infos[0].has_unknown_decorator or not infos[0].positional_parameters:
                return False
            first = infos[0].positional_parameters[0]
            return any(
                isinstance(target, ast.Attribute)
                and target.attr == attr
                and isinstance(target.value, ast.Name)
                and target.value.id == first
                for stmt in infos[0].node.body
                if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None
                for target in (stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target])
            )
        return False

    def _special_method(
        self, hierarchy: List[ClassInfo], name: str, func_types: Tuple[str, ...] = ("method",)
    ) -> PropertyAccess:
        """The plain method ``name`` that implicit lookup finds in ``hierarchy``."""
        if self._patched_all or name in self._stored_names:
            return PropertyAccess(reason="class_patched")
        for klass in hierarchy:
            bindings = self._bindings_in_class(klass).get(name)
            if not bindings:
                continue
            infos = self.index.class_methods.get((klass.class_id, name), [])
            if (
                len(bindings) == 1
                and bindings[0][1]
                and len(infos) == 1
                and infos[0].node is bindings[0][0]
                and infos[0].func_type in func_types
                and not infos[0].node.decorator_list
            ):
                return PropertyAccess(accessor=infos[0])
            return PropertyAccess(reason="dynamic_member")
        return NO_ACCESSOR

    @staticmethod
    def _is_simple_alias_assign(stmt: ast.AST) -> bool:
        if isinstance(stmt, ast.Assign):
            return len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
        if isinstance(stmt, ast.AnnAssign):
            return isinstance(stmt.target, ast.Name) and stmt.value is not None
        return False

    def _scope_has_wildcard_import(self, scope_id: str) -> bool:
        if scope_id == "<module>":
            return self.index._has_module_wildcard_import
        if scope_id.startswith("class:"):
            cls = self.index.classes.get(scope_id)
            return cls.has_wildcard_import if cls is not None else True
        fn = self.index.functions.get(scope_id)
        return fn.has_wildcard_import if fn is not None else True

    def _resolve_descriptor_class_ref(
        self,
        scope_id: str,
        expr: ast.AST,
        use_pos: Optional[Tuple[int, int]],
        visiting: FrozenSet[Tuple[str, str]],
        *,
        check_reflection: bool = True,
    ) -> Optional[ClassInfo]:
        """Resolves ``expr`` (class name or alias chain) to a unique unconditional source class."""
        if not isinstance(expr, ast.Name):
            return None
        if check_reflection and self._reflection_all:
            return None
        name = expr.id
        cur_scope: Optional[str] = scope_id
        cur_pos = use_pos
        while cur_scope is not None:
            if self._scope_has_wildcard_import(cur_scope):
                return None
            if name in self._global_names:
                return None
            if check_reflection and (cur_scope, name) in self._reflected_bindings:
                return None
            if name in self._nonlocal_mutated.get(cur_scope, ()):
                return None

            table, globals_in_scope, nonlocals_in_scope = self._alias_scope_table(cur_scope)
            if name in globals_in_scope:
                return None
            if name in nonlocals_in_scope:
                cur_scope, cur_pos = self._parent_non_class_scope(cur_scope)
                continue

            if not cur_scope.startswith("class:") and cur_scope != "<module>":
                fn = self.index.functions.get(cur_scope)
                if fn is None or name in fn.parameters:
                    return None

            bindings = table.get(name)
            if not bindings:
                cur_scope, cur_pos = self._parent_non_class_scope(cur_scope)
                continue

            if len(bindings) != 1 or not bindings[0][1]:
                return None
            stmt = bindings[0][0]
            bind_pos = (stmt.lineno, getattr(stmt, "col_offset", 0))
            if cur_pos is not None and bind_pos >= cur_pos:
                return None
            if isinstance(stmt, ast.ClassDef) and not cur_scope.startswith("class:"):
                for cls in self.index.name_to_classes.get(name, []):
                    if cls.node is stmt and not cls.is_conditional:
                        return cls
                return None
            if self._is_simple_alias_assign(stmt):
                key = (cur_scope, name)
                if key in visiting:
                    return None
                return self._resolve_descriptor_class_ref(
                    cur_scope,
                    stmt.value,
                    bind_pos,
                    visiting | {key},
                    check_reflection=check_reflection,
                )
            return None
        return None

    def _resolve_descriptor_instance_expr(
        self,
        scope_id: str,
        expr: ast.AST,
        use_pos: Optional[Tuple[int, int]],
        visiting: FrozenSet[Tuple[str, str]],
    ) -> Optional[ClassInfo]:
        """Resolves a class-body descriptor RHS or alias chain to its source descriptor class."""
        if self._reflection_all:
            return None
        if isinstance(expr, ast.Call):
            call_pos = (expr.lineno, getattr(expr, "col_offset", 0))
            return self._resolve_descriptor_class_ref(scope_id, expr.func, call_pos, visiting)
        if not isinstance(expr, ast.Name):
            return None
        name = expr.id
        cur_scope: Optional[str] = scope_id
        cur_pos = use_pos
        while cur_scope is not None:
            if self._scope_has_wildcard_import(cur_scope):
                return None
            if name in self._global_names or (cur_scope, name) in self._reflected_bindings:
                return None
            if name in self._nonlocal_mutated.get(cur_scope, ()):
                return None

            table, globals_in_scope, nonlocals_in_scope = self._alias_scope_table(cur_scope)
            if name in globals_in_scope:
                return None
            if name in nonlocals_in_scope:
                cur_scope, cur_pos = self._parent_non_class_scope(cur_scope)
                continue

            if not cur_scope.startswith("class:") and cur_scope != "<module>":
                fn = self.index.functions.get(cur_scope)
                if fn is None or name in fn.parameters:
                    return None

            bindings = table.get(name)
            if not bindings:
                cur_scope, cur_pos = self._parent_non_class_scope(cur_scope)
                continue

            if len(bindings) != 1 or not bindings[0][1]:
                return None
            stmt = bindings[0][0]
            bind_pos = (stmt.lineno, getattr(stmt, "col_offset", 0))
            if cur_pos is not None and bind_pos >= cur_pos:
                return None
            if self._is_simple_alias_assign(stmt):
                key = (cur_scope, name)
                if key in visiting:
                    return None
                return self._resolve_descriptor_instance_expr(
                    cur_scope, stmt.value, bind_pos, visiting | {key}
                )
            return None
        return None

    def _is_statically_constructed_descriptor(self, descriptor: ClassInfo) -> bool:
        """True when ``descriptor(...)`` has no custom allocator or dynamic class modifiers."""
        if descriptor.name in self._global_names:
            return False
        hierarchy, complete = self._hierarchy(descriptor)
        if not complete:
            return False
        for klass in hierarchy:
            if self.index.has_dynamic_class_creation(klass) or klass.has_wildcard_import:
                return False
            if self._bindings_in_class(klass).get("__new__"):
                return False
            if "__new__" in self._descriptor_class_patches.get(klass.class_id, ()):
                return False
            if klass.class_id in self._descriptor_class_patched_all:
                return False
        return True

    def _descriptor_class(self, klass: ClassInfo, node: ast.AST) -> Optional[ClassInfo]:
        """The source class with ``__get__`` that a class-body assignment instantiates or aliases."""
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
            return None
        cls: Optional[ClassInfo] = None
        if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name):
            cls = self.index.resolve_visible_class(klass.class_id, node.value.func.id)
        if cls is None:
            use_pos = (node.value.lineno, getattr(node.value, "col_offset", 0))
            cls = self._resolve_descriptor_instance_expr(
                klass.class_id, node.value, use_pos, frozenset()
            )
        if cls is None:
            return None
        hierarchy, _ = self._hierarchy(cls)
        if any(self._bindings_in_class(k).get("__get__") for k in hierarchy):
            return cls
        return None

    def _descriptor_get(
        self, klass: ClassInfo, descriptor: ClassInfo, node: ast.AST, attr: str
    ) -> PropertyAccess:
        if isinstance(node, ast.Assign) and not (
            len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
        ):
            return PropertyAccess(reason="dynamic_member")
        if isinstance(node, ast.AnnAssign) and not isinstance(node.target, ast.Name):
            return PropertyAccess(reason="dynamic_member")
        if not self._is_statically_constructed_descriptor(descriptor):
            return PropertyAccess(reason="custom_descriptor")
        hierarchy, _ = self._hierarchy(descriptor)
        if any(
            k.class_id in self._descriptor_class_patched_all
            or bool(
                self._descriptor_class_patches.get(k.class_id, set())
                & {"__get__", "__set__", "__delete__", "__getattribute__"}
            )
            for k in hierarchy
        ):
            return PropertyAccess(reason="class_patched")
        data = any(
            self._bindings_in_class(k).get(hook) for k in hierarchy for hook in ("__set__", "__delete__")
        )
        # A data descriptor wins over the instance, so ``self.attr = ...`` only
        # calls ``__set__``; a write elsewhere may replace it through an alias.
        if data and attr in self._foreign_stores:
            return PropertyAccess(reason="class_patched")
        if not data and (self._dynamic_state or attr in self._stored_names):
            return PropertyAccess(reason="instance_attribute")
        return self._special_method(hierarchy, "__get__")

    def _is_structural(self, hierarchy: List[ClassInfo]) -> bool:
        """True for a ``typing.Protocol`` class: any conforming class may be passed for it."""
        for klass in hierarchy:
            for base in klass.node.bases:
                origin = self.index.resolve_origin(base)
                if origin in ("typing.Protocol", "typing_extensions.Protocol"):
                    return True
                if isinstance(base, ast.Subscript):  # Protocol[T]
                    origin = self.index.resolve_origin(base.value)
                    if origin in ("typing.Protocol", "typing_extensions.Protocol"):
                        return True
        return False

    def _search(
        self,
        hierarchy: List[ClassInfo],
        complete: bool,
        attr: str,
        access: str,
        *,
        hook: Optional[str],
    ) -> PropertyAccess:
        for klass in hierarchy:
            if self.index.has_dynamic_class_creation(klass):
                return PropertyAccess(reason="dynamic_class")
            if klass.has_wildcard_import:
                return PropertyAccess(reason="dynamic_member")
            if hook and self._bindings_in_class(klass).get(hook):
                return PropertyAccess(
                    reason="dynamic_attribute" if access == "getter" else "custom_setattr"
                )
        for klass in hierarchy:
            found = self._member_in_class(klass, attr, access)
            if found is not None:
                return found
        if not complete:
            return PropertyAccess(reason="incomplete_hierarchy")
        return NO_ACCESSOR  # an ordinary instance attribute, or absent: no accessor runs

    def _member_in_class(self, klass: ClassInfo, attr: str, access: str) -> Optional[PropertyAccess]:
        """How ``klass``'s own body binds ``attr``; ``None`` when it does not bind it."""
        bindings = self._bindings_in_class(klass).get(attr)
        if not bindings:
            return None
        if any(not direct for _, direct in bindings):
            return PropertyAccess(reason="dynamic_member")
        nodes = [node for node, _ in bindings]
        if access == "getter" and len(nodes) == 1:
            descriptor = self._descriptor_class(klass, nodes[0])
            if descriptor is not None:
                return self._descriptor_get(klass, descriptor, nodes[0], attr)

        defs = [n for n in nodes if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        if len(defs) != len(nodes):
            if len(nodes) == 1 and self._is_plain_class_attribute(nodes[0]):
                return NO_ACCESSOR
            return PropertyAccess(reason="dynamic_member")

        infos = {id(i.node): i for i in self.index.class_methods.get((klass.class_id, attr), [])}
        found: Dict[str, List[FunctionInfo]] = {"getter": [], "setter": [], "deleter": []}
        plains = 0
        for node in defs:
            info = infos.get(id(node))
            if info is None:
                return PropertyAccess(reason="dynamic_member")
            kind = self._classify_def(node, info, attr)
            if kind == "getter":
                if found["setter"] or found["deleter"]:
                    return PropertyAccess(reason="redefined_member")
                found["getter"].append(info)
            elif kind in ("setter", "deleter"):
                if not found["getter"]:
                    return PropertyAccess(reason="redefined_member")
                found[kind].append(info)
            elif kind == "plain":
                plains += 1
            elif kind == "replace":
                return PropertyAccess(reason="redefined_member")
            else:
                return PropertyAccess(reason="custom_descriptor")

        if plains:
            return NO_ACCESSOR if len(defs) == 1 else PropertyAccess(reason="redefined_member")
        if len(found["getter"]) != 1 or len(found[access]) > 1:
            return PropertyAccess(reason="redefined_member")
        if not found[access]:
            return NO_ACCESSOR  # a property without this accessor raises AttributeError
        return PropertyAccess(accessor=found[access][0])

    @staticmethod
    def _is_plain_class_attribute(node: ast.AST) -> bool:
        """A literal value or nested class can never be a descriptor."""
        if isinstance(node, ast.ClassDef):
            return True
        if isinstance(node, ast.Assign):
            return len(node.targets) == 1 and isinstance(node.value, ast.Constant)
        if isinstance(node, ast.AnnAssign):
            return isinstance(node.value, ast.Constant)
        return False

    def _classify_def(self, node: ast.AST, info: FunctionInfo, attr: str) -> str:
        decorators = node.decorator_list
        if (
            len(decorators) == 1
            and isinstance(decorators[0], ast.Attribute)
            and isinstance(decorators[0].value, ast.Name)
            and decorators[0].value.id == attr
        ):
            if decorators[0].attr in ("setter", "deleter"):
                return decorators[0].attr
            if decorators[0].attr == "getter":
                return "replace"
        if info.has_unknown_decorator:
            return "descriptor"
        if info.func_type == "property":
            return "getter"
        return "plain"

    def _bindings_in_class(self, klass: ClassInfo) -> Dict[str, List[Tuple[ast.AST, bool]]]:
        """Names bound by ``klass``'s body, each with whether the binding is a direct statement of it."""
        cached = self._class_bindings.get(klass.class_id)
        if cached is not None:
            return cached
        direct = {id(stmt) for stmt in klass.node.body}
        table: Dict[str, List[Tuple[ast.AST, bool]]] = {}
        for node in iter_binding_nodes(klass.node.body, eager_annotations=self.index.eager_annotations):
            if isinstance(node, _DEF_NODES):
                table.setdefault(node.name, []).append((node, id(node) in direct))
                continue
            if isinstance(node, ast.AnnAssign) and node.value is None:
                continue  # a bare class annotation binds nothing
            for bound in bound_names(node):
                table.setdefault(bound, []).append((node, id(node) in direct))
        self._class_bindings[klass.class_id] = table
        return table

    # ------------------------------------------------- subclass overriding
    def _may_be_overridden(self, cls: ClassInfo, attr: str) -> bool:
        """Whether a source subclass of ``cls`` binds ``attr``.

        A declared type (annotation, ``self``) names the class, but the object
        may be an instance of any subclass, whose own binding would then win.
        """
        key = (cls.class_id, attr)
        cached = self._override_cache.get(key)
        if cached is not None:
            return cached
        result = any(
            other.class_id != cls.class_id
            and self._may_derive_from(other, cls, 0)
            and self._intercepts(other, cls, attr, 0)
            for other in self.index.classes.values()
        )
        self._override_cache[key] = bool(result)
        return bool(result)

    def _intercepts(self, klass: ClassInfo, cls: ClassInfo, attr: str, depth: int) -> bool:
        """Whether an instance of ``klass`` (a possible subclass of ``cls``) may find ``attr`` before ``cls``.

        ``klass`` itself, a base that derives from ``cls``, or any base listed
        ahead of the first such base can precede ``cls`` in the method
        resolution order (``class Child(Mixin, Base)`` reaches ``Mixin`` first).
        A base this source does not fully define cannot be ruled out there.
        """
        key = (klass.class_id, cls.class_id, attr)
        cached = self._intercept_cache.get(key)
        if cached is not None:
            return cached
        self._intercept_cache[key] = False  # a cycle cannot add a new interceptor
        result = self._compute_intercepts(klass, cls, attr, depth)
        self._intercept_cache[key] = result
        return result

    def _compute_intercepts(self, klass: ClassInfo, cls: ClassInfo, attr: str, depth: int) -> bool:
        if self._bindings_in_class(klass).get(attr):
            return True
        if depth >= _MAX_HIERARCHY_DEPTH:
            return True
        leading_seen = False
        for base_expr in klass.node.bases:
            if isinstance(base_expr, ast.Name) and base_expr.id == "object" and self._object_is_builtin():
                continue
            base = self.index.resolve_base_class(klass, base_expr, allow_dynamic_modifiers=True)
            if base is not None:
                leads = base.class_id == cls.class_id or self._may_derive_from(base, cls, 0)
                if leads:
                    leading_seen = True
                    if base.class_id != cls.class_id and self._intercepts(base, cls, attr, depth + 1):
                        return True
                    continue
                if not leading_seen:
                    head, complete = self._hierarchy(base)
                    if not complete or any(self._bindings_in_class(k).get(attr) for k in head):
                        return True
                continue
            if self._is_external_base(base_expr) and leading_seen:
                continue  # an external base listed after the leading base follows ``cls``
            return True
        return False

    def _may_derive_from(self, klass: ClassInfo, ancestor: ClassInfo, depth: int) -> bool:
        """Conservatively: could ``ancestor`` be in ``klass``'s method resolution order?"""
        key = (klass.class_id, ancestor.class_id)
        cached = self._derive_cache.get(key)
        if cached is not None:
            return cached
        self._derive_cache[key] = False  # a cycle cannot add a new ancestor
        result = self._compute_may_derive_from(klass, ancestor, depth)
        self._derive_cache[key] = result
        return result

    def _compute_may_derive_from(self, klass: ClassInfo, ancestor: ClassInfo, depth: int) -> bool:
        if depth >= _MAX_HIERARCHY_DEPTH:
            return True
        for base_expr in klass.node.bases:
            if isinstance(base_expr, ast.Name) and base_expr.id == "object" and self._object_is_builtin():
                continue
            base = self.index.resolve_base_class(klass, base_expr, allow_dynamic_modifiers=True)
            if base is not None:
                if base.class_id == ancestor.class_id or self._may_derive_from(base, ancestor, depth + 1):
                    return True
                continue
            # An imported or built-in base can never be this module's class;
            # a name this source binds itself (an alias) or any computed
            # expression might be.
            if not self._is_external_base(base_expr):
                return True
        return False

    # ---------------------------------------------------------------- super()
    def _resolve_super(self, caller_id: str, attr: str) -> PropertyAccess:
        caller = self.index.functions.get(caller_id)
        if caller is None or not caller.parent_scope_id or not caller.parent_scope_id.startswith("class:"):
            return PropertyAccess(reason="unproven_receiver")
        if caller.func_type == "class_method":
            return NO_ACCESSOR  # ``super().prop`` on a class does not run the instance getter
        if caller.func_type == "static_method" or caller.has_unknown_decorator:
            return PropertyAccess(reason="unproven_receiver")
        current = self.index.classes.get(caller.parent_scope_id)
        if current is None:
            return PropertyAccess(reason="unproven_receiver")
        if self._patched_all or attr in self._patched_names:
            return PropertyAccess(reason="class_patched")
        if self.index.has_dynamic_class_creation(current):
            return PropertyAccess(reason="dynamic_class")
        if current.class_id in self.index._mi_affected_classes:
            return PropertyAccess(reason="incomplete_hierarchy")
        hierarchy, complete = self._hierarchy(current)
        return self._search(hierarchy[1:], complete, attr, "getter", hook=None)

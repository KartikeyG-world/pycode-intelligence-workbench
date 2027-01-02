"""Conservative, static receiver evidence shared by call graph and cost model.

Names are resolved using all bindings in their execution scope. This intentionally
does not select one branch or execute a constructor; anything conflicting remains
unknown. Source-class resolution here is limited to direct methods; inherited
dispatch belongs to the call index's MRO resolver.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Optional

from app.analyzers.function_index import FunctionIndex, FunctionInfo, bound_names, iter_binding_nodes

CONTAINER_METHODS = {
    "list": frozenset({"append", "extend", "pop", "insert", "remove", "clear",
                       "index", "count", "sort", "reverse", "copy"}),
    "dict": frozenset({"pop", "clear", "copy", "get", "keys", "values", "items", "update", "popitem", "setdefault"}),
    "set": frozenset({"pop", "remove", "clear", "copy", "update", "add", "discard"}),
    "deque": frozenset({"append", "appendleft", "extend", "extendleft", "pop", "popleft",
                        "insert", "remove", "clear", "count", "index", "reverse", "copy", "rotate"}),
    "tuple": frozenset({"count", "index"}),
}
BUILTIN_CONTAINER_METHODS = frozenset().union(*CONTAINER_METHODS.values())

_ORIGINS = {
    "builtins.list": "list", "builtins.dict": "dict", "builtins.set": "set",
    "builtins.tuple": "tuple", "collections.deque": "deque",
    "builtins.sorted": "list",
}
_ANNOTATIONS = {
    origin: kind for origin, kind in _ORIGINS.items() if origin != "builtins.sorted"
} | {"typing.List": "list", "typing.Dict": "dict", "typing.Set": "set",
     "typing.Tuple": "tuple", "typing.Deque": "deque"}

# Issue #204: abstract collection interfaces. Each entry lists only the
# operations the interface itself declares, so an abstract annotation is
# recognised as a container receiver without borrowing a concrete data
# structure's bounds. ``collections.abc`` and the matching ``typing`` aliases
# resolve to the same contract; the built-in ``typing.Set``/``typing.List``
# aliases keep their concrete kinds above.
ABSTRACT_CONTAINER_METHODS = {
    "abc.Sequence": frozenset({"count", "index"}),
    "abc.MutableSequence": frozenset({"count", "index", "append", "extend", "insert",
                                      "pop", "remove", "clear", "reverse"}),
    "abc.Mapping": frozenset({"get", "keys", "values", "items"}),
    "abc.MutableMapping": frozenset({"get", "keys", "values", "items", "pop",
                                      "popitem", "setdefault", "clear", "update"}),
    "abc.Set": frozenset(),
    "abc.MutableSet": frozenset({"add", "discard", "remove", "pop", "clear"}),
}
_ABSTRACT_ANNOTATIONS = {}
for _interface in ("Sequence", "MutableSequence", "Mapping", "MutableMapping",
                   "MutableSet"):
    _ABSTRACT_ANNOTATIONS["collections.abc." + _interface] = "abc." + _interface
    _ABSTRACT_ANNOTATIONS["typing." + _interface] = "abc." + _interface
_ABSTRACT_ANNOTATIONS["collections.abc.Set"] = "abc.Set"
_ABSTRACT_ANNOTATIONS["typing.AbstractSet"] = "abc.Set"

# An interface is also overridden by a source subclass of a narrower one: a
# Window that derives MutableSequence can override every Sequence operation.
_ABSTRACT_SUBCLASSES = {
    "abc.Sequence": {"abc.Sequence", "abc.MutableSequence"},
    "abc.MutableSequence": {"abc.MutableSequence"},
    "abc.Mapping": {"abc.Mapping", "abc.MutableMapping"},
    "abc.MutableMapping": {"abc.MutableMapping"},
    "abc.Set": {"abc.Set", "abc.MutableSet"},
    "abc.MutableSet": {"abc.MutableSet"},
}


# Marks a call proven to construct ``collections.deque`` (issue #341).
DEQUE_CONSTRUCTOR = "collections.deque()"


@dataclass(frozen=True)
class Receiver:
    kind: str
    basis: str
    assumed: bool = False


class ContainerReceivers:
    def __init__(self, index: FunctionIndex):
        self.index = index
        self._bindings = {}
        self._names = {}
        self._class_mentions = {}
        self._tree = index.module_func.node if index.module_func is not None else ast.Module(body=[], type_ignores=[])
        self._attribute_writes = {
            n.attr for n in ast.walk(self._tree)
            if isinstance(n, ast.Attribute) and isinstance(n.ctx, (ast.Store, ast.Del))
        }
        self._escaping_names = {name for n in ast.walk(self._tree)
                                if isinstance(n, (ast.Global, ast.Nonlocal)) for name in n.names}
        self._dynamic_mutation = any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id in {"setattr", "delattr", "globals", "locals", "vars", "exec", "eval"}
            for n in ast.walk(self._tree)
        ) or any(
            isinstance(n, ast.Attribute) and n.attr in {"__dict__", "__class__"}
            for n in ast.walk(self._tree)
        )

    def _scope_bindings(self, scope: str):
        if scope not in self._bindings:
            info = self.index.functions[scope]
            nodes = {}
            for n in iter_binding_nodes(info.node.body, eager_annotations=self.index.eager_annotations):
                names = bound_names(n)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names = [n.name]
                elif isinstance(n, (ast.Global, ast.Nonlocal)):
                    names = n.names
                for name in names:
                    nodes.setdefault(name, []).append(n)
            self._bindings[scope] = nodes
        return self._bindings[scope]

    def _origin(self, node, scope_node=None):
        # resolve_origin checks all bindings, imports and wildcard imports.
        # Do not trust an origin made opaque by a dynamic namespace operation.
        # With a scope node it follows lexical scope, so a local import in an
        # unrelated function cannot supply the name.
        return None if self._dynamic_mutation else self.index.resolve_origin(node, scope_node)

    def _scope_info(self, scope: str):
        """The index entry for a scope id, function or class alike."""
        info = self.index.functions.get(scope)
        if info is None:
            info = self.index.classes.get(scope)
        return info

    def _evaluation_node(self, scope: str, local: bool):
        """The scope node an annotation is evaluated in, or None if unknown.

        Python evaluates a parameter or return annotation in the scope that
        encloses the ``def``: the module for a module-level function, the class
        body for a method, and the enclosing function for a nested one. A local
        variable annotation is evaluated in its own function body. Handing that
        node to ``resolve_origin`` lets the index decide what the name means
        there, using every binding form the language allows - parameters,
        assignments, ``for``/``with``/``except`` targets, imports, nested
        ``def``/``class`` names, assignment expressions, ``global``/``nonlocal``
        and ``del`` - instead of a second, hand-written list of them.
        """
        info = self._scope_info(scope)
        if info is None:
            return None
        if local:
            return info.node
        parent = info.parent_scope_id
        if parent is None or parent == "<module>":
            module = self.index.module_func
            return module.node if module is not None else None
        parent_info = self._scope_info(parent)
        return parent_info.node if parent_info is not None else None

    @staticmethod
    def _root_name(node):
        """The plain name an annotation expression is reached through.

        ``Sequence`` is its own root, ``t.Sequence`` is reached through ``t``,
        and the subscript of ``t.Sequence[int]`` is peeled before this is asked.
        ``None`` means the expression is not a name or an attribute chain.
        """
        while isinstance(node, ast.Attribute):
            node = node.value
        return node.id if isinstance(node, ast.Name) else None

    def _class_body_mentions(self, class_node: ast.ClassDef):
        """Names a class body mentions, and whether it binds a value for them.

        ``True`` means the class namespace holds, or may hold, a value: an
        assignment, an import, a ``def``/``class`` name, a ``for``/``with``/
        ``except`` target, an assignment expression, ``del`` or a ``match``
        capture. ``False`` means the body only annotates the name, which binds
        nothing at class scope but still makes the name local to the class body
        for Python's own lookup.
        """
        cached = self._class_mentions.get(id(class_node))
        if cached is not None:
            return cached
        mentions = {}
        for node in iter_binding_nodes(
                class_node.body, eager_annotations=self.index.eager_annotations):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names, binds = [node.name], True
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                names, binds = node.names, True
            else:
                names = bound_names(node)
                binds = not (isinstance(node, ast.AnnAssign) and node.value is None)
            for name in names:
                mentions[name] = mentions.get(name, False) or binds
        self._class_mentions[id(class_node)] = mentions
        return mentions

    def _source_class(self, scope: str, node: ast.AST):
        if not isinstance(node, ast.Name) or self._dynamic_mutation or self.index.wildcard_import_positions:
            return None
        candidates = self.index.name_to_classes.get(node.id, [])
        if len(candidates) != 1 or node.id in self.index.name_to_funcs:
            return None
        cls = candidates[0]
        # Only an unconditional module class with no competing bindings. This
        # deliberately avoids inferring class identities from nested namespaces.
        if (cls.parent_scope_id != "<module>" or cls.is_conditional
                or self.index._has_dynamic_class_modifiers(cls)
                or cls.node.bases or cls.node.keywords or cls.node.decorator_list
                or cls.has_wildcard_import):
            return None
        for info in self.index.functions.values():
            if node.id in info.parameters:
                return None
            if any(n is not cls.node for n in self._scope_bindings(info.func_id).get(node.id, [])):
                return None
        if scope == "<module>" and cls.lineno >= getattr(node, "lineno", 0):
            return None
        return cls

    def is_deque_constructor(self, call: ast.Call) -> bool:
        return self._origin(call.func) == "collections.deque"

    def _annotation(self, scope, node, local=False):
        if node is None:
            return None
        target = node.value if isinstance(node, ast.Subscript) else node
        # The name that decides what an annotation means is the root of the
        # expression: ``Sequence``, the ``t`` of ``t.Sequence``, and the ``t`` of
        # ``t.Sequence[int]`` once the subscript is peeled. A quoted forward
        # reference, a union, a call or a tuple is not a name this model follows,
        # so it proves nothing rather than guessing.
        if not isinstance(target, (ast.Name, ast.Attribute)):
            return None
        evaluated_in = self._evaluation_node(scope, local)
        if evaluated_in is None:
            return None
        root = self._root_name(target)
        if root is None:
            return None
        if (isinstance(evaluated_in, ast.ClassDef)
                and self._class_body_mentions(evaluated_in).get(root) is False):
            # The class body only annotates this name, so it binds no value there.
            # Python still makes the name local to the class body, and its lookup
            # is the class namespace and then the module, never the function that
            # contains the class. With no value in the class namespace, the module
            # is what the annotation means.
            module = self.index.module_func
            if module is None:
                return None
            evaluated_in = module.node
        origin = self._origin(target, evaluated_in)
        if origin in _ANNOTATIONS:
            return Receiver(_ANNOTATIONS[origin], "declared type annotation", True)
        if origin in _ABSTRACT_ANNOTATIONS:
            kind = _ABSTRACT_ANNOTATIONS[origin]
            # A visible subclass of the interface may override the operation
            # with work the interface does not describe.
            if self._subclass_possible(kind):
                return None
            return Receiver(kind, f"declared {kind.split('.', 1)[1]} interface annotation", True)
        cls = self._source_class(scope, node)
        if cls is not None:
            return Receiver(cls.class_id, "declared source-class annotation", True)
        return None

    def expression(self, scope: str, node: ast.AST, depth=0) -> Optional[Receiver]:
        if depth > 8 or node is None:
            return None
        for types, kind in (
            ((ast.List, ast.ListComp), "list"), ((ast.Dict, ast.DictComp), "dict"),
            ((ast.Set, ast.SetComp), "set"), ((ast.Tuple,), "tuple"),
        ):
            if isinstance(node, types):
                return Receiver(kind, f"{kind} literal or comprehension")
        if isinstance(node, ast.Call):
            origin = self._origin(node.func)
            if origin in _ORIGINS:
                return Receiver(_ORIGINS[origin], f"{origin} constructor/result")
            cls = self._source_class(scope, node.func)
            # A custom allocator could return a different object.
            if cls is not None and not self.index.class_methods.get((cls.class_id, "__new__")):
                return Receiver(cls.class_id, "source-class constructor")
        if isinstance(node, ast.BinOp):
            # Existing analyzer models list repetition as list when one operand
            # is a literal; its type assumption is explicitly disclosed.
            if isinstance(node.op, ast.Mult) and (
                isinstance(node.left, (ast.List, ast.ListComp))
                or isinstance(node.right, (ast.List, ast.ListComp))
            ):
                return Receiver("list", "modeled list repetition", True)
            if isinstance(node.op, ast.Add) and isinstance(node.left, (ast.List, ast.ListComp)):
                return Receiver("list", "modeled list concatenation", True)
        if isinstance(node, ast.Name):
            return self._name(scope, node, depth + 1)
        return None

    def _name(self, scope, read, depth):
        name = read.id
        if depth > 8 or name in self._escaping_names or self._dynamic_mutation:
            return None
        position = (read.lineno, read.col_offset)
        key = (scope, name, depth, position)
        if key in self._names:
            return self._names[key]
        info = self.index.functions[scope]
        evidence = []
        arguments = getattr(info.node, "args", None)
        if arguments is not None:
            if arguments.kwarg and arguments.kwarg.arg == name:
                evidence.append(Receiver("dict", "**kwargs parameter"))
            elif arguments.vararg and arguments.vararg.arg == name:
                evidence.append(Receiver("tuple", "*args parameter"))
            else:
                for arg in arguments.posonlyargs + arguments.args + arguments.kwonlyargs:
                    if arg.arg == name:
                        evidence.append(self._annotation(scope, arg.annotation))
        established = bool(evidence)
        top_level = set(info.node.body)
        augments = []
        for node in self._scope_bindings(scope).get(name, []):
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in node.targets
            ):
                evidence.append(self.expression(scope, node.value, depth + 1))
                established |= node in top_level and (node.lineno, node.col_offset) < position
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                # An annotation never replaces conflicting or unknown RHS.
                if node.value is not None:
                    evidence.append(self._annotation(scope, node.annotation, local=True))
                    evidence.append(self.expression(scope, node.value, depth + 1))
                    established |= node in top_level and (node.lineno, node.col_offset) < position
                else:
                    # A bare annotation does not create a value.
                    continue
            elif isinstance(node, ast.AugAssign):
                augments.append(node)
            else:
                evidence.append(None)
        result = None
        if established and evidence and all(e is not None for e in evidence) and all(
            e.kind == evidence[0].kind for e in evidence
        ):
            kind = evidence[0].kind
            # Only exact list += and *= preserve the container type; an
            # annotated receiver may implement an overriding operator.
            if not augments or (kind == "list" and all(
                isinstance(n.op, (ast.Add, ast.Mult)) for n in augments
            ) and not any(e.assumed for e in evidence)):
                result = Receiver(kind, "; ".join(dict.fromkeys(e.basis for e in evidence)),
                                  any(e.assumed for e in evidence))
        self._names[key] = result
        return result

    def _subclass_possible(self, type_name):
        # A visible subclass can override the annotated dispatch target.
        # Conservatively reject any source subclass of the declared name, any
        # that reaches it through an import alias or a generic subscript such as
        # ``S[int]``, and any that derives a narrower interface of the same
        # family, since that class can override the operation too.
        wanted = _ABSTRACT_SUBCLASSES.get(type_name, {type_name})
        for cls in self.index.classes.values():
            for base in cls.node.bases:
                target = base.value if isinstance(base, ast.Subscript) else base
                origin = self._origin(target)
                if origin is not None:
                    if _ANNOTATIONS.get(origin) == type_name:
                        return True
                    if _ABSTRACT_ANNOTATIONS.get(origin) in wanted:
                        return True
                if isinstance(target, ast.Name) and target.id == type_name:
                    return True
                if isinstance(target, ast.Attribute) and target.attr == type_name:
                    return True
        return False

    def method(self, scope: str, call: ast.Call) -> tuple[Optional[Receiver], Optional[FunctionInfo]]:
        if not isinstance(call.func, ast.Attribute) or call.func.attr not in BUILTIN_CONTAINER_METHODS:
            return None, None
        receiver = self.expression(scope, call.func.value)
        if receiver is None:
            return None, None
        method = call.func.attr
        if receiver.kind in CONTAINER_METHODS:
            if method not in CONTAINER_METHODS[receiver.kind]:
                return None, None
            if receiver.assumed and (self._subclass_possible(receiver.kind) or self._dynamic_mutation):
                return None, None
            return receiver, None
        if receiver.kind in ABSTRACT_CONTAINER_METHODS:
            if method not in ABSTRACT_CONTAINER_METHODS[receiver.kind] or self._dynamic_mutation:
                return None, None
            return receiver, None
        cls = self.index.classes.get(receiver.kind)
        if cls is None or self._dynamic_mutation or method in self._attribute_writes:
            return None, None
        if receiver.assumed and self._subclass_possible(cls.name):
            return None, None
        if any(cls.is_rebound(name) or self.index.class_methods.get((cls.class_id, name))
               for name in ("__getattribute__", "__getattr__", "__new__")):
            return None, None
        methods = self.index.class_methods.get((cls.class_id, method), [])
        if (cls.is_rebound(method) or len(methods) != 1
                or methods[0].is_conditional or methods[0].node.decorator_list):
            return None, None
        return None, methods[0]

    def _class_subclasses_builtin(self, cls, type_name: str) -> bool:
        return any(
            isinstance(base, ast.Name) and base.id == type_name
            or isinstance(base, ast.Attribute) and base.attr == type_name
            or _ANNOTATIONS.get(self._origin(base)) == type_name
            for base in cls.node.bases
        )

    def _name_has_deque_hint(self, scope: str, name: str) -> bool:
        """Return True when any annotation or binding of name references deque."""
        info = self.index.functions.get(scope)
        if info is None:
            return False
        arguments = getattr(info.node, "args", None)
        if arguments is not None:
            for arg in arguments.posonlyargs + arguments.args + arguments.kwonlyargs:
                if arg.arg == name:
                    ann = self._annotation(scope, arg.annotation)
                    if ann is not None and ann.kind == "deque":
                        return True
        for node in self._scope_bindings(scope).get(name, []):
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in node.targets
            ):
                expr = self.expression(scope, node.value, 1)
                if expr is not None and expr.kind == "deque":
                    return True
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                ann = self._annotation(scope, node.annotation)
                if ann is not None and ann.kind == "deque":
                    return True
                if node.value is not None:
                    expr = self.expression(scope, node.value, 1)
                    if expr is not None and expr.kind == "deque":
                        return True
        return False

    def deque_subscript_receiver(
        self, scope: str, node: ast.AST
    ) -> tuple[Optional[Receiver], Optional[str]]:
        """Classify a subscript receiver as a proven deque, an unproven deque, or non-deque.

        Returns (receiver, None) for a proven collections.deque, (None, reason)
        when deque evidence is present but invalidated by a subclass, dynamic
        mutation, or conflicting alias, and (None, None) for unrelated receivers.
        """
        if scope not in self.index.functions:
            return None, None
        receiver = self.expression(scope, node)
        if receiver is not None:
            if receiver.kind == "deque":
                if receiver.assumed and self._dynamic_mutation:
                    return (
                        None,
                        "collections.deque subscript receiver cannot be assumed under dynamic namespace mutation",
                    )
                if receiver.assumed and self._subclass_possible("deque"):
                    return (
                        None,
                        "collections.deque annotation may bind a visible deque subclass overriding subscript operations",
                    )
                return receiver, None
            cls = self.index.classes.get(receiver.kind)
            if cls is not None and self._class_subclasses_builtin(cls, "deque"):
                return (
                    None,
                    f"receiver '{cls.name}' subclasses collections.deque and may override subscript operations",
                )
            return None, None
        subclass_name = self._deque_subclass_name(scope, node)
        if subclass_name is not None:
            return (
                None,
                f"receiver '{subclass_name}' subclasses collections.deque and may override subscript operations",
            )
        if isinstance(node, ast.Name) and self._name_has_deque_hint(scope, node.id):
            if self._dynamic_mutation:
                return (
                    None,
                    f"deque receiver '{node.id}' cannot be established under dynamic namespace mutation",
                )
            if node.id in self._escaping_names:
                return (
                    None,
                    f"deque receiver '{node.id}' escapes via global/nonlocal binding and cannot be assumed",
                )
            return (
                None,
                f"subscript receiver '{node.id}' has ambiguous or conflicting bindings involving collections.deque",
            )
        return None, None

    def _deque_subclass_call_name(self, node: ast.AST) -> Optional[str]:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            candidates = self.index.name_to_classes.get(node.func.id, [])
            for cls in candidates:
                if self._class_subclasses_builtin(cls, "deque"):
                    return cls.name
        return None

    def _deque_subclass_name(self, scope: str, node: ast.AST) -> Optional[str]:
        direct = self._deque_subclass_call_name(node)
        if direct is not None:
            return direct
        if isinstance(node, ast.Name):
            for bind in self._scope_bindings(scope).get(node.id, []):
                if isinstance(bind, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == node.id for t in bind.targets
                ):
                    found = self._deque_subclass_call_name(bind.value)
                    if found is not None:
                        return found
                elif isinstance(bind, ast.AnnAssign) and isinstance(bind.target, ast.Name) and bind.value is not None:
                    found = self._deque_subclass_call_name(bind.value)
                    if found is not None:
                        return found
        return None

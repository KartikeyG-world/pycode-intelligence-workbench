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
                        "insert", "remove", "clear", "count", "index", "reverse", "copy"}),
    "tuple": frozenset({"count", "index"}),
    # ``copy`` and ``elements`` are left out: no cost is modelled for them.
    "counter": frozenset({"update", "subtract", "most_common", "get", "keys", "values", "items",
                          "pop", "popitem", "setdefault", "clear"}),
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
     "typing.Tuple": "tuple", "typing.Deque": "deque",
     "collections.Counter": "counter", "typing.Counter": "counter"}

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
# Receiver kind of ``collections.Counter``, and the mark of an operator between
# two proven Counters (issue #370).
COUNTER = "counter"
COUNTER_OPERATOR = "counter_operator"
COUNTER_OPERATORS = (ast.Add, ast.Sub, ast.BitOr, ast.BitAnd)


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

    def scope_bindings(self, scope: str):
        """Binding nodes of each name in one scope."""
        return self._scope_bindings(scope)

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

    def is_counter_constructor(self, scope: str, call: ast.Call) -> bool:
        # Resolved in the calling scope, so an import inside another function
        # or a local name cannot supply the origin.
        return self._origin(call.func, self.index.functions[scope].node) == "collections.Counter"

    def is_counter_operation(self, scope: str, node: ast.AST) -> bool:
        """True for ``a + b`` or ``a += b`` between two proven Counters."""
        if not isinstance(node, (ast.BinOp, ast.AugAssign)) or not isinstance(node.op, COUNTER_OPERATORS):
            return False
        sides = (node.left, node.right) if isinstance(node, ast.BinOp) else (node.target, node.value)
        return all(self._is_counter(self.expression(scope, side)) for side in sides)

    def _is_counter(self, receiver: Optional[Receiver]) -> bool:
        return (receiver is not None and receiver.kind == COUNTER
                and not (receiver.assumed and self._subclass_possible(COUNTER)))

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
            if self.is_counter_constructor(scope, node):
                return Receiver(COUNTER, "collections.Counter constructor/result")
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
            if isinstance(node.op, COUNTER_OPERATORS):
                sides = [self.expression(scope, side, depth + 1) for side in (node.left, node.right)]
                if all(self._is_counter(side) for side in sides):
                    return Receiver(COUNTER, "collections.Counter arithmetic", any(s.assumed for s in sides))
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
        rebuilds = []
        for node in self._scope_bindings(scope).get(name, []):
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in node.targets
            ):
                added = self._added_operand(node.value, name)
                if added is not None:
                    rebuilds.append(added)
                    continue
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
            if rebuilds and not (kind == COUNTER and all(
                self._is_counter(self.expression(scope, value, depth + 1)) for value in rebuilds
            )):
                self._names[key] = None
                return None
            # Only exact list += and *= preserve the container type; an
            # annotated receiver may implement an overriding operator.
            if not augments or (kind == "list" and all(
                isinstance(n.op, (ast.Add, ast.Mult)) for n in augments
            ) and not any(e.assumed for e in evidence)) or (kind == COUNTER and all(
                isinstance(n.op, COUNTER_OPERATORS)
                and self._is_counter(self.expression(scope, n.value, depth + 1)) for n in augments
            )):
                result = Receiver(kind, "; ".join(dict.fromkeys(e.basis for e in evidence)),
                                  any(e.assumed for e in evidence))
        self._names[key] = result
        return result

    @staticmethod
    def _added_operand(value: ast.AST, name: str) -> Optional[ast.expr]:
        """``x`` in ``name = name + x``, which keeps a Counter a Counter."""
        if (isinstance(value, ast.BinOp) and isinstance(value.op, COUNTER_OPERATORS)
                and isinstance(value.left, ast.Name) and value.left.id == name):
            return value.right
        return None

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
            # Unlike the built-in types, Counter is a Python class whose
            # methods can be replaced: ``Counter.update = custom``.
            if receiver.kind == COUNTER and method in self._attribute_writes:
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

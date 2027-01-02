"""Conservative AST-only resolution of exception names for CFG dispatch."""

import ast
import builtins
from collections import Counter, defaultdict
from dataclasses import dataclass


@dataclass(frozen=True)
class ExceptionComposition:
    """Static description of one raised exception or an ExceptionGroup tree.

    ``ancestors`` is the resolved class ancestry tuple. ``children`` is None for a
    single exception and a tuple for an exception group. ``unknown_children`` marks
    a group whose members could not be resolved statically. No user class is
    instantiated or executed.
    """

    ancestors: tuple
    children: tuple["ExceptionComposition", ...] | None = None
    unknown_children: bool = False

    @property
    def is_group(self) -> bool:
        return self.children is not None


# These are trusted interpreter classes. No object from the analyzed program is loaded.
_BUILTINS = {
    name: value
    for name, value in vars(builtins).items()
    if isinstance(value, type) and issubclass(value, BaseException)
}
# Some built-in constructors can reject otherwise literal arguments or return
# another exception type (for example OSError). Keep those calls unresolved.
_SIMPLE_CONSTRUCTORS = {
    "BaseException",
    "Exception",
    "ArithmeticError",
    "AssertionError",
    "AttributeError",
    "EOFError",
    "IndexError",
    "KeyError",
    "LookupError",
    "NameError",
    "NotImplementedError",
    "OverflowError",
    "RuntimeError",
    "StopIteration",
    "StopAsyncIteration",
    "SystemExit",
    "TypeError",
    "UnboundLocalError",
    "ValueError",
    "ZeroDivisionError",
    "KeyboardInterrupt",
}


_BUILTINS_MODULE = object()
_BUILTINS_ATTR = object()


class _Scope(ast.NodeVisitor):
    def __init__(self, node, parent, index):
        self.node = node
        self.initializers: dict[str, ast.Assign | ast.AnnAssign] = {}
        self.loads: Counter[str] | None = None
        self.parent = parent
        self.index = index
        self.is_class = isinstance(node, ast.ClassDef)
        self.bindings: defaultdict[str, list] = defaultdict(list)
        self.star_import = False
        self.direct = set(node.body)
        index.scopes[node] = self

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for arg in ast.iter_child_nodes(node.args):
                if isinstance(arg, ast.arg):
                    self.bindings[arg.arg].append(None)
        for statement in node.body:
            self.visit(statement)

    def _nested(self, node):
        parent = self.parent if self.is_class else self
        _Scope(node, parent, self.index)

    def _visit_header(self, node):
        for field, value in ast.iter_fields(node):
            if field == "body":
                continue
            if isinstance(value, ast.AST):
                self.visit(value)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, ast.AST):
                        self.visit(item)

    def visit_ClassDef(self, node):
        self._visit_header(node)
        self.bindings[node.name].append(node if node in self.direct else None)
        self._nested(node)

    def visit_FunctionDef(self, node):
        self._visit_header(node)
        self.bindings[node.name].append(None)
        self._nested(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Assign(self, node):
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            self.initializers[node.targets[0].id] = node
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        if isinstance(node.target, ast.Name) and node.value is not None:
            self.initializers[node.target.id] = node
        self.generic_visit(node)

    def local_initializer(self, name):
        """Require one binding, one non-escaping use and a dominating assignment."""
        if not isinstance(self.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return None
        stmt = self.initializers.get(name.id)
        if (
            stmt is None
            or len(self.bindings[name.id]) != 1
            or name.id in self.index.externally_bound
            or "*" in self.index.externally_bound
        ):
            return None
        # Count references in closures too, so captured values cannot escape.
        if self.loads is None:
            self.loads = Counter(
                item.id
                for item in ast.walk(self.node)
                if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Load)
            )
        if self.loads[name.id] != 1:
            return None

        # A preceding statement in the same enclosing body dominates the use.
        # In particular, never carry evidence from a try body into its handlers.
        parents = self.index.parents
        owner = parents[stmt]
        child = name
        while child in parents and parents[child] is not owner:
            child = parents[child]
        body = getattr(owner, "body", ())
        if stmt in body and child in body and body.index(stmt) < body.index(child):
            return stmt.value
        return None

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bindings[node.id].append(None)

    def visit_Attribute(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)) and isinstance(
            node.value, ast.Name
        ):
            self.bindings[node.value.id].append(None)
        self.generic_visit(node)

    def visit_Import(self, node):
        for alias in node.names:
            if alias.name == "*":
                self.star_import = True
            elif alias.name == "builtins":
                marker = (_BUILTINS_MODULE, node) if node in self.direct else None
                self.bindings[alias.asname or "builtins"].append(marker)
            else:
                self.bindings[alias.asname or alias.name.split(".")[0]].append(None)

    def visit_ImportFrom(self, node):
        for alias in node.names:
            if alias.name == "*":
                self.star_import = True
            elif node.level == 0 and node.module == "builtins":
                marker = (
                    (_BUILTINS_ATTR, node, alias.name) if node in self.direct else None
                )
                self.bindings[alias.asname or alias.name].append(marker)
            else:
                self.bindings[alias.asname or alias.name].append(None)

    def visit_ExceptHandler(self, node):
        if node.name:
            self.bindings[node.name].append(None)
        self.generic_visit(node)

    def visit_MatchAs(self, node):
        if node.name:
            self.bindings[node.name].append(None)
        self.generic_visit(node)

    visit_MatchStar = visit_MatchAs

    def visit_MatchMapping(self, node):
        if node.rest:
            self.bindings[node.rest].append(None)
        self.generic_visit(node)


class ExceptionTypes:
    def __init__(self, tree):
        self.scopes = {}
        # An explicit global/nonlocal write can affect another lexical scope.
        self.externally_bound = {
            name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Global, ast.Nonlocal))
            for name in node.names
        }
        self.mutated_builtins = set()
        self._collect_dynamic_writes(tree)
        _Scope(tree, None, self)

    # Uses of a namespace dict that only read from it.
    _DICT_READ_METHODS = frozenset(
        {
            "get",
            "keys",
            "values",
            "items",
            "copy",
            "__getitem__",
            "__contains__",
            "__len__",
            "__iter__",
        }
    )
    # Calls that only inspect or (via the setattr/delattr/vars handling below)
    # are already accounted for when given the builtins module.
    _BUILTINS_MODULE_CALLS = frozenset(
        {"setattr", "delattr", "vars", "getattr", "hasattr"}
    )

    @staticmethod
    def _dict_write(node, parents):
        """Classify how a namespace-dict expression is used.

        Returns None for a read-only use, the written key for a subscript
        store/delete with a constant string key, and "*" for anything else
        (mutating methods, augmented assignment, the dict escaping).
        """
        parent = parents.get(node)
        if isinstance(parent, ast.Subscript) and parent.value is node:
            if isinstance(parent.ctx, ast.Load):
                return None
            key = parent.slice
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                return key.value
            return "*"
        if (
            isinstance(parent, ast.Attribute)
            and parent.value is node
            and parent.attr in ExceptionTypes._DICT_READ_METHODS
        ):
            return None
        if (
            isinstance(parent, ast.Compare)
            and node in parent.comparators
            and all(isinstance(op, (ast.In, ast.NotIn)) for op in parent.ops)
        ):
            return None
        return "*"

    def _collect_dynamic_writes(self, tree):
        """Find rebinding that bypasses ordinary name/attribute assignment.

        Writes through `globals()`, `vars()`, `locals()`, `exec`/`eval` or
        `sys.modules` can rebind a module name such as `builtins` or a bare
        exception name; they go to `externally_bound`. Writes to the builtins
        module or its namespace dict go to `mutated_builtins`. Unknown keys
        are recorded as "*", which leaves every affected name unresolved.
        """
        mutated = self.mutated_builtins
        namespace = self.externally_bound
        builtins_aliases = {"builtins"}
        sys_aliases = {"sys"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "builtins":
                        builtins_aliases.add(alias.asname or "builtins")
                    elif alias.name == "sys":
                        sys_aliases.add(alias.asname or "sys")
            elif (
                isinstance(node, ast.ImportFrom)
                and node.level == 0
                and node.module == "sys"
                and any(alias.name == "modules" for alias in node.names)
            ):
                namespace.add("*")
                mutated.add("*")
            elif (
                isinstance(node, ast.ImportFrom)
                and node.level == 0
                and node.module == "builtins"
                and any(alias.name == "__dict__" for alias in node.names)
            ):
                # The namespace dict is now reachable under another name.
                mutated.add("*")

        def is_builtins_dict(expr):
            # `<builtins>.__dict__` or `vars(<builtins>)`
            if isinstance(expr, ast.Attribute):
                return (
                    expr.attr == "__dict__"
                    and isinstance(expr.value, ast.Name)
                    and expr.value.id in builtins_aliases
                )
            return (
                isinstance(expr, ast.Call)
                and isinstance(expr.func, ast.Name)
                and expr.func.id == "vars"
                and len(expr.args) == 1
                and not expr.keywords
                and isinstance(expr.args[0], ast.Name)
                and expr.args[0].id in builtins_aliases
            )

        self.parents = parents = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node

        def is_namespace_dict(expr):
            # `globals()`, `locals()` or `vars()` with no argument.
            return (
                isinstance(expr, ast.Call)
                and isinstance(expr.func, ast.Name)
                and expr.func.id in ("globals", "locals", "vars")
                and not expr.args
                and not expr.keywords
            )

        def is_builtins_module_use_accounted(node):
            # `<builtins>.attr` or `setattr(<builtins>, ...)`-style calls.
            parent = parents.get(node)
            if isinstance(parent, ast.Attribute) and parent.value is node:
                return True
            return (
                isinstance(parent, ast.Call)
                and isinstance(parent.func, ast.Name)
                and parent.func.id in ExceptionTypes._BUILTINS_MODULE_CALLS
                and parent.args
                and parent.args[0] is node
            )

        for node in ast.walk(tree):
            if is_builtins_dict(node):
                key = self._dict_write(node, parents)
                if key is not None:
                    mutated.add(key)
            elif is_namespace_dict(node):
                key = self._dict_write(node, parents)
                if key is not None:
                    namespace.add(key)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("exec", "eval")
            ):
                namespace.add("*")
                mutated.add("*")
            elif (
                isinstance(node, ast.Attribute)
                and node.attr == "modules"
                and isinstance(node.value, ast.Name)
                and node.value.id in sys_aliases
            ):
                # `sys.modules[__name__]` reaches this module's namespace,
                # `sys.modules["builtins"]` the builtins module.
                namespace.add("*")
                mutated.add("*")
            elif isinstance(node, ast.Name) and node.id == "__builtins__":
                mutated.add("*")
            elif (
                isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and node.id in builtins_aliases
                and not is_builtins_module_use_accounted(node)
            ):
                # The module object escapes (`b = builtins`, `f(builtins)`).
                mutated.add("*")
            elif (
                isinstance(node, ast.Attribute)
                and isinstance(node.ctx, (ast.Store, ast.Del))
                and isinstance(node.value, ast.Name)
                and node.value.id in builtins_aliases
            ):
                mutated.add(node.attr)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("setattr", "delattr")
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in builtins_aliases
            ):
                attr_arg = node.args[1] if len(node.args) > 1 else None
                if isinstance(attr_arg, ast.Constant) and isinstance(
                    attr_arg.value, str
                ):
                    mutated.add(attr_arg.value)
                else:
                    mutated.add("*")

    def _resolve_builtin_class(self, name):
        if "*" in self.mutated_builtins or name in self.mutated_builtins:
            return None
        cls = _BUILTINS.get(name)
        if cls is None:
            return None
        return tuple(
            base for base in cls.__mro__ if issubclass(base, BaseException)
        ), cls.__name__ in _SIMPLE_CONSTRUCTORS

    def resolve(self, expression, scope, lineno):
        """Return (ancestor identities, simple constructor) or None."""
        if "*" in self.externally_bound:
            return None
        if isinstance(expression, ast.Attribute) and isinstance(
            expression.value, ast.Name
        ):
            mod_name = expression.value.id
            if mod_name in self.externally_bound:
                return None
            verified = False
            curr = scope
            while curr is not None:
                if curr.star_import:
                    return None
                if mod_name in curr.bindings:
                    bindings = curr.bindings[mod_name]
                    if (
                        len(bindings) == 1
                        and isinstance(bindings[0], tuple)
                        and bindings[0][0] is _BUILTINS_MODULE
                    ):
                        imp_node = bindings[0][1]
                        if imp_node.lineno < lineno:
                            verified = True
                    break
                curr = curr.parent
            if not verified:
                return None
            return self._resolve_builtin_class(expression.attr)

        if (
            not isinstance(expression, ast.Name)
            or expression.id in self.externally_bound
        ):
            return None
        name = expression.id
        while scope is not None:
            if scope.star_import:
                return None
            if name in scope.bindings:
                bindings = scope.bindings[name]
                if len(bindings) != 1 or bindings[0] is None:
                    return None
                binding = bindings[0]
                if isinstance(binding, tuple):
                    if binding[0] is _BUILTINS_ATTR:
                        _, imp_node, attr_name = binding
                        if imp_node.lineno >= lineno:
                            return None
                        return self._resolve_builtin_class(attr_name)
                    return None
                node = binding
                if (
                    node.lineno >= lineno
                    or node.decorator_list
                    or node.keywords
                    or len(node.bases) != 1
                ):
                    return None
                base = self.resolve(node.bases[0], scope, node.lineno)
                if base is None or not all(
                    isinstance(stmt, ast.Pass)
                    or (
                        isinstance(stmt, ast.Expr)
                        and isinstance(stmt.value, ast.Constant)
                        and isinstance(stmt.value.value, str)
                    )
                    for stmt in node.body
                ):
                    return None
                return (node, *base[0]), base[1]
            scope = scope.parent

        return self._resolve_builtin_class(name)

    @staticmethod
    def _is_group_ancestry(ancestors: tuple) -> bool:
        group_base = getattr(builtins, "BaseExceptionGroup", None)
        return group_base is not None and any(
            isinstance(item, type) and issubclass(item, group_base)
            for item in ancestors
        )

    def resolve_handler_types(self, handler, scope) -> tuple[bool, list | None]:
        """Resolve an except/except* handler type list.

        Returns ``(resolved, identities)``. ``resolved`` is False when any type
        expression is unresolved. ``identities`` is None for a catch-all handler.
        """
        if handler.type is None:
            return True, None
        expressions = (
            handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        )
        candidates = [
            self.resolve(expression, scope, handler.lineno)
            for expression in expressions
        ]
        if any(candidate is None for candidate in candidates):
            return False, None
        return True, [candidate[0][0] for candidate in candidates]

    def resolve_except_star_handler_types(
        self, handler, scope
    ) -> tuple[bool, list | None, bool]:
        """Resolve an ``except*`` handler type list and detect invalid group wrappers.

        Returns ``(resolved, identities, invalid_group_wrapper)``. Python raises
        ``TypeError`` when an ``except*`` clause catches an exception-group class,
        so such a clause can never be a successful subgroup match.
        """
        if handler.type is None:
            return True, None, False
        expressions = (
            handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        )
        candidates = [
            self.resolve(expression, scope, handler.lineno)
            for expression in expressions
        ]
        if any(candidate is None for candidate in candidates):
            return False, None, False
        invalid = any(self._is_group_ancestry(candidate[0]) for candidate in candidates)
        return True, [candidate[0][0] for candidate in candidates], invalid

    def _literal_members(self, expr, scope, depth):
        """Return sequence kind and ordered AST elements for transparent operations."""
        if depth > 64:
            return None
        if isinstance(expr, ast.Name) and scope is not None:
            expr = scope.local_initializer(expr)
            if not isinstance(expr, ast.Tuple):
                return None
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            left = self._literal_members(expr.left, scope, depth + 1)
            right = self._literal_members(expr.right, scope, depth + 1)
            if left and right and left[0] is right[0]:
                return left[0], left[1] + right[1]
            return None
        if not isinstance(expr, (ast.List, ast.Tuple)):
            return None
        elements = []
        for item in expr.elts:
            if isinstance(item, ast.Starred):
                expanded = self._literal_members(item.value, scope, depth + 1)
                if expanded is None:
                    return None
                elements.extend(expanded[1])
            else:
                elements.append(item)
        return type(expr), elements

    def resolve_composition(
        self, expression, scope, lineno
    ) -> ExceptionComposition | None:
        return self._composition(expression, scope, lineno, 0)

    def _composition(self, expression, scope, lineno, depth):
        """Resolve static exception trees, bounding chains across local bindings."""
        if depth > 64:
            return None
        if isinstance(expression, ast.Name) and scope is not None:
            value = scope.local_initializer(expression)
            if isinstance(value, ast.Call):
                group = self._composition(value, scope, value.lineno, depth + 1)
                return group if group and group.is_group else None
        if isinstance(expression, ast.Call):
            group_resolved = self.resolve(expression.func, scope, lineno)
            if group_resolved is not None and self._is_group_ancestry(
                group_resolved[0]
            ):
                ancestors = group_resolved[0]
                members = None
                if (
                    not expression.keywords
                    and len(expression.args) == 2
                    and isinstance(expression.args[0], ast.Constant)
                    and isinstance(expression.args[0].value, str)
                ):
                    members = self._literal_members(expression.args[1], scope, 0)
                if not members or not members[1]:
                    return ExceptionComposition(
                        ancestors, children=(), unknown_children=True
                    )
                children = []
                unknown = False
                for element in members[1]:
                    child = self._composition(element, scope, element.lineno, depth + 1)
                    if (
                        isinstance(element, (ast.Name, ast.Attribute))
                        and child
                        and not child.is_group
                    ):
                        # A class alone is not an exception instance.
                        child = None
                    if (
                        child
                        and ancestors[0] is ExceptionGroup
                        and Exception not in child.ancestors
                    ):
                        child = None
                    if child is None:
                        unknown = True
                    else:
                        children.append(child)
                # BaseExceptionGroup automatically narrows to ExceptionGroup
                # when every member derives from Exception.
                if (
                    ancestors[0] is BaseExceptionGroup
                    and not unknown
                    and all(Exception in child.ancestors for child in children)
                ):
                    ancestors = ExceptionGroup.__mro__[:-1]
                return ExceptionComposition(
                    ancestors, tuple(children), unknown_children=unknown
                )
            if expression.keywords or not all(
                isinstance(arg, ast.Constant) for arg in expression.args
            ):
                return None
            resolved = self.resolve(expression.func, scope, lineno)
            if resolved is not None and resolved[1]:
                return ExceptionComposition(resolved[0])
            return None
        resolved = self.resolve(expression, scope, lineno)
        if resolved is not None and resolved[1]:
            return ExceptionComposition(resolved[0])
        return None

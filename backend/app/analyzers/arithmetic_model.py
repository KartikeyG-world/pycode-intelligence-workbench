"""Optional static bit-complexity model for Python integer arithmetic.

The default analyzer uses the unit-cost RAM model, where primitive integer
arithmetic is O(1). This module adds an explicitly selected, zero-execution
bit-complexity model for a documented subset of integer operations.

Model summary (schema version 1.0.0):

* Input-size variables are operand bit lengths in bits. For example ``a``
  denotes ``bit_length(x)`` for an integer parameter ``x``.
* Addition, subtraction, bitwise OR/XOR and comparisons use an upper bound
  of O(l_a + l_b) bit operations (result length is bounded by l_a + l_b).
* Multiplication and floor division/modulo use the schoolbook upper bound
  O(l_a * l_b); a constant-length operand is therefore O(l_a).
* Bitwise AND with a non-negative integer literal mask has a constant result
  bit length bounded by the mask width. A negative constant operand (for
  example ``x & -1``) is not a fixed-width mask: the result keeps the
  input-dependent bit length of the other operand.
* Left shift by a non-negative literal ``k`` costs O(l_a + k) bit operations
  (reported asymptotically as O(l_a) because ``k`` is constant) and has length
  bounded by l_a + k. Right shift by a literal costs O(l_a) and keeps l_a as
  a safe upper bound on the result length.
* Constant-exponent exponentiation uses binary exponentiation with schoolbook
  multiplication: result bit length is at most E * l_a, and for E >= 2 the
  cost upper bound is O(l_a^2) (constant factors from E and log E dropped).
* Integer literals have statically known bit lengths (at least 1 bit).
* Unknown operands, unknown exponents, unknown shift counts, negative or
  non-integer exponents, and arithmetic inside loops with a non-constant
  iteration count are reported as unresolved instead of receiving an invented
  bound.
* Constant coefficients and additive constants are treated as O(1) factors in
  the reported asymptotic bit cost.

No submitted expression is evaluated, compiled, or executed. Only AST
structure and literal values are inspected.
"""

from __future__ import annotations

import ast
import builtins
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from app.analyzers.complexity_classes import ComplexityClass
from app.schemas.analysis import (
    ArithmeticOperationCost,
    ArithmeticUnresolvedCost,
    ARITHMETIC_MODEL_SCHEMA_VERSION,
)

class _LoopBreak(Exception):
    """Raised when a ``break`` statement is encountered during abstract traversal."""


class _LoopContinue(Exception):
    """Raised when a ``continue`` statement is encountered during abstract traversal."""


_MAX_UNROLLED_ITERATIONS = 16
_SUPPORTED_BINOPS = (
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.LShift,
    ast.RShift,
    ast.BitAnd,
    ast.BitOr,
    ast.BitXor,
    ast.Pow,
)
_BINOP_SYMBOLS = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.Div: "/",
    ast.FloorDiv: "//",
    ast.Mod: "%",
    ast.LShift: "<<",
    ast.RShift: ">>",
    ast.BitAnd: "&",
    ast.BitOr: "|",
    ast.BitXor: "^",
    ast.Pow: "**",
}
# Built-ins whose calls the arithmetic model recognizes without inventing a
# bit cost. ``range`` is handled by loop unrolling, ``len`` is treated as a
# proven built-in no-op for integer arithmetic, and ``pow``/``abs`` are
# modelled explicitly.
_KNOWN_BUILTIN_CALLS = frozenset({"pow", "abs", "range"})
_BASE_ASSUMPTIONS = [
    "Input-size variables denote integer bit lengths in bits (for example a = bit_length(x)).",
    "Integer operands are assumed to be Python int values; non-int or unknown runtime types are not modelled.",
    "Bit costs are upper bounds in bit operations under a schoolbook arithmetic model.",
    "Addition, subtraction, bitwise OR/XOR and comparisons are upper-bounded by O(l_a + l_b); multiplication and floor division/modulo by O(l_a * l_b).",
    "Only a non-negative integer literal mask bounds the result width of bitwise AND; a negative constant operand keeps the input-dependent width.",
    "Left shift by a literal k costs O(l_a + k); right shift by a literal costs O(l_a); constant-exponent power costs O(l_a^2) for exponent >= 2 under binary exponentiation.",
    "Integer literals have statically known bit lengths; unknown integers, exponent values, and shift counts are left unresolved instead of receiving invented bounds.",
    "Constant coefficients and additive constants are O(1) asymptotic factors in reported complexity classes.",
]


@dataclass(frozen=True)
class _Bound:
    """Linear upper bound on an integer bit length: const + sum(coeff * var)."""

    const: int
    coeffs: Tuple[Tuple[str, int], ...] = ()

    @classmethod
    def from_int(cls, value: int) -> "_Bound":
        return cls(const=max(1, abs(int(value)).bit_length()))

    @classmethod
    def constant_bits(cls, bits: int) -> "_Bound":
        return cls(const=max(1, int(bits)))

    @classmethod
    def variable(cls, name: str) -> "_Bound":
        return cls(const=0, coeffs=((name, 1),))

    @property
    def variables(self) -> Tuple[str, ...]:
        return tuple(name for name, coeff in self.coeffs if coeff != 0)

    def scaled(self, factor: int) -> "_Bound":
        if factor <= 0:
            return _Bound.constant_bits(1)
        if not self.variables:
            return _Bound.constant_bits(max(1, self.const * factor))
        coeffs = tuple((name, coeff * factor) for name, coeff in self.coeffs)
        return _Bound(const=self.const * factor, coeffs=coeffs)


def _combine_coeffs(
    first: Tuple[Tuple[str, int], ...], second: Tuple[Tuple[str, int], ...]
) -> Tuple[Tuple[str, int], ...]:
    merged: Dict[str, int] = {}
    for name, coeff in first:
        merged[name] = merged.get(name, 0) + coeff
    for name, coeff in second:
        merged[name] = merged.get(name, 0) + coeff
    return tuple(sorted((name, coeff) for name, coeff in merged.items() if coeff != 0))


def _sum_bounds(left: _Bound, right: _Bound) -> _Bound:
    coeffs = _combine_coeffs(left.coeffs, right.coeffs)
    if not coeffs:
        return _Bound.constant_bits(max(1, left.const + right.const + 1))
    return _Bound(const=left.const + right.const, coeffs=coeffs)


def _mul_bounds(left: _Bound, right: _Bound) -> _Bound:
    coeffs = _combine_coeffs(left.coeffs, right.coeffs)
    if not coeffs:
        return _Bound.constant_bits(max(1, left.const + right.const))
    return _Bound(const=left.const + right.const, coeffs=coeffs)


def _format_bound(bound: _Bound, *, asymptotic: bool = False) -> str:
    terms: List[str] = []
    for name, coeff in bound.coeffs:
        if coeff == 0:
            continue
        if asymptotic:
            terms.append(name)
        else:
            terms.append(name if coeff == 1 else f"{coeff}{name}")
    if not terms:
        return "1" if asymptotic else str(max(1, bound.const))
    if not asymptotic and bound.const > 0:
        terms.append(str(bound.const))
    return " + ".join(terms)


def _linear_factor(bound: _Bound) -> Optional[str]:
    """Asymptotic linear factor, or None when the bound is constant."""
    variables = bound.variables
    if not variables:
        return None
    if len(variables) == 1:
        return variables[0]
    return "(" + " + ".join(variables) + ")"


@dataclass(frozen=True)
class _Cost:
    expression: str
    degree: int
    variables: Tuple[str, ...] = ()


def _linear_cost(*bounds: _Bound) -> _Cost:
    variables = sorted({name for bound in bounds for name in bound.variables})
    if not variables:
        return _Cost("1", 0, ())
    return _Cost(" + ".join(variables), 1, tuple(variables))


def _product_cost(*bounds: _Bound) -> _Cost:
    factors: List[Tuple[str, Tuple[str, ...]]] = []
    for bound in bounds:
        variables = bound.variables
        if not variables:
            continue
        expr = variables[0] if len(variables) == 1 else "(" + " + ".join(variables) + ")"
        factors.append((expr, variables))
    if not factors:
        return _Cost("1", 0, ())
    all_vars = tuple(sorted({v for _, variables in factors for v in variables}))
    if len(factors) == 1:
        return _Cost(factors[0][0], 1, all_vars)
    expressions = [expr for expr, _ in factors]
    if len(set(expressions)) == 1:
        base = expressions[0].strip("()")
        if len(expressions) == 2:
            expr = f"{base}²" if len(factors[0][1]) == 1 else f"({base})²"
        else:
            expr = f"{base}^{len(expressions)}" if len(factors[0][1]) == 1 else f"({base})^{len(expressions)}"
    else:
        expr = "*".join(expressions)
    return _Cost(expr, len(factors), all_vars)


def _combine_costs(costs: List[_Cost]) -> _Cost:
    non_constant = [cost for cost in costs if cost.degree > 0]
    if not non_constant:
        return _Cost("1", 0, ())
    # Preserve terms that are not asymptotically dominated. Dropping a
    # lower-degree term in an independent variable would produce an invalid
    # upper bound (for example O(a²) for O(a² + b)).  Lower-degree linear
    # terms are split so that a variable already covered by a higher-degree
    # term does not create a redundant summand (O(a² + a + b) -> O(a² + b)).
    non_constant_sorted = sorted(non_constant, key=lambda item: item.degree, reverse=True)
    max_degree = non_constant_sorted[0].degree
    higher_vars: Set[str] = set()
    for cost in non_constant_sorted:
        if cost.degree == max_degree:
            higher_vars.update(cost.variables)
    covered_vars: Set[str] = set(higher_vars)
    terms: List[str] = []
    variables: Set[str] = set()
    # Max-degree terms are always kept in full.
    for cost in non_constant_sorted:
        if cost.degree != max_degree:
            continue
        if cost.expression not in terms:
            terms.append(cost.expression)
        variables.update(cost.variables)
    # Lower-degree terms: keep only variables not already covered by a
    # higher-degree term.  Degree-1 (linear) terms can be split by variable;
    # higher-degree products are kept or dropped as a whole.
    for cost in non_constant_sorted:
        if cost.degree == max_degree:
            continue
        cost_vars = set(cost.variables)
        uncovered = cost_vars - covered_vars
        if not uncovered:
            continue
        if cost.degree == 1:
            term = " + ".join(sorted(uncovered))
        else:
            term = cost.expression
        if term not in terms:
            terms.append(term)
        variables.update(uncovered if cost.degree == 1 else cost_vars)
        covered_vars.update(cost_vars)
    if not terms:
        terms = [non_constant_sorted[0].expression]
        variables.update(non_constant_sorted[0].variables)
    return _Cost(" + ".join(terms), max_degree, tuple(sorted(variables)))


@dataclass
class _Value:
    kind: str = "unknown"  # "int", "bool", "other", "unknown"
    bound: Optional[_Bound] = None
    const_value: Optional[int] = None

    @staticmethod
    def unknown() -> "_Value":
        return _Value("unknown")

    @property
    def is_int(self) -> bool:
        return self.kind == "int" and self.bound is not None


@dataclass
class ArithmeticScopeResult:
    """Bit-complexity findings for one lexical scope."""

    assumptions: List[str] = field(default_factory=list)
    operations: List[ArithmeticOperationCost] = field(default_factory=list)
    unresolved: List[ArithmeticUnresolvedCost] = field(default_factory=list)
    limitations: List[str] = field(default_factory=list)
    input_bit_length_variables: Dict[str, str] = field(default_factory=dict)
    bit_complexity_class: Optional[ComplexityClass] = None
    has_integer_arithmetic: bool = False

    @property
    def complete(self) -> bool:
        return self.has_integer_arithmetic and not self.unresolved and self.bit_complexity_class is not None


def _unparse(node: ast.AST) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return type(node).__name__



class ArithmeticModelAnalyzer:
    """Scans one module or function scope without executing submitted code."""

    def __init__(
        self,
        user_function_names: Optional[Set[str]] = None,
        shadowed_names: Optional[Set[str]] = None,
    ) -> None:
        self._var_letters = "abcdefghijklmnopqrstuvwxyz"
        self._user_function_names: Set[str] = set(user_function_names or ())
        # Names bound in this scope, enclosing lexical scopes, or the module.
        # Supplied by the operation analyzer so built-in origin checks see
        # module-level and enclosing-scope rebindings as well as locals.
        self._initial_shadowed_names: Set[str] = set(shadowed_names or ())

    def _annotation_allows_int(self, annotation: Optional[ast.AST]) -> bool:
        if annotation is None:
            return True
        if isinstance(annotation, ast.Name):
            if annotation.id != "int":
                return False
            # Reject a module- or scope-level rebinding of the built-in int type.
            return "int" not in self._bound_names
        # Qualified annotations such as ``builtins.int`` cannot be proven to
        # resolve to the built-in integer type without import resolution.
        return False

    def analyze_scope(self, tree: ast.AST, scope_name: str = "<scope>") -> ArithmeticScopeResult:
        result = ArithmeticScopeResult(assumptions=list(_BASE_ASSUMPTIONS))
        self._result = result
        self._scope_name = scope_name
        self._unresolved_keys: Set[Tuple[str, Optional[int], str]] = set()
        self._param_letter_index = 0
        self._env: Dict[str, _Value] = {}
        self._resolved_costs: List[_Cost] = []
        self._has_operations = False
        self._unbounded_loop = 0
        # Names bound anywhere in this scope (parameters, assignments, imports,
        # function/class definitions) plus enclosing/module bindings. Used to
        # detect shadowed builtins before trusting a built-in identity.
        self._bound_names: Set[str] = set(self._initial_shadowed_names)

        if isinstance(tree, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._bind_parameters(tree)
            try:
                self._visit_statements(tree.body)
            except (_LoopBreak, _LoopContinue):
                pass
        elif isinstance(tree, ast.Module):
            try:
                self._visit_statements(tree.body)
            except (_LoopBreak, _LoopContinue):
                pass
        elif isinstance(tree, ast.Lambda):
            self._bind_lambda_parameters(tree.args)
            self._eval_expr(tree.body, unbounded_loop=0)
        else:
            body = getattr(tree, "body", [])
            if isinstance(body, list):
                try:
                    self._visit_statements(body)
                except (_LoopBreak, _LoopContinue):
                    pass

        result.has_integer_arithmetic = self._has_operations
        if self._has_operations and not result.unresolved and self._resolved_costs:
            combined = _combine_costs(self._resolved_costs)
            if combined.degree == 0:
                result.bit_complexity_class = ComplexityClass.constant()
            else:
                result.bit_complexity_class = ComplexityClass.bit_complexity_bound(
                    combined.expression, combined.variables
                )
        return result

    # ------------------------------------------------------------------
    # Parameters and variable naming
    # ------------------------------------------------------------------
    def _next_letter(self) -> str:
        index = self._param_letter_index
        self._param_letter_index += 1
        if index < len(self._var_letters):
            return self._var_letters[index]
        return f"p{index + 1}"

    def _bind_parameters(self, node: ast.AST) -> None:
        args = getattr(node, "args", None)
        if args is None:
            return
        for arg in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
            self._bind_parameter(arg)

    def _bind_lambda_parameters(self, args: ast.arguments) -> None:
        for arg in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
            self._bind_parameter(arg)

    def _bind_parameter(self, arg: ast.arg) -> None:
        name = arg.arg
        self._bound_names.add(name)
        if not self._annotation_allows_int(arg.annotation):
            self._env[name] = _Value.unknown()
            return
        letter = self._next_letter()
        self._result.input_bit_length_variables[letter] = f"bit_length({name})"
        self._env[name] = _Value("int", _Bound.variable(letter))

    # ------------------------------------------------------------------
    # Recording helpers
    # ------------------------------------------------------------------
    def _record_resolved(
        self,
        node: ast.AST,
        operation: str,
        operand_bounds: List[_Bound],
        result_bound: Optional[_Bound],
        cost: _Cost,
        *,
        line: Optional[int] = None,
    ) -> None:
        self._has_operations = True
        self._resolved_costs.append(cost)
        self._result.operations.append(
            ArithmeticOperationCost(
                operation=operation,
                line=line if line is not None else getattr(node, "lineno", None),
                operand_bit_lengths=[_format_bound(bound) for bound in operand_bounds],
                result_bit_length_upper_bound=(
                    _format_bound(result_bound) if result_bound is not None else None
                ),
                bit_cost=f"O({cost.expression})",
                bit_cost_degree=cost.degree,
            )
        )

    def _record_unresolved(
        self, node: ast.AST, operation: str, reason: str, *, line: Optional[int] = None
    ) -> None:
        resolved_line = line if line is not None else getattr(node, "lineno", None)
        key = (operation, resolved_line, reason)
        if key in self._unresolved_keys:
            return
        self._unresolved_keys.add(key)
        self._result.unresolved.append(
            ArithmeticUnresolvedCost(
                operation=operation,
                line=resolved_line,
                reason=reason,
            )
        )

    def _known_int(self, node: ast.AST) -> Optional[int]:
        if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.Name):
            value = self._env.get(node.id)
            if value is not None and value.kind == "int" and value.const_value is not None:
                return value.const_value
        if (
            isinstance(node, ast.UnaryOp)
            and isinstance(node.op, (ast.USub, ast.UAdd))
        ):
            inner = self._known_int(node.operand)
            if inner is not None:
                return -inner if isinstance(node.op, ast.USub) else inner
        return None

    def _literal_nonneg_int(self, node: ast.AST) -> Optional[int]:
        value = self._known_int(node)
        if value is None or value < 0:
            return None
        return value

    # ------------------------------------------------------------------
    # Statement traversal
    # ------------------------------------------------------------------
    def _visit_statements(self, statements: List[ast.stmt]) -> None:
        for stmt in statements:
            self._visit_statement(stmt)

    def _visit_statement(self, stmt: ast.stmt) -> None:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            # Definition-time expressions run in the enclosing scope; nested
            # function bodies are analysed separately by the cost composer.
            for decorator in stmt.decorator_list:
                self._eval_expr(decorator, unbounded_loop=0)
            self._bound_names.add(stmt.name)
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for default in list(stmt.args.defaults) + [d for d in stmt.args.kw_defaults if d is not None]:
                    self._eval_expr(default, unbounded_loop=0)
            else:
                for base in stmt.bases:
                    self._eval_expr(base, unbounded_loop=0)
            return

        if isinstance(stmt, ast.Assign):
            value = self._eval_expr(stmt.value, unbounded_loop=0)
            for target in stmt.targets:
                self._assign_target(target, value)
            return

        if isinstance(stmt, ast.AnnAssign):
            value = (
                self._eval_expr(stmt.value, unbounded_loop=0)
                if stmt.value is not None
                else _Value.unknown()
            )
            self._assign_target(stmt.target, value)
            return

        if isinstance(stmt, ast.AugAssign):
            current = self._eval_expr(stmt.target, unbounded_loop=0)
            right = self._eval_expr(stmt.value, unbounded_loop=0)
            value = self._apply_binop(
                stmt.op,
                current,
                right,
                stmt,
                operation=_unparse(stmt),
                unbounded_loop=0,
                left_node=stmt.target,
                right_node=stmt.value,
            )
            self._assign_target(stmt.target, value)
            return

        if isinstance(stmt, ast.Expr):
            self._eval_expr(stmt.value, unbounded_loop=0)
            return

        if isinstance(stmt, ast.Return):
            if stmt.value is not None:
                self._eval_expr(stmt.value, unbounded_loop=0)
            return

        if isinstance(stmt, ast.If):
            self._eval_expr(stmt.test, unbounded_loop=0)
            before = dict(self._env)
            self._visit_statements(stmt.body)
            body_env = dict(self._env)
            self._env = dict(before)
            self._visit_statements(stmt.orelse)
            self._env = self._merge_envs(body_env, self._env)
            return

        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            self._visit_for(stmt)
            return

        if isinstance(stmt, ast.While):
            self._visit_while(stmt)
            return

        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self._eval_expr(item.context_expr, unbounded_loop=0)
                if item.optional_vars is not None:
                    self._assign_target(item.optional_vars, _Value.unknown())
            self._visit_statements(stmt.body)
            return

        if isinstance(stmt, ast.Try) or (
            hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)
        ):
            self._visit_try(stmt)
            return

        if isinstance(stmt, ast.Match):
            self._eval_expr(stmt.subject, unbounded_loop=0)
            before = dict(self._env)
            merged: Optional[Dict[str, _Value]] = None
            exhaustive = False
            for case in stmt.cases:
                self._env = dict(before)
                if case.guard is not None:
                    # A guard can fail, so the case is only conditionally taken.
                    self._eval_expr(case.guard, unbounded_loop=0)
                self._visit_statements(case.body)
                merged = dict(self._env) if merged is None else self._merge_envs(merged, self._env)
                if case.guard is None and self._is_irrefutable_pattern(case.pattern):
                    exhaustive = True
            if merged is None:
                self._env = before
                return
            if not exhaustive:
                # No case is guaranteed to match: keep the pre-match
                # environment for the possible unmatched path.
                merged = self._merge_envs(merged, before)
            self._env = merged
            return

        if isinstance(stmt, ast.Assert):
            self._eval_expr(stmt.test, unbounded_loop=0)
            if stmt.msg is not None:
                self._eval_expr(stmt.msg, unbounded_loop=0)
            return

        if isinstance(stmt, ast.Raise):
            if stmt.exc is not None:
                self._eval_expr(stmt.exc, unbounded_loop=0)
            if stmt.cause is not None:
                self._eval_expr(stmt.cause, unbounded_loop=0)
            return

        if isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    self._env.pop(target.id, None)
                else:
                    self._eval_expr(target, unbounded_loop=0)
            return

        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".")[0]
                self._bound_names.add(bound)
            return

        if isinstance(stmt, ast.Break):
            raise _LoopBreak
        if isinstance(stmt, ast.Continue):
            raise _LoopContinue
        if isinstance(stmt, (ast.Pass, ast.Global, ast.Nonlocal)):
            return

        # Fallback: inspect any expression descendants for arithmetic.
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.expr):
                self._eval_expr(child, unbounded_loop=0)

    def _assign_target(self, target: ast.AST, value: _Value) -> None:
        if isinstance(target, ast.Name):
            self._bound_names.add(target.id)
            self._env[target.id] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                self._assign_target(element, _Value.unknown())
        # Attribute/subscript assignments do not create tracked locals.

    def _merge_envs(self, first: Dict[str, _Value], second: Dict[str, _Value]) -> Dict[str, _Value]:
        merged: Dict[str, _Value] = {}
        for name in set(first) | set(second):
            left = first.get(name)
            right = second.get(name)
            if left == right and left is not None:
                merged[name] = left
            else:
                merged[name] = _Value.unknown()
        return merged

    def _assigned_names(self, statements: List[ast.stmt]) -> Set[str]:
        names: Set[str] = set()
        for stmt in statements:
            for node in ast.walk(stmt):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    names.add(node.id)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.add(node.name)
        return names

    @staticmethod
    def _is_irrefutable_pattern(pattern: Optional[ast.AST]) -> bool:
        """True when a match pattern always matches (wildcard or capture)."""
        if pattern is None:
            return True
        if isinstance(pattern, ast.MatchAs):
            return pattern.pattern is None
        if isinstance(pattern, ast.MatchOr):
            return any(
                ArithmeticModelAnalyzer._is_irrefutable_pattern(sub)
                for sub in pattern.patterns
            )
        return False

    def _literal_range_info(self, node: ast.AST) -> Optional[Tuple[int, int]]:
        """Return (iteration_count, max_loop_value_bit_length) for literal range()."""
        if "range" in self._bound_names:
            # A local binding, parameter, import or definition shadows the
            # built-in range(); do not unroll it as a finite built-in loop.
            return None
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "range"
            and not node.keywords
            and 1 <= len(node.args) <= 3
        ):
            return None
        values = [self._known_int(arg) for arg in node.args]
        if any(value is None for value in values):
            return None
        start, stop, step = 0, values[0], 1
        if len(values) >= 2:
            start, stop = values[0], values[1]
        if len(values) == 3:
            step = values[2]
        if step == 0:
            return None
        if step > 0 and start < stop:
            count = (stop - start + step - 1) // step
        elif step < 0 and start > stop:
            count = (start - stop + (-step) - 1) // (-step)
        else:
            count = 0
        if count:
            last = start + step * (count - 1)
            max_value = max(abs(start), abs(last))
        else:
            max_value = abs(start)
        return count, max(1, max_value.bit_length())

    def _visit_for(self, stmt: ast.Union[ast.For, ast.AsyncFor]) -> None:
        self._eval_expr(stmt.iter, unbounded_loop=0)
        info = None if isinstance(stmt, ast.AsyncFor) else self._literal_range_info(stmt.iter)
        before = dict(self._env)
        if info is not None and 0 <= info[0] <= _MAX_UNROLLED_ITERATIONS:
            count, loop_var_bits = info
            broken = False
            for _ in range(count):
                self._assign_target(
                    stmt.target, _Value("int", _Bound.constant_bits(loop_var_bits))
                )
                try:
                    self._visit_statements(stmt.body)
                except _LoopBreak:
                    broken = True
                    break
                except _LoopContinue:
                    continue
            if not broken:
                try:
                    self._visit_statements(stmt.orelse)
                except (_LoopBreak, _LoopContinue):
                    pass
            return
        target_names = self._assigned_names([stmt.target]) if isinstance(stmt.target, ast.AST) else set()
        body_names = self._assigned_names(stmt.body)
        self._assign_target(stmt.target, _Value.unknown())
        try:
            self._visit_statements_unbounded(stmt.body)
        except (_LoopBreak, _LoopContinue):
            pass
        try:
            self._visit_statements_unbounded(stmt.orelse)
        except (_LoopBreak, _LoopContinue):
            pass
        self._env = dict(before)
        for name in target_names | body_names | self._assigned_names(stmt.orelse):
            self._env[name] = _Value.unknown()

    def _visit_while(self, stmt: ast.While) -> None:
        literal = self._known_int(stmt.test)
        if literal == 0:
            self._visit_statements(stmt.orelse)
            return
        before = dict(self._env)
        names = self._assigned_names(stmt.body) | self._assigned_names(stmt.orelse)
        try:
            self._visit_statements_unbounded(stmt.body)
        except (_LoopBreak, _LoopContinue):
            pass
        try:
            self._visit_statements_unbounded(stmt.orelse)
        except (_LoopBreak, _LoopContinue):
            pass
        self._env = dict(before)
        for name in names:
            self._env[name] = _Value.unknown()

    def _visit_statements_unbounded(self, statements: List[ast.stmt]) -> None:
        # Arithmetic inside a non-constant loop is analyzed for detection but
        # recorded as unresolved; no asymptotic iteration bound is invented.
        saved = self._unbounded_loop
        self._unbounded_loop += 1
        try:
            self._visit_statements(statements)
        finally:
            self._unbounded_loop = saved

    def _visit_try(self, stmt: ast.AST) -> None:
        before = dict(self._env)
        self._visit_statements(getattr(stmt, "body", []))
        body_env = dict(self._env)
        merged = dict(body_env)
        for handler in getattr(stmt, "handlers", []):
            self._env = dict(before)
            if handler.type is not None:
                self._eval_expr(handler.type, unbounded_loop=0)
            self._visit_statements(handler.body)
            merged = self._merge_envs(merged, self._env)
        self._env = dict(body_env)
        self._visit_statements(getattr(stmt, "orelse", []))
        merged = self._merge_envs(merged, self._env)
        self._env = merged
        self._visit_statements(getattr(stmt, "finalbody", []))
        self._env = dict(self._env)

    # ------------------------------------------------------------------
    # Expression traversal
    # ------------------------------------------------------------------
    def _eval_expr(self, node: ast.AST, *, unbounded_loop: int = 0) -> _Value:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool):
                return _Value("bool")
            if isinstance(node.value, int):
                return _Value("int", _Bound.from_int(node.value), const_value=node.value)
            return _Value("other")
        if isinstance(node, ast.Name):
            if node.id in self._env:
                return self._env[node.id]
            return _Value.unknown()
        if isinstance(node, ast.UnaryOp):
            operand = self._eval_expr(node.operand, unbounded_loop=unbounded_loop)
            if (
                isinstance(node.op, (ast.USub, ast.UAdd))
                and operand.is_int
                and (getattr(self, "_unbounded_loop", 0) or unbounded_loop)
            ):
                self._record_unresolved(
                    node,
                    _unparse(node),
                    "arithmetic inside a loop with a non-constant iteration count",
                )
                return _Value.unknown()
            if isinstance(node.op, (ast.USub, ast.UAdd)) and operand.is_int:
                cost = _linear_cost(operand.bound)
                self._record_resolved(
                    node,
                    _unparse(node),
                    [operand.bound],
                    operand.bound,
                    cost,
                )
                return _Value("int", operand.bound)
            if isinstance(node.op, ast.Not):
                return _Value("bool")
            return _Value.unknown()
        if isinstance(node, ast.BinOp):
            left = self._eval_expr(node.left, unbounded_loop=unbounded_loop)
            right = self._eval_expr(node.right, unbounded_loop=unbounded_loop)
            return self._apply_binop(
                node.op,
                left,
                right,
                node,
                operation=_unparse(node),
                unbounded_loop=unbounded_loop,
                left_node=node.left,
                right_node=node.right,
            )
        if isinstance(node, ast.Compare):
            left = self._eval_expr(node.left, unbounded_loop=unbounded_loop)
            comparators: List[_Value] = []
            for comparator in node.comparators:
                comparators.append(self._eval_expr(comparator, unbounded_loop=unbounded_loop))
            previous = left
            for index, comparator in enumerate(comparators):
                op_node = node.ops[index] if index < len(node.ops) else None
                involved_int = previous.is_int or comparator.is_int
                if involved_int:
                    operation = _unparse(node)
                    if getattr(self, "_unbounded_loop", 0):
                        self._record_unresolved(
                            node,
                            operation,
                            "comparison inside a loop with a non-constant iteration count",
                        )
                    elif previous.is_int and comparator.is_int:
                        cost = _linear_cost(previous.bound, comparator.bound)
                        self._record_resolved(
                            node,
                            operation,
                            [previous.bound, comparator.bound],
                            None,
                            cost,
                        )
                    else:
                        self._record_unresolved(
                            node,
                            operation,
                            "comparison operand bit length is not statically established",
                        )
                previous = comparator
            return _Value("bool")
        if isinstance(node, ast.BoolOp):
            for value in node.values:
                self._eval_expr(value, unbounded_loop=unbounded_loop)
            return _Value("bool")
        if isinstance(node, ast.IfExp):
            self._eval_expr(node.test, unbounded_loop=unbounded_loop)
            self._eval_expr(node.body, unbounded_loop=unbounded_loop)
            self._eval_expr(node.orelse, unbounded_loop=unbounded_loop)
            return _Value.unknown()
        if isinstance(node, ast.Call):
            return self._eval_call(node, unbounded_loop=unbounded_loop)
        if isinstance(node, ast.NamedExpr):
            value = self._eval_expr(node.value, unbounded_loop=unbounded_loop)
            self._assign_target(node.target, value)
            return value
        if isinstance(node, ast.Await):
            return self._eval_expr(node.value, unbounded_loop=unbounded_loop)
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            if node.value is not None:
                self._eval_expr(node.value, unbounded_loop=unbounded_loop)
            return _Value.unknown()
        if isinstance(node, ast.Lambda):
            # Lambda bodies are deferred; the cost composer handles callbacks
            # at their call sites rather than charging them here.
            for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                self._eval_expr(default, unbounded_loop=unbounded_loop)
            return _Value.unknown()
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            # Comprehension iteration counts are not established here; any
            # arithmetic in the element is evaluated inside an unbounded loop.
            saved = getattr(self, "_unbounded_loop", 0)
            self._unbounded_loop = saved + 1
            try:
                for generator in node.generators:
                    self._eval_expr(generator.iter, unbounded_loop=unbounded_loop)
                if isinstance(node, ast.DictComp):
                    self._eval_expr(node.key, unbounded_loop=unbounded_loop)
                    self._eval_expr(node.value, unbounded_loop=unbounded_loop)
                else:
                    self._eval_expr(node.elt, unbounded_loop=unbounded_loop)
            finally:
                self._unbounded_loop = saved
            return _Value.unknown()
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for element in node.elts:
                self._eval_expr(element, unbounded_loop=unbounded_loop)
            return _Value.unknown()
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if key is not None:
                    self._eval_expr(key, unbounded_loop=unbounded_loop)
                self._eval_expr(value, unbounded_loop=unbounded_loop)
            return _Value.unknown()
        if isinstance(node, ast.Subscript):
            self._eval_expr(node.value, unbounded_loop=unbounded_loop)
            self._eval_expr(node.slice, unbounded_loop=unbounded_loop)
            return _Value.unknown()
        if isinstance(node, ast.Attribute):
            self._eval_expr(node.value, unbounded_loop=unbounded_loop)
            return _Value.unknown()
        if isinstance(node, ast.Starred):
            self._eval_expr(node.value, unbounded_loop=unbounded_loop)
            return _Value.unknown()
        if isinstance(node, ast.Slice):
            for part in (node.lower, node.upper, node.step):
                if part is not None:
                    self._eval_expr(part, unbounded_loop=unbounded_loop)
            return _Value.unknown()
        # Generic fallback: inspect expression children for nested arithmetic.
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self._eval_expr(child, unbounded_loop=unbounded_loop)
        return _Value.unknown()

    def _eval_call(self, node: ast.Call, *, unbounded_loop: int = 0) -> _Value:
        func = node.func
        func_name = func.id if isinstance(func, ast.Name) else None
        builtin_origin = (
            func_name is not None
            and func_name in _KNOWN_BUILTIN_CALLS
            and func_name not in self._bound_names
        )
        if builtin_origin and func_name == "pow" and not node.keywords:
            if len(node.args) == 2:
                return self._apply_pow(
                    node.args[0],
                    node.args[1],
                    node,
                    operation=_unparse(node),
                    unbounded_loop=unbounded_loop,
                )
            if len(node.args) == 3:
                for arg in node.args:
                    self._eval_expr(arg, unbounded_loop=unbounded_loop)
                self._record_unresolved(
                    node,
                    _unparse(node),
                    "modular pow() with three arguments is not modelled by bit-complexity 1.0.0",
                )
                return _Value.unknown()
        if builtin_origin and func_name == "abs" and len(node.args) == 1 and not node.keywords:
            operand = self._eval_expr(node.args[0], unbounded_loop=unbounded_loop)
            if operand.is_int:
                if getattr(self, "_unbounded_loop", 0):
                    self._record_unresolved(
                        node,
                        _unparse(node),
                        "arithmetic inside a loop with a non-constant iteration count",
                    )
                    return _Value.unknown()
                cost = _linear_cost(operand.bound)
                self._record_resolved(node, _unparse(node), [operand.bound], operand.bound, cost)
                return _Value("int", operand.bound)
            self._record_unresolved(
                node,
                _unparse(node),
                "operand bit length for abs() is not statically established",
            )
            return _Value.unknown()
        self._eval_expr(func, unbounded_loop=unbounded_loop)
        for arg in node.args:
            self._eval_expr(arg, unbounded_loop=unbounded_loop)
        for keyword in node.keywords:
            self._eval_expr(keyword.value, unbounded_loop=unbounded_loop)
        if builtin_origin and func_name == "range":
            # Established built-in with no bit-cost contribution of its own.
            return _Value.unknown()
        if func_name is not None and func_name in self._user_function_names:
            # The bit-complexity model analyzes one scope at a time and does
            # not compose bit costs of user-defined callees. Mark the call
            # unresolved instead of silently dropping its cost.
            self._record_unresolved(
                node,
                _unparse(node),
                f"call to user-defined function '{func_name}' is not composed by bit-complexity {ARITHMETIC_MODEL_SCHEMA_VERSION}",
            )
        elif func_name is not None:
            origin_note = (
                "a shadowed or rebound callable"
                if func_name in self._bound_names
                else "a call whose origin or cost is not proven"
            )
            self._record_unresolved(
                node,
                _unparse(node),
                f"call to '{func_name}' is {origin_note} and its cost is not composed by bit-complexity {ARITHMETIC_MODEL_SCHEMA_VERSION}",
            )
        else:
            self._record_unresolved(
                node,
                _unparse(node),
                f"attribute-based or dynamic call '{_unparse(func)}' is not proven or composed by bit-complexity {ARITHMETIC_MODEL_SCHEMA_VERSION}",
            )
        return _Value.unknown()

    def _apply_binop(
        self,
        op: ast.operator,
        left: _Value,
        right: _Value,
        node: ast.AST,
        *,
        operation: str,
        unbounded_loop: int = 0,
        left_node: Optional[ast.AST] = None,
        right_node: Optional[ast.AST] = None,
    ) -> _Value:
        if not isinstance(op, _SUPPORTED_BINOPS):
            return _Value.unknown()
        if isinstance(op, ast.Pow):
            if left_node is None or right_node is None:
                # AugAssign `**=`: use AST values already evaluated; only an
                # exact numeric literal exponent can be established.
                self._record_unresolved(
                    node,
                    operation,
                    "augmented exponentiation requires a literal constant exponent",
                )
                return _Value.unknown()
            return self._apply_pow(
                left_node,
                right_node,
                node,
                operation=operation,
                unbounded_loop=unbounded_loop,
                pre_evaluated=(left, right),
            )

        in_unbounded_loop = bool(getattr(self, "_unbounded_loop", 0) or unbounded_loop)
        if in_unbounded_loop:
            self._record_unresolved(
                node,
                operation,
                "arithmetic inside a loop with a non-constant iteration count",
            )
            return _Value.unknown()

        if not (left.is_int and right.is_int):
            self._record_unresolved(
                node,
                operation,
                "one or more operand bit lengths are not statically established",
            )
            return _Value.unknown()

        left_bound = left.bound
        right_bound = right.bound
        assert left_bound is not None and right_bound is not None

        result_bound: Optional[_Bound]
        cost: _Cost
        result_kind = "int"

        if isinstance(op, (ast.Add, ast.Sub)):
            result_bound = _sum_bounds(left_bound, right_bound)
            cost = _linear_cost(left_bound, right_bound)
        elif isinstance(op, (ast.BitOr, ast.BitXor)):
            result_bound = _sum_bounds(left_bound, right_bound)
            cost = _linear_cost(left_bound, right_bound)
        elif isinstance(op, ast.BitAnd):
            left_mask = (
                left_node is not None
                and self._literal_nonneg_int(left_node) is not None
            )
            right_mask = (
                right_node is not None
                and self._literal_nonneg_int(right_node) is not None
            )
            if left_mask and right_mask:
                result_bound = _Bound.constant_bits(min(left_bound.const, right_bound.const))
            elif right_mask and not right_bound.variables:
                result_bound = (
                    _Bound.constant_bits(right_bound.const)
                    if left_bound.variables
                    else _Bound.constant_bits(min(left_bound.const, right_bound.const))
                )
            elif left_mask and not left_bound.variables:
                result_bound = (
                    _Bound.constant_bits(left_bound.const)
                    if right_bound.variables
                    else _Bound.constant_bits(min(left_bound.const, right_bound.const))
                )
            elif not left_bound.variables and not right_bound.variables:
                result_bound = _Bound.constant_bits(min(left_bound.const, right_bound.const))
            elif not left_bound.variables:
                # A constant operand that is not a non-negative literal mask
                # (for example -1) leaves the result with the other operand's
                # input-dependent width.
                result_bound = right_bound
            elif not right_bound.variables:
                result_bound = left_bound
            else:
                result_bound = _mul_bounds(left_bound, right_bound)
            cost = _linear_cost(left_bound, right_bound)
        elif isinstance(op, ast.Mult):
            result_bound = _mul_bounds(left_bound, right_bound)
            cost = _product_cost(left_bound, right_bound)
        elif isinstance(op, (ast.Div, ast.FloorDiv)):
            divisor_const = self._known_int(right_node) if right_node is not None else None
            if divisor_const == 0:
                self._record_unresolved(node, operation, "division by literal zero")
                return _Value.unknown()
            if isinstance(op, ast.Div):
                # True division converts to float; only the integer operand
                # bit-length conversion cost is bounded here.
                cost = _product_cost(left_bound, right_bound)
                result_bound = None
                result_kind = "other"
            else:
                result_bound = left_bound
                cost = _product_cost(left_bound, right_bound)
        elif isinstance(op, ast.Mod):
            divisor_const = self._known_int(right_node) if right_node is not None else None
            if divisor_const == 0:
                self._record_unresolved(node, operation, "modulo by literal zero")
                return _Value.unknown()
            if not left_bound.variables and not right_bound.variables:
                result_bound = _Bound.constant_bits(min(left_bound.const, right_bound.const))
            elif not left_bound.variables:
                result_bound = _Bound.constant_bits(left_bound.const)
            elif not right_bound.variables:
                result_bound = _Bound.constant_bits(right_bound.const)
            else:
                result_bound = right_bound
            cost = _product_cost(left_bound, right_bound)
        elif isinstance(op, ast.LShift):
            shift = self._known_int(right_node) if right_node is not None else None
            if shift is None or shift < 0:
                self._record_unresolved(
                    node,
                    operation,
                    "left shift count is not a statically known non-negative integer literal",
                )
                return _Value.unknown()
            if left_bound.variables:
                result_bound = _Bound(
                    const=left_bound.const + shift,
                    coeffs=left_bound.coeffs,
                )
            else:
                result_bound = _Bound.constant_bits(left_bound.const + shift)
            # Shift by a constant does not increase the asymptotic degree of
            # the operand length beyond O(l_a).
            cost = _linear_cost(left_bound)
        elif isinstance(op, ast.RShift):
            shift = self._known_int(right_node) if right_node is not None else None
            if shift is None or shift < 0:
                self._record_unresolved(
                    node,
                    operation,
                    "right shift count is not a statically known non-negative integer literal",
                )
                return _Value.unknown()
            result_bound = left_bound
            cost = _linear_cost(left_bound)
        else:  # pragma: no cover - guarded by _SUPPORTED_BINOPS
            return _Value.unknown()

        operand_bounds = [left_bound, right_bound]
        if isinstance(op, (ast.LShift, ast.RShift)) and right_node is not None:
            # Report the shift-count literal as a bit-length operand entry.
            shift_value = self._known_int(right_node)
            if shift_value is not None:
                operand_bounds = [left_bound, _Bound.from_int(shift_value)]
        self._record_resolved(node, operation, operand_bounds, result_bound, cost)
        if result_bound is None:
            return _Value(result_kind)
        return _Value(result_kind, result_bound)

    def _apply_pow(
        self,
        base_node: ast.AST,
        exponent_node: ast.AST,
        node: ast.AST,
        *,
        operation: str,
        unbounded_loop: int = 0,
        pre_evaluated: Optional[Tuple[_Value, _Value]] = None,
    ) -> _Value:
        if pre_evaluated is None:
            base = self._eval_expr(base_node, unbounded_loop=unbounded_loop)
            exponent = self._eval_expr(exponent_node, unbounded_loop=unbounded_loop)
        else:
            base, exponent = pre_evaluated
        if getattr(self, "_unbounded_loop", 0) or unbounded_loop:
            self._record_unresolved(
                node,
                operation,
                "arithmetic inside a loop with a non-constant iteration count",
            )
            return _Value.unknown()
        exponent_value = self._known_int(exponent_node)
        if exponent_value is None:
            self._record_unresolved(
                node,
                operation,
                "exponent value is not a statically known non-negative integer literal",
            )
            return _Value.unknown()
        if exponent_value < 0:
            self._record_unresolved(
                node,
                operation,
                "negative exponent produces a non-integer result and is not modelled",
            )
            return _Value.unknown()
        if not base.is_int:
            self._record_unresolved(
                node,
                operation,
                "base operand bit length is not statically established",
            )
            return _Value.unknown()
        base_bound = base.bound
        assert base_bound is not None
        exponent_bound = _Bound.from_int(exponent_value)
        if exponent_value == 0:
            result_bound = _Bound.constant_bits(1)
            cost = _Cost("1", 0, ())
        elif exponent_value == 1:
            result_bound = base_bound
            cost = _linear_cost(base_bound)
        else:
            result_bound = base_bound.scaled(exponent_value)
            cost = _product_cost(base_bound, base_bound)
        self._record_resolved(
            node,
            operation,
            [base_bound, exponent_bound],
            result_bound,
            cost,
        )
        return _Value("int", result_bound)


def analyze_integer_arithmetic(
    tree: ast.AST,
    scope_name: str = "<scope>",
    user_function_names: Optional[Set[str]] = None,
    shadowed_names: Optional[Set[str]] = None,
) -> ArithmeticScopeResult:
    """Public entry point for static bit-complexity analysis of one scope."""
    return ArithmeticModelAnalyzer(
        user_function_names=user_function_names,
        shadowed_names=shadowed_names,
    ).analyze_scope(tree, scope_name=scope_name)


__all__ = [
    "ARITHMETIC_MODEL_SCHEMA_VERSION",
    "ArithmeticModelAnalyzer",
    "ArithmeticScopeResult",
    "analyze_integer_arithmetic",
]

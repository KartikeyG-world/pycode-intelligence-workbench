import ast
from typing import Dict, Any, List, Optional, Tuple, Set
from app.analyzers.complexity_classes import ComplexityClass
from app.analyzers.function_index import (
    FunctionIndex,
    _extract_parameters,
    _function_annotations,
    _immediately_invoked_lambdas,
    annotations_evaluated_eagerly,
    iter_execution_nodes,
    iter_scope_nodes,
)
from app.analyzers.operation_analyzer import _constant_int_value
from app.analyzers.recurrence_solver import LoopBranching, RecurrenceRelation, RecurrenceSolver

_TRUSTED_MEMOIZATION_DECORATORS = frozenset({"functools.cache", "functools.lru_cache"})


class RecursionCallSite:
    """Detailed record of a single recursive call site in the AST."""

    def __init__(
        self,
        call_id: str,
        lineno: int,
        arg_snippets: List[str],
        is_in_loop: bool = False,
        loop_bound: Optional[str] = None,
        branch_context: str = "main",
    ):
        self.call_id = call_id
        self.lineno = lineno
        self.arg_snippets = arg_snippets
        self.is_in_loop = is_in_loop
        self.loop_bound = loop_bound
        self.branch_context = branch_context


class AllocationInfo:
    """Holds cost and structural type invariants for heap allocations."""

    def __init__(self, cost: ComplexityClass, is_exact_builtin: bool = True, has_primitive_elements: bool = True):
        self.cost = cost
        self.is_exact_builtin = is_exact_builtin
        self.has_primitive_elements = has_primitive_elements


class RecursionAnalyzer:
    """Extracts call sites, control-flow execution paths, argument transformations, and symbolic recurrences."""

    def analyze(self, tree: ast.AST) -> List[RecurrenceRelation]:
        results: List[RecurrenceRelation] = []
        function_index = FunctionIndex.from_ast(tree)

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                func_name = node.name
                rel = self._analyze_function(node, func_name, tree, function_index=function_index)
                if rel is not None:
                    # Solve the extracted recurrence relation
                    solved_rel = RecurrenceSolver.solve(rel)
                    results.append(solved_rel)

        return results

    @staticmethod
    def _is_recursive_call(node: ast.AST, func_name: str) -> bool:
        return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == func_name

    def _is_func_name_shadowed(self, func_node: ast.AST, func_name: str) -> bool:
        """Returns True if func_name is rebound locally inside func_node's own lexical scope."""
        if not isinstance(func_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        if func_name in _extract_parameters(func_node.args)["parameters"]:
            return True
        global_or_nonlocal: Set[str] = set()
        bound_names: Set[str] = set()
        for child in iter_scope_nodes(func_node.body):
            if isinstance(child, (ast.Global, ast.Nonlocal)):
                global_or_nonlocal.update(child.names)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound_names.add(child.name)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                for alias in child.names:
                    bound_names.add(alias.asname or alias.name)
            else:
                bound_names.update(self._extract_targets_from_node(child))
        return func_name in (bound_names - global_or_nonlocal)

    def _analyze_function(
        self,
        func_node: ast.FunctionDef,
        func_name: str,
        module_node: Optional[ast.AST] = None,
        function_index: Optional[FunctionIndex] = None,
    ) -> Optional[RecurrenceRelation]:
        if self._is_func_name_shadowed(func_node, func_name):
            return None

        eager = annotations_evaluated_eagerly(module_node) if isinstance(module_node, ast.Module) else True

        # 1. Collect all recursive calls within this function's own execution scope
        recursive_calls: List[ast.Call] = [
            child
            for child in iter_execution_nodes(func_node.body, scope="function", eager_annotations=eager)
            if self._is_recursive_call(child, func_name)
        ]

        if not recursive_calls:
            return None

        param_names = (
            [arg.arg for arg in getattr(func_node.args, "posonlyargs", [])]
            + [arg.arg for arg in func_node.args.args]
            + ([func_node.args.vararg.arg] if func_node.args.vararg is not None else [])
            + [arg.arg for arg in func_node.args.kwonlyargs]
            + ([func_node.args.kwarg.arg] if func_node.args.kwarg is not None else [])
        )
        total_call_sites = len(recursive_calls)

        # 2. Calculate worst-case branching factor along any single execution path
        worst_case_branches, is_branch_count_certain = self._calculate_worst_case_branches_with_status(
            func_node.body, func_name, eager_annotations=eager
        )
        has_unmodeled_branch_fallback = not is_branch_count_certain
        if worst_case_branches == 0:
            worst_case_branches = total_call_sites
            has_unmodeled_branch_fallback = True

        if function_index is None and module_node is not None:
            function_index = FunctionIndex.from_ast(module_node)

        # 3. Check for memoization (e.g. @functools.cache, @functools.lru_cache, or memo[key] dictionary usage)
        has_memoization, state_space, is_bounded_cache = self._detect_memoization(
            func_node,
            param_names,
            worst_case_branches,
            eager_annotations=eager,
            function_index=function_index,
        )

        # 4. Check if any recursive call executes repeatedly inside a loop (e.g. for i in range(n): f(n-1))
        in_loop, loop_bound = self._check_recursion_in_loop(
            func_node, func_name, eager_annotations=eager
        )

        # 5. Analyze argument transformations across recursive calls
        reduction_type, step_size = self._analyze_argument_transformations(
            func_node, recursive_calls, param_names, worst_case_branches, eager_annotations=eager
        )

        loop_branching: LoopBranching = None
        if in_loop:
            reduction_type = "in_loop"
            loop_branching = self._derive_loop_branching(func_node, recursive_calls, module_node)
        elif has_unmodeled_branch_fallback:
            reduction_type = "unknown"

        # 6. Check for leaf output materialization and full output retention
        # e.g. result.append(list(current)) -> leaf output work O(n), retains all outputs
        leaf_output_work, retains_all = self._inspect_leaf_and_output(
            func_node, param_names, eager_annotations=eager
        )

        # 7. Check local non-recursive work per frame (e.g. slicing, loop, etc.)
        local_work = self._inspect_local_work(func_node)

        # 8. Check local allocations per frame and whether they are released before recursive calls
        local_alloc, alloc_released = self._inspect_recursive_local_allocations(func_node, func_name, module_node)

        # 9. Check cache payload semantics (shared vs unique argument/return allocations)
        has_shared_arg, has_unique_arg, has_shared_ret, has_fresh_ret, has_cross_role_alias, arg_payload, ret_payload = (
            self._inspect_cache_payload_semantics(func_node, param_names, func_name, eager_annotations=eager)
        )

        # Canonical input size variable
        canonical_var = "n"
        if param_names:
            first_p = param_names[0]
            if first_p in ("m", "k", "W"):
                canonical_var = first_p

        cache_params = {"memo", "cache", "dp", "visited", "seen", "table", "store"}
        input_params = [p for p in param_names if p.lower() not in cache_params]
        if not input_params:
            input_params = [canonical_var]
        elif len(input_params) == 1 and input_params[0].lower() in ("arr", "lst", "nums", "items", "data", "values"):
            input_params = [canonical_var]

        rel = RecurrenceRelation(
            func_name=func_name,
            branching_factor=worst_case_branches,
            total_call_sites=total_call_sites,
            reduction_type=reduction_type,
            step_size=step_size,
            local_work=local_work,
            has_memoization=has_memoization,
            state_space=state_space,
            parameter_names=input_params,
            leaf_output_work=leaf_output_work,
            retains_all_outputs=retains_all,
            recursion_inside_loop_size=loop_bound,
            is_bounded_cache=is_bounded_cache,
            local_allocation_work=local_alloc,
            allocation_released_before_recursion=alloc_released,
            has_shared_argument=has_shared_arg,
            has_unique_argument_allocation=has_unique_arg,
            has_shared_return_object=has_shared_ret,
            has_fresh_return_allocation=has_fresh_ret,
            argument_payload_class=arg_payload,
            return_payload_class=ret_payload,
            has_cross_role_alias=has_cross_role_alias,
            loop_branching=loop_branching,
        )

        return rel

    @staticmethod
    def _max_opt(a: Optional[int], b: Optional[int]) -> Optional[int]:
        if a is None:
            return b
        if b is None:
            return a
        return max(a, b)

    @staticmethod
    def _is_irrefutable_match_pattern(pattern: ast.AST) -> bool:
        """Return whether a PEP 634 match pattern is statically irrefutable (wildcard/capture)."""
        if hasattr(ast, "MatchAs") and isinstance(pattern, ast.MatchAs):
            return pattern.pattern is None or RecursionAnalyzer._is_irrefutable_match_pattern(pattern.pattern)
        if hasattr(ast, "MatchOr") and isinstance(pattern, ast.MatchOr):
            return any(RecursionAnalyzer._is_irrefutable_match_pattern(p) for p in pattern.patterns)
        return False

    @staticmethod
    def _unwrap_match_as(pattern: ast.AST) -> ast.AST:
        """Unwrap named `pattern as name` bindings to the underlying structural pattern."""
        while hasattr(ast, "MatchAs") and isinstance(pattern, ast.MatchAs) and pattern.pattern is not None:
            pattern = pattern.pattern
        return pattern

    @staticmethod
    def _match_literal_value(pattern: ast.AST) -> Tuple[bool, Any]:
        """Extract `(True, value)` for static scalar `MatchValue` / `MatchSingleton` patterns."""
        if hasattr(ast, "MatchSingleton") and isinstance(pattern, ast.MatchSingleton):
            return True, pattern.value
        if hasattr(ast, "MatchValue") and isinstance(pattern, ast.MatchValue):
            expr = pattern.value
            if isinstance(expr, ast.Constant) and isinstance(expr.value, (int, float, bool, str, bytes, type(None))):
                return True, expr.value
            if (
                isinstance(expr, ast.UnaryOp)
                and isinstance(expr.op, ast.USub)
                and isinstance(expr.operand, ast.Constant)
                and isinstance(expr.operand.value, (int, float))
                and not isinstance(expr.operand.value, bool)
            ):
                return True, -expr.operand.value
        return False, None

    @staticmethod
    def _match_literals_equal(v1: Any, v2: Any) -> bool:
        """Compare scalar literal values matching Python `==` semantics safely."""
        if v1 is None or v2 is None:
            return v1 is None and v2 is None
        if isinstance(v1, bytes) != isinstance(v2, bytes):
            return False
        if isinstance(v1, str) != isinstance(v2, str):
            return False
        if isinstance(v1, (int, float, bool)) and isinstance(v2, (int, float, bool)):
            return v1 == v2
        return type(v1) is type(v2) and v1 == v2

    @classmethod
    def _patterns_can_both_match(cls, p1: ast.AST, p2: ast.AST) -> Optional[bool]:
        """Return whether two PEP 634 patterns can match the same subject (`None` if unproven)."""
        if cls._is_irrefutable_match_pattern(p1) or cls._is_irrefutable_match_pattern(p2):
            return True

        p1 = cls._unwrap_match_as(p1)
        p2 = cls._unwrap_match_as(p2)

        if hasattr(ast, "MatchOr") and isinstance(p1, ast.MatchOr):
            outcomes = [cls._patterns_can_both_match(sub, p2) for sub in p1.patterns]
            if True in outcomes:
                return True
            if all(o is False for o in outcomes):
                return False
            return None
        if hasattr(ast, "MatchOr") and isinstance(p2, ast.MatchOr):
            outcomes = [cls._patterns_can_both_match(p1, sub) for sub in p2.patterns]
            if True in outcomes:
                return True
            if all(o is False for o in outcomes):
                return False
            return None

        ok1, v1 = cls._match_literal_value(p1)
        ok2, v2 = cls._match_literal_value(p2)
        if ok1 and ok2:
            return cls._match_literals_equal(v1, v2)

        container_nodes = tuple(
            node_cls
            for node_cls in (getattr(ast, "MatchSequence", None), getattr(ast, "MatchMapping", None))
            if node_cls is not None
        )
        if (ok1 and container_nodes and isinstance(p2, container_nodes)) or (
            ok2 and container_nodes and isinstance(p1, container_nodes)
        ):
            return False

        if hasattr(ast, "MatchSequence") and isinstance(p1, ast.MatchSequence) and isinstance(p2, ast.MatchSequence):
            has_star1 = any(isinstance(sub, ast.MatchStar) for sub in p1.patterns)
            has_star2 = any(isinstance(sub, ast.MatchStar) for sub in p2.patterns)
            min1 = sum(0 if isinstance(sub, ast.MatchStar) else 1 for sub in p1.patterns)
            min2 = sum(0 if isinstance(sub, ast.MatchStar) else 1 for sub in p2.patterns)
            if not has_star1 and not has_star2:
                if len(p1.patterns) != len(p2.patterns):
                    return False
                outcomes = [cls._patterns_can_both_match(a, b) for a, b in zip(p1.patterns, p2.patterns)]
                if any(o is False for o in outcomes):
                    return False
                if all(o is True for o in outcomes):
                    return True
                return None
            if (not has_star1 and len(p1.patterns) < min2) or (not has_star2 and len(p2.patterns) < min1):
                return False
            return None

        return None

    @classmethod
    def _pattern_covers(cls, outer: ast.AST, inner: ast.AST) -> Optional[bool]:
        """Return whether every subject matched by `inner` also matches `outer` (`None` if unproven)."""
        if cls._is_irrefutable_match_pattern(outer):
            return True

        outer = cls._unwrap_match_as(outer)
        inner = cls._unwrap_match_as(inner)

        if cls._is_irrefutable_match_pattern(inner):
            return False

        if hasattr(ast, "MatchOr") and isinstance(inner, ast.MatchOr):
            outcomes = [cls._pattern_covers(outer, sub) for sub in inner.patterns]
            if all(o is True for o in outcomes):
                return True
            if False in outcomes:
                return False
            return None

        if hasattr(ast, "MatchOr") and isinstance(outer, ast.MatchOr):
            outcomes = [cls._pattern_covers(sub, inner) for sub in outer.patterns]
            if True in outcomes:
                return True
            if cls._patterns_can_both_match(outer, inner) is False:
                return False
            return False if all(o is False for o in outcomes) else None

        ok_outer, val_outer = cls._match_literal_value(outer)
        ok_inner, val_inner = cls._match_literal_value(inner)
        if ok_outer and ok_inner:
            if hasattr(ast, "MatchSingleton") and isinstance(outer, ast.MatchSingleton):
                if isinstance(inner, ast.MatchSingleton):
                    return outer.value is inner.value
                if outer.value is None:
                    return val_inner is None
                return False
            if hasattr(ast, "MatchSingleton") and isinstance(inner, ast.MatchSingleton):
                if inner.value is None:
                    return val_outer is None
                return cls._match_literals_equal(val_outer, inner.value)
            return cls._match_literals_equal(val_outer, val_inner)

        if cls._patterns_can_both_match(outer, inner) is False:
            return False

        if hasattr(ast, "MatchSequence") and isinstance(outer, ast.MatchSequence) and isinstance(inner, ast.MatchSequence):
            has_star_out = any(isinstance(sub, ast.MatchStar) for sub in outer.patterns)
            has_star_in = any(isinstance(sub, ast.MatchStar) for sub in inner.patterns)
            if not has_star_out and not has_star_in:
                if len(outer.patterns) != len(inner.patterns):
                    return False
                outcomes = [cls._pattern_covers(o, i) for o, i in zip(outer.patterns, inner.patterns)]
                if all(r is True for r in outcomes):
                    return True
                if False in outcomes:
                    return False
                return None

        return None

    @classmethod
    def _flatten_match_or(cls, pattern: ast.AST, limit: int = 32) -> Optional[List[ast.AST]]:
        """Flatten nested `MatchOr` and `MatchAs` wrappers into atomic pattern branches."""
        out: List[ast.AST] = []
        stack: List[ast.AST] = [pattern]
        while stack:
            cur = cls._unwrap_match_as(stack.pop())
            if hasattr(ast, "MatchOr") and isinstance(cur, ast.MatchOr):
                for sub in reversed(cur.patterns):
                    stack.append(sub)
            else:
                out.append(cur)
                if len(out) > limit:
                    return None
        return out

    @classmethod
    def _pattern_matches_literal(cls, pattern: ast.AST, val: Any) -> Optional[bool]:
        """Return whether `pattern` matches concrete scalar `val` (`None` if statically unknown)."""
        if cls._is_irrefutable_match_pattern(pattern):
            return True
        pattern = cls._unwrap_match_as(pattern)
        if hasattr(ast, "MatchOr") and isinstance(pattern, ast.MatchOr):
            outcomes = [cls._pattern_matches_literal(sub, val) for sub in pattern.patterns]
            if True in outcomes:
                return True
            if all(o is False for o in outcomes):
                return False
            return None
        if hasattr(ast, "MatchSingleton") and isinstance(pattern, ast.MatchSingleton):
            return val is pattern.value
        ok, lit = cls._match_literal_value(pattern)
        if ok:
            return cls._match_literals_equal(val, lit)
        container_nodes = tuple(
            node_cls
            for node_cls in (getattr(ast, "MatchSequence", None), getattr(ast, "MatchMapping", None))
            if node_cls is not None
        )
        if container_nodes and isinstance(pattern, container_nodes):
            return False
        return None

    @classmethod
    def _literal_candidates_for_pattern(cls, pattern: ast.AST) -> Optional[List[Any]]:
        """Return all concrete candidate scalar values if `pattern` is solely a scalar literal/OR pattern."""
        atoms = cls._flatten_match_or(pattern)
        if atoms is None:
            return None
        candidates: List[Any] = []
        for atom in atoms:
            if hasattr(ast, "MatchSingleton") and isinstance(atom, ast.MatchSingleton):
                candidates.append(atom.value)
                continue
            ok, lit = cls._match_literal_value(atom)
            if not ok:
                return None
            candidates.append(lit)
            # MatchValue(1) / MatchValue(0) also match bool True / False via `==`.
            if not isinstance(lit, bool) and isinstance(lit, (int, float)):
                if lit == 1:
                    candidates.append(True)
                elif lit == 0:
                    candidates.append(False)
        return candidates

    @classmethod
    def _patterns_jointly_feasible(
        cls, required: List[ast.AST], excluded: Optional[List[ast.AST]] = None
    ) -> Optional[bool]:
        """Return whether one subject can match every `required` pattern and none of `excluded`."""
        req_patterns = [cls._unwrap_match_as(p) for p in required if not cls._is_irrefutable_match_pattern(p)]
        excl_raw = excluded or []
        if any(cls._is_irrefutable_match_pattern(u) for u in excl_raw):
            return False
        excl_atoms: List[ast.AST] = []
        for u in excl_raw:
            flat_u = cls._flatten_match_or(u)
            if flat_u is None:
                return None
            excl_atoms.extend(flat_u)

        if not req_patterns:
            return True

        # Check scalar literal / OR patterns directly via finite candidate value intersection.
        candidate_sets: List[Tuple[int, List[Any]]] = []
        for idx, pat in enumerate(req_patterns):
            cands = cls._literal_candidates_for_pattern(pat)
            if cands is not None:
                candidate_sets.append((idx, cands))

        if candidate_sets:
            _, smallest_cands = min(candidate_sets, key=lambda item: len(item[1]))
            saw_unknown = False
            for val in smallest_cands:
                req_res = [cls._pattern_matches_literal(p, val) for p in req_patterns]
                if False in req_res:
                    continue
                excl_res = [cls._pattern_matches_literal(u, val) for u in excl_atoms]
                if True in excl_res:
                    continue
                if None in req_res or None in excl_res:
                    saw_unknown = True
                    continue
                return True
            return None if saw_unknown else False

        # Expand fixed-size `MatchOr` combinations when small to handle sequence intersections cleanly.
        flattened: List[List[ast.AST]] = []
        total_combos = 1
        for pat in req_patterns:
            atoms = cls._flatten_match_or(pat)
            if atoms is None:
                return None
            flattened.append(atoms)
            total_combos *= len(atoms)
            if total_combos > 32:
                return None

        if any(len(group) > 1 for group in flattened):
            from itertools import product

            saw_unknown = False
            for combo in product(*flattened):
                res = cls._patterns_jointly_feasible(list(combo), excl_atoms)
                if res is True:
                    return True
                if res is None:
                    saw_unknown = True
            return None if saw_unknown else False

        atoms = [group[0] for group in flattened]
        for i in range(len(atoms)):
            for j in range(i + 1, len(atoms)):
                if cls._patterns_can_both_match(atoms[i], atoms[j]) is False:
                    return False

        if any(cls._pattern_covers(u, atom) is True for u in excl_atoms for atom in atoms):
            return False

        if hasattr(ast, "MatchSequence") and all(isinstance(a, ast.MatchSequence) for a in atoms):
            if not any(isinstance(sub, ast.MatchStar) for a in atoms for sub in a.patterns):
                lengths = {len(a.patterns) for a in atoms}
                if len(lengths) > 1:
                    return False
                seq_len = next(iter(lengths))
                if not excl_atoms:
                    elem_outcomes = [
                        cls._patterns_jointly_feasible([a.patterns[pos] for a in atoms])
                        for pos in range(seq_len)
                    ]
                    if False in elem_outcomes:
                        return False
                    if all(o is True for o in elem_outcomes):
                        return True
                return None

        if len(atoms) == 1 and not excl_atoms:
            return True
        if len(atoms) == 1:
            if any(cls._patterns_can_both_match(u, atoms[0]) is not False for u in excl_atoms):
                return None
            return True
        return None

    @classmethod
    def _max_compatible_guard_calls(
        cls,
        entries: List[Tuple[ast.AST, int]],
        target_pattern: Optional[ast.AST] = None,
        excluded_patterns: Optional[List[ast.AST]] = None,
    ) -> Tuple[int, bool]:
        """Compute max cumulative guard calls across jointly feasible ordered match paths."""
        excluded = excluded_patterns or []
        base_req: List[ast.AST] = [target_pattern] if target_pattern is not None else []
        filtered: List[Tuple[ast.AST, int]] = []
        proven = True

        for pat, calls in entries:
            single_feas = cls._patterns_jointly_feasible([pat, *base_req], excluded)
            if single_feas is False:
                continue
            if single_feas is None:
                proven = False
            filtered.append((pat, calls))

        n = len(filtered)
        if n == 0:
            return 0, proven
        if n == 1:
            return filtered[0][1], proven
        if n > 12:
            return sum(c for _, c in filtered), False

        def search(idx: int, chosen_patterns: List[ast.AST], chosen_calls: int) -> int:
            if idx == n:
                return chosen_calls
            best = search(idx + 1, chosen_patterns, chosen_calls)
            pat, calls = filtered[idx]
            next_patterns = [*chosen_patterns, pat]
            feas = cls._patterns_jointly_feasible(next_patterns + base_req, excluded)
            if feas is False:
                return best
            if feas is None:
                nonlocal proven
                proven = False
            return max(best, search(idx + 1, next_patterns, chosen_calls + calls))

        return search(0, [], 0), proven

    @classmethod
    def _compatible_prior_guard_calls(
        cls,
        prior_guards: List[Tuple[ast.AST, int]],
        target_pattern: ast.AST,
        excluded_patterns: Optional[List[ast.AST]] = None,
    ) -> Tuple[int, bool]:
        """Compute max guard calls from prior cases jointly feasible with `target_pattern`."""
        return cls._max_compatible_guard_calls(
            prior_guards, target_pattern=target_pattern, excluded_patterns=excluded_patterns
        )

    @staticmethod
    def _loop_repeated_nodes(loop_node: ast.AST) -> List[ast.AST]:
        """Returns AST nodes evaluated repeatedly per loop iteration.

        For ``for`` and ``async for``, only ``body`` repeats across iterations
        (``iter`` runs once before looping and ``orelse`` runs at most once after).
        For ``while``, both ``test`` and ``body`` repeat on every iteration while
        ``orelse`` runs at most once after loop termination.
        """
        if isinstance(loop_node, ast.While):
            return [loop_node.test, *loop_node.body]
        if isinstance(loop_node, (ast.For, ast.AsyncFor)):
            return list(loop_node.body)
        return []

    def _calculate_worst_case_branches(
        self, stmts: List[ast.stmt], func_name: str, eager_annotations: bool = True
    ) -> int:
        """Computes the maximum number of recursive calls that execute along any single control-flow path."""
        branches, _ = self._calculate_worst_case_branches_with_status(
            stmts, func_name, eager_annotations=eager_annotations
        )
        return branches

    def _calculate_worst_case_branches_with_status(
        self, stmts: List[ast.stmt], func_name: str, eager_annotations: bool = True
    ) -> Tuple[int, bool]:
        """Computes worst-case path calls along with whether branch compatibility was statically proven."""
        terminated, fallthrough, is_proven = self._analyze_path_calls(
            stmts, func_name, eager_annotations=eager_annotations
        )
        return self._max_opt(terminated, fallthrough) or 0, is_proven

    def _analyze_path_calls(
        self, stmts: List[ast.stmt], func_name: str, eager_annotations: bool = True
    ) -> Tuple[Optional[int], Optional[int], bool]:
        """Returns (max_terminated_calls, max_fallthrough_calls, is_proven) over feasible paths."""
        terminated: Optional[int] = None
        fallthrough: Optional[int] = 0
        is_proven = True
        try_star_cls = getattr(ast, "TryStar", None)

        for stmt in stmts:
            if fallthrough is None:
                break

            stmt_term: Optional[int] = None
            stmt_fall: Optional[int] = 0
            stmt_proven = True

            if isinstance(stmt, ast.If):
                test_calls = self._count_calls_in_expr(stmt.test, func_name, eager_annotations=eager_annotations)
                b_term, b_fall, b_proven = self._analyze_path_calls(
                    stmt.body, func_name, eager_annotations=eager_annotations
                )
                if stmt.orelse:
                    e_term, e_fall, e_proven = self._analyze_path_calls(
                        stmt.orelse, func_name, eager_annotations=eager_annotations
                    )
                else:
                    e_term, e_fall, e_proven = None, 0, True
                stmt_proven = b_proven and e_proven
                raw_term = self._max_opt(b_term, e_term)
                raw_fall = self._max_opt(b_fall, e_fall)
                stmt_term = (test_calls + raw_term) if raw_term is not None else None
                stmt_fall = (test_calls + raw_fall) if raw_fall is not None else None

            elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                subj_calls = self._count_calls_in_expr(stmt.subject, func_name, eager_annotations=eager_annotations)
                match_term: Optional[int] = None
                match_fall: Optional[int] = None
                prior_guards: List[Tuple[ast.AST, int]] = []
                prior_unguarded: List[ast.AST] = []
                is_exhaustive = False

                for case in stmt.cases:
                    guard_calls = (
                        self._count_calls_in_expr(case.guard, func_name, eager_annotations=eager_annotations)
                        if case.guard is not None
                        else 0
                    )
                    c_term, c_fall, c_proven = self._analyze_path_calls(
                        case.body, func_name, eager_annotations=eager_annotations
                    )
                    if not c_proven:
                        stmt_proven = False

                    if self._patterns_jointly_feasible([case.pattern], prior_unguarded) is False:
                        continue

                    curr_has_calls = (guard_calls + max(c_term or 0, c_fall or 0)) > 0
                    if prior_guards and (curr_has_calls or c_fall is not None):
                        prefix_calls, compat_proven = self._compatible_prior_guard_calls(
                            prior_guards, case.pattern, excluded_patterns=prior_unguarded
                        )
                        if not compat_proven:
                            stmt_proven = False
                    else:
                        prefix_calls = 0

                    case_prefix = prefix_calls + guard_calls
                    if c_term is not None:
                        match_term = self._max_opt(match_term, case_prefix + c_term)
                    if c_fall is not None:
                        match_fall = self._max_opt(match_fall, case_prefix + c_fall)

                    if case.guard is None:
                        prior_unguarded.append(case.pattern)
                        if self._is_irrefutable_match_pattern(case.pattern):
                            is_exhaustive = True
                            break
                    elif guard_calls > 0:
                        prior_guards.append((case.pattern, guard_calls))

                if not is_exhaustive:
                    fallout_guards, fallout_proven = self._max_compatible_guard_calls(
                        prior_guards, excluded_patterns=prior_unguarded
                    )
                    if not fallout_proven:
                        stmt_proven = False
                    match_fall = self._max_opt(match_fall, fallout_guards)

                stmt_term = (subj_calls + match_term) if match_term is not None else None
                stmt_fall = (subj_calls + match_fall) if match_fall is not None else None

            elif isinstance(stmt, ast.Try) or (try_star_cls is not None and isinstance(stmt, try_star_cls)):
                b_term, b_fall, b_proven = self._analyze_path_calls(
                    stmt.body, func_name, eager_annotations=eager_annotations
                )
                stmt_proven = b_proven
                if stmt.orelse and b_fall is not None:
                    e_term, e_fall, e_proven = self._analyze_path_calls(
                        stmt.orelse, func_name, eager_annotations=eager_annotations
                    )
                    stmt_proven = stmt_proven and e_proven
                    norm_term = self._max_opt(b_term, (b_fall + e_term) if e_term is not None else None)
                    norm_fall = (b_fall + e_fall) if e_fall is not None else None
                else:
                    norm_term, norm_fall = b_term, b_fall

                exc_term: Optional[int] = None
                exc_fall: Optional[int] = None
                if stmt.handlers:
                    body_max = self._max_opt(b_term, b_fall) or 0
                    if try_star_cls is not None and isinstance(stmt, try_star_cls):
                        # In except*, multiple handlers can execute sequentially for one ExceptionGroup.
                        star_calls = 0
                        any_handler_raises = False
                        for h in stmt.handlers:
                            type_calls = (
                                self._count_calls_in_expr(h.type, func_name, eager_annotations=eager_annotations)
                                if h.type is not None
                                else 0
                            )
                            h_term, h_fall, h_proven = self._analyze_path_calls(
                                h.body, func_name, eager_annotations=eager_annotations
                            )
                            stmt_proven = stmt_proven and h_proven
                            if h_term is not None:
                                any_handler_raises = True
                            star_calls += type_calls + (self._max_opt(h_term, h_fall) or 0)
                        exc_fall = body_max + star_calls
                        if any_handler_raises:
                            exc_term = body_max + star_calls
                    else:
                        # In try/except, at most one except handler executes.
                        for h in stmt.handlers:
                            type_calls = (
                                self._count_calls_in_expr(h.type, func_name, eager_annotations=eager_annotations)
                                if h.type is not None
                                else 0
                            )
                            h_term, h_fall, h_proven = self._analyze_path_calls(
                                h.body, func_name, eager_annotations=eager_annotations
                            )
                            stmt_proven = stmt_proven and h_proven
                            if h_term is not None:
                                exc_term = self._max_opt(exc_term, body_max + type_calls + h_term)
                            if h_fall is not None:
                                exc_fall = self._max_opt(exc_fall, body_max + type_calls + h_fall)

                pre_term = self._max_opt(norm_term, exc_term)
                pre_fall = self._max_opt(norm_fall, exc_fall)

                if stmt.finalbody:
                    f_term, f_fall, f_proven = self._analyze_path_calls(
                        stmt.finalbody, func_name, eager_annotations=eager_annotations
                    )
                    stmt_proven = stmt_proven and f_proven
                    fin_max = self._max_opt(f_term, f_fall) or 0
                    stmt_term = (pre_term + fin_max) if pre_term is not None else None
                    if pre_fall is not None:
                        if f_term is not None:
                            stmt_term = self._max_opt(stmt_term, pre_fall + f_term)
                        stmt_fall = (pre_fall + f_fall) if f_fall is not None else None
                    else:
                        stmt_fall = None
                else:
                    stmt_term, stmt_fall = pre_term, pre_fall

            elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                prefix = (
                    self._count_calls_in_expr(stmt.test, func_name, eager_annotations=eager_annotations)
                    if isinstance(stmt, ast.While)
                    else self._count_calls_in_expr(stmt.iter, func_name, eager_annotations=eager_annotations)
                )
                b_term, b_fall, b_proven = self._analyze_path_calls(
                    stmt.body, func_name, eager_annotations=eager_annotations
                )
                loop_fall_calls = b_fall if b_fall is not None else 0
                if stmt.orelse:
                    e_term, e_fall, e_proven = self._analyze_path_calls(
                        stmt.orelse, func_name, eager_annotations=eager_annotations
                    )
                else:
                    e_term, e_fall, e_proven = None, 0, True
                stmt_proven = b_proven and e_proven

                stmt_term = self._max_opt(
                    (prefix + b_term) if b_term is not None else None,
                    (prefix + loop_fall_calls + e_term) if e_term is not None else None,
                )
                stmt_fall = (prefix + loop_fall_calls + e_fall) if e_fall is not None else None

            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                ctx_calls = sum(
                    self._count_calls_in_expr(item.context_expr, func_name, eager_annotations=eager_annotations)
                    for item in stmt.items
                )
                b_term, b_fall, b_proven = self._analyze_path_calls(
                    stmt.body, func_name, eager_annotations=eager_annotations
                )
                stmt_proven = b_proven
                stmt_term = (ctx_calls + b_term) if b_term is not None else None
                stmt_fall = (ctx_calls + b_fall) if b_fall is not None else None

            elif isinstance(stmt, ast.Return):
                calls = (
                    self._count_calls_in_expr(stmt.value, func_name, eager_annotations=eager_annotations)
                    if stmt.value is not None
                    else 0
                )
                stmt_term, stmt_fall = calls, None

            elif isinstance(stmt, ast.Raise):
                calls = (
                    self._count_calls_in_expr(stmt.exc, func_name, eager_annotations=eager_annotations)
                    if stmt.exc is not None
                    else 0
                ) + (
                    self._count_calls_in_expr(stmt.cause, func_name, eager_annotations=eager_annotations)
                    if stmt.cause is not None
                    else 0
                )
                stmt_term, stmt_fall = calls, None

            elif isinstance(stmt, (ast.Assign, ast.AugAssign)):
                stmt_fall = self._count_calls_in_expr(stmt.value, func_name, eager_annotations=eager_annotations)

            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    stmt_fall = self._count_calls_in_expr(stmt.value, func_name, eager_annotations=eager_annotations)

            elif isinstance(stmt, ast.Expr):
                stmt_fall = self._count_calls_in_expr(stmt.value, func_name, eager_annotations=eager_annotations)

            elif isinstance(stmt, ast.Assert):
                stmt_fall = self._count_calls_in_expr(stmt.test, func_name, eager_annotations=eager_annotations) + (
                    self._count_calls_in_expr(stmt.msg, func_name, eager_annotations=eager_annotations)
                    if stmt.msg is not None
                    else 0
                )

            elif isinstance(stmt, ast.Delete):
                stmt_fall = sum(
                    self._count_calls_in_expr(t, func_name, eager_annotations=eager_annotations) for t in stmt.targets
                )

            elif isinstance(stmt, ast.ClassDef):
                header_exprs = list(stmt.decorator_list) + list(stmt.bases) + [kw.value for kw in stmt.keywords]
                header_calls = sum(
                    self._count_calls_in_expr(expr, func_name, eager_annotations=eager_annotations)
                    for expr in header_exprs
                )
                b_term, b_fall, b_proven = self._analyze_path_calls(
                    stmt.body, func_name, eager_annotations=eager_annotations
                )
                stmt_proven = b_proven
                stmt_term = (header_calls + b_term) if b_term is not None else None
                stmt_fall = (header_calls + b_fall) if b_fall is not None else None

            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                def_exprs = (
                    list(stmt.decorator_list)
                    + list(stmt.args.defaults)
                    + [d for d in stmt.args.kw_defaults if d is not None]
                )
                if eager_annotations:
                    def_exprs += _function_annotations(stmt)
                stmt_fall = sum(
                    self._count_calls_in_expr(expr, func_name, eager_annotations=eager_annotations)
                    for expr in def_exprs
                )

            if not stmt_proven:
                is_proven = False
            if stmt_term is not None:
                terminated = self._max_opt(terminated, fallthrough + stmt_term)
            if stmt_fall is not None:
                fallthrough = fallthrough + stmt_fall
            else:
                fallthrough = None

        return terminated, fallthrough, is_proven

    def _count_calls_in_expr(self, node: ast.AST, func_name: str, eager_annotations: bool = True) -> int:
        if isinstance(node, ast.IfExp):
            return self._count_calls_in_expr(node.test, func_name, eager_annotations=eager_annotations) + max(
                self._count_calls_in_expr(node.body, func_name, eager_annotations=eager_annotations),
                self._count_calls_in_expr(node.orelse, func_name, eager_annotations=eager_annotations),
            )
        if isinstance(node, ast.Lambda):
            return sum(
                self._count_calls_in_expr(d, func_name, eager_annotations=eager_annotations)
                for d in list(node.args.defaults) + [kd for kd in node.args.kw_defaults if kd is not None]
            )
        if isinstance(node, ast.Call):
            total = 1 if (isinstance(node.func, ast.Name) and node.func.id == func_name) else 0
            total += self._count_calls_in_expr(node.func, func_name, eager_annotations=eager_annotations)
            total += sum(self._count_calls_in_expr(a, func_name, eager_annotations=eager_annotations) for a in node.args)
            total += sum(
                self._count_calls_in_expr(kw.value, func_name, eager_annotations=eager_annotations)
                for kw in node.keywords
            )
            for lam in _immediately_invoked_lambdas(node):
                total += self._count_calls_in_expr(lam.body, func_name, eager_annotations=eager_annotations)
            return total
        return sum(
            self._count_calls_in_expr(child, func_name, eager_annotations=eager_annotations)
            for child in ast.iter_child_nodes(node)
        )

    def _check_recursion_in_loop(
        self, func_node: ast.AST, func_name: str, eager_annotations: bool = True
    ) -> Tuple[bool, Optional[str]]:
        roots = (
            list(func_node.body)
            if isinstance(func_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module))
            else [func_node]
        )
        for node in iter_execution_nodes(roots, scope="function", eager_annotations=eager_annotations):
            if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
                repeated = self._loop_repeated_nodes(node)
                for child in iter_execution_nodes(repeated, scope="function", eager_annotations=eager_annotations):
                    if self._is_recursive_call(child, func_name):
                        # Extract loop bound
                        bound = "n"
                        if isinstance(node, (ast.For, ast.AsyncFor)) and isinstance(node.iter, ast.Call):
                            if isinstance(node.iter.func, ast.Name) and node.iter.func.id == "range" and node.iter.args:
                                bound = ast.unparse(node.iter.args[-1]) if hasattr(ast, "unparse") else "n"
                        return True, bound
        return False, None

    def _derive_loop_branching(
        self, func_node: ast.FunctionDef, recursive_calls: List[ast.Call], module_node: Optional[ast.AST]
    ) -> LoopBranching:
        """Prove cardinality for a single, unconditionally iterated recursive loop."""
        if (not isinstance(func_node, ast.FunctionDef) or not isinstance(module_node, ast.Module)
                or func_node not in module_node.body):
            return None

        loops = [
            stmt for stmt in func_node.body
            if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While))
            and set(recursive_calls).issubset(iter_execution_nodes(self._loop_repeated_nodes(stmt)))
        ]
        if len(loops) != 1:
            return None

        loop = loops[0]
        if isinstance(loop, ast.AsyncFor):
            # Dynamic async streams have unknown cardinality and must remain unresolved.
            return None

        if isinstance(loop, ast.For) and self._is_static_empty_iterable(loop.iter):
            return 0
        if isinstance(loop, ast.While) and isinstance(loop.test, ast.Constant) and not loop.test.value:
            return 0

        if func_node.args.posonlyargs or not func_node.args.args:
            return None
        parameter = func_node.args.args[0].arg
        for node in iter_execution_nodes(func_node.body):
            if isinstance(node, (ast.Yield, ast.YieldFrom)):
                return None
            if (isinstance(node, ast.Name) and node.id in (parameter, func_node.name)
                    and isinstance(node.ctx, (ast.Store, ast.Del))):
                return None

        straight_line = (ast.Expr, ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Pass)
        prefix = func_node.body[:func_node.body.index(loop)]
        base_cases = [stmt for stmt in prefix if self._is_countdown_base_case(stmt, parameter)]
        if any(not isinstance(stmt, straight_line) and stmt not in base_cases for stmt in prefix):
            return None

        if isinstance(loop, ast.For):
            iterations = self._static_range_iterations(loop, func_node, module_node)
            if iterations == 0:
                return 0

        if loop.orelse:
            return None
        # These straight-line statements make each recursive call run once per iteration.
        if any(not isinstance(stmt, straight_line) for stmt in loop.body):
            return None
        if any(isinstance(node, (ast.BoolOp, ast.IfExp, ast.comprehension, ast.Lambda, ast.Yield, ast.YieldFrom))
               for node in ast.walk(loop)):
            return None
        for call in recursive_calls:
            arg = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == parameter), None)
            if not (isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Sub)
                    and isinstance(arg.left, ast.Name) and arg.left.id == parameter
                    and _constant_int_value(arg.right) == 1):
                return None

        if isinstance(loop, ast.For):
            return self._derive_for_range_branching(
                loop, func_node, module_node, parameter, base_cases, len(recursive_calls)
            )
        return self._derive_while_counter_branching(
            loop, prefix, parameter, base_cases, len(recursive_calls)
        )

    @staticmethod
    def _is_static_empty_iterable(iterable: ast.AST) -> bool:
        if isinstance(iterable, (ast.List, ast.Tuple, ast.Set)):
            return len(iterable.elts) == 0
        if isinstance(iterable, ast.Dict):
            return len(iterable.keys) == 0
        if isinstance(iterable, ast.Constant) and isinstance(iterable.value, (str, bytes)):
            return len(iterable.value) == 0
        return False

    def _has_unshadowed_range(self, func_node: ast.FunctionDef, module_node: ast.Module) -> bool:
        shadowed, _, _, _, _ = self._collect_shadowed_builtins_and_sys(func_node, module_node)
        if "range" in shadowed:
            return False
        return not any(
            isinstance(node, ast.Name) and node.id == "range" and isinstance(node.ctx, (ast.Store, ast.Del))
            for node in iter_execution_nodes(module_node.body, scope="module")
        )

    def _parse_range_parts(
        self, loop: ast.For, func_node: ast.FunctionDef, module_node: ast.Module
    ) -> Optional[Tuple[int, ast.AST, int]]:
        iterable = loop.iter
        if not (isinstance(iterable, ast.Call) and isinstance(iterable.func, ast.Name)
                and iterable.func.id == "range" and 1 <= len(iterable.args) <= 3 and not iterable.keywords):
            return None
        if not self._has_unshadowed_range(func_node, module_node):
            return None
        args = iterable.args
        start = 0 if len(args) == 1 else _constant_int_value(args[0])
        stop = args[0] if len(args) == 1 else args[1]
        step = _constant_int_value(args[2]) if len(args) == 3 else 1
        if start is None or step is None or step == 0:
            return None
        return start, stop, step

    def _static_range_iterations(
        self, loop: ast.For, func_node: ast.FunctionDef, module_node: ast.Module
    ) -> Optional[int]:
        parts = self._parse_range_parts(loop, func_node, module_node)
        if parts is None:
            return None
        start, stop, step = parts
        stop_value = _constant_int_value(stop)
        if stop_value is None:
            return None
        try:
            return len(range(start, stop_value, step))
        except OverflowError:
            return None

    def _derive_for_range_branching(
        self,
        loop: ast.For,
        func_node: ast.FunctionDef,
        module_node: ast.Module,
        parameter: str,
        base_cases: List[ast.stmt],
        call_count: int,
    ) -> LoopBranching:
        parts = self._parse_range_parts(loop, func_node, module_node)
        if parts is None:
            return None
        start, stop, step = parts
        iterations = self._static_range_iterations(loop, func_node, module_node)
        if iterations is not None:
            if iterations == 0:
                return 0
            # A constant-sized loop needs a base case before recursion starts.
            if not base_cases:
                return None
            branches = iterations * call_count
            # ComplexityClass stores numeric exponential bases as floats.
            return branches if int(float(branches)) == branches else None

        if (start, step, call_count) == (0, 1, 1) and isinstance(stop, ast.Name) and stop.id == parameter:
            return "input_size"
        return None

    @staticmethod
    def _parse_while_counter_test(test: ast.AST, parameter: str) -> Optional[Tuple[str, str, ast.AST]]:
        if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1):
            return None
        op = test.ops[0]
        left, right = test.left, test.comparators[0]

        def _is_one_or_zero(node: ast.AST, expected: int) -> bool:
            return _constant_int_value(node) == expected

        # Countdown: counter > 0 / 0 < counter / counter >= 1 / 1 <= counter
        if isinstance(op, ast.Gt) and isinstance(left, ast.Name) and _is_one_or_zero(right, 0):
            return (left.id, "down", right) if left.id != parameter else None
        if isinstance(op, ast.Lt) and isinstance(right, ast.Name) and _is_one_or_zero(left, 0):
            return (right.id, "down", left) if right.id != parameter else None
        if isinstance(op, ast.GtE) and isinstance(left, ast.Name) and _is_one_or_zero(right, 1):
            return (left.id, "down", right) if left.id != parameter else None
        if isinstance(op, ast.LtE) and isinstance(right, ast.Name) and _is_one_or_zero(left, 1):
            return (right.id, "down", left) if right.id != parameter else None

        # Countup: counter < bound / bound > counter
        if isinstance(op, ast.Lt) and isinstance(left, ast.Name):
            return (left.id, "up", right) if left.id != parameter else None
        if isinstance(op, ast.Gt) and isinstance(right, ast.Name):
            return (right.id, "up", left) if right.id != parameter else None
        return None

    @staticmethod
    def _is_unit_counter_update(stmt: ast.stmt, counter: str, direction: str) -> bool:
        expected_op = ast.Sub if direction == "down" else ast.Add
        if isinstance(stmt, ast.AugAssign):
            return (
                isinstance(stmt.target, ast.Name)
                and stmt.target.id == counter
                and isinstance(stmt.op, expected_op)
                and _constant_int_value(stmt.value) == 1
            )
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            t = stmt.targets[0]
            if isinstance(t, ast.Name) and t.id == counter and isinstance(stmt.value, ast.BinOp):
                return (
                    isinstance(stmt.value.op, expected_op)
                    and isinstance(stmt.value.left, ast.Name)
                    and stmt.value.left.id == counter
                    and _constant_int_value(stmt.value.right) == 1
                )
        return False

    def _derive_while_counter_branching(
        self,
        loop: ast.While,
        prefix: List[ast.stmt],
        parameter: str,
        base_cases: List[ast.stmt],
        call_count: int,
    ) -> LoopBranching:
        parsed = self._parse_while_counter_test(loop.test, parameter)
        if parsed is None:
            return None
        counter, direction, bound_node = parsed

        # Find the initial assignment to `counter` in the straight-line prefix.
        init_expr: Optional[ast.AST] = None
        for stmt in prefix:
            mutated = any(
                isinstance(n, ast.Name) and n.id == counter and isinstance(n.ctx, (ast.Store, ast.Del))
                for n in iter_execution_nodes([stmt])
            )
            if not mutated:
                continue
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                init_expr = stmt.value
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                init_expr = stmt.value
            else:
                return None

        if init_expr is None:
            return None

        # Verify `counter` is updated exactly once in loop.body via unit step in the right direction.
        counter_mut_stmts = [
            stmt for stmt in loop.body
            if any(
                isinstance(n, ast.Name) and n.id == counter and isinstance(n.ctx, (ast.Store, ast.Del))
                for n in iter_execution_nodes([stmt])
            )
        ]
        if len(counter_mut_stmts) != 1 or not self._is_unit_counter_update(counter_mut_stmts[0], counter, direction):
            return None

        if direction == "down":
            if isinstance(init_expr, ast.Name) and init_expr.id == parameter and call_count == 1:
                return "input_size"
            init_val = _constant_int_value(init_expr)
            if init_val is not None:
                if init_val <= 0:
                    return 0
                if not base_cases:
                    return None
                branches = init_val * call_count
                return branches if int(float(branches)) == branches else None
            return None

        # direction == "up"
        if _constant_int_value(init_expr) != 0:
            return None
        if isinstance(bound_node, ast.Name) and bound_node.id == parameter and call_count == 1:
            return "input_size"
        bound_val = _constant_int_value(bound_node)
        if bound_val is not None:
            if bound_val <= 0:
                return 0
            if not base_cases:
                return None
            branches = bound_val * call_count
            return branches if int(float(branches)) == branches else None
        return None

    @staticmethod
    def _is_countdown_base_case(stmt: ast.stmt, parameter: str) -> bool:
        if (not isinstance(stmt, ast.If) or stmt.orelse or len(stmt.body) != 1
                or not isinstance(stmt.body[0], ast.Return)):
            return False
        condition = stmt.test
        return (
            isinstance(condition, ast.Compare) and len(condition.ops) == 1
            and isinstance(condition.ops[0], (ast.Eq, ast.Lt, ast.LtE))
            and isinstance(condition.left, ast.Name) and condition.left.id == parameter
            and _constant_int_value(condition.comparators[0]) is not None
        )

    def _detect_memoization(
        self,
        func_node: ast.FunctionDef,
        param_names: List[str],
        worst_case_branches: int = 1,
        eager_annotations: bool = True,
        function_index: Optional[FunctionIndex] = None,
    ) -> Tuple[bool, Optional[str], bool]:
        # Check decorators: only trust @functools.cache / @functools.lru_cache with proven origin
        for dec in func_node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            origin = function_index.resolve_origin(target) if function_index is not None else None
            if origin not in _TRUSTED_MEMOIZATION_DECORATORS:
                continue

            maxsize_val: Optional[int] = None
            if isinstance(dec, ast.Call):
                for kw in dec.keywords:
                    if kw.arg == "maxsize" and isinstance(kw.value, ast.Constant):
                        maxsize_val = kw.value.value
                if dec.args and isinstance(dec.args[0], ast.Constant):
                    maxsize_val = dec.args[0].value

            if origin in _TRUSTED_MEMOIZATION_DECORATORS:
                # If bounded cache with maxsize <= 1 and branching factor > 1 (e.g. fibonacci):
                # cache thrashing prevents memoization from reducing exponential branching
                if origin == "functools.lru_cache" and maxsize_val is not None and maxsize_val <= 1:
                    if worst_case_branches > 1:
                        return False, None, True
                    return True, "Θ(n)", True

                cache_params = {"memo", "cache", "dp", "visited", "seen", "table", "store"}
                input_params = [p for p in param_names if p.lower() not in cache_params]
                is_bounded = bool(origin == "functools.lru_cache" and maxsize_val is not None)

                container_payload_names = {
                    "path", "acc", "accumulator", "prefix", "suffix", "curr", "current",
                    "trail", "history", "shared", "arr", "lst", "items", "data", "nums",
                    "seq", "values", "tuple", "list", "matrix", "grid", "board", "table",
                    "graph", "payload"
                }

                if len(input_params) >= 2:
                    p1, p2 = input_params[:2]
                    if p2.lower() in container_payload_names:
                        state = f"Θ({p1})"
                    elif p1.lower() in container_payload_names:
                        state = f"Θ({p2})"
                    else:
                        rec_calls = [
                            n for n in iter_execution_nodes(func_node.body, scope="function", eager_annotations=eager_annotations)
                            if self._is_recursive_call(n, func_node.name)
                        ]
                        p1_modified = False
                        p2_modified = False
                        all_calls_modify_both = bool(rec_calls)
                        any_call_modifies_only_one = False

                        for rc in rec_calls:
                            c_p1_mod = False
                            c_p2_mod = False
                            mapped_arguments: Dict[str, List[ast.expr]] = {}

                            for parameter_name, argument in self._iter_mapped_call_arguments(
                                func_node, rc
                            ):
                                mapped_arguments.setdefault(parameter_name, []).append(argument)

                            if p1 in mapped_arguments:
                                if any(
                                    not (isinstance(argument, ast.Name) and argument.id == p1)
                                    for argument in mapped_arguments[p1]
                                ):
                                    c_p1_mod = True

                            if p2 in mapped_arguments:
                                if any(
                                    not (isinstance(argument, ast.Name) and argument.id == p2)
                                    for argument in mapped_arguments[p2]
                                ):
                                    c_p2_mod = True

                            if c_p1_mod:
                                p1_modified = True
                            if c_p2_mod:
                                p2_modified = True

                            if c_p1_mod and c_p2_mod:
                                pass
                            elif c_p1_mod or c_p2_mod:
                                all_calls_modify_both = False
                                any_call_modifies_only_one = True
                            else:
                                all_calls_modify_both = False

                        if not p2_modified:
                            state = f"Θ({p1})"
                        elif all_calls_modify_both and not any_call_modifies_only_one:
                            state = f"Θ(min({p1},{p2}))"
                        else:
                            state = f"Θ({p1}*{p2})"
                else:
                    state = "Θ(n)"
                return True, state, is_bounded

        # Check in-body cache access: memo[key], cache[key]
        has_dict_lookup = False
        has_dict_store = False
        has_key_tuple = False

        for node in iter_execution_nodes(func_node.body, scope="function", eager_annotations=eager_annotations):
            if isinstance(node, ast.Subscript):
                if isinstance(node.value, ast.Name) and any(kw in node.value.id.lower() for kw in ("memo", "cache", "dp")):
                    has_dict_lookup = True
                    if isinstance(node.slice, ast.Tuple):
                        has_key_tuple = True
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                        if any(kw in target.value.id.lower() for kw in ("memo", "cache", "dp")):
                            has_dict_store = True

        if has_dict_lookup and has_dict_store:
            if has_key_tuple and any("cap" in p.lower() or "weight" in p.lower() for p in param_names):
                return True, "Θ(n*W)", False
            return True, "Θ(n)", False

        return False, None, False

    def _analyze_argument_transformations(
        self,
        func_node: ast.FunctionDef,
        recursive_calls: List[ast.Call],
        param_names: List[str],
        worst_case_branches: int = 1,
        eager_annotations: bool = True,
    ) -> Tuple[str, float]:
        is_halving = False
        is_subtraction = False
        is_addition_to_bound = False
        step = 1.0

        # Detect local variables assigned from halving expressions (e.g. mid = (low + high) // 2)
        halving_vars: Set[str] = set()
        for node in iter_execution_nodes(func_node.body, scope="function", eager_annotations=eager_annotations):
            if isinstance(node, ast.Assign):
                if isinstance(node.value, ast.BinOp) and isinstance(node.value.op, (ast.FloorDiv, ast.Div, ast.RShift)):
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            halving_vars.add(t.id)
                elif isinstance(node.value, ast.Name) and "mid" in node.value.id.lower():
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            halving_vars.add(t.id)

        for call in recursive_calls:
            for _, arg in self._iter_mapped_call_arguments(func_node, call):
                # Check for halving variable in argument (e.g. mid - 1, mid + 1, mid)
                for n in ast.walk(arg):
                    if isinstance(n, ast.Name) and (n.id in halving_vars or "mid" in n.id.lower()):
                        is_halving = True
                        step = 2.0

                # Halving: n // 2, n / 2, mid - 1
                if isinstance(arg, ast.BinOp):
                    if isinstance(arg.op, (ast.FloorDiv, ast.Div, ast.RShift)):
                        is_halving = True
                        step = 2.0
                    elif isinstance(arg.op, ast.Sub):
                        is_subtraction = True
                        if isinstance(arg.right, ast.Constant) and isinstance(arg.right.value, (int, float)):
                            step = max(step, float(arg.right.value))
                    elif isinstance(arg.op, ast.Add):
                        is_addition_to_bound = True
                        if isinstance(arg.right, ast.Constant) and isinstance(arg.right.value, (int, float)):
                            step = max(step, float(arg.right.value))

                # Slicing: arr[:mid], arr[mid:] -> halving; arr[1:] -> linear decrement
                elif isinstance(arg, ast.Subscript) and isinstance(arg.slice, ast.Slice):
                    sl = arg.slice
                    is_slice_half = False
                    for slice_bound in (sl.lower, sl.upper):
                        if slice_bound is not None:
                            if isinstance(slice_bound, ast.Name) and ("mid" in slice_bound.id.lower() or slice_bound.id in halving_vars):
                                is_slice_half = True
                            elif isinstance(slice_bound, ast.BinOp) and isinstance(slice_bound.op, (ast.FloorDiv, ast.Div, ast.RShift)):
                                is_slice_half = True

                    if is_slice_half:
                        is_halving = True
                        step = 2.0
                    elif sl.lower is not None:
                        is_subtraction = True
                        step = 1.0

        # Check for multi-term decrement like fib(n-1) + fib(n-2) along the SAME execution path
        distinct_steps: Set[float] = set()
        for call in recursive_calls:
            for _, arg in self._iter_mapped_call_arguments(func_node, call):
                if isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.Sub):
                    if isinstance(arg.right, ast.Constant) and isinstance(arg.right.value, (int, float)):
                        distinct_steps.add(float(arg.right.value))

        if worst_case_branches > 1 and len(distinct_steps) >= 2 and 1.0 in distinct_steps and 2.0 in distinct_steps:
            return "multi_term", 1.0

        if is_halving:
            return "divide_and_conquer", 2.0

        if is_subtraction or is_addition_to_bound:
            return "linear_decrement", step

        # Default linear decrement
        return "linear_decrement", 1.0

    def _inspect_leaf_and_output(
        self, func_node: ast.FunctionDef, param_names: List[str], eager_annotations: bool = True
    ) -> Tuple[Optional[ComplexityClass], bool]:
        """Detects if base case or body copies/materializes output items (e.g. list(current))."""
        has_list_copy = False
        retains_all = False

        for node in iter_execution_nodes(func_node.body, scope="function", eager_annotations=eager_annotations):
            if isinstance(node, ast.Call):
                # Check list(current) or copy.copy(current)
                if isinstance(node.func, ast.Name) and node.func.id == "list":
                    has_list_copy = True
                elif isinstance(node.func, ast.Attribute) and node.func.attr == "copy":
                    has_list_copy = True
                elif isinstance(node.func, ast.Attribute) and node.func.attr == "append":
                    # result.append(...)
                    if isinstance(node.func.value, ast.Name) and "result" in node.func.value.id.lower():
                        retains_all = True
            elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
                # current[:] full slice copy
                if node.slice.lower is None and node.slice.upper is None:
                    has_list_copy = True

        leaf_work = ComplexityClass.linear("n") if has_list_copy else None
        return leaf_work, retains_all

    def _inspect_local_work(self, func_node: ast.FunctionDef) -> ComplexityClass:
        """Inspects non-recursive work per execution frame (e.g. loops or slicing)."""
        from app.analyzers.loop_analyzer import LoopAnalyzer
        loops = LoopAnalyzer().analyze(func_node, skip_nested_functions=True)
        if not loops:
            return ComplexityClass.constant()

        max_class = ComplexityClass.constant()
        for loop in loops:
            c = loop.compute_tree_complexity()
            max_class = ComplexityClass.dominant_of(max_class, c)
        return max_class

    def _inspect_recursive_local_allocations(
        self, func_node: ast.FunctionDef, func_name: str, module_node: Optional[ast.AST] = None
    ) -> Tuple[Optional[ComplexityClass], bool]:
        """Detects whether this recursive function allocates heap structures per frame,
        and whether those allocations are deleted/released before recursive call(s) without surviving aliases or escaping.
        """
        allocations: Dict[int, ComplexityClass] = {}
        alloc_metadata: Dict[int, AllocationInfo] = {}
        var_to_allocs: Dict[str, Set[int]] = {}
        escaped_allocs: Set[int] = set()
        next_alloc_id = 1

        shadowed_builtins, valid_sys, valid_sys_streams, is_redirected, is_uncertain = (
            self._collect_shadowed_builtins_and_sys(func_node, module_node)
        )
        eager = annotations_evaluated_eagerly(module_node) if isinstance(module_node, ast.Module) else True

        def _process_call_expr(expr: Optional[ast.AST]) -> None:
            if expr is None:
                return
            for child in self._walk_local_scope(expr):
                if isinstance(child, ast.Call):
                    if isinstance(child.func, ast.Attribute) and child.func.attr in ("append", "extend", "insert", "add", "update"):
                        for a in child.args:
                            if isinstance(a, ast.Name) and a.id in var_to_allocs:
                                escaped_allocs.update(var_to_allocs[a.id])
                    cname = ""
                    if isinstance(child.func, ast.Name):
                        cname = child.func.id
                    elif isinstance(child.func, ast.Attribute):
                        cname = child.func.attr

                    all_call_args = list(child.args) + [kw.value for kw in child.keywords if kw.arg != "file"]
                    if cname == func_name:
                        # Self-recursive call: passing an allocated object into the callee frame escapes
                        # the caller's local scope, retaining the object across the child frame's lifetime.
                        for a in all_call_args:
                            for sub in ast.walk(a):
                                if isinstance(sub, ast.Name) and sub.id in var_to_allocs:
                                    escaped_allocs.update(var_to_allocs[sub.id])
                    elif cname == "print":
                        if "print" in shadowed_builtins or is_uncertain:
                            for a in all_call_args:
                                for sub in ast.walk(a):
                                    if isinstance(sub, ast.Name) and sub.id in var_to_allocs:
                                        escaped_allocs.update(var_to_allocs[sub.id])
                        else:
                            for a in all_call_args:
                                for sub in ast.walk(a):
                                    if isinstance(sub, ast.Name) and sub.id in var_to_allocs:
                                        aids = var_to_allocs[sub.id]
                                        if any(
                                            not alloc_metadata[aid].is_exact_builtin
                                            or not alloc_metadata[aid].has_primitive_elements
                                            for aid in aids if aid in alloc_metadata
                                        ):
                                            escaped_allocs.update(aids)
                    elif cname in ("len", "id", "type"):
                        if cname in shadowed_builtins or is_uncertain:
                            for a in all_call_args:
                                for sub in ast.walk(a):
                                    if isinstance(sub, ast.Name) and sub.id in var_to_allocs:
                                        escaped_allocs.update(var_to_allocs[sub.id])
                        elif cname == "len":
                            for a in all_call_args:
                                for sub in ast.walk(a):
                                    if isinstance(sub, ast.Name) and sub.id in var_to_allocs:
                                        aids = var_to_allocs[sub.id]
                                        if any(
                                            not alloc_metadata[aid].is_exact_builtin
                                            for aid in aids if aid in alloc_metadata
                                        ):
                                            escaped_allocs.update(aids)
                        else:
                            pass
                    else:
                        for a in all_call_args:
                            for sub in ast.walk(a):
                                if isinstance(sub, ast.Name) and sub.id in var_to_allocs:
                                    escaped_allocs.update(var_to_allocs[sub.id])

        def _visit_suite(stmts: List[ast.stmt], in_conditional: bool = False) -> None:
            nonlocal next_alloc_id
            for stmt in stmts:
                # Never descend into nested callable/class definitions for local frame accounting
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue

                # 1. Explicit deletion: del x, y
                if isinstance(stmt, ast.Delete):
                    if not in_conditional:
                        for target in stmt.targets:
                            if isinstance(target, ast.Name):
                                var_to_allocs.pop(target.id, None)

                # 2. Assignment: target = value
                elif isinstance(stmt, ast.Assign):
                    is_heap_store = any(isinstance(t, (ast.Attribute, ast.Subscript)) for t in stmt.targets)
                    if is_heap_store:
                        for child in ast.walk(stmt.value):
                            if isinstance(child, ast.Name) and child.id in var_to_allocs:
                                escaped_allocs.update(var_to_allocs[child.id])
                    else:
                        alloc_info = self._evaluate_allocation_node(stmt.value, func_name=func_name)
                        if alloc_info:
                            aid = next_alloc_id
                            next_alloc_id += 1
                            allocations[aid] = alloc_info.cost
                            alloc_metadata[aid] = alloc_info
                            for t in stmt.targets:
                                if isinstance(t, ast.Name):
                                    if in_conditional:
                                        var_to_allocs.setdefault(t.id, set()).add(aid)
                                    else:
                                        var_to_allocs[t.id] = {aid}
                        elif isinstance(stmt.value, ast.Name) and stmt.value.id in var_to_allocs:
                            src_allocs = set(var_to_allocs[stmt.value.id])
                            for t in stmt.targets:
                                if isinstance(t, ast.Name):
                                    if in_conditional:
                                        var_to_allocs.setdefault(t.id, set()).update(src_allocs)
                                    else:
                                        var_to_allocs[t.id] = set(src_allocs)
                        elif not in_conditional:
                            for t in stmt.targets:
                                if isinstance(t, ast.Name):
                                    var_to_allocs.pop(t.id, None)
                    _process_call_expr(stmt.value)
                    continue

                # 3. Annotated assignment: target: Type = value
                elif isinstance(stmt, ast.AnnAssign) and stmt.value:
                    if isinstance(stmt.target, (ast.Attribute, ast.Subscript)):
                        for child in ast.walk(stmt.value):
                            if isinstance(child, ast.Name) and child.id in var_to_allocs:
                                escaped_allocs.update(var_to_allocs[child.id])
                    else:
                        alloc_info = self._evaluate_allocation_node(stmt.value, func_name=func_name)
                        if alloc_info and isinstance(stmt.target, ast.Name):
                            aid = next_alloc_id
                            next_alloc_id += 1
                            allocations[aid] = alloc_info.cost
                            alloc_metadata[aid] = alloc_info
                            if in_conditional:
                                var_to_allocs.setdefault(stmt.target.id, set()).add(aid)
                            else:
                                var_to_allocs[stmt.target.id] = {aid}
                        elif isinstance(stmt.value, ast.Name) and stmt.value.id in var_to_allocs and isinstance(stmt.target, ast.Name):
                            if in_conditional:
                                var_to_allocs.setdefault(stmt.target.id, set()).update(var_to_allocs[stmt.value.id])
                            else:
                                var_to_allocs[stmt.target.id] = set(var_to_allocs[stmt.value.id])
                        elif not in_conditional and isinstance(stmt.target, ast.Name):
                            var_to_allocs.pop(stmt.target.id, None)
                    _process_call_expr(stmt.value)
                    continue

                # 4. Global / Nonlocal
                elif isinstance(stmt, (ast.Global, ast.Nonlocal)):
                    for name in stmt.names:
                        if name in var_to_allocs:
                            escaped_allocs.update(var_to_allocs[name])

                # 5. Compound control-flow suites: recurse into owned executable suites
                elif isinstance(stmt, ast.If):
                    _process_call_expr(stmt.test)
                    _visit_suite(stmt.body, in_conditional=True)
                    _visit_suite(stmt.orelse, in_conditional=True)
                    continue
                elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                    _process_call_expr(stmt.iter)
                    _visit_suite(stmt.body, in_conditional=True)
                    _visit_suite(stmt.orelse, in_conditional=True)
                    continue
                elif isinstance(stmt, ast.While):
                    _process_call_expr(stmt.test)
                    _visit_suite(stmt.body, in_conditional=True)
                    _visit_suite(stmt.orelse, in_conditional=True)
                    continue
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    for item in stmt.items:
                        _process_call_expr(item.context_expr)
                    _visit_suite(stmt.body, in_conditional=in_conditional)
                    continue
                elif isinstance(stmt, ast.Try) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
                    _visit_suite(stmt.body, in_conditional=True)
                    for handler in stmt.handlers:
                        _visit_suite(handler.body, in_conditional=True)
                    _visit_suite(stmt.orelse, in_conditional=True)
                    _visit_suite(stmt.finalbody, in_conditional=in_conditional)
                    continue
                elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                    _process_call_expr(stmt.subject)
                    for case in stmt.cases:
                        _process_call_expr(case.guard)
                        _visit_suite(case.body, in_conditional=True)
                    continue

                # 6. Other simple statements (Expr, Return, etc.): inspect call arguments
                _process_call_expr(stmt)

        _visit_suite(func_node.body, in_conditional=False)

        # 6. Check all return and yield statements across branches for returned allocations (which escape into caller/cache)
        for node in iter_execution_nodes(func_node.body, scope="function", eager_annotations=eager):
            if isinstance(node, ast.Return) and node.value:
                alloc_info = self._evaluate_allocation_node(node.value, func_name=func_name)
                if alloc_info:
                    aid = next_alloc_id
                    next_alloc_id += 1
                    allocations[aid] = alloc_info.cost
                    alloc_metadata[aid] = alloc_info
                    escaped_allocs.add(aid)
                for child in ast.walk(node.value):
                    if isinstance(child, ast.Name) and child.id in var_to_allocs:
                        escaped_allocs.update(var_to_allocs[child.id])
            elif isinstance(node, (ast.Yield, ast.YieldFrom)) and node.value:
                for child in ast.walk(node.value):
                    if isinstance(child, ast.Name) and child.id in var_to_allocs:
                        escaped_allocs.update(var_to_allocs[child.id])

        if not allocations:
            return None, False

        max_alloc = max(allocations.values(), key=lambda c: c.rank_score())

        # An allocation is released if and only if it has not escaped and no live variable references it
        all_released = True
        for aid in allocations:
            if aid in escaped_allocs:
                all_released = False
                break
            surviving = [v for v, aids in var_to_allocs.items() if aid in aids]
            if surviving:
                all_released = False
                break

        return max_alloc, all_released

    def _walk_local_scope(self, node: ast.AST):
        """Walks AST nodes in the current local scope without descending into nested function or class bodies.
        In Python 3 (including inlined comprehensions in Python 3.12+ per PEP 709), comprehension generator
        targets remain isolated to comprehension iteration and do not bind in or shadow the enclosing function scope.
        PEP 572 assignment expressions (NamedExpr) inside comprehensions are yielded as they bind in the enclosing scope.
        """
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node
            return

        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            yield node
            for gen in node.generators:
                yield from self._walk_local_scope(gen.iter)
                for if_clause in gen.ifs:
                    yield from self._walk_local_scope(if_clause)
            if isinstance(node, ast.DictComp):
                yield from self._walk_local_scope(node.key)
                yield from self._walk_local_scope(node.value)
            else:
                yield from self._walk_local_scope(node.elt)
            return

        yield node
        for child in ast.iter_child_nodes(node):
            yield from self._walk_local_scope(child)

    def _extract_all_target_names(self, node: Optional[ast.AST]) -> List[str]:
        names: List[str] = []
        if node is None:
            return names
        if isinstance(node, ast.Name):
            names.append(node.id)
        elif isinstance(node, (ast.Tuple, ast.List)):
            for elt in node.elts:
                names.extend(self._extract_all_target_names(elt))
        elif isinstance(node, ast.Starred):
            names.extend(self._extract_all_target_names(node.value))
        return names

    def _extract_pattern_targets(self, pattern: Optional[ast.AST]) -> List[str]:
        names: List[str] = []
        if pattern is None:
            return names
        pname = getattr(pattern, "name", None)
        if pname and isinstance(pname, str):
            names.append(pname)
        prest = getattr(pattern, "rest", None)
        if prest and isinstance(prest, str):
            names.append(prest)
        for child in ast.iter_child_nodes(pattern):
            names.extend(self._extract_pattern_targets(child))
        return names

    def _extract_targets_from_node(self, node: ast.AST) -> List[str]:
        targets: List[str] = []
        if isinstance(node, ast.Assign):
            for t in node.targets:
                targets.extend(self._extract_all_target_names(t))
        elif isinstance(node, ast.AnnAssign):
            targets.extend(self._extract_all_target_names(node.target))
        elif isinstance(node, ast.AugAssign):
            targets.extend(self._extract_all_target_names(node.target))
        elif isinstance(node, ast.For):
            targets.extend(self._extract_all_target_names(node.target))
        elif isinstance(node, ast.NamedExpr):
            targets.extend(self._extract_all_target_names(node.target))
        elif hasattr(ast, "TypeAlias") and isinstance(node, ast.TypeAlias):
            if isinstance(node.name, ast.Name):
                targets.append(node.name.id)
        elif isinstance(node, ast.With):
            for item in node.items:
                if item.optional_vars:
                    targets.extend(self._extract_all_target_names(item.optional_vars))
        elif isinstance(node, ast.ExceptHandler):
            if node.name:
                targets.append(node.name)
        elif hasattr(ast, "Match") and isinstance(node, ast.Match):
            for case in node.cases:
                targets.extend(self._extract_pattern_targets(case.pattern))
        return targets

    def _collect_shadowed_builtins_and_sys(
        self, func_node: ast.FunctionDef, module_node: Optional[ast.AST] = None
    ) -> Tuple[Set[str], Set[str], Set[str], bool, bool]:
        """Collects shadowed built-in names (len, id, type, print), valid sys module aliases,
        valid directly imported stream bindings, stream redirection status, and environment uncertainty.
        """
        shadowed: Set[str] = set()
        valid_sys: Set[str] = {"sys"}
        valid_sys_streams: Set[str] = set()
        is_redirected: bool = False
        is_uncertain: bool = False

        builtins_tracked = (
            "len", "id", "type", "print", "range",
            "list", "dict", "set", "sorted",
            "tuple", "frozenset", "str", "bytes", "bytearray",
        )

        # 1. Inspect module-level imports and assignments if module AST is available
        if module_node and isinstance(module_node, ast.Module):
            for stmt in module_node.body:
                if isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        if alias.name == "sys":
                            if alias.asname:
                                valid_sys.add(alias.asname)
                                valid_sys.discard("sys")
                            else:
                                valid_sys.add("sys")
                        elif alias.asname == "sys":
                            valid_sys.discard("sys")
                        if alias.asname in builtins_tracked:
                            shadowed.add(alias.asname)
                        elif alias.name in builtins_tracked and not alias.asname:
                            shadowed.add(alias.name)
                elif isinstance(stmt, ast.ImportFrom):
                    if any(alias.name == "*" for alias in stmt.names):
                        is_uncertain = True
                    if stmt.module == "sys":
                        for alias in stmt.names:
                            bound = alias.asname or alias.name
                            if alias.name in ("stdout", "stderr"):
                                valid_sys_streams.add(bound)
                    for alias in stmt.names:
                        name_bound = alias.asname or alias.name
                        if name_bound in builtins_tracked:
                            shadowed.add(name_bound)
                        if name_bound in valid_sys:
                            valid_sys.discard(name_bound)
                        if name_bound in valid_sys_streams and (stmt.module != "sys" or alias.name not in ("stdout", "stderr")):
                            valid_sys_streams.discard(name_bound)
                elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                    for t in targets:
                        if (
                            isinstance(t, (ast.Attribute, ast.Subscript))
                            and isinstance(t.value, ast.Name)
                            and t.value.id in ("builtins", "__builtins__")
                        ):
                            is_uncertain = True
                        if (
                            isinstance(t, ast.Attribute)
                            and t.attr in ("stdout", "stderr")
                            and isinstance(t.value, ast.Name)
                            and t.value.id in valid_sys
                        ):
                            is_redirected = True
                            valid_sys_streams.discard(t.attr)
                    for target in self._extract_targets_from_node(stmt):
                        if target in builtins_tracked:
                            shadowed.add(target)
                        if target in valid_sys:
                            valid_sys.discard(target)
                        if target in valid_sys_streams:
                            valid_sys_streams.discard(target)
                elif hasattr(ast, "TypeAlias") and isinstance(stmt, ast.TypeAlias):
                    if isinstance(stmt.name, ast.Name):
                        name_str = stmt.name.id
                        if name_str in builtins_tracked:
                            shadowed.add(name_str)
                        if name_str in valid_sys:
                            valid_sys.discard(name_str)
                        if name_str in valid_sys_streams:
                            valid_sys_streams.discard(name_str)
                elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if stmt.name in builtins_tracked:
                        shadowed.add(stmt.name)
                    if stmt.name in valid_sys:
                        valid_sys.discard(stmt.name)
                    if stmt.name in valid_sys_streams:
                        valid_sys_streams.discard(stmt.name)
                elif isinstance(stmt, ast.With):
                    for item in stmt.items:
                        if isinstance(item.context_expr, ast.Call):
                            call = item.context_expr
                            if (isinstance(call.func, ast.Name) and call.func.id in ("redirect_stdout", "redirect_stderr")) or (
                                isinstance(call.func, ast.Attribute) and call.func.attr in ("redirect_stdout", "redirect_stderr")
                            ):
                                is_redirected = True
                elif isinstance(stmt, ast.Delete):
                    for t in stmt.targets:
                        for name in self._extract_all_target_names(t):
                            valid_sys.discard(name)
                            valid_sys_streams.discard(name)

                # Dynamic mutations: setattr(sys, "stdout", ...) or globals()/locals() calls
                for node in ast.walk(stmt):
                    if isinstance(node, ast.Call):
                        if isinstance(node.func, ast.Name):
                            if node.func.id in ("globals", "locals"):
                                is_uncertain = True
                            elif node.func.id == "setattr" and len(node.args) >= 2:
                                first, second = node.args[0], node.args[1]
                                if isinstance(first, ast.Name) and first.id in ("builtins", "__builtins__"):
                                    is_uncertain = True
                                elif isinstance(first, ast.Name) and first.id in valid_sys:
                                    if isinstance(second, ast.Constant) and second.value in ("stdout", "stderr"):
                                        is_redirected = True
                                        valid_sys_streams.discard(str(second.value))

        # 2. Inspect function parameters
        for arg in (
            func_node.args.posonlyargs
            + func_node.args.args
            + ([func_node.args.vararg] if func_node.args.vararg else [])
            + func_node.args.kwonlyargs
            + ([func_node.args.kwarg] if func_node.args.kwarg else [])
        ):
            if arg and arg.arg:
                if arg.arg in builtins_tracked:
                    shadowed.add(arg.arg)
                if arg.arg in valid_sys:
                    valid_sys.discard(arg.arg)
                if arg.arg in valid_sys_streams:
                    valid_sys_streams.discard(arg.arg)

        # 3. Inspect local statements inside function body adhering strictly to lexical scoping
        for stmt in func_node.body:
            for child in self._walk_local_scope(stmt):
                if isinstance(child, ast.Import):
                    for alias in child.names:
                        if alias.name == "sys":
                            if alias.asname:
                                valid_sys.add(alias.asname)
                                valid_sys.discard("sys")
                            else:
                                valid_sys.add("sys")
                        elif alias.asname == "sys":
                            valid_sys.discard("sys")
                        if alias.asname in builtins_tracked:
                            shadowed.add(alias.asname)
                        elif alias.name in builtins_tracked and not alias.asname:
                            shadowed.add(alias.name)
                elif isinstance(child, ast.ImportFrom):
                    if any(alias.name == "*" for alias in child.names):
                        is_uncertain = True
                    if child.module == "sys":
                        for alias in child.names:
                            bound = alias.asname or alias.name
                            if alias.name in ("stdout", "stderr"):
                                valid_sys_streams.add(bound)
                    for alias in child.names:
                        name_bound = alias.asname or alias.name
                        if name_bound in builtins_tracked:
                            shadowed.add(name_bound)
                        if name_bound in valid_sys:
                            valid_sys.discard(name_bound)
                        if name_bound in valid_sys_streams and (child.module != "sys" or alias.name not in ("stdout", "stderr")):
                            valid_sys_streams.discard(name_bound)
                elif isinstance(child, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For, ast.NamedExpr, ast.With, ast.ExceptHandler)) or (
                    hasattr(ast, "Match") and isinstance(child, ast.Match)
                ):
                    if isinstance(child, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                        targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                        for t in targets:
                            if (
                                isinstance(t, (ast.Attribute, ast.Subscript))
                                and isinstance(t.value, ast.Name)
                                and t.value.id in ("builtins", "__builtins__")
                            ):
                                is_uncertain = True
                            if (
                                isinstance(t, ast.Attribute)
                                and t.attr in ("stdout", "stderr")
                                and isinstance(t.value, ast.Name)
                                and t.value.id in valid_sys
                            ):
                                is_redirected = True
                                valid_sys_streams.discard(t.attr)
                    for target in self._extract_targets_from_node(child):
                        if target in builtins_tracked:
                            shadowed.add(target)
                        if target in valid_sys:
                            valid_sys.discard(target)
                        if target in valid_sys_streams:
                            valid_sys_streams.discard(target)
                elif hasattr(ast, "TypeAlias") and isinstance(child, ast.TypeAlias):
                    if isinstance(child.name, ast.Name):
                        name_str = child.name.id
                        if name_str in builtins_tracked:
                            shadowed.add(name_str)
                        if name_str in valid_sys:
                            valid_sys.discard(name_str)
                        if name_str in valid_sys_streams:
                            valid_sys_streams.discard(name_str)
                elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if child.name in builtins_tracked:
                        shadowed.add(child.name)
                    if child.name in valid_sys:
                        valid_sys.discard(child.name)
                    if child.name in valid_sys_streams:
                        valid_sys_streams.discard(child.name)
                elif isinstance(child, ast.With):
                    for item in child.items:
                        if isinstance(item.context_expr, ast.Call):
                            call = item.context_expr
                            if (isinstance(call.func, ast.Name) and call.func.id in ("redirect_stdout", "redirect_stderr")) or (
                                isinstance(call.func, ast.Attribute) and call.func.attr in ("redirect_stdout", "redirect_stderr")
                            ):
                                is_redirected = True
                elif isinstance(child, ast.Delete):
                    for t in child.targets:
                        for name in self._extract_all_target_names(t):
                            valid_sys.discard(name)
                            valid_sys_streams.discard(name)

                # Dynamic mutations: setattr or globals()/locals() calls inside function
                if isinstance(child, ast.Call):
                    if isinstance(child.func, ast.Name):
                        if child.func.id in ("globals", "locals"):
                            is_uncertain = True
                        elif child.func.id == "setattr" and len(child.args) >= 2:
                            first, second = child.args[0], child.args[1]
                            if isinstance(first, ast.Name) and first.id in ("builtins", "__builtins__"):
                                is_uncertain = True
                            elif isinstance(first, ast.Name) and first.id in valid_sys:
                                if isinstance(second, ast.Constant) and second.value in ("stdout", "stderr"):
                                    is_redirected = True
                                    valid_sys_streams.discard(str(second.value))

        if is_uncertain:
            shadowed.update(builtins_tracked)

        return shadowed, valid_sys, valid_sys_streams, is_redirected, is_uncertain

    def _evaluate_allocation_node(
        self, node: Optional[ast.AST], func_name: Optional[str] = None
    ) -> Optional[AllocationInfo]:
        if node is None:
            return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            if isinstance(node.left, ast.List) or isinstance(node.right, ast.List):
                list_op = node.left if isinstance(node.left, ast.List) else node.right
                mult_operand = node.right if isinstance(node.left, ast.List) else node.left
                all_prims = all(isinstance(elt, ast.Constant) for elt in list_op.elts)
                if isinstance(mult_operand, ast.BinOp) and isinstance(mult_operand.op, ast.Mult):
                    return AllocationInfo(ComplexityClass.polynomial(2.0), is_exact_builtin=True, has_primitive_elements=all_prims)
                if isinstance(mult_operand, ast.Name):
                    return AllocationInfo(ComplexityClass.linear(mult_operand.id), is_exact_builtin=True, has_primitive_elements=all_prims)
                return AllocationInfo(ComplexityClass.linear(), is_exact_builtin=True, has_primitive_elements=all_prims)
        elif isinstance(node, ast.ListComp):
            has_custom_elt = isinstance(node.elt, ast.Call)
            if isinstance(node.elt, (ast.ListComp, ast.BinOp)):
                cost = ComplexityClass.polynomial(2.0)
            else:
                cost = ComplexityClass.linear()
            return AllocationInfo(cost, is_exact_builtin=True, has_primitive_elements=not has_custom_elt)
        elif isinstance(node, (ast.DictComp, ast.SetComp)):
            has_custom_elt = isinstance(node.value if isinstance(node, ast.DictComp) else node.elt, ast.Call)
            return AllocationInfo(ComplexityClass.linear(), is_exact_builtin=True, has_primitive_elements=not has_custom_elt)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if func_name and node.func.id == func_name:
                return None
            if node.func.id in ("list", "tuple", "dict", "set"):
                if node.args:
                    return AllocationInfo(ComplexityClass.linear(), is_exact_builtin=True, has_primitive_elements=True)
            elif node.func.id and node.func.id[0].isupper():
                # Custom object instantiation (e.g. CustomClass(), CustomList())
                return AllocationInfo(ComplexityClass.linear(), is_exact_builtin=False, has_primitive_elements=False)
        return None

    def _inspect_cache_payload_semantics(
        self,
        func_node: ast.FunctionDef,
        param_names: List[str],
        func_name: str,
        eager_annotations: bool = True,
    ) -> Tuple[bool, bool, bool, bool, bool, Optional[ComplexityClass], Optional[ComplexityClass]]:
        """Inspects whether a memoized/cached function exhibits:
        - has_shared_argument: argument payload passed unmodified across recursive calls.
        - has_unique_argument_allocation: fresh argument payload allocated per recursive call/state.
        - has_shared_return_object: return value references a pre-existing/shared container payload.
        - has_fresh_return_allocation: return value allocates a fresh container per call/state.
        - has_cross_role_alias: argument and return payload reference the exact same underlying shared allocation.
        - argument_payload_class: complexity class of argument payload (if any).
        - return_payload_class: complexity class of return payload (if any).
        """
        container_param_candidates = {
            p for p in param_names
            if any(kw in p.lower() for kw in (
                "shared", "arr", "lst", "list", "items", "data", "nums", "seq",
                "values", "path", "grid", "matrix", "table", "tuple", "payload", "container"
            ))
        }

        rec_calls = [
            n for n in iter_execution_nodes(func_node.body, scope="function", eager_annotations=eager_annotations)
            if isinstance(n, ast.Call) and (
                (isinstance(n.func, ast.Name) and n.func.id == func_name)
                or (isinstance(n.func, ast.Attribute) and n.func.attr == func_name)
            )
        ]

        if len(param_names) > 1:
            for p in param_names[1:]:
                found_invariant = False
                for rc in rec_calls:
                    for a in rc.args:
                        if isinstance(a, ast.Name) and a.id == p:
                            found_invariant = True
                if found_invariant:
                    container_param_candidates.add(p)

        var_to_allocs: Dict[str, Set[str]] = {p: {f"param:{p}"} for p in param_names}
        fresh_alloc_vars: Dict[str, ComplexityClass] = {}

        def _inspect_expr_allocations(
            expr: Optional[ast.AST],
        ) -> Tuple[bool, Set[str], bool, Optional[ComplexityClass]]:
            if expr is None:
                return False, set(), False, None

            if isinstance(expr, ast.Name):
                allocs = var_to_allocs.get(expr.id, set())
                shared_ids = {a for a in allocs if a.startswith("param:") and a[len("param:"):] in container_param_candidates}
                if shared_ids:
                    return True, shared_ids, False, None
                if expr.id in fresh_alloc_vars:
                    return False, set(), True, fresh_alloc_vars[expr.id]
                if expr.id in container_param_candidates or "shared" in expr.id.lower() or any(kw in expr.id.lower() for kw in ("result", "data", "table", "arr")):
                    return True, {f"global:{expr.id}"}, False, None
                return False, set(), False, None

            alloc_info = self._evaluate_allocation_node(expr, func_name=func_name)
            if alloc_info:
                return False, set(), True, alloc_info.cost

            if isinstance(expr, ast.BinOp):
                if isinstance(expr.op, ast.Mult):
                    if isinstance(expr.left, (ast.List, ast.Tuple)) or isinstance(expr.right, (ast.List, ast.Tuple)):
                        return False, set(), True, ComplexityClass.linear("n")
                elif isinstance(expr.op, ast.Add):
                    if isinstance(expr.left, (ast.List, ast.Tuple)) or isinstance(expr.right, (ast.List, ast.Tuple)):
                        return False, set(), True, ComplexityClass.linear("n")

            if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
                if len(expr.elts) <= 32:
                    has_sh = False
                    sh_ids: Set[str] = set()
                    has_fr = False
                    fr_cost: Optional[ComplexityClass] = None
                    for elt in expr.elts:
                        s, s_ids, f, f_c = _inspect_expr_allocations(elt)
                        if s:
                            has_sh = True
                            sh_ids.update(s_ids)
                        if f:
                            has_fr = True
                            fr_cost = ComplexityClass.dominant_of(fr_cost or ComplexityClass.constant(), f_c or ComplexityClass.linear("n"))
                    if has_fr:
                        return has_sh, sh_ids, True, fr_cost
                    if has_sh:
                        return True, sh_ids, False, None
                    return False, set(), False, None
                else:
                    return False, set(), True, ComplexityClass.linear("n")

            if isinstance(expr, ast.Dict):
                if len(expr.keys) <= 32:
                    has_sh = False
                    sh_ids: Set[str] = set()
                    has_fr = False
                    fr_cost: Optional[ComplexityClass] = None
                    for k, v in zip(expr.keys, expr.values):
                        for item in (k, v):
                            if item is not None:
                                s, s_ids, f, f_c = _inspect_expr_allocations(item)
                                if s:
                                    has_sh = True
                                    sh_ids.update(s_ids)
                                if f:
                                    has_fr = True
                                    fr_cost = ComplexityClass.dominant_of(fr_cost or ComplexityClass.constant(), f_c or ComplexityClass.linear("n"))
                    if has_fr:
                        return has_sh, sh_ids, True, fr_cost
                    if has_sh:
                        return True, sh_ids, False, None
                    return False, set(), False, None
                else:
                    return False, set(), True, ComplexityClass.linear("n")

            return False, set(), False, None

        for stmt in iter_execution_nodes(func_node.body, scope="function", eager_annotations=eager_annotations):
            if isinstance(stmt, ast.Assign):
                targets = stmt.targets
                val = stmt.value
                s, s_ids, f, f_c = _inspect_expr_allocations(val)
                for t in targets:
                    if isinstance(t, ast.Name):
                        if f:
                            alloc_id = f"alloc:{getattr(stmt, 'lineno', 0)}:{getattr(stmt, 'col_offset', 0)}:{t.id}"
                            var_to_allocs[t.id] = {alloc_id}
                            fresh_alloc_vars[t.id] = f_c or ComplexityClass.linear("n")
                        elif s:
                            var_to_allocs[t.id] = set(s_ids)
                        elif isinstance(val, ast.Name):
                            var_to_allocs[t.id] = set(var_to_allocs.get(val.id, {f"var:{val.id}"}))
                            if val.id in fresh_alloc_vars:
                                fresh_alloc_vars[t.id] = fresh_alloc_vars[val.id]
            elif isinstance(stmt, ast.AnnAssign) and stmt.value:
                t = stmt.target
                val = stmt.value
                s, s_ids, f, f_c = _inspect_expr_allocations(val)
                if isinstance(t, ast.Name):
                    if f:
                        alloc_id = f"alloc:{getattr(stmt, 'lineno', 0)}:{getattr(stmt, 'col_offset', 0)}:{t.id}"
                        var_to_allocs[t.id] = {alloc_id}
                        fresh_alloc_vars[t.id] = f_c or ComplexityClass.linear("n")
                    elif s:
                        var_to_allocs[t.id] = set(s_ids)
                    elif isinstance(val, ast.Name):
                        var_to_allocs[t.id] = set(var_to_allocs.get(val.id, {f"var:{val.id}"}))
                        if val.id in fresh_alloc_vars:
                            fresh_alloc_vars[t.id] = fresh_alloc_vars[val.id]

        has_unique_argument_allocation = False
        has_shared_argument = False
        argument_payload_class: Optional[ComplexityClass] = None
        arg_shared_allocs: Set[str] = set()

        for rc in rec_calls:
            for a in rc.args:
                s, s_ids, f, f_c = _inspect_expr_allocations(a)
                if f:
                    has_unique_argument_allocation = True
                    argument_payload_class = ComplexityClass.dominant_of(argument_payload_class or ComplexityClass.constant(), f_c or ComplexityClass.linear("n"))
                elif s:
                    has_shared_argument = True
                    arg_shared_allocs.update(s_ids)
                    argument_payload_class = ComplexityClass.dominant_of(argument_payload_class or ComplexityClass.constant(), ComplexityClass.linear("n"))

        if not has_unique_argument_allocation and container_param_candidates:
            for rc in rec_calls:
                for a in rc.args:
                    s, s_ids, f, f_c = _inspect_expr_allocations(a)
                    if s:
                        has_shared_argument = True
                        arg_shared_allocs.update(s_ids)
                        argument_payload_class = ComplexityClass.dominant_of(argument_payload_class or ComplexityClass.constant(), ComplexityClass.linear("n"))

        has_fresh_return_allocation = False
        has_shared_return_object = False
        return_payload_class: Optional[ComplexityClass] = None
        ret_shared_allocs: Set[str] = set()

        for node in iter_execution_nodes(func_node.body, scope="function", eager_annotations=eager_annotations):
            if isinstance(node, ast.Return) and node.value:
                val = node.value
                if isinstance(val, ast.Call) and (
                    (isinstance(val.func, ast.Name) and val.func.id == func_name)
                    or (isinstance(val.func, ast.Attribute) and val.func.attr == func_name)
                ):
                    continue

                s, s_ids, f, f_c = _inspect_expr_allocations(val)
                if f:
                    has_fresh_return_allocation = True
                    return_payload_class = ComplexityClass.dominant_of(return_payload_class or ComplexityClass.constant(), f_c or ComplexityClass.linear("n"))
                if s:
                    has_shared_return_object = True
                    ret_shared_allocs.update(s_ids)
                    return_payload_class = ComplexityClass.dominant_of(return_payload_class or ComplexityClass.constant(), ComplexityClass.linear("n"))

        has_cross_role_alias = bool(
            has_shared_argument
            and has_shared_return_object
            and (arg_shared_allocs & ret_shared_allocs)
            and not has_fresh_return_allocation
        )

        return (
            has_shared_argument,
            has_unique_argument_allocation,
            has_shared_return_object,
            has_fresh_return_allocation,
            has_cross_role_alias,
            argument_payload_class,
            return_payload_class,
        )

    def _iter_mapped_call_arguments(
        self, func_node: ast.FunctionDef, call: ast.Call
    ):
        """Yield named and variadic argument expressions for a recursive call.

        Named parameters retain their effective value. Multiple *args and **kwargs
        values are yielded separately instead of overwriting one another.

        Dynamic positional unpacking makes subsequent positional parameter mappings
        ambiguous, so those mappings are deliberately skipped.
        """
        positional_params = (
            list(getattr(func_node.args, "posonlyargs", []))
            + list(func_node.args.args)
        )
        positional_names = [arg.arg for arg in positional_params]
        poskw_names = [arg.arg for arg in func_node.args.args]
        kwonly_names = [arg.arg for arg in func_node.args.kwonlyargs]
        vararg_name = (
            func_node.args.vararg.arg
            if func_node.args.vararg is not None
            else None
        )
        kwarg_name = (
            func_node.args.kwarg.arg
            if func_node.args.kwarg is not None
            else None
        )

        effective: Dict[str, ast.expr] = {}
        vararg_values: List[ast.expr] = []
        kwarg_values: Dict[str, ast.expr] = {}
        unknown_kwarg_values: List[ast.expr] = []

        positional_index = 0
        positional_mapping_uncertain = False

        for arg in call.args:
            if positional_mapping_uncertain:
                continue

            if isinstance(arg, ast.Starred):
                unpacked = arg.value

                if isinstance(unpacked, (ast.Tuple, ast.List)):
                    for unpacked_arg in unpacked.elts:
                        if positional_index < len(positional_names):
                            effective[positional_names[positional_index]] = (
                                unpacked_arg
                            )
                        elif vararg_name is not None:
                            vararg_values.append(unpacked_arg)

                        positional_index += 1
                else:
                    if positional_index < len(positional_names):
                        # The expansion may fill any remaining positional
                        # parameter, shifting all subsequent positional arguments.
                        positional_mapping_uncertain = True
                    elif vararg_name is not None:
                        # All fixed positional parameters are already filled.
                        vararg_values.append(unpacked)

                continue

            if positional_index < len(positional_names):
                effective[positional_names[positional_index]] = arg
            elif vararg_name is not None:
                vararg_values.append(arg)

            positional_index += 1

        named_parameters = set(poskw_names) | set(kwonly_names)

        def process_literal_dict(dictionary: ast.Dict) -> None:
            for dict_key, dict_value in zip(
                dictionary.keys, dictionary.values
            ):
                if dict_key is None:
                    # An unknown dictionary expansion can overwrite any
                    # named keyword parameter.
                    for parameter_name in named_parameters:
                        effective.pop(parameter_name, None)

                    if kwarg_name is not None:
                        unknown_kwarg_values.append(dict_value)
                    continue

                if (
                    isinstance(dict_key, ast.Constant)
                    and isinstance(dict_key.value, str)
                ):
                    parameter_name = dict_key.value

                    if parameter_name in named_parameters:
                        effective[parameter_name] = dict_value
                    elif kwarg_name is not None:
                        # A dictionary preserves the last value for duplicate
                        # keys while retaining separate entries for distinct keys.
                        kwarg_values[parameter_name] = dict_value
                else:
                    # Dynamic keys may resolve to any named parameter.
                    for parameter_name in named_parameters:
                        effective.pop(parameter_name, None)

                    if kwarg_name is not None:
                        unknown_kwarg_values.append(dict_value)

        for keyword in call.keywords:
            if keyword.arg is not None:
                if (
                    keyword.arg in poskw_names
                    or keyword.arg in kwonly_names
                ):
                    effective[keyword.arg] = keyword.value
                elif kwarg_name is not None:
                    kwarg_values[keyword.arg] = keyword.value

            elif isinstance(keyword.value, ast.Dict):
                process_literal_dict(keyword.value)

            else:
                # Dynamic **mapping expressions may overwrite any named parameter.
                for parameter_name in named_parameters:
                    effective.pop(parameter_name, None)

                if kwarg_name is not None:
                    unknown_kwarg_values.append(keyword.value)

        for parameter_name, argument in effective.items():
            yield parameter_name, argument

        if vararg_name is not None:
            for argument in vararg_values:
                yield vararg_name, argument

        if kwarg_name is not None:
            for argument in kwarg_values.values():
                yield kwarg_name, argument

            for argument in unknown_kwarg_values:
                yield kwarg_name, argument

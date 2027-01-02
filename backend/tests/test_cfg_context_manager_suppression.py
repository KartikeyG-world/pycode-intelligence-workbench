import ast
from textwrap import dedent

import pytest

from app.analyzers.cfg_builder import CFGBuilder


def _build(source: str, func_name: str = "subject"):
    tree = ast.parse(dedent(source).strip())
    before = ast.dump(tree, include_attributes=True)
    cfgs = CFGBuilder.build_all(tree)
    assert ast.dump(tree, include_attributes=True) == before
    cfg = next(c for c in cfgs.values() if c.name == func_name)
    return cfg


def _reachable_from(cfg, start_id: str) -> set[str]:
    visited = set()
    queue = [start_id]
    while queue:
        curr = queue.pop(0)
        if curr in visited:
            continue
        visited.add(curr)
        for edge in cfg.edges:
            if edge.source == curr and edge.target not in visited:
                queue.append(edge.target)
    return visited


def _reachable_handlers(cfg) -> list[str]:
    return [
        b.label
        for b in cfg.nodes.values()
        if b.block_type == "except_handler" and not b.is_unreachable
    ]


def _blocks_with_snippet(cfg, snippet: str):
    return [
        b
        for b in cfg.nodes.values()
        if any(snippet in s for s in b.statement_snippets())
    ]


def _assert_complete_invariants(cfg, expected_cc: int):
    assert cfg.cyclomatic_status == "COMPLETE"
    assert cfg.is_provisional is False
    assert cfg.cyclomatic_discrepancy == 0
    assert cfg.graph_cyclomatic == expected_cc
    assert cfg.decision_cyclomatic == expected_cc
    assert cfg.cyclomatic_complexity == expected_cc
    assert cfg.risk_rank is not None
    assert not any("__exit__/__aexit__" in lim for lim in cfg.limitations)


def _assert_partial_invariants(cfg):
    assert cfg.cyclomatic_status == "PARTIAL"
    assert cfg.is_provisional is True
    assert cfg.risk_rank is None


class TestContextlibSuppressDefiniteSuppression:
    @pytest.mark.parametrize(
        "import_stmt, call_expr",
        [
            ("import contextlib", "contextlib.suppress(ValueError)"),
            ("from contextlib import suppress", "suppress(ValueError)"),
            ("import contextlib as cl", "cl.suppress(ValueError)"),
            ("from contextlib import suppress as sup", "sup(ValueError)"),
        ],
    )
    def test_direct_and_aliased_imports_suppress_matching_raise(self, import_stmt, call_expr):
        cfg = _build(f"""
            {import_stmt}

            def subject():
                with {call_expr}:
                    raise ValueError("boom")
                return 1
        """)

        _assert_complete_invariants(cfg, expected_cc=1)
        assert not any(
            e.edge_type == "raise" and e.target == cfg.exit_id
            for e in cfg.edges
        )
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert not ret_blocks[0].is_unreachable
        assert any(
            e.source == ret_blocks[0].block_id and e.target == cfg.exit_id and e.edge_type == "return"
            for e in cfg.edges
        )

    @pytest.mark.parametrize(
        "suppress_args",
        [
            "ValueError, TypeError",
            "(ValueError, TypeError)",
            "(KeyError, (ValueError, RuntimeError))",
        ],
    )
    def test_finite_list_and_tuple_of_exception_types(self, suppress_args):
        cfg = _build(f"""
            from contextlib import suppress

            def subject(flag):
                with suppress({suppress_args}):
                    if flag:
                        raise ValueError()
                    work()
                return 1
        """)

        # work() is an unknown implicit call candidate and is not proven to be
        # suppressed by the listed exception types.
        _assert_partial_invariants(cfg)
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert not ret_blocks[0].is_unreachable

    def test_subclass_raised_inside_base_suppress_is_suppressed(self):
        cfg = _build("""
            from contextlib import suppress

            class CustomValueError(ValueError):
                pass

            def subject():
                with suppress(ValueError):
                    raise CustomValueError()
                return 1
        """)

        _assert_complete_invariants(cfg, expected_cc=1)
        assert not any(e.edge_type == "raise" for e in cfg.edges)
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert not ret_blocks[0].is_unreachable

    def test_base_raised_inside_subclass_suppress_is_not_suppressed(self):
        cfg = _build("""
            from contextlib import suppress

            class CustomValueError(ValueError):
                pass

            def subject():
                with suppress(CustomValueError):
                    raise ValueError()
                return 1
        """)

        _assert_complete_invariants(cfg, expected_cc=1)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert ret_blocks[0].is_unreachable

    def test_unsuppressed_exception_propagates_and_marks_continuation_unreachable(self):
        cfg = _build("""
            from contextlib import suppress

            def subject():
                with suppress(ValueError):
                    raise TypeError()
                return 1
        """)

        _assert_complete_invariants(cfg, expected_cc=1)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert ret_blocks[0].is_unreachable

    def test_empty_suppress_suppresses_nothing(self):
        cfg = _build("""
            from contextlib import suppress

            def subject():
                with suppress():
                    raise ValueError()
                return 1
        """)

        _assert_complete_invariants(cfg, expected_cc=1)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert ret_blocks[0].is_unreachable

    def test_return_break_continue_still_route_through_cleanup(self):
        cfg = _build("""
            from contextlib import suppress

            def subject(items):
                for item in items:
                    with suppress(ValueError):
                        if item == 0:
                            continue
                        if item < 0:
                            break
                        if item == 1:
                            raise ValueError()
                        return item
                    after_with()
                return None
        """)

        # Comparisons on items and after_with() are implicit candidates.
        _assert_partial_invariants(cfg)
        for label, edge_type in [
            ("With Cleanup (continue)", "continue"),
            ("With Cleanup (break)", "break"),
            ("With Cleanup (return)", "return"),
        ]:
            blocks = [b for b in cfg.nodes.values() if b.label == label]
            assert len(blocks) == 1
            assert any(e.source == blocks[0].block_id and e.edge_type == edge_type for e in cfg.edges)
        after_blocks = _blocks_with_snippet(cfg, "after_with()")
        assert len(after_blocks) == 1
        assert not after_blocks[0].is_unreachable


class TestContextlibSuppressNestedAndTryIntegration:
    def test_outer_try_except_handler_unreachable_when_suppress_catches_raise(self):
        cfg = _build("""
            from contextlib import suppress

            def subject():
                try:
                    with suppress(ValueError):
                        raise ValueError()
                    after_with()
                except ValueError:
                    handle_value_error()
                return 1
        """)

        # The suppressed raise itself does not dispatch to the handler.
        # after_with() remains an implicit candidate and can still reach it.
        raise_blocks = [b for b in cfg.nodes.values() if b.terminator_type == "raise"]
        assert len(raise_blocks) == 1
        handler = [b for b in cfg.nodes.values() if b.block_type == "except_handler"][0]
        assert not any(
            e.source == raise_blocks[0].block_id and e.target == handler.block_id
            for e in cfg.edges
        )
        after_blocks = _blocks_with_snippet(cfg, "after_with()")
        assert len(after_blocks) == 1
        assert after_blocks[0].block_id in _reachable_from(cfg, raise_blocks[0].block_id)

    def test_outer_try_except_handler_completely_unreachable_when_no_implicit_work(self):
        cfg = _build("""
            from contextlib import suppress

            def subject():
                try:
                    with suppress(ValueError):
                        raise ValueError()
                except ValueError:
                    handle_value_error()
                return 1
        """)

        assert _reachable_handlers(cfg) == []
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert not ret_blocks[0].is_unreachable

    def test_mixed_suppressed_and_unsuppressed_raises_inside_try_except(self):
        cfg = _build("""
            from contextlib import suppress

            def subject(flag):
                try:
                    with suppress(ValueError):
                        if flag:
                            raise ValueError()
                        else:
                            raise TypeError()
                    after_with()
                except Exception:
                    handle_exc()
                return 1
        """)

        handler = [b for b in cfg.nodes.values() if b.block_type == "except_handler"][0]
        after_blocks = _blocks_with_snippet(cfg, "after_with()")
        assert len(after_blocks) == 1
        val_raise = _blocks_with_snippet(cfg, "raise ValueError()")[0]
        type_raise = _blocks_with_snippet(cfg, "raise TypeError()")[0]

        val_reach = _reachable_from(cfg, val_raise.block_id)
        type_reach = _reachable_from(cfg, type_raise.block_id)

        assert after_blocks[0].block_id in val_reach
        assert not any(
            e.source == val_raise.block_id and e.target == handler.block_id
            for e in cfg.edges
        )
        assert handler.block_id in type_reach
        assert after_blocks[0].block_id not in type_reach

    def test_inner_finally_runs_before_outer_suppress(self):
        cfg = _build("""
            from contextlib import suppress

            def subject():
                with suppress(ValueError):
                    try:
                        raise ValueError()
                    finally:
                        inner_cleanup()
                after_with()
        """)

        # inner_cleanup() and after_with() are implicit call candidates, so
        # suppress cannot prove it swallows every exceptional path.
        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert cfg.graph_cyclomatic == 2
        assert cfg.decision_cyclomatic == 1
        fin_blocks = [b for b in _blocks_with_snippet(cfg, "inner_cleanup()") if not b.is_unreachable]
        after_blocks = _blocks_with_snippet(cfg, "after_with()")
        raise_block = _blocks_with_snippet(cfg, "raise ValueError()")[0]
        assert len(fin_blocks) == 1
        assert len(after_blocks) == 1
        assert fin_blocks[0].block_id in _reachable_from(cfg, raise_block.block_id)
        assert after_blocks[0].block_id in _reachable_from(cfg, fin_blocks[0].block_id)

    def test_outer_custom_cm_inner_suppress_avoids_outer_exception_cleanup(self):
        cfg = _build("""
            from contextlib import suppress

            def subject(outer_cm):
                with outer_cm():
                    with suppress(ValueError):
                        raise ValueError()
                    after_inner()
                return 1
        """)

        _assert_partial_invariants(cfg)
        assert not any(
            b.label.startswith("With Cleanup (raise") or b.label.startswith("With Cleanup (except")
            for b in cfg.nodes.values()
        )
        after_blocks = _blocks_with_snippet(cfg, "after_inner()")
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert not after_blocks[0].is_unreachable
        assert not ret_blocks[0].is_unreachable

    def test_outer_suppress_inner_custom_cm_keeps_partial_and_continues(self):
        cfg = _build("""
            from contextlib import suppress

            def subject(inner_cm):
                with suppress(ValueError):
                    with inner_cm():
                        raise ValueError()
                return 1
        """)

        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert not ret_blocks[0].is_unreachable

    def test_nested_suppress_inner_miss_outer_hit(self):
        cfg = _build("""
            from contextlib import suppress

            def subject():
                with suppress(TypeError):
                    with suppress(ValueError):
                        raise TypeError()
                    after_inner()
                after_outer()
        """)

        _assert_partial_invariants(cfg)
        after_inner = _blocks_with_snippet(cfg, "after_inner()")[0]
        after_outer = _blocks_with_snippet(cfg, "after_outer()")[0]
        assert after_inner.is_unreachable
        assert not after_outer.is_unreachable

    def test_multi_item_with_suppress_second_and_first(self):
        cfg_second = _build("""
            from contextlib import suppress

            def subject(cm):
                with cm(), suppress(ValueError):
                    raise ValueError()
                return 1
        """)
        _assert_complete_invariants(cfg_second, expected_cc=1)
        assert not _blocks_with_snippet(cfg_second, "return 1")[0].is_unreachable

        cfg_first = _build("""
            from contextlib import suppress

            def subject(cm):
                with suppress(ValueError), cm():
                    raise ValueError()
                return 1
        """)
        _assert_partial_invariants(cfg_first)
        assert any("__exit__/__aexit__" in lim for lim in cfg_first.limitations)
        assert not _blocks_with_snippet(cfg_first, "return 1")[0].is_unreachable


class TestContextlibSuppressConservativeCases:
    @pytest.mark.parametrize(
        "source",
        [
            # Unimported suppress spelling alone
            """
            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Shadowed by module assignment
            """
            from contextlib import suppress
            suppress = custom_suppress

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Shadowed by parameter
            """
            from contextlib import suppress

            def subject(suppress):
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Shadowed by as-binding
            """
            from contextlib import suppress

            def subject():
                with suppress(ValueError) as suppress:
                    raise ValueError()
                return 1
            """,
            # Shadowed module name
            """
            import contextlib

            def subject(contextlib):
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Reassigned module attribute
            """
            import contextlib
            contextlib.suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Reassigned via module alias
            """
            import contextlib
            import contextlib as cl
            cl.suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Reassigned via setattr
            """
            import contextlib
            setattr(contextlib, "suppress", custom_suppress)

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Deleted module attribute
            """
            import contextlib
            del contextlib.suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Wildcard import invalidates static provenance
            """
            from contextlib import suppress
            from other_mod import *

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Relative import is not stdlib
            """
            from .contextlib import suppress

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Import local to an unrelated sibling function
            """
            def other():
                from contextlib import suppress

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Subclassing contextlib.suppress
            """
            import contextlib

            class MySuppress(contextlib.suppress):
                pass

            def subject():
                with MySuppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # async with cannot use sync contextlib.suppress
            """
            from contextlib import suppress

            async def subject():
                async with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
        ],
    )
    def test_unproven_shadowed_reassigned_or_subclassed_preserves_propagation(self, source):
        cfg = _build(source)

        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert ret_blocks[0].is_unreachable

    def test_local_parameter_shadow_in_other_function_does_not_taint_clean_function(self):
        source = """
            from contextlib import suppress

            def other(suppress):
                with suppress(ValueError):
                    raise ValueError()
                return 1

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
        """
        cfg_other = _build(source, func_name="other")
        cfg_subject = _build(source, func_name="subject")

        _assert_partial_invariants(cfg_other)
        assert any(e.edge_type == "raise" and e.target == cfg_other.exit_id for e in cfg_other.edges)

        _assert_complete_invariants(cfg_subject, expected_cc=1)
        assert not any(e.edge_type == "raise" for e in cfg_subject.edges)

    @pytest.mark.parametrize(
        "source",
        [
            # Unknown raised exception
            """
            from contextlib import suppress

            def subject(exc_factory):
                with suppress(ValueError):
                    raise exc_factory()
                return 1
            """,
            # Unknown exception class in suppress()
            """
            from contextlib import suppress

            def subject(UnknownExc):
                with suppress(UnknownExc):
                    raise ValueError()
                return 1
            """,
            # Starred args in suppress()
            """
            from contextlib import suppress

            def subject(excs):
                with suppress(*excs):
                    raise ValueError()
                return 1
            """,
            # Bare reraise inside suppress()
            """
            from contextlib import suppress

            def subject():
                try:
                    raise TypeError()
                except TypeError:
                    with suppress(ValueError):
                        raise
                return 1
            """,
        ],
    )
    def test_unknown_exception_preserves_both_propagation_and_candidate_suppression(self, source):
        cfg = _build(source)

        _assert_partial_invariants(cfg)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert not ret_blocks[0].is_unreachable

    def test_arbitrary_user_context_manager_remains_unchanged(self):
        cfg = _build("""
            def subject(cm):
                with cm():
                    raise ValueError()
                return 1
        """)

        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert ret_blocks[0].is_unreachable


class TestContextlibSuppressAdditionalEdgeCases:
    def test_inner_try_except_handles_raise_before_outer_suppress(self):
        cfg = _build("""
            from contextlib import suppress

            def subject():
                with suppress(ValueError):
                    try:
                        raise ValueError()
                    except ValueError:
                        inner_handle()
                return 1
        """)

        assert not any(b.label == "With Cleanup (suppressed)" for b in cfg.nodes.values())
        # inner_handle() is an implicit call candidate inside suppress().
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert _reachable_handlers(cfg) == ["except ValueError"]
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

    def test_suppress_inside_loop_continues_to_next_iteration(self):
        cfg = _build("""
            from contextlib import suppress

            def subject(items):
                for item in items:
                    with suppress(ValueError):
                        if item == 0:
                            raise ValueError()
                        work(item)
                    after_item()
                return 0
        """)

        _assert_partial_invariants(cfg)
        after_blocks = _blocks_with_snippet(cfg, "after_item()")
        assert len(after_blocks) == 1
        assert not after_blocks[0].is_unreachable

    def test_enclosing_function_verified_import_applies_to_nested_function(self):
        cfg = _build(
            """
            def outer():
                from contextlib import suppress

                def subject():
                    with suppress(ValueError):
                        raise ValueError()
                    return 1

                return subject()
            """,
            func_name="subject",
        )

        _assert_complete_invariants(cfg, expected_cc=1)
        assert not any(e.edge_type == "raise" for e in cfg.edges)
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

    def test_module_and_method_scopes_recognize_verified_suppress(self):
        code = dedent("""
            from contextlib import suppress

            class Worker:
                def run(self):
                    with suppress(KeyError):
                        raise KeyError("k")
                    return "ok"

            with suppress(ValueError):
                raise ValueError("m")
            done = True
        """).strip()
        tree = ast.parse(code)
        cfgs = CFGBuilder.build_all(tree)

        method_cfg = cfgs["Worker.run@4"]
        _assert_complete_invariants(method_cfg, expected_cc=1)
        assert not _blocks_with_snippet(method_cfg, "return 'ok'")[0].is_unreachable

        mod_cfg = cfgs["<module>"]
        _assert_complete_invariants(mod_cfg, expected_cc=1)
        assert not _blocks_with_snippet(mod_cfg, "done = True")[0].is_unreachable

    @pytest.mark.parametrize(
        "source",
        [
            # Partially unresolved tuple/arg list
            """
            from contextlib import suppress

            def subject(UnknownExc):
                with suppress(ValueError, UnknownExc):
                    raise ValueError()
                return 1
            """,
            # Keyword argument to suppress()
            """
            from contextlib import suppress

            def subject():
                with suppress(exc=ValueError):
                    raise ValueError()
                return 1
            """,
            # Explicit raise with cause
            """
            from contextlib import suppress

            def subject(cause):
                with suppress(ValueError):
                    raise ValueError() from cause
                return 1
            """,
        ],
    )
    def test_uncertain_suppress_args_or_cause_keep_both_paths(self, source):
        cfg = _build(source)
        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

    def test_non_call_suppress_and_global_rebind_are_untrusted(self):
        non_call = _build("""
            from contextlib import suppress

            def subject():
                with suppress:
                    raise ValueError()
                return 1
        """)
        _assert_partial_invariants(non_call)
        assert any("__exit__/__aexit__" in lim for lim in non_call.limitations)
        assert _blocks_with_snippet(non_call, "return 1")[0].is_unreachable

        global_rebind = _build("""
            import contextlib

            def mutate():
                global contextlib
                contextlib = fake

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
        """)
        _assert_partial_invariants(global_rebind)
        assert any("__exit__/__aexit__" in lim for lim in global_rebind.limitations)
        assert _blocks_with_snippet(global_rebind, "return 1")[0].is_unreachable


class TestContextlibSuppressPrePRReviewRegressions:
    @pytest.mark.parametrize(
        "source,func_name",
        [
            # Conditional import at module level
            (
                """
                if cond:
                    from contextlib import suppress

                def subject():
                    with suppress(ValueError):
                        raise ValueError()
                    return 1
                """,
                "subject",
            ),
            # Conditional import inside function
            (
                """
                def subject(cond):
                    if cond:
                        from contextlib import suppress
                    with suppress(ValueError):
                        raise ValueError()
                    return 1
                """,
                "subject",
            ),
            # try/except fallback import
            (
                """
                try:
                    from contextlib import suppress
                except ImportError:
                    suppress = custom_suppress

                def subject():
                    with suppress(ValueError):
                        raise ValueError()
                    return 1
                """,
                "subject",
            ),
            # Module-level import occurring after function definition
            (
                """
                def subject():
                    with suppress(ValueError):
                        raise ValueError()
                    return 1

                from contextlib import suppress
                """,
                "subject",
            ),
            # Import occurring after its use in the same function
            (
                """
                def subject():
                    with suppress(ValueError):
                        raise ValueError()
                    from contextlib import suppress
                    return 1
                """,
                "subject",
            ),
            # Import occurring after its use at module level
            (
                """
                with suppress(ValueError):
                    raise ValueError()
                done = 1
                from contextlib import suppress
                """,
                "<module>",
            ),
        ],
    )
    def test_conditional_or_post_use_imports_are_not_trusted(self, source, func_name):
        if func_name == "<module>":
            tree = ast.parse(dedent(source).strip())
            cfg = CFGBuilder.build_all(tree)["<module>"]
            ret_snippet = "done = 1"
        else:
            cfg = _build(source, func_name=func_name)
            ret_snippet = "return 1"

        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        assert _blocks_with_snippet(cfg, ret_snippet)[0].is_unreachable

    @pytest.mark.parametrize(
        "source,func_name",
        [
            # Module variable alias rebinding contextlib.suppress
            (
                """
                import contextlib
                cl = contextlib
                cl.suppress = custom_suppress

                def subject():
                    with contextlib.suppress(ValueError):
                        raise ValueError()
                    return 1
                """,
                "subject",
            ),
            # Module alias rebinding affecting direct from-import
            (
                """
                from contextlib import suppress
                import contextlib
                cl = contextlib
                cl.suppress = custom_suppress

                def subject():
                    with suppress(ValueError):
                        raise ValueError()
                    return 1
                """,
                "subject",
            ),
            # nonlocal rebinding in nested closure invalidates enclosing scope
            (
                """
                def outer():
                    from contextlib import suppress

                    def mutate():
                        nonlocal suppress
                        suppress = custom_suppress

                    with suppress(ValueError):
                        raise ValueError()
                    return 1
                """,
                "outer",
            ),
            # Walrus shadowing in scope
            (
                """
                from contextlib import suppress

                def subject(flag):
                    if flag and (suppress := custom_suppress):
                        pass
                    with suppress(ValueError):
                        raise ValueError()
                    return 1
                """,
                "subject",
            ),
            # Nested def shadowing suppress
            (
                """
                from contextlib import suppress

                def subject():
                    with suppress(ValueError):
                        raise ValueError()
                    def suppress(*args):
                        pass
                    return 1
                """,
                "subject",
            ),
        ],
    )
    def test_alias_assignment_nonlocal_walrus_and_def_shadowing_untrusted(self, source, func_name):
        cfg = _build(source, func_name=func_name)
        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        assert _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

    def test_sibling_parameter_contextlib_rebind_does_not_taint_clean_function(self):
        source = """
            import contextlib

            def other(contextlib):
                cl = contextlib
                cl.suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
        """
        cfg = _build(source, func_name="subject")
        _assert_complete_invariants(cfg, expected_cc=1)
        assert not any(e.edge_type == "raise" for e in cfg.edges)
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

    def test_finally_replacement_exception_is_evaluated_by_enclosing_suppress(self):
        # finally raises TypeError replacing ValueError; outer suppress(TypeError) suppresses it
        suppressed_cfg = _build("""
            from contextlib import suppress

            def subject():
                with suppress(TypeError):
                    try:
                        raise ValueError()
                    finally:
                        raise TypeError()
                return 1
        """)
        _assert_complete_invariants(suppressed_cfg, expected_cc=1)
        assert not any("__exit__/__aexit__" in lim for lim in suppressed_cfg.limitations)
        assert not any(e.edge_type == "raise" for e in suppressed_cfg.edges)
        assert not _blocks_with_snippet(suppressed_cfg, "return 1")[0].is_unreachable

        # finally raises TypeError replacing ValueError; outer suppress(ValueError) does NOT suppress TypeError
        propagated_cfg = _build("""
            from contextlib import suppress

            def subject():
                with suppress(ValueError):
                    try:
                        raise ValueError()
                    finally:
                        raise TypeError()
                return 1
        """)
        _assert_complete_invariants(propagated_cfg, expected_cc=1)
        assert not any("__exit__/__aexit__" in lim for lim in propagated_cfg.limitations)
        assert any(e.edge_type == "raise" and e.target == propagated_cfg.exit_id for e in propagated_cfg.edges)
        assert _blocks_with_snippet(propagated_cfg, "return 1")[0].is_unreachable

        # finally raises ValueError overriding return 1; outer suppress(ValueError) suppresses and continues
        override_return_cfg = _build("""
            from contextlib import suppress

            def subject():
                with suppress(ValueError):
                    try:
                        return 1
                    finally:
                        raise ValueError()
                return 2
        """)
        _assert_complete_invariants(override_return_cfg, expected_cc=1)
        assert not any("__exit__/__aexit__" in lim for lim in override_return_cfg.limitations)
        ret1 = _blocks_with_snippet(override_return_cfg, "return 1")[0]
        ret2 = _blocks_with_snippet(override_return_cfg, "return 2")[0]
        assert not any(e.source == ret1.block_id and e.target == override_return_cfg.exit_id for e in override_return_cfg.edges)
        assert not ret2.is_unreachable

    def test_builtin_exception_hierarchy_base_and_subclass_semantics(self):
        # LookupError suppresses KeyError
        hit = _build("""
            from contextlib import suppress

            def subject():
                with suppress(LookupError):
                    raise KeyError("k")
                return 1
        """)
        _assert_complete_invariants(hit, expected_cc=1)
        assert not _blocks_with_snippet(hit, "return 1")[0].is_unreachable

        # KeyError does not suppress LookupError
        miss = _build("""
            from contextlib import suppress

            def subject():
                with suppress(KeyError):
                    raise LookupError("l")
                return 1
        """)
        _assert_complete_invariants(miss, expected_cc=1)
        assert _blocks_with_snippet(miss, "return 1")[0].is_unreachable

        # Exception does not suppress KeyboardInterrupt; BaseException does
        ki_miss = _build("""
            from contextlib import suppress

            def subject():
                with suppress(Exception):
                    raise KeyboardInterrupt()
                return 1
        """)
        _assert_complete_invariants(ki_miss, expected_cc=1)
        assert _blocks_with_snippet(ki_miss, "return 1")[0].is_unreachable

        ki_hit = _build("""
            from contextlib import suppress

            def subject():
                with suppress(BaseException):
                    raise KeyboardInterrupt()
                return 1
        """)
        _assert_complete_invariants(ki_hit, expected_cc=1)
        assert not _blocks_with_snippet(ki_hit, "return 1")[0].is_unreachable

    def test_deterministic_cfg_output_across_repeated_analyses(self):
        code = dedent("""
            from contextlib import suppress

            def subject(flag, exc_factory, cm):
                with suppress(ValueError, TypeError):
                    if flag:
                        raise ValueError()
                with cm(), suppress(KeyError):
                    raise KeyError()
                with suppress(RuntimeError):
                    raise exc_factory()
                return 1
        """).strip()

        results = []
        for _ in range(5):
            tree = ast.parse(code)
            before = ast.dump(tree, include_attributes=True)
            cfgs = CFGBuilder.build_all(tree)
            assert ast.dump(tree, include_attributes=True) == before
            results.append({sid: cfg.to_dict() for sid, cfg in cfgs.items()})

        for result in results[1:]:
            assert result == results[0]

    @pytest.mark.parametrize(
        "source",
        [
            # Tuple unpacking creating alias to contextlib
            """
            import contextlib
            a, b = contextlib, other
            a.suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Nested tuple unpacking affecting direct from-import
            """
            from contextlib import suppress
            import contextlib
            (x, (cl, y)) = (1, (contextlib, 2))
            cl.suppress = custom_suppress

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Starred unpacking alias + setattr
            """
            import contextlib
            cl, *rest = contextlib, other
            setattr(cl, "suppress", custom_suppress)

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Global alias imported inside function + mutated in another function
            """
            def setup():
                global cl
                import contextlib as cl

            def mutate():
                cl.suppress = custom_suppress

            def subject():
                with cl.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Global alias imported inside function mutates direct suppress import
            """
            from contextlib import suppress

            def setup():
                global cl
                import contextlib as cl

            def mutate():
                global cl
                cl.suppress = custom_suppress

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
        ],
    )
    def test_tuple_unpacking_and_global_function_alias_mutations_are_untrusted(self, source):
        cfg = _build(source)
        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        assert _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

    def test_unknown_inner_cm_may_replace_exception_before_outer_suppress(self):
        cfg = _build("""
            from contextlib import suppress

            def subject(inner_cm):
                with suppress(ValueError):
                    with inner_cm():
                        raise ValueError()
                return 1
        """)
        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

        empty_sup = _build("""
            from contextlib import suppress

            def subject(inner_cm):
                with suppress():
                    with inner_cm():
                        raise ValueError()
                return 1
        """)
        _assert_partial_invariants(empty_sup)
        assert any("__exit__/__aexit__" in lim for lim in empty_sup.limitations)
        assert any(e.edge_type == "raise" and e.target == empty_sup.exit_id for e in empty_sup.edges)
        assert _blocks_with_snippet(empty_sup, "return 1")[0].is_unreachable

    def test_exception_group_and_except_star_remain_conservative(self):
        eg_leaf_suppressed = _build("""
            from contextlib import suppress

            def subject():
                with suppress(ValueError):
                    raise ExceptionGroup("eg", [ValueError("v")])
                return 1
        """)
        _assert_partial_invariants(eg_leaf_suppressed)
        assert any("__exit__/__aexit__" in lim for lim in eg_leaf_suppressed.limitations)
        assert any(e.edge_type == "raise" and e.target == eg_leaf_suppressed.exit_id for e in eg_leaf_suppressed.edges)
        assert not _blocks_with_snippet(eg_leaf_suppressed, "return 1")[0].is_unreachable

        eg_type_suppressed = _build("""
            from contextlib import suppress

            def subject():
                with suppress(ExceptionGroup):
                    raise ExceptionGroup("eg", [ValueError("v")])
                return 1
        """)
        _assert_partial_invariants(eg_type_suppressed)
        assert any(e.edge_type == "raise" and e.target == eg_type_suppressed.exit_id for e in eg_type_suppressed.edges)
        assert not _blocks_with_snippet(eg_type_suppressed, "return 1")[0].is_unreachable

        eg_empty = _build("""
            from contextlib import suppress

            def subject():
                with suppress():
                    raise ExceptionGroup("eg", [ValueError("v")])
                return 1
        """)
        _assert_partial_invariants(eg_empty)
        assert any(e.edge_type == "raise" and e.target == eg_empty.exit_id for e in eg_empty.edges)
        assert _blocks_with_snippet(eg_empty, "return 1")[0].is_unreachable

        eg_except_star = _build("""
            from contextlib import suppress

            def subject():
                try:
                    with suppress(ValueError):
                        raise ExceptionGroup("eg", [ValueError("v")])
                except* ValueError:
                    handle()
                return 1
        """)
        _assert_partial_invariants(eg_except_star)
        assert _reachable_handlers(eg_except_star) == ["except* ValueError"]
        assert any(e.edge_type == "raise" and e.target == eg_except_star.exit_id for e in eg_except_star.edges)
        assert not _blocks_with_snippet(eg_except_star, "return 1")[0].is_unreachable

    def test_zero_execution_guarantee_never_runs_analyzed_source(self):
        code = dedent("""
            from contextlib import suppress

            raise SystemExit(99)

            def subject():
                with suppress(ValueError):
                    raise AssertionError("must not execute")
                return 1
        """).strip()
        tree = ast.parse(code)
        before = ast.dump(tree, include_attributes=True)
        cfgs = CFGBuilder.build_all(tree)
        assert ast.dump(tree, include_attributes=True) == before
        assert "<module>" in cfgs
        assert "subject@5" in cfgs


class TestDynamicNamespaceMutations:
    @pytest.mark.parametrize(
        "source",
        [
            # Module-level globals()["contextlib"] replacement
            """
            import contextlib
            globals()["contextlib"] = custom_contextlib

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Function-level globals()["contextlib"] replacement
            """
            import contextlib

            def mutate():
                globals()["contextlib"] = custom_contextlib

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Deletion via globals()
            """
            import contextlib
            del globals()["contextlib"]

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # globals() write targeting imported module alias
            """
            import contextlib as cl
            globals()["cl"] = custom_contextlib

            def subject():
                with cl.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # globals() write targeting from-imported alias
            """
            from contextlib import suppress as sup
            globals()["sup"] = custom_suppress

            def subject():
                with sup(ValueError):
                    raise ValueError()
                return 1
            """,
            # Alias of globals() mutating module binding
            """
            import contextlib
            g = globals()
            g["contextlib"] = custom_contextlib

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # sys.modules["contextlib"] replacement affecting subsequent import
            """
            import sys
            sys.modules["contextlib"] = custom_mod

            def subject():
                from contextlib import suppress
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # del sys.modules["contextlib"]
            """
            import sys
            import contextlib
            del sys.modules["contextlib"]

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Alias of sys.modules (variable and import alias)
            """
            import sys as s
            mods = s.modules
            mods["contextlib"] = custom_mod

            def subject():
                import contextlib
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Attribute mutation on sys.modules["contextlib"]
            """
            import sys
            import contextlib
            sys.modules["contextlib"].suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # setattr on sys.modules["contextlib"]
            """
            import sys
            from contextlib import suppress
            setattr(sys.modules["contextlib"], "suppress", custom_suppress)

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Alias to sys.modules["contextlib"] mutated via attribute
            """
            import sys
            import contextlib
            cl = sys.modules["contextlib"]
            cl.suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Unknown/dynamic key write via globals()
            """
            import contextlib

            def mutate(key):
                globals()[key] = custom_contextlib

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Unknown/dynamic key write via sys.modules
            """
            import sys
            import contextlib

            def mutate(key):
                sys.modules[key] = custom_mod

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Unknown/dynamic key attribute mutation via sys.modules
            """
            import sys
            import contextlib

            def mutate(key):
                sys.modules[key].suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Alias to unknown sys.modules key mutated via attribute
            """
            import sys
            import contextlib

            def mutate(key):
                mod = sys.modules[key]
                mod.suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # builtins.globals() write
            """
            import builtins
            import contextlib
            builtins.globals()["contextlib"] = custom_contextlib

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # globals().update / pop / setdefault / clear
            """
            import contextlib
            globals().update({"contextlib": custom_contextlib})

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            """
            import contextlib
            globals().pop("contextlib", None)

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            """
            import contextlib
            globals().setdefault("contextlib", custom_contextlib)

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            """
            import contextlib
            globals().clear()

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # sys.modules.update / pop / setdefault / clear
            """
            import sys
            import contextlib
            sys.modules.update({"contextlib": custom_mod})

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            """
            import sys
            import contextlib
            sys.modules.pop("contextlib", None)

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            """
            import sys
            import contextlib
            sys.modules.setdefault("contextlib", custom_mod)

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            """
            import sys
            import contextlib
            sys.modules.clear()

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # globals()["contextlib"].suppress = custom_suppress
            """
            import contextlib
            globals()["contextlib"].suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # setattr(globals()["contextlib"], "suppress", custom_suppress)
            """
            from contextlib import suppress
            import contextlib
            setattr(globals()["contextlib"], "suppress", custom_suppress)

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # cl = globals()["contextlib"]; cl.suppress = custom_suppress
            """
            import contextlib
            cl = globals()["contextlib"]
            cl.suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Unknown/dynamic key attribute mutation via globals()
            """
            import contextlib

            def mutate(key):
                globals()[key].suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Alias to unknown globals() key mutated via attribute
            """
            import contextlib

            def mutate(key):
                mod = globals()[key]
                mod.suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Unknown globals()[key].suppress mutation can mutate a module object aliased in globals, affecting local imports
            """
            import contextlib as cl

            def mutate(key):
                globals()[key].suppress = custom_suppress

            def subject():
                import contextlib
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # contextlib.__dict__["suppress"] = custom_suppress
            """
            import contextlib
            contextlib.__dict__["suppress"] = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Alias of contextlib.__dict__ mutated
            """
            import contextlib
            d = contextlib.__dict__
            d["suppress"] = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # contextlib.__dict__.update(...)
            """
            from contextlib import suppress
            import contextlib
            contextlib.__dict__.update({"suppress": custom_suppress})

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # contextlib.__dict__[key] = custom_suppress
            """
            import contextlib

            def mutate(key):
                contextlib.__dict__[key] = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # vars(contextlib)["suppress"] = custom_suppress
            """
            import contextlib
            vars(contextlib)["suppress"] = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # vars(sys.modules["contextlib"])["suppress"] = custom_suppress
            """
            import sys
            from contextlib import suppress
            vars(sys.modules["contextlib"])["suppress"] = custom_suppress

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Module-level vars()["contextlib"] = custom_contextlib
            """
            import contextlib
            vars()["contextlib"] = custom_contextlib

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Module-level vars().update(...)
            """
            import contextlib
            vars().update({"contextlib": custom_contextlib})

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Function-local vars()["suppress"] = custom_suppress
            """
            def subject():
                from contextlib import suppress
                vars()["suppress"] = custom_suppress
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
        ],
    )
    def test_dynamic_namespace_mutations_untrust_suppress(self, source):
        cfg = _build(source)
        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)

    @pytest.mark.parametrize(
        "source",
        [
            # Read-only constant-key globals() lookup must not invalidate origins
            """
            import contextlib

            def inspect_contextlib():
                return globals()["contextlib"]

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Read-only unknown-key globals() lookup must not invalidate origins
            """
            from contextlib import suppress

            def inspect_global(name):
                return globals()[name]

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Shadowed user-defined globals() must not be treated as built-in globals()
            """
            from contextlib import suppress

            def globals():
                return {}

            def mutate():
                globals()["suppress"] = custom_suppress

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Unrelated statically known globals() key leaves suppress trusted
            """
            from contextlib import suppress
            globals()["other_name"] = custom_value

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # globals() write to alias cl leaves unaffected from-import suppress trusted
            """
            import contextlib as cl
            from contextlib import suppress
            globals()["cl"] = custom_contextlib

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # globals()["contextlib"] does not taint local import inside another function
            """
            def mutate():
                globals()["contextlib"] = custom_contextlib

            def subject():
                import contextlib
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Read-only __dict__ and vars() lookups must not invalidate origins
            """
            import contextlib

            def inspect_dict():
                return contextlib.__dict__["suppress"]

            def inspect_vars(name):
                return vars(contextlib)[name]

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Shadowed user-defined vars() must not be treated as built-in vars()
            """
            from contextlib import suppress

            def vars(*args):
                return {}

            def mutate():
                vars()["suppress"] = custom_suppress

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
        ],
    )
    def test_read_only_shadowed_globals_and_unrelated_mutations_preserve_suppress(self, source):
        cfg = _build(source)
        _assert_complete_invariants(cfg, 1)
        assert not any(e.edge_type == "raise" for e in cfg.edges)
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

    @pytest.mark.parametrize(
        "source",
        [
            # Read-only unknown-key sys.modules lookup must not invalidate FunctionIndex origin
            """
            import sys
            from contextlib import suppress

            def inspect_mod(name):
                return sys.modules[name]

            def subject():
                with suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Dynamic globals()[key] does not taint local import inside another function
            """
            def mutate(key):
                globals()[key] = custom_contextlib

            def subject():
                import contextlib
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
            # Unrelated statically known sys.modules entry leaves contextlib.suppress trusted
            """
            import sys
            import contextlib
            sys.modules["other_mod"] = custom_mod
            sys.modules["other_mod"].suppress = custom_suppress

            def subject():
                with contextlib.suppress(ValueError):
                    raise ValueError()
                return 1
            """,
        ],
    )
    def test_function_index_preserves_suppress_origin_when_exception_types_is_conservative(self, source):
        from app.analyzers.function_index import FunctionIndex

        tree = ast.parse(dedent(source).strip())
        idx = FunctionIndex.from_ast(tree)
        subj = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "subject")
        with_stmt = next(n for n in ast.walk(subj) if isinstance(n, ast.With))
        assert idx.resolve_origin(with_stmt.items[0].context_expr.func, subj) == "contextlib.suppress"
        cfg = _build(source)
        _assert_partial_invariants(cfg)

    def test_ordinary_context_manager_remains_partial_with_exception_propagation(self):
        cfg = _build("""
            def subject(cm, flag):
                with cm():
                    if flag:
                        raise ValueError()
                return 1
        """)
        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable


class TestAssertSuppressionRouting:
    @pytest.mark.parametrize(
        "source, expected_cc",
        [
            (
                """
                from contextlib import suppress

                def subject():
                    with suppress(AssertionError):
                        assert False
                    return 1
                """,
                2,
            ),
            (
                """
                from contextlib import suppress

                def subject(cond):
                    with suppress(Exception):
                        assert cond
                    return 1
                """,
                2,
            ),
            (
                """
                from contextlib import suppress

                def subject(a, b):
                    with suppress(AssertionError):
                        assert a and b
                    return 1
                """,
                3,
            ),
            (
                """
                from contextlib import suppress

                def subject(cond, x, y):
                    with suppress(AssertionError):
                        assert x if cond else y
                    return 1
                """,
                3,
            ),
        ],
    )
    def test_suppress_assertion_error_catches_assert_failure(self, source, expected_cc):
        cfg = _build(source)
        _assert_complete_invariants(cfg, expected_cc)
        assert not any(e.edge_type == "raise" for e in cfg.edges)
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

    def test_unsuppressed_assert_still_propagates_assertion_error(self):
        cfg = _build("""
            from contextlib import suppress

            def subject():
                with suppress(ValueError):
                    assert False
                return 1
        """)
        _assert_complete_invariants(cfg, 2)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

    def test_arbitrary_cm_with_assert_remains_partial(self):
        cfg = _build("""
            def subject(cm):
                with cm():
                    assert False
                return 1
        """)
        _assert_partial_invariants(cfg)
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)

    def test_outer_try_except_handler_unreachable_when_suppress_catches_assert(self):
        cfg = _build("""
            from contextlib import suppress

            def subject():
                try:
                    with suppress(AssertionError):
                        assert False
                except AssertionError:
                    handle()
                return 1
        """)
        raise_blocks = [b for b in cfg.nodes.values() if b.terminator_type == "raise"]
        assert len(raise_blocks) == 1
        handler = [b for b in cfg.nodes.values() if b.block_type == "except_handler"][0]
        assert handler.block_id not in _reachable_from(cfg, raise_blocks[0].block_id)
        ret_blocks = _blocks_with_snippet(cfg, "return 1")
        assert len(ret_blocks) == 1
        assert ret_blocks[0].block_id in _reachable_from(cfg, raise_blocks[0].block_id)
        assert not ret_blocks[0].is_unreachable

    def test_assert_failure_runs_inner_finally_before_outer_suppress(self):
        cfg = _build("""
            from contextlib import suppress

            def subject():
                with suppress(AssertionError):
                    try:
                        assert False
                    finally:
                        inner_cleanup()
                return 1
        """)
        _assert_partial_invariants(cfg)
        # inner_cleanup() is an implicit call candidate inside suppress().
        assert any("__exit__/__aexit__" in lim for lim in cfg.limitations)
        fin_blocks = [b for b in _blocks_with_snippet(cfg, "inner_cleanup()") if not b.is_unreachable]
        assert len(fin_blocks) >= 1
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable


_UNPROVEN_LIMITATION = "exception suppression cannot be statically proven"


def _manager(
    exit_body: str,
    header: str = "class Guard:",
    exit_def: str = "def __exit__(self, exc_type, exc, tb):",
) -> str:
    """Source of a context-manager class whose exit method has the given body."""
    body = "\n".join(f"        {line}" for line in dedent(exit_body).strip().splitlines())
    return f"{header}\n    def __enter__(self):\n        return self\n    {exit_def}\n{body}\n"


def _build_guarded(manager: str, with_item: str = "Guard()", before: str = "", func: str = "def subject():"):
    """A function whose managed body always raises, followed by ``return 1``."""
    keyword = "async with" if func.startswith("async") else "with"
    setup = f"    {before}\n" if before else ""
    return _build(f"{manager}\n{func}\n{setup}    {keyword} {with_item}:\n        raise ValueError()\n    return 1\n")


def _assert_suppressed(cfg, provenance: str):
    assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable
    assert not any(e.edge_type == "raise" for e in cfg.edges)
    assert any(e.label == f"suppressed by {provenance}" for e in cfg.edges)


def _assert_propagated(cfg, provenance: str):
    assert _blocks_with_snippet(cfg, "return 1")[0].is_unreachable
    assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
    assert any(e.label == f"raise -> cleanup (not suppressed by {provenance})" for e in cfg.edges)


def _assert_unproven(cfg):
    _assert_partial_invariants(cfg)
    assert any(_UNPROVEN_LIMITATION in lim for lim in cfg.limitations)
    assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
    assert not any("suppressed by" in (e.label or "") for e in cfg.edges)


class TestSourceDefinedExitTruthValue:
    @pytest.mark.parametrize(
        "exit_body",
        [
            "return True",
            "return 1",
            "return 'handled'",
            "return not False",
            '"""Swallow everything."""\nreturn True',
            "if exc_type is None:\n    return True\nelse:\n    return True",
            "try:\n    return True\nfinally:\n    pass",
        ],
    )
    def test_true_result_suppresses(self, exit_body):
        cfg = _build_guarded(_manager(exit_body))
        _assert_complete_invariants(cfg, expected_cc=1)
        _assert_suppressed(cfg, "Guard.__exit__ (line 4)")

    @pytest.mark.parametrize(
        "exit_body",
        [
            "return False",
            "return None",
            "return 0",
            "return not True",
            "return",
            "pass",
            "if exc_type is None:\n    return False",
        ],
    )
    def test_false_result_propagates(self, exit_body):
        cfg = _build_guarded(_manager(exit_body))
        _assert_complete_invariants(cfg, expected_cc=1)
        _assert_propagated(cfg, "Guard.__exit__ (line 4)")

    @pytest.mark.parametrize(
        "exit_body",
        [
            "return self.quiet",
            "return decide(exc)",
            "return exc_type is ValueError",
            "return issubclass(exc_type, ValueError)",
            "return True and self.quiet",
            "return NotImplemented",
            # Different paths disagree, or one falls off the end.
            "if exc_type is None:\n    return False\nreturn True",
            "if self.quiet:\n    return True",
            "for _ in self.items:\n    return True",
            "with self.lock:\n    return True",
            "try:\n    return True\nexcept OSError:\n    pass",
            # No path returns a value at all.
            "raise RuntimeError()",
        ],
    )
    def test_unsupported_or_dynamic_result_stays_partial(self, exit_body):
        _assert_unproven(_build_guarded(_manager(exit_body)))

    def test_nested_function_return_is_not_the_exit_result(self):
        cfg = _build_guarded(_manager("def helper():\n    return True\nreturn False"))
        _assert_propagated(cfg, "Guard.__exit__ (line 4)")


class TestSourceDefinedManagerResolution:
    def test_name_bound_only_to_the_constructor(self):
        cfg = _build_guarded(_manager("return True"), with_item="guard as g", before="guard = Guard()")
        _assert_suppressed(cfg, "Guard.__exit__ (line 4)")

    def test_inherited_exit_is_found(self):
        cfg = _build_guarded(_manager("return True") + "class Child(Guard):\n    pass\n", with_item="Child()")
        _assert_complete_invariants(cfg, expected_cc=1)
        _assert_suppressed(cfg, "Guard.__exit__ (line 4)")

    def test_overriding_exit_wins_over_the_base(self):
        child = "class Child(Guard):\n    def __exit__(self, *exc_info):\n        return False\n"
        cfg = _build_guarded(_manager("return True") + child, with_item="Child()")
        _assert_propagated(cfg, "Child.__exit__ (line 7)")

    def test_multiple_inheritance_follows_the_mro(self):
        classes = (
            _manager("return True")
            + "class Loud(Guard):\n    def __exit__(self, *exc_info):\n        return False\n"
            + "class Plain(Guard):\n    pass\n"
            + "class Both(Plain, Loud):\n    pass\n"
        )
        _assert_propagated(_build_guarded(classes, with_item="Both()"), "Loud.__exit__ (line 7)")

    def test_class_defined_in_the_same_function(self):
        cfg = _build("""
            def subject():
                class Guard:
                    def __enter__(self):
                        return self
                    def __exit__(self, *exc_info):
                        return True
                with Guard():
                    raise ValueError()
                return 1
        """)
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable
        assert not any(e.edge_type == "raise" for e in cfg.edges)

    @pytest.mark.parametrize(
        "with_item, before, func",
        [
            ("guard", "", "def subject(guard: Guard):"),
            ("guard", "", "def subject(guard):"),
            ("make()", "", "def subject():"),
            ("guard", "guard = Guard() if flag else other()", "def subject(flag):"),
            ("guard", "guard = Guard(); guard = other()", "def subject():"),
            ("Guard", "", "def subject():"),
            ("Guard()", "Guard = other", "def subject():"),
            ("Guard()", "", "def subject(Guard):"),
            # Binding the target can raise inside the managed region.
            ("Guard() as (a, b)", "", "def subject():"),
        ],
    )
    def test_ambiguous_receiver_stays_partial(self, with_item, before, func):
        _assert_unproven(_build_guarded(_manager("return True"), with_item, before, func))

    def test_name_rebound_by_a_nested_function_stays_partial(self):
        cfg = _build(_manager("return True") + dedent("""
            def subject():
                guard = Guard()
                def swap():
                    nonlocal guard
                    guard = other()
                swap()
                with guard:
                    raise ValueError()
                return 1
        """))
        _assert_unproven(cfg)

    @pytest.mark.parametrize(
        "manager",
        [
            _manager("return True", header="@register\nclass Guard:"),
            _manager("return True", header="class Guard(metaclass=Meta):"),
            _manager("return True", header="class Guard(ImportedBase):"),
            _manager("return True", exit_def="@log\n    def __exit__(self, exc_type, exc, tb):"),
            _manager("return True", exit_def="@staticmethod\n    def __exit__(exc_type, exc, tb):"),
            _manager("return True") + "    def __new__(cls):\n        return other()\n",
            _manager("return True") + "    __exit__ = other\n",
            _manager("return True") + "    def __exit__(self, *exc_info):\n        return False\n",
            _manager("return True") + _manager("return False"),
            "if flag:\n    class Guard:\n        def __enter__(self): return self\n        def __exit__(self, *a): return True\n",
            "class Guard:\n    def __exit__(self, *exc_info):\n        return True\n",
            "class Guard:\n    def __enter__(self):\n        return self\n",
        ],
    )
    def test_dynamic_or_incomplete_class_stays_partial(self, manager):
        _assert_unproven(_build_guarded(manager))

    @pytest.mark.parametrize(
        "patch",
        [
            "Guard.__exit__ = other",
            "del Guard.__exit__",
            "setattr(Guard, '__exit__', other)",
            "setattr(Guard, name, other)",
            "type.__setattr__(Guard, '__exit__', other)",
            "Alias = Guard\nAlias.__exit__ = other",
            "Guard.__bases__ = (Other,)",
            "mock.patch.object(Guard, '__exit__', other).start()",
            "mock.patch('app.Guard.__exit__', other).start()",
            "instrument(Guard)",
            "instrument(target=Guard)",
            "Guard = other",
            "globals()['Guard'] = other",
            "globals().update(names)",
            "exec(source)",
        ],
    )
    def test_patched_or_rebound_class_stays_partial(self, patch):
        _assert_unproven(_build_guarded(_manager("return True") + patch + "\n"))

    def test_reading_the_class_does_not_remove_the_proof(self):
        manager = _manager("return True") + "print(isinstance(value, Guard), Guard())\n"
        _assert_suppressed(_build_guarded(manager), "Guard.__exit__ (line 4)")

    @pytest.mark.parametrize(
        "exit_def, exit_body",
        [
            ("def __exit__(self):", "return True"),
            ("def __exit__(self, exc_type, exc, tb, extra):", "return True"),
            ("def __exit__(self, exc_type, exc, tb, *, extra):", "return True"),
            ("async def __exit__(self, exc_type, exc, tb):", "return False"),
            ("def __exit__(self, exc_type, exc, tb):", "yield\nreturn False"),
        ],
    )
    def test_exit_that_the_protocol_call_does_not_run_to_its_return(self, exit_def, exit_body):
        _assert_unproven(_build_guarded(_manager(exit_body, exit_def=exit_def)))


class TestSourceDefinedAsyncManagers:
    ASYNC_GUARD = (
        "class Guard:\n    async def __aenter__(self):\n        return self\n"
        "    async def __aexit__(self, exc_type, exc, tb):\n        return {result}\n"
    )

    def test_async_exit_results(self):
        func = "async def subject():"
        suppressed = _build_guarded(self.ASYNC_GUARD.format(result="True"), func=func)
        _assert_complete_invariants(suppressed, expected_cc=1)
        _assert_suppressed(suppressed, "Guard.__aexit__ (line 4)")
        propagated = _build_guarded(self.ASYNC_GUARD.format(result="False"), func=func)
        _assert_propagated(propagated, "Guard.__aexit__ (line 4)")

    @pytest.mark.parametrize(
        "manager, func",
        [
            # A plain def may return any awaitable.
            (ASYNC_GUARD.format(result="True").replace("async def __aexit__", "def __aexit__"), "async def subject():"),
            # Each statement kind uses only its own protocol.
            (_manager("return True"), "async def subject():"),
            (ASYNC_GUARD.format(result="True"), "def subject():"),
            (ASYNC_GUARD.format(result="await decide()"), "async def subject():"),
        ],
    )
    def test_unproven_async_dispatch_stays_partial(self, manager, func):
        _assert_unproven(_build_guarded(manager, func=func))


class TestSourceDefinedManagerRouting:
    QUIET = _manager("return True", header="class Quiet:")
    PLAIN = _manager("return False", header="class Plain:")

    @pytest.mark.parametrize("manager", ["Quiet()", "Plain()"])
    def test_cleanup_runs_on_normal_and_abrupt_exits(self, manager):
        cfg = _build(self.QUIET + self.PLAIN + dedent(f"""
            def subject(first, second, third, fourth):
                while True:
                    with {manager}:
                        if first:
                            return 1
                        if second:
                            break
                        if third:
                            continue
                        if fourth:
                            raise ValueError()
                        value = 2
                    after = 3
                return 4
        """))
        assert cfg.cyclomatic_status == "COMPLETE"
        labels = {b.label for b in cfg.nodes.values() if not b.is_unreachable}
        abrupt = "suppressed" if manager == "Quiet()" else "raise"
        assert {
            "With Cleanup", "With Cleanup (return)", "With Cleanup (break)",
            "With Cleanup (continue)", f"With Cleanup ({abrupt})",
        } <= labels
        # Only the exceptional exit depends on the result of __exit__.
        assert sum("suppressed by" in (e.label or "") for e in cfg.edges) == 1
        assert any(e.edge_type == "raise" for e in cfg.edges) is (manager == "Plain()")

    def test_outer_handler_depends_on_the_inner_result(self):
        source = """
            def subject(guard):
                try:
                    with guard:
                        pass
                    with {manager}:
                        raise ValueError()
                    return 1
                except ValueError:
                    return 2
        """
        for manager, explicit_edge in [("Quiet()", False), ("Plain()", True)]:
            cfg = _build(self.QUIET + self.PLAIN + dedent(source.format(manager=manager)))
            assert any(e.label == "except_dispatch (matched)" for e in cfg.edges) is explicit_edge
            assert _blocks_with_snippet(cfg, "return 1")[0].is_unreachable is explicit_edge

    def test_unknown_exception_type_is_suppressed_too(self):
        cfg = _build(self.QUIET + "\ndef subject(error):\n    with Quiet():\n        raise error\n    return 1\n")
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable
        assert not any(e.edge_type == "raise" for e in cfg.edges)

    @pytest.mark.parametrize(
        "statement",
        ["return work()", "import plugin; return 2", "yield from items", "return items[0]"],
    )
    def test_implicit_exceptions_reach_the_continuation(self, statement):
        cfg = _build(self.QUIET + f"\ndef subject(items):\n    with Quiet():\n        {statement}\n    return 1\n")
        _assert_partial_invariants(cfg)
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable
        assert not any(e.edge_type == "raise" for e in cfg.edges)
        assert not any(_UNPROVEN_LIMITATION in lim for lim in cfg.limitations)

    def test_implicit_exception_passes_through_a_propagating_manager(self):
        cfg = _build(self.PLAIN + "\ndef subject():\n    with Plain():\n        work()\n    return 1\n")
        _assert_partial_invariants(cfg)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        assert any("source-defined context manager" in lim for lim in cfg.limitations)
        assert not any(_UNPROVEN_LIMITATION in lim for lim in cfg.limitations)

    def test_propagating_inner_manager_keeps_outer_suppress_proven(self):
        cfg = _build("from contextlib import suppress\n" + self.PLAIN + dedent("""
            def subject():
                with suppress(ValueError), Plain():
                    raise ValueError()
                return 1
        """))
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable
        assert not any(e.edge_type == "raise" for e in cfg.edges)

    def test_inner_suppression_hides_the_exception_from_an_unproven_outer_manager(self):
        cfg = _build(self.QUIET + dedent("""
            def subject(outer):
                with outer:
                    with Quiet():
                        raise ValueError()
                    return 1
        """))
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

    def test_suppressed_implicit_exception_never_reaches_an_unproven_outer_manager(self):
        cfg = _build(self.QUIET + "\ndef subject(outer):\n    with outer, Quiet():\n        work()\n    return 1\n")
        assert not any(_UNPROVEN_LIMITATION in lim for lim in cfg.limitations)
        assert not any(e.edge_type == "raise" for e in cfg.edges)

    def test_later_item_is_entered_inside_the_earlier_manager(self):
        cfg = _build(self.QUIET + "\ndef subject():\n    with Quiet(), connect():\n        return 2\n    return 1\n")
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable

    def test_suppressing_exit_that_may_raise_keeps_both_outcomes(self):
        manager = _manager("log(exc)\nreturn True")
        cfg = _build_guarded(manager)
        _assert_partial_invariants(cfg)
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable
        assert any(e.label == "suppressed by Guard.__exit__ (line 4) (candidate)" for e in cfg.edges)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        assert any("proven to suppress exceptions, but its body may itself raise" in lim for lim in cfg.limitations)

    def test_propagating_exit_that_may_raise_never_suppresses(self):
        cfg = _build_guarded(_manager("self.close()\nreturn False"))
        _assert_partial_invariants(cfg)
        _assert_propagated(cfg, "Guard.__exit__ (line 4)")
        assert any("proven to propagate exceptions, but its body may itself raise" in lim for lim in cfg.limitations)

    def test_replacement_exception_makes_an_outer_suppress_uncertain(self):
        cfg = _build("from contextlib import suppress\n" + _manager("self.close()") + dedent("""
            def subject():
                with suppress(ValueError):
                    with Guard():
                        raise ValueError()
                return 1
        """))
        _assert_partial_invariants(cfg)
        assert any(e.edge_type == "raise" and e.target == cfg.exit_id for e in cfg.edges)
        assert any(e.label == "suppressed (candidate)" for e in cfg.edges)

    def test_managers_are_never_instantiated_or_executed(self, tmp_path):
        marker = tmp_path / "executed"
        touch = f"open({str(marker)!r}, 'w').close()"
        cfg = _build(
            f"{touch}\nclass Guard:\n    {touch}\n    def __init__(self):\n        {touch}\n"
            f"    def __enter__(self):\n        {touch}\n"
            f"    def __exit__(self, *exc_info):\n        {touch}\n        return True\n"
            "def subject():\n    with Guard():\n        raise ValueError()\n    return 1\n"
        )
        assert not _blocks_with_snippet(cfg, "return 1")[0].is_unreachable
        assert not marker.exists()


class TestLocalProtocolEntryAndExitEffects:
    def test_safe_local_sync_and_async_managers_keep_try_handler_unreachable(self):
        sync_cfg = _build("""
            class SafeGuard:
                def __enter__(self):
                    return self
                def __exit__(self, exc_type, exc, tb):
                    return False

            def subject():
                try:
                    with SafeGuard():
                        value = 1
                except ValueError:
                    handled = 1
                return 2
        """)
        _assert_complete_invariants(sync_cfg, expected_cc=1)
        assert _reachable_handlers(sync_cfg) == []

        async_cfg = _build("""
            class SafeAsyncGuard:
                async def __aenter__(self):
                    return self
                async def __aexit__(self, exc_type, exc, tb):
                    return False

            async def subject():
                try:
                    async with SafeAsyncGuard():
                        value = 1
                except ValueError:
                    handled = 1
                return 2
        """)
        _assert_complete_invariants(async_cfg, expected_cc=1)
        assert _reachable_handlers(async_cfg) == []

    def test_failed_entry_does_not_route_through_exit_and_attributes_method(self):
        cfg = _build("""
            class RaisingEnter:
                def __enter__(self):
                    raise ValueError("enter failed")
                def __exit__(self, exc_type, exc, tb):
                    return True

            def subject():
                try:
                    with RaisingEnter():
                        raise RuntimeError("body")
                except ValueError:
                    handled = 1
                return 2
        """)
        _assert_partial_invariants(cfg)
        entry_block = next(b for b in cfg.nodes.values() if b.label == "with RaisingEnter()")
        entry_edges = [e for e in cfg.edges if e.source == entry_block.block_id and "context_entry" in (e.label or "")]
        assert entry_edges
        assert all("RaisingEnter.__enter__ (line 2)" in (e.label or "") for e in entry_edges)
        assert not any(e.edge_type == "with_cleanup" for e in entry_edges)
        assert "except ValueError" in _reachable_handlers(cfg)

    def test_raising_exit_routes_from_cleanup_and_abrupt_transfers(self):
        cfg = _build("""
            class RaisingExit:
                def __enter__(self):
                    return self
                def __exit__(self, exc_type, exc, tb):
                    raise RuntimeError("exit failed")

            def subject(flag):
                try:
                    with RaisingExit():
                        if flag:
                            return 1
                        value = 2
                except RuntimeError:
                    return 3
                return 4
        """)
        _assert_partial_invariants(cfg)
        cleanup_normal = next(b for b in cfg.nodes.values() if b.label == "With Cleanup")
        cleanup_return = next(b for b in cfg.nodes.values() if b.label == "With Cleanup (return)")
        for block in (cleanup_normal, cleanup_return):
            exit_edges = [
                e for e in cfg.edges
                if e.source == block.block_id and "context_exit" in (e.label or "")
            ]
            assert exit_edges
            assert any("RaisingExit.__exit__ (line 4)" in (e.label or "") for e in exit_edges)
            assert any(cfg.nodes[e.target].label == "except RuntimeError" for e in exit_edges)

    def test_dynamic_exit_with_safe_entry_stays_partial_and_attributes_exit(self):
        cfg = _build("""
            class DynamicExit:
                def __init__(self):
                    self.flag = True
                def __enter__(self):
                    return self
                def __exit__(self, exc_type, exc, tb):
                    return self.flag

            def subject():
                try:
                    with DynamicExit():
                        raise ValueError()
                except ValueError:
                    return 1
                return 2
        """)
        _assert_partial_invariants(cfg)
        assert any(_UNPROVEN_LIMITATION in lim for lim in cfg.limitations)
        cleanup = next(b for b in cfg.nodes.values() if b.label == "With Cleanup (except_dispatch (matched))")
        assert any(
            e.source == cleanup.block_id and "DynamicExit.__exit__ (line 6)" in (e.label or "")
            for e in cfg.edges
        )

    def test_nested_managers_and_handler_ordering(self):
        cfg = _build("""
            class Inner:
                def __enter__(self):
                    return self
                def __exit__(self, exc_type, exc, tb):
                    return True

            class Outer:
                def __enter__(self):
                    return self
                def __exit__(self, exc_type, exc, tb):
                    raise RuntimeError("outer exit")

            def subject():
                try:
                    with Outer():
                        with Inner():
                            raise ValueError()
                    after = 1
                except RuntimeError:
                    return 2
                except ValueError:
                    return 3
        """)
        _assert_partial_invariants(cfg)
        assert not _blocks_with_snippet(cfg, "after = 1")[0].is_unreachable
        # Inner suppresses ValueError, so Outer's exit only runs on normal completion.
        assert any(b.label == "With Cleanup (suppressed)" for b in cfg.nodes.values())
        assert not any(b.label == "With Cleanup (ValueError)" for b in cfg.nodes.values())
        assert "except RuntimeError" in _reachable_handlers(cfg)

    @pytest.mark.parametrize("header", ["@dec\nclass Guard:", "class Guard(UnknownBase):"])
    def test_decorated_or_unknown_base_manager_remains_partial(self, header):
        cfg = _build(
            f"{header}\n"
            "    def __enter__(self):\n"
            "        return self\n"
            "    def __exit__(self, exc_type, exc, tb):\n"
            "        return False\n"
            "def subject():\n"
            "    try:\n"
            "        with Guard():\n"
            "            pass\n"
            "    except ValueError:\n"
            "        return 1\n"
        )
        _assert_partial_invariants(cfg)
        assert "except ValueError" in _reachable_handlers(cfg)


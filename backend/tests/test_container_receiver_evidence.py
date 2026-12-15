import ast
import pytest
from app.analyzers.complexity_analyzer import ComplexityAnalyzer


@pytest.fixture
def analyzer():
    return ComplexityAnalyzer()


def test_custom_class_append_is_not_assumed_builtin_constant(analyzer):
    code = """
class Buffer:
    def append(self, values):
        for value in values:
            pass

def use(buf: Buffer, values):
    buf.append(values)
"""
    res = analyzer.analyze(ast.parse(code))
    use_analysis = next(fa for fa in res.function_analyses if fa["name"] == "use")
    assert use_analysis["analysis_status"] == "PARTIAL"


def test_custom_class_pop_is_not_assumed_builtin_constant(analyzer):
    code = """
class CustomStack:
    def pop(self):
        pass

def use_pop(s: CustomStack):
    return s.pop()
"""
    res = analyzer.analyze(ast.parse(code))
    use_analysis = next(fa for fa in res.function_analyses if fa["name"] == "use_pop")
    assert use_analysis["analysis_status"] == "PARTIAL"


def test_proven_builtin_list_receiver_applies_container_costs(analyzer):
    code = """
def append_annotated(items: list[int], x: int):
    items.append(x)

def pop_zero_local():
    items = [1, 2, 3]
    return items.pop(0)
"""
    res = analyzer.analyze(ast.parse(code))
    append_fa = next(fa for fa in res.function_analyses if fa["name"] == "append_annotated")
    assert append_fa["time_complexity"] == "O(1)"
    assert append_fa["analysis_status"] == "COMPLETE"

    pop_fa = next(fa for fa in res.function_analyses if fa["name"] == "pop_zero_local")
    assert pop_fa["time_complexity"] == "O(n)"
    assert pop_fa["analysis_status"] == "COMPLETE"


def test_local_custom_instance_append_is_partial_not_assumed_builtin(analyzer):
    code = """
class Buffer:
    def append(self, x):
        pass

def mystery():
    buf = Buffer()
    buf.append(1)
"""
    res = analyzer.analyze(ast.parse(code))
    assert res.analysis_status == "PARTIAL"


def test_unannotated_parameter_receiver_remains_partial(analyzer):
    code = """
def use(buf, values):
    buf.append(values)
"""
    res = analyzer.analyze(ast.parse(code))
    assert res.analysis_status == "PARTIAL"
    assert res.time_complexity.startswith("Unknown")


def test_nested_scope_list_assignment_does_not_leak_to_enclosing_receiver(analyzer):
    code = """
def use(buf):
    def helper():
        buf = []
    buf.append(1)
"""
    res = analyzer.analyze(ast.parse(code))
    use_fa = next(fa for fa in res.function_analyses if fa["name"] == "use")
    assert use_fa["analysis_status"] == "PARTIAL"
    assert use_fa["time_complexity"].startswith("Unknown")


def test_later_custom_rebinding_invalidates_prior_list_evidence(analyzer):
    code = """
class CustomBuffer:
    def append(self, x):
        pass

def use():
    buf = []
    buf = CustomBuffer()
    buf.append(1)
"""
    res = analyzer.analyze(ast.parse(code))
    use_fa = next(fa for fa in res.function_analyses if fa["name"] == "use")
    assert use_fa["analysis_status"] == "PARTIAL"
    assert use_fa["time_complexity"].startswith("Unknown")


def test_shadowed_constructor_and_attribute_are_not_treated_as_builtin(analyzer):
    code_shadowed = """
def use(list):
    buf = list()
    buf.append(1)
"""
    res_shadowed = analyzer.analyze(ast.parse(code_shadowed))
    assert res_shadowed.analysis_status == "PARTIAL"
    assert res_shadowed.time_complexity.startswith("Unknown")

    code_attr = """
def use_attr(mod):
    buf = mod.list()
    buf.append(1)
"""
    res_attr = analyzer.analyze(ast.parse(code_attr))
    assert res_attr.analysis_status == "PARTIAL"
    assert res_attr.time_complexity.startswith("Unknown")


def test_conditional_assignment_does_not_establish_definite_builtin_evidence(analyzer):
    code = """
def use(buf, condition):
    if condition:
        buf = []
    buf.append(1)
"""
    res = analyzer.analyze(ast.parse(code))
    use_fa = next(fa for fa in res.function_analyses if fa["name"] == "use")
    assert use_fa["analysis_status"] == "PARTIAL"
    assert use_fa["time_complexity"].startswith("Unknown")


def test_module_level_constructor_and_qualified_root_shadowing(analyzer):
    code_list = """
list = CustomFactory

def use():
    buf = list()
    buf.append(1)
"""
    res_list = analyzer.analyze(ast.parse(code_list))
    use_fa = next(fa for fa in res_list.function_analyses if fa["name"] == "use")
    assert use_fa["analysis_status"] == "PARTIAL"
    assert use_fa["time_complexity"].startswith("Unknown")

    code_typing = """
typing = CustomMod

def use_typed(buf: typing.List):
    buf.append(1)
"""
    res_typing = analyzer.analyze(ast.parse(code_typing))
    typed_fa = next(fa for fa in res_typing.function_analyses if fa["name"] == "use_typed")
    assert typed_fa["analysis_status"] == "PARTIAL"
    assert typed_fa["time_complexity"].startswith("Unknown")


def test_conflicting_annassign_with_custom_initializer_is_partial(analyzer):
    code = """
class CustomBuffer:
    def append(self, value):
        pass

def use():
    buf: list = CustomBuffer()
    buf.append(1)
"""
    res = analyzer.analyze(ast.parse(code))
    use_fa = next(fa for fa in res.function_analyses if fa["name"] == "use")
    assert use_fa["analysis_status"] == "PARTIAL"
    assert use_fa["time_complexity"].startswith("Unknown")


def test_with_and_async_with_target_rebinding_invalidates_prior_evidence(analyzer):
    code_sync = """
def use_with(manager):
    buf = []
    with manager as buf:
        buf.append(1)
"""
    res_sync = analyzer.analyze(ast.parse(code_sync))
    sync_fa = next(fa for fa in res_sync.function_analyses if fa["name"] == "use_with")
    assert sync_fa["analysis_status"] == "PARTIAL"
    assert sync_fa["time_complexity"].startswith("Unknown")

    code_async = """
async def use_async_with(manager):
    buf = []
    async with manager as buf:
        buf.append(1)
"""
    res_async = analyzer.analyze(ast.parse(code_async))
    async_fa = next(fa for fa in res_async.function_analyses if fa["name"] == "use_async_with")
    assert async_fa["analysis_status"] == "PARTIAL"
    assert async_fa["time_complexity"].startswith("Unknown")


def test_nested_conflicting_annassign_invalidates_prior_builtin_evidence(analyzer):
    code = """
class CustomBuffer:
    def append(self, value):
        pass

def use(condition):
    buf = []
    if condition:
        buf: list = CustomBuffer()
    buf.append(1)
"""
    res = analyzer.analyze(ast.parse(code))
    use_fa = next(fa for fa in res.function_analyses if fa["name"] == "use")
    assert use_fa["analysis_status"] == "PARTIAL"
    assert use_fa["time_complexity"].startswith("Unknown")


def test_nested_with_and_async_with_target_rebinding_invalidates_prior_evidence(analyzer):
    code_sync = """
def use(condition, manager):
    buf: list = []
    if condition:
        with manager as buf:
            pass
    buf.append(1)
"""
    res_sync = analyzer.analyze(ast.parse(code_sync))
    sync_fa = next(fa for fa in res_sync.function_analyses if fa["name"] == "use")
    assert sync_fa["analysis_status"] == "PARTIAL"
    assert sync_fa["time_complexity"].startswith("Unknown")

    code_async = """
async def use_async(condition, manager):
    buf: list = []
    if condition:
        async with manager as buf:
            pass
    buf.append(1)
"""
    res_async = analyzer.analyze(ast.parse(code_async))
    async_fa = next(fa for fa in res_async.function_analyses if fa["name"] == "use_async")
    assert async_fa["analysis_status"] == "PARTIAL"
    assert async_fa["time_complexity"].startswith("Unknown")

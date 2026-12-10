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

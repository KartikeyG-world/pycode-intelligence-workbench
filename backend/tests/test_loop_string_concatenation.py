import pytest


@pytest.mark.parametrize(
    ("code", "known", "status"),
    [
        pytest.param(
            'def build(parts):\n    result = ""\n    for part in parts:\n'
            '        result += part\n    return result',
            "O(n²)", "COMPLETE", id="growing-string",
        ),
        pytest.param(
            'def build(parts: list[str]):\n    result = []\n    for part in parts:\n'
            '        result.append(part)\n    return "".join(result)',
            "O(n + k + t)", "PARTIAL", id="list-plus-join",
        ),
        pytest.param(
            'def build(parts: list[str]):\n    return "".join(parts)',
            "O(k + t)", "PARTIAL", id="direct-join",
        ),
        pytest.param(
            'def build(parts):\n    result = 0\n    for part in parts:\n'
            '        result += part\n    return result',
            "O(n)", "COMPLETE", id="numeric-accumulator",
        ),
        pytest.param(
            'def build(n, result):\n    for i in range(n):\n'
            '        result += i\n    return result',
            "O(n)", "COMPLETE", id="unknown-target-numeric-range-fragment",
        ),
        pytest.param(
            'def build(parts, result):\n    for part in parts:\n'
            '        result += "x"\n    return result',
            "O(n)", "PARTIAL", id="unknown-target-string-fragment",
        ),
        pytest.param(
            'def build(parts, result):\n    for part in parts:\n'
            '        result += part\n    return result',
            "O(n)", "PARTIAL", id="dynamic-accumulator",
        ),
        pytest.param(
            'def build(parts):\n    result = ""\n    for part in parts:\n'
            '        result = ""\n        result += part\n    return result',
            "O(n)", "PARTIAL", id="reset-in-loop",
        ),
        pytest.param(
            'def build():\n    result = ""\n    for i in range(3):\n'
            '        result += "x"\n    return result',
            "O(1)", "COMPLETE", id="bounded-loop",
        ),
    ],
)
def test_loop_string_concatenation_cost(client, code, known, status):
    response = client.post("/api/analyze", json={"code": code})
    assert response.status_code == 200, response.text
    data = response.json()
    details = {key: data[key] for key in (
        "time_complexity", "known_time_complexity", "analysis_status",
        "detected_patterns", "limitations",
    )}
    assert data["known_time_complexity"] == known, details
    assert data["analysis_status"] == status, details
    if status == "PARTIAL" and known == "O(n)":
        assert data["time_complexity"].startswith("Unknown")
        assert any("Loop +=" in message for message in data["limitations"])
    else:
        assert data["time_complexity"] == known
    if known == "O(n²)":
        assert any("copies the accumulated prefix" in pattern for pattern in data["detected_patterns"])

@pytest.mark.parametrize("setup,mutation", [
    ("", "parts.append(part)"),
    ("", "parts.extend([part])"),
    ("", "parts += [part]"),
    ("", "parts[:] = parts + [part]"),
    ("    alias = parts\n", "alias.append(part)"),
    ("", "mutate(parts)"),
])
def test_string_accumulator_with_unproven_iteration_bound(client, setup, mutation):
    code = (
        "def build(parts: list[str]):\n" + setup
        + '    result = ""\n'
        + "    for part in parts:\n"
        + "        result += part\n"
        + f"        {mutation}\n"
        + "    return result\n"
    )
    response = client.post("/api/analyze", json={"code": code})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["analysis_status"] == "PARTIAL", data
    assert data["time_complexity"].startswith("Unknown"), data
    assert any("Loop +=" in message for message in data["limitations"]), data
    assert not any(
        "copies the accumulated prefix" in pattern
        for pattern in data["detected_patterns"]
    ), data

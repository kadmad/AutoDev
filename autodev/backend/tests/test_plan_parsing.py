"""Regression tests for parsing test scenarios out of Claude's markdown plans."""
import pytest

from app.agents import orchestrator as o

PLAYWRIGHT = """**Playwright Scenario: A**
Steps: s → t
Expected: x

**Playwright Scenario: B**
Steps: s → t
Expected: y

**Playwright Scenario: C**
Steps: s
Expected: z
"""

MANUAL = """**Scenario: M1**
Steps: open → look
Expected: fine

**Scenario: M2**
Steps: open → click
Expected: ok
"""

API = """**API Scenario: POST /a — one**
Method: POST
Path: /a
Body: {"name":"x"}
Expected Status: 201
DB Database: d
DB Collection: c
DB Query: {"name":"x"}
DB Expected Fields: {"name":"x"}

**API Scenario: GET /b — two**
Method: GET
Path: /b
Body: none
Expected Status: 200
DB Database: d
DB Collection: c
DB Query: skip
DB Expected Fields: skip
"""


def make_plan(sep: str) -> str:
    return (
        "## 1. Backend Changes\n- add endpoint\n\n"
        f"## 3. Playwright Test Scenarios (Automated via browser){sep}{PLAYWRIGHT}\n"
        f"## 4. Manual Test Scenarios (Human judgment required){sep}{MANUAL}\n"
        f"## 5. API Test Scenarios{sep}{API}\n"
        "## 6. Implementation Order\n1. do it\n2. test it\n"
    )


@pytest.mark.parametrize("sep", ["\n\n", "\n"], ids=["blank-line-after-header", "no-blank-line"])
def test_all_scenarios_are_extracted_regardless_of_header_spacing(sep):
    plan = make_plan(sep)
    scenarios = o._extract_scenarios_from_plan(plan)
    assert [(s["type"], s["name"]) for s in scenarios] == [
        ("playwright", "A"),
        ("playwright", "B"),
        ("playwright", "C"),
        ("manual", "M1"),
        ("manual", "M2"),
    ], "API scenarios must not leak into the manual list and no scenario may be dropped"


@pytest.mark.parametrize("sep", ["\n\n", "\n"], ids=["blank-line-after-header", "no-blank-line"])
def test_api_scenarios_are_parsed(sep):
    api = o._parse_api_scenarios_from_plan(make_plan(sep))
    assert [s["name"] for s in api] == ["POST /a — one", "GET /b — two"]
    first, second = api
    assert (first["method"], first["url"], first["expected_status"]) == ("POST", "/a", 201)
    assert first["body"] == '{"name":"x"}'
    assert first["db_collection"] == "c" and first["db_database"] == "d"
    assert first["db_query"] == '{"name":"x"}'
    assert second["body"] == ""  # "none" is normalised to empty
    assert second["db_query"] == "skip"


def test_numbered_bold_headings_end_sections():
    plan = (
        "3. **Playwright Test Scenarios**\n\n" + PLAYWRIGHT +
        "\n4. **Manual Test Scenarios**\n\n" + MANUAL +
        "\n5. **Implementation Order**\n- step\n"
    )
    scenarios = o._extract_scenarios_from_plan(plan)
    assert [s["name"] for s in scenarios if s["type"] == "playwright"] == ["A", "B", "C"]
    assert [s["name"] for s in scenarios if s["type"] == "manual"] == ["M1", "M2"]


def test_bullets_and_bold_labels_in_api_scenarios():
    plan = (
        "## API Test Scenarios\n\n"
        "**API Scenario: DELETE /x — gone**\n"
        "- **Method:** DELETE\n"
        "- **Path:** /x/1\n"
        "- **Body:** none\n"
        "- **Expected Status:** 204\n"
        "- **DB Collection:** c\n"
        "- **DB Query:** skip\n"
        "\n## Implementation Order\n1. x\n"
    )
    api = o._parse_api_scenarios_from_plan(plan)
    assert len(api) == 1
    assert (api[0]["method"], api[0]["url"], api[0]["expected_status"]) == ("DELETE", "/x/1", 204)


def test_ordinary_numbered_steps_do_not_end_a_section():
    plan = (
        "## Manual Test Scenarios\n\n"
        "**Scenario: Flow**\n"
        "Steps:\n1. Open the Backend admin page and log in as an administrator user\n2. Click save\n"
        "Expected: saved\n\n"
        "**Scenario: Second**\nSteps: a\nExpected: b\n\n"
        "## Implementation Order\n1. go\n"
    )
    names = [s["name"] for s in o._extract_scenarios_from_plan(plan)]
    assert names == ["Flow", "Second"]


def test_legacy_plan_without_sections_still_falls_back():
    plan = "**Scenario: Only one**\nSteps: a → b\nExpected: ok\n"
    scenarios = o._extract_scenarios_from_plan(plan)
    assert [(s["type"], s["name"]) for s in scenarios] == [("manual", "Only one")]


def test_empty_plan():
    assert o._extract_scenarios_from_plan("") == []
    assert o._parse_api_scenarios_from_plan("") == []


def test_per_scenario_results_are_matched_by_name():
    scenarios = [s for s in o._extract_scenarios_from_plan(make_plan("\n\n")) if s["type"] == "playwright"]
    out = "### Scenario: A\n- Status: PASSED\n### Scenario: B\n- Status: FAILED\n"
    res = o._parse_per_scenario_results(out, scenarios)
    by_name = {s["name"]: res.get(s["id"]) for s in scenarios}
    assert by_name["A"] == "passed" and by_name["B"] == "failed"

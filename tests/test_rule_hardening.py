"""
Rule checker hardening (round 4): assertion cards vs test-case rules, status
numbers, format messages, and the same honesty in the exports.
"""
import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
import yaml

from core.assertion_rules import status_code_rule
from core.test_executor import _run_assertion_rule, execute_test_case
from exports.assertion_translator import JS_HAS_KEY
from exports.cicd_generator import generate_github_actions_yaml
from exports.postman_generator import generate_postman_collection
from exports.python_test_generator import generate_pytest_script
from exports.rule_translator import PY_HELPERS

ENDPOINT = "https://api.example.com/users/1"
CORPUS = json.loads((Path(__file__).parent / "fixtures" / "rule_corpus.json").read_text())


def _reply(status, body):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body
    r.text = json.dumps(body)
    r.headers = {"Content-Type": "application/json"}
    return r


# --- 3. error-code rules on assertion cards -----------------------------------

@patch("core.test_executor.safe_request")
def test_assertion_card_error_rule_is_not_verifiable(mock_request):
    mock_request.return_value = _reply(200, {"id": 1})
    result = execute_test_case(
        {"id": "TC-AST-01", "category": "assertion", "rule": "Must return 400 for invalid IDs"},
        ENDPOINT, "GET")
    check = next(a for a in result["assertion_results"] if a["assertion"] == "Must return 400 for invalid IDs")
    assert (check["passed"], check["verifiable"]) == (False, False)
    assert check["detail"] == (
        "This rule is about a request the normal run didn't send (it expects 400). "
        "Run a test that sends that request to check it.")
    assert result["outcome"] == "needs_review"


@pytest.mark.parametrize("status,outcome", [(400, "passed"), (200, "failed")])
@patch("core.test_executor.safe_request")
def test_negative_case_rule_is_still_checked(mock_request, status, outcome):
    mock_request.return_value = _reply(status, {"error": "bad id"})
    result = execute_test_case({
        "id": "TC-NEG-01", "category": "negative", "title": "Invalid id",
        "request": {"method": "GET", "url": ENDPOINT + "x"},
        "expected": {"validation_rules": ["Must return 400 for invalid IDs"]},
    }, ENDPOINT, "GET")
    check = next(a for a in result["assertion_results"] if a["assertion"] == "Must return 400 for invalid IDs")
    assert check["verifiable"] is True
    assert result["outcome"] == outcome


# --- 6. status numbers ------------------------------------------------------------

@pytest.mark.parametrize("rule", [
    "The API must allow more than 100 requests within a 10-second window",
    "Response time must be under 300 ms",
    "'name' must have at least 200 characters",
])
def test_numbers_without_a_status_word_are_not_codes(rule):
    assert status_code_rule(rule) is None


def test_only_the_status_number_is_read():
    parsed = status_code_rule(
        "Server should not return 429 unless more than 100 requests are made within a 10-second window.")
    assert parsed["codes"] == [429]
    assert status_code_rule("responds with 406 Not Acceptable")["codes"] == [406]
    assert status_code_rule("404 Not Found for unknown ids")["codes"] == [404]


def test_latency_rule_stays_not_verifiable():
    ok, detail, verifiable = _run_assertion_rule("Response time must be under 300 ms", {"id": 1}, 200)
    assert (ok, verifiable) == (False, False)
    assert "not mechanically verifiable" in detail


# --- 7. format messages -----------------------------------------------------------

def test_unknown_format_message():
    ok, detail, verifiable = _run_assertion_rule(
        "'phone' must match E.164 format", {"phone": "+15551234567"}, 200)
    assert (ok, verifiable) == (False, False)
    assert detail == "Field 'phone' is there, but its E.164 format wasn't checked."


def test_compound_parts_keep_their_own_messages():
    ok, detail, verifiable = _run_assertion_rule(
        "'id' must be a positive integer; 'email' must be an integer",
        {"id": 1, "email": "a@b.co"}, 200)
    assert (ok, verifiable) == (False, True)
    assert detail == ("field 'id' present, positive integer OK · "
                      "field 'email' present, expected type integer (got str)")


# --- 8. exports ---------------------------------------------------------------------

CARD_NOT_VERIFIABLE = [
    e["rule"] for e in CORPUS
    if e.get("is_assertion_card") and e["expected"] == "not_verifiable"
]
SAMPLE = {"id": 1, "email": "Sincere@april.biz", "name": "Leanne Graham"}


def _test_data(rules, case_rules=()):
    return {
        "positive_test_cases": [{
            "id": "TC-POS-01", "title": "Get user", "request": {"method": "GET"},
            "expected": {"status_code": 200, "validation_rules": list(case_rules)},
        }],
        "negative_test_cases": [],
        "edge_cases": [],
        "assertions": [{"rule": r, "category": "status_code", "severity": "high"} for r in rules],
        "sample_response": SAMPLE,
    }


def _test_functions(script):
    tree = ast.parse(script)
    return {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}


@pytest.mark.parametrize("rule", [
    "Server should not return 429 unless more than 100 requests are made within a 10-second window.",
    "Server must reject any request containing CRLF sequences in header values with HTTP 400.",
    "Must return 400 for invalid IDs",
    "Requests with a missing token must return 401",
    "When If-None-Match is supplied and matches current ETag, server must respond with 304 and no body.",
])
def test_not_verifiable_rule_exports_as_a_skip(rule):
    assert rule in CARD_NOT_VERIFIABLE
    script = generate_pytest_script(ENDPOINT, "GET", _test_data([rule]))
    funcs = _test_functions(script)
    assertion = next(f for name, f in funcs.items() if name.startswith("test_assertion_"))
    decorator = ast.unparse(assertion.decorator_list[0])
    assert decorator.startswith("pytest.mark.skip(reason=")
    assert "wasn't checked" in decorator or "didn't send" in decorator
    assert not re.search(r"assert response\.status_code == (429|400|401|304)\b", ast.unparse(assertion))

    collection = json.loads(generate_postman_collection(ENDPOINT, "GET", _test_data([rule])))
    scripts = json.dumps(collection)
    assert "pm.test.skip" in scripts and "NOT CHECKED" in scripts


def test_negated_rule_never_asserts_that_status():
    script = generate_pytest_script(ENDPOINT, "GET", _test_data(["Response must not return 500"]))
    assert "status_code == 500" not in script
    ast.parse(script)


def test_case_rules_that_cant_be_judged_become_comments():
    rules = ["Only if the user is an admin, 'role' must equal 'admin'", "'id' must be an integer"]
    script = generate_pytest_script(ENDPOINT, "GET", _test_data([], rules))
    ast.parse(script)
    assert "# Not checked: Only applies when the user is an admin" in script
    collection = generate_postman_collection(ENDPOINT, "GET", _test_data([], rules))
    json.loads(collection)
    assert "NOT CHECKED" in collection


def test_ci_yaml_still_loads():
    data = _test_data(CARD_NOT_VERIFIABLE[:5], ["Successful GET must return 200; auth failures must return 401"])
    yaml.safe_load(generate_github_actions_yaml(ENDPOINT, "GET", data))


# --- absence rules in the exports --------------------------------------------------

ABSENCE_RULES = [
    "Must not expose a 'password' field",
    "Response must not contain the 'password' field",
    "Response should not include field 'secret'",
    "The 'token' field must never be returned",
    "No 'ssn' field in the response",
]


@pytest.mark.parametrize("rule", ABSENCE_RULES)
@pytest.mark.parametrize("grounded", [True, False])
def test_absence_rule_exports_as_not_in(rule, grounded):
    key = re.search(r"'(\w+)'", rule).group(1)
    data = _test_data([])
    data["assertions"] = [{"rule": rule, "category": "security", "severity": "high",
                           "grounded": grounded}]
    script = generate_pytest_script(ENDPOINT, "GET", data)
    funcs = _test_functions(script)
    body = ast.unparse(next(f for n, f in funcs.items() if n.startswith("test_assertion_")))
    # Round 12: names match loosely ("Password" is 'password'), as in the app.
    assert f"_assert_absent(_absent_hit(data, '{key}'), '{key}')" in body
    assert "def _has_key(data, key):" in script
    assert "def _absent_hit(data, key, deep=True):" in script
    assert "pytest.mark.skip" not in body
    assert f"data['{key}']" not in body and f'data["{key}"]' not in body

    collection = generate_postman_collection(ENDPOINT, "GET", data)
    json.loads(collection)
    # Round 6: the plan the Postman evaluator runs searches every depth.
    assert "function hasKey(o, k)" in collection
    assert f'\\"kind\\": \\"absent_deep\\", \\"key\\": \\"{key}\\"' in collection


def test_absent_field_in_the_sample_is_never_type_checked():
    data = _test_data([])
    data["sample_response"] = {"id": 1, "password": "x"}
    data["positive_test_cases"][0]["expected"]["validation_rules"] = ["Must not expose a 'password' field"]
    script = generate_pytest_script(ENDPOINT, "GET", data)
    assert "_assert_absent(_absent_hit(data, 'password'), 'password')" in script
    assert 'data["password"]' not in script


NESTED_BODIES = [
    ({"user": {"id": 1, "password": "x"}}, True),
    ({"data": [{"id": 1}, {"id": 2, "password": "x"}]}, True),
    ([{"id": 1, "password": "x"}], True),
    ({"id": 1, "password": "x"}, True),
    ({"id": 1, "user": {"id": 2}, "data": [{"id": 3}], "note": "password"}, False),
]


@pytest.mark.parametrize("body,found", NESTED_BODIES)
def test_exported_key_search_finds_nested_keys(body, found):
    # Round 6: the key search is one of the shared export helpers.
    scope = {"json": json, "re": re, "pytest": pytest}
    exec(PY_HELPERS, scope)
    assert scope["_has_key"](body, "password") is found
    if shutil.which("node"):
        js = f"{JS_HAS_KEY}\nprocess.stdout.write(String(hasKey({json.dumps(body)}, 'password')));"
        out = subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True)
        assert out.stdout == str(found).lower()


def test_no_helper_without_an_absence_rule():
    assert "_has_key" not in generate_pytest_script(ENDPOINT, "GET", _test_data([]))
    assert "hasKey" not in generate_postman_collection(ENDPOINT, "GET", _test_data([]))

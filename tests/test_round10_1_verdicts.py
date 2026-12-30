"""
Round 10.1: one card gap, two small status items.

1. A card whose title says the reply itself is abnormal ("Server sends
   duplicate keys in JSON") needs a mock server, found from the title's
   shape, not only from a word list. Request-side titles still run.
2. "must equal 200", "Expect a 200 status", "must succeed with 200" and
   "must come back with 200" are plain status rules.
3. "status code is 200 and status code is 201" asks for two codes at once.
"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core import test_executor
from core.test_executor import MISBEHAVING_SERVER_REASON, _run_assertion_rule, execute_test_case
from exports.postman_generator import generate_postman_collection
from exports.python_test_generator import generate_pytest_script
from exports.rule_translator import plan_rule

USER = {"id": 1, "name": "a"}
BOTH_CODES = "This rule asks for two different status codes at once, so one reply can't meet it."


def check(rule, status=200):
    return _run_assertion_rule(rule, USER, status, {"Content-Type": "application/json"},
                               assertion_card=True, request_url="https://x.io/users/1",
                               request_method="GET")


def run_card(title, code):
    reply = MagicMock()
    reply.status_code = code
    reply.headers = {}
    reply.text = "{}"
    reply.json.return_value = {}
    case = {"id": "TC-1", "category": "negative", "title": title, "expected": {"status_code": code}}
    with patch.object(test_executor, "safe_request", return_value=reply):
        return execute_test_case(case, "https://api.example.com/x", "GET")


# --- 1. reply-side cards -------------------------------------------------------------------

@pytest.mark.parametrize("title", [
    "Server responds with an extra undocumented attribute", "API returns XML body instead of JSON",
    "Body comes back empty with 200", "Response with id as a string instead of number",
    "Server sends duplicate keys in JSON", "Gateway returns plain-text error page",
    "Response contains NaN values",
])
def test_reply_side_card_needs_a_mock_server(title):
    result = run_card(title, 200)
    assert result["outcome"] == "needs_review"
    assert any(MISBEHAVING_SERVER_REASON in a.get("detail", "") for a in result["assertion_results"])


@pytest.mark.parametrize("title", [
    "Server returns 404 for unknown user", "Server returns 400 for invalid id",
    "Server returns 200 with user details", "API responds with 401 when token is missing",
    "Response includes all expected fields", "Response time under 500 ms",
    "Response status is 200 for valid id", "Response for a non-existent user",
    "Request with extra query parameter", "Send id as a string instead of number",
])
def test_request_side_card_still_runs(title):
    # Round 12: a token title passes on its status alone only when it
    # expects 401/403 for a refused login.
    assert run_card(title, 401 if "401" in title else 400)["outcome"] == "passed"


def test_exports_skip_a_reply_side_card_with_the_live_reason():
    data = {"negative_test_cases": [
        {"id": "TC-1", "title": "Server sends duplicate keys in JSON", "expected": {"status_code": 200}}]}
    script = generate_pytest_script("https://api.example.com/x", "GET", data)
    assert f"@pytest.mark.skip(reason={MISBEHAVING_SERVER_REASON!r})" in script
    collection = generate_postman_collection("https://api.example.com/x", "GET", data)
    assert json.dumps(MISBEHAVING_SERVER_REASON)[1:-1] in collection


# --- 2. plain status wording ------------------------------------------------------------------

@pytest.mark.parametrize("rule,want", [
    ("HTTP status must equal 200", (True, "Expected HTTP 200, got 200", True)),
    ("HTTP status must equal 304", (False, "Expected HTTP 304, got 200", True)),
    ("Expect a 200 status", (True, "Expected HTTP 200, got 200", True)),
    ("Expect a 201 status", (False, "Expected HTTP 201, got 200", True)),
    ("The request must succeed with 200", (True, "Expected HTTP 200, got 200", True)),
    ("The request must come back with 200", (True, "Expected HTTP 200, got 200", True)),
    ("HTTP status equals 200", (True, "Expected HTTP 200, got 200", True)),
    ("Status equal to 201", (False, "Expected HTTP 201, got 200", True)),
    ("Expects 200", (True, "Expected HTTP 200, got 200", True)),
])
def test_plain_status_wording_is_judged(rule, want):
    assert check(rule) == want


@pytest.mark.parametrize("rule", [
    "HTTP status must equal 200 when the user is an admin",
    "Expect a 201 status for scenario: Create a new user",
    "The request must succeed with 200 for valid POST bodies",
])
def test_a_condition_after_the_new_words_stays_left_over(rule):
    assert check(rule)[2] is False


# --- 3. two status codes at once -----------------------------------------------------------------

@pytest.mark.parametrize("rule", [
    "status code is 200 and status code is 201", "Status code is 200; status code is 201",
    "status code is 200 and also status code is 201",
    "status code is 200 as well as status code is 201",
    "Response status must be 201 and the status code must be 200",
])
def test_two_status_codes_at_once(rule):
    assert check(rule) == (False, BOTH_CODES, False)
    assert plan_rule(rule, True, None, reply={"body": USER, "status": 200, "headers": {}},
                     request_method="GET") == {"skip": BOTH_CODES}


@pytest.mark.parametrize("rule,status,want", [
    ("status code is 200 or 201", 200, True), ("status code is 200 or 201", 404, False),
    ("status code is 200 or 404", 200, True), ("status code is 200 or 404", 500, False),
    ("status code is 200 and status code is 200", 200, True),
])
def test_either_code_keeps_its_meaning(rule, status, want):
    ok, _detail, verifiable = check(rule, status)
    assert (ok, verifiable) == (want, True)

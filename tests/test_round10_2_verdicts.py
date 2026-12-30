"""
Round 10.2: a card about what the server sends back can't PASS on its status
alone. A status that FAILED stays FAILED; a judged rule line keeps the
verdict.

Round 11 replaced the title-shape check with a content check (see
test_round11_verdicts.py): these titles talk about the reply's content, so
they still get Needs review, now with the content message. "Server returns
200 with user details" doesn't talk about content, so it PASSES.
"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core import test_executor
from core.test_executor import SECURITY_STATUS_ONLY_REASON, execute_test_case, status_only_reason
from exports.postman_generator import generate_postman_collection
from exports.python_test_generator import generate_pytest_script

USER = {"id": 1, "name": "a"}
STATUS_ONLY = ("This test is about what the reply contains, but only the status was checked. "
               "Check the reply yourself, or add a rule for it.")


def run_card(title, expects=200, status=200, rules=None):
    reply = MagicMock()
    reply.status_code = status
    reply.headers = {"Content-Type": "application/json"}
    reply.text = json.dumps(USER)
    reply.json.return_value = USER
    expected = {"status_code": expects}
    if rules:
        expected["validation_rules"] = rules
    case = {"id": "TC-1", "category": "positive", "title": title, "expected": expected}
    with patch.object(test_executor, "safe_request", return_value=reply):
        return execute_test_case(case, "https://x.io/users/1", "GET")


def details(result):
    return " ".join(a.get("detail", "") for a in result["assertion_results"])


def reason_for(title):
    """Round 12: a security title gets the security reason, any other
    content title the content reason."""
    return status_only_reason({"title": title, "expected": {"status_code": 200}})


@pytest.mark.parametrize("title", [
    "Backend leaks a stack trace in the body",
    "Service hands back an array where an object is expected",
    "Upstream yields a body with mixed encodings",
    "Payload includes keys in snake_case and camelCase at once",
])
def test_status_only_reply_card_is_needs_review(title):
    result = run_card(title)
    assert result["outcome"] == "needs_review"
    assert reason_for(title) in details(result)


@pytest.mark.parametrize("title,rule", [
    ("Response includes all expected fields", "response contains keys: id, name"),
    ("Server returns 200 with user details", "'id' equals 1"),
])
def test_a_judged_rule_line_keeps_the_verdict(title, rule):
    result = run_card(title, rules=[rule])
    assert result["outcome"] == "passed"
    assert STATUS_ONLY not in details(result)


def test_a_failed_rule_line_still_fails():
    assert run_card("Server returns 200 with user details", rules=["'id' equals 2"])["outcome"] == "failed"


def test_server_returns_200_with_user_details_passes():
    # Round 11: no content word, so the status is proof.
    assert run_card("Server returns 200 with user details")["outcome"] == "passed"


def test_other_lines_all_needs_review_is_still_needs_review():
    result = run_card("Backend leaks a stack trace in the body",
                      rules=["'email' must be a valid string"])
    assert result["outcome"] == "needs_review"
    assert SECURITY_STATUS_ONLY_REASON in details(result)


def test_not_2xx_runs_normally():
    assert run_card("Server returns 404 for unknown user", expects=404, status=404)["outcome"] == "passed"


def test_no_reply_subject_is_unchanged():
    assert run_card("Retrieve existing user with ID 1")["outcome"] == "passed"


def test_a_failed_status_stays_failed():
    result = run_card("Backend leaks a stack trace in the body", status=500)
    assert result["outcome"] == "failed"
    assert STATUS_ONLY not in details(result)


def _exec_text(collection):
    """The Postman scripts as written (a reason with quotes is escaped twice
    in the collection JSON itself)."""
    return "\n".join(line for item in json.loads(collection)["item"]
                     for event in item.get("event", []) for line in event["script"]["exec"])


def _export(cases):
    data = {"positive_test_cases": cases}
    script = generate_pytest_script("https://x.io/users/1", "GET", data)
    collection = generate_postman_collection("https://x.io/users/1", "GET", data)
    return script, collection


def test_exports_skip_a_status_only_reply_card():
    script, collection = _export([
        {"id": "TC-1", "title": "Backend leaks a stack trace in the body", "expected": {"status_code": 200}},
        {"id": "TC-2", "title": "Payload includes keys in snake_case and camelCase at once",
         "expected": {"status_code": 200,
                      "validation_rules": ["'id' must be present when the user is an admin"]}}])
    # Round 11: the status is checked first, then a skip with the reason.
    # Round 12: "leaks a stack trace" is a security title, with its reason.
    assert script.count(f"pytest.skip({STATUS_ONLY!r})") == 1
    assert collection.count(json.dumps(STATUS_ONLY)[1:-1]) == 1
    assert script.count(f"pytest.skip({SECURITY_STATUS_ONLY_REASON!r})") == 1
    assert _exec_text(collection).count(json.dumps(SECURITY_STATUS_ONLY_REASON)[1:-1]) == 1


def test_exports_run_the_other_cards():
    script, collection = _export([
        {"id": "TC-1", "title": "Server returns 200 with user details",
         "expected": {"status_code": 200, "validation_rules": ["'id' equals 1"]}},
        {"id": "TC-2", "title": "Server returns 404 for unknown user", "expected": {"status_code": 404}},
        {"id": "TC-3", "title": "Retrieve existing user with ID 1", "expected": {"status_code": 200}}])
    assert "pytest.mark.skip" not in script and "pytest.skip(" not in script.split("def test_")[-1]
    assert STATUS_ONLY not in collection

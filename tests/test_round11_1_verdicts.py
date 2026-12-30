"""
Round 11.1: a status-only PASS says so.

1. A card that PASSED with nothing judged but its status code carries a
   "status only" label (``status_only`` on the result), and its status line
   ends with "Only the status code was checked. Nothing in the reply body was
   checked." The line is stored with the result, so History keeps the label.
   A card with a judged rule line never carries it. The exports say the same:
   a pytest comment above the status assert, and "(status only)" in the
   Postman test name.
2. More content words (debug, timezone, nested, lacks, masked, …), and a
   security-type title is Needs review on its status alone even when it also
   talks about the request.
"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core import test_executor
from core.test_executor import (STATUS_ONLY_CONTENT_REASON, STATUS_ONLY_NOTE, execute_test_case,
                                 status_only_reason)
from exports.postman_generator import generate_postman_collection
from exports.python_test_generator import generate_pytest_script

USER = {"id": 1, "name": "a"}
URL = "https://x.io/users/1"


def run_card(title, expects=200, status=200, rules=None, rule=None):
    reply = MagicMock()
    reply.status_code = status
    reply.headers = {"Content-Type": "application/json"}
    reply.text = json.dumps(USER)
    reply.json.return_value = USER
    expected = {"status_code": expects}
    if rules:
        expected["validation_rules"] = rules
    case = {"id": "TC-1", "category": "positive", "title": title, "expected": expected}
    if rule:
        case = {"id": "TC-AST-01", "category": "assertion", "title": rule, "rule": rule}
    with patch.object(test_executor, "safe_request", return_value=reply):
        return execute_test_case(case, URL, "GET")


def details(result):
    return " ".join(a.get("detail", "") for a in result["assertion_results"])


def reason_for(title):
    """Round 12: a security title gets the security reason, any other
    content title the content reason."""
    return status_only_reason({"title": title, "expected": {"status_code": 200}})


def test_the_note_text():
    assert STATUS_ONLY_NOTE == "Only the status code was checked. Nothing in the reply body was checked."


# --- the brief's table --------------------------------------------------------------------

@pytest.mark.parametrize("title", [
    "Reply includes debug information", "Timestamps are returned without timezone",
    "Nested company record lacks a name", "Boolean flags returned as strings",
    "Email addresses are not masked",
    "Hashed passwords leak in the user object", "API keys show up in the profile reply",
    "Admin role flag visible to normal users",
])
def test_content_title_on_status_alone_is_needs_review(title):
    result = run_card(title)
    assert result["outcome"] == "needs_review"
    assert reason_for(title) in details(result)
    assert not result.get("status_only")


@pytest.mark.parametrize("title", [
    "Fetch user number one", "Look up an existing account", "Happy path for user lookup",
    "Retrieve the first record",
])
def test_plain_title_passes_status_only(title):
    result = run_card(title)
    assert result["outcome"] == "passed"
    assert result["status_only"] is True
    status_line = next(a for a in result["assertion_results"] if a.get("assertion") == "Status code is 200")
    assert status_line["detail"].endswith(STATUS_ONLY_NOTE)


def test_a_judged_rule_line_is_a_plain_pass():
    result = run_card("Retrieve existing user with ID 1", rules=["'id' equals 1"])
    assert result["outcome"] == "passed"
    assert result["status_only"] is False
    assert STATUS_ONLY_NOTE not in details(result)


def test_a_failed_status_has_no_label():
    result = run_card("Fetch user number one", status=500)
    assert result["outcome"] == "failed"
    assert not result.get("status_only")
    assert STATUS_ONLY_NOTE not in details(result)


def test_an_error_status_card_passes_status_only():
    result = run_card("Server returns 404 for unknown user", expects=404, status=404)
    assert result["outcome"] == "passed"
    assert result["status_only"] is True


# --- what counts as "only the status" ---------------------------------------------------------

def test_a_needs_review_rule_line_leaves_the_status_alone():
    result = run_card("Fetch user number one", rules=["'id' must be present when the user is an admin"])
    assert result["outcome"] == "passed"
    assert result["status_only"] is True


@pytest.mark.parametrize("rule", ["status code is 200", "Response status is 200 or 201",
                                  "status code is not 500"])
def test_a_status_rule_line_is_still_status_only(rule):
    result = run_card("Fetch user number one", rules=[rule])
    assert result["outcome"] == "passed"
    assert result["status_only"] is True


def test_a_status_and_field_rule_line_is_not_status_only():
    result = run_card("Fetch user number one", rules=["status code is 200 and 'id' equals 1"])
    assert result["outcome"] == "passed"
    assert result["status_only"] is False


def test_an_assertion_card_on_the_status_is_status_only():
    result = run_card(None, rule="Response status code is 200")
    assert result["outcome"] == "passed"
    assert result["status_only"] is True
    assert details(result).endswith(STATUS_ONLY_NOTE)


def test_an_assertion_card_on_a_field_is_not():
    result = run_card(None, rule="field 'id' is present")
    assert result["outcome"] == "passed"
    assert result["status_only"] is False


@pytest.mark.parametrize("outcome_status,expects", [(200, 200)])
def test_needs_review_cards_have_no_label(outcome_status, expects):
    result = run_card("Password returned in response", expects=expects, status=outcome_status)
    assert result["outcome"] == "needs_review"
    assert not result.get("status_only")


# --- 2. the content words ------------------------------------------------------------------------

@pytest.mark.parametrize("title", [
    "Phone numbers are returned as strings", "Record lacks a name",
    "Internal fields are hidden", "Roles are listed for the user",
    "Passwords are stored as plaintext", "Card number shown in plain text",
    "SSN is unmasked in the reply", "Social security number is shown",
    "Created timestamp is in UTC", "Feature flags are booleans",
    "Profile returned without the address",
    # Security-type titles stay Needs review even when they talk about the request.
    "Token sent in the header leaks into the reply",
    "API key in the query string is disclosed in the body",
    "Admin role sent in the request is exposed",
])
def test_more_content_titles_need_review(title):
    result = run_card(title)
    assert result["outcome"] == "needs_review"
    assert reason_for(title) in details(result)


@pytest.mark.parametrize("title", [
    "Fetch user number 1", "Get page number 2", "Retrieve the first record",
    "Gateway forwards the user record", "Server returns 200 for an existing record",
    "Call without the page parameter", "Request without the Accept header",
    "Send id as a string instead of number",
])
def test_plain_titles_still_pass(title):
    result = run_card(title)
    assert result["outcome"] == "passed"
    assert result["status_only"] is True


# --- History keeps the label -----------------------------------------------------------------

def test_history_keeps_the_status_only_line(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "h.db"))
    from core import database
    database.init_db()
    result = run_card("Fetch user number one")
    session_id = database.save_session(endpoint=URL, method="GET", client_id="browser-1")
    database.save_test_cases(session_id, [{"category": "positive", "title": "Fetch user number one",
                                           "case_ref": "TC-1", "payload": {}}])
    database.save_execution_results(session_id, [result])
    stored = database.get_session(session_id, client_id="browser-1")["execution_results"][0]
    assert stored["outcome"] == "passed"
    assert any(a.get("detail", "").endswith(STATUS_ONLY_NOTE) for a in stored["assertion_results"])


# --- exports -----------------------------------------------------------------------------------

PY_COMMENT = "    # Only the status code is checked here."


def _export(cases, assertions=None):
    data = {"positive_test_cases": cases, "assertions": assertions or []}
    return (generate_pytest_script(URL, "GET", data),
            json.loads(generate_postman_collection(URL, "GET", data)))


def _items(collection):
    out = []
    for item in collection["item"]:
        out.extend(item.get("item", [item]))
    return out


def _script(collection, name_part):
    item = next(i for i in _items(collection) if name_part in i["name"])
    return "\n".join(item["event"][0]["script"]["exec"])


def test_exports_label_a_status_only_card():
    script, collection = _export([
        {"id": "TC-1", "title": "Fetch user number one", "expected": {"status_code": 200}},
        {"id": "TC-2", "title": "Look up an existing account",
         "expected": {"status_code": [200, 201],
                      "validation_rules": ["'id' must be present when the user is an admin"]}},
        {"id": "TC-3", "title": "Retrieve existing user with ID 1",
         "expected": {"status_code": 200, "validation_rules": ["'id' equals 1"]}},
    ])
    one = script.split("def test_positive_fetch_user_number_one")[1].split("\ndef ")[0]
    assert f"{PY_COMMENT}\n    assert response.status_code == 200" in one
    two = script.split("def test_positive_look_up_an_existing_account")[1].split("\ndef ")[0]
    assert f"{PY_COMMENT}\n    assert response.status_code in (200, 201)" in two
    three = script.split("def test_positive_retrieve_existing_user_with_id_1")[1].split("\ndef ")[0]
    assert PY_COMMENT not in three
    assert 'pm.test("Status code is 200 (status only)"' in _script(collection, "TC-1")
    assert 'pm.test("Status code is one of [200, 201] (status only)"' in _script(collection, "TC-2")
    assert "(status only)" not in _script(collection, "TC-3")


def test_exports_label_a_status_assertion_card():
    script, collection = _export([], assertions=[
        {"id": "TC-AST-01", "category": "status", "severity": "high",
         "rule": "Response status code is 200"},
        {"id": "TC-AST-02", "category": "schema", "severity": "high", "rule": "field 'id' is present"},
    ])
    status_test = script.split("def test_assertion_response_status_code_is_200")[1].split("\ndef ")[0]
    assert PY_COMMENT in status_test
    field_test = script.split("def test_assertion_field_id_is_present")[1].split("\ndef ")[0]
    assert PY_COMMENT not in field_test
    assert "(status only)" in _script(collection, "Response status code is 200")
    assert "(status only)" not in _script(collection, "field 'id' is present")

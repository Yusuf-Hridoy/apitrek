"""
Live test round 8: what the rule corpus can't show.

1. A field rule on a list reply runs on every item (messages, exports).
2. The HTTP client removing "../" or "./" makes a card Needs review; a
   broken escape names the first one changed, "and others".
3. "type integer and value must equal …" checks the type too.
4. "Server"/"Extra" are never field names; "matching request" compares.
"""
import ast
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core import test_executor
from core.generator import explain_grounding
from core.test_executor import (
    _run_assertion_rule,
    card_skip_reason,
    client_changed_url_reason,
    execute_test_case,
    prepared_url,
)
from exports.python_test_generator import generate_pytest_script

EMAIL_RULE = "email field must match RFC‑5322 email pattern"
QUERY_URL = "https://jsonplaceholder.typicode.com/posts?userId=1"


def check(rule, body, card=True, url=None):
    return _run_assertion_rule(rule, body, 200, {}, assertion_card=card, request_url=url)


def reply(body, status=200):
    r = MagicMock()
    r.status_code = status
    r.headers = {}
    r.text = json.dumps(body)
    r.json.return_value = body
    return r


# --- 1 ---------------------------------------------------------------------------------

def test_list_reply_messages():
    assert check(EMAIL_RULE, [{"email": "a@b.co"}, {"email": "bad"}]) == (
        False, "item 1: field 'email' is not an email", True)
    assert check("'id' must be an integer", [{"id": 1}, {"id": "2"}]) == (
        False, "item 1: field 'id' expected type integer (got str)", True)
    assert check("Response must contain 'email'", [{"email": "a@b.co"}, {"x": 1}]) == (
        False, "item 1: field 'email' MISSING", True)
    five = [{"email": f"user{i}@example.com"} for i in range(5)]
    assert check(EMAIL_RULE, five) == (
        True, "all 5 items: field 'email' present, email format OK", True)
    assert check("'id' must be an integer", []) == (
        False, "The list is empty, so there were no items to check.", False)


def test_all_values_rule_on_a_list():
    rule = "All 'userId' values in response must equal the userId supplied in the query string"
    assert check(rule, [{"userId": 1}, {"userId": 2}], url=QUERY_URL) == (
        False, "item 1: field 'userId' is 2, query value is '1'", True)
    assert check(rule, [{"userId": 1}, {"userId": 1}], url=QUERY_URL) == (
        True, "all 2 items: field 'userId' equals the query value '1'", True)
    # On a single object "All" is not a word of the check: left over.
    assert check(rule, {"userId": 1}, url=QUERY_URL)[2] is False


def test_absence_still_searches_deeply():
    assert check("Must not expose a 'password' field", [{"id": 1}, {"user": {"password": "x"}}]) == (
        False, "field 'password' is present at [1].user.password but must not be", True)


def test_grounding_says_a_run_checks_every_item():
    evidence = explain_grounding("'email' must be a valid email", [{"email": "a@b.co"}])
    assert evidence["detail"].endswith("Found in the first item of the list; a run checks every item.")


def test_export_loops_over_every_item():
    data = {"sample_response": [{"email": "a@b.co"}],
            "assertions": [{"rule": EMAIL_RULE, "category": "data", "severity": "high"}]}
    script = generate_pytest_script("https://api.example.com/users", "GET", data)
    ast.parse(script)
    body = script.split("def test_assertion_")[1]
    assert "    located = _list_items(data, 'email', 'email')" in body
    assert "        _check_each([(item, *(_get(item, rest) if rest else (True, item))) for item in items], check)" in body
    assert "data[0]" not in script


# --- 2 ---------------------------------------------------------------------------------

@pytest.mark.parametrize("url,written,sent,dots", [
    ("https://jsonplaceholder.typicode.com/users/../1", "/users/../1", "/1", "../"),
    ("https://jsonplaceholder.typicode.com/users/1/../../etc/passwd",
     "/users/1/../../etc/passwd", "/etc/passwd", "../"),
    ("https://jsonplaceholder.typicode.com/users/./1", "/users/./1", "/users/1", "./"),
])
def test_dot_segments_removed_by_the_client(url, written, sent, dots):
    # Round 11: one message for any URL the client changed.
    reason = (f"The HTTP client changed the URL before sending (`{written}` → `{sent}`), "
              "so the API never saw the URL this test is about.")
    assert client_changed_url_reason(url, prepared_url("GET", url)) == reason
    case = {"id": "TC-NEG-30", "category": "negative", "title": "Path traversal",
            "request": {"method": "GET", "endpoint": url}, "expected": {"status_code": 400}}
    with patch.object(test_executor, "safe_request", return_value=reply({}, 404)):
        result = execute_test_case(case, "https://jsonplaceholder.typicode.com/users", "GET")
    assert result["outcome"] == "needs_review"
    assert result["assertion_results"][0]["detail"].startswith(
        f"GET https://jsonplaceholder.typicode.com{sent} ·")
    # The export skips it with the same reason.
    assert card_skip_reason(case, "https://jsonplaceholder.typicode.com/users", "GET") == reason
    script = generate_pytest_script("https://jsonplaceholder.typicode.com/users", "GET",
                                    {"negative_test_cases": [case]})
    assert f"@pytest.mark.skip(reason={reason!r})" in script


def test_encoded_traversal_runs_normally():
    url = "https://jsonplaceholder.typicode.com/users/..%2F..%2Fetc%2Fpasswd"
    assert prepared_url("GET", url) == url
    case = {"id": "TC-NEG-33", "category": "negative", "title": "Encoded path traversal",
            "request": {"method": "GET", "endpoint": url}, "expected": {"status_code": 400}}
    with patch.object(test_executor, "safe_request", return_value=reply({}, 400)):
        result = execute_test_case(case, "https://jsonplaceholder.typicode.com/users", "GET")
    assert result["outcome"] == "passed"


def test_several_broken_escapes_name_the_first_and_others():
    # Round 11: one message for any URL the client changed; it shows the
    # part of the URL as written and as sent.
    url = "https://httpbin.org/get?name=%E0%A4%A"
    assert client_changed_url_reason(url, prepared_url("GET", url)) == (
        "The HTTP client changed the URL before sending (`name=%E0%A4%A` → "
        "`name=%25E0%25A4%25A`), so the API never saw the URL this test is about.")
    one = "https://httpbin.org/get?age=%ZZ"
    assert "(`age=%ZZ` → `age=%25ZZ`)" in client_changed_url_reason(one, prepared_url("GET", one))


# --- 3 ---------------------------------------------------------------------------------

def test_type_and_value():
    rule = "Field 'id' type integer and value must equal the numeric ID supplied in the path"
    url = "https://jsonplaceholder.typicode.com/users/1"
    assert check(rule, {"id": 1}, url=url) == (
        True, "field 'id' type integer OK · matches the request's path value '1'", True)
    assert check(rule, {"id": "1"}, url=url) == (
        False, "field 'id' expected type integer (got str)", True)


def test_unchecked_type_word_is_left_over():
    # "integer" next to a comparison that doesn't read it: not a pass.
    ok, detail, verifiable = check("'id' must equal 1, an integer id", {"id": "1"})
    assert verifiable is False and "Not checked" in detail


# --- 4 ---------------------------------------------------------------------------------

def test_sentence_subjects_are_not_fields():
    rule = ("Server must not exceed 200 ms average response time under normal load "
            "(≤10 concurrent requests)")
    assert check(rule, {"id": 1}) == (
        False, "Rule not mechanically verifiable — manual review recommended", False)
    assert check("Extra field does not cause failure", {"id": 1}, card=False) == (
        False, "Rule not mechanically verifiable — manual review recommended", False)
    # Quoted, it is a field.
    assert check("'Server' must be present", {"Server": "x"})[:1] == (True,)


def test_matching_request_compares_with_the_sent_url():
    rule = "each object contains integer userId matching request"
    assert check(rule, [{"userId": 1}, {"userId": 1}], card=False, url=QUERY_URL) == (
        True, "all 2 items: field 'userId' equals the request value '1'", True)
    assert check(rule, [{"userId": 1}, {"userId": 2}], card=False, url=QUERY_URL) == (
        False, "item 1: field 'userId' is 2, request value is '1'", True)

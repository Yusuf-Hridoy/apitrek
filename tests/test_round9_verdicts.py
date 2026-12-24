"""
Round 9: the safety guards and what they turned back into real checks.

A. G1 (a number or type word in a PASSED rule must matter), G2 (a describing
   word's check must show), G3 (a MISSING field must be the one the rule
   names); describing words are never field names.
B. Value forms: "is integer 1", "of 1", "= 1", "with value 1", "in 5-10".
D. Cards that need a faked server reply; request-side cards still run.
E. Made-up login headers: the fixed test value for 401/403 login tests,
   Needs review otherwise, never the AI's value in an export.
F. "; any deviation should cause the test to fail", and "Not checked" quotes.
The exports skip with the same message when a guard fires.
"""
import ast
import copy
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core import test_executor
from core.test_executor import (
    FIXED_TEST_TOKEN,
    MISBEHAVING_SERVER_REASON,
    OWN_LOGIN_REASON,
    TOO_MANY_PARTS_REASON,
    _run_assertion_rule,
    execute_test_case,
    guard_mutations,
)
from exports.postman_generator import generate_postman_collection
from exports.python_test_generator import generate_pytest_script
from exports.rule_translator import plan_rule

COMMENTS = [
    {"postId": 1, "id": 1, "name": "id labore", "email": "Eliseo@gardner.biz", "body": "laudantium"},
    {"postId": 1, "id": 2, "name": "quo vero", "email": "Jayne_Kuhic@sydney.com", "body": "est natus"},
    {"postId": 1, "id": 3, "name": "odio adipisci", "email": "Nikita@garfield.biz", "body": "quia"},
]


def check(rule, body, card=True, status=200, headers=None):
    return _run_assertion_rule(rule, body, status, headers or {}, assertion_card=card)


def broken(field, value, item=1):
    data = copy.deepcopy(COMMENTS)
    data[item][field] = value
    return data


# --- A: guards --------------------------------------------------------------------------

def test_g1_an_ignored_number_is_not_a_pass():
    # Before round 9 this rule PASSED on any id: "999" was never compared.
    # Part B now reads it; a rule whose number still does nothing is honest.
    ok, detail, verifiable = check("'id' must be present, version 999 only", {"id": 1})
    assert (ok, verifiable) == (False, False)
    assert detail.startswith("Checked: field 'id' present") and "999" in detail


def test_g1_names_and_examples_are_never_mutated():
    words = [w for w, _ in guard_mutations("'email' must match RFC 5322 and be UTF-8, e.g. (e.g. 42)")]
    assert words == []
    words = [w for w, _ in guard_mutations("'userId2' must be HTTP/2 v1.2 or 7")]
    assert words == ["7"]


def test_g1_cap_on_mutated_runs():
    # Three numbers the PASSED line doesn't name: 9 changed runs, over the cap of 8.
    assert check("'id' must be present and 11, 12, 13", {"id": 1}) == (
        False, TOO_MANY_PARTS_REASON, False)


def test_g2_valid_that_was_not_checked():
    ok, detail, verifiable = check("'email' must be a valid string", {"email": "not-valid"})
    assert (ok, verifiable) == (False, False)
    assert detail == ('Checked: field \'email\' present, type string OK. Not checked: "valid". '
                      "So this rule needs a manual look.")
    # "valid integer" is a type check.
    assert check("field 'id' must be valid integer", {"id": 1}) == (
        True, "field 'id' present, type integer OK", True)


def test_g2_retry_after_positive_integer_is_honest():
    rule = "When 429 is returned, a 'Retry-After' header must be present with a positive integer value."
    ok, detail, verifiable = check(rule, {}, status=429, headers={"Retry-After": "30"})
    assert (ok, verifiable) == (False, False) and "Not checked:" in detail


def test_g3_a_describing_word_is_never_a_missing_field():
    # Without the parser fix these were "field 'non' MISSING" (wrong FAIL);
    # G3 makes any such pick honest.
    rule = "each item has mandatory field"
    ok, detail, verifiable = check(rule, COMMENTS)
    assert verifiable is False


@pytest.mark.parametrize("rule,good_detail", [
    ("each item has non-empty string body",
     "all 3 items: field 'body' present, not empty, type string OK"),
    ("each item has a valid email", "all 3 items: field 'email' present, email format OK"),
    ("each item has integer id and valid email", "all 3 items: id integer, email format OK"),
    ("each item contains integer postId, valid email",
     "all 3 items: postId integer, email format OK"),
])
def test_describing_words_add_their_checks(rule, good_detail):
    assert check(rule, COMMENTS) == (True, good_detail, True)


def test_describing_words_fail_on_the_bad_item():
    assert check("each item has non-empty string body", broken("body", ""))[:1] == (False,)
    assert check("each item has a valid email", broken("email", "nope")) == (
        False, "item 1: field 'email' is not an email", True)
    assert check("each item contains integer postId, valid email", broken("postId", "1")) == (
        False, "item 1: postId is str, expected integer", True)
    assert check("each object contains required fields", COMMENTS)[2] is False


# --- B: value forms -----------------------------------------------------------------------

@pytest.mark.parametrize("rule", [
    "field 'id' is integer 1", "field 'id' must be integer 1", "field 'id' is of 1",
    "field 'id' is = 1", "field 'id' with value 1", "field 'id' must be an integer with value 1",
    "field 'id' is integer = 1",
])
def test_value_forms(rule):
    assert check(rule, {"id": 1})[::2] == (True, True)
    assert check(rule.replace(" 1", " 999"), {"id": 1})[::2] == (False, True)


def test_value_form_messages():
    assert check("field 'id' is integer 1", {"id": 1}) == (
        True, "field 'id' value matches, type integer OK", True)
    assert check("field 'id' is integer 999", {"id": 1}) == (
        False, "field 'id' value differs (expected '999', got 1)", True)
    assert check("each item has integer postId 999", COMMENTS) == (
        False, "item 0: postId is 1, expected 999", True)
    assert check("each item has postId 1", COMMENTS) == (
        True, "all 3 items: field 'postId' value matches", True)
    assert check("field 'code' is string 12345", {"code": "12345"})[::2] == (True, True)
    assert check("field 'code' is string 12345", {"code": 12345}) == (
        False, "field 'code' expected type string (got int)", True)
    assert check("field 'id' must be an integer in 5-10", {"id": 7}) == (
        True, "field 'id' is 7 (integer between 5 and 10)", True)
    assert check("field 'id' must be an integer in 5-10", {"id": 1})[::2] == (False, True)
    assert check("the id field must be non-empty equal to 1", {"id": 1}) == (
        True, "field 'id' value matches, not empty", True)


# --- D: cards -------------------------------------------------------------------------------

def _run(case, status=200, body=None):
    reply = MagicMock()
    reply.status_code = status
    reply.headers = {}
    reply.text = json.dumps(body or {})
    reply.json.return_value = body or {}
    with patch.object(test_executor, "safe_request", return_value=reply) as sent:
        return execute_test_case(case, "https://api.example.com/users", "GET"), sent


@pytest.mark.parametrize("title,description", [
    ("Response with missing mandatory field (schema breakage)",
     "Force the server (via a testing hook) to omit the 'title' field from the response."),
    ("Response JSON corrupted with trailing comma",
     "Through a test proxy, append a trailing comma to the JSON payload."),
    ("Response missing required 'email' field",
     "Simulate a schema change where the 'email' property is omitted."),
])
def test_faked_reply_cards(title, description):
    result, _ = _run({"id": "TC-1", "category": "edge", "title": title, "description": description,
                      "expected": {"status_code": 200}})
    assert result["outcome"] == "needs_review"
    assert any(MISBEHAVING_SERVER_REASON in a.get("detail", "") for a in result["assertion_results"])


def test_missing_request_parameter_still_runs():
    result, _ = _run({"id": "TC-1", "category": "negative", "title": "Missing required query parameter 'age'",
                      "description": "Send the request without the age parameter",
                      "expected": {"status_code": 400}}, status=400)
    assert result["outcome"] == "passed"


# --- E: login headers -------------------------------------------------------------------------

def _bearer_card(category, code, title="Send a Bearer token on a public endpoint"):
    return {"id": "TC-1", "category": category, "title": title,
            "request": {"method": "GET", "headers": {"Authorization": "Bearer abc"}},
            "expected": {"status_code": code}}


@pytest.mark.parametrize("category", ["positive", "negative", "edge"])
def test_made_up_token_is_needs_review_in_every_category(category):
    result, sent = _run(_bearer_card(category, 200))
    assert result["outcome"] == "needs_review"
    assert any(OWN_LOGIN_REASON in a.get("detail", "") for a in result["assertion_results"])
    assert "Authorization" not in sent.call_args.kwargs["headers"]


def test_login_test_sends_the_fixed_value_and_is_judged():
    result, sent = _run(_bearer_card("negative", 401, "Invalid token is rejected"), status=401)
    assert result["outcome"] == "passed"
    assert sent.call_args.kwargs["headers"]["Authorization"] == FIXED_TEST_TOKEN
    assert "Authorization (test value, not your login)" in result["assertion_results"][0]["detail"]


def test_exports_never_carry_the_made_up_token():
    data = {"positive_test_cases": [_bearer_card("positive", 200)],
            "negative_test_cases": [_bearer_card("negative", 200),
                                    _bearer_card("negative", 401, "Invalid token is rejected")],
            "edge_cases": [_bearer_card("edge", 200)]}
    script = generate_pytest_script("https://api.example.com/users", "GET", data)
    ast.parse(script)
    collection = generate_postman_collection("https://api.example.com/users", "GET", data)
    for text in (script, collection):
        assert "Bearer abc" not in text and "abc" not in text.replace("abcdef", "")
        assert FIXED_TEST_TOKEN in text
    assert script.count(f"@pytest.mark.skip(reason={OWN_LOGIN_REASON!r})") == 3


# --- F ----------------------------------------------------------------------------------------

def test_deviation_phrase_is_dropped():
    rule = "The 'email' field must match RFC‑5322 email pattern; any deviation should cause the test to fail."
    assert check(rule, {"email": "a@b.co"}) == (True, "field 'email' present, email format OK", True)


def test_not_checked_quote_keeps_the_number():
    ok, detail, verifiable = check("'url' must be present and end with ?name=alice&age=30",
                                   {"url": "https://x.io/get?name=alice&age=30"})
    assert verifiable is False
    assert detail.endswith('?name=alice&age=30". So this rule needs a manual look.'), detail


# --- exports skip with the guard's message ------------------------------------------------------

def test_exports_skip_with_the_guard_message():
    rule = "'email' must be a valid string"
    sample = {"email": "a@b.co"}
    live = check(rule, sample)
    plan = plan_rule(rule, True, None, reply={"body": sample, "status": 200, "headers": {}})
    assert live[2] is False and plan == {"skip": live[1]}
    data = {"sample_response": sample,
            "assertions": [{"rule": rule, "category": "data", "severity": "high"}]}
    script = generate_pytest_script("https://api.example.com/x", "GET", data)
    assert f"@pytest.mark.skip(reason={live[1]!r})" in script
    collection = json.loads(generate_postman_collection("https://api.example.com/x", "GET", data))
    assert json.dumps(live[1])[1:-1] in collection["item"][0]["event"][0]["script"]["exec"][0]
    # Without a reply the export reads the same idea from the plan.
    assert plan_rule("'id' must be present and 11, 12, 13", True) == {
        "skip": 'Not checked: "11". So this rule needs a manual look.'}

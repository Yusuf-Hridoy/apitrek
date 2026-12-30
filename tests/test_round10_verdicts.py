"""
Round 10: every family the app judges is fuzzed; the gaps Chrome found.

A. Status rules: words beyond the status phrase are left over on the normal
   run; a status rule for another method isn't judged; "for scenario: …"
   assertions point at their test case unless it sends the normal request.
"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core import test_executor
from core.assertion_rules import ERROR_CODE_ON_CARD_REASON, borrowed_value_reason
from core.deterministic_generator import _derive_assertions
from core.generator import _derive_default_assertions, flag_borrowed_values
from core.test_executor import STATUS_ONLY_NOTE, _run_assertion_rule, execute_test_case

USER = {"id": 1, "name": "a", "email": "a@b.co"}


def check(rule, body=None, status=200, card=True, method=None):
    kwargs = {"assertion_card": card, "request_url": "https://x.io/users/1"}
    if method is not None:
        kwargs["request_method"] = method
    return _run_assertion_rule(rule, USER if body is None else body, status,
                               {"Content-Type": "application/json"}, **kwargs)


def not_sent(codes):
    return ERROR_CODE_ON_CARD_REASON.format(codes=codes)


def _run(case, status=200, body=None, method="GET", endpoint="https://x.io/users/1"):
    reply = MagicMock()
    reply.status_code = status
    reply.headers = {"Content-Type": "application/json"}
    reply.text = json.dumps(USER if body is None else body)
    reply.json.return_value = USER if body is None else body
    with patch.object(test_executor, "safe_request", return_value=reply) as sent:
        return execute_test_case(case, endpoint, method), sent


# --- A1: words beyond the status phrase ------------------------------------------------

@pytest.mark.parametrize("rule,codes", [
    ("Response status code is 304 for scenario: Conditional GET with ETag caching", "304"),
    ("Response status code is 200 for scenario: Login with valid credentials", "200"),
    ("Must return 304 for matching ETag", "304"),
    ("Must return 201 for valid POST bodies", "201"),
    ("The API must respond with 200 for an OPTIONS preflight", "200"),
])
def test_status_with_a_scenario_is_not_judged(rule, codes):
    assert check(rule) == (False, not_sent(codes), False)


@pytest.mark.parametrize("rule,lead", [
    ("Returns 201 when a user is created", "Only applies when a user is created."),
    ("If the resource is unchanged the server returns 304", "Only applies if the resource is unchanged."),
])
def test_status_with_a_condition_is_not_judged(rule, lead):
    ok, detail, verifiable = check(rule)
    assert (ok, verifiable) == (False, False)
    assert detail.startswith(lead), detail


@pytest.mark.parametrize("rule,want", [
    ("Status code is 304", (False, "Expected HTTP 304, got 200", True)),
    ("Response status code is 304", (False, "Expected HTTP 304, got 200", True)),
    ("Must return 200", (True, "Expected HTTP 200, got 200", True)),
    ("Expected HTTP 201", (False, "Expected HTTP 201, got 200", True)),
    ("Must return 200 for valid requests", (True, "Expected HTTP 200, got 200", True)),
    ("GET must return 200", (True, "Expected HTTP 200, got 200", True)),
])
def test_bare_status_keeps_its_verdict(rule, want):
    assert check(rule) == want


def test_a_test_card_rule_still_reads_its_own_scenario():
    # On a test card the clause describes the request that card sent.
    assert check("Must return 404 when the user does not exist", status=404, card=False) == (
        True, "Expected HTTP 404, got 404", True)


# --- A2: another method -------------------------------------------------------------------

@pytest.mark.parametrize("rule,codes", [
    ("POST must return 201", "201"), ("DELETE must return 204", "204"),
    ("PUT must return 200", "200"), ("PATCH returns 200", "200"),
])
def test_status_for_another_method_is_not_judged(rule, codes):
    assert check(rule) == (False, not_sent(codes), False)


def test_status_for_the_run_method_is_judged():
    assert check("POST must return 201", status=201, method="POST") == (
        True, "Expected HTTP 201, got 201", True)


# --- A3: "for scenario: <title>" assertions ------------------------------------------------

def _cases():
    return {
        "positive_test_cases": [
            {"id": "TC-POS-01", "title": "Valid GET request returns success",
             "request": {"method": "GET"}, "expected": {"status_code": 200,
                                                        "validation_rules": ["'id' must be present"]}},
        ],
        "negative_test_cases": [
            {"id": "TC-NEG-01", "title": "Conditional GET with ETag caching",
             "request": {"method": "GET", "headers": {"If-None-Match": "\"abc\""}},
             "expected": {"status_code": 304, "validation_rules": ["Body must be empty"]}},
        ],
        "edge_cases": [],
    }


@pytest.mark.parametrize("derive", ["ai", "template"])
def test_scenario_assertions_point_at_their_case(derive):
    result = _cases()
    cases = result["positive_test_cases"] + result["negative_test_cases"]
    result["assertions"] = _derive_default_assertions(result) if derive == "ai" \
        else _derive_assertions(cases, USER)
    flag_borrowed_values(result, "https://x.io/users/1", None, None, method="GET")
    by_rule = {a["rule"]: a for a in result["assertions"]}
    base = by_rule["Response status code is 200 for scenario: Valid GET request returns success"]
    assert not base.get("uses_request_of") and base["same_request_as"] == "TC-POS-01"
    assert not by_rule["'id' must be present"].get("uses_request_of")
    etag = by_rule["Response status code is 304 for scenario: Conditional GET with ETag caching"]
    assert etag["uses_request_of"] == "TC-NEG-01"
    assert by_rule["Body must be empty"]["uses_request_of"] == "TC-NEG-01"


def test_scenario_assertion_on_the_normal_request_is_judged():
    card = {"id": "TC-AST-01", "rule": "Response status code is 200 for scenario: Valid GET request returns success",
            "same_request_as": "TC-POS-01", "expected": {}}
    result, _ = _run(card)
    assert result["outcome"] == "passed"
    # Round 11.1: only the status was judged, and the PASS says so.
    assert result["assertion_results"][-1]["detail"] == f"Expected HTTP 200, got 200 · {STATUS_ONLY_NOTE}"
    assert result["status_only"] is True


def test_scenario_assertion_from_another_request_points_there():
    card = {"id": "TC-AST-02", "rule": "Response status code is 304 for scenario: Conditional GET with ETag caching",
            "uses_request_of": "TC-NEG-01", "expected": {}}
    result, _ = _run(card)
    assert result["outcome"] == "needs_review"
    assert result["assertion_results"][-1]["detail"] == borrowed_value_reason("TC-NEG-01")


# --- B: "exactly / only the fields" checks the key set -----------------------------------

COMMENTS = [
    {"postId": 1, "id": 1, "name": "id labore", "email": "Eliseo@gardner.biz", "body": "laudantium"},
    {"postId": 1, "id": 2, "name": "quo vero", "email": "Jayne_Kuhic@sydney.com", "body": "est natus"},
]
EXACT_LIST = "Response must be an array where each item contains exactly the fields {}"


def test_exactly_the_fields_finds_extra_fields_on_every_item():
    rule = EXACT_LIST.format("postId (integer) and id (integer)")
    assert check(rule, COMMENTS) == (
        False, "item 0: has extra fields 'name', 'email', 'body' (expected exactly: postId, id)", True)


def test_exactly_the_fields_with_all_fields_and_types_passes():
    rule = EXACT_LIST.format("postId (integer), id (integer), name (string), email (string), body (string)")
    assert check(rule, COMMENTS) == (
        True, "all 2 items: exactly postId, id, name, email, body · postId integer, id integer, "
              "name string, email string, body string", True)


@pytest.mark.parametrize("rule,body,want", [
    ("The response object has only the keys id, name", {"id": 1, "name": "a", "email": "x"},
     (False, "the response has extra keys: email", True)),
    ("the response must contain the fields id, name and nothing else", {"id": 1, "name": "a"},
     (True, "the response has exactly id, name", True)),
    ("the response must contain the fields id, name and nothing else", {"id": 1, "name": "a", "email": "x"},
     (False, "the response has extra field 'email' (expected exactly: id, name)", True)),
    ("the response must have the fields id, name and no other fields", {"id": 1},
     (False, "field 'name' MISSING", True)),
    ("each item has exactly these fields: id, name", [{"id": 1, "name": "a"}, {"id": 2, "name": "b", "x": 1}],
     (False, "item 1: has extra field 'x' (expected exactly: id, name)", True)),
    ("every object must have only the properties id (int), name (string)", [{"id": "1", "name": "a"}],
     (False, "item 0: id is str, expected integer", True)),
    ("Response must contain exactly the fields id (integer), name (string)", {"id": 1, "name": "a"},
     (True, "the response has exactly id, name · id integer, name string", True)),
])
def test_key_set_rules(rule, body, want):
    assert check(rule, body) == want


def test_a_key_set_that_also_allows_more_is_needs_review():
    rule = "each item contains exactly the fields id, name; additional fields are allowed"
    assert check(rule, [{"id": 1, "name": "a"}])[2] is False


def test_exactly_counts_only_when_the_key_set_ran():
    # The type list ran, the key set didn't: "exactly" is not checked.
    from core.test_executor import _guard_reason
    detail = "all 2 items: id integer, name string"
    reason = _guard_reason(EXACT_LIST.format("id (int) and name (string)"), (True, detail, True),
                           ([{"id": 1, "name": "a"}] * 2, 200, {}, True, None, None))
    assert reason == f'Checked: {detail}. Not checked: "exactly the fields". So this rule needs a manual look.'


# --- C: cards that need an odd server reply ---------------------------------------------

from core.test_executor import LOAD_TEST_REASON, MISBEHAVING_SERVER_REASON


def _card(title, code=200, description=""):
    return {"id": "TC-EDG-01", "category": "edge", "title": title, "description": description,
            "expected": {"status_code": code}}


def _details(result):
    return " ".join(a.get("detail", "") for a in result["assertion_results"])


@pytest.mark.parametrize("title", [
    "Response with unexpected extra field", "Response contains an unknown extra property",
    "Response with wrong data type for id", "Response is HTML instead of JSON",
    "Empty response body from server", "Response has null values in optional fields",
])
def test_reply_shape_cards_need_a_mock_server(title):
    result, _ = _run(_card(title))
    assert result["outcome"] == "needs_review"
    assert MISBEHAVING_SERVER_REASON in _details(result)


@pytest.mark.parametrize("title,code", [
    ("Request with extra query parameter", 200),
    ("Unexpected extra query parameter for forward compatibility", 200),
    ("Empty string for 'name'", 400), ("Missing required 'name' query parameter", 400),
])
def test_request_side_cards_still_run(title, code):
    result, _ = _run(_card(title, code), status=code)
    assert result["outcome"] == "passed"


def test_bad_gateway_needs_a_mock_server():
    result, _ = _run(_card("Bad gateway", [502, 503]))
    assert result["outcome"] == "needs_review"
    assert MISBEHAVING_SERVER_REASON in _details(result)
    result, _ = _run(_card("Gateway timeout", 504))
    assert LOAD_TEST_REASON in _details(result)


# --- D: rule lines inside a card whose situation didn't happen ------------------------

from core.test_executor import inner_line_reason


def test_inner_lines_of_a_load_card_are_not_checked():
    case = {"id": "TC-EDG-02", "category": "edge", "title": "Burst of 100 rapid sequential GET requests",
            "expected": {"status_code": 200, "validation_rules": ["no 429 Too Many Requests responses"]}}
    result, _ = _run(case)
    assert result["outcome"] == "needs_review"
    line = result["assertion_results"][-1]
    assert line["assertion"] == "no 429 Too Many Requests responses"
    assert (line["passed"], line["verifiable"]) == (False, False)
    assert line["detail"] == ("Not checked: this test's situation (many requests or a slow reply) "
                              "didn't happen in a single normal request")
    # On its own, as an assertion, the line is still judged.
    assert check("no 429 Too Many Requests responses") == (True, "Expected anything but HTTP 429, got 200", True)


def test_inner_lines_of_a_mock_card_are_not_checked():
    case = {"id": "TC-EDG-03", "category": "edge", "title": "Response missing required field",
            "expected": {"status_code": 200, "validation_rules": ["'id' must be present", "'zzz' must be present"]}}
    result, _ = _run(case)
    lines = [a for a in result["assertion_results"] if a["assertion"] in ("'id' must be present", "'zzz' must be present")]
    assert [a["verifiable"] for a in lines] == [False, False]
    assert all(a["detail"] == inner_line_reason(MISBEHAVING_SERVER_REASON) for a in lines)
    assert "a misbehaving server" in lines[0]["detail"]


# --- G: wrong reasons ------------------------------------------------------------------

def test_a_really_long_id_is_long_enough():
    case = {"id": "TC-EDG-04", "category": "edge", "title": "Excessively long numeric ID",
            "request": {"endpoint": "https://x.io/users/" + "9" * 100},
            "expected": {"status_code": 400}}
    result, _ = _run(case, status=404)
    assert result["outcome"] == "failed"


def test_any_deviation_is_a_failure_is_dropped():
    rule = "Field 'email' must match RFC‑5322 email pattern; any deviation is a failure."
    assert check(rule, {"email": "a@b.co"}) == (True, "field 'email' present, email format OK", True)


def test_two_cases_in_one_status_rule():
    from core.assertion_rules import MULTI_CASE_STATUS_REASON
    rule = "GET /comments must return 200 for valid postId values and 400 for malformed or missing postId"
    assert check(rule, []) == (False, MULTI_CASE_STATUS_REASON, False)


def test_a_burst_status_rule_gets_the_load_message():
    rule = "Under a burst of 100 requests, server must not emit HTTP 429 Too Many Requests"
    assert check(rule, {}) == (False, LOAD_TEST_REASON, False)


def test_queried_value_is_read_from_the_sent_url():
    rule = "All returned objects must have postId equal to the queried value"
    url = "https://x.io/comments?postId=1"
    good = _run_assertion_rule(rule, [{"postId": 1}, {"postId": 1}], 200, {}, assertion_card=True, request_url=url)
    bad = _run_assertion_rule(rule, [{"postId": 1}, {"postId": 2}], 200, {}, assertion_card=True, request_url=url)
    assert good[::2] == (True, True) and bad[::2] == (False, True)


@pytest.mark.parametrize("title,reason", [
    ("Slow client timeout handling", LOAD_TEST_REASON),
    ("Malformed JSON response handling", MISBEHAVING_SERVER_REASON),
])
def test_export_skips_with_the_live_reason(title, reason):
    from exports.postman_generator import generate_postman_collection
    from exports.python_test_generator import generate_pytest_script
    case = {"id": "TC-EDG-05", "title": title, "expected": {}}
    result, _ = _run({**case, "category": "edge"})
    assert reason in _details(result)
    data = {"edge_cases": [case]}
    assert f"@pytest.mark.skip(reason={reason!r})" in generate_pytest_script("https://x.io/users/1", "GET", data)
    assert json.dumps(reason)[1:-1] in generate_postman_collection("https://x.io/users/1", "GET", data)


# --- E1: never a write method the user didn't choose --------------------------------------

from core.deterministic_generator import generate_deterministic_cases
from core.test_executor import WRITE_METHODS, unchosen_write_reason

DELETE_CARD = {"id": "TC-NEG-04", "category": "negative", "title": "DELETE to a read-only endpoint",
               "request": {"endpoint": "https://x.io/users/1", "method": "DELETE"},
               "expected": {"status_code": 405}}


def test_a_delete_the_user_didnt_choose_is_never_sent():
    result, sent = _run(dict(DELETE_CARD))
    assert not sent.called
    assert result["outcome"] == "not_run"
    assert result["error_message"] == "Not sent: Apitrek doesn't send a DELETE you didn't choose."
    assert result["error_message"] == unchosen_write_reason("DELETE")


def test_a_confirmed_write_is_sent():
    result, sent = _run({**DELETE_CARD, "write_confirmed": True}, status=405)
    assert sent.call_args.args[0] == "DELETE"
    assert result["outcome"] == "passed"


def test_the_chosen_write_method_is_sent():
    card = {"id": "TC-POS-01", "category": "positive", "title": "Create a user",
            "request": {"method": "POST", "body": {"name": "a"}}, "expected": {"status_code": 201}}
    result, sent = _run(card, status=201, method="POST")
    assert sent.called and result["outcome"] == "passed"


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_the_template_set_has_no_write_cards_for_a_read(method):
    result = generate_deterministic_cases("https://x.io/users/1", method, {"id": 1})
    cards = result["positive_test_cases"] + result["negative_test_cases"] + result["edge_cases"]
    assert all(str((c.get("request") or {}).get("method") or method).upper() not in WRITE_METHODS
               for c in cards)


def test_run_all_asks_before_sending_writes():
    app_js = (PROJECT_ROOT / "web" / "static" / "app.js").read_text()
    format_js = (PROJECT_ROOT / "web" / "static" / "format.js").read_text()
    # Round 12: one helper for every write method, chosen or not.
    assert "function writeMethodOf(entry)" in app_js
    assert "Send them?" in format_js
    assert "write_confirmed" in app_js


# --- E2: the built-in test set is named ---------------------------------------------------

from core.deterministic_generator import TEMPLATE_WARNING


def test_template_warning_text():
    assert TEMPLATE_WARNING == ("The AI wasn't available this time, so Apitrek used its built-in "
                                "test set. Generate again for AI-written tests.")


def test_the_route_warns_when_the_template_set_ran(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from web.app import app
    from llm.ai_router import AllProvidersFailedError
    from core import generator as generator_module
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "h.db"))
    app.state.limiter._limiter.storage.reset()
    router = MagicMock()
    router.generate_with_fallback.side_effect = AllProvidersFailedError({"mistral": "down"})
    router.send_prompt.side_effect = AllProvidersFailedError({"mistral": "down"})
    real = generator_module.generate_test_cases
    with TestClient(app) as client, patch(
            "web.routes.generate.generate_test_cases",
            side_effect=lambda **kw: real(mistral_client=router, **kw)):
        r = client.post("/generate-tests", json={"endpoint": "https://x.io/users/1", "method": "GET"})
    assert r.status_code == 200, r.text
    assert TEMPLATE_WARNING in r.json()["warnings"]

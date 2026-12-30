"""
Round 11 (Chrome round 11).

1. A 2xx card that PASSED on its status alone is proof only when its title
   and description don't talk about the reply's content.
2. The Security scan never sends a write method the user didn't choose; the
   method-override test sends the user's method with X-HTTP-Method-Override.
3. A body field named "headers" (or "status", "cookies") is a body field.
4. Any URL the client changes before sending is caught by one rule.
5. The built-in test set builds URLs with urllib.parse.
6. Wrong reasons: a numeric-limit card, "X of every item", a retry after a
   simulated 502, "for valid postId values" on the normal run.
"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core import security_scanner, test_executor
from core.deterministic_generator import generate_deterministic_cases
from core.security_scanner import execute_security_test, generate_security_tests
from core.test_executor import (
    SECURITY_STATUS_ONLY_REASON,
    status_only_reason,
    LOAD_TEST_REASON,
    MISBEHAVING_SERVER_REASON,
    _run_assertion_rule,
    card_skip_reason,
    client_changed_url_reason,
    execute_test_case,
    prepared_url,
)
from exports.postman_generator import generate_postman_collection
from exports.python_test_generator import generate_pytest_script
from exports.rule_translator import plan_rule

USER = {"id": 1, "name": "a", "email": "a@b.co"}
CONTENT = ("This test is about what the reply contains, but only the status was checked. "
           "Check the reply yourself, or add a rule for it.")


def reply(body=None, status=200, headers=None):
    response = MagicMock()
    response.status_code = status
    response.headers = headers or {"Content-Type": "application/json"}
    body = USER if body is None else body
    response.text = json.dumps(body)
    response.json.return_value = body
    return response


def run_card(case, status=200, body=None, endpoint="https://x.io/users/1", method="GET"):
    with patch.object(test_executor, "safe_request", return_value=reply(body, status)):
        return execute_test_case(case, endpoint, method)


def card(title, expects=200, rules=None, description="", **extra):
    expected = {"status_code": expects}
    if rules:
        expected["validation_rules"] = rules
    return {"id": "TC-1", "category": "positive", "title": title, "description": description,
            "expected": expected, **extra}


def details(result):
    return " ".join(a.get("detail", "") for a in result["assertion_results"])


def reason_for(title):
    """Round 12: a security title gets the security reason, any other
    content title the content reason."""
    return status_only_reason({"title": title, "expected": {"status_code": 200}})


# --- 1. status-only cards about the reply's content --------------------------------------

CONTENT_TITLES = [
    "Password returned in response", "PII exposed in response", "Sensitive data exposure",
    "Credentials visible in reply", "Secret token present in response body",
    "Verbose error message reveals database details",
    "Information disclosure via response headers",
    "Missing required top-level field in response", "Forward-compatible extra field handling",
    "Schema drift: new field added to response", "Null value returned for required field",
    "Unknown property appears in payload",
]
PLAIN_TITLES = [
    "Server returns 200 for a valid user", "Server returns 200 OK", "API returns 200 for valid ID",
    "Backend returns 200 for a valid user", "Server returns user for valid ID",
    "Retrieve existing user with ID 1", "Request for a non-existent resource",
    "Harmless extra query parameter", "Unexpected extra query parameter for forward compatibility",
]


@pytest.mark.parametrize("title", CONTENT_TITLES)
def test_content_card_status_only_is_needs_review(title):
    result = run_card(card(title))
    assert result["outcome"] == "needs_review", details(result)
    assert reason_for(title) in details(result)


@pytest.mark.parametrize("title", PLAIN_TITLES)
def test_plain_card_status_only_passes(title):
    assert run_card(card(title))["outcome"] == "passed"


def test_negative_numeric_id_keeps_its_status_verdict():
    assert run_card(card("Negative numeric ID", 404), status=404)["outcome"] == "passed"


@pytest.mark.parametrize("title,rule", [
    ("Password returned in response", "Must not expose a 'password' field"),
    ("Response with unexpected extra field", "Field 'email' is present"),
    ("Response includes all expected fields", "response contains keys: id, name"),
])
def test_a_judged_rule_line_keeps_the_verdict(title, rule):
    result = run_card(card(title, rules=[rule]))
    assert result["outcome"] == "passed", details(result)


def test_a_failed_status_stays_failed():
    assert run_card(card("Password returned in response"), status=500)["outcome"] == "failed"


def test_the_description_counts_too():
    result = run_card(card("Get user 1", description="Check that no password field is exposed"))
    assert result["outcome"] == "needs_review"


def test_reply_shape_card_without_rules_keeps_the_mock_message():
    result = run_card(card("Response with unexpected extra field"))
    assert result["outcome"] == "needs_review"
    assert MISBEHAVING_SERVER_REASON in details(result)


def test_exports_skip_a_status_only_content_card():
    data = {"positive_test_cases": [card("Password returned in response"),
                                    card("Server returns 200 for a valid user"),
                                    card("Password returned in response",
                                         rules=["Must not expose a 'password' field"])]}
    script = generate_pytest_script("https://x.io/users/1", "GET", data)
    # The status is still checked first (a wrong status fails, as in the
    # app); a right one is a skip with the same reason (round 12: the
    # security reason, as "Password" is a security word).
    assert script.count(f"pytest.skip({SECURITY_STATUS_ONLY_REASON!r})") == 1
    collection = generate_postman_collection("https://x.io/users/1", "GET", data)
    exec_text = "\n".join(line for item in json.loads(collection)["item"]
                          for event in item.get("event", []) for line in event["script"]["exec"])
    assert exec_text.count(json.dumps(SECURITY_STATUS_ONLY_REASON)[1:-1]) == 1
    assert "[200].indexOf(pm.response.code) >= 0" in collection


# --- 2. the Security scan never writes without a confirm ----------------------------------------

def _scan(method, body=None):
    tests = generate_security_tests("https://httpbin.org/uuid", method, body=body)
    sent = []

    def fake(req_method, url, **kwargs):
        sent.append((req_method, kwargs.get("headers") or {}))
        return reply({"uuid": "x"})
    with patch.object(security_scanner, "safe_request", side_effect=fake):
        results = [execute_security_test(t, "https://httpbin.org/uuid", method, body=body)
                   for t in tests]
    return tests, results, sent


def test_get_scan_sends_no_write_method():
    _tests, _results, sent = _scan("GET")
    assert sent and {m for m, _h in sent} == {"GET"}


def test_method_override_sends_get_with_the_header():
    tests, results, sent = _scan("GET")
    override = next(t for t in tests if t["id"] == "SEC-API5-02")
    assert "method_override" not in override["payload"]
    assert any(h.get("X-HTTP-Method-Override") == "DELETE" for m, h in sent if m == "GET")
    result = next(r for r in results if r["test_case_id"] == "SEC-API5-02")
    assert result["finding"] == "Secure"


def test_override_reply_that_changes_is_needs_review():
    test = next(t for t in generate_security_tests("https://x.io/users/1", "GET")
                if t["id"] == "SEC-API5-02")
    replies = [reply({"deleted": True}, 200), reply(USER, 200)]
    with patch.object(security_scanner, "safe_request", side_effect=replies):
        result = execute_security_test(test, "https://x.io/users/1", "GET")
    assert result["finding"] == "Needs Review"
    assert "X-HTTP-Method-Override: DELETE" in result["finding_reason"]


def test_override_rejected_is_secure():
    test = next(t for t in generate_security_tests("https://x.io/users/1", "GET")
                if t["id"] == "SEC-API5-02")
    with patch.object(security_scanner, "safe_request", return_value=reply({}, 405)):
        assert execute_security_test(test, "https://x.io/users/1", "GET")["finding"] == "Secure"


def test_an_unchosen_write_method_is_not_run():
    test = {"id": "SEC-X", "owasp_category": "API5:2023", "severity": "Medium", "title": "x",
            "payload": {"method_override": "DELETE"}, "expected_status": 405}
    with patch.object(security_scanner, "safe_request") as sent:
        result = execute_security_test(test, "https://x.io/users/1", "GET")
    sent.assert_not_called()
    assert result["finding"] == "Not Run"
    assert result["finding_reason"] == "Not sent: Apitrek doesn't send a DELETE you didn't choose."
    with patch.object(security_scanner, "safe_request", return_value=reply({}, 405)) as sent:
        execute_security_test({**test, "write_confirmed": True}, "https://x.io/users/1", "GET")
    assert sent.call_args.args[0] == "DELETE"


# --- 3. a body field named "headers" -----------------------------------------------------------

HTTPBIN = {"args": {}, "headers": {"Host": "httpbin.org", "Accept": "*/*"},
           "origin": "1.2.3.4", "url": "https://httpbin.org/get"}


def check(rule, body=HTTPBIN, status=200, url="https://httpbin.org/get"):
    return _run_assertion_rule(rule, body, status, {"Content-Type": "application/json"},
                               assertion_card=True, request_url=url)


@pytest.mark.parametrize("rule,want", [
    ("Field 'headers' is present", "field 'headers' present"),
    ("body has field 'headers'", "field 'headers' present"),
    ("Response must contain a 'headers' object", "field 'headers' present, type object OK"),
    ("'headers' must be an object", "field 'headers' present, type object OK"),
    ("JSON body contains 'headers' key", "field 'headers' present"),
    ("'headers' field must not be empty", "field 'headers' present, not empty"),
])
def test_headers_body_field_is_present(rule, want):
    assert check(rule) == (True, want, True)


def test_must_not_contain_headers_field_fails():
    assert check("Must not contain a 'headers' field") == (
        False, "field 'headers' is present but must not be", True)


def test_real_header_rules_still_read_headers():
    assert check("headers.Host equals 'httpbin.org'")[::2] == (True, True)
    assert check("Response must include a 'Content-Type' header") == (
        True, "header 'Content-Type' present", True)


def test_export_reads_the_body_field():
    plan = plan_rule("Field 'headers' is present", True, "https://httpbin.org/get",
                     reply={"body": HTTPBIN, "status": 200, "headers": {}})
    assert "skip" not in plan and "header'" not in json.dumps(plan)
    assert plan["parts"][0]["kind"] == "field"


# --- 4. URLs the client changed -----------------------------------------------------------------

def url_card(url, expects=400):
    return {"id": "TC-NEG-1", "category": "negative", "title": "Raw characters in the URL",
            "request": {"method": "GET", "endpoint": url}, "expected": {"status_code": expects}}


@pytest.mark.parametrize("url,written,sent", [
    ("https://httpbin.org/get?name=alice age=30", "name=alice age=30", "name=alice%20age=30"),
    ('https://httpbin.org/get?name="alice"', 'name="alice"', "name=%22alice%22"),
    ("https://httpbin.org/get?name=zoë", "name=zoë", "name=zo%C3%AB"),
    ("https://httpbin.org/get?age=%ZZ", "age=%ZZ", "age=%25ZZ"),
    ("https://httpbin.org/users/../1", "/users/../1", "/1"),
    ("https://httpbin.org/users/./1", "/users/./1", "/users/1"),
])
def test_client_changed_url_is_needs_review(url, written, sent):
    reason = (f"The HTTP client changed the URL before sending (`{written}` → `{sent}`), "
              "so the API never saw the URL this test is about.")
    assert client_changed_url_reason(url, prepared_url("GET", url)) == reason
    result = run_card(url_card(url), status=200, endpoint="https://httpbin.org/get")
    assert result["outcome"] == "needs_review"
    assert reason in details(result)
    assert card_skip_reason(url_card(url), "https://httpbin.org/get", "GET") == reason


@pytest.mark.parametrize("url", [
    "https://httpbin.org/get?name=caf%C3%A9",
    "https://jsonplaceholder.typicode.com/users/..%2F..%2Fetc%2Fpasswd",
    "https://httpbin.org/anything/" + "1" * 120,
    "HTTPS://HTTPBIN.ORG/get?a=1",
    "https://httpbin.org:443/get",
    "https://httpbin.org/get?x=%7E",
])
def test_unchanged_urls_still_run(url):
    assert client_changed_url_reason(url, prepared_url("GET", url)) is None
    assert run_card(url_card(url), status=400, endpoint="https://httpbin.org/get")["outcome"] == "passed"


def test_a_success_card_with_a_space_still_runs():
    # A 2xx card means the value "a b": encoding it is what any client does.
    url = "https://api.example.com/search?q=a b"
    assert run_card(url_card(url, 200), endpoint="https://api.example.com/search")["outcome"] == "passed"


# --- 5. built-in URLs ------------------------------------------------------------------------------

@pytest.mark.parametrize("endpoint,missing,long_prefix", [
    ("https://httpbin.org/get", "https://httpbin.org/get/99999", "https://httpbin.org/get?q=AAA"),
    ("https://httpbin.org/get?name=alice", "https://httpbin.org/get/99999?name=alice",
     "https://httpbin.org/get?name=alice&q=AAA"),
    ("https://httpbin.org/get?name=alice&age=30", "https://httpbin.org/get/99999?name=alice&age=30",
     "https://httpbin.org/get?name=alice&age=30&q=AAA"),
    ("https://httpbin.org/users/", "https://httpbin.org/users/99999", "https://httpbin.org/users/?q=AAA"),
])
def test_built_in_urls(endpoint, missing, long_prefix):
    cases = generate_deterministic_cases(endpoint, "GET")
    every = cases["negative_test_cases"] + cases["edge_cases"]
    by_title = {c["title"]: c["request"]["endpoint"] for c in every}
    assert by_title["Request for a non-existent resource"] == missing
    assert by_title["Boundary value in query parameter"].startswith(long_prefix)


# --- 6. wrong reasons ---------------------------------------------------------------------------------

def test_numeric_limit_card_runs():
    case = {"id": "TC-EDGE-1", "category": "edge", "title": "Age exceeds 32-bit integer limit",
            "request": {"endpoint": "https://httpbin.org/get?name=alice&age=9999999999"},
            "expected": {"status_code": 400}}
    assert run_card(case, status=200, endpoint="https://httpbin.org/get")["outcome"] == "failed"
    # Under the limit: still not long.
    small = {**case, "request": {"endpoint": "https://httpbin.org/get?name=alice&age=99"}}
    assert run_card(small, status=200, endpoint="https://httpbin.org/get")["outcome"] == "needs_review"


@pytest.mark.parametrize("rule", ["userId of every item equals 1", "userId of each item must be 1",
                                  "The userId of every object equals 1"])
def test_field_of_every_item(rule):
    items = [{"userId": 1}, {"userId": 1}]
    assert check(rule, items) == (True, "all 2 items: field 'userId' value matches", True)
    assert check(rule, [{"userId": 1}, {"userId": 2}])[::2] == (False, True)


def test_retry_after_simulated_502_needs_a_mock_server():
    case = {"id": "TC-EDGE-2", "category": "edge", "title": "Retry after simulated 502 Bad Gateway",
            "description": "Simulate a 502 from the upstream and verify the client retries with backoff.",
            "expected": {"status_code": 200}}
    result = run_card(case)
    assert MISBEHAVING_SERVER_REASON in details(result)
    assert LOAD_TEST_REASON not in details(result)


def test_valid_value_scenario_that_matches_the_baseline():
    rule = "GET /comments must return 200 for valid postId values"
    url = "https://jsonplaceholder.typicode.com/comments?postId=1"
    assert check(rule, [{"postId": 1}], url=url) == (True, "Expected HTTP 200, got 200", True)
    assert check(rule, [{"postId": 1}], status=404, url=url)[::2] == (False, True)
    # No postId was sent: still a request the normal run didn't send.
    assert check(rule, [{"postId": 1}], url="https://jsonplaceholder.typicode.com/comments")[2] is False
    plan = plan_rule(rule, True, url)
    assert "skip" not in plan

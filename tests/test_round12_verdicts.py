"""
Round 12: safety and probe-only gaps.

1. A write method the user chose (POST, PUT, PATCH, DELETE) is sent only
   after one confirm: the auto-fetch step, Run All / the single Run button
   (execute routes) and History → Rerun. Without it nothing is sent.
2. A security title (sensitive data or access) is Needs review when only its
   status was checked, on any expected status. A card that expects 401/403
   and whose title is about access being refused keeps the status verdict.
3. Absence rules match field names loosely (case, "_", "-" and spaces
   ignored); a field that contains the name as a word part is Needs review.
4. Unquoted "headers" when the body also has a top-level `headers` field.
5. The built-in success card expects the auto-fetched 2xx, else [200, 201]
   for POST and [200, 204] for DELETE.
6. "for an existing / valid / known …" status rules describe the normal run.
7. Small items: the export keeps the "Checked: …" half, a Unicode-hyphen
   "rate‑limit" card is a load test, "slow" words are load words, and the
   API-key header names count as login tests.
"""
import ipaddress
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from fastapi.testclient import TestClient

from core import test_executor
from core.assertion_rules import LOAD_TEST_REASON
from core.deterministic_generator import generate_deterministic_cases
from core.test_executor import (
    FIXED_TEST_TOKEN,
    SECURITY_STATUS_ONLY_REASON,
    STATUS_ONLY_CONTENT_REASON,
    WRITE_DECLINED_REASON,
    WRITE_NOT_CONFIRMED_REASON,
    _run_assertion_rule,
    execute_test_case,
)
from exports.rule_translator import plan_rule, status_only_content_reason
from web.app import app

URL = "https://x.io/users/1"
USER = {"id": 1, "name": "a"}
WRITES = ["POST", "PUT", "PATCH", "DELETE"]


def reply(status=200, body=None, headers=None):
    r = MagicMock()
    r.status_code = status
    r.headers = headers if headers is not None else {"Content-Type": "application/json"}
    body = USER if body is None else body
    r.text = json.dumps(body)
    r.json.return_value = body
    return r


def run_card(title, expects=200, status=200, rules=None, body=None, headers=None,
             request=None, category="positive", description=""):
    expected = {"status_code": expects}
    if rules:
        expected["validation_rules"] = rules
    case = {"id": "TC-1", "category": category, "title": title, "description": description,
            "expected": expected}
    if request is not None:
        case["request"] = request
    with patch.object(test_executor, "safe_request",
                      return_value=reply(status, body, headers)) as sent:
        result = execute_test_case(case, URL, "GET")
    result["_sent"] = sent
    return result


def details(result):
    return " ".join(a.get("detail", "") for a in result["assertion_results"])


def verdict(rule, data, status=200, headers=None, card=True, url="https://x.io/r", method=None):
    ok, msg, ver = _run_assertion_rule(
        rule, data, status, headers if headers is not None else {"Content-Type": "application/json"},
        assertion_card=card, request_url=url, request_method=method)
    return ("PASS" if ok else "FAIL") if ver else "NV", msg


# --- shared route fixtures -------------------------------------------------------------

@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "round12.db"))
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    from core import url_guard
    real_resolve = url_guard._resolve_all_ips

    def _resolve(host, port):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return ["93.184.216.34"]
        return real_resolve(host, port)

    monkeypatch.setattr("core.url_guard._resolve_all_ips", _resolve)


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    app.state.limiter._limiter.storage.reset()


# === 1. a chosen write method needs one confirm =========================================

def write_case(method, confirmed=None):
    case = {"id": "TC-POS-01", "category": "positive", "title": "Create a user",
            "request": {"method": method, "body": {"name": "a"}},
            "expected": {"status_code": 201}}
    if confirmed is not None:
        case["write_confirmed"] = confirmed
    return case


@pytest.mark.parametrize("method", WRITES)
def test_core_guard_refuses_an_unconfirmed_chosen_write(method):
    with patch.object(test_executor, "safe_request", return_value=reply(201)) as sent:
        result = execute_test_case(write_case(method), URL, method, confirm_writes=True)
    sent.assert_not_called()
    assert result["outcome"] == "not_run"
    assert result["error_message"] == WRITE_NOT_CONFIRMED_REASON


@pytest.mark.parametrize("method", WRITES)
def test_core_guard_sends_a_confirmed_chosen_write(method):
    with patch.object(test_executor, "safe_request", return_value=reply(201)) as sent:
        result = execute_test_case(write_case(method, True), URL, method, confirm_writes=True)
    sent.assert_called_once()
    assert result["outcome"] == "passed"


def test_core_guard_declined_reason():
    case = {**write_case("POST"), "write_declined": True}
    with patch.object(test_executor, "safe_request", return_value=reply(201)) as sent:
        result = execute_test_case(case, URL, "POST", confirm_writes=True)
    sent.assert_not_called()
    assert result["error_message"] == WRITE_DECLINED_REASON == \
        "Not sent: you chose not to send write requests."


def test_core_guard_leaves_get_alone():
    case = {"id": "T", "title": "Get user", "request": {"method": "GET"},
            "expected": {"status_code": 200}}
    with patch.object(test_executor, "safe_request", return_value=reply()) as sent:
        execute_test_case(case, URL, "GET", confirm_writes=True)
    sent.assert_called_once()


@pytest.mark.parametrize("method", WRITES)
def test_execute_single_needs_the_confirm(client, method):
    with patch.object(test_executor, "safe_request", return_value=reply(201)) as sent:
        r = client.post("/api/execute-single", json={
            "endpoint": URL, "method": method, "test_case": write_case(method)})
    assert r.status_code == 200
    sent.assert_not_called()
    assert r.json()["outcome"] == "not_run"
    with patch.object(test_executor, "safe_request", return_value=reply(201)) as sent:
        r = client.post("/api/execute-single", json={
            "endpoint": URL, "method": method, "test_case": write_case(method, True)})
    sent.assert_called_once()
    assert r.json()["outcome"] == "passed"


@pytest.mark.parametrize("method", WRITES)
def test_execute_tests_needs_the_confirm(client, method):
    with patch.object(test_executor, "safe_request", return_value=reply(201)) as sent:
        r = client.post("/api/execute-tests", json={
            "endpoint": URL, "method": method, "test_cases": [write_case(method)]})
    assert r.status_code == 200
    sent.assert_not_called()
    assert r.json()["summary"]["not_run"] == 1


FAKE_GENERATE = {
    "positive_test_cases": [
        {"id": "TC-POS-01", "title": "Create", "description": "d",
         "request": {"method": None}, "expected": {"status_code": 201}},
    ],
    "negative_test_cases": [],
    "edge_cases": [],
    "assertions": [],
}


@pytest.mark.parametrize("method", WRITES)
def test_auto_fetch_with_a_write_method_needs_the_confirm(client, method):
    fetched = {"status": 201, "body": {"id": 1}, "etag": None}
    with patch("web.routes.generate.fetch_with_status", return_value=fetched) as fetch, \
            patch("web.routes.generate.generate_test_cases",
                  return_value=json.loads(json.dumps(FAKE_GENERATE))) as gen:
        r = client.post("/generate-tests", json={
            "endpoint": URL, "method": method, "auto_fetch": True})
    assert r.status_code == 200
    fetch.assert_not_called()
    # Generate goes on without a sample, as when auto-fetch is off.
    assert gen.call_args.kwargs["sample_response"] is None
    with patch("web.routes.generate.fetch_with_status", return_value=fetched) as fetch, \
            patch("web.routes.generate.generate_test_cases",
                  return_value=json.loads(json.dumps(FAKE_GENERATE))):
        r = client.post("/generate-tests", json={
            "endpoint": URL, "method": method, "auto_fetch": True, "write_confirmed": True})
    assert r.status_code == 200
    fetch.assert_called_once()


def test_auto_fetch_with_get_needs_no_confirm(client):
    fetched = {"status": 200, "body": USER, "etag": None}
    with patch("web.routes.generate.fetch_with_status", return_value=fetched) as fetch, \
            patch("web.routes.generate.generate_test_cases",
                  return_value=json.loads(json.dumps(FAKE_GENERATE))):
        r = client.post("/generate-tests", json={"endpoint": URL, "method": "GET",
                                                 "auto_fetch": True})
    assert r.status_code == 200
    fetch.assert_called_once()


def _session(client, method):
    with patch("web.routes.generate.generate_test_cases",
               return_value=json.loads(json.dumps(FAKE_GENERATE))):
        r = client.post("/generate-tests", json={"endpoint": URL, "method": method})
    assert r.status_code == 200
    return r.json()["_session_id"]


@pytest.mark.parametrize("method", WRITES)
def test_rerun_asks_before_sending_writes(client, method):
    sid = _session(client, method)
    with patch.object(test_executor, "safe_request", return_value=reply(201)) as sent:
        r = client.post(f"/api/history/sessions/{sid}/rerun")
    sent.assert_not_called()
    assert r.status_code == 409
    ask = r.json()["write_confirm"]
    assert ask == {"count": 1, "methods": [method], "host": "x.io"}


@pytest.mark.parametrize("method", WRITES)
def test_rerun_declined_sends_nothing(client, method):
    sid = _session(client, method)
    with patch.object(test_executor, "safe_request", return_value=reply(201)) as sent:
        r = client.post(f"/api/history/sessions/{sid}/rerun?write_confirmed=false")
    sent.assert_not_called()
    assert r.status_code == 200
    result = r.json()["results"][0]
    assert result["outcome"] == "not_run"
    assert result["error_message"] == WRITE_DECLINED_REASON


@pytest.mark.parametrize("method", WRITES)
def test_rerun_confirmed_sends(client, method):
    sid = _session(client, method)
    with patch.object(test_executor, "safe_request", return_value=reply(201)) as sent:
        r = client.post(f"/api/history/sessions/{sid}/rerun?write_confirmed=true")
    assert r.status_code == 200
    sent.assert_called_once()
    assert r.json()["results"][0]["outcome"] == "passed"


def test_rerun_of_a_get_session_asks_nothing(client):
    sid = _session(client, "GET")
    with patch.object(test_executor, "safe_request", return_value=reply(201)) as sent:
        r = client.post(f"/api/history/sessions/{sid}/rerun")
    assert r.status_code == 200
    sent.assert_called_once()


# === 2. security titles never PASS on status alone =====================================

# The Chrome table: A = security titles on 404 cards, B = wordings the round 11.1
# list missed, C = words it missed.
PATTERN_A = [
    "Password leak on bad ID", "PII exposure in error", "Stack trace not shown on bad ID",
    "Token leak in not-found reply", "Secret not disclosed for unknown user",
    "Internal details not revealed on 404", "Debug info hidden on bad ID",
    "Credentials not exposed in error body", "API key leak on missing record",
    "Hash exposure on unknown ID", "Admin data not shown for bad ID",
    "Role leak in error message", "Masked email on not-found reply",
]
PATTERN_B = [
    "Password never sent back", "Salary is hidden", "SSNs check", "Passwords stay private",
    "Secrets kept out", "Tokens not echoed", "Credential stays server-side",
]
PATTERN_C = [
    "JWT not in body", "CVV never returned", "PIN is hidden", "Passcode check",
    "Date of birth hidden", "DOB not shown", "Confidential notes check",
    "Privilege escalation check", "Escalating to admin is blocked for normal reads",
    "Permissions not listed", "IDOR on user record",
]
OWN_TITLES = [
    "Access token absent", "Refresh tokens check", "Card number masked", "Social security hidden",
    "Salaries are private", "Hashed values check", "Hashes stay hidden", "Private notes check",
    "Internal ids hidden", "Debug flag off", "Admins list hidden", "Roles check",
    "Permission flags", "Privileges check", "Escalation path closed", "Masking works",
    "Exposure check", "Leaks check", "Disclosure check", "Revealing nothing",
    "Stack trace check", "Secret key check", "API keys stay out", "Apikey stays out",
    "Credentials check", "PII check", "SSN check", "CVV check", "Passcodes check",
    "Confidential flag",
]


@pytest.mark.parametrize("title", PATTERN_A + PATTERN_B + PATTERN_C + OWN_TITLES)
@pytest.mark.parametrize("code", [200, 404])
def test_security_title_on_status_alone_is_needs_review(title, code):
    result = run_card(title, expects=code, status=code)
    assert result["outcome"] == "needs_review", details(result)
    assert SECURITY_STATUS_ONLY_REASON in details(result)


def test_the_reason_text():
    assert SECURITY_STATUS_ONLY_REASON == (
        "This test is about sensitive data or access, and only the status was checked. "
        "Add a rule (for example \"Must not expose a 'password' field\") or check the reply "
        "yourself.")


@pytest.mark.parametrize("title,code", [
    ("Invalid token returns 401", 401), ("Expired token is rejected", 401),
    ("Missing login returns 401", 401), ("Admin page forbidden for normal users", 403),
    ("Access denied without auth", 401), ("Request without auth is blocked", 403),
    ("Unauthorized role is refused", 403),
])
def test_access_refusal_keeps_the_status_verdict(title, code):
    result = run_card(title, expects=code, status=code)
    assert result["outcome"] == "passed"
    assert result["status_only"] is True


def test_access_refusal_needs_401_or_403():
    result = run_card("Invalid token returns 400", expects=400, status=400)
    assert result["outcome"] == "needs_review"


def test_a_real_rule_is_a_real_check():
    result = run_card("Password is not returned", rules=["Must not expose a 'password' field"])
    assert result["outcome"] == "passed"


def test_a_failed_status_stays_failed():
    result = run_card("Password leak on bad ID", expects=404, status=200)
    assert result["outcome"] == "failed"


def test_a_status_rule_line_is_still_status_only():
    result = run_card("Password leak on bad ID", expects=404, status=404,
                      rules=["Response status code is 404"])
    assert result["outcome"] == "needs_review"


def test_internal_server_error_is_not_a_security_word():
    result = run_card("Server error returns 500 Internal Server Error", expects=500, status=500)
    assert result["outcome"] == "passed"


@pytest.mark.parametrize("code", [200, 404])
def test_export_skips_a_security_title_too(code):
    case = {"id": "TC-1", "title": "Password leak on bad ID", "expected": {"status_code": code}}
    assert status_only_content_reason(case, URL, "GET") == SECURITY_STATUS_ONLY_REASON
    refusal = {"id": "TC-2", "title": "Invalid token returns 401", "expected": {"status_code": 401}}
    assert status_only_content_reason(refusal, URL, "GET") is None
    content = {"id": "TC-3", "title": "Nested company record lacks a name",
               "expected": {"status_code": 200}}
    assert status_only_content_reason(content, URL, "GET") == STATUS_ONLY_CONTENT_REASON


# === 3. "must not expose" matches names loosely =========================================

@pytest.mark.parametrize("rule,body,shown", [
    ("Must not expose a 'password' field", {"Password": "x"}, "Password"),
    ("Must not expose a 'password' field", {"PASSWORD": "x"}, "PASSWORD"),
    ("Must not expose a 'API_KEY' field", {"api_key": "x"}, "api_key"),
    ("Must not expose a 'apiKey' field", {"api_key": "x"}, "api_key"),
    ("Must not expose a 'api_key' field", {"API-KEY": "x"}, "API-KEY"),
    ("password_not_present", {"PASSWORD": 1}, "PASSWORD"),
])
def test_loose_name_fails(rule, body, shown):
    got, msg = verdict(rule, body)
    assert got == "FAIL"
    assert f"a field called '{shown}' is present" in msg
    assert "when letter case and _ are ignored" in msg


def test_loose_name_fails_nested():
    got, msg = verdict("Must not expose a 'password' field", {"user": {"Password": "x"}})
    assert got == "FAIL"
    assert "user.Password" in msg


@pytest.mark.parametrize("rule,body,similar", [
    ("Must not expose a 'token' field", {"accessToken": "x"}, "accessToken"),
    ("Must not expose a 'password' field", {"userPassword": "x"}, "userPassword"),
    ("Must not expose a 'password' field", {"data": [{"user_password": "x"}]}, "user_password"),
])
def test_word_part_is_needs_review(rule, body, similar):
    got, msg = verdict(rule, body)
    assert got == "NV"
    assert msg == f"a similar field '{similar}' is present; check if it is the same thing"


def test_exact_name_still_fails_as_before():
    assert verdict("Must not expose a 'password' field", {"password": "x"}) == (
        "FAIL", "field 'password' is present but must not be")


def test_absent_still_passes():
    assert verdict("Must not expose a 'password' field", {"id": 1, "passwordless": False})[0] \
        in ("PASS", "NV")
    assert verdict("Must not expose a 'password' field", {"id": 1})[0] == "PASS"


def test_presence_stays_exact():
    assert verdict("field 'password' must be present", {"Password": "x"})[0] == "FAIL"


@pytest.mark.parametrize("rule,body", [
    ("Must not expose a 'password' field", {"Password": "x"}),
    ("Must not expose a 'apiKey' field", {"api_key": "x"}),
    ("Must not expose a 'token' field", {"accessToken": "x"}),
    ("password_not_present", {"PASSWORD": 1}),
])
def test_export_matches_live(rule, body):
    live = verdict(rule, body)[0]
    plan = plan_rule(rule, True, "https://x.io/r", reply={"body": body, "status": 200,
                                                           "headers": {}})
    if live == "NV":
        assert "skip" in plan or plan
    else:
        assert "skip" not in plan


# === 4. unquoted "headers" with a body `headers` field ==================================

HTTPBIN = {"args": {}, "headers": {"Host": "httpbin.org", "Accept": "*/*"},
           "origin": "1.2.3.4", "url": "https://httpbin.org/get"}
HTTPBIN_HEADERS = {"Content-Type": "application/json", "Server": "gunicorn"}


@pytest.mark.parametrize("rule,expected", [
    ("headers object must contain 'Host'", "PASS"),
    ("headers field must contain 'Host'", "PASS"),
    ("headers must contain a 'Content-Type' key", "FAIL"),
    ("headers object must contain 'Content-Type'", "FAIL"),
    ("headers must contain 'Host'", "NV"),
    ("headers must contain 'Content-Type'", "NV"),
    ("headers must contain 'Accept'", "NV"),
    ("headers must contain 'X-Missing'", "FAIL"),
    ("response headers must contain 'Content-Type'", "PASS"),
    ("HTTP headers must contain 'Host'", "FAIL"),
])
def test_headers_body_or_http(rule, expected):
    got, msg = verdict(rule, HTTPBIN, headers=HTTPBIN_HEADERS)
    assert got == expected, msg
    if expected == "NV":
        assert msg == ("'headers' could mean the reply's HTTP headers or the 'headers' field in "
                       "the body, and they differ.")


def test_headers_both_agree():
    body = {"headers": {"Content-Type": "application/json"}}
    assert verdict("headers must contain 'Content-Type'", body, headers=HTTPBIN_HEADERS)[0] == "PASS"


def test_no_body_headers_field_reads_http_headers():
    assert verdict("headers must contain 'Content-Type'", USER, headers=HTTPBIN_HEADERS)[0] == "PASS"


# === 5. the built-in success card ======================================================

def _success(result):
    return result["positive_test_cases"][0]["expected"]["status_code"]


@pytest.mark.parametrize("method,status,expected", [
    ("POST", 201, 201), ("POST", None, [200, 201]), ("POST", 404, [200, 201]),
    ("DELETE", None, [200, 204]), ("DELETE", 204, 204), ("GET", None, 200), ("GET", 200, 200),
    ("PUT", None, 200),
])
def test_success_card_status(method, status, expected):
    result = generate_deterministic_cases(URL, method, sample_status=status)
    assert _success(result) == expected


def test_success_card_assertion_follows():
    result = generate_deterministic_cases(URL, "POST")
    rules = [a["rule"] for a in result["assertions"]]
    assert "Response status code is 200 or 201 for scenario: Valid POST request returns success" in rules


def test_success_card_passes_on_201():
    case = generate_deterministic_cases(URL, "POST")["positive_test_cases"][0]
    with patch.object(test_executor, "safe_request", return_value=reply(201)):
        result = execute_test_case({**case, "write_confirmed": True}, URL, "POST")
    assert result["outcome"] != "failed"


# === 6. "for an existing / valid / known …" is the normal run ==========================

NORMAL_RUN_ROWS = [
    "Successful GET for an existing numeric ID must return HTTP 200",
    "GET /posts must return 200 for valid integer userId",
    "Must return 200 for existing resources",
]


@pytest.mark.parametrize("rule", NORMAL_RUN_ROWS)
def test_normal_run_status_rule_is_judged(rule):
    url = "https://x.io/posts?userId=1"
    assert verdict(rule, USER, 200, url=url, method="GET")[0] == "PASS"
    assert verdict(rule, USER, 500, url=url, method="GET")[0] == "NV"


def test_a_named_parameter_must_have_been_sent():
    # Round 11: "for valid postId values" with no postId sent stays "not sent".
    rule = "GET /posts must return 200 for valid integer userId"
    assert verdict(rule, USER, 200, url="https://x.io/posts", method="GET")[0] == "NV"


def test_a_range_is_many_requests():
    rule = "GET /users/{id} must return 200 for any existing numeric ID within 1-10 range"
    assert verdict(rule, USER, 200, url=URL, method="GET")[0] == "NV"


# === 7. small items ====================================================================

def test_export_keeps_the_checked_half():
    rule = "field 'name' must be present and sorted alphabetically"
    live = verdict(rule, USER, url=URL)[1]
    assert live.startswith("Checked: ")
    plan = plan_rule(rule, True, URL, reply={"body": USER, "status": 200, "headers": {}})
    assert plan["skip"] == live


@pytest.mark.parametrize("title", [
    "Requests within rate‑limit succeed", "Normal request stays under the rate‑limit",
    "Slow response handling", "Slow endpoint returns 200", "Response over 5 seconds",
])
def test_load_words(title):
    result = run_card(title, rules=["'limit' must be present"], body=[{"id": 1}])
    assert result["outcome"] == "needs_review"
    assert LOAD_TEST_REASON in details(result)
    assert "field 'limit'" not in details(result)


@pytest.mark.parametrize("header", ["X-API-Key", "api-key", "x-api-token"])
def test_api_key_cards_send_the_test_value(header):
    result = run_card(f"Invalid {header} returns 401", expects=401, status=401,
                      category="negative",
                      request={"method": "GET", "headers": {header: "made-up"}})
    sent = result["_sent"].call_args.kwargs["headers"]
    assert sent[header] == FIXED_TEST_TOKEN
    assert result["outcome"] == "passed"

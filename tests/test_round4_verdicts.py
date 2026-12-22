"""
Live test round 4 (verdict audit): what the rule corpus can't show.

- Messages for "contains", "equal to", "each item" and repeated reasons.
- Assertions copied from a test case's own request are flagged at
  generation, kept in History, not judged by the runner and skipped in the
  exports.
- Burst/timeout cards and cards with nothing to check are Needs review, with
  the request and reply still recorded.
- Generate errors, the single-run limit and /api/version.
"""
import ast
import json
import logging
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from fastapi.testclient import TestClient

from core import test_executor
from core.generator import flag_borrowed_values
from core.test_executor import _run_assertion_rule, execute_test_case
from exports.postman_generator import generate_postman_collection
from exports.python_test_generator import generate_pytest_script
from web import limiter as limiter_module
from web.app import app

HTTPBIN = "https://httpbin.org/get?name=alice&age=30"
HTTPBIN_BODY = {
    "args": {"age": "30", "name": "alice"},
    "headers": {"Accept": "*/*", "Host": "httpbin.org", "User-Agent": "python-requests/2.32.3"},
    "url": HTTPBIN,
}


def check(rule, body, status=200, card=True, url=None):
    return _run_assertion_rule(rule, body, status, {}, assertion_card=card, request_url=url)


def reply(body, status=200):
    r = MagicMock()
    r.status_code = status
    r.headers = {"Content-Type": "application/json"}
    r.text = json.dumps(body)
    r.json.return_value = body
    return r


# --- 1-4: messages ---------------------------------------------------------------

def test_contains_messages():
    assert check("response.url contains 'name=alice'", HTTPBIN_BODY) == (
        True, "field 'response.url' contains 'name=alice'", True)
    assert check("'url' must contain 'Bob'", HTTPBIN_BODY) == (
        False, "field 'url' doesn't contain 'Bob'", True)
    assert check("'tags' must include 'admin'", {"tags": ["admin"]})[0] is True
    assert check("'user' must contain 'email'", {"user": {"email": "a@b.co"}})[0] is True


def test_negated_contains_is_still_an_absence_rule():
    assert check("Response must not contain the 'password' field", {"id": 1}) == (
        True, "field 'password' absent", True)


def test_equal_to_messages():
    assert check("Field 'id' must be an integer equal to 99", {"id": 1}) == (
        False, "field 'id' value differs (expected '99', got 1)", True)
    assert check("Field 'id' must be an integer equal to 1", {"id": 1}) == (
        True, "field 'id' value matches, type integer OK", True)
    rule = "Field 'id' must be an integer equal to the numeric ID supplied in the path"
    url = "https://jsonplaceholder.typicode.com/users/1"
    # Round 8: the type check is named too.
    assert check(rule, {"id": 1}, url=url) == (
        True, "field 'id' type integer OK · matches the request's path value '1'", True)
    assert check(rule, {"id": 2}, url=url) == (
        False, "field 'id' is 2, but the request's path has '1'", True)
    assert check(rule, {"id": 2}, url="https://jsonplaceholder.typicode.com/users/me") == (
        False, "Compares with a value from the request, which Apitrek couldn't read here.", False)


def test_each_item_messages():
    rule = "each item contains integer userId == 1"
    assert check(rule, [{"userId": 1}, {"userId": 2}]) == (
        False, "item 1: userId is 2, expected 1", True)
    assert check(rule, [{"userId": 1}, {"userId": 1}])[:1] == (True,)
    assert check(rule, []) == (False, "The list is empty, so there were no items to check.", False)
    assert check("each item in data has userId == 1", {"data": [{"userId": 1}, {"userId": 3}]}) == (
        False, "item 1: userId is 3, expected 1", True)


def test_no_code_is_a_negation():
    assert check("no 429 Too Many Requests response", {}, card=False) == (
        True, "Expected anything but HTTP 429, got 200", True)
    assert check("No 5xx errors", {}, status=503) == (
        False, "Expected anything but HTTP 5xx, got 503", True)


def test_filler_words_are_not_field_names():
    assert check("id field equals 10", {"id": 10}) == (True, "field 'id' value matches", True)
    assert check("the name field must not be empty", {"name": ""}) == (
        False, "field 'name' is empty", True)


def test_repeated_reason_is_shown_once():
    ok, detail, verifiable = check("Response time < 500 ms; no response > 2 s", {"id": 1})
    assert (ok, verifiable) == (False, False)
    assert detail.count("Rule not mechanically verifiable") == 1


def test_unless_wording():
    ok, detail, verifiable = check(
        "Server should not return 429 unless more than 100 requests are made within a 10-second window.",
        {"id": 1})
    assert verifiable is False
    assert detail.startswith("Doesn't apply once more than 100 requests are made")
    assert detail.endswith("Apitrek can't tell if this run met that, so it wasn't checked.")


# --- 5: values from another test's request ------------------------------------------

def generated_set():
    """A recorded httpbin generate: the AI copied the test cases' values into
    the assertions."""
    def case(cid, query, headers=None):
        return {"id": cid, "title": cid, "request": {
            "endpoint": f"https://httpbin.org/get?{query}", "method": "GET",
            "headers": headers or {}}, "expected": {"status_code": 200}}
    return {
        "positive_test_cases": [
            case("TC-POS-01", "name=Bob&age=45"),
            case("TC-POS-02", "name=%C3%89lise%20Dupont&age=0"),
            case("TC-POS-03", "name=alice&age=30", {"User-Agent": "qa-engine/1.0"}),
        ],
        "negative_test_cases": [],
        "edge_cases": [],
        "assertions": [{"rule": r, "category": "data", "severity": "high"} for r in [
            "response.args.name == 'Bob'",
            "response.args.age == '45'",
            "response.args.name == 'Élise Dupont'",
            "response.args.age == '0'",
            "response.headers['User-Agent'] == 'qa-engine/1.0'",
            "response.args.name == 'alice'",
        ]],
    }


def test_copied_values_are_flagged_at_generation():
    result = generated_set()
    flag_borrowed_values(result, HTTPBIN, headers=None, body=None)
    flags = [a.get("uses_request_of") for a in result["assertions"]]
    assert flags == ["TC-POS-01", "TC-POS-01", "TC-POS-02", "TC-POS-02", "TC-POS-03", None]


def test_flagged_assertion_is_not_judged_but_baseline_value_is():
    result = generated_set()
    flag_borrowed_values(result, HTTPBIN)
    with patch.object(test_executor, "safe_request", return_value=reply(HTTPBIN_BODY)):
        runs = [execute_test_case({**a, "id": f"TC-AST-0{i}", "category": "assertion"}, HTTPBIN, "GET")
                for i, a in enumerate(result["assertions"], start=1)]
    for run in runs[:5]:
        assert run["outcome"] == "needs_review"
        assert run["actual_status"] == 200
        details = [a["detail"] for a in run["assertion_results"] if a.get("kind") != "info"]
        assert any(re.fullmatch(
            r"This value comes from TC-POS-0\d's request, not the normal run\. "
            r"See that test case for the real check\.", d) for d in details)
    assert runs[5]["outcome"] == "passed"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "h.db"))
    app.state.limiter._limiter.storage.reset()
    with TestClient(app) as c:
        yield c


def test_generate_route_flags_and_history_keeps_it(client):
    with patch("web.routes.generate.generate_test_cases", return_value=generated_set()):
        r = client.post("/generate-tests", json={"endpoint": HTTPBIN, "method": "GET"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["assertions"][0]["uses_request_of"] == "TC-POS-01"
    assert "uses_request_of" not in data["assertions"][5]
    stored = client.get(f"/api/history/sessions/{data['_session_id']}").json()
    rows = [tc for tc in stored["test_cases"] if tc["category"] == "assertion"]
    assert rows[0]["payload"]["uses_request_of"] == "TC-POS-01"
    app_js = (PROJECT_ROOT / "web" / "static" / "app.js").read_text()
    assert "uses_request_of: stored.uses_request_of || null" in app_js

    flagged = data["assertions"][0]
    with patch("web.routes.execute.validate_public_url"), \
            patch.object(test_executor, "safe_request", return_value=reply(HTTPBIN_BODY)):
        run = client.post("/api/execute-single", json={
            "endpoint": HTTPBIN, "method": "GET",
            "test_case": {**flagged, "category": "assertion"}}).json()
    assert run["outcome"] == "needs_review"


def test_exports_skip_flagged_assertions():
    data = generated_set()
    flag_borrowed_values(data, HTTPBIN)
    data["sample_response"] = HTTPBIN_BODY
    script = generate_pytest_script(HTTPBIN, "GET", data)
    tree = ast.parse(script)
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_assertion_")]
    skipped = [f for f in funcs if f.decorator_list and "comes from TC-POS-0" in ast.unparse(f.decorator_list[0])]
    assert len(skipped) == 5
    collection = generate_postman_collection(HTTPBIN, "GET", data)
    json.loads(collection)
    assert collection.count("comes from TC-POS-0") == 5


# --- 6-7: whole test cards ------------------------------------------------------------

LOAD_MESSAGE = ("This test needs many requests or a slow reply, and Apitrek sends one request "
                "per test. Check it with a load tool.")


@pytest.mark.parametrize("title", ["Burst request rate limiting", "Client timeout simulation"])
def test_load_cards_need_review_and_keep_the_reply(title):
    case = {"id": "TC-EDGE-02", "category": "edge", "title": title,
            "expected": {"status_code": 429}}
    with patch.object(test_executor, "safe_request", return_value=reply({"id": 1})):
        run = execute_test_case(case, "https://api.example.com/x", "GET")
    assert run["outcome"] == "needs_review"
    assert run["actual_status"] == 200 and run["actual_response_preview"]
    assert any(a.get("kind") == "info" for a in run["assertion_results"])
    assert any(LOAD_MESSAGE in a.get("detail", "") for a in run["assertion_results"])


def test_load_word_inside_another_word_doesnt_count():
    case = {"id": "TC-NEG-02", "category": "negative", "title": "Large payload",
            "expected": {"status_code": 400}}
    with patch.object(test_executor, "safe_request", return_value=reply({"id": 1})):
        run = execute_test_case(case, "https://api.example.com/x", "GET")
    assert run["outcome"] == "failed"
    # Round 6 #3: expecting only 5xx needs a misbehaving server, never the
    # load reason.
    case["expected"]["status_code"] = 503
    with patch.object(test_executor, "safe_request", return_value=reply({"id": 1})):
        run = execute_test_case(case, "https://api.example.com/x", "GET")
    assert run["outcome"] == "needs_review"
    status = next(a for a in run["assertion_results"] if a["assertion"].startswith("Status"))
    assert "mock server" in status["detail"] and "load tool" not in status["detail"]
    # Round 5 D2: "Oversized" with a small body is Needs review, but never
    # for the load reason ("load" inside "payload" doesn't count).
    case["title"] = "Oversized payload"
    case["expected"]["status_code"] = 400
    with patch.object(test_executor, "safe_request", return_value=reply({"id": 1})):
        run = execute_test_case(case, "https://api.example.com/x", "GET")
    assert run["outcome"] == "needs_review"
    status = next(a for a in run["assertion_results"] if a["assertion"].startswith("Status"))
    assert "isn't actually long" in status["detail"]
    assert "load tool" not in status["detail"]


def test_nothing_to_check_is_needs_review_and_skipped_in_exports():
    case = {"id": "TC-EDGE-05", "category": "edge", "title": "Unicode name", "expected": {}}
    with patch.object(test_executor, "safe_request", return_value=reply({"id": 1})):
        run = execute_test_case(case, "https://api.example.com/x", "GET")
    assert run["outcome"] == "needs_review"
    assert run["assertion_results"][-1]["detail"] == (
        "Nothing to check: this test has no expected status or rules.")

    data = {"positive_test_cases": [], "negative_test_cases": [], "edge_cases": [case],
            "assertions": []}
    script = generate_pytest_script("https://api.example.com/x", "GET", data)
    ast.parse(script)
    assert "@pytest.mark.skip(reason='Nothing to check: this test has no expected status or rules.')" in script
    collection = generate_postman_collection("https://api.example.com/x", "GET", data)
    json.loads(collection)
    assert "Nothing to check: this test has no expected status or rules." in collection


# --- 8: generate errors, limits, version ----------------------------------------------

def test_generate_crash_is_a_plain_500_and_logged(client, caplog):
    with patch("web.routes.generate.generate_test_cases", side_effect=KeyError("positive")), \
            caplog.at_level(logging.ERROR, logger="web.routes.generate"):
        r = client.post("/generate-tests", json={"endpoint": "https://api.example.com/x"})
    assert r.status_code == 500
    assert r.json()["detail"] == "Generate didn't work this time. Try again."
    assert "Generate failed: KeyError" in caplog.text


def test_generate_error_is_shown_and_stays():
    app_js = (PROJECT_ROOT / "web" / "static" / "app.js").read_text()
    assert "const GENERATE_FAILED_MESSAGE = \"Generate didn't work this time. Try again.\";" in app_js
    assert "showError(generateErrorMessage(data), { sticky: true });" in app_js


def test_single_run_limit_fits_two_run_alls(monkeypatch):
    monkeypatch.delenv("RATE_LIMIT_EXECUTE_SINGLE", raising=False)
    import importlib
    fresh = importlib.reload(limiter_module)
    assert fresh.LIMIT_EXECUTE_SINGLE == "90/minute;1500/day"


def test_version_endpoint(client, monkeypatch):
    monkeypatch.delenv("RENDER_GIT_COMMIT", raising=False)
    body = client.get("/api/version").json()
    assert body["commit"] == "local"
    assert re.fullmatch(r"[0-9a-f]{8}", body["assets"])
    assert f"app.js?v={body['assets']}" in client.get("/").text
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abc1234")
    assert client.get("/api/version").json()["commit"] == "abc1234"

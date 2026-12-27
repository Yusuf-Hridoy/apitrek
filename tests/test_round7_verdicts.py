"""
Live test round 7: what the rule corpus can't show.

1. A header "matching"/"containing" a value compares the value.
2. A rule that is only a field path ("args.age_not_present").
3. "Request sent" shows the URL the HTTP client really sent; a broken "%ZZ"
   the client re-quotes is Needs review, never a FAIL.
4. A section the AI left out is a warning, not a 502.
5. "[non-empty] <type> <field>" lists.
6. A retry of a forced 5xx needs a mock server, not a load tool.
7. A body restored from History keeps the live layout.
8. The grounding badge says "based on real reply" and is grey beside NEEDS REVIEW.
9. ETag headers, query values on every item, "when present".
"""
import copy
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core.assertion_rules import KEY_SET_CONTRADICTS_REASON
import requests
from fastapi.testclient import TestClient

from core import generator as generator_module
from core import test_executor
from core.test_executor import (
    LOAD_TEST_REASON,
    MISBEHAVING_SERVER_REASON,
    _run_assertion_rule,
    card_skip_reason,
    execute_test_case,
    prepared_url,
)
from web.app import app

APP_JS = (PROJECT_ROOT / "web" / "static" / "app.js").read_text()
STYLE = (PROJECT_ROOT / "web" / "static" / "style.css").read_text()
POSTS = [{"userId": 1, "id": 1, "title": "sunt aut facere", "body": "quia et suscipit"},
         {"userId": 1, "id": 2, "title": "qui est esse", "body": "est rerum tempore"}]


def check(rule, body=None, headers=None, card=True, url=None):
    return _run_assertion_rule(rule, body if body is not None else {}, 200, headers or {},
                               assertion_card=card, request_url=url)


def reply(body, status=200):
    r = MagicMock()
    r.status_code = status
    r.headers = {"Content-Type": "application/json"}
    r.text = json.dumps(body)
    r.json.return_value = body
    return r


# --- 1 ---------------------------------------------------------------------------------

CT_MATCHING = "Response must include 'Content-Type' header matching 'application/json'"
CT_CONTAINING = "Response must include a Content-Type header containing 'application/json'"


@pytest.mark.parametrize("rule,value,expected", [
    (CT_MATCHING, "application/json", (True, "header 'Content-Type' matches 'application/json'", True)),
    (CT_MATCHING, "text/html",
     (False, "header 'Content-Type' is 'text/html', expected 'application/json'", True)),
    (CT_CONTAINING, "text/html",
     (False, "header 'Content-Type' is 'text/html', expected 'application/json'", True)),
    (CT_CONTAINING, "application/json; charset=utf-8",
     (True, "header 'Content-Type' matches 'application/json'", True)),
])
def test_header_value_is_compared(rule, value, expected):
    assert check(rule, headers={"Content-Type": value}) == expected


def test_header_value_equals_ignores_charset_for_content_type():
    rule = "The Content-Type header equals 'application/json'"
    assert check(rule, headers={"Content-Type": "application/json; charset=utf-8"})[::2] == (True, True)


def test_credential_header_value_is_never_shown():
    ok, detail, _ = check("'Authorization' header matching 'Bearer'", headers={"Authorization": "Basic s3cret"})
    assert ok is False and "s3cret" not in detail


def test_value_not_compared_is_never_used():
    # The presence check alone leaves the quoted value over.
    ok, detail, verifiable = check("'X-Trace' must be present, like 'abc-123'", {"X-Trace": "z"})
    assert verifiable is False and "abc-123" in detail


# --- 2 ---------------------------------------------------------------------------------

def test_path_only_messages():
    assert check("args.age_not_present", {"args": {"name": "alice"}}, card=False) == (
        True, "field 'args.age' absent", True)
    assert check("args.age_not_present", {"args": {"name": "alice", "age": "30"}}, card=False) == (
        False, "field 'args.age' is present at args.age but must not be", True)
    assert check("foo_bar_baz", {"id": 1}, card=False) == (
        False, '"foo_bar_baz" looks like a field name, but it isn\'t in the reply and the rule '
               "says nothing else, so it needs a manual look.", False)


# --- 3 ---------------------------------------------------------------------------------

BROKEN = "https://httpbin.org/get?name=alice&age=%ZZ"
# Round 11: one message for any URL the client changed.
ENCODING_REASON = ("The HTTP client changed the URL before sending (`name=alice&age=%ZZ` → "
                   "`name=alice&age=%25ZZ`), so the API never saw the URL this test is about.")


def test_prepared_url_is_what_the_client_sends():
    assert prepared_url("GET", BROKEN) == requests.Request("GET", BROKEN).prepare().url
    assert prepared_url("GET", BROKEN).endswith("age=%25ZZ")


def test_broken_encoding_card_is_needs_review_and_shows_the_sent_url():
    case = {"id": "TC-NEG-22", "category": "negative", "title": "Malformed percent-encoding",
            "request": {"method": "GET", "endpoint": BROKEN}, "expected": {"status_code": 400}}
    with patch.object(test_executor, "safe_request", return_value=reply({"args": {}})) as sent:
        result = execute_test_case(case, "https://httpbin.org/get", "GET")
    assert result["outcome"] == "needs_review"
    info = result["assertion_results"][0]
    assert info["assertion"] == "Request sent"
    assert "age=%25ZZ" in info["detail"] and "age=%ZZ " not in info["detail"]
    status = next(a for a in result["assertion_results"] if a["assertion"].startswith("Status"))
    assert status["detail"] == f"Expected HTTP 400, got 200 · {ENCODING_REASON}"
    # The SSRF-guarded request is unchanged: it gets the card's URL.
    assert sent.call_args.args[1] == BROKEN
    assert card_skip_reason(case, "https://httpbin.org/get", "GET") == ENCODING_REASON


def test_request_sent_shows_the_sent_url_whenever_they_differ():
    case = {"id": "TC-POS-01", "category": "positive", "title": "Search",
            "request": {"method": "GET", "endpoint": "https://api.example.com/search?q=a b"},
            "expected": {"status_code": 200}}
    with patch.object(test_executor, "safe_request", return_value=reply({"ok": True})):
        result = execute_test_case(case, "https://api.example.com/search", "GET")
    assert result["assertion_results"][0]["detail"].startswith(
        "GET https://api.example.com/search?q=a%20b ·")
    assert result["outcome"] == "passed"


# --- 4 ---------------------------------------------------------------------------------

@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "h.db"))
    app.state.limiter._limiter.storage.reset()
    with TestClient(app) as c:
        yield c


def _generate_with(llm_json):
    """The real generator with an AI reply that leaves out sections."""
    llm = MagicMock()
    llm.send_prompt.return_value = json.dumps(llm_json)
    real = generator_module.generate_test_cases

    def fake(**kwargs):
        return real(mistral_client=llm, **kwargs)
    return fake


def test_left_out_section_is_a_warning_not_a_502(client):
    llm_json = {
        "positive_test_cases": [{"id": "TC-POS-01", "title": "Get posts", "expected": {"status_code": 200}}],
        "negative_test_cases": [{"id": "TC-NEG-01", "title": "Bad id", "expected": {"status_code": 404}}],
        "assertions": [{"rule": "Status code is 200", "category": "status", "severity": "high"}],
    }
    with patch("web.routes.generate.generate_test_cases", side_effect=_generate_with(llm_json)):
        r = client.post("/generate-tests", json={
            "endpoint": "https://jsonplaceholder.typicode.com/posts?userId=1", "method": "GET"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["edge_cases"] == []
    assert data["warnings"] == [
        "The AI didn't write any edge cases this time. Generate again to try for some."]
    assert "_error" not in data and "omitted" not in r.text
    sessions = client.get("/api/history/sessions").json()["sessions"]
    assert len(sessions) == 1


def test_a_real_error_is_still_a_502(client):
    with patch("web.routes.generate.generate_test_cases",
               return_value={"_error": "All AI providers failed: down"}):
        r = client.post("/generate-tests", json={"endpoint": "https://api.example.com/x"})
    assert r.status_code == 502


def test_warnings_are_shown_as_plain_text():
    assert "renderWarnings(data);" in APP_JS
    assert "line.textContent = String(text);" in APP_JS
    template = (PROJECT_ROOT / "web" / "templates" / "index.html").read_text()
    assert '<div id="warningsNotice" class="degraded-banner hidden"></div>' in template


# --- 5 ---------------------------------------------------------------------------------

EACH_TYPES = "each item contains integer userId, integer id, non‑empty string title, non‑empty string body"


def test_type_before_name_list():
    assert check(EACH_TYPES, POSTS, card=False) == (
        True, "all 2 items: userId integer, id integer, title non-empty string, "
              "body non-empty string", True)
    bad = copy.deepcopy(POSTS)
    bad[1]["title"] = ""
    assert check(EACH_TYPES, bad, card=False) == (False, "item 1: field 'title' is empty", True)


def test_exactly_is_not_a_field_and_the_checked_text_is_true():
    rule = ("Response is an array; each element contains exactly the fields: userId (integer), "
            "id (integer), title (non‑empty string), body (non‑empty string). "
            "Additional fields are allowed")
    ok, detail, verifiable = check(rule, POSTS, card=False)
    assert (ok, verifiable) == (False, False)
    assert "field 'exactly'" not in detail
    # Round 10: "exactly the fields" with "additional fields are allowed"
    # says both, so the key-set reader names that.
    assert KEY_SET_CONTRADICTS_REASON in detail


# --- 6 ---------------------------------------------------------------------------------

def _card_detail(case):
    with patch.object(test_executor, "safe_request", return_value=reply({"id": 1})):
        result = execute_test_case(case, "https://api.example.com/x", "GET")
    assert result["outcome"] == "needs_review"
    return next(a["detail"] for a in result["assertion_results"] if a["assertion"].startswith("Status"))


def test_retry_of_a_forced_5xx_needs_a_mock_server():
    case = {"id": "TC-EDGE-20", "category": "edge", "title": "Retry after simulated 5xx server error",
            "description": "Force a transient 502 response (e.g., via a proxy) then automatically "
                           "retry; expect eventual 200", "expected": {"status_code": 200}}
    assert _card_detail(case).endswith(MISBEHAVING_SERVER_REASON)


def test_burst_with_retry_after_keeps_the_load_message():
    case = {"id": "TC-EDGE-21", "category": "edge",
            "title": "Burst of 100 requests; expect 429 with Retry-After",
            "expected": {"status_code": 429}}
    assert _card_detail(case).endswith(LOAD_TEST_REASON)


# --- 7 / 8 ------------------------------------------------------------------------------

def test_restored_bodies_use_the_live_layout(client):
    assert "actual_response_preview: restoredBody(r.actual_response)," in APP_JS
    page = client.get("/").text
    assert '<script src="/static/format.js?v=' in page
    assert page.index("/static/format.js") < page.index("/static/app.js")


def test_grounding_badge_text_and_grey_beside_needs_review():
    assert "${grounded ? 'based on real reply' : '⚠ unverified'}" in APP_JS
    assert "✓ verified" not in APP_JS
    assert "grounded.classList.toggle('ground-muted', outcome === 'needs_review');" in APP_JS
    assert ".ground-badge.ground-muted {\n    color: var(--text-secondary);\n    background: var(--neutral-subtle);" in STYLE


# --- 9 ---------------------------------------------------------------------------------

QUERY_RULE = ("For every object in the array, the userId value must equal the userId supplied in "
              "the query string.")
QUERY_URL = "https://jsonplaceholder.typicode.com/posts?userId=1"


def test_coverage_messages():
    assert check("Response must include an ETag header", headers={"ETag": '"abc"'}) == (
        True, "header 'ETag' present", True)
    assert check("Successful response must include an ETag header for caching") == (
        False, "header 'ETag' MISSING", True)
    assert check(QUERY_RULE, POSTS, card=False, url=QUERY_URL) == (
        True, "all 2 items: field 'userId' equals the query value '1'", True)
    other = copy.deepcopy(POSTS)
    other[1]["userId"] = 2
    assert check(QUERY_RULE, other, card=False, url=QUERY_URL) == (
        False, "item 1: field 'userId' is 2, query value is '1'", True)
    assert check("args.age must be a numeric string when present", {"args": {"age": "30"}},
                 card=False) == (True, "field 'args.age' is a numeric string", True)


def test_query_rule_uses_the_url_that_was_really_sent():
    case = {"id": "TC-POS-02", "category": "positive", "title": "Posts of user 1",
            "request": {"method": "GET", "endpoint": QUERY_URL},
            "expected": {"status_code": 200, "validation_rules": [QUERY_RULE]}}
    with patch.object(test_executor, "safe_request", return_value=reply(POSTS)):
        result = execute_test_case(case, "https://jsonplaceholder.typicode.com/posts", "GET")
    assert result["outcome"] == "passed"
    rule = next(a for a in result["assertion_results"] if a["assertion"] == QUERY_RULE)
    assert rule["detail"] == "all 2 items: field 'userId' equals the query value '1'"

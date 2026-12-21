"""
Live test round 5 (verdict audit): what the rule corpus can't show.

- The whole rule must be understood: leftover words make a verdict Needs
  review, with "Checked … Not checked …" in the message.
- Unicode dashes, possessives, Retry-After as a number, echoed headers.
- Unmet test conditions (made-up ETag, short "long" input) and load cards.
- execute-single takes base64 bodies; one Generate makes one session.
- Number limits in the pytest and Postman exports.
"""
import ast
import base64
import json
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from fastapi.testclient import TestClient

from core import test_executor
from core.assertion_rules import normalize_rule, status_code_rule
from core.test_executor import _run_assertion_rule, execute_test_case
from exports.postman_generator import generate_postman_collection
from exports.python_test_generator import generate_pytest_script
from web.app import app

USER = {"id": 1, "name": "Leanne Graham", "username": "Bret", "email": "Sincere@april.biz"}
GEO = {"address": {"geo": {"lat": "-37.3159", "lng": "81.1496"}}}


def check(rule, body, status=200, card=True, headers=None):
    return _run_assertion_rule(rule, body, status, headers or {}, assertion_card=card)


def reply(body, status=200, headers=None):
    r = MagicMock()
    r.status_code = status
    r.headers = headers or {"Content-Type": "application/json"}
    r.text = json.dumps(body)
    r.json.return_value = body
    return r


def run_card(case, body=USER, status=200, **kwargs):
    with patch.object(test_executor, "safe_request", return_value=reply(body, status)):
        return execute_test_case(case, "https://api.example.com/users/1", "GET", **kwargs)


# --- A: the whole rule ------------------------------------------------------------

def test_unicode_dashes_and_spaces_are_normalized():
    text = "non‑empty – top‐level value −1"
    assert normalize_rule(text) == "non-empty - top-level value -1"
    assert normalize_rule("each item’s 'userId'") == "each item 'userId'"


def test_leftover_words_make_it_needs_review_with_the_message():
    ok, detail, verifiable = check(
        "nested address.geo.lat and .lng are parsable as decimal strings", GEO)
    assert (ok, verifiable) == (False, False)
    assert detail == (
        "Checked: field 'address.geo.lat' present, type string OK. "
        "Not checked: \".lng are parsable as decimal\". So this rule needs a manual look.")

    ok, detail, verifiable = check(
        "GET /users/{id} must return 200 for any existing numeric ID within 1-10 range", USER)
    assert (ok, verifiable) == (False, False)
    assert detail == (
        "Checked: Expected HTTP 200, got 200. Not checked: "
        "\"any existing numeric ID within 1-10 range\". So this rule needs a manual look.")


def test_a_needs_review_is_never_turned_into_a_verdict():
    # Leftover words only ever downgrade.
    ok, _, verifiable = check("When 429 is returned, 'Retry-After' must be present", USER)
    assert (ok, verifiable) == (False, False)


def test_control_characters_are_checked():
    rule = "args.name must be a non‑empty UTF‑8 string without control characters"
    assert check(rule, {"args": {"name": "alice"}}) == (
        True, "field 'args.name' present, not empty, no control characters, type string OK", True)
    assert check(rule, {"args": {"name": "a\x01b"}}) == (
        False, "field 'args.name' has a control character", True)


# --- B ----------------------------------------------------------------------------

def test_contains_only_messages():
    rule = "response.args contains only name and age"
    assert check(rule, {"args": {"age": "45", "debug": "1", "name": "Bob"}}) == (
        False, "field 'response.args' has extra keys: debug", True)
    assert check(rule, {"args": {"name": "Bob"}}) == (
        False, "field 'response.args' is missing keys: age", True)


def test_4xx_5xx_classes_are_status_cases():
    parsed = status_code_rule("must return 200 for valid requests and 4xx/5xx for invalid inputs")
    assert parsed["codes"] == [200, "4xx", "5xx"]
    assert parsed["multi_case"] is True


def test_echoed_and_reply_headers_say_which_was_used():
    rule = "response.headers contain Accept header value"
    assert check(rule, {"headers": {"Accept": "*/*"}})[1] == (
        "header 'Accept' present in the echoed request headers in the body")
    assert check(rule, {"id": 1}, headers={"Accept": "application/json"})[1] == (
        "header 'Accept' present in the reply headers")


def test_retry_after_value_is_never_shown():
    ok, detail, verifiable = check("'Retry-After' header must be at least 1", {},
                                   headers={"Retry-After": "0"})
    assert (ok, verifiable) == (False, True)
    assert detail == "header 'Retry-After' value isn't at least 1"


# --- D1 / D2: cards -----------------------------------------------------------------

@pytest.mark.parametrize("title,codes", [
    ("Concurrent duplicate GET requests from 20 threads", 200),
    ("Burst rate-limit test", [200, 429]),
])
def test_load_cards_whatever_the_codes(title, codes):
    run = run_card({"id": "TC-EDGE-01", "category": "edge", "title": title,
                    "expected": {"status_code": codes}})
    assert run["outcome"] == "needs_review"
    assert run["actual_status"] == 200
    assert any("load tool" in (a.get("detail") or "") for a in run["assertion_results"])


def test_ordinary_card_is_unchanged():
    run = run_card({"id": "TC-POS-01", "category": "positive", "title": "Get user by ID",
                    "expected": {"status_code": 200}})
    assert run["outcome"] == "passed"


def etag_case(sent):
    return {"id": "TC-EDGE-02", "category": "edge", "title": "Conditional GET",
            "request": {"method": "GET", "headers": {"If-None-Match": sent}},
            "expected": {"status_code": 304}}


def test_made_up_etag_is_not_judged():
    run = run_card(etag_case('"abc123"'), sample_etag='"real-etag"')
    assert run["outcome"] == "needs_review"
    status = next(a for a in run["assertion_results"] if a["assertion"].startswith("Status"))
    assert status["detail"].endswith(
        "This test sends a made-up ETag, so a 304 was never possible. "
        "Fetch the real ETag first to check caching.")


def test_real_etag_is_judged():
    run = run_card(etag_case('"real-etag"'), body={}, status=304, sample_etag='"real-etag"')
    assert run["outcome"] == "passed"
    run = run_card(etag_case('"real-etag"'), sample_etag='"real-etag"')
    assert run["outcome"] == "failed"


def test_really_long_url_is_judged():
    case = {"id": "TC-NEG-03", "category": "negative", "title": "URI too long",
            "request": {"method": "GET", "endpoint": "https://api.example.com/x?q=" + "a" * 2100},
            "expected": {"status_code": 414}}
    run = run_card(case, body={}, status=414)
    assert run["outcome"] == "passed"
    case["request"]["endpoint"] = "https://api.example.com/x?q=aaa"
    run = run_card(case, body={}, status=200)
    assert run["outcome"] == "needs_review"
    status = next(a for a in run["assertion_results"] if a["assertion"].startswith("Status"))
    assert status["detail"].endswith(
        "The input this test sends isn't actually long, so the limit was never reached.")


# --- D3 / D4: routes ------------------------------------------------------------------

@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "h.db"))
    app.state.limiter._limiter.storage.reset()
    with TestClient(app) as c:
        yield c


def test_execute_single_takes_raw_or_base64(client):
    payload = {"endpoint": "https://api.example.com/users/1", "method": "GET",
               "test_case": {"id": "TC-NEG-04", "category": "negative",
                             "title": "SQL injection", "request": {
                                 "method": "GET", "endpoint": "https://api.example.com/users/1' OR '1'='1"},
                             "expected": {"status_code": 404}}}
    encoded = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    with patch("web.routes.execute.validate_public_url"), \
            patch.object(test_executor, "safe_request", return_value=reply({}, 404)):
        raw = client.post("/api/execute-single", json=payload)
        wrapped = client.post("/api/execute-single", json={"data_b64": encoded})
    assert raw.status_code == wrapped.status_code == 200
    assert raw.json()["outcome"] == wrapped.json()["outcome"] == "passed"
    with patch("web.routes.execute.validate_public_url"):
        bad = client.post("/api/execute-single", json={"data_b64": "%%%"})
    assert bad.status_code == 422

    app_js = (PROJECT_ROOT / "web" / "static" / "app.js").read_text()
    single = app_js[app_js.index("fetch('/api/execute-single'"):]
    assert "body: encodeExportBody({" in single[:400]
    assert "sample_etag: (lastResult && lastResult.sample_etag) || null," in single[:900]


def generated():
    return {"positive_test_cases": [{"id": "TC-POS-01", "title": "Get",
                                     "expected": {"status_code": 200}}],
            "negative_test_cases": [], "edge_cases": [], "assertions": []}


def test_same_request_id_makes_one_session(client, caplog):
    headers = {"X-Apitrek-Request-Id": "5b0c8f4e-0000-4000-8000-000000000001"}
    body = {"endpoint": "https://api.example.com/users/1", "method": "GET"}
    # A retry carries the browser's cookie like the first try did.
    client.get("/api/history/sessions")
    with patch("web.routes.generate.generate_test_cases", return_value=generated()) as gen, \
            caplog.at_level(logging.WARNING, logger="web.routes.generate"):
        first = client.post("/generate-tests", json=body, headers=headers)
        second = client.post("/generate-tests", json=body, headers=headers)
        third = client.post("/generate-tests", json=body,
                            headers={"X-Apitrek-Request-Id": "another-id"})
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert gen.call_count == 2          # the repeat didn't generate again
    assert third.json()["_session_id"] != first.json()["_session_id"]
    sessions = client.get("/api/history/sessions").json()["sessions"]
    assert len(sessions) == 2
    assert "duplicate generate request ignored" in caplog.text

    app_js = (PROJECT_ROOT / "web" / "static" / "app.js").read_text()
    assert "'X-Apitrek-Request-Id': newRequestId()" in app_js


def test_sample_etag_comes_back_from_generate(client):
    fetched = {"status": 200, "body": USER, "etag": '"v1"'}
    with patch("web.routes.generate.fetch_with_status", return_value=fetched), \
            patch("web.routes.generate.generate_test_cases", return_value=generated()):
        r = client.post("/generate-tests", json={
            "endpoint": "https://api.example.com/users/1", "method": "GET", "auto_fetch": True})
    assert r.status_code == 200, r.text
    assert r.json()["sample_etag"] == '"v1"'


# --- D5: exports --------------------------------------------------------------------

def test_number_limits_in_exports():
    data = {
        "positive_test_cases": [], "negative_test_cases": [], "edge_cases": [],
        "sample_response": {"id": 1, "price": 12.5, "rating": 3},
        "assertions": [
            {"rule": "'id' must be at least 1", "category": "data", "severity": "high"},
            {"rule": "'price' must be greater than 0", "category": "data", "severity": "high"},
            {"rule": "'rating' must be between 1 and 5", "category": "data", "severity": "high"},
            {"rule": "When 429 is returned, 'id' must be at least 1", "category": "data",
             "severity": "high"},
        ],
    }
    script = generate_pytest_script("https://api.example.com/users/1", "GET", data)
    ast.parse(script)
    assert 'if isinstance(data["id"], bool) or not isinstance(data["id"], (int, float)):' in script
    assert 'assert data["id"] >= 1' in script
    assert 'assert data["price"] > 0' in script
    assert 'assert 1 <= data["rating"] <= 5' in script
    # Round 6: a status condition is checked at run time, as in the app.
    assert "if not _status_in(response.status_code, [429]):" in script
    assert "pytest.skip('Only applies when the reply is 429.')" in script

    collection = json.loads(generate_postman_collection(
        "https://api.example.com/users/1", "GET", data))
    text = "\n".join("\n".join(item["event"][0]["script"]["exec"]) for item in collection["item"])
    assert '"number": {"op": ">=", "n": 1.0' in text
    assert '"number": {"op": ">", "n": 0.0' in text
    assert '"number": {"op": "between", "low": 1.0, "high": 5.0' in text

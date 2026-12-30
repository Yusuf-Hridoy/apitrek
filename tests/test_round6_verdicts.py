"""
Live test round 6: what the rule corpus can't show, and export parity.

- A card whose own login header Apitrek drops is Needs review, and a skip in
  the exports.
- "matches request URL", misbehaving-server cards, each-item type lists,
  hyphens and smart quotes everywhere, "<name> field equals 'V'", conditions
  left over.
- The exports read every rule the way the live checker does: for every
  corpus rule the app passes or fails, the pytest translation is a real
  check that gives the same verdict on the same reply (and Postman too).
"""
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qsl, urlsplit

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core import test_executor
from core.generator import explain_grounding
from core.test_executor import _run_assertion_rule, execute_test_case
from exports.postman_generator import generate_postman_collection
from exports.python_test_generator import generate_pytest_script
from exports.rule_translator import JS_EVALUATOR, PY_HELPERS, plan_rule, pytest_lines

CORPUS = json.loads((PROJECT_ROOT / "tests" / "fixtures" / "rule_corpus.json").read_text())
USER = {"id": 5, "name": "Chelsey Dietrich", "username": "Kamren",
        "email": "Lucio_Hettinger@annie.ca"}
URL = "https://jsonplaceholder.typicode.com/users/5"
OWN_LOGIN = ("This test needs its own login header, and Apitrek doesn't send made-up tokens. "
             "Add a real token in Request Headers to run it.")
MOCK = ("This test needs the server to misbehave (for example, send broken JSON), which one "
        "normal request can't cause. Check it with a mock server.")
LOAD = ("This test needs many requests or a slow reply, and Apitrek sends one request "
        "per test. Check it with a load tool.")


def reply(body, status=200, headers=None):
    r = MagicMock()
    r.status_code = status
    r.headers = headers or {"Content-Type": "application/json"}
    r.text = json.dumps(body)
    r.json.return_value = body
    return r


def run_card(case, body=USER, status=200, headers=None):
    with patch.object(test_executor, "safe_request", return_value=reply(body, status)) as sent:
        result = execute_test_case(case, URL, "GET", headers=headers)
    return result, sent


def status_detail(result):
    return next(a["detail"] for a in result["assertion_results"]
                if a.get("kind") != "info" and a["assertion"] != "Nothing to check")


# --- 1. a card's own login header -------------------------------------------------

BEARER_CARD = {"id": "TC-POS-03", "category": "positive",
               "title": "Send a Bearer token on a public endpoint",
               "request": {"method": "GET", "headers": {"Authorization": "Bearer abc"}},
               "expected": {"status_code": 200}}


def test_made_up_token_card_is_needs_review_and_keeps_the_reply():
    result, sent = run_card(BEARER_CARD)
    assert result["outcome"] == "needs_review"
    assert result["actual_status"] == 200
    assert status_detail(result) == f"Expected HTTP 200, got 200 · {OWN_LOGIN}"
    assert "Authorization" not in sent.call_args.kwargs["headers"]


def test_real_token_runs_normally():
    result, sent = run_card(BEARER_CARD, headers={"Authorization": "Bearer real-user-token"})
    # Round 12: a token title with only its status checked is Needs review;
    # the request itself still runs with the real token.
    assert result["outcome"] == "needs_review"
    assert result["actual_status"] == 200
    assert sent.call_args.kwargs["headers"]["Authorization"] == "Bearer real-user-token"


def test_login_negative_card_is_unchanged():
    case = {"id": "TC-NEG-01", "category": "negative", "title": "Missing token must return 401",
            "request": {"method": "GET", "headers": {"Authorization": "Bearer expired"}},
            "expected": {"status_code": 401}}
    result, sent = run_card(case, {"error": "unauthorized"}, 401)
    assert result["outcome"] == "passed"
    # Round 9: the fixed test value, never the AI's made-up one.
    assert sent.call_args.kwargs["headers"]["Authorization"] == "apitrek-invalid-test-token"


def test_made_up_token_card_exports_as_a_skip():
    data = {"positive_test_cases": [BEARER_CARD], "negative_test_cases": [], "edge_cases": [],
            "assertions": []}
    script = generate_pytest_script(URL, "GET", data)
    ast.parse(script)
    assert f"@pytest.mark.skip(reason={OWN_LOGIN!r})" in script
    assert "Bearer abc" not in script
    collection = json.loads(generate_postman_collection(URL, "GET", data))
    exec_lines = collection["item"][0]["event"][0]["script"]["exec"]
    assert exec_lines == [f'pm.test.skip({json.dumps("[NOT CHECKED] Send a Bearer token on a public endpoint — " + OWN_LOGIN)}, function () {{}});']


# --- 2. the request URL -----------------------------------------------------------

def test_request_url_messages():
    rule = "url field matches request URL"
    sent = "https://httpbin.org/get?name=alice&age=30"
    assert _run_assertion_rule(rule, {"url": "https://httpbin.org/get?age=30&name=alice"}, 200, {},
                               request_url=sent) == (True, "field 'url' matches the request URL", True)
    assert _run_assertion_rule(rule, {"url": "https://httpbin.org/get"}, 200, {},
                               request_url=sent) == (False, "field 'url' doesn't match the request URL", True)
    assert _run_assertion_rule(rule, {"url": sent}, 200, {})[2] is False


# --- 3. misbehaving server ----------------------------------------------------------

@pytest.mark.parametrize("code", [500, 502])
def test_malformed_response_cards_need_a_mock_server(code):
    case = {"id": "TC-EDGE-05", "category": "edge", "title": "Malformed JSON response handling",
            "request": {"method": "GET", "endpoint": URL + "?postId=malformed"},
            "expected": {"status_code": code}}
    result, _ = run_card(case, [])
    assert result["outcome"] == "needs_review"
    assert status_detail(result) == f"Expected HTTP {code}, got 200 · {MOCK}"


def test_not_found_card_is_unchanged():
    result, _ = run_card({"id": "TC-NEG-07", "category": "negative", "title": "Not found",
                          "expected": {"status_code": 404}}, {}, 404)
    assert result["outcome"] == "passed"


def test_timeout_card_without_status_gets_the_load_message():
    result, _ = run_card({"id": "TC-EDGE-03", "category": "edge", "title": "Client timeout",
                          "expected": {"status_code": "client_timeout"}})
    assert result["outcome"] == "needs_review"
    assert any(a.get("detail") == LOAD for a in result["assertion_results"])


# --- 4. each-item type lists --------------------------------------------------------

COMMENTS = [{"postId": 1, "id": 1, "name": "id labore", "email": "Eliseo@gardner.biz", "body": "x"},
            {"postId": 1, "id": 2, "name": "quo vero", "email": "Jayne_Kuhic@sydney.com", "body": "y"}]


def test_type_list_messages():
    rule = "each item contains integer postId, integer id, string name, string email, string body"
    assert _run_assertion_rule(rule, COMMENTS, 200, {}, assertion_card=True) == (
        True, "all 2 items: postId integer, id integer, name string, email string, body string", True)
    bad = [COMMENTS[0], {**COMMENTS[1], "id": "3"}]
    assert _run_assertion_rule(rule, bad, 200, {}, assertion_card=True) == (
        False, "item 1: id is str, expected integer", True)


# --- 6 / 7. normalizing and parsing -------------------------------------------------

def test_hyphens_and_asides_are_normalized_for_grounding_and_exports():
    rule = "Content‑Type response header must be 'application/json; charset=utf-8'"
    assert plan_rule(rule, True)["parts"][0] == {
        "kind": "content_type", "media": "application/json; charset=utf-8"}
    evidence = explain_grounding("‘id’ must be an integer (e.g., Authorization)", {"id": 1})
    assert (evidence["grounded"], evidence["path"]) == (True, "id")
    evidence = explain_grounding("Auth header must be sent (e.g., Authorization)", {"id": 1})
    assert evidence["path"] != "e.g"


def test_named_field_equals_value():
    assert _run_assertion_rule("method field equals 'GET'", {"method": "GET"}, 200, {}) == (
        True, "field 'method' value matches", True)


def test_condition_left_over_reads_as_a_condition():
    ok, detail, verifiable = _run_assertion_rule("Must return 429 once threshold exceeded", USER, 200, {})
    assert (ok, verifiable) == (False, False)
    assert detail == ("Only applies once threshold exceeded. Apitrek can't tell if this run met "
                      "that, so it wasn't checked.")


# --- 8. exports match the live checker ----------------------------------------------

def test_v1_like_export():
    data = {"positive_test_cases": [], "negative_test_cases": [], "edge_cases": [],
            "sample_response": USER,
            "assertions": [{"rule": r, "category": "data", "severity": "high"} for r in [
                "Successful GET must return HTTP 200",
                "Response must contain keys: id, name, username, email",
                "id field equals 5",
                "Server should not return 429 unless more than 100 requests are made "
                "within a 10-second window.",
            ]]}
    script = generate_pytest_script(URL, "GET", data)
    ast.parse(script)
    tests = script.split("\ndef test_assertion_")
    assert "    assert _status_in(response.status_code, [200])" in tests[1]
    assert "    assert set(['id', 'name', 'username', 'email']) <= set(obj)" in tests[2]
    assert '    assert data["id"] == 5' in tests[3]
    assert ("@pytest.mark.skip(reason=\"Doesn't apply once more than 100 requests are made within "
            "a 10-second window. Apitrek can't tell if this run met that, so it wasn't "
            "checked.\")") in tests[3]
    assert "pytest.mark.skip" not in tests[1] + tests[2]
    json.loads(generate_postman_collection(URL, "GET", data))


def test_card_rules_are_exported_too():
    case = {"id": "TC-POS-01", "title": "Get user", "request": {"method": "GET"},
            "expected": {"status_code": 200, "validation_rules": [
                "id field equals 5", "When 429 is returned, 'Retry-After' must be present"]}}
    script = generate_pytest_script(URL, "GET", {"positive_test_cases": [case],
                                                 "sample_response": USER})
    ast.parse(script)
    assert '        assert data["id"] == 5' in script
    assert "    _optional(rule_1)" in script


class _Reply:
    def __init__(self, entry):
        self.status_code = entry["status"]
        self.headers = entry["headers"]
        self._body = entry["body"]
        self.text = json.dumps(entry["body"])

    def json(self):
        return self._body


def _live(entry):
    ok, _detail, verifiable = _run_assertion_rule(
        entry["rule"], entry["body"], entry["status"], entry["headers"],
        assertion_card=entry["is_assertion_card"], request_url=entry.get("request_url"))
    return "not_verifiable" if not verifiable else ("pass" if ok else "fail")


RULE_ENTRIES = [e for e in CORPUS if "rule" in e]


def _reply_of(entry):
    """The corpus reply, so the safety guards run as in the app (round 9)."""
    return {"body": entry["body"], "status": entry["status"], "headers": entry["headers"]}


@pytest.mark.parametrize("entry", RULE_ENTRIES, ids=[f"{i:03d}" for i in range(len(RULE_ENTRIES))])
def test_pytest_export_parity(entry):
    """Every corpus rule the app passes or fails is a real pytest check, and
    every translation gives the app's verdict on the same reply."""
    live = _live(entry)
    plan = plan_rule(entry["rule"], entry["is_assertion_card"], entry.get("request_url"),
                     reply=_reply_of(entry))
    if live != "not_verifiable":
        assert "skip" not in plan, plan
    if "skip" in plan:
        got = "not_verifiable"
    else:
        namespace = {"json": json, "re": re, "pytest": pytest, "parse_qsl": parse_qsl,
                     "urlsplit": urlsplit}
        exec(PY_HELPERS, namespace)
        body = "\n".join(pytest_lines(plan, sample=entry["body"]))
        exec("def check(response):\n    data = _json(response)\n" + body + "\n    return None\n",
             namespace)
        try:
            namespace["check"](_Reply(entry))
            got = "pass"
        except AssertionError:
            got = "fail"
        except pytest.skip.Exception:
            got = "not_verifiable"
    assert got == live, body if "skip" not in plan else plan


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_postman_export_parity():
    """The Postman evaluator gives the app's verdict on every corpus rule."""
    cases = []
    for entry in RULE_ENTRIES:
        cases.append({"rule": entry["rule"], "live": _live(entry),
                      "plan": plan_rule(entry["rule"], entry["is_assertion_card"],
                                        entry.get("request_url"), reply=_reply_of(entry)),
                      "status": entry["status"], "headers": entry["headers"],
                      "body": entry["body"]})
    script = "var EVALUATOR = " + json.dumps(JS_EVALUATOR) + ";\nvar CASES = " + json.dumps(cases) + ";\n" + r"""
var wrong = [];
CASES.forEach(function (c) {
  var got = "not_verifiable";
  if (!c.plan.skip) {
    var pm = {response: {code: c.status, json: function () { return c.body; },
      text: function () { return JSON.stringify(c.body); },
      headers: {each: function (f) { Object.keys(c.headers).forEach(function (k) { f({key: k, value: c.headers[k]}); }); }}}};
    var apitrek; eval(EVALUATOR);
    var r = apitrek(c.plan);
    got = r.fail ? "fail" : r.skip ? "not_verifiable" : "pass";
  }
  if (got !== c.live) { wrong.push(c.rule + " (app " + c.live + ", Postman " + got + ")"); }
});
console.log(JSON.stringify(wrong));
"""
    # From a file: the script is too long for a command-line argument on Linux.
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
        f.write(script)
        path = f.name
    try:
        out = subprocess.run(["node", path], capture_output=True, text=True, timeout=60)
    finally:
        os.unlink(path)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == []

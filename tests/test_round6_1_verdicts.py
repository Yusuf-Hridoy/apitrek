"""
Round 6.1: ordinary cards are judged again, and two messages.

- "Server returns …" and "Mock data" are ordinary titles. A card expecting
  only 5xx is sent and judged on the reply: a 5xx reply is judged as usual,
  a healthy reply is Needs review, never a failure. The exports match.
- "Expected 429 …" is a status rule; "after/once …" is a condition.
- Card parity: every corpus card exports to a pytest test and a Postman item
  with the app's outcome on the same reply.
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
from core.test_executor import (MISBEHAVING_SERVER_REASON, STATUS_ONLY_NOTE, _run_assertion_rule,
                                execute_test_case)
from exports.postman_generator import generate_postman_collection
from exports.python_test_generator import generate_pytest_script

CORPUS = json.loads((PROJECT_ROOT / "tests" / "fixtures" / "rule_corpus.json").read_text())
URL = "https://api.example.com/users/1"


def reply(status, body=None, headers=None):
    r = MagicMock()
    r.status_code = status
    r.headers = headers or {}
    body = body if body is not None else ({"error": "x"} if status >= 400 else {"id": 5})
    r.text = json.dumps(body)
    r.json.return_value = body
    return r


def run(title, code, status, category="negative"):
    case = {"id": "TC-1", "category": category, "title": title, "expected": {"status_code": code}}
    with patch.object(test_executor, "safe_request", return_value=reply(status)):
        return execute_test_case(case, URL, "GET")


def status_detail(result):
    return next(a["detail"] for a in result["assertion_results"] if a.get("kind") != "info")


# --- Fix 1: the 8 rows ----------------------------------------------------------------

@pytest.mark.parametrize("title,code,status,category,outcome,detail", [
    # Round 11.1: a status-only PASS says so.
    ("Server returns 404 for an unknown user", 404, 404, "negative", "passed",
     f"Expected HTTP 404, got 404 · {STATUS_ONLY_NOTE}"),
    ("Server returns 400 for a non-numeric id", 400, 400, "negative", "passed",
     f"Expected HTTP 400, got 400 · {STATUS_ONLY_NOTE}"),
    # Round 11: not a mock server, but "data" is reply content: a
    # status-only PASS isn't proof of it.
    ("Mock data: user with id 5", 200, 200, "positive", "needs_review",
     "Expected HTTP 200, got 200 · This test is about what the reply contains, but only the "
     "status was checked. Check the reply yourself, or add a rule for it."),
    ("Internal error", 500, 500, "negative", "passed", f"Expected HTTP 500, got 500 · {STATUS_ONLY_NOTE}"),
    ("Internal error", 500, 200, "negative", "needs_review",
     f"Expected HTTP 500, got 200 · {MISBEHAVING_SERVER_REASON}"),
    ("Malformed JSON response handling", 500, 200, "edge", "needs_review",
     f"Expected HTTP 500, got 200 · {MISBEHAVING_SERVER_REASON}"),
    ("Upstream failure returns 502", 502, 200, "edge", "needs_review",
     f"Expected HTTP 502, got 200 · {MISBEHAVING_SERVER_REASON}"),
    ("Server returns 404 for an unknown user", 404, 200, "negative", "failed",
     "Expected HTTP 404, got 200"),
])
def test_cards(title, code, status, category, outcome, detail):
    result = run(title, code, status, category)
    assert result["outcome"] == outcome
    assert status_detail(result) == detail


def test_load_cards_keep_the_load_message():
    result = run("Client timeout simulation", 504, 200, "edge")
    assert "load tool" in status_detail(result)


def test_ordinary_title_exports_as_a_normal_test():
    data = {"negative_test_cases": [{"id": "TC-NEG-11", "title": "Server returns 404 for an unknown user",
                                     "expected": {"status_code": 404}}]}
    script = generate_pytest_script(URL, "GET", data)
    ast.parse(script)
    body = script.split("def test_negative_server_returns_404_for_an_unknown_user():")[1]
    assert "pytest.skip" not in body and "@pytest.mark.skip" not in script
    assert "    assert response.status_code == 404" in body
    item = json.loads(generate_postman_collection(URL, "GET", data))["item"][0]
    assert item["event"][0]["script"]["exec"][:2] == [
        'pm.test("Status code is 404 (status only)", function () {', "    pm.response.to.have.status(404);"]


def test_only_5xx_card_exports_with_the_guard():
    data = {"negative_test_cases": [{"id": "TC-NEG-14", "title": "Internal error",
                                     "expected": {"status_code": 500}}]}
    script = generate_pytest_script(URL, "GET", data)
    ast.parse(script)
    body = script.split("def test_negative_internal_error():")[1].splitlines()
    assert body[3:7] == [
        "    if response.status_code < 500:",
        f"        pytest.skip({MISBEHAVING_SERVER_REASON!r})",
        "    # Only the status code is checked here.",
        "    assert response.status_code == 500",
    ]
    exec_lines = json.loads(generate_postman_collection(URL, "GET", data))["item"][0]["event"][0]["script"]["exec"]
    assert exec_lines[0] == "if (pm.response.code < 500) {"
    assert MISBEHAVING_SERVER_REASON in exec_lines[1] and exec_lines[1].lstrip().startswith("pm.test.skip(")
    assert "pm.response.to.have.status(500);" in "\n".join(exec_lines[2:])


# --- Fix 2: messages --------------------------------------------------------------------

def test_expected_status_on_an_assertion_card():
    assert _run_assertion_rule("Expected 429 once threshold exceeded", {"id": 1}, 200, {},
                               assertion_card=True) == (
        False, "This rule is about a request the normal run didn't send (it expects 429). "
               "Run a test that sends that request to check it.", False)
    assert _run_assertion_rule("Expected 200", {"id": 1}, 200, {}, assertion_card=True) == (
        True, "Expected HTTP 200, got 200", True)


@pytest.mark.parametrize("rule,clause", [
    ("Must return 429 after 100 requests", "after 100 requests"),
    ("Must return 429 once the limit is reached", "once the limit is reached"),
    ("Must return 200 after login", "after login"),
])
def test_after_and_once_are_conditions(rule, clause):
    assert _run_assertion_rule(rule, {"id": 1}, 200, {}, assertion_card=False) == (
        False, f"Only applies {clause}. Apitrek can't tell if this run met that, so it wasn't "
               "checked.", False)


# --- card parity: exports give the app's outcome ---------------------------------------

CARD_ENTRIES = [e for e in CORPUS if "case" in e]
OUTCOME = {"passed": "pass", "failed": "fail", "needs_review": "not_verifiable"}


def _live(entry):
    with patch.object(test_executor, "safe_request",
                      return_value=reply(entry["status"], entry["body"], entry["headers"])):
        result = execute_test_case(entry["case"], entry.get("request_url", URL), "GET")
    return OUTCOME[result["outcome"]]


def _test_data(entry):
    case = entry["case"]
    if case.get("rule"):
        return {"assertions": [case]}
    section = {"positive": "positive_test_cases", "negative": "negative_test_cases"}.get(
        case.get("category"), "edge_cases")
    return {section: [case]}


class _Reply:
    def __init__(self, entry):
        self.status_code = entry["status"]
        self.headers = entry["headers"]
        self._body = entry["body"]
        self.text = json.dumps(entry["body"])

    def json(self):
        return self._body


@pytest.mark.parametrize("entry", CARD_ENTRIES, ids=[f"{i:02d}" for i in range(len(CARD_ENTRIES))])
def test_pytest_card_parity(entry):
    script = generate_pytest_script(entry.get("request_url", URL), "GET", _test_data(entry))
    namespace = {"__name__": "exported"}
    exec(compile(script, "exported.py", "exec"), namespace)
    namespace["_make_request"] = lambda *a, **k: _Reply(entry)
    test = next(v for k, v in namespace.items() if k.startswith("test_"))
    if any(m.name == "skip" for m in getattr(test, "pytestmark", [])):
        got = "not_verifiable"
    else:
        try:
            test()
            got = "pass"
        except AssertionError:
            got = "fail"
        except pytest.skip.Exception:
            got = "not_verifiable"
    assert got == _live(entry), script


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_postman_card_parity():
    cases = []
    for entry in CARD_ENTRIES:
        collection = json.loads(generate_postman_collection(
            entry.get("request_url", URL), "GET", _test_data(entry)))
        cases.append({"title": entry["case"].get("title") or entry["case"].get("rule"),
                      "live": _live(entry), "exec": collection["item"][0]["event"][0]["script"]["exec"],
                      "status": entry["status"], "headers": entry["headers"], "body": entry["body"]})
    script = "var CASES = " + json.dumps(cases) + ";\n" + r"""
function run(c) {
  var results = [];
  function expect(v) {
    var a = {
      equal: function (x) { if (v !== x) { throw new Error("not equal"); } },
      oneOf: function (xs) { if (xs.indexOf(v) < 0) { throw new Error("not one of"); } },
      below: function (n) { if (!(v < n)) { throw new Error("not below"); } }
    };
    a.be = a;
    return {to: a};
  }
  var pm = {
    response: {code: c.status, json: function () { return c.body; },
      text: function () { return JSON.stringify(c.body); },
      to: {have: {status: function (s) { if (c.status !== s) { throw new Error("status"); } }}},
      headers: {each: function (f) { Object.keys(c.headers).forEach(function (k) { f({key: k, value: c.headers[k]}); }); }}},
    expect: expect,
    test: function (name, fn) { try { fn(); results.push("pass"); } catch (e) { results.push("fail"); } }
  };
  pm.test.skip = function () { results.push("skip"); };
  (new Function("pm", c.exec.join("\n")))(pm);
  if (results.indexOf("fail") >= 0) { return "fail"; }
  if (results.indexOf("pass") >= 0) { return "pass"; }
  return "not_verifiable";
}
var wrong = [];
CASES.forEach(function (c) {
  var got = run(c);
  if (got !== c.live) { wrong.push(c.title + " (app " + c.live + ", Postman " + got + ")"); }
});
console.log(JSON.stringify(wrong));
"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
        f.write(script)
        path = f.name
    try:
        out = subprocess.run(["node", path], capture_output=True, text=True, timeout=60)
    finally:
        os.unlink(path)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == []

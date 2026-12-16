"""
Agent Readiness, live test round 1:

- A probe with no reply is tried once more; a probe with any reply is not.
- A probe that still gets no reply marks the result incomplete, with a note
  in the result and the Markdown report.
- The report lists requests sent and the login state (header names only).
- Blocked local addresses get a plain message.
"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
import requests

from core import agent_readiness as ar
from core.url_guard import BlockedURLError, validate_public_url
from exports.agent_report_generator import generate_markdown_report

ENDPOINT = "https://api.example.com/users/1"


def resp(status=200, body="", ct="application/json"):
    r = MagicMock()
    r.status_code = status
    r.headers = {"Content-Type": ct}
    r.text = body if isinstance(body, str) else json.dumps(body)
    return r


class Fake:
    """Replies like a small JSON API; the wrong-path probe can fail N times."""

    def __init__(self, path_failures=0, path_status=None):
        self.path_failures = path_failures
        self.path_status = path_status
        self.calls = []

    def __call__(self, method, url, headers=None, json=None, data=None, timeout=None):
        self.calls.append(url)
        if ar.NOT_FOUND_SUFFIX in url:
            if self.path_failures:
                self.path_failures -= 1
                raise requests.exceptions.Timeout("timed out")
            if self.path_status:
                return resp(self.path_status, {"error": "boom"})
            return resp(404, {"type": "/errors/not-found", "title": "Not found", "status": 404})
        if url == ENDPOINT:
            return resp(200, {"id": 1})
        return resp(404, {"error": "not found"})


def run(fake, headers=None):
    with patch.object(ar, "validate_public_url"), patch.object(ar, "safe_request", side_effect=fake):
        return ar.run_agent_check(ENDPOINT, "GET", headers=headers)


def path_calls(fake):
    return [u for u in fake.calls if ar.NOT_FOUND_SUFFIX in u]


def test_timeout_once_then_reply_is_graded_normally():
    baseline = run(Fake())
    fake = Fake(path_failures=1)
    result = run(fake)
    assert len(path_calls(fake)) == 2
    assert result["requests_sent"] == baseline["requests_sent"] + 1 == len(fake.calls)
    assert result["score"] == baseline["score"]
    assert result["groups"] == baseline["groups"]
    assert "incomplete" not in result


def test_timeout_twice_marks_incomplete():
    baseline = run(Fake())
    fake = Fake(path_failures=2)
    result = run(fake)
    assert len(path_calls(fake)) == 2  # one retry, never more
    assert result["requests_sent"] == len(fake.calls)
    assert result["incomplete"] is True
    assert result["missing_probes"] == 1
    n = result["unchecked_checks"]
    assert n >= 1
    assert result["counts"]["not_checked"] - baseline["counts"]["not_checked"] == n
    note = (f"Some requests got no reply, so {n} checks couldn't run. "
            "The score may be too high. Run the check again.")
    assert result["incomplete_note"] == note
    assert note in generate_markdown_report(result, ENDPOINT)


def test_reply_with_500_is_not_retried():
    fake = Fake(path_status=500)
    result = run(fake)
    assert len(path_calls(fake)) == 1
    assert "incomplete" not in result


def test_other_errors_are_not_retried():
    calls = []

    def blocked(method, url, **kw):
        calls.append(url)
        raise BlockedURLError("redirect to a private address")

    with patch.object(ar, "validate_public_url"), patch.object(ar, "safe_request", side_effect=blocked):
        result = ar.run_agent_check(ENDPOINT, "GET")
    assert result["requests_sent"] == len(calls)
    assert len(set(calls)) == len(calls)


def test_complete_run_has_no_note_in_report():
    result = run(Fake())
    md = generate_markdown_report(result, ENDPOINT)
    assert "Some requests got no reply" not in md


def test_report_lists_requests_and_login_without_values():
    result = run(Fake(), headers={"Authorization": "Bearer TOP-SECRET-77"})
    md = generate_markdown_report(result, ENDPOINT)
    lines = md.splitlines()
    score_i = next(i for i, l in enumerate(lines) if "Score:" in l)
    assert lines[score_i + 1] == f"Requests sent: {result['requests_sent']}"
    assert lines[score_i + 2].startswith("Login: your login works (Authorization")
    assert "TOP-SECRET-77" not in md


@pytest.mark.parametrize("state,status,expected", [
    ("rejected", 403, "Login: your token was rejected (403)"),
    ("public", 200, "Login: no login needed"),
    ("required", 401, "Login: this endpoint needs a login (401)"),
    ("unknown", None, "Login: couldn't check login (no response)"),
])
def test_report_login_line(state, status, expected):
    result = {"score": 50, "label": "x", "counts": {}, "groups": [], "tokens": None,
              "method": "GET", "requests_sent": 6,
              "auth_check": {"state": state, "status": status, "credential_headers": []}}
    md = generate_markdown_report(result, ENDPOINT)
    assert "Requests sent: 6" in md
    assert expected in md


def test_blocked_address_message_is_plain():
    with pytest.raises(BlockedURLError) as e:
        validate_public_url("http://127.0.0.1/x")
    assert str(e.value) == ("Apitrek can't check local or private addresses like "
                            "127.0.0.1. Use a public URL.")

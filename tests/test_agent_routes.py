"""
Agent Readiness routes: plan sends nothing, check returns the documented
shape and saves an "agent" session that round-trips through History, and
the Markdown report lists every check without leaking credentials.
"""
import ipaddress
import json
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from fastapi.testclient import TestClient

from core import agent_readiness as ar
from exports.agent_report_generator import generate_markdown_report
from web.app import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "agent.db"))
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    from core import url_guard
    real = url_guard._resolve_all_ips

    def _resolve(host, port):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return ["93.184.216.34"]
        return real(host, port)

    monkeypatch.setattr("core.url_guard._resolve_all_ips", _resolve)


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    app.state.limiter._limiter.storage.reset()


def resp(status=200, body="", ct="application/json", headers=None):
    r = MagicMock()
    r.status_code = status
    r.headers = {"Content-Type": ct, **(headers or {})}
    r.text = body if isinstance(body, str) else json.dumps(body)
    return r


def fake_safe_request(method, url, headers=None, json=None, data=None, timeout=None):
    if url.endswith("/orders"):
        if json and json.get("quantity") == "not-a-number":
            return resp(400, "<html>bad `request` ```oops```</html>", ct="text/html")
        return resp(201, {"id": 1}, headers={"X-RateLimit-Limit": "100"})
    return resp(404, {"error": "not found"})


BODY = {"quantity": 2, "note": "x"}
HEADERS = {"Authorization": "Bearer ROUTE-SECRET-42"}


def test_plan_counts_and_sends_nothing(client):
    with patch.object(ar, "safe_request", side_effect=AssertionError("network")):
        r = client.post("/api/agent/plan", json={
            "endpoint": "https://api.example.com/orders", "method": "POST",
            "headers": HEADERS, "body": BODY})
    assert r.status_code == 200
    assert r.json() == {"request_count": 9}


def test_plan_and_check_guard_input(client):
    assert client.post("/api/agent/plan", json={"endpoint": "  "}).status_code == 422
    assert client.post("/api/agent/check", json={"endpoint": "http://127.0.0.1/x"}).status_code == 400


def test_check_shape_saves_and_round_trips(client):
    with patch.object(ar, "safe_request", side_effect=fake_safe_request):
        r = client.post("/api/agent/check", json={
            "endpoint": "https://api.example.com/orders", "method": "POST",
            "headers": HEADERS, "body": BODY})
    assert r.status_code == 200
    data = r.json()
    for key in ("score", "label", "counts", "groups", "tokens", "requests_sent",
                "duration_ms", "_session_id"):
        assert key in data
    assert [g["name"] for g in data["groups"]] == ar.GROUP_ORDER
    assert set(data["counts"]) == {"ready", "partly", "not_ready", "not_checked"}
    assert data["requests_sent"] == 9
    assert "ROUTE-SECRET-42" not in json.dumps(data)

    s = client.get(f"/api/history/sessions/{data['_session_id']}").json()
    assert s["mode"] == "agent"
    stored = s["scan"]
    assert stored["score"] == data["score"]
    assert stored["groups"] == data["groups"]
    assert "_session_id" not in stored


def test_agent_sessions_listed_with_mode_and_score(client):
    with patch.object(ar, "safe_request", side_effect=fake_safe_request):
        r = client.post("/api/agent/check", json={
            "endpoint": "https://api.example.com/orders", "method": "POST", "body": BODY})
    listed = client.get("/api/history/sessions").json()["sessions"]
    assert len(listed) == 1
    assert listed[0]["mode"] == "agent"
    assert listed[0]["score"] == r.json()["score"]
    assert "scan_json" not in listed[0]


def test_history_tab_logic_separates_agent_sessions():
    # sessionMode() in app.js decides the History tab; agent must be its own.
    app_js = (PROJECT_ROOT / "web" / "static" / "app.js").read_text()
    m = re.search(r"function sessionMode\(s\)\s*\{(.*?)\n    \}", app_js, re.S)
    assert m, "sessionMode(s) not found in app.js"
    block = m.group(1)
    assert "'agent'" in block and "'security'" in block and "'functional'" in block
    index = (PROJECT_ROOT / "web" / "templates" / "index.html").read_text()
    assert 'data-mode="agent"' in index


def test_report_lists_every_check_balanced_fences_no_secret(client):
    with patch.object(ar, "safe_request", side_effect=fake_safe_request):
        data = client.post("/api/agent/check", json={
            "endpoint": "https://api.example.com/orders", "method": "POST",
            "headers": HEADERS, "body": BODY}).json()
    r = client.post("/api/agent/report", json={
        "result": data, "endpoint": "https://api.example.com/orders"})
    assert r.status_code == 200
    assert "agent-readiness-report.md" in r.headers["content-disposition"]
    md = r.text
    names = [c["name"] for g in data["groups"] for c in g["checks"]]
    assert len(names) == 11
    for name in names:
        assert name in md
    assert "ROUTE-SECRET-42" not in md
    assert "```oops```" in md  # the backticky preview is inside a block

    # Every opening fence has a matching close of the same length.
    open_fence = None
    for line in md.splitlines():
        m = re.match(r"^(`{3,})", line)
        if not m:
            continue
        ticks = m.group(1)
        if open_fence is None:
            open_fence = ticks
        elif line.strip() == open_fence:
            open_fence = None
    assert open_fence is None


def test_history_list_needs_no_schema_change(client):
    # The score comes from the existing scan_json column; no new column.
    from core import database
    with database._connect() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    assert "scan_json" in cols and "score" not in cols


def test_report_without_result_tokens():
    md = generate_markdown_report({"score": None, "label": "x", "counts": {},
                                   "groups": [], "tokens": None, "method": "GET"},
                                  "https://a.example.com/x?api_key=SHH")
    assert "not scored" in md and "SHH" not in md

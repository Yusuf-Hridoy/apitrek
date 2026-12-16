"""
Agent Readiness: probe plan, probing discipline (once each, no bursts, SSRF
guard) and the pure grading/score/token logic, fed with fake observations.
"""
import ipaddress
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core import agent_readiness as ar
from core.url_guard import BlockedURLError


# --- helpers ----------------------------------------------------------------


def o(status, body="", ct="application/json", headers=None):
    """Fake observation."""
    text = body if isinstance(body, str) else json.dumps(body)
    try:
        parsed = json.loads(text) if text.strip() else None
    except ValueError:
        parsed = None
    h = {k.lower(): v for k, v in (headers or {}).items()}
    if ct:
        h.setdefault("content-type", ct)
    return {"status": status, "headers": h, "content_type": ct or "",
            "body_text": text[:4000], "body_chars": len(text), "json": parsed, "error": None}


FAIL = {"status": None, "headers": {}, "content_type": "", "body_text": "",
        "body_chars": 0, "json": None, "error": "no reply"}


def obs(**kw):
    base = {
        "method": "POST", "endpoint": "https://api.example.com/orders",
        "auth_state": "public", "credential_headers": [],
        "field": None, "field_type": None,
        "P0": o(200, {"ok": True}), "P1": None, "P2": None,
        "P3": o(404, {"title": "Not found", "status": 404}), "P4": None,
        "P5": o(404, ""), "P5_path": "/swagger.json",
        "P6": o(404, ""), "P7": o(404, ""),
    }
    base.update(kw)
    return base


def with_field(**kw):
    return obs(field="quantity", field_type="number", **kw)


def check(observations, cid):
    return next(c for c in ar.grade_checks(observations) if c["id"] == cid)


# --- E1 / E2 ----------------------------------------------------------------


def test_e1_ready_when_error_names_the_field():
    c = check(with_field(P1=o(400, {"errors": [{"field": "quantity", "reason": "x"}]})), "E1")
    assert c["status"] == "ready"
    assert c["problem"] is None and c["fix"] is None
    assert c["sent"] == "quantity as text instead of a number."


def test_e1_partly_when_field_not_named():
    c = check(with_field(P1=o(400, {"error": "validation failed"})), "E1")
    assert c["status"] == "partly"
    assert "quantity" in c["fix"] and "<field>" not in c["fix"]


def test_e1_not_ready_on_2xx_and_5xx():
    c = check(with_field(P1=o(201, {"id": 1})), "E1")
    assert c["status"] == "not_ready"
    assert "accepted a wrong value" in c["problem"]
    c = check(with_field(P1=o(500, "boom", ct="text/plain")), "E1")
    assert c["status"] == "not_ready"
    assert "crashed" in c["problem"]


def test_e1_field_match_is_word_bounded_and_path_aware():
    # "id" must not match inside "invalid"
    o_id = obs(field="id", field_type="number", P1=o(400, {"error": "invalid input"}))
    assert check(o_id, "E1")["status"] == "partly"
    o_path = with_field(P1=o(400, {"detail": "$.Quantity must be a number"}))
    assert check(o_path, "E1")["status"] == "ready"


def test_e2_2xx_is_not_checked_and_named_422_is_ready():
    c = check(with_field(P2=o(201, {"id": 1})), "E2")
    assert c["status"] == "not_checked"
    assert c["problem"] == "The API accepted it, so this field may be optional."
    c = check(with_field(P2=o(422, {"detail": [{"loc": ["body", "quantity"], "msg": "required"}]})), "E2")
    assert c["status"] == "ready"


def test_e1_e2_not_checked_without_a_field():
    checks = ar.grade_checks(obs())
    assert {c["id"]: c["status"] for c in checks}["E1"] == "not_checked"
    assert {c["id"]: c["status"] for c in checks}["E2"] == "not_checked"


P0_REASON = ("Your normal request didn't work ({}), so we couldn't see how the API "
             "handles a {}. Fix the request and run again.")
P0_WHAT = {"E1": "bad field", "E2": "missing field"}


@pytest.mark.parametrize("p0_status", [403, 404])
def test_e1_e2_not_checked_when_normal_request_fails(p0_status):
    o_ = with_field(P0=o(p0_status, {"error": "nope"}),
                    P1=o(403, {"error": "forbidden"}), P2=o(403, {"error": "forbidden"}))
    for cid in ("E1", "E2"):
        c = check(o_, cid)
        assert c["status"] == "not_checked"
        assert c["problem"] == P0_REASON.format(p0_status, P0_WHAT[cid])
        assert c["fix"] is None


def test_e1_e2_not_checked_when_normal_request_gets_no_reply():
    c = check(with_field(P0=FAIL, P1=o(400, {"error": "x"})), "E1")
    assert c["status"] == "not_checked"
    assert c["problem"] == P0_REASON.format("no reply", "bad field")


def test_e1_e2_grading_unchanged_when_normal_request_works():
    o_ = with_field(P0=o(201, {"id": 1}),
                    P1=o(400, {"errors": [{"field": "quantity"}]}), P2=o(400, {"error": "x"}))
    assert check(o_, "E1")["status"] == "ready"
    assert check(o_, "E2")["status"] == "partly"


def test_result_carries_login_state_without_header_values():
    result = ar.build_result(obs(auth_state="rejected", credential_headers=["Cookie"],
                                 P0=o(403, {"reason": "Forbidden"})))
    assert result["auth_check"] == {"state": "rejected", "status": 403,
                                    "credential_headers": ["Cookie"]}


def test_rejected_login_end_to_end(monkeypatch):
    rec = Recorder(default=resp(403, "Forbidden", ct="text/plain"))
    monkeypatch.setattr(ar, "safe_request", rec)
    result = ar.run_agent_check("https://api.example.com/booking/1", "PUT",
                                {"Cookie": "token=abc123"}, {"firstname": "Jim"})
    assert result["auth_check"]["state"] == "rejected"
    assert result["auth_check"]["status"] == 403
    rows = {c["id"]: c for g in result["groups"] for c in g["checks"]}
    assert rows["E1"]["status"] == rows["E2"]["status"] == "not_checked"
    assert "abc123" not in json.dumps(result)


# --- E3 / E4 / E5 -------------------------------------------------------------


def test_e3_one_html_error_is_not_ready():
    c = check(with_field(P1=o(400, {"error": "x"}),
                         P3=o(404, "<html><body>Not Found</body></html>", ct="text/html")), "E3")
    assert c["status"] == "not_ready"
    assert c["came_back"]["content_type"] == "text/html"


def test_e3_all_problem_json_is_ready():
    pj = "application/problem+json"
    c = check(with_field(P1=o(400, {"title": "x"}, ct=pj),
                         P3=o(404, {"title": "nf"}, ct=pj)), "E3")
    assert c["status"] == "ready"


def test_e3_plain_text_is_partly_without_claiming_html():
    c = check(obs(P3=o(404, "not found", ct="text/plain")), "E3")
    assert c["status"] == "partly"
    assert "HTML" not in c["problem"]


@pytest.mark.parametrize("body,ct,expected", [
    ({"title": "x"}, "application/problem+json", "ready"),
    ({"title": "x", "status": 400}, "application/json", "ready"),
    ({"error": {"code": "E1", "message": "bad"}}, "application/json", "ready"),
    ({"message": "x"}, "application/json", "partly"),
    ({"foo": 1}, "application/json", "not_ready"),
])
def test_e4_shapes(body, ct, expected):
    assert check(obs(P3=o(404, body, ct=ct)), "E4")["status"] == expected


def test_e4_no_json_error_is_not_ready():
    assert check(obs(P3=o(404, "nope", ct="text/plain")), "E4")["status"] == "not_ready"


def test_e3_e4_not_checked_without_errors():
    c3 = check(obs(P3=o(200, {"ok": 1})), "E3")
    c4 = check(obs(P3=o(200, {"ok": 1})), "E4")
    assert c3["status"] == c4["status"] == "not_checked"


def test_e5():
    assert check(obs(P3=o(404, {"title": "nf"})), "E5")["status"] == "ready"
    partly = check(obs(P3=o(404, "nf", ct="text/plain")), "E5")
    assert partly["status"] == "partly"
    assert "isn't JSON" in partly["problem"]
    assert check(obs(P3=o(200, {"id": 1})), "E5")["status"] == "not_ready"
    assert check(obs(P3=o(401, {"error": "auth"})), "E5")["status"] == "not_ready"


# --- R1 / R2 / R3 ---------------------------------------------------------------


def test_r1():
    ready = obs(P0=o(200, {}, headers={"RateLimit": "limit=100, remaining=5, reset=3"}))
    assert check(ready, "R1")["status"] == "ready"
    pair = obs(P0=o(200, {}, headers={"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "9"}))
    assert check(pair, "R1")["status"] == "ready"
    partly = obs(P0=o(200, {}, headers={"X-RateLimit-Limit": "100"}))
    assert check(partly, "R1")["status"] == "partly"
    assert check(obs(), "R1")["status"] == "not_ready"
    assert check(obs(P0=FAIL), "R1")["status"] == "not_checked"


def test_r1_never_shows_header_values():
    c = check(obs(P0=o(200, {}, headers={"X-RateLimit-Limit": "SECRET-LIMIT-77"})), "R1")
    assert "SECRET-LIMIT-77" not in json.dumps(c)


def test_r2():
    c = check(obs(), "R2")
    assert c["status"] == "not_checked"
    assert "doesn't flood" in c["problem"]
    assert check(obs(P0=o(429, {"error": "slow down"})), "R2")["status"] == "not_ready"
    assert check(obs(P0=o(503, "", headers={"Retry-After": "30"})), "R2")["status"] == "ready"


def test_r3():
    c = check(obs(P3=o(404, {"error": {"retryable": False}})), "R3")
    assert c["status"] == "ready"
    assert check(obs(P3=o(404, {"error": "x"})), "R3")["status"] == "partly"
    assert check(obs(P3=o(404, "", headers={"Retry-After": "5"})), "R3")["status"] == "ready"
    assert check(obs(P3=o(200, {})), "R3")["status"] == "not_checked"
    # depth limit: deeper than 2 levels doesn't count
    deep = obs(P3=o(404, {"a": {"b": {"retryable": True}}}))
    assert check(deep, "R3")["status"] == "partly"


# --- L1 ---------------------------------------------------------------------


def authed(p4):
    return obs(auth_state="authenticated", credential_headers=["Authorization"], P4=p4)


def test_l1():
    c = check(obs(), "L1")
    assert c["status"] == "not_checked"
    assert c["problem"] == "This request had no working login, so login errors couldn't be checked."
    ready = authed(o(401, "", ct="", headers={"WWW-Authenticate": 'Bearer error="invalid_token"'}))
    assert check(ready, "L1")["status"] == "ready"
    assert check(authed(o(401, "", ct="")), "L1")["status"] == "partly"
    assert check(authed(o(200, {"ok": 1})), "L1")["status"] == "not_ready"
    assert check(authed(o(403, {"detail": "token expired"})), "L1")["status"] == "ready"
    assert check(authed(o(401, "<html>login</html>", ct="text/html")), "L1")["status"] == "not_ready"


# --- D1 / D2 ------------------------------------------------------------------


def test_d1_d2():
    spec = obs(P5=o(200, {"openapi": "3.1.0", "paths": {}}), P5_path="/openapi.json")
    assert check(spec, "D1")["status"] == "ready"
    html = obs(P5=o(200, "<html>app</html>", ct="text/html"), P5_path="/openapi.json")
    assert check(html, "D1")["status"] == "partly"
    assert check(obs(), "D1")["status"] == "not_ready"
    assert check(obs(), "D2")["status"] == "not_ready"
    assert check(obs(P6=o(200, "# API\n> docs", ct="text/plain")), "D2")["status"] == "ready"
    assert check(obs(P7=o(200, {"name": "x"})), "D2")["status"] == "ready"
    assert check(obs(P6=o(200, "<html></html>", ct="text/html")), "D2")["status"] == "partly"


# --- score + labels -------------------------------------------------------------


def _all(status):
    return [{"group": g, "status": status} for g in ar.GROUP_ORDER for _ in range(2)]


def test_score_extremes_and_rescale():
    assert ar.score(_all("ready"))["score"] == 100
    assert ar.score(_all("not_ready"))["score"] == 0
    rows = [r for r in _all("ready") if r["group"] != "Login"]
    rows.append({"group": "Login", "status": "not_checked"})
    s = ar.score(rows)
    assert s["score"] == 100
    assert "Login" not in s["groups"]
    assert s["groups"]["Error replies"]["weight_used"] == pytest.approx(47.1, abs=0.1)
    nothing = ar.score([{"group": "Login", "status": "not_checked"}])
    assert nothing["score"] is None
    assert nothing["label"].startswith("Nothing could be checked")


def test_score_partly_counts_half():
    rows = [{"group": "Error replies", "status": "partly"}]
    assert ar.score(rows)["score"] == 50


def test_labels():
    assert ar.score_label(80) == "An agent could use this on its own"
    assert ar.score_label(79) == "An agent would get stuck in places"
    assert ar.score_label(50) == "An agent would get stuck in places"
    assert ar.score_label(49) == "An agent would get stuck here"


def test_counts_exclude_nothing_and_add_up():
    result = ar.build_result(with_field(P1=o(400, {"error": "x"}), P2=o(400, {"error": "x"})))
    assert sum(result["counts"].values()) == 11
    order = [c["status"] for c in result["groups"][0]["checks"]]
    assert order == sorted(order, key=lambda s: ar.STATUS_ORDER[s])


# --- token estimate -------------------------------------------------------------


def test_token_estimate():
    body = "<html>" + "x" * (13640 - len("<html>"))
    assert len(body) == 13640
    assert ar.estimate_tokens(body) == 3410
    t = ar.token_cost(obs(P3=o(404, body, ct="text/html")))
    assert t == {"avg_tokens": 3410, "ratio": 14}
    assert ar.token_cost(obs(P3=o(200, {}))) is None


def test_token_box_hidden_under_250_shown_at_3410():
    small = ar.build_result(obs(P3=o(404, "x" * 16, ct="text/plain")))  # about 4 tokens
    assert small["tokens"] is None
    big = ar.build_result(obs(P3=o(404, "<html>" + "x" * 13634, ct="text/html")))
    assert big["tokens"] == {"avg_tokens": 3410, "ratio": 14}
    # The UI hides it under 250 too (covers sessions saved before this rule).
    app_js = (PROJECT_ROOT / "web" / "static" / "app.js").read_text()
    assert "data.tokens.avg_tokens >= 250" in app_js


def test_only_reply_length_kept_full_body_never_in_result(monkeypatch):
    marker_tail = "TAIL-MARKER-NOT-IN-PREVIEW"
    body = "<html>" + "x" * 13000 + marker_tail + "</html>"
    rec = Recorder(routes={"/posts/1": resp(200, {"id": 1}),
                           "/apitrek-agent-check-404": resp(404, body, ct="text/html")})
    monkeypatch.setattr(ar, "safe_request", rec)
    result = ar.run_agent_check("https://api.example.com/posts/1", "GET")
    dumped = json.dumps(result)
    assert marker_tail not in dumped
    assert "x" * 301 not in dumped
    assert "body_text" not in dumped and "body_chars" not in dumped
    # The estimate still reflects the whole reply's length.
    assert result["tokens"]["avg_tokens"] == len(body) // 4


# --- probe plan ---------------------------------------------------------------


@pytest.fixture()
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network call")
    monkeypatch.setattr(ar, "safe_request", boom)


def ids(plan):
    return [p["id"] for p in plan]


def test_plan_get_no_body(no_network):
    plan = ar.plan_probes("https://jsonplaceholder.typicode.com/posts/1", "GET")
    assert ids(plan) == ["P0", "P3", "P5", "P5b", "P6", "P7"]
    assert len(plan) == 6


def test_plan_post_body_no_login(no_network):
    body = {"firstname": "Jim", "lastname": "Brown", "totalprice": 111,
            "depositpaid": True, "bookingdates": {"checkin": "2018-01-01"}}
    plan = ar.plan_probes("https://restful-booker.herokuapp.com/booking", "POST", None, body)
    assert ids(plan) == ["P0", "P1", "P2", "P3", "P5", "P5b", "P6", "P7"]
    assert len(plan) == 8


def test_plan_post_body_with_login(no_network):
    plan = ar.plan_probes("https://api.example.com/orders", "POST",
                          {"Authorization": "Bearer x"}, {"quantity": 2})
    assert {"P1", "P2", "P4"} <= set(ids(plan))
    assert len(plan) == 9


def test_plan_only_sensitive_fields(no_network):
    plan = ar.plan_probes("https://api.example.com/login", "POST", None, {"password": "x"})
    assert "P1" not in ids(plan) and "P2" not in ids(plan)


# --- probing ------------------------------------------------------------------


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


def resp(status=200, body="", ct="application/json", headers=None):
    r = MagicMock()
    r.status_code = status
    r.headers = {"Content-Type": ct, **(headers or {})}
    r.text = body if isinstance(body, str) else json.dumps(body)
    return r


class Recorder:
    """safe_request stand-in: answers by URL, records every call."""

    def __init__(self, routes=None, default=None):
        self.calls = []
        self.routes = routes or {}
        self.default = default or resp(404, {"title": "Not found", "status": 404})

    def __call__(self, method, url, headers=None, json=None, data=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": dict(headers or {}),
                           "json": json, "timeout": timeout})
        for key, value in self.routes.items():
            if url.endswith(key):
                if isinstance(value, Exception):
                    raise value
                return value
        return self.default


SECRET = "Bearer SUPERSECRET-123"


def test_probes_once_each_and_creds_never_reach_discovery(monkeypatch):
    rec = Recorder(routes={"/orders": resp(201, {"id": 1})})
    monkeypatch.setattr(ar, "safe_request", rec)
    body = {"password": "hunter2", "quantity": 2, "note": "x"}
    headers = {"Authorization": SECRET, "X-Trace": "abc"}
    result = ar.run_agent_check("https://api.example.com/orders", "POST", headers, body)

    plan = ar.plan_probes("https://api.example.com/orders", "POST", headers, body)
    # openapi.json 404 -> swagger fallback sent, so every planned probe ran once.
    assert len(rec.calls) == len(plan) == result["requests_sent"] == 9
    assert all(c["timeout"] == 15 for c in rec.calls)

    # P1 flips the first NON-sensitive field; password untouched; P2 removes it.
    p1, p2 = rec.calls[1], rec.calls[2]
    assert p1["json"] == {"password": "hunter2", "quantity": "not-a-number", "note": "x"}
    assert p2["json"] == {"password": "hunter2", "note": "x"}
    assert p1["headers"]["Accept"] == "application/json"

    # P4 drops the credential header, keeps the rest.
    p4 = rec.calls[4]
    assert "Authorization" not in p4["headers"] and p4["headers"]["X-Trace"] == "abc"

    # Discovery goes to the origin with no user headers; P3 is GET with no body.
    for c in rec.calls[5:]:
        assert c["method"] == "GET" and c["url"].startswith("https://api.example.com/")
        assert "Authorization" not in c["headers"] and "X-Trace" not in c["headers"]
        assert c["json"] is None
    assert rec.calls[3]["method"] == "GET" and rec.calls[3]["json"] is None
    assert rec.calls[3]["url"] == "https://api.example.com/orders/apitrek-agent-check-404"

    dumped = json.dumps(result)
    assert "SUPERSECRET" not in dumped and "hunter2" not in dumped


def test_no_swagger_fallback_when_openapi_found(monkeypatch):
    rec = Recorder(routes={"/openapi.json": resp(200, {"openapi": "3.0.0"}),
                           "/posts/1": resp(200, {"id": 1})})
    monkeypatch.setattr(ar, "safe_request", rec)
    result = ar.run_agent_check("https://jsonplaceholder.typicode.com/posts/1", "GET")
    assert len(rec.calls) == result["requests_sent"] == 5
    assert not any(c["url"].endswith("/swagger.json") for c in rec.calls)


def test_probe_failure_is_not_checked_and_run_finishes(monkeypatch):
    rec = Recorder(routes={"/apitrek-agent-check-404": TimeoutError("slow"),
                           "/posts/1": resp(200, {"id": 1})})
    monkeypatch.setattr(ar, "safe_request", rec)
    result = ar.run_agent_check("https://api.example.com/posts/1", "GET")
    e5 = next(c for g in result["groups"] for c in g["checks"] if c["id"] == "E5")
    assert e5["status"] == "not_checked"
    assert e5["problem"] == "The request didn't get a reply, so this couldn't be checked."
    assert result["score"] is not None


def test_ssrf_blocked_before_anything_is_sent(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(ar, "safe_request", rec)
    with pytest.raises(BlockedURLError):
        ar.run_agent_check("http://127.0.0.1/admin", "GET")
    assert rec.calls == []


def test_preview_is_redacted_and_trimmed(monkeypatch):
    token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcDEF123"
    long_body = {"error": "bad", "access_token": "tok-999", "jwt": token, "pad": "y" * 900}
    rec = Recorder(routes={"/posts/1": resp(200, {"id": 1}),
                           "/apitrek-agent-check-404": resp(404, long_body)})
    monkeypatch.setattr(ar, "safe_request", rec)
    result = ar.run_agent_check("https://api.example.com/posts/1", "GET")
    e5 = next(c for g in result["groups"] for c in g["checks"] if c["id"] == "E5")
    assert len(e5["came_back"]["preview"]) <= 300
    dumped = json.dumps(result)
    assert "tok-999" not in dumped and token not in dumped

"""
Agent Readiness — can an AI agent use this API without a human stepping in?

Two halves:

- **Probing** (``run_agent_check``) sends a few deliberately wrong requests
  plus the discovery lookups, each once, all through ``safe_request``. No
  bursts, no loops. A request that gets no reply at all (timeout or refused
  connection) is tried one more time; a request that got any reply never is.
- **Grading** (``grade_checks``, ``score``, ``token_cost``, ``build_result``)
  is pure: it only reads observations, so it is testable with fake replies.

An observation is ``{status, headers (lower-case keys), content_type,
body_text (first 4,000 chars), body_chars, json, error}``. The trimmed body
stays in memory; only a 300-character redacted preview reaches the UI and
History. Header values never leave this module.
"""
import json
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

import requests

from core.agent_readiness_fixes import fix_for
from core.auth_check import classify_auth, credential_header_names
from core.database import _is_sensitive_body_key, redact_response_text, redact_url
from core.url_guard import safe_request, validate_public_url

PROBE_TIMEOUT_SECONDS = 15
BODY_KEEP_CHARS = 4000
PREVIEW_CHARS = 300
NOT_FOUND_SUFFIX = "apitrek-agent-check-404"
GOOD_ERROR_TOKENS = 250  # about one good RFC 9457 error

GROUP_WEIGHTS = {
    "Error replies": 40,
    "Retry and limits": 25,
    "Login": 15,
    "Can an agent find the API": 20,
}
GROUP_ORDER = list(GROUP_WEIGHTS)

STATUS_ORDER = {"not_ready": 0, "partly": 1, "ready": 2, "not_checked": 3}
POINTS = {"ready": 1.0, "partly": 0.5, "not_ready": 0.0}

NO_REPLY = "The request didn't get a reply, so this couldn't be checked."
NOTHING_CHECKED = "Nothing could be checked. Make sure the endpoint is reachable and try again."

_BODY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_LOGIN_WORDS = (
    "token", "auth", "login", "credential", "api key", "apikey", "scope",
    "permission", "expired", "unauthorized", "forbidden",
)
_RATE_PAIRS = (
    ("ratelimit-limit", "ratelimit-remaining"),
    ("x-ratelimit-limit", "x-ratelimit-remaining"),
)
_RATE_ANY = (
    "ratelimit-limit", "ratelimit-remaining", "ratelimit-reset", "ratelimit-policy",
    "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset",
)


# --- small helpers ------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """Rough token count: about 4 characters per token. An estimate, not a tokenizer."""
    return len(text or "") // 4


def _round(x: float) -> int:
    return int(x + 0.5)


def _origin(endpoint: str) -> str:
    parts = urlsplit(endpoint)
    host = parts.hostname or ""
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    return f"{parts.scheme}://{netloc}"


def _not_found_url(endpoint: str) -> str:
    parts = urlsplit(endpoint)
    path = parts.path.rstrip("/") + "/" + NOT_FOUND_SUFFIX
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def _with_json_accept(headers: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = {k: v for k, v in (headers or {}).items() if str(k).lower() != "accept"}
    out["Accept"] = "application/json"
    return out


def _type_name(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "object"
    return "valid value"


def _flip(value: Any) -> Any:
    if isinstance(value, bool):
        return "maybe"
    if isinstance(value, (int, float)):
        return "not-a-number"
    if isinstance(value, str):
        return 12345
    if isinstance(value, (dict, list)):
        return "x"
    return 12345  # null


_FLIP_WORDS = {
    "boolean": "text instead of true or false",
    "number": "text instead of a number",
    "string": "a number instead of text",
    "list": "text instead of a list",
    "object": "text instead of an object",
    "valid value": "a number instead of null",
}


def pick_field(method: str, body: Any) -> Optional[str]:
    """First non-sensitive top-level field of a JSON object body, for P1/P2."""
    if (method or "GET").upper() not in _BODY_METHODS or not isinstance(body, dict):
        return None
    for key in body:
        if not _is_sensitive_body_key(key):
            return str(key)
    return None


# --- probe plan (no network) ----------------------------------------------------


def plan_probes(
    endpoint: str,
    method: str,
    headers: Optional[Dict[str, Any]] = None,
    body: Any = None,
) -> List[Dict[str, Any]]:
    """Every request a check could send, worst case. Sends nothing.

    P4 is counted when the request carries credential headers (whether it
    runs depends on the baseline reply); P5 counts twice for the
    swagger.json fallback.
    """
    method = (method or "GET").upper()
    origin = _origin(endpoint)
    field = pick_field(method, body)
    plan = [{"id": "P0", "method": method, "url": endpoint}]
    if field is not None:
        plan.append({"id": "P1", "method": method, "url": endpoint})
        plan.append({"id": "P2", "method": method, "url": endpoint})
    plan.append({"id": "P3", "method": "GET", "url": _not_found_url(endpoint)})
    if credential_header_names(headers):
        plan.append({"id": "P4", "method": method, "url": endpoint})
    plan.append({"id": "P5", "method": "GET", "url": origin + "/openapi.json"})
    plan.append({"id": "P5b", "method": "GET", "url": origin + "/swagger.json"})
    plan.append({"id": "P6", "method": "GET", "url": origin + "/llms.txt"})
    plan.append({"id": "P7", "method": "GET", "url": origin + "/.well-known/mcp.json"})
    return plan


# --- probing ------------------------------------------------------------------


def observe(resp: Any) -> Dict[str, Any]:
    """Turn a response into an observation (trimmed body, lower-case headers)."""
    headers = {str(k).lower(): str(v) for k, v in (resp.headers or {}).items()}
    content_type = headers.get("content-type", "").split(";")[0].strip().lower()
    try:
        text = resp.text or ""
    except Exception:
        text = ""
    parsed = None
    try:
        parsed = json.loads(text) if text.strip() else None
    except (ValueError, TypeError):
        parsed = None
    return {
        "status": resp.status_code,
        "headers": headers,
        "content_type": content_type,
        "body_text": text[:BODY_KEEP_CHARS],
        "body_chars": len(text),
        "json": parsed,
        "error": None,
    }


def _no_reply(attempts: int) -> Dict[str, Any]:
    return {"status": None, "headers": {}, "content_type": "", "body_text": "",
            "body_chars": 0, "json": None, "error": "no reply", "attempts": attempts}


def _send(method: str, url: str, headers: Dict[str, Any], body: Any = None) -> Dict[str, Any]:
    """One probe. Tried a second time only when the first try got no reply
    at all (timeout or refused connection); ``attempts`` says how many
    requests were sent."""
    for attempt in (1, 2):
        try:
            resp = safe_request(
                method, url, headers=headers,
                json=body if body is not None and method not in ("GET", "HEAD") else None,
                timeout=PROBE_TIMEOUT_SECONDS,
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            if attempt == 2:
                return _no_reply(attempt)
            continue
        except Exception:
            return _no_reply(attempt)
        o = observe(resp)
        o["attempts"] = attempt
        return o
    return _no_reply(2)  # not reached


def run_agent_check(
    endpoint: str,
    method: str,
    headers: Optional[Dict[str, Any]] = None,
    body: Any = None,
) -> Dict[str, Any]:
    """Send the probes (each once, plus one retry when a probe got no reply)
    and return the graded result.

    Raises ``BlockedURLError`` before anything is sent when the endpoint is
    not a public URL.
    """
    validate_public_url(endpoint)
    method = (method or "GET").upper()
    headers = dict(headers or {})
    origin = _origin(endpoint)
    start = time.perf_counter()
    sent = 0

    def send(*args) -> Dict[str, Any]:
        nonlocal sent
        o = _send(*args)
        sent += o["attempts"]  # retries count as requests sent
        return o

    # P0: the user's real request as-is; its status decides the login state.
    p0 = send(method, endpoint, headers, body)
    auth = classify_auth(headers, p0["status"])

    obs: Dict[str, Any] = {
        "method": method, "endpoint": endpoint, "auth_state": auth["state"],
        "credential_headers": auth["credential_headers"],
        "field": None, "field_type": None,
        "P0": p0, "P1": None, "P2": None, "P3": None, "P4": None,
        "P5": None, "P5_path": "/openapi.json", "P6": None, "P7": None,
    }

    field = pick_field(method, body)
    if field is not None:
        original = body[field]
        obs["field"] = field
        obs["field_type"] = _type_name(original)
        flipped = dict(body)
        flipped[field] = _flip(original)
        obs["P1"] = send(method, endpoint, _with_json_accept(headers), flipped)
        missing = {k: v for k, v in body.items() if k != field}
        obs["P2"] = send(method, endpoint, _with_json_accept(headers), missing)

    obs["P3"] = send("GET", _not_found_url(endpoint), _with_json_accept(headers))

    if auth["state"] == "authenticated":
        creds = set(auth["credential_headers"])
        stripped = {k: v for k, v in headers.items() if k not in creds}
        obs["P4"] = send(method, endpoint, _with_json_accept(stripped), body)

    # Discovery: origin only, no user headers (so no credentials).
    accept_json = {"Accept": "application/json"}
    obs["P5"] = send("GET", origin + "/openapi.json", accept_json)
    if obs["P5"]["status"] != 200:
        obs["P5"] = send("GET", origin + "/swagger.json", accept_json)
        obs["P5_path"] = "/swagger.json"
    obs["P6"] = send("GET", origin + "/llms.txt", {"Accept": "text/plain"})
    obs["P7"] = send("GET", origin + "/.well-known/mcp.json", accept_json)

    result = build_result(obs)
    result["requests_sent"] = sent
    result["duration_ms"] = int((time.perf_counter() - start) * 1000)
    return result


# --- grading (pure) -----------------------------------------------------------


def _ok(o: Optional[Dict[str, Any]]) -> bool:
    return bool(o) and not o.get("error") and o.get("status") is not None


def _is_json(o: Dict[str, Any]) -> bool:
    ct = o.get("content_type", "")
    return ct in ("application/json", "application/problem+json") or ct.endswith("+json")


def _is_html(o: Dict[str, Any]) -> bool:
    if "html" in o.get("content_type", ""):
        return True
    if not o.get("content_type"):
        head = (o.get("body_text") or "").lstrip()[:15].lower()
        return head.startswith("<!doctype html") or head.startswith("<html")
    return False


def _is_error(o: Optional[Dict[str, Any]]) -> bool:
    return _ok(o) and o["status"] >= 400


def _names_field(o: Dict[str, Any], field: str) -> bool:
    pattern = r"(?<![a-z0-9_])" + re.escape(field.lower()) + r"(?![a-z0-9_])"
    return re.search(pattern, (o.get("body_text") or "").lower()) is not None


def _came_back(o: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not o:
        return None
    if o.get("error"):
        return {"status": None, "content_type": "", "preview": "", "error": "No reply"}
    preview = redact_response_text(o.get("body_text") or "") or ""
    return {
        "status": o.get("status"),
        "content_type": o.get("content_type", ""),
        "preview": preview[:PREVIEW_CHARS],
    }


def _check(cid, group, name, status, sent, came_back=None, problem=None, fix=None):
    return {"id": cid, "group": group, "name": name, "status": status, "sent": sent,
            "came_back": came_back, "problem": problem, "fix": fix}


def _shape_status(o: Dict[str, Any]) -> str:
    if o.get("content_type") == "application/problem+json":
        return "ready"
    j = o.get("json")
    if not isinstance(j, dict):
        return "not_ready"
    if (("title" in j or "detail" in j) and ("type" in j or "status" in j)):
        return "ready"
    err = j.get("error")
    if isinstance(err, dict) and "code" in err and "message" in err:
        return "ready"
    if any(k in j for k in ("message", "error", "detail", "errors")):
        return "partly"
    return "not_ready"


def _has_retryable(value: Any, depth: int = 0) -> bool:
    if not isinstance(value, dict) or depth > 1:
        return False
    if "retryable" in value:
        return True
    return any(_has_retryable(v, depth + 1) for v in value.values())


def _worst(statuses: List[str]) -> str:
    return min(statuses, key=lambda s: STATUS_ORDER[s])


def _grade_error_replies(obs: Dict[str, Any]) -> List[Dict[str, Any]]:
    g = "Error replies"
    field, ftype = obs.get("field"), obs.get("field_type")
    checks = []
    # The field probes only mean something when the normal request works:
    # an API that rejects the login (or the path) never looks at the body.
    p0 = obs.get("P0")
    p0_ok = _ok(p0) and 200 <= p0["status"] < 300
    p0_status = p0["status"] if _ok(p0) else "no reply"

    def p0_reason(what: str) -> str:
        return (f"Your normal request didn't work ({p0_status}), so we couldn't see how "
                f"the API handles a {what}. Fix the request and run again.")

    # E1: a wrong type on one field.
    name = "Bad value says which field is wrong"
    p1 = obs.get("P1")
    if p1 is None:
        checks.append(_check("E1", g, name, "not_checked",
                             "Nothing. The request has no body field Apitrek could change.",
                             problem="This request has no body field to change, so this couldn't be checked."))
    else:
        sent = f"{field} as {_FLIP_WORDS.get(ftype, 'the wrong type')}."
        if not p0_ok:
            checks.append(_check("E1", g, name, "not_checked", sent, _came_back(p1),
                                 p0_reason("bad field")))
        elif not _ok(p1):
            checks.append(_check("E1", g, name, "not_checked", sent, _came_back(p1), NO_REPLY))
        else:
            st = p1["status"]
            if 400 <= st < 500:
                status = "ready" if _names_field(p1, field) else "partly"
                key = "E1"
            elif 200 <= st < 300:
                status, key = "not_ready", "E1_2xx"
            elif st >= 500:
                status, key = "not_ready", "E_5xx"
            else:
                status, key = "not_ready", "E1"
            problem, fix = (None, None) if status == "ready" else fix_for(key, field, ftype)
            checks.append(_check("E1", g, name, status, sent, _came_back(p1), problem, fix))

    # E2: the same field removed.
    name = "Missing field is named in the error"
    p2 = obs.get("P2")
    if p2 is None:
        checks.append(_check("E2", g, name, "not_checked",
                             "Nothing. The request has no body field Apitrek could remove.",
                             problem="This request has no body field to remove, so this couldn't be checked."))
    else:
        sent = f"The same request without {field}."
        if not p0_ok:
            checks.append(_check("E2", g, name, "not_checked", sent, _came_back(p2),
                                 p0_reason("missing field")))
        elif not _ok(p2):
            checks.append(_check("E2", g, name, "not_checked", sent, _came_back(p2), NO_REPLY))
        else:
            st = p2["status"]
            if 200 <= st < 300:
                checks.append(_check("E2", g, name, "not_checked", sent, _came_back(p2),
                                     "The API accepted it, so this field may be optional."))
            else:
                if 400 <= st < 500:
                    status = "ready" if _names_field(p2, field) else "partly"
                    key = "E2"
                elif st >= 500:
                    status, key = "not_ready", "E_5xx"
                else:
                    status, key = "not_ready", "E2"
                problem, fix = (None, None) if status == "ready" else fix_for(key, field, ftype)
                checks.append(_check("E2", g, name, status, sent, _came_back(p2), problem, fix))

    errors = [obs[p] for p in ("P1", "P2", "P3", "P4") if _is_error(obs.get(p))]
    no_errors = "None of the wrong requests got an error reply, so this couldn't be checked."
    sent_all = "Nothing extra. We looked at every error reply from the wrong requests above."

    # E3: JSON, not HTML.
    name = "Errors come back as JSON, not an HTML page"
    if not errors:
        checks.append(_check("E3", g, name, "not_checked", sent_all, problem=no_errors))
    else:
        html = [o for o in errors if _is_html(o)]
        not_json = [o for o in errors if not _is_json(o)]
        if html:
            status, shown = "not_ready", html[0]
        elif not_json:
            status, shown = "partly", not_json[0]
        else:
            status, shown = "ready", errors[0]
        key = "E3_partly" if status == "partly" else "E3"
        problem, fix = (None, None) if status == "ready" else fix_for(key)
        checks.append(_check("E3", g, name, status, sent_all, _came_back(shown), problem, fix))

    # E4: a standard error shape (worst JSON error decides).
    name = "Errors use a standard shape"
    if not errors:
        checks.append(_check("E4", g, name, "not_checked", sent_all, problem=no_errors))
    else:
        json_errors = [o for o in errors if _is_json(o)]
        if not json_errors:
            status, shown = "not_ready", errors[0]
        else:
            graded = [(_shape_status(o), o) for o in json_errors]
            status = _worst([s for s, _ in graded])
            shown = next(o for s, o in graded if s == status)
        problem, fix = (None, None) if status == "ready" else fix_for("E4")
        checks.append(_check("E4", g, name, status, sent_all, _came_back(shown), problem, fix))

    # E5: a path that doesn't exist.
    name = "A wrong path returns a clear 404"
    p3 = obs.get("P3")
    path = urlsplit(obs.get("endpoint") or "").path.rstrip("/") + "/" + NOT_FOUND_SUFFIX
    sent = f"GET {path}, a path that doesn't exist."
    if not _ok(p3):
        checks.append(_check("E5", g, name, "not_checked", sent, _came_back(p3), NO_REPLY))
    else:
        if p3["status"] == 404:
            status = "ready" if _is_json(p3) else "partly"
        else:
            status = "not_ready"
        key = "E5_partly" if status == "partly" else "E5"
        problem, fix = (None, None) if status == "ready" else fix_for(key)
        checks.append(_check("E5", g, name, status, sent, _came_back(p3), problem, fix))
    return checks


def _grade_retry(obs: Dict[str, Any]) -> List[Dict[str, Any]]:
    g = "Retry and limits"
    checks = []
    p0 = obs.get("P0")

    name = "Rate-limit headers show calls left"
    sent = "Your normal request. We read the rate-limit headers on the reply."
    if not _ok(p0):
        checks.append(_check("R1", g, name, "not_checked", sent, _came_back(p0), NO_REPLY))
    else:
        h = p0.get("headers") or {}
        if "ratelimit" in h or any(a in h and b in h for a, b in _RATE_PAIRS):
            status = "ready"
        elif any(k in h for k in _RATE_ANY):
            status = "partly"
        else:
            status = "not_ready"
        problem, fix = (None, None) if status == "ready" else fix_for("R1")
        came = {"status": p0["status"], "content_type": p0.get("content_type", ""),
                "preview": "Rate-limit headers found: " + (", ".join(
                    k for k in ("ratelimit",) + _RATE_ANY if k in h) or "none")}
        checks.append(_check("R1", g, name, status, sent, came, problem, fix))

    name = "429 and 503 say how long to wait"
    sent = "Nothing extra. We only look at replies that came back as 429 or 503."
    probes = ("P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7")
    busy = [obs[p] for p in probes if _ok(obs.get(p)) and obs[p]["status"] in (429, 503)]
    if not busy:
        checks.append(_check("R2", g, name, "not_checked", sent, problem=(
            "No 429 or 503 reply came up, and Apitrek doesn't flood your API to force one.")))
    else:
        missing = [o for o in busy if "retry-after" not in (o.get("headers") or {})]
        status = "not_ready" if missing else "ready"
        problem, fix = (None, None) if status == "ready" else fix_for("R2")
        checks.append(_check("R2", g, name, status, sent,
                             _came_back(missing[0] if missing else busy[0]), problem, fix))

    name = "Errors say whether retrying will help"
    sent = "Nothing extra. We looked for a retry hint in every error reply."
    errors = [obs[p] for p in ("P0", "P1", "P2", "P3", "P4") if _is_error(obs.get(p))]
    if not errors:
        checks.append(_check("R3", g, name, "not_checked", sent, problem=(
            "No error replies came back, so this couldn't be checked.")))
    else:
        hinted = [o for o in errors
                  if _has_retryable(o.get("json")) or "retry-after" in (o.get("headers") or {})]
        status = "ready" if hinted else "partly"
        problem, fix = (None, None) if status == "ready" else fix_for("R3")
        checks.append(_check("R3", g, name, status, sent,
                             _came_back(hinted[0] if hinted else errors[0]), problem, fix))
    return checks


def _grade_login(obs: Dict[str, Any]) -> List[Dict[str, Any]]:
    g, name = "Login", "Login errors say what's missing"
    if obs.get("auth_state") != "authenticated":
        return [_check("L1", g, name, "not_checked",
                       "Nothing. There was no working login to remove.",
                       problem="This request had no working login, so login errors couldn't be checked.")]
    names = ", ".join(obs.get("credential_headers") or [])
    sent = f"The same request without the login headers ({names})."
    p4 = obs.get("P4")
    if not _ok(p4):
        return [_check("L1", g, name, "not_checked", sent, _came_back(p4), NO_REPLY)]
    st = p4["status"]
    text = (p4.get("body_text") or "").lower()
    explains = ("www-authenticate" in (p4.get("headers") or {})
                or any(w in text for w in _LOGIN_WORDS))
    key = "L1"
    if st in (401, 403):
        status = "not_ready" if _is_html(p4) else ("ready" if explains else "partly")
    elif 200 <= st < 300:
        status, key = "not_ready", "L1_2xx"
    elif 400 <= st < 500 and not _is_html(p4) and explains:
        status = "partly"
    else:
        status = "not_ready"
    problem, fix = (None, None) if status == "ready" else fix_for(key)
    return [_check("L1", g, name, status, sent, _came_back(p4), problem, fix)]


def _grade_discovery(obs: Dict[str, Any]) -> List[Dict[str, Any]]:
    g = "Can an agent find the API"
    checks = []

    name = "API spec at a standard path"
    p5 = obs.get("P5")
    sent = ("GET /openapi.json, then /swagger.json because that wasn't found."
            if obs.get("P5_path") == "/swagger.json" else "GET /openapi.json.")
    if not _ok(p5):
        checks.append(_check("D1", g, name, "not_checked", sent, _came_back(p5), NO_REPLY))
    else:
        j = p5.get("json")
        if p5["status"] == 200 and isinstance(j, dict) and ("openapi" in j or "swagger" in j):
            status = "ready"
        elif p5["status"] == 200:
            status = "partly"
        else:
            status = "not_ready"
        problem, fix = (None, None) if status == "ready" else fix_for("D1")
        checks.append(_check("D1", g, name, status, sent, _came_back(p5), problem, fix))

    name = "llms.txt or /.well-known/mcp.json"
    sent = "GET /llms.txt and GET /.well-known/mcp.json."
    p6, p7 = obs.get("P6"), obs.get("P7")
    if not _ok(p6) and not _ok(p7):
        checks.append(_check("D2", g, name, "not_checked", sent, _came_back(p6), NO_REPLY))
    else:
        p6_ready = (_ok(p6) and p6["status"] == 200
                    and p6.get("content_type", "").startswith("text/") and not _is_html(p6))
        p7_ready = _ok(p7) and p7["status"] == 200 and isinstance(p7.get("json"), dict)
        found = [o for o in (p6, p7) if _ok(o) and o["status"] == 200]
        if p6_ready or p7_ready:
            status, shown = "ready", (p6 if p6_ready else p7)
        elif found:
            status, shown = "partly", found[0]
        else:
            status, shown = "not_ready", (p6 if _ok(p6) else p7)
        problem, fix = (None, None) if status == "ready" else fix_for("D2")
        checks.append(_check("D2", g, name, status, sent, _came_back(shown), problem, fix))
    return checks


def grade_checks(observations: Dict[str, Any]) -> List[Dict[str, Any]]:
    """All 11 checks from the observations, in screen group order. Pure."""
    return (_grade_error_replies(observations) + _grade_retry(observations)
            + _grade_login(observations) + _grade_discovery(observations))


def score_label(value: Optional[int]) -> str:
    if value is None:
        return NOTHING_CHECKED
    if value >= 80:
        return "An agent could use this on its own"
    if value >= 50:
        return "An agent would get stuck in places"
    return "An agent would get stuck here"


def score(checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Weighted score out of 100; groups with nothing checked are left out
    and the remaining weights scale up to still add to 100. Pure."""
    counts = {s: sum(1 for c in checks if c["status"] == s)
              for s in ("ready", "partly", "not_ready", "not_checked")}
    averages = {}
    for group in GROUP_ORDER:
        pts = [POINTS[c["status"]] for c in checks
               if c["group"] == group and c["status"] in POINTS]
        if pts:
            averages[group] = sum(pts) / len(pts)
    total_weight = sum(GROUP_WEIGHTS[g] for g in averages)
    groups = {}
    total = 0.0
    for group, avg in averages.items():
        weight_used = GROUP_WEIGHTS[group] * 100 / total_weight
        groups[group] = {"score": round(avg * weight_used, 1),
                         "weight_used": round(weight_used, 1)}
        total += avg * weight_used
    value = _round(total) if averages else None
    return {"score": value, "label": score_label(value), **counts, "groups": groups}


def token_cost(observations: Dict[str, Any]) -> Optional[Dict[str, int]]:
    """Average estimated tokens per error reply (P1–P4), against a 250-token
    well-formed error. None when no error reply was collected, or when the
    average is under 250 (already small, nothing worth showing). Only each
    reply's length is used. Pure."""
    errors = [observations[p] for p in ("P1", "P2", "P3", "P4")
              if _is_error(observations.get(p))]
    if not errors:
        return None
    sizes = [o.get("body_chars", len(o.get("body_text") or "")) // 4 for o in errors]
    avg = _round(sum(sizes) / len(sizes))
    if avg < GOOD_ERROR_TOKENS:
        return None
    return {"avg_tokens": avg, "ratio": _round(avg / GOOD_ERROR_TOKENS)}


PROBE_IDS = ("P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7")


def _stand_in(probe: str) -> Dict[str, Any]:
    """A plain reply used in place of a missing one, only to count which
    checks the missing reply left unchecked. Never graded for real."""
    if probe == "P0":
        status, body = 200, "{}"
    elif probe in ("P5", "P6", "P7"):
        status, body = 404, ""
    else:
        status, body = 400, '{"error": "bad request"}'
    return {"status": status, "headers": {}, "content_type": "application/json",
            "body_text": body, "body_chars": len(body), "json": json.loads(body or "null"),
            "error": None}


def missing_replies(observations: Dict[str, Any],
                    checks: List[Dict[str, Any]]) -> Optional[Dict[str, int]]:
    """How many probes still got no reply after their retry, and how many
    checks that left unchecked. None when every probe got a reply. Pure."""
    missing = [p for p in PROBE_IDS
               if observations.get(p) is not None and observations[p].get("error")]
    if not missing:
        return None
    answered = dict(observations)
    for p in missing:
        answered[p] = _stand_in(p)
    after = {c["id"]: c["status"] for c in grade_checks(answered)}
    blocked = sum(1 for c in checks
                  if c["status"] == "not_checked" and after.get(c["id"]) != "not_checked")
    return {"missing_probes": len(missing), "unchecked": blocked}


def incomplete_note(result: Dict[str, Any]) -> Optional[str]:
    """The note shown under the score (and in the report) when some requests
    got no reply. None for a complete run."""
    if not result.get("incomplete"):
        return None
    n = result.get("unchecked_checks") or 0
    if n:
        word = "check" if n == 1 else "checks"
        return (f"Some requests got no reply, so {n} {word} couldn't run. "
                "The score may be too high. Run the check again.")
    return "Some requests got no reply. The score may be too high. Run the check again."


def build_result(observations: Dict[str, Any]) -> Dict[str, Any]:
    """The full UI/History payload from observations. Pure."""
    checks = grade_checks(observations)
    summary = score(checks)
    groups = []
    for group in GROUP_ORDER:
        rows = [c for c in checks if c["group"] == group]
        rows.sort(key=lambda c: STATUS_ORDER[c["status"]])
        groups.append({"name": group, "checks": rows})
    p0 = observations.get("P0")
    result = {
        "endpoint": redact_url(observations.get("endpoint") or ""),
        "method": observations.get("method") or "GET",
        # Same shape as the other modes' login banner. Header names only.
        "auth_check": {
            "state": observations.get("auth_state") or "unknown",
            "status": p0["status"] if _ok(p0) else None,
            "credential_headers": list(observations.get("credential_headers") or []),
        },
        "score": summary["score"],
        "label": summary["label"],
        "counts": {k: summary[k] for k in ("ready", "partly", "not_ready", "not_checked")},
        "group_scores": summary["groups"],
        "groups": groups,
        "tokens": token_cost(observations),
    }
    gaps = missing_replies(observations, checks)
    if gaps:
        result["incomplete"] = True
        result["missing_probes"] = gaps["missing_probes"]
        result["unchecked_checks"] = gaps["unchecked"]
        result["incomplete_note"] = incomplete_note(result)
    return result

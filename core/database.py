"""
SQLite persistence for API Sentinel: sessions, test cases, execution results.


Uses the built-in sqlite3 module with parameterized queries throughout.
The database lives at DATABASE_PATH (default: data/api_sentinel.db under the
project root). History is an enhancement — every public function raises on
real errors, so callers should wrap calls in try/except and degrade quietly.
"""
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "api_sentinel.db"


def get_db_path() -> Path:
    """Resolve the DB path (env-overridable, useful for tests)."""
    return Path(os.getenv("DATABASE_PATH", str(DEFAULT_DB_PATH)))


def _connect() -> sqlite3.Connection:
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    """Create tables if they do not exist."""
    with _connect() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                endpoint TEXT NOT NULL,
                method TEXT NOT NULL DEFAULT 'GET',
                headers_json TEXT,
                body_json TEXT,
                sample_response_json TEXT,
                created_at TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'functional'
            );

            CREATE TABLE IF NOT EXISTS test_cases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                category TEXT,
                title TEXT,
                description TEXT,
                expected_status INTEGER,
                assertions_json TEXT,
                payload_json TEXT,
                owasp_category TEXT,
                severity TEXT,
                case_ref TEXT
            );

            CREATE TABLE IF NOT EXISTS execution_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                test_case_id TEXT,
                passed INTEGER NOT NULL DEFAULT 0,
                actual_status INTEGER,
                actual_response TEXT,
                error_message TEXT,
                duration_ms INTEGER,
                executed_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_test_cases_session ON test_cases(session_id);
            CREATE INDEX IF NOT EXISTS idx_results_session ON execution_results(session_id);
        """)
        _migrate_add_column(conn, "test_cases", "case_ref", "TEXT")
        _migrate_add_column(conn, "execution_results", "outcome", "TEXT")
        _migrate_add_column(conn, "sessions", "auth_check_json", "TEXT")
        _migrate_add_column(conn, "execution_results", "assertion_results_json", "TEXT")
        _migrate_add_column(conn, "sessions", "client_id", "TEXT")
        _migrate_add_column(conn, "sessions", "stability_json", "TEXT")
        _migrate_add_column(conn, "sessions", "scan_json", "TEXT")


def _migrate_add_column(
    conn: sqlite3.Connection, table: str, column: str, col_type: str
) -> None:
    """Add a column to an existing table if it isn't already present (idempotent)."""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


REDACTED = "***REDACTED***"

# Substrings (case-insensitive) that mark a header as carrying a secret. Kept
# broad on purpose — over-redacting a benign header is harmless, leaking a token
# to disk is not.
_SENSITIVE_HEADER_HINTS = (
    "authorization", "auth", "cookie", "token", "secret", "password", "passwd",
    "pwd", "api-key", "apikey", "api_key", "credential", "x-csrf", "session",
    "access-key", "private-key", "bearer",
)


def redact_headers(headers: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Return a copy of ``headers`` with sensitive values masked as ``REDACTED``.

    Header names are preserved so history stays intelligible; only the values of
    credential-bearing headers (Authorization, Cookie, API keys, tokens, ...) are
    replaced. Non-dict input is returned unchanged.
    """
    if not isinstance(headers, dict):
        return headers
    return {
        key: (REDACTED if any(h in str(key).lower() for h in _SENSITIVE_HEADER_HINTS) else value)
        for key, value in headers.items()
    }


# Body/response field names that carry secrets. `_CONTAINS` is matched as a
# substring of the normalized (lowercased, alphanumeric-only) key; `_EXACT` must
# match the whole normalized key. Bodies are test *input* reused by rerun, so this
# set is deliberately tighter than the header set to avoid corrupting benign data.
_SENSITIVE_BODY_CONTAINS = (
    "password", "passwd", "passphrase", "secret", "token", "apikey", "accesskey",
    "privatekey", "clientsecret", "credential", "authorization",
)
_SENSITIVE_BODY_EXACT = {"pwd", "auth", "otp", "totp", "cvv", "pin"}


def _is_sensitive_body_key(key: Any) -> bool:
    norm = "".join(ch for ch in str(key).lower() if ch.isalnum())
    if norm in _SENSITIVE_BODY_EXACT:
        return True
    return any(marker in norm for marker in _SENSITIVE_BODY_CONTAINS)


def redact_body(value: Any) -> Any:
    """
    Recursively mask credential-bearing fields in a JSON body/response.

    Walks nested objects and arrays; any dict key that looks like a secret
    (password, token, api_key, client_secret, ...) has its value replaced with
    ``REDACTED``. Non-container values pass through unchanged.
    """
    if isinstance(value, dict):
        return {
            k: (REDACTED if _is_sensitive_body_key(k) else redact_body(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_body(item) for item in value]
    return value


# Query-param names that carry secrets in a URL. Reuses the body markers plus
# short bare names common in API URLs (?key=, ?sig=, ?sas=).
_SENSITIVE_QUERY_EXACT = {"key", "sig", "signature", "sas"}


def _is_sensitive_query_key(key: str) -> bool:
    norm = "".join(ch for ch in str(key).lower() if ch.isalnum())
    return norm in _SENSITIVE_QUERY_EXACT or _is_sensitive_body_key(key)


def redact_url(url: Any) -> Any:
    """
    Mask credential-bearing query-string values in a URL.

    The scheme, host, and path are left untouched; only the values of sensitive
    query params (api_key, token, key, sig, ...) are replaced with ``REDACTED``.
    URLs with no query string, or none whose params look sensitive, are returned
    byte-for-byte unchanged.
    """
    if not isinstance(url, str) or "?" not in url:
        return url
    try:
        parts = urlsplit(url)
        if not parts.query:
            return url
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        if not any(_is_sensitive_query_key(k) for k, _ in pairs):
            return url
        redacted = [
            (k, REDACTED if _is_sensitive_query_key(k) else v) for k, v in pairs
        ]
        # safe="*" keeps the REDACTED marker readable (not percent-encoded).
        return urlunsplit(parts._replace(query=urlencode(redacted, safe="*")))
    except Exception:
        return url


# Dict keys under which a stored per-test request payload keeps its headers or
# URL. Functional payloads use {endpoint, method, headers, body}; security
# payloads use e.g. {modified_endpoint, set_headers, set_body, ...}.
_PAYLOAD_HEADER_KEYS = {"headers", "header", "set_header", "set_headers", "add_headers"}
_PAYLOAD_URL_KEYS = {"endpoint", "url", "modified_endpoint", "target"}


def redact_payload(value: Any) -> Any:
    """Mask credentials inside a stored per-test request payload (any shape).

    Header dicts are passed through ``redact_headers``, URL-ish strings through
    ``redact_url``, secret-keyed body fields through the body rules, and every
    other container is walked recursively. Non-container values pass through.
    """
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            lk = str(k).lower()
            if lk in _PAYLOAD_HEADER_KEYS and isinstance(v, dict):
                out[k] = redact_headers(v)
            elif lk in _PAYLOAD_URL_KEYS and isinstance(v, str):
                out[k] = redact_url(v)
            elif _is_sensitive_body_key(k):
                out[k] = REDACTED
            else:
                out[k] = redact_payload(v)
        return out
    if isinstance(value, list):
        return [redact_payload(i) for i in value]
    return value


# Stored execution responses are free text; APIs often echo the caller's
# credentials back (cf. httpbin.org/headers). Responses are never reused as
# request input, so they're masked more broadly than request bodies: on top of
# the body rules, header-style keys (Cookie, Set-Cookie, session ids) and raw
# "Cookie: ..." lines get masked too. The regexes catch bearer tokens and JWTs
# anywhere in the text.
_RESPONSE_EXTRA_KEYS = ("cookie", "set-cookie", "setcookie", "session", "sessionid")
_COOKIE_LINE_RE = re.compile(r"(?im)^((?:set-)?cookie\s*:\s*).+$")
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/]+=*")
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def _redact_response_value(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            lk = str(k).lower()
            if _is_sensitive_body_key(k) or any(m in lk for m in _RESPONSE_EXTRA_KEYS):
                out[k] = REDACTED
            else:
                out[k] = _redact_response_value(v)
        return out
    if isinstance(value, list):
        return [_redact_response_value(i) for i in value]
    return value


def redact_response_text(text: Any) -> Any:
    """Mask credentials in a stored execution response string.

    JSON responses get secret fields masked (body rules plus header-style keys
    like Cookie/Set-Cookie/session); bearer tokens, JWTs, and raw Cookie lines
    are then masked wherever they appear, JSON or not. Non-string input is
    returned unchanged.
    """
    if not isinstance(text, str) or not text:
        return text
    try:
        parsed = json.loads(text)
        text = json.dumps(_redact_response_value(parsed), ensure_ascii=False)
    except (ValueError, TypeError):
        pass
    text = _BEARER_RE.sub(r"\1" + REDACTED, text)
    text = _JWT_RE.sub(REDACTED, text)
    text = _COOKIE_LINE_RE.sub(r"\1" + REDACTED, text)
    return text


def save_session(
    endpoint: str,
    method: str = "GET",
    headers: Optional[Dict[str, Any]] = None,
    body: Optional[Dict[str, Any]] = None,
    sample_response: Optional[Any] = None,
    mode: str = "functional",
    auth_check: Optional[Dict[str, Any]] = None,
    client_id: Optional[str] = None,
    stability: Optional[Dict[str, Any]] = None,
    scan: Optional[Dict[str, Any]] = None,
) -> int:
    """
    Insert a session row and return its id.

    Sensitive values are redacted before storage so credentials never land in the
    database: header values (bearer tokens, API keys, cookies), credential-like
    fields inside the request body and sample response (password, token, ...), and
    secret query-string params in the endpoint URL (?api_key=..., ?sig=...).

    ``auth_check`` holds only header names and the status — never values — so
    it is safe to persist for the history banner.

    ``client_id`` is the anonymous per-browser id (the apitrek_sid cookie) that
    scopes history to the browser that created it — it is a random UUID, never
    an email or account. Rows saved without one (pre-scope data) belong to
    nobody and never appear in anyone's history list.

    ``stability`` and ``scan`` are the generation stability summary and the
    security scan response; both are already masked before they reach here and
    let a history reload rebuild the strip / findings view exactly as they
    looked live.
    """
    with _connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO sessions (endpoint, method, headers_json, body_json,
                                  sample_response_json, created_at, mode,
                                  auth_check_json, client_id, stability_json,
                                  scan_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                redact_url(endpoint),
                method,
                json.dumps(redact_headers(headers)) if headers is not None else None,
                json.dumps(redact_body(body)) if body is not None else None,
                json.dumps(redact_body(sample_response)) if sample_response is not None else None,
                _now(),
                mode,
                json.dumps(auth_check) if auth_check is not None else None,
                client_id,
                json.dumps(stability) if stability is not None else None,
                json.dumps(scan) if scan is not None else None,
            ),
        )
        return int(cursor.lastrowid)


def _db_status(value: Any) -> Any:
    """``expected_status`` as a value SQLite can store: an int as is, a list
    of codes as JSON text ("[200, 429]"), a numeric string as its int, and
    anything else as None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, (list, tuple)):
        return json.dumps(list(value))
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _db_text(value: Any) -> Optional[str]:
    """A text column value: str or None as is, anything else as str()."""
    return value if value is None or isinstance(value, str) else str(value)


def _status_from_db(value: Any) -> Any:
    """Undo ``_db_status``: JSON-list text back into the list of codes."""
    if isinstance(value, str) and value.startswith("["):
        try:
            codes = json.loads(value)
        except ValueError:
            return None
        return codes if isinstance(codes, list) else None
    return value


def save_test_cases(session_id: int, test_cases: List[Dict[str, Any]]) -> int:
    """
    Persist test cases for a session. Each dict may carry:
    category, title, description, expected_status, assertions, payload,
    owasp_category, severity, case_ref. Returns rows inserted.

    ``case_ref`` is the original LLM-assigned case id (e.g. "TC-POS-01"); it lets
    stored execution results be matched back to their cases on history reload.

    Every column value is made storable first (see ``_db_status`` and
    ``_db_text``): one odd value from the model, such as a list of expected
    codes, must never fail the insert and drop the whole session.
    """
    rows = [
        (
            session_id,
            _db_text(tc.get("category")),
            _db_text(tc.get("title")),
            _db_text(tc.get("description")),
            _db_status(tc.get("expected_status")),
            json.dumps(tc.get("assertions")) if tc.get("assertions") is not None else None,
            json.dumps(redact_payload(tc.get("payload"))) if tc.get("payload") is not None else None,
            _db_text(tc.get("owasp_category")),
            _db_text(tc.get("severity")),
            _db_text(tc.get("case_ref")),
        )
        for tc in test_cases
    ]
    if not rows:
        return 0
    with _connect() as conn:
        conn.executemany(
            """
            INSERT INTO test_cases (session_id, category, title, description,
                                    expected_status, assertions_json, payload_json,
                                    owasp_category, severity, case_ref)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    return len(rows)


def _redact_assertion_results(results: Any) -> Any:
    """Mask credential-bearing URL query params inside stored check text.

    ``detail`` strings contain the "Request sent" line, which includes the
    URL — secrets in the query string (?api_key=...) must not reach disk.
    Values themselves are never present (the runner logs header names only),
    so masking the URL is sufficient.
    """
    if not isinstance(results, list):
        return None
    out = []
    for entry in results:
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        for key in ("assertion", "detail"):
            if isinstance(item.get(key), str):
                item[key] = redact_url(item[key])
        out.append(item)
    return out


def save_execution_results(session_id: int, results: List[Dict[str, Any]]) -> int:
    """Persist execution results for a session. Returns rows inserted."""
    now = _now()

    def _row(r: Dict[str, Any]):
        checks = _redact_assertion_results(r.get("assertion_results"))
        return (
            session_id,
            str(r.get("test_case_id", "")),
            1 if r.get("passed") else 0,
            r.get("actual_status"),
            redact_response_text(r.get("actual_response_preview") or r.get("actual_response")),
            # Client error strings can echo the request URL — mask any
            # query-string secrets before they reach disk.
            redact_url(r.get("error_message")),
            r.get("duration_ms"),
            now,
            r.get("outcome"),
            json.dumps(checks) if checks else None,
        )

    rows = [_row(r) for r in results]
    if not rows:
        return 0
    with _connect() as conn:
        conn.executemany(
            """
            INSERT INTO execution_results (session_id, test_case_id, passed,
                                           actual_status, actual_response,
                                           error_message, duration_ms, executed_at,
                                           outcome, assertion_results_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
    return len(rows)


# Only each test case's latest result counts, the same way a reload shows
# it: a rerun replaces the earlier outcome instead of adding to the total.
# Legacy rows saved without an id can't be told apart, so each one counts.
_LATEST_RESULT = """(e.test_case_id = '' OR e.id = (
    SELECT MAX(e2.id) FROM execution_results e2
     WHERE e2.session_id = e.session_id AND e2.test_case_id = e.test_case_id))"""


def get_recent_sessions(
    limit: int = 20, client_id: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Return the most recent sessions with pass/fail aggregates.

    ``client_id`` scopes the list to one browser (its anonymous apitrek_sid):
    a visitor must never see endpoints another visitor tested. Rows saved
    without a client_id belong to nobody and stay out of every list, so a
    caller that handles web requests must always pass the caller's id.
    ``None`` means no filter and is for internal/test use only.
    """
    sql = """
            SELECT s.id, s.endpoint, s.method, s.created_at, s.mode, s.scan_json,
                   (SELECT COUNT(*) FROM test_cases t WHERE t.session_id = s.id) AS test_count,
                   (SELECT COUNT(*) FROM execution_results e
                     WHERE e.session_id = s.id AND {latest}
                       AND COALESCE(e.outcome, CASE WHEN e.passed = 1 THEN 'passed'
                                                    ELSE 'failed' END) = 'passed') AS passed_count,
                   (SELECT COUNT(*) FROM execution_results e
                     WHERE e.session_id = s.id AND {latest}) AS executed_count
            FROM sessions s
        """.format(latest=_LATEST_RESULT)
    params: tuple = (limit,)
    if client_id is not None:
        sql += " WHERE s.client_id = ?"
        params = (client_id, limit)
    sql += " ORDER BY s.id DESC LIMIT ?"
    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    sessions = []
    for row in rows:
        item = dict(row)
        scan_json = item.pop("scan_json", None)
        # Agent Readiness rows show their score in the list ("score 58").
        if item.get("mode") == "agent":
            try:
                item["score"] = (json.loads(scan_json) or {}).get("score") if scan_json else None
            except (ValueError, TypeError):
                item["score"] = None
        sessions.append(item)
    return sessions


def get_session(
    session_id: int, client_id: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Return one session with its test cases and execution results, or None.

    When ``client_id`` is given, the session must belong to that browser —
    anyone else's (or an ownerless legacy row) returns None so the route can
    answer 404, which keeps session ids from being guessable across visitors.
    """
    sql = "SELECT * FROM sessions WHERE id = ?"
    params: tuple = (session_id,)
    if client_id is not None:
        sql += " AND client_id = ?"
        params = (session_id, client_id)
    with _connect() as conn:
        session_row = conn.execute(sql, params).fetchone()
        if session_row is None:
            return None
        test_cases = conn.execute(
            "SELECT * FROM test_cases WHERE session_id = ? ORDER BY id", (session_id,)
        ).fetchall()
        results = conn.execute(
            "SELECT * FROM execution_results WHERE session_id = ? ORDER BY id",
            (session_id,),
        ).fetchall()

    session = dict(session_row)
    for key in ("headers_json", "body_json", "sample_response_json"):
        if session.get(key):
            session[key.replace("_json", "")] = json.loads(session[key])
        else:
            session[key.replace("_json", "")] = None

    # Rows saved before the auth_check column existed simply have no banner.
    if session.get("auth_check_json"):
        try:
            session["auth_check"] = json.loads(session["auth_check_json"])
        except (ValueError, TypeError):
            session["auth_check"] = None
    else:
        session["auth_check"] = None

    # Stability summary / security scan response: persisted so a history
    # reload rebuilds the strip and the findings view, not just the form.
    for key in ("stability_json", "scan_json"):
        target = key.replace("_json", "")
        if session.get(key):
            try:
                session[target] = json.loads(session[key])
            except (ValueError, TypeError):
                session[target] = None
        else:
            session[target] = None

    def _decode_case(row: sqlite3.Row) -> Dict[str, Any]:
        case = dict(row)
        case["assertions"] = json.loads(case["assertions_json"]) if case.get("assertions_json") else []
        case["payload"] = json.loads(case["payload_json"]) if case.get("payload_json") else None
        case["expected_status"] = _status_from_db(case.get("expected_status"))
        return case

    session["test_cases"] = [_decode_case(row) for row in test_cases]
    restored_results = []
    for row in results:
        result = dict(row)
        # Rows saved before the outcome column existed fall back to the
        # boolean: passed -> "passed", anything else -> "failed".
        if not result.get("outcome"):
            result["outcome"] = "passed" if result.get("passed") else "failed"
        # Rows saved before assertion detail was persisted simply restore
        # with no per-check breakdown (scorecard shows the not-run state).
        raw_checks = result.get("assertion_results_json")
        if raw_checks:
            try:
                parsed_checks = json.loads(raw_checks)
            except (ValueError, TypeError):
                parsed_checks = []
            result["assertion_results"] = (
                parsed_checks if isinstance(parsed_checks, list) else []
            )
        else:
            result["assertion_results"] = []
        restored_results.append(result)
    session["execution_results"] = restored_results
    return session


def delete_session(session_id: int) -> bool:
    """Delete a session (cascades to its rows). Returns True if it existed."""
    with _connect() as conn:
        cursor = conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        return cursor.rowcount > 0

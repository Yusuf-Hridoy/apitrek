"""
Unit tests for the core.security_scanner module.
"""
import ipaddress
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
import requests
from core.security_scanner import (
    OWASP_CATEGORIES,
    calculate_risk_score,
    detect_auth_context,
    execute_security_test,
    generate_security_tests,
)

ENDPOINT = "https://api.example.com/users/1"


# The route tests below target public-looking URLs whose hosts don't need to
# resolve — stub the guard's DNS lookup so they run fully offline. Named
# hosts get a public IP; literal IPs still go through real resolution (no
# DNS involved) so blocked-target tests keep working. Kept module-local on
# purpose: tests/test_url_guard.py must keep testing real resolution
# behavior, including private/loopback blocking.
@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    from core import url_guard
    real_resolve = url_guard._resolve_all_ips

    def _resolve(host, port):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return ["93.184.216.34"]
        return real_resolve(host, port)

    monkeypatch.setattr("core.url_guard._resolve_all_ips", _resolve)


def _resp(status=200, text="{}", headers=None):
    response = MagicMock()
    response.status_code = status
    response.text = text
    response.headers = headers or {}
    return response


# --- generate_security_tests ---

def test_generates_bola_tests_for_numeric_id():
    tests = generate_security_tests(ENDPOINT, "GET")
    bola = [t for t in tests if t["owasp_category"].startswith("API1:2023")]
    assert len(bola) == 2
    urls = {t["payload"]["modified_endpoint"] for t in bola}
    assert "https://api.example.com/users/2" in urls
    assert "https://api.example.com/users/99999" in urls
    assert all(t["severity"] == "Critical" for t in bola)


def test_no_bola_tests_without_numeric_id():
    tests = generate_security_tests("https://api.example.com/profile", "GET")
    assert not [t for t in tests if t["owasp_category"].startswith("API1:2023")]


def test_always_generates_auth_and_misconfig_tests():
    tests = generate_security_tests(ENDPOINT, "GET")
    categories = {t["owasp_category"].split(" - ")[0] for t in tests}
    assert {"API2:2023", "API5:2023", "API6:2023", "API8:2023"} <= categories


def test_method_override_only_for_get():
    # Round 11: tested with the override header on the user's GET, never a
    # real DELETE.
    get_tests = generate_security_tests(ENDPOINT, "GET")
    assert any(t["payload"].get("set_headers", {}).get("X-HTTP-Method-Override") == "DELETE"
               for t in get_tests)
    assert not any(t["payload"].get("method_override") for t in get_tests)
    post_tests = generate_security_tests(ENDPOINT, "POST")
    assert not any(t["payload"].get("method_override") for t in post_tests)
    assert not any(t["payload"].get("check") == "method_override_header" for t in post_tests)


def test_idempotency_test_only_for_write_methods():
    post_tests = generate_security_tests(ENDPOINT, "POST", body={"a": 1})
    assert any(t["id"] == "SEC-API6-02" for t in post_tests)
    get_tests = generate_security_tests(ENDPOINT, "GET")
    assert not any(t["id"] == "SEC-API6-02" for t in get_tests)


def test_ssrf_tests_only_for_urlish_params():
    plain = generate_security_tests(ENDPOINT, "GET")
    assert not [t for t in plain if t["owasp_category"].startswith("API7:2023")]

    with_param = generate_security_tests(
        "https://api.example.com/fetch?url=https://x.com", "GET"
    )
    ssrf = [t for t in with_param if t["owasp_category"].startswith("API7:2023")]
    assert ssrf
    # Probes must be safe: localhost references only
    assert all("127.0.0.1" in t["payload"]["set_param"]["value"] for t in ssrf)


def test_ssrf_detects_body_url_fields():
    tests = generate_security_tests(
        "https://api.example.com/import", "POST", body={"webhook": "https://x.com/hook"}
    )
    ssrf = [t for t in tests if t["owasp_category"].startswith("API7:2023")]
    assert ssrf and ssrf[0]["payload"]["set_param"]["location"] == "body"


def test_all_tests_have_required_shape():
    for t in generate_security_tests(ENDPOINT, "GET"):
        assert set(t) == {
            "id", "owasp_category", "severity", "title", "description",
            "payload", "expected_status", "remediation",
        }
        assert t["severity"] in ("Critical", "High", "Medium", "Low")


# --- execute_security_test ---

@patch("core.security_scanner.safe_request")
def test_vulnerable_when_protected_endpoint_returns_200(mock_request):
    mock_request.return_value = _resp(status=200, text='{"data": "secret"}')
    test = {
        "id": "SEC-API2-01", "owasp_category": "API2:2023 - Broken Authentication",
        "severity": "Critical", "title": "No token", "payload": {"remove_headers": ["Authorization"]},
        "expected_status": 401, "remediation": "fix",
    }
    result = execute_security_test(test, ENDPOINT, "GET",
                                   headers={"Authorization": "Bearer real"})
    assert result["finding"] == "Vulnerable"
    assert result["vulnerable"] is True
    assert result["actual_status"] == 200
    # Authorization header was removed from the outgoing request
    _, kwargs = mock_request.call_args
    assert "Authorization" not in kwargs["headers"]


@patch("core.security_scanner.safe_request")
def test_secure_when_unauthorized_returned(mock_request):
    mock_request.return_value = _resp(status=401)
    test = {
        "id": "SEC-API2-02", "owasp_category": "API2:2023 - Broken Authentication",
        "severity": "High", "title": "Bad token",
        "payload": {"set_headers": {"Authorization": "Bearer invalid.token.value"}},
        "expected_status": 401, "remediation": "fix",
    }
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["finding"] == "Secure"
    assert result["vulnerable"] is False


@patch("core.security_scanner.safe_request")
def test_error_on_server_error(mock_request):
    mock_request.return_value = _resp(status=500)
    test = {
        "id": "T", "owasp_category": "API2:2023 - Broken Authentication",
        "severity": "High", "title": "t", "payload": {},
        "expected_status": 401, "remediation": "fix",
    }
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["finding"] == "Error"
    assert result["vulnerable"] is False


@patch("core.security_scanner.safe_request")
def test_network_failure_returns_error_finding(mock_request):
    mock_request.side_effect = requests.exceptions.ConnectionError("down")
    test = {"id": "T", "owasp_category": "API8:2023 - Security Misconfiguration",
            "severity": "Low", "title": "t", "payload": {}, "expected_status": 200,
            "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["finding"] == "Error"
    assert result["error_message"]
    assert result["actual_status"] == 0


@patch("core.security_scanner.safe_request")
def test_rate_limit_secure_when_any_429(mock_request):
    mock_request.side_effect = [_resp(status=200) for _ in range(14)] + [_resp(status=429)]
    test = {"id": "SEC-API6-01", "owasp_category": "API6:2023 - ...", "severity": "Medium",
            "title": "rate", "payload": {"repeat": 15}, "expected_status": 429, "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["finding"] == "Secure"
    assert result["finding_reason"]
    assert mock_request.call_count == 15


@patch("core.security_scanner.safe_request")
def test_rate_limit_needs_review_when_never_throttled(mock_request):
    mock_request.return_value = _resp(status=200)
    test = {"id": "SEC-API6-01", "owasp_category": "API6:2023 - ...", "severity": "Medium",
            "title": "rate", "payload": {"repeat": 15}, "expected_status": 429, "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["finding"] == "Needs Review"
    assert result["finding_reason"]
    assert result["finding"] != "Vulnerable"


@patch("core.security_scanner.safe_request")
def test_idempotency_duplicate_201_is_needs_review_not_vulnerable(mock_request):
    """SEC-API6-02: an accepted duplicate write is not a vulnerability."""
    mock_request.side_effect = [_resp(status=201), _resp(status=201)]
    test = {"id": "SEC-API6-02", "owasp_category": "API6:2023 - ...", "severity": "Low",
            "title": "idem", "payload": {"repeat": 2}, "expected_status": 409, "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "POST", body={"a": 1})
    assert result["finding"] == "Needs Review"
    assert result["finding"] != "Vulnerable"
    assert result["vulnerable"] is False
    assert "not a vulnerability" in result["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_idempotency_409_is_secure(mock_request):
    mock_request.side_effect = [_resp(status=201), _resp(status=409)]
    test = {"id": "SEC-API6-02", "owasp_category": "API6:2023 - ...", "severity": "Low",
            "title": "idem", "payload": {"repeat": 2}, "expected_status": 409, "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "POST", body={"a": 1})
    assert result["finding"] == "Secure"
    assert result["vulnerable"] is False


@patch("core.security_scanner.safe_request")
def test_security_headers_check(mock_request):
    mock_request.return_value = _resp(status=200, headers={"x-frame-options": "DENY"})
    test = {"id": "SEC-API8-02", "owasp_category": "API8:2023 - ...", "severity": "Medium",
            "title": "headers", "payload": {"check": "security_headers"},
            "expected_status": 200, "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["finding"] == "Vulnerable"  # most headers missing
    # The reason names the missing headers (shown in the UI instead of a status code)
    assert "content-security-policy" in result["finding_reason"]
    assert "strict-transport-security" in result["finding_reason"]

    mock_request.return_value = _resp(status=200, headers={
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'self'",
        "X-Content-Type-Options": "nosniff",
        "Strict-Transport-Security": "max-age=63072000",
    })
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["finding"] == "Secure"


@patch("core.security_scanner.safe_request")
def test_error_disclosure_check(mock_request):
    mock_request.return_value = _resp(status=400, text="Traceback (most recent call last): ...")
    test = {"id": "SEC-API8-01", "owasp_category": "API8:2023 - ...", "severity": "Medium",
            "title": "disclosure", "payload": {"check": "error_disclosure", "raw_body": "{bad,,"},
            "expected_status": 400, "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "POST")
    assert result["finding"] == "Vulnerable"
    # Raw malformed body was sent as data
    _, kwargs = mock_request.call_args
    assert kwargs["data"] == "{bad,,"


@patch("core.security_scanner.safe_request")
def test_ssrf_query_param_applied(mock_request):
    # The probe request is first; baseline is fetched second during classification.
    mock_request.return_value = _resp(status=400)
    test = {"id": "SEC-API7-01", "owasp_category": "API7:2023 - ...", "severity": "High",
            "title": "ssrf",
            "payload": {"set_param": {"location": "query", "name": "url", "value": "http://127.0.0.1/"}},
            "expected_status": 400, "remediation": "fix"}
    execute_security_test(test, "https://api.example.com/fetch?url=https://x.com", "GET")
    # First call is the probe; second call is the baseline differential fetch.
    args, _ = mock_request.call_args_list[0]
    assert "url=http%3A%2F%2F127.0.0.1%2F" in args[1]


@patch("core.security_scanner.safe_request")
def test_ssrf_vulnerable_on_body_signal(mock_request):
    probe = _resp(status=200, text="connection refused while fetching http://127.0.0.1/")
    baseline = _resp(status=200, text="normal public response")
    mock_request.side_effect = [probe, baseline]
    test = {"id": "SEC-API7-01", "owasp_category": "API7:2023 - SSRF", "severity": "High",
            "title": "ssrf",
            "payload": {"set_param": {"location": "query", "name": "url", "value": "http://127.0.0.1/"}},
            "expected_status": 400, "remediation": "fix"}
    result = execute_security_test(test, "https://api.example.com/fetch?url=https://x.com", "GET")
    assert result["finding"] == "Vulnerable"
    assert "internal-fetch evidence" in result["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_ssrf_secure_when_param_rejected(mock_request):
    probe = _resp(status=400, text="invalid url parameter")
    baseline = _resp(status=200, text="normal")
    mock_request.side_effect = [probe, baseline]
    test = {"id": "SEC-API7-01", "owasp_category": "API7:2023 - SSRF", "severity": "High",
            "title": "ssrf",
            "payload": {"set_param": {"location": "query", "name": "url", "value": "http://127.0.0.1/"}},
            "expected_status": 400, "remediation": "fix"}
    result = execute_security_test(test, "https://api.example.com/fetch?url=https://x.com", "GET")
    assert result["finding"] == "Secure"
    assert "rejected" in result["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_ssrf_needs_review_when_no_signal(mock_request):
    probe = _resp(status=200, text="normal")
    baseline = _resp(status=200, text="normal")
    mock_request.side_effect = [probe, baseline]
    test = {"id": "SEC-API7-01", "owasp_category": "API7:2023 - SSRF", "severity": "High",
            "title": "ssrf",
            "payload": {"set_param": {"location": "query", "name": "url", "value": "http://127.0.0.1/"}},
            "expected_status": 400, "remediation": "fix"}
    result = execute_security_test(test, "https://api.example.com/fetch?url=https://x.com", "GET")
    assert result["finding"] == "Needs Review"
    assert "out-of-band" in result["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_ssrf_500_is_needs_review_not_error(mock_request):
    probe = _resp(status=500, text="internal server error")
    baseline = _resp(status=200, text="normal")
    mock_request.side_effect = [probe, baseline]
    test = {"id": "SEC-API7-01", "owasp_category": "API7:2023 - SSRF", "severity": "High",
            "title": "ssrf",
            "payload": {"set_param": {"location": "query", "name": "url", "value": "http://127.0.0.1/"}},
            "expected_status": 400, "remediation": "fix"}
    result = execute_security_test(test, "https://api.example.com/fetch?url=https://x.com", "GET")
    assert result["finding"] == "Needs Review"
    assert result["finding"] != "Error"


@patch("core.security_scanner.safe_request")
def test_bfla_vulnerable_on_200(mock_request):
    mock_request.return_value = _resp(status=200)
    test = {"id": "SEC-API5-01", "owasp_category": "API5:2023 - BFLA", "severity": "High",
            "title": "admin", "payload": {"modified_endpoint": "https://api.example.com/admin/users/1"},
            "expected_status": 403, "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["finding"] == "Vulnerable"
    assert "non-admin credentials" in result["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_bfla_secure_on_403(mock_request):
    mock_request.return_value = _resp(status=403)
    test = {"id": "SEC-API5-01", "owasp_category": "API5:2023 - BFLA", "severity": "High",
            "title": "admin", "payload": {"modified_endpoint": "https://api.example.com/admin/users/1"},
            "expected_status": 403, "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["finding"] == "Secure"
    assert "denied" in result["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_bfla_needs_review_on_404(mock_request):
    mock_request.return_value = _resp(status=404)
    test = {"id": "SEC-API5-01", "owasp_category": "API5:2023 - BFLA", "severity": "High",
            "title": "admin", "payload": {"modified_endpoint": "https://api.example.com/admin/users/1"},
            "expected_status": 403, "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["finding"] == "Needs Review"
    assert result["finding"] != "Secure"
    assert "404" in result["finding_reason"]


# --- calculate_risk_score ---

def _finding(severity, vulnerable=True):
    return {"severity": severity, "vulnerable": vulnerable}


def test_risk_score_weights():
    findings = [_finding("Critical"), _finding("High"), _finding("Medium"), _finding("Low")]
    assert calculate_risk_score(findings) == 25 + 15 + 8 + 3


def test_risk_score_ignores_secure_findings():
    findings = [_finding("Critical", vulnerable=False), _finding("Low")]
    assert calculate_risk_score(findings) == 3


def test_risk_score_capped_at_100():
    findings = [_finding("Critical") for _ in range(10)]
    assert calculate_risk_score(findings) == 100


def test_risk_score_empty():
    assert calculate_risk_score([]) == 0


def test_needs_review_contributes_zero_risk_score():
    findings = [
        {"severity": "High", "vulnerable": False, "finding": "Needs Review"},
        {"severity": "Medium", "vulnerable": False, "finding": "Needs Review"},
    ]
    assert calculate_risk_score(findings) == 0


# --- auth applicability (scan_context) ---

def _auth_test(test_id="SEC-API2-01"):
    return {"id": test_id, "owasp_category": "API2:2023 - Broken Authentication",
            "severity": "High", "title": "No token",
            "payload": {"remove_headers": ["Authorization"]},
            "expected_status": 401, "remediation": "fix"}


@patch("core.security_scanner.safe_request")
def test_auth_finding_needs_review_on_public_endpoint(mock_request):
    """No auth layer detected -> auth findings are not applicable, not vulnerable."""
    mock_request.return_value = _resp(status=201)
    result = execute_security_test(
        _auth_test(), ENDPOINT, "POST", body={"a": 1},
        scan_context={"endpoint_is_public": True, "baseline_status": 201},
    )
    assert result["finding"] == "Needs Review"
    assert result["finding"] != "Vulnerable"
    assert result["vulnerable"] is False
    assert "no authentication" in result["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_auth_finding_secure_on_rejection_even_when_public(mock_request):
    """A correct 401/403 is evidence the control works — Secure even when the
    baseline says the endpoint is public (with an optional-auth note)."""
    mock_request.return_value = _resp(status=401)
    result = execute_security_test(
        _auth_test(), ENDPOINT, "GET",
        scan_context={"endpoint_is_public": True, "baseline_status": 200},
    )
    assert result["finding"] == "Secure"
    assert result["vulnerable"] is False
    assert "authentication looks optional" in result["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_auth_finding_secure_on_rejection_without_optional_auth_note(mock_request):
    """Not public: a rejection is just Secure, no optional-auth note."""
    mock_request.return_value = _resp(status=403)
    result = execute_security_test(
        _auth_test(), ENDPOINT, "GET",
        scan_context={"endpoint_is_public": False, "baseline_status": 401},
    )
    assert result["finding"] == "Secure"
    assert "authentication looks optional" not in result["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_auth_finding_vulnerable_on_201_when_auth_required(mock_request):
    """A 201 (not just 200) without credentials on a protected endpoint is Vulnerable."""
    mock_request.return_value = _resp(status=201)
    result = execute_security_test(
        _auth_test(), ENDPOINT, "POST", body={"a": 1},
        scan_context={"endpoint_is_public": False, "baseline_status": 401},
    )
    assert result["finding"] == "Vulnerable"
    assert result["vulnerable"] is True


@patch("core.security_scanner.safe_request")
def test_auth_finding_secure_on_401_when_not_public(mock_request):
    mock_request.return_value = _resp(status=401)
    for ctx in ({"endpoint_is_public": False}, None):
        result = execute_security_test(_auth_test(), ENDPOINT, "GET", scan_context=ctx)
        assert result["finding"] == "Secure", f"scan_context={ctx}"


def test_missing_auth_base_severity_is_high_not_critical():
    tests = generate_security_tests(ENDPOINT, "GET")
    api2_01 = next(t for t in tests if t["id"] == "SEC-API2-01")
    assert api2_01["severity"] == "High"


# --- display data sent to the frontend ---

@patch("core.security_scanner.safe_request")
def test_finding_includes_expected_status_and_check_kind(mock_request):
    mock_request.return_value = _resp(status=200, headers={"x-frame-options": "DENY"})
    test = {"id": "SEC-API8-02", "owasp_category": "API8:2023 - ...", "severity": "Medium",
            "title": "headers", "payload": {"check": "security_headers"},
            "expected_status": 200, "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["expected_status"] == 200
    assert result["check_kind"] == "security_headers"

    # Error findings carry the same display fields (check_kind None when not a
    # content-based check).
    mock_request.side_effect = requests.exceptions.ConnectionError("down")
    test = {"id": "SEC-API2-01", "owasp_category": "API2:2023 - ...", "severity": "High",
            "title": "t", "payload": {}, "expected_status": 401, "remediation": "fix"}
    result = execute_security_test(test, ENDPOINT, "GET")
    assert result["expected_status"] == 401
    assert result["check_kind"] is None


# --- auth baseline detection ---

@patch("core.security_scanner.safe_request")
def test_detect_auth_context_public_when_baseline_2xx_without_auth_header(mock_request):
    mock_request.return_value = _resp(status=200)
    ctx = detect_auth_context(ENDPOINT, "GET", headers=None)
    assert ctx["state"] == "public"
    assert ctx["endpoint_is_public"] is True
    assert ctx["baseline_status"] == 200
    assert ctx["credential_headers"] == []


@patch("core.security_scanner.safe_request")
def test_detect_auth_context_authenticated_with_cookie_header(mock_request):
    # Cookie/API-key logins count as credentials — not "public".
    mock_request.return_value = _resp(status=200)
    ctx = detect_auth_context(ENDPOINT, "GET", headers={"Cookie": "token=abc123"})
    assert ctx["state"] == "authenticated"
    assert ctx["endpoint_is_public"] is False
    assert ctx["credential_headers"] == ["Cookie"]
    assert ctx["baseline_status"] == 200


@patch("core.security_scanner.safe_request")
def test_detect_auth_context_authenticated_with_api_key_header(mock_request):
    mock_request.return_value = _resp(status=200)
    ctx = detect_auth_context(ENDPOINT, "GET", headers={"X-Api-Key": "k"})
    assert ctx["state"] == "authenticated"
    assert ctx["endpoint_is_public"] is False


@patch("core.security_scanner.safe_request")
def test_detect_auth_context_not_public_when_baseline_rejected(mock_request):
    mock_request.return_value = _resp(status=401)
    ctx = detect_auth_context(ENDPOINT, "GET")
    assert ctx["state"] == "required"
    assert ctx["endpoint_is_public"] is False
    assert ctx["baseline_status"] == 401


@patch("core.security_scanner.safe_request")
def test_detect_auth_context_rejected_with_cookie_header(mock_request):
    mock_request.return_value = _resp(status=403)
    ctx = detect_auth_context(ENDPOINT, "GET", headers={"Cookie": "token=abc123"})
    assert ctx["state"] == "rejected"
    assert ctx["endpoint_is_public"] is False


@patch("core.security_scanner.safe_request")
def test_detect_auth_context_unknown_when_no_response(mock_request):
    mock_request.side_effect = requests.exceptions.ConnectionError("down")
    ctx = detect_auth_context(ENDPOINT, "GET", headers={"Cookie": "a=b"})
    assert ctx["state"] == "unknown"
    assert ctx["status"] is None
    assert ctx["baseline_status"] is None
    assert ctx["credential_headers"] == ["Cookie"]


@patch("core.security_scanner.safe_request")
def test_detect_auth_context_not_public_when_user_supplies_auth(mock_request):
    # 2xx with the user's own credentials means auth may well be enforced —
    # don't call it public.
    mock_request.return_value = _resp(status=200)
    ctx = detect_auth_context(ENDPOINT, "GET", headers={"Authorization": "Bearer real"})
    assert ctx["endpoint_is_public"] is False


@patch("core.security_scanner.safe_request")
def test_detect_auth_context_fires_exactly_one_baseline_request(mock_request):
    mock_request.return_value = _resp(status=200)
    detect_auth_context(ENDPOINT, "POST", body={"a": 1})
    assert mock_request.call_count == 1


@patch("core.security_scanner.safe_request")
def test_auth_tests_do_not_fire_extra_baseline_requests(mock_request):
    """API2 tests reuse the scan-wide context; only the SSRF checks baseline."""
    mock_request.return_value = _resp(status=201)
    test = _auth_test()
    execute_security_test(test, ENDPOINT, "POST", body={"a": 1},
                          scan_context={"endpoint_is_public": True, "baseline_status": 201})
    # repeat defaults to 1 -> exactly one request, no hidden baseline call
    assert mock_request.call_count == 1


# --- API2 probes follow the credential headers the user actually sent --------

def test_api2_probes_default_to_authorization_without_credentials():
    tests = generate_security_tests(ENDPOINT, "GET", headers=None)
    api2 = {t["id"]: t for t in tests if t["id"].startswith("SEC-API2")}
    assert api2["SEC-API2-01"]["payload"]["remove_headers"] == ["Authorization"]
    assert api2["SEC-API2-02"]["payload"]["set_headers"] == {
        "Authorization": "Bearer invalid.token.value"
    }
    assert api2["SEC-API2-03"]["payload"]["set_headers"] == {
        "Authorization": "NotBearer ##%%"
    }


def test_api2_probes_target_cookie_login():
    tests = generate_security_tests(ENDPOINT, "GET", headers={"Cookie": "token=REAL"})
    api2 = {t["id"]: t for t in tests if t["id"].startswith("SEC-API2")}
    # "No credentials" removes the Cookie — otherwise the probe stays logged in.
    assert api2["SEC-API2-01"]["payload"]["remove_headers"] == ["Cookie"]
    assert api2["SEC-API2-02"]["payload"]["set_headers"] == {"Cookie": "token=invalid.value"}
    assert api2["SEC-API2-03"]["payload"]["set_headers"] == {"Cookie": "token=##%%"}


def test_api2_probes_cover_mixed_credentials():
    tests = generate_security_tests(
        ENDPOINT, "GET", headers={"Cookie": "token=REAL", "Authorization": "Bearer R"}
    )
    api2 = {t["id"]: t for t in tests if t["id"].startswith("SEC-API2")}
    assert set(api2["SEC-API2-01"]["payload"]["remove_headers"]) == {"Cookie", "Authorization"}
    assert set(api2["SEC-API2-02"]["payload"]["set_headers"]) == {"Cookie", "Authorization"}


@patch("core.security_scanner.safe_request")
def test_api2_no_cookie_probe_sends_no_cookie(mock_request):
    # Cookie-login API: removing the Cookie must actually log the probe out.
    mock_request.return_value = _resp(status=403)
    test = generate_security_tests(ENDPOINT, "GET", headers={"Cookie": "token=REAL"})
    probe = next(t for t in test if t["id"] == "SEC-API2-01")
    result = execute_security_test(probe, ENDPOINT, "GET",
                                   headers={"Cookie": "token=REAL"})
    _, kwargs = mock_request.call_args
    assert "Cookie" not in kwargs["headers"]
    assert result["finding"] == "Secure"


@patch("core.security_scanner.safe_request")
def test_api2_invalid_cookie_probe_sends_invalid_cookie(mock_request):
    mock_request.return_value = _resp(status=403)
    test = generate_security_tests(ENDPOINT, "GET", headers={"Cookie": "token=REAL"})
    probe = next(t for t in test if t["id"] == "SEC-API2-02")
    result = execute_security_test(probe, ENDPOINT, "GET",
                                   headers={"Cookie": "token=REAL"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Cookie"] == "token=invalid.value"
    assert result["finding"] == "Secure"


# --- access-test verdicts by auth state ---------------------------------------

def _access_test(test_id="SEC-API2-02", expected=401, payload=None):
    return {
        "id": test_id, "owasp_category": "API2:2023 - Broken Authentication",
        "severity": "High", "title": "Bad token",
        "payload": payload if payload is not None else {"set_headers": {"Authorization": "Bearer invalid"}},
        "expected_status": expected, "remediation": "fix",
    }

_REJECTED_CTX = {"state": "rejected", "status": 403, "credential_headers": ["Cookie"],
                 "endpoint_is_public": False, "baseline_status": 403}
_REQUIRED_CTX = {"state": "required", "status": 401, "credential_headers": [],
                 "endpoint_is_public": False, "baseline_status": 401}
_AUTHENTICATED_CTX = {"state": "authenticated", "status": 200, "credential_headers": ["Authorization"],
                      "endpoint_is_public": False, "baseline_status": 200}


@patch("core.security_scanner.safe_request")
def test_rejected_token_api1_api2_api5_all_need_review(mock_request):
    mock_request.return_value = _resp(status=403)
    ctx = _REJECTED_CTX
    api2 = execute_security_test(_access_test("SEC-API2-02"), ENDPOINT, "GET",
                                 headers={"Cookie": "token=abc"}, scan_context=ctx)
    assert api2["finding"] == "Needs Review"
    assert "proves nothing" in api2["finding_reason"]

    api1 = execute_security_test(
        _access_test("SEC-API1-01", expected=403,
                     payload={"modified_endpoint": "https://api.example.com/users/2"}),
        ENDPOINT, "GET", headers={"Cookie": "token=abc"}, scan_context=ctx)
    assert api1["finding"] == "Needs Review"
    assert "proves nothing" in api1["finding_reason"]

    api5 = execute_security_test(
        _access_test("SEC-API5-01", expected=403,
                     payload={"modified_endpoint": "https://api.example.com/admin/users/1"}),
        ENDPOINT, "GET", headers={"Cookie": "token=abc"}, scan_context=ctx)
    assert api5["finding"] == "Needs Review"
    assert "proves nothing" in api5["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_rejected_token_access_test_2xx_still_needs_review_not_vulnerable(mock_request):
    # Even a "successful" attack result proves nothing when the token is dead.
    mock_request.return_value = _resp(status=200, text='{"data": "x"}')
    result = execute_security_test(_access_test("SEC-API2-01", payload={"remove_headers": ["Authorization"]}),
                                   ENDPOINT, "GET", scan_context=_REJECTED_CTX)
    assert result["finding"] == "Needs Review"
    assert result["vulnerable"] is False
    assert "proves nothing" in result["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_rejected_token_header_checks_unaffected(mock_request):
    # API8 (security headers) is not an access test — real verdicts stand.
    mock_request.return_value = _resp(status=200, headers={})
    test = {
        "id": "SEC-API8-02", "owasp_category": "API8:2023 - Security Misconfiguration",
        "severity": "Medium", "title": "Missing headers",
        "payload": {"check": "security_headers"}, "expected_status": 200, "remediation": "fix",
    }
    result = execute_security_test(test, ENDPOINT, "GET", scan_context=_REJECTED_CTX)
    assert result["finding"] == "Vulnerable"
    assert "Missing headers" in result["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_required_state_api2_keeps_real_verdicts(mock_request):
    mock_request.return_value = _resp(status=401)
    result = execute_security_test(_access_test("SEC-API2-02"), ENDPOINT, "GET",
                                   scan_context=_REQUIRED_CTX)
    assert result["finding"] == "Secure"
    assert result["finding_reason"] == "Request was properly rejected."


@patch("core.security_scanner.safe_request")
def test_required_state_api1_api5_need_working_login(mock_request):
    mock_request.return_value = _resp(status=401)
    ctx = _REQUIRED_CTX
    api1 = execute_security_test(
        _access_test("SEC-API1-01", expected=403,
                     payload={"modified_endpoint": "https://api.example.com/users/2"}),
        ENDPOINT, "GET", scan_context=ctx)
    assert api1["finding"] == "Needs Review"
    assert "needs a working login" in api1["finding_reason"]

    api5 = execute_security_test(
        _access_test("SEC-API5-01", expected=403,
                     payload={"modified_endpoint": "https://api.example.com/admin/users/1"}),
        ENDPOINT, "GET", scan_context=ctx)
    assert api5["finding"] == "Needs Review"
    assert "needs a working login" in api5["finding_reason"]


@patch("core.security_scanner.safe_request")
def test_authenticated_state_access_tests_keep_real_verdicts(mock_request):
    # Real credentials -> a 2xx on an auth probe is a genuine Vulnerable.
    mock_request.return_value = _resp(status=200, text='{"data": "secret"}')
    result = execute_security_test(_access_test("SEC-API2-01", payload={"remove_headers": ["Authorization"]}),
                                   ENDPOINT, "GET", scan_context=_AUTHENTICATED_CTX)
    assert result["finding"] == "Vulnerable"

    mock_request.return_value = _resp(status=401)
    result = execute_security_test(_access_test("SEC-API2-02"), ENDPOINT, "GET",
                                   scan_context=_AUTHENTICATED_CTX)
    assert result["finding"] == "Secure"


@patch("core.security_scanner.safe_request")
def test_public_state_access_tests_regression(mock_request):
    # No credentials anywhere: as before, a rejection on a public endpoint is
    # Secure with the "authentication looks optional" note.
    mock_request.return_value = _resp(status=401)
    ctx = {"state": "public", "status": 200, "credential_headers": [],
           "endpoint_is_public": True, "baseline_status": 200}
    result = execute_security_test(_access_test("SEC-API2-02"), ENDPOINT, "GET",
                                   scan_context=ctx)
    assert result["finding"] == "Secure"
    assert "authentication looks optional" in result["finding_reason"]


# --- not_applicable: selected categories that produce no probes -------------

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402


@pytest.fixture
def client():
    app.state.limiter._limiter.storage.reset()
    return TestClient(app)


def _scan(client, endpoint, method="POST", context=None):
    """Run the scan route with network + persistence patched out."""
    scan_context = context or {
        "state": "authenticated", "status": 200, "credential_headers": ["Authorization"],
        "endpoint_is_public": False, "baseline_status": 200,
    }
    with patch("web.routes.security.detect_auth_context",
               return_value=scan_context), \
         patch("web.routes.security.execute_security_test",
               return_value={"finding": "Secure", "vulnerable": False, "severity": "High",
                             "title": "t", "owasp_category": "API2:2023 - Broken Authentication",
                             "payload_used": {}, "duration_ms": 1}), \
         patch("web.routes.security.save_session", return_value=1), \
         patch("web.routes.security.save_test_cases"):
        res = client.post("/api/security/scan",
                          json={"endpoint": endpoint, "method": method})
    assert res.status_code == 200
    return res.json()


def test_not_applicable_lists_shape_dependent_categories(client):
    """No numeric path ID and no URL-taking parameter -> API1/API7/API10 say so."""
    data = _scan(client, "https://x.com/api/users")
    by_cat = {na["category"]: na["reason"] for na in data["not_applicable"]}
    assert "No numeric ID in the URL path" in by_cat["API1:2023"]
    assert "server-side request forgery can't be probed" in by_cat["API7:2023"]
    assert "redirect/consumption handling can't be probed" in by_cat["API10:2023"]


def test_not_applicable_empty_when_shapes_present(client):
    data = _scan(client, "https://x.com/users/42?callback=https://a.b")
    cats = {na["category"] for na in data["not_applicable"]}
    assert not ({"API1:2023", "API7:2023", "API10:2023"} & cats)


def test_scan_summary_includes_auth_check(client):
    data = _scan(client, "https://x.com/users")
    auth = data["summary"]["auth_check"]
    assert auth == {"state": "authenticated", "status": 200,
                    "credential_headers": ["Authorization"]}
    # Legacy keys still present for older UI code paths.
    assert data["summary"]["endpoint_is_public"] is False
    assert data["summary"]["baseline_status"] == 200


def test_scan_summary_auth_check_rejected_state(client):
    context = {"state": "rejected", "status": 403, "credential_headers": ["Cookie"],
               "endpoint_is_public": False, "baseline_status": 403}
    data = _scan(client, "https://x.com/users", context=context)
    auth = data["summary"]["auth_check"]
    assert auth["state"] == "rejected"
    assert auth["status"] == 403
    assert auth["credential_headers"] == ["Cookie"]


def test_public_scan_marks_api2_not_applicable(client):
    """Public endpoint: API2 probes move to 'not applicable' — out of the
    findings table and the counts — instead of Needs Review."""
    context = {"state": "public", "status": 200, "credential_headers": [],
               "endpoint_is_public": True, "baseline_status": 200}

    def _fake_execute(test, *args, **kwargs):
        return {
            "test_case_id": test["id"], "finding": "Needs Review",
            "vulnerable": False, "severity": test["severity"],
            "title": test["title"], "owasp_category": test["owasp_category"],
            "finding_reason": "r", "payload_used": {}, "duration_ms": 1,
            "actual_status": 200, "remediation": "",
        }

    with patch("web.routes.security.detect_auth_context", return_value=context), \
         patch("web.routes.security.execute_security_test", side_effect=_fake_execute), \
         patch("web.routes.security.save_session", return_value=1), \
         patch("web.routes.security.save_test_cases"):
        res = client.post("/api/security/scan",
                          json={"endpoint": "https://x.com/users", "method": "GET"})
    assert res.status_code == 200
    data = res.json()

    assert not [f for f in data["findings"]
                if str(f.get("test_case_id", "")).startswith("SEC-API2")]
    api2_na = [na for na in data["not_applicable"] if na["category"] == "API2:2023"]
    assert api2_na, "API2 should be listed as not applicable on a public endpoint"
    assert "needs no login" in api2_na[0]["reason"]
    # Only non-API2 findings keep their Needs Review verdict in the counts.
    assert data["summary"]["needs_review_count"] == len(data["findings"])


def test_scan_saves_one_security_session(client):
    from unittest.mock import MagicMock
    save_mock = MagicMock(return_value=1)
    with patch("web.routes.security.detect_auth_context",
               return_value={"state": "authenticated", "status": 200,
                             "credential_headers": ["Authorization"],
                             "endpoint_is_public": False, "baseline_status": 200}), \
         patch("web.routes.security.execute_security_test",
               return_value={"finding": "Secure", "vulnerable": False, "severity": "High",
                             "title": "t", "owasp_category": "API2:2023 - Broken Authentication",
                             "payload_used": {}, "duration_ms": 1}), \
         patch("web.routes.security.save_session", save_mock), \
         patch("web.routes.security.save_test_cases"):
        res = client.post("/api/security/scan",
                          json={"endpoint": "https://x.com/users", "method": "GET"})
    assert res.status_code == 200
    # Exactly one session, in the security bucket — no stray functional row.
    assert save_mock.call_count == 1
    assert save_mock.call_args.kwargs["mode"] == "security"


def test_not_applicable_excluded_from_counts(client):
    data = _scan(client, "https://x.com/api/users")
    # Probes that DID run are counted; not-applicable categories never are.
    assert data["summary"]["total_tests"] == len(data["findings"])
    assert all("API1" not in (f.get("owasp_category") or "") for f in data["findings"])
    assert all("API7" not in (f.get("owasp_category") or "") for f in data["findings"])


# --- /security/plan: accurate request count without sending any -------------

def test_plan_endpoint_counts_requests_without_sending(client):
    payload = {"endpoint": "https://x.com/api/users", "method": "POST"}
    with patch("core.security_scanner.safe_request") as mock_safe_request:
        res = client.post("/api/security/plan", json=payload)
    assert res.status_code == 200
    # POST, no numeric ID, no URL param: API2 x3 + API5 x1 + API6 (15+2) +
    # API8 x2 = 23 probes, plus 1 baseline auth-detection request.
    assert res.json()["request_count"] == 24
    # Planning must never touch the network.
    assert mock_safe_request.call_count == 0


def test_plan_respects_selected_categories(client):
    payload = {"endpoint": "https://x.com/api/users", "method": "GET",
               "categories": ["API6:2023"]}
    res = client.post("/api/security/plan", json=payload)
    assert res.status_code == 200
    assert res.json()["request_count"] == 16  # 15-request rate-limit burst + baseline


def test_plan_rejects_blocked_target(client):
    res = client.post("/api/security/plan",
                      json={"endpoint": "http://127.0.0.1/admin", "method": "POST"})
    assert res.status_code == 400
    assert "local or private addresses" in res.json()["detail"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

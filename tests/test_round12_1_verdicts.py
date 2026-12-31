"""
Round 12.1: security titles get one structural check.

A stem list always misses words ("Tax ID", "OTP", "Biometric"). Almost every
security title claims something the reply does NOT contain ("X is not
returned / never echoed / kept out / excluded / protected"), or that one user
can't reach another user's data. A status code can never prove that, so such
a card is security-type too (NEGATIVE_CONTENT_CLAIM), with the same
access-refusal exception: a 401/403 card whose title says access is refused
keeps its status verdict. More stems: otp, bank, iban, tax id, signing key,
biometric, medical, health (not "health check"), auth header, session id,
refresh token, tenant, cross-user.
"""
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core import test_executor
from core.test_executor import (
    NEGATIVE_CONTENT_CLAIM,
    SECURITY_STATUS_ONLY_REASON,
    STATUS_ONLY_NOTE,
    execute_test_case,
    security_card,
)
from exports.postman_generator import generate_postman_collection
from exports.python_test_generator import generate_pytest_script
from exports.rule_translator import status_only_content_reason

URL = "https://x.io/users/1"


def reply(status):
    r = MagicMock()
    r.status_code = status
    r.headers = {"Content-Type": "application/json"}
    body = {"id": 1, "name": "a"}
    r.text = json.dumps(body)
    r.json.return_value = body
    return r


def run_card(title, expects, status):
    case = {"id": "TC-1", "category": "negative", "title": title,
            "expected": {"status_code": expects}}
    with patch.object(test_executor, "safe_request", return_value=reply(status)):
        return execute_test_case(case, URL, "GET")


def details(result):
    return " ".join(a.get("detail", "") for a in result["assertion_results"])


HELD_OUT = [
    "OTP code is never echoed", "Tax ID not returned", "Bank account number not in reply",
    "Signing key absent from error", "Biometric data excluded", "Medical records are protected",
    "Auth header not reflected", "Users cannot read others' orders",
]


@pytest.mark.parametrize("code", [200, 404])
@pytest.mark.parametrize("title", HELD_OUT)
def test_held_out_titles_are_needs_review(title, code):
    result = run_card(title, code, code)
    assert result["outcome"] == "needs_review"
    assert SECURITY_STATUS_ONLY_REASON in details(result)
    assert not result.get("status_only")


@pytest.mark.parametrize("title,code", [
    ("Expired token is rejected with 401", 401),
    ("Missing credentials return 403", 403),
    ("Unauthorized request is denied", 401),
])
def test_refused_access_keeps_its_status_verdict(title, code):
    result = run_card(title, code, code)
    assert result["outcome"] == "passed"
    assert result["status_only"]
    assert f"Expected HTTP {code}, got {code} · {STATUS_ONLY_NOTE}" in details(result)


@pytest.mark.parametrize("title,code", [
    ("Fetch user number one", 200), ("Negative numeric ID", 404),
    ("Missing required query parameter postId", 400), ("Request without the Accept header", 200),
    ("Harmless extra query parameter", 200), ("Empty name string", 400),
    ("Server returns 404 for unknown user", 404), ("Health check endpoint is up", 200),
])
def test_ordinary_titles_still_pass(title, code):
    result = run_card(title, code, code)
    assert result["outcome"] == "passed"
    assert result["status_only"]


@pytest.mark.parametrize("text", [
    "X is not returned", "X never echoed", "X not in the response", "X not in error",
    "X is kept out", "X stays hidden", "X remains private", "X excluded", "X omitted",
    "X absent", "X redacted", "X stripped", "Guests cannot view X", "Email visible to other users",
    "Other user's cart", "Users cannot read others' orders", "X must not be logged",
])
def test_negative_content_claim_matches(text):
    assert NEGATIVE_CONTENT_CLAIM.search(text)


@pytest.mark.parametrize("text", [
    "Request without the Accept header", "Hidden query param is ignored",
    "Excluded header in the request", "Negative numeric ID", "Fetch user number one",
    "Server returns 404 for unknown user",
])
def test_negative_content_claim_skips(text):
    assert not NEGATIVE_CONTENT_CLAIM.search(text)


@pytest.mark.parametrize("title", [
    "OTP check", "One-time code check", "IBAN check", "Routing number check", "Tax ID check",
    "TIN check", "Private key check", "Encryption key check", "Biometrics check",
    "Health record check", "Authorization header check", "Session cookie check",
    "Session ID check", "Refresh token check", "Tenant check", "Cross-user check",
])
def test_new_stems(title):
    assert security_card({"title": title, "expected": {"status_code": 200}})


def test_export_skips_a_claim_title():
    case = {"id": "TC-1", "title": "Tax ID not returned", "expected": {"status_code": 404}}
    assert status_only_content_reason(case, URL, "GET") == SECURITY_STATUS_ONLY_REASON
    data = {"negative_test_cases": [case]}
    script = generate_pytest_script(URL, "GET", data)
    assert f"pytest.skip({SECURITY_STATUS_ONLY_REASON!r})" in script
    exec_lines = json.loads(generate_postman_collection(URL, "GET", data))["item"][0]["event"][0][
        "script"]["exec"]
    assert any("pm.test.skip(" in line and "sensitive data or access" in line for line in exec_lines)

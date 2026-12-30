"""
Unit tests for the core.test_executor module.
"""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
import requests
from core.test_executor import STATUS_ONLY_NOTE, _run_assertion_rule, execute_test_case, execute_test_suite

ENDPOINT = "https://api.example.com/items/1"


def _mock_response(status=200, payload=None, text=None):
    response = MagicMock()
    response.status_code = status
    body = payload if payload is not None else {}
    response.json.return_value = body
    response.text = text if text is not None else '{"id": 1}'
    return response


@patch("core.test_executor.safe_request")
def test_positive_case_passes_on_expected_status(mock_request):
    mock_request.return_value = _mock_response(status=200, payload={"id": 1, "title": "x"})
    result = execute_test_case(
        {"id": "TC-POS-01", "title": "Valid fetch", "expected": {"status_code": 200}},
        ENDPOINT,
        "GET",
    )
    assert result["passed"] is True
    assert result["actual_status"] == 200
    assert result["expected_status"] == 200
    assert result["error_message"] is None
    assert result["category"] == "positive"
    assert isinstance(result["duration_ms"], int)


@patch("core.test_executor.safe_request")
def test_status_mismatch_fails(mock_request):
    mock_request.return_value = _mock_response(status=404)
    result = execute_test_case(
        {"id": "TC-1", "title": "t", "expected": {"status_code": 200}},
        ENDPOINT,
        "GET",
    )
    assert result["passed"] is False
    status_assertions = [a for a in result["assertion_results"] if "Status code" in a["assertion"]]
    assert status_assertions and status_assertions[0]["passed"] is False


@patch("core.test_executor.safe_request")
def test_network_error_returns_structured_result(mock_request):
    mock_request.side_effect = requests.exceptions.ConnectionError("boom")
    result = execute_test_case({"id": "TC-1", "title": "t"}, ENDPOINT, "GET")
    assert result["passed"] is False
    assert result["actual_status"] == 0
    assert "boom" in result["error_message"]


@patch("core.test_executor.safe_request")
def test_timeout_returns_structured_result(mock_request):
    mock_request.side_effect = requests.exceptions.Timeout()
    result = execute_test_case({"id": "TC-1", "title": "t"}, ENDPOINT, "GET")
    assert result["passed"] is False
    assert "timed out" in result["error_message"]


@patch("core.test_executor.safe_request")
def test_negative_case_without_request_falls_back_to_generic_mutation(mock_request):
    # No "request" object in the case: the generic negative mutation applies
    # (fallback only — cases WITH a request send exactly what it describes).
    mock_request.return_value = _mock_response(status=400)
    result = execute_test_case(
        {"id": "TC-NEG-01", "title": "t", "category": "negative",
         "expected": {"status_code": 400}},
        ENDPOINT,
        "POST",
        headers={"Authorization": "Bearer real-token"},
        body={"name": "x", "price": 10},
    )
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Authorization"] == "Bearer invalid-token-000"
    # First body field removed
    assert "name" not in kwargs["json"]
    assert kwargs["json"] == {"price": 10}
    # The fallback is disclosed as info, not counted as a passed check.
    info = [a for a in result["assertion_results"] if a.get("kind") == "info"]
    assert any("generic negative change" in a["detail"] for a in info)
    assert not any(a["assertion"].startswith("Request mutation")
                   for a in result["assertion_results"])


@patch("core.test_executor.safe_request")
def test_edge_case_without_request_falls_back_to_boundary_values(mock_request):
    mock_request.return_value = _mock_response(status=200)
    execute_test_case(
        {"id": "TC-EDGE-01", "title": "t", "category": "edge"},
        ENDPOINT,
        "POST",
        body={"name": "x", "description": "y", "note": "z"},
    )
    _, kwargs = mock_request.call_args
    assert kwargs["json"]["name"] == ""
    assert kwargs["json"]["description"] == "A" * 10000
    assert kwargs["json"]["note"] is None


@patch("core.test_executor.safe_request")
def test_validation_rules_checked(mock_request):
    mock_request.return_value = _mock_response(status=200, payload={"id": 1, "price": 9.99})
    result = execute_test_case(
        {
            "id": "TC-1",
            "title": "t",
            "expected": {
                "status_code": 200,
                "validation_rules": ["Field 'price' must be a number", "Field 'missing' is present"],
            },
        },
        ENDPOINT,
        "GET",
    )
    rule_results = [a for a in result["assertion_results"] if a.get("kind") != "info"]
    assert rule_results[0]["passed"] is True  # status code
    assert rule_results[1]["passed"] is True  # price is a number
    assert rule_results[2]["passed"] is False  # missing field
    assert result["passed"] is False


@patch("core.test_executor.safe_request")
def test_assertion_category_runs_rule(mock_request):
    mock_request.return_value = _mock_response(status=200, payload=[{"id": 1}])
    result = execute_test_case(
        {"id": "", "rule": "Response status code is 200", "category": "assertion"},
        ENDPOINT,
        "GET",
    )
    assert result["passed"] is True
    assert any("status code" in a["assertion"].lower() for a in result["assertion_results"])


@patch("core.test_executor.safe_request")
def test_response_preview_truncated(mock_request):
    mock_request.return_value = _mock_response(status=200, text="x" * 1000)
    result = execute_test_case({"id": "TC-1", "title": "t"}, ENDPOINT, "GET")
    assert len(result["actual_response_preview"]) == 500


@patch("core.test_executor.safe_request")
def test_uses_15s_timeout(mock_request):
    mock_request.return_value = _mock_response()
    execute_test_case({"id": "TC-1", "title": "t"}, ENDPOINT, "GET")
    _, kwargs = mock_request.call_args
    assert kwargs["timeout"] == 15


@patch("core.test_executor.safe_request")
def test_execute_test_suite_runs_all_sequentially(mock_request):
    mock_request.return_value = _mock_response(status=200)
    cases = [
        {"id": "TC-1", "title": "a", "expected": {"status_code": 200}},
        {"id": "TC-2", "title": "b", "expected": {"status_code": 200}},
        {"id": "TC-3", "title": "c", "expected": {"status_code": 200}},
    ]
    suite = execute_test_suite(cases, ENDPOINT, "GET")
    assert mock_request.call_count == 3
    assert [r["test_case_id"] for r in suite["results"]] == ["TC-1", "TC-2", "TC-3"]
    assert suite["passed"] == 3
    assert suite["failed"] == suite["needs_review"] == suite["not_run"] == 0
    assert suite["executed_count"] == 3
    assert suite["pass_rate"] == "100%"


# --- Request fidelity: the runner sends each case's own request -------------

def _case_with_request(category, headers=None, body="__unset__", **extra):
    request = {
        "endpoint": ENDPOINT,
        "method": "POST",
        "headers": headers or {},
    }
    if body != "__unset__":
        request["body"] = body
    case = {"id": "TC-X", "title": "t", "category": category, "request": request}
    case.update(extra)
    return case


@patch("core.test_executor.safe_request")
def test_negative_case_keeps_form_credentials(mock_request):
    """A negative case may attack the body or a plain header, but it never
    drops the user's real login — the case's non-credential headers still
    apply on top of the form's."""
    mock_request.return_value = _mock_response(status=401)
    case = _case_with_request("negative", headers={"Accept": "application/json"})
    execute_test_case(case, ENDPOINT, "POST", headers={"Authorization": "Bearer real"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Authorization"] == "Bearer real"
    assert kwargs["headers"]["Accept"] == "application/json"


@patch("core.test_executor.safe_request")
def test_negative_case_fake_credential_is_dropped(mock_request):
    """The AI writes a fabricated credential into the case (token=valid123).
    It must never be sent — the form's real credential wins on every test,
    including negative/edge ones."""
    mock_request.return_value = _mock_response(status=403)
    case = _case_with_request(
        "negative", headers={"Authorization": "Bearer expired"})
    execute_test_case(case, ENDPOINT, "POST", headers={"Authorization": "Bearer real"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Authorization"] == "Bearer real"


@patch("core.test_executor.safe_request")
def test_positive_case_keeps_form_auth(mock_request):
    mock_request.return_value = _mock_response(status=200)
    case = _case_with_request("positive", headers={"Accept": "application/json"})
    execute_test_case(case, ENDPOINT, "POST", headers={"Authorization": "Bearer real"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Authorization"] == "Bearer real"


@patch("core.test_executor.safe_request")
def test_empty_case_header_value_omits_header(mock_request):
    """Empty-string means "omit this header" — for plain headers."""
    mock_request.return_value = _mock_response(status=200)
    case = _case_with_request("negative", headers={"X-Extra": ""})
    execute_test_case(case, ENDPOINT, "POST", headers={"X-Extra": "drop-me"})
    _, kwargs = mock_request.call_args
    assert "X-Extra" not in kwargs["headers"]


@patch("core.test_executor.safe_request")
def test_empty_case_credential_header_is_ignored(mock_request):
    """An empty-string CREDENTIAL header is the AI simulating "missing auth".
    It is still a credential header, so it is ignored and the user's real
    login is kept — Apitrek never strips the real login to honour an AI guess."""
    mock_request.return_value = _mock_response(status=401)
    case = _case_with_request("negative", headers={"Authorization": ""})
    execute_test_case(case, ENDPOINT, "POST", headers={"Authorization": "Bearer real"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Authorization"] == "Bearer real"


@patch("core.test_executor.safe_request")
def test_case_body_wins_over_form_body(mock_request):
    mock_request.return_value = _mock_response(status=200)
    case = _case_with_request("positive", body={"case": 1})
    execute_test_case(case, ENDPOINT, "POST", body={"form": 2})
    _, kwargs = mock_request.call_args
    assert kwargs["json"] == {"case": 1}


@patch("core.test_executor.safe_request")
def test_empty_dict_case_body_is_sent_as_empty_dict(mock_request):
    mock_request.return_value = _mock_response(status=200)
    case = _case_with_request("edge", body={})
    execute_test_case(case, ENDPOINT, "POST", body={"form": 2})
    _, kwargs = mock_request.call_args
    assert kwargs["json"] == {}


@patch("core.test_executor.safe_request")
def test_case_with_request_gets_no_blind_mutation(mock_request):
    mock_request.return_value = _mock_response(status=400)
    case = _case_with_request(
        "negative", headers={"Authorization": "Basic dXNlcjpwYXNz"},
        body={"name": "x"}, expected={"status_code": 400})
    execute_test_case(case, ENDPOINT, "POST", body={"form": 1})
    _, kwargs = mock_request.call_args
    # The case's own request is sent untouched, but a credential header the
    # form doesn't supply is the AI's fabrication — dropped, never sent.
    assert "Authorization" not in kwargs["headers"]
    assert kwargs["json"] == {"name": "x"}


# --- Expected status can be a list ------------------------------------------

@patch("core.test_executor.safe_request")
def test_list_of_expected_status_codes(mock_request):
    case = {"id": "TC-X", "title": "t", "expected": {"status_code": [200, 429]}}
    mock_request.return_value = _mock_response(status=200)
    result = execute_test_case(case, ENDPOINT, "GET")
    assert result["passed"] is True
    assert result["outcome"] == "passed"
    assert result["expected_status"] == [200, 429]  # original value kept
    status = [a for a in result["assertion_results"] if a.get("kind") != "info"][0]
    assert status["assertion"] == "Status code is 200 or 429"
    # Round 11.1: a status-only PASS says so.
    assert status["detail"] == f"Expected HTTP 200 or 429, got 200 · {STATUS_ONLY_NOTE}"

    mock_request.return_value = _mock_response(status=500)
    result = execute_test_case(case, ENDPOINT, "GET")
    assert result["passed"] is False
    assert result["outcome"] == "failed"


@patch("core.test_executor.safe_request")
def test_single_expected_status_keeps_today_wording(mock_request):
    mock_request.return_value = _mock_response(status=200)
    result = execute_test_case(
        {"id": "TC-X", "title": "t", "expected": {"status_code": 200}},
        ENDPOINT, "GET")
    status = [a for a in result["assertion_results"] if a.get("kind") != "info"][0]
    assert status["assertion"] == "Status code is 200"
    assert status["detail"] == f"Expected HTTP 200, got 200 · {STATUS_ONLY_NOTE}"


# --- Four outcomes -----------------------------------------------------------

@patch("core.test_executor.safe_request")
def test_unverifiable_only_is_needs_review(mock_request):
    mock_request.return_value = _mock_response(status=200, payload={"id": 1})
    result = execute_test_case(
        {"id": "TC-X", "title": "t", "rule": "Response time is under 500ms"},
        ENDPOINT, "GET")
    assert result["outcome"] == "needs_review"
    assert result["passed"] is False
    rule = [a for a in result["assertion_results"] if a.get("kind") != "info"][0]
    assert rule["verifiable"] is False
    assert rule["passed"] is False  # no fake green check


@patch("core.test_executor.safe_request")
def test_invalid_header_is_not_run(mock_request):
    mock_request.side_effect = requests.exceptions.InvalidHeader("bad header")
    result = execute_test_case(
        {"id": "TC-X", "title": "CRLF injection", "expected": {"status_code": 400}},
        ENDPOINT, "GET")
    assert result["outcome"] == "not_run"
    assert result["passed"] is False
    assert result["actual_status"] == 0
    assert result["error_message"].startswith("Not sent:")


@patch("core.test_executor.safe_request")
def test_ssrf_block_is_not_run(mock_request):
    from core.url_guard import BlockedURLError
    mock_request.side_effect = BlockedURLError("private host")
    result = execute_test_case(
        {"id": "TC-X", "title": "t", "expected": {"status_code": 200}},
        ENDPOINT, "GET")
    assert result["outcome"] == "not_run"
    assert result["passed"] is False
    assert "Not sent:" in result["error_message"]


@patch("core.test_executor.safe_request")
def test_timeout_is_failed_not_not_run(mock_request):
    mock_request.side_effect = requests.exceptions.Timeout()
    result = execute_test_case({"id": "TC-X", "title": "t"}, ENDPOINT, "GET")
    assert result["outcome"] == "failed"
    assert result["passed"] is False


@patch("core.test_executor.safe_request")
def test_connection_error_is_failed(mock_request):
    mock_request.side_effect = requests.exceptions.ConnectionError("boom")
    result = execute_test_case({"id": "TC-X", "title": "t"}, ENDPOINT, "GET")
    assert result["outcome"] == "failed"


# --- Info entries are not checks ---------------------------------------------

@patch("core.test_executor.safe_request")
def test_info_entry_describes_request_without_leaking_values(mock_request):
    mock_request.return_value = _mock_response(status=200)
    result = execute_test_case(
        {"id": "TC-X", "title": "t", "expected": {"status_code": 200}},
        ENDPOINT, "GET", headers={"Authorization": "Bearer super-secret", "Accept": "application/json"})
    info = [a for a in result["assertion_results"] if a.get("kind") == "info"]
    assert len(info) == 1  # the case has a request via the form only — no fallback note
    detail = info[0]["detail"]
    assert info[0]["assertion"] == "Request sent"
    assert "Accept" in detail
    assert "Authorization (masked)" in detail
    assert "super-secret" not in detail
    assert "no body" in detail
    # The info line never affects the outcome.
    assert result["outcome"] == "passed"


# --- Fix 1 (review): one case must never corrupt the body of the next -------

@patch("core.test_executor.safe_request")
def test_edge_fallback_does_not_corrupt_form_body_or_later_cases(mock_request):
    """The reproduce case: an edge fallback mutates its body in place. The
    mutation must land on a copy — the next case and the form body itself
    stay intact."""
    mock_request.return_value = _mock_response(status=200)
    cases = [
        {"title": "edge without request", "category": "edge",
         "expected": {"status_code": 200}},
        {"title": "positive after it", "category": "positive",
         "request": {"headers": {}}, "expected": {"status_code": 200}},
    ]
    form_body = {"name": "morpheus", "job": "leader"}
    execute_test_suite(cases, ENDPOINT, "POST", {}, form_body)

    sent = [call.kwargs["json"] for call in mock_request.call_args_list]
    # The edge case mutated its own copy; the positive case got the real body.
    assert sent[0] == {"name": "", "job": "A" * 10000}
    assert sent[1] == {"name": "morpheus", "job": "leader"}
    assert form_body == {"name": "morpheus", "job": "leader"}


@patch("core.test_executor.safe_request")
def test_edge_fallback_does_not_modify_the_shared_body(mock_request):
    """Re-running the same edge fallback must mutate the same way every time
    — the shared form body (and any stored case) is never modified."""
    mock_request.return_value = _mock_response(status=200)
    case = {"id": "TC-E", "title": "edge", "category": "edge"}
    body = {"a": 1, "b": 2}
    execute_test_case(case, ENDPOINT, "POST", body=body)
    execute_test_case(case, ENDPOINT, "POST", body=body)
    sent = [call.kwargs["json"] for call in mock_request.call_args_list]
    assert sent[0] == sent[1] == {"a": "", "b": "A" * 10000}
    assert body == {"a": 1, "b": 2}


@patch("core.test_executor.safe_request")
def test_case_request_body_is_never_modified(mock_request):
    """A case's own request body is deep-copied too — re-runs send the
    original body every time."""
    mock_request.return_value = _mock_response(status=200)
    case = {"id": "TC-E", "title": "edge", "category": "edge",
            "request": {"body": {"a": 1, "b": 2}}}
    execute_test_case(case, ENDPOINT, "POST")
    execute_test_case(case, ENDPOINT, "POST")
    sent = [call.kwargs["json"] for call in mock_request.call_args_list]
    assert sent[0] == sent[1] == {"a": 1, "b": 2}
    assert case["request"]["body"] == {"a": 1, "b": 2}


@patch("core.test_executor.safe_request")
def test_negative_fallback_then_positive_body_is_intact(mock_request):
    mock_request.return_value = _mock_response(status=400)
    negative = {"id": "TC-N", "title": "neg", "category": "negative",
                "expected": {"status_code": 400}}
    positive = {"id": "TC-P", "title": "pos", "category": "positive",
                "request": {"headers": {}}}
    form_body = {"name": "x", "price": 10}
    execute_test_suite([negative, positive], ENDPOINT, "POST", {}, form_body)
    sent = [call.kwargs["json"] for call in mock_request.call_args_list]
    # Fallback removed 'name' from its own copy only.
    assert sent[0] == {"price": 10}
    assert sent[1] == {"name": "x", "price": 10}
    assert form_body == {"name": "x", "price": 10}


@patch("core.test_executor.safe_request")
def test_suite_summary_excludes_needs_review_and_not_run(mock_request):
    cases = [
        {"id": "TC-1", "title": "ok", "expected": {"status_code": 200}},
        {"id": "TC-2", "title": "rate", "request": {"endpoint": ENDPOINT},
         "expected": {"status_code": [200, 429]}},
        {"id": "TC-3", "title": "unverifiable", "rule": "Response time is fast"},
        {"id": "TC-4", "title": "broken", "expected": {"status_code": 200}},
    ]
    mock_request.side_effect = [
        _mock_response(status=200),   # TC-1 passes
        _mock_response(status=429),   # TC-2 in [200, 429]
        _mock_response(status=200),   # TC-3 needs_review
        requests.exceptions.InvalidHeader("bad"),  # TC-4 not_run
    ]
    suite = execute_test_suite(cases, ENDPOINT, "GET")
    assert suite["passed"] == 2
    assert suite["needs_review"] == 1
    assert suite["not_run"] == 1
    assert suite["failed"] == 0
    assert suite["executed_count"] == 3
    # pass_rate = passed / (passed + failed)
    assert suite["pass_rate"] == "100%"


# --- skipped cases -----------------------------------------------------------

@patch("core.test_executor.safe_request")
def test_skipped_case_never_sends_request(mock_request):
    case = {
        "id": "TC-NEG-01", "title": "Missing token is rejected",
        "category": "negative",
        "expected": {"status_code": 401},
        "skip": {"reason": "No login needed here, so a test expecting 401 or 403 can't pass."},
    }
    result = execute_test_case(case, ENDPOINT, "GET")
    assert result["outcome"] == "skipped"
    assert result["passed"] is False
    assert result["actual_status"] is None
    assert result["assertion_results"] == []
    assert result["error_message"] == (
        "No login needed here, so a test expecting 401 or 403 can't pass."
    )
    mock_request.assert_not_called()


@patch("core.test_executor.safe_request")
def test_skipped_case_without_reason_defaults(mock_request):
    result = execute_test_case(
        {"id": "TC-1", "title": "t", "skip": {"reason": ""}}, ENDPOINT, "GET"
    )
    assert result["outcome"] == "skipped"
    assert result["error_message"] == "This test was skipped."
    mock_request.assert_not_called()


@patch("core.test_executor.safe_request")
def test_suite_summary_counts_skipped_separately(mock_request):
    cases = [
        {"id": "TC-1", "title": "ok", "expected": {"status_code": 200}},
        {"id": "TC-2", "title": "fails", "expected": {"status_code": 404}},
        {"id": "TC-3", "title": "login test", "expected": {"status_code": 401},
         "skip": {"reason": "No login needed here."}},
    ]
    mock_request.side_effect = [
        _mock_response(status=200),  # TC-1 passes
        _mock_response(status=200),  # TC-2 expected 404 -> fails
        # TC-3 is skipped: never sent, so only two requests total
    ]
    suite = execute_test_suite(cases, ENDPOINT, "GET")
    assert suite["passed"] == 1
    assert suite["failed"] == 1
    assert suite["skipped_count"] == 1
    assert suite["total"] == 3
    # Skipped is excluded from the pass rate: 1 / (1 + 1)
    assert suite["pass_rate"] == "50%"
    assert mock_request.call_count == 2


# --- credentials: the user's real ones win on positive cases ------------------

@patch("core.test_executor.safe_request")
def test_positive_case_keeps_form_credentials_over_case_fake(mock_request):
    """The AI often writes a fake token into the case request. On a positive
    case the form's real credential must win; other case headers still apply."""
    mock_request.return_value = _mock_response(status=200)
    case = {
        "id": "TC-POS-01", "title": "ok", "category": "positive",
        "request": {"endpoint": ENDPOINT, "method": "GET",
                    "headers": {"Cookie": "token=FAKE", "X-Trace": "1"}},
        "expected": {"status_code": 200},
    }
    execute_test_case(case, ENDPOINT, "GET", headers={"Cookie": "token=REAL"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Cookie"] == "token=REAL"
    assert kwargs["headers"]["X-Trace"] == "1"


@patch("core.test_executor.safe_request")
def test_assertion_case_keeps_form_credentials_too(mock_request):
    mock_request.return_value = _mock_response(status=200)
    case = {
        "id": "TC-ASSERT-01", "title": "a", "category": "assertion",
        "request": {"endpoint": ENDPOINT, "method": "GET",
                    "headers": {"Authorization": "Bearer fake-ai-token"}},
        "expected": {"status_code": 200},
    }
    execute_test_case(case, ENDPOINT, "GET",
                      headers={"Authorization": "Bearer real-user-token"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Authorization"] == "Bearer real-user-token"


@patch("core.test_executor.safe_request")
def test_case_header_applies_when_form_lacks_it(mock_request):
    mock_request.return_value = _mock_response(status=200)
    case = {
        "id": "TC-POS-01", "title": "ok", "category": "positive",
        "request": {"endpoint": ENDPOINT, "method": "GET",
                    "headers": {"X-Custom": "yes"}},
        "expected": {"status_code": 200},
    }
    execute_test_case(case, ENDPOINT, "GET")
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["X-Custom"] == "yes"


@patch("core.test_executor.safe_request")
def test_positive_case_can_still_omit_a_header(mock_request):
    """The empty-string 'omit this header' rule still works on positives."""
    mock_request.return_value = _mock_response(status=200)
    case = {
        "id": "TC-POS-01", "title": "ok", "category": "positive",
        "request": {"endpoint": ENDPOINT, "method": "GET",
                    "headers": {"X-Extra": ""}},
        "expected": {"status_code": 200},
    }
    execute_test_case(case, ENDPOINT, "GET", headers={"X-Extra": "drop-me"})
    _, kwargs = mock_request.call_args
    assert "X-Extra" not in kwargs["headers"]


@patch("core.test_executor.safe_request")
def test_negative_case_fake_cookie_dropped_real_kept(mock_request):
    """HIGH-2 regression: a negative/edge case must not swap the user's real
    login for the AI's fake one (token=valid123 → 403). The real credential
    is kept on every test; non-credential case headers still apply."""
    mock_request.return_value = _mock_response(status=400)
    case = {
        "id": "TC-NEG-01", "title": "null field", "category": "negative",
        "request": {"endpoint": ENDPOINT, "method": "POST",
                    "headers": {"Cookie": "token=valid123",
                                "Content-Type": "application/json"},
                    "body": {"name": None}},
        "expected": {"status_code": 400},
    }
    execute_test_case(case, ENDPOINT, "POST",
                      headers={"Cookie": "session=REAL"}, body={"name": "x"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Cookie"] == "session=REAL"
    assert kwargs["headers"]["Content-Type"] == "application/json"
    assert kwargs["json"] == {"name": None}


@patch("core.test_executor.safe_request")
def test_negative_case_non_credential_header_applies(mock_request):
    """A wrong Content-Type from the case is a real negative test — applied."""
    mock_request.return_value = _mock_response(status=400)
    case = _case_with_request("negative", headers={"Content-Type": "text/plain"})
    execute_test_case(case, ENDPOINT, "POST",
                      headers={"Cookie": "session=REAL"}, body={"a": 1})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Content-Type"] == "text/plain"
    assert kwargs["headers"]["Cookie"] == "session=REAL"


# --- rule checks: headers are headers, not body fields ------------------------

def _mock_response_with_headers(status=200, payload=None, headers=None):
    response = _mock_response(status=status, payload=payload)
    response.headers = headers or {}
    return response


@patch("core.test_executor.safe_request")
def test_header_rule_checked_against_headers_not_body(mock_request):
    """A header-targeted rule fails as a header failure even when the status
    matched — never reported as a missing BODY field."""
    mock_request.return_value = _mock_response_with_headers(
        status=200, payload={"id": 1}, headers={"Content-Type": "application/json"}
    )
    case = {
        "id": "TC-1", "title": "encoding", "category": "edge",
        "request": {"endpoint": ENDPOINT, "method": "GET"},
        "expected": {"status_code": 200,
                     "validation_rules": ["header 'Content-Encoding' equals 'gzip'"]},
    }
    result = execute_test_case(case, ENDPOINT, "GET")
    assert result["outcome"] == "failed"
    rule_results = [a for a in result["assertion_results"] if a.get("kind") != "info"]
    # Status matched (200 == 200): the failure is the rule, not the status.
    status_entry = next(a for a in rule_results if a["assertion"].startswith("Status code is"))
    assert status_entry["passed"] is True
    header_entry = next(a for a in rule_results if "Content-Encoding" in a["assertion"])
    assert header_entry["passed"] is False
    assert "header 'Content-Encoding' MISSING" in header_entry["detail"]
    assert "field" not in header_entry["detail"]


@patch("core.test_executor.safe_request")
def test_header_rule_passes_when_header_present(mock_request):
    mock_request.return_value = _mock_response_with_headers(
        status=200, payload={"id": 1}, headers={"Content-Encoding": "gzip"}
    )
    case = {
        "id": "TC-1", "title": "encoding", "category": "positive",
        "request": {"endpoint": ENDPOINT, "method": "GET"},
        "expected": {"status_code": 200,
                     "validation_rules": ["header 'Content-Encoding' equals 'gzip'"]},
    }
    result = execute_test_case(case, ENDPOINT, "GET")
    assert result["outcome"] == "passed"
    header_entry = next(a for a in result["assertion_results"]
                        if "Content-Encoding" in a.get("assertion", ""))
    assert header_entry["passed"] is True
    assert "header 'Content-Encoding' present" in header_entry["detail"]


# --- rule checks: equals VALUES, absence, dotted paths -------------------------

def test_equals_rule_compares_value_not_field_name():
    """`args.name equals 'alice'` compares the VALUE — 'alice' is not a field."""
    ok, detail, verifiable = _run_assertion_rule(
        "args.name equals 'alice'", {"args": {"name": "alice"}}, 200)
    assert ok is True and verifiable is True

    ok, detail, verifiable = _run_assertion_rule(
        "args.name equals 'alice'", {"args": {"name": "bob"}}, 200)
    assert ok is False and verifiable is True
    assert "value differs" in detail
    # The literal must never be reported as a missing FIELD.
    assert "field 'alice' MISSING" not in detail


def test_absence_header_rule_passes_when_absent_fails_when_present():
    ok, detail, verifiable = _run_assertion_rule(
        "No 'ETag' header in the response", {"id": 1}, 200, response_headers={})
    assert ok is True and verifiable is True
    assert "absent" in detail

    ok, detail, verifiable = _run_assertion_rule(
        "No 'ETag' header in the response", {"id": 1}, 200,
        response_headers={"ETag": '"abc"'})
    assert ok is False and verifiable is True
    assert "expected absent" in detail


def test_absence_field_rule():
    ok, detail, _ = _run_assertion_rule(
        "field 'debug' must not be present", {"id": 1}, 200)
    assert ok is True
    ok, detail, _ = _run_assertion_rule(
        "field 'debug' must not be present", {"id": 1, "debug": True}, 200)
    assert ok is False


def test_dotted_path_type_check():
    ok, detail, verifiable = _run_assertion_rule(
        "data.id is an integer", {"data": {"id": 42}}, 200)
    assert ok is True and verifiable is True
    assert "type integer OK" in detail

    ok, detail, _ = _run_assertion_rule(
        "data.id is an integer", {"data": {"id": "forty-two"}}, 200)
    assert ok is False
    assert "expected type integer" in detail


def test_list_root_dotted_path():
    ok, detail, _ = _run_assertion_rule(
        "items.sku is a string", {"items": [{"sku": "ABC-1"}]}, 200)
    assert ok is True


def test_ambiguous_rule_stays_unverifiable():
    ok, detail, verifiable = _run_assertion_rule(
        "the response should look reasonable", {"id": 1}, 200)
    assert ok is False and verifiable is False
    assert "not mechanically verifiable" in detail


def test_equality_does_not_print_secret_shaped_values():
    """A rule about a credential-shaped field reports the type, not the value."""
    ok, detail, _ = _run_assertion_rule(
        "data.token equals 'abc'", {"data": {"token": "super-secret"}}, 200)
    assert ok is False
    assert "super-secret" not in detail
    assert "<str>" in detail


# --- value checks on absent fields are Needs Review, not failures --------------

def test_value_check_on_absent_field_is_needs_review_not_failure():
    """`args.name equals 'alice'` against {"args": {}}: the field was never
    sent, so there is no value to compare. Not a fail — Needs Review."""
    ok, detail, verifiable = _run_assertion_rule(
        "args.name equals 'alice'", {"args": {}}, 200)
    assert ok is False
    assert verifiable is False
    assert "isn't in the response" in detail
    assert "MISSING" not in detail

    # A bare must-be/== comparison with no quoted value behaves the same.
    ok, _, verifiable = _run_assertion_rule(
        "retry_count == 3", {"args": {}}, 200)
    assert ok is False and verifiable is False


def test_presence_rule_on_absent_field_still_fails():
    """'is present' is a hard existence check — a missing field fails it."""
    ok, detail, verifiable = _run_assertion_rule("'id' is present", {}, 200)
    assert ok is False
    assert verifiable is True
    assert "field 'id' MISSING" in detail

    ok, detail, verifiable = _run_assertion_rule("'id' must be present", {}, 200)
    assert ok is False
    assert verifiable is True
    assert "field 'id' MISSING" in detail


@patch("core.test_executor.safe_request")
def test_assertion_case_with_absent_value_field_is_needs_review(mock_request):
    """End to end: an assertion whose value rule targets a field the response
    never contained must not fail the card. The status check still passes,
    and the value rule renders amber Needs Review (verifiable=False)."""
    mock_request.return_value = _mock_response(status=200, payload={"args": {}})
    case = {
        "id": "AST-01", "title": "name echoes back", "category": "assertion",
        "rule": "args.name equals 'alice'",
        "request": {"endpoint": ENDPOINT, "method": "GET"},
        "expected": {"status_code": 200},
    }
    result = execute_test_case(case, ENDPOINT, "GET")
    assert result["outcome"] == "passed"
    entry = result["assertion_results"][-1]
    assert entry["verifiable"] is False
    assert entry["passed"] is False
    assert "isn't in the response" in entry["detail"]



# --- HIGH-1: common rules the checker used to misread --------------------------

# The body httpbin.org/get really returns, trimmed to what the rules touch.
HTTPBIN_BODY = {
    "args": {"empty": "", "foo": "bar", "num": "123"},
    "headers": {"User-Agent": "qa-engine/1.0 (integration test)"},
    "url": "https://httpbin.org/get",
}


def test_response_wrapper_path_resolves():
    """`response.url` is the body's `url` — not a missing field."""
    ok, detail, verifiable = _run_assertion_rule(
        "response.url equals 'https://httpbin.org/get'", HTTPBIN_BODY, 200)
    assert (ok, verifiable) == (True, True)
    assert "isn't in the response" not in detail


def test_response_wrapper_nested_path_resolves():
    ok, _, verifiable = _run_assertion_rule(
        "response.args.foo equals 'bar'", HTTPBIN_BODY, 200)
    assert (ok, verifiable) == (True, True)


def test_empty_expected_value_is_captured():
    """`equals ''` is a real expectation: the field is there and empty."""
    ok, _, verifiable = _run_assertion_rule(
        "response.args.empty equals ''", HTTPBIN_BODY, 200)
    assert (ok, verifiable) == (True, True)


def test_bracket_header_path_reads_the_echoed_header():
    """The header name sat in brackets; it used to become the VALUE while the
    field became 'response.headers'."""
    ok, detail, verifiable = _run_assertion_rule(
        "response.headers['User-Agent'] equals 'qa-engine/1.0 (integration test)'",
        HTTPBIN_BODY, 200, response_headers={})
    assert (ok, verifiable) == (True, True)
    assert "MISSING" not in detail


def test_bracket_header_path_falls_back_to_real_headers():
    """Not echoed in the body: look it up in the real response headers,
    case-insensitively. The value is never printed."""
    ok, detail, verifiable = _run_assertion_rule(
        "response.headers['Content-Encoding'] equals 'gzip'",
        {"id": 1}, 200, response_headers={"content-encoding": "gzip"})
    assert (ok, verifiable) == (True, True)

    ok, detail, verifiable = _run_assertion_rule(
        "response.headers['Content-Encoding'] equals 'gzip'",
        {"id": 1}, 200, response_headers={"Content-Encoding": "br"})
    assert (ok, verifiable) == (False, True)
    assert "br" not in detail          # header values are never printed
    assert "<str>" in detail


def test_status_rule_without_the_word_status():
    """"must return HTTP 200" used to fall through to field checking and fail
    on a field called 'httpbin.org'."""
    rule = "GET https://httpbin.org/uuid must return HTTP 200 under normal conditions"
    ok, detail, verifiable = _run_assertion_rule(rule, {"uuid": "x"}, 200)
    assert (ok, verifiable) == (True, True)
    assert "httpbin.org" not in detail

    ok, _, verifiable = _run_assertion_rule(rule, {"uuid": "x"}, 500)
    assert (ok, verifiable) == (False, True)


def test_abbreviation_is_not_treated_as_a_field():
    """The field is 'origin', never 'e.g'. An IPv4 pattern isn't one Apitrek
    checks, so the rule is not passed on the field's presence alone."""
    rule = "The 'origin' field must match IPv4 address pattern (e.g., 1.2.3.4)"
    ok, detail, verifiable = _run_assertion_rule(rule, {"origin": "1.2.3.4"}, 200)
    assert (ok, verifiable) == (False, False)
    assert detail == "Field 'origin' is there, but its IPv4 address format wasn't checked."


def test_real_value_mismatch_still_fails():
    ok, detail, verifiable = _run_assertion_rule(
        "response.args.foo equals 'baz'", HTTPBIN_BODY, 200)
    assert (ok, verifiable) == (False, True)
    assert "value differs" in detail


def test_presence_rule_on_missing_field_still_fails_after_the_fix():
    ok, detail, verifiable = _run_assertion_rule('"id" is present', {}, 200)
    assert (ok, verifiable) == (False, True)
    assert "field 'id' MISSING" in detail


def test_real_top_level_response_key_is_used_as_written():
    """An API that really returns {"response": {...}} is not unwrapped away."""
    ok, _, verifiable = _run_assertion_rule(
        "response.ok equals 'true'", {"response": {"ok": True}}, 200)
    assert (ok, verifiable) == (True, True)


def test_data_prefix_is_never_stripped():
    ok, detail, verifiable = _run_assertion_rule(
        "data.id is an integer", {"data": {"id": 5}}, 200)
    assert (ok, verifiable) == (True, True)
    assert "type integer OK" in detail


def test_multi_case_status_rule_is_needs_review():
    ok, detail, verifiable = _run_assertion_rule(
        "Successful GET must return 200; auth failures must return 401/403",
        {"id": 1}, 200)
    assert ok is False
    assert verifiable is False
    assert "different results for different cases" in detail


def test_status_alternatives_pass_on_either_code():
    ok, detail, verifiable = _run_assertion_rule(
        "status must be 200 or 201", {"id": 1}, 201)
    assert (ok, verifiable) == (True, True)
    assert detail == "Expected HTTP 200 or 201, got 201"

    ok, _, verifiable = _run_assertion_rule(
        "status must be 200 or 201", {"id": 1}, 400)
    assert (ok, verifiable) == (False, True)


def test_value_comparison_tolerates_type_and_whitespace():
    ok, _, _ = _run_assertion_rule(
        "response.args.num equals '123'", HTTPBIN_BODY, 200)
    assert ok is True
    ok, _, _ = _run_assertion_rule("data.count equals '10'", {"data": {"count": 10}}, 200)
    assert ok is True
    ok, _, _ = _run_assertion_rule("data.ok equals 'true'", {"data": {"ok": True}}, 200)
    assert ok is True


# --- HIGH-2: login tests send the credential they describe ---------------------

FORM_HEADERS = {"Cookie": "token=REAL"}


def _login_case(title, category, case_headers, expected_status, description=""):
    return {
        "id": "TC-1", "title": title, "category": category,
        "description": description,
        "request": {"endpoint": ENDPOINT, "method": "PUT",
                    "headers": case_headers, "body": {"firstname": "x"}},
        "expected": {"status_code": expected_status},
    }


@patch("core.test_executor.safe_request")
def test_missing_cookie_test_sends_no_cookie(mock_request):
    """A test whose whole point is the missing login must send no login."""
    mock_request.return_value = _mock_response(status=403)
    case = _login_case("Missing session cookie", "negative", {}, 401)
    execute_test_case(case, ENDPOINT, "PUT", headers=dict(FORM_HEADERS),
                      body={"firstname": "x"})
    _, kwargs = mock_request.call_args
    assert "Cookie" not in kwargs["headers"]


@patch("core.test_executor.safe_request")
def test_expired_token_test_sends_the_expired_token(mock_request):
    mock_request.return_value = _mock_response(status=403)
    case = _login_case("Expired session token", "negative",
                       {"Cookie": "token=expired456"}, 403)
    execute_test_case(case, ENDPOINT, "PUT", headers=dict(FORM_HEADERS),
                      body={"firstname": "x"})
    _, kwargs = mock_request.call_args
    # Round 9: the fixed test value, never the AI's made-up one.
    assert kwargs["headers"]["Cookie"] == "apitrek-invalid-test-token"


@patch("core.test_executor.safe_request")
def test_validation_negative_keeps_the_real_login(mock_request):
    """A null-firstname test is about the body, not the login — the real
    cookie still wins over the AI's invented one."""
    mock_request.return_value = _mock_response(status=400)
    case = _login_case("Null firstname", "negative",
                       {"Cookie": "token=valid123"}, 400)
    execute_test_case(case, ENDPOINT, "PUT", headers=dict(FORM_HEADERS),
                      body={"firstname": "x"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Cookie"] == "token=REAL"


@patch("core.test_executor.safe_request")
def test_malformed_cookie_edge_case_is_a_login_test_by_keyword(mock_request):
    """Round 9: a login test expects 401/403. This card is about the cookie
    but expects 400, so its own value isn't sent and the real one would
    judge a different test: Needs review."""
    mock_request.return_value = _mock_response(status=400)
    case = _login_case("Malformed cookie (missing equals sign)", "edge",
                       {"Cookie": "tokenREAL"}, 400)
    result = execute_test_case(case, ENDPOINT, "PUT", headers=dict(FORM_HEADERS),
                               body={"firstname": "x"})
    assert result["outcome"] == "needs_review"
    assert any("its own login header" in a.get("detail", "") for a in result["assertion_results"])


@patch("core.test_executor.safe_request")
def test_positive_mentioning_token_still_sends_the_real_login(mock_request):
    """Positives are never login tests, whatever their title says."""
    mock_request.return_value = _mock_response(status=200)
    case = _login_case("Valid update with a token", "positive",
                       {"Cookie": "token=valid123"}, 200)
    execute_test_case(case, ENDPOINT, "PUT", headers=dict(FORM_HEADERS),
                      body={"firstname": "x"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Cookie"] == "token=REAL"


@patch("core.test_executor.safe_request")
def test_assertion_case_about_auth_still_sends_the_real_login(mock_request):
    mock_request.return_value = _mock_response(status=200)
    case = _login_case("Auth token is accepted", "assertion",
                       {"Cookie": "token=valid123"}, 200)
    execute_test_case(case, ENDPOINT, "PUT", headers=dict(FORM_HEADERS),
                      body={"firstname": "x"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"]["Cookie"] == "token=REAL"


@patch("core.test_executor.safe_request")
def test_login_test_info_line_labels_the_test_credential(mock_request):
    mock_request.return_value = _mock_response(status=403)
    case = _login_case("Expired session token", "negative",
                       {"Cookie": "token=expired456"}, 403)
    result = execute_test_case(case, ENDPOINT, "PUT", headers=dict(FORM_HEADERS),
                               body={"firstname": "x"})
    info = next(a for a in result["assertion_results"] if a.get("kind") == "info")
    assert "Cookie (test value, not your login)" in info["detail"]
    assert "expired456" not in info["detail"]
    assert "REAL" not in info["detail"]


@patch("core.test_executor.safe_request")
def test_login_test_without_a_credential_lists_none(mock_request):
    mock_request.return_value = _mock_response(status=403)
    case = _login_case("Missing session cookie", "negative", {}, 401)
    result = execute_test_case(case, ENDPOINT, "PUT", headers=dict(FORM_HEADERS),
                               body={"firstname": "x"})
    info = next(a for a in result["assertion_results"] if a.get("kind") == "info")
    assert "Cookie" not in info["detail"]
    assert "REAL" not in info["detail"]


@patch("core.test_executor.safe_request")
def test_login_test_keeps_non_credential_form_headers(mock_request):
    """Only the credential is dropped — the rest of the form still applies."""
    mock_request.return_value = _mock_response(status=403)
    case = _login_case("Missing session cookie", "negative", {}, 401)
    execute_test_case(
        case, ENDPOINT, "PUT",
        headers={"Cookie": "token=REAL", "Content-Type": "application/json"},
        body={"firstname": "x"})
    _, kwargs = mock_request.call_args
    assert kwargs["headers"] == {"Content-Type": "application/json"}


@patch("core.test_executor.safe_request")
def test_login_test_empty_case_header_omits_it(mock_request):
    mock_request.return_value = _mock_response(status=403)
    case = _login_case("Expired session token", "negative",
                       {"Cookie": "", "X-Trace": "1"}, 403)
    execute_test_case(case, ENDPOINT, "PUT", headers=dict(FORM_HEADERS),
                      body={"firstname": "x"})
    _, kwargs = mock_request.call_args
    assert "Cookie" not in kwargs["headers"]
    assert kwargs["headers"]["X-Trace"] == "1"



# --- unquoted expected values are really compared ------------------------------

def test_unquoted_value_mismatch_is_a_failure_not_a_false_pass():
    """The important one: `== 999` used to pass as long as the field existed."""
    ok, detail, verifiable = _run_assertion_rule(
        "args.num == 999", {"args": {"num": "123"}}, 200)
    assert (ok, verifiable) == (False, True)
    assert "value differs" in detail


def test_unquoted_value_match_passes():
    ok, detail, verifiable = _run_assertion_rule(
        "args.num == 123", {"args": {"num": "123"}}, 200)
    assert (ok, verifiable) == (True, True)
    assert "value matches" in detail


def test_unquoted_field_and_value_are_compared():
    ok, _, verifiable = _run_assertion_rule("id equals 5", {"id": 5}, 200)
    assert (ok, verifiable) == (True, True)

    ok, detail, verifiable = _run_assertion_rule("id equals 6", {"id": 5}, 200)
    assert (ok, verifiable) == (False, True)
    assert "value differs" in detail


def test_unquoted_must_be_compares():
    ok, _, verifiable = _run_assertion_rule("count must be 10", {"count": 10}, 200)
    assert (ok, verifiable) == (True, True)


def test_unquoted_boolean_and_null_values():
    ok, _, verifiable = _run_assertion_rule("active is true", {"active": True}, 200)
    assert (ok, verifiable) == (True, True)

    ok, detail, verifiable = _run_assertion_rule("active is true", {"active": False}, 200)
    assert (ok, verifiable) == (False, True)
    assert "value differs" in detail

    ok, _, verifiable = _run_assertion_rule(
        "deleted_at is null", {"deleted_at": None}, 200)
    assert (ok, verifiable) == (True, True)


def test_plain_sentence_is_still_needs_review():
    ok, detail, verifiable = _run_assertion_rule("Response must be fast", {"id": 1}, 200)
    assert ok is False
    assert verifiable is False
    assert "not mechanically verifiable" in detail


def test_unquoted_field_missing_from_the_response_is_needs_review():
    """A word read as a field must never turn into a hard failure."""
    ok, detail, verifiable = _run_assertion_rule("count must be 10", {}, 200)
    assert ok is False
    assert verifiable is False
    assert "isn't in the response" in detail


def test_status_rule_with_alternatives_is_unchanged():
    """The status rule is decided before any field parsing."""
    ok, detail, verifiable = _run_assertion_rule(
        "status must be 200 or 201", {"id": 1}, 201)
    assert (ok, verifiable) == (True, True)
    assert detail == "Expected HTTP 200 or 201, got 201"


# --- leading status conditions ("When 429 is returned, ...") ---------------

RETRY_AFTER_RULE = (
    "When 429 is returned, a 'Retry-After' header must be present with a "
    "positive integer value."
)


def test_conditional_rule_on_other_status_is_not_checked():
    ok, detail, verifiable = _run_assertion_rule(RETRY_AFTER_RULE, {"id": 1}, 200, {})
    assert (ok, verifiable) == (False, False)
    assert detail == (
        "Only applies when the reply is 429. This reply was 200, so it wasn't checked."
    )


def test_conditional_rule_on_matching_status_is_checked():
    # Round 9 (G2): "positive integer" was never checked on the header, so a
    # present header is honest Needs review, not PASSED.
    ok, detail, verifiable = _run_assertion_rule(RETRY_AFTER_RULE, {}, 429, {"Retry-After": "30"})
    assert (ok, verifiable) == (False, False)
    assert 'Not checked: "integer"' in detail
    ok, detail, verifiable = _run_assertion_rule(RETRY_AFTER_RULE, {}, 429, {})
    assert (ok, verifiable) == (False, True)
    assert "MISSING" in detail


def test_conditional_rule_with_a_list_of_codes():
    rule = "On 401 or 403, a WWW-Authenticate header must be present"
    ok, detail, verifiable = _run_assertion_rule(rule, {}, 200, {})
    assert (ok, verifiable) == (False, False)
    assert "Only applies when the reply is 401 or 403. This reply was 200" in detail
    ok, detail, verifiable = _run_assertion_rule(rule, {}, 401, {})
    assert (ok, verifiable) == (False, True)
    assert _run_assertion_rule(rule, {}, 403, {"WWW-Authenticate": "Bearer"})[::2] == (True, True)


def test_conditional_rule_with_a_status_class():
    rule = "For 4xx responses, the body must contain an error field"
    assert _run_assertion_rule(rule, {"error": "x"}, 404, {})[::2] == (True, True)
    ok, detail, verifiable = _run_assertion_rule(rule, {"id": 1}, 200, {})
    assert (ok, verifiable) == (False, False)
    assert "Only applies when the reply is 4xx. This reply was 200" in detail


@pytest.mark.parametrize("rule", [
    "when the response is 429, a 'Retry-After' header must be present",
    "If the status is 429, a 'Retry-After' header must be present",
    "if a 429 is returned, a 'Retry-After' header must be present",
    "on 429: a 'Retry-After' header must be present",
    "for 429 responses, a 'Retry-After' header must be present",
    "When rate limited (429), a 'Retry-After' header must be present",
])
def test_condition_phrasings(rule):
    ok, detail, verifiable = _run_assertion_rule(rule, {}, 200, {})
    assert (ok, verifiable) == (False, False)
    assert detail.startswith("Only applies when the reply is 429.")
    assert _run_assertion_rule(rule, {}, 429, {"Retry-After": "1"})[::2] == (True, True)


@pytest.mark.parametrize("rule,data,status,expected", [
    ("Status code must be 200", {}, 200, (True, True)),
    ("Status code must be 200", {}, 404, (False, True)),
    ("must return HTTP 200", {}, 200, (True, True)),
    ("args.num == 123", {"args": {"num": 123}}, 200, (True, True)),
    ("args.num == 123", {"args": {"num": 9}}, 200, (False, True)),
    ("On success, status code 200", {}, 200, (True, True)),
])
def test_rules_without_a_leading_condition_are_unchanged(rule, data, status, expected):
    assert _run_assertion_rule(rule, data, status, {})[::2] == expected


def test_unquoted_name_is_only_read_after_a_condition():
    ok, detail, verifiable = _run_assertion_rule(
        "The body must contain an error field", {"error": "x"}, 404, {})
    assert verifiable is False
    assert "not mechanically verifiable" in detail


# --- leading request conditions ("When If-None-Match is supplied, ...") -----

ETAG_RULE = (
    "When If-None-Match is supplied and matches current ETag, server must "
    "respond with 304 and no body."
)
ACCEPT_RULE = (
    "When Accept header is unsupported (e.g., application/xml), server must "
    "respond with 406 Not Acceptable."
)


@pytest.mark.parametrize("rule,condition", [
    (ETAG_RULE, "If-None-Match is supplied and matches current ETag"),
    # Round 6: "(e.g., …)" asides are dropped before parsing.
    (ACCEPT_RULE, "Accept header is unsupported"),
])
def test_request_condition_is_not_checked(rule, condition):
    ok, detail, verifiable = _run_assertion_rule(rule, {"id": 1}, 200, {})
    assert (ok, verifiable) == (False, False)
    assert detail == (
        f"Only applies when {condition}. Apitrek can't tell if this run met that, "
        "so it wasn't checked."
    )


@pytest.mark.parametrize("status", [200, 404])
def test_request_condition_is_not_checked_even_when_it_would_pass(status):
    ok, detail, verifiable = _run_assertion_rule(
        "If the user does not exist, the API must return 404", {}, status, {})
    assert (ok, verifiable) == (False, False)
    assert detail.startswith("Only applies when the user does not exist.")


def test_request_condition_with_then():
    ok, detail, verifiable = _run_assertion_rule(
        "When the token is expired then the API must return 401", {}, 200, {})
    assert verifiable is False
    assert detail.startswith("Only applies when the token is expired.")


def test_long_request_condition_is_trimmed():
    rule = ("Whenever a request has an invalid body, in particular one missing "
            "the required name field and several others, the API must return 400")
    detail = _run_assertion_rule(rule, {}, 200, {})[1]
    assert detail.startswith("Only applies when a request has an invalid body.")
    long_rule = ("When the client sends a body whose nested address object omits "
                 "the postal code and the country, the API must return 422")
    condition = _run_assertion_rule(long_rule, {}, 200, {})[1].split(". Apitrek")[0]
    assert condition.endswith("…")
    assert len(condition) <= len("Only applies when ") + 61


def test_status_condition_still_comes_first():
    rule = "When 429 is returned, a 'Retry-After' header must be present"
    assert _run_assertion_rule(rule, {}, 200, {})[1].startswith(
        "Only applies when the reply is 429.")
    assert _run_assertion_rule(rule, {}, 429, {"Retry-After": "5"})[::2] == (True, True)


@pytest.mark.parametrize("rule,status,expected", [
    ("Status code must be 200", 200, (True, "Expected HTTP 200, got 200", True)),
    ("must return HTTP 200", 500, (False, "Expected HTTP 200, got 500", True)),
    ("The API must return 404 when the user does not exist", 404,
     (True, "Expected HTTP 404, got 404", True)),
    ("args.num == 123", 200, (True, "field 'args.num' value matches", True)),
])
def test_rules_without_a_leading_request_condition_are_unchanged(rule, status, expected):
    assert _run_assertion_rule(rule, {"args": {"num": 123}}, status, {}) == expected


def test_request_condition_message_uses_only_the_rules_words():
    rule = "When the Authorization header is a revoked token, the API must return 401"
    detail = _run_assertion_rule(rule, {}, 200, {"Authorization": "Bearer SECRET-1"})[1]
    assert "SECRET-1" not in detail
    assert "Only applies when the Authorization header is a revoked token." in detail


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

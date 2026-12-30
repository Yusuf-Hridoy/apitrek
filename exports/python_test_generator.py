"""
Pytest automation script generator.
Transforms AI-generated test cases into runnable pytest Python scripts.
"""

import json
import re
from typing import Any, Dict, List, Optional

from core.assertion_rules import (
    NOTHING_TO_CHECK_REASON,
    borrowed_value_reason,
    without_scenario_label,
    case_has_nothing_to_check,
)
from core.test_executor import (
    MISBEHAVING_SERVER_REASON,
    card_skip_reason,
    expects_only_5xx,
    export_request_headers,
)
from exports.rule_translator import (PY_HELPERS, STATUS_ONLY_PY_COMMENT, plan_rule, pytest_lines,
                                     status_only_case, status_only_content_reason,
                                     status_only_plan)


def _py_str_literal(value: str) -> str:
    """Return a safe Python string literal for `value` (handles quotes, backslashes, newlines)."""
    return repr(str(value))   # repr produces a valid, correctly-escaped Python literal


def _safe_docstring(text: str) -> str:
    """Make `text` safe to place inside a triple-quoted docstring: no stray quotes/backslashes."""
    # Collapse to a single line and neutralize characters that can break a docstring.
    s = str(text).replace("\\", "\\\\").replace('"""', "'''").replace('"', "'")
    s = s.replace("\r", " ").replace("\n", " ").strip()
    return s


def _one_line(text: Any) -> str:
    """Text safe for a ``#`` comment: newlines can't start a line of code."""
    return " ".join(str(text).split())


def _sanitize_name(name: str) -> str:
    """Convert a title into a valid Python function name."""
    name = re.sub(r"[^\w\s-]", "", name.lower())
    name = re.sub(r"[\s-]+", "_", name).strip("_")
    return name or "test_case"


def _build_request_helper() -> str:
    return '''def _make_request(method, url, json=None, headers=None):
    """Send an HTTP request using the requests library."""
    if headers is None:
        headers = {}
    method = method.upper()
    if method == "GET":
        return requests.get(url, headers=headers)
    elif method == "POST":
        return requests.post(url, json=json, headers=headers)
    elif method == "PUT":
        return requests.put(url, json=json, headers=headers)
    elif method == "PATCH":
        return requests.patch(url, json=json, headers=headers)
    elif method == "DELETE":
        return requests.delete(url, headers=headers)
    elif method == "HEAD":
        return requests.head(url, headers=headers)
    elif method == "OPTIONS":
        return requests.options(url, headers=headers)
    else:
        raise ValueError(f"Unsupported HTTP method: {method}")
'''


def _status_assert_line(status_code: Any) -> str:
    """Safe status-code assert. Lists become `in (...)`; non-numeric tokens
    (e.g. an LLM emitting a bare identifier like `client_timeout`) degrade to
    a generic <500 check instead of a NameError/always-false comparison."""
    if isinstance(status_code, bool):
        pass
    elif isinstance(status_code, int):
        return f"    assert response.status_code == {status_code}"
    elif isinstance(status_code, (list, tuple)):
        allowed = [
            int(x) for x in status_code
            if (isinstance(x, int) and not isinstance(x, bool))
            or (isinstance(x, str) and x.strip().isdigit())
        ]
        if allowed:
            return f"    assert response.status_code in ({', '.join(map(str, allowed))})"
    elif isinstance(status_code, str) and status_code.strip().isdigit():
        return f"    assert response.status_code == {int(status_code)}"
    return "    assert response.status_code < 500  # expected status unspecified"


def _build_assertions_for_case(case: Dict[str, Any], sample: Any, request_url: str,
                               stability: Any = None, request_method: Optional[str] = None) -> List[str]:
    """The card's status check and its rules, read as the live runner reads
    them. A rule the runner can't judge is a comment with its reason; a rule
    it can judge becomes asserts (a part it can't judge doesn't decide the
    card, as in the app)."""
    lines = []
    if status_only_case(case, request_url, request_method):
        # As in the app: a PASS here proves the status code only.
        lines.append(f"    {STATUS_ONLY_PY_COMMENT}")
    expected = case.get("expected", {}) or {}
    status_code = expected.get("status_code")
    if status_code is not None:
        lines.append(_status_assert_line(status_code))

    data_line = False
    for index, rule in enumerate(expected.get("validation_rules") or [], start=1):
        plan = plan_rule(rule, assertion_card=False, request_url=request_url, stability=stability,
                         request_method=request_method)
        if "skip" in plan:
            lines.append(f"    # Not checked: {_one_line(plan['skip'])} Rule: {_one_line(rule)}")
            continue
        if not data_line:
            lines.append("    data = _json(response)")
            data_line = True
        lines.append(f"    # Rule: {_one_line(rule)}")
        lines.append(f"    def rule_{index}():")
        lines.extend(pytest_lines(plan, sample, indent="        "))
        lines.append(f"    _optional(rule_{index})")
    return lines


def _generate_case_tests(cases: List[Dict[str, Any]], prefix: str, sample: Any, endpoint: str,
                         method: str = "GET", sample_etag: Any = None,
                         stability: Any = None) -> List[str]:
    """Generate test function strings from a list of test cases."""
    tests = []
    seen_names = set()

    for case in cases:
        case_id = case.get("id", "")
        title = case.get("title", "Untitled")
        description = case.get("description", "")

        base_name = _sanitize_name(title)
        name = f"test_{prefix}_{base_name}"
        if name in seen_names:
            idx = 1
            while f"{name}_{idx}" in seen_names:
                idx += 1
            name = f"{name}_{idx}"
        seen_names.add(name)

        doc_parts = [p for p in [case_id, title, description] if p]
        docstring = " - ".join(doc_parts)

        skip = case.get("skip")
        if not skip:
            # Needs review in Apitrek before any reply is read (a load test,
            # a misbehaving server, its own made-up login header, ...): a skip
            # with that reason, never a request with a placeholder token.
            # Read first, as in the app ("Slow client timeout handling").
            reason = card_skip_reason({**case, "category": case.get("category") or prefix},
                                      endpoint, method, sample_etag)
            if reason:
                skip = {"reason": reason}
        if not skip and case_has_nothing_to_check(case):
            # Needs review in Apitrek too: no expected status, no rules.
            skip = {"reason": NOTHING_TO_CHECK_REASON}
        if skip:
            # Skipped in Apitrek too (e.g. a login test on a public endpoint):
            # export as a pytest skip, never a fake pass. The reason is escaped
            # the same way as every other dynamic string.
            reason = skip.get("reason", "") if isinstance(skip, dict) else str(skip)
            tests.append("\n".join([
                "",
                f"@pytest.mark.skip(reason={_py_str_literal(reason)})",
                f"def {name}():",
                f'    """{_safe_docstring(docstring)}"""',
                "    pass",
            ]))
            continue

        # Each case sends the request its scenario describes: the LLM's
        # per-case request object wins; baseline ENDPOINT/HTTP_METHOD only
        # fill in fields the case leaves unset. This is what makes
        # "missing/malformed Authorization header" and "non-numeric path"
        # tests actually differ from the positive baseline.
        req = case.get("request", {}) or {}
        ep = req.get("endpoint")
        url_expr = "ENDPOINT"
        if ep and ep != endpoint:
            url_expr = _py_str_literal(ep)

        case_method = req.get("method")
        method_expr = _py_str_literal(case_method) if case_method else "HTTP_METHOD"

        kwargs = []
        body = req.get("body")
        if body is not None:
            kwargs.append(f"json={json.dumps(body)}")
        # A login test sends the fixed test value; never the AI's token.
        headers = export_request_headers(case)
        if isinstance(headers, dict) and headers:
            kwargs.append(f"headers={json.dumps(headers)}")
        kwarg_str = (", " + ", ".join(kwargs)) if kwargs else ""

        request_call = f"    response = _make_request({method_expr}, {url_expr}{kwarg_str})"

        test_lines = [
            "",
            f"def {name}():",
            f'    """{_safe_docstring(docstring)}"""',
            request_call,
        ]
        if expects_only_5xx(case):
            # As in the app: only a 5xx reply can show this; a healthy reply
            # is a skip, never a failure.
            test_lines += [
                "    if response.status_code < 500:",
                f"        pytest.skip({_py_str_literal(MISBEHAVING_SERVER_REASON)})",
            ]

        assertion_lines = _build_assertions_for_case(case, sample, ep or endpoint, stability,
                                                     request_method=case_method or method)
        if not assertion_lines:
            test_lines.append("    assert response is not None")
        else:
            test_lines.extend(assertion_lines)
        content_reason = status_only_content_reason(case, ep or endpoint, case_method or method)
        if content_reason:
            # As in the app: a card about the reply's content with nothing
            # but its status to check. A wrong status still fails (above);
            # a right one only proves the status, so it's a skip.
            test_lines.append(f"    pytest.skip({_py_str_literal(content_reason)})")

        tests.append("\n".join(test_lines))

    return tests


def _generate_assertion_tests(assertions: List[Dict[str, Any]], sample: Any, endpoint: str,
                              stability: Any = None, method: Optional[str] = None) -> List[str]:
    """Generate test functions from AI assertion rules."""
    tests = []
    seen_names = set()

    for idx, assertion in enumerate(assertions):
        rule = assertion.get("rule", f"assertion_{idx}")
        category = assertion.get("category", "general")
        severity = assertion.get("severity", "medium")

        base_name = _sanitize_name(rule)
        name = f"test_assertion_{base_name}"
        if name in seen_names:
            counter = 1
            while f"{name}_{counter}" in seen_names:
                counter += 1
            name = f"{name}_{counter}"
        seen_names.add(name)

        # The same reading as the live runner on an assertion card.
        # The guards run on the fetched sample, as in the app.
        reply = {"body": sample, "status": 200, "headers": {}} if sample is not None else None
        if assertion.get("same_request_as"):
            # The scenario label names the normal request (as in the app).
            rule = without_scenario_label(rule)
        plan = plan_rule(rule, assertion_card=True, request_url=endpoint, stability=stability,
                         reply=reply, request_method=method)
        skip_reason = plan.get("skip")
        if assertion.get("uses_request_of"):
            skip_reason = borrowed_value_reason(assertion["uses_request_of"])
        if skip_reason:
            # Same verdict as the live runner: not checkable on the baseline
            # request, so a skip with the reason, never a failing assert.
            test_lines = [
                "",
                f"@pytest.mark.skip(reason={_py_str_literal(skip_reason)})",
                f"def {name}():",
                f'    """{_safe_docstring(f"[{severity}] {category}: {rule}")}"""',
                "    pass",
            ]
        else:
            test_lines = [
                "",
                f"def {name}():",
                f'    """{_safe_docstring(f"[{severity}] {category}: {rule}")}"""',
                "    response = _make_request(HTTP_METHOD, ENDPOINT)",
                "    data = _json(response)",
            ]
            if status_only_plan(plan):
                test_lines.append(f"    {STATUS_ONLY_PY_COMMENT}")
            test_lines.extend(pytest_lines(plan, sample))
        tests.append("\n".join(test_lines))

    return tests


def generate_pytest_script(endpoint: str, method: str, test_data: Dict[str, Any]) -> str:
    """
    Generate a pytest-compatible Python script from structured test data.

    Args:
        endpoint: The API endpoint URL.
        method: HTTP method used.
        test_data: Dict with keys positive_test_cases, negative_test_cases,
                   edge_cases, assertions.

    Returns:
        A string containing the full Python script.
    """
    if not endpoint:
        endpoint = "https://example.com/api"
    if not method:
        method = "GET"

    positive_cases = test_data.get("positive_test_cases") or []
    negative_cases = test_data.get("negative_test_cases") or []
    edge_cases = test_data.get("edge_cases") or []
    assertions = test_data.get("assertions") or []
    sample = test_data.get("sample_response")
    sample_etag = test_data.get("sample_etag")
    stability = test_data.get("stability")

    parts = [
        '"""',
        "Auto-generated pytest API tests",
        f"Endpoint: {_safe_docstring(endpoint)}",
        f"Method: {_safe_docstring(method)}",
        '"""',
        "",
        "import json",
        "import re",
        "from urllib.parse import parse_qsl, urlsplit",
        "",
        "import pytest",
        "import requests",
        "",
        f"ENDPOINT = {_py_str_literal(endpoint)}",
        f"HTTP_METHOD = {_py_str_literal(method.upper())}",
        "",
        _build_request_helper(),
    ]

    if positive_cases:
        parts.append("\n# --- Positive Test Cases ---")
        parts.extend(_generate_case_tests(positive_cases, "positive", sample, endpoint, method, sample_etag,
                                          stability))

    if negative_cases:
        parts.append("\n# --- Negative Test Cases ---")
        parts.extend(_generate_case_tests(negative_cases, "negative", sample, endpoint, method, sample_etag,
                                          stability))

    if edge_cases:
        parts.append("\n# --- Edge Cases ---")
        parts.extend(_generate_case_tests(edge_cases, "edge", sample, endpoint, method, sample_etag,
                                          stability))

    if assertions:
        parts.append("\n# --- Assertions ---")
        parts.extend(_generate_assertion_tests(assertions, sample, endpoint, stability, method))

    if not any([positive_cases, negative_cases, edge_cases, assertions]):
        parts.append("\ndef test_endpoint_is_reachable():")
        parts.append('    """Minimal smoke test — no AI-generated cases available."""')
        parts.append("    response = _make_request(HTTP_METHOD, ENDPOINT)")
        parts.append("    assert response.status_code in (200, 201, 204)")

    # Rule checks read the reply the way Apitrek does: define the helpers.
    if any("_json(response)" in p for p in parts):
        parts.insert(parts.index(_build_request_helper()) + 1, PY_HELPERS)
    return "\n".join(parts)

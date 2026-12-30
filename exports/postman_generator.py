"""
Postman Collection generator.
Transforms AI-generated test cases into a valid Postman Collection JSON.
"""

import json
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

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
    expected_status_codes,
    export_request_headers,
)
from exports.rule_translator import (STATUS_ONLY_SUFFIX, plan_rule, postman_lines, status_only_case,
                                     status_only_content_reason, status_only_plan)


def _parse_url(url: str) -> Dict[str, Any]:
    """Parse a URL into Postman URL object format."""
    parsed = urlparse(url)
    protocol = parsed.scheme or "https"
    host = parsed.hostname.split(".") if parsed.hostname else ["example", "com"]
    path = [p for p in parsed.path.split("/") if p]

    query = []
    if parsed.query:
        for param in parsed.query.split("&"):
            if "=" in param:
                key, value = param.split("=", 1)
                query.append({"key": key, "value": value})
            else:
                query.append({"key": param, "value": ""})

    url_obj: Dict[str, Any] = {
        "raw": url,
        "protocol": protocol,
        "host": host,
        "path": path,
    }
    if query:
        url_obj["query"] = query
    return url_obj


def _build_headers(headers: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Convert a dict of headers into Postman header objects."""
    if not headers:
        return []
    return [{"key": str(k), "value": str(v), "type": "text"} for k, v in headers.items()]


def _build_body(body: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Build a Postman request body object for raw JSON."""
    if body is None:
        return None
    return {
        "mode": "raw",
        "raw": json.dumps(body, indent=2),
        "options": {"raw": {"language": "json"}},
    }


def _allowed_statuses(status_code: Any) -> Optional[List[int]]:
    """Normalize an expected status_code (int / digit-str / list of those) to a
    list of ints, or None when it isn't a concrete status (so callers emit a
    generic check instead of invalid JS like pm.response.to.have.status([200]))."""
    if isinstance(status_code, bool):
        return None
    if isinstance(status_code, int):
        return [status_code]
    if isinstance(status_code, str) and status_code.strip().isdigit():
        return [int(status_code)]
    if isinstance(status_code, (list, tuple)):
        allowed = [
            int(x) for x in status_code
            if (isinstance(x, int) and not isinstance(x, bool))
            or (isinstance(x, str) and x.strip().isdigit())
        ]
        return allowed or None
    return None


def _build_test_script(expected: Dict[str, Any], request_url: str, stability: Any = None,
                       request_method: Optional[str] = None, status_only: bool = False) -> List[str]:
    """Generate Postman test-script lines from expected assertions.

    ``status_only``: nothing but the status code is checked, so each test
    name says so, as the app does."""
    lines: List[str] = []
    label = STATUS_ONLY_SUFFIX if status_only else ""
    status_code = expected.get("status_code")
    if status_code is not None:
        allowed = _allowed_statuses(status_code)
        if allowed and len(allowed) == 1:
            lines.append(f'pm.test("Status code is {allowed[0]}{label}", function () {{')
            lines.append(f"    pm.response.to.have.status({allowed[0]});")
            lines.append("});")
            lines.append("")
        elif allowed:
            lines.append(f'pm.test("Status code is one of {allowed}{label}", function () {{')
            lines.append(f"    pm.expect(pm.response.code).to.be.oneOf({json.dumps(allowed)});")
            lines.append("});")
            lines.append("")
        else:
            lines.append(f'pm.test("Status code is not a server error{label}", function () {{')
            lines.append("    pm.expect(pm.response.code).to.be.below(500);")
            lines.append("});")
            lines.append("")

    # Each rule is read as the live runner reads it: a rule it can't judge is
    # a skipped test with the reason; the others run the same checks.
    evaluator = True
    for rule in expected.get("validation_rules") or []:
        plan = plan_rule(rule, assertion_card=False, request_url=request_url, stability=stability,
                         request_method=request_method)
        if "skip" in plan:
            lines.append(f'pm.test.skip({json.dumps(f"[NOT CHECKED] {rule} — {plan['skip']}")}, function () {{}});')
        else:
            lines.extend(postman_lines(plan, f"{rule}{label}", evaluator=evaluator))
            evaluator = False
        lines.append("")

    return lines


def _build_case_item(case: Dict[str, Any], default_endpoint: str, default_method: str,
                     sample_etag: Any = None, stability: Any = None) -> Dict[str, Any]:
    """Build a Postman item from a single test case."""
    title = case.get("title", "Untitled")
    case_id = case.get("id", "")
    description = case.get("description", "")

    request_info = case.get("request", {}) or {}
    method = (request_info.get("method") or default_method).upper()
    # Each case sends the request its scenario describes: per-case endpoint,
    # headers, and body from the LLM's request object; baseline only as fallback.
    endpoint = request_info.get("endpoint") or default_endpoint
    # A login test sends the fixed test value; never the AI's token.
    request_headers = export_request_headers(case)
    request_body = request_info.get("body")

    expected = case.get("expected", {}) or {}
    skip = case.get("skip")
    if skip:
        # Skipped in Apitrek too (e.g. a login test on a public endpoint):
        # export as a Postman skip, never a fabricated pass. The title is
        # JSON-escaped like every other dynamic script string.
        script_lines = [
            f'pm.test.skip({json.dumps(f"[SKIPPED] {title}")}, function () {{}});',
        ]
    elif card_skip_reason(case, default_endpoint, default_method, sample_etag):
        # Needs review in Apitrek before any reply is read (load test,
        # misbehaving server, its own made-up login header, ...). The
        # caller sets the case's category from its section. Read before
        # "nothing to check", as in the app.
        reason = card_skip_reason(case, default_endpoint, default_method, sample_etag)
        script_lines = [
            f'pm.test.skip({json.dumps(f"[NOT CHECKED] {title} — {reason}")}, function () {{}});',
        ]
    elif case_has_nothing_to_check(case):
        script_lines = [
            f'pm.test.skip({json.dumps(f"[NOT CHECKED] {title} — {NOTHING_TO_CHECK_REASON}")}, function () {{}});',
        ]
    else:
        script_lines = _build_test_script(expected, endpoint, stability, request_method=method,
                                          status_only=status_only_case(case, endpoint, method))
        if expects_only_5xx(case):
            # As in the app: only a 5xx reply can show this; a healthy reply
            # is a skip, never a failure.
            skip_title = json.dumps(f"[NOT CHECKED] {title} — {MISBEHAVING_SERVER_REASON}")
            script_lines = (
                ["if (pm.response.code < 500) {",
                 f"    pm.test.skip({skip_title}, function () {{}});",
                 "} else {"]
                + ["    " + line if line else line for line in script_lines]
                + ["}"]
            )
        content_reason = status_only_content_reason(case, endpoint, method)
        if content_reason:
            # As in the app: a card about the reply's content with nothing
            # but its status to check. A wrong status still fails; a right
            # one only proves the status, so it's a skip.
            skip_title = json.dumps(f"[NOT CHECKED] {title} — {content_reason}")
            script_lines = (
                [f"if ({json.dumps(expected_status_codes(case))}.indexOf(pm.response.code) >= 0) {{",
                 f"    pm.test.skip({skip_title}, function () {{}});",
                 "} else {"]
                + ["    " + line if line else line for line in script_lines]
                + ["}"]
            )

    item: Dict[str, Any] = {
        "name": f"{case_id} - {title}" if case_id else title,
        "request": {
            "method": method,
            "header": _build_headers(request_headers) if isinstance(request_headers, dict) else [],
            "url": _parse_url(endpoint),
            "description": description,
        },
        "response": [],
    }

    if request_body is not None:
        item["request"]["body"] = _build_body(request_body)

    if script_lines:
        item["event"] = [
            {
                "listen": "test",
                "script": {
                    "exec": script_lines,
                    "type": "text/javascript",
                },
            }
        ]

    return item


def _build_assertion_item(assertion: Dict[str, Any], endpoint: str, method: str,
                          stability: Any = None, sample: Any = None) -> Dict[str, Any]:
    """Build a Postman item from an assertion rule."""
    rule = assertion.get("rule", "Assertion")
    category = assertion.get("category", "general")
    severity = assertion.get("severity", "medium")

    # The same reading as the live runner on an assertion card.
    # The guards run on the fetched sample, as in the app.
    reply = {"body": sample, "status": 200, "headers": {}} if sample is not None else None
    # The scenario label names the normal request (as in the app).
    checked_rule = without_scenario_label(rule) if assertion.get("same_request_as") else rule
    plan = plan_rule(checked_rule, assertion_card=True, request_url=endpoint, stability=stability,
                     reply=reply, request_method=method)
    skip_reason = plan.get("skip")
    if assertion.get("uses_request_of"):
        skip_reason = borrowed_value_reason(assertion["uses_request_of"])
    if skip_reason:
        # Same verdict as the live runner: skipped with the reason.
        script_lines = [
            f'pm.test.skip({json.dumps(f"[NOT CHECKED] [{severity}] {category}: {rule} — {skip_reason}")}, function () {{}});',
        ]
    else:
        label = STATUS_ONLY_SUFFIX if status_only_plan(plan) else ""
        script_lines = postman_lines(plan, f"[{severity}] {category}: {rule}{label}")

    return {
        "name": f"[{severity}] {rule}",
        "request": {
            "method": method.upper(),
            "header": [],
            "url": _parse_url(endpoint),
            "description": f"Category: {category}, Severity: {severity}",
        },
        "response": [],
        "event": [
            {
                "listen": "test",
                "script": {
                    "exec": script_lines,
                    "type": "text/javascript",
                },
            }
        ],
    }


def generate_postman_collection(
    endpoint: str,
    method: str,
    test_data: Dict[str, Any],
    headers: Optional[Dict[str, Any]] = None,
    request_body: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Generate a Postman Collection v2.1 JSON string from structured test data.

    Args:
        endpoint: The API endpoint URL.
        method: Default HTTP method.
        test_data: Dict with keys positive_test_cases, negative_test_cases,
                   edge_cases, assertions.
        headers: Optional global headers to apply to requests.
        request_body: Optional global request body to apply to requests.

    Returns:
        A JSON string representing a valid Postman Collection.
    """
    if not endpoint:
        endpoint = "https://example.com/api"
    if not method:
        method = "GET"

    positive_cases = test_data.get("positive_test_cases") or []
    negative_cases = test_data.get("negative_test_cases") or []
    edge_cases = test_data.get("edge_cases") or []
    assertions = test_data.get("assertions") or []
    sample_etag = test_data.get("sample_etag")
    stability = test_data.get("stability")

    items: List[Dict[str, Any]] = []

    for category, cases in (("positive", positive_cases), ("negative", negative_cases),
                            ("edge", edge_cases)):
        for case in cases:
            case = {**case, "category": case.get("category") or category}
            items.append(_build_case_item(case, endpoint, method, sample_etag, stability))
    for assertion in assertions:
        items.append(_build_assertion_item(assertion, endpoint, method, stability,
                                           test_data.get("sample_response")))

    if not items:
        # Minimal fallback collection with a smoke-test request
        items.append(
            {
                "name": "Smoke Test",
                "request": {
                    "method": method.upper(),
                    "header": _build_headers(headers),
                    "url": _parse_url(endpoint),
                    "description": "Minimal smoke test — no AI-generated cases available.",
                },
                "response": [],
                "event": [
                    {
                        "listen": "test",
                        "script": {
                            "exec": [
                                'pm.test("Response status is valid", function () {',
                                "    pm.expect(pm.response.code).to.be.oneOf([200, 201, 204]);",
                                "});",
                            ],
                            "type": "text/javascript",
                        },
                    }
                ],
            }
        )

    # Apply global headers / body to items that don't already define them
    if headers:
        for item in items:
            if not item["request"].get("header"):
                item["request"]["header"] = _build_headers(headers)

    if request_body:
        for item in items:
            if not item["request"].get("body"):
                item["request"]["body"] = _build_body(request_body)

    collection = {
        "info": {
            "name": f"API Tests - {endpoint}",
            "description": f"Auto-generated Postman collection for {endpoint}",
            "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json",
        },
        "item": items,
    }

    return json.dumps(collection, indent=2)

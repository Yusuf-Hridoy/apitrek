"""
Fixed "fix it like this" templates for the Agent Readiness checks.

Plain code, no AI: each entry is (problem sentence, fix example). ``<field>``
and ``<type>`` are filled with the probed field's name and its expected type —
never with a value taken from the API's response.
"""
from typing import Dict, Optional, Tuple

_PROBLEM_JSON_400 = """HTTP/1.1 400 Bad Request
Content-Type: application/problem+json

{
  "type": "/errors/invalid-field",
  "title": "Invalid field",
  "detail": "<field> must be a <type>",
  "errors": [{"field": "<field>", "reason": "expected <type>"}]
}"""

FIXES: Dict[str, Tuple[str, str]] = {
    "E1": (
        "The error doesn't name the field, so an agent can't tell what to change.",
        _PROBLEM_JSON_400,
    ),
    "E1_2xx": (
        "The API accepted a wrong value. An agent won't know its data is bad.",
        "Check the type of <field> and reply 400 with the field name when it's wrong.\n\n"
        + _PROBLEM_JSON_400,
    ),
    "E_5xx": (
        "A bad request crashed the server. An agent will think it's a temporary "
        "outage and keep retrying.",
        "Validate input before using it, and reply 400 with the field name.\n\n"
        + _PROBLEM_JSON_400,
    ),
    "E2": (
        "The error doesn't say which field is missing.",
        """HTTP/1.1 400 Bad Request
Content-Type: application/problem+json

{
  "title": "Missing field",
  "detail": "<field> is required",
  "errors": [{"field": "<field>", "reason": "required"}]
}""",
    ),
    "E3": (
        "An HTML error page costs an agent thousands of tokens and has no clear next step.",
        """Return JSON errors when the request sends Accept: application/json.

HTTP/1.1 404 Not Found
Content-Type: application/problem+json

{"type": "/errors/not-found", "title": "Not found", "status": 404}""",
    ),
    "E3_partly": (
        "Some errors don't come back as JSON, so an agent can't read every error the same way.",
        """Return JSON errors when the request sends Accept: application/json.

HTTP/1.1 400 Bad Request
Content-Type: application/problem+json

{"type": "/errors/invalid-request", "title": "Invalid request", "status": 400}""",
    ),
    "E4": (
        "The error has no standard shape, so an agent has to guess where the message is.",
        """HTTP/1.1 400 Bad Request
Content-Type: application/problem+json

{
  "type": "/errors/invalid-request",
  "title": "Invalid request",
  "status": 400,
  "detail": "Explain what was wrong and how to fix it"
}""",
    ),
    "E5": (
        "A wrong path didn't return a clear 404, so an agent can't tell "
        "\"wrong address\" from \"no data\".",
        """HTTP/1.1 404 Not Found
Content-Type: application/problem+json

{"type": "/errors/not-found", "title": "Not found", "status": 404, "detail": "No route matches this path"}""",
    ),
    "E5_partly": (
        "The 404 isn't JSON, so an agent has to read free text to tell "
        "\"wrong address\" from \"no data\".",
        """HTTP/1.1 404 Not Found
Content-Type: application/problem+json

{"type": "/errors/not-found", "title": "Not found", "status": 404, "detail": "No route matches this path"}""",
    ),
    "R1": (
        "An agent can't see how many calls it has left, so it only slows down "
        "after it's blocked.",
        """RateLimit-Policy: 100;w=60
RateLimit: limit=100, remaining=37, reset=21""",
    ),
    "R2": (
        "Without Retry-After, an agent retries right away and gets blocked again.",
        """HTTP/1.1 429 Too Many Requests
Retry-After: 30""",
    ),
    "R3": (
        "Errors don't say if a retry will help, so an agent may retry things "
        "that will never work.",
        """{"title": "Rate limited", "retryable": true, "retry_after": 30}

{"title": "Invalid field", "retryable": false}""",
    ),
    "L1": (
        "The login error doesn't say what's missing, so an agent can't fix its own request.",
        """HTTP/1.1 401 Unauthorized
WWW-Authenticate: Bearer error="invalid_token"
Content-Type: application/problem+json

{"title": "Unauthorized", "detail": "Bearer token missing or expired"}""",
    ),
    "L1_2xx": (
        "The request worked without the login headers, so an agent can't tell "
        "if login is needed.",
        """Reply 401 when the login is missing:

HTTP/1.1 401 Unauthorized
WWW-Authenticate: Bearer error="invalid_token"
Content-Type: application/problem+json

{"title": "Unauthorized", "detail": "Bearer token missing or expired"}""",
    ),
    "D1": (
        "An agent can't find a machine-readable description of this API.",
        "Publish your OpenAPI spec at /openapi.json.",
    ),
    "D2": (
        "AI tools have no pointer to your docs or how to connect.",
        """/llms.txt
# Example Shop API
> Orders, products and customers for the Example Shop.
- Docs: https://example.com/docs
- OpenAPI spec: https://example.com/openapi.json

/.well-known/mcp.json
{"name": "example-shop", "url": "https://example.com/mcp", "transport": "http"}""",
    ),
}


def fix_for(
    key: str, field: Optional[str] = None, field_type: Optional[str] = None
) -> Tuple[str, str]:
    """(problem, fix) for a template key, with the field name and type filled in."""
    problem, fix = FIXES[key]
    if field is not None:
        fix = fix.replace("<field>", field)
    if field_type is not None:
        fix = fix.replace("<type>", field_type)
    return problem, fix

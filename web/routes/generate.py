"""
FastAPI route for generating API test cases.
Reuses Phase 1 core engine.
"""
import copy
import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from core.generator import flag_borrowed_values, generate_test_cases
from core.auth_check import classify_auth, is_auth_test
from core.live_fetcher import (
    fetch_api_response, fetch_with_status, InvalidTargetError, LiveFetchError,
)
from core.test_executor import WRITE_METHODS
from core.stability_check import (
    apply_stability_to_assertions,
    compare_responses,
    stability_skipped,
)
from web.client_id import browser_id, ensure_browser_id
from web.limiter import limiter, LIMIT_GENERATE
from core.database import save_session, save_test_cases, delete_session

router = APIRouter(tags=["generate"])
logger = logging.getLogger(__name__)


def _cases_for_db(result: Dict[str, Any]) -> list:
    """Flatten a generation result into database test-case rows."""
    rows = []
    for category, key in (
        ("positive", "positive_test_cases"),
        ("negative", "negative_test_cases"),
        ("edge", "edge_cases"),
    ):
        for case in result.get(key) or []:
            expected = case.get("expected") or {}
            # The skip marker rides inside the stored payload so restored
            # sessions keep it; it is split back out on history reload.
            case_payload = case.get("request")
            if case.get("skip"):
                case_payload = {**(case_payload or {}), "skip": case["skip"]}
            rows.append({
                "category": category,
                "title": case.get("title"),
                "description": case.get("description"),
                "expected_status": expected.get("status_code"),
                "assertions": expected.get("validation_rules"),
                "payload": case_payload,
                # Original LLM id (e.g. "TC-POS-01") — lets history reload match
                # stored execution results back to their restored cards.
                "case_ref": case.get("id"),
            })
    for assertion in result.get("assertions") or []:
        rows.append({
            "category": "assertion",
            "title": assertion.get("rule"),
            "description": assertion.get("category"),
            "expected_status": None,
            "assertions": [assertion.get("rule")] if assertion.get("rule") else [],
            # No schema column for grounding, so the verdict + evidence ride in
            # the assertion row's payload. save_test_cases() passes payload
            # through redact_payload(); previews are pre-masked in the generator.
            "payload": {
                "grounded": assertion.get("grounded", False),
                "grounding": assertion.get("grounding"),
                "stability": assertion.get("stability"),
                "uses_request_of": assertion.get("uses_request_of"),
                "same_request_as": assertion.get("same_request_as"),
            },
            "severity": assertion.get("severity"),
            "grounded": assertion.get("grounded", False),
            # The runner keys execution results by case id; assertions get a
            # stable generated id (TC-AST-01...) above so every assertion
            # result restores onto the right card instead of colliding on an
            # empty id.
            "case_ref": assertion.get("id"),
        })
    return rows


class GenerateRequest(BaseModel):
    endpoint: str = Field(..., description="API endpoint URL")
    method: str = Field(default="GET", description="HTTP method")
    auto_fetch: bool = Field(
        default=False, description="Automatically fetch sample response from the live API"
    )
    stability_check: bool = Field(
        default=False,
        description="Call the endpoint 3 times (GET only) to detect fields that change",
    )
    headers: Optional[Dict[str, Any]] = Field(
        default=None, description="Optional request headers"
    )
    request_body: Optional[Dict[str, Any]] = Field(
        default=None, description="Optional request body for POST/PUT/PATCH"
    )
    sample_response: Optional[Any] = Field(
        default=None, description="Optional sample JSON response (manual fallback)"
    )
    write_confirmed: bool = Field(
        default=False,
        description="The user confirmed that auto-fetch may send a POST, PUT, PATCH or DELETE",
    )

    model_config = ConfigDict(json_schema_extra={
        "example": {
            "endpoint": "https://fakestoreapi.com/products/1",
            "method": "GET",
            "auto_fetch": False,
            "headers": {},
            "request_body": {},
            "sample_response": {
                "id": 1,
                "title": "test product",
                "price": 109.95,
            },
        }
    })


GENERATE_FAILED_MESSAGE = "Generate didn't work this time. Try again."

# A slow Generate can be retried by something between the browser and the
# app, which made two History sessions and doubled the AI cost. The browser
# sends one X-Apitrek-Request-Id per Generate; a repeat with the same id (for
# the same browser) gets the first result, and no new session, for 5 minutes.
REQUEST_ID_HEADER = "X-Apitrek-Request-Id"
REQUEST_ID_TTL_SECONDS = 5 * 60
_REQUEST_ID_WAIT_SECONDS = 120
_request_lock = threading.Lock()
_recent_requests: Dict[Tuple[str, str], Dict[str, Any]] = {}


def _claim_request(key: Tuple[str, str]) -> Tuple[bool, Dict[str, Any]]:
    """(first, entry): ``first`` is True when this id hasn't been seen."""
    now = time.monotonic()
    with _request_lock:
        for old in [k for k, v in _recent_requests.items()
                    if now - v["at"] > REQUEST_ID_TTL_SECONDS]:
            _recent_requests.pop(old, None)
        entry = _recent_requests.get(key)
        if entry is not None:
            return False, entry
        entry = {"at": now, "done": threading.Event(), "result": None}
        _recent_requests[key] = entry
        return True, entry


@router.post("/generate-tests")
@limiter.limit(LIMIT_GENERATE)
def generate_tests(request: Request, response: Response, payload: GenerateRequest) -> Dict[str, Any]:
    """
    Generate structured API test cases using the Phase 1 AI engine.

    An unexpected error is logged (type and message) and answered with a
    plain 500 the browser can show, never a bare crash.
    """
    request_id = (request.headers.get(REQUEST_ID_HEADER) or "").strip()[:100]
    entry = None
    if request_id:
        first, entry = _claim_request((browser_id(request) or "", request_id))
        if not first:
            # Wait for the first request (it may still be running), then
            # answer with its result. If it failed, generate normally.
            entry["done"].wait(_REQUEST_ID_WAIT_SECONDS)
            if entry["result"] is not None:
                logger.warning("duplicate generate request ignored")
                return copy.deepcopy(entry["result"])
            entry = None
    try:
        result = _generate_tests(request, response, payload)
    except HTTPException:
        _release_request(entry)
        raise
    except Exception as e:
        _release_request(entry)
        logger.error("Generate failed: %s: %s", type(e).__name__, e)
        raise HTTPException(status_code=500, detail=GENERATE_FAILED_MESSAGE)
    if entry is not None:
        entry["result"] = copy.deepcopy(result)
        entry["done"].set()
    return result


def _release_request(entry: Optional[Dict[str, Any]]) -> None:
    """A failed Generate isn't cached: a retry with the same id runs again."""
    if entry is None:
        return
    with _request_lock:
        for key, value in list(_recent_requests.items()):
            if value is entry:
                _recent_requests.pop(key, None)
    entry["done"].set()


def _generate_tests(request: Request, response: Response, payload: GenerateRequest) -> Dict[str, Any]:
    if not payload.endpoint or not payload.endpoint.strip():
        raise HTTPException(status_code=422, detail="Endpoint is required.")

    endpoint = payload.endpoint.strip()
    method = payload.method.upper()
    sample_response = payload.sample_response
    stability = None
    auth_check = None
    sample_etag = None
    sample_status = None
    # Round 12: getting a sample with a write method sends a real write, so
    # it happens only after the user's confirm. Without it, Generate goes
    # on without a sample, as when auto-fetch is off.
    auto_fetch = payload.auto_fetch and (
        method not in WRITE_METHODS or payload.write_confirmed)

    if auto_fetch:
        # Coerce header values to strings for safe HTTP transmission
        headers = None
        if payload.headers:
            headers = {str(k): str(v) for k, v in payload.headers.items()}

        # 401/403 no longer abort generation: the status is reported back so
        # the auth state can be classified and shown to the user. A blocked
        # or invalid URL is the user's input (400); a target that fails
        # (5xx, timeout, no connection) still aborts with a 502.
        try:
            result_fetch = fetch_with_status(
                endpoint=endpoint,
                method=method,
                headers=headers,
                request_body=payload.request_body,
            )
        except InvalidTargetError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except LiveFetchError as e:
            raise HTTPException(status_code=502, detail=str(e))
        auth_check = classify_auth(headers, result_fetch["status"])
        sample_status = result_fetch["status"]
        if 200 <= result_fetch["status"] < 300:
            sample_response = result_fetch["body"]
            # The real ETag: a 304 test is judged only when it sends this.
            sample_etag = result_fetch.get("etag")
        else:
            # An error body is not the endpoint's real response.
            sample_response = None

        if payload.stability_check:
            if 200 <= result_fetch["status"] < 300:
                if method == "GET":
                    try:
                        # Two more calls through the same SSRF-guarded path. A
                        # repeat-call failure never breaks generation.
                        extra = [
                            fetch_api_response(
                                endpoint=endpoint,
                                method=method,
                                headers=headers,
                                request_body=payload.request_body,
                            )
                            for _ in range(2)
                        ]
                        stability = compare_responses([sample_response, *extra])
                    except LiveFetchError:
                        stability = stability_skipped(
                            "A repeat call failed, so stability couldn't be checked."
                        )
                else:
                    stability = stability_skipped(
                        "Stability check runs on GET only, so repeat calls can't "
                        "create or change data."
                    )
            else:
                stability = stability_skipped(
                    "Your request was rejected, so stability wasn't checked."
                )
    elif payload.stability_check:
        stability = stability_skipped("Turn on auto-fetch to run the stability check.")

    result = generate_test_cases(
        endpoint=endpoint,
        method=method,
        sample_response=sample_response,
        auth_state=auth_check,
        sample_status=sample_status,
    )

    if "_error" in result:
        raise HTTPException(status_code=502, detail=result["_error"])
    # Soft notes (a section the AI left out) go back with the results.
    result["warnings"] = list(result.pop("_warnings", None) or [])

    # Assertions carry no LLM id of their own; give each a stable one so the
    # runner keys its execution result by something unique (an empty id would
    # collide across every assertion in the session and silently drop results
    # on history reload). _cases_for_db persists the same id as case_ref.
    for i, assertion in enumerate(result.get("assertions") or [], start=1):
        if isinstance(assertion, dict) and not assertion.get("id"):
            assertion["id"] = f"TC-AST-{i:02d}"

    # An assertion whose value only one test case's request sends can't be
    # checked on the normal run (it would fail falsely); flag it.
    flag_borrowed_values(result, endpoint, payload.headers, payload.request_body, method=method)

    # expose the fetched response so exporters can build schema-driven assertions
    if sample_response is not None:
        result["sample_response"] = sample_response
    if sample_etag:
        result["sample_etag"] = sample_etag

    if auth_check is not None:
        result["auth_check"] = auth_check
        if auth_check["state"] == "public":
            # The AI may still write login tests. On a public endpoint they can
            # never pass — keep them visible but mark them skipped (never sent).
            for key in ("positive_test_cases", "negative_test_cases", "edge_cases"):
                for case in result.get(key) or []:
                    if isinstance(case, dict) and is_auth_test(case):
                        case["skip"] = {
                            "reason": "No login needed here, so a test expecting 401 or 403 can't pass."
                        }

    # Tag assertions with per-field stability; the strip summarises the rest.
    # apply_stability_to_assertions pops the internal raw-values key, so only
    # masked previews ever leave the server.
    if stability is not None:
        if stability.get("ran"):
            apply_stability_to_assertions(result.get("assertions") or [], stability)
        result["stability"] = stability

    # Persist the session for history (best-effort; never breaks generation).
    # The mode is passed explicitly so functional runs never land in the
    # security history bucket. History is scoped to this browser's anonymous
    # id, and the stability summary rides along so a reload can rebuild the
    # strip, not just the per-assertion tags.
    try:
        client_id = ensure_browser_id(request, response)
        session_id = save_session(
            endpoint=endpoint,
            method=method,
            headers=payload.headers,
            body=payload.request_body,
            sample_response=sample_response,
            mode="functional",
            auth_check=auth_check,
            client_id=client_id,
            stability=stability,
        )
        try:
            save_test_cases(session_id, _cases_for_db(result))
        except Exception as e:
            # Cases are the point of a history row — a session that saved no
            # test rows would reload as a useless "0 tests" entry. Drop the
            # session instead of leaving a misleading one behind.
            logger.warning(
                "Failed to save test cases for %s: %s: %s",
                endpoint, type(e).__name__, e,
            )
            delete_session(session_id)
            session_id = None
        if session_id is not None:
            result["_session_id"] = session_id
        else:
            result["history_saved"] = False
    except Exception as e:
        # The browser still gets its tests; it just won't have a history row.
        # The exception type is logged so a cookie/storage failure is
        # distinguishable from a database one.
        logger.warning(
            "Failed to save session for %s: %s: %s", endpoint, type(e).__name__, e
        )
        result["history_saved"] = False

    return result

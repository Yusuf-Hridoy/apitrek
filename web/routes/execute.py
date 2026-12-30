"""
FastAPI route for executing generated test cases against the live API.
"""
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from core.test_executor import execute_test_case, execute_test_suite
from core.url_guard import validate_public_url, BlockedURLError
from web.b64_body import parse_body
from web.limiter import limiter, LIMIT_EXECUTE_SUITE, LIMIT_EXECUTE_SINGLE
from core.database import save_execution_results, get_session

router = APIRouter(tags=["execute"])
logger = logging.getLogger(__name__)


def _attach_results(session_id: Optional[int], results: List[Dict[str, Any]]) -> bool:
    """Persist execution results, reporting failure instead of dropping it.

    History persistence must never break a run, but a failed save must be
    visible (returned as False and logged) rather than silently losing the
    run from History.
    """
    if session_id is None:
        return True
    try:
        if get_session(session_id) is None:
            logger.warning("Execution results not saved: session %s does not exist.", session_id)
            return False
        save_execution_results(session_id, results)
        return True
    except Exception as e:
        logger.warning("Failed to save execution results for session %s: %s", session_id, e)
        return False


class ExecuteRequest(BaseModel):
    endpoint: str = Field(..., description="API endpoint URL")
    method: str = Field(default="GET", description="HTTP method")
    headers: Optional[Dict[str, Any]] = Field(default=None, description="Request headers")
    body: Optional[Dict[str, Any]] = Field(default=None, description="Request body")
    test_cases: List[Dict[str, Any]] = Field(..., description="Test cases to execute")
    test_case_ids: Optional[List[str]] = Field(
        default=None, description="Optional subset of test case IDs to run"
    )
    session_id: Optional[int] = Field(
        default=None, description="Session to attach execution results to"
    )
    sample_etag: Optional[str] = Field(
        default=None, description="ETag of the auto-fetched sample response"
    )


class ExecuteSingleRequest(BaseModel):
    endpoint: str = Field(..., description="API endpoint URL")
    method: str = Field(default="GET", description="HTTP method")
    headers: Optional[Dict[str, Any]] = Field(default=None, description="Request headers")
    body: Optional[Dict[str, Any]] = Field(default=None, description="Request body")
    test_case: Dict[str, Any] = Field(..., description="Single test case to execute")
    session_id: Optional[int] = Field(
        default=None, description="Session to attach the execution result to"
    )
    sample_etag: Optional[str] = Field(
        default=None, description="ETag of the auto-fetched sample response"
    )


def _result_outcome(result: Dict[str, Any]) -> str:
    if result.get("outcome"):
        return result["outcome"]
    return "passed" if result.get("passed") else "failed"


def _build_summary(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(results)
    outcomes = [_result_outcome(r) for r in results]
    passed = outcomes.count("passed")
    failed = outcomes.count("failed")
    needs_review = outcomes.count("needs_review")
    not_run = outcomes.count("not_run")
    skipped = outcomes.count("skipped")
    decided = passed + failed
    duration_ms = sum(r.get("duration_ms", 0) for r in results)
    pass_rate = f"{round(passed / decided * 100)}%" if decided else "0%"
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "needs_review": needs_review,
        "not_run": not_run,
        "skipped": skipped,
        "executed_count": total - not_run - skipped,
        "duration_ms": duration_ms,
        "pass_rate": pass_rate,
    }


@router.post("/execute-tests")
@limiter.limit(LIMIT_EXECUTE_SUITE)
def execute_tests(request: Request, payload: ExecuteRequest) -> Dict[str, Any]:
    """Execute a suite of test cases and return results with a summary."""
    if not payload.endpoint or not payload.endpoint.strip():
        raise HTTPException(status_code=422, detail="Endpoint is required.")

    endpoint = payload.endpoint.strip()
    try:
        validate_public_url(endpoint)
    except BlockedURLError as e:
        raise HTTPException(status_code=400, detail=str(e))

    test_cases = payload.test_cases
    if payload.test_case_ids:
        wanted = set(payload.test_case_ids)
        test_cases = [tc for tc in test_cases if str(tc.get("id", "")) in wanted]

    try:
        suite = execute_test_suite(
            test_cases,
            endpoint=endpoint,
            method=payload.method.upper(),
            headers=payload.headers,
            body=payload.body,
            sample_etag=payload.sample_etag,
            # A write method is sent only on a card the user confirmed.
            confirm_writes=True,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Test execution failed: {e}")

    history_saved = _attach_results(payload.session_id, suite["results"])
    return {
        "results": suite["results"],
        "summary": _build_summary(suite["results"]),
        "history_saved": history_saved,
    }


@router.post("/execute-single")
@limiter.limit(LIMIT_EXECUTE_SINGLE)
async def execute_single(request: Request) -> Dict[str, Any]:
    """Execute a single test case and return its result.

    The body may be raw JSON or ``{"data_b64": ...}``: test cards carry
    attack text (SQL injection, path traversal) the hosting firewall blocks,
    so the browser always sends base64."""
    payload = await parse_body(request, ExecuteSingleRequest)
    return await run_in_threadpool(_execute_single, payload)


def _execute_single(payload: ExecuteSingleRequest) -> Dict[str, Any]:
    if not payload.endpoint or not payload.endpoint.strip():
        raise HTTPException(status_code=422, detail="Endpoint is required.")

    endpoint = payload.endpoint.strip()
    try:
        validate_public_url(endpoint)
    except BlockedURLError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        result = execute_test_case(
            payload.test_case,
            endpoint=endpoint,
            method=payload.method.upper(),
            headers=payload.headers,
            body=payload.body,
            sample_etag=payload.sample_etag,
            confirm_writes=True,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Test execution failed: {e}")

    result["history_saved"] = _attach_results(payload.session_id, [result])
    return result

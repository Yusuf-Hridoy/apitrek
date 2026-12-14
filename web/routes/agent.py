"""
FastAPI routes for Agent Readiness: can an AI agent use this API on its own?
"""
import logging
import sys
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from core.agent_readiness import plan_probes, run_agent_check
from core.database import save_session
from core.url_guard import BlockedURLError, validate_public_url
from exports.agent_report_generator import generate_markdown_report
from web.client_id import ensure_browser_id
from web.limiter import LIMIT_SECURITY_SCAN, limiter

router = APIRouter(tags=["agent"])
logger = logging.getLogger(__name__)


class AgentRequest(BaseModel):
    endpoint: str = Field(..., description="API endpoint URL")
    method: str = Field(default="GET", description="HTTP method")
    headers: Optional[Dict[str, Any]] = Field(default=None, description="Request headers")
    body: Optional[Dict[str, Any]] = Field(default=None, description="Request body")


class AgentReportRequest(BaseModel):
    result: Dict[str, Any] = Field(..., description="Response payload from /agent/check")
    endpoint: str = Field(default="", description="Checked API endpoint URL")


def _guard(payload: AgentRequest) -> str:
    if not payload.endpoint or not payload.endpoint.strip():
        raise HTTPException(status_code=422, detail="Endpoint is required.")
    endpoint = payload.endpoint.strip()
    try:
        validate_public_url(endpoint)
    except BlockedURLError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return endpoint


@router.post("/agent/plan")
def agent_plan(payload: AgentRequest) -> Dict[str, Any]:
    """Count the requests a check WOULD send (worst case), without sending any."""
    endpoint = _guard(payload)
    plan = plan_probes(endpoint, payload.method, payload.headers, payload.body)
    return {"request_count": len(plan)}


@router.post("/agent/check")
@limiter.limit(LIMIT_SECURITY_SCAN)
def agent_check(request: Request, http_response: Response, payload: AgentRequest) -> Dict[str, Any]:
    """Send the probes once each, grade the replies, and save the run to History."""
    endpoint = _guard(payload)
    method = payload.method.upper()
    try:
        result = run_agent_check(endpoint, method, payload.headers, payload.body)
    except BlockedURLError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Persist for History (best-effort; never breaks the check). The result
    # holds no header values, and body previews are already redacted.
    response = dict(result)
    try:
        client_id = ensure_browser_id(request, http_response)
        response["_session_id"] = save_session(
            endpoint=endpoint,
            method=method,
            headers=payload.headers,
            body=payload.body,
            mode="agent",
            client_id=client_id,
            scan=result,
        )
    except Exception as e:
        logger.warning("Failed to save agent check for %s: %s", endpoint, e)
    return response


@router.post("/agent/report")
async def agent_report(payload: AgentReportRequest) -> Response:
    """Render a check result as a downloadable Markdown report."""
    content = generate_markdown_report(payload.result, payload.endpoint)
    return Response(
        content=content,
        media_type="text/markdown",
        headers={"Content-Disposition": 'attachment; filename="agent-readiness-report.md"'},
    )

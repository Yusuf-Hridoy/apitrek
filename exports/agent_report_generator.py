"""
Markdown report for an Agent Readiness check.

No header values and no credentials: the result never carries header values,
and body previews are passed through redact_response_text again here.
"""
import re
from datetime import date
from typing import Any, Dict

from core.database import redact_response_text, redact_url

_ICONS = {"ready": "✓", "partly": "⚠", "not_ready": "✗", "not_checked": "–"}
_WORDS = {"ready": "ready", "partly": "partly", "not_ready": "not ready",
          "not_checked": "not checked"}


def _fence(text: str, lang: str = "") -> str:
    """A code block whose fence is longer than any backtick run inside it,
    so backticks in a preview can't close the block early."""
    runs = [len(m) for m in re.findall(r"`+", text or "")]
    ticks = "`" * max(3, (max(runs) + 1) if runs else 3)
    return f"{ticks}{lang}\n{text}\n{ticks}"


def _came_back_line(came: Any) -> str:
    if not isinstance(came, dict):
        return ""
    if came.get("error"):
        return "Came back: no reply"
    parts = [str(came.get("status"))]
    if came.get("content_type"):
        parts.append(came["content_type"])
    return "Came back: " + " · ".join(parts)


def generate_markdown_report(result: Dict[str, Any], endpoint: str = "") -> str:
    method = result.get("method") or "GET"
    url = redact_url(endpoint or result.get("endpoint") or "")
    score = result.get("score")
    score_text = f"{score}/100" if score is not None else "not scored"
    lines = [
        "# Agent readiness report",
        f"Endpoint: {method} {url}   ·   Date: {date.today().isoformat()}   ·   "
        f"Score: {score_text} — {result.get('label', '')}",
        "",
        "## Summary",
    ]
    counts = result.get("counts") or {}
    summary = (f"{counts.get('ready', 0)} ready · {counts.get('partly', 0)} partly · "
               f"{counts.get('not_ready', 0)} not ready · "
               f"{counts.get('not_checked', 0)} not checked")
    tokens = result.get("tokens")
    if tokens and tokens.get("avg_tokens", 0) >= 250:
        summary += f" · about {tokens['avg_tokens']:,} tokens per error reply"
    lines += [summary, ""]

    for group in result.get("groups") or []:
        lines += [f"## {group.get('name', '')}", ""]
        for c in group.get("checks") or []:
            status = c.get("status", "not_checked")
            lines.append(f"### {_ICONS.get(status, '')} {c.get('name', '')} — "
                         f"{_WORDS.get(status, status)}")
            if c.get("sent"):
                lines.append(f"We sent: {c['sent']}")
            came = c.get("came_back")
            came_line = _came_back_line(came)
            if came_line:
                lines.append(came_line)
                preview = redact_response_text(came.get("preview") or "")
                if preview:
                    lines += ["", _fence(preview)]
            if c.get("problem"):
                label = "Why not checked" if status == "not_checked" else "Problem"
                lines += ["", f"{label}: {c['problem']}"]
            if c.get("fix") and status in ("partly", "not_ready"):
                lines += ["", "Fix it like this:", _fence(c["fix"])]
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"

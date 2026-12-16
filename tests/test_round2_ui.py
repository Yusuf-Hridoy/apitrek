"""
Live test round 2 UI copy and states, checked in the shipped static files.
"""
import re
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "web" / "static"
APP_JS = (STATIC / "app.js").read_text()
STYLE = (STATIC / "style.css").read_text()


def test_vulnerability_count_is_singular_for_one():
    body = re.search(r"function vulnerabilityCountText\(n\) \{(.*?)\n    \}", APP_JS, re.S).group(1)
    assert "'No vulnerabilities found'" in body
    assert "n === 1 ? 'vulnerability' : 'vulnerabilities'" in body
    assert "vulnerabilities found`" not in APP_JS.split("function vulnerabilityCountText")[0]


def test_scan_error_hides_results_chrome():
    error_fn = APP_JS.split("function showScanError(msg) {", 1)[1].split("\n    }", 1)[0]
    assert "securityResults.classList.add('is-pending')" in error_fn
    assert "lastScan = null" in error_fn
    render_fn = APP_JS.split("function renderScanResults(data) {", 1)[1][:200]
    assert "securityResults.classList.remove('is-pending')" in render_fn
    assert re.search(
        r"#securityResults\.is-pending > :not\(#securityScanLoading\):not\(#securityScanError\) \{\s*display: none;",
        STYLE)


def test_typing_an_endpoint_clears_the_empty_endpoint_message():
    handler = APP_JS.split("endpointInput.addEventListener('input'", 1)[1].split("\n        });", 1)[0]
    assert "AGENT_EMPTY_ENDPOINT_MESSAGE" in handler
    assert "SCAN_EMPTY_ENDPOINT_MESSAGE" in handler
    assert "emptyState.classList.remove('hidden')" in handler


def test_legend_explains_checked_on_run():
    assert ("checked on run</span> = the AI couldn\\'t point to the field, "
            "but the run checked it against the real response") in APP_JS

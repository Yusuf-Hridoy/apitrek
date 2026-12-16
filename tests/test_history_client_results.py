"""
History reload shows the same numbers as the live run.

- Assertion results are saved under the generated id (TC-AST-01, stored as
  case_ref) and the restore code keys assertions by that id.
- Skipped / not-run results decided in the browser are saved through
  POST /api/history/sessions/{id}/results (outcome and reason only).
- The History list counts each test's latest outcome.
- A failed test-case save is reported as history_saved: false.
"""
import re
import sys
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from fastapi.testclient import TestClient

from core.database import save_execution_results
from web.app import app

FAKE_RESULT = {
    "positive_test_cases": [
        {"id": "TC-POS-01", "title": "ok", "request": {"method": "GET"},
         "expected": {"status_code": 200}},
        {"id": "TC-POS-02", "title": "ok 2", "request": {"method": "GET"},
         "expected": {"status_code": 200}},
    ],
    "negative_test_cases": [
        {"id": "TC-NEG-01", "title": "bad", "request": {"method": "GET"},
         "expected": {"status_code": 404}},
    ],
    "edge_cases": [],
    "assertions": [{"category": "status_code", "rule": "Status is 200", "severity": "high"}],
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "h.db"))
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def reset_rate_limiter():
    app.state.limiter._limiter.storage.reset()


def generate(client):
    with patch("web.routes.generate.generate_test_cases",
               return_value={k: [dict(x) for x in v] for k, v in FAKE_RESULT.items()}):
        r = client.post("/generate-tests", json={
            "endpoint": "https://api.example.com/users/1", "method": "GET"})
    assert r.status_code == 200, r.text
    return r.json()


def test_assertion_results_match_generated_id_on_reload(client):
    data = generate(client)
    sid = data["_session_id"]
    assert data["assertions"][0]["id"] == "TC-AST-01"
    save_execution_results(sid, [{"test_case_id": "TC-AST-01", "passed": True,
                                  "outcome": "passed", "actual_status": 200}])
    s = client.get(f"/api/history/sessions/{sid}").json()
    ast_row = next(tc for tc in s["test_cases"] if tc["category"] == "assertion")
    assert ast_row["case_ref"] == "TC-AST-01"
    assert any(r["test_case_id"] == ast_row["case_ref"] for r in s["execution_results"])

    # The browser restore keys assertions by case_ref, not the DB row id.
    app_js = (PROJECT_ROOT / "web" / "static" / "app.js").read_text()
    m = re.search(r"result\.assertions\.push\(\{\s*id: ([^,]+),", app_js)
    assert m and m.group(1).strip() == "String(tc.case_ref || tc.id)"


def test_client_results_saved_and_restored(client):
    sid = generate(client)["_session_id"]
    r = client.post(f"/api/history/sessions/{sid}/results", json=[
        {"test_case_id": "TC-POS-02", "outcome": "skipped",
         "error_message": "No login needed here."},
        {"test_case_id": "TC-NEG-01", "outcome": "not_run",
         "error_message": "Not sent: blocked by the hosting firewall."},
    ])
    assert r.status_code == 200, r.text
    assert r.json() == {"saved": 2}
    rows = {e["test_case_id"]: e for e in
            client.get(f"/api/history/sessions/{sid}").json()["execution_results"]}
    assert rows["TC-POS-02"]["outcome"] == "skipped"
    assert rows["TC-POS-02"]["passed"] == 0
    assert rows["TC-POS-02"]["error_message"] == "No login needed here."
    assert rows["TC-NEG-01"]["outcome"] == "not_run"


@pytest.mark.parametrize("outcome", ["passed", "failed", "needs_review", ""])
def test_client_results_reject_other_outcomes(client, outcome):
    sid = generate(client)["_session_id"]
    r = client.post(f"/api/history/sessions/{sid}/results",
                    json=[{"test_case_id": "TC-POS-01", "outcome": outcome}])
    assert r.status_code == 422


def test_client_results_reject_request_data(client):
    # Only outcome and reason are accepted; extra fields are ignored, never stored.
    sid = generate(client)["_session_id"]
    r = client.post(f"/api/history/sessions/{sid}/results", json=[{
        "test_case_id": "TC-POS-01", "outcome": "not_run",
        "headers": {"Authorization": "Bearer SECRET-XYZ"}}])
    assert r.status_code == 200
    assert "SECRET-XYZ" not in client.get(f"/api/history/sessions/{sid}").text


def test_client_results_other_browser_404(client):
    sid = generate(client)["_session_id"]
    with TestClient(app) as other:
        other.get("/api/history/sessions")  # gets its own browser id
        r = other.post(f"/api/history/sessions/{sid}/results",
                       json=[{"test_case_id": "TC-POS-01", "outcome": "skipped"}])
    assert r.status_code == 404
    assert client.post("/api/history/sessions/99999/results",
                       json=[{"test_case_id": "x", "outcome": "skipped"}]).status_code == 404


def test_history_passed_count_matches_latest_outcomes(client):
    sid = generate(client)["_session_id"]
    save_execution_results(sid, [
        {"test_case_id": "TC-POS-01", "passed": False, "outcome": "failed"},
        {"test_case_id": "TC-POS-02", "passed": True, "outcome": "passed"},
        {"test_case_id": "TC-AST-01", "passed": True, "outcome": "passed"},
    ])
    # A rerun replaces earlier outcomes instead of adding to them.
    save_execution_results(sid, [
        {"test_case_id": "TC-POS-01", "passed": True, "outcome": "passed"},
        {"test_case_id": "TC-POS-02", "passed": False, "outcome": "needs_review"},
    ])
    client.post(f"/api/history/sessions/{sid}/results",
                json=[{"test_case_id": "TC-NEG-01", "outcome": "not_run"}])
    row = client.get("/api/history/sessions").json()["sessions"][0]
    assert row["test_count"] == 4
    assert row["passed_count"] == 2  # TC-POS-01 (rerun) + TC-AST-01
    assert row["executed_count"] == 4


def test_generate_reports_history_not_saved(client):
    with patch("web.routes.generate.save_test_cases", side_effect=RuntimeError("disk full")):
        data = generate(client)
    assert data.get("history_saved") is False
    assert "_session_id" not in data
    assert client.get("/api/history/sessions").json()["sessions"] == []

"""
A test case whose expected status is a list ("status_code": [200, 429]) used
to fail the test-case insert, and generate.py then deleted the whole session.
Every column value is now made storable, and the list comes back on reload.
"""
import sys
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
from fastapi.testclient import TestClient

from core.database import (
    get_session, init_db, save_execution_results, save_session, save_test_cases,
)
from web.app import app
from web.routes.history import _rebuild_executor_cases


@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "s.db"))
    init_db()


@pytest.fixture()
def client(db):
    app.state.limiter._limiter.storage.reset()
    with TestClient(app) as c:
        yield c


def new_session():
    return save_session("https://api.example.com/users/1", "GET", None, None, None)


def test_list_status_saves_and_comes_back(db):
    sid = new_session()
    assert save_test_cases(sid, [{"category": "positive", "title": "Rate limited",
                                  "expected_status": [200, 429], "case_ref": "TC-POS-02"}]) == 1
    save_execution_results(sid, [{"test_case_id": "TC-POS-02", "passed": True,
                                  "outcome": "passed", "actual_status": 429}])
    s = get_session(sid)
    case = s["test_cases"][0]
    assert case["expected_status"] == [200, 429]
    assert s["execution_results"][0]["test_case_id"] == case["case_ref"]
    assert _rebuild_executor_cases(s)[0]["expected"]["status_code"] == [200, 429]


@pytest.mark.parametrize("value,stored", [
    ("200", 200), ({"code": 200}, None), ("soon", None), (True, None), ((201, 202), [201, 202]),
])
def test_odd_status_values_save_without_error(db, value, stored):
    sid = new_session()
    assert save_test_cases(sid, [{"category": "edge", "title": "x", "expected_status": value}]) == 1
    assert get_session(sid)["test_cases"][0]["expected_status"] == stored


def test_odd_text_values_are_stored_as_text(db):
    sid = new_session()
    save_test_cases(sid, [{"category": "edge", "title": ["a", "b"], "description": 5,
                           "severity": {"level": "high"}, "owasp_category": 1, "case_ref": 7}])
    case = get_session(sid)["test_cases"][0]
    assert case["title"] == "['a', 'b']"
    assert case["description"] == "5"
    assert case["case_ref"] == "7"


GENERATED = {
    "positive_test_cases": [
        {"id": "TC-POS-01", "title": "ok", "request": {"method": "GET"},
         "expected": {"status_code": 200}},
        {"id": "TC-POS-02", "title": "ok or rate limited", "request": {"method": "GET"},
         "expected": {"status_code": [200, 429]}},
    ],
    "negative_test_cases": [
        {"id": "TC-NEG-01", "title": "bad", "request": {"method": "GET"},
         "expected": {"status_code": 404}},
    ],
    "edge_cases": [],
    "assertions": [{"category": "status_code", "rule": "Status is 200", "severity": "high"}],
}


def test_generate_round_trip_keeps_every_case(client):
    with patch("web.routes.generate.generate_test_cases",
               return_value={k: [dict(x) for x in v] for k, v in GENERATED.items()}):
        data = client.post("/generate-tests", json={
            "endpoint": "https://api.example.com/users/1", "method": "GET"}).json()
    assert data.get("history_saved") is not False
    sid = data["_session_id"]
    s = client.get(f"/api/history/sessions/{sid}").json()
    assert len(s["test_cases"]) == 4
    listed = next(tc for tc in s["test_cases"] if tc["case_ref"] == "TC-POS-02")
    assert listed["expected_status"] == [200, 429]

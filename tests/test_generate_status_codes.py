"""
/generate-tests: a blocked or invalid URL is the user's input (400), not an
upstream failure. 502 stays for a target that times out, refuses or fails —
502 is also what the host returns while waking up, so the two must not mix.
"""
import sys
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
import requests
from fastapi.testclient import TestClient

from web.app import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "g.db"))
    app.state.limiter._limiter.storage.reset()
    with TestClient(app) as c:
        yield c


def post(client, endpoint):
    with patch("web.routes.generate.generate_test_cases") as gen:
        r = client.post("/generate-tests", json={
            "endpoint": endpoint, "method": "GET", "auto_fetch": True})
    gen.assert_not_called()
    return r


def test_local_address_is_400_with_plain_message(client):
    r = post(client, "http://127.0.0.1:8000/test")
    assert r.status_code == 400
    assert r.json()["detail"] == (
        "Apitrek can't check local or private addresses like 127.0.0.1. Use a public URL.")


def test_unsupported_scheme_is_400(client):
    r = post(client, "ftp://x")
    assert r.status_code == 400
    assert "valid http:// or https:// URL" in r.json()["detail"]


def test_target_timeout_is_still_502(client):
    with patch("core.live_fetcher.safe_request",
               side_effect=requests.exceptions.Timeout("slow")):
        r = post(client, "https://api.example.com/users/1")
    assert r.status_code == 502
    assert "timed out" in r.json()["detail"]

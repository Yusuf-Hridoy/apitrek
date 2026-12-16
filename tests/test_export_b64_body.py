"""
Export routes accept the body raw or wrapped as {"data_b64": ...}.

The browser wraps export bodies in base64 so the hosting firewall can't see
attack strings (path traversal, SQL injection) in generated test titles and
block the request. Both forms must produce the same file.
"""
import ast
import base64
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest
import yaml
from fastapi.testclient import TestClient

from web.app import app

client = TestClient(app)

ENDPOINT = "https://jsonplaceholder.typicode.com/users/1"

ATTACK_DATA = {
    "positive_test_cases": [{
        "id": "TC-POS-01", "title": "Fetch user — café ✓",
        "request": {"method": "GET"}, "expected": {"status_code": 200},
    }],
    "negative_test_cases": [{
        "id": "TC-NEG-01", "title": "Path traversal ../../etc/passwd",
        "request": {"method": "GET",
                    "url": "https://jsonplaceholder.typicode.com/users/../../etc/passwd"},
        "expected": {"status_code": 404},
    }],
    "edge_cases": [{
        "id": "TC-EDGE-01", "title": "SQL injection ' OR '1'='1",
        "request": {"method": "GET",
                    "url": "https://jsonplaceholder.typicode.com/users/1' OR '1'='1"},
        "expected": {"status_code": 404},
    }],
    "assertions": [],
}


def b64(payload):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return {"data_b64": base64.b64encode(raw).decode("ascii")}


def body(fmt=None):
    payload = {"endpoint": ENDPOINT, "method": "GET", "test_data": ATTACK_DATA}
    if fmt:
        payload["format"] = fmt
    return payload


@pytest.mark.parametrize("url", ["/export/python", "/export/postman"])
def test_file_exports_same_with_b64_body(url):
    raw = client.post(url, json=body())
    wrapped = client.post(url, json=b64(body()))
    assert raw.status_code == 200, raw.text
    assert wrapped.status_code == 200, wrapped.text
    assert wrapped.content == raw.content
    assert wrapped.headers["content-disposition"] == raw.headers["content-disposition"]


def test_cicd_export_same_with_b64_body():
    raw = client.post("/api/export/cicd", json=body("github"))
    wrapped = client.post("/api/export/cicd", json=b64(body("github")))
    assert raw.status_code == 200, raw.text
    assert wrapped.status_code == 200, wrapped.text
    assert wrapped.json() == raw.json()


def test_attack_titles_round_trip_into_valid_files():
    py = client.post("/export/python", json=b64(body()))
    assert py.status_code == 200
    ast.parse(py.text)
    assert "etc/passwd" in py.text

    pm = client.post("/export/postman", json=b64(body()))
    assert pm.status_code == 200
    collection = json.loads(pm.text)
    assert "etc/passwd" in json.dumps(collection)

    for fmt in ("github", "gitlab", "azure"):
        ci = client.post("/api/export/cicd", json=b64(body(fmt)))
        assert ci.status_code == 200
        yaml.safe_load(ci.json()["yaml_content"])


@pytest.mark.parametrize("url", ["/export/python", "/export/postman", "/api/export/cicd"])
@pytest.mark.parametrize("bad", ["not base64!!", base64.b64encode(b"\xff\xfe").decode(),
                                 base64.b64encode(b"{not json").decode(), 42])
def test_bad_b64_is_422(url, bad):
    r = client.post(url, json={"data_b64": bad})
    assert r.status_code == 422
    assert isinstance(r.json()["detail"], str)


def test_b64_body_still_validated():
    # A decoded body missing test_data is the same 422 as a raw one.
    r = client.post("/export/python", json=b64({"endpoint": ENDPOINT}))
    assert r.status_code == 422

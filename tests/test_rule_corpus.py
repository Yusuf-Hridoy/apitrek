"""
Corpus of real generated rules with their expected verdicts.

Every rule here was quoted in a live test report or a fix brief. Each runs
through the real checker (``_run_assertion_rule``, with
``assertion_card=True`` for rules that sit on an assertion card, which runs
the plain baseline request) and only the verdict is compared. Every false
PASS or FAIL found live is added here first.

An entry may carry ``request_url`` (the URL of the request that was sent,
for rules that compare with it). An entry with ``case`` instead of ``rule``
is a whole test card or assertion card run through ``execute_test_case``
with that reply; its outcome maps to the same three verdicts.
"""
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from unittest.mock import MagicMock, patch

import pytest

from core import test_executor
from core.test_executor import _run_assertion_rule, execute_test_case

CORPUS = json.loads((Path(__file__).parent / "fixtures" / "rule_corpus.json").read_text())


def verdict(ok, verifiable):
    if not verifiable:
        return "not_verifiable"
    return "pass" if ok else "fail"


OUTCOME_VERDICT = {"passed": "pass", "failed": "fail", "needs_review": "not_verifiable"}


def test_corpus_is_big_enough():
    assert len(CORPUS) >= 40
    assert {e["expected"] for e in CORPUS} == {"pass", "fail", "not_verifiable"}


@pytest.mark.parametrize(
    "entry", CORPUS,
    ids=[f"{i:02d}-{e['expected']}-{(e.get('rule') or e['case'].get('title') or e['case'].get('rule'))[:40]}"
         for i, e in enumerate(CORPUS)],
)
def test_rule_verdict(entry):
    if "case" in entry:
        reply = MagicMock()
        reply.status_code = entry["status"]
        reply.headers = entry["headers"]
        reply.text = json.dumps(entry["body"])
        reply.json.return_value = entry["body"]
        url = entry.get("request_url", "https://api.example.com/items/1")
        with patch.object(test_executor, "safe_request", return_value=reply):
            result = execute_test_case(entry["case"], url, "GET")
        got = OUTCOME_VERDICT.get(result["outcome"], result["outcome"])
        assert got == entry["expected"], result
        return
    ok, detail, verifiable = _run_assertion_rule(
        entry["rule"], entry["body"], entry["status"], entry["headers"],
        assertion_card=entry["is_assertion_card"],
        request_url=entry.get("request_url"),
    )
    assert verdict(ok, verifiable) == entry["expected"], detail

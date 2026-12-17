"""
Corpus of real generated rules with their expected verdicts.

Every rule here was quoted in a live test report or a fix brief. Each runs
through the real checker (``_run_assertion_rule``, with
``assertion_card=True`` for rules that sit on an assertion card, which runs
the plain baseline request) and only the verdict is compared. Every false
PASS or FAIL found live is added here first.
"""
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core.test_executor import _run_assertion_rule

CORPUS = json.loads((Path(__file__).parent / "fixtures" / "rule_corpus.json").read_text())


def verdict(ok, verifiable):
    if not verifiable:
        return "not_verifiable"
    return "pass" if ok else "fail"


def test_corpus_is_big_enough():
    assert len(CORPUS) >= 40
    assert {e["expected"] for e in CORPUS} == {"pass", "fail", "not_verifiable"}


@pytest.mark.parametrize(
    "entry", CORPUS,
    ids=[f"{i:02d}-{e['expected']}-{e['rule'][:40]}" for i, e in enumerate(CORPUS)],
)
def test_rule_verdict(entry):
    ok, detail, verifiable = _run_assertion_rule(
        entry["rule"], entry["body"], entry["status"], entry["headers"],
        assertion_card=entry["is_assertion_card"],
    )
    assert verdict(ok, verifiable) == entry["expected"], detail

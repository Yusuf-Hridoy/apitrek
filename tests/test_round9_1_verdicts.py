"""
Round 9.1: decimal numbers.

1. G1 changes decimal and negative numbers too (N + 7919, 0, N + 1, kept a
   decimal); names ("1.2.3", "v1.2", "RFC 5322") are still left alone.
2. "exactly", "precisely", "strictly equal to" and "identical to" read as
   "equals" before a number, a quoted string, true, false or null.
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core.test_executor import _run_assertion_rule, guard_mutations
from exports.rule_translator import plan_rule


def check(rule, body):
    return _run_assertion_rule(rule, body, 200, {}, assertion_card=True)


@pytest.mark.parametrize("rule,body,want", [
    ("'price' must be exactly 12.0", {"price": 9.5},
     (False, "field 'price' value differs (expected '12.0', got 9.5)", True)),
    ("'rate' must be exactly 0.5", {"rate": 0.25},
     (False, "field 'rate' value differs (expected '0.5', got 0.25)", True)),
    ("'price' must be exactly 9.5", {"price": 9.5}, (True, "field 'price' value matches", True)),
    ("'price' is precisely 12.0", {"price": 9.5},
     (False, "field 'price' value differs (expected '12.0', got 9.5)", True)),
    ("'price' must be exactly 3", {"price": 9.5},
     (False, "field 'price' value differs (expected '3', got 9.5)", True)),
    ("'active' must be exactly true", {"active": True}, (True, "field 'active' value matches", True)),
    ("'price' must be strictly equal to 9.5", {"price": 9.5}, (True, "field 'price' value matches", True)),
    ("'price' must be identical to 9.5", {"price": 9.5}, (True, "field 'price' value matches", True)),
    ("'name' must be exactly 'bob'", {"name": "bob"}, (True, "field 'name' value matches", True)),
    ("'deleted_at' must be exactly null", {"deleted_at": None},
     (True, "field 'deleted_at' value matches", True)),
])
def test_exactly_reads_as_equals(rule, body, want):
    assert check(rule, body) == want


def test_should_be_x_exactly_still_works():
    assert check("'price' should be 12.0 exactly", {"price": 9.5})[::2] == (False, True)


def test_exactly_is_not_a_count():
    # "exactly 3 items" stays a count rule.
    assert check("response must contain exactly 2 items", [1, 2]) == (
        True, "the response has 2 items (exactly 2)", True)


def test_each_item_exactly():
    ok, detail, verifiable = check("each item: data.price is exactly 9.5",
                                   {"data": [{"price": 9.5}, {"price": 12.0}]})
    assert (ok, verifiable) == (False, True)
    assert detail.startswith("item 1: "), detail
    assert check("each item: data.price is exactly 9.5",
                 {"data": [{"price": 9.5}, {"price": 9.5}]})[::2] == (True, True)
    assert check("each item has price exactly 9.5", [{"price": 9.5}, {"price": 12.0}]) == (
        False, "item 1: price is 12.0, expected 9.5", True)
    assert check("each item has price exactly 9.5", [{"price": 9.5}, {"price": 9.5}]) == (
        True, "all 2 items: field 'price' value matches", True)


def test_g1_changes_decimal_and_negative_numbers():
    found = dict(guard_mutations("'price' must be at least -1.5 and 'rate' at most 0.25"))
    assert sorted(found) == ["-1.5", "0.25"]
    assert [m.split("least ")[1].split(" ")[0] for m in found["-1.5"]] == ["-0.5", "0.0", "7917.5"]
    assert [m.split("most ")[1] for m in found["0.25"]] == ["0.00", "1.25", "7919.25"]


@pytest.mark.parametrize("rule", [
    "'version' must be 1.2.3", "'ip' must be 10.0.0.1", "'api' must be v1.2",
    "'email' must follow RFC 5322", "'enc' must be UTF-8",
])
def test_g1_leaves_names_alone(rule):
    assert [w for w, _ in guard_mutations(rule)] == []


def test_g1_catches_an_ignored_decimal():
    # Nothing in this rule reads "12.5": changing it never changes the verdict.
    ok, detail, verifiable = check("'price' must be present and 12.5", {"price": 9.5})
    assert (ok, verifiable) == (False, False)
    assert "12.5" in detail


def test_export_compares_the_decimal():
    plan = plan_rule("'price' must be exactly 12.0", True, None,
                     reply={"body": {"price": 9.5}, "status": 200, "headers": {}})
    assert "skip" not in plan
    assert "12.0" in str(plan)

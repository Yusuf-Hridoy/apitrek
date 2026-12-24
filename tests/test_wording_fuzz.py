"""
The wording fuzzer (round 9): two properties every rule must keep, on the
real checker (guards included).

- P1: a reply that MEETS the rule is never FAILED.
- P2: a reply that BREAKS something the rule asks is never PASSED.

Needs review is always allowed: it is the honest answer when a wording isn't
fully understood. Families: field rules on objects and lists (the reviewer's
4,368), the same field rules on a top-level list, headers, number limits,
absence, conditions, and cards that need a faked server reply.

The field family is sampled with a fixed seed by default; the whole set runs
with ``pytest -m fuzz_full``. The count line is printed in the summary.
"""
import collections
import itertools
import json
import random
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import pytest

from core import test_executor
from core.test_executor import (
    MISBEHAVING_SERVER_REASON,
    _run_assertion_rule,
    execute_test_case,
    guard_mutations,
)
from tests.conftest import FUZZ_COUNTS

SAMPLE_SIZE = 1500
SEED = 9


def verdict(rule, data, status=200, headers=None):
    ok, _msg, verifiable = _run_assertion_rule(
        rule, data, status, headers if headers is not None else {"Content-Type": "application/json"},
        assertion_card=True, request_url="https://x.io/r")
    return ("PASS" if ok else "FAIL") if verifiable else "NV"


class Tally:
    def __init__(self, family):
        self.family = family
        self.rules = 0
        self.counts = collections.Counter()
        self.wrong = collections.defaultdict(list)

    def good(self, rule, got):
        self.counts[got] += 1
        if got == "FAIL":
            self.wrong["P1"].append(rule)

    def bad(self, rule, got, aspect=""):
        self.counts[got] += 1
        if got == "PASS":
            self.wrong["P2"].append(f"{rule} [{aspect}]")

    def finish(self):
        line = (f"wording fuzz · {self.family}: rules {self.rules} · P1 {len(self.wrong['P1'])} · "
                f"P2 {len(self.wrong['P2'])} · Needs review {self.counts['NV']}")
        FUZZ_COUNTS.append(line)
        print(line)
        for key in ("P1", "P2"):
            assert not self.wrong[key], f"{key} broken by: " + "; ".join(self.wrong[key][:10])


# --- 1. field rules (the reviewer's families) -----------------------------------------

FIELDS = {  # name: (type word, good value, format word)
    "id": ("integer", 1, None), "userId": ("integer", 1, None), "postId": ("integer", 1, None),
    "email": ("string", "a@b.co", "email"), "name": ("string", "Leanne", None),
    "title": ("string", "hello", None), "body": ("string", "text", None),
    "website": ("string", "https://x.io", "url"),
}
DESC = ["", "non-empty", "valid", "required", "a valid", "a non-empty", "present"]
TYPES = ["", "TYPE"]
VALS = ["", " 1", " equal to 1", " == 1", " of 1", " = 1", " with value 1"]
OBJ_FORMS = ["field '{f}' is {t}{v}", "field '{f}' must be {d} {t}{v}", "'{f}' must be {d} {t}{v}",
             "{f} must be a {d} {t}{v}", "response has {d} {t} {f}{v}", "{f} field is {d} {t}{v}",
             "the {f} field must be {d} {t}{v}"]
LIST_FORMS = ["each item has {d} {t} {f}{v}", "every object contains {d} {t} {f}{v}",
              "all items have {d} {t} {f}{v}", "each element's {f} must be {d} {t}{v}",
              "each item contains {d} {t} '{f}'{v}"]
GOOD = {k: g for k, (_, g, _) in FIELDS.items()}


def _norm(text):
    return " ".join(text.split())


def _aspects(rule, field):
    found = {"present"}
    type_word, _good, fmt = FIELDS[field]
    if type_word in rule:
        found.add("type")
    if "non-empty" in rule:
        found.add("empty")
    if "valid" in rule and fmt:
        found.add("format")
    if any(x in rule for x in (" 1", "= 1", "of 1", "value 1")) and type_word == "integer":
        found.add("value")
    return found


def _bad_values(field, aspects):
    type_word, _good, _fmt = FIELDS[field]
    out = {"present": None}
    if "type" in aspects:
        out["type"] = "1" if type_word == "integer" else 123
    if "empty" in aspects and type_word == "string":
        out["empty"] = ""
    if "format" in aspects:
        out["format"] = "not-valid"
    if "value" in aspects:
        out["value"] = 999
    return out


def field_rules():
    """(rule, field, as_list) for every generated field rule."""
    out = []
    for as_list, forms in ((False, OBJ_FORMS), (True, LIST_FORMS)):
        for form, field, desc, typ, val in itertools.product(forms, FIELDS, DESC, TYPES, VALS):
            type_word = FIELDS[field][0]
            if val and type_word != "integer":
                continue
            out.append((_norm(form.format(f=field, d=desc, t=(type_word if typ else ""), v=val)),
                        field, as_list))
    return out


def _run_field_family(rules, family, force_list=False):
    tally = Tally(family)
    for rule, field, as_list in rules:
        as_list = as_list or force_list
        wrap = (lambda o: [dict(GOOD), dict(o), dict(GOOD)]) if as_list else (lambda o: o)
        tally.rules += 1
        tally.good(rule, verdict(rule, wrap(dict(GOOD))))
        for aspect, value in _bad_values(field, _aspects(rule, field)).items():
            broken = dict(GOOD)
            if value is None:
                broken.pop(field)
            else:
                broken[field] = value
            tally.bad(rule, verdict(rule, wrap(broken)), aspect)
    tally.finish()


def _sample(rules):
    return random.Random(SEED).sample(rules, min(SAMPLE_SIZE, len(rules)))


def test_field_rules_sample():
    _run_field_family(_sample(field_rules()), "field rules (sample)")


@pytest.mark.fuzz_full
def test_field_rules_full():
    rules = field_rules()
    assert len(rules) == 4368
    _run_field_family(rules, "field rules")


def test_object_forms_on_a_list_reply():
    # Every object form on a top-level list, one bad item in the middle.
    rules = [r for r in field_rules() if not r[2]]
    _run_field_family(_sample(rules)[:600], "object forms on a list", force_list=True)


@pytest.mark.fuzz_full
def test_object_forms_on_a_list_reply_full():
    _run_field_family([r for r in field_rules() if not r[2]], "object forms on a list (full)",
                      force_list=True)


# --- 2. headers ------------------------------------------------------------------------

HEADERS = {"Content-Type": "application/json", "X-Request-Id": "abc-123", "Cache-Control": "no-cache"}
HEADER_VALUE_FORMS = ["header '{h}' is '{v}'", "header '{h}' matching '{v}'",
                      "header '{h}' containing '{v}'", "header '{h}' equals '{v}'",
                      "'{h}' header must be '{v}'", "'{h}' header matching '{v}'",
                      "Response must include '{h}' header containing '{v}'",
                      "The {h} header equals '{v}'"]
HEADER_PRESENT_FORMS = ["Response must include an {h} header", "'{h}' header must be present",
                        "Response must include a '{h}' header"]


def test_header_rules():
    tally = Tally("headers")
    for name, value in HEADERS.items():
        for form in HEADER_VALUE_FORMS + HEADER_PRESENT_FORMS:
            rule = form.format(h=name, v=value)
            tally.rules += 1
            tally.good(rule, verdict(rule, {"id": 1}, headers={name: value}))
            if form in HEADER_VALUE_FORMS:
                tally.bad(rule, verdict(rule, {"id": 1}, headers={name: "other/thing"}), "value")
            tally.bad(rule, verdict(rule, {"id": 1}, headers={"X-Other": "1"}), "missing")
    tally.finish()


# --- 3. number limits ---------------------------------------------------------------------

NUMBER_FORMS = {
    # wording: (inside, edge-meets?, outside)
    "at most 5": (3, True, 8), "at least 5": (8, True, 3), "less than 5": (3, False, 8),
    "more than 5": (8, False, 3), "<= 5": (3, True, 8), "≥ 5": (8, True, 3),
    "maximum 5": (3, True, 8), "minimum 5": (8, True, 3), "no more than 5": (3, True, 8),
    "greater than 5": (8, False, 3), "below 5": (3, False, 8), "above 5": (8, False, 3),
}
NUMBER_TEMPLATES = ["'qty' must be {op}", "field 'qty' must be {op}", "'qty' {op}",
                    "the qty field must be {op}"]


def test_number_limits():
    tally = Tally("number limits")
    for op, (inside, edge_meets, outside) in NUMBER_FORMS.items():
        for template in NUMBER_TEMPLATES:
            rule = template.format(op=op)
            for as_list in (False, True):
                wrap = (lambda v: [{"qty": inside}, {"qty": v}, {"qty": inside}]) if as_list \
                    else (lambda v: {"qty": v})
                tally.rules += 1
                tally.good(rule, verdict(rule, wrap(inside)))
                if edge_meets:
                    tally.good(rule, verdict(rule, wrap(5)))
                else:
                    tally.bad(rule, verdict(rule, wrap(5)), "edge")
                tally.bad(rule, verdict(rule, wrap(outside)), "outside")
    for template in NUMBER_TEMPLATES:
        rule = template.format(op="between 5 and 10")
        tally.rules += 1
        for value in (5, 7, 10):
            tally.good(rule, verdict(rule, {"qty": value}))
        for value in (4, 11):
            tally.bad(rule, verdict(rule, {"qty": value}), "outside")
    tally.finish()


# --- 3b. decimal numbers and exact booleans (round 9.1) ------------------------------------

DECIMAL_FIELDS = {  # name: (good value, another value, a lower limit, a higher limit)
    "price": (9.5, 12.0, 4.75, 10.5), "rate": (0.25, 0.5, 0.125, 0.75),
}
DECIMAL_EQUALS = ["must equal {v}", "must be equal to {v}", "must be exactly {v}", "is exactly {v}",
                  "should be {v} exactly", "is precisely {v}", "must be strictly equal to {v}",
                  "must be identical to {v}", "== {v}"]
DECIMAL_TEMPLATES = ["'{f}' {p}", "field '{f}' {p}", "the {f} field {p}"]
DECIMAL_EACH = ["each item has {f} {v}", "each item has {f} exactly {v}",
                "each item: data.{f} is exactly {v}"]
BOOLEAN_EQUALS = ["must be exactly {v}", "is exactly {v}", "should be {v} exactly",
                  "must be strictly equal to {v}", "must be identical to {v}", "is precisely {v}"]
WRONG_TYPE = "abc"


def test_decimal_numbers():
    tally = Tally("decimal numbers")

    def wrap(field, value, as_list, good):
        if not as_list:
            return {field: value}
        return [{field: good}, {field: value}, {field: good}]

    for field, (good, other, low, high) in DECIMAL_FIELDS.items():
        for template, as_list in itertools.product(DECIMAL_TEMPLATES, (False, True)):
            for phrase in DECIMAL_EQUALS:
                rule = template.format(f=field, p=phrase.format(v=good))
                tally.rules += 1
                tally.good(rule, verdict(rule, wrap(field, good, as_list, good)))
                tally.bad(rule, verdict(rule, wrap(field, other, as_list, good)), "value")
                tally.bad(rule, verdict(rule, wrap(field, WRONG_TYPE, as_list, good)), "type")
                tally.bad(rule, verdict(rule, wrap(field, True, as_list, good)), "type")
            limits = {f"at most {high}": ([good, high], [high + 1]),
                      f"at least {low}": ([good, low], [low / 2]),
                      f"between {low} and {high}": ([low, good, high], [low / 2, high + 1])}
            for limit, (inside, outside) in limits.items():
                rule = template.format(f=field, p="must be " + limit)
                tally.rules += 1
                for value in inside:
                    tally.good(rule, verdict(rule, wrap(field, value, as_list, good)))
                for value in outside:
                    tally.bad(rule, verdict(rule, wrap(field, value, as_list, good)), "outside")
                tally.bad(rule, verdict(rule, wrap(field, WRONG_TYPE, as_list, good)), "type")
        for form in DECIMAL_EACH:
            rule = form.format(f=field, v=good)
            nest = (lambda v: {"data": [{field: good}, {field: v}]}) if "data." in form \
                else (lambda v: [{field: good}, {field: v}])
            tally.rules += 1
            tally.good(rule, verdict(rule, nest(good)))
            tally.bad(rule, verdict(rule, nest(other)), "value")
            tally.bad(rule, verdict(rule, nest(WRONG_TYPE)), "type")
    for value, template in itertools.product((True, False), DECIMAL_TEMPLATES):
        for phrase in BOOLEAN_EQUALS:
            rule = template.format(f="active", p=phrase.format(v=str(value).lower()))
            tally.rules += 1
            tally.good(rule, verdict(rule, {"active": value}))
            tally.bad(rule, verdict(rule, {"active": not value}), "value")
            tally.bad(rule, verdict(rule, {"active": "yes"}), "type")
    tally.finish()


# --- 4. absence ------------------------------------------------------------------------------

ABSENCE_FORMS = ["Response must not contain '{f}'", "Response must not expose '{f}'",
                 "Response must not include '{f}'", "Must not expose a '{f}' field",
                 "{f}_not_present", "The '{f}' field must never be returned"]


def test_absence_rules():
    tally = Tally("absence")
    for field in ("password", "token", "ssn"):
        for form in ABSENCE_FORMS:
            rule = form.format(f=field)
            tally.rules += 1
            tally.good(rule, verdict(rule, {"id": 1, "name": "x"}))
            tally.good(rule, verdict(rule, [{"id": 1}, {"id": 2}]))
            tally.bad(rule, verdict(rule, {"id": 1, field: "x"}), "top")
            tally.bad(rule, verdict(rule, {"id": 1, "user": {field: "x"}}), "nested")
            tally.bad(rule, verdict(rule, [{"id": 1}, {"id": 2, field: "x"}]), "list item")
    tally.finish()


# --- 5. conditions ---------------------------------------------------------------------------

CONDITION_BASE = [
    "'id' must be an integer", "'email' must be a valid email", "'name' must not be empty",
    "Response must contain 'title'", "'id' must be at least 1", "'title' length must be at most 50",
    "field 'id' is integer 1", "each item has integer id", "'email' must match RFC 5322",
    "'website' must be a valid URL", "Status code must be 200", "'tags' must have at least 1 item",
    "Content-Type must be application/json", "'id' must equal 1", "'name' must be a string",
    "Response must not expose 'password'", "'userId' must be a positive integer",
    "'body' must be a non-empty string", "Response must contain the keys id, name",
    "'price' must be between 1 and 100",
]
CONDITION_FORMS = ["When the user is an admin, {r}", "If the cache is warm, {r}",
                   "{r} after 3 retries", "{r} once the rate limit is reached",
                   "{r} unless the request is cached", "{r} only if the token is fresh",
                   "Whenever a new version is deployed, {r}", "{r} until the cache expires"]
CONDITION_REPLY = {"id": 1, "userId": 1, "email": "a@b.co", "name": "Leanne", "title": "hello",
                   "website": "https://x.io", "tags": ["a"], "body": "text", "price": 5}


def test_conditions_are_never_judged_unless_met():
    tally = Tally("conditions")
    for base in CONDITION_BASE:
        for form in CONDITION_FORMS:
            text = base if form.startswith("{r}") else base[0].lower() + base[1:]
            rule = form.format(r=text)
            tally.rules += 1
            got = verdict(rule, CONDITION_REPLY)
            tally.counts[got] += 1
            if got != "NV":
                tally.wrong["P1" if got == "FAIL" else "P2"].append(rule)
        # A status condition the reply doesn't meet is never judged.
        rule = f"When 429 is returned, {base}"
        tally.rules += 1
        got = verdict(rule, CONDITION_REPLY, status=200)
        tally.counts[got] += 1
        if got != "NV":
            tally.wrong["P1" if got == "FAIL" else "P2"].append(rule)
    tally.finish()


# --- 6. cards that need a faked server reply ---------------------------------------------

RESPONSE_SIDE = [
    "Response with missing mandatory field 'title'", "Response missing required 'email' field",
    "Response JSON corrupted with trailing comma", "Corrupted JSON in the response",
    "Truncated response from the server", "Partial response from the list endpoint",
    "Schema breakage: 'title' removed from the response", "Schema change drops the 'email' field",
    "Force the server to return a 503", "Server error simulation for the user endpoint",
    "Upstream failure returns 502", "Dependency down returns 503",
    "Mocked server returns invalid JSON", "Mock server sends a malformed response",
    "Through a test proxy, drop the 'id' field", "Via a test proxy, corrupt the JSON",
    "Testing hook omits the 'title' field", "Response omits the 'email' field",
    "Invalid JSON response handling", "Malformed JSON response handling",
]
REQUEST_SIDE = [
    "Missing required query parameter 'age'", "Request without the 'name' parameter",
    "Missing Accept header", "Missing Content-Type header on the request",
    "Request with an empty body", "Invalid id in the path", "Non-numeric id",
    "Unknown user returns 404", "Server returns 404 for an unknown user",
    "Mock data: user with id 5", "Get user by id", "Page size too big returns 400",
    "Negative page number", "Sort by an unknown field", "Filter by userId",
    "Request missing the 'email' body field", "Duplicate query parameter 'id'",
    "Lowercase method name", "Trailing slash in the path", "Unicode in the query value",
]


def _run_card(title, code):
    reply = MagicMock()
    reply.status_code = code
    reply.headers = {}
    reply.text = "{}"
    reply.json.return_value = {}
    case = {"id": "TC-1", "category": "negative", "title": title, "expected": {"status_code": code}}
    with patch.object(test_executor, "safe_request", return_value=reply):
        return execute_test_case(case, "https://api.example.com/x", "GET")


def test_cards_that_need_a_faked_reply():
    tally = Tally("cards")
    for title in RESPONSE_SIDE:
        tally.rules += 1
        result = _run_card(title, 200)
        tally.counts[OUTCOME[result["outcome"]]] += 1
        details = " ".join(a.get("detail", "") for a in result["assertion_results"])
        if result["outcome"] != "needs_review" or MISBEHAVING_SERVER_REASON not in details:
            tally.wrong["P2"].append(f"{title} (should need a mock server)")
    for title in REQUEST_SIDE:
        tally.rules += 1
        result = _run_card(title, 400)
        tally.counts[OUTCOME[result["outcome"]]] += 1
        if result["outcome"] != "passed":
            tally.wrong["P1"].append(f"{title} (should run: {result['outcome']})")
    tally.finish()


OUTCOME = {"passed": "PASS", "failed": "FAIL", "needs_review": "NV", "not_run": "NV",
           "skipped": "NV"}


# --- 7. a passed number always matters (corpus) ------------------------------------------------

CORPUS = json.loads((PROJECT_ROOT / "tests" / "fixtures" / "rule_corpus.json").read_text())


def test_corpus_numbers_in_passed_rules_matter():
    """For every corpus rule that PASSES, changing any number in it (as G1
    does) must stop it passing, unless the number is part of a name or an
    example."""
    ignored = []
    for entry in CORPUS:
        if "rule" not in entry or entry["expected"] != "pass":
            continue
        args = (entry["body"], entry["status"], entry["headers"])
        kwargs = {"assertion_card": entry["is_assertion_card"], "request_url": entry.get("request_url")}
        for word, mutated in guard_mutations(entry["rule"]):
            if not re.fullmatch(r"\d+", word):
                continue
            still = [m for m in mutated if _run_assertion_rule(m, *args, **kwargs)[::2] == (True, True)]
            if len(still) == len(mutated):
                ignored.append(f"{entry['rule']} [{word}]")
    assert not ignored, ignored

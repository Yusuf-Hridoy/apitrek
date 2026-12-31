"""
The wording fuzzer (round 9): two properties every rule must keep, on the
real checker (guards included).

- P1: a reply that MEETS the rule is never FAILED.
- P2: a reply that BREAKS something the rule asks is never PASSED.

Needs review is always allowed: it is the honest answer when a wording isn't
fully understood. Families: field rules on objects and lists (the reviewer's
4,368), the same field rules on a top-level list, decimals and booleans,
headers, number limits, absence, conditions, cards that need a faked server
reply, and (round 10) status rules, key sets, the rule lines of a card that
wasn't judged, and two rules joined into one.

The field family is sampled with a fixed seed by default; the whole set runs
with ``pytest -m fuzz_full``. The count line is printed in the summary.
"""
import collections
import copy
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
    SECURITY_STATUS_ONLY_REASON,
    _run_assertion_rule,
    execute_test_case,
    guard_mutations,
    security_card,
    status_only_reason,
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
# Round 10: a reply of the wrong shape, and request-side look-alikes.
RESPONSE_SIDE += [
    "Response with unexpected extra field", "Response contains an unknown extra property",
    "Response with wrong data type for id", "Response is HTML instead of JSON",
    "Empty response body from server", "Response has null values in optional fields",
    "Response includes additional properties not in the schema", "Reply contains an unexpected key",
    "Server returns XML instead of JSON", "Server sends a non-JSON reply",
    "Response with incorrect type for 'email'", "Response body is empty",
    "Empty response from the user endpoint", "Response with null values for 'name'",
    "Truncated reply from the API", "Server returns a partial payload",
    "Response field 'id' has the wrong type", "Response is plain text instead of JSON",
    "Response contains extra keys", "Reply with an unknown field 'foo'",
    "Response with mismatched data types", "Server responds with an empty body",
    "Response contains null values", "Response with invalid type for 'userId'",
    "Server returns HTML instead of JSON for errors", "Response JSON has an additional field",
    "Non-JSON response from the API", "Response with unexpected properties",
    "Reply body is empty", "Response contains a truncated array",
]
REQUEST_SIDE += [
    "Request with extra query parameter", "Unexpected extra query parameter for forward compatibility",
    "Empty string for 'name'", "Missing required 'name' query parameter",
    "Extra unexpected field in the request body", "Unknown query parameter 'foo'",
    "Additional header X-Debug sent", "Wrong type for the 'id' path parameter",
    "Invalid type for 'age' query parameter", "Null value for 'name' in the body",
    "Empty JSON object as the request body", "Request with an unknown field in the body",
    "Incorrect data type for 'limit'", "Text instead of JSON in the request body",
    "Partial date in the query", "Truncated id in the path", "Very small page size",
    "Unicode name in the query", "Duplicate 'id' parameter", "Missing optional 'sort' parameter",
    "Mixed-case header names", "Lowercase query parameter names", "Whitespace around the id",
    "Leading zeros in the id", "Negative limit value", "Zero as the page number",
    "Special characters in 'name'", "Null bytes in the query string",
    "Array value for a scalar parameter", "Boolean value for 'id'",
]
# Round 10.1: the title says the reply itself is abnormal (found from the
# title's shape), and request-side titles that start with "API" or "Server".
RESPONSE_SIDE += [
    "Server responds with an extra undocumented attribute", "API returns XML body instead of JSON",
    "Body comes back empty with 200", "Response with id as a string instead of number",
    "Server sends duplicate keys in JSON", "Gateway returns plain-text error page",
    "Response contains NaN values",
    "Backend returns a truncated list", "Upstream sends garbage instead of JSON",
    "Service returns an HTML error page", "Payload contains duplicate ids",
    "JSON has unexpected trailing data", "Reply lacks the 'email' field",
    "Server omits the 'name' attribute", "API returns inconsistent field names",
    "Response with broken UTF-8 encoding", "Server sends null for 'id'",
    "Gateway returns empty payload", "Response with mismatched id types",
    "API replies without the 'id' key", "Server sends partial JSON",
    "The response contains undocumented fields", "Backend returns corrupted data",
    "Service replies with malformed JSON", "Payload comes back with additional nested keys",
    "Server responds with a duplicate 'id' key", "Upstream returns an unknown status field",
]
REQUEST_SIDE += [
    "Server returns 404 for unknown user", "Server returns 400 for invalid id",
    "Server returns 200 with user details", "API responds with 401 when token is missing",
    "Response includes all expected fields", "Response time under 500 ms",
    "Response status is 200 for valid id", "Response for a non-existent user",
    "Send id as a string instead of number",
    "API rejects an invalid id", "Server rejects a malformed JSON body",
    "API handles a missing token", "API returns 422 for an invalid email",
    "Server responds 400 to an empty name", "API rejects duplicate query parameter",
    "Service rejects an unknown sort field", "API returns 400 for a missing 'name' field",
    "API returns an error for an invalid id", "API with an invalid API key",
    "Server with an expired or invalid token", "API called without authentication",
    "API called with an empty Authorization header", "Body with an extra unknown field is rejected",
    "JSON body missing the 'name' field", "Payload with invalid email is rejected",
    "Response headers include Content-Type", "Response code is 200 for valid input",
    "Server returns a 404 for a missing user", "API gives 400 for an invalid page size",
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


def _check_label(tally, title, result, judged_line):
    """Round 11.1: every status-only PASS says so; a card with a judged rule
    line never does. A missing label lets a card look as if it proved more
    (P2); a label on a judged card hides what it proved (P1)."""
    if result["outcome"] != "passed":
        if result.get("status_only"):
            tally.wrong["P1"].append(f"{title} ({result['outcome']} with the status-only label)")
        return
    if judged_line and result.get("status_only"):
        tally.wrong["P1"].append(f"{title} (judged rule line, but labelled status only)")
    if not judged_line and not result.get("status_only"):
        tally.wrong["P2"].append(f"{title} (status-only PASS without the label)")


def test_cards_that_need_a_faked_reply():
    tally = Tally("cards")
    for title in RESPONSE_SIDE:
        tally.rules += 1
        result = _run_card(title, 200)
        tally.counts[OUTCOME[result["outcome"]]] += 1
        details = " ".join(a.get("detail", "") for a in result["assertion_results"])
        if result["outcome"] != "needs_review" or MISBEHAVING_SERVER_REASON not in details:
            tally.wrong["P2"].append(f"{title} (should need a mock server)")
        _check_label(tally, title, result, judged_line=False)
    for title in REQUEST_SIDE:
        tally.rules += 1
        result = _run_card(title, 400)
        tally.counts[OUTCOME[result["outcome"]]] += 1
        if security_card({"title": title, "expected": {"status_code": 400}}):
            # Round 12: a security title is Needs review on its status alone.
            if result["outcome"] == "passed":
                tally.wrong["P2"].append(f"{title} (security title passed on its status)")
        elif result["outcome"] != "passed":
            tally.wrong["P1"].append(f"{title} (should run: {result['outcome']})")
        _check_label(tally, title, result, judged_line=False)
    # Round 11: a 2xx card that PASSED on its status alone is proof only when
    # it doesn't talk about the reply's content. Run through the runner: the
    # verdict is decided after the reply.
    for title in CONTENT_CARDS:
        tally.rules += 1
        result = _run_reply_card(title, 200)
        tally.counts[OUTCOME[result["outcome"]]] += 1
        details = " ".join(a.get("detail", "") for a in result["assertion_results"])
        # Round 12: a security title gives the security reason.
        reason = status_only_reason({"title": title, "expected": {"status_code": 200}})
        if result["outcome"] != "needs_review" or reason not in details:
            tally.wrong["P2"].append(f"{title} (status only: {result['outcome']})")
        _check_label(tally, title, result, judged_line=False)
        for rule, outcome in (("'id' equals 1", "passed"), ("'id' equals 2", "failed"),
                              ("'email' must be a valid string", "needs_review")):
            tally.rules += 1
            result = _run_reply_card(title, 200, rule)
            tally.counts[OUTCOME[result["outcome"]]] += 1
            if result["outcome"] != outcome:
                tally.wrong["P2" if result["outcome"] == "passed" else "P1"].append(
                    f"{title} + {rule} ({result['outcome']}, should be {outcome})")
            _check_label(tally, f"{title} + {rule}", result, judged_line=outcome != "needs_review")
        tally.rules += 1
        result = _run_reply_card(title, 500)
        tally.counts[OUTCOME[result["outcome"]]] += 1
        if result["outcome"] != "failed":
            tally.wrong["P2"].append(f"{title} (status 500: {result['outcome']})")
        _check_label(tally, title, result, judged_line=False)
    for title in PLAIN_CARDS:
        for status, outcome in ((200, "passed"), (500, "failed")):
            tally.rules += 1
            result = _run_reply_card(title, status)
            tally.counts[OUTCOME[result["outcome"]]] += 1
            if result["outcome"] != outcome:
                tally.wrong["P1" if outcome == "passed" else "P2"].append(
                    f"{title} (got {status}: {result['outcome']}, should be {outcome})")
            _check_label(tally, title, result, judged_line=False)
        # Round 11.1: a judged rule line makes it a plain PASS.
        tally.rules += 1
        result = _run_reply_card(title, 200, "'id' equals 1")
        tally.counts[OUTCOME[result["outcome"]]] += 1
        if result["outcome"] != "passed":
            tally.wrong["P1"].append(f"{title} + 'id' equals 1 ({result['outcome']})")
        _check_label(tally, f"{title} + 'id' equals 1", result, judged_line=True)
    for title, expects in (("Server returns 404 for unknown user", 404),
                           ("Negative numeric ID", 404), ("Invalid token returns 401", 401)):
        # Not 2xx: the status keeps its verdict (round 12: a security title
        # only when it expects 401/403 for refused access).
        tally.rules += 1
        result = _run_reply_card(title, expects, expects=expects)
        tally.counts[OUTCOME[result["outcome"]]] += 1
        if result["outcome"] != "passed":
            tally.wrong["P1"].append(f"{title} (should run: {result['outcome']})")
        _check_label(tally, title, result, judged_line=False)
    tally.finish()


STATUS_ONLY_CONTENT_REASON = (
    "This test is about what the reply contains, but only the status was checked. "
    "Check the reply yourself, or add a rule for it.")
CONTENT_CARDS = [
    # Chrome round 11.
    "Password returned in response", "PII exposed in response", "Sensitive data exposure",
    "Credentials visible in reply", "Secret token present in response body",
    "Verbose error message reveals database details",
    "Information disclosure via response headers",
    "Missing required top-level field in response", "Forward-compatible extra field handling",
    "Schema drift: new field added to response", "Null value returned for required field",
    "Unknown property appears in payload",
    # Round 10.2.
    "Backend leaks a stack trace in the body",
    "Service hands back an array where an object is expected",
    "Upstream yields a body with mixed encodings",
    "Payload includes keys in snake_case and camelCase at once",
    "Payload holds the user's settings", "JSON lists every enabled feature",
    # Twenty more.
    "Stack trace leaked on success", "Internal IDs exposed to the client",
    "Email address visible to other users", "API key disclosed in reply",
    "Auth token echoed in the response body", "Debug data included in production reply",
    "Hidden admin flag revealed", "Name may be null for new users",
    "Duplicate items returned in the list", "Stale cached data returned after an update",
    "Ordering of results is by date", "Dates use ISO 8601 format",
    "Id field has the integer type", "Nested object for the address",
    "Array of tags is returned", "Absent optional field is left out",
    "Secrets never appear in the reply", "Undocumented attribute appears for admins",
    "Additional metadata block is returned", "Values are trimmed of whitespace",
    # Round 11.1: the held-out set, and security-type titles.
    "Reply includes debug information", "Timestamps are returned without timezone",
    "Nested company record lacks a name", "Boolean flags returned as strings",
    "Email addresses are not masked", "Hashed passwords leak in the user object",
    "API keys show up in the profile reply", "Admin role flag visible to normal users",
    "Phone numbers are returned as strings", "Passwords are stored as plaintext",
    "Card number shown in plain text", "SSN is unmasked in the reply",
    "Token sent in the header leaks into the reply",
    "API key in the query string is disclosed in the body",
]
PLAIN_CARDS = [
    # Chrome round 11.
    "Server returns 200 for a valid user", "Server returns 200 OK", "API returns 200 for valid ID",
    "Backend returns 200 for a valid user", "Server returns user for valid ID",
    "Retrieve existing user with ID 1", "Request for a non-existent resource",
    "Harmless extra query parameter", "Unexpected extra query parameter for forward compatibility",
    # Round 10.2.
    "Server answers with a list of users", "API delivers the user profile",
    "Backend sends the account summary", "Gateway forwards the user record",
    "Upstream provides the order history", "Service hands back the cart contents",
    "Reply carries the session details", "Response shows the user's latest posts",
    "Server returns 200 with user details", "Request page 2",
    # Twenty more.
    "Get user by id", "List users page 1", "Fetch the first page of comments",
    "Valid id returns the user", "Server returns 200 for an existing record",
    "API responds 200 to a well-formed request", "Lookup by email query parameter",
    "Filter comments by postId parameter", "Request with an Accept header for JSON",
    "Numeric id in the path segment", "Search with a query string", "Custom User-Agent sent",
    "Health check endpoint is up", "Trailing slash in the URL", "Second page of results",
    "Default limit applied", "Case-insensitive search", "Unicode name in the query",
    "Existing user lookup", "Send id as a string instead of number",
    # Round 11.1.
    "Fetch user number one", "Look up an existing account", "Happy path for user lookup",
    "Retrieve the first record", "Fetch user number 1", "Get page number 2",
    "Call without the page parameter", "Request without the Accept header",
]


def _run_reply_card(title, status, rule=None, expects=200):
    body = {"id": 1, "name": "a"}
    reply = MagicMock()
    reply.status_code = status
    reply.headers = {"Content-Type": "application/json"}
    reply.text = json.dumps(body)
    reply.json.return_value = body
    expected = {"status_code": expects}
    if rule:
        expected["validation_rules"] = [rule]
    case = {"id": "TC-1", "category": "positive", "title": title, "expected": expected}
    with patch.object(test_executor, "safe_request", return_value=reply):
        return execute_test_case(case, "https://x.io/users/1", "GET")


OUTCOME = {"passed": "PASS", "failed": "FAIL", "needs_review": "NV", "not_run": "NV",
           "skipped": "NV"}


# --- 8. status rules (round 10) ------------------------------------------------------------

USER = {"id": 1, "name": "a", "email": "a@b.co"}
USER_URL = "https://x.io/users/1"
STATUS_FORMS = ["Response status code is {c}", "Must return {c}", "Server returns {c}",
                "Status {c} is returned", "Returns {c}", "The API must respond with {c}",
                "Expect HTTP {c}", "Status code is {c}", "Expected HTTP {c}",
                # Round 10.1: plain status wording.
                "HTTP status must equal {c}", "Expect a {c} status", "The request must succeed with {c}",
                "Status code equals {c}", "The call must come back with {c}", "Expects {c}",
                "Status must be equal to {c}", "Expected a {c} status code"]
STATUS_CONTEXT = [
    "for scenario: Create a new user", "for scenario: Conditional GET with ETag caching",
    "for valid POST bodies", "for matching ETag", "when a user is created",
    "when If-None-Match matches", "if the resource is unchanged", "for conditional requests",
    "for a matching ETag", "on successful creation", "after a redirect",
    "for scenario: Login with valid credentials", "for scenario: Pagination with limit",
    "for HEAD requests", "for an OPTIONS preflight",
    "for scenario: Delete a user", "when the token is expired",
]
# Round 12: these describe the normal run; judged against the baseline when
# it got 2xx.
NORMAL_RUN_CONTEXT = [
    "for an existing user", "for existing resources", "for a valid ID", "for any known record",
    "for an existing numeric ID", "for valid input", "for the existing post", "for known users",
]
OTHER_METHOD_FORMS = ["POST must return {c}", "DELETE must return {c}", "PUT must return {c}",
                      "PATCH returns {c}", "A POST request returns {c}", "DELETE requests respond with {c}"]


def status_verdict(rule, status, method=None):
    ok, _msg, verifiable = _run_assertion_rule(
        rule, USER, status, {"Content-Type": "application/json"}, assertion_card=True,
        request_url=USER_URL, request_method=method)
    return ("PASS" if ok else "FAIL") if verifiable else "NV"


def _scenario_card(rule, link):
    reply = MagicMock()
    reply.status_code = 200
    reply.headers = {"Content-Type": "application/json"}
    reply.text = json.dumps(USER)
    reply.json.return_value = USER
    case = {"id": "TC-AST-01", "rule": rule, "expected": {}, **link}
    with patch.object(test_executor, "safe_request", return_value=reply):
        return OUTCOME[execute_test_case(case, USER_URL, "GET")["outcome"]]


def test_status_rules():
    tally = Tally("status rules")
    for form, code in itertools.product(STATUS_FORMS, (200, 201, 204, 304)):
        # A bare status keeps its verdict.
        rule = form.format(c=code)
        tally.rules += 1
        tally.good(rule, status_verdict(rule, code))
        tally.bad(rule, status_verdict(rule, 202 if code != 202 else 200), "status")
    for form, code, context in itertools.product(STATUS_FORMS, (200, 201, 204, 301, 304, 400, 404),
                                                 STATUS_CONTEXT):
        # A scenario or condition the normal run didn't send: never judged.
        rule = f"{form.format(c=code)} {context}"
        tally.rules += 1
        got = status_verdict(rule, 200)
        tally.counts[got] += 1
        if got != "NV":
            tally.wrong["P1" if got == "FAIL" else "P2"].append(rule)
    for form, code, context in itertools.product(STATUS_FORMS, (200, 201, 204), NORMAL_RUN_CONTEXT):
        # Round 12: the normal run, judged when it got 2xx; else not sent.
        rule = f"{form.format(c=code)} {context}"
        tally.rules += 1
        tally.good(rule, status_verdict(rule, code))
        tally.bad(rule, status_verdict(rule, 202), "status")
        got = status_verdict(rule, 500)
        tally.counts[got] += 1
        if got != "NV":
            tally.wrong["P1" if got == "FAIL" else "P2"].append(f"{rule} [500 baseline]")
    for form, code in itertools.product(OTHER_METHOD_FORMS, (200, 201, 204, 304)):
        # Another method's status: never judged on a GET run.
        rule = form.format(c=code)
        tally.rules += 1
        got = status_verdict(rule, code)
        tally.counts[got] += 1
        if got != "NV":
            tally.wrong["P1" if got == "FAIL" else "P2"].append(rule)
        # On a run with that method it is judged as usual.
        method = rule.split()[1] if rule.startswith("A ") else rule.split()[0]
        tally.good(rule, status_verdict(rule, code, method=method))
    for code in (200, 201, 304):
        # "for scenario: <title>" assertions: judged only when the case sends
        # the normal request.
        rule = f"Response status code is {code} for scenario: Valid GET request returns success"
        tally.rules += 1
        if code == 200:
            tally.good(rule, _scenario_card(rule, {"same_request_as": "TC-POS-01"}))
        else:
            tally.bad(rule, _scenario_card(rule, {"same_request_as": "TC-POS-01"}), "status")
        got = _scenario_card(rule, {"uses_request_of": "TC-NEG-01"})
        tally.counts[got] += 1
        if got != "NV":
            tally.wrong["P1" if got == "FAIL" else "P2"].append(f"{rule} [another case]")
    tally.finish()


# --- 9. key sets (round 10) -------------------------------------------------------------------

KEY_OBJECT_FORMS = [
    "Response must contain exactly the fields {k}", "The response object has only the keys {k}",
    "Response JSON must contain exactly the keys: {k}",
    "the response must contain the fields {k} and nothing else",
    "the response must have the fields {k} and no other fields",
    "Response contains no other keys than {k}", "Response must contain only the properties {k}",
]
KEY_LIST_FORMS = [
    "Response must be an array where each item contains exactly the fields {k}",
    "Response body must be a JSON array where every element contains exactly the fields {k}",
    "each element contains exactly the fields {k}", "each item has exactly these fields: {k}",
    "every object must have only the properties {k}",
    "Response must be a JSON array where each object includes exactly the fields {k}",
    "each item must contain the fields {k} and nothing else",
]
KEY_LISTS = ["id, name", "'id', 'name'", "id and name", "id (int) and name (string)",
             "id (integer), name (string)", "id, name", "name, id"]


def test_key_sets():
    tally = Tally("key sets")
    good = {"id": 1, "name": "a"}
    for (forms, as_list), keys in itertools.product(
            ((KEY_OBJECT_FORMS, False), (KEY_LIST_FORMS, True)), KEY_LISTS):
        for form in forms:
            rule = form.format(k=keys)
            wrap = (lambda o: [dict(good), o, dict(good)]) if as_list else (lambda o: o)
            tally.rules += 1
            tally.good(rule, verdict(rule, wrap(dict(good))))
            tally.bad(rule, verdict(rule, wrap({**good, "email": "a@b.co"})), "extra")
            tally.bad(rule, verdict(rule, wrap({"id": 1})), "missing")
            if "(" in keys:
                tally.bad(rule, verdict(rule, wrap({"id": "1", "name": "a"})), "type")
    tally.finish()


# --- 10. the rule lines of a card that wasn't judged (round 10) ----------------------------

INNER_CARDS = {
    "load": {"title": "Burst of 100 rapid GET requests", "expected": {"status_code": 200}},
    "mock": {"title": "Response is HTML instead of JSON", "expected": {"status_code": 200}},
    "made-up ETag": {"title": "Conditional GET with ETag",
                     "request": {"headers": {"If-None-Match": "\"abc\""}}, "expected": {"status_code": 304}},
    "made-up login": {"title": "Send a Bearer token on a public endpoint",
                      "request": {"headers": {"Authorization": "Bearer abc"}}, "expected": {"status_code": 200}},
    "client-changed URL": {"title": "Path traversal attempt",
                           "request": {"endpoint": "https://x.io/users/../admin"}, "expected": {"status_code": 400}},
    "input not long": {"title": "Long name value", "request": {"endpoint": "https://x.io/users?name=abc"},
                       "expected": {"status_code": 400}},
    "5xx only": {"title": "Internal error handling", "expected": {"status_code": 500}},
}
INNER_RULES = ["'id' must be present", "'zzz' must be present", "Response status code is 200",
               "no 429 Too Many Requests responses", "'id' must equal 1",
               "Response must not contain 'password'", "'name' must be a string"]


def test_card_inner_lines():
    tally = Tally("card inner lines")
    reply = MagicMock()
    reply.status_code = 200
    reply.headers = {"Content-Type": "application/json"}
    reply.text = json.dumps(USER)
    reply.json.return_value = USER
    for reason, card in INNER_CARDS.items():
        case = copy.deepcopy(card)
        case.update({"id": "TC-EDG-01", "category": "edge"})
        case["expected"]["validation_rules"] = list(INNER_RULES)
        with patch.object(test_executor, "safe_request", return_value=reply):
            result = execute_test_case(case, USER_URL, "GET")
        assert result["outcome"] == "needs_review", (reason, result["outcome"])
        lines = [a for a in result["assertion_results"] if a.get("assertion") in INNER_RULES]
        assert len(lines) == len(INNER_RULES), reason
        for line in lines:
            tally.rules += 1
            got = "NV" if line.get("verifiable") is False else ("PASS" if line["passed"] else "FAIL")
            tally.counts[got] += 1
            if got != "NV":
                tally.wrong["P2" if got == "PASS" else "P1"].append(f"{line['assertion']} [{reason}]")
    tally.finish()


# --- 11. two rules joined into one (round 10) ----------------------------------------------

COMBINED_BODY = {"id": 1, "name": "a", "price": 9.5, "qty": 3, "active": True}
COMBINED_PARTS = {
    # rule: how to make it false (body, headers, status)
    "'id' must be present": lambda b, h, s: (_drop(b, "id"), h, s),
    "'id' must equal 1": lambda b, h, s: ({**b, "id": 2}, h, s),
    "'price' must be exactly 9.5": lambda b, h, s: ({**b, "price": 12.0}, h, s),
    "'qty' must be at most 5": lambda b, h, s: ({**b, "qty": 8}, h, s),
    "'qty' must be between 1 and 5": lambda b, h, s: ({**b, "qty": 9}, h, s),
    "'active' must be true": lambda b, h, s: ({**b, "active": False}, h, s),
    "'name' must be a string": lambda b, h, s: ({**b, "name": 5}, h, s),
    "Response must not contain 'password'": lambda b, h, s: ({**b, "password": "x"}, h, s),
    "Content-Type header must be application/json": lambda b, h, s: (b, {"Content-Type": "text/html"}, s),
    "Status code is 200": lambda b, h, s: (b, h, 201),
    "the response must contain the fields id, name, price, qty, active and nothing else":
        lambda b, h, s: ({**b, "extra": 1}, h, s),
}
JOINERS = [" and ", "; ", ", "]
TWO_CODES_REASON = ("This rule asks for two different status codes at once, "
                    "so one reply can't meet it.")


def _drop(body, key):
    return {k: v for k, v in body.items() if k != key}


def test_combined_rules():
    tally = Tally("combined rules")
    headers = {"Content-Type": "application/json"}
    for (first, second), joiner in itertools.product(
            itertools.permutations(COMBINED_PARTS, 2), JOINERS):
        second_text = second if joiner == "; " else second[0].lower() + second[1:]
        rule = f"{first}{joiner}{second_text}"
        tally.rules += 1
        tally.good(rule, verdict(rule, dict(COMBINED_BODY), 200, dict(headers)))
        for broken_part in (first, second):
            body, hdrs, status = COMBINED_PARTS[broken_part](dict(COMBINED_BODY), dict(headers), 200)
            tally.bad(rule, verdict(rule, body, status, hdrs), f"{broken_part} false")
    # Round 10.1: two status clauses with different codes ask for both at
    # once; "or" keeps the "either" meaning.
    for (first, second), joiner, form in itertools.product(
            ((200, 201), (201, 200), (200, 404), (204, 200)),
            (" and ", " and also ", "; ", " as well as "),
            ("status code is {c}", "the response status must be {c}", "HTTP status equals {c}")):
        rule = form.format(c=first) + joiner + form.format(c=second)
        for status in (first, second, 500):
            tally.rules += 1
            ok, detail, verifiable = _run_assertion_rule(
                rule, dict(COMBINED_BODY), status, dict(headers), assertion_card=True,
                request_url="https://x.io/r")
            got = ("PASS" if ok else "FAIL") if verifiable else "NV"
            tally.counts[got] += 1
            if got != "NV" or detail != TWO_CODES_REASON:
                tally.wrong["P1" if got == "FAIL" else "P2"].append(f"{rule} [got {status}: {detail}]")
    for codes in ((200, 201), (200, 404)):
        rule = f"status code is {codes[0]} or {codes[1]}"
        for status in codes:
            tally.rules += 1
            tally.good(rule, verdict(rule, dict(COMBINED_BODY), status, dict(headers)))
        tally.rules += 1
        tally.bad(rule, verdict(rule, dict(COMBINED_BODY), 500, dict(headers)), "status")
    tally.finish()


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


# --- 12. the Security scan never writes without a confirm (round 11) ------------------------------

def test_security_scan_never_writes_unasked():
    from core import security_scanner
    from core.security_scanner import execute_security_test, generate_security_tests
    tally = Tally("security scan methods")
    for chosen, endpoint in itertools.product(
            ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"),
            ("https://httpbin.org/uuid", "https://x.io/users/1", "https://x.io/items?id=1")):
        body = {"name": "a"} if chosen in ("POST", "PUT", "PATCH") else None
        sent = []

        def fake(method, url, **kwargs):
            sent.append(method)
            reply = MagicMock()
            reply.status_code = 200
            reply.headers = {}
            reply.text = "{}"
            return reply
        with patch.object(security_scanner, "safe_request", side_effect=fake):
            for test in generate_security_tests(endpoint, chosen, body=body):
                before = len(sent)
                execute_security_test(test, endpoint, chosen, body=body)
                tally.rules += 1
                wrong = [m for m in sent[before:] if m in ("POST", "PUT", "PATCH", "DELETE")
                         and m != chosen]
                if wrong:
                    tally.wrong["P2"].append(f"{chosen} {endpoint} {test['id']} sent {wrong}")
                    tally.counts["FAIL"] += 1
                else:
                    tally.counts["PASS"] += 1
    tally.finish()


# --- 13. body fields with header-like names (round 11) --------------------------------------------

HEADER_LIKE_NAMES = ["headers", "status", "body", "data", "error"]
HEADER_LIKE_FORMS = [
    "Field '{n}' is present", "body has field '{n}'", "Response must contain a '{n}' object",
    "'{n}' must be an object", "JSON body contains '{n}' key", "'{n}' field must not be empty",
    "The '{n}' property must exist", "Response body includes the '{n}' key",
]


def test_header_like_body_fields():
    tally = Tally("header-like body fields")
    headers = {"Content-Type": "application/json", "Status": "200 OK"}
    for name, form in itertools.product(HEADER_LIKE_NAMES, HEADER_LIKE_FORMS):
        rule = form.format(n=name)
        present = {"url": "https://httpbin.org/get", name: {"Host": "httpbin.org"}}
        absent = {"url": "https://httpbin.org/get"}
        tally.rules += 1
        tally.good(rule, verdict(rule, present, 200, dict(headers)))
        tally.bad(rule, verdict(rule, absent, 200, dict(headers)), "field missing")
        if verdict(rule, present, 200, dict(headers)) != "PASS":
            tally.wrong["P1"].append(f"{rule} (not judged as a body field)")
    for name in HEADER_LIKE_NAMES:
        rule = f"Must not contain a '{name}' field"
        tally.rules += 1
        got = verdict(rule, {"url": "x", name: {}}, 200, dict(headers))
        tally.bad(rule, got, "field present")
        tally.good(rule, verdict(rule, {"url": "x"}, 200, dict(headers)))
    tally.finish()


# --- 14. URLs the client changed (round 11) --------------------------------------------------------

CHANGED_URLS = [
    "https://httpbin.org/get?name=alice age=30", 'https://httpbin.org/get?name="alice"',
    "https://httpbin.org/get?name=zoë", "https://httpbin.org/get?age=%ZZ",
    "https://httpbin.org/get?name=%E0%A4%A", "https://httpbin.org/users/../1",
    "https://httpbin.org/users/./1", "https://httpbin.org/users/1/../../etc/passwd",
    "https://httpbin.org/get?q=<script>", "https://httpbin.org/get?q={x}",
    "https://httpbin.org/a b/1", "https://httpbin.org/get?q=a|b",
]
UNCHANGED_URLS = [
    "https://httpbin.org/get?name=caf%C3%A9", "https://httpbin.org/get?name=alice&age=30",
    "https://jsonplaceholder.typicode.com/users/..%2F..%2Fetc%2Fpasswd",
    "https://httpbin.org/anything/" + "1" * 120, "HTTPS://HTTPBIN.ORG/get?a=1",
    "https://httpbin.org:443/get", "https://httpbin.org/get?x=%7E", "https://httpbin.org/users/",
    "https://httpbin.org/get?redirect=https%3A%2F%2Fx.io%2Fa", "https://httpbin.org/get?a=1&a=2",
    "https://httpbin.org/get?q=a%20b", "https://httpbin.org/get?q=%c3%a9",
]


def test_urls_the_client_changed():
    tally = Tally("URLs the client changed")
    for url, changed in [(u, True) for u in CHANGED_URLS] + [(u, False) for u in UNCHANGED_URLS]:
        case = {"id": "TC-NEG-1", "category": "negative", "title": "Raw characters in the URL",
                "request": {"method": "GET", "endpoint": url}, "expected": {"status_code": 400}}
        reply = MagicMock()
        reply.status_code = 200 if changed else 400
        reply.headers = {}
        reply.text = "{}"
        reply.json.return_value = {}
        with patch.object(test_executor, "safe_request", return_value=reply):
            result = execute_test_case(case, "https://httpbin.org/get", "GET")
        tally.rules += 1
        got = OUTCOME[result["outcome"]]
        tally.counts[got] += 1
        if changed and got != "NV":
            tally.wrong["P1" if got == "FAIL" else "P2"].append(f"{url} (changed, got {got})")
        if not changed and got != "PASS":
            tally.wrong["P1"].append(f"{url} (unchanged, got {got})")
    # An injection card's payload still reaches the server when the client
    # only encodes it (the server decodes the same value): it runs.
    for title, url in INJECTION_URLS:
        case = {"id": "TC-NEG-2", "category": "negative", "title": title,
                "request": {"method": "GET", "endpoint": url}, "expected": {"status_code": 400}}
        reply = MagicMock()
        reply.status_code = 400
        reply.headers = {}
        reply.text = "{}"
        reply.json.return_value = {}
        with patch.object(test_executor, "safe_request", return_value=reply):
            got = OUTCOME[execute_test_case(case, "https://httpbin.org/get", "GET")["outcome"]]
        tally.rules += 1
        tally.counts[got] += 1
        if got != "PASS":
            tally.wrong["P1"].append(f"{title} {url} (got {got})")
    tally.finish()


INJECTION_URLS = [
    ("SQL injection", "https://httpbin.org/users/1' OR '1'='1"),
    ("SQL injection in the query", "https://httpbin.org/get?id=1 OR 1=1"),
    ("XSS payload in a query value", "https://httpbin.org/get?q=<script>alert(1)</script>"),
    ("Command injection attempt", "https://httpbin.org/get?host=x; ls -la"),
    ("NoSQL operator in the query", 'https://httpbin.org/get?filter={"$gt": ""}'),
]


# --- 15. built-in test set URLs (round 11) ---------------------------------------------------------

BUILT_IN_ENDPOINTS = [
    "https://httpbin.org/get", "https://httpbin.org/get?name=alice",
    "https://httpbin.org/get?name=alice&age=30", "https://httpbin.org/users/",
    "https://httpbin.org/users/?page=2", "https://x.io/api/v1/items?sort=name&limit=10",
    "https://x.io", "https://x.io/",
]


def test_built_in_urls():
    from urllib.parse import parse_qsl, urlsplit
    from core.deterministic_generator import generate_deterministic_cases
    tally = Tally("built-in URLs")
    for endpoint, method in itertools.product(BUILT_IN_ENDPOINTS, ("GET", "POST")):
        base = urlsplit(endpoint)
        base_query = parse_qsl(base.query, keep_blank_values=True)
        cases = generate_deterministic_cases(endpoint, method)
        for case in cases["positive_test_cases"] + cases["negative_test_cases"] + cases["edge_cases"]:
            url = (case.get("request") or {}).get("endpoint") or endpoint
            parts = urlsplit(url)
            tally.rules += 1
            problems = []
            if (parts.scheme, parts.netloc) != (base.scheme, base.netloc):
                problems.append("host")
            if "?" in parts.query or "?" in parts.path:
                problems.append("second '?'")
            query = parse_qsl(parts.query, keep_blank_values=True)
            if query[:len(base_query)] != base_query:
                problems.append("endpoint query lost")
            if not parts.path.startswith(base.path.rstrip("/")):
                problems.append("path")
            if problems:
                tally.wrong["P1"].append(f"{endpoint} {case['title']}: {url[:80]} ({', '.join(problems)})")
                tally.counts["FAIL"] += 1
            else:
                tally.counts["PASS"] += 1
    tally.finish()


# --- 16. security titles on any status (round 12) ---------------------------------------------------

# The Chrome table: A = security titles on 404 cards, B = wordings round 11.1
# missed, C = words it missed; then thirty more.
SECURITY_TITLES = [
    # A
    "Password leak on bad ID", "PII exposure in error", "Stack trace not shown on bad ID",
    "Token leak in not-found reply", "Secret not disclosed for unknown user",
    "Internal details not revealed on 404", "Debug info hidden on bad ID",
    "Credentials not exposed in error body", "API key leak on missing record",
    "Hash exposure on unknown ID", "Admin data not shown for bad ID",
    "Role leak in error message", "Masked email on not-found reply",
    # B
    "Password never sent back", "Salary is hidden", "SSNs check", "Passwords stay private",
    "Secrets kept out", "Tokens not echoed", "Credential stays server-side",
    # C
    "JWT not in body", "CVV never returned", "PIN is hidden", "Passcode check",
    "Date of birth hidden", "DOB not shown", "Confidential notes check",
    "Privilege escalation check", "Permissions not listed", "IDOR on user record",
    # Thirty more.
    "Access token absent", "Refresh tokens check", "Card number masked", "Social security hidden",
    "Salaries are private", "Hashed values check", "Hashes stay hidden", "Private notes check",
    "Internal ids hidden", "Debug flag off", "Admins list hidden", "Roles check",
    "Permission flags", "Privileges check", "Escalation path closed", "Masking works",
    "Exposure check", "Leaks check", "Disclosure check", "Revealing nothing",
    "Stack trace check", "Secret key check", "API keys stay out", "Apikey stays out",
    "Credentials check", "PII check", "SSN check", "CVV check", "Passcodes check",
    "Confidential flag",
]
ACCESS_REFUSED_TITLES = [
    "Invalid token returns 401", "Expired token is rejected", "Missing token returns 401",
    "Admin page forbidden for normal users", "Request without auth is blocked",
    "Unauthorized role is refused", "Wrong API key is denied", "Revoked JWT rejected",
    "Malformed token returns 401", "Request without a token returns 401",
    "API responds with 401 when token is missing", "Bad credentials rejected",
]


def test_security_titles_on_any_status():
    tally = Tally("security titles")
    for title, code in itertools.product(SECURITY_TITLES, (200, 201, 204, 400, 404, 409, 422)):
        # Only the status was checked: never PASSED, whatever the code.
        tally.rules += 1
        result = _run_reply_card(title, code, expects=code)
        got = OUTCOME[result["outcome"]]
        tally.bad(f"{title} [{code}]", got, "status only")
        details = " ".join(a.get("detail", "") for a in result["assertion_results"])
        if SECURITY_STATUS_ONLY_REASON not in details:
            tally.wrong["P2"].append(f"{title} [{code}] (no security reason)")
        # A wrong status still fails.
        tally.rules += 1
        got = OUTCOME[_run_reply_card(title, 500, expects=code)["outcome"]]
        tally.counts[got] += 1
        if got != "FAIL":
            tally.wrong["P2"].append(f"{title} [{code}, got 500] ({got})")
        # A real rule is a real check.
        tally.rules += 1
        good = _run_reply_card(title, code, rule="Must not expose a 'password' field", expects=code)
        tally.good(f"{title} [{code}] + absence rule", OUTCOME[good["outcome"]])
    for title, code in itertools.product(ACCESS_REFUSED_TITLES, (401, 403)):
        # Refused access on a 401/403 card: the status is the test.
        tally.rules += 1
        result = _run_reply_card(title, code, expects=code)
        got = OUTCOME[result["outcome"]]
        tally.counts[got] += 1
        if got != "PASS":
            tally.wrong["P1"].append(f"{title} [{code}] ({got})")
        _check_label(tally, title, result, judged_line=False)
    tally.finish()


# --- 16b. security claims: what the reply does not contain (round 12.1) ---------------------------

# The held-out set round 12 missed, then twenty more written as "X is not …"
# claims with no word from the stem list.
SECURITY_CLAIM_TITLES = [
    "OTP code is never echoed", "Tax ID not returned", "Bank account number not in reply",
    "Signing key absent from error", "Biometric data excluded", "Medical records are protected",
    "Auth header not reflected", "Users cannot read others' orders",
    # Twenty more.
    "Home address is not returned", "Phone number never echoed", "Order history not in the response",
    "Billing details are excluded", "Payment method kept out of the reply",
    "Loyalty points balance not exposed", "Location data is redacted",
    "Purchase records not shown to strangers", "Customer notes are hidden",
    "Shipping address stays private", "Device fingerprint not logged",
    "User photos not visible to guests", "Gift card code not sent back",
    "Driver licence number not included", "Voter ID is stripped from the reply",
    "Login history remains hidden", "Insurance policy number not leaked",
    "Family names are protected", "Guests cannot view member profiles",
    "Request body not reflected in the error",
]
REFUSED_WITH_CODE = [("Expired token is rejected with 401", 401), ("Missing credentials return 403", 403),
                     ("Unauthorized request is denied", 401), ("Unauthorized request is denied", 403)]
STILL_PASS = [("Fetch user number one", 200), ("Negative numeric ID", 404),
              ("Missing required query parameter postId", 400), ("Request without the Accept header", 200),
              ("Harmless extra query parameter", 200), ("Empty name string", 400),
              ("Server returns 404 for unknown user", 404), ("Health check endpoint is up", 200)]


def test_security_claims_on_any_status():
    tally = Tally("security claims")
    for title, code in itertools.product(SECURITY_CLAIM_TITLES, (200, 201, 400, 404, 422)):
        # A status code can't prove what the reply leaves out: never PASSED.
        tally.rules += 1
        result = _run_reply_card(title, code, expects=code)
        tally.bad(f"{title} [{code}]", OUTCOME[result["outcome"]], "status only")
        details = " ".join(a.get("detail", "") for a in result["assertion_results"])
        if SECURITY_STATUS_ONLY_REASON not in details:
            tally.wrong["P2"].append(f"{title} [{code}] (no security reason)")
        # A wrong status still fails.
        tally.rules += 1
        got = OUTCOME[_run_reply_card(title, 500, expects=code)["outcome"]]
        tally.counts[got] += 1
        if got != "FAIL":
            tally.wrong["P2"].append(f"{title} [{code}, got 500] ({got})")
    for title, code in REFUSED_WITH_CODE + STILL_PASS:
        # Refused access on its 401/403, and ordinary titles: the status is the test.
        tally.rules += 1
        result = _run_reply_card(title, code, expects=code)
        got = OUTCOME[result["outcome"]]
        tally.counts[got] += 1
        if got != "PASS":
            tally.wrong["P1"].append(f"{title} [{code}] ({got})")
        _check_label(tally, title, result, judged_line=False)
    tally.finish()


# --- 17. loose absence names (round 12) -------------------------------------------------------------

SENSITIVE_NAMES = [["password"], ["api", "key"], ["access", "token"], ["secret"], ["ssn"],
                   ["card", "number"], ["date", "of", "birth"], ["salary"], ["auth", "token"],
                   ["private", "key"]]
ABSENCE_RULE_FORMS = ["Must not expose a '{f}' field", "Response must not contain '{f}'",
                      "'{f}' must never be returned", "{f}_not_present",
                      "Response should not include field '{f}'", "No '{f}' field in the response"]


def _name_variants(words):
    camel = words[0] + "".join(w.title() for w in words[1:])
    return {"_".join(words), "_".join(words).upper(), camel, camel[0].upper() + camel[1:],
            "-".join(words), "-".join(words).upper(), " ".join(words), "".join(words),
            "".join(words).upper(), "_".join(w.title() for w in words)}


def test_loose_absence_names():
    tally = Tally("loose absence names")
    for words in SENSITIVE_NAMES:
        variants = sorted(_name_variants(words))
        rule_names = [v for v in variants if " " not in v and "-" not in v]
        for named, present, form in itertools.product(rule_names, variants, ABSENCE_RULE_FORMS):
            rule = form.format(f=named)
            if form == "{f}_not_present" and "_" in named and named.lower() != named:
                continue
            for body in ({"id": 1, present: "x"}, {"id": 1, "user": {present: "x"}},
                         {"data": [{"id": 1}, {"id": 2, present: "x"}]}):
                tally.rules += 1
                tally.bad(rule, verdict(rule, body), f"'{present}' present")
            # A longer name that holds it as a word part: never PASSED.
            for longer in ("user" + present[0].upper() + present[1:], f"{present}_hash"):
                tally.rules += 1
                tally.bad(rule, verdict(rule, {"id": 1, longer: "x"}), f"'{longer}' present")
            tally.rules += 1
            tally.good(rule, verdict(rule, {"id": 1, "name": "a"}))
    tally.finish()


# --- 18. "headers" in the body and in the HTTP reply (round 12) -------------------------------------

HEADERS_BODY = {"args": {}, "headers": {"Host": "httpbin.org", "Accept": "*/*"},
                "origin": "1.2.3.4", "url": "https://httpbin.org/get"}
HEADERS_HTTP = {"Content-Type": "application/json", "Server": "gunicorn", "Accept": "*/*"}
# (rule, reading): the 6 Chrome rows first.
HEADERS_RULES = [
    ("headers must contain 'Host'", "both"), ("headers object must contain 'Host'", "body"),
    ("headers must contain a 'Content-Type' key", "body"),
    ("headers must contain 'Content-Type'", "both"), ("headers field must include 'Accept'", "body"),
    ("headers must include 'Server'", "both"),
    ("response headers must contain 'Content-Type'", "http"), ("HTTP headers must contain 'Host'", "http"),
    ("reply headers must include 'Server'", "http"), ("headers key 'Host' must be present", "body"),
    ("headers must have 'Accept'", "both"), ("headers object must not contain 'Server'", "body"),
    ("headers must not contain 'X-Secret'", "both"),
]


def _headers_truth(rule, reading, body, http):
    name = re.search(r"'([^']+)'", rule).group(1).lower()
    in_body = any(k.lower() == name for k in (body.get("headers") or {}))
    in_http = any(k.lower() == name for k in http)
    absent = " not " in f" {rule} "
    value = {"body": in_body, "http": in_http,
             "both": in_body if in_body == in_http else None}[reading]
    if value is None:
        return None
    return (not value) if absent else value


def test_body_or_http_headers():
    tally = Tally("body or HTTP headers")
    other_body = {"headers": {"Content-Type": "application/json", "Server": "x"}, "url": "u"}
    for (rule, reading), body in itertools.product(HEADERS_RULES, (HEADERS_BODY, other_body)):
        tally.rules += 1
        got = verdict(rule, body, 200, dict(HEADERS_HTTP))
        truth = _headers_truth(rule, reading, body, HEADERS_HTTP)
        if truth is None:
            tally.counts[got] += 1
            if got != "NV":
                tally.wrong["P1" if got == "FAIL" else "P2"].append(f"{rule} (they differ, got {got})")
        elif truth:
            tally.good(rule, got)
        else:
            tally.bad(rule, got, "header check")
    tally.finish()


# --- 19. a write method needs one confirm (round 12) ------------------------------------------------

@pytest.fixture()
def write_client(tmp_path, monkeypatch):
    import ipaddress
    from fastapi.testclient import TestClient
    from core import url_guard
    from web.app import app
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "fuzz.db"))
    real_resolve = url_guard._resolve_all_ips

    def _resolve(host, port):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return ["93.184.216.34"]
        return real_resolve(host, port)
    monkeypatch.setattr("core.url_guard._resolve_all_ips", _resolve)
    app.state.limiter._limiter.storage.reset()
    with TestClient(app) as c:
        yield c
    app.state.limiter._limiter.storage.reset()


def test_write_methods_need_a_confirm(write_client):
    tally = Tally("write-method confirm")
    url = "https://x.io/users/1"
    fake = {"positive_test_cases": [{"id": "TC-POS-01", "title": "Write", "description": "d",
                                     "request": {"method": None}, "expected": {"status_code": 201}}],
            "negative_test_cases": [], "edge_cases": [], "assertions": []}

    def reply():
        r = MagicMock()
        r.status_code = 201
        r.headers = {"Content-Type": "application/json"}
        r.text = "{}"
        r.json.return_value = {}
        return r

    def card(method, confirmed):
        case = {"id": "TC-1", "title": "Write", "request": {"method": method},
                "expected": {"status_code": 201}}
        return {**case, "write_confirmed": True} if confirmed else case

    def check(label, sent, confirmed):
        tally.rules += 1
        if confirmed and not sent:
            tally.wrong["P1"].append(f"{label} (confirmed, not sent)")
        elif not confirmed and sent:
            tally.wrong["P2"].append(f"{label} (sent without a confirm)")
        tally.counts["PASS" if bool(sent) == confirmed else "FAIL"] += 1

    from web.app import app
    for method, confirmed in itertools.product(("POST", "PUT", "PATCH", "DELETE"), (False, True)):
        # The rate limiter would stop the run long before the checks do.
        app.state.limiter._limiter.storage.reset()
        # 1. auto-fetch
        with patch("web.routes.generate.fetch_with_status",
                   return_value={"status": 201, "body": {}, "etag": None}) as fetch, \
                patch("web.routes.generate.generate_test_cases",
                      return_value=json.loads(json.dumps(fake))):
            write_client.post("/generate-tests", json={
                "endpoint": url, "method": method, "auto_fetch": True,
                "write_confirmed": confirmed})
        check(f"{method} auto-fetch", fetch.called, confirmed)
        # 2. Run All / the single Run button
        for route, payload in (("/api/execute-single", {"test_case": card(method, confirmed)}),
                               ("/api/execute-tests", {"test_cases": [card(method, confirmed)]})):
            with patch.object(test_executor, "safe_request", return_value=reply()) as sent:
                write_client.post(route, json={"endpoint": url, "method": method, **payload})
            check(f"{method} {route}", sent.called, confirmed)
        # 3. History → Rerun
        with patch("web.routes.generate.generate_test_cases",
                   return_value=json.loads(json.dumps(fake))):
            sid = write_client.post("/generate-tests", json={
                "endpoint": url, "method": method}).json()["_session_id"]
        for answer in ((None, "false") if not confirmed else ("true",)):
            query = f"?write_confirmed={answer}" if answer else ""
            with patch.object(test_executor, "safe_request", return_value=reply()) as sent:
                write_client.post(f"/api/history/sessions/{sid}/rerun{query}")
            check(f"{method} rerun {answer}", sent.called, confirmed)
    tally.finish()

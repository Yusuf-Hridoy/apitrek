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
    # Round 10.2: a reply-subject card can't PASS on its status alone.
    for title in STATUS_ONLY_REPLY:
        tally.rules += 1
        result = _run_reply_card(title, 200)
        tally.counts[OUTCOME[result["outcome"]]] += 1
        details = " ".join(a.get("detail", "") for a in result["assertion_results"])
        if result["outcome"] != "needs_review" or STATUS_ONLY_REPLY_REASON not in details:
            tally.wrong["P2"].append(f"{title} (status only: {result['outcome']})")
        for rule, outcome in (("'id' equals 1", "passed"), ("'id' equals 2", "failed"),
                              ("'email' must be a valid string", "needs_review")):
            tally.rules += 1
            result = _run_reply_card(title, 200, rule)
            tally.counts[OUTCOME[result["outcome"]]] += 1
            if result["outcome"] != outcome:
                tally.wrong["P2" if result["outcome"] == "passed" else "P1"].append(
                    f"{title} + {rule} ({result['outcome']}, should be {outcome})")
        tally.rules += 1
        result = _run_reply_card(title, 500)
        tally.counts[OUTCOME[result["outcome"]]] += 1
        if result["outcome"] != "failed":
            tally.wrong["P2"].append(f"{title} (status 500: {result['outcome']})")
    for title, expects in (("Server returns 404 for unknown user", 404),
                           ("Retrieve existing user with ID 1", 200), ("Request page 2", 200)):
        tally.rules += 1
        result = _run_reply_card(title, expects, expects=expects)
        tally.counts[OUTCOME[result["outcome"]]] += 1
        if result["outcome"] != "passed":
            tally.wrong["P1"].append(f"{title} (should run: {result['outcome']})")
    tally.finish()


STATUS_ONLY_REPLY_REASON = (
    "This test is about what the server sends back, but only the status could be checked. "
    "Check the reply yourself, or use a mock server for an unusual reply.")
STATUS_ONLY_REPLY = [
    "Backend leaks a stack trace in the body",
    "Service hands back an array where an object is expected",
    "Upstream yields a body with mixed encodings",
    "Payload includes keys in snake_case and camelCase at once",
    "Response includes all expected fields", "Server returns 200 with user details",
    # Round 10.2: ten more.
    "Server answers with a list of users", "API delivers the user profile",
    "Backend sends the account summary", "Gateway forwards the user record",
    "Upstream provides the order history", "Service hands back the cart contents",
    "Reply carries the session details", "Payload holds the user's settings",
    "JSON lists every enabled feature", "Response shows the user's latest posts",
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
    "for HEAD requests", "for an OPTIONS preflight", "for an existing user",
    "for scenario: Delete a user", "when the token is expired",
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

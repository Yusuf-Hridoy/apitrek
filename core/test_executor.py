"""
Live test execution engine.

Executes generated test cases against the real API. Each case describes its
own request (endpoint, method, headers, body) — the runner sends exactly that,
the same request the pytest/Postman exports would send. Only a case with no
request at all gets a generic per-category fallback mutation, and the notes
say so. Responses are validated against expected status codes (which may be a
list) and validation rules.

Honesty: notes about what was sent are info, never checks; a rule the runner
cannot verify mechanically is not a pass; and a request the HTTP client or the
SSRF guard refused is "not run", not a failure of the API.
"""
import copy
import json
import re
import time
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, unquote, urlsplit
from typing import Any, Dict, List, Optional, Tuple

import requests

from core.assertion_rules import (
    RANGE_REVERSED_REASON,
    each_item_value,
    EACH_CHECKED,
    TYPE_UNCHECKED,
    rule_checks_type,
    bare_path_reason,
    each_named_field,
    HEADERS_AMBIGUOUS_REASON,
    body_headers_field,
    header_like_body_field,
    headers_reading,
    header_value_matches,
    header_value_rule,
    is_numeric_string,
    path_only_rule,
    rule_wants_numeric_string,
    split_when_present,
    when_present_reason,
    late_condition_reason,
    REQUEST_URL_REASON,
    _conditional_reason,
    each_type_pairs,
    request_url_rule,
    urls_match,
    BAD_INPUT_ON_CARD_REASON,
    SCHEMA_REASON,
    SCHEMA_WORDS,
    _EACH_RE,
    bad_input_reason,
    content_type_matches,
    content_type_rule,
    each_item_field,
    failure_scenario_reason,
    has_control_char,
    json_shape_rule,
    keys_rule,
    leftover_text,
    queried_value_field,
    KEY_SET_CONTRADICTS_REASON,
    key_set_rule,
    LOAD_TEST_REASON,
    status_not_sent_reason,
    without_normal_run_clause,
    status_scope_reason,
    without_scenario_label,
    normalize_rule,
    partly_checked_reason,
    quoted_tokens,
    rule_forbids_control_chars,
    AMBIGUOUS_COMPOUND_REASON,
    NOTHING_TO_CHECK_REASON,
    borrowed_value_reason,
    case_has_nothing_to_check,
    EMPTY_LIST_REASON,
    NO_LIST_REASON,
    REQUEST_VALUE_REASON,
    ERROR_CODE_ON_CARD_REASON,
    MULTI_CASE_STATUS_REASON,
    BOTH_STATUS_CODES_REASON,
    asks_for_two_codes,
    codes_text,
    condition_skip_reason,
    body_text_rule,
    contains_rule,
    count_matches,
    count_rule,
    each_list_name,
    find_child_loose,
    find_key_loose,
    find_key_path,
    loose_absence_result,
    format_rule,
    inline_condition_reason,
    is_empty_value,
    is_error_code,
    negated_status_codes,
    number_matches,
    number_rule,
    split_rule,
    status_matches,
    request_condition,
    request_condition_reason,
    request_value,
    request_value_reference,
    resolve_field_path,
    rule_applies_to_each_item,
    rule_checks_value,
    rule_field_and_value,
    rule_implies_absence,
    rule_negates_field_value,
    rule_requires_non_empty,
    status_code_rule,
    status_condition,
    status_matches_condition,
    typed_value_word,
    unquoted_named_target,
    unwrap_field_path,
    values_equal,
)
from core.auth_check import _normalize_expected_status, is_auth_test
from core.database import _SENSITIVE_HEADER_HINTS, _is_sensitive_body_key
from core.url_guard import safe_request, BlockedURLError

REQUEST_TIMEOUT_SECONDS = 15
RESPONSE_PREVIEW_LENGTH = 500

_TYPE_WORDS = {
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "array": list,
    "object": dict,
}

# The HTTP client refused to send the request at all (bad header, bad URL) —
# the API was never tested, so this is "not run", never a failure.
_CLIENT_REFUSAL_ERRORS = (
    requests.exceptions.InvalidHeader,
    requests.exceptions.InvalidURL,
    requests.exceptions.MissingSchema,
    requests.exceptions.InvalidSchema,
)


# A test card that needs a burst of requests or a slow reply can't be judged
# on the one request Apitrek sends.
_LOAD_ONLY_CODES = {408, 429, 502, 503, 504}
_LOAD_WORDS_RE = re.compile(
    r"\bburst|\brate[ -]?limit|\bthrottl|\bconcurren|\bparallel\b|\bflood|\bload\b|"
    r"\btime[ -]?outs?\b|\bslow|\bretry[ -]after\b|\bbackoff\b|\bgateway\b",
    re.IGNORECASE,
)


# Words that mean many requests or a slow reply whatever the expected codes
# ("Concurrent duplicate GET requests" expecting 200, "Burst" expecting 200
# or 429).
_ALWAYS_LOAD_WORDS_RE = re.compile(
    r"\bconcurren|\bparallel\b|\bthreads?\b|\bsimultaneous|\bduplicate\s+(?:\w+\s+)?requests?\b|"
    r"\bburst|\bflood|\brate[ -]?limit|\btime[ -]?outs?\b|\bretry|\bretries\b|\bbackoff\b|"
    # Round 12: a slow reply ("Slow response", "Response over 5 seconds").
    r"\bslow\w*|\bover\s+\d+(?:\.\d+)?\s*(?:s|secs?|seconds?|ms|milliseconds?|minutes?)\b",
    re.IGNORECASE,
)


def _needs_load_tool(test_case: Dict[str, Any], expected_codes: List[int]) -> bool:
    """True for a test card about a burst, concurrency, a rate limit, a
    timeout or a retry (any expected codes), or one that expects only
    408/429/502/503/504 and talks about load."""
    if test_case.get("rule"):
        return False
    text = _card_text(test_case)
    if _ALWAYS_LOAD_WORDS_RE.search(text):
        return True
    if not expected_codes or not set(expected_codes) <= _LOAD_ONLY_CODES:
        return False
    if set(expected_codes) <= {502, 503}:
        # "Bad gateway": not a timeout; a 5xx-only card needs a mock server
        # (expects_only_5xx).
        return False
    return bool(_LOAD_WORDS_RE.search(text))


# A card about a server that misbehaves (broken JSON, an upstream failure)
# can't be reproduced by one normal request.
# Words that really mean "the server must break". "Server returns 404" and
# "mock data" are ordinary titles.
_MISBEHAVE_WORDS_RE = re.compile(
    r"\b(?:malformed|invalid|corrupted|truncated|partial)\s+(?:json\s+)?response|"
    r"\bupstream\s+failure|\bdependency\s+down|\bserver\s+error\s+simulation|"
    r"\bmock(?:ed)?\s+server|\bmocked\s+response|\bsimulated\s+5(?:xx|\d\d)\b|"
    r"\bforce[sd]?\s+(?:an?\s+)?(?:\w+\s+){0,2}?(?:5xx|5\d\d)\b|"
    # Round 9: a reply the server must be made to send.
    r"\bresponse\s+(?:with\s+|is\s+)?missing\b|\bschema\s+(?:breakage|change)\b|"
    r"\bjson\s+corrupted\b|\bcorrupted\s+json\b|\btrailing\s+comma\b|"
    r"\btest(?:ing)?\s+hook\b|\btest\s+proxy\b|\b(?:through|via)\s+a\s+(?:test\s+)?proxy\b|"
    r"\bforce\s+the\s+server\b|\bomit(?:s|ted)?\s+the\s+['\"][^'\"]+['\"]\s+(?:field|property)\b|"
    r"\bsimulat(?:e|es|ed|ing)\b(?:\W+\w+){0,3}?\W+(?:server|outage|failure|5\d\d|error)\b",
    re.IGNORECASE,
)
# Round 10: a reply of the wrong shape ("Response with unexpected extra
# field", "Response is HTML instead of JSON"). Counted only when the card is
# about the reply (_ABOUT_REPLY_RE): "Request with extra query parameter" runs.
_REPLY_SHAPE_RE = re.compile(
    r"\b(?:unexpected|unknown|extra|additional)\s+(?:\w+\s+)?(?:fields?|propert(?:y|ies)|keys?)\b|"
    r"\b(?:wrong|incorrect|invalid|mismatched)\s+(?:data\s+)?types?\b|"
    r"\b(?:html|xml|plain\s+text|text)\s+instead\s+of\s+json\b|\bnon-?json\b|"
    r"\bempty\s+(?:response\s+)?body\b|\bempty\s+(?:response|reply)\b|\bbody\s+is\s+empty\b|"
    r"\bnull\s+values?\b|\btruncated\b|\bpartial\s+(?:response|reply|payload)\b",
    re.IGNORECASE,
)
_ABOUT_REPLY_RE = re.compile(
    r"\b(?:response|reply|replies)\b|\bserver\s+(?:returns|sends|responds|replies)\b|"
    r"\bfrom\s+(?:the\s+)?server\b|\breturned\s+(?:payload|body)\b",
    re.IGNORECASE,
)
# Round 10.1: a title whose subject is the reply and which says the reply is
# abnormal ("Server sends duplicate keys in JSON", "Body comes back empty
# with 200") — found from the title's shape, not only from a word list.
_REPLY_SUBJECT_RE = re.compile(
    r"^\W*(?:the\s+)?(?:api|server|backend|gateway|upstream|service|response|reply|body|payload|json)\b"
    r"(?!\s+(?:status|time|code|headers?|latency)\b)",
    re.IGNORECASE,
)
# "Body …", "Payload …", "JSON …" can be the request's body too: they count
# only with a word that says the reply came back with it.
_BODY_SUBJECT_RE = re.compile(r"^\W*(?:the\s+)?(?:body|payload|json)\b", re.IGNORECASE)
_CAME_BACK_RE = re.compile(
    r"\b(?:comes?\s+back|came\s+back|returned|contains?|has|have|includes?|from\s+the\s+server)\b",
    re.IGNORECASE,
)
_ABNORMAL_REPLY_RE = re.compile(
    r"\b(?:extra|unexpected|unknown|undocumented|additional|missing|without|lacks?|omit\w*|"
    r"wrong|incorrect|invalid|instead\s+of|truncat\w*|partial|corrupt\w*|malformed|broken|"
    r"empty|null|nan|duplicate\w*|plain[-\s]text|html|xml|error\s+page|garbage|inconsistent|"
    r"mismatch\w*|schema\s+(?:change|breakage))\b",
    re.IGNORECASE,
)
# "Server returns 404 for unknown user": the abnormal part is only a status.
_VERB_CODE_RE = re.compile(
    r"\b(?:returns?|responds?(?:\s+with)?|sends?|gives?|yields?)\s+(?:an?\s+|http\s+)?[1-5]\d\d\b",
    re.IGNORECASE,
)
# About the request: its parts, the login it sends, the server rejecting or
# handling it, or the abnormal word naming an input ("an error for an
# invalid id").
_ABOUT_REQUEST_RE = re.compile(
    r"\b(?:query\s+(?:param\w*|string)|path\s+param\w*|request\s+(?:header|body|param\w*)|"
    r"parameter|header\s+value|reject\w*|refus\w*|handl\w*|validat\w*|accept\w*|called|"
    r"token|api\s+key|auth\w*|credential\w*)\b|"
    r"\b(?:for|to)\s+(?:an?\s+|the\s+)?(?:extra|unexpected|unknown|additional|missing|wrong|"
    r"incorrect|invalid|malformed|empty|null|duplicate\w*)\b",
    re.IGNORECASE,
)


def _reply_side_title(title: str) -> bool:
    """True when the title says the reply itself is abnormal."""
    title = title.strip()
    if not (_REPLY_SUBJECT_RE.search(title) and _ABNORMAL_REPLY_RE.search(title)):
        return False
    if _VERB_CODE_RE.search(title) or _ABOUT_REQUEST_RE.search(title):
        return False
    return not _BODY_SUBJECT_RE.search(title) or bool(_CAME_BACK_RE.search(title))


# Round 11: a 2xx card that PASSED on its status alone is proof only when its
# title and description don't talk about the reply's content ("Password
# returned in response", "Sensitive data exposure"). Content is read from
# data words, not from where they sit in the title. Request-side wording
# ("Harmless extra query parameter") keeps the status verdict.
STATUS_ONLY_CONTENT_REASON = (
    "This test is about what the reply contains, but only the status was checked. "
    "Check the reply yourself, or add a rule for it."
)
_REPLY_CONTENT_RE = re.compile(
    r"\b(?:fields?|propert(?:y|ies)|keys?|attributes?|values?|data|schema|null|nan|missing|"
    r"absent|extra|additional|unknown|undocumented|expos\w*|leak\w*|disclos\w*|reveal\w*|"
    r"visible|sensitive|pii|password\w*|secrets?|tokens?|credentials?|stack\s*trace|"
    r"error\s+(?:message|page|details)|body|payload|json|xml|html|encod\w*|truncat\w*|"
    r"corrupt\w*|malformed|duplicate\w*|stale|cached\s+data|order(?:ing)?\s+of|"
    r"array|object|type|format|"
    # Round 11.1: the obvious cases a status can't show.
    r"information|flags?|masked|unmasked|timezone|timestamps?|strings?|booleans?|roles?|"
    r"admin|internal|debug|hash\w*|nested|lacks|plain\s*text)\b"
    # "number one" and "page number 2" name a thing; "numbers are strings"
    # is about content.
    r"|\bnumbers?\b(?!\s+(?:\d|one|two|three|four|five|six|seven|eight|nine|ten)\b)"
    # "Record lacks a name" is about content; "Retrieve the first record"
    # names what is fetched.
    r"|\brecords?\s+(?:lacks?|has|have|contains?|includes?|is|are|shows?|holds?|misses|"
    r"missing|without)\b"
    # "without the page parameter" is about the request.
    r"|\bwithout\b(?!\s+(?:the\s+|an?\s+)?(?:[\w'-]+\s+){0,3}(?:param\w*|headers?)\b)",
    re.IGNORECASE,
)
# A security-type title can't pass on its status alone. When it also talks
# about the request, it does when it says the reply shows the secret ("Token
# sent in the header leaks into the reply"); "Send a Bearer token on a public
# endpoint" is a login check and keeps its status verdict.
_SECURITY_CONTENT_RE = re.compile(
    r"\b(?:password\w*|secrets?|tokens?|api[\s_-]*keys?|credentials?|pii|ssn|"
    r"social\s+security|card\s+numbers?|hash\w*|internal|debug|admin|roles?|masked|unmasked|"
    r"expos\w*|leak\w*|disclos\w*)\b",
    re.IGNORECASE,
)
_SHOWN_IN_REPLY_RE = re.compile(
    r"\b(?:expos\w*|leak\w*|disclos\w*|reveal\w*|visible|shows?\s+up|shown|echo\w*|returned|"
    r"appears?|plain\s*text|unmasked|not\s+masked|in\s+(?:the\s+)?(?:reply|response|body|payload))\b",
    re.IGNORECASE,
)
_ABOUT_THE_REQUEST_RE = re.compile(
    r"\b(?:query\s*(?:param\w*|string)?|path\s*(?:param\w*|segment)?|parameters?|"
    r"request\s+(?:header|body|param\w*)|in\s+the\s+request|sent|send|url|id\s+(?:as|value)|"
    r"header\s+value|user-agent|accept\s+header|content-type\s+header)\b",
    re.IGNORECASE,
)


def expected_status_codes(test_case: Dict[str, Any]) -> List[int]:
    """The card's expected status codes as integers."""
    codes = _normalize_expected_status(_get_expected_status(test_case)) or []
    return [c for c in codes if isinstance(c, int)]


def content_card_2xx(test_case: Dict[str, Any]) -> bool:
    """True for a card that expects only 2xx codes and whose title or
    description talks about the reply's content, not the request."""
    if test_case.get("rule"):
        return False
    codes = _normalize_expected_status(_get_expected_status(test_case)) or []
    if not codes or not all(isinstance(c, int) and 200 <= c < 300 for c in codes):
        return False
    text = _card_text(test_case)
    security = bool(_SECURITY_CONTENT_RE.search(text))
    if not (security or _REPLY_CONTENT_RE.search(text)):
        return False
    if not _ABOUT_THE_REQUEST_RE.search(text):
        return True
    return security and bool(_SHOWN_IN_REPLY_RE.search(text))


# Round 12: a title about sensitive data or access can't pass on its status
# alone, whatever code it expects ("Password leak on bad ID" on a 404 card).
# Words are matched by stem.
SECURITY_STATUS_ONLY_REASON = (
    "This test is about sensitive data or access, and only the status was checked. "
    "Add a rule (for example \"Must not expose a 'password' field\") or check the reply "
    "yourself."
)
_SECURITY_STEM_RE = re.compile(
    r"\b(?:passwords?|secrets?|tokens?|jwts?|api[\s_-]*keys?|apikeys?|credentials?|pii|ssns?|"
    r"social\s+security|card\s+numbers?|cvvs?|pins?|passcodes?|hash(?:es|ed)?|"
    r"salary|salaries|date\s+of\s+birth|dob|confidential|private|"
    r"internal(?!\s+(?:server\s+)?errors?)|debug\w*|admins?|roles?|permissions?|privileges?|"
    r"escalat\w*|idor|mask(?:s|ed|ing)?|unmasked|expos\w*|leak\w*|disclos\w*|reveal\w*|"
    r"stack\s*traces?|"
    # Round 12.1.
    r"otps?|one[\s-]*time|bank\w*|account\s+numbers?|ibans?|routing\s+(?:numbers?|codes?)|"
    r"tax\s+ids?|tins?|signing\s+keys?|private\s+keys?|encryption\s+keys?|biometrics?|"
    r"medical|health(?![\s-]*(?:checks?|endpoint|status|probes?|z)\b)|"
    r"auth(?:ori[sz]ation)?\s+headers?|sessions?[\s_-]*(?:ids?|cookies?|values?)|"
    r"refresh\s+tokens?|tenants?|cross[\s-]*user)\b",
    re.IGNORECASE,
)
# Round 12.1: a stem list always misses words. Almost every security title
# claims something the reply does NOT contain ("Tax ID not returned", "Users
# cannot read others' orders"), and a status code can never prove that.
NEGATIVE_CONTENT_CLAIM = re.compile(
    r"\b(?:not|never|no)\s+(?:be\s+)?(?:returned|in\s+(?:the\s+)?(?:reply|response|body|error)|"
    r"echoed|reflected|exposed|shown|sent\s+back|included|leaked|visible|logged)\b|"
    r"\b(?:kept|stays?|remains?)\s+(?:out|hidden|private|secret)\b|"
    r"\b(?:excluded|omitted|absent|hidden|redacted|protected|stripped)\b"
    r"(?!\s+(?:query|param|header\s+in\s+the\s+request))|"
    r"\bcannot\s+(?:read|see|access|view|get)\b|\bother\s+users?'?s?\b|\bothers'(?!\w)",
    re.IGNORECASE,
)
# A card that expects 401/403 and whose title says access is refused tests
# exactly that status: "Invalid token returns 401".
_ACCESS_REFUSED_RE = re.compile(
    r"\b(?:unauthori[sz]ed|unauthenticated|forbidden|denied|denies|deny|reject\w*|refus\w*|"
    r"block\w*|(?:invalid|expired|missing|bad|wrong|malformed|revoked|fake|no)\s+"
    r"(?:\w+\s+)?(?:x-)?(?:api[\s_-]*)?(?:tokens?|jwts?|logins?|credentials?|auth\w*|keys?|"
    r"sessions?|cookies?|passwords?)|without\s+(?:an?\s+|the\s+|any\s+)?(?:x-)?(?:api[\s_-]*)?"
    r"(?:auth\w*|logins?|tokens?|credentials?|keys?)|"
    # "when token is missing", "API key expired"
    r"(?:tokens?|jwts?|logins?|credentials?|keys?|sessions?|cookies?|passwords?)\s+"
    r"(?:(?:is|are|was|were)\s+)?(?:missing|invalid|expired|absent|revoked|wrong|bad|"
    r"malformed|omitted|not\s+(?:sent|given|provided|valid)))\b",
    re.IGNORECASE,
)


def security_card(test_case: Dict[str, Any]) -> bool:
    """True for a card whose title or description is about sensitive data or
    access, or claims something the reply does not contain, unless it expects only 401/403 and its title is about access
    being refused."""
    if test_case.get("rule"):
        return False
    text = _card_text(test_case)
    if not (_SECURITY_STEM_RE.search(text) or NEGATIVE_CONTENT_CLAIM.search(text)):
        return False
    codes = expected_status_codes(test_case)
    title = normalize_card_text(test_case.get("title") or test_case.get("description") or "")
    if codes and set(codes) <= {401, 403} and _ACCESS_REFUSED_RE.search(title):
        return False
    return True


def status_only_reason(test_case: Dict[str, Any]) -> Optional[str]:
    """Why a card's status-only PASS proves nothing it is about, or None."""
    if security_card(test_case):
        return SECURITY_STATUS_ONLY_REASON
    if content_card_2xx(test_case):
        return STATUS_ONLY_CONTENT_REASON
    return None


# Round 11.1: a PASS with nothing judged but the status code says so, on the
# card and in History (the note ends the status line, which is stored).
STATUS_ONLY_NOTE = "Only the status code was checked. Nothing in the reply body was checked."


def status_only_rule(rule: Any) -> bool:
    """True when every part of the rule is a status check ("status code is
    200", "status code is not 500"), read as the checker splits it."""
    text = normalize_rule(rule)
    found = status_condition(text)
    if found is not None:
        text = found["rest"]
    parts = split_rule(text)
    if not parts:
        return False
    for part in parts:
        part, _present = split_when_present(part)
        if negated_status_codes(part) is None and status_code_rule(part) is None:
            return False
    return True


_MISSING_FIELD_TITLE_RE = re.compile(r"\bmissing\s+(?:mandatory|required)\s+field\b", re.IGNORECASE)
_REPLY_TITLE_RE = re.compile(r"\b(?:response|schema)\b", re.IGNORECASE)
MISBEHAVING_SERVER_REASON = (
    "This test needs the server to misbehave (for example, send broken JSON), which one "
    "normal request can't cause. Check it with a mock server."
)
OWN_LOGIN_REASON = (
    "This test needs its own login header, and Apitrek doesn't send made-up tokens. "
    "Add a real token in Request Headers to run it."
)


_EXTRA_FIELD_WORDS_RE = re.compile(r"\b(?:extra|unexpected|unknown|undocumented|additional)\b",
                                   re.IGNORECASE)


def _needs_misbehaving_server(test_case: Dict[str, Any], expected_codes: List[int]) -> bool:
    """True for a card about broken JSON, a mocked server or an upstream
    failure: Needs review before the reply is read."""
    if test_case.get("rule"):
        return False
    text = _card_text(test_case)
    if _MISBEHAVE_WORDS_RE.search(text):
        return True
    title = str(test_case.get("title") or "")
    if (test_case.get("expected") or {}).get("validation_rules"):
        # Round 11: an extra field is a normal reply, not a broken one:
        # "Response with unexpected extra field" with a rule line of its own
        # runs, and the rule line decides (Chrome Issue 8). A broken reply
        # ("HTML instead of JSON", "wrong type") still needs a mock server.
        text = _EXTRA_FIELD_WORDS_RE.sub(" ", text)
        title = _EXTRA_FIELD_WORDS_RE.sub(" ", title)
    if _REPLY_SHAPE_RE.search(text) and _ABOUT_REPLY_RE.search(text):
        return True
    if _reply_side_title(title):
        return True
    # "Missing required field" is about the reply only when the title says
    # "response" or "schema" ("Missing required query parameter" is the request).
    return bool(_MISSING_FIELD_TITLE_RE.search(title) and _REPLY_TITLE_RE.search(title))


def expects_only_5xx(test_case: Dict[str, Any], expected_codes: Optional[List[int]] = None) -> bool:
    """True for a card that expects only 5xx codes and has no trigger word
    (those are judged before the reply). It is sent and judged on the reply:
    a 5xx reply is judged as usual, any other reply is Needs review — a
    healthy server not crashing is not a bug."""
    if expected_codes is None:
        expected_codes = _normalize_expected_status(_get_expected_status(test_case)) or []
    codes = [c for c in (expected_codes or []) if isinstance(c, int)]
    if not codes or not all(500 <= c < 600 for c in codes):
        return False
    return _scenario_reason(test_case, codes) is None


def _scenario_reason(test_case: Dict[str, Any], expected_codes: List[int]) -> Optional[str]:
    """Why a card can't be judged on one normal request, from what it says
    it tests. Burst, concurrent and timeout cards get the load-tool message
    first ("Client timeout simulation" is a timeout case)."""
    if test_case.get("rule"):
        return None
    card_text = _card_text(test_case)
    load_words = [m.group(0).lower() for m in _ALWAYS_LOAD_WORDS_RE.finditer(card_text)]
    if load_words:
        # "Retry after simulated 5xx": a retry of a forced server error needs
        # a mock server, not a load tool. Burst, concurrent and timeout
        # cards keep the load message.
        # Round 11: "retries with backoff" is still a retry.
        retry_only = all(word.startswith(("retr", "backoff")) for word in load_words)
        if retry_only and _MISBEHAVE_WORDS_RE.search(card_text):
            return MISBEHAVING_SERVER_REASON
        return LOAD_TEST_REASON
    if _needs_misbehaving_server(test_case, expected_codes):
        return MISBEHAVING_SERVER_REASON
    if _needs_load_tool(test_case, expected_codes):
        return LOAD_TEST_REASON
    return None


# "%" not followed by two hex digits.
_BROKEN_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})(.{0,2})")


def prepared_url(method: str, url: str) -> str:
    """The URL the HTTP client sends (after its own quoting), or ``url``."""
    try:
        return requests.Request(method or "GET", url).prepare().url or url
    except Exception:
        return url


_PERCENT_ESCAPE_RE = re.compile(r"%([0-9A-Fa-f]{2})")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _same_escapes(text: str) -> str:
    """Percent-escapes written one way: upper-case hex, and an escaped
    unreserved character ("%7E") written as itself."""
    def one(match):
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else "%" + match.group(1).upper()
    return _PERCENT_ESCAPE_RE.sub(one, text)


def _url_parts(url: str) -> Dict[str, Any]:
    parts = urlsplit(str(url))
    try:
        port = parts.port
    except ValueError:
        port = None
    if port == _DEFAULT_PORTS.get(parts.scheme.lower()):
        port = None
    return {
        "host": (parts.scheme.lower(), (parts.hostname or "").lower(), port),
        "path": _same_escapes(parts.path) or "/",
        "query": _same_escapes(parts.query),
        "fragment": _same_escapes(parts.fragment),
    }


# A card about the URL's own characters ("Raw space in the query", "Unencoded
# quotes"): an invalid character the client only encoded is a change that
# matters. For other cards ("SQL injection" with spaces in the path) the
# server decodes the same value it was meant to get.
_URL_CHARACTER_WORDS_RE = re.compile(
    r"\b(?:raw|un-?encoded|not\s+(?:url-|percent-)?encoded|un-?escaped|encod\w*|escap\w*|"
    r"spaces?|whitespace|quotes?|quotation|unicode|non-?ascii|emoji|accent\w*|"
    r"invalid\s+(?:url|uri|characters?)|illegal\s+characters?|malformed\s+(?:url|uri|query)|"
    r"percent|special\s+characters?)\b",
    re.IGNORECASE,
)


def client_changed_url_reason(url: str, sent_url: str, expects_success: bool = False,
                              card_text: Optional[str] = None) -> Optional[str]:
    """Why a card can't be judged when the HTTP client changed its URL
    before sending (round 11: one rule). Both URLs are normalized first
    (scheme and host case, default port, escapes of characters already
    valid in a URL); any change left — an invalid character encoded, a
    broken "%" re-quoted, "../" or "./" removed — means the API never saw
    the URL the card is about.

    A card that expects success (2xx) is about the value, not the URL's
    spelling: an invalid character the client only encoded ("q=a b" sent as
    "q=a%20b") is the value it meant, so it still runs. So does a card whose
    text (``card_text``) isn't about the URL's characters."""
    if sent_url == url:
        return None
    written, sent = _url_parts(url), _url_parts(sent_url)
    if written == sent:
        return None
    raw_written, raw_sent = urlsplit(str(url)), urlsplit(str(sent_url))
    for part in ("path", "query", "fragment", "host"):
        if written[part] != sent[part]:
            break
    if part == "host":
        before, after = raw_written.netloc, raw_sent.netloc
    else:
        before, after = getattr(raw_written, part), getattr(raw_sent, part)
    only_encoded = not _BROKEN_PERCENT_RE.search(before) and unquote(before) == unquote(after)
    if only_encoded and (expects_success or (
            card_text is not None and not _URL_CHARACTER_WORDS_RE.search(card_text))):
        return None
    return (
        f"The HTTP client changed the URL before sending (`{before}` → `{after or '/'}`), "
        "so the API never saw the URL this test is about."
    )


# The old name, kept for callers.
encoding_fixed_reason = client_changed_url_reason


# Round 12: "rate\u2011limit" (a Unicode hyphen) is "rate-limit" on a card too.
_CARD_DASHES_RE = re.compile("[\u2010-\u2015\u2212]")
_CARD_NBSP_RE = re.compile("[\u00a0\u202f\u2007]")


def normalize_card_text(text: Any) -> str:
    return _CARD_NBSP_RE.sub(" ", _CARD_DASHES_RE.sub("-", str(text)))


def _card_text(test_case: Dict[str, Any]) -> str:
    return normalize_card_text(
        f"{test_case.get('title') or ''} {test_case.get('description') or ''}")


def _expects_success(codes: Optional[List[Any]]) -> bool:
    codes = [c for c in (codes or []) if isinstance(c, int)]
    return bool(codes) and all(200 <= c < 300 for c in codes)


def card_skip_reason(
    test_case: Dict[str, Any],
    endpoint: str,
    method: str,
    sample_etag: Optional[str] = None,
) -> Optional[str]:
    """Why an exported card must be a skip: the same reasons the runner gives
    Needs review before reading any reply (load, a misbehaving server, a
    made-up login header, a made-up ETag, a "long" input that isn't). The
    export has no real login, so a card with its own credential header is
    always a skip, never a request with a placeholder token."""
    codes = _normalize_expected_status(_get_expected_status(test_case)) or []
    reason = _scenario_reason(test_case, codes)
    if reason:
        return reason
    url, req_method, req_headers, req_body, _notes, _creds = _build_request(
        test_case, endpoint, method, None, None)
    if dropped_credential_headers(test_case, req_headers):
        return OWN_LOGIN_REASON
    fixed = client_changed_url_reason(url, prepared_url(req_method, url), _expects_success(codes),
                                      _card_text(test_case))
    if fixed:
        return fixed
    return _unmet_condition_reason(test_case, codes, url, req_headers, req_body, sample_etag)


def own_credential_variation(test_case: Dict[str, Any]) -> bool:
    """A negative or edge card about the credential ("Malformed cookie") that
    isn't a login test (it doesn't expect 401/403) but carries its own
    credential header: sending the user's real one instead would judge a
    different test."""
    if test_case.get("category") not in ("negative", "edge") or _is_login_test(test_case):
        return False
    text = _card_text(test_case).lower()
    if not any(word in text for word in _LOGIN_TEST_WORDS):
        # "Null firstname" with a placeholder cookie: about the body, so the
        # user's real login is sent and the card runs.
        return False
    request = test_case.get("request")
    headers = request.get("headers") if isinstance(request, dict) else None
    return isinstance(headers, dict) and any(
        _is_sensitive_header(k) and v not in (None, "") for k, v in headers.items())


def dropped_credential_headers(test_case: Dict[str, Any], sent_headers: Dict[str, Any]) -> List[str]:
    """Credential headers the case's own request carries that weren't sent
    (a made-up token Apitrek drops)."""
    request = test_case.get("request")
    if not isinstance(request, dict):
        return []
    case_headers = request.get("headers") or {}
    if not isinstance(case_headers, dict):
        return []
    sent = {str(k).lower() for k in (sent_headers or {})}
    return [str(k) for k, v in case_headers.items()
            if v not in (None, "") and _is_sensitive_header(k) and str(k).lower() not in sent]


MADE_UP_ETAG_REASON = (
    "This test sends a made-up ETag, so a 304 was never possible. "
    "Fetch the real ETag first to check caching."
)
SHORT_LONG_INPUT_REASON = (
    "The input this test sends isn't actually long, so the limit was never reached."
)
_LONG_WORDS_RE = re.compile(r"\b(?:long|oversized|exceed\w*|too\s+large)\b", re.IGNORECASE)
_LONG_URL_CHARS = 2000
_LARGE_BODY_BYTES = 100 * 1024
# A "long" card (by its title) sends something long when one value it sends
# (a path segment, a query value, a header or body string) has 100+ characters.
_LONG_PIECE_CHARS = 100


# Round 11: a numeric-limit card ("Age exceeds 32-bit integer limit") is
# about a number, not a long input: it is sent when one integer it sends is
# over that limit.
_NUMERIC_LIMIT_RE = re.compile(
    r"\b(?:(?P<bits>32|64)[ -]?bit|int(?P<int_bits>32|64)|integer\s+(?:limit|max\w*|range)|"
    r"max(?:imum)?\s+integer|overflow\w*)\b|2\s*\^\s*(?P<power>31|63)",
    re.IGNORECASE,
)
_INTEGER_PIECE_RE = re.compile(r"^\s*[-+]?\d+\s*$")


def _numeric_limit(text: str) -> Optional[int]:
    """The integer limit a card talks about (2^31 - 1 or 2^63 - 1), or None."""
    limit = None
    for match in _NUMERIC_LIMIT_RE.finditer(text):
        bits = match.group("bits") or match.group("int_bits") or match.group("power")
        size = 2 ** 63 - 1 if bits in ("64", "63") else 2 ** 31 - 1
        limit = size if limit is None else min(limit, size)
    return limit


def _sent_pieces(url: str, headers: Dict[str, Any], body: Any) -> List[str]:
    parts = urlsplit(str(url))
    pieces = [unquote(p) for p in parts.path.split("/")]
    pieces += [v for _k, v in parse_qsl(parts.query, keep_blank_values=True)]
    pieces += [str(v) for v in (headers or {}).values()]

    def strings(value: Any):
        if isinstance(value, dict):
            for v in value.values():
                yield from strings(v)
        elif isinstance(value, list):
            for v in value:
                yield from strings(v)
        elif value is not None:
            yield str(value)
    pieces += list(strings(body))
    return pieces


def _longest_piece(url: str, headers: Dict[str, Any], body: Any) -> int:
    return max((len(p) for p in _sent_pieces(url, headers, body)), default=0)


def _sends_number_over(limit: int, url: str, headers: Dict[str, Any], body: Any) -> bool:
    return any(_INTEGER_PIECE_RE.match(p) and abs(int(p)) > limit
               for p in _sent_pieces(url, headers, body))


def _unmet_condition_reason(
    test_case: Dict[str, Any],
    expected_codes: List[int],
    url: str,
    req_headers: Dict[str, Any],
    req_body: Any,
    sample_etag: Optional[str],
) -> Optional[str]:
    """Why a test card didn't send the condition it tests, or None.

    - expecting 304 with an If-None-Match that isn't the real ETag of the
      fetched sample;
    - expecting 413/414, or titled "long"/"oversized"/"exceeding"/"too large",
      while the URL is under 2,000 characters and the body under 100 KB.
    """
    if test_case.get("rule"):
        return None
    expected_codes = expected_codes or []
    if 304 in expected_codes:
        sent = next((v for k, v in (req_headers or {}).items()
                     if str(k).lower() == "if-none-match"), None)
        if sent is not None and (not sample_etag or str(sent).strip() != str(sample_etag).strip()):
            return MADE_UP_ETAG_REASON
    title = str(test_case.get("title") or "")
    if {413, 414} & set(expected_codes) or _LONG_WORDS_RE.search(title):
        try:
            body_size = 0 if req_body is None else len(
                json.dumps(req_body, ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError):
            body_size = len(str(req_body).encode("utf-8"))
        long_piece = not {413, 414} & set(expected_codes) and \
            _longest_piece(url, req_headers, req_body) >= _LONG_PIECE_CHARS
        limit = _numeric_limit(f"{title} {test_case.get('description') or ''}")
        if limit is not None and _sends_number_over(limit, url, req_headers, req_body):
            return None
        if len(str(url)) < _LONG_URL_CHARS and body_size < _LARGE_BODY_BYTES and not long_piece:
            return SHORT_LONG_INPUT_REASON
    return None


# Round 10: the situation a Needs review card is about, in a few words, for
# its rule lines ("no 429 responses" under a burst that was never sent).
_SITUATION_WORDS = (
    (LOAD_TEST_REASON, "many requests or a slow reply"),
    (MISBEHAVING_SERVER_REASON, "a misbehaving server"),
    (MADE_UP_ETAG_REASON, "the real ETag"),
    (OWN_LOGIN_REASON, "its own login header"),
    (SHORT_LONG_INPUT_REASON, "a long input"),
)


def inner_line_reason(unjudged_reason: str) -> str:
    """Why a rule line of a card that wasn't judged isn't checked either."""
    short = next((words for reason, words in _SITUATION_WORDS if reason == unjudged_reason),
                 "the URL as written" if "HTTP client" in str(unjudged_reason) else "its scenario")
    return f"Not checked: this test's situation ({short}) didn't happen in a single normal request"


# Round 10 (safety): a card may send another method than the one the user
# chose ("DELETE to a read-only endpoint" on a GET run). A write method is
# sent only when the user chose it, or confirmed the card (write_confirmed).
WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")


class _UnchosenWriteError(Exception):
    """A card's write method the user didn't choose or confirm."""


def unchosen_write_method(sent_method: Any, chosen_method: Any,
                          test_case: Dict[str, Any]) -> Optional[str]:
    """The write method this card would send without the user's choice, or None."""
    sent = str(sent_method or "GET").upper()
    if sent in WRITE_METHODS and sent != str(chosen_method or "GET").upper() \
            and not test_case.get("write_confirmed"):
        return sent
    return None


def unchosen_write_reason(method: str) -> str:
    return f"Not sent: Apitrek doesn't send a {method} you didn't choose."


# Round 12 (safety): a write method the user DID choose is sent only after
# one confirm too. The routes ask for it (``confirm_writes``); the browser
# marks a confirmed card ``write_confirmed`` and a declined one
# ``write_declined``.
WRITE_NOT_CONFIRMED_REASON = "Not sent: a write request is sent only after you confirm it."
WRITE_DECLINED_REASON = "Not sent: you chose not to send write requests."


def unconfirmed_write_reason(sent_method: Any, test_case: Dict[str, Any]) -> Optional[str]:
    """Why a write the user chose isn't sent without a confirm, or None."""
    if str(sent_method or "GET").upper() not in WRITE_METHODS:
        return None
    if test_case.get("write_declined"):
        return WRITE_DECLINED_REASON
    if test_case.get("write_confirmed"):
        return None
    return WRITE_NOT_CONFIRMED_REASON


def card_write_method(test_case: Dict[str, Any], chosen_method: Any) -> Optional[str]:
    """The write method this card sends (chosen or not), or None. A skipped
    card sends nothing."""
    if test_case.get("skip"):
        return None
    request = test_case.get("request")
    sent = (request.get("method") if isinstance(request, dict) else None) or chosen_method
    sent = str(sent or "GET").upper()
    return sent if sent in WRITE_METHODS else None


def _get_expected_status(test_case: Dict[str, Any]) -> Any:
    """Pull the expected status code from either supported shape."""
    if test_case.get("expected_status") is not None:
        return test_case["expected_status"]
    expected = test_case.get("expected") or {}
    return expected.get("status_code")


# "positive integer" (> 0) and "non-negative integer" (>= 0).
_SIGNED_INTEGER_RE = re.compile(r"\b(non-?negative|positive)\s+integer\b")


def _type_matches(value: Any, word: str) -> bool:
    py_type = _TYPE_WORDS[word]
    # bool is a subclass of int — keep boolean/integer checks distinct
    if word in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, py_type)


def _run_assertion_rule(
    rule: str,
    response_data: Any,
    status_code: int,
    response_headers: Any = None,
    assertion_card: bool = False,
    request_url: Optional[str] = None,
    request_method: Optional[str] = None,
) -> Tuple[bool, str, bool]:
    """Check one free-text rule, then run the safety guards (G1-G3) on the
    verdict. The single entry point for the runner; the exports ask the same
    guards through ``guard_reason``. ``request_method`` is the method the run
    sent (GET when not given)."""
    args = (response_data, status_code, response_headers, assertion_card, request_url,
            request_method)
    result = _run_unguarded(rule, *args)
    reason = _guard_reason(normalize_rule(rule), result, args)
    if reason is not None:
        return False, reason, False
    return result


# --- safety guards (round 9) ----------------------------------------------------
#
# They only make a verdict more careful: PASSED or FAILED may become Needs
# review, never the other way round.
#   G1  every number and type word in a PASSED rule must matter;
#   G2  a describing word ("valid", "non-empty", "positive", "unique") in a
#       PASSED rule counts only if its check shows in the result line;
#   G3  a FAILED "field 'X' MISSING" must name a field the rule really names.

# A whole, decimal or negative number. "1.2.3", "10.0.0.1" (two or more dots)
# and "userId2" never match.
_GUARD_NUM_RE = re.compile(r"(?<![\w.\-/])(-?\d+(?:\.\d+)?)(?![\w\-/]|\.\d)")
# "RFC 5322", "ISO 8601", "UTF-8", "HTTP/2", "v1", "SHA 256": part of a name.
_GUARD_NAME_PREFIX_RE = re.compile(
    r"\b(?:rfc|iso|utf|http|v|base|sha|md|ipv|oauth|tls|ssl|h)[\s\-]*$", re.IGNORECASE)
_GUARD_EXAMPLE_RE = re.compile(r"\((?:e\.g\.?|for example|eg|such as)[^)]*\)", re.IGNORECASE)
_GUARD_TYPE_SWAP = {"integer": "string", "int": "string", "number": "string",
                    "string": "integer", "boolean": "string", "bool": "string"}
_GUARD_TYPE_RE = re.compile(r"\b(" + "|".join(_GUARD_TYPE_SWAP) + r")\b", re.IGNORECASE)
GUARD_MAX_RUNS = 8
TOO_MANY_PARTS_REASON = "Too many parts to check one by one, so this rule needs a manual look."

# G2: a describing word, and what a PASSED line shows when its check ran.
_GUARD_DESCRIBING = (
    # "valid" (not "valid request/input/token…", which describe the request)
    (re.compile(r"\bvalid\b(?!\s+(?:requests?|inputs?|tokens?|credentials?|calls?|"
                r"parameters?|params?|payloads?|users?|sessions?|ids?)\b)", re.IGNORECASE),
     re.compile(r"format OK|\bvalid\b|is a numeric|matches|URL OK|date|equals the", re.IGNORECASE)),
    (re.compile(r"\bnon-?empty\b|\bnot (?:be )?empty\b", re.IGNORECASE),
     re.compile(r"not empty|non-empty", re.IGNORECASE)),
    (re.compile(r"\bpositive\b", re.IGNORECASE), re.compile(r"positive", re.IGNORECASE)),
    (re.compile(r"\bunique\b", re.IGNORECASE), re.compile(r"unique", re.IGNORECASE)),
    # Round 10: "exactly the fields" counts only when the key-set check ran.
    (re.compile(r"\b(?:exactly|only)\s+(?:(?:the|these|following)\s+)*"
                r"(?:fields?|keys?|properties|attributes)\b|\bnothing\s+else\b|"
                r"\bno\s+other\s+(?:fields?|keys?|properties|attributes)\b", re.IGNORECASE),
     re.compile(r"\bexactly\b", re.IGNORECASE)),
)
# "valid integer": "valid" + a type is a type check.
_VALID_TYPE_RE = re.compile(r"\bvalid\s+(integer|number|string|boolean)\b", re.IGNORECASE)
_FORMAT_FIELD_WORD_RE = re.compile(
    r"\b(?:e-?mail|url|uri|website|link|homepage|date|uuid|guid)\b", re.IGNORECASE)

# G3: words that describe a field, never name one.
_GUARD_STOP = {
    "non", "valid", "required", "unique", "positive", "present", "mandatory", "optional",
    "correct", "proper", "expected", "numeric", "nonempty", "empty", "all", "each", "every",
    "any", "its", "the", "a", "an", "exactly", "only", "following", "fields", "keys",
    "properties", "value", "values", "type", "types", "string", "integer", "number",
    "boolean", "field", "item", "items", "object", "element",
}
_MISSING_FIELD_RE = re.compile(r"field '([^']+)' MISSING")
_STATUS_LINE_RE = re.compile(r"^Expected (?:anything but )?HTTP ")


def guard_mutations(rule: str):
    """(word, [changed rules]) for every number and type word G1 tests.

    Not changed: numbers that are part of a name ("RFC 5322", "UTF-8",
    "HTTP/2"), part of a word or field ("userId2", "v1.2"), or inside an
    example; and "array"/"list"/"object", which often aren't a field's type.
    """
    text = normalize_rule(rule)
    scan = _GUARD_EXAMPLE_RE.sub(lambda m: " " * len(m.group(0)), text)
    for match in _GUARD_NUM_RE.finditer(scan):
        if _GUARD_NAME_PREFIX_RE.search(scan[: match.start()]):
            continue
        word = match.group(1)
        if "." in word:
            # A decimal stays a decimal: 12.0 -> 7931.0, 0.0, 13.0.
            places = len(word.split(".")[1])
            n = float(word)
            alternatives = {f"{a:.{places}f}" for a in (n + 7919, 0, n + 1)}
            alternatives.discard(word)
        else:
            n = int(word)
            numbers = {n + 7919, 0, 2 if n == 1 else 1}
            if 100 <= n <= 599:
                numbers.add(419 if n == 418 else 418)
            numbers.discard(n)
            alternatives = {str(a) for a in numbers}
        yield word, [text[: match.start()] + a + text[match.end():]
                     for a in sorted(alternatives, key=float)]
    for match in _GUARD_TYPE_RE.finditer(scan):
        word = match.group(1)
        yield word, [text[: match.start()] + _GUARD_TYPE_SWAP[word.lower()] + text[match.end():]]


def _deep_keys(data: Any, out: Optional[set] = None) -> set:
    out = set() if out is None else out
    if isinstance(data, dict):
        for key, value in data.items():
            out.add(str(key).lower())
            _deep_keys(value, out)
    elif isinstance(data, list):
        for value in data[:20]:
            _deep_keys(value, out)
    return out


def _named_in_line(word: str, detail: str) -> bool:
    return bool(re.search(r"(?<![\w.])" + re.escape(word) + r"(?![\w.])", detail, re.IGNORECASE))


def _guard_reason(rule: str, result: Tuple[bool, str, bool], args: tuple) -> Optional[str]:
    ok, detail, verifiable = result
    if not verifiable:
        return None
    if _STATUS_LINE_RE.match(detail):
        # Round 12: "for valid integer userId" described the normal run; its
        # words were not part of the check.
        codes = (status_code_rule(rule) or {}).get("codes") or []
        rule = without_normal_run_clause(rule, codes, args[1], args[4])
    if ok:
        # G1: a number or type word that no change of it can make fail did nothing.
        pending = [(w, m) for w, m in guard_mutations(rule) if not _named_in_line(w, detail)]
        if sum(len(m) for _w, m in pending) > GUARD_MAX_RUNS:
            return TOO_MANY_PARTS_REASON
        for word, mutated in pending:
            if all(_run_unguarded(m, *args)[::2] == (True, True) for m in mutated):
                return partly_checked_reason(detail, word)
        # G2: a describing word counts only if its check shows in the line.
        if not _STATUS_LINE_RE.match(detail):
            for word_re, evidence_re in _GUARD_DESCRIBING:
                word = word_re.search(rule)
                if not word or evidence_re.search(detail):
                    continue
                valid_type = _VALID_TYPE_RE.search(rule)
                if word.group(0).lower() == "valid" and valid_type and re.search(
                        rf"type {valid_type.group(1).lower()} OK", detail) \
                        and not _FORMAT_FIELD_WORD_RE.search(rule):
                    # "valid integer" is a type check, but "'email' must be a
                    # valid string" asks for the email format, not checked.
                    continue
                return partly_checked_reason(detail, word.group(0))
        return None
    # G3: "field 'X' MISSING" for a word that describes, or that the parser
    # picked while the rule names another word the reply has.
    missing = _MISSING_FIELD_RE.search(detail)
    if not missing:
        return None
    name = missing.group(1)
    if f"'{name}'" in rule or f'"{name}"' in rule:
        return None
    key_set = key_set_rule(rule)
    if key_set and name in key_set.get("names", ()):
        # Named in the rule's own list of fields.
        return None
    leaf = name.split(".")[-1].lower()
    data = args[0]
    keys = _deep_keys(data)
    own = {part.lower() for part in name.split(".")}
    words = {w.lower() for w in re.findall(r"[A-Za-z_]\w*", rule)} - own - _GUARD_STOP
    if leaf in _GUARD_STOP or (leaf not in keys and words & keys):
        return f"\"{name}\" isn't a field in the reply, so this rule needs a manual look."
    return None


def guard_reason(rule: str, response_data: Any, status_code: int = 200, response_headers: Any = None,
                 assertion_card: bool = False, request_url: Optional[str] = None,
                 request_method: Optional[str] = None) -> Optional[str]:
    """The message a guard gives this rule on this reply, or None. The
    exports use it so they skip with the live message."""
    args = (response_data, status_code, response_headers, assertion_card, request_url,
            request_method)
    return _guard_reason(normalize_rule(rule), _run_unguarded(rule, *args), args)


def _run_unguarded(
    rule: str,
    response_data: Any,
    status_code: int,
    response_headers: Any = None,
    assertion_card: bool = False,
    request_url: Optional[str] = None,
    request_method: Optional[str] = None,
) -> Tuple[bool, str, bool]:
    """
    Evaluate one free-text validation rule as best as mechanically possible.

    When the checker isn't sure what a rule means, the answer is
    verifiable=False (Needs Review), never a pass or a fail:

    - a condition ("When 429 is returned", "When If-None-Match is supplied",
      "unless …", "only if …") the run can't confirm;
    - a rule describing several cases, or naming several fields whose checks
      can't be told apart;
    - on an assertion card (``assertion_card=True``, the plain baseline
      request), a rule that expects a 4xx/5xx status — it is about a bad
      request the run never sent.

    "must not return 500" is a negated status check. Rules with several
    checks ("…; …") are split and each part keeps its own field: pass only
    if every part passes, fail if any verifiable part fails.

    Shares its rule interpretation with the export translator
    (``core.assertion_rules``): the first dotted path (or quoted name) is the
    field or header, a quoted token after an equals-style phrase is the
    expected VALUE (never a field name), and negation means the field or
    header must be ABSENT. A ``response.``/``body.``/``json.`` wrapper is
    tried as written and then stripped, and ``headers['User-Agent']`` reads
    as a header path. A VALUE comparison ("equals 'alice'") on a field the
    response doesn't contain is verifiable=False — Needs Review, not a
    failure — while a presence rule on a missing field stays a fail. Header
    VALUES are never printed. Rules that cannot be checked mechanically
    (including one rule describing several different cases) are flagged
    verifiable=False so the UI can distinguish them from real passes — they
    never count as passed checks.
    """
    rule = normalize_rule(rule)
    conditional = False

    # "When 429 is returned, ..." only applies to that status. On any other
    # reply the rule wasn't checked (Needs Review, never a failure); on a
    # matching reply the rest of the rule is checked as usual.
    condition = status_condition(rule)
    if condition is not None:
        if not status_matches_condition(status_code, condition["codes"]):
            return False, condition_skip_reason(condition["label"], status_code), False
        rule = condition["rest"]
        conditional = True
    else:
        # "When If-None-Match is supplied, ...": a request condition this run
        # may not meet. Neither a pass nor a fail is earned (Needs Review).
        req_condition = request_condition(rule)
        if req_condition is not None:
            return False, request_condition_reason(req_condition), False

    # A condition anywhere ("unless …", "only if …", a "when …" before the
    # verdict) can't be confirmed either.
    inline = inline_condition_reason(rule)
    if inline is not None:
        return False, inline, False

    # "200 on success; 401 on auth failure" — one run can't decide it. Read
    # before the failure wording: "400 for missing postId" is a second case.
    whole_status = status_code_rule(rule)
    if asks_for_two_codes(rule):
        return False, BOTH_STATUS_CODES_REASON, False
    if whole_status is not None and whole_status["multi_case"]:
        return False, MULTI_CASE_STATUS_REASON, False

    # "schema validation fails due to missing 'email'": a failure or a
    # mocked server, not the reply this run got.
    scenario = failure_scenario_reason(rule, assertion_card)
    if scenario is not None:
        return False, scenario, False

    # "Returns an error for malformed requests" on an assertion card: the
    # plain run never sent that request.
    error_status_only = whole_status is not None and all(
        is_error_code(c) for c in whole_status["codes"])
    if assertion_card and not error_status_only:
        bad_input = bad_input_reason(rule)
        if bad_input is not None:
            return False, bad_input, False

    parts = split_rule(rule)
    if parts is None:
        return False, AMBIGUOUS_COMPOUND_REASON, False
    results = [
        _check_whole_part(part, response_data, status_code, response_headers,
                          assertion_card, conditional, request_url, request_method)
        for part in parts
    ]
    if len(results) == 1:
        return results[0]
    # The same reason twice ("Rule not mechanically verifiable · Rule not
    # mechanically verifiable") is shown once.
    detail = " · ".join(dict.fromkeys(r[1] for r in results))
    if any(not ok and verifiable for ok, _, verifiable in results):
        return False, detail, True
    if all(ok and verifiable for ok, _, verifiable in results):
        return True, detail, True
    return False, detail, False


def _check_whole_part(
    rule: str,
    response_data: Any,
    status_code: int,
    response_headers: Any,
    assertion_card: bool,
    conditional: bool,
    request_url: Optional[str] = None,
    request_method: Optional[str] = None,
) -> Tuple[bool, str, bool]:
    """Check one part, then make sure the check covered the whole part: a
    pass or fail with meaningful words left over becomes Needs review."""
    names: List[str] = []
    # "… when present": checked only when the field is there.
    rule, when_present = split_when_present(rule)
    ok, detail, verifiable = _check_rule_part(
        rule, response_data, status_code, response_headers,
        assertion_card, conditional, request_url, names, when_present,
    )
    if not verifiable:
        return ok, detail, verifiable
    # Only the words of the check that ran count as used: a status check
    # never uses the words of a field check it didn't run.
    # "Must return 429 after 100 requests": the whole condition, before the
    # left-over words are counted ("100 requests" was used by the status).
    late = late_condition_reason(rule)
    if late is not None:
        return False, late, False
    checked = "status" if detail.startswith(("Expected HTTP", "Expected anything but HTTP")) \
        else "field"
    if checked == "status":
        # "POST must return 201" on a GET run; "Must return 304 for
        # matching ETag" on the normal run.
        codes = negated_status_codes(rule) or (status_code_rule(rule) or {}).get("codes") or []
        scope = status_scope_reason(rule, names, codes, assertion_card, request_method,
                                    request_url, actual_status=status_code)
        if scope is not None:
            return False, scope, False
        rule = without_normal_run_clause(rule, codes, status_code, request_url)
    leftover = leftover_text(rule, names, checked)
    if leftover is not None:
        # "once threshold exceeded": what's left is a condition, not a
        # second check.
        condition = _LEFTOVER_CONDITION_RE.match(leftover)
        if condition:
            return False, _conditional_reason(
                condition.group("lead").lower(), condition.group("rest")), False
        return False, partly_checked_reason(detail, leftover), False
    return ok, detail, verifiable


_LEFTOVER_CONDITION_RE = re.compile(
    r"^(?P<lead>once|after|when|whenever|if|until)\s+(?P<rest>\S.*)$", re.IGNORECASE)


def _check_rule_part(
    rule: str,
    response_data: Any,
    status_code: int,
    response_headers: Any,
    assertion_card: bool,
    conditional: bool,
    request_url: Optional[str] = None,
    names: Optional[List[str]] = None,
    when_present: bool = False,
) -> Tuple[bool, str, bool]:
    """Check one part of a rule: a status expectation or one field.

    ``names`` collects the field names and values the check used, so the
    caller can tell which words of the rule were left over."""
    if names is None:
        names = []
    # "each object has string title": the words of the "each" phrase are not
    # a type to check.
    each_phrase = _EACH_RE.search(rule)
    lowered = (rule[: each_phrase.start()] + " " + rule[each_phrase.end():]).lower() \
        if each_phrase else rule.lower()

    # "must not return 500" / "must never return 5xx": passes unless that
    # status came back. Checked on assertion cards too.
    negated = negated_status_codes(rule)
    if negated is not None:
        joined = codes_text(negated)
        if status_matches(status_code, negated):
            return False, f"Expected anything but HTTP {joined}, got {status_code}", True
        return True, f"Expected anything but HTTP {joined}, got {status_code}", True

    # Status-code rules: "status code is 200", "must return HTTP 200",
    # "responds with 201". Only numbers next to a status word count.
    status_rule = status_code_rule(rule)
    if status_rule is not None:
        codes = status_rule["codes"]
        if assertion_card and all(is_error_code(c) for c in codes):
            # The baseline request is a good one; an error expectation is
            # about some bad input (or a burst) this run never sent.
            return False, status_not_sent_reason(rule, codes), False
        joined = codes_text(codes)
        return status_matches(status_code, codes), f"Expected HTTP {joined}, got {status_code}", True

    # "args.age_not_present": the whole rule is a field path.
    path_rule = path_only_rule(rule)
    if path_rule is not None:
        names.extend([path_rule["token"], path_rule["path"]])
        return _check_path_only(response_data, path_rule)

    # "'Content-Type' header matching 'application/json'": the value is compared.
    header_rule = header_value_rule(rule)
    if header_rule is not None:
        names.extend([header_rule["name"], header_rule["value"]])
        return _check_header_value(response_headers, header_rule)

    # "each item contains exactly the fields id (integer) and name": the
    # key set (no extra, none missing) and the types, on every item.
    key_set = key_set_rule(rule)
    if key_set is not None:
        if key_set.get("contradicts"):
            return False, KEY_SET_CONTRADICTS_REASON, False
        # The parser read every word of the rule.
        names.extend(re.findall(r"[A-Za-z_]\w*", rule))
        return _check_key_set(response_data, key_set)

    # "Response is a JSON array": the shape of the whole body.
    shape = json_shape_rule(rule)
    if shape is not None:
        return _check_json_shape(response_data, shape)

    # "Content-Type must be application/json": the reply header, case
    # ignored, media type only unless the rule names a charset.
    media = content_type_rule(rule)
    if media is not None:
        names.append(media)
        return _check_content_type(response_headers, media)

    # "each item contains integer postId, integer id, string name": every
    # type goes with its own field, on every item.
    pairs = each_type_pairs(rule)
    if pairs is not None:
        names.extend(p["field"] for p in pairs)
        return _check_type_pairs(response_data, rule, pairs)

    # "url field matches request URL": the URL that was really sent.
    url_field = request_url_rule(rule)
    if url_field is not None:
        names.append(url_field)
        if not request_url:
            return False, REQUEST_URL_REASON, False
        found, value = resolve_field_path(response_data, url_field)
        if not found:
            return False, f"field '{url_field}' MISSING", True
        if urls_match(value, request_url):
            return True, f"field '{url_field}' matches the request URL", True
        return False, f"field '{url_field}' doesn't match the request URL", True

    # "response.args contains only name and age", "contains the keys a, b".
    keys = keys_rule(rule)
    if keys is not None:
        names.extend([keys["field"]] + keys["names"])
        return _check_keys(response_data, keys)

    # "Response body contains the word 'error'": the whole body text is
    # searched, case-sensitively.
    body_text = body_text_rule(rule)
    if body_text is not None:
        names.append(body_text[0])
        return _check_body_text(response_data, *body_text)

    # "'items' must have at least 2 elements": the count is checked, never
    # passed on presence. "The response must have at least 1 item" counts the
    # top-level list.
    count = count_rule(rule)
    if count is not None and count["field"] is None:
        return _check_count("the response", response_data, count)

    # "'url' must contain 'Bob'": the quoted value after the verb is what the
    # field must contain, never a second field.
    contains = contains_rule(rule)
    # "'id' must be at least 1", "'price' > 0", "between 1 and 5", "positive".
    number = number_rule(rule) if count is None else None
    if count is not None:
        target, expected_value, contains_value = count["field"], None, None
    elif number is not None:
        target, expected_value, contains_value = number["field"], None, None
    elif contains is not None:
        target, contains_value = contains
        expected_value = None
    else:
        contains_value = None
        target, expected_value = rule_field_and_value(rule)
        # "objects must have postId equal to the queried value"
        target = queried_value_field(rule) or target
    if target is None and conditional:
        # "On 401, a WWW-Authenticate header must be present"
        target = unquoted_named_target(rule)
    if target is None and each_phrase:
        # "each item contains integer id", "the userId value must …"
        target = each_item_field(rule) or each_named_field(rule)
        if target is not None and expected_value is None and contains_value is None \
                and count is None and number is None:
            # "each item has postId 1"
            expected_value = each_item_value(rule)
    if target is None and "header" in lowered:
        # "Response must include an ETag header"
        target = unquoted_named_target(rule)
    if target is None:
        return False, "Rule not mechanically verifiable — manual review recommended", False
    names.extend([target, expected_value, contains_value])
    wants_absent = rule_implies_absence(rule)

    # "equal to the numeric ID supplied in the path": compare with the value
    # in the request that was really sent, or don't judge it.
    request_ref = None
    if expected_value is None and contains_value is None:
        ref = request_value_reference(rule)
        if ref is not None:
            sent = request_value(ref, unwrap_field_path(target) or target, request_url)
            if sent is None:
                return False, REQUEST_VALUE_REASON, False
            expected_value, request_ref = sent, ref["where"]

    # A type word that no type check reads stays left over (safety net).
    if not rule_checks_type(rule, expected_value, contains_value, count, number):
        names.append(TYPE_UNCHECKED)

    # "response.headers['User-Agent']" names a header inside a path.
    unwrapped = unwrap_field_path(target) or target
    segments = unwrapped.split(".")
    header_path = len(segments) > 1 and segments[0].lower() == "headers"

    # "response.schema matches expected fields": no schema was given.
    if segments[0].lower() in SCHEMA_WORDS and not resolve_field_path(response_data, target)[0]:
        return False, SCHEMA_REASON, False

    # "response.headers contain Accept header value": the header is named
    # outside the path.
    if segments == ["headers"] or (len(segments) == 1 and segments[0].lower() == "headers"):
        name = _named_header(rule, target)
        if name is not None:
            names.append(name)
            return _check_named_header(name, response_data, response_headers, wants_absent)

    def _value_repr(value: Any, redact: bool = False) -> str:
        # Compare quietly; truncate long values. A header value, and any
        # credential-shaped field, prints its type rather than its content.
        if redact or _is_sensitive_body_key(str(target).split(".")[-1]):
            return f"<{type(value).__name__}>"
        text = repr(value)
        return text if len(text) <= 80 else text[:77] + "..."

    def _check_header(name: str):
        """Check one header against the real response headers, or None when
        the response carried no readable headers."""
        try:
            header_map = {str(k).lower(): v for k, v in (response_headers or {}).items()}
        except Exception:
            return None
        present = str(name).lower() in header_map
        if wants_absent:
            if present:
                return False, f"header '{name}' present, expected absent", True
            return True, f"header '{name}' absent", True
        if not present:
            return False, f"header '{name}' MISSING", True
        detail = f"header '{name}' present"
        if number is not None:
            # "'Retry-After' header must be at least 1": compared as a number.
            # The value is never shown.
            actual = str(header_map[str(name).lower()]).strip()
            if not _NUMERIC_TEXT_RE.match(actual):
                if _looks_like_http_date(actual):
                    return False, f"header '{name}' is a date, so it wasn't compared as a number.", False
                return False, f"header '{name}' isn't a number, so it wasn't compared.", False
            expected_text = ("not " if number["negated"] else "") + number["text"]
            if number_matches(float(actual), number):
                return True, f"header '{name}' value is {expected_text}", True
            return False, f"header '{name}' value isn't {expected_text}", True
        if contains_value is not None:
            # Header values compare case-insensitively; the value is never shown.
            actual = str(header_map[str(name).lower()])
            if contains_value.lower() in actual.lower():
                return True, f"header '{name}' contains {contains_value!r}", True
            return False, f"header '{name}' doesn't contain {contains_value!r}", True
        if expected_value is not None:
            actual = header_map[str(name).lower()]
            if values_equal(actual, expected_value):
                return True, detail + ", value matches", True
            return False, (
                detail + f", value differs (expected {expected_value!r}, "
                f"got {_value_repr(actual, redact=True)})"
            ), True
        return True, detail, True

    def _check_field(found: bool, value: Any, redact: bool = False):
        if wants_absent:
            if found:
                return False, f"field '{target}' is present but must not be", True
            return True, f"field '{target}' absent", True
        if not found and count is not None:
            # A count that needs at least one item fails on a missing field.
            needs_items = count_matches(0, count) is False and not count["negated"]
            if needs_items:
                return False, f"field '{target}' MISSING", True
            return False, (
                f"field '{target}' isn't in the response, so its size can't be checked."
            ), False
        if count is not None:
            return _check_count(f"field '{target}'", value, count)
        if number is not None:
            if not found:
                return False, (
                    f"field '{target}' isn't in the response, so its value can't be checked."
                ), False
            return _check_number(f"field '{target}'", value, number,
                                 redact or _is_sensitive_body_key(str(target).split(".")[-1]))
        if not found and when_present:
            return False, when_present_reason(target), False
        if not found:
            checks_value = rule_checks_value(rule, expected_value) or contains_value is not None
            if checks_value and not rule_requires_non_empty(rule):
                # A value comparison on a field that isn't there has nothing
                # to compare — not a failure, just unverifiable (Needs
                # Review): the rule may assume a field the request never sent.
                return False, (
                    f"field '{target}' isn't in the response, so its value can't be "
                    "checked — the test may assume a field that wasn't sent"
                ), False
            return False, f"field '{target}' MISSING", True
        if contains_value is not None:
            return _check_contains(value)
        if expected_value is not None:
            # "non-empty equal to 1": for a value, present and not null.
            non_empty = rule_requires_non_empty(rule)
            if non_empty and is_empty_value(value):
                return False, f"field '{target}' is empty", True
            not_empty_note = ", not empty" if non_empty else ""
            # "integer equal to 99": the type and the value are both checked.
            typed = typed_value_word(rule)
            if typed and not _type_matches(value, typed):
                return False, (
                    f"field '{target}' expected type {typed} (got {type(value).__name__})"
                ), True
            if request_ref:
                sent_text = _value_repr(expected_value, redact)
                if values_equal(value, expected_value):
                    type_ok = f" type {typed} OK ·" if typed else ""
                    return True, (
                        f"field '{target}'{type_ok} matches the request's {request_ref} value {sent_text}"
                    ), True
                return False, (
                    f"field '{target}' is {_value_repr(value, redact)}, but the request's "
                    f"{request_ref} has {sent_text}"
                ), True
            if values_equal(value, expected_value):
                type_note = f", type {typed} OK" if typed else ""
                return True, f"field '{target}' value matches{type_note}{not_empty_note}", True
            return False, (
                f"field '{target}' value differs (expected {expected_value!r}, "
                f"got {_value_repr(value, redact)})"
            ), True
        detail = f"field '{target}' present"
        # "'email' must not be empty": "", whitespace, [], {} and null fail.
        if rule_requires_non_empty(rule):
            if is_empty_value(value):
                return False, f"field '{target}' is empty", True
            detail += ", not empty"
        # "a numeric string": text that is a number ("30"), not a number.
        if rule_wants_numeric_string(rule):
            if is_numeric_string(value):
                return True, f"field '{target}' is a numeric string", True
            return False, f"field '{target}' is not a numeric string", True
        # "without control characters": no \x00-\x1f or \x7f in the string.
        if rule_forbids_control_chars(rule) and isinstance(value, str):
            if has_control_char(value):
                return False, f"field '{target}' has a control character", True
            detail += ", no control characters"
        # "'name' must not contain spaces": a negated value rule Apitrek
        # can't check is never passed on presence alone.
        if rule_negates_field_value(rule):
            return False, (
                f"Field '{target}' is there, but what this rule rules out wasn't checked."
            ), False
        # A format rule is never passed on presence alone.
        fmt = format_rule(rule, _TYPE_WORDS)
        if fmt is not None:
            if fmt["pattern"] is None:
                return False, (
                    f"Field '{target}' is there, but its {fmt['name']} format wasn't checked."
                ), False
            if isinstance(value, str) and fmt["pattern"].match(value):
                return True, detail + f", {fmt['name']} format OK", True
            article = "an" if fmt["name"][0] in "aeiouAEIO" else "a"
            return False, detail + f", not {article} {fmt['name']}", True
        sign = _SIGNED_INTEGER_RE.search(lowered)
        if sign:
            non_negative = sign.group(1).startswith("non")
            ok = _type_matches(value, "integer") and (
                value >= 0 if non_negative else value > 0)
            wanted = "non-negative integer" if non_negative else "positive integer"
            if ok:
                return True, detail + f", {wanted} OK", True
            return False, detail + f", expected a {wanted} (got {_value_repr(value, redact)})", True
        for word in _TYPE_WORDS:
            if word in lowered:
                if _type_matches(value, word):
                    return True, detail + f", type {word} OK", True
                return False, (
                    detail + f", expected type {word} (got {type(value).__name__})"
                ), True
        return True, detail, True

    def _check_contains(value: Any):
        # String: substring. List: the item is in it. Object: the key is in it.
        if isinstance(value, str):
            ok = contains_value in value
        elif isinstance(value, list):
            ok = any(values_equal(item, contains_value)
                     for item in value if not isinstance(item, (dict, list)))
        elif isinstance(value, dict):
            ok = contains_value in value
        else:
            kind = "null" if value is None else type(value).__name__
            return False, (
                f"Field '{target}' is {kind}, so what it contains can't be checked."
            ), False
        if ok:
            return True, f"field '{target}' contains {contains_value!r}", True
        return False, f"field '{target}' doesn't contain {contains_value!r}", True

    def _check_each():
        # "each item ...": every item of the top-level list, or of the list
        # the path leads to, is checked; the first bad item is named.
        located = _find_list(response_data, target) or _find_list(response_data, unwrapped)
        list_name = each_list_name(rule)
        if located is None and list_name:
            # "each item in data has userId == 1": the list is named.
            found_list, items = resolve_field_path(response_data, list_name)
            if found_list and isinstance(items, list):
                located = items, unwrapped
        if located is None:
            return False, NO_LIST_REASON, False
        items, rest = located
        if not items:
            return False, EMPTY_LIST_REASON, False
        label = rest or "value"
        first_detail, unverified = None, None
        for i, item in enumerate(items):
            if rest:
                found, value = resolve_field_path(item, rest)
            else:
                found, value = True, item
            ok, detail, verifiable = _check_field(found, value)
            if verifiable and not ok and request_ref and found:
                return False, (
                    f"item {i}: field '{label}' is {_value_repr(value)}, {request_ref} value is "
                    f"{_value_repr(expected_value)}"
                ), True
            if verifiable and not ok:
                if found and expected_value is not None and not values_equal(value, expected_value):
                    return False, (
                        f"item {i}: {label} is {_value_repr(value)}, expected {expected_value}"
                    ), True
                return False, f"item {i}: {_item_detail(detail)}", True
            if not verifiable and unverified is None:
                unverified = f"item {i}: {detail}"
            if first_detail is None:
                first_detail = detail
        if unverified:
            return False, unverified, False
        if request_ref:
            return True, (f"all {len(items)} items: field '{label}' equals the {request_ref} "
                          f"value {_value_repr(expected_value)}"), True
        return True, f"all {len(items)} items: {first_detail}", True

    # A list reply (or a list the path crosses before its last part): a field
    # rule runs on every item, the same way the "each item" rules do — never
    # on item 0 alone.
    # "Field 'headers' is present": a body field, not the HTTP headers.
    about_headers = "header" in lowered and not header_like_body_field(rule, target, response_data)
    list_reply = (not wants_absent and not header_path and not about_headers
                  and list_route(response_data, target, unwrapped))
    if (rule_applies_to_each_item(rule) or list_reply) and not wants_absent:
        names.append(EACH_CHECKED)
        return _check_each()

    if header_path:
        # Plenty of APIs (httpbin and friends) echo the request headers in
        # the body — look there first, then at the real response headers.
        found, value = resolve_field_path(response_data, target)
        if found:
            return _check_field(True, value, redact=True)
        result = _check_header(".".join(segments[1:]))
        if result is not None:
            return result
        return _check_field(False, None, redact=True)

    # Round 12: unquoted "headers" when the body has a "headers" object too.
    if about_headers and len(segments) == 1 and expected_value is None \
            and contains_value is None and number is None and count is None:
        echoed = body_headers_field(response_data)
        reading = headers_reading(rule) if echoed is not None else None
        if reading is not None:
            field_name, fields = echoed
            in_body = any(str(k).lower() == str(target).lower() for k in fields)
            where = f"the '{field_name}' field in the body"
            if wants_absent:
                body_result = (not in_body, f"header '{target}' "
                               f"{'present in ' + where + ', expected absent' if in_body else 'absent from ' + where}")
            else:
                body_result = (in_body, f"header '{target}' "
                               f"{'present in' if in_body else 'MISSING from'} {where}")
            if reading == "body":
                return body_result[0], body_result[1], True
            http = _check_header(target)
            if http is None or http[0] != body_result[0]:
                return False, HEADERS_AMBIGUOUS_REASON, False
            state = "present in" if in_body else ("absent from" if wants_absent else "MISSING from")
            tail = ", expected absent" if wants_absent and in_body else ""
            return http[0], f"header '{target}' {state} both {where} and the reply headers{tail}", True

    # Header-targeted rules: check the response headers, not the body.
    if about_headers:
        result = _check_header(target)
        if result is not None:
            return result

    # "Must not expose a 'password' field": the key must be absent at any
    # depth, not only at the top level. The path is shown, never the value.
    # Round 12: names match loosely ("Password" is 'password').
    if wants_absent and len(segments) == 1 and "[" not in unwrapped:
        return loose_absence_result(target, unwrapped, find_key_loose(response_data, unwrapped))
    if wants_absent and "[" not in unwrapped:
        # "user.password must not be present": the last part, loosely.
        parent_path = ".".join(segments[:-1])
        found, parent = resolve_field_path(response_data, parent_path)
        if found and isinstance(parent, dict):
            return loose_absence_result(target, unwrapped,
                                        find_child_loose(parent, segments[-1]), parent_path)

    # Field rules: dotted paths resolve through nested objects/lists.
    found, value = resolve_field_path(response_data, target)
    return _check_field(found, value)


def _body_texts(data: Any) -> List[str]:
    """The body as text: the raw string, or the JSON written compact and
    spaced (the raw spacing isn't kept after parsing)."""
    if data is None:
        return [""]
    if isinstance(data, str):
        return [data]
    try:
        return [json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                json.dumps(data, ensure_ascii=False)]
    except (TypeError, ValueError):
        return [str(data)]


def _check_body_text(data: Any, text: str, negated: bool) -> Tuple[bool, str, bool]:
    present = any(text in body for body in _body_texts(data))
    if present:
        return not negated, f"response body contains {text!r}", True
    return negated, f"response body doesn't contain {text!r}", True


def _count_words(count: int, chars: bool) -> str:
    unit = "character" if chars else "item"
    return f"{count} {unit}" + ("" if count == 1 else "s")


def _check_count(label: str, value: Any, count: Dict[str, Any]) -> Tuple[bool, str, bool]:
    """"at least / at most / exactly N items (or characters)"."""
    if count["chars"] is None:
        # "<field> length must be ...": characters for a string, items for a list.
        if not isinstance(value, (str, list)):
            kind = "null" if value is None else type(value).__name__
            return False, f"{label} is {kind}, so its length can't be checked.", False
        count = dict(count, chars=isinstance(value, str))
    if count["chars"]:
        if not isinstance(value, str):
            kind = "null" if value is None else type(value).__name__
            return False, f"{label} is {kind}, so its characters can't be counted.", False
    elif not isinstance(value, list):
        kind = "null" if value is None else type(value).__name__
        return False, f"{label} is {kind}, not a list, so its items can't be counted.", False
    size = len(value)
    expected = ("not " if count["negated"] else "") + f"{count['phrase']} {count['n']}"
    has = f"{label} has {_count_words(size, count['chars'])}"
    if count_matches(size, count):
        return True, f"{has} ({expected})", True
    return False, f"{has}, expected {expected}", True


_NUMERIC_TEXT_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _looks_like_http_date(text: str) -> bool:
    try:
        return parsedate_to_datetime(text) is not None
    except (TypeError, ValueError, IndexError):
        return False


def _check_path_only(data: Any, path_rule: Dict[str, str]) -> Tuple[bool, str, bool]:
    """A rule that is only a field path: "_not_present"/"_absent" endings mean
    absent, "_present"/"_exists" present; a bare path not in the reply is
    Needs review."""
    path, mode = path_rule["path"], path_rule["mode"]
    if list_route(data, path, path) and not (mode == "absent" and "." not in path):
        # A list reply: every item, never item 0 alone.
        items, rest = _find_list(data, path)
        if not items:
            return False, EMPTY_LIST_REASON, False
        for i, item in enumerate(items):
            found = resolve_field_path(item, rest)[0] if rest else True
            if mode == "absent" and found:
                return False, f"item {i}: field '{path}' is present but must not be", True
            if mode != "absent" and not found:
                if mode == "present":
                    return False, f"item {i}: field '{path}' MISSING", True
                return False, bare_path_reason(path), False
        state = "absent" if mode == "absent" else "present"
        return True, f"all {len(items)} items: field '{path}' {state}", True
    if mode == "absent":
        # Round 12: names match loosely ("PASSWORD" is 'password').
        if "." not in path:
            hit = find_key_loose(data, path)
            if hit is not None and hit[0] == "exact":
                return False, f"field '{path}' is present at {hit[1]} but must not be", True
            return loose_absence_result(path, path, hit)
        parent_path, last = path.rsplit(".", 1)
        found, parent = resolve_field_path(data, parent_path)
        if not (found and isinstance(parent, dict)):
            if resolve_field_path(data, path)[0]:
                return False, f"field '{path}' is present at {path} but must not be", True
            return True, f"field '{path}' absent", True
        hit = find_child_loose(parent, last)
        if hit is not None and hit[0] == "exact":
            return False, f"field '{path}' is present at {path} but must not be", True
        return loose_absence_result(path, path, hit, parent_path)
    found, _value = resolve_field_path(data, path)
    if found:
        return True, f"field '{path}' present", True
    if mode == "present":
        return False, f"field '{path}' MISSING", True
    return False, bare_path_reason(path), False


def _check_header_value(response_headers: Any, rule: Dict[str, str]) -> Tuple[bool, str, bool]:
    """A header compared with a value; a credential header's value is never shown."""
    name = rule["name"]
    try:
        header_map = {str(k).lower(): v for k, v in (response_headers or {}).items()}
    except Exception:
        return False, "The reply headers couldn't be read, so the header wasn't checked.", False
    if name.lower() not in header_map:
        return False, f"header '{name}' MISSING", True
    actual = header_map[name.lower()]
    if header_value_matches(name, actual, rule):
        verb = "matches" if rule["mode"] == "contains" else "is"
        return True, f"header '{name}' {verb} {rule['value']!r}", True
    if _is_sensitive_header(name):
        return False, f"header '{name}' doesn't match {rule['value']!r}", True
    return False, f"header '{name}' is {str(actual)!r}, expected {rule['value']!r}", True


def _pair_text(pair: Dict[str, Any]) -> str:
    """"id integer", "title non-empty string", "email format OK"."""
    if pair["type"]:
        return f"{pair['field']} {'non-empty ' if pair.get('non_empty') else ''}{pair['type']}"
    name = pair["format"]["name"]
    if name.lower() == str(pair["field"]).lower():
        return f"{pair['field']} format OK"
    return f"{pair['field']} {name} format OK"


def _check_type_pairs(data: Any, rule: str, pairs: List[Dict[str, Any]]) -> Tuple[bool, str, bool]:
    located = _find_list(data, "")
    list_name = each_list_name(rule)
    if located is None and list_name:
        found_list, items = resolve_field_path(data, list_name)
        if found_list and isinstance(items, list):
            located = items, ""
    if located is None:
        return False, NO_LIST_REASON, False
    items = located[0]
    if not items:
        return False, EMPTY_LIST_REASON, False
    for i, item in enumerate(items):
        for pair in pairs:
            field = pair["field"]
            if not isinstance(item, dict) or field not in item:
                return False, f"item {i}: field '{field}' MISSING", True
            value = item[field]
            if pair.get("non_empty") and is_empty_value(value):
                return False, f"item {i}: field '{field}' is empty", True
            if pair["type"] and not _type_matches(value, pair["type"]):
                kind = "null" if value is None else type(value).__name__
                return False, f"item {i}: {field} is {kind}, expected {pair['type']}", True
            fmt = pair["format"]
            if fmt and not (isinstance(value, str) and fmt["pattern"].match(value)):
                return False, f"item {i}: {field} is not a valid {fmt['name']}", True
    listed = ", ".join(_pair_text(p) for p in pairs)
    return True, f"all {len(items)} items: {listed}", True


def _check_json_shape(data: Any, shape: str) -> Tuple[bool, str, bool]:
    want = list if shape == "array" else dict
    kind = {list: "array", dict: "object", str: "text", type(None): "empty"}.get(type(data), type(data).__name__)
    if isinstance(data, want):
        return True, f"the response is a JSON {shape}", True
    return False, f"the response is {'a JSON ' + kind if kind in ('array', 'object') else kind}, not a JSON {shape}", True


def _check_content_type(response_headers: Any, media: str) -> Tuple[bool, str, bool]:
    try:
        header_map = {str(k).lower(): v for k, v in (response_headers or {}).items()}
    except Exception:
        return False, "The reply headers couldn't be read, so Content-Type wasn't checked.", False
    if "content-type" not in header_map:
        return False, "header 'Content-Type' MISSING", True
    if content_type_matches(header_map["content-type"], media):
        return True, f"header 'Content-Type' matches {media!r}", True
    return False, f"header 'Content-Type' doesn't match {media!r}", True


def _key_set_problem(obj: Any, key_set: Dict[str, Any]) -> Optional[str]:
    """What's wrong with one object against "exactly these fields", or None."""
    names = key_set["names"]
    if not isinstance(obj, dict):
        kind = "null" if obj is None else type(obj).__name__
        return f"is {kind}, not an object"
    for name in names:
        if name not in obj:
            return f"field '{name}' MISSING"
    extra = [str(k) for k in obj if k not in names]
    if extra:
        quoted = ", ".join(f"'{k}'" for k in extra)
        noun = "field" if len(extra) == 1 else "fields"
        return f"has extra {noun} {quoted} (expected exactly: {', '.join(names)})"
    for name, kind in key_set["types"].items():
        if not _type_matches(obj[name], kind):
            got = "null" if obj[name] is None else type(obj[name]).__name__
            return f"{name} is {got}, expected {kind}"
    return None


def _check_key_set(data: Any, key_set: Dict[str, Any]) -> Tuple[bool, str, bool]:
    """"exactly / only the fields a, b (and nothing else)" on the object, or
    on every item of the list."""
    listed = "exactly " + ", ".join(key_set["names"])
    if key_set["types"]:
        listed += " · " + ", ".join(f"{n} {t}" for n, t in key_set["types"].items())
    if not key_set["each"]:
        if isinstance(data, list):
            return False, "the response is list, not an object, so its keys can't be checked.", False
        problem = _key_set_problem(data, key_set)
        if problem is None:
            return True, f"the response has {listed}", True
        if problem.startswith("is "):
            return False, f"the response {problem}, so its keys can't be checked.", False
        if problem.startswith("has "):
            return False, f"the response {problem}", True
        return False, problem, True
    located = _find_list(data, "")
    if located is None:
        return False, NO_LIST_REASON, False
    items = located[0]
    if not items:
        return False, EMPTY_LIST_REASON, False
    for i, item in enumerate(items):
        problem = _key_set_problem(item, key_set)
        if problem is not None:
            return False, f"item {i}: {problem}", True
    return True, f"all {len(items)} items: {listed}", True


def _check_keys(data: Any, keys: Dict[str, Any]) -> Tuple[bool, str, bool]:
    """"contains only a and b" (exact) or "contains the keys a, b" (all present)."""
    field = keys["field"]
    label = f"field '{field}'" if field else "the response"
    if field:
        found, value = resolve_field_path(data, field)
        if not found:
            return False, f"field '{field}' MISSING", True
    else:
        value = data
    if not isinstance(value, dict):
        kind = "null" if value is None else type(value).__name__
        return False, f"{label} is {kind}, not an object, so its keys can't be checked.", False
    wanted = keys["names"]
    missing = [k for k in wanted if k not in value]
    extra = [k for k in value if k not in wanted] if keys["exact"] else []
    problems = []
    if extra:
        problems.append(f"{label} has extra keys: {', '.join(map(str, extra))}")
    if missing:
        problems.append(f"{label} is missing keys: {', '.join(missing)}")
    if problems:
        return False, " · ".join(problems), True
    which = "exactly the keys" if keys["exact"] else "all keys"
    return True, f"{label} has {which}: {', '.join(wanted)}", True


_NAMED_HEADER_RE = re.compile(r"\b([A-Za-z][\w-]*)\s+header\b", re.IGNORECASE)


def _named_header(rule: str, target: str) -> Optional[str]:
    """The header a "response.headers contain Accept header" rule names."""
    for token in quoted_tokens(rule):
        token = token.strip()
        if token and token.lower() != str(target).lower() and re.match(r"^[A-Za-z][\w-]*$", token):
            return token
    for match in _NAMED_HEADER_RE.finditer(rule):
        if match.group(1).lower() not in ("the", "a", "an", "response", "headers", "header"):
            return match.group(1)
    return None


def _check_named_header(name: str, data: Any, response_headers: Any,
                        wants_absent: bool) -> Tuple[bool, str, bool]:
    """An echo service (httpbin) returns the request headers in the body:
    look there first, else at the reply headers. Values are never shown."""
    found, echoed = resolve_field_path(data, "headers")
    if found and isinstance(echoed, dict):
        where = "the echoed request headers in the body"
        present = any(str(k).lower() == name.lower() for k in echoed)
    else:
        where = "the reply headers"
        try:
            present = any(str(k).lower() == name.lower() for k in (response_headers or {}))
        except Exception:
            return False, "The reply headers couldn't be read.", False
    if wants_absent:
        if present:
            return False, f"header '{name}' present in {where}, expected absent", True
        return True, f"header '{name}' absent from {where}", True
    if present:
        return True, f"header '{name}' present in {where}", True
    return False, f"header '{name}' MISSING from {where}", True


def _number_text(value: Any) -> str:
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)


def _check_number(label: str, value: Any, number: Dict[str, Any],
                  redact: bool = False) -> Tuple[bool, str, bool]:
    """"at least / at most / greater than / less than / between / positive"."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        if isinstance(value, str):
            kind = "text"
        else:
            kind = "null" if value is None else type(value).__name__
        return False, f"{label} is {kind}, not a number", False
    if number.get("reversed"):
        return False, RANGE_REVERSED_REASON, False
    expected = ("not " if number["negated"] else "") + number["text"]
    shown = "<number>" if redact else _number_text(value)
    if number_matches(value, number):
        return True, f"{label} is {shown} ({expected})", True
    return False, f"{label} is {shown}, expected {expected}", True


def list_route(data: Any, target: str, unwrapped: str) -> bool:
    """True when a field rule must run on every item: the reply is a list,
    or the path crosses a list before its last part. A path that ends at a
    list ("'items' must have 2 elements") is about the list itself."""
    for path in (target, unwrapped):
        located = _find_list(data, path)
        if located is None:
            continue
        items, rest = located
        if not (isinstance(data, list) or rest):
            continue
        return not items or any(isinstance(item, dict) for item in items)
    return False


def _item_detail(detail: str) -> str:
    """"field 'email' present, not an email" reads "field 'email' is not an
    email" when it names one bad item."""
    detail = re.sub(r"^(field '[^']*') present, (not )", r"\1 is \2", detail)
    return re.sub(r"^(field '[^']*') present, ", r"\1 ", detail)


def _find_list(data: Any, path: str) -> Optional[Tuple[list, str]]:
    """(list, rest of the path) for an "each item" rule: the top-level list,
    or the first list the path leads to. None when there is no list."""
    if isinstance(data, list):
        return data, path
    segments = str(path).split(".")
    current = data
    for i, segment in enumerate(segments):
        if not isinstance(current, dict) or segment not in current:
            return None
        current = current[segment]
        if isinstance(current, list):
            return current, ".".join(segments[i + 1:])
    return None


def _is_sensitive_header(name: Any) -> bool:
    lowered = str(name).lower()
    return any(hint in lowered for hint in _SENSITIVE_HEADER_HINTS)


# Words that mark a negative/edge test as being ABOUT the login itself.
_LOGIN_TEST_WORDS = (
    "auth", "login", "logged", "token", "cookie", "session", "credential",
    "jwt", "bearer", "api key", "apikey", "unauthorized", "forbidden",
    "expired", "signature",
    # Round 12: the API-key header names, like Authorization and Cookie.
    "api-key", "api_key", "api-token", "api_token",
)


# The value every login test sends for a credential it attacks: never the
# AI's made-up value, never the user's login.
FIXED_TEST_TOKEN = "apitrek-invalid-test-token"


def _is_login_test(test_case: Dict[str, Any]) -> bool:
    """True when this case exists to test the login itself: it expects 401
    or 403 AND says in its title/description that the credential is what it
    attacks ("Expired token", "Missing session cookie"). Such a test sends
    the broken or missing credential it describes (as the fixed test value);
    every other test keeps the user's real one, and a card that carries its
    own credential otherwise is Needs review.
    """
    if not isinstance(test_case, dict):
        return False
    codes = _normalize_expected_status(_get_expected_status(test_case)) or []
    if not {401, 403} & set(codes):
        return False
    text = _card_text(test_case).lower()
    return any(word in text for word in _LOGIN_TEST_WORDS)


def export_request_headers(test_case: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The case's own request headers as an export sends them: a login
    test's credential is the fixed test value; any other made-up credential
    is left out (that card is a skip). Never the AI's value."""
    request = test_case.get("request")
    headers = request.get("headers") if isinstance(request, dict) else None
    if not isinstance(headers, dict):
        return headers
    login = _is_login_test(test_case)
    out = {}
    for key, value in headers.items():
        if _is_sensitive_header(key) and value not in (None, ""):
            if login:
                out[key] = FIXED_TEST_TOKEN
            continue
        out[key] = value
    return out


def _build_request(
    test_case: Dict[str, Any],
    endpoint: str,
    method: str,
    headers: Optional[Dict[str, Any]],
    body: Optional[Dict[str, Any]],
) -> Tuple[str, str, Dict[str, Any], Any, List[str], List[str]]:
    """
    Build the HTTP request for a test case — the same request its export
    would send. Cases carry their own ``request`` object; it wins over the
    form for the body, and case headers apply on top of the form headers.
    How credential headers are treated depends on what the test is FOR:

      - a LOGIN test (``_is_login_test``: a negative/edge case about the
        login itself) starts from the form headers MINUS the credentials and
        then applies every case header as written — a missing, expired or
        malformed credential IS the test, so sending the user's real login
        instead would make it impossible to fail. A case with no credential
        header sends none; a case header set to "" omits that header.
      - every OTHER test (all positives, assertions, and negatives/edges
        about validation rather than login) keeps the form's real credential:
        a case header that carries a credential is the AI guessing and is
        IGNORED, so a fabricated ``token=valid123`` is never sent. Any other
        case header applies on top of the form's, and "" omits it.

    A case with no ``request`` at all falls back to a generic per-category
    mutation; the returned notes say so explicitly.

    Returns (url, method, headers, body, fallback_notes, test_credentials),
    where test_credentials names the credential headers that came from the
    test case (values from the test, not the user's login) so the info line
    can say so without printing them.
    """
    tc_request = test_case.get("request")
    if not isinstance(tc_request, dict):
        tc_request = None

    if tc_request:
        url = tc_request.get("endpoint") or endpoint
        req_method = (tc_request.get("method") or method or "GET").upper()
        case_headers = tc_request.get("headers") or {}
        test_credentials: List[str] = []

        if _is_login_test(test_case):
            # The credential is what this test attacks: drop the real one and
            # send exactly what the case describes (possibly nothing).
            req_headers = {
                key: value
                for key, value in (headers or {}).items()
                if not _is_sensitive_header(key)
            }
            for key, value in case_headers.items():
                if value == "":
                    # Explicit "omit this header"
                    req_headers.pop(key, None)
                    continue
                if _is_sensitive_header(key):
                    # The fixed test value, never the AI's made-up one.
                    req_headers[key] = FIXED_TEST_TOKEN
                    test_credentials.append(str(key))
                    continue
                req_headers[key] = value
        else:
            req_headers = dict(headers or {})
            for key, value in case_headers.items():
                if _is_sensitive_header(key):
                    # The AI often writes a fabricated credential into the
                    # case. On a test that isn't about the login, the user's
                    # real credential wins; an invented one (with or without
                    # a real counterpart) is never sent.
                    continue
                if value == "":
                    # Explicit "omit this header"
                    req_headers.pop(key, None)
                else:
                    req_headers[key] = value

        if "body" in tc_request:
            # The case body wins even when it is None or {} — deliberate.
            # Deep-copy: mutating it (fallback edge cases) must never change
            # the stored test case or the form body shared across the suite.
            req_body = copy.deepcopy(tc_request["body"])
        else:
            req_body = copy.deepcopy(body)
        return url, req_method, req_headers, req_body, [], test_credentials

    # --- fallback: no scenario request in this case ---
    url = endpoint
    req_method = (method or "GET").upper()
    req_headers = dict(headers or {})
    req_body = copy.deepcopy(body)

    category = test_case.get("category", "positive")
    notes: List[str] = []

    if category == "negative":
        mutated = False
        for key in list(req_headers):
            if "authorization" in key.lower():
                req_headers[key] = "Bearer invalid-token-000"
                notes.append(f"replaced {key} with an invalid token")
                mutated = True
        if isinstance(req_body, dict) and req_body:
            removed = next(iter(req_body))
            req_body = {k: v for k, v in req_body.items() if k != removed}
            notes.append(f"removed required field '{removed}' from the body")
            mutated = True
        if not mutated:
            req_headers["Content-Type"] = "text/plain"
            notes.append("sent wrong Content-Type: text/plain")

    elif category == "edge":
        if isinstance(req_body, dict) and req_body:
            boundary_values = ["", "A" * 10000, None, "special !@#$%^&*<>'\"` chars"]
            labels = ["emptied", "set to max length (10000 chars)", "set to null",
                      "set to special characters"]
            for i, key in enumerate(list(req_body)):
                choice = i % len(boundary_values)
                req_body[key] = boundary_values[choice]
                notes.append(f"field '{key}' {labels[choice]}")
        else:
            notes.append("no request body to mutate; sent as-is")

    return url, req_method, req_headers, req_body, notes, []


def _describe_request(
    method: str,
    url: str,
    req_headers: Dict[str, Any],
    req_body: Any,
    test_credentials: Optional[List[str]] = None,
) -> str:
    """One masked info line about what was actually sent: header NAMES only
    (sensitive ones marked), never header values or body contents.

    A credential that came from the test case itself (a login test sending a
    missing, expired or malformed credential) is labelled as such, so nobody
    reads the line as "my real login was sent". The value is still never
    shown. When a login test sends no credential at all, none is listed."""
    labelled = {str(name) for name in (test_credentials or [])}
    if req_headers:
        names = []
        for key in req_headers:
            if str(key) in labelled:
                names.append(f"{key} (test value, not your login)")
            elif _is_sensitive_header(key):
                names.append(f"{key} (masked)")
            else:
                names.append(str(key))
        header_part = f"headers: {', '.join(names)}"
    else:
        header_part = "no headers"
    body_part = "no body" if req_body is None else "body sent"
    return f"{method} {url} · {header_part} · {body_part}"


def execute_test_case(
    test_case: Dict[str, Any],
    endpoint: str,
    method: str,
    headers: Optional[Dict[str, Any]] = None,
    body: Optional[Dict[str, Any]] = None,
    sample_etag: Optional[str] = None,
    confirm_writes: bool = False,
) -> Dict[str, Any]:
    """
    Execute a single test case against the live API.

    ``sample_etag`` is the ETag of the auto-fetched sample response, when it
    had one: a 304 test is judged only when it sends that real ETag.

    ``confirm_writes`` (the routes): a POST, PUT, PATCH or DELETE is sent
    only when the card is ``write_confirmed``, even when the user chose it.

    Returns a structured result dict; never raises. Each result carries an
    ``outcome`` (passed / failed / needs_review / not_run / skipped) alongside
    the boolean ``passed`` kept for compatibility.
    """
    skip = test_case.get("skip")
    if skip:
        # Never sent: a skipped case (e.g. a login test on a public endpoint)
        # would always fail, so the API is never contacted.
        reason = skip.get("reason") if isinstance(skip, dict) else str(skip)
        return {
            "test_case_id": str(test_case.get("id", "")),
            "title": test_case.get("title") or test_case.get("rule") or "Untitled",
            "passed": False,
            "outcome": "skipped",
            "expected_status": _get_expected_status(test_case),
            "actual_status": None,
            "actual_response_preview": "",
            "assertion_results": [],
            "error_message": reason or "This test was skipped.",
            "duration_ms": 0,
            "category": test_case.get("category", "positive"),
        }

    category = test_case.get("category", "positive")
    expected_status = _get_expected_status(test_case)
    expected_codes = _normalize_expected_status(expected_status)
    assertion_results: List[Dict[str, Any]] = []
    error_message: Optional[str] = None
    actual_status = 0
    preview = ""
    outcome = "failed"
    url = endpoint
    req_method = (method or "GET").upper()
    # Burst, concurrent and timeout cards get the load-tool message first
    # ("Client timeout simulation" is a timeout case).
    unjudged_reason = _scenario_reason(test_case, expected_codes)

    start = time.perf_counter()
    try:
        (url, req_method, req_headers, req_body, fallback_notes,
         test_credentials) = _build_request(
            test_case, endpoint, method, headers, body
        )
        if req_method in WRITE_METHODS and test_case.get("write_declined"):
            raise _UnchosenWriteError(WRITE_DECLINED_REASON)
        unchosen = unchosen_write_method(req_method, method, test_case)
        if unchosen:
            # Never a DELETE (or POST/PUT/PATCH) the user didn't choose.
            raise _UnchosenWriteError(unchosen_write_reason(unchosen))
        if confirm_writes:
            # Nor one the user chose but didn't confirm.
            unconfirmed = unconfirmed_write_reason(req_method, test_case)
            if unconfirmed:
                raise _UnchosenWriteError(unconfirmed)
        # The URL the HTTP client really puts on the wire (it re-quotes a
        # broken "%ZZ" as "%25ZZ"): shown as sent, and used by the rules.
        sent_url = prepared_url(req_method, url)
        assertion_results.append({
            "kind": "info",
            "assertion": "Request sent",
            "detail": _describe_request(
                req_method, sent_url, req_headers, req_body, test_credentials
            ),
        })
        if unjudged_reason is None:
            unjudged_reason = client_changed_url_reason(url, sent_url,
                                                        _expects_success(expected_codes),
                                                        _card_text(test_case))
        if unjudged_reason is None and (dropped_credential_headers(test_case, req_headers)
                                        or own_credential_variation(test_case)):
            # The test is about its own token; judging the request without
            # it would judge a different test.
            unjudged_reason = OWN_LOGIN_REASON
        if unjudged_reason is None:
            unjudged_reason = _unmet_condition_reason(
                test_case, expected_codes, url, req_headers, req_body, sample_etag)
        for note in fallback_notes:
            assertion_results.append({
                "kind": "info",
                "assertion": "Request sent",
                "detail": f"No scenario request in this case; applied a generic "
                          f"{category} change: {note}",
            })

        response = safe_request(
            req_method,
            url,
            headers=req_headers,
            json=req_body if req_body is not None and req_method != "GET" else None,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        actual_status = response.status_code
        preview = response.text[:RESPONSE_PREVIEW_LENGTH]

        try:
            response_data = response.json()
        except ValueError:
            response_data = None

        status_entry = None
        status_lines = []
        if expected_codes:
            joined = " or ".join(str(c) for c in expected_codes)
            status_entry = {
                "assertion": f"Status code is {joined}",
                "passed": actual_status in expected_codes,
                "detail": f"Expected HTTP {joined}, got {actual_status}",
            }
            assertion_results.append(status_entry)
            status_lines.append(status_entry)

        if unjudged_reason is None and not 500 <= actual_status < 600 \
                and expects_only_5xx(test_case, expected_codes):
            # Only a 5xx reply can show this; a healthy reply is no failure.
            unjudged_reason = MISBEHAVING_SERVER_REASON

        if unjudged_reason:
            # One request can't show a burst or a timeout, and a test that
            # didn't send its condition can't show its result: the reply is
            # recorded, the status isn't judged.
            judged = [e for e in assertion_results
                      if e.get("kind") != "info" and "verifiable" not in e]
            for entry in judged:
                entry["verifiable"] = False
                entry["detail"] = f"{entry['detail']} · {unjudged_reason}"
            if not judged:
                # No status to attach the reason to ("client_timeout").
                assertion_results.append({
                    "assertion": "Not judged", "passed": False,
                    "detail": unjudged_reason, "verifiable": False,
                })

        expected = test_case.get("expected") or {}
        for rule in expected.get("validation_rules") or []:
            if unjudged_reason:
                # The card's situation didn't happen, so its rules can't be
                # judged on this reply either.
                ok, detail, verifiable = False, inner_line_reason(unjudged_reason), False
            else:
                ok, detail, verifiable = _run_assertion_rule(
                    rule, response_data, actual_status, response_headers=response.headers,
                    request_url=sent_url, request_method=req_method,
                )
            assertion_results.append({
                "assertion": rule, "passed": ok, "detail": detail, "verifiable": verifiable,
            })
            if status_only_rule(rule):
                status_lines.append(assertion_results[-1])

        only_reason = status_only_reason(test_case) if unjudged_reason is None else None
        if only_reason and status_entry is not None and status_entry["passed"]:
            # Only the status was judged: a status-only PASS says nothing
            # about the reply content (round 11) or the sensitive data or
            # access (round 12) this card is about. A failed status stays
            # failed; a status rule line is still only the status.
            others = [a for a in assertion_results
                      if a.get("kind") != "info" and not any(a is line for line in status_lines)]
            statuses_passed = all(line["passed"] for line in status_lines
                                  if line.get("verifiable", True))
            if statuses_passed and all(a.get("verifiable") is False for a in others):
                for line in status_lines:
                    line["verifiable"] = False
                status_entry["detail"] = f"{status_entry['detail']} · {only_reason}"

        # Cases from the assertions list carry their own free-text rule
        if test_case.get("rule"):
            borrowed = test_case.get("uses_request_of")
            if borrowed:
                # The value comes from another test's request; the normal run
                # never sent it, so comparing would be a false FAIL.
                ok, detail, verifiable = False, borrowed_value_reason(borrowed), False
            else:
                rule = test_case["rule"]
                if test_case.get("same_request_as"):
                    # "… for scenario: <title>" of a case that sends this
                    # very request: the label names the normal run.
                    rule = without_scenario_label(rule)
                ok, detail, verifiable = _run_assertion_rule(
                    rule, response_data, actual_status,
                    response_headers=response.headers, assertion_card=True,
                    request_url=sent_url, request_method=req_method,
                )
            assertion_results.append({
                "assertion": test_case["rule"], "passed": ok, "detail": detail,
                "verifiable": verifiable,
            })
            if not borrowed and status_only_rule(rule):
                status_lines.append(assertion_results[-1])
        elif case_has_nothing_to_check(test_case):
            assertion_results.append({
                "assertion": "Nothing to check", "passed": False,
                "detail": NOTHING_TO_CHECK_REASON, "verifiable": False,
            })

    except _UnchosenWriteError as e:
        outcome = "not_run"
        error_message = str(e)
    except BlockedURLError as e:
        # The SSRF guard blocked the URL before anything was sent.
        outcome = "not_run"
        error_message = f"Not sent: the SSRF guard blocked this URL, so the API was never tested. ({e})"
    except _CLIENT_REFUSAL_ERRORS as e:
        # The HTTP client refused to send (bad header, bad URL scheme).
        outcome = "not_run"
        error_message = (
            f"Not sent: the HTTP client refused the request ({e}), "
            f"so the API was never tested."
        )
    except requests.exceptions.Timeout:
        error_message = f"Request timed out after {REQUEST_TIMEOUT_SECONDS}s"
    except requests.exceptions.RequestException as e:
        error_message = f"Request failed: {e}"
    except Exception as e:  # never crash on malformed test case data
        error_message = f"Execution error: {e}"

    duration_ms = int((time.perf_counter() - start) * 1000)

    status_only = False
    if error_message is None:
        # Info entries (what was sent) are not checks and never count.
        checks = [a for a in assertion_results if a.get("kind") != "info"]
        verifiable_checks = [a for a in checks if a.get("verifiable", True)]
        unverifiable = [a for a in checks if a.get("verifiable") is False]
        if unjudged_reason:
            # A burst/timeout test is never judged on one request, nor a test
            # that didn't send the condition it tests.
            outcome = "needs_review"
        elif any(not a["passed"] for a in verifiable_checks):
            outcome = "failed"
        elif verifiable_checks:
            outcome = "passed"
            # Nothing but the status code was judged: the PASS says so.
            status_only = all(any(a is line for line in status_lines) for a in verifiable_checks)
            if status_only:
                first = verifiable_checks[0]
                first["detail"] = f"{first['detail']} · {STATUS_ONLY_NOTE}"
        else:
            # Nothing was checkable (or nothing to check): honest
            # "needs review", never a pass.
            outcome = "needs_review"

    return {
        "test_case_id": str(test_case.get("id", "")),
        "title": test_case.get("title") or test_case.get("rule") or "Untitled",
        "passed": outcome == "passed",
        "outcome": outcome,
        "status_only": status_only,
        "expected_status": expected_status,
        "actual_status": actual_status,
        "actual_response_preview": preview,
        "assertion_results": assertion_results,
        "error_message": error_message,
        "duration_ms": duration_ms,
        "category": category,
    }


def execute_test_suite(
    test_cases: List[Dict[str, Any]],
    endpoint: str,
    method: str,
    headers: Optional[Dict[str, Any]] = None,
    body: Optional[Dict[str, Any]] = None,
    sample_etag: Optional[str] = None,
    confirm_writes: bool = False,
) -> Dict[str, Any]:
    """Execute a list of test cases sequentially.

    Returns the results plus an outcome summary. pass_rate counts only
    passed vs failed — needs_review and not_run are honest non-answers,
    not failures.
    """
    results = [
        execute_test_case(tc, endpoint, method, headers=headers, body=body,
                          sample_etag=sample_etag, confirm_writes=confirm_writes)
        for tc in test_cases
    ]
    passed = sum(1 for r in results if r["outcome"] == "passed")
    failed = sum(1 for r in results if r["outcome"] == "failed")
    needs_review = sum(1 for r in results if r["outcome"] == "needs_review")
    not_run = sum(1 for r in results if r["outcome"] == "not_run")
    skipped = sum(1 for r in results if r["outcome"] == "skipped")
    decided = passed + failed
    return {
        "results": results,
        "total": len(results),
        "passed": passed,
        "failed": failed,
        "needs_review": needs_review,
        "not_run": not_run,
        "skipped_count": skipped,
        "executed_count": len(results) - not_run - skipped,
        "duration_ms": sum(r.get("duration_ms", 0) for r in results),
        "pass_rate": f"{round(passed / decided * 100)}%" if decided else "0%",
    }

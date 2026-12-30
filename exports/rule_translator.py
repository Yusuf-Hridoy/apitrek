"""
Turn one free-text rule into export checks, the way the live checker reads it.

The live runner (``core.test_executor._run_assertion_rule``) and the exports
must agree: a rule the app can verify becomes a real check, a rule the app
calls not verifiable becomes a skip with the app's own reason. Both use the
parsers in ``core.assertion_rules``, in the same order as the runner.

``plan_rule`` reads the rule once and returns a plan (plain JSON data):

    {"skip": "<reason>"}                         nothing in it can be checked
    {"condition": {...} | None, "parts": [...]}  checks, run in order

Each part is either ``{"kind": "skip", "reason": ...}`` or one check. The
pytest exporter turns a plan into readable asserts (``pytest_lines``); the
Postman exporter runs the same plan with a small evaluator (``postman_lines``).
A part that can't be checked becomes a skip after the other parts' asserts,
so a failing part still fails first — as in the app.
"""
import json
import re
from typing import Any, Dict, List, Optional, Tuple

from core.assertion_rules import (
    HEADERS_AMBIGUOUS_REASON,
    headers_reading,
    normal_run_clause,
    without_normal_run_clause,
    each_item_value,
    RANGE_REVERSED_REASON,
    EACH_CHECKED,
    TYPE_UNCHECKED,
    rule_checks_type,
    bare_path_reason,
    each_named_field,
    header_value_rule,
    path_only_rule,
    rule_wants_numeric_string,
    split_when_present,
    when_present_reason,
    late_condition_reason,
    AMBIGUOUS_COMPOUND_REASON,
    EMPTY_LIST_REASON,
    MULTI_CASE_STATUS_REASON,
    BOTH_STATUS_CODES_REASON,
    asks_for_two_codes,
    NO_LIST_REASON,
    REQUEST_URL_REASON,
    REQUEST_VALUE_REASON,
    SCHEMA_REASON,
    SCHEMA_WORDS,
    _EACH_RE,
    _conditional_reason,
    bad_input_reason,
    body_text_rule,
    condition_skip_reason,
    contains_rule,
    content_type_rule,
    count_rule,
    each_item_field,
    each_list_name,
    each_type_pairs,
    failure_scenario_reason,
    format_rule,
    inline_condition_reason,
    is_error_code,
    json_shape_rule,
    keys_rule,
    leftover_text,
    queried_value_field,
    KEY_SET_CONTRADICTS_REASON,
    key_set_rule,
    status_not_sent_reason,
    status_scope_reason,
    negated_status_codes,
    normalize_rule,
    number_rule,
    request_condition,
    request_condition_reason,
    request_url_rule,
    request_value,
    request_value_reference,
    rule_applies_to_each_item,
    rule_checks_value,
    rule_field_and_value,
    rule_forbids_control_chars,
    rule_implies_absence,
    rule_negates_field_value,
    rule_requires_non_empty,
    split_rule,
    status_code_rule,
    status_condition,
    typed_value_word,
    unquoted_named_target,
    unwrap_field_path,
    header_like_body_field,
)
from core.test_executor import status_only_reason

NOT_VERIFIABLE_REASON = "Rule not mechanically verifiable — manual review recommended"
_TYPE_ORDER = ("string", "number", "integer", "boolean", "array", "object")
_SIGNED_INTEGER_RE = re.compile(r"\b(non-?negative|positive)\s+integer\b")
_LEFTOVER_CONDITION_RE = re.compile(
    r"^(?P<lead>once|after|when|whenever|if|until)\s+(?P<rest>\S.*)$", re.IGNORECASE)


def _skip(reason: str) -> Dict[str, Any]:
    return {"kind": "skip", "reason": reason}


def _leftover_reason(leftover: str) -> str:
    condition = _LEFTOVER_CONDITION_RE.match(leftover)
    if condition:
        return _conditional_reason(condition.group("lead").lower(), condition.group("rest"))
    return f'Not checked: "{leftover}". So this rule needs a manual look.'


def status_only_content_reason(case: Dict[str, Any], request_url: Optional[str] = None,
                               request_method: Optional[str] = None) -> Optional[str]:
    """As in the app: a card about the reply's content (expecting 2xx), or
    about sensitive data or access (any status), whose rules are all skips
    or status checks (or that has none) can't pass on its status alone, so
    the export skips it with the same reason."""
    reason = status_only_reason(case)
    if reason is None:
        return None
    expected = case.get("expected") or {}
    for rule in expected.get("validation_rules") or []:
        plan = plan_rule(rule, assertion_card=False, request_url=request_url,
                         request_method=request_method)
        if "skip" not in plan and not status_only_plan(plan):
            return None
    return reason


def status_only_plan(plan: Dict[str, Any]) -> bool:
    """A planned rule that checks nothing but the status code."""
    return "parts" in plan and all(p["kind"] == "status" for p in plan["parts"])


def status_only_case(case: Dict[str, Any], request_url: Optional[str] = None,
                     request_method: Optional[str] = None) -> bool:
    """As in the app: a card whose only checks are on the status code (its
    other rules are skips, or it has none). Its export says so."""
    expected = case.get("expected") or {}
    checked = expected.get("status_code") is not None
    for rule in expected.get("validation_rules") or []:
        plan = plan_rule(rule, assertion_card=False, request_url=request_url,
                         request_method=request_method)
        if "skip" in plan:
            continue
        if not status_only_plan(plan):
            return False
        checked = True
    return checked


STATUS_ONLY_PY_COMMENT = "# Only the status code is checked here."
STATUS_ONLY_SUFFIX = " (status only)"


# --- planning -------------------------------------------------------------------

def plan_rule(rule: Any, assertion_card: bool, request_url: Optional[str] = None,
              stability: Optional[dict] = None, reply: Optional[dict] = None,
              request_method: Optional[str] = None) -> Dict[str, Any]:
    """The checks a rule needs, in the live checker's reading (see module doc).

    ``stability`` (the repeat-call comparison) marks a field that was missing
    in some calls, or sits in a list that was empty in some calls, as
    optional: when it's absent the export skips instead of failing.

    ``reply`` ({"body", "status", "headers"}: the fetched sample) lets the
    safety guards run exactly as in the app; when a guard would make the
    rule Needs review, the export skips with the same message. Without a
    reply, a number or type word whose change doesn't change the checks is
    reported as not checked (the same idea, read from the plan).

    ``request_method`` is the method the test sends (GET when not given):
    a status rule for another method is skipped, as in the app."""
    plan = _plan_rule(rule, assertion_card, request_url, request_method)
    if "parts" in plan:
        reason = _guard_skip(rule, plan, assertion_card, request_url, reply, request_method)
        if reason is not None:
            return {"skip": reason}
    elif reply is not None and str(plan.get("skip", "")).startswith("Not checked: "):
        # Round 12: a partly checked rule keeps the app's "Checked: …" half.
        from core.test_executor import _run_assertion_rule
        _ok, detail, verifiable = _run_assertion_rule(
            rule, reply.get("body"), reply.get("status", 200), reply.get("headers") or {},
            assertion_card=assertion_card, request_url=request_url,
            request_method=request_method)
        if not verifiable and detail.startswith("Checked: ") and detail.endswith(plan["skip"]):
            return {"skip": detail}
    if stability and stability.get("ran") and "parts" in plan:
        for part in plan["parts"]:
            spec = part.get("spec")
            if spec and not spec.get("optional") and _is_flaky_path(spec["target"], stability):
                spec["optional"] = True
    return plan


def _guard_skip(rule: Any, plan: Dict[str, Any], assertion_card: bool,
                request_url: Optional[str], reply: Optional[dict],
                request_method: Optional[str] = None) -> Optional[str]:
    """The live safety guards' message for this rule, or None."""
    from core.test_executor import guard_mutations, guard_reason
    if reply is not None:
        return guard_reason(rule, reply.get("body"), reply.get("status", 200),
                            reply.get("headers") or {}, assertion_card, request_url,
                            request_method)
    for part in plan["parts"]:
        if part.get("unsent_reason"):
            rule = without_normal_run_clause(normalize_rule(rule), part["codes"], 200, request_url)
    for word, mutated in guard_mutations(str(rule)):
        if all(_plan_rule(m, assertion_card, request_url, request_method) == plan
               for m in mutated):
            return f'Not checked: "{word}". So this rule needs a manual look.'
    return None


def _is_flaky_path(target: str, stability: dict) -> bool:
    fields = stability.get("fields") or {}
    path = (unwrap_field_path(target) or target).split(".")
    for i in range(1, len(path) + 1):
        info = fields.get(".".join(path[:i])) or {}
        if info.get("status") == "flaky" and info.get("kind") in ("missing_sometimes", "empty_sometimes"):
            return True
    return False


STABILITY_SKIP = "This field was missing in some calls (stability check), so it isn't required."


def _plan_rule(rule: Any, assertion_card: bool, request_url: Optional[str],
               request_method: Optional[str] = None) -> Dict[str, Any]:
    text = normalize_rule(rule)
    condition = None
    found = status_condition(text)
    if found is not None:
        condition = {"codes": found["codes"], "label": found["label"]}
        text = found["rest"]
    else:
        req = request_condition(text)
        if req is not None:
            return {"skip": request_condition_reason(req)}
    inline = inline_condition_reason(text)
    if inline is not None:
        return {"skip": inline}
    whole = status_code_rule(text)
    if asks_for_two_codes(text):
        return {"skip": BOTH_STATUS_CODES_REASON}
    if whole is not None and whole["multi_case"]:
        return {"skip": MULTI_CASE_STATUS_REASON}
    scenario = failure_scenario_reason(text, assertion_card)
    if scenario is not None:
        return {"skip": scenario}
    error_only = whole is not None and all(is_error_code(c) for c in whole["codes"])
    if assertion_card and not error_only:
        reason = bad_input_reason(text)
        if reason is not None:
            return {"skip": reason}
    parts = split_rule(text)
    if parts is None:
        return {"skip": AMBIGUOUS_COMPOUND_REASON}
    planned = [_plan_part(p, assertion_card, condition is not None, request_url, request_method)
               for p in parts]
    if all(p["kind"] == "skip" for p in planned):
        return {"skip": " · ".join(dict.fromkeys(p["reason"] for p in planned))}
    return {"condition": condition, "parts": planned}


def _plan_part(rule: str, assertion_card: bool, conditional: bool,
               request_url: Optional[str], request_method: Optional[str] = None) -> Dict[str, Any]:
    names: List[Any] = []
    rule, when_present = split_when_present(rule)
    part = _plan_check(rule, assertion_card, conditional, request_url, names, when_present)
    if part["kind"] == "skip":
        return part
    late = late_condition_reason(rule)
    if late is not None:
        return _skip(late)
    checked = "status" if part["kind"] == "status" else "field"
    if checked == "status":
        scope = status_scope_reason(rule, names, part["codes"], assertion_card, request_method,
                                    request_url)
        if scope is not None and normal_run_clause(rule, part["codes"], request_url) and \
                status_scope_reason(rule, names, part["codes"], assertion_card, request_method,
                                    request_url, actual_status=200) is None:
            # Round 12: "… for an existing ID" is the normal run when it got
            # 2xx, as in the app; on any other reply it wasn't sent.
            part["unsent_reason"] = scope
            scope = None
        if scope is not None:
            return _skip(scope)
        rule = without_normal_run_clause(rule, part["codes"], 200, request_url)
    leftover = leftover_text(rule, names, checked)
    if leftover is not None and _may_run_on_items(part) \
            and leftover_text(rule, names + [EACH_CHECKED], checked) is None:
        # "All 'userId' values …": understood only when it runs on every
        # item of a list reply; on a single object it stays left over.
        part["not_list_skip"] = _leftover_reason(leftover)
        return part
    if leftover is not None:
        return _skip(_leftover_reason(leftover))
    return part


def _may_run_on_items(part: Dict[str, Any]) -> bool:
    """A plain field check runs on every item of a list reply (the live
    ``list_route``); an absence check does only for a path-only rule."""
    return part["kind"] == "field" and (part.get("path_only") or not part["spec"]["absent"])


def _bare_spec(target: str, absent: bool = False, optional: Any = None) -> Dict[str, Any]:
    """A plain presence (or absence) check on a field."""
    return {"target": target, "absent": absent, "count": None, "number": None,
            "contains": None, "expected": None, "request_ref": None, "typed": None,
            "checks_value": False, "non_empty": False, "control": False,
            "negates_value": False, "format": None, "signed": None, "type_word": None,
            "schema_word": False, "numeric_string": False, "optional": optional}


def _plan_check(rule: str, assertion_card: bool, conditional: bool,
                request_url: Optional[str], names: List[Any],
                when_present: bool = False) -> Dict[str, Any]:
    """One check, in the order of ``core.test_executor._check_rule_part``."""
    each_phrase = _EACH_RE.search(rule)
    lowered = (rule[: each_phrase.start()] + " " + rule[each_phrase.end():]).lower() \
        if each_phrase else rule.lower()

    negated = negated_status_codes(rule)
    if negated is not None:
        return {"kind": "status", "codes": negated, "negated": True}
    status = status_code_rule(rule)
    if status is not None:
        codes = status["codes"]
        if assertion_card and all(is_error_code(c) for c in codes):
            return _skip(status_not_sent_reason(rule, codes))
        return {"kind": "status", "codes": codes, "negated": False}

    path_rule = path_only_rule(rule)
    if path_rule is not None:
        names.extend([path_rule["token"], path_rule["path"]])
        path = path_rule["path"]
        if path_rule["mode"] == "absent":
            if "." not in path:
                return {"kind": "absent_deep", "key": path, "target": path}
            spec = _bare_spec(path, absent=True)
            spec["loose_parent"], spec["loose_key"] = path.rsplit(".", 1)
            return {"kind": "field", "spec": spec, "unwrapped": path, "path_only": True}
        optional = bare_path_reason(path) if path_rule["mode"] == "bare" else None
        return {"kind": "field", "spec": _bare_spec(path, optional=optional),
                "unwrapped": path, "path_only": True}
    header_rule = header_value_rule(rule)
    if header_rule is not None:
        names.extend([header_rule["name"], header_rule["value"]])
        return {"kind": "header_value", **header_rule}

    key_set = key_set_rule(rule)
    if key_set is not None:
        if key_set.get("contradicts"):
            return _skip(KEY_SET_CONTRADICTS_REASON)
        names.extend(re.findall(r"[A-Za-z_]\w*", rule))
        return {"kind": "key_set", "names": key_set["names"], "types": key_set["types"],
                "each": key_set["each"]}
    shape = json_shape_rule(rule)
    if shape is not None:
        return {"kind": "shape", "shape": shape}
    media = content_type_rule(rule)
    if media is not None:
        names.append(media)
        return {"kind": "content_type", "media": media}
    pairs = each_type_pairs(rule)
    if pairs is not None:
        names.extend(p["field"] for p in pairs)
        return {"kind": "type_pairs", "list_name": each_list_name(rule), "pairs": [
            {"field": p["field"], "type": p["type"], "non_empty": p.get("non_empty", False),
             "format": p["format"]["name"] if p["format"] else None,
             "pattern": p["format"]["pattern"].pattern if p["format"] else None}
            for p in pairs]}
    url_field = request_url_rule(rule)
    if url_field is not None:
        names.append(url_field)
        if not request_url:
            return _skip(REQUEST_URL_REASON)
        return {"kind": "request_url", "field": url_field, "url": request_url}
    keys = keys_rule(rule)
    if keys is not None:
        names.extend([keys["field"]] + keys["names"])
        return {"kind": "keys", "field": keys["field"], "names": keys["names"],
                "exact": keys["exact"]}
    body_text = body_text_rule(rule)
    if body_text is not None:
        names.append(body_text[0])
        return {"kind": "body_text", "text": body_text[0], "negated": body_text[1]}
    count = count_rule(rule)
    if count is not None and count["field"] is None:
        return {"kind": "count_top", "count": count}

    contains = contains_rule(rule)
    number = number_rule(rule) if count is None else None
    if number is not None and number.get("reversed"):
        return _skip(RANGE_REVERSED_REASON)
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
        target = unquoted_named_target(rule)
    if target is None and each_phrase:
        target = each_item_field(rule) or each_named_field(rule)
        if target is not None and expected_value is None and contains_value is None \
                and count is None and number is None:
            expected_value = each_item_value(rule)
    if target is None and "header" in lowered:
        target = unquoted_named_target(rule)
    if target is None:
        return _skip(NOT_VERIFIABLE_REASON)
    names.extend([target, expected_value, contains_value])
    wants_absent = rule_implies_absence(rule)

    request_ref = None
    if expected_value is None and contains_value is None:
        ref = request_value_reference(rule)
        if ref is not None:
            sent = request_value(ref, unwrap_field_path(target) or target, request_url)
            if sent is None:
                return _skip(REQUEST_VALUE_REASON)
            expected_value, request_ref = sent, ref["where"]
    if not rule_checks_type(rule, expected_value, contains_value, count, number):
        names.append(TYPE_UNCHECKED)

    unwrapped = unwrap_field_path(target) or target
    segments = unwrapped.split(".")
    fmt = format_rule(rule, _TYPE_ORDER)
    sign = _SIGNED_INTEGER_RE.search(lowered)
    spec = {
        "target": target,
        "absent": wants_absent,
        "count": count,
        "number": number,
        "contains": contains_value,
        "expected": expected_value,
        "request_ref": request_ref,
        "typed": typed_value_word(rule) if expected_value is not None else None,
        "checks_value": rule_checks_value(rule, expected_value) or contains_value is not None,
        "non_empty": rule_requires_non_empty(rule),
        "control": rule_forbids_control_chars(rule),
        "negates_value": rule_negates_field_value(rule),
        "format": None if fmt is None else {
            "name": fmt["name"], "pattern": fmt["pattern"].pattern if fmt["pattern"] else None},
        "signed": None if not sign else ("non-negative" if sign.group(1).startswith("non")
                                         else "positive"),
        "type_word": next((w for w in _TYPE_ORDER if w in lowered), None),
        "schema_word": segments[0].lower() in SCHEMA_WORDS,
        "numeric_string": rule_wants_numeric_string(rule),
        "optional": when_present_reason(target) if when_present else None,
    }

    if segments == ["headers"]:
        name = _named_header(rule, target)
        if name is not None:
            names.append(name)
            return {"kind": "named_header", "name": name, "absent": wants_absent}
    if rule_applies_to_each_item(rule) and not wants_absent:
        return {"kind": "each", "spec": spec, "unwrapped": unwrapped,
                "list_name": each_list_name(rule)}
    if len(segments) > 1 and segments[0].lower() == "headers":
        return {"kind": "header_path", "spec": spec, "header": ".".join(segments[1:])}
    if "header" in lowered and not header_like_body_field(rule, target):
        part = {"kind": "header", "name": target, "spec": spec}
        reading = headers_reading(rule)
        if reading and len(segments) == 1 and expected_value is None and contains_value is None \
                and number is None and count is None:
            # Round 12: decided on the reply, when its body has a "headers" object.
            part["headers_reading"] = reading
        return part
    if wants_absent and len(segments) == 1 and "[" not in unwrapped:
        return {"kind": "absent_deep", "key": unwrapped, "target": target}
    if wants_absent and "[" not in unwrapped:
        spec["loose_parent"], spec["loose_key"] = ".".join(segments[:-1]), segments[-1]
    return {"kind": "field", "spec": spec, "unwrapped": unwrapped}


_NAMED_HEADER_RE = re.compile(r"\b([A-Za-z][\w-]*)\s+header\b", re.IGNORECASE)


def _named_header(rule: str, target: str) -> Optional[str]:
    from core.assertion_rules import quoted_tokens
    for token in quoted_tokens(rule):
        token = token.strip()
        if token and token.lower() != str(target).lower() and re.match(r"^[A-Za-z][\w-]*$", token):
            return token
    for match in _NAMED_HEADER_RE.finditer(rule):
        if match.group(1).lower() not in ("the", "a", "an", "response", "headers", "header"):
            return match.group(1)
    return None


def plan_is_skip(plan: Dict[str, Any]) -> bool:
    return "skip" in plan


# --- pytest ---------------------------------------------------------------------

PY_HELPERS = '''_WRAPPERS = ("response", "resp", "res", "body", "json", "responsebody")


def _json(response):
    try:
        return response.json()
    except ValueError:
        return None


def _walk(node, parts):
    for part in parts:
        if isinstance(node, list):
            node = node[0] if node and isinstance(node[0], dict) else None
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node[part]
    return True, node


def _get(data, path):
    """A dotted path as Apitrek reads it: as written, then without a
    response./body./json. wrapper. Inside a path a list is read through its
    first item; a rule on a list reply runs on every item (_list_items)."""
    parts = path.split(".")
    found, value = _walk(data, parts)
    if not found and len(parts) > 1 and parts[0].lower() in _WRAPPERS:
        found, value = _walk(data, parts[1:])
    return found, value


def _as_text(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def _same(actual, expected):
    """Apitrek's value comparison: as text, booleans and numbers loosely."""
    a, e = _as_text(actual).strip(), str(expected).strip()
    if a == e:
        return True
    words = ("true", "false", "null", "none")
    if a.lower() in words or e.lower() in words:
        return a.lower() == e.lower() or {a.lower(), e.lower()} == {"null", "none"}
    try:
        return float(a) == float(e)
    except ValueError:
        return False


def _is_type(value, word):
    if word in ("integer", "number") and isinstance(value, bool):
        return False
    kinds = {"string": str, "number": (int, float), "integer": int, "boolean": bool,
             "array": list, "object": dict}
    return isinstance(value, kinds[word])


def _status_in(status, codes):
    for code in codes:
        if isinstance(code, str) and code.endswith("xx"):
            if len(str(status)) == 3 and str(status)[0] == code[0]:
                return True
        elif status == code:
            return True
    return False


def _body_headers(data):
    """The body's top-level "headers" (or "header") object, or None."""
    if isinstance(data, dict):
        for name in ("headers", "header"):
            if isinstance(data.get(name), dict):
                return data[name]
    return None


def _header(response, name):
    for key, value in response.headers.items():
        if str(key).lower() == str(name).lower():
            return True, str(value)
    return False, None


def _has_key(data, key):
    """True when key appears at any depth: dicts recursively, every list item."""
    if isinstance(data, dict):
        return key in data or any(_has_key(v, key) for v in data.values())
    if isinstance(data, list):
        return any(_has_key(v, key) for v in data)
    return False


def _loose_name(name):
    return re.sub(r"[\\s_-]", "", str(name)).lower()


def _key_words(name):
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\\1 \\2", str(name))
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\\1 \\2", spaced)
    return [w.lower() for w in re.split(r"[\\s_.-]+", spaced) if w]


def _holds_words(name, words):
    have, want = _key_words(name), "".join(words)
    return bool(want) and any("".join(have[i:j]) == want
                              for i in range(len(have)) for j in range(i + 1, len(have) + 1))


def _absent_hit(data, key, deep=True):
    """How an absence rule's key is in the reply, as the app reads it:
    ("exact" | "loose" | "part", name), or None. Letter case, "_", "-" and
    spaces are ignored; a longer name holding it as a word part is "part"."""
    if (_has_key(data, key) if deep else isinstance(data, dict) and key in data):
        return "exact", key
    want, words, found = _loose_name(key), _key_words(key), {}

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if "loose" not in found and _loose_name(k) == want:
                    found["loose"] = str(k)
                elif "part" not in found and _holds_words(k, words):
                    found["part"] = str(k)
                if deep:
                    walk(v)
        elif isinstance(node, list) and deep:
            for v in node:
                walk(v)
    walk(data)
    if "loose" in found:
        return "loose", found["loose"]
    if "part" in found:
        return "part", found["part"]
    return None


def _assert_absent(hit, key):
    if hit and hit[0] == "part":
        pytest.skip("a similar field '" + hit[1] + "' is present; check if it is the same thing")
    assert not hit, "field '" + key + "' is present but must not be"


def _find_list(data, path):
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


def _body_texts(data, response):
    if data is None:
        return [response.text or ""]
    if isinstance(data, str):
        return [data]
    return [json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            json.dumps(data, ensure_ascii=False)]


def _media(value):
    media, _, params = str(value).partition(";")
    return media.strip().lower(), re.sub(r"\\s+", "", params).lower()


def _content_type_ok(actual, expected):
    want, got = _media(expected), _media(actual)
    return want[0] == got[0] and (not want[1] or want[1] == got[1])


def _url_key(url):
    parts = urlsplit(str(url).strip())
    return (parts.scheme.lower(), parts.netloc.lower(), parts.path or "/",
            tuple(sorted(parse_qsl(parts.query, keep_blank_values=True))))


def _same_url(actual, sent):
    if not isinstance(actual, str):
        return False
    return actual.strip() == sent.strip() or _url_key(actual) == _url_key(sent)


def _compare(value, op, n):
    return {">=": value >= n, "<=": value <= n, "==": value == n,
            ">": value > n, "<": value < n}[op]


def _empty(value):
    return (value is None or (isinstance(value, str) and not value.strip())
            or (isinstance(value, (list, dict)) and not value))


def _header_value_ok(name, actual, mode, want):
    """Case ignored; Content-Type's "; charset=..." ignored unless asked for."""
    got = str(actual).strip()
    if name.lower() == "content-type" and ";" not in want:
        got = got.split(";", 1)[0].strip()
    if mode == "contains":
        return want.strip().lower() in got.lower()
    return re.sub(r"\\s+", "", got).lower() == re.sub(r"\\s+", "", want).lower()


def _list_items(data, target, unwrapped):
    """(items, rest) when a field rule runs on every item: the reply is a
    list, or the path crosses a list before its last part. Else None."""
    for path in (target, unwrapped):
        located = _find_list(data, path)
        if located is None:
            continue
        items, rest = located
        if not (isinstance(data, list) or rest):
            continue
        if not items or any(isinstance(item, dict) for item in items):
            return located
        return None
    return None


def _optional(check):
    """A card's rule Apitrek can't fully check doesn't decide the card."""
    try:
        check()
    except pytest.skip.Exception:
        pass


def _check_each(items, check):
    """Run check(found, value) on every item: the first failure fails; a
    skip is kept until every item was checked."""
    skipped = None
    for item, found, value in items:
        try:
            check(found, value)
        except pytest.skip.Exception as e:
            skipped = skipped or str(e)
    if skipped:
        pytest.skip(skipped)
'''


def _lit(value: Any) -> str:
    return repr(value)


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _count_cond(expr: str, count: Dict[str, Any]) -> str:
    cond = f"_compare({expr}, {count['op']!r}, {count['n']})"
    return f"not {cond}" if count["negated"] else cond


def _number_cond(expr: str, number: Dict[str, Any]) -> str:
    if number["op"] == "between":
        cond = f"{_num(number['low'])} <= {expr} <= {_num(number['high'])}"
    else:
        cond = f"{expr} {number['op']} {_num(number['n'])}"
    if number.get("integer"):
        cond = f"isinstance({expr}, int) and {cond}"
    return f"not ({cond})" if number["negated"] else cond


def _literal_compare(value_expr: str, expected: str, sample: Any) -> Optional[str]:
    """``data["id"] == 5`` when the expected value and the sample value are
    the same kind; otherwise None (Apitrek's looser comparison is used)."""
    text = str(expected).strip()
    if isinstance(sample, bool):
        if text.lower() in ("true", "false"):
            return f"{value_expr} is {text.lower() == 'true'}"
        return None
    if sample is None:
        return f"{value_expr} is None" if text.lower() in ("null", "none") else None
    if isinstance(sample, int) and re.fullmatch(r"-?\d+", text):
        return f"{value_expr} == {int(text)}"
    if isinstance(sample, str) and text == str(expected) and sample.strip() == sample:
        return f"{value_expr} == {text!r}"
    return None


def _skip_line(ind: str, reason: str) -> str:
    return f"{ind}pytest.skip({reason!r})"


def _field_body(spec: Dict[str, Any], found: str, value: str, ind: str,
                sample: Any = None, sample_found: bool = False) -> List[str]:
    """The live ``_check_field`` as pytest lines (``found``/``value`` are
    expressions)."""
    t = spec["target"]
    out: List[str] = []
    missing = f"field '{t}' MISSING"
    not_there = f"field '{t}' isn't in the response, so its value can't be checked"
    if spec["absent"]:
        present = f"field '{t}' is present but must not be"
        return [f"{ind}assert not ({found}), {present!r}"]
    if spec.get("optional"):
        reason = spec["optional"] if isinstance(spec["optional"], str) else STABILITY_SKIP
        out += [f"{ind}if not ({found}):", _skip_line(ind + "    ", reason)]
    count, number = spec["count"], spec["number"]
    if count is not None:
        needs_items = not count["negated"] and not _count_matches(0, count)
        if needs_items:
            out.append(f"{ind}assert {found}, {missing!r}")
        else:
            out += [f"{ind}if not ({found}):",
                    _skip_line(ind + "    ", f"field '{t}' isn't in the response, so its size can't be checked")]
        if count["chars"] is True:
            kinds, unit = "str", "characters"
        elif count["chars"] is False:
            kinds, unit = "list", "items"
        else:
            kinds, unit = "(str, list)", "length"
        out += [f"{ind}if not isinstance({value}, {kinds}):",
                _skip_line(ind + "    ", f"field '{t}' has no {unit} to count"),
                f"{ind}assert {_count_cond(f'len({value})', count)}"]
        return out
    if number is not None:
        out += [f"{ind}if not ({found}):",
                _skip_line(ind + "    ", not_there),
                f"{ind}if isinstance({value}, bool) or not isinstance({value}, (int, float)):",
                _skip_line(ind + "    ", f"field '{t}' is not a number"),
                f"{ind}assert {_number_cond(value, number)}"]
        return out
    if spec["checks_value"] and not spec["non_empty"]:
        out += [f"{ind}if not ({found}):", _skip_line(ind + "    ", not_there)]
    else:
        out.append(f"{ind}assert {found}, {missing!r}")
    if spec["contains"] is not None:
        cv = spec["contains"]
        out += [f"{ind}if isinstance({value}, str):",
                f"{ind}    assert {cv!r} in {value}",
                f"{ind}elif isinstance({value}, list):",
                f"{ind}    assert any(_same(i, {cv!r}) for i in {value} if not isinstance(i, (dict, list)))",
                f"{ind}elif isinstance({value}, dict):",
                f"{ind}    assert {cv!r} in {value}",
                f"{ind}else:",
                _skip_line(ind + "    ", f"field '{t}' holds no text, list or object")]
        return out
    if spec["expected"] is not None:
        if spec["non_empty"]:
            out.append(f"{ind}assert not _empty({value})")
        if spec["typed"]:
            out.append(f"{ind}assert _is_type({value}, {spec['typed']!r})")
        literal = _literal_compare(value, spec["expected"], sample) if sample_found else None
        out.append(f"{ind}assert {literal}" if literal else
                   f"{ind}assert _same({value}, {spec['expected']!r})")
        return out
    if spec["non_empty"]:
        out.append(f"{ind}assert {value} is not None and not (isinstance({value}, str) and not "
                   f"{value}.strip()) and not (isinstance({value}, (list, dict)) and not {value})")
    if spec.get("numeric_string"):
        out.append(f"{ind}assert isinstance({value}, str) and re.match(r'^-?\\d+(?:\\.\\d+)?$', {value}.strip())")
        return out
    if spec["control"]:
        out.append(f"{ind}assert not (isinstance({value}, str) and re.search(r'[\\x00-\\x1f\\x7f]', {value}))")
    if spec["negates_value"]:
        out.append(_skip_line(ind, f"Field '{t}' is there, but what this rule rules out wasn't checked."))
        return out
    fmt = spec["format"]
    if fmt is not None:
        if fmt["pattern"] is None:
            fmt_name = fmt["name"]
            out.append(_skip_line(ind, f"Field '{t}' is there, but its {fmt_name} format wasn't checked."))
            return out
        out.append(f"{ind}assert isinstance({value}, str) and re.match({fmt['pattern']!r}, {value})")
        return out
    if spec["signed"]:
        op = ">=" if spec["signed"] == "non-negative" else ">"
        out.append(f"{ind}assert _is_type({value}, 'integer') and {value} {op} 0")
        return out
    if spec["type_word"]:
        out.append(f"{ind}assert _is_type({value}, {spec['type_word']!r})")
    return out


def _count_matches(size: int, count: Dict[str, Any]) -> bool:
    n, op = count["n"], count["op"]
    ok = {">=": size >= n, "<=": size <= n, "==": size == n, ">": size > n, "<": size < n}[op]
    return not ok if count["negated"] else ok


def _header_body(name: str, spec: Dict[str, Any], ind: str) -> List[str]:
    """The live ``_check_header`` as pytest lines; values are never printed
    in the messages."""
    out = [f"{ind}present, header_value = _header(response, {name!r})"]
    if spec["absent"]:
        absent = f"header '{name}' must be absent"
        return out + [f"{ind}assert not present, {absent!r}"]
    missing = f"header '{name}' MISSING"
    out.append(f"{ind}assert present, {missing!r}")
    number = spec.get("number")
    if number is not None:
        out += [f"{ind}if not re.match(r'^-?\\d+(?:\\.\\d+)?$', header_value.strip()):",
                _skip_line(ind + "    ", f"header '{name}' is not a number"),
                f"{ind}assert {_number_cond('float(header_value)', number)}"]
    elif spec.get("contains") is not None:
        out.append(f"{ind}assert {spec['contains'].lower()!r} in header_value.lower()")
    elif spec.get("expected") is not None:
        out.append(f"{ind}assert _same(header_value, {spec['expected']!r})")
    return out


def _py_part(part: Dict[str, Any], ind: str, sample: Any) -> List[str]:
    kind = part["kind"]
    if kind == "skip":
        return []
    if kind == "status":
        cond = f"_status_in(response.status_code, {part['codes']!r})"
        out = []
        if part.get("unsent_reason"):
            out += [f"{ind}if not 200 <= response.status_code < 300:",
                    _skip_line(ind + "    ", part["unsent_reason"])]
        return out + [f"{ind}assert {'not ' if part['negated'] else ''}{cond}"]
    if kind == "key_set":
        # As the live _check_key_set: no field missing, none extra, the types.
        names = part["names"]
        if part["each"]:
            out = [f"{ind}located = _find_list(data, '')",
                   f"{ind}if located is None:",
                   f"{ind}    pytest.skip({NO_LIST_REASON!r})",
                   f"{ind}if not located[0]:",
                   f"{ind}    pytest.skip({EMPTY_LIST_REASON!r})",
                   f"{ind}for obj in located[0]:",
                   f"{ind}    assert isinstance(obj, dict)"]
            inner = ind + "    "
        else:
            out = [f"{ind}obj = data",
                   f"{ind}if not isinstance(obj, dict):",
                   _skip_line(ind + "    ", "Not an object, so its keys can't be checked.")]
            inner = ind
        out.append(f"{inner}assert set(obj) == set({names!r})")
        for name, word in part["types"].items():
            out.append(f"{inner}assert _is_type(obj[{name!r}], {word!r})")
        return out
    if kind == "shape":
        return [f"{ind}assert isinstance(data, {'list' if part['shape'] == 'array' else 'dict'})"]
    if kind == "header_value":
        missing = f"header '{part['name']}' MISSING"
        return [f"{ind}present, header_value = _header(response, {part['name']!r})",
                f"{ind}assert present, {missing!r}",
                f"{ind}assert _header_value_ok({part['name']!r}, header_value, "
                f"{part['mode']!r}, {part['value']!r})"]
    if kind == "content_type":
        return [f"{ind}present, content_type = _header(response, 'Content-Type')",
                f"{ind}assert present, 'header Content-Type MISSING'",
                f"{ind}assert _content_type_ok(content_type, {part['media']!r})"]
    if kind == "type_pairs":
        out = [f"{ind}located = _find_list(data, '')"]
        if part["list_name"]:
            out += [f"{ind}if located is None:",
                    f"{ind}    found, items = _get(data, {part['list_name']!r})",
                    f"{ind}    located = (items, '') if found and isinstance(items, list) else None"]
        out += [f"{ind}if located is None:",
                f"{ind}    pytest.skip({NO_LIST_REASON!r})",
                f"{ind}if not located[0]:",
                f"{ind}    pytest.skip({EMPTY_LIST_REASON!r})",
                f"{ind}for item in located[0]:"]
        for pair in part["pairs"]:
            f = pair["field"]
            out.append(f"{ind}    assert isinstance(item, dict) and {f!r} in item")
            if pair.get("non_empty"):
                out.append(f"{ind}    assert not _empty(item[{f!r}])")
            if pair["type"]:
                out.append(f"{ind}    assert _is_type(item[{f!r}], {pair['type']!r})")
            if pair["pattern"]:
                out.append(f"{ind}    assert isinstance(item[{f!r}], str) and "
                           f"re.match({pair['pattern']!r}, item[{f!r}])")
        return out
    if kind == "request_url":
        missing = f"field '{part['field']}' MISSING"
        return [f"{ind}found, value = _get(data, {part['field']!r})",
                f"{ind}assert found, {missing!r}",
                f"{ind}assert _same_url(value, {part['url']!r})"]
    if kind == "keys":
        field = part["field"]
        out = []
        if field:
            missing = f"field '{field}' MISSING"
            out += [f"{ind}found, obj = _get(data, {field!r})",
                    f"{ind}assert found, {missing!r}"]
        else:
            out.append(f"{ind}obj = data")
        out += [f"{ind}if not isinstance(obj, dict):",
                _skip_line(ind + "    ", "Not an object, so its keys can't be checked.")]
        # A list keeps the rule's order, so the file is the same every time.
        names = part["names"]
        if part["exact"]:
            out.append(f"{ind}assert set(obj) == set({names!r})")
        else:
            out.append(f"{ind}assert set({names!r}) <= set(obj)")
        return out
    if kind == "body_text":
        cond = f"any({part['text']!r} in text for text in _body_texts(data, response))"
        return [f"{ind}assert {'not ' if part['negated'] else ''}{cond}"]
    if kind == "count_top":
        count = part["count"]
        kinds = "str" if count["chars"] is True else "list" if count["chars"] is False \
            else "(str, list)"
        return [f"{ind}if not isinstance(data, {kinds}):",
                _skip_line(ind + "    ", "The response has nothing to count."),
                f"{ind}assert {_count_cond('len(data)', count)}"]
    if kind == "named_header":
        name = part["name"]
        out = [f"{ind}found, echoed = _get(data, 'headers')",
               f"{ind}if found and isinstance(echoed, dict):",
               f"{ind}    present = any(str(k).lower() == {name.lower()!r} for k in echoed)",
               f"{ind}else:",
               f"{ind}    present = _header(response, {name!r})[0]"]
        return out + [f"{ind}assert {'not ' if part['absent'] else ''}present"]
    if kind == "absent_deep":
        # Round 12: names match loosely, as in the app.
        return [f"{ind}_assert_absent(_absent_hit(data, {part['key']!r}), {part['key']!r})"]
    if kind == "header":
        reading = part.get("headers_reading")
        if not reading:
            return _header_body(part["name"], part["spec"], ind)
        name, absent = part["name"], part["spec"]["absent"]
        out = [f"{ind}echoed = _body_headers(data)",
               f"{ind}if echoed is not None:",
               f"{ind}    in_body = any(str(k).lower() == {name.lower()!r} for k in echoed)",
               f"{ind}    body_ok = {'not ' if absent else ''}in_body"]
        if reading == "both":
            out += [f"{ind}    http_ok = {'not ' if absent else ''}_header(response, {name!r})[0]",
                    f"{ind}    if http_ok != body_ok:",
                    _skip_line(ind + "        ", HEADERS_AMBIGUOUS_REASON)]
        out += [f"{ind}    assert body_ok, {('header ' + repr(name) + ' check failed')!r}",
                f"{ind}else:"]
        return out + (_header_body(name, part["spec"], ind + "    ") or [f"{ind}    pass"])
    if kind == "header_path":
        spec = part["spec"]
        out = [f"{ind}found, value = _get(data, {spec['target']!r})",
               f"{ind}if found:"]
        out += _field_body(spec, "True", "value", ind + "    ") or [f"{ind}    pass"]
        out.append(f"{ind}else:")
        out += _header_body(part["header"], spec, ind + "    ")
        return out
    if kind == "each":
        spec = part["spec"]
        out = [f"{ind}located = _find_list(data, {spec['target']!r}) or "
               f"_find_list(data, {part['unwrapped']!r})"]
        if part["list_name"]:
            out += [f"{ind}if located is None:",
                    f"{ind}    found, items = _get(data, {part['list_name']!r})",
                    f"{ind}    located = (items, {part['unwrapped']!r}) "
                    f"if found and isinstance(items, list) else None"]
        out += [f"{ind}if located is None:",
                f"{ind}    pytest.skip({NO_LIST_REASON!r})",
                f"{ind}items, rest = located",
                f"{ind}if not items:",
                f"{ind}    pytest.skip({EMPTY_LIST_REASON!r})",
                f"{ind}def check(found, value):"]
        out += _field_body(spec, "found", "value", ind + "    ") or [f"{ind}    pass"]
        out += [f"{ind}_check_each([(item, *(_get(item, rest) if rest else (True, item))) "
                f"for item in items], check)"]
        return out
    # a plain field
    spec = part["spec"]
    target = spec["target"]
    out: List[str] = []
    if spec["schema_word"]:
        out += [f"{ind}found, value = _get(data, {target!r})",
                f"{ind}if not found:", f"{ind}    pytest.skip({SCHEMA_REASON!r})"]
    single = ind
    if _may_run_on_items(part):
        # A list reply: every item, like the app — never item 0 alone.
        out += [f"{ind}located = _list_items(data, {target!r}, {part['unwrapped']!r})",
                f"{ind}if located is not None:",
                f"{ind}    items, rest = located",
                f"{ind}    if not items:",
                _skip_line(ind + "        ", EMPTY_LIST_REASON),
                f"{ind}    def check(found, value):"]
        out += _field_body(spec, "found", "value", ind + "        ") or [f"{ind}        pass"]
        out += [f"{ind}    _check_each([(item, *(_get(item, rest) if rest else (True, item))) "
                f"for item in items], check)",
                f"{ind}else:"]
        single = ind + "    "
        if part.get("not_list_skip"):
            out.append(_skip_line(single, part["not_list_skip"]))
    if spec.get("loose_key"):
        # Round 12: "user.password must not be present": the last part,
        # loosely, when its parent is an object (as in the app).
        return out + [f"{single}found, parent = _get(data, {spec['loose_parent']!r})",
                      f"{single}if found and isinstance(parent, dict):",
                      f"{single}    _assert_absent(_absent_hit(parent, {spec['loose_key']!r}, "
                      f"deep=False), {spec['loose_key']!r})",
                      f"{single}else:",
                      f"{single}    found, value = _get(data, {target!r})"] + \
            _field_body(spec, "found", "value", single + "    ")
    simple = isinstance(sample, dict) and "." not in target and target in sample
    if simple:
        # Readable form for a top-level key: data["id"].
        key = json.dumps(target)
        return out + _field_body(spec, f"isinstance(data, dict) and {key} in data",
                                 f"data[{key}]", single, sample.get(target), True)
    return out + [f"{single}found, value = _get(data, {target!r})"] + \
        _field_body(spec, "found", "value", single)


def pytest_lines(plan: Dict[str, Any], sample: Any = None, indent: str = "    ") -> List[str]:
    """pytest lines for a plan that isn't a whole skip. ``data`` and
    ``response`` must be defined by the caller."""
    out: List[str] = []
    ind = indent
    condition = plan.get("condition")
    if condition:
        reason = f"Only applies when the reply is {condition['label']}."
        codes = [c if c.endswith("xx") else int(c) for c in condition["codes"]]
        out += [f"{ind}if not _status_in(response.status_code, {codes!r}):",
                f"{ind}    pytest.skip({reason!r})"]
    skipped = []
    for part in plan["parts"]:
        if part["kind"] == "skip":
            skipped.append(part["reason"])
        else:
            out += _py_part(part, ind, sample)
    if skipped:
        out.append(f"{ind}pytest.skip({' · '.join(dict.fromkeys(skipped))!r})")
    return out


# --- Postman --------------------------------------------------------------------

# Runs a plan in the Postman sandbox: the same reading as the pytest lines,
# as one evaluator. "fail"/"skip" carry a short reason; values are never shown.
JS_EVALUATOR = r"""var apitrek = (function () {
  var HEADERS_AMBIGUOUS = "'headers' could mean the reply's HTTP headers or the 'headers' field in the body, and they differ.";
  var WRAP = ["response", "resp", "res", "body", "json", "responsebody"];
  function walk(n, parts) {
    for (var i = 0; i < parts.length; i++) {
      if (Array.isArray(n)) { n = (n.length && n[0] && typeof n[0] === "object" && !Array.isArray(n[0])) ? n[0] : null; }
      if (!n || typeof n !== "object" || Array.isArray(n) || !Object.prototype.hasOwnProperty.call(n, parts[i])) { return [false, null]; }
      n = n[parts[i]];
    }
    return [true, n];
  }
  function get(d, path) {
    var parts = String(path).split("."), r = walk(d, parts);
    if (!r[0] && parts.length > 1 && WRAP.indexOf(parts[0].toLowerCase()) >= 0) { r = walk(d, parts.slice(1)); }
    return r;
  }
  function txt(v) { return v === true ? "true" : v === false ? "false" : v === null || v === undefined ? "null" : (typeof v === "object" ? JSON.stringify(v) : String(v)); }
  function same(a, e) {
    var x = txt(a).trim(), y = String(e).trim(), w = ["true", "false", "null", "none"];
    if (x === y) { return true; }
    if (w.indexOf(x.toLowerCase()) >= 0 || w.indexOf(y.toLowerCase()) >= 0) {
      return x.toLowerCase() === y.toLowerCase() || (["null", "none"].indexOf(x.toLowerCase()) >= 0 && ["null", "none"].indexOf(y.toLowerCase()) >= 0 && x.toLowerCase() !== y.toLowerCase());
    }
    var fx = Number(x), fy = Number(y);
    return x !== "" && y !== "" && !isNaN(fx) && !isNaN(fy) && fx === fy;
  }
  function isType(v, w) {
    if (w === "string") { return typeof v === "string"; }
    if (w === "integer") { return typeof v === "number" && Number.isInteger(v); }
    if (w === "number") { return typeof v === "number"; }
    if (w === "boolean") { return typeof v === "boolean"; }
    if (w === "array") { return Array.isArray(v); }
    if (w === "object") { return v !== null && typeof v === "object" && !Array.isArray(v); }
    return false;
  }
  function statusIn(s, codes) {
    return codes.some(function (c) { return typeof c === "string" ? String(s).length === 3 && String(s)[0] === c[0] : s === c; });
  }
  function header(name) {
    var found = [false, null];
    pm.response.headers.each(function (h) { if (!found[0] && String(h.key).toLowerCase() === String(name).toLowerCase()) { found = [true, String(h.value)]; } });
    return found;
  }
  function looseName(n) { return String(n).replace(/[\s_-]/g, "").toLowerCase(); }
  function keyWords(n) {
    return String(n).replace(/([a-z0-9])([A-Z])/g, "$1 $2").replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
      .split(/[\s_.-]+/).filter(function (w) { return w; }).map(function (w) { return w.toLowerCase(); });
  }
  function holdsWords(n, words) {
    var have = keyWords(n), want = words.join("");
    for (var i = 0; want && i < have.length; i++) {
      for (var j = i + 1; j <= have.length; j++) {
        if (have.slice(i, j).join("") === want) { return true; }
      }
    }
    return false;
  }
  function absentHit(d, key, deep) {
    var own = d && typeof d === "object" && !Array.isArray(d) && Object.prototype.hasOwnProperty.call(d, key);
    if (deep ? hasKey(d, key) : own) { return ["exact", key]; }
    var want = looseName(key), words = keyWords(key), found = {};
    (function walk(n) {
      if (Array.isArray(n)) { if (deep) { n.forEach(walk); } return; }
      if (n && typeof n === "object") {
        Object.keys(n).forEach(function (k) {
          if (!found.loose && looseName(k) === want) { found.loose = k; }
          else if (!found.part && holdsWords(k, words)) { found.part = k; }
          if (deep) { walk(n[k]); }
        });
      }
    })(d);
    return found.loose ? ["loose", found.loose] : found.part ? ["part", found.part] : null;
  }
  function absentResult(h, key) {
    if (!h) { return {}; }
    if (h[0] === "part") { return {skip: "a similar field '" + h[1] + "' is present; check if it is the same thing"}; }
    return {fail: "field '" + key + "' is present but must not be"};
  }
  function hasKey(o, k) {
    if (Array.isArray(o)) { return o.some(function (v) { return hasKey(v, k); }); }
    if (o && typeof o === "object") { return Object.prototype.hasOwnProperty.call(o, k) || Object.keys(o).some(function (p) { return hasKey(o[p], k); }); }
    return false;
  }
  function findList(d, path) {
    if (Array.isArray(d)) { return [d, path]; }
    var segs = String(path).split("."), cur = d;
    for (var i = 0; i < segs.length; i++) {
      if (!cur || typeof cur !== "object" || Array.isArray(cur) || !Object.prototype.hasOwnProperty.call(cur, segs[i])) { return null; }
      cur = cur[segs[i]];
      if (Array.isArray(cur)) { return [cur, segs.slice(i + 1).join(".")]; }
    }
    return null;
  }
  function cmp(v, op, n) { return op === ">=" ? v >= n : op === "<=" ? v <= n : op === "==" ? v === n : op === ">" ? v > n : v < n; }
  function countOk(size, c) { var ok = cmp(size, c.op, c.n); return c.negated ? !ok : ok; }
  function numberOk(v, n) {
    var ok = n.op === "between" ? (v >= n.low && v <= n.high) : cmp(v, n.op, n.n);
    if (n.integer) { ok = ok && Number.isInteger(v); }
    return n.negated ? !ok : ok;
  }
  function media(v) { var p = String(v).split(";"); return [p[0].trim().toLowerCase(), p.slice(1).join(";").replace(/\s+/g, "").toLowerCase()]; }
  function urlKey(u) {
    var m = String(u).trim().match(/^([a-z]+):\/\/([^/?#]*)([^?#]*)(?:\?([^#]*))?/i);
    if (!m) { return null; }
    var q = (m[4] || "").split("&").filter(function (x) { return x; }).sort();
    return [m[1].toLowerCase(), m[2].toLowerCase(), m[3] || "/", q.join("&")].join(" ");
  }
  function spaced(v) {
    if (Array.isArray(v)) { return "[" + v.map(spaced).join(", ") + "]"; }
    if (v && typeof v === "object") { return "{" + Object.keys(v).map(function (k) { return JSON.stringify(k) + ": " + spaced(v[k]); }).join(", ") + "}"; }
    return JSON.stringify(v);
  }
  function empty(v) { return v === null || v === undefined || (typeof v === "string" && !v.trim()) || (Array.isArray(v) && !v.length) || (v && typeof v === "object" && !Array.isArray(v) && !Object.keys(v).length); }
  function field(s, found, v, t) {
    if (s.absent) { return found ? {fail: "field '" + t + "' is present but must not be"} : {}; }
    if (!found && s.optional) { return {skip: typeof s.optional === "string" ? s.optional : "missing in some calls (stability check)"}; }
    if (s.count) {
      if (!found) { return (!s.count.negated && !countOk(0, s.count)) ? {fail: "field '" + t + "' MISSING"} : {skip: "field '" + t + "' isn't in the response"}; }
      var okKind = s.count.chars === true ? typeof v === "string" : s.count.chars === false ? Array.isArray(v) : (typeof v === "string" || Array.isArray(v));
      if (!okKind) { return {skip: "field '" + t + "' has nothing to count"}; }
      return countOk(v.length, s.count) ? {} : {fail: "field '" + t + "' has " + v.length + ", expected " + s.count.phrase + " " + s.count.n};
    }
    if (s.number) {
      if (!found) { return {skip: "field '" + t + "' isn't in the response"}; }
      if (typeof v !== "number") { return {skip: "field '" + t + "' is not a number"}; }
      return numberOk(v, s.number) ? {} : {fail: "field '" + t + "' is out of range"};
    }
    if (!found) { return (s.checks_value && !s.non_empty) ? {skip: "field '" + t + "' isn't in the response"} : {fail: "field '" + t + "' MISSING"}; }
    if (s.contains !== null && s.contains !== undefined) {
      var c = s.contains, ok;
      if (typeof v === "string") { ok = v.indexOf(c) >= 0; }
      else if (Array.isArray(v)) { ok = v.some(function (i) { return (i === null || typeof i !== "object") && same(i, c); }); }
      else if (v && typeof v === "object") { ok = Object.prototype.hasOwnProperty.call(v, c); }
      else { return {skip: "field '" + t + "' holds no text, list or object"}; }
      return ok ? {} : {fail: "field '" + t + "' doesn't contain the value"};
    }
    if (s.expected !== null && s.expected !== undefined) {
      if (s.non_empty && empty(v)) { return {fail: "field '" + t + "' is empty"}; }
      if (s.typed && !isType(v, s.typed)) { return {fail: "field '" + t + "' is not " + s.typed}; }
      return same(v, s.expected) ? {} : {fail: "field '" + t + "' value differs"};
    }
    if (s.non_empty && empty(v)) { return {fail: "field '" + t + "' is empty"}; }
    if (s.numeric_string) { return (typeof v === "string" && /^-?\d+(\.\d+)?$/.test(v.trim())) ? {} : {fail: "field '" + t + "' is not a numeric string"}; }
    if (s.control && typeof v === "string" && /[\x00-\x1f\x7f]/.test(v)) { return {fail: "field '" + t + "' has a control character"}; }
    if (s.negates_value) { return {skip: "what this rule rules out isn't checked"}; }
    if (s.format) {
      if (!s.format.pattern) { return {skip: "the " + s.format.name + " format isn't checked"}; }
      return (typeof v === "string" && new RegExp(s.format.pattern).test(v)) ? {} : {fail: "field '" + t + "' is not " + s.format.name};
    }
    if (s.signed) { return (isType(v, "integer") && (s.signed === "positive" ? v > 0 : v >= 0)) ? {} : {fail: "field '" + t + "' is not a " + s.signed + " integer"}; }
    if (s.type_word && !isType(v, s.type_word)) { return {fail: "field '" + t + "' is not " + s.type_word}; }
    return {};
  }
  function headerCheck(name, s) {
    var h = header(name);
    if (s.absent) { return h[0] ? {fail: "header '" + name + "' must be absent"} : {}; }
    if (!h[0]) { return {fail: "header '" + name + "' MISSING"}; }
    if (s.number) {
      if (!/^-?\d+(\.\d+)?$/.test(h[1].trim())) { return {skip: "header '" + name + "' is not a number"}; }
      return numberOk(Number(h[1]), s.number) ? {} : {fail: "header '" + name + "' is out of range"};
    }
    if (s.contains !== null && s.contains !== undefined) { return h[1].toLowerCase().indexOf(String(s.contains).toLowerCase()) >= 0 ? {} : {fail: "header '" + name + "' doesn't contain the value"}; }
    if (s.expected !== null && s.expected !== undefined) { return same(h[1], s.expected) ? {} : {fail: "header '" + name + "' value differs"}; }
    return {};
  }
  function listItems(d, target, unwrapped) {
    var paths = [target, unwrapped];
    for (var i = 0; i < paths.length; i++) {
      var l = findList(d, paths[i]);
      if (!l) { continue; }
      if (!(Array.isArray(d) || l[1])) { continue; }
      if (!l[0].length || l[0].some(function (it) { return it && typeof it === "object" && !Array.isArray(it); })) { return l; }
      return null;
    }
    return null;
  }
  function eachRun(l, spec) {
    if (!l[0].length) { return {skip: "the list is empty"}; }
    var skipped = null;
    for (var k = 0; k < l[0].length; k++) {
      var g = l[1] ? get(l[0][k], l[1]) : [true, l[0][k]];
      var res = field(spec, g[0], g[1], spec.target);
      if (res.fail) { return {fail: "item " + k + ": " + res.fail}; }
      if (res.skip && !skipped) { skipped = res.skip; }
    }
    return skipped ? {skip: skipped} : {};
  }
  function part(p, d) {
    var r;
    switch (p.kind) {
      case "skip": return {skip: p.reason};
      case "status":
        if (p.unsent_reason && !(pm.response.code >= 200 && pm.response.code < 300)) { return {skip: p.unsent_reason}; }
        r = statusIn(pm.response.code, p.codes);
        return (p.negated ? !r : r) ? {} : {fail: "unexpected HTTP " + pm.response.code};
      case "header_value":
        r = header(p.name);
        if (!r[0]) { return {fail: "header '" + p.name + "' MISSING"}; }
        var gotV = r[1].trim(), wantV = p.value.trim();
        if (p.name.toLowerCase() === "content-type" && wantV.indexOf(";") < 0) { gotV = gotV.split(";")[0].trim(); }
        var okV = p.mode === "contains" ? gotV.toLowerCase().indexOf(wantV.toLowerCase()) >= 0 : gotV.replace(/\s+/g, "").toLowerCase() === wantV.replace(/\s+/g, "").toLowerCase();
        return okV ? {} : {fail: "header '" + p.name + "' doesn't match"};
      case "shape": return (p.shape === "array" ? Array.isArray(d) : (d && typeof d === "object" && !Array.isArray(d))) ? {} : {fail: "the response is not a JSON " + p.shape};
      case "content_type":
        r = header("Content-Type");
        if (!r[0]) { return {fail: "header 'Content-Type' MISSING"}; }
        var want = media(p.media), got = media(r[1]);
        return (want[0] === got[0] && (!want[1] || want[1] === got[1])) ? {} : {fail: "header 'Content-Type' doesn't match"};
      case "key_set":
        var objs = [d];
        if (p.each) {
          var ks = findList(d, "");
          if (!ks) { return {skip: "no list found"}; }
          if (!ks[0].length) { return {skip: "the list is empty"}; }
          objs = ks[0];
        } else if (!d || typeof d !== "object" || Array.isArray(d)) { return {skip: "not an object"}; }
        for (var ki = 0; ki < objs.length; ki++) {
          var ko = objs[ki], kp = p.each ? "item " + ki + ": " : "";
          if (!ko || typeof ko !== "object" || Array.isArray(ko)) { return {fail: kp + "not an object"}; }
          for (var kn = 0; kn < p.names.length; kn++) {
            if (!Object.prototype.hasOwnProperty.call(ko, p.names[kn])) { return {fail: kp + "field '" + p.names[kn] + "' MISSING"}; }
          }
          var kx = Object.keys(ko).filter(function (k) { return p.names.indexOf(k) < 0; });
          if (kx.length) { return {fail: kp + "has extra fields " + kx.join(", ")}; }
          for (var kt in p.types) { if (!isType(ko[kt], p.types[kt])) { return {fail: kp + kt + " is not " + p.types[kt]}; } }
        }
        return {};
      case "type_pairs":
        var loc = findList(d, "");
        if (!loc && p.list_name) { r = get(d, p.list_name); loc = (r[0] && Array.isArray(r[1])) ? [r[1], ""] : null; }
        if (!loc) { return {skip: "no list found"}; }
        if (!loc[0].length) { return {skip: "the list is empty"}; }
        for (var i = 0; i < loc[0].length; i++) {
          var it = loc[0][i];
          for (var j = 0; j < p.pairs.length; j++) {
            var pr = p.pairs[j];
            if (!it || typeof it !== "object" || !Object.prototype.hasOwnProperty.call(it, pr.field)) { return {fail: "item " + i + ": field '" + pr.field + "' MISSING"}; }
            if (pr.non_empty && empty(it[pr.field])) { return {fail: "item " + i + ": field '" + pr.field + "' is empty"}; }
            if (pr.type && !isType(it[pr.field], pr.type)) { return {fail: "item " + i + ": " + pr.field + " is not " + pr.type}; }
            if (pr.pattern && !(typeof it[pr.field] === "string" && new RegExp(pr.pattern).test(it[pr.field]))) { return {fail: "item " + i + ": " + pr.field + " is not a valid " + pr.format}; }
          }
        }
        return {};
      case "request_url":
        r = get(d, p.field);
        if (!r[0]) { return {fail: "field '" + p.field + "' MISSING"}; }
        return (typeof r[1] === "string" && (r[1].trim() === p.url.trim() || urlKey(r[1]) === urlKey(p.url))) ? {} : {fail: "field '" + p.field + "' doesn't match the request URL"};
      case "keys":
        var obj = d;
        if (p.field) { r = get(d, p.field); if (!r[0]) { return {fail: "field '" + p.field + "' MISSING"}; } obj = r[1]; }
        if (!obj || typeof obj !== "object" || Array.isArray(obj)) { return {skip: "not an object"}; }
        var missing = p.names.filter(function (k) { return !Object.prototype.hasOwnProperty.call(obj, k); });
        var extra = p.exact ? Object.keys(obj).filter(function (k) { return p.names.indexOf(k) < 0; }) : [];
        return (missing.length || extra.length) ? {fail: "keys differ"} : {};
      case "body_text":
        var texts = d === null || d === undefined ? [pm.response.text()] : typeof d === "string" ? [d] : [JSON.stringify(d), spaced(d)];
        r = texts.some(function (x) { return x.indexOf(p.text) >= 0; });
        return (p.negated ? !r : r) ? {} : {fail: "response body check failed"};
      case "count_top":
        var kindOk = p.count.chars === true ? typeof d === "string" : p.count.chars === false ? Array.isArray(d) : (typeof d === "string" || Array.isArray(d));
        if (!kindOk) { return {skip: "the response has nothing to count"}; }
        return countOk(d.length, p.count) ? {} : {fail: "the response has " + d.length + ", expected " + p.count.phrase + " " + p.count.n};
      case "named_header":
        r = get(d, "headers");
        var present = (r[0] && r[1] && typeof r[1] === "object" && !Array.isArray(r[1])) ? Object.keys(r[1]).some(function (k) { return k.toLowerCase() === p.name.toLowerCase(); }) : header(p.name)[0];
        return (p.absent ? !present : present) ? {} : {fail: "header '" + p.name + "' check failed"};
      case "absent_deep": return absentResult(absentHit(d, p.key, true), p.key);
      case "header":
        var echoed = (d && typeof d === "object" && !Array.isArray(d)) ? [d.headers, d.header].filter(function (x) { return x && typeof x === "object" && !Array.isArray(x); })[0] : null;
        if (p.headers_reading && echoed) {
          var inBody = Object.keys(echoed).some(function (k) { return k.toLowerCase() === p.name.toLowerCase(); });
          var bodyOk = p.spec.absent ? !inBody : inBody;
          if (p.headers_reading === "both") {
            var httpOk = p.spec.absent ? !header(p.name)[0] : header(p.name)[0];
            if (httpOk !== bodyOk) { return {skip: HEADERS_AMBIGUOUS}; }
          }
          return bodyOk ? {} : {fail: "header '" + p.name + "' check failed"};
        }
        return headerCheck(p.name, p.spec);
      case "header_path":
        r = get(d, p.spec.target);
        return r[0] ? field(p.spec, true, r[1], p.spec.target) : headerCheck(p.header, p.spec);
      case "each":
        var l = findList(d, p.spec.target) || findList(d, p.unwrapped);
        if (!l && p.list_name) { r = get(d, p.list_name); l = (r[0] && Array.isArray(r[1])) ? [r[1], p.unwrapped] : null; }
        if (!l) { return {skip: "no list found"}; }
        return eachRun(l, p.spec);
      default:
        r = get(d, p.spec.target);
        if (!r[0] && p.spec.schema_word) { return {skip: "no schema was given"}; }
        if (p.path_only || !p.spec.absent) {
          // A list reply: every item, like the app — never item 0 alone.
          var items = listItems(d, p.spec.target, p.unwrapped);
          if (items) { return eachRun(items, p.spec); }
          if (p.not_list_skip) { return {skip: p.not_list_skip}; }
        }
        if (p.spec.loose_key) {
          var parent = get(d, p.spec.loose_parent);
          if (parent[0] && parent[1] && typeof parent[1] === "object" && !Array.isArray(parent[1])) {
            return absentResult(absentHit(parent[1], p.spec.loose_key, false), p.spec.loose_key);
          }
        }
        return field(p.spec, r[0], r[1], p.spec.target);
    }
  }
  return function run(plan) {
    var d = null;
    try { d = pm.response.json(); } catch (e) { d = null; }
    if (plan.condition && !statusIn(pm.response.code, plan.condition.codes.map(function (c) { return /xx$/.test(c) ? c : Number(c); }))) {
      return {skip: "Only applies when the reply is " + plan.condition.label + "."};
    }
    var skip = null;
    for (var i = 0; i < plan.parts.length; i++) {
      var r = part(plan.parts[i], d);
      if (r.fail) { return r; }
      if (r.skip && !skip) { skip = r.skip; }
    }
    return skip ? {skip: skip} : {};
  };
})();"""


def postman_lines(plan: Dict[str, Any], name: str, evaluator: bool = True) -> List[str]:
    """Postman script lines for a plan that isn't a whole skip: the check
    runs first, then the test is reported as passed, failed or skipped.
    ``evaluator`` adds the evaluator; one per script is enough."""
    title = json.dumps(name)
    return ([JS_EVALUATOR] if evaluator else []) + [
        "(function () {",
        f"    var result = apitrek({json.dumps(plan)});",
        "    if (result.skip) {",
        f"        pm.test.skip({title} + ' — ' + result.skip, function () {{}});",
        "    } else {",
        f"        pm.test({title}, function () {{",
        "            pm.expect(result.fail || null, result.fail).to.equal(null);",
        "        });",
        "    }",
        "})();",
    ]

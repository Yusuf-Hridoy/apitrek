"""
Shared interpretation of free-text validation rules.

Both the live runner (``core.test_executor``) and the export translator
(``exports.assertion_translator``) turn a rule such as
``response.args.name equals 'alice'`` into a check. One parser lives here so
the two cannot drift apart:

- quoted strings are collected first and may hold ANY content — an empty
  string, spaces, slashes, a whole URL;
- the FIELD is the first dotted path in the rule (``response.args.foo``,
  ``headers['User-Agent']`` after bracket normalization), or else the first
  quoted token that looks like a name. URLs, ``e.g.``-style abbreviations and
  the expected value are removed before the search, so a host name or an
  abbreviation is never mistaken for a field;
- the expected VALUE is the first quoted string after an equals-style phrase
  that isn't the field itself;
- a ``response.``/``body.``/``json.`` wrapper is tried as written first and
  then stripped, so both a real ``response`` key and the common wrapper work;
- negation words ("No 'X' header", "must not be present", "without 'x'")
  mean the field/header must be ABSENT;
- a rule about the STATUS CODE is recognized even without the word "status"
  ("must return HTTP 200"), and a rule describing several cases at once
  ("200 on success; 401 on auth failure") is not mechanically verifiable.
"""
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlsplit

# Any quoted run, including empty values and values with spaces or slashes.
_QUOTED_RE = re.compile(r"['\"]([^'\"]*)['\"]")

# A quoted token that can name a field or header.
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][\w.\-]*$")

# Equals-style phrases. A quoted token after one of these is the expected
# value, never another field name.
_EQUALITY_PHRASES = (
    "equals", "equal to", "must equal", "should equal", "must be", "should be", "==", " is ", "was", "matches",
)

# Negation means absence — but only for presence-ish verbs. "must not be
# null" is a value rule, not an absence rule, so bare "not" is not enough.
_ABSENCE_PATTERNS = (
    r"\bno\s+['\"]",
    r"\bwithout\s+['\"]",
    r"\babsent\b",
    r"\bnot\s+(?:be\s+)?(?:present|included|returned|exposed|set|sent|shown|appear|leak)",
    r"\bmust\s+not\s+(?:be\s+)?(?:present|included|returned|exposed|set|sent|shown|appear|leak|exist)",
    r"\bshould\s+not\s+(?:be\s+)?(?:present|included|returned|exposed|set|sent|shown|appear|leak|exist)",
    r"\bomits?\b",
    r"\bexclud(?:e|es|ed|ing)\b",
)
_ABSENCE_RE = re.compile("|".join(_ABSENCE_PATTERNS), re.IGNORECASE)

# Unquoted dotted paths: "args.name equals 'alice'" writes the field without
# quotes. Segments after the first may contain hyphens so a normalized header
# path ("headers.User-Agent") survives.
_DOTTED_PATH_RE = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_][\w-]*)+")

# Bracket notation: headers['User-Agent'] / headers["User-Agent"].
_BRACKET_RE = re.compile(r"\[\s*['\"]([^'\"]+)['\"]\s*\]")

# A whole URL is never a field path (and its host is never a field name).
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

# Abbreviations that look like dotted paths.
_ABBREVIATION_RE = re.compile(r"\b(?:e\.g\.?|i\.e\.?|etc\.?|vs\.?)", re.IGNORECASE)
_ABBREVIATIONS = ("e.g", "i.e", "etc", "vs")

# A dotted token ending in one of these is a host name, not a field path.
_DOMAIN_ENDINGS = (
    "com", "org", "net", "io", "dev", "app", "co", "gov", "edu", "herokuapp",
)

# Wrappers the AI writes around a real response path. "data" is deliberately
# NOT here: many APIs really do return a top-level "data" object.
_WRAPPER_PREFIXES = ("response", "resp", "res", "body", "json", "responsebody")


def quoted_tokens(rule: str) -> List[str]:
    """Every quoted string in the rule, in order of appearance.

    Content is taken as written: empty strings, spaces, slashes and URLs all
    come back intact. Use :func:`rule_field_and_value` to tell a field name
    from an expected value.
    """
    return _QUOTED_RE.findall(str(rule))


def _blank_spans(text: str, spans) -> str:
    """Replace the given (start, end) ranges with spaces, keeping positions."""
    chars = list(text)
    for start, end in spans:
        for i in range(max(start, 0), min(end, len(chars))):
            chars[i] = " "
    return "".join(chars)


def _blank_pattern(text: str, pattern) -> str:
    return pattern.sub(lambda m: " " * (m.end() - m.start()), text)


def normalize_bracket_paths(text: str) -> str:
    """``x['k']`` and ``x["k"]`` become ``x.k`` so one path regex sees both."""
    return _BRACKET_RE.sub(lambda m: "." + m.group(1), str(text))


def _equality_span(text: str) -> Optional[Tuple[int, int]]:
    """(start, end) of the earliest equals-style phrase, or None."""
    padded = " " + str(text).lower() + " "
    best = None
    for phrase in _EQUALITY_PHRASES:
        idx = padded.find(phrase)
        if idx == -1:
            continue
        start = max(idx - 1, 0)
        end = max(idx + len(phrase) - 1, 0)
        if best is None or start < best[0]:
            best = (start, end)
    return best


def _is_not_a_field(token: str) -> bool:
    """True for host names and abbreviations that only look like paths."""
    low = str(token).lower().strip().rstrip(".")
    if low in _ABBREVIATIONS:
        return True
    return low.rsplit(".", 1)[-1] in _DOMAIN_ENDINGS


# An UNQUOTED expected value is only read when it is unambiguous: a number,
# a boolean, or null. "must be fast" and "is a string" name no value, so an
# ordinary word after an equality phrase is never treated as one.
_UNQUOTED_VALUE_RE = re.compile(
    r"^(?:[+-]?\d+(?:\.\d+)?|true|false|null)$", re.IGNORECASE
)
_VALUE_PUNCTUATION = ".,;:!?)\"'"

# The identifier immediately before an equality phrase ("count must be 10").
_TRAILING_IDENTIFIER_RE = re.compile(r"([A-Za-z_]\w*)\s*$")


# "must be exactly 12.0", "is precisely true", "strictly equal to 9.5",
# "identical to null": the word only stresses the equality. "exactly 3 items"
# is a count, never a value.
_EXACTLY_RE = re.compile(
    r"^(?:exactly|precisely|strictly(?:\s+equal\s+to)?|identical\s+to)\s+", re.IGNORECASE)
_COUNT_UNIT_RE = re.compile(
    r"^\S+\s+(?:items?|entries|entry|elements?|records?|objects?|keys?|fields?|properties|"
    r"characters?|chars?|digits?|decimals?|places?)\b", re.IGNORECASE)


def _unquoted_value_after(text: str, start: int) -> Optional[str]:
    """The word right after an equality phrase, when it is a number, a
    boolean or null — otherwise None."""
    rest = text[start:].lstrip()
    exactly = _EXACTLY_RE.match(rest)
    if exactly:
        rest = rest[exactly.end():]
        if _COUNT_UNIT_RE.match(rest):
            return None
    if not rest:
        return None
    word = rest.split()[0].rstrip(_VALUE_PUNCTUATION)
    if word and _UNQUOTED_VALUE_RE.match(word):
        return word
    return None


# Words that are never a field name: "id field equals 10" names "id".
_FILLER_NAMES = {"field", "the", "value", "response", "body", "key", "property", "attribute",
                 "exactly", "only", "following", "fields", "keys", "properties",
                 # "Server must not exceed …", "Extra field does not …": the
                 # subject of the sentence, never a field unless quoted.
                 "server", "extra", "client", "request"}

# "id field equals 10", "the name field must not be empty": an unquoted name
# before field/key/property/attribute at the start of the rule.
_LEADING_NAMED_FIELD_RE = re.compile(
    r"^\s*(?:the\s+)?(?P<name>[A-Za-z_]\w*)\s+(?:field|key|property|attribute)\b",
    re.IGNORECASE,
)


def _unquoted_field_before(text: str) -> Optional[str]:
    """The single identifier right before an equality phrase, or None.
    Filler words ("field", "value", ...) are skipped."""
    while True:
        match = _TRAILING_IDENTIFIER_RE.search(text)
        if not match:
            return None
        token = match.group(1)
        if token.lower() not in _FILLER_NAMES:
            break
        text = text[: match.start()]
    return None if _is_not_a_field(token) else token


def _leading_named_field(text: str) -> Optional[str]:
    match = _LEADING_NAMED_FIELD_RE.match(text)
    if not match:
        return None
    name = match.group("name")
    low = name.lower()
    if low in _FILLER_NAMES or low in _WRAPPER_PREFIXES or low in _QUANTIFIERS:
        return None
    return name


# "Each field must ...", "No field ...": a quantifier, not a name.
_QUANTIFIERS = {"each", "every", "all", "any", "no", "a", "an", "one", "this", "that", "some"}


# "equal to 99", "equals 99", "== 99" anywhere in the rule: the literal after
# it is the expected value even when an earlier phrase ("must be an integer")
# came first.
_EQUAL_TO_RE = re.compile(
    r"(?:\bequal(?:s)?\s+to\b|\bequals\b|\b(?:must|should|shall)\s+equal\b|==|\bidentical\s+to\b|"
    r"\b(?:exactly|precisely)\b(?=\s+(?:['\"]|-?\d|true\b|false\b|null\b)))\s*", re.IGNORECASE)


def _literal_after_equal_to(text: str) -> Optional[str]:
    for match in _EQUAL_TO_RE.finditer(text):
        quoted = _QUOTED_RE.match(text, match.end())
        if quoted:
            return quoted.group(1)
        value = _unquoted_value_after(text, match.end())
        if value is not None:
            return value
    return None


def rule_field_and_value(rule: str) -> Tuple[Optional[str], Optional[str]]:
    """Split a rule into (field, expected_value).

    The field is the first dotted path that isn't a host name, an
    abbreviation or the expected value; failing that, the first quoted token
    that looks like a name; failing that — and only when the rule compares
    against an unquoted number, boolean or null — the single identifier right
    before the equality phrase ("count must be 10" -> "count").

    The expected value is the first quoted string after an equals-style
    phrase that isn't the field itself (any content, empty included). When
    nothing is quoted there, an unquoted number, ``true``, ``false`` or
    ``null`` counts too, so ``args.num == 999`` really compares instead of
    quietly passing on the field's mere existence. An ordinary word after
    the phrase ("must be fast", "is a string") is never a value.

    Returns (None, None) when the rule names no field at all.
    """
    text = str(rule)
    spans = [(m.group(1), m.start(), m.end()) for m in _QUOTED_RE.finditer(text)]
    equality = _equality_span(text)
    value_spans = [s for s in spans if equality and s[1] >= equality[1]]
    field_spans = [s for s in spans if s not in value_spans]

    unquoted_value = None
    if equality and not value_spans:
        unquoted_value = _unquoted_value_after(text, equality[1])

    # Field search text: the expected value, URLs and abbreviations removed,
    # bracket notation turned into dots.
    field_text = _blank_spans(text, [(s, e) for _, s, e in value_spans])
    field_text = _blank_pattern(field_text, _URL_RE)
    field_text = _blank_pattern(field_text, _ABBREVIATION_RE)
    field_text = normalize_bracket_paths(field_text)

    target = None
    for match in _DOTTED_PATH_RE.finditer(field_text):
        token = match.group(0).rstrip("-.")
        if "." not in token or _is_not_a_field(token):
            continue
        target = token
        break

    if target is None and not field_spans:
        # "method field equals 'GET'": the name before "field" is the field
        # and the quoted text is its value.
        target = _leading_named_field(field_text)

    if target is None:
        candidates = [c for c, _, _ in field_spans] or [c for c, _, _ in spans]
        for content in candidates:
            token = content.strip()
            if _IDENTIFIER_RE.match(token) and not _is_not_a_field(token):
                target = token
                break

    if target is None and not spans:
        target = _leading_named_field(field_text)

    if target is None and unquoted_value is not None and not spans:
        # Nothing dotted, nothing quoted — but the rule really does compare
        # against a value, so the word before the phrase is the field.
        # Without that value this stays None: a plain sentence ("Response
        # must be fast") must not be read as a check on a field.
        target = _unquoted_field_before(text[: equality[0]])

    if target is None:
        return None, None

    value = None
    if rule_implies_equality(text):
        low_target = target.lower()
        last_segment = low_target.rsplit(".", 1)[-1]
        for content, _start, _end in value_spans:
            compact = content.strip().lower()
            if compact and compact in (low_target, last_segment):
                continue
            value = content
            break
        if value is None:
            value = unquoted_value
        if value is None:
            value = _literal_after_equal_to(text)
    if value is None:
        # "is integer 1", "is of 1", "is = 1", "with value 1", "must be an
        # integer with value 1": a value written after a type or a small word.
        form = _VALUE_FORM_RE.search(_blank_spans(text, [(s, e) for _c, s, e in spans]))
        if form:
            value = form.group("v")
    return target, value


_VALUE_FORM_RE = re.compile(
    r"(?:\b(?:is|be)\s+(?:an?\s+)?(?:(?:non-?empty|valid)\s+)?"
    r"(?:(?:integer|int|number|string|str|boolean|bool)\s+)?"
    r"(?:(?:equal\s+to|==|=|of|with\s+(?:a\s+)?value(?:\s+of)?)\s*)?"
    r"|\bwith\s+(?:a\s+)?value(?:\s+of)?\s+|(?:^|\s)(?:==|=)\s*)"
    r"(?P<v>-?\d+(?:\.\d+)?)(?!\s*(?:ms|items?|entries|entry|elements?|records?|characters?|"
    r"chars?|seconds?|s\b|%))(?![\w.%])",
    re.IGNORECASE,
)


def rule_implies_equality(rule: str) -> bool:
    """True when the rule compares the field/header to an expected value."""
    low = f" {str(rule).lower()} "
    return any(phrase in low for phrase in _EQUALITY_PHRASES)


# Value-comparison phrases. A rule with one of these (and no presence verb)
# checks the field's VALUE — it cannot be judged when the field is absent.
_VALUE_PHRASES = ("equals", "must be", "should be", "==")

# Presence verbs: a mere existence rule stays a hard check even when one of
# the value phrases appears ("'id' must be present" is about presence).
_PRESENCE_WORDS = ("present", "exist", "has field")


def rule_checks_value(rule: str, expected_value: Optional[str] = None) -> bool:
    """True when the rule checks the field's VALUE rather than its presence.

    A value comparison ("args.name equals 'alice'", "id == 1") has nothing to
    compare when the field is absent, so the caller should treat a missing
    field as needs-review, not a failure — the rule may assume a field the
    request never sent. A presence rule ("is present", "must exist") stays a
    hard check on a missing field. An explicit ``expected_value`` (from
    rule_field_and_value) marks the rule as a value comparison on its own.
    """
    if expected_value is not None:
        return True
    low = f" {str(rule).lower()} "
    if any(word in low for word in _PRESENCE_WORDS):
        return False
    return any(phrase in low for phrase in _VALUE_PHRASES)


# "must not expose", "should not include", "must never be returned",
# "doesn't contain": a negated verb that can mean "the field must be absent".
_NEG_FIELD_VERB = (
    r"(?:expose[sd]?|contain(?:s|ed)?|include[sd]?|return(?:s|ed)?|present|appear|exist|"
    r"leak(?:s|ed)?|reveal(?:s|ed)?|send|sent)"
)
_NEGATED_FIELD_VERB_RE = re.compile(
    r"(?:\b(?:must|should|shall|will|does|do|may|can)\s+(?:not|never)\s+(?:ever\s+)?|"
    r"\b(?:mustn't|shouldn't|shan't|won't|doesn't|don't|cannot|can't)\s+|\bnever\s+)"
    r"(?:be\s+)?" + _NEG_FIELD_VERB + r"\b",
    re.IGNORECASE,
)
# Words that may follow "must never be returned" without changing what it
# says about the field ("… in the response", "… to clients").
_ABSENCE_FILLER = {
    "in", "the", "a", "an", "any", "response", "responses", "body", "payload",
    "json", "output", "reply", "to", "clients", "client", "callers", "caller",
    "users", "user", "field", "key", "property", "at", "all", "ever", "api",
    "from", "this", "endpoint",
}


def _negated_field_reading(rule: str) -> Optional[str]:
    """How a negated field verb reads: "absent", "qualified" or None.

    "Must not expose a 'password' field" and "'token' must never be returned"
    are absence rules. When more than filler follows the verb and the field
    comes before it ("'name' must not contain spaces", "'email' must not be
    returned in plain text"), the rule is about the VALUE: "qualified".
    """
    text = str(rule)
    match = _NEGATED_FIELD_VERB_RE.search(text)
    if not match:
        return None
    target, _value = rule_field_and_value(text)
    if not target:
        return None
    field_at = text.find(target)
    if field_at == -1:
        field_at = normalize_bracket_paths(text).find(target)
    if field_at >= match.end():
        return "absent"
    rest = re.findall(r"[a-z]+", text[match.end():].lower())
    if all(word in _ABSENCE_FILLER for word in rest):
        return "absent"
    return "qualified"


def rule_implies_absence(rule: str) -> bool:
    """True when the rule wants the field/header to be ABSENT."""
    reading = _negated_field_reading(rule)
    if reading == "qualified":
        return False
    return reading == "absent" or bool(_ABSENCE_RE.search(str(rule)))


def rule_negates_field_value(rule: str) -> bool:
    """True for a negated rule about the field's VALUE that Apitrek can't
    check ("'name' must not contain spaces"): never passed on presence."""
    return _negated_field_reading(rule) == "qualified"


def find_key_path(data: Any, key: str) -> Optional[str]:
    """Where ``key`` first appears at any depth (dicts recursively, every list
    item), as a path like ``data[0].password``, or None. An absence rule
    holds only when the key is nowhere in the body."""
    def walk(node: Any, path: str) -> Optional[str]:
        if isinstance(node, dict):
            if key in node:
                return f"{path}.{key}" if path else key
            for k, v in node.items():
                found = walk(v, f"{path}.{k}" if path else str(k))
                if found:
                    return found
        elif isinstance(node, list):
            for i, v in enumerate(node):
                found = walk(v, f"{path}[{i}]")
                if found:
                    return found
        return None
    return walk(data, "")


# Round 12: an absence rule matches names loosely. "Must not expose a
# 'password' field" isn't met by a reply with "Password": letter case, "_",
# "-" and spaces are ignored. A name that holds the rule's name as a word
# part ("accessToken" for 'token') may be the same thing.
def loose_key_name(name: Any) -> str:
    return re.sub(r"[\s_-]", "", str(name)).lower()


def _key_words(name: Any) -> List[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(name))
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
    return [w.lower() for w in re.split(r"[\s_.-]+", spaced) if w]


def _holds_words(name: Any, words: List[str]) -> bool:
    """True when a run of the name's words spells ``words`` ("userAPI-KEY"
    holds 'api_key' and 'APIKEY')."""
    have, want = _key_words(name), "".join(words)
    return bool(want) and any("".join(have[i:j]) == want
                              for i in range(len(have)) for j in range(i + 1, len(have) + 1))


def find_key_loose(data: Any, key: str) -> Optional[Tuple[str, str, str]]:
    """The first key at any depth that is ``key`` loosely, as (kind, path,
    name): kind "exact" (the same name), "loose" (the same name when letter
    case, "_", "-" and spaces are ignored) or "part" (a longer name that
    holds it as a word part). Exact beats loose beats part. None when
    nothing matches."""
    exact = find_key_path(data, key)
    if exact is not None:
        return "exact", exact, key
    want = loose_key_name(key)
    words = _key_words(key)
    found: Dict[str, Tuple[str, str, str]] = {}

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                here = f"{path}.{k}" if path else str(k)
                if "loose" not in found and loose_key_name(k) == want:
                    found["loose"] = ("loose", here, str(k))
                elif "part" not in found and _holds_words(k, words):
                    found["part"] = ("part", here, str(k))
                walk(v, here)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")
    walk(data, "")
    return found.get("loose") or found.get("part")


def find_child_loose(parent: Any, key: str) -> Optional[Tuple[str, str, str]]:
    """``find_key_loose`` among the direct keys of ``parent`` only (the last
    part of a dotted path); paths are the bare key names."""
    if not isinstance(parent, dict):
        return None
    if key in parent:
        return "exact", key, key
    want, words = loose_key_name(key), _key_words(key)
    loose = next((str(k) for k in parent if loose_key_name(k) == want), None)
    if loose is not None:
        return "loose", loose, loose
    part = next((str(k) for k in parent if _holds_words(k, words)), None)
    return ("part", part, part) if part is not None else None


def loose_absence_result(label: str, key: str, hit: Optional[Tuple[str, str, str]],
                         where: str = "") -> Tuple[bool, str, bool]:
    """The verdict of an absence rule for ``key`` (shown as ``label``) given
    ``find_key_loose``. ``where`` prefixes a nested path."""
    if hit is None:
        return True, f"field '{label}' absent", True
    kind, path, name = hit
    path = f"{where}.{path}" if where else path
    if kind == "exact":
        if path == key:
            return False, f"field '{label}' is present but must not be", True
        return False, f"field '{label}' is present at {path} but must not be", True
    if kind == "loose":
        at = "" if path == name else f" at {path}"
        return False, (f"a field called '{name}' is present{at} (it matches '{key}' "
                       f"when letter case and _ are ignored)"), True
    return False, f"a similar field '{name}' is present; check if it is the same thing", False


# "must not be empty", "non-empty", "must have a value", "cannot be blank".
_NON_EMPTY_RE = re.compile(
    r"\bnon[- ]?(?:empty|blank)\b|"
    r"\b(?:(?:must|should|shall|can|may|will)\s+not|mustn't|shouldn't|cannot|can't|won't)"
    r"\s+be\s+(?:an?\s+)?(?:empty|blank)\b|"
    r"\b(?:must|should|shall)\s+(?:always\s+)?have\s+a\s+value\b",
    re.IGNORECASE,
)


def rule_requires_non_empty(rule: str) -> bool:
    """True when the rule says the field must hold a value: "", a
    whitespace-only string, [], {} and null all fail it."""
    return bool(_NON_EMPTY_RE.search(str(rule)))


def is_empty_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return isinstance(value, (list, dict)) and not value


# --- "contains" rules ---------------------------------------------------------

# "response.url contains 'name=alice'", "'url' must contain 'Bob'", "'tags'
# should include 'admin'": a field named BEFORE the verb and a quoted value
# right after it. The quoted value is the expected value, never a field.
_CONTAINS_VERB_RE = re.compile(
    r"\b(?:contains?|includes?)\b"
    r"(?:\s+(?:the|a|an|value|string|substring|text|item|key|entry|element))*\s*(?=['\"])",
    re.IGNORECASE,
)
_NEGATED_TAIL_RE = re.compile(r"(?:\bnot|\bnever|n't|\bcannot)(?:\s+(?:ever|always))?\s*$", re.IGNORECASE)


def contains_rule(rule: str) -> Optional[Tuple[str, str]]:
    """(field, value) for a "<field> contains '<value>'" rule, or None.

    Negated wording ("must not contain the 'password' field") is an absence
    rule, not this one. A rule with no field before the verb ("Response
    must contain 'id'") keeps its presence reading.
    """
    text = str(rule)
    for match in _CONTAINS_VERB_RE.finditer(text):
        left = text[: match.start()]
        if _NEGATED_TAIL_RE.search(left):
            continue
        quoted = _QUOTED_RE.match(text, match.end())
        if not quoted:
            continue
        field, _value = rule_field_and_value(left)
        if field:
            return field, quoted.group(1)
    return None


# --- "body contains the word 'X'" rules ------------------------------------------

# "Response body contains the word 'error'", "body should include 'x'",
# "response contains the text 'x'": the whole body text is searched. A plain
# "Response must contain 'id'" keeps its field reading.
_BODY_TEXT_RE = re.compile(
    r"^\s*(?:the\s+)?(?:(?P<body>(?:response\s+)?body)|response)\s+"
    r"(?P<verb>(?:(?:must|should|shall|will|does|do|can)(?:\s+(?:not|never))?|doesn't|does\s+not"
    r"|don't|cannot|can't|shouldn't|mustn't|never)\s+)?"
    r"(?:contains?|includes?)\s+"
    r"(?:(?P<word>the\s+(?:word|text|string|phrase|substring)|(?:a|any)\s+(?:word|text|string|phrase))\s+)?"
    r"['\"](?P<value>[^'\"]+)['\"]\s*\.?\s*$",
    re.IGNORECASE,
)


def body_text_rule(rule: str) -> Optional[Tuple[str, bool]]:
    """(text, negated) when the rule searches the whole body text, or None."""
    match = _BODY_TEXT_RE.match(str(rule))
    if not match or not (match.group("body") or match.group("word")):
        return None
    verb = (match.group("verb") or "").lower()
    negated = bool(re.search(r"\bnot\b|n't|\bnever\b|cannot", verb))
    return match.group("value"), negated


# --- "at least / at most / exactly N items" rules -------------------------------

_COUNT_RE = re.compile(
    r"\b(?P<op>at\s+least|at\s+most|exactly|more\s+than|fewer\s+than|less\s+than"
    r"|no\s+more\s+than|no\s+fewer\s+than|no\s+less\s+than|a\s+minimum\s+of|a\s+maximum\s+of)"
    r"\s+(?P<n>\d+)(?:\s+(?P<unit>items?|entry|entries|elements?|records?|characters?|chars?)\b"
    r"|(?![\w.%]))",
    re.IGNORECASE,
)
# "'title' length must be at least 1", "the length of 'code' must be ...":
# a count with no unit is a length (characters for a string, items for a list).
_LENGTH_WORD_RE = re.compile(r"\b(?:the\s+)?length(?:\s+of)?\b", re.IGNORECASE)
_COUNT_OPS = {
    "at least": ">=", "no fewer than": ">=", "no less than": ">=", "a minimum of": ">=",
    "at most": "<=", "no more than": "<=", "a maximum of": "<=",
    "exactly": "==", "more than": ">", "fewer than": "<", "less than": "<",
}
_LENGTH_SYMBOL_RE = re.compile(
    r"(?<!-)\blength(?:\s+of\s+(?:the\s+)?(?:response|array|list|body|result))?\s*"
    r"(?:(?:must|should|shall|will)\s+)?(?:be\s+|is\s+|equals?\s+)?"
    r"(?P<op>>=|<=|==|=|>|<|≥|≤)?\s*(?P<n>\d+)(?![\w.%])",
    re.IGNORECASE,
)
_LENGTH_SYMBOL_PHRASES = {
    ">=": "at least", "≥": "at least", "<=": "at most", "≤": "at most", ">": "more than",
    "<": "fewer than", "==": "exactly", "=": "exactly",
}
# "must not have", "doesn't contain": the verb is dropped before the
# negation is looked for.
_COUNT_VERB_TAIL_RE = re.compile(
    r"(?:\s+(?:have|has|contain|contains|include|includes|hold|holds|return|returns|be))+\s*$",
    re.IGNORECASE,
)
_COUNT_BARE_FIELD_RE = re.compile(
    r"^\s*(?:the\s+)?(?P<name>[A-Za-z_]\w*)\s+(?:array\s+|list\s+)?"
    r"(?:must|should|shall|will|has|have|contains?|includes?|holds?|returns?|is|are|does|do|can)\b",
    re.IGNORECASE,
)
_TOP_LEVEL_SUBJECT_RE = re.compile(
    r"^\s*(?:the\s+)?(?:response(?:\s+body)?|body|result|array|list)\b", re.IGNORECASE)


def count_rule(rule: str) -> Optional[Dict[str, Any]]:
    """{"op", "n", "phrase", "chars", "field", "negated"} for a count rule.

    The field is named before the count ("'items' must have at least 2
    elements", "'title' length must be at least 1"); "the response must have at least 1 item" (field None) counts
    the top-level list. A count with no field Apitrek can name is None.
    """
    text = str(rule)
    match = _COUNT_RE.search(text)
    if match:
        phrase = " ".join(match.group("op").lower().split())
        unit = match.group("unit")
    else:
        # "array length > 0", "response array length 100".
        match = _LENGTH_SYMBOL_RE.search(text)
        if not match:
            return None
        phrase = _LENGTH_SYMBOL_PHRASES.get(" ".join((match.group("op") or "==").lower().split()))
        unit = None
    left = text[: match.start()]
    if unit is None and match.re is _COUNT_RE:
        if not _LENGTH_WORD_RE.search(left):
            return None
        left = _LENGTH_WORD_RE.sub(" ", left)
    field, _value = rule_field_and_value(left)
    if field is None:
        # "items must have at least 2 elements": a bare name leads the rule.
        bare = _COUNT_BARE_FIELD_RE.match(left)
        if bare and not _is_not_a_field(bare.group("name")) and bare.group("name").lower() not in (
                _FILLER_NAMES | _QUANTIFIERS | {"the"}):
            field = bare.group("name")
    if field is None or (unwrap_field_path(field) is None and field.lower() in _WRAPPER_PREFIXES):
        if not _TOP_LEVEL_SUBJECT_RE.match(left):
            return None
        field = None
    elif _TOP_LEVEL_SUBJECT_RE.match(left) and field.lower() in ("result", "array", "list"):
        field = None
    return {
        "op": _COUNT_OPS[phrase],
        "n": int(match.group("n")),
        "phrase": phrase,
        # None: a length, counted by the value's type.
        "chars": None if unit is None else unit.lower().startswith("char"),
        "field": field,
        "negated": bool(_NEGATED_TAIL_RE.search(_COUNT_VERB_TAIL_RE.sub("", left))),
    }


def count_matches(count: int, rule: Dict[str, Any]) -> bool:
    n, op = rule["n"], rule["op"]
    ok = {">=": count >= n, "<=": count <= n, "==": count == n,
          ">": count > n, "<": count < n}[op]
    return not ok if rule["negated"] else ok


# --- number limits: "at least 1", "greater than 0", "between 1 and 5" -----------

_NUMBER = r"-?\d+(?:\.\d+)?"
# A number followed by a unit ("500 ms", "100 requests") is not a value limit.
_NOT_A_UNIT = (
    r"(?!\s*(?:ms|milliseconds?|seconds?|secs?|s\b|minutes?|mins?|hours?|%|kb|mb|gb|bytes?"
    r"|requests?|calls?|times|items?|entry|entries|elements?|records?|characters?|chars?)\b)"
    r"(?![\w.%])"
)
_NUMBER_LIMIT_RE = re.compile(
    r"(?P<op>greater\s+than\s+or\s+equal\s+to|less\s+than\s+or\s+equal\s+to"
    r"|\bat\s+least|\bno\s+less\s+than|\bno\s+fewer\s+than|\bat\s+most|\bno\s+more\s+than"
    r"|\b(?:a\s+)?minimum(?:\s+value)?(?:\s+(?:of|is))?|\b(?:a\s+)?maximum(?:\s+value)?(?:\s+(?:of|is))?"
    r"|\bgreater\s+than|\bmore\s+than|\bhigher\s+than|\babove|\bless\s+than|\bfewer\s+than"
    r"|\blower\s+than|\bbelow|>=|<=|≥|≤|>|<)"
    r"\s*(?P<n>" + _NUMBER + r")" + _NOT_A_UNIT,
    re.IGNORECASE,
)
# "must be an integer in 5-10", "in the range 1 to 100".
_IN_RANGE_RE = re.compile(
    r"\bin\s+(?:the\s+)?(?:range\s+(?:of\s+)?)?(?P<a>" + r"-?\d+(?:\.\d+)?" + r")\s*(?:-|–|to|\.\.)\s*"
    r"(?P<b>" + r"-?\d+(?:\.\d+)?" + r")(?![\w.%])",
    re.IGNORECASE,
)
_BETWEEN_RE = re.compile(
    r"\bbetween\s+(?P<a>" + _NUMBER + r")\s+and\s+(?P<b>" + _NUMBER + r")" + _NOT_A_UNIT,
    re.IGNORECASE,
)
# "must be positive", "is a non-negative number". "positive integer" and
# "non-negative integer" keep their integer check in the runner.
_SIGN_RE = re.compile(
    r"\b(?:be|is|are)\s+(?:an?\s+)?(?P<sign>non-?negative|positive|negative)\b"
    r"(?P<integer>\s+integers?\b)?",
    re.IGNORECASE,
)
_NUMBER_OP_WORDS = {
    ">=": "at least", "<=": "at most", ">": "greater than", "<": "less than",
}
_BARE_SYMBOL_FIELD_RE = re.compile(r"^\s*(?:the\s+)?(?P<name>[A-Za-z_][\w.]*)\s*$")


def _number_op(op: str) -> str:
    op = " ".join(op.lower().split())
    if op in (">=", "≥") or op.startswith(("at least", "no less", "no fewer", "greater than or",
                                            "minimum", "a minimum")):
        return ">="
    if op in ("<=", "≤") or op.startswith(("at most", "no more", "less than or",
                                            "maximum", "a maximum")):
        return "<="
    if op == ">" or op.startswith(("greater", "more", "higher", "above")):
        return ">"
    return "<"


def number_rule(rule: str) -> Optional[Dict[str, Any]]:
    """{"field", "op", "n" (or "low"/"high" for between), "text", "negated"}
    for a number limit on a named field, or None.

    Ops: ">=", "<=", ">", "<", "between". A count or length rule ("at least
    2 items", "length must be at least 1") is never one of these.
    """
    text = str(rule)
    found = None
    match = _BETWEEN_RE.search(text)
    if match:
        low, high = float(match.group("a")), float(match.group("b"))
        found = {"op": "between", "low": low, "high": high, "reversed": low > high,
                 "text": f"between {match.group('a')} and {match.group('b')}"}
    if found is None:
        match = _IN_RANGE_RE.search(text)
        if match:
            low, high = float(match.group("a")), float(match.group("b"))
            found = {"op": "between", "low": low, "high": high, "reversed": low > high,
                     "text": f"between {match.group('a')} and {match.group('b')}"}
    if found is None:
        match = _NUMBER_LIMIT_RE.search(text)
        if match:
            op = _number_op(match.group("op"))
            found = {"op": op, "n": float(match.group("n")),
                     "text": f"{_NUMBER_OP_WORDS[op]} {match.group('n')}"}
    if found is None:
        match = _SIGN_RE.search(text)
        if not match:
            return None
        sign = match.group("sign").lower().replace("-", "")
        if match.group("integer") and sign != "negative":
            return None
        op = {"positive": ">", "nonnegative": ">=", "negative": "<"}[sign]
        found = {"op": op, "n": 0.0, "integer": bool(match.group("integer")),
                 "text": {"positive": "positive", "nonnegative": "non-negative",
                          "negative": "negative"}[sign]
                 + (" integer" if match.group("integer") else "")}
    left = text[: match.start()]
    if _LENGTH_WORD_RE.search(left):
        return None
    field, _value = rule_field_and_value(left)
    if field is None:
        bare = _COUNT_BARE_FIELD_RE.match(left) or _BARE_SYMBOL_FIELD_RE.match(left)
        if bare and not _is_not_a_field(bare.group("name")) and bare.group("name").lower() not in (
                _FILLER_NAMES | _QUANTIFIERS | {"the"}):
            field = bare.group("name")
    if field is None or (unwrap_field_path(field) is None and field.lower() in _WRAPPER_PREFIXES):
        return None
    found["field"] = field
    found["negated"] = bool(_NEGATED_TAIL_RE.search(_COUNT_VERB_TAIL_RE.sub("", left)))
    if found["op"] == "between" and re.search(r"\binteger\b", left, re.IGNORECASE):
        # "must be an integer in 5-10": a whole number in the range.
        found["integer"] = True
        found["text"] = "integer " + found["text"]
    return found


# "between 10 and 1": written high to low, so it isn't a range Apitrek can read.
RANGE_REVERSED_REASON = "The range is written high to low, so it wasn't checked."


def number_matches(value: Any, rule: Dict[str, Any]) -> bool:
    op = rule["op"]
    if op == "between":
        ok = rule["low"] <= value <= rule["high"]
    else:
        n = rule["n"]
        ok = {">=": value >= n, "<=": value <= n, ">": value > n, "<": value < n}[op]
        if rule.get("integer"):
            ok = ok and isinstance(value, int)
    return not ok if rule["negated"] else ok


# --- "each / every / all items" rules -------------------------------------------

_EACH_RE = re.compile(
    r"\b(?:each|every|all(?:\s+(?:of\s+)?the)?)\s+(?:[A-Za-z_]\w*\s+)?"
    r"(?:items?|objects?|entry|entries|elements?|records?)(?:'s)?(?=\W|$)",
    re.IGNORECASE,
)


def rule_applies_to_each_item(rule: str) -> bool:
    """True for "each item ...", "every object's ...", "all entries ..."."""
    return bool(_EACH_RE.search(str(rule)))


_EACH_LIST_NAME_RE = re.compile(
    r"\s+(?:in|of|from)\s+(?:the\s+)?['\"]?(?P<name>[A-Za-z_][\w.]*)['\"]?", re.IGNORECASE)


def each_list_name(rule: str) -> Optional[str]:
    """The list an "each item" rule names ("each item in data ..."), or None."""
    text = str(rule)
    match = _EACH_RE.search(text)
    if not match:
        return None
    named = _EACH_LIST_NAME_RE.match(text, match.end())
    if not named:
        return None
    name = named.group("name")
    return unwrap_field_path(name) or (None if name.lower() in _WRAPPER_PREFIXES else name)


EMPTY_LIST_REASON = "The list is empty, so there were no items to check."
NO_LIST_REASON = "This rule is about every item in a list, and Apitrek couldn't find the list."


# --- values from the request that was sent --------------------------------------

# "equal to the numeric ID supplied in the path", "matches the value supplied
# in the query", "equals the request's id".
_REQUEST_REF_RE = re.compile(
    r"\b(?:equal(?:s)?(?:\s+to)?|==|match(?:es|ing)?|same\s+as)\s+(?:the\s+)?"
    r"(?:(?P<desc>[\w' -]{0,40}?)\s+)?(?:(?:supplied|provided|passed|given|sent|used|specified)\s+)?"
    r"(?:in|from|on|of)\s+the\s+(?:request(?:'s)?\s+)?"
    r"(?P<where>path|url|route|query(?:\s+string)?|request)\b"
    r"|\b(?:equal(?:s)?(?:\s+to)?|==|match(?:es|ing)?|same\s+as)\s+the\s+request's\s+(?P<desc2>[\w-]+)"
    # "integer userId matching request": the value sent in the request.
    r"|\bmatch(?:es|ing)?\s+(?:the\s+)?(?P<plain>request)\b"
    # "postId equal to the queried value": the query parameter of that name.
    r"|\b(?:equal(?:s)?(?:\s+to)?|==|match(?:es|ing)?|same\s+as)\s+the\s+(?P<queried>queried|requested)\s+"
    r"(?:value|id|parameter)\b",
    re.IGNORECASE,
)
# The field before "equal to the queried value".
_QUERIED_FIELD_RE = re.compile(
    r"\b(?:have|has|with|where)\s+['\"]?(?P<field>[A-Za-z_][\w.]*)['\"]?\s+"
    r"(?:equal(?:s)?(?:\s+to)?|==|match(?:es|ing)?|same\s+as)\s+the\s+(?:queried|requested)\s+"
    r"(?:value|id|parameter)\b",
    re.IGNORECASE)


def queried_value_field(rule: str) -> Optional[str]:
    """"postId" for "objects must have postId equal to the queried value"."""
    match = _QUERIED_FIELD_RE.search(str(rule))
    return match.group("field") if match else None

REQUEST_VALUE_REASON = "Compares with a value from the request, which Apitrek couldn't read here."


def request_value_reference(rule: str) -> Optional[Dict[str, str]]:
    """{"where": "path"|"query"|"request", "desc": ...} when the rule compares
    a field with a value from the request it was sent with, or None."""
    match = _REQUEST_REF_RE.search(str(rule))
    if not match:
        return None
    if match.group("desc2"):
        return {"where": "request", "desc": match.group("desc2").lower()}
    if match.group("plain"):
        return {"where": "request", "desc": ""}
    if match.group("queried"):
        return {"where": "query", "desc": ""}
    where = match.group("where").lower()
    if where in ("url", "route"):
        where = "path"
    elif where.startswith("query"):
        where = "query"
    return {"where": where, "desc": (match.group("desc") or "").lower()}


def request_value(ref: Dict[str, str], field: str, request_url: Optional[str]) -> Optional[str]:
    """The value ``ref`` points at in the URL that was sent, or None.

    Path: the last numeric segment, when the rule or field is about an ID.
    Query: the parameter named like the field (its last segment).
    """
    if not request_url:
        return None
    parts = urlsplit(str(request_url))
    leaf = str(field).rsplit(".", 1)[-1].lower()
    where = ref["where"]
    if where in ("query", "request"):
        for name, value in parse_qsl(parts.query, keep_blank_values=True):
            if name.lower() == leaf or (name.lower() in ref["desc"].split()):
                return value
    if where in ("path", "request"):
        about_id = leaf == "id" or re.search(r"\b(?:id|numeric|number)\b", ref["desc"])
        numeric = [unquote(s) for s in parts.path.split("/") if s.isdigit()]
        if about_id and numeric:
            return numeric[-1]
    return None


# "integer equal to 99", "integer userId == 1": the type and the value are
# both checked.
_TYPED_VALUE_RE = re.compile(
    r"\b(string|number|integer|boolean)\b(?:\s+[A-Za-z_]\w*)?\s+"
    r"(?:equal(?:s)?(?:\s+to)?|==|match(?:es|ing)?)",
    re.IGNORECASE,
)
# "Field 'id' type integer and value must equal …", "'id' integer type …",
# "is integer 1", "an integer with value 1", "integer postId 999".
_TYPE_FORM_RE = re.compile(
    r"\btype\s+(string|number|integer|boolean)\b|\b(string|number|integer|boolean)\s+type\b"
    r"|\b(string|number|integer|boolean)\s+(?:(?:equal\s+to|==|=|of|with\s+(?:a\s+)?value"
    r"(?:\s+of)?)\s*)?-?\d"
    r"|\b(string|number|integer|boolean)\s+['\"]?[A-Za-z_]\w*['\"]?\s+(?:(?:equal\s+to|==|=|of|"
    r"with\s+(?:a\s+)?value(?:\s+of)?)\s*)?-?\d",
    re.IGNORECASE,
)


def typed_value_word(rule: str) -> Optional[str]:
    """The type word written next to an equality ("integer equal to 1"), or
    in a "type integer" / "integer type" form."""
    text = _blank_spans(str(rule), [(m.start(), m.end()) for m in _QUOTED_RE.finditer(str(rule))])
    match = _TYPED_VALUE_RE.search(text)
    if match:
        return match.group(1).lower()
    form = _TYPE_FORM_RE.search(text)
    return next(g for g in form.groups() if g).lower() if form else None


# A type word counts as used only when a type check really runs.
TYPE_UNCHECKED = "\x00type-unchecked"
# A field rule that ran on every item of a list: "All"/"every"/"each" and
# "values" are words of that check.
EACH_CHECKED = "\x00each-checked"


def rule_checks_type(rule: str, expected_value: Any, contains_value: Any,
                     count: Any, number: Any) -> bool:
    """True when the field check reads a type word: the same order as the
    runner (a value compare uses only a type written next to it)."""
    if count is not None or number is not None or contains_value is not None:
        return False
    if expected_value is not None:
        return typed_value_word(rule) is not None
    each = _EACH_RE.search(str(rule))
    lowered = (rule[: each.start()] + " " + rule[each.end():]).lower() if each else str(rule).lower()
    if format_rule(rule, ("string", "number", "integer", "boolean", "array", "object")):
        return True
    if re.search(r"\b(non-?negative|positive)\s+integer\b", lowered):
        return True
    return any(w in lowered for w in ("string", "number", "integer", "boolean", "array", "object"))


def unwrap_field_path(dotted: str) -> Optional[str]:
    """The path without a ``response.``-style wrapper, or None if it has none.

    ``response.args.foo`` -> ``args.foo``. ``data.id`` comes back as None:
    "data" is a real key in plenty of APIs, so it is never stripped.
    """
    parts = str(dotted).split(".")
    if len(parts) > 1 and parts[0].lower() in _WRAPPER_PREFIXES:
        return ".".join(parts[1:])
    return None


# Round 11: a quoted name that sounds like part of the HTTP reply ("headers",
# "status", "cookies") is a body field when the rule says field / key /
# object / body / property, when the body has that key at the top level, or
# when "header" appears only inside the name. httpbin's /get has a
# "headers" object in its body.
_HEADER_LIKE_NAMES = {"headers", "header", "cookies", "cookie", "status"}
_BODY_FIELD_WORD_RE = re.compile(
    r"\b(?:fields?|keys?|objects?|body|propert(?:y|ies)|attributes?)\b", re.IGNORECASE)
_HEADER_WORD_RE = re.compile(r"\bheaders?\b", re.IGNORECASE)


def header_like_body_field(rule: str, target: Any, body: Any = None) -> bool:
    """True when a rule about ``target`` named like "headers" means the body
    field, not the HTTP headers."""
    name = str(unwrap_field_path(str(target)) or target)
    if name.lower() not in _HEADER_LIKE_NAMES:
        return False
    if _BODY_FIELD_WORD_RE.search(str(rule)):
        return True
    if isinstance(body, dict) and name in body:
        return True
    rest = re.sub(r"(['\"`])" + re.escape(name) + r"\1", " ", str(rule), flags=re.IGNORECASE)
    return not _HEADER_WORD_RE.search(rest)


# Round 12: "headers must contain 'Host'" when the body has a top-level
# "headers" (or "header") object, as httpbin's does. "response/HTTP/reply
# headers" means the HTTP headers; "headers object/field/key" (or a "key"
# anywhere) means the body field; plain "headers" may mean either, so both
# are checked.
HEADERS_AMBIGUOUS_REASON = (
    "'headers' could mean the reply's HTTP headers or the 'headers' field in the body, "
    "and they differ."
)
_HTTP_HEADERS_WORD_RE = re.compile(r"\b(?:response|http|reply)\s+headers?\b", re.IGNORECASE)
_UNQUOTED_HEADERS_RE = re.compile(r"(?<!['\"`])\bheaders\b(?!['\"`])", re.IGNORECASE)
_HEADERS_BODY_WORD_RE = re.compile(
    r"\bheaders?\s+(?:objects?|fields?|keys?|dict\w*|maps?|propert(?:y|ies))\b|\bkeys?\b",
    re.IGNORECASE)


def body_headers_field(body: Any) -> Optional[Tuple[str, Dict[str, Any]]]:
    """The body's top-level "headers" (or "header") object, as (name, object)."""
    if not isinstance(body, dict):
        return None
    for name in ("headers", "header"):
        if isinstance(body.get(name), dict):
            return name, body[name]
    return None


def headers_reading(rule: str) -> Optional[str]:
    """How an unquoted "headers" in a header rule reads when the body has a
    "headers" field: "body", "both", or None (the HTTP headers)."""
    text = str(rule)
    if _HTTP_HEADERS_WORD_RE.search(text) or not _UNQUOTED_HEADERS_RE.search(text):
        return None
    return "body" if _HEADERS_BODY_WORD_RE.search(text) else "both"


def _walk(data: Any, dotted: str) -> Tuple[bool, Any]:
    current = data
    for segment in str(dotted).split("."):
        if isinstance(current, list):
            current = current[0] if current and isinstance(current[0], dict) else None
        if not isinstance(current, dict) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


def resolve_field_path(data: Any, dotted: str) -> Tuple[bool, Any]:
    """Walk a dotted path through nested dicts (lists descend into item 0).

    The path is tried exactly as written first, so an API with a real
    top-level ``response`` key still resolves. Only if that misses is a
    ``response.``/``body.``/``json.`` wrapper stripped and the rest retried.

    Returns (found, value). A path is found only when every segment exists.
    """
    found, value = _walk(data, dotted)
    if found:
        return True, value
    stripped = unwrap_field_path(dotted)
    if stripped:
        return _walk(data, stripped)
    return False, None


# --- value comparison ---------------------------------------------------------

_BOOLEAN_WORDS = ("true", "false", "null", "none")


def _as_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def values_equal(actual: Any, expected: Any) -> bool:
    """Compare a real response value with a rule's quoted expectation.

    Both sides are compared as trimmed text, so ``'10'`` matches ``10`` and
    ``'true'`` matches ``True``. Numbers also compare numerically, so
    ``'1.0'`` matches ``1``.
    """
    if expected is None:
        return False
    actual_text = _as_text(actual).strip()
    expected_text = str(expected).strip()
    if actual_text == expected_text:
        return True
    low_actual, low_expected = actual_text.lower(), expected_text.lower()
    if low_actual in _BOOLEAN_WORDS or low_expected in _BOOLEAN_WORDS:
        if low_actual == low_expected:
            return True
        return {low_actual, low_expected} == {"null", "none"}
    try:
        return float(actual_text) == float(expected_text)
    except (TypeError, ValueError):
        return False


# --- status-code rules --------------------------------------------------------

# A number is a status code only when it sits next to a status word
# ("returns 404", "status must be 200 or 201", "HTTP 500", "code 401") or is
# written with its reason phrase ("404 Not Found"). "more than 100 requests",
# "a 10-second window" and "under 300 ms" are never status codes. URLs are
# removed first so a port or a path segment is never read as a status code.
_CODE = r"(?:[1-5]\d{2}|[1-5]xx)\b"
_CODE_LIST = (
    r"(?P<codes>" + _CODE + r"(?:\s*(?:,|/|\bor\b|\band\b|\bnor\b)\s*(?:HTTP\s+)?"
    + _CODE + r")*)"
)
_STATUS_WORD = (
    r"(?:\b(?:return(?:s|ed|ing)?|respond(?:s|ed|ing)?\s+with|responses?\s+(?:is|of)|"
    r"status(?:[ _-]?codes?)?|http|codes?|repl(?:y|ies)\s+(?:is|with|of)|"
    # Round 10.1: "must succeed with 200", "must come back with 200".
    r"succeed(?:s|ed)?\s+with|c(?:ome|omes|ame)\s+back\s+with)"
    # "Expected 429 once threshold exceeded": a rule that starts with "Expect".
    r"|^\s*expect(?:s|ed)?\b)"
)
_STATUS_FILLER = (
    r"(?:\s*(?:[=:]+|\b(?:is|are|be|must|should|shall|will|of|with|a|an|the|one|"
    r"either|equal|equals|to|http|status|code|exactly|always|only|expect(?:s|ed)?)\b))*"
)
_STATUS_PHRASE_RE = re.compile(
    _STATUS_WORD + _STATUS_FILLER + r"\s*" + _CODE_LIST, re.IGNORECASE
)
_REASON_PHRASES = (
    "OK", "Created", "Accepted", "No Content", "Moved Permanently", "Found",
    "Not Modified", "Bad Request", "Unauthorized", "Forbidden", "Not Found",
    "Method Not Allowed", "Not Acceptable", "Conflict", "Gone",
    "Payload Too Large", "Unsupported Media Type", "Unprocessable Entity",
    "Unprocessable Content", "Too Many Requests", "Internal Server Error",
    "Not Implemented", "Bad Gateway", "Service Unavailable", "Gateway Timeout",
)
_REASON_RE = re.compile(
    r"\b(?P<codes>[1-5]\d{2})\s+(?:" + "|".join(re.escape(p) for p in _REASON_PHRASES) + r")\b"
)
_BARE_CLASS_RE = re.compile(r"\b([1-5]xx)\b", re.IGNORECASE)
_CODE_TOKEN_IN_LIST_RE = re.compile(r"\b([1-5](?:\d{2}|xx))\b", re.IGNORECASE)

# Words that mean the rule covers more than one situation at once.
_CONDITION_RE = re.compile(
    r"\b(?:when|if|on|for|error\w*|fail\w*|invalid|missing|unauthorized|"
    r"forbidden|otherwise)\b",
    re.IGNORECASE,
)

# "must not return 500", "should never respond with 5xx", "shouldn't return 429".
_NEGATION = (
    r"(?:\b(?:must|should|shall|will|does|do|can|may)\s+(?:not|never)|\b(?:mustn't|"
    r"shouldn't|shan't|won't|doesn't|don't|cannot|can't)|\bnever)"
)
_NEGATED_STATUS_RE = re.compile(
    _NEGATION + r"\s+(?:ever\s+|be\s+)?" + _STATUS_WORD + _STATUS_FILLER + r"\s*" + _CODE_LIST,
    re.IGNORECASE,
)

MULTI_CASE_STATUS_REASON = (
    "This rule describes different results for different cases, "
    "so one run can't check it."
)
BOTH_STATUS_CODES_REASON = (
    "This rule asks for two different status codes at once, so one reply can't meet it."
)
# What may sit between two status clauses that are both asked for: "and",
# "and also", ";", "as well as" (then "the", "response", …).
_BOTH_STATUS_JOIN_RE = re.compile(
    r"^\s*,?\s*(?:and(?:\s+also)?|;|as\s+well\s+as)(?:\s+(?:the|a|an|response|http))*\s*$",
    re.IGNORECASE,
)


def _code_value(token: str) -> Any:
    token = token.lower()
    return token if token.endswith("xx") else int(token)


def _status_codes(text: str, pattern) -> List[Any]:
    codes: List[Any] = []
    for match in pattern.finditer(text):
        for token in _CODE_TOKEN_IN_LIST_RE.findall(match.group("codes")):
            code = _code_value(token)
            if code not in codes:
                codes.append(code)
    return codes


_SECOND_CASE_CODE_RE = re.compile(
    r"(?:\band|\bbut|,|;)\s+(?:an?\s+)?(?:HTTP\s+)?([1-5]\d\d)\s+(?:for|when|if|on|otherwise)\b",
    re.IGNORECASE)


def status_code_rule(rule: str) -> Optional[Dict[str, Any]]:
    """Read a rule as a status-code expectation, or return None.

    Returns ``{"codes": [...], "multi_case": bool}``. A code is an int, or a
    class such as ``"5xx"``. ``multi_case`` is True when the rule lists
    several codes for different situations ("200 on success; 401 on auth
    failure") — one run can't decide such a rule, so the caller must treat
    it as needs-review rather than pass or fail. Several codes offered as
    alternatives ("200 or 201") are not multi-case: any of them is a pass.
    """
    text = _blank_pattern(str(rule), _URL_RE)
    codes = _status_codes(text, _STATUS_PHRASE_RE)
    for code in _status_codes(text, _REASON_RE):
        if code not in codes:
            codes.append(code)
    if codes:
        # "and 4xx/5xx for invalid inputs": a class is a status on its own.
        for token in _BARE_CLASS_RE.findall(text):
            code = _code_value(token)
            if code not in codes:
                codes.append(code)
        # "200 for valid postId values and 400 for malformed …": a second
        # code with its own case.
        for token in _SECOND_CASE_CODE_RE.findall(text):
            code = _code_value(token)
            if code not in codes:
                codes.append(code)
    if not codes:
        return None
    multi_case = len(codes) > 1 and bool(";" in text or _CONDITION_RE.search(text))
    return {"codes": codes, "multi_case": multi_case}


def asks_for_two_codes(rule: str) -> bool:
    """True for "status code is 200 and status code is 201": two status
    clauses joined by "and" (or "and also", ";", "as well as"), each with
    one code, the codes different. "200 or 201" is either code; a clause
    with its own case ("200 for valid … and 400 for …") is multi-case."""
    text = _blank_pattern(str(rule), _URL_RE)
    if _CONDITION_RE.search(text):
        return False
    matches = list(_STATUS_PHRASE_RE.finditer(text))
    if len(matches) < 2:
        return False
    codes = []
    for match in matches:
        tokens = _CODE_TOKEN_IN_LIST_RE.findall(match.group("codes"))
        if len(tokens) != 1:
            return False
        codes.append(_code_value(tokens[0]))
    for first, second in zip(matches, matches[1:]):
        if not _BOTH_STATUS_JOIN_RE.match(text[first.end():second.start()]):
            return False
    return len(set(codes)) > 1


# "no 429 Too Many Requests response", "No 5xx errors", "no server errors".
_NO_CODE_RE = re.compile(r"\bno\s+(?:http\s+)?(?:status\s+)?(?:code\s+)?" + _CODE_LIST, re.IGNORECASE)
_NO_SERVER_ERRORS_RE = re.compile(r"\bno\s+server[ -]errors?\b", re.IGNORECASE)


def negated_status_codes(rule: str) -> Optional[List[Any]]:
    """Codes a rule says must NOT come back ("must not return 500", "no 429",
    "No 5xx errors", "no server errors"), or None."""
    text = _blank_pattern(str(rule), _URL_RE)
    codes = _status_codes(text, _NEGATED_STATUS_RE)
    for code in _status_codes(text, _NO_CODE_RE):
        if code not in codes:
            codes.append(code)
    if _NO_SERVER_ERRORS_RE.search(text) and "5xx" not in codes:
        codes.append("5xx")
    return codes or None


def status_matches(status: Any, codes: List[Any]) -> bool:
    """True when ``status`` is one of ``codes`` (ints, or classes like "4xx")."""
    for code in codes:
        if isinstance(code, str) and code.endswith("xx"):
            text = str(status)
            if len(text) == 3 and text[0] == code[0]:
                return True
        elif status == code:
            return True
    return False


def codes_text(codes: List[Any]) -> str:
    return " or ".join(str(c) for c in codes)


def is_error_code(code: Any) -> bool:
    return str(code)[0] in "45"


ERROR_CODE_ON_CARD_REASON = (
    "This rule is about a request the normal run didn't send (it expects {codes}). "
    "Run a test that sends that request to check it."
)
LOAD_TEST_REASON = (
    "This test needs many requests or a slow reply, and Apitrek sends one request "
    "per test. Check it with a load tool."
)


# --- what a status rule is about -------------------------------------------------

# A method written in capitals names the request: "POST must return 201".
_HTTP_METHOD_RE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b")
# "Under a burst of 100 requests", "for 50 concurrent calls": many requests.
_MANY_REQUESTS_LOAD_RE = re.compile(
    r"\bburst|\bconcurren|\bparallel\b|\bflood|\brapid|\bunder\s+(?:heavy\s+)?load\b|"
    r"\b\d+\s+(?:\w+\s+){0,2}?(?:requests|calls)\b|\bmany\s+(?:requests|calls)\b",
    re.IGNORECASE,
)
# "Returns 201 when a user is created", "If the resource is unchanged the
# server returns 304": a condition on the request.
_REQUEST_CONDITION_CLAUSE_RE = re.compile(
    r"\b(?P<lead>when|whenever|if|unless)\s+(?P<clause>[^,;]*\S)", re.IGNORECASE)
_CLAUSE_SUBJECT_TAIL_RE = re.compile(
    r"(?:,|\s)+(?:then\s+)?(?:the\s+)?(?:server|api|endpoint|service|it|response)?\s*$",
    re.IGNORECASE)


def status_not_sent_reason(rule: str, codes: List[Any]) -> str:
    """Why a status rule about another request can't be judged on this run:
    the load-tool message for many requests, else "didn't send"."""
    if _MANY_REQUESTS_LOAD_RE.search(_blank_pattern(str(rule), _REASON_RE)):
        return LOAD_TEST_REASON
    return ERROR_CODE_ON_CARD_REASON.format(codes=codes_text(codes))


# Round 11: "… for valid postId values" on a run that sent a postId: the
# normal run is that case (the user's own request uses a valid value).
_VALID_SENT_VALUE_RE = re.compile(
    r"\s+for\s+(?:a\s+|an\s+|any\s+)?valid\s+['\"]?(?P<name>[A-Za-z_][\w-]*)['\"]?"
    r"(?:\s+(?:values?|ids?|parameters?|params?|inputs?))?(?=\s*(?:[.;,]|$))",
    re.IGNORECASE,
)


def without_sent_valid_value(rule: str, request_url: Optional[str]) -> str:
    """The rule without "for valid <name> (values)" when the request sent a
    non-empty <name> query parameter, else the rule unchanged."""
    match = _VALID_SENT_VALUE_RE.search(str(rule))
    if not match or not request_url:
        return str(rule)
    sent = dict(parse_qsl(urlsplit(str(request_url)).query, keep_blank_values=True))
    if not str(sent.get(match.group("name"), "")).strip():
        return str(rule)
    return str(rule)[:match.start()] + str(rule)[match.end():]


# Round 12: "… must return 200 for an existing numeric ID", "… for valid
# integer userId", "… for existing resources" describe the normal run: on a
# 2xx expectation it is judged against the baseline when that got 2xx.
_NORMAL_RUN_CLAUSE_RE = re.compile(
    r"\s+for\s+(?:an?\s+|any\s+|the\s+)?(?:existing|valid|known)\b"
    r"(?:\s+(?!(?:must|should|shall|will|returns?|responds?|gives?|is|are)\b)[\w'\"/-]+)*",
    re.IGNORECASE,
)


_CLAUSE_RANGE_RE = re.compile(
    r"\b(?:within|range|between|from|up\s+to|all|every|each)\b|\d", re.IGNORECASE)


# A parameter name in the clause ("valid integer userId"): the clause is the
# normal run only when that parameter was sent (round 11).
_CLAUSE_PARAM_RE = re.compile(r"\b(?:[a-z]+[A-Z]\w*|[A-Za-z]+_\w+)\b")


def _clause_kept(clause: str, request_url: Optional[str]) -> bool:
    if _CLAUSE_RANGE_RE.search(clause):
        return True
    names = _CLAUSE_PARAM_RE.findall(clause)
    if not names:
        return False
    sent = dict(parse_qsl(urlsplit(str(request_url or "")).query, keep_blank_values=True))
    return any(not str(sent.get(name, "")).strip() for name in names)


def without_normal_run_clause(rule: str, codes: List[Any], actual_status: Any,
                              request_url: Optional[str] = None) -> str:
    """The rule without "for (a/an/any) existing / valid / known …" when it
    expects only 2xx and the baseline got 2xx, else unchanged."""
    if actual_status is None or not 200 <= int(actual_status) < 300 or not codes:
        return str(rule)
    if not all(not isinstance(c, str) and 200 <= int(c) < 300 or c == "2xx" for c in codes):
        return str(rule)
    # "for any existing ID within 1-10 range" asks for many requests, not one.
    return _NORMAL_RUN_CLAUSE_RE.sub(
        lambda m: m.group(0) if _clause_kept(m.group(0), request_url) else "", str(rule))


def normal_run_clause(rule: str, codes: List[Any], request_url: Optional[str] = None) -> bool:
    """True when the rule has that clause and expects only 2xx (the export
    decides on the reply's status)."""
    return without_normal_run_clause(rule, codes, 200, request_url) != str(rule)


def status_scope_reason(rule: str, names: List[Any], codes: List[Any], assertion_card: bool,
                        request_method: Optional[str] = None,
                        request_url: Optional[str] = None,
                        actual_status: Any = None) -> Optional[str]:
    """Why a status check that ran doesn't answer the rule, or None.

    - The rule names another method ("POST must return 201" on a GET run).
    - On the normal run (an assertion card), any word beyond the status
      phrase: "for matching ETag", "for scenario: Create a user", "when a user
      is created" describe a request the run didn't send.
    """
    text = str(rule)
    method = str(request_method or "GET").upper()
    named = set(_HTTP_METHOD_RE.findall(_blank_pattern(text, _URL_RE)))
    if named and method not in named:
        return status_not_sent_reason(text, codes)
    text = without_sent_valid_value(text, request_url)
    text = without_normal_run_clause(text, codes, actual_status, request_url)
    if not assertion_card or leftover_text(text, names, "status", strict=True) is None:
        return None
    if leftover_text(text, names, "status") is not None:
        # Already left over without the case clause ("for any ID within
        # 1-10"): the caller's "Not checked" message says more.
        return None
    if _MANY_REQUESTS_LOAD_RE.search(_blank_pattern(text, _REASON_RE)):
        return LOAD_TEST_REASON
    condition = _REQUEST_CONDITION_CLAUSE_RE.search(_blank_pattern(text, _URL_RE))
    if condition:
        clause = condition.group("clause")
        verdict = _STATUS_PHRASE_RE.search(clause) or _VERDICT_RE.search(clause)
        if verdict:
            clause = clause[: verdict.start()]
        clause = _CLAUSE_SUBJECT_TAIL_RE.sub("", clause)
        if clause.strip():
            return _conditional_reason(condition.group("lead").lower(), clause)
    return status_not_sent_reason(text, codes)


# "Response status code is 200 for scenario: Valid GET request": the label of
# the test case the assertion came from.
_SCENARIO_LABEL_RE = re.compile(r"\s+for\s+scenario:.*$", re.IGNORECASE | re.DOTALL)


def without_scenario_label(rule: str) -> str:
    """The rule without its "for scenario: <title>" label (used when that
    test case sends the normal request)."""
    return _SCENARIO_LABEL_RE.sub("", str(rule))


# --- leading status conditions -----------------------------------------------

# "When 429 is returned, ...", "On 401 or 403, ...", "For 4xx responses, ...":
# the rest of the rule only applies to replies with that status. Matched only
# at the start of the rule, so a number elsewhere ("args.num == 123") is never
# read as a condition.
_CODE_TOKEN = r"(?:HTTP\s+)?(?:[1-5]\d{2}|[1-5]xx)\b"
_LEAD_WORD = (
    r"(?:a|an|the|http|status|code|response|reply|server|api|it|is|was|"
    r"returns?|returned|gets?|rate[ -]?limited|with)"
)
_STATUS_CONDITION_RE = re.compile(
    r"^\s*(?:when|if|on|for)\s+"
    r"(?:" + _LEAD_WORD + r"\s+)*\(?\s*"
    r"(?P<codes>" + _CODE_TOKEN + r"(?:\s*(?:,|/|\bor\b|\band\b)\s*" + _CODE_TOKEN + r")*)"
    r"\s*\)?"
    r"(?:\s+(?:is|are|was|gets?)\s+(?:returned|sent|received))?"
    r"(?:\s+(?:status(?:\s+codes?)?|codes?|responses?|replies|errors?))?"
    r"\s*(?:[,:;]|\bthen\b)\s*(?P<rest>\S.*)$",
    re.IGNORECASE | re.DOTALL,
)
_CODE_TOKEN_RE = re.compile(r"\b([1-5](?:\d{2}|xx))\b", re.IGNORECASE)


def status_condition(rule: str) -> Optional[Dict[str, Any]]:
    """Split a leading status condition off a rule, or return None.

    Returns ``{"codes": ["429"] / ["4xx"], "label": "429", "rest": "..."}``.
    """
    match = _STATUS_CONDITION_RE.match(str(rule))
    if not match:
        return None
    codes = []
    for token in _CODE_TOKEN_RE.findall(match.group("codes")):
        token = token.lower()
        if token not in codes:
            codes.append(token)
    rest = match.group("rest").strip()
    if not codes or not rest:
        return None
    return {"codes": codes, "label": " or ".join(codes), "rest": rest}


def status_matches_condition(status: Any, codes: List[str]) -> bool:
    """True when ``status`` matches one of the condition codes ("429", "4xx")."""
    text = str(status)
    for code in codes:
        if code.endswith("xx"):
            if len(text) == 3 and text[0] == code[0]:
                return True
        elif text == code:
            return True
    return False


def condition_skip_reason(label: str, status: Any) -> str:
    return (
        f"Only applies when the reply is {label}. "
        f"This reply was {status}, so it wasn't checked."
    )


# "a WWW-Authenticate header", "an error field": an unquoted name before
# header/field/key. Only read for the rest of a conditional rule, so rules
# without a status condition (and the exports) keep today's reading.
_NAMED_TARGET_RE = re.compile(
    r"\b(?:a|an|the)\s+([A-Za-z_][\w-]*)\s+(?:header|field|key|property)\b",
    re.IGNORECASE,
)
_NOT_A_NAME = set(_WRAPPER_PREFIXES) | {"valid", "required", "new", "custom", "same"}


def unquoted_named_target(rule: str) -> Optional[str]:
    match = _NAMED_TARGET_RE.search(str(rule))
    if not match or match.group(1).lower() in _NOT_A_NAME:
        return None
    return match.group(1)


# --- leading request conditions -----------------------------------------------

# "When If-None-Match is supplied ..., server must respond with 304": the rule
# only applies to a request that meets the condition, and an assertion card
# runs the plain request, so the run can't show the condition held. Checked
# after the status condition, so "When 429 is returned, ..." keeps its own
# handling.
_REQUEST_CONDITION_LEAD_RE = re.compile(r"^\s*(?:whenever|when|if|in case)\s+", re.IGNORECASE)
_THEN_RE = re.compile(r"\bthen\b", re.IGNORECASE)
_CONDITION_MESSAGE_LIMIT = 60


def _top_level_break(text: str) -> Optional[Tuple[int, int]]:
    """(start, end) of the first comma or "then" outside brackets, or None."""
    depth = 0
    for i, ch in enumerate(text):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(depth - 1, 0)
        elif depth == 0:
            if ch == ",":
                return i, i + 1
            match = _THEN_RE.match(text, i)
            if match and (i == 0 or not text[i - 1].isalnum()):
                return match.start(), match.end()
    return None


def request_condition(rule: str) -> Optional[str]:
    """The leading request condition of a rule, as written, or None."""
    text = str(rule)
    lead = _REQUEST_CONDITION_LEAD_RE.match(text)
    if not lead:
        return None
    rest = text[lead.end():]
    split = _top_level_break(rest)
    if split is None:
        return None
    condition = rest[: split[0]].strip()
    if not condition or not rest[split[1]:].strip():
        return None
    return condition


def request_condition_reason(condition: str) -> str:
    text = " ".join(condition.split()).rstrip(" .")
    if len(text) > _CONDITION_MESSAGE_LIMIT:
        cut = text[:_CONDITION_MESSAGE_LIMIT].rsplit(" ", 1)[0]
        text = cut.rstrip(" ,.;:") + "…"
    return (
        f"Only applies when {text}. Apitrek can't tell if this run met that, "
        "so it wasn't checked."
    )


# --- conditions anywhere in the rule ------------------------------------------

# "unless …", "except …", "only if …", "provided that …", "as long as …" make
# a rule conditional wherever they appear. A mid-sentence "when …" / "if …"
# counts only BEFORE the verdict ("Server, when the token is expired, must
# return 401"); after it, it just describes the case ("must return 404 when
# the user does not exist") and the status is still checked.
_ANYWHERE_CONDITION_RE = re.compile(
    r"\b(?P<kw>unless|except(?:\s+(?:when|if|for))?|only\s+if|only\s+when|provided\s+that|"
    r"as\s+long\s+as)\b\s*(?P<clause>[^,;]*)",
    re.IGNORECASE,
)
_VERDICT_RE = re.compile(
    r"\b(?:must|should|shall|needs?\s+to|ha(?:s|ve)\s+to|(?:is|are)\s+required\s+to|"
    r"will|cannot|can't|returns?|responds?|rejects?)\b",
    re.IGNORECASE,
)
_MID_CONDITION_RE = re.compile(r"\b(?:when(?:ever)?|if)\s+(?P<clause>[^,;]*)", re.IGNORECASE)


def _trim_clause(text: str) -> str:
    text = " ".join(str(text).split()).rstrip(" .,;:")
    if len(text) > _CONDITION_MESSAGE_LIMIT:
        cut = text[:_CONDITION_MESSAGE_LIMIT].rsplit(" ", 1)[0]
        text = cut.rstrip(" ,.;:") + "…"
    return text


def _conditional_reason(lead: str, clause: str) -> str:
    if lead == "unless":
        return (
            f"Doesn't apply once {_trim_clause(clause)}. Apitrek can't tell if this run "
            "met that, so it wasn't checked."
        )
    return (
        f"Only applies {lead} {_trim_clause(clause)}. Apitrek can't tell if this run "
        "met that, so it wasn't checked."
    )


# "after 100 requests", "once the limit is reached", "until …": a condition on
# the run, read on the whole part before its left-over words are counted.
_LATE_CONDITION_RE = re.compile(r"\b(?P<kw>once|after|until)\s+(?P<clause>[^,;]*\S)", re.IGNORECASE)


def late_condition_reason(rule: str) -> Optional[str]:
    """The condition message for "once/after/until …", or None."""
    match = _LATE_CONDITION_RE.search(_blank_pattern(str(rule), _URL_RE))
    if not match:
        return None
    return _conditional_reason(match.group("kw").lower(), match.group("clause"))


def inline_condition_reason(rule: str) -> Optional[str]:
    """Not-verifiable reason for a condition anywhere in the rule, or None."""
    text = _blank_pattern(str(rule), _URL_RE)
    match = _ANYWHERE_CONDITION_RE.search(text)
    if match and match.group("clause").strip():
        kw = " ".join(match.group("kw").lower().split())
        lead = {"only if": "when", "only when": "when", "provided that": "when",
                "as long as": "when"}.get(kw, kw)
        return _conditional_reason(lead, match.group("clause"))
    verdict = _VERDICT_RE.search(text)
    if verdict:
        for cond in _MID_CONDITION_RE.finditer(text, 0, verdict.start()):
            if cond.start() > 0 and cond.group("clause").strip():
                clause = cond.group("clause")
                stop = _VERDICT_RE.search(clause)
                if stop:
                    clause = clause[: stop.start()]
                if clause.strip():
                    return _conditional_reason("when", clause)
    return None


# --- rules with several checks --------------------------------------------------

AMBIGUOUS_COMPOUND_REASON = (
    "This rule checks more than one field, and it isn't clear which check "
    "belongs to which field, so it wasn't checked."
)

# "'a' must be X and 'b' must be Y", "'a' must be X, 'b' must be Y".
_AND_RE = re.compile(r"\s*,\s*(?:and\s+)?|\s+and\s+", re.IGNORECASE)
_CLAUSE_VERB_RE = re.compile(r"\b(?:must|should|is|are|be|has|have|contains?|equals?)\b", re.IGNORECASE)


def _split_top_level(text: str, sep: str) -> List[str]:
    """Split on ``sep`` outside quotes and brackets."""
    parts, depth, quote, current = [], 0, None, []
    for ch in text:
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(depth - 1, 0)
        elif ch == sep and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(ch)
    parts.append("".join(current))
    return [p.strip() for p in parts if p.strip()]


def _field_tokens(part: str) -> List[str]:
    """Quoted names that read as fields (not the expected value)."""
    contains = contains_rule(part)
    if contains:
        return [contains[0]]
    keys = keys_rule(part)
    if keys:
        return [keys["field"]] if keys["field"] else []
    if each_type_pairs(part):
        return []
    header = header_value_rule(part)
    if header:
        return [header["name"]]
    equality = _equality_span(part)
    names = []
    for match in _QUOTED_RE.finditer(part):
        if equality and match.start() >= equality[1]:
            continue
        token = match.group(1).strip()
        if _IDENTIFIER_RE.match(token) and not _is_not_a_field(token) and token not in names:
            names.append(token)
    return names


def _split_on_and(part: str) -> Optional[List[str]]:
    """Split "'a' must be X and 'b' must be Y" (or ", ") into its two checks, or None."""
    for match in _AND_RE.finditer(part):
        left, right = part[: match.start()], part[match.end():]
        if (_QUOTED_RE.search(left) and _QUOTED_RE.search(right)
                and _CLAUSE_VERB_RE.search(left) and _CLAUSE_VERB_RE.search(right)
                and _field_tokens(left) and _field_tokens(right)):
            return [left.strip(), right.strip()]
    return None


_STATUS_JOIN_RE = re.compile(r"\s*,\s*(?:and\s+)?|\s+and\s+", re.IGNORECASE)


def _is_status_part(text: str) -> bool:
    return bool(status_code_rule(text) or negated_status_codes(text))


def _split_status_and_field(part: str) -> Optional[List[str]]:
    """"Status code is 200 and 'name' must not be empty": a status check and
    a field check joined by "and" or "," are two checks, like ";"."""
    for match in _STATUS_JOIN_RE.finditer(part):
        left, right = part[: match.start()].strip(), part[match.end():].strip()
        if not left or not right:
            continue
        for status_side, other in ((left, right), (right, left)):
            if _is_status_part(status_side) and not _is_status_part(other) \
                    and _ANY_CODE_RE.search(status_side) and not _ANY_CODE_RE.search(other) \
                    and rule_field_and_value(other)[0] is not None:
                return [left, right]
    return None


def split_rule(rule: str) -> Optional[List[str]]:
    """The separate checks in a rule, or None when they can't be told apart.

    Parts are split on ";" and then on " and " between two quoted fields
    that each carry their own check. A part that still names two different
    fields is ambiguous: no part's check is ever applied to another field.
    """
    out: List[str] = []
    for part in _split_top_level(str(rule), ";"):
        pieces = _split_status_and_field(part) or _split_on_and(part) or [part]
        for piece in pieces:
            if len(_field_tokens(piece)) > 1:
                return None
            out.append(piece)
    return out or [str(rule)]


# --- format rules -------------------------------------------------------------

_FORMAT_WORD_RE = re.compile(
    r"\b(?:match(?:es|ing)?|pattern|regex|regexp|format(?:ted)?|conform(?:s|ing)?\s+to)\b", re.IGNORECASE)
_VALID_RE = re.compile(r"\bvalid\b", re.IGNORECASE)
# "ISO 8601", "ISO-8601", "ISO date", "ISO datetime" name a format on their own.
_ISO_WORDING_RE = re.compile(r"\biso(?:[ -]?8601|\s+date(?:time)?)\b", re.IGNORECASE)
# Standard names that say which format, with or without a format word:
# "RFC 5322" (email), "RFC 3339"/"ISO 8601" (date), "RFC 3986" (URL), "UUID v4".
_STANDARD_NAME_RE = re.compile(
    r"\brfc[ -]?(?:5322|3339|3986)\b|\bstandard\s+e-?mail\b|\buuid[ -]?v?4\b", re.IGNORECASE)
_KNOWN_FORMATS = (
    ("email", re.compile(r"\be-?mail\b|\brfc[ -]?5322\b", re.IGNORECASE),
     re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")),
    ("UUID v4", re.compile(r"\buuid[ -]?v?4\b", re.IGNORECASE),
     re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$")),
    ("UUID", re.compile(r"\b(?:uuid|guid)\b", re.IGNORECASE),
     re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")),
    ("URL", re.compile(r"\b(?:url|uri)\b|\brfc[ -]?3986\b", re.IGNORECASE),
     re.compile(r"^https?://\S+$", re.IGNORECASE)),
    ("ISO date", re.compile(r"\b(?:iso(?:[ -]?8601)?|date(?:time)?|timestamp)\b|\brfc[ -]?3339\b",
                            re.IGNORECASE),
     re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$")),
)
_FORMAT_NAME_RE = re.compile(
    r"(?:match(?:es|ing)?|be|in|follows?|use)\s+(?:the\s+|a\s+|an\s+|standard\s+|valid\s+|in\s+)*"
    r"(?P<name>[^,;()'\"]+?)\s+(?:format|pattern|regex|regexp)\b",
    re.IGNORECASE,
)
_VALID_NAME_RE = re.compile(r"\bvalid\s+(?P<name>[A-Za-z][\w.+-]*(?:\s+address)?)", re.IGNORECASE)


def format_rule(rule: str, type_words) -> Optional[Dict[str, Any]]:
    """The format a rule asks for, or None when it asks for none.

    Returns ``{"name": "email", "pattern": compiled}`` for a known format and
    ``{"name": "E.164", "pattern": None}`` for one Apitrek can't check.
    "valid integer" is a type rule, not a format rule.
    """
    text = _blank_spans(str(rule), [(m.start(), m.end()) for m in _QUOTED_RE.finditer(str(rule))])
    has_format = bool(_FORMAT_WORD_RE.search(text) or _ISO_WORDING_RE.search(text)
                      or _STANDARD_NAME_RE.search(text))
    if not has_format and _VALID_RE.search(text):
        low = text.lower()
        has_format = not any(f"valid {word}" in low for word in type_words)
    if not has_format:
        return None
    for name, finder, pattern in _KNOWN_FORMATS:
        if finder.search(text):
            return {"name": name, "pattern": pattern}
    named = _FORMAT_NAME_RE.search(text) or _VALID_NAME_RE.search(text)
    name = " ".join(named.group("name").split()) if named else "expected"
    return {"name": name, "pattern": None}


# --- normalizing ----------------------------------------------------------------

# U+2010..U+2015 hyphens and dashes and U+2212 minus read as "-"; non-breaking
# spaces as a space. "non‑empty" (U+2011) is "non-empty".
_DASHES_RE = re.compile("[‐‑‒–—―−]")
_NBSP_RE = re.compile("[   ]")
# "each item's 'userId'": the possessive is dropped so "'s '" isn't read as a
# quoted token.
_POSSESSIVE_RE = re.compile(r"(?<=\w)['’]s\b")


_SMART_SINGLE_RE = re.compile("[\u2018\u2019\u201a\u201b\u2032]")
_SMART_DOUBLE_RE = re.compile("[\u201c\u201d\u201e\u201f\u2033]")
# "(e.g., Authorization)", "(i.e. the id)", "(etc.)": examples, never fields.
_EXAMPLE_ASIDE_RE = re.compile(r"\s*\(\s*(?:e\.\s?g\.?|i\.\s?e\.?|etc\.?)[^)]*\)", re.IGNORECASE)


# "… an ETag header for caching": a trailing purpose, not a condition.
_PURPOSE_RE = re.compile(
    r"\s+for\s+(?:caching|cache\s+validation|security|performance|compatibility|debugging|"
    r"tracing|monitoring|auditing|logging|observability|analytics)\b(?=\s*[.;]?\s*$)",
    re.IGNORECASE,
)


# "…; any deviation should cause the test to fail": says what a failing
# check means, not a failure scenario.
_DEVIATION_RE = re.compile(
    r"\s*[;,.]?\s*any\s+deviation\s+(?:should\s+(?:cause\s+the\s+test\s+to\s+fail|fail\s+the\s+test)|"
    r"(?:is|counts\s+as|means)\s+(?:a\s+)?(?:test\s+)?failure)"
    r"\s*\.?\s*$",
    re.IGNORECASE,
)


# Round 11: "userId of every item equals 1" is "each item: userId equals 1".
# Generic words ("the value of every item") are left alone.
_OF_EVERY_ITEM_RE = re.compile(
    r"^\s*(?:the\s+)?(?P<field>'[^']+'|\"[^\"]+\"|(?!(?:values?|fields?|type|length|size|"
    r"count|number)\b)[A-Za-z_][\w.]*)(?:\s+(?:field|property|attribute|key))?\s+of\s+"
    r"(?:each|every)\s+(?:items?|objects?|entry|entries|elements?|records?)\b\s*(?P<rest>\S.*)$",
    re.IGNORECASE | re.DOTALL,
)


def normalize_rule(rule: Any) -> str:
    """The one cleanup every rule gets before any parsing (runner, grounding
    and exports): Unicode hyphens and dashes become "-", non-breaking spaces
    a space, smart quotes plain quotes; possessives and "(e.g. …)" asides
    are dropped."""
    text = _DASHES_RE.sub("-", str(rule))
    text = _NBSP_RE.sub(" ", text)
    text = _POSSESSIVE_RE.sub("", text)
    text = _SMART_SINGLE_RE.sub("'", text)
    text = _SMART_DOUBLE_RE.sub('"', text)
    text = _EXAMPLE_ASIDE_RE.sub("", text)
    text = _DEVIATION_RE.sub("", text)
    text = _PURPOSE_RE.sub("", text)
    return _OF_EVERY_ITEM_RE.sub(r"each item: \g<field> \g<rest>", text)


# --- rules that describe another scenario --------------------------------------

# "schema validation fails due to missing 'email'", "simulate a mock server":
# the rule describes a failure or a made-up server, not the reply this run got.
_FAILURE_SCENARIO_RE = re.compile(
    r"\b(?:missing|fails?|failure|failed|due\s+to|error\s+reported|simulat\w*|mock\w*)\b",
    re.IGNORECASE,
)
FAILURE_SCENARIO_REASON = (
    "This rule describes a failure or a made-up server, not the reply this run got, "
    "so it wasn't checked."
)


_MOCK_SCENARIO_RE = re.compile(r"\b(?:simulat\w*|mock\w*)\b", re.IGNORECASE)


def failure_scenario_reason(rule: str, assertion_card: bool = True) -> Optional[str]:
    """On an assertion card (the plain request) any failure wording counts. A
    test card sends its own scenario ("Requests with a missing token must
    return 401"), so there only a simulated or mocked server counts."""
    text = _blank_spans(str(rule), [(m.start(), m.end()) for m in _QUOTED_RE.finditer(str(rule))])
    pattern = _FAILURE_SCENARIO_RE if assertion_card else _MOCK_SCENARIO_RE
    return FAILURE_SCENARIO_REASON if pattern.search(text) else None


# "for invalid inputs", "malformed requests", "wrong user IDs": a request the
# plain run (an assertion card) never sent.
_BAD_INPUT_RE = re.compile(
    r"\b(?:invalid|bad|malformed|wrong)\s+(?:[A-Za-z_]\w*\s+)?(?:inputs?|requests?|ids?)\b",
    re.IGNORECASE,
)
BAD_INPUT_ON_CARD_REASON = (
    "This rule is about a request the normal run didn't send. "
    "Run a test that sends that request to check it."
)


def bad_input_reason(rule: str) -> Optional[str]:
    return BAD_INPUT_ON_CARD_REASON if _BAD_INPUT_RE.search(str(rule)) else None


# --- "response.schema", "response.structure" ---------------------------------

SCHEMA_WORDS = {"schema", "structure", "format", "shape"}
SCHEMA_REASON = "This rule compares with a schema, and no schema was given, so it wasn't checked."


# --- "contains only these keys" / "contains the keys a, b, c" -------------------

_KEY_NOUN = r"(?:keys?|fields?|properties|property|attributes?)"
_KEYS_EXACT_RE = re.compile(
    r"\b(?:contains?|has|have|includes?|returns?)\s+(?:only|exactly)\s+(?:the\s+)?"
    r"(?:(?:following|top[- ]level)\s+)*(?:" + _KEY_NOUN + r"\s*)?:?\s*(?P<names>.+)$"
    r"|\bno\s+other\s+" + _KEY_NOUN + r"\s+(?:than|except|besides|but)\s+(?P<names2>.+)$",
    re.IGNORECASE,
)
_KEYS_SUBSET_RE = re.compile(
    r"\b(?:contains?|has|have|includes?|returns?)\s+(?:all\s+)?(?:of\s+)?(?:the\s+)?"
    r"(?:(?:following|required|top[- ]level)\s+)*(?:keys|fields|properties|attributes)\s*:?\s*(?P<names>.+)$",
    re.IGNORECASE,
)
_KEY_NAME_SPLIT_RE = re.compile(r"\s*(?:,|;|\band\b|&)\s*", re.IGNORECASE)


def _key_names(text: str) -> Optional[List[str]]:
    names = []
    for piece in _KEY_NAME_SPLIT_RE.split(text.strip().rstrip(".")):
        piece = piece.strip().strip("'\"`").strip()
        if not piece:
            continue
        if not _IDENTIFIER_RE.match(piece) or "." in piece:
            return None
        names.append(piece)
    return names or None


def keys_rule(rule: str) -> Optional[Dict[str, Any]]:
    """{"field", "names", "exact"} for "<field> contains only a and b" (exact)
    or "contains (all) the keys a, b, c" (all must exist). Field None means
    the top-level object."""
    text = str(rule)
    match = _KEYS_EXACT_RE.search(text)
    exact = True
    if not match:
        match = _KEYS_SUBSET_RE.search(text)
        exact = False
    if not match:
        return None
    # "should not include field 'secret'" is an absence rule.
    if _NEGATED_TAIL_RE.search(text[: match.start()].rstrip()):
        return None
    names = _key_names(match.group("names") or match.groupdict().get("names2") or "")
    if not names:
        return None
    left = text[: match.start()]
    field, _value = rule_field_and_value(left)
    if field is None:
        bare = _COUNT_BARE_FIELD_RE.match(left)
        if bare and bare.group("name").lower() not in (_FILLER_NAMES | _QUANTIFIERS | {"the"}) \
                and not _is_not_a_field(bare.group("name")):
            field = bare.group("name")
    if field is not None and unwrap_field_path(field) is None and field.lower() in _WRAPPER_PREFIXES:
        field = None
    if field is None and left.strip() and not _TOP_LEVEL_SUBJECT_RE.match(left):
        return None
    return {"field": field, "names": names, "exact": exact}


# --- "exactly / only the fields a, b" on an object or every item ----------------------

_KEY_NOUN = r"(?:fields?|keys?|properties|attributes)"
_KEY_SET_RE = re.compile(
    r"(?:\b(?:exactly|only)\s+(?:(?:the|these|following)\s+)*" + _KEY_NOUN + r"\s*:?\s*(?P<a>.+?)"
    r"|\b(?:the\s+)?" + _KEY_NOUN + r"\s*:?\s*(?P<b>.+?)\s*,?\s+and\s+"
    r"(?:nothing\s+else|no\s+other\s+" + _KEY_NOUN + r")"
    r"|\bno\s+other\s+" + _KEY_NOUN + r"\s+(?:than|besides|except)\s+(?P<c>.+?))"
    r"\s*\.?\s*$",
    re.IGNORECASE,
)
_KEY_SET_ITEM_RE = re.compile(
    r"^['\"]?(?P<name>[A-Za-z_]\w*)['\"]?(?:\s*\(\s*(?P<type>[A-Za-z]+)\s*\))?$")
_KEY_SET_TYPES = {"int": "integer", "integer": "integer", "str": "string", "string": "string",
                  "number": "number", "float": "number", "double": "number", "decimal": "number",
                  "bool": "boolean", "boolean": "boolean", "array": "array", "list": "array",
                  "object": "object"}
# The words a key-set rule may open with: "Response (body) must be a (JSON)
# array where each item contains", "the response object has", "every object
# must have".
_KEY_SET_LEAD_WORDS = {
    "response", "body", "json", "the", "a", "an", "must", "should", "shall", "will", "be", "is",
    "are", "array", "list", "where", "in", "which", "each", "every", "all", "item", "items",
    "element", "elements", "object", "objects", "entry", "entries", "record", "records",
    "contain", "contains", "include", "includes", "have", "has", "of", "with", "returned",
    "reply", "payload", "data",
}
_KEY_SET_EACH_RE = re.compile(
    r"\b(?:array|list|each|every|all)\b|\b(?:items|elements|objects|entries|records)\b",
    re.IGNORECASE)
# "…; additional fields are allowed": the rule says both.
_KEY_SET_OPEN_RE = re.compile(
    r"\b(?:additional|other|extra|more)\s+" + _KEY_NOUN + r"\s+(?:are|is|may\s+be)\s+"
    r"(?:allowed|permitted|fine|ok(?:ay)?|accepted|optional)\b"
    r"|\bmay\s+(?:also\s+)?(?:contain|include|have)\s+(?:other|additional|extra|more)\b",
    re.IGNORECASE)
KEY_SET_CONTRADICTS_REASON = (
    "This rule asks for exactly these fields and also allows others, so it needs a manual look."
)


def key_set_rule(rule: str) -> Optional[Dict[str, Any]]:
    """{"names", "types", "each"} for "each item contains exactly the fields
    id (integer) and name (string)", "the response must contain the fields
    id, name and nothing else"; {"contradicts": True} when the rule also
    allows other fields. None for anything else, and for an object rule
    without types that ``keys_rule`` already reads ("only the keys a, b")."""
    text = str(rule)
    if _KEY_SET_OPEN_RE.search(text) and re.search(r"\b(?:exactly|only)\b", text, re.IGNORECASE):
        return {"contradicts": True}
    match = _KEY_SET_RE.search(text)
    if not match:
        return None
    listed = match.group("a") or match.group("b") or match.group("c") or ""
    lead = text[: match.start()]
    words = [w.lower() for w in re.findall(r"[A-Za-z_]\w*", lead)]
    if any(w not in _KEY_SET_LEAD_WORDS for w in words):
        return None
    names: List[str] = []
    types: Dict[str, str] = {}
    for token in re.split(r"\s*(?:,|;|&|\band\b)\s*", listed.strip().rstrip(".")):
        if not token:
            continue
        item = _KEY_SET_ITEM_RE.match(token.strip())
        if not item:
            return None
        names.append(item.group("name"))
        if item.group("type"):
            kind = _KEY_SET_TYPES.get(item.group("type").lower())
            if kind is None:
                return None
            types[item.group("name")] = kind
    if not names:
        return None
    each = bool(_KEY_SET_EACH_RE.search(lead))
    if not each and not types and keys_rule(text) is not None:
        return None
    return {"names": names, "types": types, "each": each}


# --- "response is a JSON array" ---------------------------------------------------

_JSON_SHAPE_RE = re.compile(
    r"^\s*(?:the\s+)?(?:(?:response(?:\s+body)?|body|it|result)\s+)?"
    r"(?:is|must\s+be|should\s+be|shall\s+be|will\s+be|returns?|must\s+return)\s+"
    r"(?:a\s+|an\s+)?(?:valid\s+)?(?:json\s+)?(?P<kind>array|list|object)\b\s*\.?\s*$",
    re.IGNORECASE,
)


def json_shape_rule(rule: str) -> Optional[str]:
    """"array" or "object" for "Response is a JSON array", or None."""
    match = _JSON_SHAPE_RE.match(str(rule))
    if not match:
        return None
    return "object" if match.group("kind").lower() == "object" else "array"


# --- Content-Type ---------------------------------------------------------------

_MEDIA = r"(?P<v>[\w.+-]+/[\w.+-]+(?:\s*;\s*[\w-]+\s*=\s*[\w.-]+)?)"
_CONTENT_TYPE_RE = re.compile(
    r"\bcontent[- ]type['\"]?(?:\s+(?:response|reply))?(?:\s+header)?\s+(?:(?:must|should|shall|will)\s+)?"
    r"(?:be|is|equals?|equal\s+to|matches?|starts?\s+with)\s+(?:to\s+)?['\"]?" + _MEDIA
    + r"|['\"]content[- ]type\s*:\s*" + _MEDIA.replace("?P<v>", "?P<v2>") + r"\s*['\"]",
    re.IGNORECASE,
)


def content_type_rule(rule: str) -> Optional[str]:
    """The media type a Content-Type rule expects ("application/json", or with
    its charset when the rule names one), or None."""
    match = _CONTENT_TYPE_RE.search(str(rule))
    if not match:
        return None
    return " ".join((match.group("v") or match.group("v2")).split())


def _media_parts(value: str) -> Tuple[str, str]:
    media, _, params = str(value).partition(";")
    return media.strip().lower(), re.sub(r"\s+", "", params).lower()


def content_type_matches(actual: Any, expected: str) -> bool:
    """Case is ignored; without a charset in the rule only the media type counts."""
    want_media, want_params = _media_parts(expected)
    got_media, got_params = _media_parts(actual)
    if want_media != got_media:
        return False
    return not want_params or want_params == got_params


# --- "each item contains integer id" --------------------------------------------

# Describing words before a field name ("non-empty", "valid", "required") add
# their own check; they are never the field.
_DESCRIBING = r"(?:non-?empty|valid|required|unique|positive|mandatory)"
_EACH_FIELD_RE = re.compile(
    r"\s+(?:has|have|contains?|includes?|with)\s+(?:an?\s+)?(?:the\s+)?"
    r"(?:" + _DESCRIBING + r"\s+)*"
    r"(?:(?:string|integer|number|boolean|array|object|numeric)\s+)?"
    r"(?:(?:field|key|property)\s+)?['\"]?(?P<name>[A-Za-z_]\w*)['\"]?"
    r"(?P<tail>\s+(?:(?:exactly|precisely)\s+)?"
    r"(?:(?:equal\s+to|==|=|of|with\s+(?:a\s+)?value(?:\s+of)?)\s*)?"
    r"(?P<value>-?\d+(?:\.\d+)?)(?![\w.%]))?",
    re.IGNORECASE,
)


def each_item_field(rule: str) -> Optional[str]:
    """The field an "each item has <type> <name>" rule names, or None."""
    text = str(rule)
    match = _EACH_RE.search(text)
    if not match:
        return None
    named = _EACH_FIELD_RE.match(text, match.end())
    if not named:
        return None
    name = named.group("name")
    # "body" is a real field of a list item (posts, comments), not "response body".
    if name.lower() in ((_FILLER_NAMES - {"body"}) | _QUANTIFIERS | {"type", "field", "key", "property"}):
        return None
    return name


def each_item_value(rule: str) -> Optional[str]:
    """The value an "each item has postId 1" rule compares with, or None."""
    text = str(rule)
    match = _EACH_RE.search(text)
    named = _EACH_FIELD_RE.match(text, match.end()) if match else None
    return named.group("value") if named else None


# "For every object in the array, the userId value must …": the name before
# "value"/"field" in an each-item rule.
_THE_FIELD_VALUE_RE = re.compile(r"\bthe\s+([A-Za-z_]\w*)\s+(?:value|field)\b", re.IGNORECASE)


def each_named_field(rule: str) -> Optional[str]:
    match = _THE_FIELD_VALUE_RE.search(str(rule))
    if not match or match.group(1).lower() in (_FILLER_NAMES | _QUANTIFIERS):
        return None
    return match.group(1)


# --- a header with a value: "'Content-Type' header matching 'application/json'" ---

_HEADER_VALUE_RE = re.compile(
    r"(?:['\"](?P<q>[A-Za-z][\w-]*)['\"]|(?P<u>[A-Za-z][\w]*(?:-[A-Za-z][\w]*)+|[A-Z][A-Za-z]+))"
    r"\s+header\s+(?:value\s+)?(?:(?:must|should|shall)\s+(?:be\s+)?)?"
    r"(?P<verb>matching|matches|match|containing|equal\s+to|equals?|is|set\s+to|of|"
    r"with\s+(?:a\s+|the\s+)?value(?:\s+of)?)\s+['\"](?P<v>[^'\"]+)['\"]",
    re.IGNORECASE,
)


def header_value_rule(rule: str) -> Optional[Dict[str, str]]:
    """{"name", "mode", "value"} for a header rule with a value to compare:
    "matching"/"containing" → "contains" (case ignored), "equal to"/
    "equals"/"is"/"set to"/"of" → "exact". None otherwise."""
    match = _HEADER_VALUE_RE.search(str(rule))
    if not match:
        return None
    verb = match.group("verb").lower()
    mode = "contains" if verb.startswith(("match", "contain")) else "exact"
    return {"name": match.group("q") or match.group("u"), "mode": mode, "value": match.group("v")}


def header_value_matches(name: str, actual: Any, rule: Dict[str, str]) -> bool:
    """Case is ignored; for Content-Type the "; charset=…" part is ignored
    unless the rule names it."""
    got = str(actual).strip()
    want = rule["value"].strip()
    if str(name).lower() == "content-type" and ";" not in want:
        got = got.split(";", 1)[0].strip()
    if rule["mode"] == "contains":
        return want.lower() in got.lower()
    return re.sub(r"\s+", "", got).lower() == re.sub(r"\s+", "", want).lower()


# --- a rule that is only a field path: "args.age_not_present" ---------------------

_PATH_ONLY_RE = re.compile(r"^\s*(?P<p>[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*\.?\s*$")
_ABSENT_SUFFIX_RE = re.compile(r"_(?:not_present|absent|missing|not_exists|should_not_exist)$", re.IGNORECASE)
_PRESENT_SUFFIX_RE = re.compile(r"_(?:is_present|present|exists)$", re.IGNORECASE)


def path_only_rule(rule: str) -> Optional[Dict[str, str]]:
    """{"mode": "absent"|"present"|"bare", "path", "token"} when the whole
    rule is a snake_case or dotted field path, else None."""
    match = _PATH_ONLY_RE.match(str(rule))
    if not match:
        return None
    token = match.group("p")
    if "_" not in token and "." not in token:
        return None
    for mode, pattern in (("absent", _ABSENT_SUFFIX_RE), ("present", _PRESENT_SUFFIX_RE)):
        if pattern.search(token):
            return {"mode": mode, "path": pattern.sub("", token), "token": token}
    return {"mode": "bare", "path": token, "token": token}


def bare_path_reason(path: str) -> str:
    return (f'"{path}" looks like a field name, but it isn\'t in the reply and the rule says '
            "nothing else, so it needs a manual look.")


# --- "when present" ------------------------------------------------------------------

# "args.age must be a numeric string when present": the check applies only
# when the field is there.
_WHEN_PRESENT_RE = re.compile(
    r"\s*,?\s*\b(?:when|if)\s+(?:it\s+is\s+|it's\s+)?(?:present|provided|set|given|included)\b",
    re.IGNORECASE,
)


def split_when_present(rule: str) -> Tuple[str, bool]:
    """(rule without "when present", True) or (rule, False)."""
    text = str(rule)
    stripped = _WHEN_PRESENT_RE.sub("", text, count=1)
    return (stripped, True) if stripped != text else (text, False)


def when_present_reason(field: str) -> str:
    return (f"Only applies when field '{field}' is present, and it isn't in this reply, "
            "so it wasn't checked.")


_NUMERIC_STRING_RE = re.compile(r"\bnumeric\s+string\b", re.IGNORECASE)
_NUMERIC_TEXT_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def rule_wants_numeric_string(rule: str) -> bool:
    return bool(_NUMERIC_STRING_RE.search(str(rule)))


def is_numeric_string(value: Any) -> bool:
    return isinstance(value, str) and bool(_NUMERIC_TEXT_RE.match(value.strip()))


# --- "each item contains integer id, string name, ..." ---------------------------

_TYPE_ALIASES = {
    "integer": "integer", "int": "integer", "number": "number", "string": "string",
    "str": "string", "boolean": "boolean", "bool": "boolean", "array": "array",
    "list": "array", "object": "object",
}
_TYPE_NAME = r"(?:integer|int|number|string|str|boolean|bool|array|list|object)"
_PAIR_FIELD = r"['\"]?(?P<{n}>[A-Za-z_]\w*)['\"]?"
_PAIR_PATTERNS = (
    # integer id / an integer 'id' / string name (valid email)
    re.compile(r"^(?:an?\s+)?(?P<ne>non-?empty\s+)?(?P<t>" + _TYPE_NAME + r")\s+(?:field\s+)?"
               + _PAIR_FIELD.format(n="f") + r"(?:\s*\((?P<x>[^)]*)\))?$", re.IGNORECASE),
    # id (integer) / email (valid email)
    re.compile(r"^" + _PAIR_FIELD.format(n="f") + r"\s*\((?P<x>[^)]*)\)$", re.IGNORECASE),
    # id: integer / id of type integer / id as an integer
    re.compile(r"^" + _PAIR_FIELD.format(n="f") + r"\s*(?::|\s+of\s+type|\s+as\s+an?)\s*(?P<t>"
               + _TYPE_NAME + r")$", re.IGNORECASE),
)
# "valid email": a field whose name says its format.
_FIELD_FORMATS = {"email": "email", "url": "url", "uri": "url", "website": "url", "link": "url",
                  "homepage": "url", "date": "date", "uuid": "uuid", "guid": "uuid"}
_VALID_FIELD_PIECE_RE = re.compile(
    r"^(?:an?\s+)?valid\s+['\"]?(?P<f>" + "|".join(_FIELD_FORMATS) + r")['\"]?$", re.IGNORECASE)
# The list runs to the end of its sentence; anything after is left over.
# "exactly"/"only" are not checked here, so they stay left over too.
_PAIR_LIST_RE = re.compile(
    r"^\s+(?:has|have|contains?|includes?|with)\s+(?:(?:exactly|only)\s+)?(?:the\s+)?"
    r"(?:following\s+)?(?:(?:fields?|keys?|properties)\s*:?\s*)?(?P<list>[^;]+?)(?:\.\s|\.?\s*$)",
    re.IGNORECASE,
)
_PAIR_SPLIT_RE = re.compile(r"\s*,\s*(?:and\s+)?|\s+and\s+", re.IGNORECASE)


def each_type_pairs(rule: str) -> Optional[List[Dict[str, Any]]]:
    """[{"field", "type", "format"}] for "each item contains integer postId,
    integer id, string name, email (valid email)": every type goes with its
    own field. None unless every piece of the list is such a pair and there
    are at least two."""
    text = str(rule)
    match = _EACH_RE.search(text)
    if not match:
        return None
    listed = _PAIR_LIST_RE.match(text[match.end():])
    if not listed:
        return None
    pairs = []
    for piece in _PAIR_SPLIT_RE.split(listed.group("list")):
        piece = piece.strip()
        if not piece:
            continue
        valid_field = _VALID_FIELD_PIECE_RE.match(piece)
        if valid_field:
            # "valid email", "a valid website": the field's own format.
            fmt = format_rule(f"valid {_FIELD_FORMATS[valid_field.group('f').lower()]}",
                              tuple(_TYPE_ALIASES))
            pairs.append({"field": valid_field.group("f"), "type": None, "format": fmt,
                          "non_empty": False})
            continue
        for pattern in _PAIR_PATTERNS:
            found = pattern.match(piece)
            if found:
                break
        else:
            return None
        groups = found.groupdict()
        type_word = groups.get("t")
        non_empty = bool(groups.get("ne"))
        aside = (groups.get("x") or "").strip()
        fmt = None
        aside_ne = re.match(r"^non-?empty\s+(.+)$", aside, re.IGNORECASE)
        if aside_ne:
            # "title (non-empty string)"
            non_empty, aside = True, aside_ne.group(1).strip()
        if aside:
            if aside.lower() in _TYPE_ALIASES and not type_word:
                type_word = aside
            else:
                fmt = format_rule(f"valid {aside}", tuple(_TYPE_ALIASES))
                if fmt is None or fmt["pattern"] is None:
                    return None
        if not type_word and fmt is None:
            return None
        pairs.append({"field": found.group("f"),
                      "type": _TYPE_ALIASES[type_word.lower()] if type_word else None,
                      "format": fmt, "non_empty": non_empty})
    return pairs if len(pairs) >= 2 else None


# --- "url field matches request URL" ---------------------------------------------

_REQUEST_URL_RE = re.compile(
    r"\b(?:match(?:es|ing)?|equals?|equal\s+to|is|must\s+be|should\s+be|same\s+as)\s+"
    r"(?:the\s+)?(?:request(?:ed)?|sent|actual|original)\s+(?:request\s+)?(?:url|uri)\b",
    re.IGNORECASE,
)
REQUEST_URL_REASON = "Compares with the request URL, which Apitrek couldn't read here."


def request_url_rule(rule: str) -> Optional[str]:
    """The field a "<field> matches the request URL" rule names, or None."""
    text = str(rule)
    match = _REQUEST_URL_RE.search(text)
    if not match:
        return None
    left = text[: match.start()]
    field, _value = rule_field_and_value(left)
    if field is None:
        field = _leading_named_field(left)
    if field is None:
        bare = _COUNT_BARE_FIELD_RE.match(left + " is")
        if bare and bare.group("name").lower() not in (_FILLER_NAMES | _QUANTIFIERS | {"the"}):
            field = bare.group("name")
    return field


def _url_key(url: str) -> Tuple[str, str, str, Tuple]:
    parts = urlsplit(str(url).strip())
    return (parts.scheme.lower(), parts.netloc.lower(), parts.path or "/",
            tuple(sorted(parse_qsl(parts.query, keep_blank_values=True))))


def urls_match(actual: Any, sent: str) -> bool:
    """The same URL, with query parameters in any order."""
    if not isinstance(actual, str):
        return False
    if actual.strip() == str(sent).strip():
        return True
    try:
        return _url_key(actual) == _url_key(sent)
    except ValueError:
        return False


# --- control characters -----------------------------------------------------------

_CONTROL_RULE_RE = re.compile(
    r"\b(?:without|no|free\s+of|not\s+contain|never\s+contain)\s+(?:any\s+)?control[- ]char(?:acter)?s?\b",
    re.IGNORECASE,
)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def rule_forbids_control_chars(rule: str) -> bool:
    return bool(_CONTROL_RULE_RE.search(str(rule)))


def has_control_char(value: str) -> bool:
    return bool(_CONTROL_CHAR_RE.search(value))


# --- the whole rule must be understood ------------------------------------------

# Words that never change what a rule checks.
_STOP_WORDS = {
    "a", "an", "the", "must", "should", "shall", "will", "be", "is", "are", "has", "have",
    "with", "of", "in", "for", "to", "and", "that", "it", "its", "this", "response", "body",
    "field", "value", "returned", "return", "returns", "contain", "contains", "include",
    "includes", "present", "valid", "correct", "correctly", "http", "status", "code", "ok",
    "successful", "success", "get", "post", "put", "patch", "delete", "request", "requests",
    # harmless helpers
    "responses", "fields", "values", "json", "api", "endpoint", "nested", "also", "always",
    "property", "attribute", "key", "named", "called", "given", "does", "do", "exist",
    "exists", "defined", "there", "reply", "payload", "data", "can", "may", "returning",
    "contained", "included", "properly", "expected", "proper", "server", "on", "as",
    "under", "normal", "conditions", "circumstances", "usual",
}
_KIND_WORDS = {
    "status": {"respond", "responds", "responded", "codes", "either", "or", "one", "exactly",
               # round 10.1: plain status wording
               "equal", "equals", "expect", "expects", "succeed", "succeeds", "succeeded",
               "come", "comes", "came", "back",
               "only", "not", "never", "no", "errors", "error", "replies", "ever", "shouldn't",
               "mustn't", "won't", "doesn't", "don't", "cannot", "can't"},
    "type": {"string", "strings", "number", "numbers", "integer", "integers", "boolean",
             "booleans", "array", "arrays", "object", "objects", "type", "typed", "non-null",
             "positive", "non-negative", "nonnegative"},
    "format": {"format", "formatted", "use", "uses", "match", "matches", "matching", "pattern", "regex",
               "regexp", "standard", "email", "e-mail", "address", "uuid", "guid", "url",
               "uri", "iso", "iso-8601", "iso8601", "date", "datetime", "timestamp", "follow",
               "follows", "rfc", "rfc5322", "rfc-5322", "rfc3339", "rfc-3339", "rfc3986",
               "rfc-3986", "v4", "uuidv4", "uuid-v4", "conform", "conforms", "conforming"},
    "contains": {"substring", "string", "text", "word", "phrase", "item", "entry", "element"},
    "body_text": {"word", "text", "string", "phrase", "substring", "not", "never", "doesn",
                  "doesn't", "cannot", "don't"},
    "absence": _ABSENCE_FILLER | {"not", "never", "no", "without", "absent", "expose",
                                  "exposed", "exposes", "leak", "leaks", "leaked", "reveal",
                                  "reveals", "send", "sent", "shown", "appear", "appears",
                                  "omit", "omits", "omitted", "exclude", "excludes", "excluded",
                                  "excluding", "doesn't", "don't", "mustn't", "shouldn't",
                                  "cannot", "can't", "won't", "ever", "returned"},
    "non_empty": {"non-empty", "nonempty", "non-blank", "empty", "blank", "not", "cannot",
                  "can't", "mustn't", "shouldn't"},
    "equality": {"equals", "equal", "match", "matches", "same", "set", "==", "exactly",
                 "precisely", "strictly", "identical"},
    "count": {"at", "least", "most", "exactly", "more", "than", "fewer", "less", "no",
              "minimum", "maximum", "items", "item", "entry", "entries", "element",
              "elements", "record", "records", "character", "characters", "char", "chars",
              "length", "array", "list", "not", "size", "long"},
    "number": {"at", "least", "most", "no", "less", "fewer", "more", "than", "greater",
               "higher", "lower", "above", "below", "between", "minimum", "maximum", "or",
               "equal", "positive", "negative", "non-negative", "nonnegative", "integer",
               "number", "not"},
    "each": {"each", "every", "all", "item", "items", "object", "objects", "entry",
             "entries", "element", "elements", "record", "records", "list", "array", "where",
             "values"},
    "type_pairs": {"int", "str", "bool", "list", "valid", "email", "e-mail", "url", "uri",
                   "uuid", "date", "datetime", "timestamp", "format", "non-empty", "nonempty"},
    "request_url": {"request", "requested", "sent", "actual", "original", "url", "uri"},
    "header_value": {"header", "matching", "matches", "match", "containing", "equal", "equals",
                     "to", "is", "set", "of", "with", "value"},
    "numeric_string": {"numeric", "string"},
    "path_only": set(),
    "header": {"header", "headers"},
    "request_ref": {"path", "query", "supplied", "provided", "passed", "sent", "used", "queried",
                    "requested", "parameter",
                    "specified", "url", "route", "id", "numeric", "number", "same",
                    "match", "matches", "equal", "equals", "string"},
    "keys": {"only", "exactly", "keys", "fields", "properties", "all", "top-level",
             "following", "required", "no", "other", "than", "except", "besides", "but",
             "attributes"},
    "json_shape": {"array", "list", "object", "result"},
    "content_type": {"content-type", "header", "charset", "media"},
    "control": {"control", "character", "characters", "chars", "without", "no", "free",
                "utf-8", "utf8", "unicode", "string", "not", "never"},
}
_ANY_CODE_RE = re.compile(r"\b[1-5](?:\d{2}|xx)\b", re.IGNORECASE)
# The case a status rule is about: "... for an existing user", "... when the
# user does not exist".
_CASE_CLAUSE_RE = re.compile(r"\b(?:for|when|if)\b[^;]*$", re.IGNORECASE)
# "Requests with a missing token must return 401": the subject is the request.
_CASE_SUBJECT_RE = re.compile(
    r"^\s*(?:a\s+|the\s+)?(?:requests?|calls?)\s+(?:with|without|that|using|for|from|to)\b"
    r".*?(?=\b(?:must|should|shall|will|returns?|gets?)\b)",
    re.IGNORECASE,
)
_MANY_REQUESTS_RE = re.compile(
    r"\b(?:any|every|all|each|range|within|between|several|multiple|subsequent|retry|retries)\b",
    re.IGNORECASE,
)
_DATE_PATTERN_WORD_RE = re.compile(r"^[ymdhsz]+(?:[-:t][ymdhsz]+)*$", re.IGNORECASE)
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:['\-][A-Za-z0-9_]+)*")
_PATH_LIKE_RE = re.compile(r"(?<![\w])/[^\s]*")
_LEFTOVER_LIMIT = 60


def rule_kinds(rule: str) -> set:
    """The rule handlers that read this rule; their words count as used."""
    text = str(rule)
    kinds = set()
    if status_code_rule(text) or negated_status_codes(text):
        kinds.add("status")
    if contains_rule(text):
        kinds.add("contains")
    if body_text_rule(text):
        kinds.add("body_text")
    if rule_implies_absence(text):
        kinds.add("absence")
    if rule_requires_non_empty(text):
        kinds.add("non_empty")
    if rule_implies_equality(text) or each_item_value(text) is not None:
        kinds.add("equality")
    if count_rule(text):
        kinds.add("count")
    if number_rule(text):
        kinds.add("number")
    if rule_applies_to_each_item(text):
        kinds.add("each")
    if re.search(r"\bheaders?\b", text, re.IGNORECASE):
        kinds.add("header")
    if request_value_reference(text):
        kinds.add("request_ref")
    if keys_rule(text):
        kinds.add("keys")
    if json_shape_rule(text):
        kinds.add("json_shape")
    if content_type_rule(text):
        kinds.add("content_type")
    if rule_forbids_control_chars(text):
        kinds.add("control")
    if each_type_pairs(text):
        kinds |= {"type_pairs", "each", "type"}
    if request_url_rule(text):
        kinds.add("request_url")
    if header_value_rule(text):
        kinds.add("header_value")
    if rule_wants_numeric_string(text):
        kinds.add("numeric_string")
    if format_rule(text, ("string", "number", "integer", "boolean", "array", "object")):
        kinds.add("format")
    low = text.lower()
    if any(re.search(rf"\b{w}s?\b", low) for w in ("string", "number", "integer", "boolean",
                                                   "array", "object")):
        kinds.add("type")
    return kinds


def leftover_text(rule: str, names: List[str], checked: Optional[str] = None,
                  strict: bool = False) -> Optional[str]:
    """The words of ``rule`` no handler used, as written (first to last), or
    None when every meaningful word was used. ``names`` are the field names
    and values the check used. ``checked`` is "status" when only the status
    was checked (field words then don't count as used) or "field" when a
    field was checked (status words then don't count). ``strict`` (the
    normal run): a case clause after a status ("for matching ETag") is left
    over too, since the run didn't send that case."""
    text = str(rule)
    # A quoted name or value counts as used only when the check used it
    # ("matching 'application/json'" that was never compared is left over).
    used_quotes = {str(n).strip().lower() for n in names if n is not None}
    blanks = [(m.start(), m.end()) for m in _QUOTED_RE.finditer(text)
              if m.group(1).strip().lower() in used_quotes]
    blanks += [(m.start(), m.end()) for m in _URL_RE.finditer(text)]
    blanks += [(m.start(), m.end()) for m in _PATH_LIKE_RE.finditer(text)]
    blanks += [(m.start(), m.end()) for m in _REASON_RE.finditer(text)]
    blanks += [(m.start(), m.end()) for m in _ANY_CODE_RE.finditer(text)]
    kinds = rule_kinds(text)
    if TYPE_UNCHECKED in names:
        # "type integer" with no type check run is left over.
        kinds.discard("type")
    if EACH_CHECKED in names:
        kinds.add("each")
    if checked == "status":
        kinds &= {"status"}
    elif checked == "field":
        kinds -= {"status"}
    if "status" in kinds and not strict:
        # "must return 404 when the user does not exist", "for an existing
        # user": the clause describes the request that was sent. A clause
        # about many requests ("for any ID within 1-10") is not covered.
        for pattern in (_CASE_CLAUSE_RE, _CASE_SUBJECT_RE):
            clause = pattern.search(text)
            if clause and not _MANY_REQUESTS_RE.search(clause.group(0)):
                blanks.append((clause.start(), clause.end()))
    scan = _blank_spans(text, blanks)
    allowed = set(_STOP_WORDS)
    for kind in kinds:
        allowed |= _KIND_WORDS[kind]
    used = set()
    for name in names:
        if name is None:
            continue
        for piece in re.split(r"[.\s/;:=,]+", normalize_bracket_paths(str(name))):
            if piece:
                used.add(piece.lower())
    # Dotted paths written in the rule name the checked field.
    for match in _DOTTED_PATH_RE.finditer(normalize_bracket_paths(scan)):
        if match.group(0).lower().split(".")[-1] in used or \
                match.group(0).lower() in {n.lower() for n in names if n}:
            for piece in match.group(0).split("."):
                used.add(piece.lower())
    spans = []
    for match in _WORD_RE.finditer(scan):
        word = match.group(0).lower()
        if word in allowed or word in used:
            continue
        if "format" in kinds and _DATE_PATTERN_WORD_RE.match(word):
            continue
        spans.append((match.start(), match.end()))
    if not spans:
        return None
    start = spans[0][0]
    while start > 0 and text[start - 1] == ".":
        start -= 1
    end = spans[-1][1]
    # "…&age=30": keep the number glued to the last word.
    while end < len(text) and re.match(r"[\w=.%&/-]", text[end]):
        end += 1
    shown = " ".join(text[start: end].rstrip(".").split())
    if len(shown) > _LEFTOVER_LIMIT:
        shown = shown[:_LEFTOVER_LIMIT].rsplit(" ", 1)[0].rstrip(" ,.;:") + "…"
    return shown


def partly_checked_reason(detail: str, leftover: str) -> str:
    checked = str(detail).rstrip(" .")
    return f'Checked: {checked}. Not checked: "{leftover}". So this rule needs a manual look.'


# --- whole test cards ---------------------------------------------------------

NOTHING_TO_CHECK_REASON = "Nothing to check: this test has no expected status or rules."


def case_has_nothing_to_check(case: Dict[str, Any]) -> bool:
    """True for a test card with no expected status and no validation rules."""
    if not isinstance(case, dict) or case.get("rule"):
        return False
    expected = case.get("expected") or {}
    status = case.get("expected_status")
    if status is None:
        status = expected.get("status_code")
    return status in (None, "", []) and not expected.get("validation_rules")


def borrowed_value_reason(case_id: Any) -> str:
    """Why an assertion card using another test's request value isn't judged."""
    return (
        f"This value comes from {case_id}'s request, not the normal run. "
        "See that test case for the real check."
    )


# --- export skip reasons ------------------------------------------------------

def rule_skip_reason(rule: str, assertion_card: bool) -> Optional[str]:
    """Why an exported test must skip this rule instead of asserting it.

    Mirrors the live runner's not-verifiable cases that need no response:
    a status or request condition, a condition anywhere, a rule describing
    several cases, an unclear compound rule and, on an assertion card, a
    rule that expects an error status the baseline request never provokes.
    """
    text = str(rule)
    condition = status_condition(text)
    if condition is not None:
        return f"Only applies when the reply is {condition['label']}."
    req = request_condition(text)
    if req is not None:
        return request_condition_reason(req)
    reason = inline_condition_reason(text)
    if reason:
        return reason
    parsed = status_code_rule(text)
    if asks_for_two_codes(text):
        return BOTH_STATUS_CODES_REASON
    if parsed and parsed["multi_case"]:
        return MULTI_CASE_STATUS_REASON
    if split_rule(text) is None:
        return AMBIGUOUS_COMPOUND_REASON
    if assertion_card and negated_status_codes(text) is None and parsed \
            and all(is_error_code(c) for c in parsed["codes"]):
        return ERROR_CODE_ON_CARD_REASON.format(codes=codes_text(parsed["codes"]))
    return None

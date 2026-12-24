"""Reference only (round 9, from the reviewer): a prototype of guards G1-G3
as a wrapper around _run_assertion_rule. The real guards live in
core/test_executor.py (_apply_guards); this file is kept as the spec."""
import re, sys
sys.path.insert(0, '/home/claude/apitrek')
from core.test_executor import _run_assertion_rule as _R
NUM = re.compile(r"(?<![\w.\-/])(\d+)(?![\w.\-/])")
NOMUT = re.compile(r"\b(?:rfc|iso|utf|http|v|base|sha|md|e\.g|ipv|oauth|tls|ssl|h)[\s\-]*$", re.I)
QUOTED = re.compile(r"(['\"])([^'\"]+)\1")
TYPES = {"integer":"string","int":"string","number":"string","string":"integer","boolean":"string","bool":"string"}
TYPE_RE = re.compile(r"\b(" + "|".join(TYPES) + r")\b", re.I)
STOP = {"non","valid","required","unique","positive","present","mandatory","optional","correct","proper","expected","numeric",
        "nonempty","empty","all","each","every","any","its","the","a","an","exactly","only","following","fields","keys","properties",
        "value","values","type","types","string","integer","number","boolean","field","item","items","object","element"}
DESC_EVIDENCE = [(r"\bvalid\b", r"format OK|valid|is a numeric|matches|URL OK|date"), (r"\bnon[\s\-‑]?empty\b|\bnot (?:be )?empty\b", r"not empty"),
                 (r"\bpositive\b", r"positive"), (r"\bunique\b", r"unique")]
EG = re.compile(r"\((?:e\.g\.?|for example|eg|such as)[^)]*\)", re.I)
def mutations(rule):
    """Yield (word, [mutated rules]); the word is ignored only if no mutation changes the verdict."""
    scan = EG.sub(lambda m: " " * len(m.group(0)), rule)
    for m in NUM.finditer(scan):
        if NOMUT.search(scan[:m.start()]): continue
        n = int(m.group(1)); alts = {n + 7919, 0, 2 if n == 1 else 1}
        if 100 <= n <= 599: alts.add(419 if n == 418 else 418)
        alts.discard(n)
        yield m.group(1), [rule[:m.start()] + str(a) + rule[m.end():] for a in alts]
    for m in TYPE_RE.finditer(scan):
        w = m.group(1); yield w, [rule[:m.start()] + TYPES[w.lower()] + rule[m.end():]]
def deep_keys(d, out=None):
    out = set() if out is None else out
    if isinstance(d, dict):
        for k, v in d.items(): out.add(str(k).lower()); deep_keys(v, out)
    elif isinstance(d, list):
        for v in d[:20]: deep_keys(v, out)
    return out
MISSING = re.compile(r"field '([^']+)' MISSING")
def R(rule, data, status, headers=None, assertion_card=False, request_url=None):
    ok, msg, ver = _R(rule, data, status, headers, assertion_card=assertion_card, request_url=request_url)[:3]
    if not ver: return ok, msg, ver
    if ok:  # G1: every number and type word in the rule must matter
        for word, muts in mutations(rule):
            if re.search(r"(?<![\w.])" + re.escape(word) + r"(?![\w.])", msg, re.I): continue  # the result line names it
            same = 0
            for mutated in muts:
                ok2, _, ver2 = _R(mutated, data, status, headers, assertion_card=assertion_card, request_url=request_url)[:3]
                same += bool(ver2 and ok2)
            if same == len(muts):
                return False, f'Checked: {msg}. Not checked: "{word}". So this rule needs a manual look.', False
        # G3: a describing word counts only if its check really ran
        for word, ev in DESC_EVIDENCE:
            if re.search(word, rule, re.I) and not re.search(ev, msg, re.I):
                        return False, f'Checked: {msg}. Not checked: "{re.search(word, rule, re.I).group(0)}". So this rule needs a manual look.', False
    else:   # G2: a "MISSING" field that's a describing word, or not the key the rule names
        m = MISSING.search(msg)
        if m:
            name = m.group(1).split(".")[-1].lower(); quoted = f"'{m.group(1)}'" in rule or f'"{m.group(1)}"' in rule
            keys = deep_keys(data); words = {w.lower() for w in re.findall(r"[A-Za-z_][\w]*", rule)}
            if not quoted and (name in STOP or (name not in keys and words & keys)):
                return False, f"\"{m.group(1)}\" isn't a field in the reply, so this rule needs a manual look.", False
    return ok, msg, ver

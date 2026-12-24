"""Reference only (round 9, from the reviewer): the wording fuzzer that
measured the problem. The permanent test is tests/test_wording_fuzz.py.

Wording fuzzer: properties every rule must meet.
P1 good reply -> never FAILED.  P2 reply that breaks an asserted aspect -> never PASSED."""
import sys, itertools, json, collections, random
sys.path.insert(0, '/home/claude/apitrek')
from core.test_executor import _run_assertion_rule as R
FIELDS = {  # name: (type word, good value, format word)
 "id": ("integer", 1, None), "userId": ("integer", 1, None), "postId": ("integer", 1, None),
 "email": ("string", "a@b.co", "email"), "name": ("string", "Leanne", None), "title": ("string", "hello", None),
 "body": ("string", "text", None), "website": ("string", "https://x.io", "url"),
}
DESC = ["", "non-empty", "valid", "required", "a valid", "a non-empty", "present"]
TYPES = ["", "TYPE"]
VALS = ["", " 1", " equal to 1", " == 1", " of 1", " = 1", " with value 1"]
OBJ_FORMS = ["field '{f}' is {t}{v}", "field '{f}' must be {d} {t}{v}", "'{f}' must be {d} {t}{v}",
             "{f} must be a {d} {t}{v}", "response has {d} {t} {f}{v}", "{f} field is {d} {t}{v}",
             "the {f} field must be {d} {t}{v}"]
LIST_FORMS = ["each item has {d} {t} {f}{v}", "every object contains {d} {t} {f}{v}", "all items have {d} {t} {f}{v}",
              "each element's {f} must be {d} {t}{v}", "each item contains {d} {t} '{f}'{v}"]
def aspects(rule, f):
    a = {"present"}
    tw, gv, fmt = FIELDS[f]
    if tw in rule: a.add("type")
    if "non-empty" in rule: a.add("empty")
    if "valid" in rule and fmt: a.add("format")
    if any(x in rule for x in [" 1", "= 1", "of 1", "value 1"]) and tw == "integer": a.add("value")
    return a
def bad_values(f, a):
    tw, gv, fmt = FIELDS[f]; out = {}
    out["present"] = None  # missing
    if "type" in a: out["type"] = "1" if tw == "integer" else 123
    if "empty" in a and tw == "string": out["empty"] = ""
    if "format" in a: out["format"] = "not-valid"
    if "value" in a: out["value"] = 999
    return out
def verdict(rule, data):
    ok, msg, ver = R(rule, data, 200, {"Content-Type": "application/json"}, assertion_card=True, request_url="https://x.io/r")[:3]
    return ("PASS" if ok else "FAIL") if ver else "NV", msg
def norm(s): return " ".join(s.replace("  ", " ").split())
bad = collections.defaultdict(list); total = 0; counts = collections.Counter()
for listy, forms in [(False, OBJ_FORMS), (True, LIST_FORMS)]:
    for form, f, d, t, v in itertools.product(forms, FIELDS, DESC, TYPES, VALS):
        tw = FIELDS[f][0]
        if v and tw != "integer": continue
        rule = norm(form.format(f=f, d=d, t=(tw if t else ""), v=v))
        a = aspects(rule, f)
        good = {k: g for k, (_, g, _) in FIELDS.items()}
        mk = (lambda o: [dict(good), dict(o), dict(good)]) if listy else (lambda o: o)
        total += 1
        g, msg = verdict(rule, mk(good) if listy else good)
        counts["good_" + g] += 1
        if g == "FAIL": bad["P1 wrong FAIL"].append((rule, msg))
        for asp, bv in bad_values(f, a).items():
            o = dict(good)
            if bv is None: o.pop(f)
            else: o[f] = bv
            b, msg2 = verdict(rule, mk(o))
            counts["bad_" + b] += 1
            if b == "PASS": bad[f"P2 wrong PASS ({asp})"].append((rule, msg2))
print("rules:", total, dict(counts))
for k, v in sorted(bad.items()):
    print(f"\n## {k}: {len(v)}")
    for r, m in random.Random(1).sample(v, min(8, len(v))): print("   ", r, "->", m[:80])

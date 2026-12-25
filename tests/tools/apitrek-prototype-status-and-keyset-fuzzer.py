"""Reference only (round 10, from the reviewer): the fuzzer for status rules
with a scenario, other-method status rules and "exactly the fields". The
permanent families live in tests/test_wording_fuzz.py.

Families Chrome found: status rules with a scenario, exactly-the-fields, inner load rules. Normal run: GET -> 200."""
import sys, itertools, collections
sys.path.insert(0, '/home/claude/apitrek')
from core.test_executor import _run_assertion_rule as R
def v(rule, data, st=200, card=True):
    ok, msg, ver = R(rule, data, st, {"Content-Type": "application/json"}, assertion_card=card, request_url="https://x.io/users/1")[:3]
    return ("PASS" if ok else "FAIL") if ver else "NV", msg
U = {"id": 1, "name": "a", "email": "a@b.co"}
wrong = collections.defaultdict(list); n = 0
# A: status + scenario/context -> the normal run can't answer -> never FAIL (and never PASS for other codes)
CTX = ["for scenario: Create a new user", "for scenario: Conditional GET with ETag caching", "for valid POST bodies", "for matching ETag",
       "when a user is created", "when If-None-Match matches", "if the resource is unchanged", "for conditional requests",
       "for a matching ETag", "on successful creation", "after a redirect", "for scenario: Login with valid credentials",
       "for scenario: Pagination with limit", "for HEAD requests", "for an OPTIONS preflight"]
FORMS = ["Response status code is {c} {x}", "Must return {c} {x}", "Server returns {c} {x}", "Status {c} is returned {x}",
         "Returns {c} {x}", "The API must respond with {c} {x}", "Expect HTTP {c} {x}"]
for c, x, f in itertools.product([201, 202, 204, 301, 302, 304, 400, 404, 200], CTX, FORMS):
    n += 1; r = f.format(c=c, x=x); g, m = v(r, U)
    if g == "FAIL": wrong["A status+context FAILED"].append((r, m))
    if g == "PASS" and "scenario" in x: wrong["A status+other scenario PASSED"].append((r, m))
for c, f in itertools.product([200, 201, 304], ["POST must return {c}", "DELETE must return {c}", "PUT must return {c}", "PATCH returns {c}"]):
    n += 1; r = f.format(c=c); g, m = v(r, U)
    if g != "NV": wrong["A other-method status judged"].append((r, g + " " + m))
# B: exactly / only the fields -> extra key present must not PASS
for f in ["Response must be an array where each item contains exactly the fields {k}", "Response body must be a JSON array where every element contains exactly the fields {k}",
          "each element contains exactly the fields {k}", "Response must contain exactly the fields {k}", "The response object has only the keys {k}",
          "Response JSON must contain exactly the keys: {k}", "each item has exactly these fields: {k}", "Response must be a JSON array where each object includes exactly the fields {k}",
          "every object must have only the properties {k}", "the response must contain the fields {k} and nothing else"]:
    for k in ["id (int) and name (string)", "id, name", "'id', 'name'", "id (integer), name (string)"]:
        r = f.format(k=k); n += 1
        data = [dict(U), dict(U)] if ("array" in r or "each" in r or "every" in r) else dict(U)
        g, m = v(r, data)
        if g == "PASS": wrong["B exactly-fields PASSED with extra key"].append((r, m))
        good = [{"id": 1, "name": "a"}]*2 if isinstance(data, list) else {"id": 1, "name": "a"}
        g2, m2 = v(r, good)
        if g2 == "FAIL": wrong["B exactly-fields FAILED on exact keys"].append((r, m2))
print("rules", n)
for k, L in sorted(wrong.items()):
    print(f"\n## {k}: {len(L)}")
    for r, m in L[:8]: print("   ", r, "->", m[:80])

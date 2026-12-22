import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
const { prettyBody, resultsToSave, totalDuration } = createRequire(import.meta.url)('../../web/static/format.js');

// History stores a JSON body compactly (the server masks secrets by
// re-writing it); a restored body must keep the live layout.
test('a compact JSON body from History is indented again', () => {
    const stored = '{"args": {"age": "30", "name": "alice"}, "url": "https://httpbin.org/get?name=alice&age=30"}';
    assert.equal(prettyBody(stored), JSON.stringify(JSON.parse(stored), null, 2));
    assert.ok(prettyBody(stored).includes('\n  "args": {\n    "age": "30",'));
});

test('an already indented body comes back with the same layout', () => {
    const live = JSON.stringify([{ userId: 1, id: 1 }], null, 2);
    assert.equal(prettyBody(live), live);
});

test('a body cut off mid-JSON is shown as written', () => {
    const cut = '[\n  {\n    "userId": 1,\n    "id": 1,\n    "title": "sunt aut fac';
    assert.equal(prettyBody(cut), cut);
});

test('plain text, numbers and empty bodies are shown as written', () => {
    assert.equal(prettyBody('Not Found'), 'Not Found');
    assert.equal(prettyBody('42'), '42');
    assert.equal(prettyBody('"quoted"'), '"quoted"');
    assert.equal(prettyBody(''), '');
    assert.equal(prettyBody(null), '');
});

// Round 8: a not-run card the server decided (a header the HTTP client
// refused) is saved by the server with its time. The page must not save it
// again without one, or the reloaded total is short by that time.
const LIVE = [
    { data: { id: 'TC-POS-01' }, execResult: { outcome: 'passed', duration_ms: 3600 } },
    { data: { id: 'TC-NEG-02' }, execResult: { outcome: 'not_run', duration_ms: 2, error_message: 'Not sent: the HTTP client refused the request' } },
    { data: { id: 'TC-NEG-03' }, execResult: { outcome: 'not_run', decided_in_browser: true, error_message: 'Not sent: firewall' } },
    { data: { id: 'TC-EDGE-04' }, execResult: { outcome: 'skipped', decided_in_browser: true, error_message: 'Login test on a public endpoint' } },
];

test('only results decided in the browser are saved by the page', () => {
    assert.deepEqual(resultsToSave(LIVE), [
        { test_case_id: 'TC-NEG-03', outcome: 'not_run', error_message: 'Not sent: firewall' },
        { test_case_id: 'TC-EDGE-04', outcome: 'skipped', error_message: 'Login test on a public endpoint' },
    ]);
});

test('the total time is the same live and after History Load', () => {
    const live = totalDuration(LIVE.map((e) => e.execResult));
    // What History holds: the server rows with their time, the page rows without one.
    const restored = totalDuration([
        { duration_ms: 3600 }, { duration_ms: 2 }, { duration_ms: null }, { duration_ms: null },
    ]);
    assert.equal(live, 3602);
    assert.equal(restored, live);
});

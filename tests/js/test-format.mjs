import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
const { prettyBody } = createRequire(import.meta.url)('../../web/static/format.js');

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

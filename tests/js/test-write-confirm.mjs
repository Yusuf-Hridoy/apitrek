import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
const {
    WRITE_DECLINED_REASON, writeMethodOf, joinMethods, hostOf, writesConfirmText, sampleConfirmText,
} = createRequire(import.meta.url)('../../web/static/format.js');

// Round 12: a write method is sent only after one confirm, chosen or not.
test('a chosen write method counts', () => {
    for (const m of ['POST', 'PUT', 'PATCH', 'DELETE']) {
        assert.equal(writeMethodOf({ request: {} }, m), m);
        assert.equal(writeMethodOf({}, m.toLowerCase()), m);
    }
});

test("a card's own write method counts on a GET run", () => {
    assert.equal(writeMethodOf({ request: { method: 'DELETE' } }, 'GET'), 'DELETE');
});

test('GET, HEAD and skipped cards send no write', () => {
    assert.equal(writeMethodOf({ request: {} }, 'GET'), null);
    assert.equal(writeMethodOf({ request: { method: 'HEAD' } }, 'POST'), null);
    assert.equal(writeMethodOf({ skip: { reason: 'x' }, request: {} }, 'POST'), null);
});

test('the confirm text lists the count, the methods and the host', () => {
    assert.equal(writesConfirmText(14, ['POST', 'POST'], 'api.x.io'),
        '14 tests send POST to api.x.io. On a real API that can create or change data. Send them?');
    assert.equal(writesConfirmText(1, ['DELETE'], 'api.x.io'),
        '1 test sends DELETE to api.x.io. On a real API that can create or change data. Send it?');
    assert.equal(joinMethods(['POST', 'PUT', 'DELETE']), 'POST, PUT or DELETE');
});

test('the auto-fetch confirm text', () => {
    assert.equal(sampleConfirmText('POST', hostOf('https://api.x.io:8443/users')),
        'Getting a sample sends a real POST to api.x.io:8443. On a real API that can create or change data. Send it?');
});

test('the declined reason', () => {
    assert.equal(WRITE_DECLINED_REASON, 'Not sent: you chose not to send write requests.');
});

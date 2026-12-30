import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
const { STATUS_ONLY_NOTE, isStatusOnly, badgeText, passedSummary } =
    createRequire(import.meta.url)('../../web/static/format.js');

// Round 11.1: a card that PASSED with only its status code judged says so.
const STATUS_LINE = {
    assertion: 'Status code is 200', passed: true,
    detail: `Expected HTTP 200, got 200 · ${STATUS_ONLY_NOTE}`,
};
const LIVE = { outcome: 'passed', status_only: true, assertion_results: [STATUS_LINE] };
const JUDGED = {
    outcome: 'passed', status_only: false,
    assertion_results: [
        { assertion: 'Status code is 200', passed: true, detail: 'Expected HTTP 200, got 200' },
        { assertion: "'id' equals 1", passed: true, detail: "field 'id' value matches", verifiable: true },
    ],
};

test('the note text', () => {
    assert.equal(STATUS_ONLY_NOTE, 'Only the status code was checked. Nothing in the reply body was checked.');
});

test('a status-only pass gets the label on the badge and the verdict', () => {
    assert.equal(isStatusOnly(LIVE), true);
    assert.equal(badgeText(LIVE, 'PASSED'), 'PASSED · status only');
    assert.equal(badgeText(LIVE, 'Passed'), 'Passed · status only');
});

test('a pass with a judged rule line is a plain pass', () => {
    assert.equal(isStatusOnly(JUDGED), false);
    assert.equal(badgeText(JUDGED, 'PASSED'), 'PASSED');
});

test('a reloaded result keeps the label from its stored status line', () => {
    // History stores the outcome and the check lines, not the flag.
    const restored = { outcome: 'passed', assertion_results: [STATUS_LINE] };
    assert.equal(isStatusOnly(restored), true);
    assert.equal(badgeText(restored, 'PASSED'), 'PASSED · status only');
});

test('only a pass carries the label', () => {
    for (const outcome of ['failed', 'needs_review', 'not_run', 'skipped']) {
        const result = { outcome, status_only: true, assertion_results: [STATUS_LINE] };
        assert.equal(isStatusOnly(result), false, outcome);
        assert.equal(badgeText(result, 'X'), 'X', outcome);
    }
    // An older saved result with only the boolean.
    assert.equal(isStatusOnly({ passed: true, assertion_results: [STATUS_LINE] }), true);
    assert.equal(isStatusOnly(null), false);
});

test('a note on a line that was not judged does not count', () => {
    const result = {
        outcome: 'passed',
        assertion_results: [
            { assertion: 'Status code is 200', passed: true, detail: 'Expected HTTP 200, got 200' },
            { assertion: 'x', passed: false, verifiable: false, detail: `x · ${STATUS_ONLY_NOTE}` },
        ],
    };
    assert.equal(isStatusOnly(result), false);
});

test('the summary bar counts status-only passes as passed, with a note', () => {
    assert.equal(passedSummary(5, 2), '5 Passed (2 of them status only)');
    assert.equal(passedSummary(1, 1), '1 Passed (1 of them status only)');
    assert.equal(passedSummary(3, 0), '3 Passed');
});

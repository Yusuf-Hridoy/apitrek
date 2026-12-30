// Small helpers shared by the page and the node tests.
(function (root) {
    'use strict';

    // A response body restored from History can come back as one line (the
    // server masks secrets by re-writing JSON compactly). A body that parses
    // as a JSON object or array is shown indented, like the live run;
    // anything else is shown as written.
    function prettyBody(text) {
        if (typeof text !== 'string' || !text.trim()) return text || '';
        let parsed;
        try {
            parsed = JSON.parse(text);
        } catch (e) {
            return text;
        }
        if (parsed === null || typeof parsed !== 'object') return text;
        return JSON.stringify(parsed, null, 2);
    }

    // Skipped and not-run results decided in the browser never reached the
    // server, so the page saves them. A not-run result the server returned
    // (e.g. a header the HTTP client refused) was already saved with its
    // time; saving it again without one made the reloaded total differ.
    function resultsToSave(entries) {
        return (entries || [])
            .filter((entry) => entry.execResult && entry.execResult.decided_in_browser
                && ['skipped', 'not_run'].includes(entry.execResult.outcome))
            .map((entry) => ({
                test_case_id: String(entry.data.id),
                outcome: entry.execResult.outcome,
                error_message: entry.execResult.error_message || '',
            }));
    }

    // The summary-bar total, added up the same way live and after a reload.
    function totalDuration(results) {
        return (results || []).reduce((sum, r) => sum + ((r && r.duration_ms) || 0), 0);
    }

    // Round 11.1: a PASS with nothing judged but the status code says so.
    // The server sets ``status_only`` and ends the status line with this
    // note; History stores the line, so a reloaded result is read from it.
    const STATUS_ONLY_NOTE = 'Only the status code was checked. Nothing in the reply body was checked.';

    function isStatusOnly(result) {
        if (!result) return false;
        const outcome = result.outcome || (result.passed ? 'passed' : 'failed');
        if (outcome !== 'passed') return false;
        if (typeof result.status_only === 'boolean') return result.status_only;
        return (result.assertion_results || []).some((a) => a && a.kind !== 'info'
            && a.verifiable !== false && String(a.detail || '').endsWith(STATUS_ONLY_NOTE));
    }

    // "PASSED" → "PASSED · status only" (and "Passed" for the verdict line).
    function badgeText(result, label) {
        return isStatusOnly(result) ? `${label} · status only` : label;
    }

    // Summary bar: status-only passes still count as Passed, with a note.
    function passedSummary(passed, statusOnly) {
        return statusOnly ? `${passed} Passed (${statusOnly} of them status only)` : `${passed} Passed`;
    }

    const api = {
        prettyBody, resultsToSave, totalDuration, STATUS_ONLY_NOTE, isStatusOnly, badgeText,
        passedSummary,
    };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.ApitrekFormat = api;
})(typeof window !== 'undefined' ? window : globalThis);

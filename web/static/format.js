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

    // Round 12: a POST, PUT, PATCH or DELETE is sent only after one confirm,
    // whether the user chose the method or a card picked another one.
    const WRITE_METHODS = ['POST', 'PUT', 'PATCH', 'DELETE'];
    const WRITE_DECLINED_REASON = 'Not sent: you chose not to send write requests.';

    // The write method a card sends, or null. A skipped card sends nothing.
    function writeMethodOf(caseData, chosenMethod) {
        if (!caseData || caseData.skip) return null;
        const req = caseData.request || {};
        const sent = String(req.method || chosenMethod || 'GET').toUpperCase();
        return WRITE_METHODS.includes(sent) ? sent : null;
    }

    // "POST", "POST or DELETE", "POST, PUT or DELETE".
    function joinMethods(methods) {
        const list = [...new Set(methods)];
        return list.length > 1
            ? `${list.slice(0, -1).join(', ')} or ${list[list.length - 1]}`
            : (list[0] || '');
    }

    function hostOf(endpoint) {
        try {
            return new URL(endpoint).host;
        } catch (e) {
            return 'your API';
        }
    }

    // "3 tests send POST or DELETE to api.x.io. On a real API that can create
    // or change data. Send them?"
    function writesConfirmText(count, methods, host) {
        const verb = count === 1 ? '1 test sends' : `${count} tests send`;
        const ask = count === 1 ? 'Send it?' : 'Send them?';
        return `${verb} ${joinMethods(methods)} to ${host}. On a real API that can create or change data. ${ask}`;
    }

    function sampleConfirmText(method, host) {
        return `Getting a sample sends a real ${method} to ${host}. On a real API that can create or change data. Send it?`;
    }

    const api = {
        prettyBody, resultsToSave, totalDuration, STATUS_ONLY_NOTE, isStatusOnly, badgeText,
        passedSummary, WRITE_METHODS, WRITE_DECLINED_REASON, writeMethodOf, joinMethods, hostOf,
        writesConfirmText, sampleConfirmText,
    };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.ApitrekFormat = api;
})(typeof window !== 'undefined' ? window : globalThis);

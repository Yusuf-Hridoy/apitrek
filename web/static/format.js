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

    const api = { prettyBody, resultsToSave, totalDuration };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.ApitrekFormat = api;
})(typeof window !== 'undefined' ? window : globalThis);

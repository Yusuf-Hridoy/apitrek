// Small display helpers shared by the page and the node tests.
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

    const api = { prettyBody };
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    else root.ApitrekFormat = api;
})(typeof window !== 'undefined' ? window : globalThis);

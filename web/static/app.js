document.addEventListener('DOMContentLoaded', () => {
    const form = document.getElementById('testForm');
    const submitBtn = document.getElementById('submitBtn');
    const btnText = submitBtn.querySelector('.btn-text');
    const spinner = submitBtn.querySelector('.spinner');
    const errorSection = document.getElementById('errorSection');
    const errorMessage = document.getElementById('errorMessage');
    const resultsSection = document.getElementById('resultsSection');
    const copyBtn = document.getElementById('copyBtn');
    const exportBtn = document.getElementById('exportBtn');
    const autoFetchCheckbox = document.getElementById('autoFetch');
    const sampleResponseGroup = document.getElementById('sampleResponseGroup');
    const stabilityCheckbox = document.getElementById('stabilityCheck');
    const stabilityLabel = document.getElementById('stabilityCheckLabel');
    const methodSelect = document.getElementById('method');
    const sampleBtn = document.getElementById('sampleBtn');

    const lists = {
        positive: document.getElementById('positiveList'),
        negative: document.getElementById('negativeList'),
        edge: document.getElementById('edgeList'),
        assertions: document.getElementById('assertionsList'),
    };

    let lastResult = null;
    let lastSessionId = null;
    let caseCards = [];

    // --- Honest coverage scorecard (shared by functional + security views) ---
    // coverage === null renders the neutral "not run yet" state — never a
    // misleading 0%/100% before anything has executed.
    function plural(n, one, many) {
        return `${n} ${n === 1 ? one : many}`;
    }

    function renderScorecard(container, { coverage, verified, needsReview, failed, total, sentence, totalNoun = ['assertion', 'assertions'], labels = { ok: 'verified', bad: 'failed', ring: 'coverage' } }) {
        const pct = (coverage === null || coverage === undefined) ? null : Math.round(coverage);
        const pills = pct === null
            ? `<span class="pill pill--neutral">Not run yet</span>` +
              `<span class="pill pill--neutral">${plural(total, ...totalNoun)}</span>`
            : `<span class="pill pill--ok">${verified} ${labels.ok}</span>` +
              `<span class="pill pill--warn">${needsReview} needs review</span>` +
              `<span class="pill pill--bad">${failed} ${labels.bad}</span>` +
              `<span class="pill pill--neutral">${total} total</span>`;
        container.innerHTML = `
            <div class="scorecard${pct === null ? ' scorecard--pending' : ''}">
                <div class="scorecard-ring" style="${pct === null ? 'background:var(--bg-inset)' : `--pct:${pct}`}">
                    <span class="scorecard-pct">${pct === null ? '&mdash;' : pct + '%'}</span>
                    <span class="scorecard-pct-label">${labels.ring}</span>
                </div>
                <div class="scorecard-body">
                    <div class="scorecard-pills">${pills}</div>
                    <p class="scorecard-note">${escapeHtml(sentence)}</p>
                </div>
            </div>`;
    }

    // Lazily create the scorecard slot inside a results panel (keeps
    // index.html untouched); afterEl inserts below a heading instead of first.
    function scorecardSlot(parent, id, afterEl) {
        let el = document.getElementById(id);
        if (!el) {
            el = document.createElement('div');
            el.id = id;
            parent.insertBefore(el, afterEl ? afterEl.nextSibling : parent.firstChild);
        }
        return el;
    }

    // --- Login-state banner (shared by functional + security results) ---
    // Shows how the endpoint responded to the user's OWN request. Credential
    // header NAMES may appear; values never do. No auth_check (auto-fetch
    // off or an old saved session) renders nothing and removes any old banner.
    function renderAuthBanner(container, authCheck) {
        const id = container === securityResults ? 'scanAuthBanner'
            : (container === agentReport ? 'agentAuthBanner' : 'authBanner');
        const el = document.getElementById(id);
        if (!authCheck || !authCheck.state) {
            if (el) el.remove();
            return;
        }
        const statusText = authCheck.status != null ? authCheck.status : 'no response';
        const names = (authCheck.credential_headers || []).join(', ');
        const config = {
            public: {
                cls: 'auth-banner--neutral', icon: 'ℹ️',
                title: 'No login needed',
                body: `Your request worked without a token (${statusText}). Login tests are skipped, because they would always fail.`,
            },
            authenticated: {
                cls: 'auth-banner--ok', icon: '✅',
                title: 'Your login works',
                body: `Your request with ${names} (hidden) worked (${statusText}). Login tests and access checks will give real results.`,
            },
            rejected: {
                cls: 'auth-banner--bad', icon: '❌',
                title: `Your token was rejected (${statusText})`,
                body: "Your own request was blocked, so the token is wrong or expired. Get a fresh token and run again. Until then, login results can't be trusted.",
            },
            required: {
                cls: 'auth-banner--warn', icon: '⚠️',
                title: 'This endpoint needs a login',
                body: `You sent no token and got blocked (${statusText}). Use Paste cURL to add one from your browser.`,
            },
            unknown: {
                cls: 'auth-banner--neutral', icon: 'ℹ️',
                title: "Couldn't check login",
                body: `Your request returned ${statusText}, so Apitrek couldn't tell whether a login is needed.`,
            },
        };
        const c = config[authCheck.state] || config.unknown;
        let banner = el;
        if (!banner) {
            banner = document.createElement('div');
            container.insertBefore(banner, container.firstChild);
        }
        banner.id = id;
        banner.className = `auth-banner ${c.cls}`;
        banner.setAttribute('role', 'status');
        banner.innerHTML =
            `<span class="auth-banner-icon" aria-hidden="true">${c.icon}</span>` +
            `<div class="auth-banner-text">` +
            `<p class="auth-banner-title">${escapeHtml(c.title)}</p>` +
            `<p class="auth-banner-body">${escapeHtml(c.body)}</p>` +
            `</div>`;
    }

    function countGeneratedAssertions(data) {
        if (!data) return 0;
        let n = (data.assertions || []).length;
        ['positive_test_cases', 'negative_test_cases', 'edge_cases'].forEach((key) => {
            (data[key] || []).forEach((c) => {
                n += ((c.expected && c.expected.validation_rules) || []).length;
            });
        });
        return n;
    }

    // Re-tally executed assertions across all run case cards and refresh the
    // functional scorecard. Before any run it shows the not-run state.
    function refreshFunctionalScorecard() {
        // The login banner (when present) is the panel's first element; the
        // scorecard slots directly below it.
        const bannerEl = document.getElementById('authBanner');
        const slot = scorecardSlot(resultsSection, 'scorecard', bannerEl || undefined);
        let verified = 0, needsReview = 0, failed = 0, total = 0;
        caseCards.forEach((entry) => {
            if (!entry.execResult) return;
            (entry.execResult.assertion_results || []).forEach((a) => {
                // Info entries (what was sent) are not checks — never counted.
                if (a.kind === 'info') return;
                total += 1;
                if (a.verifiable === false) needsReview += 1;
                else if (a.passed) verified += 1;
                else failed += 1;
            });
        });
        const ran = caseCards.some((entry) => entry.execResult);
        let sentence;
        if (!ran) {
            sentence = 'Not run yet — run the tests to see how much can be verified against the real response.';
        } else {
            sentence = total
                ? `${verified} of ${total} checks were verified against the real response.`
                : 'The run produced no checks to verify.';
            if (needsReview) sentence += ` ${needsReview} couldn't be auto-verified — review those manually.`;
            if (failed) sentence += ` ${failed} failed against the live API.`;
        }
        renderScorecard(slot, {
            coverage: ran ? (total ? (100 * verified) / total : 0) : null,
            verified, needsReview, failed,
            total: ran ? total : countGeneratedAssertions(lastResult),
            sentence,
            totalNoun: ['check', 'checks'],
        });
    }

    // Trigger a browser download for a Blob.
    function triggerDownload(blob, filename) {
        const url = window.URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        window.URL.revokeObjectURL(url);
    }

    // Generated tests can hold attack text (e.g. "../../etc/passwd") that the
    // hosting firewall blocks in a request body. Export bodies are sent as
    // base64 of the UTF-8 JSON so the firewall can't read them; the server
    // decodes {"data_b64": ...} back into the same request.
    function encodeExportBody(body) {
        const bytes = new TextEncoder().encode(JSON.stringify(body));
        let binary = '';
        for (let i = 0; i < bytes.length; i += 0x8000) {
            binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
        }
        return JSON.stringify({ data_b64: btoa(binary) });
    }

    const FIREWALL_BLOCK_MESSAGE = "Apitrek's hosting firewall blocked this request because it contains test attack text. Try again, or remove that test.";

    // A 403 that isn't JSON came from the hosting firewall, not from Apitrek.
    function isFirewallBlock(res) {
        const type = (res.headers.get('Content-Type') || '').toLowerCase();
        return res.status === 403 && !type.includes('json');
    }

    // The message to show for a failed export response.
    async function exportErrorMessage(res) {
        if (isFirewallBlock(res)) return FIREWALL_BLOCK_MESSAGE;
        const data = await res.json().catch(() => ({}));
        return data.detail || `Export failed (${res.status})`;
    }

    // POST JSON to an endpoint that returns a file, then download the response.
    // `wrap` sends the body base64-wrapped (test exports only; their routes
    // accept {"data_b64": ...}).
    async function downloadFromApi(url, body, filename, successMsg, { wrap = false } = {}) {
        try {
            const res = await fetch(url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: wrap ? encodeExportBody(body) : JSON.stringify(body),
            });
            if (!res.ok) {
                showError(await exportErrorMessage(res));
                return;
            }
            triggerDownload(await res.blob(), filename);
            showToast(successMsg, 'success');
        } catch (err) {
            showError('Export failed. Please make sure the server is running.');
        }
    }

    // The stability check needs a live GET: it re-calls the endpoint twice
    // more, which for non-GET methods could create or change data.
    function updateStabilityAvailability() {
        if (!stabilityCheckbox || !stabilityLabel) return;
        const autoOn = autoFetchCheckbox ? autoFetchCheckbox.checked : false;
        const isGet = methodSelect ? methodSelect.value === 'GET' : false;
        const enabled = autoOn && isGet;
        stabilityCheckbox.disabled = !enabled;
        stabilityLabel.classList.toggle('disabled', !enabled);
        if (!autoOn) {
            stabilityLabel.dataset.tooltip = 'Needs auto-fetch';
        } else if (!isGet) {
            stabilityLabel.dataset.tooltip = 'GET only';
        } else {
            stabilityLabel.dataset.tooltip = 'Calls the endpoint 3 times to catch values that change (GET only)';
        }
    }
    updateStabilityAvailability();

    if (autoFetchCheckbox && sampleResponseGroup) {
        autoFetchCheckbox.addEventListener('change', () => {
            sampleResponseGroup.classList.toggle('hidden', autoFetchCheckbox.checked);
            updateStabilityAvailability();
        });
    }
    if (methodSelect) {
        methodSelect.addEventListener('change', updateStabilityAvailability);
    }

    form.addEventListener('submit', async (e) => {
        e.preventDefault();
        hideError();
        // Enter / Ctrl+Enter in Agent mode runs the agent check, not generation.
        if (currentMode === 'agent') {
            runAgentBtn.click();
            return;
        }
        hideResults();
        setLoading(true);

        const endpoint = document.getElementById('endpoint').value.trim();
        const method = document.getElementById('method').value;
        const autoFetch = autoFetchCheckbox ? autoFetchCheckbox.checked : false;
        const headersRaw = document.getElementById('headers').value.trim();
        const requestBodyRaw = document.getElementById('requestBody').value.trim();
        const sampleRaw = document.getElementById('sampleResponse').value.trim();

        // Inline field validation
        setFieldError('endpoint', 'endpointError', null);
        setFieldError('headers', 'headersError', null);
        setFieldError('requestBody', 'requestBodyError', null);
        let valid = true;

        if (!endpoint) {
            setFieldError('endpoint', 'endpointError', 'Please enter a valid URL.');
            valid = false;
        } else {
            try {
                new URL(endpoint);
            } catch (err) {
                setFieldError('endpoint', 'endpointError', 'Please enter a valid URL (e.g., https://api.example.com/items/1).');
                valid = false;
            }
        }

        let headers = null;
        if (headersRaw) {
            try {
                headers = JSON.parse(headersRaw);
                if (headers !== null && typeof headers !== 'object' || Array.isArray(headers)) {
                    setFieldError('headers', 'headersError', 'Headers must be a JSON object (e.g., {"Authorization": "Bearer token"}), not an array or primitive.');
                    valid = false;
                }
            } catch (err) {
                setFieldError('headers', 'headersError', `Invalid JSON format — ${err.message}.`);
                valid = false;
            }
        }

        let requestBody = null;
        if (requestBodyRaw) {
            try {
                requestBody = JSON.parse(requestBodyRaw);
                if (requestBody !== null && typeof requestBody !== 'object' || Array.isArray(requestBody)) {
                    setFieldError('requestBody', 'requestBodyError', 'Request body must be a JSON object (e.g., {"key": "value"}), not an array or primitive.');
                    valid = false;
                }
            } catch (err) {
                setFieldError('requestBody', 'requestBodyError', `Invalid JSON format — ${err.message}.`);
                valid = false;
            }
        }

        if (!valid) {
            setLoading(false);
            return;
        }

        // Round 12: getting a sample with a write method sends a real write.
        // Ask first; if declined, Generate goes on without a sample.
        let sendSample = autoFetch;
        let writeConfirmed = false;
        if (autoFetch && WRITE_METHODS.includes(method.toUpperCase())) {
            setLoading(false);
            writeConfirmed = await askToSend('sampleConfirmPanel', submitBtn,
                window.ApitrekFormat.sampleConfirmText(
                    method.toUpperCase(), window.ApitrekFormat.hostOf(endpoint)));
            sendSample = writeConfirmed;
            setLoading(true);
        }

        let sampleResponse = null;
        if (sampleRaw && !autoFetch) {
            let jsonText = sampleRaw;

            // Auto-strip HTTP headers if user pasted a raw HTTP response
            const headerEnd = jsonText.indexOf('\r\n\r\n');
            const headerEndAlt = jsonText.indexOf('\n\n');
            if (jsonText.startsWith('HTTP/') && headerEnd !== -1) {
                jsonText = jsonText.slice(headerEnd + 4);
            } else if (jsonText.startsWith('HTTP/') && headerEndAlt !== -1) {
                jsonText = jsonText.slice(headerEndAlt + 2);
            }

            jsonText = jsonText.trim();

            try {
                sampleResponse = JSON.parse(jsonText);
                if (sampleResponse !== null && typeof sampleResponse !== 'object') {
                    showError('Sample response must be valid JSON (object or array), not a primitive value.');
                    setLoading(false);
                    return;
                }
            } catch (err) {
                showError('Sample response is not valid JSON. Please paste only the JSON body, not HTTP headers.');
                setLoading(false);
                return;
            }
        }

        try {
            // One id per Generate: a retried slow request (by a proxy) returns
            // the first result instead of making a second session.
            const res = await fetch('/generate-tests', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-Apitrek-Request-Id': newRequestId() },
                body: JSON.stringify({
                    endpoint,
                    method,
                    auto_fetch: sendSample,
                    write_confirmed: writeConfirmed,
                    stability_check: sendSample && stabilityCheckbox && !stabilityCheckbox.disabled
                        ? stabilityCheckbox.checked
                        : false,
                    headers,
                    request_body: requestBody,
                    sample_response: sampleResponse,
                }),
            });

            const { data } = await readBody(res);

            if (!res.ok || !data) {
                // Never fall back silently to the empty state: the message
                // stays until it is dismissed.
                showError(generateErrorMessage(data), { sticky: true });
                setLoading(false);
                return;
            }

            lastResult = data;
            lastSessionId = data._session_id || null;
            if (!lastSessionId || data.history_saved === false) {
                // The tests are fine; only the history row is missing (the
                // server logs why). Say so instead of failing silently.
                showToast("This run couldn't be saved to History.", 'info');
            }
            renderResults(data);
            showResults();
            const totalCases = (data.positive_test_cases || []).length +
                (data.negative_test_cases || []).length +
                (data.edge_cases || []).length +
                (data.assertions || []).length;
            showToast(`✅ ${totalCases} test cases generated`, 'success');
            loadHistory();
        } catch (err) {
            showError(NETWORK_FAILURE_MESSAGE, { sticky: true });
        } finally {
            setLoading(false);
        }
    });

    if (sampleBtn) {
        sampleBtn.addEventListener('click', () => {
            document.getElementById('endpoint').value = 'https://jsonplaceholder.typicode.com/posts/1';
            document.getElementById('method').value = 'GET';
            if (autoFetchCheckbox) autoFetchCheckbox.checked = true;
            if (stabilityCheckbox) stabilityCheckbox.checked = true;
            updateStabilityAvailability();
            if (sampleResponseGroup) sampleResponseGroup.classList.remove('hidden');
            // Clear any stale advanced-field values so the sample runs clean
            ['headers', 'requestBody', 'sampleResponse'].forEach((id) => {
                const el = document.getElementById(id);
                if (el) el.value = '';
            });
            // The button performs the action of the currently active mode:
            // a security scan in Security mode, an agent check in Agent mode,
            // generation otherwise.
            if (currentMode === 'agent') {
                // Safe public GET: runs straight away, no confirm panel.
                agentConfirmBypass = true;
                runAgentBtn.click();
            } else if (currentMode === 'security') {
                // The scan handler rejects with no category selected, so for a
                // one-click sample select all if the user hasn't picked any.
                const boxes = owaspCategoriesEl.querySelectorAll('input[type="checkbox"]');
                if (boxes.length && !selectedCategories().length) {
                    boxes.forEach((cb) => {
                        cb.checked = true;
                        cb.dispatchEvent(new Event('change', { bubbles: true }));  // sync any derived state
                    });
                }
                // Defer so the checked state is committed before the scan reads
                // selectedCategories() — a same-tick click can read stale boxes.
                // The sample targets a safe public read-only endpoint, so it
                // skips the write-method confirmation panel.
                setTimeout(() => {
                    scanConfirmBypass = true;
                    runScanBtn.click();
                }, 0);  // single scan code path — no duplicate fetch
            } else if (form.requestSubmit) {
                form.requestSubmit();
            } else {
                form.dispatchEvent(new Event('submit', { cancelable: true }));
            }
        });
    }

    // --- Paste cURL: fill the form from a copied cURL command ---
    // Parsed entirely in the browser (web/static/curl.js). Works for both
    // Functional and Security mode since they share #testForm.
    const curlToggle = document.getElementById('curlToggle');
    const curlPanel = document.getElementById('curlPanel');
    const curlInput = document.getElementById('curlInput');
    const curlFillBtn = document.getElementById('curlFillBtn');
    const curlFeedback = document.getElementById('curlFeedback');
    const endpointInput = document.getElementById('endpoint');

    // Mirrors _SENSITIVE_HEADER_HINTS in core/database.py.
    const SENSITIVE_HEADER_HINTS = ['authorization', 'auth', 'cookie', 'token', 'secret',
        'password', 'passwd', 'pwd', 'api-key', 'apikey', 'api_key', 'credential',
        'x-csrf', 'session', 'access-key', 'private-key', 'bearer'];
    const SENSITIVE_QUERY_PARAMS = ['api_key', 'apikey', 'key', 'token', 'access_token',
        'sig', 'signature', 'secret'];

    function setCurlFeedback(lines, kind) {
        if (!curlFeedback) return;
        curlFeedback.className = `curl-feedback ${kind === 'ok' ? 'is-ok' : 'is-err'}`;
        curlFeedback.innerHTML = lines
            .map((l) => `<span class="${l.cls || ''}">${escapeHtml(l.text)}</span>`)
            .join('');
    }

    function applyCurl(text, source /* 'panel' | 'paste' */) {
        if (!window.ApitrekCurl) return;
        const result = window.ApitrekCurl.parseCurl(text);

        if (!result.ok) {
            if (source === 'paste' && curlPanel && curlToggle) {
                curlPanel.classList.remove('hidden');
                curlToggle.setAttribute('aria-expanded', 'true');
                if (curlInput) curlInput.value = text;
            }
            setCurlFeedback([{ text: result.error }], 'err');
            return;
        }

        document.getElementById('endpoint').value = result.url;
        if (result.method) document.getElementById('method').value = result.method;
        const headerCount = result.headers ? Object.keys(result.headers).length : 0;
        document.getElementById('headers').value = headerCount
            ? JSON.stringify(result.headers, null, 2) : '';
        document.getElementById('requestBody').value = result.body
            ? JSON.stringify(result.body, null, 2) : '';
        // An old sample from a different endpoint would give wrong grounding.
        document.getElementById('sampleResponse').value = '';
        setFieldError('endpoint', 'endpointError', null);
        setFieldError('headers', 'headersError', null);
        setFieldError('requestBody', 'requestBodyError', null);
        if (headerCount || result.body) {
            document.getElementById('advancedFields').open = true;
        }

        const lines = [{ text: window.ApitrekCurl.describeParse(result) }];
        result.notes.forEach((n) => lines.push({ text: n, cls: 'curl-note' }));

        const headerBlob = Object.keys(result.headers || {}).join(' ').toLowerCase();
        if (SENSITIVE_HEADER_HINTS.some((h) => headerBlob.includes(h))) {
            lines.push({
                text: "Auth detected. It's used only to run your requests and is masked before anything is saved to History.",
                cls: 'curl-note',
            });
        }
        try {
            const params = new URL(result.url).searchParams;
            for (const [k] of params) {
                if (SENSITIVE_QUERY_PARAMS.includes(k.toLowerCase())) {
                    lines.push({
                        text: 'This URL has a key in the query string. URLs are sent to the AI provider during generation — prefer passing keys as a header.',
                        cls: 'curl-warn',
                    });
                    break;
                }
            }
        } catch (err) { /* relative or odd URL — skip the check */ }

        setCurlFeedback(lines, 'ok');
        // The feedback box may be closed/hidden — confirm the fill visibly too.
        showToast('Filled the form from your pasted cURL.', 'success');
    }

    if (curlToggle && curlPanel) {
        curlToggle.addEventListener('click', () => {
            const hidden = curlPanel.classList.toggle('hidden');
            curlToggle.setAttribute('aria-expanded', String(!hidden));
        });
    }
    if (curlFillBtn && curlInput) {
        curlFillBtn.addEventListener('click', () => applyCurl(curlInput.value, 'panel'));
        curlInput.addEventListener('input', () => curlFeedback.classList.add('hidden'));
    }
    if (endpointInput) {
        // Auto-detect a pasted cURL in the endpoint field. Must run on paste,
        // not submit — the form's native url/required validation would reject
        // the raw cURL string before the submit handler ever runs.
        endpointInput.addEventListener('paste', (e) => {
            const text = e.clipboardData && e.clipboardData.getData('text');
            if (text && window.ApitrekCurl && window.ApitrekCurl.looksLikeCurl(text)) {
                e.preventDefault();
                applyCurl(text, 'paste');
            }
        });
        // Fallback for drag-drop / autofill, which don't fire paste.
        endpointInput.addEventListener('change', () => {
            const value = endpointInput.value;
            if (value && window.ApitrekCurl && window.ApitrekCurl.looksLikeCurl(value)) {
                applyCurl(value, 'paste');
            }
        });
    }

    copyBtn.addEventListener('click', () => {
        if (!lastResult) return;
        // Strip internal underscore-prefixed keys (_session_id, _provider, _error,
        // nested _dbId) at every depth so the copied JSON is clean, portable output.
        const stripInternal = (key, value) => (key.startsWith('_') ? undefined : value);
        const json = JSON.stringify(lastResult, stripInternal, 2);
        navigator.clipboard.writeText(json).then(() => {
            const original = copyBtn.textContent;
            copyBtn.textContent = 'Copied!';
            copyBtn.classList.add('btn-flash');
            setTimeout(() => {
                copyBtn.textContent = original;
                copyBtn.classList.remove('btn-flash');
            }, 1500);
            showToast('📋 Copied to clipboard', 'success');
        });
    });

    exportBtn.addEventListener('click', () => {
        if (!lastResult) {
            showError('Please generate test cases first before exporting.');
            return;
        }
        downloadFromApi('/export/python', {
            endpoint: document.getElementById('endpoint').value.trim(),
            method: document.getElementById('method').value,
            test_data: lastResult,
        }, 'test_api.py', 'Pytest script exported.', { wrap: true });
    });

    const exportPostmanBtn = document.getElementById('exportPostmanBtn');
    exportPostmanBtn.addEventListener('click', () => {
        if (!lastResult) {
            showError('Please generate test cases first before exporting.');
            return;
        }
        downloadFromApi('/export/postman', {
            endpoint: document.getElementById('endpoint').value.trim(),
            method: document.getElementById('method').value,
            test_data: lastResult,
        }, 'collection.json', 'Postman collection exported.', { wrap: true });
    });

    const cicdPreview = document.getElementById('cicdPreview');
    const cicdYaml = document.getElementById('cicdYaml');
    const cicdFilename = document.getElementById('cicdFilename');
    const cicdCopyBtn = document.getElementById('cicdCopyBtn');
    const cicdDownloadBtn = document.getElementById('cicdDownloadBtn');
    const cicdCards = document.querySelectorAll('.export-format-card');

    let cicdContent = null;
    let cicdFile = null;

    function setCicdActionsEnabled(enabled) {
        cicdCopyBtn.disabled = !enabled;
        cicdDownloadBtn.disabled = !enabled;
        cicdCopyBtn.classList.toggle('disabled', !enabled);
        cicdDownloadBtn.classList.toggle('disabled', !enabled);
    }

    // Start disabled until a successful pipeline fetch populates content.
    setCicdActionsEnabled(false);

    cicdCards.forEach((card) => {
        card.addEventListener('click', async () => {
            if (!lastResult) {
                showError('Please generate test cases first before exporting.');
                return;
            }

            cicdCards.forEach((c) => c.classList.remove('selected'));
            card.classList.add('selected');

            const endpoint = document.getElementById('endpoint').value.trim();
            const method = document.getElementById('method').value;

            try {
                const res = await fetch('/api/export/cicd', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: encodeExportBody({
                        format: card.dataset.format,
                        endpoint,
                        method,
                        test_data: lastResult,
                    }),
                });

                if (!res.ok) {
                    showError(await exportErrorMessage(res));
                    setCicdActionsEnabled(false);
                    return;
                }
                const data = await res.json().catch(() => ({}));

                if (!data.yaml_content || !data.yaml_content.trim()) {
                    showError('Pipeline generation returned no content — please regenerate the test cases and try again.');
                    cicdPreview.classList.add('hidden');
                    setCicdActionsEnabled(false);
                    return;
                }

                cicdContent = data.yaml_content;
                cicdFile = data.filename;
                cicdYaml.textContent = cicdContent;
                cicdFilename.textContent = cicdFile;
                cicdPreview.classList.remove('hidden');
                setCicdActionsEnabled(true);
            } catch (err) {
                showError('Export failed. Please make sure the server is running.');
                setCicdActionsEnabled(false);
            }
        });
    });

    cicdCopyBtn.addEventListener('click', () => {
        if (!cicdContent) return;
        navigator.clipboard.writeText(cicdContent).then(() => {
            const original = cicdCopyBtn.textContent;
            cicdCopyBtn.textContent = 'Copied!';
            cicdCopyBtn.classList.add('btn-flash');
            setTimeout(() => {
                cicdCopyBtn.textContent = original;
                cicdCopyBtn.classList.remove('btn-flash');
            }, 1500);
            showToast('📋 Copied to clipboard', 'success');
        });
    });

    cicdDownloadBtn.addEventListener('click', () => {
        if (!cicdContent) return;
        triggerDownload(new Blob([cicdContent], { type: 'text/yaml' }), cicdFile || 'pipeline.yml');
        showToast('Pipeline config exported.', 'success');
    });

    const runAllBtn = document.getElementById('runAllBtn');
    const executionSummary = document.getElementById('executionSummary');
    const executionProgress = document.getElementById('executionProgress');
    const executionProgressFill = document.getElementById('executionProgressFill');
    const executionProgressText = document.getElementById('executionProgressText');

    function registerCaseCard(el, data, category) {
        const entry = {
            el,
            data,
            category,
            runBtn: el.querySelector('.btn-run'),
            row: el.querySelector('.case-row'),
            body: el.querySelector('.case-body'),
            detailsEl: el.querySelector('.case-details'),
        };
        entry.row.addEventListener('click', () => {
            const nowHidden = entry.body.classList.toggle('hidden');
            entry.el.classList.toggle('open', !nowHidden);
        });
        entry.runBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            runSingleTest(entry);
        });
        caseCards.push(entry);
    }

    function getRequestExtras() {
        let headers = null;
        let body = null;
        try {
            const raw = document.getElementById('headers').value.trim();
            if (raw) headers = JSON.parse(raw);
        } catch (err) { /* send without headers if unparseable */ }
        try {
            const raw = document.getElementById('requestBody').value.trim();
            if (raw) body = JSON.parse(raw);
        } catch (err) { /* send without body if unparseable */ }
        return { headers, body };
    }

    // --- Execution outcomes -------------------------------------------------
    // Five honest outcomes; `passed` boolean kept for older saved results.
    function outcomeOf(result) {
        return result.outcome || (result.passed ? 'passed' : 'failed');
    }

    const OUTCOME_UI = {
        passed: {
            verdict: 'Passed', badge: 'PASSED', badgeClass: 'passed',
            cardClass: 'test-pass', stripClass: 'outcome--pass',
        },
        failed: {
            verdict: 'Failed', badge: 'FAILED', badgeClass: 'failed',
            cardClass: 'test-fail', stripClass: 'outcome--fail',
        },
        needs_review: {
            verdict: 'Needs review', badge: 'NEEDS REVIEW', badgeClass: 'needs-review',
            cardClass: 'test-review', stripClass: 'outcome--review',
        },
        not_run: {
            verdict: 'Not run', badge: 'NOT RUN', badgeClass: 'not-run',
            cardClass: 'test-notrun', stripClass: 'outcome--skipped',
        },
        skipped: {
            verdict: 'Skipped', badge: 'SKIPPED', badgeClass: 'skipped',
            cardClass: 'test-skipped', stripClass: 'outcome--skipped',
        },
    };

    // True when a case expects only 401/403 — a login test.
    function expectsOnlyAuthStatuses(data) {
        const expected = data && (data.expected_status !== undefined
            ? data.expected_status
            : (data.expected && data.expected.status_code));
        if (expected === undefined || expected === null) return false;
        const list = Array.isArray(expected) ? expected : [expected];
        const codes = list.map(Number).filter((n) => Number.isInteger(n));
        return codes.length > 0 && codes.every((n) => n === 401 || n === 403);
    }

    function buildDetailsHtml(result, caseData) {
        const ui = OUTCOME_UI[outcomeOf(result)] || OUTCOME_UI.failed;
        // Lead line: only show "expected X → got Y" when the status itself is
        // the mismatch. When the status matched but a rule failed, say so —
        // printing "expected 200 → got 200" as the headline is misleading.
        const checks = (result.assertion_results || []).filter((a) => a.kind !== 'info');
        const statusCheck = checks.find((a) => String(a.assertion || '').startsWith('Status code is'));
        const failedChecks = checks.filter((a) => a.passed === false && a.verifiable !== false);
        let headLine;
        if (failedChecks.length && !(statusCheck && statusCheck.passed === false)) {
            // Name the first failing check instead of a generic "see below" —
            // the rule text plus its concrete detail (e.g. "value differs").
            const first = failedChecks[0];
            headLine = `${escapeHtml(String(first.assertion))} — ` +
                `${escapeHtml(String(first.detail))}`;
        } else {
            headLine = `expected ${result.expected_status ?? '—'} &rarr; got ${result.actual_status ?? '—'}`;
        }
        const outcome = outcomeOf(result);
        // A not-run card never reached the API: no "expected → got" line,
        // only the reason below.
        const statusSpan = outcome === 'not_run' ? ''
            : `<span class="outcome-status">${headLine}</span>`;
        let html = `<div class="outcome ${ui.stripClass}">
            <span class="outcome-verdict">${escapeHtml(window.ApitrekFormat.badgeText(result, ui.verdict))}</span>
            ${statusSpan}
        </div>`;
        if (window.ApitrekFormat.isStatusOnly(result)) {
            // Never looks as if it proved more than the status code.
            html += `<div class="detail-row status-only-note">${escapeHtml(window.ApitrekFormat.STATUS_ONLY_NOTE)}</div>`;
        }

        if (result.error_message) {
            // A refused/blocked/skipped request is neutral info, not a red failure.
            const neutral = outcome === 'not_run' || outcome === 'skipped';
            const errClass = neutral ? 'detail-row' : 'detail-row assertion-fail';
            html += `<div class="${errClass}">${escapeHtml(result.error_message)}</div>`;
        } else if (outcome === 'not_run' || outcome === 'skipped') {
            // A not-run/skipped card always explains itself — never a bare badge.
            const fallback = outcome === 'not_run'
                ? 'Not sent: no reason was recorded for this result.'
                : 'This test was skipped.';
            html += `<div class="detail-row">${fallback}</div>`;
        }

        // When the user's own credentials are rejected (or missing), a 401/403
        // on a non-login test means the login wall blocked it — say so instead
        // of letting it read as an ordinary failure.
        const authCheck = lastResult && lastResult.auth_check;
        if (authCheck && (authCheck.state === 'rejected' || authCheck.state === 'required')
            && outcomeOf(result) === 'failed'
            && (result.actual_status === 401 || result.actual_status === 403)
            && !expectsOnlyAuthStatuses(caseData)) {
            html += `<div class="detail-row login-blocked-note">Blocked by login before anything else was checked — see the banner above.</div>`;
        }

        // "Request sent" info lines contradict a not-run card; leave them out.
        const lines = (result.assertion_results || [])
            .filter((a) => !(outcome === 'not_run' && a.kind === 'info'));
        if (lines.length) {
            html += '<ul class="assertion-list">' + lines.map((a) => {
                // Info lines (what was sent) are neutral notes, never checks.
                if (a.kind === 'info') {
                    return `<li class="assertion-line assertion-line--info">` +
                        `&#8505; ${escapeHtml(a.assertion)} — ${escapeHtml(a.detail)}</li>`;
                }
                // Unverifiable rules (mechanical check impossible) render amber with a
                // distinct icon — never the green ✓ reserved for verified passes.
                let stateClass, icon;
                if (a.verifiable === false) {
                    stateClass = 'assertion-line--unverified';
                    icon = '&#126;'; // ~
                } else if (a.passed) {
                    stateClass = 'assertion-line--verified';
                    icon = '&#10003;';
                } else {
                    stateClass = 'assertion-line--failed';
                    icon = '&#10007;';
                }
                return `<li class="assertion-line ${stateClass}">` +
                    `${icon} ${escapeHtml(a.assertion)} — ${escapeHtml(a.detail)}</li>`;
            }).join('') + '</ul>';
        }

        if (result.actual_response_preview) {
            html += `<details class="response-body">
                <summary>Response body</summary>
                <pre class="response-preview">${escapeHtml(result.actual_response_preview)}</pre>
            </details>`;
        }
        return html;
    }

    function applyExecutionResult(entry, result) {
        entry.execResult = result;
        const ui = OUTCOME_UI[outcomeOf(result)] || OUTCOME_UI.failed;
        entry.el.classList.remove('test-pass', 'test-fail', 'test-review', 'test-notrun', 'test-skipped');
        entry.el.classList.add(ui.cardClass);

        // Status badge in the compact row
        const badge = entry.el.querySelector('.status-badge');
        badge.className = `status-badge ${ui.badgeClass}`;
        badge.textContent = window.ApitrekFormat.badgeText(result, ui.badge);

        updateGroundBadge(entry, outcomeOf(result));
        entry.detailsEl.innerHTML = buildDetailsHtml(result, entry.data);
        entry.detailsEl.classList.remove('hidden');
        // Reveal the card body so the outcome is visible; auto-expand on
        // failure AND on not-run/skipped — a card that never reached the API
        // must show its reason up front, never a bare badge.
        const outcome = outcomeOf(result);
        if (outcome === 'failed' || outcome === 'not_run' || outcome === 'skipped') {
            entry.body.classList.remove('hidden');
            entry.el.classList.add('open');
        }
        entry.runBtn.textContent = 'Re-run';
    }

    // "⚠ unverified" describes the AI's guess when it wrote the rule. Once a
    // real check ran (passed or failed), the badge says so in a neutral style
    // so it doesn't read as a contradiction of the run result. Text only; no
    // logic changes.
    const GROUND_CHECKED_HTML = "<p class=\"ev-detail\">The AI couldn't point to the exact field when it wrote this rule, but the run checked it against the real response.</p>";

    function restoredBody(text) {
        const format = window.ApitrekFormat;
        return format ? format.prettyBody(text || '') : (text || '');
    }

    function updateGroundBadge(entry, outcome) {
        if (entry.category !== 'assertion') return;
        if (entry.data.grounded === true) {
            // "based on real reply" next to NEEDS REVIEW is shown grey, so it
            // doesn't read as a green contradiction of the status.
            const grounded = entry.el.querySelector('.ground-badge');
            if (grounded) grounded.classList.toggle('ground-muted', outcome === 'needs_review');
            return;
        }
        const badge = entry.el.querySelector('.ground-badge');
        const panel = entry.el.querySelector('.ground-evidence');
        if (!badge || !panel) return;
        const checked = outcome === 'passed' || outcome === 'failed';
        if (badge.classList.contains('ground-checked') === checked) return;
        badge.classList.toggle('ground-checked', checked);
        badge.classList.toggle('ground-unverified', !checked);
        panel.classList.toggle('is-neutral', checked);
        panel.classList.toggle('is-warn', !checked);
        badge.firstChild.textContent = checked ? 'checked on run ' : '⚠ unverified ';
        // Re-render the popup on next open, with the matching text.
        delete panel.dataset.rendered;
        panel.innerHTML = '';
        panel.classList.add('hidden');
        badge.setAttribute('aria-expanded', 'false');
        badge.querySelector('.ground-caret').textContent = '▾';
    }

    // A skipped case is never sent — not even to Apitrek's own run endpoint.
    function skippedResult(entry) {
        const skip = entry.data.skip || {};
        return {
            decided_in_browser: true,
            passed: false,
            outcome: 'skipped',
            expected_status: entry.data.expected ? entry.data.expected.status_code ?? null : null,
            actual_status: null,
            assertion_results: [],
            actual_response_preview: '',
            error_message: skip.reason || 'This test was skipped.',
        };
    }

    // When Apitrek's OWN /api/execute-single call fails, the API was never
    // tested — record "not run" with a plain reason instead of a red FAILED.
    function notRunReason(err) {
        if (err && err.status === 403 && !err.hasDetail) {
            return "Not sent: Apitrek's hosting firewall blocked this request, likely because of the test payload. The API was never contacted.";
        }
        if (err && err.status === 429) {
            return "Not sent: Apitrek's rate limit was reached. Wait a minute and run it again.";
        }
        if (err && !err.status) {
            return "Not sent: couldn't reach Apitrek's server. Check your connection and try again.";
        }
        return (err && err.message) || 'Execution failed';
    }

    function notRunResult(err) {
        return {
            decided_in_browser: true,
            passed: false,
            outcome: 'not_run',
            expected_status: null,
            actual_status: null,
            assertion_results: [],
            actual_response_preview: '',
            error_message: notRunReason(err),
        };
    }

    // Round 12: any card that sends POST, PUT, PATCH or DELETE (the method
    // the user chose, or another one the card picked) is sent only after one
    // confirm; the server refuses it otherwise.
    const WRITE_METHODS = window.ApitrekFormat.WRITE_METHODS;

    function writeMethodOf(entry) {
        return window.ApitrekFormat.writeMethodOf(entry.data, document.getElementById('method').value);
    }

    function notSentWriteResult(entry) {
        return {
            decided_in_browser: true,
            passed: false,
            outcome: 'not_run',
            expected_status: entry.data.expected ? entry.data.expected.status_code ?? null : null,
            actual_status: null,
            assertion_results: [],
            actual_response_preview: '',
            error_message: window.ApitrekFormat.WRITE_DECLINED_REASON,
        };
    }

    // One Send / Don't send question above ``beforeEl``. Resolves true to
    // send, false otherwise.
    function askToSend(slotId, beforeEl, text) {
        return new Promise((resolve) => {
            const slot = confirmSlot(slotId, beforeEl);
            beforeEl.before(slot);
            const msg = document.createElement('p');
            msg.className = 'scan-confirm-msg';
            msg.textContent = text;
            const done = (send) => {
                slot.classList.add('hidden');
                resolve(send);
            };
            const sendBtn = document.createElement('button');
            sendBtn.type = 'button';
            sendBtn.className = 'btn-danger';
            sendBtn.textContent = 'Send';
            sendBtn.addEventListener('click', () => done(true));
            const skipBtn = document.createElement('button');
            skipBtn.type = 'button';
            skipBtn.className = 'btn-secondary';
            skipBtn.textContent = "Don't send";
            skipBtn.addEventListener('click', () => done(false));
            slot.innerHTML = '';
            slot.append(msg, sendBtn, skipBtn);
            slot.classList.remove('hidden');
        });
    }

    // "3 tests send POST or DELETE to api.x.io. On a real API that can
    // create or change data. Send them?"
    function confirmWrites(entries, beforeEl) {
        const host = window.ApitrekFormat.hostOf(document.getElementById('endpoint').value.trim());
        const text = window.ApitrekFormat.writesConfirmText(
            entries.length, entries.map(writeMethodOf), host);
        return askToSend('writeConfirmPanel', beforeEl, text);
    }

    async function executeOne(entry, writeConfirmed = false) {
        const { headers, body } = getRequestExtras();
        // Base64, like the exports: SQL-injection and path-traversal cards
        // would otherwise be blocked by the hosting firewall.
        const res = await fetch('/api/execute-single', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: encodeExportBody({
                endpoint: document.getElementById('endpoint').value.trim(),
                method: document.getElementById('method').value,
                headers,
                body,
                test_case: {
                    ...entry.data,
                    category: entry.category,
                    ...(writeConfirmed ? { write_confirmed: true } : {}),
                },
                session_id: lastSessionId,
                sample_etag: (lastResult && lastResult.sample_etag) || null,
            }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            // Carry the status so the catch can tell a firewall block / rate
            // limit / network failure apart from an ordinary error detail.
            const err = new Error(data.detail || `Execution failed (${res.status})`);
            err.status = res.status;
            err.hasDetail = Boolean(data.detail);
            throw err;
        }
        return data;
    }

    async function runSingleTest(entry) {
        hideError();
        const write = writeMethodOf(entry);
        if (write && !(await confirmWrites([entry], entry.el))) {
            applyExecutionResult(entry, notSentWriteResult(entry));
            refreshFunctionalScorecard();
            return;
        }
        entry.runBtn.disabled = true;
        entry.runBtn.textContent = 'Running...';
        try {
            const result = entry.data.skip ? skippedResult(entry) : await executeOne(entry, Boolean(write));
            applyExecutionResult(entry, result);
            refreshFunctionalScorecard();
            validateContract(result);
            if (result.history_saved === false) {
                showToast("The result couldn't be saved to History — it will be missing after reload.", 'error');
            }
        } catch (err) {
            applyExecutionResult(entry, notRunResult(err));
            refreshFunctionalScorecard();
        } finally {
            entry.runBtn.disabled = false;
        }
    }

    function setExecutionUiDisabled(disabled) {
        runAllBtn.disabled = disabled;
        caseCards.forEach((entry) => { entry.runBtn.disabled = disabled; });
    }

    // --- Execution summary bar (shared by Run All and history restore) -------
    function tallyRunOutcomes() {
        const tally = { passed: 0, statusOnly: 0, failed: 0, needsReview: 0, notRun: 0, skipped: 0, totalDuration: 0 };
        caseCards.forEach((entry) => {
            if (!entry.execResult) return;
            tally.totalDuration += entry.execResult.duration_ms || 0;
            const outcome = outcomeOf(entry.execResult);
            if (outcome === 'passed') {
                tally.passed++;
                if (window.ApitrekFormat.isStatusOnly(entry.execResult)) tally.statusOnly++;
            }
            else if (outcome === 'failed') { tally.failed++; }
            else if (outcome === 'needs_review') { tally.needsReview++; }
            else if (outcome === 'skipped') { tally.skipped++; }
            else { tally.notRun++; }
        });
        return tally;
    }

    function renderExecutionSummaryBar(tally) {
        // Pass rate counts only decided cases — needs-review, not-run and
        // skipped are honest non-answers, not failures.
        const decided = tally.passed + tally.failed;
        const rate = decided ? Math.round((tally.passed / decided) * 100) : 0;
        let barHtml = '';
        if (tally.passed) barHtml += `<span>✅ ${window.ApitrekFormat.passedSummary(tally.passed, tally.statusOnly)}</span>`;
        if (tally.failed) barHtml += `<span>❌ ${tally.failed} Failed</span>`;
        if (tally.needsReview) barHtml += `<span>⚠ ${tally.needsReview} Needs review</span>`;
        if (tally.notRun) barHtml += `<span>⊘ ${tally.notRun} Not run</span>`;
        if (tally.skipped) barHtml += `<span>⊘ ${tally.skipped} Skipped</span>`;
        barHtml += `<span>📊 ${rate}% passed</span>` +
            `<span>⏱️ ${tally.totalDuration}ms</span>` +
            `<button type="button" class="summary-dismiss" aria-label="Dismiss">&times;</button>`;
        executionSummary.innerHTML = barHtml;
        executionSummary.querySelector('.summary-dismiss').addEventListener('click', () => {
            executionSummary.classList.add('hidden');
        });
        executionSummary.classList.remove('hidden');
    }

    runAllBtn.addEventListener('click', async () => {
        if (!lastResult || !caseCards.length) {
            showError('Please generate test cases first before running them.');
            return;
        }
        hideError();
        // Ask once before any write request is sent.
        const writes = caseCards.filter((e) => writeMethodOf(e));
        const sendWrites = writes.length ? await confirmWrites(writes, runAllBtn) : false;
        executionSummary.classList.add('hidden');
        executionProgress.classList.remove('hidden');
        setExecutionUiDisabled(true);

        const total = caseCards.length;
        let lastExecution = null;
        let unsavedResults = 0;

        for (let i = 0; i < total; i++) {
            const entry = caseCards[i];
            executionProgressText.textContent = `Running test ${i + 1} of ${total}...`;
            executionProgressFill.style.width = `${(i / total) * 100}%`;
            try {
                const write = writeMethodOf(entry);
                let result;
                if (entry.data.skip) {
                    result = skippedResult(entry);
                } else if (write && !sendWrites) {
                    result = notSentWriteResult(entry);
                } else {
                    result = await executeOne(entry, Boolean(write));
                }
                applyExecutionResult(entry, result);
                if (result.history_saved === false) unsavedResults += 1;
                lastExecution = result;
            } catch (err) {
                // Apitrek's own call failed (firewall, rate limit, network) —
                // the API was never contacted, so this is "not run", not failed.
                applyExecutionResult(entry, notRunResult(err));
            }
        }

        executionProgressFill.style.width = '100%';
        executionProgressText.textContent = 'Done';
        refreshFunctionalScorecard();
        if (lastExecution) validateContract(lastExecution);
        const tally = tallyRunOutcomes();
        renderExecutionSummaryBar(tally);
        setExecutionUiDisabled(false);
        if (unsavedResults) {
            showToast(`${unsavedResults} result(s) couldn't be saved to History — they will be missing after reload.`, 'error');
        }
        if (!(await saveClientResults())) {
            showToast("This run couldn't be saved to History.", 'info');
        }
        // Red icon only when nothing passed; a mostly-green run stays neutral.
        const toastType = tally.failed === 0 ? 'success' : (tally.passed > 0 ? 'info' : 'error');
        showToast(runCompleteMessage(tally), toastType);
        loadHistory();
    });

    // "Run complete: 6 passed, 7 failed, 5 need review, 1 not run" — the
    // same tally the summary bar shows, so the two never disagree.
    function runCompleteMessage(tally) {
        const parts = [`${tally.passed} passed`, `${tally.failed} failed`];
        if (tally.needsReview) parts.push(`${tally.needsReview} need review`);
        if (tally.notRun) parts.push(`${tally.notRun} not run`);
        if (tally.skipped) parts.push(`${tally.skipped} skipped`);
        return `Run complete: ${parts.join(', ')}`;
    }

    // Skipped and not-run results decided in the browser never reached the
    // server. Save them in one call (outcome and reason only, no request
    // data) so a History reload shows them instead of "Pending". A not-run
    // result the server returned is already saved, with its time.
    // Returns false only when a save was needed and failed.
    async function saveClientResults() {
        if (!lastSessionId) return true;
        // Only results the browser decided; the server saved its own.
        const results = window.ApitrekFormat.resultsToSave(caseCards);
        if (!results.length) return true;
        try {
            const res = await fetch(`/api/history/sessions/${lastSessionId}/results`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(results),
            });
            return res.ok;
        } catch (err) {
            return false;
        }
    }

    // --- Security scanning mode ---
    const modeFunctionalBtn = document.getElementById('modeFunctional');
    const modeSecurityBtn = document.getElementById('modeSecurity');
    const modeSubtitle = document.getElementById('modeSubtitle');
    const securitySection = document.getElementById('securitySection');
    const securityResults = document.getElementById('securityResults');
    const securityWarning = document.getElementById('securityWarning');
    const dismissWarningBtn = document.getElementById('dismissWarningBtn');
    const owaspCategoriesEl = document.getElementById('owaspCategories');
    let activeSeverity = 'all';
    const runScanBtn = document.getElementById('runScanBtn');
    const riskScoreFill = document.getElementById('riskScoreFill');
    const riskScoreLabel = document.getElementById('riskScoreLabel');
    const riskContextNote = document.getElementById('riskContextNote');
    const scanSummary = document.getElementById('scanSummary');
    const findingsBody = document.getElementById('findingsBody');
    const securityScanLoading = document.getElementById('securityScanLoading');
    const securityScanError = document.getElementById('securityScanError');
    const exportSecMdBtn = document.getElementById('exportSecMdBtn');
    const exportSecHtmlBtn = document.getElementById('exportSecHtmlBtn');

    let lastScan = null;
    let owaspLoaded = false;

    // --- Agent Readiness mode ---
    const modeAgentBtn = document.getElementById('modeAgent');
    const agentSection = document.getElementById('agentSection');
    const agentResults = document.getElementById('agentResults');
    const runAgentBtn = document.getElementById('runAgentBtn');

    // One place for each mode's nav button, title and subtitle.
    const MODE_META = {
        functional: {
            nav: 'modeFunctional', title: 'Functional Testing',
            subtitle: 'Generate and execute API test cases',
            empty: 'Enter an endpoint and run to generate executable test cases here.',
        },
        security: {
            nav: 'modeSecurity', title: 'Security Scanning',
            subtitle: 'Scan for OWASP API Top 10 vulnerabilities',
            empty: 'Enter an endpoint and run a scan to see findings here.',
        },
        agent: {
            nav: 'modeAgent', title: 'Agent Readiness',
            subtitle: 'Check if an AI agent could use this API without help',
            empty: 'Enter an endpoint and run a check to see how an AI agent would do.',
        },
    };
    let currentMode = 'functional';

    function setMode(mode) {
        if (!MODE_META[mode]) mode = 'functional';
        currentMode = mode;
        Object.entries(MODE_META).forEach(([key, meta]) => {
            const btn = document.getElementById(meta.nav);
            if (btn) btn.classList.toggle('active', key === mode);
        });
        document.body.classList.toggle('security-mode-active', mode === 'security');
        document.body.classList.toggle('agent-mode-active', mode === 'agent');
        modeSubtitle.textContent = MODE_META[mode].subtitle;
        const emptyText = document.getElementById('emptyStateText');
        if (emptyText) emptyText.textContent = MODE_META[mode].empty;
        securitySection.classList.toggle('hidden', mode !== 'security');
        agentSection.classList.toggle('hidden', mode !== 'agent');
        submitBtn.classList.toggle('hidden', mode !== 'functional');
        hideError();
        hideResults();
        // Switching modes always resets the Results panel to its empty state.
        securityResults.classList.add('hidden');
        agentResults.classList.add('hidden');
        if (mode === 'security' && !owaspLoaded) {
            loadOwaspCategories();
        }
    }

    // --- Sidebar view router (Modes + Workspace) ---
    const viewTitle = document.getElementById('viewTitle');
    const mainHeaderActions = document.querySelector('.main-header-actions');
    const viewEls = {
        testing: document.getElementById('view-testing'),
        history: document.getElementById('view-history'),
        collections: document.getElementById('view-collections'),
        documentation: document.getElementById('view-documentation'),
    };
    const VIEW_META = {
        history: { title: 'History', subtitle: 'Reload, rerun, or delete past sessions' },
        collections: { title: 'Collections', subtitle: 'Saved request collections' },
        documentation: { title: 'Documentation', subtitle: 'How to use Apitrek' },
    };

    function setActiveNav(id) {
        document.querySelectorAll('.nav-item').forEach((n) => n.classList.remove('active'));
        const el = document.getElementById(id);
        if (el) el.classList.add('active');
    }

    function showView(name) {
        Object.entries(viewEls).forEach(([key, el]) => {
            if (el) el.classList.toggle('hidden', key !== name);
        });
        if (mainHeaderActions) mainHeaderActions.classList.toggle('hidden', name !== 'testing');
        const meta = VIEW_META[name];
        if (meta) {
            viewTitle.textContent = meta.title;
            modeSubtitle.textContent = meta.subtitle;
        }
        if (name === 'history') loadHistory();
        setSidebarOpen(false);
    }

    function goToTesting(mode) {
        setMode(mode);
        viewTitle.textContent = MODE_META[currentMode].title;
        setActiveNav(MODE_META[currentMode].nav);
        showView('testing');
    }

    modeFunctionalBtn.addEventListener('click', () => goToTesting('functional'));
    modeSecurityBtn.addEventListener('click', () => goToTesting('security'));
    modeAgentBtn.addEventListener('click', () => goToTesting('agent'));
    document.getElementById('navHistory').addEventListener('click', () => {
        setActiveNav('navHistory');
        showView('history');
    });
    document.getElementById('navCollections').addEventListener('click', () => {
        setActiveNav('navCollections');
        showView('collections');
    });
    document.getElementById('navDocs').addEventListener('click', () => {
        setActiveNav('navDocs');
        showView('documentation');
    });

    dismissWarningBtn.addEventListener('click', () => securityWarning.classList.add('hidden'));

    async function loadOwaspCategories() {
        // Hide the whole field (heading included) until the checkboxes are
        // ready — otherwise "OWASP Categories" sits empty for ~1s.
        const group = owaspCategoriesEl.closest('.form-group');
        if (group) group.classList.add('hidden');
        try {
            const res = await fetch('/api/security/owasp-categories');
            const categories = await res.json();
            owaspCategoriesEl.innerHTML = categories.map((c) => `
                <label class="owasp-category-item">
                    <input type="checkbox" value="${escapeHtml(c.id)}" checked>
                    <span>
                        <strong>${escapeHtml(c.id)}</strong> — ${escapeHtml(c.name)}<br>
                        <span class="cat-desc">${escapeHtml(c.description)}</span>
                    </span>
                </label>
            `).join('');
            owaspLoaded = true;
            if (group) group.classList.remove('hidden');
        } catch (err) {
            if (group) group.classList.remove('hidden');
            owaspCategoriesEl.innerHTML = '<p class="case-desc">Could not load OWASP categories. Is the server running?</p>';
        }
    }

    function selectedCategories() {
        return Array.from(owaspCategoriesEl.querySelectorAll('input:checked')).map((cb) => cb.value);
    }

    function riskBand(score) {
        if (score >= 76) return { cls: 'risk-red', label: 'Critical Risk' };
        if (score >= 51) return { cls: 'risk-orange', label: 'High Risk' };
        if (score >= 26) return { cls: 'risk-yellow', label: 'Medium Risk' };
        return { cls: 'risk-green', label: 'Low Risk' };
    }

    // Endpoints with no auth layer: the scanner detects this from a baseline
    // request and marks auth findings "Needs Review" — say so next to the score.
    // When the scan carries an auth_check, the login banner says it instead.
    function renderRiskContextNote(data) {
        if (!riskContextNote) return;
        const s = (data && data.summary) || {};
        if (s.auth_check) {
            riskContextNote.classList.add('hidden');
            return;
        }
        if (s.endpoint_is_public === true) {
            riskContextNote.textContent = 'This endpoint requires no authentication (a normal request succeeds without credentials), so access-control findings are marked "Needs Review" rather than vulnerabilities. Scan an authenticated API for a meaningful risk score.';
            riskContextNote.classList.remove('hidden');
        } else {
            riskContextNote.classList.add('hidden');
        }
    }

    function severityCounts(findings) {
        /* Canonical per-severity counts — the ONLY source for both the summary
           chips and the filter-tab badges, so the two can never disagree. */
        const counts = { Critical: 0, High: 0, Medium: 0, Low: 0 };
        (findings || []).forEach((f) => {
            if (counts[f.severity] !== undefined) counts[f.severity] += 1;
        });
        return counts;
    }

    // Muted container under the findings table for selected categories whose
    // probes don't apply to this endpoint's shape (kept out of the table and
    // every count — it is an explanation, not a result).
    function notApplicableSlot() {
        let el = document.getElementById('notApplicableList');
        if (!el) {
            const wrap = securityResults.querySelector('.findings-table-wrap');
            el = document.createElement('div');
            el.id = 'notApplicableList';
            if (wrap) wrap.after(el);
        }
        return el;
    }

    function renderScanResults(data) {
        securityResults.classList.remove('is-pending');
        if (securityScanLoading) securityScanLoading.classList.add('hidden');
        if (securityScanError) securityScanError.classList.add('hidden');
        const band = riskBand(data.risk_score || 0);
        riskScoreFill.style.width = `${data.risk_score || 0}%`;
        riskScoreFill.className = `risk-score-fill ${band.cls}`;
        riskScoreLabel.textContent = `Risk Score: ${data.risk_score}/100 — ${band.label}`;
        // The login banner replaces the old grey "requires no authentication"
        // paragraph — never show both.
        renderAuthBanner(securityResults, (data.summary || {}).auth_check);
        renderRiskContextNote(data);

        const s = data.summary || {};

        // Honest coverage scorecard above the summary chips: coverage = the
        // share of findings that reached a definite verdict (Secure or
        // Vulnerable); "Needs Review" is the un-covered remainder.
        const findings = data.findings || [];
        const secureCount = findings.filter((f) => f.finding === 'Secure').length;
        const vulnerableCount = s.vulnerable_count !== undefined
            ? s.vulnerable_count
            : findings.filter((f) => f.finding === 'Vulnerable').length;
        const reviewCount = s.needs_review_count || 0;
        const totalFindings = s.total_tests || findings.length;
        const decidedCount = secureCount + vulnerableCount;
        let scanSentence =
            `${decidedCount} of ${totalFindings} findings reached a definite verdict (secure or vulnerable).`;
        if (reviewCount) scanSentence += ` ${reviewCount} couldn't be auto-determined — review those manually.`;
        renderScorecard(
            scorecardSlot(securityResults, 'scanScorecard', securityResults.querySelector(':scope > h2')),
            {
                coverage: totalFindings ? (100 * (secureCount + vulnerableCount)) / totalFindings : 0,
                verified: secureCount,
                needsReview: reviewCount,
                failed: vulnerableCount,
                total: totalFindings,
                sentence: scanSentence,
                totalNoun: ['test', 'tests'],
                labels: { ok: 'secure', bad: 'vulnerable', ring: 'decided' },
            }
        );

        // Vulnerable / needs-review / per-severity counts live on the scorecard
        // and the filter tabs above — this row keeps only what it adds: duration.
        scanSummary.innerHTML =
            `<span class="chip">${((data.scan_duration_ms || 0) / 1000).toFixed(1)}s</span>`;

        activeSeverity = 'all';
        updateSeverityTabCounts();
        document.querySelectorAll('#severityTabs .result-tab').forEach((t) => {
            t.classList.toggle('active', t.dataset.sev === 'all');
        });
        renderFindings();
        const naSlot = notApplicableSlot();
        if (naSlot) {
            naSlot.innerHTML = (data.not_applicable || []).map((na) =>
                `<div class="not-applicable-line">Not applicable &middot; ` +
                `<strong>${escapeHtml(na.category)}</strong> — ${escapeHtml(na.reason)}</div>`
            ).join('');
        }
        // Take over the Results panel: hide the functional empty/skeleton/results.
        emptyState.classList.add('hidden');
        resultsSkeleton.classList.add('hidden');
        resultsSection.classList.add('hidden');
        securityResults.classList.remove('hidden');
    }

    function expectedForFinding(f) {
        if (f.check_kind === 'security_headers') return 'security headers present';
        if (f.check_kind === 'error_disclosure') return 'no stack traces / secrets';
        const id = f.test_case_id || '';
        if (id.startsWith('SEC-API7') || id.startsWith('SEC-API10')) return 'no SSRF signal';
        if (id.startsWith('SEC-API6-01')) return '429 (rate limited)';
        if (id.startsWith('SEC-API6-02')) return '409 (idempotent) or safe 2xx';
        if (f.expected_status) return String(f.expected_status);
        return '—';
    }

    function renderFindings() {
        if (!lastScan) return;
        const filter = activeSeverity;
        const findings = (lastScan.findings || []).filter(
            (f) => filter === 'all' || f.severity === filter
        );

        findingsBody.innerHTML = '';
        findings.forEach((f) => {
            const verdict = f.finding || '';
            const statusCls =
                verdict === 'Vulnerable' ? 'status-vulnerable' :
                verdict === 'Secure' ? 'status-secure' :
                verdict === 'Needs Review' || verdict === 'Not Run' ? 'status-review' : 'status-error';
            const rowCls =
                verdict === 'Vulnerable' ? 'finding-vulnerable' :
                verdict === 'Needs Review' || verdict === 'Not Run' ? 'finding-review' : 'finding-secure';
            const owaspShort = (f.owasp_category || '').split(' - ')[0];
            // Content-based checks (headers, error disclosure) are judged on the
            // response body/headers, not the status code — show the reason there.
            const isContentCheck = f.check_kind === 'security_headers' || f.check_kind === 'error_disclosure';
            const gotPart = isContentCheck
                ? `Got <code>${escapeHtml(f.finding_reason || '—')}</code>`
                : `Got <code>${f.actual_status}</code>`;

            const tr = document.createElement('tr');
            tr.className = rowCls;
            tr.innerHTML = `
                <td data-label="Severity"><span class="severity-badge severity-${(f.severity || '').toLowerCase()}">${escapeHtml(f.severity || '')}</span></td>
                <td data-label="OWASP">${escapeHtml(owaspShort)}</td>
                <td data-label="Title">${escapeHtml(f.title || '')}</td>
                <td data-label="Status"><span class="${statusCls}">Expected <code>${expectedForFinding(f)}</code><span class="status-got">, ${gotPart}</span> &rarr; ${escapeHtml(f.finding || '')}</span></td>
                <td data-label=""><button type="button" class="expand-btn">Details <span class="chevron">▾</span></button></td>
            `;

            const detailTr = document.createElement('tr');
            detailTr.className = 'finding-detail-row hidden';
            const detailTd = document.createElement('td');
            detailTd.colSpan = 5;
            let detailHtml = `<strong>OWASP:</strong> ${escapeHtml(f.owasp_category || '')}<br>`;
            if (f.finding_reason) {
                detailHtml += `<strong>Reason:</strong> ${escapeHtml(f.finding_reason)}<br>`;
            }
            detailHtml += `<strong>Payload used:</strong><pre class="payload-display">${escapeHtml(JSON.stringify(f.payload_used || {}, null, 2))}</pre>`;
            if (f.error_message) {
                detailHtml += `<div class="assertion-fail">${escapeHtml(f.error_message)}</div>`;
            }
            if (f.actual_response_preview) {
                detailHtml += `<details class="response-body">
                    <summary>Response preview</summary>
                    <pre class="response-preview">${escapeHtml(f.actual_response_preview)}</pre>
                </details>`;
            }
            detailHtml += `<strong>Remediation:</strong> ${escapeHtml(f.remediation || '')}`;
            detailTd.innerHTML = detailHtml;
            detailTr.appendChild(detailTd);

            tr.querySelector('.expand-btn').addEventListener('click', (e) => {
                detailTr.classList.toggle('hidden');
                e.currentTarget.classList.toggle('expanded');
            });
            findingsBody.appendChild(tr);
            findingsBody.appendChild(detailTr);
        });
    }

    function updateSeverityTabCounts() {
        const findings = (lastScan && lastScan.findings) || [];
        const by = severityCounts(findings);
        const set = (id, n) => { const el = document.getElementById(id); if (el) el.textContent = n; };
        set('sevcAll', findings.length);
        set('sevcCritical', by.Critical);
        set('sevcHigh', by.High);
        set('sevcMedium', by.Medium);
        set('sevcLow', by.Low);
    }

    function setSeverity(sev) {
        activeSeverity = sev;
        document.querySelectorAll('#severityTabs .result-tab').forEach((t) => {
            t.classList.toggle('active', t.dataset.sev === sev);
        });
        renderFindings();
    }

    document.querySelectorAll('#severityTabs .result-tab').forEach((tab) => {
        tab.addEventListener('click', () => setSeverity(tab.dataset.sev));
    });

    // Write-method scans (POST/PUT/PATCH/DELETE) repeat real requests — the
    // rate-limit probe fires 15 times, idempotency twice — which can change
    // data on the target. Confirm first, with an accurate count from the
    // backend. Set by the sample flow, which targets a safe public endpoint.
    let scanConfirmBypass = false;

    // Inline "this will send N requests" confirm panel, shared by the
    // security scan and the agent check. The count comes from the mode's
    // plan endpoint, which sends nothing; a vague fallback covers a failure.
    function confirmSlot(id, beforeEl) {
        let el = document.getElementById(id);
        if (!el) {
            el = document.createElement('div');
            el.id = id;
            el.className = 'scan-confirm-panel hidden';
            beforeEl.before(el);
        }
        return el;
    }

    async function showConfirmPanel({ slotId, beforeEl, planUrl, payload, noun, fallback, runLabel, onRun }) {
        const slot = confirmSlot(slotId, beforeEl);
        let countText = fallback;
        try {
            const res = await fetch(planUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            const { data: plan } = await readBody(res);
            if (res.ok && plan && typeof plan.request_count === 'number') {
                countText = `about ${plan.request_count}`;
            } else if (!res.ok) {
                showError(serverErrorMessage(res, plan));
            }
        } catch (err) { /* plan failed — keep the fallback wording */ }
        let host = payload.endpoint;
        try { host = new URL(payload.endpoint).host; } catch (err) { /* keep raw */ }

        slot.innerHTML = '';
        const msg = document.createElement('p');
        msg.className = 'scan-confirm-msg';
        msg.textContent =
            `This ${noun} will send ${countText} ${payload.method} requests to ${host}. ` +
            'On a real API, that can create or change data. Continue?';
        const runBtn = document.createElement('button');
        runBtn.type = 'button';
        runBtn.className = 'btn-danger';
        runBtn.textContent = runLabel;
        runBtn.addEventListener('click', () => {
            slot.classList.add('hidden');
            onRun(payload);
        });
        const cancelBtn = document.createElement('button');
        cancelBtn.type = 'button';
        cancelBtn.className = 'btn-secondary';
        cancelBtn.textContent = 'Cancel';
        cancelBtn.addEventListener('click', () => slot.classList.add('hidden'));
        slot.append(msg, runBtn, cancelBtn);
        slot.classList.remove('hidden');
    }

    function showScanConfirmPanel(payload) {
        return showConfirmPanel({
            slotId: 'scanConfirmPanel', beforeEl: runScanBtn, planUrl: '/api/security/plan',
            payload, noun: 'scan', fallback: 'about 25', runLabel: 'Run scan',
            onRun: runSecurityScan,
        });
    }

    // A scan error is shown in the Results panel only, not also in the
    // top banner. Like Agent mode, the error replaces the results: no
    // scorecard, exports or filter tabs until the next successful scan.
    function showScanError(msg) {
        lastScan = null;
        securityResults.classList.add('is-pending');
        if (securityScanLoading) securityScanLoading.classList.add('hidden');
        if (securityScanError) {
            securityScanError.textContent = msg;
            securityScanError.classList.remove('hidden');
            if (typeof securityScanError.scrollIntoView === 'function') {
                securityScanError.scrollIntoView({ block: 'nearest' });
            }
        } else {
            showError(msg);
        }
    }

    function vulnerabilityCountText(n) {
        if (!n) return 'No vulnerabilities found';
        return `${n} ${n === 1 ? 'vulnerability' : 'vulnerabilities'} found`;
    }

    async function runSecurityScan(payload) {
        runScanBtn.disabled = true;
        runScanBtn.querySelector('.btn-text').textContent = 'Scanning...';
        runScanBtn.querySelector('.spinner').classList.remove('hidden');

        // Mirror the functional tab: the Results panel reacts as soon as the
        // scan starts (loading skeletons), so the button never feels dead.
        // On failure the error is shown inside the panel, not only as a toast.
        emptyState.classList.add('hidden');
        resultsSkeleton.classList.add('hidden');
        resultsSection.classList.add('hidden');
        securityResults.classList.remove('hidden');
        securityResults.classList.add('is-pending');
        if (securityScanError) securityScanError.classList.add('hidden');
        if (securityScanLoading) securityScanLoading.classList.remove('hidden');

        try {
            const res = await fetch('/api/security/scan', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            const { data } = await readBody(res);
            if (!res.ok || !data) {
                showScanError(serverErrorMessage(res, data));
                return;
            }
            lastScan = data;
            renderScanResults(data);
            showToast(`✅ Security scan complete — ${vulnerabilityCountText(
                (data.summary || {}).vulnerable_count || 0)}`, 'success');
        } catch (err) {
            showScanError(NETWORK_FAILURE_MESSAGE);
        } finally {
            runScanBtn.disabled = false;
            runScanBtn.querySelector('.btn-text').textContent = 'Run Security Scan';
            runScanBtn.querySelector('.spinner').classList.add('hidden');
        }
    }

    runScanBtn.addEventListener('click', async () => {
        hideError();
        const endpoint = document.getElementById('endpoint').value.trim();
        if (!endpoint) {
            showError(SCAN_EMPTY_ENDPOINT_MESSAGE);
            return;
        }
        const categories = selectedCategories();
        if (!categories.length) {
            showError('Select at least one OWASP category to scan.');
            return;
        }

        const { headers, body } = getRequestExtras();
        let sampleResponse = null;
        const sampleRaw = document.getElementById('sampleResponse').value.trim();
        if (sampleRaw) {
            try { sampleResponse = JSON.parse(sampleRaw); } catch (err) { /* optional field */ }
        }

        const method = document.getElementById('method').value.toUpperCase();
        const payload = {
            endpoint,
            method,
            headers,
            body,
            sample_response: sampleResponse,
            categories,
        };
        const bypass = scanConfirmBypass;
        scanConfirmBypass = false;
        if (!bypass && !['GET', 'HEAD'].includes(method)) {
            showScanConfirmPanel(payload);
            return;
        }
        await runSecurityScan(payload);
    });

    function exportSecurityReport(format) {
        if (!lastScan) {
            showError('Run a security scan first.');
            return;
        }
        downloadFromApi('/api/security/report', {
            format,
            endpoint: document.getElementById('endpoint').value.trim(),
            scan: lastScan,
        }, format === 'markdown' ? 'security-report.md' : 'security-report.html', 'Security report exported.');
    }

    exportSecMdBtn.addEventListener('click', () => exportSecurityReport('markdown'));
    exportSecHtmlBtn.addEventListener('click', () => exportSecurityReport('html'));

    // --- Agent Readiness: run, render, export ---
    const agentLoading = document.getElementById('agentLoading');
    const agentError = document.getElementById('agentError');
    const agentReport = document.getElementById('agentReport');
    const agentScore = document.getElementById('agentScore');
    const agentGroups = document.getElementById('agentGroups');
    const agentExportBtn = document.getElementById('agentExportBtn');
    const agentCopyFixesBtn = document.getElementById('agentCopyFixesBtn');
    let lastAgent = null;
    // Set by the sample flow, which targets a safe public GET.
    let agentConfirmBypass = false;

    const AGENT_STATUS = {
        not_ready: { label: 'Not ready' },
        partly: { label: 'Partly' },
        ready: { label: 'Ready' },
        not_checked: { label: 'Not checked' },
    };

    // Inspection tag: a status dot plus the status word, both in the status color.
    function agentTag(status, text) {
        return `<span class="agent-tag agent-tag--${status}"><span class="agent-dot" aria-hidden="true"></span>${text}</span>`;
    }

    const AGENT_CHEVRON =
        '<svg class="agent-chevron" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">' +
        '<path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.5" ' +
        'stroke-linecap="round" stroke-linejoin="round"/></svg>';

    function showAgentPanel() {
        emptyState.classList.add('hidden');
        resultsSkeleton.classList.add('hidden');
        resultsSection.classList.add('hidden');
        securityResults.classList.add('hidden');
        agentResults.classList.remove('hidden');
    }

    function agentBand(score) {
        if (score === null || score === undefined) return 'neutral';
        if (score >= 80) return 'ok';
        if (score >= 50) return 'warn';
        return 'bad';
    }

    function renderAgentScore(data) {
        const score = data.score;
        const band = agentBand(score);
        const counts = data.counts || {};
        const sent = data.requests_sent || 0;
        // Hidden under 250 tokens (sessions saved before that rule carry small values).
        const tokens = data.tokens && data.tokens.avg_tokens >= 250 ? data.tokens : null;
        const tokenBox = tokens ? `
            <div class="agent-tokens">
                <span class="agent-tokens-label">Tokens per error reply</span>
                <strong class="agent-tokens-num">about ${Number(tokens.avg_tokens).toLocaleString('en-US')}</strong>
                ${tokens.ratio >= 2 ? `<span class="agent-tokens-ratio">about ${Number(tokens.ratio).toLocaleString('en-US')}x more than needed</span>` : ''}
            </div>` : '';
        agentScore.innerHTML = `
            <div class="agent-score">
                <div class="agent-ring agent-ring--${band}" style="--pct:${score === null || score === undefined ? 0 : score}">
                    <span class="agent-ring-num">${score === null || score === undefined ? '&mdash;' : score}</span>
                    <span class="agent-ring-of">of 100</span>
                </div>
                <div class="agent-score-body">
                    <p class="agent-headline">${escapeHtml(data.label || '')}</p>
                    <p class="agent-target">${escapeHtml(data.method || '')} ${escapeHtml(data.endpoint || '')} · ${plural(sent, 'request', 'requests')} sent</p>
                    <div class="agent-counts">
                        ${agentTag('ready', `${counts.ready || 0} ready`)}
                        ${agentTag('partly', `${counts.partly || 0} partly`)}
                        ${agentTag('not_ready', `${counts.not_ready || 0} not ready`)}
                    </div>
                </div>
                ${tokenBox}
            </div>
            ${data.incomplete && data.incomplete_note
                ? `<p class="agent-incomplete">${escapeHtml(data.incomplete_note)}</p>` : ''}`;
    }

    function cameBackText(cb) {
        if (!cb) return '';
        if (cb.error) return 'No reply (the request timed out or was refused).';
        const lines = [`HTTP ${cb.status}`];
        if (cb.content_type) lines.push(`Content-Type: ${cb.content_type}`);
        if (cb.preview) lines.push('', cb.preview);
        return lines.join('\n');
    }

    function agentRow(check) {
        const meta = AGENT_STATUS[check.status] || AGENT_STATUS.not_checked;
        const row = document.createElement('div');
        row.className = `agent-row agent-row--${check.status}`;
        const parts = [];
        const field = (label, inner) =>
            `<div class="agent-field"><p class="agent-field-label">${label}</p>${inner}</div>`;
        if (check.sent) {
            parts.push(field('We sent', `<p class="agent-field-text">${escapeHtml(check.sent)}</p>`));
        }
        if (check.came_back) {
            parts.push(field('What came back',
                `<pre class="agent-pre">${escapeHtml(cameBackText(check.came_back))}</pre>`));
        }
        if (check.problem) {
            const label = check.status === 'not_checked' ? 'Why not checked' : 'Problem';
            parts.push(field(label, `<p class="agent-field-text">${escapeHtml(check.problem)}</p>`));
        }
        if (check.fix && (check.status === 'partly' || check.status === 'not_ready')) {
            parts.push(field('Fix it like this',
                `<pre class="agent-pre agent-fix">${escapeHtml(check.fix)}</pre>`));
        }
        row.innerHTML = `
            <button type="button" class="agent-row-head" aria-expanded="false">
                ${agentTag(check.status, meta.label)}
                <span class="agent-row-name">${escapeHtml(check.name)}</span>
                ${AGENT_CHEVRON}
            </button>
            <div class="agent-row-body hidden">${parts.join('')}</div>`;
        const head = row.querySelector('.agent-row-head');
        const body = row.querySelector('.agent-row-body');
        head.addEventListener('click', () => {
            const open = body.classList.toggle('hidden') === false;
            head.setAttribute('aria-expanded', String(open));
            row.classList.toggle('open', open);
        });
        return row;
    }

    function renderAgentResults(data) {
        agentLoading.classList.add('hidden');
        agentError.classList.add('hidden');
        agentReport.classList.remove('hidden');
        renderAuthBanner(agentReport, data.auth_check);
        renderAgentScore(data);
        agentGroups.innerHTML = '';
        let opened = false;
        (data.groups || []).forEach((group) => {
            const wrap = document.createElement('div');
            wrap.className = 'agent-group';
            const title = document.createElement('h3');
            title.className = 'agent-group-title';
            title.textContent = group.name;
            wrap.appendChild(title);
            // NOT READY first, then PARTLY, READY, NOT CHECKED.
            const order = { not_ready: 0, partly: 1, ready: 2, not_checked: 3 };
            const checks = (group.checks || []).slice()
                .sort((a, b) => (order[a.status] ?? 4) - (order[b.status] ?? 4));
            checks.forEach((check) => {
                const row = agentRow(check);
                if (!opened && check.status === 'not_ready') {
                    row.querySelector('.agent-row-head').click();
                    opened = true;
                }
                wrap.appendChild(row);
            });
            agentGroups.appendChild(wrap);
        });
    }

    function agentFixList(data) {
        const lines = [];
        (data.groups || []).forEach((g) => (g.checks || []).forEach((c) => {
            if ((c.status === 'partly' || c.status === 'not_ready') && c.problem) {
                lines.push(`- ${c.name}: ${c.problem}`);
            }
        }));
        return lines.join('\n');
    }

    // An error replaces the old result in the Results panel. It is shown
    // there only, not also in the top banner.
    const AGENT_EMPTY_ENDPOINT_MESSAGE = 'Please enter an API endpoint to check.';
    const SCAN_EMPTY_ENDPOINT_MESSAGE = 'Please enter an API endpoint to scan.';

    // Typing an endpoint clears the "enter an endpoint" message in every
    // mode, and Agent mode goes back to its empty state.
    if (endpointInput) {
        endpointInput.addEventListener('input', () => {
            if (!endpointInput.value.trim()) return;
            setFieldError('endpoint', 'endpointError', null);
            if (!errorSection.classList.contains('hidden') &&
                errorMessage.textContent === SCAN_EMPTY_ENDPOINT_MESSAGE) {
                hideError();
            }
            if (!agentError.classList.contains('hidden') &&
                agentError.textContent === AGENT_EMPTY_ENDPOINT_MESSAGE) {
                agentError.classList.add('hidden');
                agentResults.classList.add('hidden');
                emptyState.classList.remove('hidden');
            }
        });
    }

    function showAgentError(msg) {
        lastAgent = null;
        showAgentPanel();
        agentReport.classList.add('hidden');
        agentLoading.classList.add('hidden');
        agentError.textContent = msg;
        agentError.classList.remove('hidden');
        if (typeof agentError.scrollIntoView === 'function') {
            agentError.scrollIntoView({ block: 'nearest' });
        }
    }

    async function runAgentCheck(payload) {
        runAgentBtn.disabled = true;
        runAgentBtn.querySelector('.btn-text').textContent = 'Checking…';
        runAgentBtn.querySelector('.spinner').classList.remove('hidden');
        showAgentPanel();
        agentReport.classList.add('hidden');
        agentError.classList.add('hidden');
        agentLoading.classList.remove('hidden');
        try {
            const res = await fetch('/api/agent/check', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            const { data } = await readBody(res);
            if (!res.ok || !data) {
                // Apitrek's own failure: a friendly message, never a NOT READY.
                showAgentError(serverErrorMessage(res, data));
                return;
            }
            lastAgent = data;
            renderAgentResults(data);
            showToast('Agent check complete.', 'success');
            loadHistory();
        } catch (err) {
            showAgentError(NETWORK_FAILURE_MESSAGE);
        } finally {
            runAgentBtn.disabled = false;
            runAgentBtn.querySelector('.btn-text').textContent = 'Run Agent Check';
            runAgentBtn.querySelector('.spinner').classList.add('hidden');
        }
    }

    runAgentBtn.addEventListener('click', () => {
        hideError();
        const endpoint = document.getElementById('endpoint').value.trim();
        if (!endpoint) {
            showAgentError(AGENT_EMPTY_ENDPOINT_MESSAGE);
            return;
        }
        const { headers, body } = getRequestExtras();
        const method = document.getElementById('method').value.toUpperCase();
        const payload = { endpoint, method, headers, body };
        const bypass = agentConfirmBypass;
        agentConfirmBypass = false;
        if (!bypass && !['GET', 'HEAD'].includes(method)) {
            showConfirmPanel({
                slotId: 'agentConfirmPanel', beforeEl: runAgentBtn, planUrl: '/api/agent/plan',
                payload, noun: 'check', fallback: 'about 10', runLabel: 'Run check',
                onRun: runAgentCheck,
            });
            return;
        }
        runAgentCheck(payload);
    });

    agentExportBtn.addEventListener('click', () => {
        if (!lastAgent) {
            showError('Run an agent check first.');
            return;
        }
        downloadFromApi('/api/agent/report', {
            result: lastAgent,
            endpoint: lastAgent.endpoint || '',
        }, 'agent-readiness-report.md', 'Agent readiness report exported.');
    });

    agentCopyFixesBtn.addEventListener('click', () => {
        if (!lastAgent) return;
        const text = agentFixList(lastAgent);
        if (!text) {
            showToast('Nothing to fix — every checked item is ready.', 'info');
            return;
        }
        navigator.clipboard.writeText(text).then(() => {
            showToast('📋 Fix list copied', 'success');
        }).catch(() => {
            showError('Copy failed. Your browser blocked clipboard access.');
        });
    });

    // --- OpenAPI import & contract testing ---
    // TEMPORARILY HIDDEN: the "Import from OpenAPI" button is removed from the
    // header, so the wiring below no-ops. To re-enable, restore the button in
    // index.html (see the breadcrumb comment near .main-header-actions) — the
    // modal, backend routes, and tests are all intact.
    const importOpenapiBtn = document.getElementById('importOpenapiBtn');
    const openapiModal = document.getElementById('openapiModal');
    const closeOpenapiModalBtn = document.getElementById('closeOpenapiModal');
    const openapiSpecText = document.getElementById('openapiSpecText');
    const parseSpecBtn = document.getElementById('parseSpecBtn');
    const openapiError = document.getElementById('openapiError');
    const openapiInfo = document.getElementById('openapiInfo');
    const endpointExplorer = document.getElementById('endpointExplorer');
    const contractPanel = document.getElementById('contractPanel');
    const contractResults = document.getElementById('contractResults');

    let parsedSpec = null;
    let selectedContractEndpoint = null;

    if (importOpenapiBtn && openapiModal) {
        importOpenapiBtn.addEventListener('click', () => openapiModal.classList.remove('hidden'));
        closeOpenapiModalBtn.addEventListener('click', () => openapiModal.classList.add('hidden'));
        openapiModal.addEventListener('click', (e) => {
            if (e.target === openapiModal) openapiModal.classList.add('hidden');
        });
    }

    function showOpenapiError(msg) {
        openapiError.textContent = msg;
        openapiError.classList.remove('hidden');
        openapiInfo.classList.add('hidden');
        endpointExplorer.classList.add('hidden');
    }

    function _sampleFromSchema(schema) {
        if (!schema || typeof schema !== 'object') return null;
        if (schema.example !== undefined) return schema.example;
        const type = Array.isArray(schema.type) ? schema.type[0] : schema.type;
        if (type === 'object' || schema.properties) {
            const obj = {};
            const props = schema.properties || {};
            for (const key of Object.keys(props)) {
                obj[key] = _sampleFromSchema(props[key]);
            }
            return obj;
        }
        if (type === 'array') return [_sampleFromSchema(schema.items || {})];
        if (schema.enum && schema.enum.length) return schema.enum[0];
        if (type === 'integer' || type === 'number') return 1;
        if (type === 'boolean') return true;
        if (type === 'string') return 'string';
        return null;
    }

    function renderEndpointExplorer(parsed) {
        endpointExplorer.innerHTML = '';
        parsed.endpoints.forEach((ep) => {
            const item = document.createElement('div');
            item.className = 'endpoint-item';
            const methodCls = `method-badge-${ep.method.toLowerCase()}`;
            item.innerHTML = `
                <span class="method-badge ${methodCls}">${escapeHtml(ep.method)}</span>
                <span class="endpoint-path">${escapeHtml(ep.path)}</span>
                <span class="endpoint-summary">${escapeHtml(ep.summary || '')}</span>
            `;
            item.addEventListener('click', () => selectSpecEndpoint(ep));
            endpointExplorer.appendChild(item);
        });
        endpointExplorer.classList.remove('hidden');
    }

    function selectSpecEndpoint(ep) {
        const base = (parsedSpec.base_url || '').replace(/\/+$/, '');
        document.getElementById('endpoint').value = base ? base + ep.path : ep.path;
        document.getElementById('method').value = ep.method;
        if (ep.request_body_schema) {
            const sample = _sampleFromSchema(ep.request_body_schema);
            if (sample) {
                document.getElementById('requestBody').value = JSON.stringify(sample, null, 2);
            }
        }
        selectedContractEndpoint = ep;
        openapiModal.classList.add('hidden');
    }

    if (importOpenapiBtn && openapiModal) parseSpecBtn.addEventListener('click', async () => {
        openapiError.classList.add('hidden');
        const spec = openapiSpecText.value.trim();
        if (!spec) {
            showOpenapiError('Please paste an OpenAPI spec first.');
            return;
        }
        parseSpecBtn.disabled = true;
        try {
            const res = await fetch('/api/openapi/parse', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ spec }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                showOpenapiError(data.detail || `Parse failed (${res.status})`);
                return;
            }
            parsedSpec = data;
            openapiInfo.textContent =
                `${data.info.title || 'Untitled API'} (spec ${data.info.version || '?'}) — ` +
                `${data.endpoints.length} endpoints${data.base_url ? ` · base: ${data.base_url}` : ''}. Click an endpoint to load it.`;
            openapiInfo.classList.remove('hidden');
            renderEndpointExplorer(data);
        } catch (err) {
            showOpenapiError('Parse failed. Please make sure the server is running.');
        } finally {
            parseSpecBtn.disabled = false;
        }
    });

    async function validateContract(result) {
        if (!selectedContractEndpoint || !result || !result.actual_response_preview) return;
        const schemas = selectedContractEndpoint.response_schemas || {};
        const schema = schemas[String(result.actual_status)] || schemas['default'];
        if (!schema) {
            contractPanel.classList.remove('hidden');
            contractResults.innerHTML =
                `<div class="case-desc">HTTP ${result.actual_status} is not documented in the spec — no schema to validate against.</div>`;
            return;
        }
        let actual;
        try {
            actual = JSON.parse(result.actual_response_preview);
        } catch (err) {
            contractPanel.classList.remove('hidden');
            contractResults.innerHTML =
                '<div class="case-desc">Response is not valid JSON (or preview was truncated) — contract validation skipped.</div>';
            return;
        }
        try {
            const res = await fetch('/api/openapi/validate-response', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ actual_response: actual, schema }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) return;
            contractPanel.classList.remove('hidden');
            if (data.valid) {
                contractResults.innerHTML =
                    '<div class="contract-valid">&#10003; Contract valid — response matches the documented schema.</div>';
            } else {
                contractResults.innerHTML =
                    `<div class="case-desc">${data.violation_count} schema violation(s):</div>` +
                    data.violations.map((v) =>
                        `<div class="schema-violation"><span class="violation-path">${escapeHtml(v.path)}</span> — ${escapeHtml(v.message)}</div>`
                    ).join('');
            }
        } catch (err) { /* validation is best-effort */ }
    }

    // --- Inline field validation helper ---
    function setFieldError(inputId, errorId, msg) {
        const input = document.getElementById(inputId);
        const errEl = document.getElementById(errorId);
        if (msg) {
            input.classList.add('input-invalid');
            errEl.textContent = msg;
            errEl.classList.remove('hidden');
        } else {
            input.classList.remove('input-invalid');
            errEl.classList.add('hidden');
        }
    }

    // --- Toasts ---
    const toastContainer = document.getElementById('toastContainer');
    const TOAST_ICONS = { success: '✅', error: '❌', info: 'ℹ️' };

    function showToast(message, type = 'info') {
        const toast = document.createElement('div');
        toast.className = `toast toast-${type}`;
        const icon = document.createElement('span');
        icon.className = 'toast-icon';
        icon.textContent = TOAST_ICONS[type] || TOAST_ICONS.info;
        const text = document.createElement('span');
        text.textContent = message;
        toast.appendChild(icon);
        toast.appendChild(text);
        toastContainer.appendChild(toast);
        setTimeout(() => {
            toast.classList.add('toast-leaving');
            setTimeout(() => toast.remove(), 250);
        }, 4000);
    }

    // --- History sidebar ---
    const historyList = document.getElementById('historyList');
    const menuToggle = document.getElementById('menuToggle');
    const sidebarBackdrop = document.getElementById('sidebarBackdrop');
    const appSidebar = document.getElementById('appSidebar');

    function setSidebarOpen(open) {
        if (!appSidebar || !sidebarBackdrop) return;
        appSidebar.classList.toggle('open', open);
        sidebarBackdrop.classList.toggle('open', open);
    }
    if (menuToggle) {
        menuToggle.addEventListener('click', () => {
            setSidebarOpen(!(appSidebar && appSidebar.classList.contains('open')));
        });
    }
    if (sidebarBackdrop) {
        sidebarBackdrop.addEventListener('click', () => setSidebarOpen(false));
    }

    let allSessions = [];
    let historyMode = 'functional';

    async function loadHistory() {
        try {
            const res = await fetch('/api/history/sessions');
            const data = await res.json();
            allSessions = data.sessions || [];
        } catch (err) {
            allSessions = [];
            historyList.innerHTML = '<p class="case-desc">History unavailable.</p>';
            return;
        }
        renderHistory();
    }

    // Which History tab a session belongs to.
    function sessionMode(s) {
        if (s && s.mode === 'security') return 'security';
        if (s && s.mode === 'agent') return 'agent';
        return 'functional';
    }

    const HISTORY_COUNT_IDS = {
        functional: 'histCountFunctional',
        security: 'histCountSecurity',
        agent: 'histCountAgent',
    };
    const HISTORY_EMPTY_HINTS = {
        functional: 'Generate tests to see them here',
        security: 'Run a security scan to see it here',
        agent: 'Run an agent check to see it here',
    };

    // Saved times are UTC; show them in the browser's own time zone,
    // e.g. "16 Dec, 16:40".
    function formatHistoryTime(iso) {
        if (!iso) return '';
        const d = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
        if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16).replace('T', ' ');
        return d.toLocaleString(undefined, {
            day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
        });
    }

    function renderHistory() {
        Object.entries(HISTORY_COUNT_IDS).forEach(([mode, id]) => {
            const el = document.getElementById(id);
            if (el) el.textContent = allSessions.filter((s) => sessionMode(s) === mode).length;
        });

        const sessions = allSessions.filter((s) => sessionMode(s) === historyMode);

        if (!sessions.length) {
            const hint = HISTORY_EMPTY_HINTS[historyMode] || HISTORY_EMPTY_HINTS.functional;
            historyList.innerHTML = `
                <div class="history-empty">
                    <p>No ${historyMode} sessions yet</p>
                    <p class="history-empty-hint">${hint}</p>
                </div>
            `;
            return;
        }
        historyList.innerHTML = '';
        sessions.forEach((s) => {
            const mode = sessionMode(s);
            const item = document.createElement('div');
            item.className = 'history-item';
            const date = formatHistoryTime(s.created_at);
            // Same rule as the summary bar: each test's latest outcome counts.
            const execInfo = s.executed_count ? ` · ${s.passed_count} passed` : '';
            // Rerun re-executes stored functional tests — not meaningful for scans or checks.
            const rerunBtn = mode !== 'functional'
                ? ''
                : '<button type="button" data-action="rerun" data-tooltip="Re-runs all tests from this session">Rerun</button>';
            let detail;
            if (mode === 'agent') {
                detail = (s.score === null || s.score === undefined) ? 'not scored' : `score ${s.score}`;
            } else {
                detail = `${s.test_count || 0} ${mode === 'security' ? 'checks' : 'tests'}${execInfo}`;
            }
            item.innerHTML = `
                <span class="history-endpoint">${escapeHtml(s.method)} ${escapeHtml(s.endpoint)}</span>
                <div class="history-meta">
                    <span>${escapeHtml(date)}</span>
                    <span>${escapeHtml(detail)}</span>
                </div>
                <div class="history-actions">
                    <button type="button" data-action="load">Load</button>
                    ${rerunBtn}
                    <button type="button" data-action="delete">Delete</button>
                </div>
            `;
            item.querySelector('[data-action="load"]').addEventListener('click', () => {
                historyList.querySelectorAll('.history-item.selected').forEach((el) => el.classList.remove('selected'));
                item.classList.add('selected');
                loadSession(s.id, s.mode);
            });
            const rerunEl = item.querySelector('[data-action="rerun"]');
            if (rerunEl) rerunEl.addEventListener('click', () => rerunSession(s.id, item));
            item.querySelector('[data-action="delete"]').addEventListener('click', () => deleteSession(s.id));
            historyList.appendChild(item);
        });
    }

    document.querySelectorAll('#historyTabs .history-tab').forEach((tab) => {
        tab.addEventListener('click', () => {
            historyMode = tab.dataset.mode;
            document.querySelectorAll('#historyTabs .history-tab').forEach((t) => t.classList.remove('active'));
            tab.classList.add('active');
            renderHistory();
        });
    });

    // Rebuild the generation-shaped result object from stored (flattened) test
    // case rows so the results panel can be re-rendered without another LLM call.
    function reshapeStoredCases(testCases) {
        const result = {
            positive_test_cases: [],
            negative_test_cases: [],
            edge_cases: [],
            assertions: [],
        };
        const catKey = {
            positive: 'positive_test_cases',
            negative: 'negative_test_cases',
            edge: 'edge_cases',
        };
        (testCases || []).forEach((tc) => {
            if (tc.category === 'assertion') {
                // Reverse of generate.py _cases_for_db: title=rule, description=category.
                // ids are carried (not shown for assertions) so stored execution
                // results can be matched back on restore. Results are saved
                // under the generated id (e.g. "TC-AST-01"), stored as case_ref;
                // the DB row id stays as _dbId for legacy results keyed by it.
                // Sessions saved before grounding evidence existed have no
                // payload; those rows restore as unverified with no evidence,
                // same as they showed before.
                const stored = tc.payload || {};
                result.assertions.push({
                    id: String(tc.case_ref || tc.id),
                    _dbId: String(tc.id),
                    category: tc.description || 'general',
                    rule: tc.title || '',
                    severity: tc.severity || 'medium',
                    grounded: stored.grounded === true || tc.grounded === true,
                    grounding: stored.grounding || null,
                    stability: stored.stability || null,
                    uses_request_of: stored.uses_request_of || null,
                    same_request_as: stored.same_request_as || null,
                });
                return;
            }
            const key = catKey[tc.category] || 'positive_test_cases';
            const expected = {};
            if (tc.expected_status !== null && tc.expected_status !== undefined) {
                expected.status_code = tc.expected_status;
            }
            if (Array.isArray(tc.assertions) && tc.assertions.length) {
                expected.validation_rules = tc.assertions;
            }
            // A skip marker rides inside the stored payload (see generate.py);
            // split it back out so the card, the runner and the exports see it
            // at the top level, the same shape as a fresh generation result.
            const storedPayload = tc.payload || undefined;
            let request = storedPayload;
            let skip = null;
            if (storedPayload && storedPayload.skip) {
                skip = storedPayload.skip;
                request = Object.assign({}, storedPayload);
                delete request.skip;
            }
            result[key].push({
                // Prefer the original LLM id (e.g. "TC-POS-01") so this matches the
                // fresh-generate shape, live-run results, and future reruns. _dbId
                // is kept as a fallback to match legacy reruns keyed by DB row id.
                id: String(tc.case_ref || tc.id),
                _dbId: String(tc.id),
                title: tc.title || 'Untitled',
                description: tc.description || '',
                expected,
                request,
                skip: skip || undefined,
            });
        });
        return result;
    }

    // Re-apply stored PASS/FAIL results to restored cards. Best-effort: only
    // results keyed by the DB row id (i.e. history reruns) match; unmatched
    // cards simply stay "Pending" rather than showing anything misleading.
    // Per-check assertion detail is stored with each result (since the
    // assertion_results_json column), so the scorecard and summary bar can be
    // rebuilt exactly as they looked live.
    function applyStoredExecutionResults(execResults) {
        if (!Array.isArray(execResults) || !execResults.length) return;
        const byId = {};
        const unkeyed = [];
        execResults.forEach((r) => {
            const key = r.test_case_id == null ? '' : String(r.test_case_id);
            if (key) byId[key] = r; else unkeyed.push(r);
        });
        // Sessions saved before assertions had ids stored every assertion
        // result under an empty id. Apply those in saved order, one per
        // assertion card, instead of collapsing them all onto one card.
        let nextUnkeyed = 0;
        caseCards.forEach((entry) => {
            // Match by the original LLM id first (live runs / new reruns), then
            // fall back to the DB row id (legacy reruns).
            let r = byId[String(entry.data.id)] ||
                (entry.data._dbId ? byId[String(entry.data._dbId)] : null);
            if (!r && entry.category === 'assertion' && nextUnkeyed < unkeyed.length) {
                r = unkeyed[nextUnkeyed];
                nextUnkeyed += 1;
            }
            if (!r) return;
            applyExecutionResult(entry, {
                passed: !!r.passed,
                outcome: r.outcome || (r.passed ? 'passed' : 'failed'),
                expected_status: entry.data.expected ? entry.data.expected.status_code ?? null : null,
                actual_status: r.actual_status,
                assertion_results: r.assertion_results || [],
                // Same layout as the live run (stored JSON can be one line).
                actual_response_preview: restoredBody(r.actual_response),
                error_message: r.error_message || null,
                duration_ms: r.duration_ms || 0,
            });
        });
        // Recompute the scorecard and summary bar from the restored outcomes
        // so a reloaded session shows the same numbers it had live.
        refreshFunctionalScorecard();
        renderExecutionSummaryBar(tallyRunOutcomes());
    }

    async function loadSession(id, mode) {
        try {
            const res = await fetch(`/api/history/sessions/${id}`);
            const s = await res.json().catch(() => ({}));
            if (!res.ok) {
                showToast(s.detail || 'Could not load session.', 'error');
                return;
            }
            document.getElementById('endpoint').value = s.endpoint || '';
            document.getElementById('method').value = s.method || 'GET';
            const headersJson = s.headers ? JSON.stringify(s.headers, null, 2) : '';
            const bodyJson = s.body ? JSON.stringify(s.body, null, 2) : '';
            const sampleJson = s.sample_response ? JSON.stringify(s.sample_response, null, 2) : '';
            document.getElementById('headers').value = headersJson;
            document.getElementById('requestBody').value = bodyJson;
            document.getElementById('sampleResponse').value = sampleJson;
            // The loaded session replaces the whole form — a pasted cURL from
            // the previous form no longer describes anything; don't leave it.
            if (curlInput) {
                curlInput.value = '';
                curlFeedback.classList.add('hidden');
            }
            // Credentials (in the URL, headers, body, or sample response) are redacted
            // before storage — warn the user they must be re-entered before running
            // authenticated requests against this session.
            if (((s.endpoint || '') + headersJson + bodyJson + sampleJson).includes('***REDACTED***')) {
                document.getElementById('advancedFields').open = true;
                showToast('Stored credentials were redacted — re-enter them to run authenticated requests.', 'info');
            }

            const sMode = sessionMode({ mode });
            const isSecurity = sMode === 'security';
            goToTesting(sMode);

            // Restore the generated test cases (and any run results) so the user
            // sees them instantly instead of having to regenerate. Functional
            // sessions rebuild the case list, scorecard, summary bar, and the
            // stability strip; security sessions rebuild the scan view.
            const cases = s.test_cases || [];
            if (sMode === 'agent') {
                if (s.scan && Array.isArray(s.scan.groups)) {
                    lastAgent = s.scan;
                    showAgentPanel();
                    renderAgentResults(s.scan);
                    showToast('Session restored — agent check loaded.', 'success');
                } else {
                    showToast('Session loaded into the form.', 'success');
                }
            } else if (isSecurity) {
                if (s.scan && Array.isArray(s.scan.findings)) {
                    lastScan = s.scan;
                    renderScanResults(s.scan);
                    showToast('Session restored — scan findings loaded.', 'success');
                } else {
                    // Scans saved before findings were persisted restore the
                    // form only — the scan has to be re-run to see results.
                    showToast('Session loaded into the form.', 'success');
                }
            } else if (cases.length) {
                const restored = reshapeStoredCases(cases);
                restored.auth_check = s.auth_check || null;
                restored.stability = s.stability || null;
                lastResult = restored;
                lastSessionId = id;
                renderResults(restored);
                showResults();
                applyStoredExecutionResults(s.execution_results);
                showToast('Session restored — cases and results loaded.', 'success');
            } else {
                showToast('Session loaded into the form.', 'success');
            }
        } catch (err) {
            showToast('Could not load session.', 'error');
        }
    }

    // Round 12: a session with write cards answers 409 and sends nothing;
    // ask once, then rerun with the answer.
    async function rerunSession(id, itemEl, writeConfirmed) {
        try {
            const query = writeConfirmed === undefined ? '' : `?write_confirmed=${writeConfirmed}`;
            const res = await fetch(`/api/history/sessions/${id}/rerun${query}`, { method: 'POST' });
            const data = await res.json().catch(() => ({}));
            if (res.status === 409 && data.write_confirm && writeConfirmed === undefined) {
                const ask = data.write_confirm;
                const send = await askToSend(`rerunConfirmPanel-${id}`, itemEl,
                    window.ApitrekFormat.writesConfirmText(ask.count, ask.methods, ask.host));
                await rerunSession(id, itemEl, send);
                return;
            }
            if (!res.ok) {
                showToast(data.detail || 'Rerun failed.', 'error');
                return;
            }
            const sum = data.summary;
            showToast(
                `Rerun complete: ${sum.passed}/${sum.total} passed (${sum.pass_rate})`,
                sum.failed ? 'error' : 'success'
            );
            loadHistory();
        } catch (err) {
            showToast('Rerun failed. Is the API reachable?', 'error');
        }
    }

    async function deleteSession(id) {
        try {
            const res = await fetch(`/api/history/sessions/${id}`, { method: 'DELETE' });
            if (res.ok) {
                showToast('Session deleted.', 'success');
                loadHistory();
            } else {
                showToast('Delete failed.', 'error');
            }
        } catch (err) {
            showToast('Delete failed.', 'error');
        }
    }

    loadHistory();

    // --- Keyboard shortcuts ---
    document.addEventListener('keydown', (e) => {
        if (e.ctrlKey && e.shiftKey && e.key === 'Enter') {
            e.preventDefault();
            runAllBtn.click();
        } else if (e.ctrlKey && e.key === 'Enter') {
            e.preventDefault();
            form.requestSubmit();
        } else if (e.ctrlKey && (e.key === 'd' || e.key === 'D')) {
            e.preventDefault();
            if (window.darkMode) window.darkMode.toggleDarkMode();
        }
    });

    const resultsSkeleton = document.getElementById('resultsSkeleton');
    const emptyState = document.getElementById('emptyState');

    function setLoading(isLoading) {
        submitBtn.disabled = isLoading;
        const autoFetch = autoFetchCheckbox ? autoFetchCheckbox.checked : false;
        if (isLoading) {
            btnText.textContent = autoFetch ? 'Fetching API response...' : 'Generating...';
        } else {
            btnText.textContent = 'Generate Test Cases';
        }
        spinner.classList.toggle('hidden', !isLoading);
        submitBtn.classList.toggle('btn-loading', isLoading);
        resultsSkeleton.classList.toggle('hidden', !isLoading);
        if (isLoading) {
            emptyState.classList.add('hidden');
        } else if (resultsSection.classList.contains('hidden')) {
            emptyState.classList.remove('hidden');
        }
    }

    function showError(msg, options) {
        errorMessage.textContent = msg;
        errorSection.classList.remove('hidden');
        // Scroll the banner into view: on a long page the message would
        // otherwise sit above the fold and the action would look silent.
        if (typeof errorSection.scrollIntoView === 'function') {
            errorSection.scrollIntoView({ block: 'nearest' });
        }
        clearTimeout(errorTimer);
        errorSection.dataset.sticky = options && options.sticky ? '1' : '';
        if (!errorSection.dataset.sticky) errorTimer = setTimeout(hideError, 8000);
    }

    const GENERATE_FAILED_MESSAGE = "Generate didn't work this time. Try again.";

    // Any non-OK /generate-tests reply: the server's detail when it sent
    // one, otherwise one plain message.
    function newRequestId() {
        if (window.crypto && typeof window.crypto.randomUUID === 'function') {
            return window.crypto.randomUUID();
        }
        return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
    }

    function generateErrorMessage(data) {
        const detail = data && data.detail;
        if (typeof detail === 'string' && detail.trim()) return detail;
        return GENERATE_FAILED_MESSAGE;
    }

    // Read a response body without ever throwing: a host that is waking up or
    // overloaded answers with an HTML 502/503/504 page, and calling
    // res.json() on that used to throw and surface as a fake network error.
    async function readBody(res) {
        let text = '';
        try {
            text = await res.text();
        } catch (err) {
            return { data: null, text: '' };
        }
        try {
            return { data: JSON.parse(text), text };
        } catch (err) {
            return { data: null, text };
        }
    }

    // Plain-English message for a non-OK response.
    function serverErrorMessage(res, data) {
        const detail = data && (data.detail || data.message);
        if (typeof detail === 'string' && detail.trim()) return detail;
        if (res.ok) return "The server's reply couldn't be read. Try again.";
        if (res.status === 502 || res.status === 503 || res.status === 504) {
            return 'The server is waking up or busy. Wait a few seconds and try again.';
        }
        return `Something went wrong on the server (status ${res.status}). Try again.`;
    }

    // fetch() itself threw: the request never reached the server.
    const NETWORK_FAILURE_MESSAGE =
        "Couldn't reach the server. Check your connection and try again.";

    function hideError() {
        errorSection.classList.add('hidden');
        clearTimeout(errorTimer);
    }

    let errorTimer = null;
    const errorDismiss = document.getElementById('errorDismiss');
    errorDismiss.addEventListener('click', hideError);
    errorSection.addEventListener('mouseenter', () => clearTimeout(errorTimer));
    errorSection.addEventListener('mouseleave', () => {
        if (!errorSection.classList.contains('hidden') && !errorSection.dataset.sticky) {
            clearTimeout(errorTimer);
            errorTimer = setTimeout(hideError, 8000);
        }
    });

    function showResults() {
        resultsSection.classList.remove('hidden');
        emptyState.classList.add('hidden');
        securityResults.classList.add('hidden');
        agentResults.classList.add('hidden');
    }

    function hideResults() {
        resultsSection.classList.add('hidden');
        emptyState.classList.remove('hidden');
        cicdPreview.classList.add('hidden');
        cicdCards.forEach((c) => c.classList.remove('selected'));
        cicdContent = null;
        cicdFile = null;
        setCicdActionsEnabled(false);
        executionSummary.classList.add('hidden');
        executionProgress.classList.add('hidden');
        caseCards = [];
    }

    const degradedBanner = document.getElementById('degradedBanner');

    function renderDegradedBanner(data) {
        if (!degradedBanner) return;
        if (data._degraded) {
            degradedBanner.innerHTML =
                'ℹ️ <strong>Showing baseline test cases.</strong> ' +
                'These are generated deterministically from the endpoint and response. ' +
                'Richer, context-aware cases appear when AI generation is enabled.';
            degradedBanner.classList.remove('hidden');
        } else {
            degradedBanner.classList.add('hidden');
            degradedBanner.innerHTML = '';
        }
    }

    const warningsNotice = document.getElementById('warningsNotice');

    // Soft notes from Generate (a section the AI left out), as plain text.
    function renderWarnings(data) {
        if (!warningsNotice) return;
        const warnings = (data && Array.isArray(data.warnings)) ? data.warnings : [];
        warningsNotice.textContent = '';
        warnings.forEach((text) => {
            const line = document.createElement('p');
            line.className = 'warning-line';
            line.textContent = String(text);
            warningsNotice.appendChild(line);
        });
        warningsNotice.classList.toggle('hidden', warnings.length === 0);
    }

    function renderStabilityStrip(container, stability, assertions) {
        if (!stability) {
            container.innerHTML = '';
            container.classList.add('hidden');
            return;
        }
        container.classList.remove('hidden');
        if (!stability.ran) {
            container.innerHTML = `<p class="stab-skip">Stability check skipped: ${escapeHtml(stability.reason || '')}</p>`;
            return;
        }
        const s = stability.summary || { stable: 0, dynamic: 0, flaky: 0 };
        const flakyAssertions = (assertions || [])
            .filter((a) => a.stability && a.stability.status === 'flaky').length;
        let pills = `<span class="pill pill--neutral">${plural(s.stable, 'field stable', 'fields stable')}</span>` +
            `<span class="pill pill--neutral">${plural(s.dynamic, 'field changes each call', 'fields change each call')}</span>`;
        if (s.flaky > 0) pills += `<span class="pill pill--warn">${plural(s.flaky, 'field changes shape', 'fields change shape')}</span>`;
        if (flakyAssertions > 0) pills += `<span class="pill pill--warn">${plural(flakyAssertions, 'assertion flaky', 'assertions flaky')}</span>`;
        container.innerHTML =
            `<div class="stab-strip"><span class="stab-strip-title">Stability check &middot; GET called ${stability.calls} times</span>` +
            `<div class="stab-pills">${pills}</div></div>`;
    }

    function renderResults(data) {
        caseCards = [];
        executionSummary.classList.add('hidden');
        executionProgress.classList.add('hidden');
        contractPanel.classList.add('hidden');
        renderAuthBanner(resultsSection, data.auth_check);
        const positive = data.positive_test_cases || [];
        const negative = data.negative_test_cases || [];
        const edge = data.edge_cases || [];
        const assertions = data.assertions || [];
        renderCaseList(lists.positive, positive, 'positive');
        renderCaseList(lists.negative, negative, 'negative');
        renderCaseList(lists.edge, edge, 'edge');
        renderAssertions(lists.assertions, assertions);
        if (assertions.length && lists.assertions) {
            const legend = document.createElement('p');
            legend.className = 'ground-legend';
            legend.innerHTML = '<span class="ground-verified">based on real reply</span> = the rule names a field found in the real fetched response &middot; <span class="ground-unverified">⚠ unverified</span> = model-generated, confirm before trusting &middot; <span class="ground-checked">checked on run</span> = the AI couldn\'t point to the field, but the run checked it against the real response &middot; click a badge to see why';
            lists.assertions.appendChild(legend);
            if (data.stability && data.stability.ran) {
                const stabLegend = document.createElement('p');
                stabLegend.className = 'ground-legend';
                stabLegend.innerHTML = 'stable = same on all 3 calls &middot; <span class="stab-legend-flaky">&#9889; flaky</span> = would break a test on some runs &middot; click a tag to see each call';
                lists.assertions.appendChild(stabLegend);
            }
        }
        renderDegradedBanner(data);
        renderWarnings(data);
        refreshFunctionalScorecard();
        // Stability strip goes directly under the scorecard. The summary is
        // persisted with the session (sessions.stability_json), so a history
        // reload rebuilds the strip exactly as it looked live.
        const scorecardEl = document.getElementById('scorecard');
        const stabSlot = scorecardSlot(resultsSection, 'stabilityStrip', scorecardEl || undefined);
        renderStabilityStrip(stabSlot, data.stability, assertions);
        updateResultTabCounts({
            All: positive.length + negative.length + edge.length + assertions.length,
            Positive: positive.length,
            Negative: negative.length,
            Edge: edge.length,
            Assertions: assertions.length,
        });
        setResultCategory('all');
    }

    // --- Result category tabs ---
    const resultGroups = document.querySelectorAll('#resultsGroups .result-group');
    const resultsGroupsEl = document.getElementById('resultsGroups');

    function updateResultTabCounts(counts) {
        Object.entries(counts).forEach(([label, n]) => {
            const el = document.getElementById('rtc' + label);
            if (el) el.textContent = n;
        });
    }

    function setResultCategory(cat) {
        document.querySelectorAll('#resultTabs .result-tab').forEach((t) => {
            t.classList.toggle('active', t.dataset.cat === cat);
        });
        resultGroups.forEach((g) => {
            g.classList.toggle('hidden', cat !== 'all' && g.dataset.cat !== cat);
        });
        if (resultsGroupsEl) resultsGroupsEl.classList.toggle('single-cat', cat !== 'all');
    }

    document.querySelectorAll('#resultTabs .result-tab').forEach((tab) => {
        tab.addEventListener('click', () => setResultCategory(tab.dataset.cat));
    });

    // --- Export dropdown ---
    const exportMenuBtn = document.getElementById('exportMenuBtn');
    const exportMenu = document.getElementById('exportMenu');
    if (exportMenuBtn && exportMenu) {
        exportMenuBtn.addEventListener('click', (e) => {
            e.stopPropagation();
            const nowHidden = exportMenu.classList.toggle('hidden');
            exportMenuBtn.setAttribute('aria-expanded', String(!nowHidden));
        });
        document.addEventListener('click', () => {
            if (!exportMenu.classList.contains('hidden')) {
                exportMenu.classList.add('hidden');
                exportMenuBtn.setAttribute('aria-expanded', 'false');
            }
        });
    }

    function renderCaseList(container, cases, type) {
        container.innerHTML = '';
        if (!cases.length) {
            container.innerHTML = '<p class="case-desc empty-group">No cases generated.</p>';
            return;
        }

        cases.forEach((c) => {
            const el = document.createElement('div');
            el.className = 'case-item';

            const statusCode = c.expected?.status_code;
            const statusTag = statusCode ? `<span class="tag status">HTTP ${statusCode}</span>` : '';

            let extraTags = '';
            if (c.request?.method && c.request.method !== document.getElementById('method').value) {
                extraTags += `<span class="tag">${escapeHtml(c.request.method)}</span>`;
            }

            const validationRules = c.expected?.validation_rules;
            let rulesHtml = '';
            if (Array.isArray(validationRules) && validationRules.length) {
                rulesHtml = `<ul class="case-rules">${validationRules.map(r => `<li>${escapeHtml(r)}</li>`).join('')}</ul>`;
            }

            const descHtml = c.description
                ? `<details class="case-desc-wrap">
                       <summary>Description</summary>
                       <div class="case-desc">${escapeHtml(c.description)}</div>
                   </details>`
                : '';

            // Skipped cases (e.g. login tests on a public endpoint) are never
            // sent — grey badge up front and the reason under the title.
            const skip = c.skip || null;
            const badgeHtml = skip
                ? '<span class="status-badge skipped">SKIPPED</span>'
                : '<span class="status-badge pending">PENDING</span>';
            const skipHtml = skip
                ? `<div class="case-skip-note">⊘ ${escapeHtml(skip.reason || 'This test was skipped.')}</div>`
                : '';

            el.innerHTML = `
                <div class="case-row">
                    ${badgeHtml}
                    <span class="case-id">${escapeHtml(c.id || '')}</span>
                    <span class="case-title">${escapeHtml(c.title || 'Untitled')}</span>
                    <span class="case-row-meta">${statusTag}${extraTags}</span>
                    <button type="button" class="btn-run${skip ? ' hidden' : ''}">Run</button>
                    <span class="chevron">&#9662;</span>
                </div>
                ${skipHtml}
                <div class="case-body hidden">
                    <div class="case-details hidden"></div>
                    ${descHtml}
                    ${rulesHtml}
                </div>
            `;
            container.appendChild(el);
            registerCaseCard(el, c, type);
        });
    }

    function renderAssertions(container, assertions) {
        container.innerHTML = '';
        if (!assertions.length) {
            container.innerHTML = '<p class="case-desc empty-group">No assertions generated.</p>';
            return;
        }

        assertions.forEach((a, idx) => {
            const el = document.createElement('div');
            el.className = 'case-item';

            const severity = (a.severity || 'medium').toLowerCase();
            const severityTag = `<span class="tag severity-${severity}">${escapeHtml(a.severity || 'medium')}</span>`;
            const categoryTag = `<span class="tag">${escapeHtml(a.category || 'general')}</span>`;

            const grounded = a.grounded === true;
            const evId = `ground-ev-${idx}`;
            const groundBadge = `<button type="button"
                class="ground-badge ${grounded ? 'ground-verified' : 'ground-unverified'}"
                aria-expanded="false" aria-controls="${evId}"
                title="Click to see why">${grounded ? 'based on real reply' : '⚠ unverified'} <span class="ground-caret">▾</span></button>`;

            // Stability tag mirrors the grounding badge: sibling panel,
            // lazy render, stopPropagation. Only dynamic/flaky are clickable.
            const stab = a.stability;
            const stabEvId = `stab-ev-${idx}`;
            let stabTag = '';
            if (stab && stab.status === 'flaky') {
                stabTag = `<button type="button" class="stab-tag stab-flaky" aria-expanded="false" aria-controls="${stabEvId}" title="Click to see each call">&#9889; flaky <span class="ground-caret">▾</span></button>`;
            } else if (stab && stab.status === 'dynamic') {
                stabTag = `<button type="button" class="stab-tag stab-dynamic" aria-expanded="false" aria-controls="${stabEvId}" title="Click to see each call">changes each call <span class="ground-caret">▾</span></button>`;
            } else if (stab && stab.status === 'stable') {
                stabTag = '<span class="stab-tag stab-stable">stable</span>';
            }

            el.innerHTML = `
                <div class="case-row">
                    <span class="status-badge pending">Pending</span>
                    ${groundBadge}${stabTag ? ' ' + stabTag : ''}
                    <span class="case-title">${escapeHtml(a.rule || 'Untitled assertion')}</span>
                    <span class="case-row-tags">${categoryTag}${severityTag}</span>
                    <button type="button" class="btn-run">Run</button>
                    <span class="chevron">&#9662;</span>
                </div>
                <div class="ground-evidence ${grounded ? 'is-ok' : 'is-warn'} hidden" id="${evId}" role="region"></div>
                <div class="stab-evidence ${stab && stab.status === 'flaky' ? 'is-warn' : 'is-neutral'} hidden" id="${stabEvId}" role="region"></div>
                <div class="case-body hidden">
                    <div class="case-details hidden"></div>
                </div>
            `;
            container.appendChild(el);
            registerCaseCard(el, a, 'assertion');

            // Sibling of .case-row (not inside it), so clicks in the panel
            // don't toggle the card. stopPropagation keeps the badge click
            // from opening/closing the card too.
            const badge = el.querySelector('.ground-badge');
            const panel = el.querySelector('.ground-evidence');
            badge.addEventListener('click', (e) => {
                e.stopPropagation();
                const opening = panel.classList.contains('hidden');
                if (opening && !panel.dataset.rendered) {
                    panel.innerHTML = badge.classList.contains('ground-checked')
                        ? GROUND_CHECKED_HTML
                        : renderGroundingEvidence(a.grounding, grounded);
                    panel.dataset.rendered = '1';
                }
                panel.classList.toggle('hidden', !opening);
                badge.setAttribute('aria-expanded', String(opening));
                badge.querySelector('.ground-caret').textContent = opening ? '▴' : '▾';
            });

            const stabTagEl = el.querySelector('button.stab-tag');
            const stabPanel = el.querySelector('.stab-evidence');
            if (stabTagEl && stabPanel) {
                stabTagEl.addEventListener('click', (e) => {
                    e.stopPropagation();
                    const opening = stabPanel.classList.contains('hidden');
                    if (opening && !stabPanel.dataset.rendered) {
                        stabPanel.innerHTML = renderStabilityEvidence(stab);
                        stabPanel.dataset.rendered = '1';
                    }
                    stabPanel.classList.toggle('hidden', !opening);
                    stabTagEl.setAttribute('aria-expanded', String(opening));
                    stabTagEl.querySelector('.ground-caret').textContent = opening ? '▴' : '▾';
                });
            }
        });
    }

    // Per-call evidence for a stability tag. Values are masked server-side
    // and escaped here — they come from a third-party API response.
    function renderStabilityEvidence(stab) {
        const titles = {
            value_changes: 'Value changed between calls',
            order_changes: 'Order changed between calls',
            missing_sometimes: 'Missing in some calls',
            type_changes: 'Type changed between calls',
            empty_sometimes: 'List empty in some calls',
            pins_changing_value: 'Rule expects one exact value, but it changes',
        };
        const notes = {
            value_changes: "Apitrek's tests check that this field exists and its type, so this won't break them. Just don't assert its exact value.",
            order_changes: "Apitrek's tests check that this field exists and its type, so this won't break them. Just don't assert its exact value.",
            pins_changing_value: "This rule names one exact value, but the value changed on every call. Apitrek's checks only verify the field and type, so it passes here — a test that compares the exact value would fail.",
            missing_sometimes: "Exported tests only check this field when it's present.",
            type_changes: 'Exported tests accept each type that was observed.',
            empty_sometimes: "Exported tests only check list items when the list isn't empty.",
        };
        const kind = stab.kind;
        const values = Array.isArray(stab.values) ? stab.values : [];
        const showTypes = kind === 'type_changes' && Array.isArray(stab.types);
        const head = showTypes
            ? '<tr><th></th><th>Value</th><th>Type</th></tr>'
            : '<tr><th></th><th>Value</th></tr>';
        const rows = values.map((v, i) => {
            let cells = `<td>Call ${i + 1}</td><td>${escapeHtml(String(v))}</td>`;
            if (showTypes) cells += `<td>${escapeHtml(String(stab.types[i] != null ? stab.types[i] : '—'))}</td>`;
            return `<tr>${cells}</tr>`;
        }).join('');
        const title = titles[kind] || 'Changed between calls';
        const note = notes[kind] || '';
        return `<p class="ev-title">${escapeHtml(title)}</p>` +
            `<table class="stab-table">${head}${rows}</table>` +
            (note ? `<p class="ev-detail">${escapeHtml(note)}</p>` : '');
    }

    // Evidence shown under an assertion row when its badge is clicked. Every
    // value is escaped — path and preview come from a third-party API response.
    function renderGroundingEvidence(ev, grounded) {
        if (!ev) {
            return '<p class="ev-detail">No evidence saved for this result. Generate again to see why.</p>';
        }
        const detail = escapeHtml(ev.detail || '');
        if (grounded) {
            let html = '<p class="ev-title">Evidence from the real response</p>';
            if (ev.reason !== 'valid_json' && ev.path != null) {
                html += `<div class="ev-grid">
                    <span class="ev-key">Path</span><span class="ev-val">${escapeHtml(String(ev.path))}</span>
                    <span class="ev-key">Value</span><span class="ev-val">${escapeHtml(ev.value_preview != null ? String(ev.value_preview) : '—')}</span>
                    <span class="ev-key">Type</span><span class="ev-val">${escapeHtml(ev.value_type != null ? String(ev.value_type) : '—')}</span>
                </div>`;
            }
            html += `<p class="ev-detail">${detail}</p>`;
            return html;
        }
        const titles = {
            not_in_response: 'Field not in response',
            not_checkable: "Can't be confirmed from one response",
            no_field_detected: "Couldn't identify the field",
            no_response: 'No response to check against',
        };
        const title = titles[ev.reason] || 'Unverified';
        return `<p class="ev-title">${escapeHtml(title)}</p><p class="ev-detail">${detail}</p>`;
    }

    function escapeHtml(str) {
        if (typeof str !== 'string') return String(str || '');
        return str
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    }
});

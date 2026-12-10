/*
 * Football Hub AI assistant widget.
 *
 * Talks to the /assistant/ JSON + event-stream API (assistant/views.py).
 * A turn is one POST whose response body is a stream of server-sent events:
 *   meta, tool, delta, citations, done | error   (see assistant/streaming.py)
 * EventSource can't POST or send the CSRF header, so the stream is read with
 * fetch() + ReadableStream, and Stop is an AbortController (the server sees
 * the disconnect and saves the partial reply as "cancelled").
 *
 * XSS rules: user text and streamed deltas are only ever set with
 * textContent. The one innerHTML assignment is the final `html` the server
 * produced with markdown + nh3 (strict allowlist, no images).
 */
(function () {
    'use strict';

    const root = document.getElementById('chat-widget');
    if (!root || !root.classList.contains('assistant-widget')) return;

    const bubbleBtn = document.getElementById('chat-bubble-btn');
    const panel = document.getElementById('chat-panel');
    const closeBtn = document.getElementById('chat-close-btn');

    function setPanelOpen(open) {
        panel.classList.toggle('d-none', !open);
        bubbleBtn.setAttribute('aria-expanded', String(open));
        if (open) onOpen();
    }

    let onOpen = function () {};

    bubbleBtn.addEventListener('click', () => setPanelOpen(panel.classList.contains('d-none')));
    closeBtn.addEventListener('click', () => setPanelOpen(false));
    panel.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            setPanelOpen(false);
            bubbleBtn.focus();
        }
    });

    // Logged-out visitors only get the log-in prompt.
    if (root.dataset.mode !== 'assistant') return;

    const messagesEl = document.getElementById('chat-messages');
    const emptyEl = document.getElementById('assistant-empty');
    const noticeEl = document.getElementById('assistant-notice');
    const form = document.getElementById('chat-message-form');
    const input = document.getElementById('assistant-input');
    const sendBtn = document.getElementById('assistant-send-btn');
    const stopBtn = document.getElementById('assistant-stop-btn');
    const newBtn = document.getElementById('assistant-new-btn');

    const conversationsUrl = root.dataset.conversationsUrl;
    const feedbackUrlTemplate = root.dataset.feedbackUrl;
    const maxChars = parseInt(root.dataset.maxChars, 10) || 2000;
    // Per user, so a shared browser never offers one account another's thread.
    const STORAGE_KEY = `footballhub_assistant_conversation_${root.dataset.userId}`;

    let conversationId = localStorage.getItem(STORAGE_KEY);
    let historyLoaded = false;
    let controller = null; // AbortController of the turn in flight

    // ------------------------------------------------------------------
    // HTTP helpers
    // ------------------------------------------------------------------

    function csrfToken() {
        const meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.content : '';
    }

    function request(url, options) {
        const opts = Object.assign({ credentials: 'same-origin' }, options || {});
        opts.headers = Object.assign({ Accept: 'application/json' }, opts.headers || {});
        if (opts.method && opts.method !== 'GET') {
            opts.headers['X-CSRFToken'] = csrfToken();
            if (opts.body !== undefined) opts.headers['Content-Type'] = 'application/json';
        }
        return fetch(url, opts);
    }

    function messagesUrl(id) {
        return `${conversationsUrl}${encodeURIComponent(id)}/messages/`;
    }

    function feedbackUrl(messageId) {
        return feedbackUrlTemplate.replace('/0/feedback/', `/${encodeURIComponent(messageId)}/feedback/`);
    }

    function formatWait(seconds) {
        if (seconds < 60) return `${seconds} second${seconds === 1 ? '' : 's'}`;
        const minutes = Math.ceil(seconds / 60);
        return `${minutes} minute${minutes === 1 ? '' : 's'}`;
    }

    // Turns a non-2xx response into a sentence for the notice area.
    async function describeFailure(res) {
        if (res.status === 401) return 'Your session has ended. Refresh the page and log in again.';
        if (res.status === 403) return 'Your session needs refreshing. Reload the page and try again.';

        let message = 'Something went wrong. Please try again.';
        try {
            const data = await res.json();
            if (data && typeof data.message === 'string') message = data.message;
        } catch (e) { /* not JSON: keep the generic message */ }

        const retryAfter = parseInt(res.headers.get('Retry-After'), 10);
        if (res.status === 429 && retryAfter > 0 && retryAfter <= 3600) {
            // Make the server's vague "Try again shortly." exact, or add the wait.
            const exact = `Try again in ${formatWait(retryAfter)}.`;
            message = /try again shortly\.?$/i.test(message)
                ? message.replace(/try again shortly\.?$/i, exact)
                : `${message} ${exact}`;
        }
        return message;
    }

    // ------------------------------------------------------------------
    // Rendering
    // ------------------------------------------------------------------

    function nearBottom() {
        return messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight < 60;
    }

    function scrollToBottom(force) {
        if (force || nearBottom()) messagesEl.scrollTop = messagesEl.scrollHeight;
    }

    function showThread(show) {
        emptyEl.classList.toggle('d-none', show);
        messagesEl.classList.toggle('d-none', !show);
    }

    function showNotice(text) {
        noticeEl.textContent = text;
        noticeEl.classList.toggle('d-none', !text);
    }

    function renderUserMessage(text) {
        const el = document.createElement('div');
        el.className = 'chat-message chat-message-self assistant-user-message';
        el.textContent = text;
        messagesEl.appendChild(el);
        showThread(true);
        scrollToBottom(true);
        return el;
    }

    function createReply() {
        const el = document.createElement('div');
        el.className = 'chat-message chat-message-other assistant-reply';

        const body = document.createElement('div');
        body.className = 'assistant-reply-body';
        el.appendChild(body);

        const status = document.createElement('div');
        status.className = 'assistant-reply-status';
        el.appendChild(status);

        messagesEl.appendChild(el);
        showThread(true);
        scrollToBottom(true);
        return { el, body, status, text: '', messageId: null, citations: [], finished: false };
    }

    function setReplyStatus(reply, text, typing) {
        reply.status.textContent = '';
        reply.status.classList.toggle('assistant-typing', Boolean(typing));
        // Animated dots replace a label's own trailing ellipsis.
        if (text) reply.status.textContent = typing ? text.replace(/(…|\.\.\.)$/, '') : text;
    }

    function addReplyNote(reply, text, kind) {
        const note = document.createElement('div');
        note.className = `assistant-reply-note assistant-reply-note-${kind}`;
        note.textContent = text;
        reply.el.appendChild(note);
    }

    function safeLocalUrl(url) {
        // Citations should be site-relative article links; refuse anything else.
        return typeof url === 'string' && url.startsWith('/') && !url.startsWith('//') && !url.startsWith('/\\');
    }

    function renderCitations(reply, citations) {
        const valid = (citations || []).filter((c) => c && safeLocalUrl(c.url) && c.title);
        if (!valid.length) return;

        const list = document.createElement('div');
        list.className = 'assistant-citations';
        list.setAttribute('aria-label', 'Sources');
        valid.forEach((c) => {
            const chip = document.createElement('a');
            chip.className = 'assistant-citation';
            chip.href = c.url;
            const icon = document.createElement('i');
            icon.className = 'bi bi-file-earmark-text';
            icon.setAttribute('aria-hidden', 'true');
            chip.appendChild(icon);
            chip.appendChild(document.createTextNode(c.title));
            list.appendChild(chip);
        });
        reply.el.appendChild(list);
    }

    function renderFeedback(reply, current) {
        if (!reply.messageId) return;

        const bar = document.createElement('div');
        bar.className = 'assistant-feedback';
        let value = current || 0;

        const buttons = [
            { v: 1, icon: 'bi-hand-thumbs-up', label: 'Helpful' },
            { v: -1, icon: 'bi-hand-thumbs-down', label: 'Not helpful' },
        ].map(({ v, icon, label }) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'assistant-feedback-btn';
            btn.dataset.value = String(v);
            btn.setAttribute('aria-label', label);
            btn.title = label;
            const i = document.createElement('i');
            i.className = `bi ${icon}`;
            i.setAttribute('aria-hidden', 'true');
            btn.appendChild(i);
            bar.appendChild(btn);
            return btn;
        });

        function paint() {
            buttons.forEach((btn) => {
                const on = Number(btn.dataset.value) === value;
                btn.setAttribute('aria-pressed', String(on));
                btn.classList.toggle('active', on);
            });
        }

        buttons.forEach((btn) => {
            btn.addEventListener('click', async () => {
                const previous = value;
                value = value === Number(btn.dataset.value) ? 0 : Number(btn.dataset.value);
                paint();
                try {
                    const res = await request(feedbackUrl(reply.messageId), {
                        method: 'POST',
                        body: JSON.stringify({ value }),
                    });
                    if (!res.ok) throw new Error(String(res.status));
                } catch (e) {
                    value = previous;
                    paint();
                }
            });
        });

        paint();
        reply.el.appendChild(bar);
    }

    // Final state of a reply, from a `done` event or from history.
    // Server-rendered and nh3-sanitized (assistant.guardrails.render_answer_html).
    function setReplyHtml(reply, html) {
        reply.body.classList.add('assistant-reply-html');
        reply.body.innerHTML = html || '';
    }

    function finishReply(reply, { html, citations, feedback }) {
        reply.finished = true;
        setReplyStatus(reply, '');
        setReplyHtml(reply, html);
        renderCitations(reply, citations);
        renderFeedback(reply, feedback);
    }

    function renderHistoryMessage(message) {
        if (message.role === 'user') {
            renderUserMessage(message.text || '');
            return;
        }

        const reply = createReply();
        reply.messageId = message.id;
        if (message.status === 'complete') {
            finishReply(reply, message);
            return;
        }

        reply.finished = true;
        setReplyHtml(reply, message.html);
        const notes = {
            cancelled: 'Stopped.',
            error: 'No answer was given.',
            blocked: 'This reply was withheld.',
            streaming: 'This reply did not finish.',
        };
        addReplyNote(reply, notes[message.status] || 'No answer was given.', 'muted');
    }

    function resetThread() {
        messagesEl.replaceChildren();
        showThread(false);
        showNotice('');
        setInputEnabled(true);
    }

    // ------------------------------------------------------------------
    // Conversation state
    // ------------------------------------------------------------------

    function rememberConversation(id) {
        conversationId = id;
        if (id) localStorage.setItem(STORAGE_KEY, id);
        else localStorage.removeItem(STORAGE_KEY);
    }

    function setInputEnabled(enabled) {
        input.disabled = !enabled;
        sendBtn.disabled = !enabled;
        root.querySelectorAll('.assistant-suggestion').forEach((b) => { b.disabled = !enabled; });
    }

    async function loadHistory() {
        if (!conversationId) {
            resetThread();
            return;
        }
        let res;
        try {
            res = await request(messagesUrl(conversationId));
        } catch (e) {
            showNotice('Could not load your conversation. Check your connection.');
            return;
        }
        if (res.status === 404) {
            rememberConversation(null);
            resetThread();
            return;
        }
        if (!res.ok) {
            showNotice(await describeFailure(res));
            return;
        }

        const data = await res.json();
        resetThread();
        data.messages.forEach(renderHistoryMessage);
        if (!data.messages.length) showThread(false);
        if (data.conversation && data.conversation.status === 'escalated') {
            setInputEnabled(false);
            showNotice('This conversation is with our support team now. Start a new chat to ask the assistant.');
        }
        scrollToBottom(true);
    }

    async function createConversation() {
        const res = await request(conversationsUrl, { method: 'POST' });
        if (!res.ok) throw Object.assign(new Error('create failed'), { response: res });
        const data = await res.json();
        rememberConversation(data.id);
        return data.id;
    }

    // ------------------------------------------------------------------
    // Streaming a turn
    // ------------------------------------------------------------------

    // Calls onEvent(name, data) for each server-sent event in the body.
    async function readEvents(body, onEvent) {
        const reader = body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';

        function flush(block) {
            let name = 'message';
            const data = [];
            block.split('\n').forEach((line) => {
                if (line.startsWith('event:')) name = line.slice(6).trim();
                else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''));
            });
            if (!data.length) return;
            let parsed;
            try {
                parsed = JSON.parse(data.join('\n'));
            } catch (e) {
                return;
            }
            onEvent(name, parsed);
        }

        for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true }).replace(/\r\n?/g, '\n');
            let boundary;
            while ((boundary = buffer.indexOf('\n\n')) !== -1) {
                flush(buffer.slice(0, boundary));
                buffer = buffer.slice(boundary + 2);
            }
        }
        buffer += decoder.decode();
        if (buffer.trim()) flush(buffer);
    }

    function setBusy(busy) {
        sendBtn.classList.toggle('d-none', busy);
        stopBtn.classList.toggle('d-none', !busy);
        input.readOnly = busy;
        root.querySelectorAll('.assistant-suggestion').forEach((b) => { b.disabled = busy; });
    }

    async function postTurn(text, signal) {
        if (!conversationId) await createConversation();
        let res = await request(messagesUrl(conversationId), {
            method: 'POST',
            body: JSON.stringify({ message: text }),
            headers: { Accept: 'text/event-stream' },
            signal,
        });
        if (res.status === 404) {
            // The stored conversation was deleted: start a fresh one once.
            await createConversation();
            res = await request(messagesUrl(conversationId), {
                method: 'POST',
                body: JSON.stringify({ message: text }),
                headers: { Accept: 'text/event-stream' },
                signal,
            });
        }
        return res;
    }

    async function send(text) {
        if (controller) return;
        text = text.trim();
        if (!text) return;
        if (text.length > maxChars) {
            showNotice(`Keep questions under ${maxChars} characters.`);
            return;
        }

        showNotice('');
        const userEl = renderUserMessage(text);
        input.value = '';
        autosize();
        controller = new AbortController();
        setBusy(true);

        let reply = null;
        try {
            const res = await postTurn(text, controller.signal);
            if (!res.ok || !res.body) {
                // Refused before anything was saved: undo the optimistic bubble.
                userEl.remove();
                if (!messagesEl.children.length) showThread(false);
                input.value = text;
                autosize();
                showNotice(await describeFailure(res));
                return;
            }

            reply = createReply();
            setReplyStatus(reply, 'Thinking', true);

            await readEvents(res.body, (name, data) => {
                if (name === 'meta') {
                    reply.messageId = data.message_id;
                } else if (name === 'tool') {
                    if (!reply.text) setReplyStatus(reply, data.label || 'Working', true);
                } else if (name === 'delta') {
                    if (!reply.text) setReplyStatus(reply, '');
                    reply.text += data.text || '';
                    reply.body.textContent = reply.text;
                    scrollToBottom();
                } else if (name === 'citations') {
                    reply.citations = data.citations || [];
                } else if (name === 'done') {
                    reply.messageId = data.message_id || reply.messageId;
                    finishReply(reply, { html: data.html, citations: reply.citations, feedback: 0 });
                    scrollToBottom();
                } else if (name === 'error') {
                    reply.finished = true;
                    setReplyStatus(reply, '');
                    addReplyNote(reply, data.message || 'The assistant could not answer just now.', 'error');
                    scrollToBottom();
                }
            });

            if (!reply.finished) {
                setReplyStatus(reply, '');
                addReplyNote(reply, 'The reply was interrupted. Please try again.', 'error');
            }
        } catch (err) {
            const stopped = err && err.name === 'AbortError';
            if (reply && !reply.finished) {
                reply.finished = true;
                setReplyStatus(reply, '');
                addReplyNote(reply, stopped ? 'Stopped.' : 'The connection dropped. Please try again.',
                    stopped ? 'muted' : 'error');
            } else if (!reply && !stopped) {
                userEl.remove();
                if (!messagesEl.children.length) showThread(false);
                input.value = text;
                autosize();
                const res = err && err.response;
                showNotice(res ? await describeFailure(res) : 'Could not reach the assistant. Check your connection.');
            } else if (!reply) {
                userEl.remove();
                if (!messagesEl.children.length) showThread(false);
            }
        } finally {
            controller = null;
            setBusy(false);
            input.focus();
        }
    }

    // ------------------------------------------------------------------
    // Input
    // ------------------------------------------------------------------

    function autosize() {
        input.style.height = 'auto';
        input.style.height = `${Math.min(input.scrollHeight, 120)}px`;
    }

    input.addEventListener('input', autosize);
    input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
            e.preventDefault();
            form.requestSubmit();
        }
    });

    form.addEventListener('submit', (e) => {
        e.preventDefault();
        send(input.value);
    });

    stopBtn.addEventListener('click', () => {
        if (controller) controller.abort();
    });

    root.querySelectorAll('.assistant-suggestion').forEach((btn) => {
        btn.addEventListener('click', () => send(btn.dataset.prompt || btn.textContent));
    });

    newBtn.addEventListener('click', () => {
        if (controller) controller.abort();
        rememberConversation(null);
        historyLoaded = true;
        resetThread();
        input.focus();
    });

    onOpen = function () {
        if (!historyLoaded) {
            historyLoaded = true;
            loadHistory();
        }
        input.focus();
    };
})();

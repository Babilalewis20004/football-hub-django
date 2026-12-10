(function () {
    const list = document.getElementById('support-session-list');
    if (!list) return;

    const wsScheme = list.dataset.wsScheme;
    const emptyMsg = document.getElementById('support-empty-msg');

    function removeEmptyMsg() {
        if (emptyMsg) emptyMsg.remove();
    }

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    // Built with textContent only: visitor names and reasons are user input.
    function rowTemplate(sessionId, visitorName, options) {
        const opts = options || {};
        const a = el('a', 'list-group-item list-group-item-action support-session-row support-session-new');
        a.href = `/chat/support/${encodeURIComponent(sessionId)}/`;
        a.dataset.sessionId = String(sessionId);

        const head = el('div', 'd-flex justify-content-between');
        head.appendChild(el('strong', '', visitorName || 'Visitor'));
        head.appendChild(el('small', 'text-muted', 'just now'));
        a.appendChild(head);

        if (opts.preview) {
            a.appendChild(el('div', 'small text-truncate support-session-preview', opts.preview));
        }
        if (opts.fromAssistant) {
            a.appendChild(el('span', 'badge bg-info text-dark mt-1 support-handoff-badge', 'From the assistant'));
            a.appendChild(document.createTextNode(' '));
        }
        a.appendChild(el('span', 'badge bg-warning text-dark mt-1', 'New chat'));
        return a;
    }

    function addRow(sessionId, visitorName, options) {
        removeEmptyMsg();
        if (!list.querySelector(`[data-session-id="${CSS.escape(String(sessionId))}"]`)) {
            list.prepend(rowTemplate(sessionId, visitorName, options));
        }
    }

    function bumpRow(sessionId) {
        const row = list.querySelector(`[data-session-id="${sessionId}"]`);
        if (!row) return;
        list.prepend(row);
        row.classList.add('support-session-new');
        setTimeout(() => row.classList.remove('support-session-new'), 2000);
    }

    const socket = new WebSocket(`${wsScheme}://${window.location.host}/ws/chat/support/`);

    socket.addEventListener('message', (event) => {
        const data = JSON.parse(event.data);

        if (data.type === 'session.started') {
            addRow(data.session_id, data.visitor_name);
        } else if (data.type === 'handoff.requested') {
            addRow(data.session_id, data.visitor_name, { fromAssistant: true, preview: data.reason });
        } else if (data.type === 'chat.notify') {
            bumpRow(data.session_id);
        } else if (data.type === 'session.closed') {
            const row = list.querySelector(`[data-session-id="${data.session_id}"]`);
            if (row) row.remove();
        }
    });
})();

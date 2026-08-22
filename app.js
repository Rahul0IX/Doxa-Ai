// ── State ───────────────────────────────────────────────────────────────────
let activeSessionId = null;   // UUID from server
let persistedFile   = null;   // {name} for doc pill display
let fileUploaded    = false;  // has the file been uploaded for this session?
let sessionsCache   = [];     // [{id, title, created_at}]
let sessionDocs     = [];     // filenames of every doc uploaded in this session

function renderMarkdown(text) {
    const rawHtml = marked.parse(text || '', { breaks: true });
    return DOMPurify.sanitize(rawHtml);
}

function updateDocPill() {
    const pill = document.getElementById('docPill');
    const label = document.getElementById('docPillName');
    if (!sessionDocs.length) {
        pill.style.display = 'none';
        return;
    }
    if (sessionDocs.length === 1) {
        label.textContent = sessionDocs[0];
        pill.title = '';
    } else {
        label.textContent = `${sessionDocs.length} files attached`;
        pill.title = sessionDocs.join(', ');
    }
    pill.style.display = 'flex';
}

// ── Boot ────────────────────────────────────────────────────────────────────
loadSessions();

// ── Sessions (server) ───────────────────────────────────────────────────────
async function loadSessions() {
    try {
        const res = await fetch('/api/sessions');
        if (!res.ok) throw new Error('Failed to load sessions');
        sessionsCache = await res.json();
    } catch {
        sessionsCache = [];
    }
    renderHistory();
}

function renderHistory() {
    const list = document.getElementById('historyList');
    list.innerHTML = '';
    if (!sessionsCache.length) {
        list.innerHTML = '<div style="padding:8px 12px;font-size:0.78rem;color:var(--text-muted);opacity:0.5">No history yet</div>';
        return;
    }
    sessionsCache.forEach(s => {
        const item = document.createElement('div');
        item.className = 'history-item' + (s.id === activeSessionId ? ' active' : '');
        const safeTitle = escHtml(s.title);
        item.innerHTML = `
            <span class="h-icon">💬</span>
            <span class="h-title" title="${safeTitle}">${safeTitle}</span>
            <span class="h-actions">
                <span class="h-action" data-action="rename" title="Rename">✎</span>
                <span class="h-action" data-action="delete" title="Delete">🗑</span>
            </span>`;
        item.addEventListener('click', (e) => {
            const actionEl = e.target.closest('.h-action');
            if (actionEl) {
                e.stopPropagation();
                if (actionEl.dataset.action === 'rename') renameSession(s.id, s.title);
                else deleteSession(s.id);
                return;
            }
            loadSession(s.id);
        });
        list.appendChild(item);
    });
}

async function renameSession(id, currentTitle) {
    const newTitle = prompt('Rename chat:', currentTitle);
    if (!newTitle || !newTitle.trim() || newTitle.trim() === currentTitle) return;
    try {
        const res = await fetch(`/api/sessions/${id}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ title: newTitle.trim() }),
        });
        if (!res.ok) throw new Error('Rename failed');
        if (id === activeSessionId) {
            document.getElementById('chatHeaderTitle').textContent = newTitle.trim();
        }
        await loadSessions();
    } catch (err) {
        console.error(err);
        alert('Could not rename chat. Please try again.');
    }
}

async function deleteSession(id) {
    if (!confirm('Delete this chat? This cannot be undone.')) return;
    try {
        const res = await fetch(`/api/sessions/${id}`, { method: 'DELETE' });
        if (!res.ok) throw new Error('Delete failed');
        if (id === activeSessionId) goHome();
        await loadSessions();
    } catch (err) {
        console.error(err);
        alert('Could not delete chat. Please try again.');
    }
}

// ── Navigation ──────────────────────────────────────────────────────────────
function goHome() {
    activeSessionId = null;
    persistedFile   = null;
    fileUploaded    = false;
    sessionDocs     = [];
    show('welcomeScreen');
    hide('chatScreen');
    setNavActive('navHome');
    clearFile();
    renderHistory();
}

function newChat() {
    activeSessionId = null;
    persistedFile   = null;
    fileUploaded    = false;
    sessionDocs     = [];
    document.getElementById('messages').innerHTML = '';
    hide('welcomeScreen');
    show('chatScreen');
    document.getElementById('chatHeaderTitle').textContent = 'New Chat';
    document.getElementById('docPill').style.display = 'none';
    setNavActive('navNewChat');
    clearFile();
    renderHistory();
    document.getElementById('msgInput').focus();
}

async function loadSession(id) {
    try {
        const res = await fetch(`/api/sessions/${id}`);
        if (!res.ok) throw new Error('Failed to load session');
        const data = await res.json();

        activeSessionId = id;
        persistedFile   = null;
        fileUploaded    = false;

        document.getElementById('messages').innerHTML = '';
        (data.messages || []).forEach(m =>
            appendBubble(m.content, m.role === 'user' ? 'user' : 'ai')
        );

        // Show doc pill for every document attached to this session
        const docs = data.documents || [];
        sessionDocs = docs.map(d => d.filename);
        if (docs.length) {
            persistedFile = { name: docs[docs.length - 1].filename };
            fileUploaded  = true;
        }
        updateDocPill();

        // Update header title from cache
        const cached = sessionsCache.find(s => s.id === id);
        document.getElementById('chatHeaderTitle').textContent = cached?.title || 'Chat';

        hide('welcomeScreen');
        show('chatScreen');
        setNavActive(null);
        renderHistory();
        scrollBottom();
    } catch (err) {
        console.error('loadSession error:', err);
    }
}

// ── File handling ───────────────────────────────────────────────────────────
function triggerFileInput() {
    document.getElementById('fileInput').click();
}

function onFileSelected() {
    const fi = document.getElementById('fileInput');
    const f  = fi.files[0];
    if (!f) return;
    document.getElementById('filePillName').textContent = f.name;
    document.getElementById('filePill').classList.add('show');
    // New file selected — mark as not yet uploaded
    fileUploaded = false;
}

function clearFile() {
    document.getElementById('fileInput').value = '';
    document.getElementById('filePill').classList.remove('show');
    document.getElementById('filePillName').textContent = '';
}

// ── Send ────────────────────────────────────────────────────────────────────
async function sendMessage() {
    const input = document.getElementById('msgInput');
    const fi    = document.getElementById('fileInput');
    const text  = input.value.trim();
    const file  = fi.files[0];

    if (!text && !file) return;

    // Switch to chat view
    hide('welcomeScreen');
    show('chatScreen');
    setNavActive(null);

    // 1. Ensure we have a server-side session
    if (!activeSessionId) {
        try {
            const title = (text || file?.name || 'New Chat').slice(0, 48);
            const res = await fetch('/api/sessions', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ title }),
            });
            if (!res.ok) throw new Error(await res.text());
            const session = await res.json();
            activeSessionId = session.id;
            document.getElementById('chatHeaderTitle').textContent = session.title;
            await loadSessions(); // refresh sidebar
        } catch (err) {
            appendBubble('❌ Could not create session: ' + err.message, 'ai');
            return;
        }
    }

    // 2. Upload file to server if a new one is staged
    if (file) {
        const formData = new FormData();
        formData.append('session_id', activeSessionId);
        formData.append('file', file);
        try {
            const res = await fetch('/api/upload', { method: 'POST', body: formData });
            if (!res.ok) {
                const d = await res.json().catch(() => ({}));
                throw new Error(d.error || res.statusText);
            }
            persistedFile = { name: file.name };
            fileUploaded  = true;
            sessionDocs.push(file.name);
            updateDocPill();
        } catch (err) {
            appendBubble('❌ Upload failed: ' + err.message, 'ai');
            return;
        }
    }

    // 3. Display user bubble and clear input
    const displayText = text || `+ ${persistedFile?.name || 'File'}`;
    appendBubble(displayText, 'user');
    input.value = '';
    autoResize(input);
    clearFile();

    // 4. If no message text (file-only send with no question), stop here
    if (!text) { scrollBottom(); return; }

    // 5. Send chat request (streamed)
    const typingId = appendTyping();
    scrollBottom();
    document.getElementById('sendBtn').disabled = true;

    let bubble = null;
    let accumulated = '';
    try {
        await streamChat(
            activeSessionId,
            text,
            (delta) => {
                if (!bubble) {
                    removeTyping(typingId);
                    bubble = appendStreamingBubble();
                }
                accumulated += delta;
                bubble.innerHTML = renderMarkdown(accumulated);
                scrollBottom();
            },
            () => { /* sources available here if a UI is added for them later */ }
        );
        if (!bubble) removeTyping(typingId); // stream ended with no text at all
    } catch (err) {
        removeTyping(typingId);
        if (bubble) {
            accumulated += `\n\n❌ ${err.message}`;
            bubble.innerHTML = renderMarkdown(accumulated);
        } else {
            appendBubble('❌ ' + err.message, 'ai');
        }
    }

    document.getElementById('sendBtn').disabled = false;
    scrollBottom();
}

// ── API (streaming) ─────────────────────────────────────────────────────────
// Reads Server-Sent Events from POST /api/chat. Uses fetch + a manual reader
// rather than EventSource, since EventSource can't send a POST body.
async function streamChat(sessionId, message, onDelta, onDone) {
    const res = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: sessionId, message }),
    });

    if (!res.ok || !res.body) {
        // A plain JSON error — happens when nothing has streamed yet
        // (validation failure, or all backend retries exhausted).
        let msg = res.statusText || 'Request failed';
        try { const d = await res.json(); msg = d.error || msg; } catch {}
        throw new Error(msg);
    }

    const reader  = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        const events = buffer.split('\n\n');
        buffer = events.pop(); // keep the last (possibly incomplete) event

        for (const raw of events) {
            const line = raw.trim();
            if (!line.startsWith('data:')) continue;
            let payload;
            try {
                payload = JSON.parse(line.slice(5).trim());
            } catch {
                continue;
            }
            if (payload.error) throw new Error(payload.error);
            if (payload.delta) onDelta(payload.delta);
            if (payload.done) onDone(payload.sources || []);
        }
    }
}

// ── DOM helpers ──────────────────────────────────────────────────────────────
function appendBubble(text, type) {
    const msgs    = document.getElementById('messages');
    const row     = document.createElement('div');
    row.className = 'msg-row ' + type;
    const initial = type === 'user'
        ? (document.getElementById('profileAvatar').textContent || 'U')
        : '✦';
    const bodyHtml = type === 'ai' ? renderMarkdown(text) : escHtml(text);
    row.innerHTML = `
        <div class="msg-avatar">${initial}</div>
        <div class="bubble">${bodyHtml}</div>`;
    msgs.appendChild(row);
    scrollBottom();
}

function appendStreamingBubble() {
    const msgs    = document.getElementById('messages');
    const row     = document.createElement('div');
    row.className = 'msg-row ai';
    row.innerHTML = `
        <div class="msg-avatar">✦</div>
        <div class="bubble"></div>`;
    msgs.appendChild(row);
    return row.querySelector('.bubble');
}

let typingCounter = 0;
function appendTyping() {
    const id      = 'typing-' + (++typingCounter);
    const msgs    = document.getElementById('messages');
    const row     = document.createElement('div');
    row.className = 'msg-row ai';
    row.id        = id;
    row.innerHTML = `
        <div class="msg-avatar">✦</div>
        <div class="bubble" style="padding:14px 18px">
            <span class="typing-dot"></span>
            <span class="typing-dot"></span>
            <span class="typing-dot"></span>
        </div>`;
    msgs.appendChild(row);
    return id;
}

function removeTyping(id) {
    const el = document.getElementById(id);
    if (el) el.remove();
}

function escHtml(str) {
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/\n/g, '<br>');
}

function scrollBottom() {
    const msgs    = document.getElementById('messages');
    msgs.scrollTop = msgs.scrollHeight;
}

function show(id) { document.getElementById(id).classList.remove('hidden'); }
function hide(id) { document.getElementById(id).classList.add('hidden'); }

function setNavActive(activeId) {
    ['navHome', 'navNewChat'].forEach(id => {
        document.getElementById(id).classList.toggle('active', id === activeId);
    });
}

function autoResize(el) {
    el.style.height = 'auto';
    el.style.height = Math.min(el.scrollHeight, 150) + 'px';
}

function handleKey(e) {
    if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
    }
}

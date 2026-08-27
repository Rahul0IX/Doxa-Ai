// ── State ───────────────────────────────────────────────────────────────────
let activeSessionId = null;   // UUID from server
let persistedFile = null;   // {name} for doc pill display
let fileUploaded = false;  // has the file been uploaded for this session?
let sessionsCache = [];     // [{id, title, created_at}] — logged-in users only
let sessionDocs = [];     // filenames of every doc uploaded in this session
let currentUser = null;   // {id, email} when logged in, else null
let supabaseClient = null;

const GUEST_KEY = 'doxa_guest_sessions';

function getGuestSessions() {
    try {
        return JSON.parse(sessionStorage.getItem(GUEST_KEY) || '[]');
    } catch {
        return [];
    }
}

function saveGuestSessions(list) {
    sessionStorage.setItem(GUEST_KEY, JSON.stringify(list));
}

function addGuestSession(id, title) {
    const list = getGuestSessions();
    list.unshift({ id, title, created_at: new Date().toISOString() });
    saveGuestSessions(list);
}

// Called right after login. Chats started before signing in are created as
// "guest sessions" (owned by nobody, tracked only in this browser's
// sessionStorage) — without this, they'd vanish from the sidebar the
// moment you log in, since the server only lists sessions your account
// owns. This hands the server your locally-tracked guest ids so it can
// attach them to your account.
async function claimGuestSessions() {
    const guestSessions = getGuestSessions();
    if (!guestSessions.length) return;
    try {
        const res = await authedFetch('/api/sessions/claim', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ session_ids: guestSessions.map(s => s.id) }),
        });
        if (res.ok) {
            // Now owned by the account — the server list will include them
            // from here on, so stop tracking them locally to avoid dupes.
            saveGuestSessions([]);
        }
    } catch (err) {
        console.error('Could not claim guest sessions:', err);
        // Non-fatal: chats just stay guest-only for now, nothing is lost.
    }
}

// ── Sidebar: collapsed rail (icon-only) vs expanded ──────────────────────────
// A single .sidebar-collapsed class on .app drives both the desktop rail and
// the mobile default state; on mobile, expanding becomes an overlay drawer
// (see the media query in style.css) instead of squeezing page content.
const SIDEBAR_COLLAPSED_KEY = 'doxa_sidebar_collapsed';

function isMobileViewport() {
    return window.innerWidth <= 860;
}

function toggleSidebar() {
    const app = document.querySelector('.app');
    app.classList.toggle('sidebar-collapsed');
    if (!isMobileViewport()) {
        localStorage.setItem(
            SIDEBAR_COLLAPSED_KEY,
            app.classList.contains('sidebar-collapsed') ? '1' : '0'
        );
    }
}

// The logo doubles as the toggle when the rail is collapsed (nothing else up
// there to click); once expanded it goes back to its normal "go home" job.
function handleLogoClick() {
    const app = document.querySelector('.app');
    if (app.classList.contains('sidebar-collapsed')) {
        toggleSidebar();
    } else {
        goHome();
    }
}

function expandAndFocusSearch() {
    const app = document.querySelector('.app');
    app.classList.remove('sidebar-collapsed');
    if (!isMobileViewport()) {
        localStorage.setItem(SIDEBAR_COLLAPSED_KEY, '0');
    }
    setTimeout(() => document.getElementById('historySearch')?.focus(), 50);
}

// Collapses back to the rail — used after picking a chat / starting a new
// one on mobile, and by the backdrop click.
function closeSidebarMobile() {
    document.querySelector('.app').classList.add('sidebar-collapsed');
}

(function initSidebarUi() {
    const app = document.querySelector('.app');
    if (isMobileViewport()) {
        app.classList.add('sidebar-collapsed'); // mobile always starts on the rail
    } else if (localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === '1') {
        app.classList.add('sidebar-collapsed');
    }
})();

// Attaches the Supabase auth token to API calls when logged in. Guests send
// no Authorization header at all — the backend treats that as guest access.
async function authedFetch(url, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (currentUser && supabaseClient) {
        const { data } = await supabaseClient.auth.getSession();
        const token = data?.session?.access_token;
        if (token) headers['Authorization'] = `Bearer ${token}`;
    }
    return fetch(url, { ...options, headers });
}

function renderMarkdown(text) {
    const rawHtml = marked.parse(text || '', { breaks: true });
    return DOMPurify.sanitize(rawHtml);
}

// ── Profile / Login ──────────────────────────────────────────────────────────
let authMode = 'signin';  // 'signin' | 'signup'
let signupPending = false;     // true once signed up, waiting on email confirmation

function renderProfileSection() {
    const el = document.getElementById('profileSection');
    const welcomeTitle = document.getElementById('welcomeTitle');

    if (currentUser) {
        const initial = (currentUser.email || 'U')[0].toUpperCase();
        el.innerHTML = `
            <div class="profile-card" style="cursor:default">
                <div class="avatar" id="profileAvatar">${initial}</div>
                <div class="profile-info">
                    <div class="profile-name">${escHtml(currentUser.email)}</div>
                    <div class="profile-sub profile-link" onclick="logout()">Log out</div>
                </div>
            </div>`;
        if (welcomeTitle) welcomeTitle.textContent = `Let's jump in, ${currentUser.email.split('@')[0]}`;
        return;
    }

    if (welcomeTitle) welcomeTitle.textContent = "Let's jump in";

    if (!supabaseClient) {
        el.innerHTML = `
            <div class="profile-card" style="cursor:default">
                <div class="avatar" id="profileAvatar">G</div>
                <div class="profile-info">
                    <div class="profile-name">Guest</div>
                    <div class="profile-sub">Chats clear when tab closes</div>
                </div>
            </div>`;
        return;
    }

    el.innerHTML = `
        <div class="profile-card" style="cursor:default">
            <div class="avatar" id="profileAvatar">G</div>
            <div class="profile-info">
                <div class="profile-name">Guest</div>
                <div class="profile-sub profile-link" onclick="openAuthModal()">Log in to save chats</div>
            </div>
        </div>`;
}

// ── Auth modal ────────────────────────────────────────────────────────────────
function openAuthModal() {
    authMode = 'signin';
    signupPending = false;
    document.getElementById('authModal').classList.remove('hidden');
    renderAuthModal();
}

function closeAuthModal() {
    document.getElementById('authModal').classList.add('hidden');
}

function toggleAuthMode() {
    authMode = authMode === 'signup' ? 'signin' : 'signup';
    renderAuthModal();
}

function renderAuthModal() {
    const el = document.getElementById('authModalContent');

    if (signupPending) {
        el.innerHTML = `
            <h2 class="modal-title">Check your email</h2>
            <p class="modal-sub">We sent a confirmation link — click it to finish creating your account.</p>
            <div class="profile-link" onclick="openAuthModal()">Back to log in</div>`;
        return;
    }

    const isSignup = authMode === 'signup';
    el.innerHTML = `
        <h2 class="modal-title">${isSignup ? 'Create an account' : 'Log in or sign up'}</h2>
        <p class="modal-sub">Save your chats and documents across sessions.</p>
        <button class="google-btn" onclick="signInWithGoogle()">
            <svg width="16" height="16" viewBox="0 0 48 48"><path fill="#FFC107" d="M43.6 20.5H42V20H24v8h11.3C33.7 32.9 29.3 36 24 36c-6.6 0-12-5.4-12-12s5.4-12 12-12c3.1 0 5.8 1.1 8 3l6-6C34.5 6 29.5 4 24 4 13 4 4 13 4 24s9 20 20 20 20-9 20-20c0-1.3-.1-2.3-.4-3.5z"/><path fill="#FF3D00" d="M6.3 14.7l6.6 4.8C14.6 15.9 18.9 13 24 13c3.1 0 5.8 1.1 8 3l6-6C34.5 6 29.5 4 24 4c-7.7 0-14.3 4.3-17.7 10.7z"/><path fill="#4CAF50" d="M24 44c5.3 0 10.1-2 13.7-5.4l-6.3-5.3C29.4 35 26.9 36 24 36c-5.3 0-9.7-3.1-11.3-7.6l-6.5 5C9.6 39.6 16.2 44 24 44z"/><path fill="#1976D2" d="M43.6 20.5H42V20H24v8h11.3c-.8 2.3-2.3 4.2-4.2 5.6l6.3 5.3C40.9 36.4 44 30.8 44 24c0-1.3-.1-2.3-.4-3.5z"/></svg>
            Continue with Google
        </button>
        <div class="login-divider"><span>or</span></div>
        <input type="email" id="authEmail" placeholder="you@example.com" class="login-input" />
        <input type="password" id="authPassword" placeholder="Password" class="login-input"
               style="margin-top:8px" onkeydown="if(event.key==='Enter')submitEmailPassword()" />
        <button class="login-send-btn" style="width:100%;margin-top:14px"
                onclick="submitEmailPassword()">${isSignup ? 'Sign up' : 'Continue'}</button>
        <p style="text-align:center;margin:14px 0 0">
            <span class="profile-link" style="font-size:0.78rem" onclick="toggleAuthMode()">
                ${isSignup ? 'Already have an account? Log in' : "Don't have an account? Sign up"}
            </span>
        </p>`;
    document.getElementById('authEmail').focus();
}

async function signInWithGoogle() {
    try {
        const { error } = await supabaseClient.auth.signInWithOAuth({
            provider: 'google',
            options: { redirectTo: window.location.origin },
        });
        if (error) throw error;
        // Browser navigates to Google now; nothing further happens here.
    } catch (err) {
        alert('Could not start Google sign-in: ' + err.message);
    }
}

async function submitEmailPassword() {
    const email = (document.getElementById('authEmail')?.value || '').trim();
    const password = document.getElementById('authPassword')?.value || '';
    if (!email || !password) {
        alert('Enter both an email and a password.');
        return;
    }
    try {
        if (authMode === 'signup') {
            const { data, error } = await supabaseClient.auth.signUp({ email, password });
            if (error) throw error;
            if (data.session) {
                // Email confirmation is off for this project — logged in immediately.
                currentUser = { id: data.user.id, email: data.user.email };
                await claimGuestSessions();
                closeAuthModal();
                renderProfileSection();
                loadSessions();
            } else {
                signupPending = true;
                renderAuthModal();
            }
        } else {
            const { data, error } = await supabaseClient.auth.signInWithPassword({ email, password });
            if (error) throw error;
            currentUser = { id: data.user.id, email: data.user.email };
            await claimGuestSessions();
            closeAuthModal();
            renderProfileSection();
            loadSessions();
        }
    } catch (err) {
        alert(err.message || 'Authentication failed.');
    }
}

async function logout() {
    if (!supabaseClient) return;
    await supabaseClient.auth.signOut();
    currentUser = null;
    activeSessionId = null;
    goHome();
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
initAuth();

async function initAuth() {
    try {
        const res = await fetch('/api/config');
        const cfg = await res.json();
        if (!cfg.supabase_url || !cfg.supabase_anon_key) {
            console.warn('Supabase config missing — running in guest-only mode.');
            renderProfileSection();
            loadSessions();
            return;
        }
        supabaseClient = supabase.createClient(cfg.supabase_url, cfg.supabase_anon_key);

        const { data: { session } } = await supabaseClient.auth.getSession();
        currentUser = session?.user ? { id: session.user.id, email: session.user.email } : null;

        supabaseClient.auth.onAuthStateChange(async (_event, session) => {
            currentUser = session?.user ? { id: session.user.id, email: session.user.email } : null;
            if (_event === 'SIGNED_IN' && currentUser) {
                await claimGuestSessions();
            }
            renderProfileSection();
            loadSessions();
        });
    } catch (err) {
        console.error('Auth init failed, continuing as guest:', err);
    }
    renderProfileSection();
    loadSessions();
}

// ── Sessions ─────────────────────────────────────────────────────────────────
async function loadSessions() {
    if (currentUser) {
        try {
            const res = await authedFetch('/api/sessions');
            if (!res.ok) throw new Error('Failed to load sessions');
            sessionsCache = await res.json();
        } catch {
            sessionsCache = [];
        }
    } else {
        sessionsCache = getGuestSessions();
    }
    renderHistory();
}

function renderHistory() {
    const list = document.getElementById('historyList');
    list.innerHTML = '';

    if (!sessionsCache.length) {
        list.innerHTML = '<div class="history-empty">No history yet</div>';
        return;
    }

    const query = (document.getElementById('historySearch')?.value || '').trim().toLowerCase();
    const filtered = query
        ? sessionsCache.filter(s => (s.title || '').toLowerCase().includes(query))
        : sessionsCache;

    if (!filtered.length) {
        list.innerHTML = '<div class="history-empty">No chats match your search</div>';
        return;
    }

    groupSessionsByDate(filtered).forEach(group => {
        if (!group.items.length) return;
        const label = document.createElement('div');
        label.className = 'history-group-label';
        label.textContent = group.label;
        list.appendChild(label);
        group.items.forEach(s => list.appendChild(buildHistoryItem(s)));
    });
}

function buildHistoryItem(s) {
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
    return item;
}

// Buckets sessions into ChatGPT/Gemini-style relative-date groups based on
// created_at. Sessions with no/invalid created_at fall into "Older".
function groupSessionsByDate(sessions) {
    const startOfDay = d => new Date(d.getFullYear(), d.getMonth(), d.getDate());
    const today = startOfDay(new Date());
    const yesterday = new Date(today); yesterday.setDate(today.getDate() - 1);
    const weekAgo = new Date(today); weekAgo.setDate(today.getDate() - 7);
    const monthAgo = new Date(today); monthAgo.setDate(today.getDate() - 30);

    const buckets = { today: [], yesterday: [], week: [], month: [], older: [] };
    sessions.forEach(s => {
        const created = s.created_at ? new Date(s.created_at) : null;
        if (!created || isNaN(created.getTime())) { buckets.older.push(s); return; }
        const day = startOfDay(created);
        if (day.getTime() === today.getTime()) buckets.today.push(s);
        else if (day.getTime() === yesterday.getTime()) buckets.yesterday.push(s);
        else if (day > weekAgo) buckets.week.push(s);
        else if (day > monthAgo) buckets.month.push(s);
        else buckets.older.push(s);
    });

    return [
        { label: 'Today', items: buckets.today },
        { label: 'Yesterday', items: buckets.yesterday },
        { label: 'Previous 7 days', items: buckets.week },
        { label: 'Previous 30 days', items: buckets.month },
        { label: 'Older', items: buckets.older },
    ];
}

async function renameSession(id, currentTitle) {
    const newTitle = prompt('Rename chat:', currentTitle);
    if (!newTitle || !newTitle.trim() || newTitle.trim() === currentTitle) return;
    try {
        const res = await authedFetch(`/api/sessions/${id}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ title: newTitle.trim() }),
        });
        if (!res.ok) throw new Error('Rename failed');
        if (!currentUser) {
            saveGuestSessions(getGuestSessions().map(s =>
                s.id === id ? { ...s, title: newTitle.trim() } : s
            ));
        }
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
        const res = await authedFetch(`/api/sessions/${id}`, { method: 'DELETE' });
        if (!res.ok) throw new Error('Delete failed');
        if (!currentUser) {
            saveGuestSessions(getGuestSessions().filter(s => s.id !== id));
        }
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
    persistedFile = null;
    fileUploaded = false;
    sessionDocs = [];
    document.getElementById('messages').innerHTML = '';
    show('welcomeScreen');
    hide('chatScreen');
    setNavActive('navNewChat');
    clearFile();
    renderHistory();
    if (isMobileViewport()) closeSidebarMobile();
}

async function loadSession(id) {
    try {
        const res = await authedFetch(`/api/sessions/${id}`);
        if (!res.ok) throw new Error('Failed to load session');
        const data = await res.json();

        activeSessionId = id;
        persistedFile = null;
        fileUploaded = false;

        document.getElementById('messages').innerHTML = '';
        (data.messages || []).forEach(m =>
            appendBubble(m.content, m.role === 'user' ? 'user' : 'ai')
        );

        // Show doc pill for every document attached to this session
        const docs = data.documents || [];
        sessionDocs = docs.map(d => d.filename);
        if (docs.length) {
            persistedFile = { name: docs[docs.length - 1].filename };
            fileUploaded = true;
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
        if (isMobileViewport()) closeSidebarMobile();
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
    const f = fi.files[0];
    if (!f) return;
    document.getElementById('filePillName').textContent = f.name;
    document.getElementById('filePill').classList.add('show');
    // New file selected — mark as not yet uploaded
    fileUploaded = false;
    setFilePillState('staged');
}

// Drives the three visible states of the "staged" file pill so it's never
// ambiguous whether a file has actually reached the server yet:
//   staged    — picked locally, upload happens when you hit Send
//   uploading — request in flight (shown briefly while /api/upload runs)
//   uploaded  — confirmed attached to the session
function setFilePillState(state) {
    const pill = document.getElementById('filePill');
    const icon = document.getElementById('filePillIcon');
    const remove = document.getElementById('filePillRemove');
    pill.classList.remove('file-pill-staged', 'file-pill-uploading', 'file-pill-uploaded');
    pill.classList.add(`file-pill-${state}`);
    if (state === 'staged') {
        icon.textContent = '📎';
        remove.style.display = '';
    } else if (state === 'uploading') {
        icon.textContent = '';
        icon.innerHTML = '<span class="file-pill-spinner"></span>';
        remove.style.display = 'none';
    } else if (state === 'uploaded') {
        icon.textContent = '✓';
        remove.style.display = '';
    }
}

function clearFile() {
    document.getElementById('fileInput').value = '';
    document.getElementById('filePill').classList.remove('show');
    document.getElementById('filePillName').textContent = '';
}

// ── Send ────────────────────────────────────────────────────────────────────
async function sendMessage() {
    const input = document.getElementById('msgInput');
    const fi = document.getElementById('fileInput');
    const text = input.value.trim();
    const file = fi.files[0];

    if (!text && !file) return;

    // Switch to chat view
    hide('welcomeScreen');
    show('chatScreen');
    setNavActive(null);

    // 1. Ensure we have a server-side session
    if (!activeSessionId) {
        try {
            const title = (text || file?.name || 'New Chat').slice(0, 48);
            const res = await authedFetch('/api/sessions', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ title }),
            });
            if (!res.ok) throw new Error(await res.text());
            const session = await res.json();
            activeSessionId = session.id;
            document.getElementById('chatHeaderTitle').textContent = session.title;
            if (!currentUser) addGuestSession(session.id, session.title);
            await loadSessions(); // refresh sidebar
        } catch (err) {
            appendBubble('❌ Could not create session: ' + err.message, 'ai');
            return;
        }
    }

    // 2. Upload file to server if a new one is staged
    if (file) {
        setFilePillState('uploading');
        const formData = new FormData();
        formData.append('session_id', activeSessionId);
        formData.append('file', file);
        try {
            const res = await authedFetch('/api/upload', { method: 'POST', body: formData });
            if (!res.ok) {
                const d = await res.json().catch(() => ({}));
                throw new Error(d.error || res.statusText);
            }
            persistedFile = { name: file.name };
            fileUploaded = true;
            sessionDocs.push(file.name);
            setFilePillState('uploaded');
            updateDocPill();
        } catch (err) {
            setFilePillState('staged');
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
    const res = await authedFetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: sessionId, message }),
    });

    if (!res.ok || !res.body) {
        // A plain JSON error — happens when nothing has streamed yet
        // (validation failure, or all backend retries exhausted).
        let msg = res.statusText || 'Request failed';
        try { const d = await res.json(); msg = d.error || msg; } catch { }
        throw new Error(msg);
    }

    const reader = res.body.getReader();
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
    const msgs = document.getElementById('messages');
    const row = document.createElement('div');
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
    const msgs = document.getElementById('messages');
    const row = document.createElement('div');
    row.className = 'msg-row ai';
    row.innerHTML = `
        <div class="msg-avatar">✦</div>
        <div class="bubble"></div>`;
    msgs.appendChild(row);
    return row.querySelector('.bubble');
}

let typingCounter = 0;
function appendTyping() {
    const id = 'typing-' + (++typingCounter);
    const msgs = document.getElementById('messages');
    const row = document.createElement('div');
    row.className = 'msg-row ai';
    row.id = id;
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
    const msgs = document.getElementById('messages');
    msgs.scrollTop = msgs.scrollHeight;
}

function show(id) { document.getElementById(id).classList.remove('hidden'); }
function hide(id) { document.getElementById(id).classList.add('hidden'); }

function setNavActive(activeId) {
    document.getElementById('navNewChat').classList.toggle('active', activeId === 'navNewChat');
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
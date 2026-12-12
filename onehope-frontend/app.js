// ── BACKEND CONFIG ────────────────────────────────────────────────────────────
// Local development:  http://localhost:8000
// Production:        https://your-app.onrender.com   ← update this when deployed
const BACKEND_URL = 'https://onehope-resource-center.onrender.com';

// ── GOOGLE SIGN-IN CONFIG ─────────────────────────────────────────────────────
// Set to your Google OAuth 2.0 Client ID (same value as in index.html meta tag).
// Leave as empty string '' to disable auth (useful for local dev / no auth setup).
const GOOGLE_CLIENT_ID = '946060102540-1ch6c5ipb4l6uv25efo67jtuej74nppi.apps.googleusercontent.com';

// ── STATE ────────────────────────────────────────────────────────────────────
let conversationHistory = [];
let currentChatId = null;        // local: 'chat_<time>'; server: the conversation's id
let currentChatTitle = null;
let isLoading = false;
let _pendingMessages = [];
let _googleIdToken = null;       // stored after sign-in
let _signInReady = false;        // Google button initialised
let _retryAfterSignIn = null;    // question to resend once signed in again

// When the server keeps chat history (newer backends), the sidebar comes from
// the server and follows you between devices. Otherwise it lives in this
// browser's localStorage, as before.
let serverHistory = false;
let serverSessions = [];
let _currentEmail = '';

// Chat sessions persisted in localStorage — capped at MAX_STORED_CHATS
const MAX_STORED_CHATS = 20;
let chatSessions = _loadSessions();

const AUTH_ENABLED = Boolean(GOOGLE_CLIENT_ID && GOOGLE_CLIENT_ID !== 'YOUR_GOOGLE_CLIENT_ID');

// ── LOCALSTORAGE HELPERS ─────────────────────────────────────────────────────

function _loadSessions() {
  try {
    return JSON.parse(localStorage.getItem('onehope_chats') || '[]');
  } catch {
    return [];
  }
}

function saveSessions() {
  // Cap stored chats at MAX_STORED_CHATS to prevent localStorage overflow
  if (chatSessions.length > MAX_STORED_CHATS) {
    chatSessions = chatSessions.slice(-MAX_STORED_CHATS);
  }
  try {
    localStorage.setItem('onehope_chats', JSON.stringify(chatSessions));
  } catch (e) {
    // Storage full — trim aggressively and retry
    chatSessions = chatSessions.slice(-5);
    try {
      localStorage.setItem('onehope_chats', JSON.stringify(chatSessions));
    } catch {
      console.warn('localStorage full even after trimming — chat history will not persist.');
    }
  }
  renderSidebar();
}


// ── GOOGLE SIGN-IN ────────────────────────────────────────────────────────────

function initAuth() {
  // If no Client ID configured, skip auth entirely
  if (!AUTH_ENABLED) {
    console.log('Auth disabled (no GOOGLE_CLIENT_ID configured).');
    showApp();
    return;
  }

  // Check if we have a cached token that's still valid
  const cached = _loadCachedAuth();
  if (cached) {
    _googleIdToken = cached.token;
    _setSignedInUser(cached.name, cached.picture, cached.email);
    showApp();
    return;
  }

  document.getElementById('mainApp').style.display = 'none';
  showSignIn();
}

// Shows the sign-in card — at start-up, or over the app when a session expires.
function showSignIn(message) {
  const overlay = document.getElementById('authOverlay');
  overlay.style.display = 'flex';
  const err = document.getElementById('authError');
  if (message) {
    err.textContent = message;
    err.style.display = 'block';
  } else {
    err.style.display = 'none';
  }
  if (typeof google === 'undefined' || !google.accounts) {
    // The Google script loads asynchronously; try again shortly.
    setTimeout(() => showSignIn(message), 300);
    return;
  }
  if (!_signInReady) {
    google.accounts.id.initialize({
      client_id: GOOGLE_CLIENT_ID,
      callback: handleGoogleSignIn,
      auto_select: true,          // returning users are signed straight back in
    });
    _signInReady = true;
  }
  google.accounts.id.renderButton(
    document.getElementById('googleSignInBtn'),
    { theme: 'outline', size: 'large', width: 280, text: 'signin_with' }
  );
  google.accounts.id.prompt();
}

function handleGoogleSignIn(response) {
  const token = response.credential;

  // Decode JWT payload (base64) — client-side only for display purposes.
  // Real verification happens on the backend.
  try {
    const payload = JSON.parse(atob(token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')));
    const { name, picture, email, exp } = payload;

    // Check expiry client-side
    if (Date.now() / 1000 > exp) {
      showAuthError('Sign-in token expired. Please try again.');
      return;
    }

    const wasSignedIn = document.getElementById('mainApp').style.display !== 'none';
    _googleIdToken = token;
    _cacheAuth({ token, name, picture, email, exp });
    _setSignedInUser(name, picture, email);

    document.getElementById('authOverlay').style.display = 'none';
    if (!wasSignedIn) showApp();

    // A question that failed because the session had expired is sent again.
    if (_retryAfterSignIn) {
      const text = _retryAfterSignIn;
      _retryAfterSignIn = null;
      sendMessage(text);
    }
  } catch (e) {
    showAuthError('Sign-in failed. Please try again.');
  }
}

function showAuthError(msg) {
  const el = document.getElementById('authError');
  el.textContent = msg;
  el.style.display = 'block';
}

function _setSignedInUser(name, picture, email) {
  _currentEmail = (email || '').toLowerCase();
  document.getElementById('signedInUser').style.display = 'flex';
  document.getElementById('userNameLabel').textContent = name || email || '';
  const avatar = document.getElementById('userAvatar');
  if (picture) {
    avatar.src = picture;
    avatar.style.display = '';
  } else {
    avatar.style.display = 'none';
  }
}

function signOut() {
  _googleIdToken = null;
  localStorage.removeItem('onehope_auth');

  if (AUTH_ENABLED && typeof google !== 'undefined') {
    google.accounts.id.disableAutoSelect();
  }
  // Reload to show sign-in screen
  location.reload();
}

function _cacheAuth(data) {
  try {
    localStorage.setItem('onehope_auth', JSON.stringify(data));
  } catch { /* ignore */ }
}

function _loadCachedAuth() {
  try {
    const raw = localStorage.getItem('onehope_auth');
    if (!raw) return null;
    const data = JSON.parse(raw);
    // Reject if within 5 minutes of expiry
    if (!data.exp || Date.now() / 1000 > data.exp - 300) {
      localStorage.removeItem('onehope_auth');
      return null;
    }
    return data;
  } catch {
    return null;
  }
}

// Resolves once we know whether the server keeps history (or gives up).
let _profileReady = Promise.resolve();

function showApp() {
  document.getElementById('mainApp').style.display = '';
  renderSidebar();
  _profileReady = _loadProfile();
}

// A browser-only conversation (local history) has an id like "chat_1765…";
// the server only knows its own ids.
function _isServerId(id) {
  return Boolean(id) && !String(id).startsWith('chat_');
}

// Asks the server who we are: administrators see the sync button, and newer
// servers keep chat history so it follows you between devices.
async function _loadProfile() {
  const btn = document.getElementById('reindexBtn');
  if (btn) btn.style.display = 'none';
  try {
    const res = await fetch(`${BACKEND_URL}/me`, { headers: _authHeaders() });
    if (!res.ok) return;
    const me = await res.json();
    if (btn && me.is_admin) btn.style.display = '';
    if (me.email) _currentEmail = me.email;
    if (me.history_on_server) {
      serverHistory = true;
      // A conversation started before we knew continues as a new saved one
      // (with what's on screen as its history) instead of a browser-only id.
      if (currentChatId && !_isServerId(currentChatId)) currentChatId = null;
      await _importLocalChats();
      await refreshServerSidebar();
    }
  } catch { /* backend offline — keep the local behaviour */ }
}

// ── AUTH HEADER HELPER ────────────────────────────────────────────────────────

function _authHeaders() {
  const headers = { 'Content-Type': 'application/json' };
  if (_googleIdToken) headers['Authorization'] = `Bearer ${_googleIdToken}`;
  return headers;
}


// ── SERVER-SIDE HISTORY ───────────────────────────────────────────────────────

// Copies chats saved in this browser to the server, once per account, so
// nothing disappears when history moves to the server. The local copy is kept.
let _importing = null;
function _importLocalChats() {
  if (!_importing) _importing = _doImportLocalChats().finally(() => { _importing = null; });
  return _importing;
}

async function _doImportLocalChats() {
  const key = `onehope_chats_imported:${_currentEmail || 'me'}`;
  if (localStorage.getItem(key) || chatSessions.length === 0) return;
  const chats = chatSessions.slice(-MAX_STORED_CHATS).map(s => ({
    title: String(s.title || '').slice(0, 200),
    messages: (s.messages || []).slice(0, 60).map(m => ({
      role: m.role === 'user' ? 'user' : 'assistant',
      content: String(m.content || '').slice(0, 20000),
      sources: (m.sources || []).slice(0, 20),
    })),
  }));
  try {
    const res = await fetch(`${BACKEND_URL}/conversations/import`, {
      method: 'POST', headers: _authHeaders(), body: JSON.stringify({ chats }),
    });
    if (res.ok) localStorage.setItem(key, new Date().toISOString());
  } catch { /* try again next time */ }
}

async function refreshServerSidebar() {
  try {
    const res = await fetch(`${BACKEND_URL}/conversations`, { headers: _authHeaders() });
    if (!res.ok) return;
    const data = await res.json();
    serverSessions = data.conversations || [];
    renderSidebar();
  } catch { /* keep what we have */ }
}


// ── RE-INDEX BUTTON ───────────────────────────────────────────────────────────

async function triggerReindex() {
  const btn = document.getElementById('reindexBtn');
  const label = document.getElementById('reindexLabel');

  btn.disabled = true;
  label.textContent = 'Refreshing…';

  try {
    const res = await fetch(`${BACKEND_URL}/reindex`, {
      method: 'POST',
      headers: _authHeaders(),
    });
    const data = await res.json().catch(() => ({}));

    if (!res.ok) {
      label.textContent = res.status === 403 ? 'Admins only' : 'Sync failed';
      if (data.detail) console.warn('Sync:', data.detail);
    } else if (data.status === 'already_running') {
      label.textContent = 'Already running…';
    } else {
      label.textContent = 'Syncing…';
      // Poll index-status until done
      _pollReindexStatus();
    }
  } catch {
    label.textContent = 'Failed — server offline?';
  }

  setTimeout(() => {
    btn.disabled = false;
    label.textContent = 'Sync from Drive';
  }, 5000);
}

function _pollReindexStatus() {
  const interval = setInterval(async () => {
    try {
      const res = await fetch(`${BACKEND_URL}/index-status`, { headers: _authHeaders() });
      if (!res.ok) { clearInterval(interval); return; }
      const data = await res.json();
      if (!data.in_progress) {
        clearInterval(interval);
        const label = document.getElementById('statusLabel');
        if (label) label.textContent = `${data.total_docs} docs`;
        console.log('✅ Drive sync complete.');
      }
    } catch {
      clearInterval(interval);
    }
  }, 3000);
}


// ── WELCOME SCREEN HTML (reused by newChat) ───────────────────────────────────
const WELCOME_HTML = `
  <div class="welcome-screen" id="welcomeScreen">
    <div class="welcome-icon"><img src="onehope-logo.png" alt=""></div>
    <h2>Welcome to <em>OneHope</em> Resources</h2>
    <p>I know every resource in the OneHope library — manuals, VDS documents, training materials, movies, brochures and more. Ask me anything and I'll find it for you.</p>
    <div class="suggestion-grid">
      <button class="suggestion-card" onclick="sendSuggestion(this)">
        <span class="s-icon">🌱</span>
        <span class="s-text">I'm a new volunteer — walk me through OneHope's main programmes</span>
      </button>
      <button class="suggestion-card" onclick="sendSuggestion(this)">
        <span class="s-icon">🎬</span>
        <span class="s-text">What movies does OneHope have available?</span>
      </button>
      <button class="suggestion-card" onclick="sendSuggestion(this)">
        <span class="s-icon">📣</span>
        <span class="s-text">Get me vision casting materials for Pastors</span>
      </button>
      <button class="suggestion-card" onclick="sendSuggestion(this)">
        <span class="s-icon">🌍</span>
        <span class="s-text">What resources do we have in Luganda?</span>
      </button>
    </div>
  </div>
`;

// ── SIDEBAR ──────────────────────────────────────────────────────────────────
function toggleSidebar() {
  document.getElementById('sidebar').classList.toggle('open');
  document.getElementById('sidebarOverlay').classList.toggle('show');
}

function closeSidebarMobile() {
  if (window.innerWidth <= 768) {
    document.getElementById('sidebar').classList.remove('open');
    document.getElementById('sidebarOverlay').classList.remove('show');
  }
}

function renderSidebar() {
  const container = document.getElementById('sidebarChats');
  // Server list is newest first; the local list is oldest first.
  const sessions = serverHistory ? serverSessions : [...chatSessions].reverse();
  if (sessions.length === 0) {
    container.innerHTML = '<div class="no-history">No conversations yet</div>';
    return;
  }
  container.innerHTML = '';
  sessions.forEach(session => {
    const item = document.createElement('div');
    item.className = 'chat-item' + (session.id === currentChatId ? ' active' : '');
    item.dataset.id = session.id;
    item.innerHTML = `
      <svg viewBox="0 0 24 24"><path d="M20 2H4c-1.1 0-2 .9-2 2v18l4-4h14c1.1 0 2-.9 2-2V4c0-1.1-.9-2-2-2z"/></svg>
      <span class="chat-item-text">${escapeHtml(session.title)}</span>
      <button class="chat-item-delete" title="Delete">
        <svg viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>
      </button>
    `;
    item.querySelector('.chat-item-delete').addEventListener('click', (e) => deleteChat(e, session.id));
    item.addEventListener('click', (e) => {
      if (e.target.closest('.chat-item-delete')) return;
      loadChat(session.id);
    });
    container.appendChild(item);
  });
}

async function deleteChat(e, id) {
  e.stopPropagation();
  if (serverHistory) {
    try {
      await fetch(`${BACKEND_URL}/conversations/${encodeURIComponent(id)}`, {
        method: 'DELETE', headers: _authHeaders(),
      });
    } catch { /* ignore — the list refresh shows the truth */ }
    serverSessions = serverSessions.filter(s => s.id !== id);
    if (currentChatId === id) newChat();
    else renderSidebar();
    refreshServerSidebar();
    return;
  }
  chatSessions = chatSessions.filter(s => s.id !== id);
  saveSessions();
  if (currentChatId === id) newChat();
  else renderSidebar();
}

// ── LOAD A PAST CHAT ──────────────────────────────────────────────────────────

async function loadChat(id) {
  if (serverHistory) {
    let conv;
    try {
      const res = await fetch(`${BACKEND_URL}/conversations/${encodeURIComponent(id)}`, { headers: _authHeaders() });
      if (!res.ok) { refreshServerSidebar(); return; }
      conv = await res.json();
    } catch { return; }
    currentChatId = conv.id;
    currentChatTitle = conv.title;
    conversationHistory = [];          // the server keeps the history
    _pendingMessages = [];
    _showMessages(conv.title, conv.messages.map(m => ({
      role: m.role === 'user' ? 'user' : 'ai', content: m.content,
      sources: m.sources || [], messageId: m.role === 'assistant' ? m.id : null, rating: m.rating,
    })));
    return;
  }

  const session = chatSessions.find(s => s.id === id);
  if (!session) return;
  currentChatId = id;
  currentChatTitle = session.title;
  conversationHistory = [...(session.history || [])];
  _pendingMessages = [...(session.messages || [])];
  _showMessages(session.title, session.messages || []);
}

function _showMessages(title, messages) {
  document.getElementById('topbarTitle').textContent = title;
  const messagesEl = document.getElementById('messages');
  messagesEl.innerHTML = '';
  messages.forEach(msg => {
    if (msg.role === 'user') appendUserBubble(msg.content);
    else appendAiBubble(msg.content, msg.sources || [], [], false, msg.messageId, msg.rating);
  });
  renderSidebar();
  scrollToBottom();
  closeSidebarMobile();
}

// ── NEW CHAT ──────────────────────────────────────────────────────────────────

function newChat() {
  saveCurrentChat();
  currentChatId = null;
  currentChatTitle = null;
  conversationHistory = [];
  _pendingMessages = [];

  document.getElementById('topbarTitle').textContent = 'OneHope Resource Centre';
  document.getElementById('messages').innerHTML = WELCOME_HTML;

  renderSidebar();
  closeSidebarMobile();

  const input = document.getElementById('userInput');
  if (input) input.focus();
}

// ── SAVE CURRENT CHAT (local history only — the server saves its own) ────────

function saveCurrentChat() {
  if (serverHistory) return;
  if (!currentChatId || _pendingMessages.length === 0) return;
  const existing = chatSessions.find(s => s.id === currentChatId);
  if (existing) {
    existing.history = [...conversationHistory];
    existing.messages = [..._pendingMessages];
    existing.title = currentChatTitle;
  } else {
    chatSessions.push({
      id: currentChatId,
      title: currentChatTitle,
      history: [...conversationHistory],
      messages: [..._pendingMessages],
    });
  }
  saveSessions();
}

// ── DOM HELPERS ───────────────────────────────────────────────────────────────

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// Only allow real web links in source buttons (blocks javascript: URLs etc.)
function safeUrl(url) {
  try {
    const u = new URL(url);
    return (u.protocol === 'https:' || u.protocol === 'http:') ? u.href : '#';
  } catch {
    return '#';
  }
}

// Model output is escaped FIRST, then a small markdown subset is applied,
// so any HTML in an answer is shown as text instead of being executed.
function _inlineMarkdown(line) {
  return line
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[^*])\*(?!\s)([^*]+?)\*(?!\*)/g, '$1<em>$2</em>');
}

function formatText(text) {
  if (!text) return '';
  const lines = escapeHtml(text).split('\n');
  let html = '';
  let listType = null;

  const closeList = () => { if (listType) { html += `</${listType}>`; listType = null; } };

  for (const raw of lines) {
    const line = raw.trim();
    const bullet = line.match(/^[-•*]\s+(.*)$/);
    const numbered = line.match(/^\d+[.)]\s+(.*)$/);
    if (bullet || numbered) {
      const type = bullet ? 'ul' : 'ol';
      if (listType !== type) { closeList(); html += `<${type}>`; listType = type; }
      html += `<li>${_inlineMarkdown((bullet || numbered)[1])}</li>`;
    } else {
      closeList();
      if (line) html += `<p>${_inlineMarkdown(line)}</p>`;
    }
  }
  closeList();
  return html;
}

function scrollToBottom() {
  const wrap = document.getElementById('messagesWrap');
  if (wrap) wrap.scrollTop = wrap.scrollHeight;
}

function hideWelcome() {
  const ws = document.getElementById('welcomeScreen');
  if (ws) ws.style.display = 'none';
}

// ── APPEND BUBBLES ────────────────────────────────────────────────────────────

function appendUserBubble(text) {
  const el = document.createElement('div');
  el.className = 'msg-group';
  el.innerHTML = `<div class="msg-user"><div class="msg-user-bubble">${escapeHtml(text)}</div></div>`;
  document.getElementById('messages').appendChild(el);
  scrollToBottom();
  return el;
}

const THUMB_UP = '<svg viewBox="0 0 24 24"><path d="M2 21h4V9H2v12zm20-11c0-1.1-.9-2-2-2h-6.31l.95-4.57.03-.32c0-.41-.17-.79-.44-1.06L13.17 1 6.59 7.59C6.22 7.95 6 8.45 6 9v10c0 1.1.9 2 2 2h9c.83 0 1.54-.5 1.84-1.22l3.02-7.05c.09-.23.14-.47.14-.73v-2z"/></svg>';
const THUMB_DOWN = '<svg viewBox="0 0 24 24"><path d="M15 3H6c-.83 0-1.54.5-1.84 1.22l-3.02 7.05c-.09.23-.14.47-.14.73v2c0 1.1.9 2 2 2h6.31l-.95 4.57-.03.32c0 .41.17.79.44 1.06L9.83 23l6.59-6.59c.36-.36.58-.86.58-1.41V5c0-1.1-.9-2-2-2zm4 0v12h4V3h-4z"/></svg>';

function _aiBubbleInner(text, sources, suggestions, needsClarification, messageId, rating) {
  let sourcesHTML = '';
  if (!needsClarification && sources && sources.length > 0) {
    sourcesHTML = '<div class="source-pills">';
    sources.forEach(src => {
      const where = src.location ? `<span class="source-loc">· ${escapeHtml(src.location)}</span>` : '';
      sourcesHTML += `<a href="${escapeHtml(safeUrl(src.drive_url))}" target="_blank" rel="noopener noreferrer" class="source-pill" title="${escapeHtml(src.file_name)}${src.location ? ' — ' + escapeHtml(src.location) : ''}">
        <svg viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8l-6-6zm4 18H6V4h7v5h5v11z"/></svg>
        <span class="source-name">${escapeHtml(src.file_name)}</span>${where}
      </a>`;
    });
    sourcesHTML += '</div>';
  }

  let pillsHTML = '';
  if (suggestions && suggestions.length > 0) {
    const pillClass = needsClarification ? 'ai-clarification-pill' : 'ai-suggestion-pill';
    pillsHTML = '<div class="ai-suggestions">';
    suggestions.forEach(s => {
      pillsHTML += `<button class="${pillClass}" onclick="sendSuggestionText(this)">${escapeHtml(s)}</button>`;
    });
    pillsHTML += '</div>';
  }

  let feedbackHTML = '';
  if (messageId && !needsClarification) {
    const id = Number(messageId);
    feedbackHTML = `<div class="feedback" data-id="${id}">
      <button class="fb-btn${rating === 1 ? ' active' : ''}" title="Helpful" aria-label="Helpful" onclick="sendFeedback(this, 1)">${THUMB_UP}</button>
      <button class="fb-btn${rating === -1 ? ' active' : ''}" title="Not helpful" aria-label="Not helpful" onclick="sendFeedback(this, -1)">${THUMB_DOWN}</button>
    </div>`;
  }

  return `
    <div class="msg-ai">
      <div class="ai-avatar"><img src="onehope-logo.png" alt=""></div>
      <div class="msg-ai-content">
        <div class="ai-label">OneHope Assistant</div>
        <div class="msg-ai-bubble">${formatText(text)}${sourcesHTML}${pillsHTML}</div>
        ${feedbackHTML}
      </div>
    </div>
  `;
}

function appendAiBubble(text, sources, suggestions, needsClarification, messageId, rating) {
  const el = document.createElement('div');
  el.className = 'msg-group';
  el.innerHTML = _aiBubbleInner(text, sources, suggestions, needsClarification, messageId, rating);
  document.getElementById('messages').appendChild(el);
  scrollToBottom();
  return el;
}

function appendErrorBubble(message) {
  const el = document.createElement('div');
  el.className = 'msg-group';
  el.innerHTML = `
    <div class="msg-ai">
      <div class="ai-avatar"><img src="onehope-logo.png" alt=""></div>
      <div class="msg-ai-content">
        <div class="ai-label">OneHope Assistant</div>
        <div class="error-bubble">
          <svg viewBox="0 0 24 24"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-2h2v2zm0-4h-2V7h2v6z"/></svg>
          <span>${escapeHtml(message)}</span>
        </div>
      </div>
    </div>
  `;
  document.getElementById('messages').appendChild(el);
  scrollToBottom();
}

function addTypingIndicator() {
  const el = document.createElement('div');
  el.className = 'typing-indicator';
  el.id = 'typingIndicator';
  el.innerHTML = `
    <div class="ai-avatar"><img src="onehope-logo.png" alt=""></div>
    <div class="typing-bubble"><span></span><span></span><span></span></div>
  `;
  document.getElementById('messages').appendChild(el);
  scrollToBottom();
}

function removeTypingIndicator() {
  const el = document.getElementById('typingIndicator');
  if (el) el.remove();
}

// ── FEEDBACK ──────────────────────────────────────────────────────────────────

async function sendFeedback(btn, rating) {
  const box = btn.closest('.feedback');
  if (!box) return;
  try {
    const res = await fetch(`${BACKEND_URL}/messages/${Number(box.dataset.id)}/feedback`, {
      method: 'POST', headers: _authHeaders(), body: JSON.stringify({ rating }),
    });
    if (!res.ok) return;
    box.querySelectorAll('.fb-btn').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
  } catch { /* offline — nothing recorded */ }
}

// ── SUGGESTIONS ───────────────────────────────────────────────────────────────

function sendSuggestion(btn) {
  const text = btn.querySelector('.s-text');
  if (!text) return;
  document.getElementById('userInput').value = text.textContent.trim();
  sendMessage();
}

function sendSuggestionText(btn) {
  document.getElementById('userInput').value = btn.textContent.trim();
  sendMessage();
}

// ── STREAMING ─────────────────────────────────────────────────────────────────
// POST /chat/stream sends Server-Sent Events: "meta" (the sources), "delta"
// (a piece of the answer), then "done" (the final answer, suggestions and ids)
// or "error". Returns:
//   { streamed: true }               the stream ran (the handlers saw the result)
//   { fallback: true }               this server has no streaming — use /chat
//   { response, data }               an ordinary error response (401, 429, …)

async function _streamChat(body, handlers) {
  let res;
  try {
    res = await fetch(`${BACKEND_URL}/chat/stream`, {
      method: 'POST', headers: _authHeaders(), body: JSON.stringify(body),
    });
  } catch {
    return { fallback: true };
  }
  if (res.status === 404 || res.status === 405) {
    // Only an older server WITHOUT this endpoint means "use /chat instead";
    // FastAPI then says exactly "Not Found" / "Method Not Allowed". Any other
    // 404 is a real answer from this endpoint and is shown as an error.
    const data = await res.json().catch(() => ({}));
    if (data.detail === 'Not Found' || data.detail === 'Method Not Allowed') return { fallback: true };
    return { response: res, data };
  }
  const type = res.headers.get('content-type') || '';
  if (!res.ok || !type.includes('text/event-stream') || !res.body) {
    const data = await res.json().catch(() => ({}));
    return { response: res, data };
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let finished = false;
  const dispatch = (block) => {
    let name = 'message';
    const dataLines = [];
    block.split('\n').forEach(line => {
      if (line.startsWith('event:')) name = line.slice(6).trim();
      else if (line.startsWith('data:')) dataLines.push(line.slice(5).trimStart());
    });
    if (!dataLines.length) return;
    let data;
    try { data = JSON.parse(dataLines.join('\n')); } catch { return; }
    if (name === 'done' || name === 'error') finished = true;
    if (handlers[name]) handlers[name](data);
  };
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n');
      let idx;
      while ((idx = buffer.indexOf('\n\n')) !== -1) {
        dispatch(buffer.slice(0, idx));
        buffer = buffer.slice(idx + 2);
      }
    }
    if (buffer.trim()) dispatch(buffer);
  } catch { /* connection dropped — reported below */ }
  if (!finished && handlers.error) handlers.error({ detail: 'The answer was cut short. Please try again.' });
  return { streamed: true };
}

// While an answer is still arriving, "**bold" may not have its closing "**"
// yet; close it for display so raw asterisks don't flash on screen.
function _closeOpenBold(text) {
  return ((text.match(/\*\*/g) || []).length % 2) ? text + '**' : text;
}

// ── MAIN SEND ─────────────────────────────────────────────────────────────────

// retryText: resend a question already shown (after signing in again).
async function sendMessage(retryText) {
  if (isLoading) return;
  const input = document.getElementById('userInput');
  const sendBtn = document.getElementById('sendBtn');
  const isRetry = typeof retryText === 'string';
  const userText = (isRetry ? retryText : input.value).trim();
  if (!userText) return;

  // Don't send the first question before we know whether the server keeps
  // history — otherwise it gets a browser-only id (waits at most 4 seconds).
  isLoading = true;
  await Promise.race([_profileReady, new Promise(r => setTimeout(r, 4000))]);
  isLoading = false;

  if (!currentChatTitle) {
    currentChatTitle = userText.substring(0, 40) + (userText.length > 40 ? '…' : '');
    document.getElementById('topbarTitle').textContent = currentChatTitle;
  }
  if (!currentChatId && !serverHistory) {
    currentChatId = 'chat_' + Date.now();
    _pendingMessages = [];
  }

  hideWelcome();
  if (!isRetry) {
    input.value = '';
    input.style.height = 'auto';
    appendUserBubble(userText);
    _pendingMessages.push({ role: 'user', content: userText });
  }
  sendBtn.disabled = true;
  isLoading = true;
  addTypingIndicator();

  const body = { message: userText, conversation_history: conversationHistory };
  if (serverHistory) body.conversation_id = _isServerId(currentChatId) ? currentChatId : 'new';

  let liveEl = null;     // the answer bubble while it streams in
  let liveText = '';
  let meta = { sources: [] };

  try {
    const result = await _streamChat(body, {
      meta: (data) => { meta = data; },
      delta: (data) => {
        if (!liveEl) {
          removeTypingIndicator();
          liveEl = appendAiBubble('', [], [], false);
          liveEl.querySelector('.msg-ai-bubble').classList.add('streaming');
        }
        liveText += data.text || '';
        liveEl.querySelector('.msg-ai-bubble').innerHTML = formatText(_closeOpenBold(liveText));
        scrollToBottom();
      },
      done: (data) => {
        removeTypingIndicator();
        _finishAnswer(userText, data, liveEl);
      },
      error: (data) => {
        removeTypingIndicator();
        if (liveEl) liveEl.querySelector('.msg-ai-bubble').classList.remove('streaming');
        appendErrorBubble(data.detail || 'An error occurred on the server.');
      },
    });

    if (result.fallback) {
      // Older server without streaming: one request, whole answer.
      const response = await fetch(`${BACKEND_URL}/chat`, {
        method: 'POST', headers: _authHeaders(), body: JSON.stringify(body),
      });
      const data = await response.json().catch(() => ({}));
      removeTypingIndicator();
      if (response.ok) _finishAnswer(userText, data, null);
      else _showErrorResponse(response, data, userText);
    } else if (result.response) {
      removeTypingIndicator();
      _showErrorResponse(result.response, result.data, userText);
    }
  } catch (err) {
    removeTypingIndicator();
    appendErrorBubble(`Could not reach the backend at ${BACKEND_URL}. Make sure the server is running.`);
  }

  sendBtn.disabled = false;
  isLoading = false;
  input.focus();
}

// Shows the finished answer (streamed or not) and records it.
function _finishAnswer(userText, data, liveEl) {
  const replyText = data.answer || "Sorry, I couldn't generate a response.";
  const sources = data.sources || [];
  const suggestions = data.suggestions || [];
  const needsClarification = data.needs_clarification || false;

  if (liveEl) {
    liveEl.innerHTML = _aiBubbleInner(replyText, sources, suggestions, needsClarification, data.message_id, null);
    scrollToBottom();
  } else {
    appendAiBubble(replyText, sources, suggestions, needsClarification, data.message_id, null);
  }

  // Keep the on-screen history either way, so the context carries on even if
  // the server ever has to start a fresh conversation.
  conversationHistory.push({ role: 'user', content: userText });
  conversationHistory.push({ role: 'model', content: replyText });
  if (conversationHistory.length > 20) conversationHistory = conversationHistory.slice(-20);

  if (serverHistory && data.conversation_id) {
    const isNew = currentChatId !== data.conversation_id;
    currentChatId = data.conversation_id;
    if (isNew) refreshServerSidebar();
    return;
  }

  _pendingMessages.push({ role: 'ai', content: replyText, sources });
  saveCurrentChat();
  renderSidebar();
}

function _showErrorResponse(response, data, userText) {
  if (response.status === 401 && AUTH_ENABLED) {
    // Session expired: sign in again, then the question is sent automatically.
    localStorage.removeItem('onehope_auth');
    _googleIdToken = null;
    _retryAfterSignIn = userText;
    appendErrorBubble('Your session has expired. Sign in again and your question will be sent automatically.');
    showSignIn('Your session expired. Please sign in again to continue.');
  } else if (response.status === 403) {
    appendErrorBubble(data.detail || 'Your account does not have access to the Resource Centre.');
  } else if (response.status === 429) {
    appendErrorBubble(data.detail || "You're sending messages too quickly. Please wait a moment.");
  } else {
    appendErrorBubble(data.detail || 'An error occurred on the server.');
  }
}

// ── TEXTAREA AUTO-RESIZE ──────────────────────────────────────────────────────

document.getElementById('userInput').addEventListener('input', function () {
  this.style.height = 'auto';
  this.style.height = Math.min(this.scrollHeight, 120) + 'px';
});

document.getElementById('userInput').addEventListener('keydown', function (e) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
});

// ── INIT ──────────────────────────────────────────────────────────────────────

// Backend health ping — update status pill
fetch(`${BACKEND_URL}/`)
  .then(r => r.json())
  .then(data => {
    const count = data.docs_indexed || data.chunks_indexed || 0;
    const label = document.getElementById('statusLabel');
    if (label) label.textContent = `${count} docs`;
    console.log(`✅ Backend connected. Documents indexed: ${count}`);
  })
  .catch(() => {
    const pill = document.getElementById('statusPill');
    if (pill) {
      pill.classList.add('offline');
      const label = document.getElementById('statusLabel');
      if (label) label.textContent = 'Offline';
    }
    console.warn('⚠️ Backend not reachable at', BACKEND_URL);
  });

// Kick off auth check
initAuth();

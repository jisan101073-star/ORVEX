
import { createClient } from 'https://esm.sh/@supabase/supabase-js@2';

const config = window.ORVEX_CONFIG || {};
const apiBase = (config.API_BASE_URL || '').replace(/\/$/, '');
const authReady = Boolean(config.SUPABASE_URL && config.SUPABASE_ANON_KEY);
const apiReady = Boolean(apiBase);

const supabase = authReady
  ? createClient(config.SUPABASE_URL, config.SUPABASE_ANON_KEY)
  : null;

const $ = (id) => document.getElementById(id);

let currentSession = null;
let isSignUp = false;
let bots = [];
let toastTimer;

function showToast(message) {
  const el = $('toast');
  el.textContent = message;
  el.classList.add('show');

  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2800);
}

function setAuthMessage(message, isError = true) {
  const el = $('auth-message');
  el.textContent = message;
  el.style.color = isError ? 'var(--amber)' : 'var(--green)';
}

function showAuth() {
  $('auth-view').classList.remove('hidden');
  $('app-view').classList.add('hidden');

  if (!authReady) {
    $('config-warning').classList.remove('hidden');
  } else {
    $('config-warning').classList.add('hidden');
  }
}

function showApp(user) {
  $('auth-view').classList.add('hidden');
  $('app-view').classList.remove('hidden');

  $('user-email').textContent = user.email || 'User';
  $('settings-email').textContent = user.email || '—';
  $('user-avatar').textContent = (user.email || 'U').slice(0, 1).toUpperCase();
}

async function apiFetch(path, options = {}) {
  if (!apiReady) {
    throw new Error('Backend API is not configured yet.');
  }

  if (!currentSession?.access_token) {
    throw new Error('Please sign in again.');
  }

  const headers = new Headers(options.headers || {});
  headers.set('Authorization', `Bearer ${currentSession.access_token}`);

  const response = await fetch(`${apiBase}${path}`, {
    ...options,
    headers
  });

  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    throw new Error(data.detail || `Request failed (${response.status})`);
  }

  return data;
}

async function refreshHealth() {
  const dot = $('api-dot');
  const pill = dot?.parentElement;

  if (!apiReady) {
    pill?.classList.remove('online');

    $('api-label').textContent = 'API not configured';
    $('stat-api').textContent = 'Setup';
    $('stat-api-note').textContent = 'Add API URL in config.js';
    $('settings-api').textContent = 'API URL not configured';
    $('settings-api-tag').textContent = 'Not set';

    return;
  }

  try {
    const res = await fetch(`${apiBase}/api/health`, {
      cache: 'no-store'
    });

    if (!res.ok) {
      throw new Error('API unavailable');
    }

    const data = await res.json();

    pill?.classList.add('online');

    $('api-label').textContent = 'API online';
    $('stat-api').textContent = 'Online';
    $('stat-api-note').textContent = data.runtime_connected
      ? 'Runtime connected'
      : 'Runtime not connected';

    $('settings-api').textContent = 'Backend responded successfully';
    $('settings-api-tag').textContent = 'Online';
  } catch {
    pill?.classList.remove('online');

    $('api-label').textContent = 'API offline';
    $('stat-api').textContent = 'Offline';
    $('stat-api-note').textContent = 'Check backend deployment';

    $('settings-api').textContent = 'Backend did not respond';
    $('settings-api-tag').textContent = 'Offline';
  }
}

function renderBots(targetId) {
  const container = $(targetId);
  if (!container) return;

  if (!bots.length) {
    container.innerHTML = `
      <div class="empty-state">
        No bots uploaded yet. Use “Upload a bot” to add your first project.
      </div>
    `;
    return;
  }

  container.innerHTML = bots.map((bot) => `
    <div class="bot-row">
      <div class="bot-avatar">◈</div>
      <div class="bot-info">
        <b>${escapeHtml(bot.name)}</b>
        <small>Added ${new Date(bot.created_at).toLocaleDateString()} · ZIP project</small>
      </div>
      <span class="status-tag">Uploaded</span>
      <div class="bot-actions">
        <button class="mini-button" disabled title="Runtime setup is pending">▶ Run</button>
        <button class="mini-button" data-delete="${escapeHtml(bot.id)}" title="Delete uploaded project">⌫</button>
      </div>
    </div>
  `).join('');

  container.querySelectorAll('[data-delete]').forEach((button) => {
    button.addEventListener('click', () => deleteBot(button.dataset.delete));
  });
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;'
  })[char]);
}

function updateStats() {
  $('stat-total').textContent = String(bots.length);
  $('stat-running').textContent = '0';
  $('stat-stopped').textContent = String(bots.length);
  $('nav-bot-count').textContent = String(bots.length);
}

async function loadBots() {
  if (!apiReady) {
    bots = [];

    const message = `
      <div class="empty-state">
        Backend API is not connected yet.
        Bot management will be available after backend deployment.
      </div>
    `;

    $('bots-list').innerHTML = message;
    $('bots-list-page').innerHTML = message;

    updateStats();
    return;
  }

  try {
    const data = await apiFetch('/api/bots');

    bots = data.bots || [];

    renderBots('bots-list');
    renderBots('bots-list-page');
    updateStats();
  } catch (error) {
    const message = `<div class="empty-state">${escapeHtml(error.message)}</div>`;

    $('bots-list').innerHTML = message;
    $('bots-list-page').innerHTML = message;
  }
}

async function deleteBot(id) {
  if (!confirm('Delete this uploaded bot project? This cannot be undone.')) {
    return;
  }

  try {
    await apiFetch(`/api/bots/${encodeURIComponent(id)}`, {
      method: 'DELETE'
    });

    showToast('Bot project deleted.');
    await loadBots();
  } catch (error) {
    showToast(error.message);
  }
}

function openUpload() {
  $('upload-modal').classList.remove('hidden');
  $('upload-message').textContent = '';
}

function closeUpload() {
  $('upload-modal').classList.add('hidden');
}

$('auth-mode').addEventListener('click', () => {
  isSignUp = !isSignUp;

  $('auth-submit').innerHTML = isSignUp
    ? 'Create account ↗'
    : 'Sign in ↗';

  $('auth-mode').textContent = isSignUp
    ? 'Already registered? Sign in'
    : 'Need an account? Create one';

  $('auth-password').setAttribute(
    'autocomplete',
    isSignUp ? 'new-password' : 'current-password'
  );

  setAuthMessage('');
});

$('auth-form').addEventListener('submit', async (event) => {
  event.preventDefault();

  // Supabase authentication does not require the Backend API.
  if (!authReady) {
    return setAuthMessage(
      'Supabase configuration is incomplete. Check frontend/config.js.'
    );
  }

  const email = $('auth-email').value.trim();
  const password = $('auth-password').value;

  $('auth-submit').disabled = true;

  setAuthMessage(
    isSignUp ? 'Creating your account…' : 'Signing in…',
    false
  );

  try {
    const result = isSignUp
      ? await supabase.auth.signUp({ email, password })
      : await supabase.auth.signInWithPassword({ email, password });

    if (result.error) {
      throw result.error;
    }

    if (isSignUp && !result.data.session) {
      setAuthMessage(
        'Account created. Check your email to confirm, then sign in.',
        false
      );
    } else {
      currentSession = result.data.session;

      showApp(result.data.user);

      await refreshHealth();
      await loadBots();
    }
  } catch (error) {
    setAuthMessage(error.message || 'Authentication failed.');
  } finally {
    $('auth-submit').disabled = false;
  }
});

$('sign-out').addEventListener('click', async () => {
  if (supabase) {
    await supabase.auth.signOut();
  }

  currentSession = null;
  showAuth();
});

$('open-upload').addEventListener('click', openUpload);
$('open-upload-2').addEventListener('click', openUpload);
$('close-upload').addEventListener('click', closeUpload);

$('upload-modal').addEventListener('click', (event) => {
  if (event.target === $('upload-modal')) {
    closeUpload();
  }
});

$('view-all-bots').addEventListener('click', () => switchView('bots'));

$('upload-form').addEventListener('submit', async (event) => {
  event.preventDefault();

  const name = $('bot-name').value.trim();
  const file = $('bot-zip').files[0];

  if (!file || !name) return;

  if (!file.name.toLowerCase().endsWith('.zip')) {
    return $('upload-message').textContent = 'Please select a ZIP file.';
  }

  if (file.size > 20 * 1024 * 1024) {
    return $('upload-message').textContent = 'File is larger than 20 MB.';
  }

  const form = new FormData();
  form.append('name', name);
  form.append('file', file);

  const button = $('upload-submit');

  button.disabled = true;
  button.textContent = 'Uploading…';

  $('upload-message').textContent = '';

  try {
    await apiFetch('/api/bots/upload', {
      method: 'POST',
      body: form
    });

    closeUpload();
    $('upload-form').reset();

    showToast('Bot ZIP uploaded and validated.');
    await loadBots();
  } catch (error) {
    $('upload-message').textContent = error.message;
  } finally {
    button.disabled = false;
    button.innerHTML = 'Upload project ↗';
  }
});

function switchView(view) {
  document.querySelectorAll('.content-view').forEach((element) => {
    element.classList.add('hidden');
  });

  $(`view-${view}`)?.classList.remove('hidden');

  document.querySelectorAll('.nav-item[data-view]').forEach((element) => {
    element.classList.toggle('active', element.dataset.view === view);
  });

  $('breadcrumb-current').textContent =
    view.charAt(0).toUpperCase() + view.slice(1);

  $('sidebar').classList.remove('open');
}

document.querySelectorAll('.nav-item[data-view]').forEach((button) => {
  button.addEventListener('click', () => switchView(button.dataset.view));
});

$('mobile-menu').addEventListener('click', () => {
  $('sidebar').classList.toggle('open');
});

$('theme-toggle').addEventListener('click', () => {
  const next = document.documentElement.dataset.theme === 'light'
    ? 'dark'
    : 'light';

  document.documentElement.dataset.theme = next;
  localStorage.setItem('orvex-theme', next);
});

const savedTheme = localStorage.getItem('orvex-theme');

if (savedTheme) {
  document.documentElement.dataset.theme = savedTheme;
}

async function init() {
  // Only Supabase settings are required for authentication.
  if (!authReady) {
    showAuth();
    await refreshHealth();
    return;
  }

  try {
    const { data, error } = await supabase.auth.getSession();

    if (error) throw error;

    currentSession = data.session;

    if (currentSession) {
      showApp(currentSession.user);

      await refreshHealth();
      await loadBots();
    } else {
      showAuth();
      await refreshHealth();
    }
  } catch (error) {
    console.error('ORVEX initialization error:', error);
    showAuth();
    await refreshHealth();
  }

  supabase.auth.onAuthStateChange((_event, session) => {
    currentSession = session;

    if (session) {
      showApp(session.user);
      refreshHealth();
      loadBots();
    } else {
      showAuth();
    }
  });
}

init();

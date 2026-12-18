import { createClient } from 'https://esm.sh/@supabase/supabase-js@2';

const config = window.ORVEX_CONFIG || {};
const apiBase = (config.API_BASE_URL || '').replace(/\/$/, '');
const authReady = Boolean(config.SUPABASE_URL && config.SUPABASE_ANON_KEY);
const apiReady = Boolean(apiBase);
const supabase = authReady ? createClient(config.SUPABASE_URL, config.SUPABASE_ANON_KEY) : null;

const $ = (id) => document.getElementById(id);
let currentSession = null;
let isSignUp = false;
let bots = [];
let toastTimer;
let activeRuntimeBotId = null;
let activeLogsBotId = null;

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
  if (!authReady || !apiReady) $('config-warning').classList.remove('hidden');
}

function showApp(user) {
  $('auth-view').classList.add('hidden');
  $('app-view').classList.remove('hidden');
  $('user-email').textContent = user.email || 'User';
  $('settings-email').textContent = user.email || '—';
  $('user-avatar').textContent = (user.email || 'U').slice(0, 1).toUpperCase();
}

async function apiFetch(path, options = {}) {
  if (!apiReady) throw new Error('API URL is not configured yet.');
  if (!currentSession?.access_token) throw new Error('Please sign in again.');
  const headers = new Headers(options.headers || {});
  headers.set('Authorization', `Bearer ${currentSession.access_token}`);
  const response = await fetch(`${apiBase}${path}`, { ...options, headers });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Request failed (${response.status})`);
  return data;
}

async function refreshHealth() {
  const dot = $('api-dot');
  const pill = dot?.parentElement;
  if (!apiReady) {
    $('api-label').textContent = 'API not configured';
    $('stat-api').textContent = 'Setup';
    $('stat-api-note').textContent = 'Add API URL in config.js';
    $('settings-api').textContent = 'API URL not configured';
    $('settings-api-tag').textContent = 'Not set';
    return;
  }
  try {
    const res = await fetch(`${apiBase}/api/health`, { cache: 'no-store' });
    if (!res.ok) throw new Error('API unavailable');
    const data = await res.json();
    pill?.classList.add('online');
    $('api-label').textContent = 'API online';
    $('stat-api').textContent = 'Online';
    $('stat-api-note').textContent = data.runtime_connected ? 'Runtime connected' : 'Runtime not connected';
    $('settings-api').textContent = 'Backend responded successfully';
    $('settings-api-tag').textContent = 'Online';
    const runtimeReady = Boolean(data.runtime_connected);
    $('runtime-mini-status').textContent = runtimeReady ? 'Configured' : 'Setup needed';
    $('runtime-notice-title').textContent = runtimeReady ? 'Runtime provider connected' : 'Runtime setup is next';
    $('runtime-notice-text').textContent = runtimeReady
      ? 'Each bot will run in a separate Render service. Start a bot from My bots and use its health URL with an uptime monitor.'
      : 'Connect Firebase Realtime Database, private Supabase Storage, and Render runtime settings before starting bots.';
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
    container.innerHTML = '<div class="empty-state">No bots uploaded yet. Use “Upload a bot” to add your first project.</div>';
    return;
  }
  container.innerHTML = bots.map((bot) => {
    const state = String(bot.status || 'uploaded').toLowerCase();
    const hasRuntime = Boolean(bot.runtime_service_id);
    const statusLabel = state.charAt(0).toUpperCase() + state.slice(1);
    const actions = hasRuntime
      ? `<button class="mini-button" data-restart="${escapeHtml(bot.id)}" title="Restart bot">↻</button><button class="mini-button" data-stop="${escapeHtml(bot.id)}" title="Stop bot" ${state === 'stopped' ? 'disabled' : ''}>Ⅱ</button><button class="mini-button" data-logs="${escapeHtml(bot.id)}" title="View logs">Logs</button>`
      : `<button class="mini-button" data-start="${escapeHtml(bot.id)}" title="Configure and start bot">▶ Start</button>`;
    const monitor = bot.monitor_url
      ? `<small><a href="${escapeHtml(bot.monitor_url)}" target="_blank" rel="noopener noreferrer">Monitoring URL</a></small>`
      : '';
    return `
      <div class="bot-row">
        <div class="bot-avatar">◈</div>
        <div class="bot-info"><b>${escapeHtml(bot.name)}</b><small>Added ${new Date(bot.created_at).toLocaleDateString()} · ZIP project</small>${monitor}</div>
        <span class="status-tag status-${escapeHtml(state)}">${escapeHtml(statusLabel)}</span>
        <div class="bot-actions">${actions}<button class="mini-button" data-delete="${escapeHtml(bot.id)}" title="Delete uploaded project">⌫</button></div>
      </div>`;
  }).join('');

  container.querySelectorAll('[data-start]').forEach((button) => button.addEventListener('click', () => openRuntimeSetup(button.dataset.start)));
  container.querySelectorAll('[data-stop]').forEach((button) => button.addEventListener('click', () => controlBot(button.dataset.stop, 'stop')));
  container.querySelectorAll('[data-restart]').forEach((button) => button.addEventListener('click', () => controlBot(button.dataset.restart, 'restart')));
  container.querySelectorAll('[data-logs]').forEach((button) => button.addEventListener('click', () => openLogs(button.dataset.logs)));
  container.querySelectorAll('[data-delete]').forEach((button) => {
    button.addEventListener('click', () => deleteBot(button.dataset.delete));
  });
}


function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char]);
}

function updateStats() {
  const running = bots.filter((bot) => bot.status === 'running').length;
  const active = bots.filter((bot) => ['starting', 'installing', 'downloading'].includes(bot.status)).length;
  $('stat-total').textContent = String(bots.length);
  $('stat-running').textContent = String(running + active);
  $('stat-stopped').textContent = String(Math.max(0, bots.length - running - active));
  $('nav-bot-count').textContent = String(bots.length);
}

async function loadBots() {
  try {
    const data = await apiFetch('/api/bots');
    bots = data.bots || [];
    const runtimeBots = bots.filter((bot) => bot.runtime_service_id);
    await Promise.all(runtimeBots.map(async (bot) => {
      try {
        const state = await apiFetch(`/api/bots/${encodeURIComponent(bot.id)}/runtime-status`);
        bot.status = state.status || bot.status;
        bot.monitor_url = state.monitor_url || bot.monitor_url;
      } catch { /* Keep the last known status when the provider is temporarily unavailable. */ }
    }));
    renderBots('bots-list');
    renderBots('bots-list-page');
    updateStats();
  } catch (error) {
    $('bots-list').innerHTML = `<div class="empty-state">${escapeHtml(error.message)}</div>`;
    $('bots-list-page').innerHTML = `<div class="empty-state">${escapeHtml(error.message)}</div>`;
  }
}

async function deleteBot(id) {
  if (!confirm('Delete this uploaded bot project? This cannot be undone.')) return;
  try {
    await apiFetch(`/api/bots/${encodeURIComponent(id)}`, { method: 'DELETE' });
    showToast('Bot project deleted.');
    await loadBots();
  } catch (error) { showToast(error.message); }
}

function openRuntimeSetup(botId) {
  activeRuntimeBotId = botId;
  const bot = bots.find((item) => item.id === botId);
  $('runtime-title').textContent = `Start ${bot?.name || 'bot'}`;
  $('runtime-env').value = '';
  $('runtime-message').textContent = '';
  $('runtime-modal').classList.remove('hidden');
}

function closeRuntimeSetup() {
  $('runtime-modal').classList.add('hidden');
  activeRuntimeBotId = null;
}

function parseEnvironment(text) {
  const result = {};
  for (const [index, rawLine] of text.split(/\r?\n/).entries()) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    const separator = line.indexOf('=');
    if (separator < 1) throw new Error(`Line ${index + 1}: use KEY=VALUE format.`);
    const key = line.slice(0, separator).trim();
    const value = line.slice(separator + 1).trim();
    if (!/^[A-Z_][A-Z0-9_]{0,63}$/.test(key)) throw new Error(`Line ${index + 1}: invalid variable name.`);
    result[key] = value;
  }
  return result;
}

async function controlBot(botId, action) {
  try {
    const result = await apiFetch(`/api/bots/${encodeURIComponent(botId)}/${action}`, { method: 'POST' });
    showToast(result.message || `Bot ${action} requested.`);
    await loadBots();
  } catch (error) {
    showToast(error.message);
  }
}

async function openLogs(botId) {
  activeLogsBotId = botId;
  const bot = bots.find((item) => item.id === botId);
  $('logs-title').textContent = `${bot?.name || 'Bot'} logs`;
  $('logs-output').textContent = 'Loading logs…';
  $('logs-modal').classList.remove('hidden');
  await refreshLogs();
}

async function refreshLogs() {
  if (!activeLogsBotId) return;
  $('logs-output').textContent = 'Loading logs…';
  try {
    const data = await apiFetch(`/api/bots/${encodeURIComponent(activeLogsBotId)}/logs`);
    const lines = (data.logs || []).slice().reverse().map((item) => `${item.timestamp || ''} ${item.message || ''}`.trim());
    $('logs-output').textContent = lines.join('\n') || 'No runtime logs are available yet.';
  } catch (error) {
    $('logs-output').textContent = error.message;
  }
}

function openUpload() {
  $('upload-modal').classList.remove('hidden');
  $('upload-message').textContent = '';
}
function closeUpload() { $('upload-modal').classList.add('hidden'); }

$('auth-mode').addEventListener('click', () => {
  isSignUp = !isSignUp;
  $('auth-submit').innerHTML = isSignUp ? 'Create account <span>↗</span>' : 'Sign in <span>↗</span>';
  $('auth-mode').textContent = isSignUp ? 'Already registered? Sign in' : 'Need an account? Create one';
  $('auth-password').setAttribute('autocomplete', isSignUp ? 'new-password' : 'current-password');
  setAuthMessage('');
});

$('auth-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  if (!authReady || !apiReady) return setAuthMessage('Configuration is incomplete. Set Supabase and API values in frontend/config.js.');
  const email = $('auth-email').value.trim();
  const password = $('auth-password').value;
  $('auth-submit').disabled = true;
  setAuthMessage(isSignUp ? 'Creating your account…' : 'Signing in…', false);
  try {
    const result = isSignUp
      ? await supabase.auth.signUp({ email, password })
      : await supabase.auth.signInWithPassword({ email, password });
    if (result.error) throw result.error;
    if (isSignUp && !result.data.session) {
      setAuthMessage('Account created. Check your email to confirm, then sign in.', false);
    } else {
      currentSession = result.data.session;
      showApp(result.data.user);
      await refreshHealth();
      await loadBots();
    }
  } catch (error) { setAuthMessage(error.message || 'Authentication failed.'); }
  finally { $('auth-submit').disabled = false; }
});

$('sign-out').addEventListener('click', async () => {
  if (supabase) await supabase.auth.signOut();
  currentSession = null;
  closeSidebar();
  showAuth();
});

$('open-upload').addEventListener('click', openUpload);
$('open-upload-2').addEventListener('click', openUpload);
$('close-upload').addEventListener('click', closeUpload);
$('upload-modal').addEventListener('click', (event) => { if (event.target === $('upload-modal')) closeUpload(); });
$('view-all-bots').addEventListener('click', () => switchView('bots'));

$('upload-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const name = $('bot-name').value.trim();
  const file = $('bot-zip').files[0];
  if (!file || !name) return;
  if (!file.name.toLowerCase().endsWith('.zip')) return $('upload-message').textContent = 'Please select a ZIP file.';
  if (file.size > 20 * 1024 * 1024) return $('upload-message').textContent = 'File is larger than 20 MB.';
  const form = new FormData(); form.append('name', name); form.append('file', file);
  const button = $('upload-submit'); button.disabled = true; button.textContent = 'Uploading…';
  $('upload-message').textContent = '';
  try {
    const result = await apiFetch('/api/bots/upload', { method: 'POST', body: form });
    closeUpload(); $('upload-form').reset(); showToast(result.message || 'Bot ZIP uploaded and validated.'); await loadBots();
  } catch (error) { $('upload-message').textContent = error.message; }
  finally { button.disabled = false; button.innerHTML = 'Upload project <span>↗</span>'; }
});

function switchView(view) {
  document.querySelectorAll('.content-view').forEach((element) => element.classList.add('hidden'));
  $(`view-${view}`)?.classList.remove('hidden');
  document.querySelectorAll('.nav-item[data-view]').forEach((element) => element.classList.toggle('active', element.dataset.view === view));
  $('breadcrumb-current').textContent = view.charAt(0).toUpperCase() + view.slice(1);
  closeSidebar();
}
function openSidebar() {
  $('sidebar').classList.add('open');
  $('sidebar-backdrop').classList.remove('hidden');
  $('mobile-menu').setAttribute('aria-expanded', 'true');
  $('mobile-menu').setAttribute('aria-label', 'Close menu');
  $('mobile-menu').textContent = '×';
  document.body.classList.add('sidebar-open');
}

function closeSidebar() {
  $('sidebar').classList.remove('open');
  $('sidebar-backdrop').classList.add('hidden');
  $('mobile-menu').setAttribute('aria-expanded', 'false');
  $('mobile-menu').setAttribute('aria-label', 'Open menu');
  $('mobile-menu').textContent = '☰';
  document.body.classList.remove('sidebar-open');
}

document.querySelectorAll('.nav-item[data-view]').forEach((button) => button.addEventListener('click', () => switchView(button.dataset.view)));
$('mobile-menu').addEventListener('click', () => {
  if ($('sidebar').classList.contains('open')) closeSidebar();
  else openSidebar();
});
$('close-mobile-menu').addEventListener('click', closeSidebar);
$('sidebar-backdrop').addEventListener('click', closeSidebar);
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && $('sidebar').classList.contains('open')) closeSidebar();
});
window.addEventListener('resize', () => {
  if (window.innerWidth > 700) closeSidebar();
});

$('close-runtime').addEventListener('click', closeRuntimeSetup);
$('runtime-modal').addEventListener('click', (event) => { if (event.target === $('runtime-modal')) closeRuntimeSetup(); });
$('runtime-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  if (!activeRuntimeBotId) return;
  let env;
  try { env = parseEnvironment($('runtime-env').value); }
  catch (error) { $('runtime-message').textContent = error.message; return; }
  const button = $('runtime-submit');
  button.disabled = true;
  button.textContent = 'Starting…';
  $('runtime-message').textContent = '';
  try {
    const result = await apiFetch(`/api/bots/${encodeURIComponent(activeRuntimeBotId)}/start`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ env }),
    });
    closeRuntimeSetup();
    showToast(result.message || 'Runtime service creation requested.');
    await loadBots();
  } catch (error) {
    $('runtime-message').textContent = error.message;
  } finally {
    button.disabled = false;
    button.innerHTML = 'Start bot <span>↗</span>';
  }
});
$('close-logs').addEventListener('click', () => { $('logs-modal').classList.add('hidden'); activeLogsBotId = null; });
$('logs-modal').addEventListener('click', (event) => { if (event.target === $('logs-modal')) { $('logs-modal').classList.add('hidden'); activeLogsBotId = null; } });
$('refresh-logs').addEventListener('click', refreshLogs);
$('theme-toggle').addEventListener('click', () => {
  const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
  document.documentElement.dataset.theme = next;
  localStorage.setItem('orvex-theme', next);
});
const savedTheme = localStorage.getItem('orvex-theme');
if (savedTheme) document.documentElement.dataset.theme = savedTheme;

// Uses the signed-in Dashboard session through apiFetch; no manual Bearer token is needed.
$('storage-test-btn').addEventListener('click', async () => {
  const button = $('storage-test-btn');
  const result = $('storage-test-result');

  button.disabled = true;
  button.textContent = 'Testing Storage…';
  result.textContent = 'Checking temporary upload and delete permissions…';
  result.style.color = 'var(--muted)';

  try {
    const data = await apiFetch('/api/diagnostics/storage/write', {
      method: 'POST',
    });
    result.textContent = JSON.stringify(data, null, 2);
    result.style.color = 'var(--green)';
    showToast('Storage test completed.');
  } catch (error) {
    result.textContent = error.message || 'Storage test failed.';
    result.style.color = 'var(--amber)';
    showToast('Storage test failed.');
  } finally {
    button.disabled = false;
    button.textContent = 'Run Storage Test ↗';
  }
});

async function init() {
  if (!authReady || !apiReady) {
    showAuth();
    await refreshHealth();
    return;
  }
  const { data } = await supabase.auth.getSession();
  currentSession = data.session;
  if (currentSession) {
    showApp(currentSession.user);
    await refreshHealth();
    await loadBots();
  } else showAuth();
  supabase.auth.onAuthStateChange((_event, session) => {
    currentSession = session;
    if (session) {
      showApp(session.user);
      refreshHealth();
      loadBots();
    } else showAuth();
  });
}

init();

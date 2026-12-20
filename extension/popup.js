/**
 * Popup script.
 *
 * Same auth + endpoint rules as background.js: the bearer token comes from
 * chrome.storage.local ("rhm_token") and the bases from "rhm_api_base" /
 * "rhm_app_base", falling back to localhost for development. The two helpers
 * are intentionally duplicated (no bundler, no shared module in an MV3 popup).
 */

const DEFAULT_API_BASE = 'http://localhost:8000/api/v1';
const DEFAULT_APP_BASE = 'http://localhost:3000';

function trimSlash(url) {
  return String(url).replace(/\/+$/, '');
}

async function getSettings() {
  const stored = await chrome.storage.local.get([
    'rhm_api_base',
    'rhm_app_base',
    'rhm_token',
  ]);
  return {
    apiBase: trimSlash(stored.rhm_api_base || DEFAULT_API_BASE),
    appBase: trimSlash(stored.rhm_app_base || DEFAULT_APP_BASE),
    token: typeof stored.rhm_token === 'string' ? stored.rhm_token.trim() : '',
  };
}

function authHeaders(token, extra = {}) {
  const headers = { 'Content-Type': 'application/json', ...extra };
  if (token) headers.Authorization = `Bearer ${token}`;
  return headers;
}

function describeFailure(response, body) {
  if (response.status === 401 || response.status === 403) {
    return 'Not authorised — set a valid Clerk token in chrome.storage.local ("rhm_token").';
  }
  const detail = body && typeof body.detail === 'string' ? `: ${body.detail}` : '';
  return `HTTP ${response.status}${detail}`;
}

document.addEventListener('DOMContentLoaded', async () => {
  const topicInput = document.getElementById('topic');
  const createBtn = document.getElementById('create-btn');
  const status = document.getElementById('status');

  const settings = await getSettings();

  if (!settings.token) {
    status.textContent = 'No API token set — fine for a local dev API.';
    status.className = 'status';
  }

  // Get the current tab's info from the service worker.
  let current = {};
  try {
    current = (await chrome.runtime.sendMessage({ type: 'GET_CURRENT_URL' })) || {};
  } catch (_err) {
    current = {};
  }
  if (current.title) {
    topicInput.value = current.title;
  }

  createBtn.addEventListener('click', async () => {
    const topic = topicInput.value.trim();
    if (!topic) return;

    createBtn.disabled = true;
    status.textContent = 'Creating…';
    status.className = 'status';

    try {
      const response = await fetch(`${settings.apiBase}/rabbitholes`, {
        method: 'POST',
        headers: authHeaders(settings.token),
        body: JSON.stringify({
          topic,
          depth: 2,
          source_types: ['article', 'reddit'],
          seed_url: current.url,
        }),
      });

      let body = null;
      try {
        body = await response.json();
      } catch (_err) {
        body = null;
      }

      if (!response.ok) throw new Error(describeFailure(response, body));

      status.textContent = 'Created! Opening…';
      status.className = 'status success';

      setTimeout(() => {
        chrome.tabs.create({ url: `${settings.appBase}/rabbit-holes/${body.id}` });
        window.close();
      }, 800);
    } catch (err) {
      status.textContent = `Error: ${err.message}`;
      status.className = 'status error';
      createBtn.disabled = false;
    }
  });
});

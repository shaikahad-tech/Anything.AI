/**
 * Background service worker for the Rabbit Hole Mapper extension.
 *
 * Auth: the API is Clerk-JWT protected in any non-development deployment, so
 * every request carries `Authorization: Bearer <token>` when a token is present
 * in chrome.storage.local under "rhm_token". With no token the header is simply
 * omitted — which is exactly what a local API running with the development auth
 * bypass (CLERK_SECRET_KEY empty + DEBUG=true) expects.
 *
 * Endpoints: the API base is read from chrome.storage.local ("rhm_api_base",
 * "rhm_app_base") so a self-hosted or staging deployment needs no code change.
 * Defaults stay on localhost for development.
 */

const DEFAULT_API_BASE = 'http://localhost:8000/api/v1';
const DEFAULT_APP_BASE = 'http://localhost:3000';
const DEFAULT_API_ROOT = 'http://localhost:8000';

/** Read settings + token from chrome.storage.local, with development fallbacks. */
async function getSettings() {
  const stored = await chrome.storage.local.get([
    'rhm_api_base',
    'rhm_app_base',
    'rhm_api_root',
    'rhm_token',
  ]);
  return {
    apiBase: trimSlash(stored.rhm_api_base || DEFAULT_API_BASE),
    appBase: trimSlash(stored.rhm_app_base || DEFAULT_APP_BASE),
    apiRoot: trimSlash(stored.rhm_api_root || DEFAULT_API_ROOT),
    token: typeof stored.rhm_token === 'string' ? stored.rhm_token.trim() : '',
  };
}

function trimSlash(url) {
  return String(url).replace(/\/+$/, '');
}

/** JSON headers plus a bearer token when one is configured. */
function authHeaders(token, extra = {}) {
  const headers = { 'Content-Type': 'application/json', ...extra };
  if (token) headers.Authorization = `Bearer ${token}`;
  return headers;
}

/** Turn an HTTP failure into something the user can act on. */
function describeFailure(response, body) {
  if (response.status === 401 || response.status === 403) {
    return 'Not authorised — set a valid Clerk token in chrome.storage.local ("rhm_token").';
  }
  const detail = body && typeof body.detail === 'string' ? `: ${body.detail}` : '';
  return `HTTP ${response.status}${detail}`;
}

// Create the context menus on install/update.
chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: 'send-to-rabbit-hole-new',
      title: 'New Rabbit Hole from this page',
      contexts: ['page', 'link'],
    });
    chrome.contextMenus.create({
      id: 'send-to-rabbit-hole-existing',
      title: 'Add to existing Rabbit Hole…',
      contexts: ['page', 'link'],
    });
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  const url = info.linkUrl || info.pageUrl || tab?.url;
  const title = tab?.title || '';

  if (info.menuItemId === 'send-to-rabbit-hole-new') {
    await createNewRabbitHole(url, title);
  } else if (info.menuItemId === 'send-to-rabbit-hole-existing') {
    // openPopup() only exists on Chrome 127+; fall back to a tab.
    try {
      if (chrome.action.openPopup) {
        await chrome.action.openPopup();
      } else {
        const { appBase } = await getSettings();
        chrome.tabs.create({ url: `${appBase}/` });
      }
    } catch (err) {
      console.error('Could not open the popup:', err);
    }
  }
});

async function createNewRabbitHole(url, title) {
  const { apiBase, appBase, token } = await getSettings();
  try {
    const response = await fetch(`${apiBase}/rabbitholes`, {
      method: 'POST',
      headers: authHeaders(token),
      body: JSON.stringify({
        topic: title || url,
        depth: 2,
        source_types: ['article'],
        seed_url: url,
      }),
    });

    let body = null;
    try {
      body = await response.json();
    } catch (_err) {
      body = null;
    }

    if (!response.ok) throw new Error(describeFailure(response, body));

    chrome.tabs.create({ url: `${appBase}/rabbit-holes/${body.id}` });
  } catch (err) {
    console.error('Failed to create rabbit hole:', err);
    // Surface the failure in the badge so a right-click never fails silently.
    chrome.action.setBadgeText({ text: '!' });
    chrome.action.setBadgeBackgroundColor({ color: '#ef4444' });
  }
}

// The popup asks for the active tab's URL/title.
chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message && message.type === 'GET_CURRENT_URL') {
    chrome.tabs.query({ active: true, currentWindow: true }, (tabs) => {
      sendResponse({ url: tabs[0]?.url, title: tabs[0]?.title });
    });
    return true; // keep the channel open for the async response
  }
  return false;
});

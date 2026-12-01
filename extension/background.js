// Service worker. It does two jobs:
//  1. Talks to your Pi. Pages can't (an https page may not call an http:// address, and the API key must never
//     be visible to page scripts), so content scripts ask this worker to make the request.
//  2. The toolbar button: on any site that doesn't get the Bought button automatically, clicking the icon
//     injects it and opens the panel.

const CONTENT_FILES = [
  "content/core.js",
  "content/sites/vinted.js", "content/sites/ebay.js", "content/sites/facebook.js",
  "content/sites/gumtree.js", "content/sites/generic.js",
  "content/boot.js",
];
const TIMEOUT_MS = 20000;
const SLOW_PATHS = { "/ext/v1/price/refresh": 70000 };   // asks eBay: allow it longer

async function settings() {
  const s = await chrome.storage.local.get({ baseUrl: "", apiKey: "" });
  return { baseUrl: (s.baseUrl || "").trim().replace(/\/+$/, ""), apiKey: (s.apiKey || "").trim() };
}

async function callApi(method, path, body) {
  const timeoutMs = SLOW_PATHS[path] || TIMEOUT_MS;
  const { baseUrl, apiKey } = await settings();
  if (!baseUrl || !apiKey) {
    return { ok: false, code: "not_configured", error: "Set the Pi address and API key in the extension options." };
  }
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(baseUrl + path, {
      method,
      headers: { Authorization: "Bearer " + apiKey, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
      signal: ctrl.signal,
      cache: "no-store",
    });
    let data = null;
    try { data = await res.json(); } catch (_) { /* not JSON */ }
    if (data && typeof data === "object") return { ...data, status: res.status, ok: res.ok && data.ok !== false };
    return { ok: false, status: res.status, code: "bad_response", error: `The Pi answered ${res.status} but not with the bot's API.` };
  } catch (e) {
    const timedOut = e && e.name === "AbortError";
    return {
      ok: false, code: "network",
      error: timedOut
        ? "The Pi didn't answer in time."
        : `Couldn't reach ${baseUrl}. Is the Pi on, the bot running, and are you on the same network (or Tailscale)?`,
    };
  } finally {
    clearTimeout(timer);
  }
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || typeof msg.type !== "string") return false;
  if (msg.type === "flipbot:api") {
    // Only the four known paths: a compromised page script can't turn this into a general proxy.
    const allowed = ["/ext/v1/ping", "/ext/v1/catalog", "/ext/v1/analyse", "/ext/v1/estimate", "/ext/v1/price/refresh", "/ext/v1/import"];
    if (!allowed.includes(msg.path)) { sendResponse({ ok: false, code: "bad_path", error: "Unknown path." }); return false; }
    callApi(msg.method === "POST" ? "POST" : "GET", msg.path, msg.body).then(sendResponse);
    return true;                       // answer asynchronously
  }
  if (msg.type === "flipbot:options") {
    chrome.runtime.openOptionsPage();
    sendResponse({ ok: true });
    return false;
  }
  return false;
});

chrome.action.onClicked.addListener(async (tab) => {
  if (!tab || !tab.id) return;
  const open = () => chrome.tabs.sendMessage(tab.id, { type: "flipbot:open" });
  try {
    await open();                      // already there (Vinted, eBay ...)
  } catch (_) {
    try {
      await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: CONTENT_FILES });
      await open();
    } catch (e) {
      // chrome:// pages, the Web Store, PDFs ... can't be scripted.
      chrome.action.setBadgeText({ tabId: tab.id, text: "!" });
      chrome.action.setBadgeBackgroundColor({ tabId: tab.id, color: "#b00020" });
      setTimeout(() => chrome.action.setBadgeText({ tabId: tab.id, text: "" }), 2500);
    }
  }
});

chrome.runtime.onInstalled.addListener((details) => {
  if (details.reason === "install") chrome.runtime.openOptionsPage();
});

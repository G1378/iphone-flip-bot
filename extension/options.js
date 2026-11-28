const $ = (id) => document.getElementById(id);
const statusBox = $("status");

function show(kind, text) {
  statusBox.className = kind;
  statusBox.textContent = text;
}

function normaliseUrl(raw) {
  let value = (raw || "").trim().replace(/\/+$/, "");
  if (!value) return "";
  if (!/^https?:\/\//i.test(value)) value = "http://" + value;
  try {
    const u = new URL(value);
    return u.origin;                   // drop any path: the extension adds its own
  } catch (_) {
    return "";
  }
}

async function load() {
  const s = await chrome.storage.local.get({ baseUrl: "", apiKey: "" });
  $("baseUrl").value = s.baseUrl;
  $("apiKey").value = s.apiKey;
}

async function ping() {
  show("ok", "Testing ...");
  const res = await chrome.runtime.sendMessage({ type: "flipbot:api", method: "GET", path: "/ext/v1/ping" });
  if (res && res.ok) show("ok", "Connected: the bot answered and accepted the key.");
  else if (res && res.status === 401) show("bad", "The bot answered, but it rejected the key. Check EXTENSION_API_KEY.");
  else if (res && res.status === 429) show("bad", "Too many wrong keys from this computer. Wait 5 minutes, fix the key, try again.");
  else show("bad", (res && res.error) || "No answer.");
}

async function save() {
  const baseUrl = normaliseUrl($("baseUrl").value);
  const apiKey = $("apiKey").value.trim();
  if (!baseUrl) return show("bad", "That doesn't look like an address. Example: http://192.168.1.50:8787");
  if (apiKey.length < 24) return show("bad", "The key should be at least 24 characters (it's the EXTENSION_API_KEY from the bot's .env).");
  // Chrome only lets the extension call an address it has been given permission for. Saving is a click, so it can ask.
  const granted = await chrome.permissions.request({ origins: [baseUrl + "/*"] });
  if (!granted) return show("bad", "Chrome needs your permission to let this extension talk to that address. Click Save again and choose Allow.");
  await chrome.storage.local.set({ baseUrl, apiKey });
  $("baseUrl").value = baseUrl;
  await ping();
}

$("save").addEventListener("click", save);
$("test").addEventListener("click", ping);
load();

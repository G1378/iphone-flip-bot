// Tests for the extension. The REAL background.js and content scripts run in jsdom; only `chrome` is faked.
// By default the Pi is a small fake that follows the same contract as app/api/extension_api.py. Point
// FLIPBOT_TEST_API / FLIPBOT_TEST_KEY at a real (throwaway!) bot to run the same flows end to end.
const { JSDOM } = require("jsdom");
const vm = require("vm");
const fs = require("fs");
const http = require("http");
const path = require("path");
const assert = require("assert");

const EXT = path.join(__dirname, "..");
const read = (f) => fs.readFileSync(path.join(EXT, f), "utf8");
const CONTENT = ["content/core.js", "content/sites/vinted.js", "content/sites/ebay.js", "content/sites/facebook.js",
  "content/sites/gumtree.js", "content/sites/generic.js", "content/boot.js"];
const same = (actual, expected) => assert.strictEqual(JSON.stringify(actual), JSON.stringify(expected));   // jsdom objects live in another realm
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(fn, what, ms = 4000) {
  const end = Date.now() + ms;
  for (;;) {
    let v; try { v = fn(); } catch (_) { v = null; }
    if (v) return v;
    if (Date.now() > end) throw new Error("Timed out waiting for: " + what);
    await sleep(25);
  }
}

// ---------------------------------------------------------------- a fake Pi (same contract as the real API)
function startFakePi(key) {
  const store = new Map();             // url -> {internal_id}
  let n = 0;
  const calls = [];
  const send = (res, status, obj) => { res.writeHead(status, { "Content-Type": "application/json" }); res.end(JSON.stringify(obj)); };
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      if (req.headers.authorization !== "Bearer " + key) return send(res, 401, { ok: false, code: "unauthorised", error: "Wrong or missing API key." });
      const body = raw ? JSON.parse(raw) : {};
      calls.push({ path: req.url, body });
      if (req.url === "/ext/v1/ping") return send(res, 200, { ok: true });
      if (req.url === "/ext/v1/catalog") return send(res, 200, { ok: true, part_types: ["Battery", "Screen"], models: [
        { id: 1, name: "iPhone 13 Pro", series: "13", storages: ["128GB", "256GB"], colours: ["Sierra Blue", "Graphite"] },
        { id: 2, name: "iPhone 12", series: "12", storages: ["64GB", "128GB"], colours: ["Blue"] }] });
      if (req.url === "/ext/v1/analyse") {
        const t = body.title || "";
        const sug = { kind: /battery/i.test(t) ? "PART" : "PHONE", acquisition: /cracked/i.test(t) ? "REPAIR" : "RESALE",
          phone_model_id: /13 pro/i.test(t) ? 1 : null, model: /13 pro/i.test(t) ? "iPhone 13 Pro" : null,
          storage: /256/.test(t) ? "256GB" : null, colour: /sierra blue/i.test(t) ? "Sierra Blue" : null,
          part_type: /battery/i.test(t) ? "Battery" : null, flags: /cracked/i.test(t) ? ["Listing mentions a fault: set to Repair"] : [] };
        const dup = store.get(body.url);
        return send(res, 200, { ok: true, site_label: /ebay/.test(body.url) ? "eBay" : /vinted/.test(body.url) ? "Vinted" : "example.com",
          duplicate: dup ? { internal_id: dup.id, source: "extension" } : null, suggestion: sug });
      }
      if (req.url === "/ext/v1/import") {
        if (store.has(body.url) && !body.force) return send(res, 409, { ok: false, code: "duplicate", error: "already", existing: { internal_id: store.get(body.url).id, source: "extension" } });
        if (!body.phone_model_id) return send(res, 422, { ok: false, code: "invalid", error: "phone_model_id: required" });
        n += 1;
        const id = (body.kind === "PART" ? "PO-" : body.kind === "DONOR" ? "DF-" : "IP-") + String(n).padStart(6, "0");
        store.set(body.url, { id });
        const total = body.kind === "PART" ? body.price * body.quantity + body.postage : body.price + body.postage;
        return send(res, 201, { ok: true, kind: body.kind, internal_id: id, label: "label", site: "Vinted", total_paid: total.toFixed(2),
          part_ids: [], received: !!body.received, closed_deal_id: null, photos_queued: (body.photos || []).length });
      }
      send(res, 404, { ok: false });
    });
  });
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve({ server, calls, url: "http://127.0.0.1:" + server.address().port })));
}

// ---------------------------------------------------------------- the real service worker, with a fake chrome
function loadBackground(settings) {
  const listeners = [];
  const chrome = {
    __opened: false,
    storage: { local: { get: async () => settings } },
    runtime: { onMessage: { addListener: (f) => listeners.push(f) }, onInstalled: { addListener() {} }, openOptionsPage() { chrome.__opened = true; } },
    action: { onClicked: { addListener() {} } }, tabs: {}, scripting: {},
  };
  vm.runInNewContext(read("background.js"), { chrome, fetch, AbortController, setTimeout, clearTimeout, URL, console });
  const sent = [];
  const send = (msg) => new Promise((resolve) => { sent.push(msg); if (!listeners[0](msg, {}, resolve)) resolve(undefined); });
  return { chrome, send, sent };
}

// ---------------------------------------------------------------- a page with the real content scripts loaded
function loadPage(html, url, bg) {
  const dom = new JSDOM(html, { url, runScripts: "outside-only", pretendToBeVisual: true });
  const w = dom.window;
  const openers = [];
  w.chrome = { runtime: { id: "test", sendMessage: (m) => bg.send(m), onMessage: { addListener: (f) => openers.push(f) } } };
  for (const f of CONTENT) w.eval(read(f));
  const panelRoot = () => { const h = w.document.querySelector("[data-flipbot-panel]"); return h && h.shadowRoot; };
  const page = {
    w, doc: w.document, openers, panelRoot,
    q: (sel) => panelRoot().querySelector(sel),
    button: (text) => Array.from(panelRoot().querySelectorAll("button")).find((b) => b.textContent.trim() === text),
    input: (label) => { const l = Array.from(panelRoot().querySelectorAll("label")).find((x) => x.textContent.trim().startsWith(label)); return l && l.nextElementSibling; },
    set: (label, value) => { const el = page.input(label); el.value = value; el.dispatchEvent(new w.Event("input", { bubbles: true })); },
    open: () => openers.forEach((f) => f({ type: "flipbot:open" })),
    text: () => (panelRoot() ? panelRoot().textContent : ""),
    banners: () => Array.from(panelRoot().querySelectorAll(".banner")).map((b) => b.textContent),
    ready: () => until(() => panelRoot() && page.input("Model") || page.input("Fits model"), "form"),
  };
  return page;
}

const VINTED_URL = (id) => `https://www.vinted.co.uk/items/${id}-iphone-13-pro?referrer=x`;
const vintedHtml = (title = "iPhone 13 Pro 256GB Sierra Blue") => `<html><head>
  <meta property="og:title" content="${title} | Vinted"><meta property="og:image" content="https://images1.vinted.net/t/1/a.jpeg"></head><body><main>
  <h1 data-testid="item-title">${title}</h1>
  <div id="pricebox"><p data-testid="item-price">£250.00</p></div>
  <div data-testid="item-description">Battery health 88%. Cracked back glass.</div>
  <a href="/member/123-sam"><span>samsells</span></a>
  <div>Postage £3.49 Buyer Protection fee £1.20</div>
  <div data-testid="item-photos"><img src="https://images1.vinted.net/t/1/a.jpeg"><img src="https://images1.vinted.net/t/1/b.jpeg"></div>
  </main></body></html>`;

// ---------------------------------------------------------------- tiny test runner
const results = [];
async function test(name, fn) {
  try { await fn(); results.push([true, name]); console.log("  ok   " + name); }
  catch (e) { results.push([false, name]); console.log("  FAIL " + name + "\n       " + (e && e.stack || e).toString().split("\n").slice(0, 4).join("\n       ")); }
}

(async () => {
  let pi, key, baseUrl, real = !!process.env.FLIPBOT_TEST_API;
  if (real) { baseUrl = process.env.FLIPBOT_TEST_API; key = process.env.FLIPBOT_TEST_KEY; }
  else { key = "test-key-0123456789abcdef0123456789"; pi = await startFakePi(key); baseUrl = pi.url; }
  console.log(`Extension tests against ${real ? "the REAL bot at " + baseUrl : "a fake Pi"}\n`);
  const newBg = (over) => loadBackground({ baseUrl, apiKey: key, ...over });
  const uid = () => String(Date.now()).slice(-9) + Math.floor(Math.random() * 90 + 10);

  // ---- reading money and pages
  await test("parseMoney understands prices as shops write them", () => {
    const { w } = loadPage("<html><body></body></html>", "https://example.com/", newBg());
    const P = w.__flipbot.parseMoney;
    same(P("£1,234.50"), { amount: 1234.5, currency: "GBP" });
    same(P("GBP 250.00"), { amount: 250, currency: "GBP" });
    same(P("US $99.99"), { amount: 99.99, currency: "$" });
    same(P("£4"), { amount: 4, currency: "GBP" });
    assert.strictEqual(P("Free postage"), null);
    assert.strictEqual(P(""), null);
    assert.ok(w.__flipbot.isFree("FREE delivery"));
  });

  await test("Vinted: button appears under the price, fields are read from the page", async () => {
    const p = loadPage(vintedHtml(), VINTED_URL("111"), newBg());
    const btn = await until(() => p.doc.querySelector("[data-flipbot-button]"), "button");
    assert.strictEqual(btn.previousElementSibling.id, "pricebox", "button sits right under the price");
    const s = p.w.__flipbot.scrape();
    assert.strictEqual(s.adapter, "vinted");
    assert.strictEqual(s.title, "iPhone 13 Pro 256GB Sierra Blue");
    same([s.price, s.postage, s.fees, s.seller], [250, 3.49, 1.2, "samsells"]);
    assert.strictEqual(s.photos.length, 2, "the og:image and the gallery's first photo are the same photo");
  });

  await test("eBay: price, free postage, condition text and full-size photo addresses", () => {
    const html = `<html><body><h1 class="x-item-title"><span class="x-item-title__mainTitle">Apple iPhone 12 64GB Blue</span></h1>
      <div class="x-price-section"><div class="x-price-primary"><span>£199.99</span></div></div>
      <div class="ux-labels-values--shipping">Postage: <b>Free</b> Royal Mail</div>
      <div class="x-item-condition-text">Used: An item that has been used</div>
      <div class="ux-image-carousel-item"><img src="https://i.ebayimg.com/images/g/abc/s-l140.jpg"></div></body></html>`;
    const p = loadPage(html, "https://www.ebay.co.uk/itm/315784412345", newBg());
    const s = p.w.__flipbot.scrape();
    same([s.adapter, s.title, s.price, s.postage], ["ebay", "Apple iPhone 12 64GB Blue", 199.99, 0]);
    assert.ok(s.description.includes("Used"));
    assert.strictEqual(s.photos[0], "https://i.ebayimg.com/images/g/abc/s-l1600.jpg");
  });

  await test("any other site works from its product data (JSON-LD) via the toolbar button", () => {
    const ld = { "@context": "https://schema.org", "@type": "Product", name: "Genuine iPhone 12 Battery", description: "New",
      image: ["https://cdn.shop.test/b1.jpg", "https://cdn.shop.test/icon.svg"], offers: { "@type": "Offer", price: "14.99", priceCurrency: "GBP" } };
    const p = loadPage(`<html><head><script type="application/ld+json">${JSON.stringify(ld)}</script></head><body><h1>x</h1></body></html>`, "https://parts.shop.test/battery-12", newBg());
    assert.strictEqual(p.doc.querySelector("[data-flipbot-button]"), null, "no automatic button on unknown sites");
    const s = p.w.__flipbot.scrape();
    same([s.adapter, s.title, s.price, s.currency, s.photos], ["generic", "Genuine iPhone 12 Battery", 14.99, "GBP", ["https://cdn.shop.test/b1.jpg"]]);
  });

  await test("no button on non-listing pages, and it follows the single-page app between listings", async () => {
    const p = loadPage(vintedHtml(), "https://www.vinted.co.uk/catalog?search=iphone", newBg());
    await sleep(900);
    assert.strictEqual(p.doc.querySelector("[data-flipbot-button]"), null);
    p.w.history.pushState({}, "", "/items/222-iphone");
    await until(() => p.doc.querySelector("[data-flipbot-button]"), "button after navigating to a listing", 3000);
    p.w.history.pushState({}, "", "/catalog");
    await until(() => !p.doc.querySelector("[data-flipbot-button]"), "button removed on leaving the listing", 3000);
  });

  await test("when the page's layout isn't recognised, the button floats instead of vanishing", async () => {
    const p = loadPage("<html><body><main><h1>iPhone 13</h1></main></body></html>", VINTED_URL("333"), newBg());
    const btn = await until(() => p.doc.querySelector("[data-flipbot-button]"), "floating button", 6000);
    assert.strictEqual(btn.style.position, "fixed");
  });

  // ---- the panel
  await test("panel prefills from the page and the bot's guess, then logs the purchase", async () => {
    const bg = newBg();
    const p = loadPage(vintedHtml(), VINTED_URL(uid()), bg);
    p.open();
    await p.ready();
    assert.strictEqual(p.input("Model").value, "iPhone 13 Pro");
    assert.strictEqual(p.input("Storage").value, "256GB");
    assert.strictEqual(p.input("Colour").value, "Sierra Blue");
    assert.strictEqual(p.input("Item price").value, "250");
    assert.strictEqual(p.input("Postage").value, "4.69", "postage 3.49 + Buyer Protection 1.20");
    assert.ok(p.text().includes("£254.69"));
    assert.ok(p.q(".seg button.on").textContent === "Phone");
    p.set("Item price", "230");                                           // you negotiated it down
    assert.ok(p.text().includes("£234.69"), "total follows the fields");
    p.button("Repair").click();
    p.button("Log purchase").click();
    await until(() => /IP-\d{6}/.test(p.text()), "success");
    const imp = bg.sent.filter((m) => m.path === "/ext/v1/import");
    assert.strictEqual(imp.length, 1);
    const b = imp[0].body;
    same([b.kind, b.phone_model_id > 0, b.storage, b.colour, b.price, b.postage, b.acquisition, b.force],
      ["PHONE", true, "256GB", "Sierra Blue", 230, 4.69, "REPAIR", false]);
    assert.ok(b.url.includes("/items/") && b.description.includes("Battery health") && b.photos.length === 2 && b.seller === "samsells");
  });

  await test("logging the same listing again warns first, and only goes through when you insist", async () => {
    const bg = newBg();
    const url = VINTED_URL(uid());
    const first = loadPage(vintedHtml(), url, bg);
    first.open(); await first.ready(); first.button("Log purchase").click();
    await until(() => /IP-\d{6}/.test(first.text()), "first import");

    const again = loadPage(vintedHtml(), url, bg);
    again.open(); await again.ready();
    assert.ok(again.banners().some((t) => t.includes("Already logged")), "warned on open");
    assert.ok(again.button("Log purchase").disabled, "can't submit by accident");
    again.button("Log it again anyway").click();
    assert.ok(!again.button("Log purchase").disabled);
    again.button("Log purchase").click();
    await until(() => /IP-\d{6}/.test(again.text()), "second import after forcing");
    assert.strictEqual(bg.sent.filter((m) => m.path === "/ext/v1/import").at(-1).body.force, true);
  });

  await test("a part: Part tab, type, quantity and the received tick box", async () => {
    const bg = newBg();
    const html = `<html><head><script type="application/ld+json">${JSON.stringify({ "@type": "Product", name: "iPhone 13 Pro replacement battery", offers: { price: "12.50", priceCurrency: "GBP" } })}</script></head><body></body></html>`;
    const p = loadPage(html, "https://www.ebay.co.uk/itm/" + uid() + "00", bg);
    p.open(); await p.ready();
    assert.strictEqual(p.q(".seg button.on").textContent, "Part", "guessed from the title");
    assert.strictEqual(p.input("Part").value, "Battery");
    assert.strictEqual(p.input("Fits model").value, "iPhone 13 Pro");
    p.set("Quantity", "3");
    p.set("Postage", "2.99");
    assert.ok(p.text().includes("£40.49"), "3 x 12.50 + 2.99");
    p.q('input[type=checkbox]').click();
    p.button("Log purchase").click();
    await until(() => /(PO|IP)-\d{6}/.test(p.text()), "success");
    const b = bg.sent.filter((m) => m.path === "/ext/v1/import").at(-1).body;
    same([b.kind, b.part_type, b.quantity, b.price, b.postage, b.received], ["PART", "Battery", 3, 12.5, 2.99, true]);
    assert.ok(!("imei" in b) && !("storage" in b), "phone-only fields aren't sent for a part");
  });

  await test("a model that isn't in the catalog is caught before anything is sent", async () => {
    const bg = newBg();
    const p = loadPage(vintedHtml("Mystery phone"), VINTED_URL(uid()), bg);
    p.open(); await p.ready();
    assert.strictEqual(p.input("Model").value, "");
    p.set("Model", "iPhone 99 Ultra");
    assert.ok(p.text().includes("Not in your catalog"));
    p.button("Log purchase").click();
    await until(() => p.banners().some((t) => t.includes("Pick the model")), "validation banner");
    assert.strictEqual(bg.sent.filter((m) => m.path === "/ext/v1/import").length, 0);
  });

  await test("a missing price is flagged and a £0 purchase can't be sent", async () => {
    const bg = newBg();
    const p = loadPage("<html><head><meta property='og:title' content='iPhone 13 Pro 256GB'></head><body><h1>iPhone 13 Pro 256GB</h1></body></html>", "https://shop.test/p/1", bg);
    p.open(); await p.ready();
    assert.ok(p.banners().some((t) => t.includes("read the price")));
    p.button("Log purchase").click();
    await until(() => p.banners().some((t) => t.includes("can't be £0")), "price banner");
    assert.strictEqual(bg.sent.filter((m) => m.path === "/ext/v1/import").length, 0);
  });

  await test("listing text can never inject markup into the panel", async () => {
    const evil = `<img src=x onerror="window.__pwned=1"> iPhone 13 Pro`;
    const esc = evil.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    const p = loadPage(vintedHtml(esc), VINTED_URL(uid()), newBg());
    p.open(); await p.ready();
    assert.strictEqual(p.panelRoot().querySelectorAll("img[src='x']").length, 0);
    assert.strictEqual(p.w.__pwned, undefined);
    assert.ok(p.input("Listing").value.includes("<img"), "shown as plain text");
  });

  await test("Escape closes the panel and the Cancel button too", async () => {
    const p = loadPage(vintedHtml(), VINTED_URL(uid()), newBg());
    p.open(); await p.ready();
    p.doc.dispatchEvent(new p.w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    assert.strictEqual(p.panelRoot(), null);
    p.open(); await p.ready(); p.button("Cancel").click();
    assert.strictEqual(p.panelRoot(), null);
  });

  await test("not configured, wrong key and unreachable Pi each give a clear message and a way to fix it", async () => {
    const cases = [
      [{ baseUrl: "", apiKey: "" }, /options/i],
      [{ baseUrl, apiKey: "wrong-key-wrong-key-wrong-key" }, /key/i],
      [{ baseUrl: "http://127.0.0.1:9", apiKey: "x".repeat(30) }, /reach/i],
    ];
    for (const [settings, re] of cases) {
      if (real && settings.apiKey.startsWith("wrong")) continue;          // would count toward the real bot's lockout
      const bg = loadBackground(settings);
      const p = loadPage(vintedHtml(), VINTED_URL(uid()), bg);
      p.open();
      await until(() => p.panelRoot() && p.button("Open options"), "error view");
      assert.ok(re.test(p.text()), "message for " + JSON.stringify(settings.baseUrl) + ": " + p.text());
      p.button("Open options").click();
      await until(() => bg.chrome.__opened, "options page opened");
    }
  });

  await test("the service worker only relays the four known API paths", async () => {
    const bg = newBg();
    const res = await bg.send({ type: "flipbot:api", method: "GET", path: "/admin/secret" });
    assert.strictEqual(res.code, "bad_path");
    assert.strictEqual((await bg.send({ type: "flipbot:api", method: "GET", path: "/ext/v1/ping" })).ok, true);
  });

  if (pi) pi.server.close();
  const failed = results.filter((r) => !r[0]);
  console.log(`\n${results.length - failed.length}/${results.length} passed`);
  process.exit(failed.length ? 1 : 0);
})();

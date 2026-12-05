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
  const priced = new Map([[1, 300]]);  // model id -> sell value the fake "has price data" for (iPhone 13 Pro); a refresh adds more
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
      if (req.url === "/ext/v1/catalog") return send(res, 200, { ok: true, part_types: ["Battery", "Screen"],
        fault_parts: ["Screen", "Back Glass", "Battery", "Charging Port / Flex", "Rear Camera", "Front Camera", "Speaker", "Housing", "Home Button"],
        battery_below: 80, face_id_pct: "30", sell_margin_pct: "10", sell_channels: [{ id: "ebay", label: "eBay" }, { id: "vinted", label: "Vinted" }, { id: "facebook", label: "Facebook" }, { id: "other", label: "Other" }],
        models: [
        { id: 1, name: "iPhone 13 Pro", series: "13", storages: ["128GB", "256GB"], colours: ["Sierra Blue", "Graphite"] },
        { id: 2, name: "iPhone 12", series: "12", storages: ["64GB", "128GB"], colours: ["Blue"] }] });
      if (req.url === "/ext/v1/analyse") {
        const t = body.title || "";
        const sug = { kind: /battery/i.test(t) ? "PART" : "PHONE", acquisition: /cracked/i.test(t) ? "REPAIR" : "RESALE",
          phone_model_id: /13 pro/i.test(t) ? 1 : /iphone 12/i.test(t) ? 2 : null, model: /13 pro/i.test(t) ? "iPhone 13 Pro" : /iphone 12/i.test(t) ? "iPhone 12" : null,
          storage: /256/.test(t) ? "256GB" : null, colour: /sierra blue/i.test(t) ? "Sierra Blue" : null,
          part_type: /battery/i.test(t) ? "Battery" : null, flags: /cracked/i.test(t) ? ["Listing mentions a fault: set to Repair"] : [] };
        const dup = store.get(body.url);
        const text = (body.title || "") + " " + (body.description || "");
        const bh = (text.match(/battery health[^0-9]{0,12}(\d{1,3})\s?%/i) || [])[1];
        const parts = [];
        if (/back glass/i.test(text)) parts.push("Back Glass");
        if (/screen/i.test(text)) parts.push("Screen");
        if (bh && Number(bh) < 80) parts.push("Battery");
        const hints = { parts, board_reason: /water/i.test(text) ? "water damage" : null, face_id: /face id (is )?(not working|broken|faulty)/i.test(text), battery_health: bh ? Number(bh) : null, locked: /icloud locked/i.test(text) };
        return send(res, 200, { ok: true, fault_hints: hints, site_label: /ebay/.test(body.url) ? "eBay" : /vinted/.test(body.url) ? "Vinted" : "example.com",
          duplicate: dup ? { internal_id: dup.id, source: "extension" } : null, suggestion: sug });
      }
      if (req.url === "/ext/v1/price/refresh") {
        if (body.phone_model_id === 99) return send(res, 422, { ok: false, code: "ebay_not_configured", error: "eBay price lookups aren't set up." });
        priced.set(body.phone_model_id, 305);
        return send(res, 200, { ok: true, amount: "305.00", source: "SOLD" });
      }
      if (req.url === "/ext/v1/estimate") {
        // Same formula and contract as app/services/listing_estimate.py (default settings).
        const DEF = { Screen: 55, "Back Glass": 30, Battery: 20, "Charging Port / Flex": 20, "Rear Camera": 35, "Front Camera": 20, Speaker: 15, Housing: 35, "Home Button": 20 };
        const r2 = (x) => (Math.round(x * 100) / 100).toFixed(2);
        const parts = [...(body.faults || [])];
        let added = false;
        if (body.battery_health && !body.battery_na && body.battery_health < 80 && !parts.includes("Battery")) { parts.push("Battery"); added = true; }
        const known = priced.has(body.phone_model_id);
        const market = body.sell_value > 0 ? body.sell_value : known ? priced.get(body.phone_model_id) : null;
        const src = body.sell_value > 0 ? "MANUAL" : known ? "SOLD" : "NONE";
        let sell = market;
        const adjustments = [];
        if (market != null && src !== "MANUAL") {
          const m = Math.round(sell * 0.10 * 100) / 100; adjustments.push({ label: "10% safety margin", pct: "10", amount: (-m).toFixed(2) }); sell -= m;
          if (body.face_id_broken) { const f = Math.round(sell * 0.30 * 100) / 100; adjustments.push({ label: "30% Face ID not working", pct: "30", amount: (-f).toFixed(2) }); sell -= f; }
        }
        const partsTotal = parts.reduce((a, x) => a + DEF[x], 0);
        const repair = body.repair_cost != null ? body.repair_cost : partsTotal * 1.1;
        const fees = body.sell_channel === "ebay" && sell ? sell * 0.069 + sell * 0.0035 + 0.4 : 0;     // eBay UK: Mobile & Smart Phones
        const costs = fees + 2.98 + 1;
        const paid = body.price + body.postage;
        const profit = sell == null ? null : sell - costs - paid - repair;
        const roiExact = profit == null || paid + repair <= 0 ? null : (profit / (paid + repair)) * 100;
        const base = sell == null ? null : sell - costs;
        const payTotal = base == null ? null : Math.max(0, Math.min(base - repair - 20, base / 1.15 - repair));
        let verdict = body.locked ? "locked" : body.board_fault ? "gamble" : profit == null ? "unknown" : profit <= 0 ? "loss" : profit >= 20 && roiExact >= 15 ? "good" : "thin";
        // Buy for parts: pretend 8 of the 12 working parts are needed by your other phones when the price is low enough.
        const working = body.locked ? 12 : 13;
        const parts_plan = { recommended: !!body.locked && paid > 0 && verdict !== "good", working, needed: 8, needed_pct: ((8 / working) * 100).toFixed(1), min_needed_pct: "50", needed_enough: true,
          total_cost: r2(paid), per_part: r2(paid / working), needed_value: "180.00", leftover_value: "0.00", haircut: "0.00", value: "180.00", profit: r2(180 - paid),
          roi_pct: paid > 0 ? (((180 - paid) / paid) * 100).toFixed(1) : null, profitable: 180 > paid, pay_up_to: { total: "120.00", item: "120.00" },
          lines: [{ part: "Battery", working: true, why: null, share: "5.00", needed_by: ["IP-000012"], price: "20.00", price_why: "default" }, { part: "Logic Board", working: !body.locked, why: body.locked ? "locked" : null, share: "0.00", needed_by: [], price: "70.00", price_why: "default" }] };
        if (parts_plan.recommended) verdict = "parts";
        return send(res, 200, { ok: true,
          sell_value: { amount: sell == null ? null : r2(sell), market: market == null ? null : r2(market), adjustments, source: src, label: src === "SOLD" ? "sold prices (12 sales, 14 Nov)" : src === "MANUAL" ? "your figure" : "no price data", needs_price: src === "NONE" },
          selling_costs: sell == null ? null : { channel: body.sell_channel, fees: r2(fees), fee_note: "6.9% + 0.35% + 40p per order", postage: "2.98", packaging: "1.00", total: r2(costs) },
          cost: { item: r2(body.price), postage: r2(body.postage), total_paid: r2(paid) },
          repair: { total: r2(repair), lines: parts.map((x) => ({ part: x, cost: r2(DEF[x]), why: "default" })), contingency: r2(partsTotal * 0.1), labour: "0.00",
                    basis: body.repair_cost != null ? "entered by you" : parts.map((x) => x.toLowerCase() + " £" + DEF[x] + " (default)").join(" + "), overridden: body.repair_cost != null, parts, battery_added: added },
          profit: profit == null ? null : r2(profit), roi_pct: roiExact == null ? null : roiExact.toFixed(1),
          pay_up_to: payTotal == null ? null : { total: r2(payTotal), item: r2(Math.max(0, payTotal - body.postage)) },
          thresholds: { min_profit: "20.00", min_roi: "15" }, verdict, parts_plan, notes: added ? ["Battery health " + body.battery_health + "% is under 80%: a new battery is added to the repair."] : [] });
      }
      if (req.url === "/ext/v1/import") {
        if (store.has(body.url) && !body.force) return send(res, 409, { ok: false, code: "duplicate", error: "already", existing: { internal_id: store.get(body.url).id, source: "extension" } });
        if (!body.phone_model_id) return send(res, 422, { ok: false, code: "invalid", error: "phone_model_id: required" });
        n += 1;
        const id = (body.kind === "PART" ? "PO-" : "IP-") + String(n).padStart(6, "0");
        store.set(body.url, { id });
        const total = body.kind === "PART" ? body.price * body.quantity + body.postage : body.price + body.postage;
        return send(res, 201, { ok: true, kind: body.kind, internal_id: id, label: "label", site: "Vinted", total_paid: total.toFixed(2),
          part_ids: [], acquisition: body.acquisition, received: !!body.received, closed_deal_id: null, photos_queued: (body.photos || []).length, profit: "52.63", verdict: "good" });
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
  const pageStore = {};                                   // what the content script keeps via chrome.storage.local
  const send = (msg) => new Promise((resolve) => { sent.push(msg); if (!listeners[0](msg, {}, resolve)) resolve(undefined); });
  return { chrome, send, sent, pageStore };
}

// ---------------------------------------------------------------- a page with the real content scripts loaded
function loadPage(html, url, bg) {
  const dom = new JSDOM(html, { url, runScripts: "outside-only", pretendToBeVisual: true });
  const w = dom.window;
  const openers = [];
  w.chrome = { runtime: { id: "test", sendMessage: (m) => bg.send(m), onMessage: { addListener: (f) => openers.push(f) } },
               storage: { local: { get: async (d) => ({ ...d, ...bg.pageStore }), set: async (o) => { Object.assign(bg.pageStore, o); } } } };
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
const vintedHtml = (title = "iPhone 13 Pro 256GB Sierra Blue", desc = "Battery health 88%. Cracked back glass.") => `<html><head>
  <meta property="og:title" content="${title} | Vinted"><meta property="og:image" content="https://images1.vinted.net/t/1/a.jpeg"></head><body><main>
  <h1 data-testid="item-title">${title}</h1>
  <div id="pricebox"><p data-testid="item-price">£250.00</p></div>
  <div data-testid="item-description">${desc}</div>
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


  // ---------------------------------------------------------------- faults, battery and the profit estimate
  const NOFAULT = "Works perfectly. No marks.";
  const settled = (p) => until(() => p.q(".profit") && !p.q(".profit").classList.contains("pending") && p.q(".result b").textContent, "the estimate to settle");
  const profitOf = (p) => Number(p.q(".result b").textContent.replace("−", "-").replace("+", "").replace("£", ""));
  const chip = (p, name) => Array.from(p.panelRoot().querySelectorAll(".cbtn")).find((b) => b.textContent === name);
  const money = (p, i) => p.panelRoot().querySelectorAll(".prow input")[i];            // 0 = sell value, 1 = repair
  const typeInto = (p, el, v) => { el.value = v; el.dispatchEvent(new p.w.Event("input", { bubbles: true })); };
  const estimates = (bg) => bg.sent.filter((m) => m.path === "/ext/v1/estimate");
  const settledAny = (p) => until(() => p.q(".profit") && !p.q(".profit").classList.contains("pending") && !/Working it out/.test(p.q(".result").textContent), "the estimate to settle (a profit figure isn't required)");
  const open = async (title, desc, bg = newBg(), url = VINTED_URL(uid()), expectProfit = true) => {
    const p = loadPage(vintedHtml(title, desc), url, bg);
    p.open(); await p.ready();
    await (expectProfit ? settled(p) : settledAny(p));
    return p;
  };

  await test("faults and battery health are read from the listing; under 80% forces a battery and switches to Repair", async () => {
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", "Cracked screen. Battery health 74%.");
    assert.ok(chip(p, "Screen").classList.contains("on"), "cracked screen ticked");
    assert.ok(chip(p, "Battery").classList.contains("on") && chip(p, "Battery").classList.contains("locked"), "74% < 80%: battery needed, can't be unticked");
    assert.ok(!chip(p, "Back Glass").classList.contains("on"));
    assert.strictEqual(p.input("Battery health").value, "74");
    assert.ok(p.text().includes("Under 80%: a new battery is added"));
    assert.ok(p.button("Repair").classList.contains("on"), "faults mean it's bought as a repair");
    chip(p, "Battery").click();
    assert.ok(chip(p, "Battery").classList.contains("on"), "a bad battery can't be waved away");
    assert.ok(Number(money(p, 1).value) > 0, "the repair cost is filled in");
  });

  await test("ticking a fault lowers the profit by exactly the repair cost shown", async () => {
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT);
    const before = profitOf(p);
    assert.strictEqual(money(p, 1).value, "", "no faults, no repair cost");
    chip(p, "Screen").click();
    await until(() => Number(money(p, 1).value) > 0, "repair cost to appear");
    await settled(p);
    const after = profitOf(p), repair = Number(money(p, 1).value);
    assert.ok(after < before);
    assert.ok(Math.abs(before - after - repair) < 0.011, `profit fell by ${before - after}, repair is ${repair}`);
    assert.ok(p.text().toLowerCase().includes("screen"), "the workings name the part");
  });

  await test("battery 80% and above is fine, 79% is not, and 'no reading' is flagged instead of assumed bad", async () => {
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT);
    typeInto(p, p.input("Battery health"), "80"); await settled(p);
    assert.ok(!chip(p, "Battery").classList.contains("on") && money(p, 1).value === "");
    assert.ok(p.text().includes("80% or more: fine"));
    typeInto(p, p.input("Battery health"), "79");
    await until(() => Number(money(p, 1).value) > 0, "battery cost at 79%");
    assert.ok(chip(p, "Battery").classList.contains("on"));
    p.q(".battery input[type=checkbox]").click();
    await until(() => money(p, 1).value === "", "battery cost removed when there's no reading");
    assert.ok(!chip(p, "Battery").classList.contains("on") && p.text().includes("No reading"));
  });

  await test("Bought-as follows the faults until you choose it yourself", async () => {
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT);
    assert.ok(p.button("Resale").classList.contains("on"));
    chip(p, "Screen").click();
    assert.ok(p.button("Repair").classList.contains("on"), "a fault switches it to Repair");
    chip(p, "Screen").click();
    assert.ok(p.button("Resale").classList.contains("on"), "no faults: back to Resale");
    p.button("Resale").click();                                   // you decide
    chip(p, "Screen").click();
    assert.ok(p.button("Resale").classList.contains("on"), "your choice is not overridden");
  });

  await test("your own sell value and repair cost win over the bot's, and are what's sent", async () => {
    const bg = newBg();
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT, bg);
    const base = profitOf(p);
    typeInto(p, money(p, 0), "400");
    await until(() => profitOf(p) > base + 50, "profit to rise with a higher sell value");
    assert.ok(p.text().includes("Your figure"));
    typeInto(p, money(p, 1), "30");
    await settled(p);
    p.button("Log purchase").click();
    await until(() => /IP-\d{6}/.test(p.text()), "success");
    const b = bg.sent.filter((m) => m.path === "/ext/v1/import").at(-1).body;
    assert.strictEqual(b.sell_value, 400); assert.strictEqual(b.repair_cost, 30);

    const q = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT, bg);
    typeInto(q, money(q, 0), "400"); typeInto(q, money(q, 0), "");          // typed then cleared = use the bot's data again
    await settled(q);
    q.button("Log purchase").click();
    await until(() => /IP-\d{6}/.test(q.text()), "second success");
    const b2 = bg.sent.filter((m) => m.path === "/ext/v1/import").at(-1).body;
    assert.ok(!("sell_value" in b2) && !("repair_cost" in b2));
  });

  await test("only eBay charges you a fee, and your 'Sell on' choice is remembered", async () => {
    const bg = newBg();
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT, bg);
    assert.ok(p.button("eBay").classList.contains("on") && /fees £[1-9]/.test(p.text()));
    const ebayProfit = profitOf(p);
    p.button("Vinted").click();
    await until(() => /fees £0\.00/.test(p.text()), "no fee on Vinted");
    await settled(p);
    assert.ok(profitOf(p) > ebayProfit);
    assert.strictEqual(bg.pageStore.sellChannel, "vinted");
    const again = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT, bg);
    assert.ok(again.button("Vinted").classList.contains("on"), "remembered next time");
  });

  await test("the profit box shows the verdict, the workings and what you could pay", async () => {
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT);
    assert.ok(/^(result )(good|thin|loss)$/.test(p.q(".result").className.trim().replace("result ", "result ")) || /good|thin|loss/.test(p.q(".result").className));
    assert.ok(/ROI -?\d/.test(p.q(".result").textContent));
    assert.ok(/Pay up to £\d/.test(p.text()), "pay-up-to is shown");
    assert.ok(/fees £.*postage £.*packaging £/.test(p.text()), "selling costs are itemised");
    typeInto(p, p.input("Item price"), "5");                             // far too cheap to be true: still a number, never a crash
    await settled(p);
    assert.ok(profitOf(p) > 100);
  });

  await test("a water / board / Face ID fault is a gamble, not a priced repair", async () => {
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", "Water damaged, sold as seen.");
    assert.ok(p.panelRoot().querySelector(".cbtn.gamble").classList.contains("on"));
    assert.ok(p.q(".result").className.includes("gamble") && p.q(".result").textContent.includes("Gamble"));
    assert.ok(p.banners().some((t) => /can't be priced/.test(t)));
  });

  await test("the payload carries the faults, battery reading and channel for the bot to keep", async () => {
    const bg = newBg();
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", "Cracked screen. Battery health 74%.", bg);
    p.button("Log purchase").click();
    await until(() => /Estimated profit/.test(p.text()), "success with the estimated profit shown");
    const b = bg.sent.filter((m) => m.path === "/ext/v1/import").at(-1).body;
    assert.ok(b.faults.includes("Screen"));
    same([b.battery_health, b.battery_na, b.board_fault, b.sell_channel, b.acquisition], [74, false, false, "ebay", "REPAIR"]);
  });

  await test("there is no Donor tab and the Part tab has no profit box", async () => {
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT);
    assert.ok(p.q(".profit"));
    assert.strictEqual(p.button("Donor"), undefined, "no donor category any more");
    p.button("Part").click(); assert.strictEqual(p.q(".profit"), null);
    p.button("Phone").click(); await until(() => p.q(".profit"), "profit box back on the Phone tab");
  });

  await test("a cheap phone whose parts are wanted is recommended as Buy for parts and switches the plan for you", async () => {
    const bg = newBg();
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", "Cracked screen. icloud locked.", bg);
    assert.ok(chip(p, "iCloud / activation locked").classList.contains("on"), "the listing says it's locked");
    await until(() => /Buy for parts/.test(p.q(".result").textContent), "the parts verdict");
    assert.ok(/Battery → IP-000012/.test(p.text()), "which phone needs which part is shown");
    assert.ok(p.button("For parts").classList.contains("on"), "the plan follows the recommendation");
    p.button("Log purchase").click();
    await until(() => /Test it when it arrives/.test(p.text()), "the done screen explains what happens next");
    const b = bg.sent.filter((m) => m.path === "/ext/v1/import").at(-1).body;
    same([b.acquisition, b.locked, b.kind], ["PARTS", true, "PHONE"]);
  });

  await test("choosing a plan yourself is never overridden by the recommendation", async () => {
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", "icloud locked");
    p.button("Resale").click();
    chip(p, "Screen").click();
    await settled(p);
    assert.ok(p.button("Resale").classList.contains("on") && !p.button("For parts").classList.contains("on"));
  });

  await test("typing quickly asks the bot once, not on every keystroke", async () => {
    const bg = newBg();
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT, bg);
    const before = estimates(bg).length;
    for (const v of ["2", "22", "220", "2200", "220"]) typeInto(p, p.input("Item price"), v);
    await sleep(700); await settled(p);
    assert.strictEqual(estimates(bg).length - before, 1);
  });

  await test("with no sell value at all it shows no profit instead of inventing one", async () => {
    const p = await open("iPhone 12 64GB Blue", NOFAULT, newBg(), VINTED_URL(uid()), false);
    assert.ok(p.q(".result").className.includes("unknown") && p.q(".result").textContent.includes("No sell value yet"));
    assert.strictEqual(p.q(".result b").textContent, "");
  });

  await test("no price data: it says so and can fetch one (which also puts the model on the watchlist)", async () => {
    const bg = newBg();
    const p = await open("iPhone 12 64GB Blue", NOFAULT, bg, VINTED_URL(uid()), false);
    assert.ok(p.text().includes("No sold-price data for this exact model, storage and Used condition"));
    const btn = p.button("Add to watchlist & fetch price");
    assert.ok(btn && p.text().includes("The buy page will also watch this model"));
    btn.click();
    await until(() => money(p, 0).value === "274.50", "the fetched price (305 less the 10% margin) to appear as the sell value");
    await settled(p);
    assert.ok(p.text().includes("Market £305.00 from sold prices"), "the market price and the cut are both shown");
    assert.ok(!p.button("Add to watchlist & fetch price"), "the button goes once there is real data");
    assert.ok(bg.sent.some((m) => m.path === "/ext/v1/price/refresh"));
    assert.ok(p.text().includes("10% safety margin"));
  });


  // ---------------------------------------------------------------- Face ID, the market price breakdown, and exactly one button
  await test("Face ID not working: its own button, cuts the sell value 30%, needs no repair, and isn't a gamble", async () => {
    const bg = newBg();
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT, bg);
    const before = Number(money(p, 0).value), profitBefore = profitOf(p);
    assert.strictEqual(chip(p, "Face ID not working").textContent, "Face ID not working");
    chip(p, "Face ID not working").click();
    await until(() => Math.abs(Number(money(p, 0).value) - before * 0.7) < 0.011, "the sell value to drop by 30%");
    await settled(p);
    assert.ok(profitOf(p) < profitBefore);
    assert.ok(p.text().includes("30% Face ID not working") && p.text().includes("10% safety margin"), "both cuts are shown");
    assert.strictEqual(money(p, 1).value, "", "nothing to repair");
    assert.ok(p.button("Resale").classList.contains("on"), "Face ID alone doesn't make it a repair");
    assert.ok(!p.q(".result").className.includes("gamble"), "priced, not a gamble");
    chip(p, "Face ID not working").click();                                    // untick: back to the full price
    await until(() => Math.abs(Number(money(p, 0).value) - before) < 0.011, "the sell value to recover");
    chip(p, "Face ID not working").click();
    await settled(p);
    p.button("Log purchase").click();
    await until(() => /IP-\d{6}/.test(p.text()), "success");
    assert.strictEqual(bg.sent.filter((m) => m.path === "/ext/v1/import").at(-1).body.face_id_broken, true);
  });

  await test("the listing saying Face ID is broken ticks the Face ID button", async () => {
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", "Face ID not working, otherwise perfect.");
    assert.ok(chip(p, "Face ID not working").classList.contains("on"));
    const q = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT);
    assert.ok(!chip(q, "Face ID not working").classList.contains("on"));
  });

  await test("the profit box shows the market price and every cut made to it", async () => {
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT);
    assert.ok(/Market £300\.00 from sold prices/.test(p.text()) && /10% safety margin \(−£30\.00\)/.test(p.text()));
    assert.strictEqual(money(p, 0).value, "270.00");
    typeInto(p, money(p, 0), "350"); await settled(p);
    assert.ok(p.text().includes("Your figure, used exactly as typed"), "your own number isn't cut");
  });

  await test("the water / no power / board button is separate from Face ID", async () => {
    const p = await open("iPhone 13 Pro 256GB Sierra Blue", NOFAULT);
    assert.ok(chip(p, "Water / no power / board") && chip(p, "Face ID not working"));
    chip(p, "Water / no power / board").click(); await settled(p);
    assert.ok(p.q(".result").className.includes("gamble"));
    assert.ok(!chip(p, "Face ID not working").classList.contains("on"));
  });

  const buttons = (p) => p.doc.querySelectorAll("[data-flipbot-button]").length;
  await test("there is only ever ONE Bought button, even if another copy of the script already put one there", async () => {
    const html = vintedHtml().replace("</main>", "</main><div data-flipbot-button id='from-another-copy'></div>");
    const p = loadPage(html, VINTED_URL(uid()), newBg());
    await sleep(1800);
    assert.strictEqual(buttons(p), 1, "adopted the existing button instead of adding a second");
    assert.ok(p.doc.getElementById("from-another-copy"));
  });

  await test("extra buttons that appear later are removed", async () => {
    const p = loadPage(vintedHtml(), VINTED_URL(uid()), newBg());
    await until(() => buttons(p) === 1, "the button");
    for (let i = 0; i < 2; i++) { const d = p.doc.createElement("div"); d.setAttribute("data-flipbot-button", ""); p.doc.body.append(d); }
    assert.strictEqual(buttons(p), 3);
    await until(() => buttons(p) === 1, "duplicates to be cleaned up", 3000);
  });

  await test("after the extension is reloaded, the old copy of the script removes its button and stops", async () => {
    const p = loadPage(vintedHtml(), VINTED_URL(uid()), newBg());
    await until(() => buttons(p) === 1, "the button");
    p.w.chrome.runtime.id = undefined;                                       // what an orphaned content script sees after a reload
    await until(() => buttons(p) === 0, "the orphaned copy to remove its button", 3000);
    await sleep(1800);
    assert.strictEqual(buttons(p), 0, "and it stays gone: it must not keep re-adding one");
  });

  await test("navigating between listings never leaves two buttons", async () => {
    const p = loadPage(vintedHtml(), VINTED_URL("500"), newBg());
    await until(() => buttons(p) === 1, "first button");
    for (const id of ["501", "502", "503"]) { p.w.history.pushState({}, "", `/items/${id}-iphone`); await sleep(1000); assert.ok(buttons(p) <= 1, `after ${id}`); }
    await until(() => buttons(p) === 1, "a button on the last listing", 3000);
  });

  await test("the service worker only relays the six known API paths", async () => {
    const bg = newBg();
    const res = await bg.send({ type: "flipbot:api", method: "GET", path: "/admin/secret" });
    assert.strictEqual(res.code, "bad_path");
    assert.strictEqual((await bg.send({ type: "flipbot:api", method: "GET", path: "/ext/v1/ping" })).ok, true);
    assert.strictEqual((await bg.send({ type: "flipbot:api", method: "POST", path: "/ext/v1/estimate", body: { phone_model_id: 1, price: 100, postage: 0 } })).ok, true);
  });

  if (pi) pi.server.close();
  const failed = results.filter((r) => !r[0]);
  console.log(`\n${results.length - failed.length}/${results.length} passed`);
  process.exit(failed.length ? 1 : 0);
})();

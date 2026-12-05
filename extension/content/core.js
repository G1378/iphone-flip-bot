// Shared code for every site: reading a listing, talking to the bot (through the service worker) and the
// "Log purchase" panel. Site-specific scrapers live in content/sites/*.js and register themselves in FB.adapters.
(() => {
  if (window.__flipbot) return;                       // injected twice (toolbar click after auto-inject)
  const FB = (window.__flipbot = { version: "1.0.0", adapters: [] });

  // ------------------------------------------------------------------ small helpers
  FB.clean = (s) => String(s == null ? "" : s).replace(/\u00a0/g, " ").replace(/\s+/g, " ").trim();
  FB.$ = (sel, root) => { try { return (root || document).querySelector(sel); } catch (_) { return null; } };
  FB.$$ = (sel, root) => { try { return Array.from((root || document).querySelectorAll(sel)); } catch (_) { return []; } };
  FB.firstEl = (doc, selectors) => { for (const s of selectors) { const el = FB.$(s, doc); if (el) return el; } return null; };
  FB.firstText = (doc, selectors) => {
    for (const s of selectors) { const el = FB.$(s, doc); const t = el && FB.clean(el.textContent); if (t) return t; }
    return "";
  };
  FB.meta = (doc, name) => {
    const el = FB.$(`meta[property="${name}"], meta[name="${name}"]`, doc);
    return el ? FB.clean(el.getAttribute("content")) : "";
  };

  // "£1,234.50" -> {amount: 1234.5, currency: "GBP"}; null if there's no number in it.
  FB.parseMoney = (text) => {
    if (text == null) return null;
    const t = String(text).replace(/\u00a0/g, " ");
    const m = t.match(/(£|GBP|€|EUR|\$|USD)?\s*(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)/);
    if (!m) return null;
    const amount = Number(m[2].replace(/,/g, ""));
    if (!Number.isFinite(amount)) return null;
    const sym = m[1] || (t.match(/(£|GBP|€|EUR|\$|USD)/) || [])[1] || "";
    return { amount, currency: sym === "£" || sym === "GBP" ? "GBP" : sym ? sym : "" };
  };
  FB.isFree = (text) => /\bfree\b/i.test(String(text || ""));

  const absUrl = (u) => { try { return new URL(u, location.href).href; } catch (_) { return ""; } };
  const JUNK_IMAGE = /sprite|logo|avatar|icon|placeholder|blank|pixel|spinner|favicon|emoji|badge|\.svg(\?|$)/i;

  // Pick the usable photo addresses: absolute, https/http, not an icon, no duplicates.
  FB.cleanPhotos = (urls, upscale) => {
    const seen = new Set();
    const out = [];
    for (const raw of urls) {
      if (!raw || /^data:|^blob:/i.test(raw)) continue;
      let u = absUrl(String(raw).split(/\s+/)[0]);
      if (!/^https?:/i.test(u) || JUNK_IMAGE.test(u)) continue;
      if (upscale) { try { u = upscale(u) || u; } catch (_) { /* keep the original */ } }
      const key = u.replace(/[?#].*$/, "");
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(u);
    }
    return out;
  };

  // ------------------------------------------------------------------ reading the page without site knowledge
  // Most shops describe the product for search engines (JSON-LD, Open Graph). It's the most stable thing to read.
  function jsonLdProducts(doc) {
    const found = [];
    const visit = (node) => {
      if (!node || typeof node !== "object") return;
      if (Array.isArray(node)) { node.forEach(visit); return; }
      const type = [].concat(node["@type"] || []);
      if (type.includes("Product") || type.includes("IndividualProduct")) found.push(node);
      if (node["@graph"]) visit(node["@graph"]);
    };
    for (const s of FB.$$('script[type="application/ld+json"]', doc)) {
      try { visit(JSON.parse(s.textContent)); } catch (_) { /* malformed block */ }
    }
    return found;
  }

  FB.collectGeneric = (doc) => {
    const out = { title: "", price: null, currency: "", description: "", photos: [], seller: "" };
    const p = jsonLdProducts(doc)[0];
    if (p) {
      out.title = FB.clean(p.name);
      out.description = FB.clean(p.description);
      const imgs = [].concat(p.image || []).map((i) => (typeof i === "string" ? i : i && (i.url || i.contentUrl)));
      out.photos.push(...imgs.filter(Boolean));
      const offer = [].concat(p.offers || [])[0];
      if (offer) {
        const raw = offer.price != null ? offer.price : offer.lowPrice;
        const money = FB.parseMoney(raw);
        if (money) { out.price = money.amount; out.currency = FB.clean(offer.priceCurrency) || money.currency; }
        const seller = offer.seller && (offer.seller.name || offer.seller);
        if (typeof seller === "string") out.seller = FB.clean(seller);
      }
    }
    const og = (n) => FB.meta(doc, n);
    out.title = out.title || og("og:title") || FB.clean((FB.$("h1", doc) || {}).textContent) || FB.clean(doc.title);
    out.description = out.description || og("og:description") || og("description");
    for (const el of FB.$$('meta[property="og:image"], meta[property="og:image:url"]', doc)) out.photos.push(el.getAttribute("content"));
    if (out.price == null) {
      const money = FB.parseMoney(og("product:price:amount") || og("og:price:amount"));
      if (money) { out.price = money.amount; out.currency = og("product:price:currency") || og("og:price:currency") || money.currency; }
    }
    // "iPhone 13 | eBay", "Item - Vinted": the site name is noise in a title.
    out.title = out.title.replace(/\s*[|·–—-]\s*(vinted|ebay|facebook|gumtree|marketplace|cex|webuy)[^|·–—]*$/i, "").trim();
    return out;
  };

  FB.pickAdapter = (url, opts) => {
    let host = "";
    try { host = new URL(url).hostname; } catch (_) { return null; }
    return FB.adapters.find((a) => (!(opts && opts.specificOnly) || !a.generic) && a.match(url, host)) || null;
  };

  // Everything the panel needs from the page, merged: the site adapter wins, the generic reading fills the gaps.
  FB.scrape = () => {
    const adapter = FB.pickAdapter(location.href) || { name: "none", extract: () => ({}) };
    const generic = FB.collectGeneric(document);
    let specific = {};
    let error = "";
    try { specific = adapter.extract(document) || {}; } catch (e) { error = String(e && e.message || e); }
    const pick = (k) => (specific[k] != null && specific[k] !== "" ? specific[k] : generic[k]);
    const photos = FB.cleanPhotos([...(specific.photos || []), ...generic.photos], adapter.upscale);
    const priceMoney = specific.price != null ? { amount: specific.price, currency: specific.currency || generic.currency } : null;
    const price = priceMoney ? priceMoney.amount : generic.price;
    const currency = (priceMoney ? priceMoney.currency : generic.currency) || "";
    return {
      adapter: adapter.name, url: location.href, error,
      title: FB.clean(pick("title")).slice(0, 300),
      price: price == null ? null : price,
      currency,
      postage: specific.postage == null ? null : specific.postage,
      fees: specific.fees == null ? null : specific.fees,
      description: FB.clean(pick("description")).slice(0, 5000),
      seller: FB.clean(pick("seller")).slice(0, 100),
      photos: photos.slice(0, 12),
    };
  };

  // ------------------------------------------------------------------ talking to the bot
  FB.api = async (method, path, body) => {
    if (!(chrome && chrome.runtime && chrome.runtime.id)) {
      return { ok: false, code: "reloaded", error: "The extension was updated. Reload this page and try again." };
    }
    try {
      return (await chrome.runtime.sendMessage({ type: "flipbot:api", method, path, body })) || { ok: false, error: "No answer from the extension." };
    } catch (e) {
      return { ok: false, code: "reloaded", error: "Lost contact with the extension. Reload this page and try again." };
    }
  };

  // ------------------------------------------------------------------ DOM builder (never innerHTML: listing text is untrusted)
  const h = (tag, props, ...kids) => {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "value") el.value = v;
      else if (k === "checked") el.checked = !!v;
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat(Infinity)) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
    return el;
  };
  FB.h = h;

  const CSS = `
    :host { all: initial; }
    * { box-sizing: border-box; }
    .panel { position: fixed; top: 12px; right: 12px; width: 380px; max-width: calc(100vw - 24px); max-height: calc(100vh - 24px);
      overflow: auto; z-index: 2147483647; background: #fff; color: #1c1c1e; border-radius: 12px; font: 13px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif;
      box-shadow: 0 8px 32px rgba(0,0,0,.28), 0 0 0 1px rgba(0,0,0,.08); }
    header { display: flex; align-items: center; gap: 8px; padding: 12px 14px; border-bottom: 1px solid #e5e5ea; position: sticky; top: 0; background: inherit; z-index: 1; }
    header h2 { margin: 0; font-size: 15px; flex: 1; }
    .chip { background: #eef6f0; color: #14622f; border-radius: 99px; padding: 2px 9px; font-size: 11.5px; font-weight: 600; }
    .x { border: 0; background: none; font-size: 20px; line-height: 1; cursor: pointer; color: #636366; padding: 0 4px; }
    .body { padding: 12px 14px 14px; }
    .seg { display: flex; border: 1px solid #c7c7cc; border-radius: 8px; overflow: hidden; margin-bottom: 10px; }
    .seg button { flex: 1; border: 0; background: #fff; padding: 7px 4px; font: inherit; cursor: pointer; color: inherit; }
    .seg button + button { border-left: 1px solid #c7c7cc; }
    .seg button.on { background: #1f8f4e; color: #fff; font-weight: 600; }
    label { display: block; font-weight: 600; margin: 9px 0 3px; font-size: 12px; color: #48484a; }
    label small { font-weight: 400; color: #8e8e93; }
    input[type=text], input[type=number] { width: 100%; padding: 7px 9px; font: inherit; color: inherit; background: #fff; border: 1px solid #c7c7cc; border-radius: 7px; }
    input:focus { outline: 2px solid #1f8f4e55; border-color: #1f8f4e; }
    input.bad { border-color: #d70015; }
    .row { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .total { margin: 10px 0 2px; font-size: 14px; display: flex; justify-content: space-between; }
    .total b { font-size: 16px; }
    .note { font-size: 11.5px; color: #8e8e93; margin-top: 3px; }
    .note.bad { color: #d70015; }
    .banner { border-radius: 8px; padding: 8px 10px; margin: 0 0 8px; font-size: 12.5px; }
    .banner.info { background: #fff6e0; color: #6b4a00; }
    .banner.err { background: #fdecea; color: #8a1c14; }
    .banner.dup { background: #fdecea; color: #8a1c14; }
    .banner button { margin-top: 6px; }
    .thumbs { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 4px; }
    .thumbs img { width: 52px; height: 52px; object-fit: cover; border-radius: 6px; border: 2px solid #1f8f4e; cursor: pointer; }
    .thumbs img.off { opacity: .3; border-color: #c7c7cc; }
    .check { display: flex; align-items: center; gap: 7px; margin: 10px 0 0; font-weight: 500; font-size: 13px; color: inherit; }
    .actions { display: flex; gap: 8px; margin-top: 14px; }
    button.primary, button.secondary { padding: 9px 14px; font: inherit; font-weight: 600; border-radius: 8px; cursor: pointer; border: 0; }
    button.primary { flex: 1; background: #1f8f4e; color: #fff; }
    button.primary:disabled { background: #a8d5b9; cursor: default; }
    button.secondary { background: #e5e5ea; color: #1c1c1e; }
    .foot { margin-top: 10px; font-size: 11px; color: #8e8e93; text-align: right; }
    .foot a { color: inherit; cursor: pointer; text-decoration: underline; }
    .done { text-align: center; padding: 10px 0 4px; }
    .done .big { font-size: 30px; }
    .done .id { font-size: 18px; font-weight: 700; margin: 4px 0; }
    .spin { padding: 26px 0; text-align: center; color: #636366; }
    .btn { background: #1f8f4e; color: #fff; border: 0; border-radius: 99px; padding: 8px 16px; font: 600 14px/1 system-ui, sans-serif; cursor: pointer; box-shadow: 0 2px 8px rgba(0,0,0,.25); }
    .btn:hover { background: #197a42; }
    .sect { margin-top: 10px; padding-top: 8px; border-top: 1px solid #e5e5ea; }
    .sect-title { font-weight: 700; font-size: 11.5px; text-transform: uppercase; letter-spacing: .04em; color: #636366; margin-bottom: 5px; }
    .chipset { display: flex; flex-wrap: wrap; gap: 5px; }
    .cbtn { border: 1px solid #c7c7cc; background: #fff; color: inherit; border-radius: 99px; padding: 4px 10px; font: inherit; font-size: 12px; cursor: pointer; }
    .cbtn.on { background: #c0392b; border-color: #c0392b; color: #fff; font-weight: 600; }
    .cbtn.gamble.on { background: #6c3483; border-color: #6c3483; }
    .cbtn.faceid.on { background: #b9770e; border-color: #b9770e; }
    .cbtn.locked { cursor: default; }
    .battery { display: grid; grid-template-columns: 1fr auto; gap: 8px; align-items: end; }
    .profit { margin-top: 10px; border: 1px solid #d1d1d6; border-radius: 10px; padding: 10px; transition: opacity .15s; }
    .profit.pending { opacity: .55; }
    .prow { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; margin: 4px 0; }
    .prow input { width: 92px; text-align: right; padding: 4px 7px; }
    .mini { font-size: 11px; color: #8e8e93; }
    .mini.right { text-align: right; }
    .result { margin-top: 8px; padding: 9px 10px; border-radius: 8px; font-size: 13.5px; display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }
    .result b { font-size: 18px; white-space: nowrap; }
    .result.good { background: #e3f5e9; color: #14622f; } .result.thin { background: #fff2d9; color: #7a4b00; }
    .result.loss { background: #fde3e0; color: #8a1c14; } .result.gamble { background: #eadcf3; color: #4a1f63; }
    .result.parts { background: #dcebfb; color: #0b4a8a; } .result.locked { background: #e6e6ea; color: #3a3a3c; }
    .pplan { margin-top: 8px; } .pplan b.pos { color: #14622f; } .pplan b.neg { color: #8a1c14; }
    .cbtn.lock.on { background: #3a3a3c; color: #fff; }
    .result.unknown { background: #ececf0; color: #48484a; }
    .payup { margin-top: 6px; font-size: 13px; }
    .notes { margin: 6px 0 0; padding-left: 16px; font-size: 11.5px; color: #8e8e93; }
    .seg.small button { padding: 4px 2px; font-size: 12px; }
    @media (prefers-color-scheme: dark) {
      .sect, .profit { border-color: #38383a; } .sect-title { color: #aeaeb2; } .cbtn { background: #2c2c2e; border-color: #48484a; }
      .result.good { background: #173a24; color: #8fd6a8; } .result.thin { background: #3a2f10; color: #ffd98a; }
      .result.loss { background: #3d1512; color: #ffb4ab; } .result.gamble { background: #2f1d3b; color: #d9b8f0; } .result.parts { background: #12304f; color: #9bc8f5; } .result.locked { background: #2c2c2e; color: #c7c7cc; }
      .pplan b.pos { color: #8fd6a8; } .pplan b.neg { color: #ffb4ab; } .result.unknown { background: #2c2c2e; color: #aeaeb2; }
      .panel { background: #1c1c1e; color: #f2f2f7; box-shadow: 0 8px 32px rgba(0,0,0,.6), 0 0 0 1px rgba(255,255,255,.12); }
      header { border-color: #38383a; } label { color: #aeaeb2; }
      input[type=text], input[type=number] { background: #2c2c2e; border-color: #48484a; }
      .seg, .seg button + button { border-color: #48484a; } .seg button { background: #2c2c2e; }
      button.secondary { background: #3a3a3c; color: #f2f2f7; } .chip { background: #1f3a2a; color: #8fd6a8; }
      .banner.info { background: #3a3000; color: #ffe08a; } .banner.err, .banner.dup { background: #3d1512; color: #ffb4ab; }
    }`;

  // ------------------------------------------------------------------ the "Bought" button
  FB.makeButton = (floating) => {
    const host = h("div", { "data-flipbot-button": "" });
    host.style.cssText = floating
      ? "all:initial;position:fixed;right:16px;bottom:16px;z-index:2147483646;"
      : "all:initial;display:block;margin:12px 0;";
    const root = host.attachShadow({ mode: "open" });
    root.append(h("style", { text: CSS }), h("button", { class: "btn", type: "button", text: "💰 Bought", onclick: () => FB.togglePanel() }));
    return host;
  };

  // ------------------------------------------------------------------ the panel
  let panelHost = null;
  let onKey = null;
  FB.closePanel = () => {
    if (panelHost) { panelHost.remove(); panelHost = null; }
    if (onKey) { document.removeEventListener("keydown", onKey, true); onKey = null; }
  };
  FB.togglePanel = () => { if (panelHost) FB.closePanel(); else FB.openPanel(); };

  const money = (n) => "£" + (Math.round(n * 100) / 100).toFixed(2);
  const num = (v) => { const m = FB.parseMoney(v); return m ? m.amount : 0; };
  const KINDS = [["PHONE", "Phone"], ["PART", "Part"]];

  FB.openPanel = async () => {
    FB.closePanel();
    panelHost = h("div", { "data-flipbot-panel": "" });
    panelHost.style.cssText = "all:initial;";
    const root = panelHost.attachShadow({ mode: "open" });
    const panel = h("div", { class: "panel", role: "dialog", "aria-label": "Log purchase" });
    root.append(h("style", { text: CSS }), panel);
    document.documentElement.append(panelHost);
    onKey = (e) => { if (e.key === "Escape") FB.closePanel(); };
    document.addEventListener("keydown", onKey, true);

    const state = {
      view: "loading", mode: "PHONE", scraped: null, catalog: null, analysis: null, error: null, result: null,
      photos: [], banners: [], dup: null, busy: false,
      fault: {}, board: false, faceId: false, locked: false,   // parts to replace; water/no-power/board gamble; Face ID (unfixable: cuts the sell value); iCloud locked (board no use, parts fine)
      est: null, estError: "", estPending: false, fetching: false,
      touched: { sell: false, repair: false, acq: false },   // true once YOU typed a figure / chose Bought-as (so it isn't overwritten)
      f: { title: "", model: "", storage: "", colour: "", acquisition: "RESALE", price: "", postage: "", imei: "", fault: "",
           notes: "", partType: "", qty: "1", received: false, force: false,
           battery: "", batteryNa: false, channel: "ebay", sellValue: "", repair: "" },
    };
    const refs = {};

    const modelByName = (name) => {
      const n = FB.clean(name).toLowerCase();
      return (state.catalog ? state.catalog.models : []).find((m) => m.name.toLowerCase() === n) || null;
    };

    const header = () => h("header", {},
      h("h2", { text: "Log purchase" }),
      state.analysis ? h("span", { class: "chip", text: state.analysis.site_label }) : null,
      h("button", { class: "x", type: "button", "aria-label": "Close", text: "×", onclick: FB.closePanel }));

    function render() {
      panel.replaceChildren(header(), h("div", { class: "body" }, bodyFor(state.view)));
    }

    function bodyFor(view) {
      if (view === "loading") return h("div", { class: "spin", text: "Reading the listing ..." });
      if (view === "error") return errorView();
      if (view === "done") return doneView();
      return formView();
    }

    function errorView() {
      const e = state.error || {};
      const needsSetup = ["not_configured", "network", "unauthorised", "too_many_attempts", "bad_response"].includes(e.code);
      return h("div", {},
        h("div", { class: "banner err", text: e.error || "Something went wrong." }),
        needsSetup ? h("button", { class: "secondary", type: "button", text: "Open options", onclick: () => chrome.runtime.sendMessage({ type: "flipbot:options" }) }) : null,
        h("button", { class: "secondary", type: "button", style: "margin-left:8px", text: "Try again", onclick: () => FB.openPanel() }));
    }

    function doneView() {
      const r = state.result;
      const lines = [];
      if (r.kind === "PART" && !r.received) lines.push(`Ordered. Run /receive ${r.internal_id} when it arrives.`);
      if (r.kind === "PART" && r.received) lines.push(`In stock: ${r.part_ids.join(", ")}`);
      if (r.kind === "PHONE") lines.push("Its ticket is being opened in your tasks channel.");
      if (r.kind === "PHONE" && r.profit != null) lines.push(`Estimated profit ${signed(Number(r.profit))} (${(verdictText[r.verdict] || "").toLowerCase()}).`);
      if (r.kind === "PHONE" && r.acquisition === "PARTS") lines.push("Test it when it arrives: its ticket then offers to mark it for parts and split its cost over the working parts.");
      if (r.closed_deal_id) lines.push(`Buy-page deal #${r.closed_deal_id} marked as bought.`);
      if (r.photos_queued) lines.push(`${r.photos_queued} photo${r.photos_queued === 1 ? "" : "s"} saving in the background.`);
      return h("div", { class: "done" },
        h("div", { class: "big", text: "✅" }),
        h("div", { class: "id", text: r.internal_id }),
        h("div", { text: r.label }),
        h("div", { class: "note", text: `${money(Number(r.total_paid))} from ${r.site}` }),
        ...lines.map((l) => h("div", { class: "note", text: l })),
        h("div", { class: "actions" }, h("button", { class: "primary", type: "button", text: "Done", onclick: FB.closePanel })));
    }

    function field(label, input, hint) {
      return h("div", {}, h("label", {}, label), input, hint || null);
    }

    function textInput(key, props) {
      const { after, ...attrs } = props || {};
      return h("input", { type: "text", autocomplete: "off", spellcheck: "false", value: state.f[key], ...attrs,
        oninput: (e) => { state.f[key] = e.target.value; if (after) after(); } });
    }

    function total() {
      const price = num(state.f.price), post = num(state.f.postage);
      return state.mode === "PART" ? Math.max(1, parseInt(state.f.qty, 10) || 1) * price + post : price + post;
    }

    function updateModelHints() {
      const m = modelByName(state.f.model);
      if (!refs.modelInput) return;
      refs.modelInput.classList.toggle("bad", !!state.f.model && !m);
      refs.modelNote.className = "note" + (state.f.model && !m ? " bad" : "");
      refs.modelNote.textContent = !state.f.model ? "Pick from the list: the catalog is exact (Pro and Pro Max are different models)."
        : m ? "" : "Not in your catalog. Add it in Discord with /config phone-models add, then reopen this panel.";
      refs.storageList.replaceChildren(...(m ? m.storages : []).map((s) => h("option", { value: s })));
      refs.colourList.replaceChildren(...(m ? m.colours : []).map((c) => h("option", { value: c })));
      if (refs.total) refs.total.textContent = money(total());
      scheduleEstimate();
    }

    // ---------------------------------------------------------------- faults, battery and the profit estimate
    const batteryValue = () => { const n = parseInt(state.f.battery, 10); return Number.isFinite(n) && n > 0 && n <= 100 ? n : null; };
    const batteryBelow = () => (state.catalog && state.catalog.battery_below) || 80;
    const batteryBad = () => { const n = batteryValue(); return n !== null && !state.f.batteryNa && n < batteryBelow(); };
    const tickedParts = () => ((state.catalog && state.catalog.fault_parts) || []).filter((p) => state.fault[p]);
    const anyFault = () => tickedParts().length > 0 || state.board || batteryBad();
    // Resale / Repair follow the ticks and "Buy for parts" follows the bot's recommendation, until you choose one yourself.
    function autoAcquisition() {
      if (state.touched.acq) return;
      state.f.acquisition = state.est && state.est.verdict === "parts" ? "PARTS" : anyFault() ? "REPAIR" : "RESALE";
      for (const [k, btn] of Object.entries(refs.acqBtns || {})) btn.classList.toggle("on", state.f.acquisition === k);
    }
    const verdictText = { good: "Good deal", thin: "Thin margin", loss: "Loss", gamble: "Gamble: can't price the repair", unknown: "No sell value yet",
      parts: "Buy for parts", locked: "Locked: only worth its parts" };
    const signed = (n) => (n < 0 ? "−" : "+") + money(Math.abs(n));

    let estTimer = null;
    let estSeq = 0;
    function scheduleEstimate() {
      clearTimeout(estTimer);
      if (state.mode !== "PHONE") return;
      state.estPending = true;
      updateProfit();
      estTimer = setTimeout(runEstimate, 300);        // wait for you to stop typing
    }

    function estimateBody() {
      const f = state.f;
      const m = modelByName(f.model);
      const body = {
        phone_model_id: m.id, storage: FB.clean(f.storage) || null, price: num(f.price), postage: num(f.postage),
        sell_channel: f.channel, faults: tickedParts(), board_fault: state.board, face_id_broken: state.faceId,
        battery_health: batteryValue(), battery_na: !!f.batteryNa, locked: state.locked,
      };
      if (state.touched.sell && num(f.sellValue) > 0) body.sell_value = num(f.sellValue);
      if (state.touched.repair) body.repair_cost = num(f.repair);
      return body;
    }

    async function runEstimate() {
      if (state.mode !== "PHONE" || !panelHost) return;
      if (!modelByName(state.f.model)) { state.est = null; state.estError = ""; state.estPending = false; updateProfit(); return; }
      const seq = ++estSeq;
      const res = await FB.api("POST", "/ext/v1/estimate", estimateBody());
      if (seq !== estSeq || !panelHost) return;       // a newer one is on its way: ignore this stale answer
      state.estPending = false;
      if (res.ok) { state.est = res; state.estError = ""; }
      else { state.est = null; state.estError = res.error || "Couldn't work out the profit."; }
      updateProfit();
    }

    async function fetchPrice() {
      const m = modelByName(state.f.model);
      if (!m || state.fetching) return;
      state.fetching = true; updateProfit();
      const res = await FB.api("POST", "/ext/v1/price/refresh", { phone_model_id: m.id, storage: FB.clean(state.f.storage) || null });
      state.fetching = false;
      if (!res.ok) { state.banners = state.banners.filter((b) => b.kind !== "err"); state.banners.push({ kind: "err", text: res.error || "Couldn't fetch a price." }); render(); return; }
      await runEstimate();
    }

    // Everything the form shows that depends on the ticked faults / battery, updated in place (no re-render, so typing isn't interrupted).
    function refreshFaultUI() {
      for (const [part, btn] of Object.entries(refs.chips || {})) {
        const locked = part === "Battery" && batteryBad();
        btn.classList.toggle("on", locked || !!state.fault[part]);
        btn.classList.toggle("locked", locked);
        btn.title = locked ? `Battery health is under ${batteryBelow()}%: a new battery is needed` : "";
      }
      if (refs.boardChip) refs.boardChip.classList.toggle("on", state.board);
      if (refs.faceChip) refs.faceChip.classList.toggle("on", state.faceId);
      if (refs.lockChip) refs.lockChip.classList.toggle("on", state.locked);
      if (refs.batteryNote) {
        const n = batteryValue();
        refs.batteryNote.className = "note" + (batteryBad() ? " bad" : "");
        refs.batteryNote.textContent = state.f.batteryNa ? "No reading (often a non-genuine battery): tick Battery if you'll replace it."
          : batteryBad() ? `Under ${batteryBelow()}%: a new battery is added to the repair.`
          : n !== null ? `${batteryBelow()}% or more: fine.` : `Under ${batteryBelow()}% means a new battery is needed.`;
      }
      autoAcquisition();
      scheduleEstimate();
    }

    function faultsSection() {
      const cat = state.catalog;
      refs.chips = {};
      const chips = (cat.fault_parts || []).map((part) => {
        const btn = h("button", { type: "button", class: "cbtn", text: part,
          onclick: () => { if (part === "Battery" && batteryBad()) return; state.fault[part] = !state.fault[part]; refreshFaultUI(); } });
        refs.chips[part] = btn;
        return btn;
      });
      refs.faceChip = h("button", { type: "button", class: "cbtn faceid", text: "Face ID not working",
        title: `Can't be repaired, so no repair cost: the phone just sells for ${cat.face_id_pct || 30}% less`,
        onclick: () => { state.faceId = !state.faceId; refreshFaultUI(); } });
      refs.boardChip = h("button", { type: "button", class: "cbtn gamble", text: "Water / no power / board",
        title: "These can't be priced, so the estimate is marked as a gamble",
        onclick: () => { state.board = !state.board; refreshFaultUI(); } });
      refs.lockChip = h("button", { type: "button", class: "cbtn lock", text: "iCloud / activation locked",
        title: "Can't be sold whole. Its board is no use, but every other part still counts for the buy-for-parts check",
        onclick: () => { state.locked = !state.locked; refreshFaultUI(); } });
      refs.batteryNote = h("div", { class: "note" });
      const naBox = h("input", { type: "checkbox", checked: state.f.batteryNa, onchange: (e) => { state.f.batteryNa = e.target.checked; refreshFaultUI(); } });
      const kidsOut = [
        h("div", { class: "sect-title", text: "Faults (cracked = needs replacing, so not a usable part)" }),
        h("div", { class: "chipset" }, chips, refs.faceChip, refs.boardChip, refs.lockChip),
        h("div", { class: "battery" },
          field("Battery health %", textInput("battery", { inputmode: "numeric", placeholder: "e.g. 87", after: refreshFaultUI })),
          h("label", { class: "check" }, naBox, "No reading")),
        refs.batteryNote,
      ];
      queueMicrotask(() => { refreshFaultUI(); });
      return h("div", { class: "sect" }, kidsOut);
    }

    function buildProfitBox() {
      const f = state.f;
      const p = (refs.p = {});
      p.sellInput = h("input", { type: "text", inputmode: "decimal", value: f.sellValue, placeholder: "0.00",
        oninput: (e) => { f.sellValue = e.target.value; state.touched.sell = FB.clean(e.target.value) !== ""; scheduleEstimate(); } });
      p.repairInput = h("input", { type: "text", inputmode: "decimal", value: f.repair, placeholder: "0.00",
        oninput: (e) => { f.repair = e.target.value; state.touched.repair = FB.clean(e.target.value) !== ""; scheduleEstimate(); } });
      p.sellMini = h("div", { class: "mini" });
      p.fetchBox = h("div");
      p.channelBtns = {};
      const channelRow = h("div", { class: "seg small" }, (state.catalog.sell_channels || []).map((c) => {
        const btn = h("button", { type: "button", class: f.channel === c.id ? "on" : "", text: c.label, onclick: () => {
          f.channel = c.id;
          for (const [id, b] of Object.entries(p.channelBtns)) b.classList.toggle("on", id === c.id);
          try { chrome.storage.local.set({ sellChannel: c.id }); } catch (_) { /* not available: just don't remember it */ }
          scheduleEstimate();
        } });
        p.channelBtns[c.id] = btn;
        return btn;
      }));
      p.costs = h("span"); p.costsMini = h("div", { class: "mini right" });
      p.paid = h("span"); p.repairMini = h("div", { class: "mini right" });
      p.resultLabel = h("span"); p.resultValue = h("b");
      p.result = h("div", { class: "result unknown" }, p.resultLabel, p.resultValue);
      p.payup = h("div", { class: "payup" });
      p.parts = h("div", { class: "pplan" });
      p.notes = h("ul", { class: "notes" });
      p.box = h("div", { class: "profit" },
        h("div", { class: "sect-title", text: "Profit estimate" }),
        h("div", { class: "prow" }, h("span", { text: "Sell value £" }), p.sellInput),
        p.sellMini, p.fetchBox,
        h("div", { class: "mini", style: "margin:6px 0 3px", text: "Sell on" }), channelRow,
        h("div", { class: "prow" }, h("span", { text: "Selling costs" }), p.costs), p.costsMini,
        h("div", { class: "prow" }, h("span", { text: "You pay" }), p.paid),
        h("div", { class: "prow" }, h("span", { text: "Repair £" }), p.repairInput), p.repairMini,
        p.result, p.payup, p.parts, p.notes);
      queueMicrotask(updateProfit);
      return p.box;
    }

    // Fill the profit box from the latest estimate. Only text and classes change: the two inputs are never rebuilt.
    function updateProfit() {
      const p = refs.p;
      if (!p || !p.box) return;
      const f = state.f;
      const est = state.est;
      p.box.classList.toggle("pending", state.estPending);
      const paid = num(f.price) + num(f.postage);
      p.paid.textContent = money(paid);
      if (!est) {
        p.result.className = "result unknown";
        p.resultLabel.textContent = state.estError || (modelByName(f.model) ? "Working it out ..." : "Pick a model to see the profit.");
        p.resultValue.textContent = "";
        for (const el of [p.sellMini, p.costsMini, p.repairMini, p.payup]) el.textContent = "";
        p.parts.replaceChildren();
        p.costs.textContent = "–";
        p.fetchBox.replaceChildren(); p.notes.replaceChildren();
        return;
      }
      if (!state.touched.sell) { p.sellInput.value = est.sell_value.amount || ""; f.sellValue = p.sellInput.value; }
      if (!state.touched.repair) { p.repairInput.value = Number(est.repair.total) > 0 ? est.repair.total : ""; f.repair = p.repairInput.value; }
      const sv = est.sell_value;
      const cut = (a) => `${a.label} (−£${Math.abs(Number(a.amount)).toFixed(2)})`;
      p.sellMini.textContent = !sv.amount ? "No sold-price data for this exact model, storage and Used condition."
        : sv.source === "MANUAL" ? "Your figure, used exactly as typed."
        : `Market £${sv.market} from ${sv.label}` + sv.adjustments.map((a) => " · " + cut(a)).join("");
      const sc = est.selling_costs;
      p.costs.textContent = sc ? "−" + money(Number(sc.total)) : "–";
      p.costsMini.textContent = sc ? `fees £${sc.fees} · postage £${sc.postage} · packaging £${sc.packaging}` : "";
      p.repairMini.textContent = est.repair.overridden ? "entered by you" : (est.repair.basis || (est.repair.parts.length ? "" : "no faults ticked"));

      p.fetchBox.replaceChildren(...(est.sell_value.needs_price ? [
        h("button", { type: "button", class: "secondary", style: "margin:4px 0 2px;padding:6px 10px;font-size:12px", disabled: state.fetching,
          text: state.fetching ? "Fetching from eBay ..." : "Add to watchlist & fetch price", onclick: fetchPrice }),
        h("div", { class: "mini", text: "The buy page will also watch this model for deals." }),
      ] : []));

      if (paid <= 0) {
        p.result.className = "result unknown";
        p.resultLabel.textContent = "Enter what you're paying to see the profit.";
        p.resultValue.textContent = "";
        p.payup.textContent = "";
      } else {
        p.result.className = "result " + est.verdict;
        p.resultLabel.textContent = verdictText[est.verdict] + (est.roi_pct != null ? ` · ROI ${est.roi_pct}%` : "");
        p.resultValue.textContent = est.profit != null ? signed(Number(est.profit)) : "";
        p.payup.textContent = est.pay_up_to ? `Pay up to ${money(Number(est.pay_up_to.total))} all-in (item ${money(Number(est.pay_up_to.item))}) for ` +
          `£${est.thresholds.min_profit} profit and ${est.thresholds.min_roi}% ROI.` : "";
      }
      p.parts.replaceChildren(...partsPlanRows(est, paid));
      autoAcquisition();
      p.notes.replaceChildren(...est.notes.map((n) => h("li", { text: n })));
    }

    // "Buy for parts": how many of its working parts your other phones are waiting for, and what that's worth.
    function partsPlanRows(est, paid) {
      const pp = est.parts_plan;
      if (!pp || paid <= 0) return [];
      const rec = !!pp.recommended;
      if (!rec && !pp.needed && !state.locked && state.f.acquisition !== "PARTS") return [];
      const needed = pp.lines.filter((l) => l.working && l.needed_by.length);
      const gone = pp.lines.filter((l) => !l.working);
      const rows = [
        h("div", { class: "sect-title", text: rec ? "🔵 Buy for parts" : "Parts check" }),
        h("div", { class: "prow" }, h("span", { text: `${pp.needed} of ${pp.working} working parts needed` }), h("b", { text: `${pp.needed_pct}%` })),
        h("div", { class: "mini", text: pp.needed_enough ? `More than ${pp.min_needed_pct}%: enough of them are wanted.` : `It needs more than ${pp.min_needed_pct}% of its working parts to be wanted.` }),
        h("div", { class: "prow" }, h("span", { text: "Those parts save you" }), h("b", { text: money(Number(pp.needed_value) - Number(pp.haircut)) })),
        h("div", { class: "prow" }, h("span", { text: `Each working part costs you (${money(Number(pp.total_cost))} ÷ ${pp.working})` }), h("b", { text: money(Number(pp.per_part)) })),
        h("div", { class: "prow" }, h("span", { text: "Profit as parts" }), h("b", { class: Number(pp.profit) >= 0 ? "pos" : "neg", text: signed(Number(pp.profit)) + (pp.roi_pct != null ? ` · ROI ${pp.roi_pct}%` : "") })),
      ];
      if (needed.length) rows.push(h("div", { class: "mini", text: "Needed: " + needed.map((l) => `${l.part} → ${l.needed_by[0]}`).join(", ") }));
      if (gone.length) rows.push(h("div", { class: "mini", text: "Not counted: " + gone.map((l) => l.part).join(", ") }));
      if (pp.pay_up_to && Number(pp.pay_up_to.total) > 0) rows.push(h("div", { class: "payup", text: `For parts, pay up to ${money(Number(pp.pay_up_to.total))} all-in (item ${money(Number(pp.pay_up_to.item))}).` }));
      return rows;
    }

    function formView() {
      const cat = state.catalog;
      const f = state.f;
      refs.storageList = h("datalist", { id: "fb-storage" });
      refs.colourList = h("datalist", { id: "fb-colour" });
      refs.modelNote = h("div", { class: "note" });
      refs.total = h("b", { text: money(total()) });
      refs.modelInput = textInput("model", { list: "fb-models", placeholder: "e.g. iPhone 13 Pro", after: updateModelHints });
      const upd = () => { refs.total.textContent = money(total()); scheduleEstimate(); };
      const isPart = state.mode === "PART";
      const isPhone = state.mode === "PHONE";

      const banners = [];
      for (const b of state.banners) banners.push(h("div", { class: "banner " + b.kind, text: b.text }));
      if (state.dup && !f.force) {
        const d = state.dup;
        banners.push(h("div", { class: "banner dup" },
          `Already logged${d.internal_id ? " as " + d.internal_id : ""}${d.source === "buy-page" ? " (bought from a buy-page card)" : ""}.`,
          h("div", {}, h("button", { class: "secondary", type: "button", text: "Log it again anyway", onclick: () => { f.force = true; render(); } }))));
      }

      const kids = [
        ...banners,
        h("div", { class: "seg", role: "tablist" }, KINDS.map(([k, label]) =>
          h("button", { type: "button", class: state.mode === k ? "on" : "", text: label, onclick: () => { state.mode = k; render(); } }))),
        field("Listing", textInput("title", {}), null),
        h("datalist", { id: "fb-models" }, (cat.models || []).map((m) => h("option", { value: m.name }))),
        h("datalist", { id: "fb-parts" }, (cat.part_types || []).map((p) => h("option", { value: p }))),
        refs.storageList, refs.colourList,
        field(isPart ? "Fits model" : "Model", refs.modelInput, refs.modelNote),
      ];
      if (isPart) kids.push(field("Part", textInput("partType", { list: "fb-parts", placeholder: "Screen, Battery ..." })));
      if (!isPart) kids.push(h("div", { class: "row" },
        field("Storage", textInput("storage", { list: "fb-storage", placeholder: "256GB", after: scheduleEstimate })),
        field("Colour", textInput("colour", { list: "fb-colour" }))));
      else kids.push(field(h("span", {}, "Colour ", h("small", { text: "(optional)" })), textInput("colour", { list: "fb-colour" })));

      refs.acqBtns = {};
      if (isPhone) kids.push(h("div", {}, h("label", {}, "Bought as"), h("div", { class: "seg" },
        [["RESALE", "Resale"], ["REPAIR", "Repair"], ["PARTS", "For parts"]].map(([k, label]) => {
          const btn = h("button", { type: "button", class: f.acquisition === k ? "on" : "", text: label, onclick: () => {
            f.acquisition = k; state.touched.acq = true;           // you chose: stop switching it for you
            for (const [id, b] of Object.entries(refs.acqBtns)) b.classList.toggle("on", id === k);
          } });
          refs.acqBtns[k] = btn;
          return btn;
        }))));

      kids.push(h("div", { class: "row" },
        field(isPart ? "Price each (£)" : "Item price (£)", textInput("price", { inputmode: "decimal", after: upd })),
        field(isPart ? "Postage (£)" : "Postage & fees (£)", textInput("postage", { inputmode: "decimal", after: upd }))));
      if (isPart) kids.push(h("div", { class: "row" },
        field("Quantity", textInput("qty", { inputmode: "numeric", after: upd })),
        h("label", { class: "check" }, h("input", { type: "checkbox", checked: f.received, onchange: (e) => { f.received = e.target.checked; } }), "Already received")));
      kids.push(h("div", { class: "total" }, h("span", { text: "Total paid" }), refs.total));
      if (isPhone) kids.push(faultsSection(), buildProfitBox());

      if (isPhone) kids.push(field(h("span", {}, "IMEI ", h("small", { text: "(optional)" })), textInput("imei", { inputmode: "numeric" })));
      if (!isPart) kids.push(field(h("span", {}, isPhone ? "Fault " : "What's wrong with it ", h("small", { text: "(optional)" })), textInput("fault", {})));
      kids.push(field(h("span", {}, "Notes ", h("small", { text: "(optional)" })), textInput("notes", {})));

      if (state.photos.length) {
        const on = state.photos.filter((p) => p.on).length;
        kids.push(h("div", {}, h("label", {}, `Photos to save (${on}, the first 6 are kept)`),
          h("div", { class: "thumbs" }, state.photos.map((p) => h("img", {
            src: p.url, alt: "", class: p.on ? "" : "off", referrerpolicy: "no-referrer",
            onclick: (e) => { p.on = !p.on; e.target.classList.toggle("off", !p.on); },
          })))));
      }

      const needsForce = state.dup && !f.force;
      kids.push(h("div", { class: "actions" },
        h("button", { class: "primary", type: "button", disabled: state.busy || needsForce, text: state.busy ? "Saving ..." : "Log purchase", onclick: submit }),
        h("button", { class: "secondary", type: "button", text: "Cancel", onclick: FB.closePanel })));
      kids.push(h("div", { class: "foot" }, h("a", { text: "Copy debug info", onclick: copyDebug })));
      queueMicrotask(updateModelHints);
      return kids;
    }

    function copyDebug() {
      const s = state.scraped || {};
      const info = { version: FB.version, page: s.url, adapter: s.adapter, adapterError: s.error, title: s.title, price: s.price,
        currency: s.currency, postage: s.postage, fees: s.fees, seller: s.seller, descriptionStart: (s.description || "").slice(0, 200),
        photos: (s.photos || []).length, suggestion: state.analysis && state.analysis.suggestion };
      navigator.clipboard.writeText(JSON.stringify(info, null, 2)).catch(() => {});
    }

    function buildPayload() {
      const f = state.f;
      const s = state.scraped;
      const m = modelByName(f.model);
      const kind = state.mode;
      const body = {
        kind, url: s.url, title: FB.clean(f.title).slice(0, 300), description: s.description, seller: s.seller,
        phone_model_id: m ? m.id : null, colour: FB.clean(f.colour) || null, price: num(f.price), postage: num(f.postage),
        notes: FB.clean(f.notes) || null, photos: state.photos.filter((p) => p.on).map((p) => p.url), force: !!f.force, adapter: s.adapter,
      };
      if (kind !== "PART") { body.storage = FB.clean(f.storage) || null; body.fault = FB.clean(f.fault) || null; }
      if (kind === "PHONE") {
        body.acquisition = f.acquisition; body.imei = FB.clean(f.imei) || null;
        // what the profit estimate was based on: the bot recomputes it and keeps it with the phone
        body.sell_channel = f.channel; body.faults = tickedParts(); body.board_fault = state.board;
        body.battery_health = batteryValue(); body.battery_na = !!f.batteryNa; body.face_id_broken = state.faceId; body.locked = state.locked;
        if (state.touched.sell && num(f.sellValue) > 0) body.sell_value = num(f.sellValue);
        if (state.touched.repair) body.repair_cost = num(f.repair);
      }
      if (kind === "PART") {
        body.part_type = FB.clean(f.partType); body.quantity = Math.max(1, parseInt(f.qty, 10) || 1); body.received = !!f.received;
      }
      return body;
    }

    function validate() {
      const f = state.f;
      if (!modelByName(f.model)) return "Pick the model from the list (it must be one in your catalog).";
      if (state.mode === "PART" && !FB.clean(f.partType)) return "Say which part this is (Screen, Battery ...).";
      if (num(f.price) + num(f.postage) <= 0) return "Enter what you paid: the price can't be £0.";
      return "";
    }

    async function submit() {
      if (state.busy) return;
      state.banners = state.banners.filter((b) => b.kind !== "err");
      const problem = validate();
      if (problem) { state.banners.push({ kind: "err", text: problem }); render(); return; }
      state.busy = true; render();
      const res = await FB.api("POST", "/ext/v1/import", buildPayload());
      state.busy = false;
      if (res.ok) { state.result = res; state.view = "done"; render(); return; }
      if (res.code === "duplicate") { state.dup = res.existing || {}; state.f.force = false; }
      else if (res.code === "unknown_model") state.banners.push({ kind: "err", text: `${res.error} ${res.hint || ""}`.trim() });
      else if (["not_configured", "network", "unauthorised", "too_many_attempts", "reloaded", "bad_response"].includes(res.code)) {
        state.error = res; state.view = "error"; render(); return;
      } else state.banners.push({ kind: "err", text: res.error || "The bot refused that." });
      render();
    }

    // ---------------------------------------------------------------- open: read the page, ask the bot, prefill
    render();
    const scraped = FB.scrape();
    state.scraped = scraped;
    const [catalog, analysis] = await Promise.all([
      FB.api("GET", "/ext/v1/catalog"),
      FB.api("POST", "/ext/v1/analyse", { url: scraped.url, title: scraped.title, description: scraped.description }),
    ]);
    if (!panelHost) return;                                   // closed while loading
    const failed = !catalog.ok ? catalog : !analysis.ok ? analysis : null;
    if (failed) { state.error = failed; state.view = "error"; render(); return; }
    state.catalog = catalog; state.analysis = analysis;

    const sug = analysis.suggestion || {};
    state.mode = sug.kind || "PHONE";
    const f = state.f;
    f.title = scraped.title;
    f.model = sug.model || ""; f.storage = sug.storage || ""; f.colour = sug.colour || "";
    f.acquisition = sug.acquisition === "REPAIR" ? "REPAIR" : "RESALE";   // "For parts" is chosen for you once the bot recommends it
    f.partType = sug.part_type || "";
    f.price = scraped.price != null ? String(scraped.price) : "";
    const post = (scraped.postage || 0) + (scraped.fees || 0);
    f.postage = scraped.postage != null || scraped.fees != null ? String(Math.round(post * 100) / 100) : "";
    state.photos = scraped.photos.map((url) => ({ url, on: true }));
    state.dup = analysis.duplicate || null;
    // Faults the listing text mentions, read by the same scanner the buy page uses. Only a starting point: tick or untick freely.
    const hints = analysis.fault_hints || {};
    for (const part of hints.parts || []) if ((catalog.fault_parts || []).includes(part)) state.fault[part] = true;
    if (hints.battery_health) f.battery = String(hints.battery_health);
    if (hints.face_id) state.faceId = true;
    if (hints.locked) {
      state.locked = true;
      state.banners.push({ kind: "info", text: "The listing says it's iCloud / activation locked. It can't be sold whole; the panel checks whether its parts are worth it." });
    }
    if (hints.board_reason) {
      state.board = true;
      state.banners.push({ kind: "info", text: `The listing mentions ${hints.board_reason}. That can't be priced, so this is a gamble.` });
    }
    if (anyFault()) f.acquisition = "REPAIR";
    try {
      const saved = await chrome.storage.local.get({ sellChannel: "ebay" });
      if ((catalog.sell_channels || []).some((c) => c.id === saved.sellChannel)) f.channel = saved.sellChannel;
    } catch (_) { /* storage unavailable: default to eBay */ }
    for (const flag of sug.flags || []) state.banners.push({ kind: "info", text: flag });
    if (scraped.currency && scraped.currency !== "GBP") state.banners.push({ kind: "info", text: `The listing price looks like ${scraped.currency}, not £. Check it.` });
    if (scraped.price == null) state.banners.push({ kind: "info", text: "Couldn't read the price from this page: type it in." });
    if (scraped.postage == null) state.banners.push({ kind: "info", text: "Postage not found: add it if you paid any." });
    state.view = "form";
    render();
  };
})();

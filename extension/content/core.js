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
    @media (prefers-color-scheme: dark) {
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
  const KINDS = [["PHONE", "Phone"], ["PART", "Part"], ["DONOR", "Donor"]];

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
      f: { title: "", model: "", storage: "", colour: "", acquisition: "RESALE", price: "", postage: "", imei: "", fault: "",
           notes: "", partType: "", qty: "1", received: false, force: false },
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
      if (r.kind === "DONOR") lines.push("Run /teardown when it arrives.");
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
    }

    function formView() {
      const cat = state.catalog;
      const f = state.f;
      refs.storageList = h("datalist", { id: "fb-storage" });
      refs.colourList = h("datalist", { id: "fb-colour" });
      refs.modelNote = h("div", { class: "note" });
      refs.total = h("b", { text: money(total()) });
      refs.modelInput = textInput("model", { list: "fb-models", placeholder: "e.g. iPhone 13 Pro", after: updateModelHints });
      const upd = () => { refs.total.textContent = money(total()); };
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
        field("Storage", textInput("storage", { list: "fb-storage", placeholder: "256GB" })),
        field("Colour", textInput("colour", { list: "fb-colour" }))));
      else kids.push(field(h("span", {}, "Colour ", h("small", { text: "(optional)" })), textInput("colour", { list: "fb-colour" })));

      if (isPhone) kids.push(h("div", {}, h("label", {}, "Bought as"), h("div", { class: "seg" },
        [["RESALE", "Resale"], ["REPAIR", "Repair"]].map(([k, label]) =>
          h("button", { type: "button", class: f.acquisition === k ? "on" : "", text: label, onclick: () => { f.acquisition = k; render(); } })))));

      kids.push(h("div", { class: "row" },
        field(isPart ? "Price each (£)" : "Item price (£)", textInput("price", { inputmode: "decimal", after: upd })),
        field(isPart ? "Postage (£)" : "Postage & fees (£)", textInput("postage", { inputmode: "decimal", after: upd }))));
      if (isPart) kids.push(h("div", { class: "row" },
        field("Quantity", textInput("qty", { inputmode: "numeric", after: upd })),
        h("label", { class: "check" }, h("input", { type: "checkbox", checked: f.received, onchange: (e) => { f.received = e.target.checked; } }), "Already received")));
      kids.push(h("div", { class: "total" }, h("span", { text: "Total paid" }), refs.total));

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
      if (kind === "PHONE") { body.acquisition = f.acquisition; body.imei = FB.clean(f.imei) || null; }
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
    f.acquisition = sug.acquisition === "REPAIR" ? "REPAIR" : "RESALE";
    f.partType = sug.part_type || "";
    f.price = scraped.price != null ? String(scraped.price) : "";
    const post = (scraped.postage || 0) + (scraped.fees || 0);
    f.postage = scraped.postage != null || scraped.fees != null ? String(Math.round(post * 100) / 100) : "";
    state.photos = scraped.photos.map((url) => ({ url, on: true }));
    state.dup = analysis.duplicate || null;
    for (const flag of sug.flags || []) state.banners.push({ kind: "info", text: flag });
    if (scraped.currency && scraped.currency !== "GBP") state.banners.push({ kind: "info", text: `The listing price looks like ${scraped.currency}, not £. Check it.` });
    if (scraped.price == null) state.banners.push({ kind: "info", text: "Couldn't read the price from this page: type it in." });
    if (scraped.postage == null) state.banners.push({ kind: "info", text: "Postage not found: add it if you paid any." });
    state.view = "form";
    render();
  };
})();

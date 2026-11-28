// Facebook Marketplace: https://www.facebook.com/marketplace/item/<id>
// Facebook's markup is obfuscated and changes constantly, so this leans on the page's own metadata and on
// finding the price *near the heading* instead of by class name. Expect to correct fields in the panel.
(() => {
  const FB = window.__flipbot;
  const PRICE_ONLY = /^\s*(?:£|GBP)\s?\d[\d,]*(?:\.\d{2})?\s*$/;

  function heading(doc) {
    return FB.firstEl(doc, ['[role="dialog"] h1', '[role="main"] h1', "h1"]);
  }
  function priceNear(h1) {
    let node = h1;
    for (let depth = 0; node && depth < 7; depth += 1, node = node.parentElement) {
      for (const span of FB.$$("span", node)) {
        if (span.children.length === 0 && PRICE_ONLY.test(span.textContent)) return FB.parseMoney(span.textContent);
      }
    }
    return null;
  }

  FB.adapters.push({
    name: "facebook",
    match: (_url, host) => /(^|\.)facebook\.com$/.test(host),
    isListing: (url) => /^\/marketplace\/item\/\d+/.test(new URL(url).pathname),
    extract(doc) {
      const out = {};
      const h1 = heading(doc);
      if (h1) {
        out.title = FB.clean(h1.textContent);
        const price = priceNear(h1);
        if (price) { out.price = price.amount; out.currency = price.currency || "GBP"; }
      }
      out.seller = FB.firstText(doc, ['a[href*="/marketplace/profile/"]', 'a[href*="/profile.php"] span']);
      const root = FB.firstEl(doc, ['[role="dialog"]', '[role="main"]']) || doc.body;
      out.photos = FB.$$("img", root)
        .filter((i) => /scontent|fbcdn/.test(i.src || "") && (i.naturalWidth || i.width || 0) >= 200)
        .map((i) => i.currentSrc || i.src);
      return out;
    },
    mount(doc) {
      const h1 = heading(doc);
      return h1 ? h1.parentElement || h1 : null;
    },
  });
})();

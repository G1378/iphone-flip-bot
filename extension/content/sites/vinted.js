// Vinted item pages: https://www.vinted.co.uk/items/<id>-<slug>
// Vinted marks its elements with data-testid attributes; those are far steadier than its CSS class names.
(() => {
  const FB = window.__flipbot;
  const money = (re, text) => { const m = text.match(re); return m ? Number(m[1]) : null; };
  FB.adapters.push({
    name: "vinted",
    match: (_url, host) => /(^|\.)vinted\.[a-z.]+$/.test(host),
    isListing: (url) => /^\/items\/\d+/.test(new URL(url).pathname),
    extract(doc) {
      const out = {};
      out.title = FB.firstText(doc, ['[data-testid="item-title"]', '[data-testid="item-page-summary-plugin"] h1', "h1"]);
      const priceEl = FB.firstEl(doc, ['[data-testid="item-price"]', '[data-testid="item-price"] p']);
      const price = priceEl && FB.parseMoney(priceEl.textContent);
      if (price) { out.price = price.amount; out.currency = price.currency || "GBP"; }
      out.description = FB.firstText(doc, ['[data-testid="item-description"]', '[itemprop="description"]']);
      out.seller = FB.firstText(doc, ['[data-testid="profile-username"]', 'a[href*="/member/"] span', 'a[href*="/member/"]']);
      // Postage and Buyer Protection are shown as text next to the price, with no stable hook: read them from the words.
      const scope = FB.$("main", doc) || doc.body;
      const text = FB.clean(scope ? scope.innerText || scope.textContent : "");
      const post = money(/(?:postage|delivery|shipping)[^£\d]{0,40}£\s?(\d+(?:\.\d{1,2})?)/i, text);
      if (post != null) out.postage = post;
      else if (/free (?:postage|delivery|shipping)/i.test(text)) out.postage = 0;
      const fee = money(/buyer protection[^£\d]{0,40}£\s?(\d+(?:\.\d{1,2})?)/i, text);
      if (fee != null) out.fees = fee;
      out.photos = FB.$$('[data-testid*="photo"] img, [data-testid*="gallery"] img, img[src*="vinted.net"]', doc)
        .map((i) => i.currentSrc || i.src || i.getAttribute("data-src"));
      return out;
    },
    mount(doc) {
      const el = FB.firstEl(doc, ['[data-testid="item-price"]']);
      return el ? el.parentElement || el : null;
    },
  });
})();

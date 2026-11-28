// Gumtree ad pages: https://www.gumtree.com/p/<category>/<slug>/<id>
(() => {
  const FB = window.__flipbot;
  FB.adapters.push({
    name: "gumtree",
    match: (_url, host) => /(^|\.)gumtree\.com$/.test(host),
    isListing: (url) => /^\/p\/.+\/\d{6,}\/?$/.test(new URL(url).pathname),
    extract(doc) {
      const out = {};
      out.title = FB.firstText(doc, ['[data-q="vip-title"]', "h1"]);
      const price = FB.parseMoney(FB.firstText(doc, ['[data-q="ad-price"]', '[itemprop="price"]']));
      if (price) { out.price = price.amount; out.currency = price.currency || "GBP"; }
      out.description = FB.firstText(doc, ['[data-q="ad-description"]', '[itemprop="description"]']);
      out.seller = FB.firstText(doc, ['[data-q="seller-name"]', '[data-q="seller-name"] a']);
      out.photos = FB.$$('[data-q="gallery"] img, [data-q="vip-gallery"] img, [data-q="gallery-image"] img', doc)
        .map((i) => i.currentSrc || i.src || i.getAttribute("data-src"));
      return out;
    },
    mount(doc) {
      const el = FB.firstEl(doc, ['[data-q="ad-price"]']);
      return el ? el.parentElement || el : null;
    },
  });
})();

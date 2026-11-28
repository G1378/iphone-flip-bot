// eBay item pages: https://www.ebay.co.uk/itm/<id>
(() => {
  const FB = window.__flipbot;
  FB.adapters.push({
    name: "ebay",
    match: (_url, host) => /(^|\.)ebay\.[a-z.]+$/.test(host),
    isListing: (url) => /^\/itm\//.test(new URL(url).pathname),
    extract(doc) {
      const out = {};
      out.title = FB.firstText(doc, [".x-item-title__mainTitle", '[data-testid="x-item-title"] h1', "h1.x-item-title", "h1"]);
      const priceEl = FB.firstEl(doc, ['[data-testid="x-price-primary"]', ".x-price-primary", "#prcIsum"]);
      const price = priceEl && FB.parseMoney(priceEl.textContent);
      if (price) { out.price = price.amount; out.currency = price.currency || "GBP"; }
      const ship = FB.firstEl(doc, ['[data-testid="ux-labels-values-shipping"]', ".ux-labels-values--shipping", "#fshippingCost"]);
      if (ship) {
        const t = FB.clean(ship.textContent);
        if (FB.isFree(t)) out.postage = 0;
        else { const m = FB.parseMoney(t.replace(/^.*?(?:postage|delivery|shipping)[: ]*/i, "")); if (m) out.postage = m.amount; }
      }
      // What the seller said about condition plus the item specifics (storage, colour, network lock ...) feed the guess.
      const bits = [
        FB.firstText(doc, [".x-item-condition-text", '[data-testid="x-item-condition"]']),
        FB.firstText(doc, ['[data-testid="x-about-this-item"]', ".x-about-this-item", ".ux-layout-section--features", "#viTabs_0_is"]),
      ].filter(Boolean);
      out.description = bits.join(". ").slice(0, 2500);
      out.seller = FB.firstText(doc, ['[data-testid="x-sellercard-atf"] a span', ".x-sellercard-atf__info__about-seller a span", ".ux-seller-section__item--seller a"]);
      out.photos = FB.$$('.ux-image-carousel-item img, [data-testid="ux-image-carousel"] img, #icImg', doc)
        .map((i) => i.getAttribute("data-zoom-src") || i.getAttribute("data-src") || i.currentSrc || i.src);
      return out;
    },
    upscale: (u) => u.replace(/\/s-l\d+\.(jpg|jpeg|png|webp)/i, "/s-l1600.$1"),
    mount(doc) {
      const el = FB.firstEl(doc, ['[data-testid="x-price-section"]', ".x-price-section", '[data-testid="x-price-primary"]', ".x-price-primary"]);
      return el || null;
    },
  });
})();

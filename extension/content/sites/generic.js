// CeX, plus the catch-all used by the toolbar button on any other site (Back Market, Amazon, a repair-parts shop ...).
// Both rely only on the page's own product data (JSON-LD / Open Graph), so there are no selectors to go stale.
(() => {
  const FB = window.__flipbot;
  FB.adapters.push({
    name: "cex",
    match: (_url, host) => /(^|\.)webuy\.com$/.test(host),
    isListing: (url) => /product-detail/.test(new URL(url).pathname),
    extract() { return {}; },
    mount(doc) {
      const h1 = FB.$("h1", doc);
      return h1 ? h1.parentElement || h1 : null;
    },
  });
  FB.adapters.push({
    name: "generic", generic: true,
    match: () => true,
    isListing: () => true,
    extract() { return {}; },
    mount: () => null,
  });
})();

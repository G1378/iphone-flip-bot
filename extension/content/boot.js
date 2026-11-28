// Runs on the supported marketplaces: puts the Bought button on listing pages and keeps it there as the
// single-page app navigates. Also answers the toolbar button.
(() => {
  const FB = window.__flipbot;
  if (!FB || FB.booted) return;
  FB.booted = true;

  chrome.runtime.onMessage.addListener((msg) => {
    if (msg && msg.type === "flipbot:open") FB.togglePanel();
  });

  let button = null;
  let lastHref = "";
  let attempts = 0;
  const remove = () => { if (button) { button.remove(); button = null; } };

  function tick() {
    if (location.href !== lastHref) {            // navigated (these sites don't reload the page between listings)
      remove(); FB.closePanel(); attempts = 0; lastHref = location.href;
    }
    const adapter = FB.pickAdapter(location.href, { specificOnly: true });
    let listing = false;
    try { listing = !!adapter && adapter.isListing(location.href); } catch (_) { /* odd URL */ }
    if (!listing) { remove(); return; }
    if (button && button.isConnected) return;
    let anchor = null;
    try { anchor = adapter.mount(document); } catch (_) { /* fall through to floating */ }
    if (anchor) {
      button = FB.makeButton(false);
      anchor.after(button);
    } else if (++attempts >= 6) {                // the page may still be drawing: wait a few ticks before floating
      button = FB.makeButton(true);
      document.documentElement.append(button);
    }
  }
  setInterval(tick, 800);
  tick();
})();

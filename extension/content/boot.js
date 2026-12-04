// Runs on the supported marketplaces: puts the Bought button on listing pages and keeps it there as the
// single-page app navigates. Also answers the toolbar button.
//
// There must only ever be ONE button on a page. Two scripts can briefly share a page: after you reload the extension
// the old copy of this script keeps running in tabs that were already open (Chrome can't stop it), next to the new one
// that gets injected. So this never trusts its own bookkeeping: it looks at the page, keeps one button, removes any
// others, and an orphaned copy (one whose extension has been reloaded) removes its own button and stops.
(() => {
  const FB = window.__flipbot;
  if (!FB || FB.booted) return;
  FB.booted = true;

  const alive = () => { try { return !!(chrome.runtime && chrome.runtime.id); } catch (_) { return false; } };

  try {
    chrome.runtime.onMessage.addListener((msg) => {
      if (msg && msg.type === "flipbot:open") FB.togglePanel();
    });
  } catch (_) { /* extension already gone */ }

  let button = null;
  let lastHref = "";
  let attempts = 0;
  let timer = null;
  const buttonsOnPage = () => FB.$$("[data-flipbot-button]", document);
  const remove = () => { if (button) { button.remove(); button = null; } };

  function tick() {
    if (!alive()) {                              // this copy belongs to an extension that was reloaded or removed: step aside
      clearInterval(timer);
      remove();
      FB.closePanel();
      return;
    }
    if (location.href !== lastHref) {            // navigated (these sites don't reload the page between listings)
      remove(); FB.closePanel(); attempts = 0; lastHref = location.href;
    }
    const adapter = FB.pickAdapter(location.href, { specificOnly: true });
    let listing = false;
    try { listing = !!adapter && adapter.isListing(location.href); } catch (_) { /* odd URL */ }
    if (!listing) { remove(); return; }

    const existing = buttonsOnPage();
    if (existing.length > 1) existing.slice(1).forEach((n) => n.remove());     // never more than one
    if (existing.length >= 1) { button = button && button.isConnected ? button : existing[0]; return; }
    button = null;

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
  timer = setInterval(tick, 800);
  tick();
})();

# Browser extension: the "Bought" button

A Chrome extension that adds a **💰 Bought** button under a listing on Vinted, eBay, Facebook Marketplace,
Gumtree and CeX (and, through the toolbar icon, any other site that sells phones or parts). Press it, check
the prefilled form, and the purchase is recorded in the bot exactly as if you had used `/buy`.

```
Chrome on your PC  ──►  http://<pi>:8787  ──►  the bot's services  ──►  Postgres
 (button + panel)        (API inside the bot)   (same code as /buy)
```

## What it does

| You bought | Panel tab | What the bot creates |
|---|---|---|
| A phone to resell or repair | **Phone** | A phone (`IP-…`) via the same function as `/buy`. Status `PURCHASED`. |
| A phone you will pull apart for parts | **Phone**, plan **For parts** | An ordinary phone (`IP-…`) whose plan is *parts*. Test it, then mark it for parts (see [HARVEST.md](HARVEST.md)). The panel picks this plan for you when it recommends it. |
| Parts | **Part** | A parts order (`PO-…`) in **Ordered** state. Run `/receive PO-…` when it arrives and the parts appear in stock. Tick **Already received** if you have it in hand and the stock is created straight away. |

- **Prefilled, never blind.** The panel reads title, price, postage, photos and seller from the page, then the bot
  guesses model, storage, colour, resale/repair and phone/part from the title. Everything is editable.
- **Exact models only.** The model list is your catalog. A model that isn't in it is blocked: add it in Discord with
  `/config phone-models add`, then reopen the panel (same rule as `/buy`).
- **Duplicates are caught.** A listing is identified by its marketplace id, not its web address, so tracking links,
  slugs and `vinted.co.uk` / `vinted.fr` all count as the same listing. It also catches listings you already
  bought from a buy-page card. You can still log it again deliberately.
- **Buy-page cards are closed.** If the listing is a pending deal card, pressing Bought closes the card (one phone,
  not two) and the Discord card updates.
- **A ticket is opened, exactly like `/buy`.** A phone from the extension gets the same automatic ticket as one
  bought in Discord ("Run the tests", then swap parts, prep, list, ship ...). The bot runs its ticket engine the
  moment you press **Log purchase**, so the ticket is in `#tasks` straight away instead of up to 20 seconds later.
- **Discord confirmation.** Each import posts a ✅ message in `#inventory` (phones) or
  `#repairs` (part orders), falling back to `#notifications`. For a phone it names the ticket
  (`🎫 TK-000012 … in #tasks`). Part orders don't get their own ticket, but the engine still runs
  because a new order or received stock can change what other phones are waiting for.
- **Source kept.** The listing URL, a copy of what the listing said (they vanish once sold) and the price are stored
  against the item. The listing URL is also in the item's notes.

### Saved photos

Up to `EXTENSION_PHOTOS_PER_LISTING` (6) photos are saved on the Pi in the `listing_photos` Docker volume, at
`/data/listing_photos/<id>/01.jpg …`. They are deleted automatically (checked every 6 hours):

- **Phone:** when it is sold (status `SOLD`, `SHIPPED` or `COMPLETE`) or `SCRAPPED`.
- **Phone bought for parts:** when every working part has been pulled (status `HARVESTED`), as well as when it is sold.
- **Parts order:** `EXTENSION_PART_PHOTO_DAYS` (30) days after it is received, or straight away if cancelled.

Only the files go. The URL, listing text and price stay for good, so duplicate detection keeps working.
View them with `docker compose cp bot:/data/listing_photos/IP-000123 .`.

## Profit estimate (Phone tab)

The panel shows what you'd make before you commit:

```
profit = sell value - selling costs - what you pay (item + postage + fees) - repair cost
ROI    = profit / (what you pay + repair cost)
```

| Part | Where it comes from |
|---|---|
| **Sell value** | The latest sold price in your `/pricing` data for that **exact model, that exact storage, in Used condition**, and nothing else: no model-wide price, no default price, never a "for parts" price. **10% is then taken off** as a safety margin. No data for that storage means no profit is shown (it asks you to fetch a price or type one). A figure you type yourself is used exactly as typed. |
| **Face ID not working** | Its own button. It can't be repaired, so there's no repair cost: the sell value drops by a further **30%**. It's recorded on the phone as a known, accepted fault (status *won't fix*) so it never creates a repair job. |
| **Selling costs** | **eBay's real UK phone fees** (business seller): **6.9%** final value fee on Mobile & Smart Phones (3% above £1,000) + **0.35%** regulatory operating fee + **40p** per order (30p up to £10), then your postage out and packaging. Private sellers pay no eBay fee. Vinted, Facebook and Other charge you no fee. Postage and packaging are deducted on every channel (cautious: it assumes you absorb them). |
| **Repair cost** | Each ticked part is priced from **what you actually paid for it on that exact model** (last 10 buys), then your defaults, then built-in placeholders, plus contingency and labour. You can type your own total. |
| **Verdict** | 🟢 Good (clears your minimum profit **and** minimum ROI) · 🟠 Thin · 🔴 Loss · 🟣 Gamble · grey = no sell value. |
| **Pay up to** | The most you can pay all-in and still clear both minimums, with the item price to offer. |

The box shows its working: `Market £300.00 from sold prices (12 sales, 14 Nov) · 10% safety margin (−£30.00) · 30% Face ID
not working (−£81.00)`, and the selling costs itemised (`fees £14.10 · postage £2.98 · packaging £1.00`).

**Faults.** Tick the parts that need replacing (Screen, Back Glass, Battery, Charging Port, cameras, speaker, housing,
home button). They're pre-ticked from the listing text by the buy page's own fault scanner. A cracked screen or back glass
is just a fault that needs replacing. **Water / no power / board** faults can't be priced, so they make the estimate a
*gamble* (the repair cost leaves them out). Face ID has its own button, above.

**Battery health.** Enter the %. **Under 80% a new battery is added to the repair automatically**; 80% and above is
fine. If there's no reading (often a non-genuine battery) tick **No reading**: it isn't assumed bad, but you're told.

**Sell value missing?** If the bot has no price for that exact model and storage, **Add to watchlist & fetch price**
asks eBay for one (searching that storage, Used condition). This needs `EBAY_CLIENT_ID` / `EBAY_CLIENT_SECRET` (as for
`/pricing`), and it puts the model on the same watchlist the buy page scans, so the bot will also start watching it for deals.

**What's saved when you log it.** Ticked faults (and a battery under 80%) become **real faults on the phone**; Face ID is
saved as an accepted fault. The battery reading is stored on the phone. The estimate (market price, each adjustment,
costs, repair, profit, ROI, the inputs) is kept with the listing and summarised in the phone's notes
(`Estimate at purchase: …`) and the Discord confirmation, so you can compare it with what you actually make. The phone's
*purchase price* stays exactly what you paid: the repair cost is a preview, so it isn't counted twice when you fit real parts.

**Testing comes first.** A phone that hasn't been tested yet gets its **"Run the tests"** ticket even if the listing already
named faults. It was bought remotely, so it can't be repaired until it arrives and is checked in, and the tests usually find
more. The test ticket lists the faults already noted (so you don't log them twice) and any accepted ones like Face ID. Once
testing is done, known faults turn into the repair as before.

The Part tab has no profit estimate.

### Buy for parts

If repairing and selling a listing isn't a good deal, the panel also judges it as a phone to **pull apart**. It counts
every working part a phone has (logic board, screen, battery, cameras, charging port, speaker, earpiece, housing, back
glass and so on), and checks how many are parts **your other phones are waiting for** (a repair line on the same exact
model that isn't covered by stock, a placed order or another phone's parts). When **more than half** are wanted **and**
what they save you beats what you'd pay, the verdict is **🔵 Buy for parts** and *Bought as* switches to **For parts**.
The box shows the share of parts needed, what they save, the cost per working part (`total paid ÷ working parts`), the
profit and the most you can pay. It never overrides a plan you chose yourself.

- **iCloud / activation locked** has its own button (ticked for you when the listing says so). A locked phone can't be
  sold whole, but every part except its board still counts. A network lock is *not* this: that phone works.
- **Water / no power / board** phones can still be judged, but cautiously: the board isn't counted and the parts are
  valued 25% lower (`harvest_board_fault_haircut_pct`).
- Parts nobody needs count for £0 by default (`harvest_leftover_value_pct`).

### Settings (`/config`)

| Setting | Default | Meaning |
|---|---|---|
| `sell_value_margin_pct` | `10` | Taken off the market sell value. `0` switches it off. |
| `face_id_devaluation_pct` | `30` | How much less a phone with a dead Face ID sells for. |
| `ebay_private_seller` | `false` | `true` if you sell as a private seller (no eBay fee). |
| `ebay_phone_fee_pct` / `_threshold` / `_pct_above` | `6.9` / `1000` / `3` | eBay's phone final value fee. |
| `ebay_regulatory_fee_pct` | `0.35` | Regulatory operating fee (business sellers). |
| `ebay_per_order_fee_small` / `ebay_per_order_fee` | `0.30` / `0.40` | Per-order fee, orders ≤ £10 / over £10. |
| `ebay_promoted_pct` | `0` | Promoted Listings rate, if you use it. |
| `default_postage_cost` / `default_packaging_cost` | `2.98` / `1.00` | Your postage out and packaging (shared with the buy page). |
| `min_profit_gbp` / `min_roi_pct` | `20` / `15` | Your minimums for the verdict and pay-up-to (shared with the buy page). |
| `harvest_min_needed_pct` | `50` | Buy for parts needs **more than** this % of the working parts to be wanted. |
| `harvest_leftover_value_pct` | `0` | What parts nobody needs are worth, as a % of their replacement price. |
| `harvest_board_fault_haircut_pct` | `25` | A water / dead-board phone's parts are valued this much lower. |
| `harvest_part_types` | the 12 main parts | Parts every phone is counted as having (a Face ID Module or Home Button is added by model). |

The eBay figures are eBay UK's published phone rates when this was written. eBay changes them, and your own fee statement
is the authority, so check them against it and adjust the settings. **The buy page still uses its older flat
`ebay_fee_pct_assumption` (12.8% + 30p, eBay's rate for "most categories"), so its numbers differ from the extension's.**

## Setup

### 1. On the Pi

Add to `.env` (the bot ignores the extension until a key is set):

```
EXTENSION_API_KEY=<output of: openssl rand -hex 24>
```

It must be at least 24 characters. Imports are recorded under the first ID in `DISCORD_BOOTSTRAP_ADMIN_IDS`
(or set `EXTENSION_DISCORD_USER_ID`). Then rebuild; the database migration runs by itself:

```bash
docker compose up -d --build
docker compose logs bot | grep -i extension      # "Browser-extension API listening on 0.0.0.0:8787"
```

Find the Pi's address with `hostname -I` (e.g. `192.168.1.50`). If the Pi runs a firewall (`sudo ufw status`),
allow your LAN to reach the port: `sudo ufw allow from 192.168.0.0/16 to any port 8787 proto tcp`.

### 2. On your Windows PC

1. Copy the `extension` folder to the PC (from a `git pull`, or unzip `flipbot-extension.zip`).
2. Chrome → `chrome://extensions` → switch on **Developer mode** → **Load unpacked** → choose the `extension` folder.
3. The options page opens. Enter `http://192.168.1.50:8787` and the key, then **Save and test**. Chrome asks to
   allow the extension to talk to that address: choose **Allow**. You should see "Connected".
4. Pin the extension (puzzle-piece menu) so the toolbar icon is handy.

Updating later: replace the folder's files and press the reload arrow on `chrome://extensions`.

## Using it

1. Open a listing. On Vinted, eBay, Facebook, Gumtree and CeX the **💰 Bought** button appears under the price.
   On any other site, click the toolbar icon instead.
2. Check the panel. Typically you only fix the price to what you actually paid after any offer, and confirm
   postage. Pick **Repair** if it needs fixing. Click a photo to exclude it.
3. **Log purchase.** You get the item's ID, and a message appears in Discord.

`Esc` closes the panel. **Copy debug info** (bottom right) copies what the extension read from the page.

## Using it away from home (Tailscale)

The API is plain HTTP, fine on your home network, not something to put on the internet. To use it elsewhere
without exposing anything, use [Tailscale](https://tailscale.com) (free for personal use, encrypted WireGuard):

1. Install Tailscale on the Pi and on the PC and sign in with the same account.
2. In `.env` set `EXTENSION_API_BIND=<the Pi's Tailscale 100.x address>`. This stops the API answering on
   your LAN or any other interface. Then `docker compose up -d`. If you also use it at home, put the Pi's LAN
   address instead, or leave it at `0.0.0.0`, and use the Tailscale address only when away.
3. In the extension options use `http://100.x.y.z:8787`.

**Do not** port-forward 8787 on your router.

## Settings (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `EXTENSION_API_KEY` | (off) | Shared secret, 24+ characters. Unset = the API doesn't start. |
| `EXTENSION_API_PORT` | `8787` | Port on the Pi. |
| `EXTENSION_API_BIND` | `0.0.0.0` | Which Pi address to listen on. |
| `EXTENSION_DISCORD_USER_ID` | first admin | Discord user recorded as the buyer. |
| `EXTENSION_PHOTOS_PER_LISTING` | `6` | Photos saved per listing. |
| `EXTENSION_PART_PHOTO_DAYS` | `30` | Days parts-order photos are kept after receipt. |

## Security

- One shared key, compared in constant time, sent as `Authorization: Bearer …`. Stored only in the browser profile's
  extension storage; page scripts can't read it. The extension's service worker makes the requests, and relays
  only the four API paths.
- 10 wrong keys from one address lock that address out for 5 minutes.
- Photo addresses come from the browser, so the bot refuses to fetch any that point at your own network
  (localhost, `192.168.x.x`, `10.x.x.x` …).
- Traffic is **not encrypted** over plain LAN HTTP: anyone on your Wi-Fi could read the key. Use Tailscale if you
  don't trust the network.

## Troubleshooting

| Message | Meaning |
|---|---|
| "Couldn't reach …" | Pi off, bot not running, wrong address/port, firewall, or you're not on the same network/Tailscale. `curl http://<pi>:8787/ext/v1/ping` should answer `401` (that's good: it's alive and wants a key). |
| "rejected the key" | Key differs from `.env`. Remember to restart the bot after changing `.env`. |
| "Too many wrong keys" | Wait 5 minutes. |
| "Not in your catalog" | `/config phone-models add`, then reopen the panel. |
| "eBay price lookups aren't set up" | Set `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET` in `.env` and restart, or just type a sell value. |
| Fields empty / button floating | The site changed its page layout. See below. |
| API doesn't start | `docker compose logs bot` explains (key too short, no buyer ID, port in use). The rest of the bot is unaffected. |

### When a site changes its layout

Marketplaces redesign their pages without warning, so each site's reading rules are kept apart:

```
extension/content/sites/vinted.js    ebay.js    facebook.js    gumtree.js    generic.js (CeX + any other site)
```

Each file lists the selectors it looks for. A failure is always soft: the panel still opens with whatever it
could read, you type the rest, and a button that can't find its anchor floats at the bottom right instead of
vanishing. To fix a site, open the listing, click **Copy debug info** and note which fields are empty; then adjust
the selectors in that site's file (browser dev-tools → inspect the price/title). Facebook Marketplace is the
most fragile because its class names are scrambled; the extension reads its price relative to the heading instead.

**To add a site permanently**, copy `gumtree.js`, add its domain to `content_scripts.matches` in `manifest.json`,
and add the file to the list in `manifest.json` and `background.js`.

## If tickets stop appearing

Run **`/tasks doctor`** (admin). It checks everything between "a phone exists" and "its ticket is in `#tasks`" and
says what's wrong in plain English, with two buttons:

- **🔧 Fix & post tickets now** repairs what can be repaired safely (duplicate channel registrations, the
  ticket-number counter, a stopped loop, forgotten back-offs), then posts every ticket that was waiting.
- **📌 Use this channel for tickets** makes the channel you ran the command in the tickets channel.

Tickets are created by one background loop (every 20 seconds, and immediately after a Done press or an extension
purchase). These were the ways it used to fail **silently**, all now fixed or reported:

| Cause | Now |
|---|---|
| No tasks channel registered, or it was deleted | Reported in `#notifications` with the fix; `/tasks doctor` → 📌. |
| Two "tasks" channels registered (left behind when a channel is recreated). This crashed the lookup, and `/setup-channels` too. | The newest wins, replacing a channel retires the old one, and startup repairs existing duplicates. |
| The ticket-number counter behind existing tickets (restored backup, manual edit) | Detected and corrected automatically; ticket saves are no longer swallowed as a "race". |
| One phone the engine can't work out | Skipped and logged by `IP-…` id; every other phone still gets its ticket. |
| One ticket Discord refuses | Doesn't block the ones behind it; backed off after 3 failures and reported once. |
| A job-panel redraw error | No longer stops tickets being posted. |
| A step that keeps failing | One `⚠️ Ticket engine problem` message in `#notifications` (at most hourly per problem). |

Logs: `docker compose logs bot --since 1h | grep -E "Task engine|Could not post|Ticket sync"`. At startup the bot
logs either `Task engine ready: posting tickets to #…` or the exact reason it can't.

## Limits

- A part order line is for one exact model. A part that fits several models (e.g. an iPhone 11 / 12 battery) is
  logged for one; add the others afterwards with `/part-models`.
- Prices are assumed to be in £. If a page shows another currency the panel warns you.
- The sell value is only as good as your `/pricing` data. An estimate based on asking prices is labelled as such.
- Chrome and Chromium browsers only (Manifest V3).

## For developers

- Backend: `app/services/listing_imports.py` (identity, guessing, imports), `listing_photos.py` (photos),
  `app/api/extension_api.py` (HTTP), `app/bot/import_cards.py` (Discord message), table `listing_imports`
  (migration `e7b9c1d3f456`). Tests: `tests/test_listing_imports.py`.
- Extension tests run the real scripts in jsdom: `cd extension/test && npm install && npm test`. Set
  `FLIPBOT_TEST_API` and `FLIPBOT_TEST_KEY` to run the same tests against a real bot (use a throwaway database:
  it creates records).

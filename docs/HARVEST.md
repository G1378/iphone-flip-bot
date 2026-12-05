# Harvesting phones for parts

There is **no donor category**. Every phone is just a phone, with a plan: *resale* (sell as is), *repair* (fix, then
sell) or *parts* (pull it apart). Any working part in any phone can be used in another phone.

## The cost of a part

> **part cost = the phone's total cost ÷ its number of working parts**

* **Total cost** is what you paid: item price + postage (`Phone.purchase_price`).
* **Working parts** are every part the phone has that isn't failed or faulty: logic board, screen, battery, rear and
  front camera, charging port / flex, speaker, earpiece, vibration motor, SIM tray, housing, back glass, plus a Face ID
  module (Face ID models) or a home button (older models). Change the list with `harvest_part_types`.
* Parts that don't work carry **no cost** and are never pulled; their share is spread over the ones that do.
* The split is equal. The last part takes any penny of rounding, so the parts always add up to exactly what the
  phone cost. Example: £100 and 7 working parts = six at £14.29 and one at £14.26.
* A **locked** phone (iCloud / activation) counts every part except its board.

## Lifecycle

1. **Test it.** Marking only works on a fully tested phone, so no part turns out broken half way. A failed test, an
   open fault or a Face ID / board fault takes that part out of the count.
2. **Mark it for parts** (`/harvest-mark IP-…`, or press *Done* on its "Mark it for parts" ticket). The cost of every
   working part is fixed now and the phone's *virtual parts list* is created. Any repair in flight is cancelled. A phone
   with parts fitted from your stock must have them removed first (`/remove-part`) so their cost isn't lost.
3. **Use the parts.** While a part is still inside the phone, other phones' repair tickets already see it ("pull it from
   IP-… (marked for parts)"). Real stock and placed orders are used first, then these, then a drafted order.
4. **Pull it** (`/harvest-pull IP-… Battery`, or *Done* on the phone's "Pull parts" ticket, which pulls everything other
   phones are waiting for). A real stock part (`PT-…`, source *Harvested*) is created with its share of the cost, fitted
   to exactly the same model, and the repair ticket picks it up. When the last working part is out the phone becomes
   *Harvested* and its photos are cleared.
5. **Fitted parts carry their cost** into the phone they go in (shown as *harvested parts* in profit), so nothing is
   counted twice or lost. Stock value counts a marked phone by the parts still inside it.

`/harvest-undo` un-marks a phone as long as nothing has been pulled. `/harvest-parts IP-…` lists what's inside,
pulled and not working.

## When it recommends buying for parts

A phone is worth pulling apart when **both** are true:

1. **More than half of its working parts are needed.** "Needed" means an outstanding repair line on a phone you
   already own, of the **same exact model**, that is not covered by stock, a placed order or another phone's parts.
   (Half of the *working* parts, strictly more than half; the percentage is `harvest_min_needed_pct`.)
2. **It makes a profit.** What the needed parts save you (what you'd otherwise pay for them: your own purchase history,
   then your defaults) beats what you paid, by your minimum profit and ROI. Parts nobody needs count for nothing unless
   you set `harvest_leftover_value_pct`. A water / dead-board phone's parts are valued `harvest_board_fault_haircut_pct`
   lower.

Where you see it:

* **Browser extension**: when a listing isn't a good repair-and-sell deal, the verdict becomes **🔵 Buy for parts**,
  with the needed parts, the cost per part, the profit and the most to pay (see [BROWSER_EXTENSION.md](BROWSER_EXTENSION.md)).
* **Tickets**: a tested phone you own whose parts would clear the same bar gets a "pull it apart for parts instead"
  option on its ticket, naming which part goes to which phone. `/harvest-options` lists them all.

## Unused parts

A part nobody has used for `harvest_sell_after_days` (30; 0 = never) gets one "Sell unused parts from IP-…" ticket per
phone. Parts someone still needs are never flagged.

## Settings

| Setting | Default |
|---|---|
| `harvest_part_types` | the 12 main parts |
| `harvest_min_needed_pct` | `50` |
| `harvest_leftover_value_pct` | `0` |
| `harvest_board_fault_haircut_pct` | `25` |
| `harvest_sell_after_days` | `30` |

## Upgrading from donors

Migration `f8c2d4e6a710` **deletes** donors, their cost allocations and the link from a part to its donor (it was
written for a test database). Parts keep their cost and become *Harvested*. Back up first if you need anything.

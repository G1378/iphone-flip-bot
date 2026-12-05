"""What would I make on this phone? (the browser extension's profit estimate)

It uses the same rules as the buy page, through the same code, so a phone is worth the same on the two screens:

    profit = sell value - selling costs - what you pay (item + postage + fees) - repair cost
    ROI    = profit / (what you pay + repair cost)

  * Sell value: the latest sold price for that exact model, storage and USED condition in your /pricing data, and nothing
    else: no model-wide price, no default price (pricing.resale_value, strict). Then, because market prices flatter,
    SELL_VALUE_MARGIN % (default 10) comes off. If Face ID doesn't work and can't be fixed, another 30% comes off that.
    A figure you type yourself is used exactly as typed.
  * Selling costs: eBay's real UK phone fees (6.9% + 0.35% regulatory + 40p per order for a business seller, nothing for a
    private seller; every number is a /config setting), plus postage out and packaging. Vinted and Facebook charge no fee.
  * Repair cost: each part you tick is priced from what you actually paid for it on that exact model, then your
    defaults, then built-in placeholders, plus contingency and labour. See repair_estimate.price_parts.
  * Battery: health under 80% means a battery is needed (BATTERY_SERVICE_BELOW). 80% and above is fine.
  * Cracked screen / back glass are simply faults that need replacing.
  * Buy for parts: if the phone isn't a good buy to repair and sell, the same listing is judged as a phone to pull
    apart (services/harvest.py): when MORE than half its working parts are ones your other phones are waiting for,
    and what they save you beats what you'd pay, the verdict is "parts" (🔵 buy for parts). A locked phone can't be
    resold whole, but all its parts except the board still count.

Nothing here writes to the database; `estimate` is a pure read, safe to call on every keystroke.
"""
from __future__ import annotations

import datetime as dt
import dataclasses
import re
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any, Literal, Optional

import logging

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.config_models import PhoneModelConfig
from app.services import config_service, harvest, pricing, repair_estimate

TWO = Decimal("0.01")

# The faults you can tick. Names match the part types the bot already prices and stocks.
FAULT_PARTS = ["Screen", "Back Glass", "Battery", "Charging Port / Flex", "Rear Camera", "Front Camera",
               "Speaker", "Housing", "Home Button"]
_CANON = {p.lower(): p for p in FAULT_PARTS}
SELL_CHANNELS = [("ebay", "eBay"), ("vinted", "Vinted"), ("facebook", "Facebook"), ("other", "Other")]
BOARD_FAULT_LABEL = "Water / no power / board fault (can't be priced)"
FACE_ID_LABEL = "Face ID not working (can't be repaired: accepted, sell value cut)"
BATTERY_BELOW = repair_estimate.BATTERY_SERVICE_BELOW


class EstimateError(ValueError):
    """The request can't be estimated. The message is written for a person."""


def canonical_faults(names: list[str]) -> list[str]:
    """Tick-list names -> the bot's part names, in tick order, no duplicates. Unknown names are refused."""
    out: list[str] = []
    for raw in names or []:
        part = _CANON.get(str(raw).strip().lower())
        if part is None:
            raise ValueError(f"Unknown fault '{raw}'. Choose from: {', '.join(FAULT_PARTS)}.")
        if part not in out:
            out.append(part)
    return out


def effective_parts(faults: list[str], battery_health: Optional[int], battery_na: bool = False) -> tuple[list[str], bool]:
    """The parts that need replacing: what you ticked, plus a battery if its health is under 80%.
    -> (parts, battery_added_by_the_health_rule)."""
    parts = canonical_faults(faults)
    added = False
    if battery_health is not None and not battery_na and 0 < battery_health < BATTERY_BELOW and "Battery" not in parts:
        parts.append("Battery")
        added = True
    return parts, added


class EstimateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    phone_model_id: int
    storage: Optional[str] = Field(default=None, max_length=20)
    price: Decimal = Field(default=Decimal("0"), ge=0, le=100000)       # item price
    postage: Decimal = Field(default=Decimal("0"), ge=0, le=10000)      # postage + fees you pay
    sell_channel: Literal["ebay", "vinted", "facebook", "other"] = "ebay"
    sell_value: Optional[Decimal] = Field(default=None, ge=0, le=100000)   # your own figure; None = use the bot's data
    faults: list[str] = Field(default_factory=list, max_length=12)
    board_fault: bool = False
    face_id_broken: bool = False                  # can't be repaired: it just sells for less (face_id_devaluation_pct)
    battery_health: Optional[int] = Field(default=None, ge=0, le=100)
    battery_na: bool = False
    locked: bool = False                          # iCloud / activation locked: can't be sold whole, its board is no use
    repair_cost: Optional[Decimal] = Field(default=None, ge=0, le=10000)   # your own figure; None = estimate it

    @field_validator("faults")
    @classmethod
    def _known_faults(cls, v: list[str]) -> list[str]:
        return canonical_faults(v)


_ICLOUD = re.compile(r"\b(?:icloud|activation|apple\s*id|find\s*my(?:\s*iphone)?)\s*(?:is\s*)?(?:lock(?:ed)?|on|enabled|stuck)\b|\bmdm\b|\bi\s*cloud\s*lock(?:ed)?\b", re.I)
_NOT_LOCKED = re.compile(r"\b(?:no|not|without|never|removed|off|disabled|free|clean|clear|unlocked)\W+(?:\w+\W+){0,2}$", re.I)


def icloud_locked(text: str) -> bool:
    """Does the listing say it's iCloud / activation locked (or MDM)? A network lock is NOT this: that phone works.
    'no icloud lock', 'icloud unlocked', 'find my off' are the seller saying it's fine."""
    for m in _ICLOUD.finditer(text or ""):
        before = (text or "")[max(0, m.start() - 24):m.start()]
        if not _NOT_LOCKED.search(before) and not re.search(r"\b(?:off|disabled|removed)\b", m.group(0), re.I):
            return True
    return False


def fault_hints(text: str) -> dict[str, Any]:
    """What the listing text says is wrong, read with the buy page's fault scanner. Only prefills the panel.
    Face ID is reported on its own (it's priced as a devaluation, not a gamble); board_reason is everything else."""
    scan = repair_estimate.scan_faults(text or "")
    reasons = repair_estimate.board_reasons(text or "")
    face_id = any(r.startswith("Face ID") for r in reasons)
    board = next((r for r in reasons if not r.startswith("Face ID")), None)
    health = scan.battery_health if scan.battery_health and 0 < scan.battery_health <= 100 else None
    return {"parts": [p for p in scan.parts if p in FAULT_PARTS], "board_reason": board, "face_id": face_id, "battery_health": health,
            "locked": icloud_locked(text)}


logger = logging.getLogger(__name__)


def num(x: Decimal) -> str:
    """A number for display: 10 -> "10", 0.35 -> "0.35". (Decimal("10").normalize() would print as "1E+1".)"""
    return format(Decimal(x).normalize(), "f")


def _money(x: Optional[Decimal]) -> Optional[str]:
    return None if x is None else str(Decimal(x).quantize(TWO, rounding=ROUND_HALF_UP))


money = _money      # public name: the API formats every amount the same way ("305.00")


def _floor(x: Decimal) -> Decimal:
    return max(Decimal("0"), x).quantize(TWO, rounding=ROUND_DOWN)


def _source_label(rv: pricing.ResaleValue) -> str:
    if rv.source == "SOLD":
        when = f", {rv.observed_at:%d %b}" if rv.observed_at else ""
        n = f"{rv.sample_count} sales" if rv.sample_count else "sold prices"
        return f"sold prices ({n}{when})"
    if rv.source == "ASKING":
        cut = f", {rv.haircut_pct.normalize():f}% off" if rv.haircut_pct else ""
        return f"asking prices{cut}"
    if rv.source == "MODEL_DEFAULT":
        return "the model's default price (may be out of date)"
    if rv.source == "MANUAL":
        return "your figure"
    return "no price data"


async def estimate(session: AsyncSession, req: EstimateRequest) -> dict[str, Any]:
    """The full workings, JSON-ready (money as strings). See the module docstring for the formula."""
    model = await session.get(PhoneModelConfig, req.phone_model_id)
    if model is None:
        raise EstimateError("That phone model isn't in the catalog any more. Reload the panel.")
    get = config_service.get_setting_decimal
    margin_pct = await get(session, "sell_value_margin_pct", Decimal("10"))
    face_id_pct = await get(session, "face_id_devaluation_pct", Decimal("30"))
    min_profit = await get(session, "min_profit_gbp", Decimal("20.00"))
    min_roi = await get(session, "min_roi_pct", Decimal("15"))
    suspicious_pct = await get(session, "deal_suspicious_pct", Decimal("50"))
    flat = await get(session, "default_repair_cost_assumption", Decimal("60.00"))
    notes: list[str] = []

    # ---- sell value: this exact model + storage + Used condition, less a safety margin, less the Face ID devaluation
    storage = config_service.normalise_storage(req.storage) if req.storage else None
    adjustments: list[dict[str, str]] = []
    if req.sell_value is not None and req.sell_value > 0:
        resale = pricing.ResaleValue(amount=req.sell_value, source="MANUAL")
        market = resale.amount
        if req.face_id_broken:
            notes.append("Your own sell value is used exactly as typed: allow for the Face ID problem in it yourself.")
    else:
        resale = await pricing.resale_value(session, model.id, storage, strict=True)
        market = resale.amount
        if resale.amount is not None:
            amount = resale.amount
            for label, pct, on in ((f"{margin_pct.normalize():f}% safety margin", margin_pct, margin_pct > 0),
                                   (f"{face_id_pct.normalize():f}% Face ID not working", face_id_pct, req.face_id_broken and face_id_pct > 0)):
                if on:
                    cut = (amount * pct / Decimal("100")).quantize(TWO, rounding=ROUND_HALF_UP)
                    adjustments.append({"label": label, "pct": num(pct), "amount": _money(-cut)})
                    amount -= cut
            resale = dataclasses.replace(resale, amount=amount)
    if resale.source == "ASKING":
        notes.append("The market price is based on asking prices, not sold prices: treat it as optimistic.")
    elif resale.source == "NONE":
        where = f"{model.model} {storage}" if storage else model.model
        notes.append(f"No sold-price data for {where} in Used condition." + ("" if storage else " Enter the storage: prices are storage-specific.")
                     + " Fetch a price or type your own to see the profit.")
    if req.face_id_broken:
        notes.append(f"Face ID can't be repaired: it's recorded as a known fault and the sell value is cut by {face_id_pct.normalize():f}%.")

    # ---- repair
    parts, battery_added = effective_parts(req.faults, req.battery_health, req.battery_na)
    repair_total, lines, basis, contingency, labour = Decimal("0"), [], "", Decimal("0"), Decimal("0")
    if req.repair_cost is not None:
        repair_total, basis = req.repair_cost.quantize(TWO, rounding=ROUND_HALF_UP), "entered by you"
    elif parts:
        est = await repair_estimate.price_parts(session, model, parts, flat)
        repair_total, basis, contingency, labour = est.cost, est.basis, est.contingency, est.labour
        lines = [{"part": ln["part"], "cost": _money(ln["cost"]), "why": ln["why"]} for ln in est.lines]
    if battery_added:
        notes.append(f"Battery health {req.battery_health}% is under {BATTERY_BELOW}%: a new battery is added to the repair.")
    if req.battery_na:
        notes.append("No battery reading (a non-genuine battery shows none): tick Battery if you'll replace it.")
    elif req.battery_health is None:
        notes.append(f"Battery health not entered: under {BATTERY_BELOW}% would add a battery to the repair.")
    if req.board_fault:
        notes.append("A board, water or Face ID fault can't be priced. Treat this as a gamble: the repair cost above leaves it out.")

    # ---- what you pay, what selling costs, the answer
    total_paid = (req.price + req.postage).quantize(TWO, rounding=ROUND_HALF_UP)
    sale = await pricing.sale_cost_breakdown(session, resale.amount, req.sell_channel, fee_model="phone") if resale.amount else None
    invested = total_paid + repair_total
    profit = roi = roi_exact = pay_total = pay_item = None
    if resale.amount is not None and sale is not None:
        profit = (resale.amount - sale.total - total_paid - repair_total).quantize(TWO, rounding=ROUND_HALF_UP)
        roi_exact = profit / invested * Decimal("100") if invested > 0 else None     # judged unrounded: 14.99% is not 15%
        roi = roi_exact.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if roi_exact is not None else None
        # The most you can pay all-in and still clear BOTH your minimum profit and your minimum ROI.
        base = resale.amount - sale.total
        by_profit = base - repair_total - min_profit
        by_roi = base / (Decimal("1") + min_roi / Decimal("100")) - repair_total
        pay_total = _floor(min(by_profit, by_roi))
        pay_item = _floor(pay_total - req.postage)
        if not parts and not req.board_fault and req.faults == [] and total_paid > 0 \
                and total_paid < resale.amount * suspicious_pct / Decimal("100"):
            notes.append(f"Priced under {suspicious_pct.normalize():f}% of what it sells for: scam, lock or hidden damage until proven otherwise.")

    if req.locked:
        verdict = "locked"          # iCloud / activation locked: it can't be sold whole or repaired into a sale
        notes.append("Locked (iCloud / activation): it can't be resold whole. Only its parts are worth anything, "
                     "and its board is not counted.")
    elif req.board_fault:
        verdict = "gamble"
    elif profit is None:
        verdict = "unknown"
    elif profit <= 0:
        verdict = "loss"
    elif profit >= min_profit and roi_exact is not None and roi_exact >= min_roi:
        verdict = "good"
    else:
        verdict = "thin"

    # ---- the other way to use it: pull it apart for parts your other phones are waiting for
    parts_plan = await _parts_plan(session, model, req, parts, total_paid, notes)
    if parts_plan is not None and parts_plan["recommended"] and verdict != "good":
        verdict = "parts"

    return {
        "sell_value": {"amount": _money(resale.amount), "market": _money(market), "adjustments": adjustments,
                       "source": resale.source, "label": _source_label(resale),
                       "observed_at": resale.observed_at.isoformat() if resale.observed_at else None,
                       "needs_price": resale.source in ("NONE", "MODEL_DEFAULT")},
        "selling_costs": None if sale is None else {
            "channel": req.sell_channel, "fees": _money(sale.fees), "fee_note": sale.fee_note, "postage": _money(sale.postage),
            "packaging": _money(sale.packaging), "total": _money(sale.total)},
        "cost": {"item": _money(req.price), "postage": _money(req.postage), "total_paid": _money(total_paid)},
        "repair": {"total": _money(repair_total), "lines": lines, "contingency": _money(contingency), "labour": _money(labour),
                   "basis": basis, "overridden": req.repair_cost is not None, "parts": parts, "battery_added": battery_added},
        "profit": _money(profit), "roi_pct": None if roi is None else str(roi),
        "pay_up_to": None if pay_total is None else {"total": _money(pay_total), "item": _money(pay_item)},
        "thresholds": {"min_profit": _money(min_profit), "min_roi": num(min_roi)},
        "verdict": verdict,
        "parts_plan": parts_plan,
        "notes": notes,
    }


async def _parts_plan(session: AsyncSession, model: PhoneModelConfig, req: EstimateRequest, broken: list[str],
                      total_paid: Decimal, notes: list[str]) -> Optional[dict[str, Any]]:
    """Judge the listing as a phone to pull apart. None if it can't be judged (never stops the estimate)."""
    try:
        full = await harvest.part_set_for(session, model.model)
        checks = harvest.checks_from_flags(full, broken=broken, locked=req.locked, board_fault=req.board_fault,
                                           face_id_broken=req.face_id_broken)
        needs = await harvest.open_needs(session)
        plan = await harvest.evaluate(session, model_id=model.id, total_cost=total_paid, checks=checks, needs=needs,
                                      board_fault=req.board_fault)
    except Exception:  # noqa: BLE001 - the repair estimate must still come back
        logger.exception("Buy-for-parts check failed for %s", model.model)
        return None
    recommended = plan.recommended and total_paid > 0
    if plan.working and not plan.needed:
        notes.append("None of its parts are needed by your other phones right now.")
    elif plan.needed and not plan.needed_enough:
        notes.append(f"Only {plan.needed} of its {plan.working} working parts are needed ({plan.needed_pct}%): buying for "
                     f"parts needs more than {plan.min_needed_pct.normalize():f}%.")
    if plan.needed_enough and not plan.profitable and total_paid > 0:
        notes.append(f"Enough of its parts are needed, but buying it for parts would make {signed_money(_money(plan.profit))}.")
    if req.board_fault and plan.needed:
        notes.append(f"Board / water fault: its parts are valued {plan.haircut_pct.normalize():f}% lower in case they're damaged.")
    return {
        "recommended": recommended, "working": plan.working, "needed": plan.needed, "needed_pct": str(plan.needed_pct),
        "min_needed_pct": num(plan.min_needed_pct), "needed_enough": plan.needed_enough,
        "total_cost": _money(plan.total_cost), "per_part": _money(plan.per_part),
        "needed_value": _money(plan.needed_value), "leftover_value": _money(plan.leftover_value),
        "haircut": _money(plan.haircut), "value": _money(plan.value), "profit": _money(plan.profit),
        "roi_pct": None if plan.roi_pct is None else str(plan.roi_pct), "profitable": plan.profitable,
        "pay_up_to": {"total": _money(plan.pay_up_to), "item": _money(_floor(plan.pay_up_to - req.postage))},
        "lines": [{"part": l.part, "working": l.working, "why": l.why, "share": _money(l.share),
                   "needed_by": l.needed_by, "price": _money(l.price), "price_why": l.price_why} for l in plan.lines],
    }


def signed_money(amount: str) -> str:
    """"52.63" -> "+£52.63", "-71.62" -> "-£71.62" (a minus sign before the pound sign, not after it)."""
    value = Decimal(amount)
    return f"{'-' if value < 0 else '+'}£{abs(value).quantize(TWO)}"


def summary_line(est: dict[str, Any]) -> str:
    """One line for the phone's notes: the estimate you bought it on."""
    sv, rp = est["sell_value"], est["repair"]
    pp = est.get("parts_plan")
    if est.get("verdict") == "parts" and pp:
        return (f"Estimate at purchase: bought for parts. {pp['needed']} of {pp['working']} working parts needed elsewhere, "
                f"worth £{pp['value']} against £{pp['total_cost']} paid ({signed_money(pp['profit'])}).")
    if est["profit"] is None:
        return "Estimate at purchase: no sell value known."
    roi = f", ROI {est['roi_pct']}%" if est.get("roi_pct") is not None else ""
    cuts = "".join(f", less {a['label']}" for a in sv.get("adjustments", []))
    return (f"Estimate at purchase: sells for £{sv['amount']}, based on {sv['label']}{cuts}; repair £{rp['total']}; "
            f"profit {signed_money(est['profit'])}{roi}.")

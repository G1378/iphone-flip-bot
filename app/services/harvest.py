"""Harvesting phones for parts. There is no separate "donor" kind of phone: any phone you own can be pulled apart,
and every working part in it can be used in another phone.

The rules (docs/HARVEST.md)
---------------------------
* **Cost of a part** = the phone's total cost (item + postage, i.e. `Phone.purchase_price`) divided equally by the
  number of its WORKING parts. Parts that don't work carry nothing. The split is fixed when the phone is *marked for
  parts*, which can only happen after it has been tested, so no part should turn out broken half way. The last part
  takes any penny of rounding, so the parts always add up to exactly what the phone cost.
* **The virtual parts list.** Marking a phone creates a `PhoneComponent` for each part it has. They stay virtual until
  you take a part out and press pull, which creates a real stock `Part` (source HARVESTED) carrying that cost. While a
  component is still inside its phone, the ticket engine already offers it to other phones that need that part.
* **Only worth it when it's needed.** A phone is recommended for parts only when MORE than `harvest_min_needed_pct`
  (50) of its working parts are needed by phones you already own that don't yet have the part, and pulling them
  would make the profit you ask of any deal. "Needed" means an outstanding repair line on a phone of the same exact
  model that is not covered by stock, a placed order, or another phone's parts (see phone_tickets.allocate_supply).
* **Judging it cautiously.** The value of a needed part is what you would otherwise pay for it (your own purchase
  history, then your defaults). Parts nobody needs count for `harvest_leftover_value_pct` (0) of that. A phone with a
  board / water fault is valued `harvest_board_fault_haircut_pct` (25) lower. A locked phone's board is not counted
  as working, but everything else is.
* **Leftovers get sold.** A part nobody has used for `harvest_sell_after_days` (30) is flagged on a ticket to sell.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.enums import (
    AcquisitionType, FaultStatus, InventoryEventType, LockStatus, PartSourceType, TestOutcome,
)
from app.models.inventory_models import Part, PartCompatibleModel, Phone, PhoneComponent
from app.services import config_service, cosmetics, repair_estimate
from app.services.events import log_event
from app.services.ids import next_internal_id

TWO = Decimal("0.01")
LOGIC_BOARD = "Logic Board"
FACE_ID = "Face ID Module"
HOME_BUTTON = "Home Button"

# Every phone is counted as having these (override with the `harvest_part_types` setting); a Face ID Module or a
# Home Button is added by model. "Motherboard" in everyday talk is the Logic Board part type.
DEFAULT_PARTS = [LOGIC_BOARD, "Screen", "Battery", "Rear Camera", "Front Camera", "Charging Port / Flex", "Speaker",
                 "Earpiece", "Vibration Motor", "SIM Tray", "Housing", "Back Glass"]

# Phones with a home button (the rest have Face ID). Matched on the catalog model name.
_HOME_BUTTON = re.compile(r"^iphone (?:\(1st generation\)|3gs?|4s?|5[cs]?|6s?(?: plus)?|7(?: plus)?|8(?: plus)?|se\b.*)$", re.I)

# Statuses a phone can't be marked for parts from.
NOT_MARKABLE = ("SOLD", "SHIPPED", "COMPLETE", "SCRAPPED", "FOR_PARTS", "HARVESTED", "LISTED")


class HarvestError(ValueError):
    """The request can't be done. The message is written for a person."""


def _k(name: str) -> str:
    return config_service.part_type_key(name)


def has_home_button(model_name: str) -> bool:
    return bool(_HOME_BUTTON.match((model_name or "").strip()))


def parse_part_list(text: Optional[str]) -> list[str]:
    out: list[str] = []
    for piece in (text or "").split(","):
        name = piece.strip()
        if name and name.lower() not in [o.lower() for o in out]:
            out.append(name)
    return out


async def part_set_for(session: AsyncSession, model_name: str) -> list[str]:
    """Every part this model is counted as having."""
    base = parse_part_list(await config_service.get_setting(session, "harvest_part_types", "")) or list(DEFAULT_PARTS)
    extra = HOME_BUTTON if has_home_button(model_name) else FACE_ID
    if _k(extra) not in [_k(b) for b in base]:
        base.append(extra)
    return base


def split_cost(total: Decimal, n: int) -> list[Decimal]:
    """`total` shared equally between `n` parts. The last part takes the rounding, so the shares add up exactly."""
    if n <= 0:
        return []
    total = Decimal(total).quantize(TWO, rounding=ROUND_HALF_UP)
    share = (total / n).quantize(TWO, rounding=ROUND_HALF_UP)
    shares = [share] * (n - 1)
    shares.append((total - share * (n - 1)).quantize(TWO, rounding=ROUND_HALF_UP))
    return shares


def _floor(x: Decimal) -> Decimal:
    return max(Decimal("0"), x).quantize(TWO, rounding=ROUND_DOWN)


# ================================================================= which parts work
@dataclass
class PartCheck:
    part: str
    working: bool
    why: Optional[str] = None      # why it isn't counted


def checks_from_flags(full: Sequence[str], *, broken: Sequence[str] = (), locked: bool = False, board_fault: bool = False,
                      face_id_broken: bool = False) -> list[PartCheck]:
    """Working / not working for a phone that hasn't arrived yet (a listing), from what's ticked in the panel.
    A locked phone's logic board is not counted, but every other part is (a locked phone's other parts work)."""
    bad: dict[str, str] = {_k(b): "needs replacing" for b in broken}
    if locked:
        bad.setdefault(_k(LOGIC_BOARD), "locked: the board is no use")
    if board_fault:
        bad.setdefault(_k(LOGIC_BOARD), "board / water fault")
    if face_id_broken:
        bad.setdefault(_k(FACE_ID), "Face ID not working")
    return [PartCheck(p, _k(p) not in bad, bad.get(_k(p))) for p in full]


async def check_phone(session: AsyncSession, phone: Phone) -> list[PartCheck]:
    """Working / not working for a phone you own, from its test results and faults."""
    await session.refresh(phone, ["faults", "test_results"])
    model = await config_service.phone_model_for(session, phone)
    full = await part_set_for(session, model.model)
    bad: dict[str, str] = {}
    latest = {}
    for r in sorted(phone.test_results, key=lambda r: (r.tested_at, r.id)):
        latest[r.test_definition_id] = r
    for r in latest.values():
        if r.result == TestOutcome.FAIL and r.test_definition is not None and r.test_definition.part_type is not None:
            bad.setdefault(_k(r.test_definition.part_type.name), f"failed test: {r.test_definition.name}")
        elif r.result == TestOutcome.FAIL and r.test_definition is not None and r.test_definition.code == "water_damage_indicator":
            bad.setdefault(_k(LOGIC_BOARD), "water damage indicator tripped")
    for f in phone.faults:
        if f.status in (FaultStatus.OPEN, FaultStatus.WONT_FIX):
            if f.required_part_type is not None:
                bad.setdefault(_k(f.required_part_type.name), f"fault: {f.description}")
            if (f.description or "").lower().startswith("water / no power"):
                bad.setdefault(_k(LOGIC_BOARD), f"fault: {f.description}")
            if "face id" in (f.description or "").lower():
                bad.setdefault(_k(FACE_ID), f"fault: {f.description}")
    if phone.lock_status == LockStatus.LOCKED:
        bad.setdefault(_k(LOGIC_BOARD), "locked: the board is no use")
    return [PartCheck(p, _k(p) not in bad, bad.get(_k(p))) for p in full]


# ================================================================= what's needed elsewhere
@dataclass
class Need:
    """One part a phone you own needs that nothing covers yet (not in stock, not on a placed order)."""
    phone_id: int
    phone_internal_id: str
    phone_model_id: Optional[int]
    part_type_id: int
    part_type: str
    kind: str      # TO_ORDER (nothing arranged) | DRAFTED (an order exists but isn't placed)


async def open_needs(session: AsyncSession) -> list[Need]:
    from app.services import phone_tickets as pt     # local import: phone_tickets imports this module
    phones = await pt.load_phones(session)
    ctx = await pt.load_context(session, phones, harvest=False)
    return pt.needs_from_context(phones, ctx)


# ================================================================= judging a phone for its parts
@dataclass
class PartLine:
    part: str
    working: bool
    why: Optional[str] = None
    share: Decimal = Decimal("0")                 # its slice of the phone's cost
    needed_by: list[str] = field(default_factory=list)    # internal ids of the phones that need it
    price: Decimal = Decimal("0")                 # what you'd pay to buy it
    price_why: str = ""
    value: Decimal = Decimal("0")                 # what it's worth to you in this judgement


@dataclass
class HarvestPlan:
    total_cost: Decimal
    lines: list[PartLine]
    working: int
    needed: int
    needed_pct: Decimal
    min_needed_pct: Decimal
    needed_enough: bool
    needed_value: Decimal
    leftover_value: Decimal
    haircut_pct: Decimal
    haircut: Decimal
    value: Decimal
    profit: Decimal
    roi_pct: Optional[Decimal]
    roi_exact: Optional[Decimal]
    min_profit: Decimal
    min_roi: Decimal
    profitable: bool
    pay_up_to: Decimal

    @property
    def recommended(self) -> bool:
        """More than half the working parts are needed AND it clears your minimum profit and ROI."""
        return self.needed_enough and self.profitable

    @property
    def per_part(self) -> Decimal:
        return (self.total_cost / self.working).quantize(TWO, rounding=ROUND_HALF_UP) if self.working else Decimal("0")

    def needed_lines(self) -> list[PartLine]:
        return [l for l in self.lines if l.working and l.needed_by]

    def not_working_lines(self) -> list[PartLine]:
        return [l for l in self.lines if not l.working]


async def evaluate(session: AsyncSession, *, model_id: int, total_cost: Decimal, checks: Sequence[PartCheck],
                   needs: Sequence[Need], exclude_phone_id: Optional[int] = None, board_fault: bool = False,
                   settings: Optional[repair_estimate.RepairSettings] = None) -> HarvestPlan:
    """Is this phone worth buying / pulling apart for its parts? Pure read."""
    get = config_service.get_setting_decimal
    min_needed_pct = await get(session, "harvest_min_needed_pct", Decimal("50"))
    leftover_pct = await get(session, "harvest_leftover_value_pct", Decimal("0"))
    haircut_pct = await get(session, "harvest_board_fault_haircut_pct", Decimal("25")) if board_fault else Decimal("0")
    min_profit = await get(session, "min_profit_gbp", Decimal("20.00"))
    min_roi = await get(session, "min_roi_pct", Decimal("15"))
    flat = await get(session, "default_repair_cost_assumption", Decimal("60.00"))
    settings = settings or await repair_estimate.load_settings(session)

    total_cost = Decimal(total_cost).quantize(TWO, rounding=ROUND_HALF_UP)
    working_names = [c.part for c in checks if c.working]
    shares = dict(zip(working_names, split_cost(total_cost, len(working_names))))

    # One need is met by one part: if two phones want a battery, this phone's single battery serves the first.
    pool = [n for n in needs if n.phone_model_id == model_id and n.phone_id != exclude_phone_id]
    lines: list[PartLine] = []
    needed_value = leftover_value = Decimal("0")
    needed = 0
    for c in checks:
        line = PartLine(part=c.part, working=c.working, why=c.why, share=shares.get(c.part, Decimal("0")))
        if c.working:
            line.price, line.price_why = await repair_estimate.replacement_price(session, c.part, model_id, flat, settings)
            match = next((n for n in pool if _k(n.part_type) == _k(c.part)), None)
            if match is not None:
                pool.remove(match)
                line.needed_by = [match.phone_internal_id]
                line.value = line.price
                needed += 1
                needed_value += line.price
            else:
                line.value = (line.price * leftover_pct / Decimal("100")).quantize(TWO, rounding=ROUND_HALF_UP)
                leftover_value += line.value
        lines.append(line)

    haircut = (needed_value * haircut_pct / Decimal("100")).quantize(TWO, rounding=ROUND_HALF_UP)
    value = (needed_value - haircut + leftover_value).quantize(TWO, rounding=ROUND_HALF_UP)
    working = len(working_names)
    needed_pct = (Decimal(needed) * 100 / working).quantize(Decimal("0.1")) if working else Decimal("0")
    needed_enough = working > 0 and Decimal(needed) * 100 > Decimal(working) * min_needed_pct     # strictly more than half
    profit = (value - total_cost).quantize(TWO, rounding=ROUND_HALF_UP)
    roi_exact = (profit / total_cost * Decimal("100")) if total_cost > 0 else None
    roi = roi_exact.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if roi_exact is not None else None
    profitable = profit >= min_profit and (roi_exact is None or roi_exact >= min_roi) and profit > 0
    pay_up_to = _floor(min(value - min_profit, value / (Decimal("1") + min_roi / Decimal("100"))))
    return HarvestPlan(
        total_cost=total_cost, lines=lines, working=working, needed=needed, needed_pct=needed_pct,
        min_needed_pct=min_needed_pct, needed_enough=needed_enough, needed_value=needed_value.quantize(TWO),
        leftover_value=leftover_value.quantize(TWO), haircut_pct=haircut_pct, haircut=haircut, value=value,
        profit=profit, roi_pct=roi, roi_exact=roi_exact, min_profit=min_profit, min_roi=min_roi,
        profitable=profitable, pay_up_to=pay_up_to)


async def evaluate_phone(session: AsyncSession, phone: Phone, needs: Sequence[Need],
                         settings: Optional[repair_estimate.RepairSettings] = None) -> Optional[HarvestPlan]:
    """The judgement for a phone you own (needs of its own are ignored: parts are for OTHER phones)."""
    try:
        model = await config_service.phone_model_for(session, phone)
    except config_service.UnknownPhoneModelError:
        return None
    checks = await check_phone(session, phone)
    return await evaluate(session, model_id=model.id, total_cost=phone.purchase_price, checks=checks, needs=needs,
                          exclude_phone_id=phone.id, settings=settings)


def describe(plan: HarvestPlan, phone_id: Optional[str] = None) -> str:
    """Plain words for a ticket / Discord message."""
    needed = ", ".join(f"{l.part} → {l.needed_by[0]}" for l in plan.needed_lines()) or "none"
    bits = [
        f"**{plan.needed} of {plan.working} working parts are needed** by your other phones ({needed}).",
        f"They'd save **£{plan.needed_value}** of buying parts"
        + (f" (−£{plan.haircut} caution)" if plan.haircut else "")
        + (f", plus £{plan.leftover_value} for the rest" if plan.leftover_value else "")
        + f", against **£{plan.total_cost}** paid → **{'+' if plan.profit >= 0 else '-'}£{abs(plan.profit)}**"
        + (f" ({plan.roi_pct}% ROI)" if plan.roi_pct is not None else "") + ".",
        f"Each working part would cost £{plan.per_part} (£{plan.total_cost} ÷ {plan.working}).",
    ]
    return "\n".join(bits)


# ================================================================= marking a phone for parts
async def preview_mark(session: AsyncSession, phone: Phone) -> list[PartLine]:
    """What marking would do, without doing it: each part and its share of the cost."""
    checks = await check_phone(session, phone)
    working = [c.part for c in checks if c.working]
    shares = dict(zip(working, split_cost(phone.purchase_price, len(working))))
    return [PartLine(part=c.part, working=c.working, why=c.why, share=shares.get(c.part, Decimal("0"))) for c in checks]


async def _tested(session: AsyncSession, phone: Phone) -> bool:
    await session.refresh(phone, ["test_results"])
    definitions = await config_service.list_test_definitions(session)
    done = {r.test_definition_id for r in phone.test_results if r.result != TestOutcome.NOT_TESTED}
    return all(d.id in done for d in definitions)


async def mark_for_parts(session: AsyncSession, phone: Phone, actor_discord_id: int, *,
                         allow_untested: bool = False) -> list[PhoneComponent]:
    """Fix the cost of every part in this phone and make them available to other phones. Needs the phone tested."""
    await session.refresh(phone, ["components", "installed_parts"])
    if phone.components:
        raise HarvestError(f"{phone.internal_id} is already marked for parts.")
    if phone.current_status in NOT_MARKABLE:
        raise HarvestError(f"{phone.internal_id} is {phone.current_status.replace('_', ' ').lower()}: it can't be marked for parts.")
    if any(p.status == "INSTALLED" for p in phone.installed_parts):
        raise HarvestError(f"{phone.internal_id} has parts fitted from your stock. Remove them first (`/remove-part`) so "
                           "their cost isn't lost, then mark it for parts.")
    if not allow_untested and not await _tested(session, phone):
        raise HarvestError(f"{phone.internal_id} hasn't been fully tested. Test it first so no part turns out broken half way.")

    lines = await preview_mark(session, phone)
    if not any(l.working for l in lines):
        raise HarvestError(f"No part in {phone.internal_id} is working, so there is nothing to harvest.")
    now = dt.datetime.now(dt.timezone.utc)
    created: list[PhoneComponent] = []
    for line in lines:
        part_type = await config_service.get_or_create_part_type(session, line.part)
        comp = PhoneComponent(
            phone_id=phone.id, part_type_id=part_type.id, working=line.working, why_not=(line.why or None) and line.why[:120],
            cost=line.share, status="IN_PHONE" if line.working else "NOT_WORKING", marked_at=now)
        session.add(comp)
        created.append(comp)
    await session.flush()
    for comp in created:
        await session.refresh(comp, ["part_type"])
    await session.refresh(phone, ["components"])

    # It's no longer being repaired or sold: cancel any repair in flight (reserved parts go back to stock).
    from app.services import repairs as repairs_service
    active = await repairs_service.get_active_repair(session, phone)
    if active is not None:
        await repairs_service.cancel_repair(session, active, actor_discord_id, notes="Phone marked for parts")
    previous = phone.current_status
    phone.acquisition_type = AcquisitionType.PARTS
    phone.current_status = "FOR_PARTS"
    await session.flush()

    working = [l for l in lines if l.working]
    await log_event(
        session, event_type=InventoryEventType.PHONE_MARKED_FOR_PARTS.value, entity_type="PHONE", entity_id=phone.internal_id,
        actor_discord_id=actor_discord_id, previous_state={"status": previous},
        new_state={"status": "FOR_PARTS", "total_cost": str(phone.purchase_price), "working_parts": len(working),
                   "per_part": str(working[0].share) if working else "0",
                   "parts": {l.part: str(l.share) for l in working}},
        notes=f"Cost £{phone.purchase_price} split over {len(working)} working parts")
    return created


async def unmark(session: AsyncSession, phone: Phone, actor_discord_id: int) -> None:
    """Undo marking, as long as nothing has been pulled yet."""
    await session.refresh(phone, ["components"])
    if phone.current_status != "FOR_PARTS":
        raise HarvestError(f"{phone.internal_id} isn't marked for parts.")
    if any(c.status == "PULLED" for c in phone.components):
        raise HarvestError("A part has already been pulled from it, so it can't be un-marked.")
    for c in list(phone.components):
        await session.delete(c)
    await session.flush()
    await session.refresh(phone, ["components"])
    phone.current_status = "TESTED"
    phone.acquisition_type = AcquisitionType.REPAIR
    await session.flush()
    await log_event(session, event_type=InventoryEventType.PHONE_STATUS_CHANGED.value, entity_type="PHONE",
                    entity_id=phone.internal_id, actor_discord_id=actor_discord_id,
                    previous_state={"status": "FOR_PARTS"}, new_state={"status": "TESTED"}, notes="Un-marked for parts")


# ================================================================= pulling a part
def component_for(phone: Phone, part_type_name: str) -> Optional[PhoneComponent]:
    """The component a typed name means ('battery', 'Display', 'motherboard' all work)."""
    key = _k(part_type_name)
    key = _k(config_service.PART_TYPE_ALIASES.get(key, key))
    for c in phone.components:
        if c.part_type is not None and _k(c.part_type.name) == key:
            return c
    return None


async def pull_part(session: AsyncSession, phone: Phone, part_type_name: str, actor_discord_id: int,
                    location_code: Optional[str] = None) -> Part:
    """You have taken this part out of the phone: create the real stock part, carrying its share of the cost."""
    await session.refresh(phone, ["components"])
    if phone.current_status != "FOR_PARTS":
        raise HarvestError(f"{phone.internal_id} isn't marked for parts. Mark it first.")
    comp = component_for(phone, part_type_name)
    if comp is None:
        have = ", ".join(c.part_type.name for c in phone.components if c.status == "IN_PHONE") or "none left"
        raise HarvestError(f"{phone.internal_id} has no '{part_type_name}'. Still inside it: {have}.")
    if comp.status == "PULLED":
        raise HarvestError(f"{comp.part_type.name} has already been pulled from {phone.internal_id} (`{comp.part.internal_id if comp.part else '?'}`).")
    if not comp.working or comp.status != "IN_PHONE":
        raise HarvestError(f"{comp.part_type.name} in {phone.internal_id} doesn't work ({comp.why_not or 'not counted'}): it isn't pulled.")

    model = await config_service.phone_model_for(session, phone)
    location = await config_service.get_location_by_code(session, location_code) if location_code else None
    role = cosmetics.part_role(comp.part_type.name)
    grade = phone.frame_grade if role == cosmetics.FRAME else phone.back_glass_grade if role == cosmetics.GLASS else None
    part = Part(
        internal_id=await next_internal_id(session, "part"), part_type_id=comp.part_type_id,
        source_type=PartSourceType.HARVESTED, source_phone_id=phone.id, cost=comp.cost,
        grade_code=grade, colour=phone.colour if role else None, testing_status=TestOutcome.NOT_TESTED,
        location_id=location.id if location else None, status="AVAILABLE", purchase_date=phone.purchase_date,
        notes=f"Pulled from {phone.internal_id}")
    session.add(part)
    await session.flush()
    session.add(PartCompatibleModel(part_id=part.id, phone_model_id=model.id))
    await session.flush()
    await session.refresh(part, ["compatible_model_links", "part_type"])

    comp.status, comp.part_id, comp.pulled_at = "PULLED", part.id, dt.datetime.now(dt.timezone.utc)
    await session.flush()
    await log_event(session, event_type=InventoryEventType.PART_HARVESTED.value, entity_type="PART", entity_id=part.internal_id,
                    actor_discord_id=actor_discord_id, related_entity_type="PHONE", related_entity_id=phone.internal_id,
                    new_state={"part_type": comp.part_type.name, "model": model.model, "cost": str(comp.cost)},
                    notes=f"Pulled from {phone.internal_id}")
    if not any(c.working and c.status == "IN_PHONE" for c in phone.components):
        phone.current_status = "HARVESTED"
        await session.flush()
        await log_event(session, event_type=InventoryEventType.PHONE_HARVESTED.value, entity_type="PHONE",
                        entity_id=phone.internal_id, actor_discord_id=actor_discord_id,
                        new_state={"status": "HARVESTED"}, notes="Every working part has been pulled")
    return part


async def remaining(session: AsyncSession, phone: Phone) -> list[PhoneComponent]:
    await session.refresh(phone, ["components"])
    return [c for c in phone.components if c.working and c.status == "IN_PHONE"]


# ================================================================= lists
async def marked_phones(session: AsyncSession) -> Sequence[Phone]:
    stmt = (select(Phone).where(Phone.current_status == "FOR_PARTS")
            .options(selectinload(Phone.components)).order_by(Phone.id))
    return (await session.execute(stmt)).scalars().all()


async def virtual_stock(session: AsyncSession) -> dict[int, list[PhoneComponent]]:
    """part_type_id -> working components still inside a phone marked for parts (oldest first)."""
    stmt = (select(PhoneComponent).join(Phone, PhoneComponent.phone_id == Phone.id)
            .where(PhoneComponent.status == "IN_PHONE", PhoneComponent.working.is_(True), Phone.current_status == "FOR_PARTS")
            .order_by(PhoneComponent.marked_at, PhoneComponent.id))
    out: dict[int, list[PhoneComponent]] = {}
    for comp in (await session.execute(stmt)).scalars().all():
        out.setdefault(comp.part_type_id, []).append(comp)
    return out


# ================================================================= leftovers
async def flag_unused(session: AsyncSession, actor_discord_id: Optional[int] = None,
                      now: Optional[dt.datetime] = None) -> list[str]:
    """Parts nobody has used for `harvest_sell_after_days` get ONE ticket per phone saying to sell them.
    Returns the ticket ids raised. A part is "unused" if it is still inside its phone, or on the shelf (AVAILABLE),
    for that long. 0 days switches this off."""
    from app.services import tasks as tasks_service
    days = int(await config_service.get_setting_decimal(session, "harvest_sell_after_days", Decimal("30")))
    if days <= 0:
        return []
    now = now or dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=days)
    stmt = (select(PhoneComponent).where(PhoneComponent.working.is_(True), PhoneComponent.sell_flagged_at.is_(None),
                                         PhoneComponent.status.in_(("IN_PHONE", "PULLED")), PhoneComponent.marked_at <= cutoff)
            .options(selectinload(PhoneComponent.part)))
    due: dict[int, list[PhoneComponent]] = {}
    for comp in (await session.execute(stmt)).scalars().all():
        if comp.status == "PULLED":
            # Used once it isn't on the shelf any more (reserved / installed / sold).
            if comp.part is None or comp.part.status != "AVAILABLE" or (comp.pulled_at and comp.pulled_at > cutoff):
                continue
        due.setdefault(comp.phone_id, []).append(comp)
    needs: list[Need] = []
    assigned: set[int] = set()
    if due:
        from app.services import phone_tickets as pt
        phones = await pt.load_phones(session)
        ctx = await pt.load_context(session, phones)
        needs = pt.needs_from_context(phones, ctx)
        assigned = {p.component.id for pulls in ctx.pulls.values() for p in pulls}   # already promised to a phone's repair
    raised: list[str] = []
    for phone_id, comps in due.items():
        phone = await session.get(Phone, phone_id)
        wanted = {(n.phone_model_id, n.part_type_id) for n in needs}
        comps = [c for c in comps if c.id not in assigned and (phone.phone_model_id, c.part_type_id) not in wanted]   # still wanted: keep it
        if not comps:
            continue
        names = ", ".join(f"{c.part_type.name} (£{c.cost})" for c in comps)
        task = await tasks_service.create_task(
            session, f"💷 Sell unused parts from {phone.internal_id}", actor_discord_id, category="Parts",
            description=f"Nobody has needed these for {days}+ days: {names}.\n"
                        "Pull them if they are still in the phone, then list them for sale. Mark each part Sold when it goes.")
        for c in comps:
            c.sell_flagged_at = now
        raised.append(task.internal_id)
    await session.flush()
    return raised

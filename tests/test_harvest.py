"""Harvesting: no donor category, a phone's cost split over its working parts, parts used in other phones, and the
'buy it for its parts' recommendation."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.enums import AcquisitionType, LockStatus, PartSourceType, TestOutcome
from app.models.inventory_models import Part, Phone, PhoneComponent
from app.models.task_models import Task
from app.services import config_service, harvest, listing_estimate as le, phone_tickets, phones, repairs
from app.services import finance, tasks as tasks_service
from tests.conftest import model_id
from tests.test_tasks import _buy, _pass_everything, _record, _stock

pytestmark = pytest.mark.asyncio
D = Decimal


async def _phone(session, actor_id, model="iPhone 13", price="120", colour="Blue", plan=AcquisitionType.RESALE):
    return await phones.buy_phone(session, phones.BuyPhoneInput(
        manufacturer="Apple", model=model, variant=None, storage="128GB", colour=colour, imei=None, serial_number=None,
        carrier=None, purchase_price=D(price), purchase_date=dt.date(2026, 9, 1), seller_source="x",
        acquisition_type=plan, notes=None, location_code=None), actor_id)


async def _fault(session, phone, part, actor_id):
    pt = await config_service.get_or_create_part_type(session, part)
    return await phones.add_fault(session, phone, f"{part} needs replacing", actor_id, required_part_type_id=pt.id)


async def _needy(session, actor_id, part="Battery", model="iPhone 13"):
    """A phone of yours that needs `part` and has none: a need nothing covers."""
    phone = await _phone(session, actor_id, model=model, price="150")
    await _fault(session, phone, part, actor_id)
    await repairs.create_repair_for_open_faults(session, phone, actor_id)
    return phone


async def _marked(session, actor_id, model="iPhone 13", price="120", **kw):
    phone = await _phone(session, actor_id, model=model, price=price, **kw)
    await harvest.mark_for_parts(session, phone, actor_id, allow_untested=True)
    return phone


# ------------------------------------------------------------------ the maths
@pytest.mark.parametrize("total,n", [("100", 7), ("120", 12), ("0.01", 3), ("99.99", 9), ("250", 1)])
async def test_the_shares_always_add_up_to_exactly_the_cost(total, n):
    shares = harvest.split_cost(D(total), n)
    assert len(shares) == n and sum(shares) == D(total)
    assert max(shares) - min(shares) <= D("0.05")


async def test_a_hundred_pounds_over_seven_parts():
    shares = harvest.split_cost(D("100"), 7)
    assert shares[:6] == [D("14.29")] * 6 and shares[6] == D("14.26")


@pytest.mark.parametrize("model,home", [("iPhone 8", True), ("iPhone 8 Plus", True), ("iPhone SE (2nd generation)", True),
                                        ("iPhone 6s Plus", True), ("iPhone X", False), ("iPhone 13 Pro", False), ("iPhone 16e", False)])
async def test_home_button_models_have_a_home_button_the_rest_face_id(model, home):
    assert harvest.has_home_button(model) is home


async def test_every_phone_is_counted_as_having_the_main_parts(session):
    full = await harvest.part_set_for(session, "iPhone 13")
    for name in ("Logic Board", "Screen", "Battery", "Rear Camera", "Front Camera", "Charging Port / Flex", "Housing", "Back Glass"):
        assert name in full
    assert "Face ID Module" in full and "Home Button" not in full
    assert "Home Button" in await harvest.part_set_for(session, "iPhone 8") and "Face ID Module" not in await harvest.part_set_for(session, "iPhone 8")


# ------------------------------------------------------------------ marking
async def test_marking_splits_the_whole_cost_over_the_working_parts_only(session, actor_id):
    phone = await _phone(session, actor_id, price="100")
    await _fault(session, phone, "Screen", actor_id)                 # cracked: not counted
    comps = await harvest.mark_for_parts(session, phone, actor_id, allow_untested=True)
    working = [c for c in comps if c.working]
    assert phone.current_status == "FOR_PARTS" and phone.acquisition_type == AcquisitionType.PARTS
    assert len(working) == len(comps) - 1
    assert sum(c.cost for c in working) == D("100.00")
    assert all(c.cost == 0 for c in comps if not c.working)
    assert next(c for c in comps if not c.working).part_type.name == "Screen"


async def test_marking_needs_the_phone_fully_tested(session, actor_id):
    phone = await _phone(session, actor_id)
    with pytest.raises(harvest.HarvestError, match="tested"):
        await harvest.mark_for_parts(session, phone, actor_id)
    await _pass_everything(session, phone, actor_id)
    await session.refresh(phone, ["test_results"])
    comps = await harvest.mark_for_parts(session, phone, actor_id)
    assert all(c.working for c in comps)


async def test_a_failed_test_means_that_part_is_not_counted(session, actor_id):
    phone = await _phone(session, actor_id)
    await _pass_everything(session, phone, actor_id, except_codes=("speakers",))
    await _record(session, phone, "speakers", TestOutcome.FAIL, actor_id)
    await session.refresh(phone, ["test_results", "faults"])
    checks = {c.part: c for c in await harvest.check_phone(session, phone)}
    assert not checks["Speaker"].working and checks["Screen"].working


async def test_a_locked_phone_counts_every_part_except_the_board(session, actor_id):
    phone = await _phone(session, actor_id)
    phone.lock_status = LockStatus.LOCKED
    checks = await harvest.check_phone(session, phone)
    assert [c.part for c in checks if not c.working] == ["Logic Board"]


async def test_marking_twice_or_with_fitted_parts_is_refused(session, actor_id):
    phone = await _marked(session, actor_id)
    with pytest.raises(harvest.HarvestError, match="already marked"):
        await harvest.mark_for_parts(session, phone, actor_id, allow_untested=True)
    sold = await _phone(session, actor_id)
    sold.current_status = "SOLD"
    with pytest.raises(harvest.HarvestError, match="can't be marked"):
        await harvest.mark_for_parts(session, sold, actor_id, allow_untested=True)


async def test_marking_cancels_a_repair_in_flight(session, actor_id):
    phone = await _needy(session, actor_id)
    assert await repairs.get_active_repair(session, phone) is not None
    await harvest.mark_for_parts(session, phone, actor_id, allow_untested=True)
    assert await repairs.get_active_repair(session, phone) is None


async def test_marking_can_be_undone_until_something_is_pulled(session, actor_id):
    phone = await _marked(session, actor_id)
    await harvest.unmark(session, phone, actor_id)
    assert phone.current_status == "TESTED" and not phone.components
    await harvest.mark_for_parts(session, phone, actor_id, allow_untested=True)
    await harvest.pull_part(session, phone, "Battery", actor_id)
    with pytest.raises(harvest.HarvestError, match="already been pulled"):
        await harvest.unmark(session, phone, actor_id)


# ------------------------------------------------------------------ pulling
async def test_a_pulled_part_is_real_stock_with_its_share_of_the_cost(session, actor_id):
    phone = await _marked(session, actor_id, model="iPhone 13 Pro", price="120")
    comp = harvest.component_for(phone, "battery")
    part = await harvest.pull_part(session, phone, "battery", actor_id, location_code="B1")
    assert part.source_type == PartSourceType.HARVESTED and part.source_phone_id == phone.id
    assert part.cost == comp.cost and part.status == "AVAILABLE" and part.model_label() == "iPhone 13 Pro"
    assert comp.status == "PULLED" and comp.part_id == part.id
    with pytest.raises(harvest.HarvestError, match="already been pulled"):
        await harvest.pull_part(session, phone, "Battery", actor_id)


async def test_a_part_that_doesnt_work_is_never_pulled(session, actor_id):
    phone = await _phone(session, actor_id)
    await _fault(session, phone, "Screen", actor_id)
    await harvest.mark_for_parts(session, phone, actor_id, allow_untested=True)
    with pytest.raises(harvest.HarvestError, match="doesn't work"):
        await harvest.pull_part(session, phone, "Screen", actor_id)


async def test_pulling_the_last_working_part_finishes_the_phone(session, actor_id):
    phone = await _marked(session, actor_id)
    for c in list(await harvest.remaining(session, phone)):
        await harvest.pull_part(session, phone, c.part_type.name, actor_id)
    assert phone.current_status == "HARVESTED"
    parts = (await session.execute(select(Part).where(Part.source_phone_id == phone.id))).scalars().all()
    assert sum(p.cost for p in parts) == D("120.00")          # the phone's whole cost lives on in its parts


async def test_a_pulled_frame_carries_the_phones_grade_and_colour(session, actor_id):
    from app.services import cosmetics
    phone = await _phone(session, actor_id, colour="Midnight")
    await cosmetics.set_grade(session, phone, cosmetics.FRAME, "B", actor_id)
    await harvest.mark_for_parts(session, phone, actor_id, allow_untested=True)
    frame = await harvest.pull_part(session, phone, "Housing", actor_id)
    assert (frame.grade_code, frame.colour) == ("B", "Midnight")


# ------------------------------------------------------------------ used in other phones
async def test_a_part_still_inside_a_marked_phone_answers_another_phones_need(session, actor_id):
    needy = await _needy(session, actor_id)
    stats = await phone_tickets.sync_phone_tickets(session)
    assert [u.kind for u in stats.ctx.supply[(await repairs.get_active_repair(session, needy)).parts[0].id]] == ["TO_ORDER"]
    donor = await _marked(session, actor_id)
    stats = await phone_tickets.sync_phone_tickets(session)
    unit = stats.ctx.supply[(await repairs.get_active_repair(session, needy)).parts[0].id][0]
    assert unit.kind == "HARVEST" and unit.component.phone_id == donor.id
    ticket = (await session.execute(select(Task).where(Task.phone_id == needy.id, Task.status.in_(("TODO", "IN_PROGRESS", "BLOCKED"))))).scalar_one()
    assert "Pull" in ticket.title and donor.internal_id in ticket.description and ticket.status != "BLOCKED"


async def test_the_donor_phone_gets_a_pull_ticket_and_done_pulls_what_is_wanted(session, actor_id):
    needy = await _needy(session, actor_id)
    donor = await _marked(session, actor_id)
    await phone_tickets.sync_phone_tickets(session)
    ticket = (await session.execute(select(Task).where(Task.phone_id == donor.id, Task.status.in_(("TODO", "IN_PROGRESS", "BLOCKED"))))).scalar_one()
    assert ticket.stage == "HARVEST" and "Battery" in ticket.description and needy.internal_id in ticket.description
    msg = await phone_tickets.manual_complete(session, donor, "HARVEST", actor_id)
    assert "Pulled into stock" in msg
    pulled = (await session.execute(select(Part).where(Part.source_phone_id == donor.id))).scalars().all()
    assert [p.part_type.name for p in pulled] == ["Battery"] and pulled[0].cost > 0
    # …and the other phone now sees it as ordinary stock
    stats = await phone_tickets.sync_phone_tickets(session)
    unit = stats.ctx.supply[(await repairs.get_active_repair(session, needy)).parts[0].id][0]
    assert unit.kind == "IN_STOCK" and unit.part.id == pulled[0].id


async def test_only_a_part_for_the_same_exact_model_is_offered(session, actor_id):
    await _needy(session, actor_id, model="iPhone 13")
    await _marked(session, actor_id, model="iPhone 13 Pro")
    stats = await phone_tickets.sync_phone_tickets(session)
    assert not any(u.kind == "HARVEST" for units in stats.ctx.supply.values() for u in units)


async def test_stock_and_placed_orders_come_before_a_harvested_part(session, actor_id):
    needy = await _needy(session, actor_id)
    await _marked(session, actor_id)
    await _stock(session, actor_id, "Battery")
    stats = await phone_tickets.sync_phone_tickets(session)
    unit = stats.ctx.supply[(await repairs.get_active_repair(session, needy)).parts[0].id][0]
    assert unit.kind == "IN_STOCK"


# ------------------------------------------------------------------ is it worth buying for parts?
async def _plan(session, model_name, cost, **flags):
    model = await config_service.resolve_phone_model(session, model_name)
    full = await harvest.part_set_for(session, model.model)
    return await harvest.evaluate(
        session, model_id=model.id, total_cost=D(cost), needs=await harvest.open_needs(session),
        checks=harvest.checks_from_flags(full, **{k: v for k, v in flags.items() if k != "board_fault"}),
        board_fault=flags.get("board_fault", False))


async def _needs(session, actor_id, parts, model="iPhone 13"):
    for part in parts:
        await _needy(session, actor_id, part=part, model=model)


async def test_more_than_half_of_the_working_parts_must_be_needed(session, actor_id):
    # 13 working parts: 6 needed is under half, 7 is more than half
    await _needs(session, actor_id, ["Screen", "Battery", "Rear Camera", "Front Camera", "Housing", "Back Glass"])
    plan = await _plan(session, "iPhone 13", "30")
    assert (plan.working, plan.needed, plan.needed_enough, plan.recommended) == (13, 6, False, False)
    await _needs(session, actor_id, ["Charging Port / Flex"])
    plan = await _plan(session, "iPhone 13", "30")
    assert plan.needed == 7 and plan.needed_enough


async def test_exactly_half_is_not_enough(session, actor_id):
    await _needs(session, actor_id, ["Screen", "Battery", "Rear Camera", "Front Camera", "Housing", "Back Glass"])
    plan = await _plan(session, "iPhone 13", "30", broken=["Speaker"])          # 12 working, 6 needed = exactly half
    assert (plan.working, plan.needed, plan.needed_enough) == (12, 6, False)


async def test_it_must_also_make_a_profit(session, actor_id):
    await _needs(session, actor_id, ["Screen", "Battery", "Rear Camera", "Front Camera", "Housing", "Back Glass", "Charging Port / Flex"])
    cheap, dear = await _plan(session, "iPhone 13", "40"), await _plan(session, "iPhone 13", "400")
    assert cheap.needed_enough and cheap.profitable and cheap.recommended and cheap.profit > 0
    assert dear.needed_enough and not dear.profitable and not dear.recommended and dear.profit < 0
    assert cheap.pay_up_to > 0 and dear.pay_up_to < dear.total_cost


async def test_needs_of_other_models_dont_count(session, actor_id):
    await _needs(session, actor_id, ["Screen", "Battery", "Rear Camera", "Front Camera", "Housing", "Back Glass", "Charging Port / Flex"], model="iPhone 13 Pro")
    assert (await _plan(session, "iPhone 13", "30")).needed == 0


async def test_a_locked_phones_board_is_not_counted_but_the_rest_is(session, actor_id):
    plan = await _plan(session, "iPhone 13", "30", locked=True)
    assert plan.working == 12 and [l.part for l in plan.not_working_lines()] == ["Logic Board"]


async def test_a_board_fault_is_valued_cautiously(session, actor_id):
    await _needs(session, actor_id, ["Screen", "Battery", "Rear Camera", "Front Camera", "Housing", "Back Glass", "Charging Port / Flex"])
    normal, wet = await _plan(session, "iPhone 13", "40", locked=False), await _plan(session, "iPhone 13", "40", board_fault=True, locked=True)
    assert wet.haircut > 0 and wet.value < normal.value


async def test_leftover_parts_count_for_nothing_unless_you_say_so(session, actor_id):
    await _needs(session, actor_id, ["Screen"])
    assert (await _plan(session, "iPhone 13", "30")).leftover_value == 0
    await config_service.set_setting(session, "harvest_leftover_value_pct", "50", "number")
    assert (await _plan(session, "iPhone 13", "30")).leftover_value > 0


# ------------------------------------------------------------------ the extension's estimate
async def _estimate(session, price, **kw):
    return await le.estimate(session, le.EstimateRequest(
        phone_model_id=await model_id(session, "iPhone 13"), storage="128GB", price=D(price), postage=D("0"),
        sell_value=D("400"), battery_health=95, **kw))


async def test_the_estimate_recommends_buying_for_parts_when_repairing_isnt_good(session, actor_id):
    await _needs(session, actor_id, ["Screen", "Battery", "Rear Camera", "Front Camera", "Housing", "Back Glass", "Charging Port / Flex"])
    # a £390 phone that sells for £400: no profit repairing it, but its parts are wanted
    est = await _estimate(session, "390", faults=["Screen"])
    assert est["verdict"] != "good"
    est = await _estimate(session, "60", board_fault=True, faults=["Screen", "Battery"])
    assert est["parts_plan"] is not None and est["parts_plan"]["needed"] >= 1
    est = await _estimate(session, "50", locked=True)
    assert est["verdict"] == "parts" and est["parts_plan"]["recommended"] and est["parts_plan"]["profit"] and D(est["parts_plan"]["profit"]) > 0
    assert est["parts_plan"]["working"] == 12 and any(l["part"] == "Logic Board" and not l["working"] for l in est["parts_plan"]["lines"])


async def test_a_good_repair_deal_stays_a_good_repair_deal(session, actor_id):
    await _needs(session, actor_id, ["Screen", "Battery", "Rear Camera", "Front Camera", "Housing", "Back Glass", "Charging Port / Flex"])
    est = await _estimate(session, "100")
    assert est["verdict"] == "good"          # £400 sell value for £100: no need to pull it apart


async def test_nothing_needed_means_never_buy_for_parts(session, actor_id):
    est = await _estimate(session, "50", locked=True)
    assert est["verdict"] == "locked" and est["parts_plan"]["recommended"] is False and est["parts_plan"]["needed"] == 0


@pytest.mark.parametrize("text,locked", [("iPhone 13 icloud locked", True), ("iPhone 13 activation lock on", True), ("no icloud lock", False),
                                         ("icloud unlocked, works perfectly", False), ("network locked to EE", False)])
async def test_icloud_lock_is_read_from_the_listing(text, locked):
    assert le.icloud_locked(text) is locked


# ------------------------------------------------------------------ tickets
async def test_a_tested_phone_gets_the_option_when_its_parts_are_needed_elsewhere(session, actor_id):
    await _needs(session, actor_id, ["Screen", "Battery", "Rear Camera", "Front Camera", "Housing", "Back Glass", "Charging Port / Flex"])
    cheap = await _phone(session, actor_id, price="30")
    await _pass_everything(session, cheap, actor_id)
    await session.refresh(cheap, ["test_results", "faults"])
    stats = await phone_tickets.sync_phone_tickets(session)
    ticket = (await session.execute(select(Task).where(Task.phone_id == cheap.id, Task.status.in_(("TODO", "IN_PROGRESS", "BLOCKED"))))).scalar_one()
    assert cheap.id in stats.ctx.offers and "pull it apart for parts" in ticket.description
    assert f"/harvest-mark {cheap.internal_id}" in ticket.description


async def test_no_option_when_nothing_is_needed(session, actor_id):
    cheap = await _phone(session, actor_id, price="30")
    await _pass_everything(session, cheap, actor_id)
    stats = await phone_tickets.sync_phone_tickets(session)
    assert stats.ctx.offers == {}


async def test_a_phone_bought_for_parts_is_tested_then_marked_from_its_ticket(session, actor_id):
    phone = await _phone(session, actor_id, plan=AcquisitionType.PARTS, price="90")
    await phone_tickets.sync_phone_tickets(session)
    ticket = (await session.execute(select(Task).where(Task.phone_id == phone.id, Task.status.in_(("TODO", "IN_PROGRESS", "BLOCKED"))))).scalar_one()
    assert ticket.stage == "TEST"
    await _pass_everything(session, phone, actor_id, condition=False)
    await session.refresh(phone, ["test_results", "faults"])
    await phone_tickets.sync_phone_tickets(session)
    ticket = (await session.execute(select(Task).where(Task.phone_id == phone.id, Task.status.in_(("TODO", "IN_PROGRESS", "BLOCKED"))))).scalar_one()
    assert ticket.stage == "MARK" and "÷" in ticket.description
    await phone_tickets.manual_complete(session, phone, "MARK", actor_id)
    assert phone.current_status == "FOR_PARTS" and sum(c.cost for c in phone.components) == D("90.00")


# ------------------------------------------------------------------ money
async def test_a_part_fitted_to_another_phone_carries_its_share_into_that_phones_cost(session, actor_id):
    from app.services import parts as parts_service
    donor = await _marked(session, actor_id, price="120")
    part = await harvest.pull_part(session, donor, "Battery", actor_id)
    needy = await _needy(session, actor_id)
    repair = await repairs.get_active_repair(session, needy)
    line = repair.parts[0]
    await parts_service.reserve_part(session, part, repair, line, actor_id)
    await parts_service.install_part(session, part, needy, line, actor_id)
    cost = await finance.compute_true_cost(session, needy)
    assert cost.harvested_part_cost == part.cost and cost.purchased_part_cost == 0


async def test_stock_value_counts_the_money_in_a_marked_phone_once(session, actor_id):
    donor = await _marked(session, actor_id, price="120")
    assert (await finance.stock_value(session))["total"] == D("120.00")
    await harvest.pull_part(session, donor, "Battery", actor_id)
    stock = await finance.stock_value(session)
    assert stock["total"] == D("120.00") and stock["parts"] > 0 and stock["inside_phones_for_parts"] < D("120.00")


# ------------------------------------------------------------------ leftovers
async def test_parts_nobody_uses_get_one_sell_ticket(session, actor_id):
    donor = await _marked(session, actor_id)
    assert await harvest.flag_unused(session) == []                                  # too soon
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=31)
    raised = await harvest.flag_unused(session, now=later)
    assert len(raised) == 1
    task = (await session.execute(select(Task).where(Task.internal_id == raised[0]))).scalar_one()
    assert donor.internal_id in task.title
    assert await harvest.flag_unused(session, now=later) == []                       # only ever once


async def test_a_part_someone_still_needs_is_not_flagged_to_sell(session, actor_id):
    await _needy(session, actor_id)
    donor = await _marked(session, actor_id)
    await phone_tickets.sync_phone_tickets(session)
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=31)
    raised = await harvest.flag_unused(session, now=later)
    comps = (await session.execute(select(PhoneComponent).where(PhoneComponent.phone_id == donor.id, PhoneComponent.sell_flagged_at.is_not(None)))).scalars().all()
    assert "Battery" not in [c.part_type.name for c in comps]

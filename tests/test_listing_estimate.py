"""The browser extension's profit estimate: sell value, selling costs, repair (faults + the 80% battery rule),
profit / ROI / pay-up-to, how it's saved with the purchase, and the two endpoints behind the panel.

Hand-worked numbers used throughout (default settings: eBay fee 12.8% + 30p, postage out £2.98, packaging £1.00,
min profit £20, min ROI 15%, repair contingency 10%, built-in part costs screen £55 / battery £20):
  sell value £300 on eBay -> fees 38.70 -> selling costs 38.70 + 2.98 + 1.00 = 42.68
  buy £200 + £4.69 postage -> paid 204.69 -> profit 300 - 42.68 - 204.69 = 52.63, ROI 52.63 / 204.69 = 25.7%
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select

from app.api.extension_api import ExtensionApi
from app.config import settings  # noqa: F401
from app.integrations.ebay.interface import EbayApiError, PriceStats
from app.models.config_models import PhoneModelConfig
from app.models.enums import PriceConditionBucket, PriceDataSource
from app.models.inventory_models import Phone, PhoneFault
from app.models.pricing_models import PriceObservation, PriceWatchlistEntry
from app.services import config_service, listing_estimate as le, listing_imports as li, pricing
from tests.conftest import model_id
from tests.test_listing_imports import AUTH, KEY, VINTED, api, body, client, photo_dir, public_hosts, req, scope  # noqa: F401 (fixtures)

D = Decimal
NOW = dt.datetime(2026, 11, 14, 12, 0, tzinfo=dt.timezone.utc)


async def observe(session, model="iPhone 13", storage="128GB", median="300", source=PriceDataSource.SOLD, n=12,
                  bucket=PriceConditionBucket.USED):
    mid = await model_id(session, model)
    session.add(PriceObservation(phone_model_id=mid, storage=storage, condition_bucket=bucket, source=source, sample_count=n,
                                 avg_price=D(median), median_price=D(median), min_price=D(median) - 40, max_price=D(median) + 40,
                                 observed_at=NOW))
    await session.flush()
    return mid


def er(mid, **over) -> le.EstimateRequest:
    base = dict(phone_model_id=mid, storage="128GB", price=D("200"), postage=D("4.69"))
    base.update(over)
    return le.EstimateRequest(**base)


# ================================================================== the headline maths
async def test_profit_and_roi_with_sold_price_data(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid))
    assert e["sell_value"]["amount"] == "300.00" and e["sell_value"]["source"] == "SOLD"
    assert "12 sales" in e["sell_value"]["label"] and "14 Nov" in e["sell_value"]["label"] and not e["sell_value"]["needs_price"]
    assert e["selling_costs"] == {"channel": "ebay", "fees": "38.70", "postage": "2.98", "packaging": "1.00", "total": "42.68"}
    assert e["cost"] == {"item": "200.00", "postage": "4.69", "total_paid": "204.69"}
    assert (e["profit"], e["roi_pct"], e["repair"]["total"], e["verdict"]) == ("52.63", "25.7", "0.00", "good")


async def test_it_gives_the_same_selling_costs_as_the_buy_page(session):
    """One definition of 'what selling costs': the buy page's recommendation and the extension must agree."""
    mid = await observe(session)
    entry = PriceWatchlistEntry(phone_model_id=mid, storage="128GB", active=True)
    entry.phone_model = await session.get(PhoneModelConfig, mid)
    rec = await pricing.compute_recommendation(session, entry)
    e = await le.estimate(session, er(mid))
    assert rec.resale_price == D(e["sell_value"]["amount"]) and rec.sale_costs == D(e["selling_costs"]["total"])
    # ...and its "max you could pay" (resale - costs - min profit) is the profit-based half of pay-up-to
    assert rec.recommended_buy_used == D("237.32")
    assert D(e["pay_up_to"]["total"]) <= rec.recommended_buy_used


async def test_pay_up_to_clears_both_your_minimum_profit_and_your_minimum_roi(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid))
    assert e["pay_up_to"] == {"total": "223.75", "item": "219.06"}      # ROI is the tighter limit here (237.32 by profit)
    at_limit = await le.estimate(session, er(mid, price=D("219.06")))
    assert D(at_limit["profit"]) >= 20 and D(at_limit["roi_pct"]) >= D("15")
    over = await le.estimate(session, er(mid, price=D("219.08")))          # ROI 14.994%: displays as 15.0 but isn't 15
    assert over["verdict"] == "thin" and at_limit["verdict"] == "good", "a couple of pence over breaks the ROI floor"


@pytest.mark.parametrize("sell,repair_faults,battery,postage", [
    ("300", [], None, "0"), ("450", ["Screen"], None, "4.69"), ("180", ["Screen", "Back Glass"], 70, "3.50"),
    ("260", ["Battery"], 85, "0"), ("600", ["Rear Camera", "Charging Port / Flex"], 60, "6"),
])
async def test_pay_up_to_is_exactly_the_edge_of_acceptable(session, sell, repair_faults, battery, postage):
    mid = await observe(session, median=sell)
    base = dict(faults=repair_faults, battery_health=battery, postage=D(postage))
    e = await le.estimate(session, er(mid, price=D("100"), **base))
    item = D(e["pay_up_to"]["item"])
    if item <= 0:
        return
    at = await le.estimate(session, er(mid, price=item, **base))
    assert D(at["profit"]) >= D("20.00") - D("0.01") and D(at["roi_pct"]) >= D("14.9")
    above = await le.estimate(session, er(mid, price=item + D("1"), **base))
    assert above["verdict"] != "good", "£1 over the pay-up-to price is never a 'good' deal"


# ================================================================== where the sell value comes from
async def test_asking_prices_are_cut_by_your_haircut_and_flagged(session):
    mid = await observe(session, median="320", source=PriceDataSource.ACTIVE_LISTING_ESTIMATE)
    await config_service.set_setting(session, "asking_price_haircut_pct", "10")
    e = await le.estimate(session, er(mid))
    assert e["sell_value"]["amount"] == "288.00" and e["sell_value"]["source"] == "ASKING"
    assert "10% off" in e["sell_value"]["label"] and any("asking prices" in n for n in e["notes"])


async def test_a_model_wide_price_is_used_when_there_is_none_for_that_storage(session):
    mid = await observe(session, storage=None, median="280")
    e = await le.estimate(session, er(mid, storage="256GB"))
    assert e["sell_value"]["amount"] == "280.00" and e["sell_value"]["source"] == "SOLD"


async def test_the_models_default_price_is_the_fallback_and_asks_for_a_real_one(session):
    mid = await model_id(session, "iPhone 13")
    (await session.get(PhoneModelConfig, mid)).default_sale_price = D("270")
    await session.flush()
    e = await le.estimate(session, er(mid))
    assert (e["sell_value"]["amount"], e["sell_value"]["source"], e["sell_value"]["needs_price"]) == ("270.00", "MODEL_DEFAULT", True)
    assert any("default price" in n for n in e["notes"])


async def test_no_price_data_means_no_profit_not_a_made_up_one(session):
    e = await le.estimate(session, er(await model_id(session, "iPhone 13")))
    assert (e["sell_value"]["amount"], e["sell_value"]["needs_price"], e["profit"], e["roi_pct"], e["pay_up_to"], e["verdict"]) \
        == (None, True, None, None, None, "unknown")
    assert e["selling_costs"] is None and any("No sell value" in n for n in e["notes"])


async def test_your_own_sell_value_beats_the_data(session):
    mid = await observe(session, median="300")
    e = await le.estimate(session, er(mid, sell_value=D("350")))
    assert (e["sell_value"]["source"], e["sell_value"]["label"], e["sell_value"]["amount"]) == ("MANUAL", "your figure", "350.00")
    assert e["selling_costs"]["fees"] == "45.10" and e["selling_costs"]["total"] == "49.08"     # 350 x 12.8% + 30p, + 2.98 + 1.00
    assert e["profit"] == "96.23"                                                               # 350 - 49.08 - 204.69


async def test_the_other_models_price_is_never_borrowed(session):
    await observe(session, model="iPhone 13 Pro", median="500")
    e = await le.estimate(session, er(await model_id(session, "iPhone 13")))
    assert e["sell_value"]["source"] == "NONE"


# ================================================================== where you sell
async def test_only_ebay_charges_you_a_seller_fee(session):
    mid = await observe(session)
    ebay = await le.estimate(session, er(mid))
    for channel in ("vinted", "facebook", "other"):
        e = await le.estimate(session, er(mid, sell_channel=channel))
        assert e["selling_costs"]["fees"] == "0.00" and e["selling_costs"]["total"] == "3.98"
        assert D(e["profit"]) == D(ebay["profit"]) + D("38.70")


async def test_your_ebay_fee_settings_are_used(session):
    mid = await observe(session)
    await config_service.set_setting(session, "ebay_fee_pct_assumption", "10")
    await config_service.set_setting(session, "ebay_fixed_fee_assumption", "0.50")
    await config_service.set_setting(session, "default_postage_cost", "4")
    e = await le.estimate(session, er(mid))
    assert e["selling_costs"] == {"channel": "ebay", "fees": "30.50", "postage": "4.00", "packaging": "1.00", "total": "35.50"}


# ================================================================== faults and repair cost
async def test_a_cracked_screen_is_a_screen_to_replace(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid, price=D("150"), postage=D("0"), faults=["Screen"]))
    assert e["repair"]["parts"] == ["Screen"]
    assert (e["repair"]["total"], e["repair"]["contingency"]) == ("60.50", "5.50")      # £55 + 10% contingency
    assert e["repair"]["lines"] == [{"part": "Screen", "cost": "55.00", "why": "default"}]
    assert e["profit"] == "46.82" and "screen £55 (default)" in e["repair"]["basis"]


async def test_several_faults_add_up_with_one_contingency(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid, price=D("100"), postage=D("0"), faults=["Screen", "Back Glass", "Battery"]))
    assert [ln["part"] for ln in e["repair"]["lines"]] == ["Screen", "Back Glass", "Battery"]
    assert e["repair"]["total"] == "115.50"             # 55 + 30 + 20 = 105, + 10% = 115.50


async def test_your_own_part_costs_and_labour_settings_are_used(session):
    mid = await observe(session)
    await config_service.set_setting(session, "repair_part_cost_defaults", "screen=70, battery=25")
    await config_service.set_setting(session, "repair_labour_gbp", "10")
    await config_service.set_setting(session, "repair_contingency_pct", "0")
    e = await le.estimate(session, er(mid, faults=["Screen", "Battery"]))
    assert e["repair"]["total"] == "105.00" and e["repair"]["labour"] == "10.00"       # 70 + 25 + 10 labour


@pytest.mark.parametrize("health,added", [(79, True), (50, True), (1, True), (80, False), (81, False), (100, False)])
async def test_a_battery_under_80_percent_needs_replacing_and_80_or_more_is_fine(session, health, added):
    mid = await observe(session)
    e = await le.estimate(session, er(mid, price=D("150"), postage=D("0"), battery_health=health))
    assert e["repair"]["battery_added"] is added
    assert e["repair"]["parts"] == (["Battery"] if added else [])
    assert e["repair"]["total"] == ("22.00" if added else "0.00")                       # £20 + 10%
    assert any("under 80%" in n and "new battery" in n for n in e["notes"]) is added


async def test_a_ticked_battery_with_a_bad_reading_is_one_battery_not_two(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid, faults=["Battery"], battery_health=72))
    assert e["repair"]["parts"] == ["Battery"] and e["repair"]["total"] == "22.00" and e["repair"]["battery_added"] is False


async def test_a_ticked_battery_is_still_priced_when_the_reading_is_fine(session):
    e = await le.estimate(session, er(await observe(session), faults=["Battery"], battery_health=95))
    assert e["repair"]["parts"] == ["Battery"]          # you know better than the number (e.g. swollen)


async def test_no_battery_reading_is_flagged_not_assumed_bad(session):
    mid = await observe(session)
    na = await le.estimate(session, er(mid, battery_na=True, battery_health=40))
    assert na["repair"]["parts"] == [] and any("non-genuine" in n for n in na["notes"])
    unknown = await le.estimate(session, er(mid))
    assert unknown["repair"]["parts"] == [] and any("not entered" in n for n in unknown["notes"])


async def test_a_board_water_or_face_id_fault_is_a_gamble_not_a_repair(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid, price=D("60"), postage=D("0"), board_fault=True))
    assert e["verdict"] == "gamble" and any("gamble" in n for n in e["notes"]) and e["repair"]["total"] == "0.00"


async def test_you_can_override_the_repair_cost(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid, price=D("150"), postage=D("0"), faults=["Screen"], repair_cost=D("30")))
    assert (e["repair"]["total"], e["repair"]["overridden"], e["repair"]["basis"], e["repair"]["lines"]) == ("30.00", True, "entered by you", [])
    assert e["profit"] == "77.32"
    zero = await le.estimate(session, er(mid, faults=["Screen"], repair_cost=D("0")))
    assert zero["repair"]["total"] == "0.00", "£0 is an answer (a free part), not 'use the estimate'"


# ================================================================== the verdict
async def test_verdicts(session):
    mid = await observe(session)
    # paid £200: profit 57.32, ROI 28.7% | paid £232: profit 25.32 but ROI only 10.9% | paid £270: profit -12.68
    cases = {"good": "200", "thin": "232", "loss": "270"}
    for verdict, price in cases.items():
        e = await le.estimate(session, er(mid, price=D(price), postage=D("0")))
        assert e["verdict"] == verdict, (verdict, e["profit"], e["roi_pct"])
    thin_by_profit = await le.estimate(session, er(mid, price=D("240"), postage=D("0")))      # profit 17.32: positive but under £20
    assert thin_by_profit["verdict"] == "thin" and D(thin_by_profit["profit"]) == D("17.32")
    assert (await le.estimate(session, er(mid, price=D("250"), postage=D("20"), faults=["Screen"])))["verdict"] == "loss"


async def test_the_thresholds_are_your_settings(session):
    mid = await observe(session)
    await config_service.set_setting(session, "min_profit_gbp", "60")
    await config_service.set_setting(session, "min_roi_pct", "5")
    e = await le.estimate(session, er(mid))
    assert e["verdict"] == "thin" and e["thresholds"] == {"min_profit": "60.00", "min_roi": "5"}      # 52.63 < 60


async def test_a_suspiciously_cheap_phone_is_flagged(session):
    mid = await observe(session)
    cheap = await le.estimate(session, er(mid, price=D("90"), postage=D("0")))
    assert any("scam, lock or hidden damage" in n for n in cheap["notes"])
    declared_fault = await le.estimate(session, er(mid, price=D("90"), postage=D("0"), faults=["Screen"]))
    assert not any("scam" in n for n in declared_fault["notes"]), "cheap because it says it's broken is not suspicious"


# ================================================================== reading the listing text
def test_fault_hints_read_the_listing_like_the_buy_page_does():
    h = le.fault_hints("iPhone 11 128GB cracked screen\nbattery health 74%")
    assert h["parts"] == ["Screen", "Battery"] and h["battery_health"] == 74 and h["board_reason"] is None
    assert le.fault_hints("great phone, no cracks, battery health 91%") == {"parts": [], "board_reason": None, "battery_health": 91}
    assert le.fault_hints("iPhone 12 water damaged")["board_reason"]
    assert le.fault_hints("")["parts"] == []
    assert le.fault_hints("iPhone 13 cracked")["parts"] == ["Screen"]


def test_unknown_faults_and_silly_numbers_are_refused():
    for bad in (dict(faults=["Motherboard"]), dict(battery_health=101), dict(battery_health=-1), dict(price=D("-1")), dict(sell_channel="amazon")):
        with pytest.raises(Exception):
            le.EstimateRequest(phone_model_id=1, **bad)
    assert le.EstimateRequest(phone_model_id=1, faults=["screen", "SCREEN", "back glass"]).faults == ["Screen", "Back Glass"]


async def test_an_unknown_model_is_a_clear_error(session):
    with pytest.raises(le.EstimateError):
        await le.estimate(session, er(999999))


# ================================================================== saved with the purchase
async def phone_of(session, r):
    return (await session.execute(select(Phone).where(Phone.internal_id == r.internal_id).execution_options(populate_existing=True))).scalar_one()


async def faults_of(session, phone):
    return (await session.execute(select(PhoneFault).where(PhoneFault.phone_id == phone.id).order_by(PhoneFault.id))).scalars().all()


async def test_ticked_faults_become_real_faults_on_the_phone_with_their_part_types(session, actor_id):
    await observe(session, model="iPhone 13 Pro", storage="256GB", median="500")
    r = await li.import_listing(session, await req(session, acquisition="REPAIR", faults=["Screen", "Back Glass"], battery_health=88), actor_id)
    phone = await phone_of(session, r)
    faults = await faults_of(session, phone)
    assert [f.description for f in faults] == ["Screen needs replacing (spotted in the listing)", "Back Glass needs replacing (spotted in the listing)"]
    screen = await config_service.find_part_type(session, "Screen")
    assert faults[0].required_part_type_id == screen.id and all(f.status.value == "OPEN" for f in faults)
    assert (phone.battery_health, phone.battery_health_na) == (88, False)
    assert r.faults_logged == ["Screen", "Back Glass"]


async def test_a_battery_under_80_is_logged_as_a_fault_even_if_you_didnt_tick_it(session, actor_id):
    r = await li.import_listing(session, await req(session, battery_health=74), actor_id)
    faults = await faults_of(session, await phone_of(session, r))
    assert len(faults) == 1 and "Battery needs replacing (health 74%, under 80%)" in faults[0].description
    battery = await config_service.find_part_type(session, "Battery")
    assert faults[0].required_part_type_id == battery.id


async def test_a_battery_at_80_or_more_logs_no_fault_but_is_remembered(session, actor_id):
    r = await li.import_listing(session, await req(session, battery_health=80), actor_id)
    phone = await phone_of(session, r)
    assert await faults_of(session, phone) == [] and phone.battery_health == 80


async def test_no_battery_reading_is_remembered_as_such(session, actor_id):
    r = await li.import_listing(session, await req(session, battery_na=True, battery_health=50), actor_id)
    phone = await phone_of(session, r)
    assert phone.battery_health_na is True and phone.battery_health is None and await faults_of(session, phone) == []


async def test_a_board_fault_is_logged_without_a_part_type(session, actor_id):
    r = await li.import_listing(session, await req(session, board_fault=True, faults=["Screen"]), actor_id)
    faults = await faults_of(session, await phone_of(session, r))
    assert [f.required_part_type_id is None for f in faults] == [False, True]
    assert faults[1].description == le.BOARD_FAULT_LABEL and r.faults_logged == ["Screen", "Board / water / Face ID"]


async def test_the_estimate_is_saved_with_the_purchase_and_noted_on_the_phone(session, actor_id):
    await observe(session, model="iPhone 13 Pro", storage="256GB", median="500")
    r = await li.import_listing(session, await req(session, price=D("300"), postage=D("5"), faults=["Screen"], sell_channel="vinted"), actor_id)
    phone = await phone_of(session, r)
    assert "Estimate at purchase: sells for £500.00, based on sold prices (12 sales, 14 Nov); repair £60.50; profit +£130.52" in phone.notes
    from app.models.import_models import ListingImport
    row = (await session.execute(select(ListingImport))).scalar_one()
    est = row.snapshot["estimate"]
    assert est["inputs"] == {"channel": "vinted", "faults": ["Screen"], "board_fault": False, "battery_health": None}
    assert est["profit"] == r.estimate["profit"] == "130.52"          # 500 - 3.98 (Vinted: no fee) - 305 - 60.50
    assert est["selling_costs"]["channel"] == "vinted" and est["repair"]["parts"] == ["Screen"]


async def test_an_estimate_that_cannot_be_worked_out_never_stops_the_purchase(session, actor_id, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("pricing exploded")

    monkeypatch.setattr(le, "estimate", boom)
    r = await li.import_listing(session, await req(session), actor_id)
    phone = await phone_of(session, r)
    assert phone.internal_id.startswith("IP-") and "Estimate at purchase" not in phone.notes and r.estimate is None


async def test_parts_and_donors_have_no_estimate_and_no_faults(session, actor_id):
    d = await li.import_listing(session, await req(session, kind="DONOR", faults=["Screen"], battery_health=50), actor_id)
    p = await li.import_listing(session, await req(session, kind="PART", url="https://www.ebay.co.uk/itm/315784412345", part_type="Battery", faults=["Screen"]), actor_id)
    assert d.estimate is None and p.estimate is None and d.faults_logged == [] == p.faults_logged
    assert (await session.execute(select(func.count(PhoneFault.id)))).scalar_one() == 0


async def test_the_import_still_works_with_none_of_the_new_fields(session, actor_id):
    r = await li.import_listing(session, await req(session), actor_id)
    assert r.faults_logged == [] and (await session.execute(select(func.count(PhoneFault.id)))).scalar_one() == 0


# ================================================================== the endpoints
@pytest_asyncio.fixture()
async def fake_ebay():
    class Ebay:
        buy_apis_configured = True
        configured = True
        calls = 0
        fail = False
        empty = False

        async def get_sold_price_stats(self, query, condition_ids, days_back=90):
            Ebay.calls += 1
            if self.fail:
                raise EbayApiError("rate limited")
            if self.empty:
                return None
            return PriceStats(source="SOLD", sample_count=9, avg_price=D("310"), median_price=D("305"), min_price=D("250"), max_price=D("360"))

        async def get_active_listing_price_stats(self, query, condition_ids):
            return None
    Ebay.calls = 0
    return Ebay()


@pytest_asyncio.fixture()
async def eb_client(session, scope, photo_dir, public_hosts, actor_id, fake_ebay):  # noqa: F811
    api = ExtensionApi(api_key=KEY, actor_id=actor_id, scope=scope, ebay_client=fake_ebay)
    c = TestClient(TestServer(api.build_app()))
    await c.start_server()
    c.api, c.ebay = api, fake_ebay
    yield c
    await c.close()


async def test_the_estimate_endpoint(eb_client, session):
    mid = await observe(session)
    await session.commit()
    r = await eb_client.post("/ext/v1/estimate", headers=AUTH, json={"phone_model_id": mid, "storage": "128GB", "price": 200, "postage": 4.69,
                                                                        "faults": ["Screen"], "battery_health": 75, "sell_channel": "vinted"})
    d = await r.json()
    assert r.status == 200 and d["ok"] and d["repair"]["parts"] == ["Screen", "Battery"] and d["selling_costs"]["fees"] == "0.00"
    assert d["verdict"] in ("good", "thin", "loss") and d["pay_up_to"]["item"]


async def test_the_estimate_endpoint_refuses_bad_input_readably(eb_client, session):
    mid = await model_id(session, "iPhone 13")
    for bad in ({"phone_model_id": mid, "faults": ["Warp core"]}, {"phone_model_id": mid, "battery_health": 150},
                {"phone_model_id": 999999}, {"price": 5}):
        r = await eb_client.post("/ext/v1/estimate", headers=AUTH, json=bad)
        d = await r.json()
        assert r.status == 422 and d["code"] == "invalid" and d["error"], bad
    assert (await eb_client.post("/ext/v1/estimate", json={"phone_model_id": mid})).status == 401


async def test_analyse_and_catalog_carry_what_the_panel_needs(eb_client):
    a = await (await eb_client.post("/ext/v1/analyse", headers=AUTH, json={"url": VINTED, "title": "iPhone 13 Pro 256GB cracked screen",
                                                                            "description": "Battery health 74%"})).json()
    assert a["fault_hints"] == {"parts": ["Screen", "Battery"], "board_reason": None, "battery_health": 74}
    c = await (await eb_client.get("/ext/v1/catalog", headers=AUTH)).json()
    assert c["fault_parts"][:3] == ["Screen", "Back Glass", "Battery"] and c["battery_below"] == 80
    assert [x["id"] for x in c["sell_channels"]] == ["ebay", "vinted", "facebook", "other"]


async def test_fetch_price_adds_the_model_to_the_watchlist_and_returns_the_price(eb_client, session):
    mid = await model_id(session, "iPhone 13")
    r = await eb_client.post("/ext/v1/price/refresh", headers=AUTH, json={"phone_model_id": mid, "storage": "128GB"})
    d = await r.json()
    assert r.status == 200 and d == {"ok": True, "amount": "305.00", "source": "SOLD"}
    entry = (await session.execute(select(PriceWatchlistEntry).execution_options(populate_existing=True))).scalar_one()
    assert (entry.phone_model_id, entry.storage, entry.active) == (mid, "128GB", True)
    e = await (await eb_client.post("/ext/v1/estimate", headers=AUTH, json={"phone_model_id": mid, "storage": "128GB", "price": 200})).json()
    assert e["sell_value"]["amount"] == "305.00" and e["sell_value"]["source"] == "SOLD"


async def test_fetching_twice_in_a_minute_asks_ebay_once(eb_client, session):
    mid = await model_id(session, "iPhone 13")
    path = "/ext/v1/price/refresh"
    assert (await eb_client.post(path, headers=AUTH, json={"phone_model_id": mid, "storage": "128GB"})).status == 200
    asked = type(eb_client.ebay).calls                       # a refresh asks eBay once per condition bucket (working, faulty)
    assert asked > 0
    for _ in range(2):
        assert (await eb_client.post(path, headers=AUTH, json={"phone_model_id": mid, "storage": "128GB"})).status == 200
    assert type(eb_client.ebay).calls == asked, "repeat taps inside a minute don't hit eBay again"
    assert (await session.execute(select(func.count(PriceWatchlistEntry.id)))).scalar_one() == 1


async def test_fetch_price_without_ebay_keys_says_so(client, session):          # `client` has no ebay client configured
    mid = await model_id(session, "iPhone 13")
    r = await client.post("/ext/v1/price/refresh", headers=AUTH, json={"phone_model_id": mid})
    d = await r.json()
    assert r.status == 422 and d["code"] == "ebay_not_configured" and "EBAY_CLIENT_ID" in d["error"]


async def test_fetch_price_failures_change_nothing(eb_client, session):
    mid = await model_id(session, "iPhone 13")
    eb_client.ebay.empty = True
    r = await eb_client.post("/ext/v1/price/refresh", headers=AUTH, json={"phone_model_id": mid, "storage": "128GB"})
    assert r.status == 422 and "didn't return any prices" in (await r.json())["error"]
    eb_client.ebay.empty, eb_client.ebay.fail = False, True
    r = await eb_client.post("/ext/v1/price/refresh", headers=AUTH, json={"phone_model_id": mid, "storage": "128GB"})
    assert r.status == 502 and (await r.json())["code"] == "ebay_error"
    assert (await session.execute(select(func.count(PriceWatchlistEntry.id)))).scalar_one() == 0, "a failed fetch leaves no half-watched model"
    for bad in ({}, {"phone_model_id": "x"}, {"phone_model_id": 999999}):
        assert (await eb_client.post("/ext/v1/price/refresh", headers=AUTH, json=bad)).status == 422


async def test_importing_through_the_api_saves_faults_battery_and_estimate(eb_client, session):
    await observe(session, model="iPhone 13 Pro", storage="256GB", median="500")
    await session.commit()
    mid = await model_id(session, "iPhone 13 Pro")
    payload = body(mid, price=300, postage=5, acquisition="REPAIR", faults=["Screen"], battery_health=70, sell_channel="ebay",
                   sell_value=None, board_fault=False, battery_na=False, photos=[])
    r = await eb_client.post("/ext/v1/import", headers=AUTH, json=payload)
    d = await r.json()
    assert r.status == 201 and d["profit"] is not None and d["verdict"] in ("good", "thin", "loss")
    phone = (await session.execute(select(Phone).execution_options(populate_existing=True))).scalar_one()
    assert sorted(f.description.split(" needs")[0] for f in await faults_of(session, phone)) == ["Battery", "Screen"]
    assert phone.battery_health == 70
    bad = await eb_client.post("/ext/v1/import", headers=AUTH, json=body(mid, url="https://www.vinted.co.uk/items/99-x", faults=["Warp core"]))
    assert bad.status == 422


def test_money_signs_go_before_the_pound_sign():
    assert [le.signed_money(x) for x in ("52.63", "-71.62", "0.00", "-0.5")] == ["+£52.63", "-£71.62", "+£0.00", "-£0.50"]


async def test_a_loss_reads_as_a_loss_in_the_note_and_in_discord(session, actor_id):
    from app.bot.import_cards import import_embed
    await observe(session, model="iPhone 13 Pro", storage="256GB", median="200")
    r = await li.import_listing(session, await req(session, price=D("300"), postage=D("5")), actor_id)
    phone = await phone_of(session, r)
    assert "profit -£" in phone.notes and "£-" not in phone.notes
    card = import_embed(r).to_dict()
    assert any(f["name"] == "Est. profit" and f["value"].startswith("🔴 -£") for f in card["fields"])

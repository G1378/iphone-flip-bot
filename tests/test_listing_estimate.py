"""The browser extension's profit estimate: sell value, selling costs, repair (faults + the 80% battery rule),
profit / ROI / pay-up-to, how it's saved with the purchase, and the two endpoints behind the panel.

Hand-worked numbers used throughout (default settings): market price £300 -> less the 10% safety margin = sell value £270.
  eBay UK phone fees on £270: 6.9% = 18.63, regulatory 0.35% = 0.945, per-order 0.40 -> 19.98 (half-up)
  selling costs 19.98 + postage 2.98 + packaging 1.00 = 23.96
  buy £200 + £4.69 postage -> paid 204.69 -> profit 270 - 23.96 - 204.69 = 41.35, ROI 41.35 / 204.69 = 20.2%
(Min profit £20, min ROI 15%, repair contingency 10%, built-in part costs screen £55 / battery £20.)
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
    sv = e["sell_value"]
    assert (sv["market"], sv["amount"], sv["source"]) == ("300.00", "270.00", "SOLD")
    assert sv["adjustments"] == [{"label": "10% safety margin", "pct": "10", "amount": "-30.00"}]
    assert "12 sales" in sv["label"] and "14 Nov" in sv["label"] and not sv["needs_price"]
    assert e["selling_costs"] == {"channel": "ebay", "fees": "19.98", "fee_note": "6.9% + 0.35% + 40p per order",
                                  "postage": "2.98", "packaging": "1.00", "total": "23.96"}
    assert e["cost"] == {"item": "200.00", "postage": "4.69", "total_paid": "204.69"}
    assert (e["profit"], e["roi_pct"], e["repair"]["total"], e["verdict"]) == ("41.35", "20.2", "0.00", "good")


async def test_the_buy_page_still_uses_its_flat_fee_and_the_extension_uses_ebays_real_phone_fees(session):
    """The buy page's recommendation is unchanged (flat 12.8% + 30p). The extension uses the real phone schedule."""
    legacy = await pricing.sale_cost_breakdown(session, D("300"))
    assert (legacy.fees, legacy.total) == (D("38.70"), D("42.68"))
    real = await pricing.sale_cost_breakdown(session, D("300"), "ebay", fee_model="phone")
    assert (real.fees, real.total) == (D("22.15"), D("26.13"))          # 20.70 + 1.05 + 0.40, + 2.98 + 1.00
    mid = await observe(session)
    entry = PriceWatchlistEntry(phone_model_id=mid, storage="128GB", active=True)
    entry.phone_model = await session.get(PhoneModelConfig, mid)
    rec = await pricing.compute_recommendation(session, entry)
    assert (rec.resale_price, rec.sale_costs, rec.recommended_buy_used) == (D("300.00"), D("42.68"), D("237.32"))


async def test_pay_up_to_clears_both_your_minimum_profit_and_your_minimum_roi(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid))
    assert e["pay_up_to"] == {"total": "213.94", "item": "209.25"}      # ROI is the tighter limit here (226.04 by profit)
    at_limit = await le.estimate(session, er(mid, price=D("209.25")))   # ROI 15.004%, profit 32.10
    assert (at_limit["profit"], at_limit["verdict"]) == ("32.10", "good")
    over = await le.estimate(session, er(mid, price=D("209.27")))       # ROI 14.993%: displays as 15.0 but isn't 15
    assert over["verdict"] == "thin" and over["roi_pct"] == "15.0", "a couple of pence over breaks the ROI floor"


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
async def test_asking_prices_are_cut_by_your_haircut_then_the_margin_and_flagged(session):
    mid = await observe(session, median="320", source=PriceDataSource.ACTIVE_LISTING_ESTIMATE)
    await config_service.set_setting(session, "asking_price_haircut_pct", "10")
    e = await le.estimate(session, er(mid))
    assert (e["sell_value"]["market"], e["sell_value"]["amount"], e["sell_value"]["source"]) == ("288.00", "259.20", "ASKING")
    assert "10% off" in e["sell_value"]["label"] and any("asking prices" in n for n in e["notes"])


async def test_a_different_storage_is_never_priced_from_another_storages_data(session):
    """Prices are storage-specific: a 128GB's price says nothing about a 512GB."""
    mid = await observe(session, storage="128GB", median="300")
    other = await le.estimate(session, er(mid, storage="512GB"))
    assert other["sell_value"]["source"] == "NONE" and other["sell_value"]["amount"] is None and other["profit"] is None
    assert any("No sold-price data for iPhone 13 512GB in Used condition" in n for n in other["notes"])
    assert (await le.estimate(session, er(mid, storage="128GB")))["sell_value"]["source"] == "SOLD"


async def test_a_model_wide_price_is_not_used_for_a_specific_storage(session):
    mid = await observe(session, storage=None, median="280")            # tracked without splitting by storage
    e = await le.estimate(session, er(mid, storage="256GB"))
    assert e["sell_value"]["source"] == "NONE"
    assert (await pricing.resale_value(session, mid, "256GB")).amount == D("280.00"), "the buy page's own lookup is unchanged"
    assert (await pricing.resale_value(session, mid, "256GB", strict=True)).source == "NONE"


async def test_only_used_condition_prices_count_never_faulty_ones(session):
    mid = await observe(session, median="150", bucket=PriceConditionBucket.FAULTY)      # "for parts / not working" prices
    e = await le.estimate(session, er(mid))
    assert e["sell_value"]["source"] == "NONE"


async def test_no_storage_entered_says_prices_are_storage_specific(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid, storage=None))
    assert e["sell_value"]["source"] == "NONE" and any("Enter the storage" in n for n in e["notes"])


async def test_the_models_default_price_is_no_longer_a_fallback(session):
    mid = await model_id(session, "iPhone 13")
    (await session.get(PhoneModelConfig, mid)).default_sale_price = D("270")
    await session.flush()
    e = await le.estimate(session, er(mid))
    assert (e["sell_value"]["amount"], e["sell_value"]["source"], e["sell_value"]["needs_price"]) == (None, "NONE", True)
    assert (await pricing.resale_value(session, mid, "128GB")).source == "MODEL_DEFAULT", "the buy page still uses it"


async def test_no_price_data_means_no_profit_not_a_made_up_one(session):
    e = await le.estimate(session, er(await model_id(session, "iPhone 13")))
    assert (e["sell_value"]["amount"], e["sell_value"]["needs_price"], e["profit"], e["roi_pct"], e["pay_up_to"], e["verdict"]) \
        == (None, True, None, None, None, "unknown")
    assert e["selling_costs"] is None and any("Fetch a price or type your own" in n for n in e["notes"])


async def test_your_own_sell_value_beats_the_data_and_is_not_adjusted(session):
    mid = await observe(session, median="300")
    e = await le.estimate(session, er(mid, sell_value=D("350")))
    sv = e["sell_value"]
    assert (sv["source"], sv["label"], sv["amount"], sv["market"], sv["adjustments"]) == ("MANUAL", "your figure", "350.00", "350.00", [])
    assert e["selling_costs"]["fees"] == "25.78" and e["selling_costs"]["total"] == "29.76"     # 24.15 + 1.225 + 0.40
    assert e["profit"] == "115.55"                                                               # 350 - 29.76 - 204.69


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
        assert D(e["profit"]) == D(ebay["profit"]) + D(ebay["selling_costs"]["fees"]) == D("61.33")


async def test_your_ebay_fee_settings_are_used(session):
    mid = await observe(session)
    for key, value in (("ebay_phone_fee_pct", "9.9"), ("ebay_regulatory_fee_pct", "0"), ("ebay_per_order_fee", "0.50"),
                       ("default_postage_cost", "4")):
        await config_service.set_setting(session, key, value)
    e = await le.estimate(session, er(mid))
    # 270 x 9.9% = 26.73 + 0.50 per order
    assert e["selling_costs"] == {"channel": "ebay", "fees": "27.23", "fee_note": "9.9% + 50p per order", "postage": "4.00",
                                  "packaging": "1.00", "total": "32.23"}


# ================================================================== faults and repair cost
async def test_a_cracked_screen_is_a_screen_to_replace(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid, price=D("150"), postage=D("0"), faults=["Screen"]))
    assert e["repair"]["parts"] == ["Screen"]
    assert (e["repair"]["total"], e["repair"]["contingency"]) == ("60.50", "5.50")      # £55 + 10% contingency
    assert e["repair"]["lines"] == [{"part": "Screen", "cost": "55.00", "why": "default"}]
    assert e["profit"] == "35.54" and "screen £55 (default)" in e["repair"]["basis"]       # 270 - 23.96 - 150 - 60.50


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
    assert e["profit"] == "66.04"
    zero = await le.estimate(session, er(mid, faults=["Screen"], repair_cost=D("0")))
    assert zero["repair"]["total"] == "0.00", "£0 is an answer (a free part), not 'use the estimate'"


# ================================================================== the verdict
async def test_verdicts(session):
    mid = await observe(session)
    # sell value 270, selling costs 23.96. Paid £200: profit 46.04, ROI 23.0% | £216: profit 30.04 but ROI 13.9% | £250: -3.96
    cases = {"good": "200", "thin": "216", "loss": "250"}
    for verdict, price in cases.items():
        e = await le.estimate(session, er(mid, price=D(price), postage=D("0")))
        assert e["verdict"] == verdict, (verdict, e["profit"], e["roi_pct"])
    thin_by_profit = await le.estimate(session, er(mid, price=D("235"), postage=D("0")))      # profit 11.04: positive but under £20
    assert thin_by_profit["verdict"] == "thin" and D(thin_by_profit["profit"]) == D("11.04")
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
    assert h["parts"] == ["Screen", "Battery"] and h["battery_health"] == 74 and h["board_reason"] is None and h["face_id"] is False
    assert le.fault_hints("great phone, no cracks, battery health 91%") == {"parts": [], "board_reason": None, "face_id": False, "battery_health": 91}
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
    assert faults[1].description == le.BOARD_FAULT_LABEL and r.faults_logged == ["Screen", "Water / no power / board"]


async def test_the_estimate_is_saved_with_the_purchase_and_noted_on_the_phone(session, actor_id):
    await observe(session, model="iPhone 13 Pro", storage="256GB", median="500")
    r = await li.import_listing(session, await req(session, price=D("300"), postage=D("5"), faults=["Screen"], sell_channel="vinted"), actor_id)
    phone = await phone_of(session, r)
    assert ("Estimate at purchase: sells for £450.00, based on sold prices (12 sales, 14 Nov), less 10% safety margin; "
            "repair £60.50; profit +£80.52") in phone.notes
    from app.models.import_models import ListingImport
    row = (await session.execute(select(ListingImport))).scalar_one()
    est = row.snapshot["estimate"]
    assert est["inputs"] == {"channel": "vinted", "faults": ["Screen"], "board_fault": False, "face_id_broken": False, "battery_health": None}
    assert est["profit"] == r.estimate["profit"] == "80.52"           # 450 - 3.98 (Vinted: no fee) - 305 - 60.50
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
    assert a["fault_hints"] == {"parts": ["Screen", "Battery"], "board_reason": None, "face_id": False, "battery_health": 74}
    c = await (await eb_client.get("/ext/v1/catalog", headers=AUTH)).json()
    assert c["fault_parts"][:3] == ["Screen", "Back Glass", "Battery"] and c["battery_below"] == 80
    assert (c["face_id_pct"], c["sell_margin_pct"]) == ("30", "10")
    assert [x["id"] for x in c["sell_channels"]] == ["ebay", "vinted", "facebook", "other"]


async def test_fetch_price_adds_the_model_to_the_watchlist_and_returns_the_price(eb_client, session):
    mid = await model_id(session, "iPhone 13")
    r = await eb_client.post("/ext/v1/price/refresh", headers=AUTH, json={"phone_model_id": mid, "storage": "128GB"})
    d = await r.json()
    assert r.status == 200 and d == {"ok": True, "amount": "305.00", "source": "SOLD"}
    entry = (await session.execute(select(PriceWatchlistEntry).execution_options(populate_existing=True))).scalar_one()
    assert (entry.phone_model_id, entry.storage, entry.active) == (mid, "128GB", True)
    e = await (await eb_client.post("/ext/v1/estimate", headers=AUTH, json={"phone_model_id": mid, "storage": "128GB", "price": 200})).json()
    assert (e["sell_value"]["market"], e["sell_value"]["amount"], e["sell_value"]["source"]) == ("305.00", "274.50", "SOLD")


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


# ================================================================== eBay's real phone fees
async def test_ebay_uk_phone_fees_at_typical_prices(session):
    """Business seller, Mobile & Smart Phones: 6.9% (3% above £1,000) + 0.35% regulatory + 30p / 40p per order."""
    # (fees, effective % before the per-order fee): 6.9% + 0.35% = 7.25% up to £1,000; £1,500 = (69 + 15 + 5.25) / 1500 = 5.95%
    cases = {"300": ("22.15", "7.25"), "270": ("19.98", "7.25"), "8": ("0.88", "7.25"), "1500": ("89.65", "5.95")}
    for total, (fees, effective) in cases.items():
        got, eff, per_order, note = await pricing.ebay_phone_fees(session, D(total))
        assert (str(got), str(eff)) == (fees, effective), total
    assert (await pricing.ebay_phone_fees(session, D("300")))[3] == "6.9% + 0.35% + 40p per order"
    assert (await pricing.ebay_phone_fees(session, D("8")))[2] == D("0.30")
    assert (await pricing.ebay_phone_fees(session, D("10")))[2] == D("0.30") and (await pricing.ebay_phone_fees(session, D("10.01")))[2] == D("0.40")


async def test_the_old_default_overstated_phone_fees_by_about_70_percent(session):
    legacy, real = await pricing.sale_cost_breakdown(session, D("300")), await pricing.sale_cost_breakdown(session, D("300"), "ebay", fee_model="phone")
    assert legacy.fees == D("38.70") and real.fees == D("22.15")


async def test_a_private_seller_pays_no_ebay_fee(session):
    mid = await observe(session)
    await config_service.set_setting(session, "ebay_private_seller", "true")
    e = await le.estimate(session, er(mid))
    assert e["selling_costs"]["fees"] == "0.00" and "private seller" in e["selling_costs"]["fee_note"]
    assert e["selling_costs"]["total"] == "3.98" and e["profit"] == "61.33"
    await config_service.set_setting(session, "ebay_private_seller", "false")
    assert (await le.estimate(session, er(mid)))["selling_costs"]["fees"] == "19.98"


async def test_promoted_listings_and_a_changed_fee_schedule_are_just_settings(session):
    await config_service.set_setting(session, "ebay_promoted_pct", "5")
    fees, _, _, note = await pricing.ebay_phone_fees(session, D("300"))
    assert fees == D("37.15") and note == "6.9% + 0.35% + 5% promoted + 40p per order"
    await config_service.set_setting(session, "ebay_phone_fee_pct", "9.9")
    assert (await pricing.ebay_phone_fees(session, D("300")))[0] == D("46.15")


# ================================================================== the safety margin
async def test_the_safety_margin_is_a_setting_and_can_be_switched_off(session):
    mid = await observe(session)
    await config_service.set_setting(session, "sell_value_margin_pct", "20")
    e = await le.estimate(session, er(mid))
    assert (e["sell_value"]["amount"], e["sell_value"]["adjustments"]) == ("240.00", [{"label": "20% safety margin", "pct": "20", "amount": "-60.00"}])
    await config_service.set_setting(session, "sell_value_margin_pct", "0")
    e = await le.estimate(session, er(mid))
    assert (e["sell_value"]["amount"], e["sell_value"]["adjustments"]) == ("300.00", [])


def test_numbers_print_the_way_people_write_them():
    assert [le.num(D(x)) for x in ("10", "30", "0.35", "6.9", "100", "15.00")] == ["10", "30", "0.35", "6.9", "100", "15"]


# ================================================================== Face ID: can't be repaired, devalues the phone 30%
async def test_face_id_not_working_cuts_the_sell_value_by_30_percent(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid, face_id_broken=True))
    sv = e["sell_value"]
    assert (sv["market"], sv["amount"]) == ("300.00", "189.00")                       # 300 - 10% = 270, then - 30% = 189
    assert [(a["label"], a["amount"]) for a in sv["adjustments"]] == [("10% safety margin", "-30.00"), ("30% Face ID not working", "-81.00")]
    assert e["selling_costs"]["fees"] == "14.10" and e["profit"] == "-33.77"            # 189 - 18.08 - 204.69
    assert e["verdict"] == "loss" and any("Face ID can't be repaired" in n and "30%" in n for n in e["notes"])


async def test_face_id_is_priced_not_a_repair_and_not_a_gamble(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid, face_id_broken=True, price=D("100"), postage=D("0")))
    assert e["repair"]["parts"] == [] and e["repair"]["total"] == "0.00", "nothing to repair"
    assert e["verdict"] != "gamble" and D(e["profit"]) > 0


async def test_the_face_id_percentage_is_a_setting(session):
    mid = await observe(session)
    await config_service.set_setting(session, "face_id_devaluation_pct", "20")
    sv = (await le.estimate(session, er(mid, face_id_broken=True)))["sell_value"]
    assert sv["amount"] == "216.00" and sv["adjustments"][1]["label"] == "20% Face ID not working"


async def test_your_own_sell_value_is_not_cut_again_for_face_id(session):
    mid = await observe(session)
    e = await le.estimate(session, er(mid, face_id_broken=True, sell_value=D("200")))
    assert e["sell_value"]["amount"] == "200.00" and e["sell_value"]["adjustments"] == []
    assert any("exactly as typed" in n for n in e["notes"])


def test_face_id_is_read_from_the_listing_separately_from_a_gamble():
    assert le.fault_hints("iPhone 13 128GB, Face ID not working") == {"parts": [], "board_reason": None, "face_id": True, "battery_health": None}
    both = le.fault_hints("water damaged and the face id is broken")
    assert both["face_id"] is True and both["board_reason"] is not None and "Face ID" not in both["board_reason"]
    assert le.fault_hints("only water damage")["face_id"] is False
    assert le.fault_hints("Face ID works perfectly, no faults")["face_id"] is False


async def test_face_id_is_recorded_as_a_known_accepted_fault_that_needs_no_repair(session, actor_id):
    await observe(session, model="iPhone 13 Pro", storage="256GB", median="500")
    r = await li.import_listing(session, await req(session, face_id_broken=True), actor_id)
    phone = await phone_of(session, r)
    faults = await faults_of(session, phone)
    assert len(faults) == 1 and faults[0].description == le.FACE_ID_LABEL
    assert (faults[0].status.value, faults[0].required_part_type_id, faults[0].resolved_at is not None) == ("WONT_FIX", None, True)
    assert not [f for f in faults if f.status.value == "OPEN"], "nothing for the repair planner to wait on"
    assert r.faults_logged == ["Face ID (not repairable)"]
    assert "less 10% safety margin, less 30% Face ID not working" in phone.notes
    assert r.estimate["sell_value"]["adjustments"][1]["pct"] == "30"
    from app.models.import_models import ListingImport
    assert (await session.execute(select(ListingImport))).scalar_one().snapshot["estimate"]["inputs"]["face_id_broken"] is True


async def test_face_id_plus_a_repairable_fault_logs_both_correctly(session, actor_id):
    r = await li.import_listing(session, await req(session, face_id_broken=True, faults=["Screen"]), actor_id)
    faults = await faults_of(session, await phone_of(session, r))
    assert sorted((f.status.value, f.description.split(" ")[0]) for f in faults) == [("OPEN", "Screen"), ("WONT_FIX", "Face")]


async def test_the_estimate_endpoint_takes_face_id(eb_client, session):
    mid = await observe(session)
    await session.commit()
    base = {"phone_model_id": mid, "storage": "128GB", "price": 200, "postage": 4.69}
    plain = await (await eb_client.post("/ext/v1/estimate", headers=AUTH, json=base)).json()
    broken = await (await eb_client.post("/ext/v1/estimate", headers=AUTH, json={**base, "face_id_broken": True})).json()
    assert plain["sell_value"]["amount"] == "270.00" and broken["sell_value"]["amount"] == "189.00"

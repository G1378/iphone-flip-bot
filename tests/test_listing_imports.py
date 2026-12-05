"""The browser extension's back end: listing identity, form guessing, the three kinds of import, duplicate
protection, closing buy-page cards, saved photos and their lifetime, and the HTTP API itself."""
from __future__ import annotations

import datetime as dt
from contextlib import asynccontextmanager
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.extension_api import ExtensionApi, _AuthThrottle
from app.bot.import_cards import import_embed
from app.config import settings
from app.models.commerce_models import Order
from app.models.config_models import PhoneModelConfig
from app.models.enums import DealStatus
from app.models.import_models import ListingImport
from app.models.inventory_models import Part, Phone
from app.models.pricing_models import DealAlert
from app.models.task_models import Task
from app.services import config_service, listing_imports as li, listing_photos
from app.services.listing_imports import DuplicateListingError, ImportRequest, ListingImportError
from tests.conftest import model_id

D = Decimal
VINTED = "https://www.vinted.co.uk/items/4837261-iphone-13-pro-256gb?referrer=catalog&utm_source=share"
EBAY = "https://www.ebay.co.uk/itm/315784412345?_trkparms=abc&hash=item4a"
KEY = "k" * 32


async def req(session, **over) -> ImportRequest:
    base = dict(kind="PHONE", url=VINTED, title="iPhone 13 Pro 256GB Sierra Blue", phone_model_id=await model_id(session, "iPhone 13 Pro"),
                storage="256GB", colour="Sierra Blue", price=D("300"), postage=D("4.50"))
    base.update(over)
    return ImportRequest(**base)


# ================================================================== a listing's identity
@pytest.mark.parametrize("url,expected", [
    (VINTED, ("vinted", "vinted:4837261")),
    ("https://vinted.fr/items/4837261-iphone", ("vinted", "vinted:4837261")),
    (EBAY, ("ebay", "ebay:315784412345")),
    ("https://www.ebay.co.uk/itm/Apple-iPhone-13-128GB/315784412345?var=1", ("ebay", "ebay:315784412345")),
    ("https://m.facebook.com/marketplace/item/1234567890123456/?ref=search", ("facebook", "facebook:1234567890123456")),
    ("https://www.gumtree.com/p/mobile-phones/iphone-13/1493827364", ("gumtree", "gumtree:1493827364")),
    ("https://uk.webuy.com/product-detail/?id=SAPI13P256GGRA&categoryName=x", ("cex", "cex:sapi13p256ggra")),
    ("https://Shop.Example.com/Phones/iphone-13/?utm_source=a&fbclid=b&id=77", ("shop.example.com", "shop.example.com/phones/iphone-13?id=77")),
])
def test_a_listing_is_identified_by_what_it_is_not_how_you_reached_it(url, expected):
    assert li.normalise_listing_url(url) == expected


def test_tracking_parameters_never_make_a_second_identity():
    a = li.normalise_listing_url("https://shop.example.com/p/x?utm_campaign=1&id=5")
    b = li.normalise_listing_url("https://www.shop.example.com/p/x/?id=5&gclid=zz")
    assert a == b


@pytest.mark.parametrize("bad", ["", "not a url", "ftp://x.com/a", "javascript:alert(1)", "https://"])
def test_non_web_addresses_are_refused(bad):
    with pytest.raises(ListingImportError):
        li.normalise_listing_url(bad)


# ================================================================== guessing the form from the title
async def sug(session, title, description=""):
    return await li.suggest(session, title, description)


async def test_model_storage_and_colour_come_from_the_title(session):
    s = await sug(session, "Apple iPhone 13 Pro 256GB Sierra Blue unlocked")
    assert (s.kind, s.model, s.storage, s.colour, s.acquisition) == ("PHONE", "iPhone 13 Pro", "256GB", "Sierra Blue", "RESALE")


async def test_pro_max_is_not_mistaken_for_pro_or_base(session):
    assert (await sug(session, "iPhone 13 Pro Max 128GB")).model == "iPhone 13 Pro Max"
    assert (await sug(session, "iPhone 13 Pro 128GB")).model == "iPhone 13 Pro"
    assert (await sug(session, "iPhone 13 128GB")).model == "iPhone 13"
    assert (await sug(session, "iPhone 13 mini 128GB")).model == "iPhone 13 mini"
    assert (await sug(session, "iPhone XS Max 64GB")).model == "iPhone XS Max"
    assert (await sug(session, "iPhone XR 64GB")).model == "iPhone XR"


async def test_joined_up_and_aliased_names_still_match(session):
    assert (await sug(session, "iPhone13Pro 256gb")).model == "iPhone 13 Pro"
    assert (await sug(session, "iPhone SE 2020 64GB")).model == "iPhone SE (2nd generation)"
    assert (await sug(session, "Apple iPhone SE 3rd gen 128GB")).model == "iPhone SE (3rd generation)"


async def test_a_bare_number_is_not_a_model(session):
    s = await sug(session, "13 Pro 256GB boxed")
    assert s.phone_model_id is None and s.storage == "256GB"


async def test_it_does_not_guess_a_model_the_catalog_does_not_have(session):
    s = await sug(session, "iPhone 13 Ultra 128GB")      # no such model: "13" then "ultra" is not "13 Pro"
    assert s.model in (None, "iPhone 13")                # never a Pro / Pro Max it didn't say


async def test_a_title_naming_two_models_warns(session):
    s = await sug(session, "iPhone 11 or iPhone 12 128GB")
    assert s.model == "iPhone 11" and any("more than one model" in f for f in s.flags)


async def test_faults_mean_repair_but_negated_faults_do_not(session):
    assert (await sug(session, "iPhone 11 128GB cracked screen")).acquisition == "REPAIR"
    assert (await sug(session, "iPhone 11 128GB spares or repairs")).acquisition == "REPAIR"
    assert (await sug(session, "iPhone 11 128GB", "Works perfectly, no cracks, not faulty")).acquisition == "RESALE"


async def test_for_parts_is_still_a_phone_with_a_warning(session):
    s = await sug(session, "iPhone XR for parts")
    assert s.kind == "PHONE" and s.acquisition == "REPAIR" and any("Sold for parts" in f for f in s.flags)


async def test_replacement_parts_are_recognised_with_their_type(session):
    s = await sug(session, "iPhone 12 Pro Max replacement battery")
    assert (s.kind, s.part_type, s.model) == ("PART", "Battery", "iPhone 12 Pro Max")
    assert (await sug(session, "iPhone 11 OLED display screen")).part_type == "Screen"
    assert (await sug(session, "iPhone 13 charging port flex cable")).part_type == "Charging Port / Flex"
    assert (await sug(session, "iPhone 12 back glass")).part_type == "Back Glass"
    assert (await sug(session, "iPhone 12 rear camera")).part_type == "Rear Camera"


async def test_a_phone_that_mentions_a_part_is_still_a_phone(session):
    assert (await sug(session, "iPhone 11 128GB new battery fitted")).kind == "PHONE"
    assert (await sug(session, "iPhone 13 256GB cracked screen")).kind == "PHONE"


async def test_a_screen_protector_is_not_a_screen(session):
    assert (await sug(session, "iPhone 13 screen protector tempered glass")).kind == "PHONE"


async def test_lock_risk_is_flagged_not_blocked(session):
    s = await sug(session, "iPhone 13 128GB", "sold as seen, icloud locked")
    assert any("iCloud" in f for f in s.flags)
    assert not any("iCloud" in f for f in (await sug(session, "iPhone 13 128GB", "not icloud locked, factory reset")).flags)


async def test_description_is_used_only_when_the_title_has_no_model(session):
    s = await sug(session, "Mobile phone, great condition", "This is an iPhone 12 Pro Max 256GB in Graphite")
    assert (s.model, s.storage, s.colour) == ("iPhone 12 Pro Max", "256GB", "Graphite")
    assert any("description" in f for f in s.flags)


# ================================================================== importing a phone
async def test_importing_a_phone_makes_the_same_record_as_buy(session, actor_id):
    r = await li.import_listing(session, await req(session, storage="256", acquisition="REPAIR", imei="356938035643809",
                                                   seller="sam", fault="cracked back"), actor_id)
    phone = (await session.execute(select(Phone).where(Phone.internal_id == r.internal_id))).scalar_one()
    assert (phone.model, phone.storage, phone.colour, phone.imei) == ("iPhone 13 Pro", "256GB", "Sierra Blue", "356938035643809")
    assert phone.purchase_price == D("304.50")                       # item + postage is the cost basis
    assert phone.seller_source == "Vinted" and phone.current_status == "PURCHASED"
    assert phone.acquisition_type.value == "REPAIR" and phone.phone_model_id
    assert "vinted.co.uk/items/4837261" in phone.notes and "Seller: sam" in phone.notes and "Fault: cracked back" in phone.notes
    assert (r.kind, r.total_paid, r.site_label) == ("PHONE", D("304.50"), "Vinted")
    row = (await session.execute(select(ListingImport))).scalar_one()
    assert (row.listing_key, row.entity_type, row.entity_id) == ("vinted:4837261", "PHONE", phone.internal_id)
    assert row.snapshot["title"] == "iPhone 13 Pro 256GB Sierra Blue" and row.actor_discord_id == actor_id
    ticket = (await session.execute(select(Task).where(Task.phone_id == phone.id))).scalar_one()
    assert ticket.stage == "TEST" and ticket.status in ("TODO", "IN_PROGRESS")


async def test_the_listing_cannot_be_imported_twice_even_via_a_different_link(session, actor_id):
    await li.import_listing(session, await req(session), actor_id)
    for url in (VINTED, "https://www.vinted.co.uk/items/4837261", "https://www.vinted.fr/items/4837261-x?utm_source=y"):
        with pytest.raises(DuplicateListingError) as e:
            await li.import_listing(session, await req(session, url=url), actor_id)
        assert e.value.existing["source"] == "extension" and e.value.existing["internal_id"].startswith("IP-")
    assert (await session.execute(select(func.count(Phone.id)))).scalar_one() == 1


async def test_force_imports_it_again_under_its_own_key(session, actor_id):
    await li.import_listing(session, await req(session), actor_id)
    await li.import_listing(session, await req(session, force=True), actor_id)
    await li.import_listing(session, await req(session, force=True), actor_id)
    keys = (await session.execute(select(ListingImport.listing_key).order_by(ListingImport.id))).scalars().all()
    assert keys == ["vinted:4837261", "vinted:4837261#2", "vinted:4837261#3"]
    assert (await session.execute(select(func.count(Phone.id)))).scalar_one() == 3


async def test_a_model_that_is_switched_off_is_blocked(session, actor_id):
    mid = await model_id(session, "iPhone 13 Pro")
    (await session.get(PhoneModelConfig, mid)).active = False
    await session.flush()
    with pytest.raises(config_service.UnknownPhoneModelError):
        await li.import_listing(session, await req(session, phone_model_id=mid), actor_id)
    assert (await session.execute(select(func.count(Phone.id)))).scalar_one() == 0


async def test_a_model_id_that_does_not_exist_is_refused(session, actor_id):
    with pytest.raises(ListingImportError):
        await li.import_listing(session, await req(session, phone_model_id=999999), actor_id)


async def test_a_zero_price_is_refused_so_a_scraping_miss_cannot_log_a_free_phone(session, actor_id):
    with pytest.raises(ListingImportError):
        await li.import_listing(session, await req(session, price=D("0"), postage=D("0")), actor_id)


async def test_the_request_is_validated(session):
    for bad in (dict(price=D("-1")), dict(quantity=0), dict(url="x"), dict(acquisition="DONOR"), dict(kind="DONOR"), dict(kind="TABLET")):
        with pytest.raises(Exception):
            await req(session, **bad)


# ================================================================== bought for parts
async def test_a_buy_for_parts_import_is_an_ordinary_phone_with_the_parts_plan(session, actor_id):
    r = await li.import_listing(session, await req(session, acquisition="PARTS", title="iPhone 13 Pro for parts", price=D("60"),
                                                   postage=D("3"), locked=True), actor_id)
    phone = (await session.execute(select(Phone).where(Phone.internal_id == r.internal_id))).scalar_one()
    assert phone.purchase_price == D("63.00") and phone.current_status == "PURCHASED" and phone.acquisition_type.value == "PARTS"
    assert r.internal_id.startswith("IP-") and r.acquisition == "PARTS" and phone.lock_status.value == "LOCKED"


# ================================================================== parts
async def test_a_part_becomes_an_ordered_order_not_stock(session, actor_id):
    r = await li.import_listing(session, await req(
        session, kind="PART", url=EBAY, title="iPhone 13 Pro battery", part_type="battery", quantity=2, price=D("12.50"),
        postage=D("2.99"), colour=None), actor_id)
    order = (await session.execute(select(Order).where(Order.internal_id == r.internal_id))).scalar_one()
    await session.refresh(order, ["lines"])
    assert (order.status, order.supplier, order.shipping_cost) == ("ORDERED", "eBay", D("2.99"))
    assert len(order.lines) == 1 and order.lines[0].quantity == 2 and order.lines[0].unit_cost == D("12.50")
    assert (await session.execute(select(func.count(Part.id)))).scalar_one() == 0     # nothing in stock until /receive
    assert r.total_paid == D("27.99") and r.label == "2× Battery for iPhone 13 Pro" and r.internal_id.startswith("PO-")
    assert (await session.execute(select(ListingImport.entity_type))).scalar_one() == "ORDER"


async def test_a_part_tick_box_for_already_received_creates_the_stock(session, actor_id):
    r = await li.import_listing(session, await req(session, kind="PART", url=EBAY, part_type="Screen", quantity=3,
                                                   price=D("20"), received=True), actor_id)
    parts = (await session.execute(select(Part))).scalars().all()
    assert len(parts) == 3 and all(p.status == "AVAILABLE" and p.cost == D("20.00") for p in parts)
    assert sorted(r.part_ids) == sorted(p.internal_id for p in parts) and r.received
    assert (await session.execute(select(Order.status))).scalar_one() == "RECEIVED"


async def test_a_new_part_type_is_created_like_order_does(session, actor_id):
    await li.import_listing(session, await req(session, kind="PART", url=EBAY, part_type="Wireless Charging Coil", price=D("5")), actor_id)
    assert (await config_service.find_part_type(session, "Wireless Charging Coil")) is not None


async def test_a_part_needs_to_say_which_part(session, actor_id):
    with pytest.raises(ListingImportError):
        await li.import_listing(session, await req(session, kind="PART", url=EBAY, part_type="  ", price=D("5")), actor_id)


# ================================================================== the buy page
async def _deal(session, *, item_id, source="VINTED", status="PENDING", model="iPhone 13 Pro", phone_id=None):
    alert = DealAlert(ebay_item_id=item_id, source=source, status=status, phone_model_id=await model_id(session, model),
                      title="iPhone 13 Pro", bucket="USED", price=D("280"), postage=D("4"), buyer_fee=D("0"), max_buy=D("320"),
                      url="https://x/y", phone_id=phone_id)
    session.add(alert)
    await session.flush()
    return alert


async def test_pressing_bought_on_a_pending_vinted_card_closes_it(session, actor_id):
    alert = await _deal(session, item_id="vinted:4837261")
    r = await li.import_listing(session, await req(session), actor_id)
    await session.refresh(alert)
    phone = (await session.execute(select(Phone).where(Phone.internal_id == r.internal_id))).scalar_one()
    assert (alert.status, alert.phone_id, alert.decided_by_discord_id) == (DealStatus.BOUGHT.value, phone.id, actor_id)
    assert r.closed_deal_id == alert.id
    assert (await session.execute(select(func.count(Phone.id)))).scalar_one() == 1        # one phone, not two


@pytest.mark.parametrize("stored", ["315784412345", "v1|315784412345|0"])
async def test_ebay_cards_match_however_ebay_spelt_the_item_id(session, actor_id, stored):
    alert = await _deal(session, item_id=stored, source="EBAY")
    r = await li.import_listing(session, await req(session, url=EBAY), actor_id)
    await session.refresh(alert)
    assert alert.status == "BOUGHT" and r.closed_deal_id == alert.id


async def test_a_rejected_card_for_the_same_listing_is_closed_too(session, actor_id):
    alert = await _deal(session, item_id="vinted:4837261", status="REJECTED")
    r = await li.import_listing(session, await req(session), actor_id)
    await session.refresh(alert)
    assert alert.status == "BOUGHT" and r.closed_deal_id == alert.id


async def test_a_listing_already_bought_from_its_card_is_a_duplicate(session, actor_id):
    first = await li.import_listing(session, await req(session, url="https://www.vinted.co.uk/items/999-x"), actor_id)
    phone = (await session.execute(select(Phone).where(Phone.internal_id == first.internal_id))).scalar_one()
    await _deal(session, item_id="vinted:555", status="BOUGHT", phone_id=phone.id)
    with pytest.raises(DuplicateListingError) as e:
        await li.import_listing(session, await req(session, url="https://www.vinted.co.uk/items/555-y"), actor_id)
    assert e.value.existing["source"] == "buy-page" and e.value.existing["internal_id"] == first.internal_id


async def test_parts_never_touch_deal_cards(session, actor_id):
    alert = await _deal(session, item_id="vinted:4837261")
    await li.import_listing(session, await req(session, kind="PART", part_type="Battery"), actor_id)
    await session.refresh(alert)
    assert alert.status == "PENDING"


# ================================================================== catalog + analyse
async def test_catalog_lists_models_with_their_options_and_part_types(session):
    cat = await li.build_catalog(session)
    pro = next(m for m in cat["models"] if m["name"] == "iPhone 13 Pro")
    assert "256GB" in pro["storages"] and "Sierra Blue" in pro["colours"] and pro["id"]
    assert "Battery" in cat["part_types"] and len(cat["models"]) > 40


async def test_analyse_reports_a_duplicate_and_a_guess(session, actor_id):
    out = await li.analyse(session, VINTED, "iPhone 13 Pro 256GB Sierra Blue")
    assert out["duplicate"] is None and out["suggestion"]["model"] == "iPhone 13 Pro" and out["site_label"] == "Vinted"
    await li.import_listing(session, await req(session), actor_id)
    assert (await li.analyse(session, VINTED + "&x=1", "t"))["duplicate"]["internal_id"].startswith("IP-")


def test_the_discord_card_says_what_to_do_next():
    base = dict(import_id=1, site="vinted", site_label="Vinted", url="https://v/1", title="t", total_paid=D("10"), label="x")
    assert "/receive PO-000001" in str(import_embed(li.ImportResult(kind="PART", internal_id="PO-000001", **base)).to_dict())
    assert "Buy for parts" in str(import_embed(li.ImportResult(kind="PHONE", internal_id="IP-000002", acquisition="PARTS", **base)).to_dict())
    e = import_embed(li.ImportResult(kind="PHONE", internal_id="IP-000001", closed_deal_id=7, acquisition="REPAIR", **base)).to_dict()
    assert "Deal #7" in str(e) and "Repair" in str(e)


# ================================================================== photos
@pytest.fixture()
def photo_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "extension_photo_dir", str(tmp_path / "photos"))
    return tmp_path / "photos"


def mock_images():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "gone" in path or "nope" in path:
            return httpx.Response(404)
        if path.endswith("/big.jpg"):
            return httpx.Response(200, content=b"x" * (listing_photos.MAX_BYTES + 1), headers={"content-type": "image/jpeg"})
        if path.endswith("/redir"):
            return httpx.Response(302, headers={"location": "http://private.local/secret.jpg"})
        if path.endswith(".jpg"):
            return httpx.Response(200, content=b"\xff\xd8jpegdata", headers={"content-type": "image/jpeg"})
        if path.endswith(".png"):
            return httpx.Response(200, content=b"\x89PNGdata", headers={"content-type": "image/png; charset=binary"})
        if path.endswith(".html"):
            return httpx.Response(200, content=b"<html>", headers={"content-type": "text/html"})
        return httpx.Response(404)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


@pytest.fixture()
def public_hosts(monkeypatch):
    async def fake(host):
        return host is not None and not host.startswith("private")
    monkeypatch.setattr(listing_photos, "host_is_public", fake)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "192.168.1.20", "10.0.0.5", "169.254.169.254", "100.64.0.1", "::1", None, ""])
async def test_photo_downloads_refuse_your_own_network(host):
    assert await listing_photos.host_is_public(host) is False


async def test_a_public_address_is_allowed():
    assert await listing_photos.host_is_public("8.8.8.8") is True


def test_photo_folders_cannot_escape_the_photo_root(photo_dir):
    for bad in ("../etc", "IP-1", "/tmp/x", "ip-000001", "IP-000001/../x"):
        with pytest.raises(ValueError):
            listing_photos.photo_dir(bad)
    assert listing_photos.photo_dir("IP-000123") == photo_dir / "IP-000123"


async def test_photos_are_saved_in_order_and_bad_ones_skipped(photo_dir, public_hosts):
    urls = ["https://img.test/a.jpg", "https://img.test/gone.jpg", "https://img.test/page.html", "https://img.test/b.png",
            "https://private.local/c.jpg", "https://img.test/redir", "https://img.test/big.jpg", "ftp://img.test/d.jpg"]
    async with mock_images() as client:
        saved = await listing_photos.download_photos(urls, "IP-000001", referer="https://v/1", client=client)
    assert saved == ["01.jpg", "02.png"]
    assert (photo_dir / "IP-000001" / "01.jpg").read_bytes() == b"\xff\xd8jpegdata"


async def test_no_photos_saved_leaves_no_empty_folder(photo_dir, public_hosts):
    async with mock_images() as client:
        assert await listing_photos.download_photos(["https://img.test/nope.jpg"], "IP-000002", client=client) == []
    assert not (photo_dir / "IP-000002").exists()


async def test_the_photo_limit_is_respected(photo_dir, public_hosts, monkeypatch):
    monkeypatch.setattr(settings, "extension_photos_per_listing", 2)
    async with mock_images() as client:
        saved = await listing_photos.download_photos([f"https://img.test/{i}.jpg" for i in range(5)], "IP-000003", client=client)
    assert len(saved) == 2


async def _import_with_photos(session, actor_id, **over):
    r = await li.import_listing(session, await req(session, photos=["https://img.test/a.jpg"], **over), actor_id)
    files = await listing_photos.download_photos(r.photo_urls, r.internal_id, client=mock_images())
    await li.record_photos(session, r.import_id, files)
    return r


async def test_a_phones_photos_stay_until_it_is_sold(session, actor_id, photo_dir, public_hosts):
    r = await _import_with_photos(session, actor_id)
    folder = photo_dir / r.internal_id
    assert folder.exists()
    for status in ("PURCHASED", "TESTED", "LISTED", "REPAIR_REQUIRED"):
        (await session.execute(select(Phone))).scalar_one().current_status = status
        await session.flush()
        assert await listing_photos.cleanup_photos(session) == [] and folder.exists()

    (await session.execute(select(Phone))).scalar_one().current_status = "SOLD"
    await session.flush()
    assert await listing_photos.cleanup_photos(session) == [r.internal_id]
    assert not folder.exists()
    row = (await session.execute(select(ListingImport))).scalar_one()
    assert row.photos_deleted_at is not None and row.photo_files == [] and row.snapshot["title"]   # the record stays
    assert await listing_photos.cleanup_photos(session) == []                                       # and it is not done twice


@pytest.mark.parametrize("status", ["SHIPPED", "COMPLETE", "SCRAPPED"])
async def test_anything_after_sold_also_clears_the_photos(session, actor_id, photo_dir, public_hosts, status):
    r = await _import_with_photos(session, actor_id)
    (await session.execute(select(Phone))).scalar_one().current_status = status
    await session.flush()
    assert await listing_photos.cleanup_photos(session) == [r.internal_id]


async def test_photos_of_a_phone_go_when_it_is_fully_harvested(session, actor_id, photo_dir, public_hosts):
    r = await _import_with_photos(session, actor_id, acquisition="PARTS")
    assert await listing_photos.cleanup_photos(session) == []
    (await session.execute(select(Phone))).scalar_one().current_status = "HARVESTED"
    await session.flush()
    assert await listing_photos.cleanup_photos(session) == [r.internal_id] and not (photo_dir / r.internal_id).exists()


async def test_part_order_photos_go_thirty_days_after_it_is_received(session, actor_id, photo_dir, public_hosts):
    r = await _import_with_photos(session, actor_id, kind="PART", url=EBAY, part_type="Battery", price=D("9"))
    assert await listing_photos.cleanup_photos(session) == []                      # ordered, not received
    order = (await session.execute(select(Order))).scalar_one()
    order.status, order.received_date = "RECEIVED", dt.date(2026, 9, 1)
    await session.flush()
    assert await listing_photos.cleanup_photos(session, today=dt.date(2026, 9, 30)) == []       # day 29
    assert await listing_photos.cleanup_photos(session, today=dt.date(2026, 10, 1)) == [r.internal_id]   # day 30


async def test_a_cancelled_order_clears_its_photos_at_once(session, actor_id, photo_dir, public_hosts):
    r = await _import_with_photos(session, actor_id, kind="PART", url=EBAY, part_type="Battery", price=D("9"))
    (await session.execute(select(Order))).scalar_one().status = "CANCELLED"
    await session.flush()
    assert await listing_photos.cleanup_photos(session) == [r.internal_id]


# ================================================================== the HTTP API
@pytest.fixture()
def scope(engine):
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    @asynccontextmanager
    async def _scope():
        async with factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise
    return _scope


@pytest_asyncio.fixture()
async def api(session, scope, photo_dir, public_hosts, actor_id):
    return ExtensionApi(api_key=KEY, actor_id=actor_id, scope=scope, on_imported=AsyncMock(), on_deal_closed=AsyncMock(),
                        http_client=mock_images())


@pytest_asyncio.fixture()
async def client(api):
    c = TestClient(TestServer(api.build_app()))
    await c.start_server()
    yield c
    await c.close()


AUTH = {"Authorization": f"Bearer {KEY}"}


def body(model_id_: int, **over):
    b = dict(kind="PHONE", url=VINTED, title="iPhone 13 Pro 256GB", phone_model_id=model_id_, storage="256GB",
             price=300, postage=4.5, photos=["https://img.test/a.jpg", "https://img.test/b.png"])
    b.update(over)
    return b


async def test_every_endpoint_needs_the_key(client, api):
    for method, path in (("get", "/ext/v1/ping"), ("get", "/ext/v1/catalog"), ("post", "/ext/v1/analyse"), ("post", "/ext/v1/import")):
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": KEY}, {"Authorization": "Basic " + KEY}):
            api.throttle._fails.clear()          # this loop makes more wrong attempts than the lockout allows
            r = await getattr(client, method)(path, headers=headers)
            assert r.status == 401 and (await r.json())["code"] == "unauthorised"
    api.throttle._fails.clear()
    assert (await (await client.get("/ext/v1/ping", headers=AUTH)).json())["ok"] is True


def test_the_lockout_counts_recent_failures_only():
    t = _AuthThrottle(limit=3, window=100)
    for i in range(3):
        assert not t.blocked("ip", now=1000 + i)
        t.record_failure("ip", now=1000 + i)
    assert t.blocked("ip", now=1010) and not t.blocked("other", now=1010)
    assert not t.blocked("ip", now=1200)                                  # the window has passed


async def test_ten_wrong_keys_lock_the_address_out_even_for_the_right_key(client):
    for _ in range(10):
        assert (await client.get("/ext/v1/ping", headers={"Authorization": "Bearer nope"})).status == 401
    r = await client.get("/ext/v1/ping", headers=AUTH)
    assert r.status == 429 and (await r.json())["code"] == "too_many_attempts"


async def test_catalog_endpoint(client):
    data = await (await client.get("/ext/v1/catalog", headers=AUTH)).json()
    assert data["ok"] and any(m["name"] == "iPhone 13 Pro" for m in data["models"]) and "Battery" in data["part_types"]


async def test_analyse_endpoint(client):
    r = await client.post("/ext/v1/analyse", headers=AUTH, json={"url": VINTED, "title": "iPhone 12 Pro Max 256GB Graphite"})
    data = await r.json()
    assert r.status == 200 and data["duplicate"] is None and data["site_label"] == "Vinted"
    assert (data["suggestion"]["model"], data["suggestion"]["colour"]) == ("iPhone 12 Pro Max", "Graphite")


async def test_import_endpoint_end_to_end(client, api, session, photo_dir):
    mid = await model_id(session, "iPhone 13 Pro")
    r = await client.post("/ext/v1/import", headers=AUTH, json=body(mid))
    data = await r.json()
    assert r.status == 201 and data["ok"] and data["internal_id"].startswith("IP-") and data["total_paid"] == "304.50"
    await api.wait_idle()
    phone = (await session.execute(select(Phone).execution_options(populate_existing=True))).scalar_one()
    assert phone.purchase_price == D("304.50") and phone.internal_id == data["internal_id"]
    api.on_imported.assert_awaited_once()
    assert api.on_imported.await_args.args[0].internal_id == data["internal_id"]
    api.on_deal_closed.assert_not_awaited()
    assert sorted(p.name for p in (photo_dir / data["internal_id"]).iterdir()) == ["01.jpg", "02.png"]
    row = (await session.execute(select(ListingImport).execution_options(populate_existing=True))).scalar_one()
    assert row.photo_files == ["01.jpg", "02.png"]


async def test_importing_twice_answers_409_with_what_already_exists(client, session):
    mid = await model_id(session, "iPhone 13 Pro")
    first = await (await client.post("/ext/v1/import", headers=AUTH, json=body(mid))).json()
    r = await client.post("/ext/v1/import", headers=AUTH, json=body(mid))
    data = await r.json()
    assert r.status == 409 and data["code"] == "duplicate" and data["existing"]["internal_id"] == first["internal_id"]
    forced = await client.post("/ext/v1/import", headers=AUTH, json=body(mid, force=True))
    assert forced.status == 201


async def test_two_clicks_at_once_make_one_phone(client, session):
    import asyncio
    mid = await model_id(session, "iPhone 13 Pro")
    results = await asyncio.gather(*[client.post("/ext/v1/import", headers=AUTH, json=body(mid, photos=[])) for _ in range(4)])
    statuses = sorted(r.status for r in results)
    assert statuses == [201, 409, 409, 409]
    assert (await session.execute(select(func.count(Phone.id)))).scalar_one() == 1


async def test_a_switched_off_model_is_a_422_with_a_hint(client, session, scope):
    mid = await model_id(session, "iPhone 13 Pro")
    async with scope() as s:
        (await s.get(PhoneModelConfig, mid)).active = False
    r = await client.post("/ext/v1/import", headers=AUTH, json=body(mid))
    data = await r.json()
    assert r.status == 422 and data["code"] == "unknown_model" and "phone-models add" in data["hint"]
    assert (await session.execute(select(func.count(Phone.id)))).scalar_one() == 0


async def test_bad_input_is_a_readable_422_and_changes_nothing(client, session):
    mid = await model_id(session, "iPhone 13 Pro")
    for bad in (body(mid, price=-5), body(mid, price=0, postage=0), body(mid, kind="TABLET"), body(mid, url="nope"),
                {"kind": "PHONE"}):
        r = await client.post("/ext/v1/import", headers=AUTH, json=bad)
        data = await r.json()
        assert r.status == 422 and data["code"] == "invalid" and data["error"]
    r = await client.post("/ext/v1/import", headers=AUTH, data="not json")
    assert r.status == 422
    assert (await session.execute(select(func.count(Phone.id)))).scalar_one() == 0
    assert (await session.execute(select(func.count(ListingImport.id)))).scalar_one() == 0


async def test_a_failed_import_leaves_no_half_record(client, session):
    mid = await model_id(session, "iPhone 13 Pro")
    r = await client.post("/ext/v1/import", headers=AUTH, json=body(mid, kind="PART", part_type="", url=EBAY))
    assert r.status == 422
    assert (await session.execute(select(func.count(ListingImport.id)))).scalar_one() == 0     # the claim was rolled back
    ok = await client.post("/ext/v1/import", headers=AUTH, json=body(mid, kind="PART", part_type="Battery", url=EBAY, photos=[]))
    assert ok.status == 201


async def test_importing_a_deal_listing_refreshes_its_discord_card(client, api, session, scope):
    mid = await model_id(session, "iPhone 13 Pro")
    async with scope() as s:
        a = await _deal(s, item_id="vinted:4837261")
        alert_id = a.id
    r = await client.post("/ext/v1/import", headers=AUTH, json=body(mid, photos=[]))
    assert (await r.json())["closed_deal_id"] == alert_id
    await api.wait_idle()
    api.on_deal_closed.assert_awaited_once_with(alert_id)


async def test_a_discord_failure_does_not_undo_the_import(client, api, session):
    api.on_imported.side_effect = RuntimeError("discord is down")
    mid = await model_id(session, "iPhone 13 Pro")
    r = await client.post("/ext/v1/import", headers=AUTH, json=body(mid, photos=[]))
    assert r.status == 201
    await api.wait_idle()
    assert (await session.execute(select(func.count(Phone.id)))).scalar_one() == 1


async def test_dead_photo_links_do_not_fail_the_import(client, api, session):
    mid = await model_id(session, "iPhone 13 Pro")
    r = await client.post("/ext/v1/import", headers=AUTH, json=body(mid, photos=["https://img.test/gone.jpg"]))
    assert r.status == 201
    await api.wait_idle()
    row = (await session.execute(select(ListingImport).execution_options(populate_existing=True))).scalar_one()
    assert row.photo_files == []


async def test_oversized_bodies_are_rejected(client):
    r = await client.post("/ext/v1/analyse", headers=AUTH, data="x" * (300 * 1024))
    assert r.status == 413


def test_the_api_is_off_without_a_long_enough_key(monkeypatch):
    monkeypatch.setattr(settings, "extension_api_key", "short")
    monkeypatch.setattr(settings, "discord_bootstrap_admin_ids", "123")
    assert not settings.extension_api_configured
    monkeypatch.setattr(settings, "extension_api_key", "k" * 24)
    assert settings.extension_api_configured and settings.extension_actor_id == 123
    monkeypatch.setattr(settings, "discord_bootstrap_admin_ids", "")
    assert not settings.extension_api_configured                       # nobody to record as the buyer
    monkeypatch.setattr(settings, "extension_discord_user_id", 77)
    assert settings.extension_api_configured and settings.extension_actor_id == 77


def test_blank_extension_settings_in_env_do_not_crash_the_bot(monkeypatch):
    """.env.example once shipped `EXTENSION_DISCORD_USER_ID=` blank, which made the whole bot fail to start."""
    from app.config import Settings
    for blank in ("", "   "):
        assert Settings(_env_file=None, extension_discord_user_id=blank).extension_discord_user_id is None
    monkeypatch.setenv("EXTENSION_DISCORD_USER_ID", "")
    monkeypatch.setenv("EXTENSION_API_KEY", "")
    s = Settings(_env_file=None)
    assert s.extension_discord_user_id is None and not s.extension_api_configured
    assert Settings(_env_file=None, extension_discord_user_id="123").extension_discord_user_id == 123

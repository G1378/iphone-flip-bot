from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.integrations.ebay.interface import EbayClientInterface, PriceStats
from app.models.config_models import PhoneModelConfig
from app.models.enums import InventoryEventType, PriceConditionBucket, PriceDataSource
from app.models.inventory_models import Phone
from app.models.pricing_models import PriceObservation, PriceWatchlistEntry
from app.models.repair_models import Repair
from app.services import config_service
from app.services.events import log_event

TWO_DP = Decimal("0.01")

# eBay condition IDs. "3000" (Used) and "7000" (For parts or not working)
# are stable, well-documented IDs used broadly across eBay's category
# tree. If your specific eBay category uses more granular sub-grades
# (e.g. separate "Very Good"/"Good"/"Acceptable" IDs), you can broaden
# these lists - they're passed straight through to the conditionIds
# filter on both the Browse and Marketplace Insights APIs.
USED_CONDITION_IDS = ["3000"]
FAULTY_CONDITION_IDS = ["7000"]

MIN_SOLD_SAMPLES = 3  # below this, fall back to active-listing estimate even if sold data exists


SIBLING_WORDS = _SIBLING_WORDS = ("pro", "max", "plus", "mini")


def build_search_query(phone_model: PhoneModelConfig, storage: Optional[str]) -> str:
    """eBay keyword query for ONE exact model. Siblings of the same generation share
    most of their name ("iPhone 13" is a substring of "iPhone 13 Pro Max") and sell
    for very different prices, so words that belong to a sibling but not to this model
    are excluded with eBay's minus syntax."""
    bits = [phone_model.manufacturer, phone_model.model, phone_model.variant, storage]
    return " ".join([b for b in bits if b] + sibling_exclusions(phone_model))


def sibling_exclusions(phone_model: PhoneModelConfig) -> list[str]:
    """['-pro', '-max', ...]: eBay minus-terms for the words that belong to this model's siblings."""
    words = {w.lower() for b in (phone_model.manufacturer, phone_model.model, phone_model.variant) if b
             for w in b.replace("(", " ").replace(")", " ").split()}
    return [f"-{w}" for w in _SIBLING_WORDS if w not in words]


# ----------------------------------------------------------------------
# Watchlist management
# ----------------------------------------------------------------------
async def add_to_watchlist(session: AsyncSession, phone_model: PhoneModelConfig, storage: Optional[str],
                            actor_discord_id: int) -> PriceWatchlistEntry:
    existing_stmt = select(PriceWatchlistEntry).where(
        PriceWatchlistEntry.phone_model_id == phone_model.id, PriceWatchlistEntry.storage == storage,
    )
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()
    if existing:
        existing.active = True
        await session.flush()
        return existing

    entry = PriceWatchlistEntry(phone_model=phone_model, storage=storage, created_by_discord_id=actor_discord_id)
    session.add(entry)
    await session.flush()
    await log_event(
        session, event_type=InventoryEventType.PRICE_WATCHLIST_ADDED.value, entity_type="SYSTEM",
        entity_id="SYSTEM", actor_discord_id=actor_discord_id,
        new_state={"model": phone_model.display_name(), "storage": storage},
    )
    return entry


async def remove_from_watchlist(session: AsyncSession, phone_model: PhoneModelConfig, storage: Optional[str],
                                 actor_discord_id: int) -> bool:
    stmt = select(PriceWatchlistEntry).where(
        PriceWatchlistEntry.phone_model_id == phone_model.id, PriceWatchlistEntry.storage == storage,
        PriceWatchlistEntry.active.is_(True),
    )
    entry = (await session.execute(stmt)).scalar_one_or_none()
    if not entry:
        return False
    entry.active = False
    await session.flush()
    await log_event(
        session, event_type=InventoryEventType.PRICE_WATCHLIST_REMOVED.value, entity_type="SYSTEM",
        entity_id="SYSTEM", actor_discord_id=actor_discord_id,
        new_state={"model": phone_model.display_name(), "storage": storage},
    )
    return True


async def list_watchlist(session: AsyncSession) -> Sequence[PriceWatchlistEntry]:
    stmt = (
        select(PriceWatchlistEntry)
        .where(PriceWatchlistEntry.active.is_(True))
        .options(selectinload(PriceWatchlistEntry.phone_model))
        .order_by(PriceWatchlistEntry.id)
    )
    return (await session.execute(stmt)).scalars().all()


# ----------------------------------------------------------------------
# Refresh (eBay lookups -> PriceObservation rows)
# ----------------------------------------------------------------------
async def _fetch_stats_with_fallback(ebay: EbayClientInterface, query: str, condition_ids: list[str]) -> Optional[PriceStats]:
    sold = await ebay.get_sold_price_stats(query, condition_ids)
    if sold and sold.sample_count >= MIN_SOLD_SAMPLES:
        return sold
    active = await ebay.get_active_listing_price_stats(query, condition_ids)
    return active or sold  # prefer *some* sold data over nothing, even if under the sample threshold


async def refresh_entry(session: AsyncSession, entry: PriceWatchlistEntry, ebay: EbayClientInterface,
                         actor_discord_id: Optional[int] = None) -> list[PriceObservation]:
    """Fetch current pricing for one watchlist entry (both USED and FAULTY
    condition buckets) and store a new PriceObservation row for each."""
    query = build_search_query(entry.phone_model, entry.storage)
    observed_at = dt.datetime.now(dt.timezone.utc)
    created: list[PriceObservation] = []

    for bucket, condition_ids in ((PriceConditionBucket.USED, USED_CONDITION_IDS),
                                   (PriceConditionBucket.FAULTY, FAULTY_CONDITION_IDS)):
        stats = await _fetch_stats_with_fallback(ebay, query, condition_ids)
        if stats is None:
            continue
        obs = PriceObservation(
            phone_model_id=entry.phone_model_id,
            storage=entry.storage,
            condition_bucket=bucket,
            source=PriceDataSource(stats.source),
            sample_count=stats.sample_count,
            avg_price=stats.avg_price,
            median_price=stats.median_price,
            min_price=stats.min_price,
            max_price=stats.max_price,
            currency=stats.currency,
            observed_at=observed_at,
        )
        session.add(obs)
        created.append(obs)

    await session.flush()
    if created:
        await log_event(
            session, event_type=InventoryEventType.PRICE_OBSERVED.value, entity_type="SYSTEM", entity_id="SYSTEM",
            actor_discord_id=actor_discord_id,
            new_state={"query": query, "buckets": [o.condition_bucket.value for o in created]},
        )

    # Per the confirmed default: keep /analyse and /list pricing fresh
    # automatically from the latest USED observation for this model. Fetch
    # via session.get() (identity-map safe, explicit) rather than the
    # entry.phone_model relationship attribute, and flush the change here
    # rather than leaving it for the caller to remember to commit.
    used_obs = next((o for o in created if o.condition_bucket == PriceConditionBucket.USED), None)
    if used_obs:
        phone_model = await session.get(PhoneModelConfig, entry.phone_model_id)
        if phone_model:
            phone_model.default_sale_price = used_obs.median_price
            await session.flush()

    return created


async def refresh_all_watched(session: AsyncSession, ebay: EbayClientInterface,
                               actor_discord_id: Optional[int] = None) -> dict[str, int]:
    entries = await list_watchlist(session)
    observed, skipped = 0, 0
    for entry in entries:
        results = await refresh_entry(session, entry, ebay, actor_discord_id)
        if results:
            observed += 1
        else:
            skipped += 1
    return {"watched": len(entries), "observed": observed, "no_data": skipped}


# ----------------------------------------------------------------------
# Reading observations + recommendations
# ----------------------------------------------------------------------
async def latest_observation(session: AsyncSession, phone_model_id: int, storage: Optional[str],
                              bucket: PriceConditionBucket) -> Optional[PriceObservation]:
    stmt = (
        select(PriceObservation)
        .where(
            PriceObservation.phone_model_id == phone_model_id,
            PriceObservation.storage == storage,
            PriceObservation.condition_bucket == bucket,
        )
        .order_by(PriceObservation.observed_at.desc())
        .limit(1)
    )
    return (await session.execute(stmt)).scalar_one_or_none()


async def average_repair_cost_for_model(session: AsyncSession, phone_model_id: int) -> Optional[Decimal]:
    """Historical average total repair cost (labour + external + installed
    parts) for completed repairs on phones matching this model. Returns
    None if there's no history yet, so callers can fall back to the
    configurable default_repair_cost_assumption business setting."""
    phone_model = await session.get(PhoneModelConfig, phone_model_id)
    if not phone_model:
        return None

    stmt = (
        select(Repair)
        .join(Phone, Repair.phone_id == Phone.id)
        .where(
            Repair.status == "COMPLETE",
            Phone.phone_model_id == phone_model.id,
        )
        .options(selectinload(Repair.parts))
    )
    repairs = (await session.execute(stmt)).scalars().all()
    if not repairs:
        return None
    total = sum((r.total_cost() for r in repairs), Decimal("0"))
    return (total / len(repairs)).quantize(TWO_DP, rounding=ROUND_HALF_UP)


@dataclass
class SaleCosts:
    """What it costs to sell a phone for `resale`: the channel's fee plus postage out and packaging."""
    fees: Decimal
    postage: Decimal
    packaging: Decimal
    fee_pct: Decimal
    fee_fixed: Decimal
    fee_note: str = ""          # how the fee was worked out, for display ("6.9% + 0.35% + 40p per order")

    @property
    def total(self) -> Decimal:
        return (self.fees + self.postage + self.packaging).quantize(TWO_DP, rounding=ROUND_HALF_UP)


def _pct(x: Decimal) -> str:
    return format(x.normalize(), "f")


async def ebay_phone_fees(session: AsyncSession, total: Decimal) -> tuple[Decimal, Decimal, Decimal, str]:
    """What eBay UK charges for selling a phone for `total` (the buyer's total: item + any postage charged).
    -> (fees, effective %, per-order fee, explanation).

    Business sellers: the Mobile & Smart Phones final value fee (6.9% up to GBP 1,000, 3% above), the regulatory operating
    fee (0.35%) and the per-order fee (30p up to GBP 10, 40p above), plus Promoted Listings if you use them.
    Private sellers pay no selling fee at all. Every number is a /config setting, so a fee change is a settings edit."""
    get = config_service.get_setting_decimal
    private = ((await config_service.get_setting(session, "ebay_private_seller", "false")) or "false").strip().lower()
    if private in ("true", "1", "yes", "y"):
        return Decimal("0.00"), Decimal("0"), Decimal("0"), "private seller: eBay charges no selling fee"
    pct = await get(session, "ebay_phone_fee_pct", Decimal("6.9"))
    threshold = await get(session, "ebay_phone_fee_threshold", Decimal("1000"))
    pct_above = await get(session, "ebay_phone_fee_pct_above", Decimal("3"))
    regulatory = await get(session, "ebay_regulatory_fee_pct", Decimal("0.35"))
    promoted = await get(session, "ebay_promoted_pct", Decimal("0"))
    small = await get(session, "ebay_per_order_fee_small", Decimal("0.30"))
    large = await get(session, "ebay_per_order_fee", Decimal("0.40"))
    hundred = Decimal("100")
    variable = min(total, threshold) * pct / hundred + max(Decimal("0"), total - threshold) * pct_above / hundred
    extras = total * (regulatory + promoted) / hundred
    per_order = small if total <= Decimal("10") else large
    fees = (variable + extras + per_order).quantize(TWO_DP, rounding=ROUND_HALF_UP)
    effective = ((variable + extras) / total * hundred).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if total > 0 else Decimal("0")
    parts = [f"{_pct(pct)}%"]
    if regulatory:
        parts.append(f"{_pct(regulatory)}%")
    if promoted:
        parts.append(f"{_pct(promoted)}% promoted")
    note = " + ".join(parts) + f" + {(per_order * hundred).normalize():f}p per order"
    return fees, effective, per_order, note


async def sale_cost_breakdown(session: AsyncSession, resale: Decimal, channel: str = "ebay", fee_model: str = "legacy") -> SaleCosts:
    """What it costs to sell a phone: the channel's fee plus postage out and packaging.

    `fee_model="legacy"` (the buy page): one flat eBay fee %, your ebay_fee_pct_assumption (default 12.8% + 30p, eBay's
    rate for "most categories"). `fee_model="phone"` (the browser extension): eBay's real phone fee schedule, see
    ebay_phone_fees. Vinted and Facebook charge sellers no fee. Postage and packaging use your defaults on every channel
    (deliberately cautious: it assumes you absorb them)."""
    postage = await config_service.get_setting_decimal(session, "default_postage_cost", Decimal("2.98"))
    packaging = await config_service.get_setting_decimal(session, "default_packaging_cost", Decimal("1.00"))
    if channel == "ebay" and fee_model == "phone":
        fees, fee_pct, fee_fixed, note = await ebay_phone_fees(session, resale)
        return SaleCosts(fees=fees, postage=postage, packaging=packaging, fee_pct=fee_pct, fee_fixed=fee_fixed, fee_note=note)
    fee_pct = await config_service.get_setting_decimal(session, "ebay_fee_pct_assumption", Decimal("12.8"))
    fee_fixed = await config_service.get_setting_decimal(session, "ebay_fixed_fee_assumption", Decimal("0.30"))
    if channel != "ebay":
        fee_pct, fee_fixed = Decimal("0"), Decimal("0")
    fees = (resale * fee_pct / Decimal("100") + fee_fixed).quantize(TWO_DP, rounding=ROUND_HALF_UP)
    return SaleCosts(fees=fees, postage=postage, packaging=packaging, fee_pct=fee_pct, fee_fixed=fee_fixed)


def apply_haircut(price: Decimal, is_estimate: bool, haircut_pct: Decimal) -> Decimal:
    """Asking prices overstate what phones sell for; shave them before trusting them."""
    if is_estimate and haircut_pct > 0:
        return (price * (Decimal("100") - haircut_pct) / Decimal("100")).quantize(TWO_DP, rounding=ROUND_HALF_UP)
    return price


@dataclass
class ResaleValue:
    amount: Optional[Decimal]
    source: str                                  # SOLD | ASKING | MODEL_DEFAULT | NONE
    observed_at: Optional[dt.datetime] = None
    sample_count: Optional[int] = None
    haircut_pct: Decimal = Decimal("0")


async def resale_value(session: AsyncSession, phone_model_id: int, storage: Optional[str], strict: bool = False) -> ResaleValue:
    """What a working one of these sells for: the latest USED price observation for this model and storage (after the
    asking-price haircut, if it is based on asking prices), else a model-wide observation, else the model's default
    sale price. NONE if the bot has no idea.

    `strict=True` (the browser extension) is exactly that model + storage + Used condition and nothing else: no
    model-wide price (a 128GB is not a 512GB) and no default price. No data means NONE, not a guess."""
    haircut = await config_service.get_setting_decimal(session, "asking_price_haircut_pct", Decimal("0"))
    obs = await latest_observation(session, phone_model_id, storage, PriceConditionBucket.USED)
    if obs is None and storage is not None and not strict:
        obs = await latest_observation(session, phone_model_id, None, PriceConditionBucket.USED)
    if obs is not None:
        is_estimate = obs.source == PriceDataSource.ACTIVE_LISTING_ESTIMATE
        return ResaleValue(amount=apply_haircut(obs.median_price, is_estimate, haircut),
                           source="ASKING" if is_estimate else "SOLD", observed_at=obs.observed_at,
                           sample_count=obs.sample_count, haircut_pct=haircut if is_estimate else Decimal("0"))
    if not strict:
        model = await session.get(PhoneModelConfig, phone_model_id)
        if model is not None and model.default_sale_price:
            return ResaleValue(amount=model.default_sale_price, source="MODEL_DEFAULT")
    return ResaleValue(amount=None, source="NONE")


@dataclass
class PriceRecommendation:
    phone_model: PhoneModelConfig
    storage: Optional[str]
    used_observation: Optional[PriceObservation]
    faulty_observation: Optional[PriceObservation]
    repair_cost_assumption: Decimal
    repair_cost_is_historical: bool
    recommended_buy_used: Optional[Decimal]
    recommended_buy_faulty: Optional[Decimal]
    # The workings behind the two numbers above, so the deal scanner can show real profit/ROI.
    resale_price: Optional[Decimal] = None     # what a working one is expected to sell for (after any asking-price haircut)
    sale_costs: Optional[Decimal] = None       # eBay fees + postage out + packaging
    min_profit: Decimal = Decimal("20.00")
    resale_is_estimate: bool = False           # True = based on asking prices rather than sold prices


async def compute_recommendation(session: AsyncSession, entry: PriceWatchlistEntry) -> PriceRecommendation:
    used_obs = await latest_observation(session, entry.phone_model_id, entry.storage, PriceConditionBucket.USED)
    faulty_obs = await latest_observation(session, entry.phone_model_id, entry.storage, PriceConditionBucket.FAULTY)

    min_profit = await config_service.get_setting_decimal(session, "min_profit_gbp", Decimal("20.00"))
    haircut = await config_service.get_setting_decimal(session, "asking_price_haircut_pct", Decimal("0"))

    historical_repair_cost = await average_repair_cost_for_model(session, entry.phone_model_id)
    default_repair_cost = await config_service.get_setting_decimal(session, "default_repair_cost_assumption", Decimal("60.00"))
    repair_cost = historical_repair_cost if historical_repair_cost is not None else default_repair_cost

    recommended_used = None
    recommended_faulty = None
    resale_price = None
    sale_costs = None
    is_estimate = False
    if used_obs:
        is_estimate = used_obs.source == PriceDataSource.ACTIVE_LISTING_ESTIMATE
        resale_price = apply_haircut(used_obs.median_price, is_estimate, haircut)
        costs = await sale_cost_breakdown(session, resale_price)
        estimated_fees, postage, packaging = costs.fees, costs.postage, costs.packaging
        sale_costs = costs.total
        recommended_used = (resale_price - estimated_fees - postage - packaging - min_profit).quantize(TWO_DP, rounding=ROUND_HALF_UP)
        # Faulty buy price = expected resale-after-repair minus repair cost
        # minus the same sale-side costs minus target profit (per confirmed
        # design: repair-economics based, not benchmarked off 'for parts'
        # sold comps directly).
        recommended_faulty = (recommended_used - repair_cost).quantize(TWO_DP, rounding=ROUND_HALF_UP)

    return PriceRecommendation(
        phone_model=entry.phone_model,
        storage=entry.storage,
        used_observation=used_obs,
        faulty_observation=faulty_obs,
        repair_cost_assumption=repair_cost,
        repair_cost_is_historical=historical_repair_cost is not None,
        recommended_buy_used=recommended_used,
        recommended_buy_faulty=recommended_faulty,
        resale_price=resale_price,
        sale_costs=sale_costs,
        min_profit=min_profit,
        resale_is_estimate=is_estimate,
    )


async def get_current_estimated_sale_price(session: AsyncSession, phone: Phone) -> Optional[Decimal]:
    """Best available live sale-price estimate for a specific phone,
    checking storage-specific pricing data first before falling back to
    the model's general default_sale_price. Used by /analyse and /list so
    they benefit from live watchlist pricing automatically."""
    try:
        phone_model = await config_service.phone_model_for(session, phone)
    except config_service.UnknownPhoneModelError:
        return None

    obs = await latest_observation(session, phone_model.id, phone.storage, PriceConditionBucket.USED)
    if obs:
        return obs.median_price
    return phone_model.default_sale_price

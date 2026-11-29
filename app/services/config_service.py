from __future__ import annotations

import difflib
import re
from decimal import Decimal
from typing import Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.config_models import (
    AuthorizedUser,
    BotChannel,
    BusinessSetting,
    ConditionGrade,
    ExpenseCategory,
    Location,
    PartTypeConfig,
    PhoneModelConfig,
    PricingRule,
    TestDefinition,
    WorkflowStatus,
)
from app.services import defaults as d
from app.services import phone_catalogue


# ----------------------------------------------------------------------
# Bootstrap / seeding (idempotent - safe to call every startup)
# ----------------------------------------------------------------------
async def seed_defaults_if_empty(session: AsyncSession) -> None:
    if not (await session.execute(select(WorkflowStatus.id).limit(1))).first():
        for entity_type, rows in (
            ("PHONE", d.PHONE_STATUSES),
            ("DONOR", d.DONOR_STATUSES),
            ("PART", d.PART_STATUSES),
            ("REPAIR", d.REPAIR_STATUSES),
            ("ORDER", d.ORDER_STATUSES),
            ("LISTING", d.LISTING_STATUSES),
        ):
            for i, (code, label, terminal) in enumerate(rows):
                session.add(
                    WorkflowStatus(
                        entity_type=entity_type, code=code, label=label,
                        sort_order=i, is_terminal=terminal,
                    )
                )

    await ensure_default_phone_models(session)

    # Part types first: default tests point at them (test -> fixing part).
    if not (await session.execute(select(PartTypeConfig.id).limit(1))).first():
        for name in d.DEFAULT_PART_TYPES:
            session.add(PartTypeConfig(name=name, category=None))
        await session.flush()

    if not (await session.execute(select(TestDefinition.id).limit(1))).first():
        part_ids = {
            p.name: p.id for p in (await session.execute(select(PartTypeConfig))).scalars().all()
        }
        for i, code in enumerate(d.DEFAULT_TEST_DEFINITIONS):
            session.add(
                TestDefinition(
                    code=code, name=d.DEFAULT_TEST_LABELS[code], sort_order=i,
                    part_type_id=part_ids.get(d.DEFAULT_TEST_PART_TYPES.get(code, "")),
                )
            )

    if not (await session.execute(select(ConditionGrade.id).limit(1))).first():
        for code, label, order in d.DEFAULT_CONDITION_GRADES:
            session.add(ConditionGrade(code=code, label=label, sort_order=order))

    if not (await session.execute(select(ExpenseCategory.id).limit(1))).first():
        for name in d.DEFAULT_EXPENSE_CATEGORIES:
            session.add(ExpenseCategory(name=name))

    if not (await session.execute(select(BusinessSetting.key).limit(1))).first():
        for key, value, vtype, desc in d.DEFAULT_BUSINESS_SETTINGS:
            session.add(BusinessSetting(key=key, value=value, value_type=vtype, description=desc))

    if not (await session.execute(select(PricingRule.id).limit(1))).first():
        session.add(
            PricingRule(
                phone_model_id=None,
                target_margin_pct=Decimal("25.00"),
                min_profit_gbp=Decimal("20.00"),
                min_roi_pct=Decimal("15.00"),
            )
        )

    from app.services import tasks as tasks_service  # local import: avoids a cycle
    await tasks_service.seed_templates_if_empty(session)

    await session.flush()


# ----------------------------------------------------------------------
# Business settings (typed EAV)
# ----------------------------------------------------------------------
async def get_setting(session: AsyncSession, key: str, default: Optional[str] = None) -> Optional[str]:
    row = await session.get(BusinessSetting, key)
    return row.value if row else default


async def get_setting_decimal(session: AsyncSession, key: str, default: Decimal) -> Decimal:
    row = await session.get(BusinessSetting, key)
    if row is None:
        return default
    try:
        return Decimal(row.value)
    except Exception:
        return default


async def set_setting(session: AsyncSession, key: str, value: str, value_type: str = "string",
                       description: Optional[str] = None) -> BusinessSetting:
    row = await session.get(BusinessSetting, key)
    if row is None:
        row = BusinessSetting(key=key, value=value, value_type=value_type, description=description)
        session.add(row)
    else:
        row.value = value
        if description:
            row.description = description
    await session.flush()
    return row


async def all_settings(session: AsyncSession) -> Sequence[BusinessSetting]:
    return (await session.execute(select(BusinessSetting).order_by(BusinessSetting.key))).scalars().all()


# ----------------------------------------------------------------------
# Authorized users
# ----------------------------------------------------------------------
async def is_authorized(session: AsyncSession, discord_user_id: int) -> bool:
    row = (
        await session.execute(
            select(AuthorizedUser).where(
                AuthorizedUser.discord_user_id == discord_user_id,
                AuthorizedUser.active.is_(True),
            )
        )
    ).scalar_one_or_none()
    return row is not None


async def is_admin(session: AsyncSession, discord_user_id: int) -> bool:
    row = (
        await session.execute(
            select(AuthorizedUser).where(
                AuthorizedUser.discord_user_id == discord_user_id,
                AuthorizedUser.active.is_(True),
            )
        )
    ).scalar_one_or_none()
    return bool(row and row.is_admin)


async def add_authorized_user(session: AsyncSession, discord_user_id: int, display_name: str,
                               added_by: int, is_admin_flag: bool = False) -> AuthorizedUser:
    existing = (
        await session.execute(select(AuthorizedUser).where(AuthorizedUser.discord_user_id == discord_user_id))
    ).scalar_one_or_none()
    if existing:
        existing.active = True
        existing.is_admin = is_admin_flag or existing.is_admin
        existing.display_name = display_name
        await session.flush()
        return existing
    row = AuthorizedUser(
        discord_user_id=discord_user_id, display_name=display_name,
        added_by_discord_id=added_by, is_admin=is_admin_flag, active=True,
    )
    session.add(row)
    await session.flush()
    return row


async def remove_authorized_user(session: AsyncSession, discord_user_id: int) -> bool:
    row = (
        await session.execute(select(AuthorizedUser).where(AuthorizedUser.discord_user_id == discord_user_id))
    ).scalar_one_or_none()
    if not row:
        return False
    row.active = False
    await session.flush()
    return True


async def list_authorized_users(session: AsyncSession) -> Sequence[AuthorizedUser]:
    return (
        await session.execute(select(AuthorizedUser).where(AuthorizedUser.active.is_(True)))
    ).scalars().all()


# ----------------------------------------------------------------------
# Channels
# ----------------------------------------------------------------------
# Purposes that can legitimately have several channels. Every other purpose ("tasks", "inventory" ...) has exactly one.
MULTI_CHANNEL_PURPOSES = ("general", "notifications", "sales")


async def add_channel(session: AsyncSession, guild_id: int, channel_id: int, purpose: str = "general") -> BotChannel:
    existing = (await session.execute(select(BotChannel).where(BotChannel.channel_id == channel_id))).scalar_one_or_none()
    if existing:
        existing.active = True
        existing.purpose = purpose
        row = existing
    else:
        row = BotChannel(guild_id=guild_id, channel_id=channel_id, purpose=purpose)
        session.add(row)
    await session.flush()
    if purpose not in MULTI_CHANNEL_PURPOSES:
        # Registering a channel for a one-channel purpose REPLACES the old one. Leaving the old (often deleted)
        # channel's row active made two rows for the purpose and broke every lookup of it.
        stale = (await session.execute(select(BotChannel).where(
            BotChannel.purpose == purpose, BotChannel.active.is_(True), BotChannel.id != row.id))).scalars().all()
        for old in stale:
            old.active = False
        await session.flush()
    return row


async def dedupe_channel_purposes(session: AsyncSession) -> list[tuple[str, int, int]]:
    """Repair a database that already has two active channels for a one-channel purpose (it happens when a deleted
    channel is recreated). The newest registration wins. Returns [(purpose, channel kept, channels switched off)]."""
    rows = (await session.execute(select(BotChannel).where(BotChannel.active.is_(True)).order_by(BotChannel.id))).scalars().all()
    by_purpose: dict[str, list[BotChannel]] = {}
    for r in rows:
        if r.purpose not in MULTI_CHANNEL_PURPOSES:
            by_purpose.setdefault(r.purpose, []).append(r)
    fixed = []
    for purpose, group in by_purpose.items():
        if len(group) > 1:
            keep = group[-1]
            for old in group[:-1]:
                old.active = False
            fixed.append((purpose, keep.channel_id, len(group) - 1))
    await session.flush()
    return fixed


async def notification_channel_ids(session: AsyncSession) -> list[int]:
    rows = (
        await session.execute(
            select(BotChannel.channel_id).where(BotChannel.purpose == "notifications", BotChannel.active.is_(True))
        )
    ).scalars().all()
    return list(rows)


async def get_channel_id_by_purpose(session: AsyncSession, purpose: str) -> Optional[int]:
    """The channel registered for a purpose. If more than one is somehow active, the newest wins (this used to
    raise, which silently stopped everything that posts to that channel)."""
    return (await session.execute(
        select(BotChannel.channel_id).where(BotChannel.purpose == purpose, BotChannel.active.is_(True))
        .order_by(BotChannel.id.desc()).limit(1)
    )).scalars().first()


async def all_registered_channels(session: AsyncSession) -> Sequence[BotChannel]:
    return (
        await session.execute(select(BotChannel).where(BotChannel.active.is_(True)))
    ).scalars().all()


# ----------------------------------------------------------------------
# Workflow statuses
# ----------------------------------------------------------------------
async def get_statuses(session: AsyncSession, entity_type: str) -> Sequence[WorkflowStatus]:
    return (
        await session.execute(
            select(WorkflowStatus)
            .where(WorkflowStatus.entity_type == entity_type, WorkflowStatus.active.is_(True))
            .order_by(WorkflowStatus.sort_order)
        )
    ).scalars().all()


async def status_codes(session: AsyncSession, entity_type: str) -> list[str]:
    return [s.code for s in await get_statuses(session, entity_type)]


async def is_valid_status(session: AsyncSession, entity_type: str, code: str) -> bool:
    return code in await status_codes(session, entity_type)


async def add_status(session: AsyncSession, entity_type: str, code: str, label: str,
                      is_terminal: bool = False) -> WorkflowStatus:
    row = WorkflowStatus(entity_type=entity_type, code=code.upper().replace(" ", "_"),
                          label=label, is_terminal=is_terminal, sort_order=999)
    session.add(row)
    await session.flush()
    return row


# ----------------------------------------------------------------------
# Locations
# ----------------------------------------------------------------------
async def get_location_by_code(session: AsyncSession, code: str) -> Optional[Location]:
    return (
        await session.execute(select(Location).where(Location.code == code.upper()))
    ).scalar_one_or_none()


async def add_location(session: AsyncSession, code: str, zone: Optional[str] = None,
                        description: Optional[str] = None) -> Location:
    existing = await get_location_by_code(session, code)
    if existing:
        existing.active = True
        return existing
    row = Location(code=code.upper(), zone=zone, description=description)
    session.add(row)
    await session.flush()
    return row


async def list_locations(session: AsyncSession) -> Sequence[Location]:
    return (
        await session.execute(select(Location).where(Location.active.is_(True)).order_by(Location.code))
    ).scalars().all()


# ----------------------------------------------------------------------
# Phone models / part types / test definitions / condition grades / expense categories
# ----------------------------------------------------------------------
class UnknownPhoneModelError(ValueError):
    """The text doesn't match exactly one model in the catalog."""

    def __init__(self, text: str, suggestions: Sequence[str] = (), inactive: bool = False):
        self.text, self.suggestions, self.inactive = text, list(suggestions), inactive
        if inactive:
            msg = f"'{text}' is in the model catalog but switched off."
        else:
            msg = f"'{text}' isn't a model in the catalog."
        if self.suggestions:
            msg += " Did you mean: " + ", ".join(self.suggestions) + "?"
        msg += " Models must match exactly (a base model, Pro and Pro Max take different parts)."
        super().__init__(msg)


def model_key(text: Optional[str]) -> str:
    """Comparison key: case, spaces and punctuation ignored, leading 'Apple'/'iPhone' dropped.
    '13 Pro' == 'iPhone 13 pro' but '13' != '13 Pro' and '13 Pro' != '13 Pro Max'."""
    k = re.sub(r"[^a-z0-9]", "", (text or "").lower())
    for prefix in ("apple", "iphone"):
        if k.startswith(prefix):
            k = k[len(prefix):]
    return k


def canonical_model_name(text: str) -> str:
    """Tidy a new model name for the catalog: 'iphone 13 pro' / '13 pro' -> 'iPhone 13 Pro'."""
    t = re.sub(r"\s+", " ", (text or "").strip())
    if not t:
        return t
    if not re.match(r"(?i)^iphone\b", t):
        t = "iPhone " + t
    words = t.split(" ")
    out = ["iPhone"]
    for w in words[1:]:
        lw = w.lower()
        out.append(lw.capitalize() if lw in {"pro", "max", "plus", "air"} else ("mini" if lw == "mini" else (w.upper() if lw in {"xr", "xs", "se", "x"} else w)))
    return " ".join(out)


async def ensure_default_phone_models(session: AsyncSession) -> None:
    """Make sure every model in the catalogue exists with its series, place in the list and its storage /
    colour options. Idempotent. A model an admin switched off stays off, and an option list someone has
    already set is never overwritten (only blanks are filled)."""
    rows = (await session.execute(select(PhoneModelConfig))).scalars().all()
    existing = {model_key(m.model + (m.variant or "")): m for m in rows}
    for item in phone_catalogue.CATALOGUE:
        row = existing.get(model_key(item.name))
        if row is None:
            row = PhoneModelConfig(manufacturer="Apple", model=item.name)
            session.add(row)
            existing[model_key(item.name)] = row
        row.series = item.series
        row.sort_order = item.sort_order
        if not row.storage_options:
            row.storage_options = list(item.storage)
        if not row.colourways:
            row.colourways = list(item.colours)
    await session.flush()


def model_options(model: PhoneModelConfig) -> tuple[list[str], list[str]]:
    """(storage sizes, colourways) offered for a model; either may be empty for a custom model."""
    return list(model.storage_options or []), list(model.colourways or [])


def series_of(model: PhoneModelConfig) -> str:
    return model.series or phone_catalogue.OTHER_SERIES


def group_by_series(models: Sequence[PhoneModelConfig]) -> list[tuple[str, list[PhoneModelConfig]]]:
    """[(series, [models])] oldest series first, each series' models in tier order. Models that belong to
    no series (added by hand) come last under 'Other models'."""
    groups: dict[str, list[PhoneModelConfig]] = {}
    for m in sorted(models, key=lambda m: (m.sort_order, m.model)):
        groups.setdefault(series_of(m), []).append(m)
    return list(groups.items())


async def all_colourways(session: AsyncSession) -> list[str]:
    """Every colour name any model comes in (for colouring parts: the names must match the phones')."""
    seen: dict[str, str] = {}
    for m in await list_phone_models(session):
        for c in m.colourways or []:
            seen.setdefault(c.lower(), c)
    return sorted(seen.values(), key=str.lower)


async def set_model_options(session: AsyncSession, model: PhoneModelConfig, *, storage: Optional[list[str]] = None,
                            colours: Optional[list[str]] = None, series: Optional[str] = None) -> PhoneModelConfig:
    """Replace a model's dropdown options (admin). Storage is normalised to '128GB' / '1TB' form."""
    if storage is not None:
        model.storage_options = [normalise_storage(x) for x in storage if x.strip()]
    if colours is not None:
        model.colourways = [c.strip() for c in colours if c.strip()]
    if series:
        model.series = series.strip()
    await session.flush()
    return model


def normalise_storage(text: str) -> str:
    """'128', '128 gb', '128G' -> '128GB'; '1tb' -> '1TB'."""
    t = text.strip().upper().replace(" ", "")
    for unit in ("GB", "TB"):
        if t.endswith(unit):
            return t
    if t.endswith("G") or t.endswith("T"):
        return t + "B"
    return t + "GB" if t.isdigit() else t


async def resolve_phone_model(session: AsyncSession, text: str, variant: Optional[str] = None) -> PhoneModelConfig:
    """The ONE catalog model this text names, or UnknownPhoneModelError.

    Used everywhere a person types a model (buying phones/donors, ordering parts,
    pricing, finding parts). Never creates anything: new models are added on
    purpose with `/config phone-models add`."""
    key = model_key(f"{text}{variant or ''}")
    rows = (await session.execute(select(PhoneModelConfig))).scalars().all()
    hits = [m for m in rows if model_key(m.model + (m.variant or "")) == key and key]
    active = [m for m in hits if m.active]
    if len(active) == 1:
        return active[0]
    if hits and not active:
        raise UnknownPhoneModelError(text, inactive=True)
    names = {m.display_name(): model_key(m.model + (m.variant or "")) for m in rows if m.active}
    close = [n for n, k in names.items() if key and (k.startswith(key) or key.startswith(k) or key in k)]
    close += [n for n in difflib.get_close_matches(text, list(names), n=4, cutoff=0.6) if n not in close]
    raise UnknownPhoneModelError(text, [c.replace("Apple ", "", 1) for c in close[:6]])


async def get_or_create_phone_model(session: AsyncSession, manufacturer: str, model: str,
                                     variant: Optional[str] = None) -> PhoneModelConfig:
    """Add-or-find a catalog model. Only for deliberately adding models (admin
    `/config phone-models add`, demo seed). Day-to-day code uses resolve_phone_model."""
    model = canonical_model_name(model) if manufacturer == "Apple" else model
    stmt = select(PhoneModelConfig).where(
        PhoneModelConfig.manufacturer == manufacturer,
        PhoneModelConfig.model == model,
        PhoneModelConfig.variant == variant,
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row:
        return row
    row = PhoneModelConfig(manufacturer=manufacturer, model=model, variant=variant)
    session.add(row)
    await session.flush()
    return row


async def phone_model_for(session: AsyncSession, holder) -> PhoneModelConfig:
    """The catalog model of a Phone or Donor. Falls back to resolving its text
    (older rows have no phone_model_id) and records the link."""
    if holder.phone_model_id is not None:
        m = await session.get(PhoneModelConfig, holder.phone_model_id)
        if m is not None:
            return m
    m = await resolve_phone_model(session, holder.model, holder.variant)
    holder.phone_model_id = m.id
    await session.flush()
    return m


async def list_phone_models(session: AsyncSession) -> Sequence[PhoneModelConfig]:
    return (
        await session.execute(select(PhoneModelConfig).where(PhoneModelConfig.active.is_(True)).order_by(PhoneModelConfig.sort_order, PhoneModelConfig.model))
    ).scalars().all()


# What people type for a part vs. the configured part type it means. Only used when the configured type
# exists, so renaming a part type in /config never breaks it.
PART_TYPE_ALIASES = {
    "display": "Screen", "lcd": "Screen", "oled": "Screen", "digitiser": "Screen", "digitizer": "Screen",
    "rear glass": "Back Glass", "backglass": "Back Glass", "back cover": "Back Glass", "back": "Back Glass",
    "frame": "Housing", "chassis": "Housing", "midframe": "Housing", "mid frame": "Housing",
    "charging port": "Charging Port / Flex", "charge port": "Charging Port / Flex", "charging flex": "Charging Port / Flex",
    "dock": "Charging Port / Flex", "dock connector": "Charging Port / Flex", "charging port flex": "Charging Port / Flex",
    "back camera": "Rear Camera", "camera": "Rear Camera", "main camera": "Rear Camera",
    "selfie camera": "Front Camera", "taptic engine": "Vibration Motor", "taptic": "Vibration Motor",
    "vibrator": "Vibration Motor", "sim": "SIM Tray", "sim card tray": "SIM Tray", "motherboard": "Logic Board",
    "mainboard": "Logic Board", "faceid": "Face ID Module", "face id": "Face ID Module",
    "ear speaker": "Earpiece", "loudspeaker": "Speaker", "loud speaker": "Speaker",
}


def part_type_key(name: str) -> str:
    """'  back   GLASS ' / 'Back-Glass' -> 'back glass' (case, spacing and punctuation don't matter)."""
    return " ".join("".join(ch if ch.isalnum() else " " for ch in (name or "").lower()).split())


async def find_part_type(session: AsyncSession, name: str, *, active_only: bool = True) -> Optional[PartTypeConfig]:
    """The configured (active) part type a typed name means: ignoring case/spacing/punctuation, then common
    names ('display' -> Screen). None if there isn't one: it never creates a type."""
    key = part_type_key(name)
    if not key:
        return None
    stmt = select(PartTypeConfig).order_by(PartTypeConfig.active.desc(), PartTypeConfig.id)
    if active_only:
        stmt = stmt.where(PartTypeConfig.active.is_(True))
    rows = (await session.execute(stmt)).scalars().all()
    by_key = {}
    for r in rows:
        by_key.setdefault(part_type_key(r.name), r)
    if key in by_key:
        return by_key[key]
    target = PART_TYPE_ALIASES.get(key)
    return by_key.get(part_type_key(target)) if target else None


async def get_or_create_part_type(session: AsyncSession, name: str) -> PartTypeConfig:
    """Find the part type by name (any case, common aliases) or create it. 'battery' is the existing
    'Battery', not a second type with no stock."""
    name = (name or "").strip()
    row = await find_part_type(session, name, active_only=False)
    if row:
        return row
    row = PartTypeConfig(name=name)
    session.add(row)
    await session.flush()
    return row


async def list_part_types(session: AsyncSession) -> Sequence[PartTypeConfig]:
    return (
        await session.execute(select(PartTypeConfig).where(PartTypeConfig.active.is_(True)).order_by(PartTypeConfig.name))
    ).scalars().all()


async def list_test_definitions(session: AsyncSession) -> Sequence[TestDefinition]:
    return (
        await session.execute(
            select(TestDefinition).where(TestDefinition.active.is_(True)).order_by(TestDefinition.sort_order)
        )
    ).scalars().all()


async def add_test_definition(session: AsyncSession, code: str, name: str,
                               part_type_id: Optional[int] = None) -> TestDefinition:
    row = TestDefinition(code=code.lower().replace(" ", "_"), name=name, sort_order=999,
                         part_type_id=part_type_id)
    session.add(row)
    await session.flush()
    return row


async def find_test_definition(session: AsyncSession, name: str) -> Optional[TestDefinition]:
    """Active test by display name or code (case-insensitive)."""
    key = name.strip().lower()
    for t in await list_test_definitions(session):
        if t.name.lower() == key or t.code == key.replace(" ", "_"):
            return t
    return None


async def set_test_part_type(session: AsyncSession, test: TestDefinition,
                              part_type: Optional[PartTypeConfig]) -> TestDefinition:
    """Set (or clear, with None) which part type fixes this test when it fails."""
    test.part_type_id = part_type.id if part_type else None
    test.part_type = part_type
    await session.flush()
    return test


async def list_condition_grades(session: AsyncSession) -> Sequence[ConditionGrade]:
    return (
        await session.execute(
            select(ConditionGrade).where(ConditionGrade.active.is_(True)).order_by(ConditionGrade.sort_order)
        )
    ).scalars().all()


async def list_expense_categories(session: AsyncSession) -> Sequence[ExpenseCategory]:
    return (
        await session.execute(select(ExpenseCategory).where(ExpenseCategory.active.is_(True)).order_by(ExpenseCategory.name))
    ).scalars().all()


async def pricing_thresholds(session: AsyncSession, phone_model_id: Optional[int]) -> tuple[Decimal, Decimal, Decimal]:
    """(min profit £, min ROI %, target margin %) for a model.

    A rule made for that specific model wins, field by field. Otherwise the business settings
    (`/config business`) apply. The seeded global rule row is deliberately NOT consulted: it
    held a copy of the defaults that silently overrode any change made to the settings."""
    rule = None
    if phone_model_id is not None:
        rule = (await session.execute(select(PricingRule).where(
            PricingRule.phone_model_id == phone_model_id, PricingRule.active.is_(True)))).scalar_one_or_none()

    async def pick(value, key: str, default: str) -> Decimal:
        return value if value is not None else await get_setting_decimal(session, key, Decimal(default))

    return (await pick(rule.min_profit_gbp if rule else None, "min_profit_gbp", "20.00"),
            await pick(rule.min_roi_pct if rule else None, "min_roi_pct", "15.00"),
            await pick(rule.target_margin_pct if rule else None, "target_margin_pct", "25.00"))


async def get_pricing_rule(session: AsyncSession, phone_model_id: Optional[int]) -> Optional[PricingRule]:
    """Model-specific rule if one exists, else the global default (phone_model_id IS NULL)."""
    if phone_model_id is not None:
        row = (
            await session.execute(
                select(PricingRule).where(PricingRule.phone_model_id == phone_model_id, PricingRule.active.is_(True))
            )
        ).scalar_one_or_none()
        if row:
            return row
    return (
        await session.execute(
            select(PricingRule).where(PricingRule.phone_model_id.is_(None), PricingRule.active.is_(True))
        )
    ).scalar_one_or_none()

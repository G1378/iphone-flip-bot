"""Importing a marketplace listing into inventory (what the browser extension's "Bought" button does).

The extension sends what it scraped plus whatever you corrected in its panel; this module turns that into the
same records `/buy`, `/donor` and `/order` create, by calling the same services, so an imported phone is
indistinguishable from one bought in Discord (same ids, same status, same audit trail). On top of that it adds:

  * a stable identity for a listing (`normalise_listing_url`) so the same listing can't be imported twice,
  * a best-guess for the form (`suggest`): model, storage, colour, resale/repair, phone/part/donor,
  * a record of where each item came from (`ListingImport`), including the URL and a copy of the listing text,
  * closing the matching buy-page deal card, if the listing was one.

Nothing in here talks to Discord or HTTP: app/api/extension_api.py and app/bot/import_cards.py do that.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, Optional
from urllib.parse import parse_qsl, urlencode, urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.models.commerce_models import Order, OrderLine
from app.models.config_models import PartTypeConfig, PhoneModelConfig
from app.models.enums import AcquisitionType, DealStatus, FaultStatus, InventoryEventType
from app.models.import_models import ListingImport
from app.models.inventory_models import Phone
from app.models.pricing_models import DealAlert
from app.models.task_models import OPEN_TASK_STATUSES, Task
from app.services import config_service, deal_queue, listing_estimate
from app.services import donors as donors_service
from app.services import orders as orders_service
from app.services import phones as phones_service
from app.services.events import log_event

MAX_KEY_LEN = 320
D = Decimal
logger = logging.getLogger(__name__)


class ListingImportError(ValueError):
    """Something about the request is wrong. The message is written for a person and is shown in the panel."""


class DuplicateListingError(ListingImportError):
    def __init__(self, existing: Optional[dict[str, Any]]):
        self.existing = existing
        if existing:
            what = f" as {existing['internal_id']}" if existing.get("internal_id") else ""
            super().__init__(f"This listing was already imported{what}.")
        else:
            super().__init__("This listing was just imported (double click?).")


# ---------------------------------------------------------------------------------- listing identity
SITE_LABELS = {
    "vinted": "Vinted", "ebay": "eBay", "facebook": "Facebook Marketplace", "gumtree": "Gumtree", "cex": "CeX",
}

_TRACKING_PARAM = re.compile(
    r"^(utm_.*|fbclid|gclid|msclkid|dclid|ref|ref_.*|referrer|source|_trk.*|trk.*|campid|customid|mkevt|mkcid|"
    r"mkrid|siteid|toolid|amdata|hash|itmmeta|spm|scm|aff_.*|cid|cmpid|sid|tag)$", re.I)


def _clean_host(host: str) -> str:
    host = (host or "").lower().split(":")[0]
    for prefix in ("www.", "m.", "mobile."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host


def normalise_listing_url(url: str) -> tuple[str, str]:
    """-> (site, listing_key). The key is the listing's identity, not its address: tracking parameters,
    slugs, regional domains and `www.` don't change it.

    Vinted and eBay keys use the same format as the buy page's deal alerts ("vinted:<id>"; eBay's numeric item id),
    which is how a pending deal card is recognised when you press Bought on its listing."""
    raw = (url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ListingImportError("That doesn't look like a web address (it must start with http:// or https://).")
    host = _clean_host(parsed.netloc)
    path = parsed.path or "/"
    query = dict(parse_qsl(parsed.query, keep_blank_values=False))

    if "vinted." in host:
        m = re.search(r"/items/(\d+)", path)
        if m:
            return "vinted", f"vinted:{m.group(1)}"
    elif "ebay." in host:
        m = re.search(r"/itm/(?:[^/]+/)?(\d{9,14})", path) or re.search(r"(\d{9,14})", query.get("item", ""))
        if m:
            return "ebay", f"ebay:{m.group(1)}"
    elif host.endswith("facebook.com"):
        m = re.search(r"/marketplace/item/(\d+)", path)
        if m:
            return "facebook", f"facebook:{m.group(1)}"
    elif host.endswith("gumtree.com"):
        m = re.search(r"/(\d{6,})/?$", path)
        if m:
            return "gumtree", f"gumtree:{m.group(1)}"
    elif host.endswith("webuy.com"):
        if query.get("id"):
            return "cex", f"cex:{query['id'].lower()}"

    # Any other site: host + path + the query parameters that aren't tracking.
    kept = sorted((k.lower(), v) for k, v in query.items() if not _TRACKING_PARAM.match(k))
    key = host + (path.rstrip("/") or "/")
    key = key.lower()
    if kept:
        key += "?" + urlencode(kept)
    if len(key) > MAX_KEY_LEN:
        key = key[:MAX_KEY_LEN - 41] + "#" + hashlib.sha1(key.encode()).hexdigest()
    return host, key


def site_label(site: str) -> str:
    return SITE_LABELS.get(site, site)


# ---------------------------------------------------------------------------------- guessing the form
_TOKEN = re.compile(r"[a-z]+|\d+")

# Catalog names that people write differently from how the catalog spells them.
_MODEL_ALIASES: dict[str, list[str]] = {
    "iPhone SE (1st generation)": ["se 2016", "se 1st gen", "se 1"],
    "iPhone SE (2nd generation)": ["se 2020", "se 2nd gen", "se 2"],
    "iPhone SE (3rd generation)": ["se 2022", "se 3rd gen", "se 3"],
}

_FAULTY = [r"\bspares?\b", r"\brepairs?\b", r"\bfaulty\b", r"\bbroken\b", r"\bcracked\b", r"\bsmashed\b",
           r"\bshattered\b", r"\bnot working\b", r"\b(?:doesn'?t|does not|won'?t|will not|wont) (?:work|turn on|charge|power)\b",
           r"\bno power\b", r"\bdead\b", r"\bwater damage\b", r"\bliquid damage\b", r"\bfault\b",
           r"\bbad (?:battery|screen|board)\b", r"\bno (?:face id|touch id|signal|service)\b", r"\bnot turning on\b"]
_DONOR = [r"\bfor parts\b", r"\bparts only\b", r"\bspares only\b", r"\bdonor\b", r"\bdead board\b"]
_LOCK = [r"\bicloud (?:locked|lock)\b", r"\bactivation lock\b", r"\bfind my (?:iphone )?(?:is )?on\b", r"\bmdm\b",
         r"\bblacklist(?:ed)?\b", r"\bnetwork locked\b", r"\bsim locked\b", r"\bcarrier locked\b", r"\bpasscode locked\b"]
_NEGATION_BEFORE = re.compile(r"\b(?:no|not|without|never|zero|isn'?t|aren'?t)\s+(?:\w+\s+)?$")

# Most specific first: "rear camera" before "camera", "earpiece" before "speaker".
_PART_TYPES: list[tuple[str, str]] = [
    ("Face ID Module", r"\bface id (?:module|flex|sensor|camera)\b|\bdot projector\b"),
    ("Rear Camera", r"\b(?:rear|back|main) cameras?\b|\bcamera lens\b"),
    ("Front Camera", r"\b(?:front|selfie) cameras?\b"),
    ("Back Glass", r"\bback (?:glass|cover)\b|\brear (?:glass|cover)\b|\bbattery cover\b"),
    ("Housing", r"\bhousing\b|\bchassis\b|\bmid ?frame\b|\bframe\b"),
    ("Charging Port / Flex", r"\bcharg(?:e|ing) (?:port|flex|connector)\b|\bdock connector\b|\blightning port\b|\busb[- ]?c port\b"),
    ("Earpiece", r"\bear ?piece\b|\bear speaker\b"),
    ("Speaker", r"\bloud ?speaker\b|\bspeaker\b|\bbuzzer\b"),
    ("Vibration Motor", r"\btaptic\b|\bvibrat(?:ion|or) motor\b|\bvibrator\b"),
    ("SIM Tray", r"\bsim (?:card )?tray\b|\bsim holder\b"),
    ("Logic Board", r"\blogic board\b|\bmother ?board\b|\bmain ?board\b"),
    ("Home Button", r"\bhome button\b|\btouch id (?:button|sensor|flex)\b"),
    ("Battery", r"\bbatter(?:y|ies)\b"),
    ("Screen", r"\bscreen\b|\blcd\b|\boled\b|\bdisplay\b|\bdigiti[sz]er\b|\btouch screen\b"),
]
_NOT_A_PART = re.compile(r"screen protectors?|tempered glass|glass protectors?|camera lens protectors?|\bcase\b|\bcover for\b"
                         r"|\bcharger\b|\bcable\b|\bwallet\b|\bholder\b|\bstand\b|\bscreen cleaner\b")
_REPLACEMENT = re.compile(r"\breplacement\b|\bcompatible\b|\bgenuine\b|\boem\b|\bfor iphone\b|\bfits?\b|\brepair kit\b|\bspare part\b")
_PHONE_WORDS = re.compile(r"\bunlocked\b|\bsim free\b|\bhandset\b|\bsmartphone\b|\bmobile phone\b|\bbattery health\b|\bboxed\b")
_STORAGE = re.compile(r"\b(\d{1,4})\s?(gb|tb)\b")
_VALID_STORAGE = {("8", "gb"), ("16", "gb"), ("32", "gb"), ("64", "gb"), ("128", "gb"), ("256", "gb"), ("512", "gb"),
                  ("1", "tb"), ("2", "tb")}


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall((text or "").lower())


def _find_seq(tokens: list[str], seq: list[str]) -> list[int]:
    n = len(seq)
    return [i for i in range(len(tokens) - n + 1) if tokens[i:i + n] == seq] if n else []


def _hits(patterns: list[str], text: str) -> list[str]:
    """Patterns that match `text`, ignoring a match that is negated ("no cracks", "not faulty")."""
    low = (text or "").lower()
    found = []
    for pat in patterns:
        for m in re.finditer(pat, low):
            if _NEGATION_BEFORE.search(low[max(0, m.start() - 14):m.start()]):
                continue
            found.append(m.group(0))
            break
    return found


@dataclass
class Suggestion:
    kind: str = "PHONE"                  # PHONE | PART | DONOR
    acquisition: str = "RESALE"          # RESALE | REPAIR (phones)
    phone_model_id: Optional[int] = None
    model: Optional[str] = None
    storage: Optional[str] = None
    colour: Optional[str] = None
    part_type: Optional[str] = None
    flags: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "acquisition": self.acquisition, "phone_model_id": self.phone_model_id,
                "model": self.model, "storage": self.storage, "colour": self.colour,
                "part_type": self.part_type, "flags": self.flags}


def _match_model(text: str, models: list[PhoneModelConfig]) -> tuple[Optional[PhoneModelConfig], list[str]]:
    """The one catalog model this text names, if it clearly names exactly one. -> (model, notes)."""
    tokens = _tokens(text)
    if not tokens:
        return None, []
    # (start index, length, model)
    found: list[tuple[int, int, PhoneModelConfig]] = []
    for m in models:
        spellings = [m.model] + _MODEL_ALIASES.get(m.model, [])
        for spelling in spellings:
            seq = _tokens(spelling)
            if seq and seq[0] == "iphone":
                seq = seq[1:]
            if not seq:
                continue
            for i in _find_seq(tokens, seq):
                # Must be introduced by the word iPhone ("iPhone 13 Pro"), so a bare "13" in a title isn't a model.
                if i > 0 and tokens[i - 1] in ("iphone",):
                    found.append((i, len(seq), m))
    if not found:
        return None, []
    # Longest match at each position wins ("13 Pro Max" over "13 Pro" over "13").
    best_at: dict[int, tuple[int, PhoneModelConfig]] = {}
    for start, length, m in found:
        if start not in best_at or length > best_at[start][0]:
            best_at[start] = (length, m)
    ordered = sorted(best_at.items())
    notes: list[str] = []
    distinct = {m.id for _, (_, m) in ordered}
    start, (length, model) = ordered[0]
    if len(distinct) > 1:
        notes.append("Mentions more than one model: check it's the right one")
    follower = tokens[start + length] if start + length < len(tokens) else ""
    if follower in ("pro", "max", "mini", "plus") and model.model.lower().split()[-1] != follower:
        # e.g. the title says "13 Pro Max" but the catalog has no such (active) model: don't guess the wrong one.
        return None, ["Couldn't pin down the exact model: pick it from the list"]
    return model, notes


def _match_colour(text: str, colourways: list[str]) -> Optional[str]:
    tokens = _tokens(text)
    for colour in colourways or []:
        seq = _tokens(colour)
        if seq and _find_seq(tokens, seq):
            return colour
    return None


def _match_storage(text: str, options: list[str]) -> Optional[str]:
    candidates = []
    for num, unit in _STORAGE.findall((text or "").lower()):
        if (num, unit) in _VALID_STORAGE:
            candidates.append(f"{num}{unit.upper()}")
    if not candidates:
        return None
    for c in candidates:
        if c in (options or []):
            return c
    return candidates[0]


async def active_models(session: AsyncSession) -> list[PhoneModelConfig]:
    rows = (await session.execute(
        select(PhoneModelConfig).where(PhoneModelConfig.active.is_(True)).order_by(PhoneModelConfig.sort_order, PhoneModelConfig.id)
    )).scalars().all()
    return list(rows)


async def suggest(session: AsyncSession, title: str, description: str = "") -> Suggestion:
    """A best guess at the form from the listing text. It only prefills: you check it in the panel."""
    models = await active_models(session)
    s = Suggestion()
    text = f"{title}\n{description}"

    model, notes = _match_model(title, models)
    if model is None and not notes:
        model, notes = _match_model(description, models)
        if model is not None:
            notes = notes + ["Model taken from the description, not the title"]
    s.flags.extend(notes)
    if model is not None:
        s.phone_model_id, s.model = model.id, model.display_name().replace("Apple ", "", 1)
        s.storage = _match_storage(title, list(model.storage_options or [])) or _match_storage(description, list(model.storage_options or []))
        s.colour = _match_colour(title, list(model.colourways or [])) or _match_colour(description, list(model.colourways or []))
    else:
        s.storage = _match_storage(title, [])

    # Phone, part or donor?
    title_low = (title or "").lower()
    cleaned = _NOT_A_PART.sub(" ", title_low)
    part_type = next((name for name, pat in _PART_TYPES if re.search(pat, cleaned)), None)
    has_storage = bool(_match_storage(title, []))
    if part_type and (not has_storage and not _PHONE_WORDS.search(title_low) or (_REPLACEMENT.search(title_low) and not _PHONE_WORDS.search(title_low))):
        s.kind, s.part_type = "PART", part_type
        return s
    if _hits(_DONOR, title):
        s.kind, s.acquisition = "DONOR", "REPAIR"
        s.flags.append("Sounds like a phone sold for parts: bought as a donor")
        return s
    if _hits(_FAULTY, text):
        s.acquisition = "REPAIR"
        s.flags.append("Listing mentions a fault: set to Repair")
    if _hits(_LOCK, text):
        s.flags.append("Possible iCloud / network lock: check before paying")
    return s


# ---------------------------------------------------------------------------------- request / result
class ImportRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    kind: Literal["PHONE", "DONOR", "PART"]
    url: str = Field(min_length=8, max_length=1000)
    title: str = Field(default="", max_length=300)
    description: str = Field(default="", max_length=6000)
    seller: str = Field(default="", max_length=100)
    phone_model_id: int
    storage: Optional[str] = Field(default=None, max_length=20)
    colour: Optional[str] = Field(default=None, max_length=40)
    imei: Optional[str] = Field(default=None, max_length=30)
    acquisition: Literal["RESALE", "REPAIR"] = "RESALE"
    part_type: Optional[str] = Field(default=None, max_length=80)
    quantity: int = Field(default=1, ge=1, le=100)
    price: Decimal = Field(ge=0, le=100000)        # phone/donor: item price; part: price EACH
    postage: Decimal = Field(default=Decimal("0"), ge=0, le=10000)
    received: bool = False                          # parts only: already in your hands
    notes: Optional[str] = Field(default=None, max_length=1000)
    fault: Optional[str] = Field(default=None, max_length=500)
    photos: list[str] = Field(default_factory=list, max_length=30)
    force: bool = False                             # import even though the listing is already logged
    adapter: Optional[str] = Field(default=None, max_length=40)
    # --- profit estimate (phones only) ---
    sell_channel: Literal["ebay", "vinted", "facebook", "other"] = "ebay"
    sell_value: Optional[Decimal] = Field(default=None, ge=0, le=100000)      # your own figure, if you overrode the bot's
    repair_cost: Optional[Decimal] = Field(default=None, ge=0, le=10000)      # your own figure, if you overrode the estimate
    faults: list[str] = Field(default_factory=list, max_length=12)           # parts that need replacing (Screen, Battery ...)
    board_fault: bool = False                                                # water / no power / board: can't be priced
    face_id_broken: bool = False                                             # can't be repaired: recorded as accepted, sells for less
    battery_health: Optional[int] = Field(default=None, ge=0, le=100)
    battery_na: bool = False

    @field_validator("faults")
    @classmethod
    def _known_faults(cls, v: list[str]) -> list[str]:
        return listing_estimate.canonical_faults(v)


@dataclass
class ImportResult:
    import_id: int
    kind: str
    internal_id: str                 # IP-… / DF-… / PO-…
    label: str                       # "iPhone 13 Pro 256GB Sierra Blue" / "2× Battery for iPhone 11"
    site: str
    site_label: str
    url: str
    title: str
    total_paid: Decimal
    acquisition: Optional[str] = None
    part_ids: list[str] = field(default_factory=list)
    received: bool = False
    closed_deal_id: Optional[int] = None
    photo_urls: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    # The phone's ticket, filled in by the bot once the ticket engine has run (see app/bot/import_cards.py):
    # {"id": "TK-000012", "title": "...", "channel_id": 123 or None}. None for items that don't get a ticket.
    ticket: Optional[dict[str, Any]] = None
    estimate: Optional[dict[str, Any]] = None        # the profit estimate the phone was bought on (phones only)
    faults_logged: list[str] = field(default_factory=list)   # faults recorded on the phone from the panel's tick-list

    def as_dict(self) -> dict[str, Any]:
        return {"import_id": self.import_id, "kind": self.kind, "internal_id": self.internal_id, "label": self.label,
                "site": self.site_label, "total_paid": str(self.total_paid), "acquisition": self.acquisition,
                "part_ids": self.part_ids, "received": self.received, "closed_deal_id": self.closed_deal_id,
                "photos_queued": len(self.photo_urls), "ticket": self.ticket["id"] if self.ticket else None,
                "profit": self.estimate["profit"] if self.estimate else None,
                "verdict": self.estimate["verdict"] if self.estimate else None}


# ---------------------------------------------------------------------------------- duplicates
def _same_listing(key: str):
    """ListingImport rows for this listing: the key itself and its forced re-imports (key#2, key#3 ...)."""
    esc = key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return or_(ListingImport.listing_key == key, ListingImport.listing_key.like(esc + "#%", escape="\\"))


def _import_info(row: ListingImport) -> dict[str, Any]:
    return {"source": "extension", "kind": row.kind, "internal_id": row.entity_id, "title": row.title,
            "when": row.created_at.isoformat() if row.created_at else None}


def _deal_clause(key: str):
    """The deal_alerts rows that are this listing. Vinted keys match exactly; an eBay deal stores eBay's own
    item id, which looks like '123456789012' or 'v1|123456789012|0'."""
    if key.startswith("vinted:"):
        return DealAlert.ebay_item_id == key
    if key.startswith("ebay:"):
        n = key.split(":", 1)[1]
        return or_(DealAlert.ebay_item_id == n, DealAlert.ebay_item_id.like(f"v1|{n}|%"),
                   DealAlert.ebay_item_id.like(f"%|{n}|%"))
    return None


async def find_duplicate(session: AsyncSession, key: str) -> Optional[dict[str, Any]]:
    """Is this listing already in the system, imported by the extension or bought from a buy-page card?"""
    row = (await session.execute(select(ListingImport).where(_same_listing(key))
                                 .order_by(ListingImport.id.desc()))).scalars().first()
    if row is not None:
        return _import_info(row)
    clause = _deal_clause(key)
    if clause is not None:
        alert = (await session.execute(select(DealAlert).where(clause, DealAlert.status == DealStatus.BOUGHT.value))).scalars().first()
        if alert is not None:
            phone = await session.get(Phone, alert.phone_id) if alert.phone_id else None
            return {"source": "buy-page", "kind": "PHONE", "internal_id": phone.internal_id if phone else None,
                    "title": alert.title, "when": alert.decided_at.isoformat() if alert.decided_at else None}
    return None


async def _free_key(session: AsyncSession, key: str) -> str:
    """For `force`: a key that isn't taken (vinted:1, then vinted:1#2, #3 ...)."""
    taken = set((await session.execute(select(ListingImport.listing_key).where(_same_listing(key)))).scalars().all())
    if key not in taken:
        return key
    n = 2
    while f"{key}#{n}" in taken:
        n += 1
    return f"{key}#{n}"


async def analyse(session: AsyncSession, url: str, title: str, description: str = "") -> dict[str, Any]:
    site, key = normalise_listing_url(url)
    return {"site": site, "site_label": site_label(site), "key": key,
            "duplicate": await find_duplicate(session, key),
            "suggestion": (await suggest(session, title, description)).as_dict(),
            "fault_hints": listing_estimate.fault_hints(f"{title}\n{description}")}


async def build_catalog(session: AsyncSession) -> dict[str, Any]:
    models = await active_models(session)
    part_types = (await session.execute(
        select(PartTypeConfig.name).where(PartTypeConfig.active.is_(True)).order_by(PartTypeConfig.name))).scalars().all()
    return {
        "models": [{"id": m.id, "name": m.display_name().replace("Apple ", "", 1), "series": m.series,
                    "storages": list(m.storage_options or []), "colours": list(m.colourways or [])} for m in models],
        "part_types": list(part_types),
        "fault_parts": listing_estimate.FAULT_PARTS,
        "battery_below": listing_estimate.BATTERY_BELOW,
        "face_id_pct": listing_estimate.num(await config_service.get_setting_decimal(session, "face_id_devaluation_pct", D("30"))),
        "sell_margin_pct": listing_estimate.num(await config_service.get_setting_decimal(session, "sell_value_margin_pct", D("10"))),
        "sell_channels": [{"id": i, "label": label} for i, label in listing_estimate.SELL_CHANNELS],
    }


# ---------------------------------------------------------------------------------- the import
async def _close_matching_deal(session: AsyncSession, key: str, phone: Phone, actor: int, total_paid: Decimal) -> Optional[int]:
    """If this listing is a card on the buy page that nobody has pressed Bought on, press it: the phone
    exists now, so the card must not stay pending (and must not be buyable a second time)."""
    clause = _deal_clause(key)
    if clause is None:
        return None
    alert = (await session.execute(select(DealAlert).where(clause, DealAlert.status != DealStatus.BOUGHT.value)
                                   .order_by(DealAlert.id.desc()))).scalars().first()
    if alert is None:
        return None
    alert = await deal_queue._locked(session, alert.id)
    if alert.status == DealStatus.BOUGHT.value:      # someone got there first
        return None
    alert.status = DealStatus.BOUGHT.value
    alert.phone_id = phone.id
    alert.decided_by_discord_id = actor
    alert.decided_at = dt.datetime.now(dt.timezone.utc)
    alert.decision_note = "Bought through the browser extension"
    await session.flush()
    await log_event(
        session, event_type=InventoryEventType.DEAL_BOUGHT.value, entity_type="PHONE", entity_id=phone.internal_id,
        actor_discord_id=actor, related_entity_type="SYSTEM", related_entity_id=f"DEAL-{alert.id}",
        new_state={"deal_id": alert.id, "source": alert.source, "paid": str(total_paid), "via": "browser extension",
                   "asked_all_in": str(alert.total_cost)},
        notes=alert.url)
    return alert.id


def _clean_photos(urls: list[str]) -> list[str]:
    seen, out = set(), []
    for u in urls:
        u = (u or "").strip()
        if u.startswith(("http://", "https://")) and len(u) <= 1000 and u not in seen:
            seen.add(u)
            out.append(u)
    return out[:settings.extension_photos_per_listing]


def _notes(label: str, req: ImportRequest, extra: list[str]) -> str:
    bits = [f"Imported from {label} with the browser extension.", req.url]
    if req.title:
        bits.append(f"Listing: {req.title}")
    if req.seller:
        bits.append(f"Seller: {req.seller}")
    bits.extend(extra)
    if req.notes:
        bits.append(req.notes)
    return "\n".join(bits)[:2000]


async def import_listing(session: AsyncSession, req: ImportRequest, actor_discord_id: int) -> ImportResult:
    """Create the inventory record for a listing you just bought. Everything happens in the caller's transaction:
    if anything fails, nothing is kept (no half-imported listing)."""
    site, key = normalise_listing_url(req.url)
    label = site_label(site)

    existing = await find_duplicate(session, key)
    if existing and not req.force:
        raise DuplicateListingError(existing)

    model = await session.get(PhoneModelConfig, req.phone_model_id)
    if model is None:
        raise ListingImportError("That phone model isn't in the catalog any more. Reload the panel.")
    if not model.active:
        raise config_service.UnknownPhoneModelError(model.model, inactive=True)

    total_paid = (req.price + (req.postage if req.kind != "PART" else Decimal("0"))).quantize(Decimal("0.01"))
    if req.kind == "PART":
        if not (req.part_type or "").strip():
            raise ListingImportError("Say which part this is (Screen, Battery ...).")
    if (req.price + req.postage) <= 0:
        raise ListingImportError("Enter what you paid: the price can't be £0.")

    photos = _clean_photos(req.photos)
    snapshot = {"title": req.title, "description": req.description[:6000], "seller": req.seller, "price": str(req.price),
                "postage": str(req.postage), "page_adapter": req.adapter, "url": req.url, "photos": photos}
    est: Optional[dict[str, Any]] = None
    if req.kind == "PHONE":
        # What you expected to make when you bought it, kept so it can be compared with what you actually made.
        # An estimate that can't be worked out must never stop the purchase being recorded.
        try:
            est = await listing_estimate.estimate(session, listing_estimate.EstimateRequest(
                phone_model_id=model.id, storage=req.storage, price=req.price, postage=req.postage,
                sell_channel=req.sell_channel, sell_value=req.sell_value, faults=req.faults, board_fault=req.board_fault,
                face_id_broken=req.face_id_broken, battery_health=req.battery_health, battery_na=req.battery_na,
                repair_cost=req.repair_cost))
            snapshot["estimate"] = {**est, "inputs": {"channel": req.sell_channel, "faults": req.faults, "board_fault": req.board_fault,
                                                       "face_id_broken": req.face_id_broken, "battery_health": req.battery_health}}
        except Exception:  # noqa: BLE001
            logger.exception("Profit estimate failed for %s; importing without it", req.url)
    row = ListingImport(listing_key=await _free_key(session, key) if existing else key, site=label, url=req.url[:1000],
                        kind=req.kind, title=(req.title or None) and req.title[:300], snapshot=snapshot,
                        photo_urls=photos, photo_files=[], actor_discord_id=actor_discord_id)
    session.add(row)
    try:
        await session.flush()          # claims the key: a concurrent import of the same listing fails right here
    except IntegrityError:
        raise DuplicateListingError(None)

    storage = config_service.normalise_storage(req.storage) if req.storage else None
    colour = (req.colour or "").strip() or None
    result = ImportResult(import_id=row.id, kind=req.kind, internal_id="", label="", site=site, site_label=label,
                          url=req.url, title=req.title, total_paid=total_paid, photo_urls=photos)

    if req.kind == "PHONE":
        acq = AcquisitionType.REPAIR if req.acquisition == "REPAIR" else AcquisitionType.RESALE
        extra = [f"Fault: {req.fault}"] if req.fault else []
        if est is not None:
            extra.append(listing_estimate.summary_line(est))
        phone = await phones_service.buy_phone(session, phones_service.BuyPhoneInput(
            manufacturer=model.manufacturer, model=model.model, variant=model.variant, storage=storage, colour=colour,
            imei=(req.imei or None), serial_number=None, carrier=None, purchase_price=total_paid,
            purchase_date=dt.date.today(), seller_source=label, acquisition_type=acq,
            notes=_notes(label, req, extra), location_code=None), actor_discord_id)
        row.entity_type, row.entity_id = "PHONE", phone.internal_id
        result.internal_id, result.label, result.acquisition = phone.internal_id, phone.display_name(), acq.value
        result.estimate = est
        result.faults_logged = await _record_faults(session, phone, req, actor_discord_id)
        result.closed_deal_id = await _close_matching_deal(session, key, phone, actor_discord_id, total_paid)

    elif req.kind == "DONOR":
        donor = await donors_service.buy_donor(session, donors_service.BuyDonorInput(
            manufacturer=model.manufacturer, model=model.model, variant=model.variant, storage=storage, colour=colour,
            purchase_price=total_paid, purchase_date=dt.date.today(), seller_source=label,
            fault_description=req.fault or None, notes=_notes(label, req, []), location_code=None), actor_discord_id)
        row.entity_type, row.entity_id = "DONOR", donor.internal_id
        result.internal_id, result.label, result.acquisition = donor.internal_id, donor.display_name(), "DONOR"

    else:  # PART: an order, exactly as /order makes one. It becomes stock when you /receive it.
        part_type = await config_service.get_or_create_part_type(session, req.part_type.strip())
        order = await orders_service.create_order(
            session, label, [orders_service.OrderLineInput(
                part_type_id=part_type.id, quantity=req.quantity, unit_cost=req.price.quantize(Decimal("0.01")),
                phone_model_id=model.id, colour=colour, notes=(req.title or None) and req.title[:200])],
            actor_discord_id, shipping_cost=req.postage.quantize(Decimal("0.01")), notes=_notes(label, req, []))
        await orders_service.mark_ordered(session, order, actor_discord_id)
        row.entity_type, row.entity_id = "ORDER", order.internal_id
        result.internal_id = order.internal_id
        result.label = f"{req.quantity}× {part_type.name} for {model.display_name().replace('Apple ', '', 1)}"
        result.total_paid = (req.price * req.quantity + req.postage).quantize(Decimal("0.01"))
        if req.received:
            loaded = (await session.execute(
                select(Order).where(Order.id == order.id)
                .options(selectinload(Order.lines).selectinload(OrderLine.part_type),
                         selectinload(Order.lines).selectinload(OrderLine.phone_model))
                .execution_options(populate_existing=True))).scalar_one()
            parts = await orders_service.receive_order(session, loaded, actor_discord_id)
            result.part_ids = [p.internal_id for p in parts]
            result.received = True

    await session.flush()
    return result


async def open_ticket_for(session: AsyncSession, phone_internal_id: str) -> Optional[dict[str, Any]]:
    """The open ticket for this phone (the automatic one: "Run the tests", "Swap parts" ...), if the ticket engine has made it."""
    row = (await session.execute(
        select(Task).join(Phone, Phone.id == Task.phone_id)
        .where(Phone.internal_id == phone_internal_id, Task.status.in_(OPEN_TASK_STATUSES)).order_by(Task.id.desc()).limit(1)
    )).scalars().first()
    if row is None:
        return None
    return {"id": row.internal_id, "title": row.title, "channel_id": row.discord_channel_id if row.discord_message_id else None}


async def _record_faults(session: AsyncSession, phone: Phone, req: ImportRequest, actor: int) -> list[str]:
    """Faults you spotted become real faults on the phone (so the ticket engine plans the repair from day one), and
    the battery reading is stored. A battery under 80% is a fault whether or not you ticked it."""
    if req.battery_na:
        phone.battery_health_na = True
    elif req.battery_health is not None and req.battery_health > 0:
        phone.battery_health = req.battery_health
    parts, battery_by_health = listing_estimate.effective_parts(req.faults, req.battery_health, req.battery_na)
    for part in parts:
        part_type = await config_service.find_part_type(session, part)
        if part == "Battery" and battery_by_health:
            description = f"Battery needs replacing (health {req.battery_health}%, under {listing_estimate.BATTERY_BELOW}%)"
        else:
            description = f"{part} needs replacing (spotted in the listing)"
        await phones_service.add_fault(session, phone, description, actor,
                                       required_part_type_id=part_type.id if part_type else None)
    if req.board_fault:
        await phones_service.add_fault(session, phone, listing_estimate.BOARD_FAULT_LABEL, actor)
    if req.face_id_broken:
        # Known and unfixable: it lowers the price, it doesn't need a repair. WONT_FIX keeps it on the phone's record
        # without the ticket engine waiting for a repair that can never happen.
        fault = await phones_service.add_fault(session, phone, listing_estimate.FACE_ID_LABEL, actor)
        fault.status = FaultStatus.WONT_FIX
        fault.resolved_at = dt.datetime.now(dt.timezone.utc)
    await session.flush()
    return parts + (["Water / no power / board"] if req.board_fault else []) + (["Face ID (not repairable)"] if req.face_id_broken else [])


async def record_photos(session: AsyncSession, import_id: int, files: list[str]) -> None:
    row = await session.get(ListingImport, import_id)
    if row is not None:
        row.photo_files = files
        await session.flush()

"""Saving the photos from a listing you bought, and deleting them again when they've done their job.

Why keep them: listings are deleted the moment an item sells, and the photos are your evidence if the phone
turns up not as described. Why delete them: they're only useful while you can still dispute the purchase.

Lifetime (the rule is per item, not per listing):
  * a phone's photos are kept until that phone is sold (SOLD / SHIPPED / COMPLETE) or scrapped,
  * a donor's photos until it's torn down,
  * a parts order's photos for EXTENSION_PART_PHOTO_DAYS after the order is received (or until it's cancelled).

Only the files go. The `ListingImport` row (URL, listing text, price) stays for good, so the same listing is
still recognised as a duplicate and you can still see what it said.

Files live at <EXTENSION_PHOTO_DIR>/<internal id>/01.jpg, 02.jpg ... (e.g. /data/listing_photos/IP-000123/01.jpg).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import logging
import re
import shutil
import socket
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.commerce_models import Order, Sale
from app.models.import_models import ListingImport
from app.models.inventory_models import Donor, Phone

logger = logging.getLogger(__name__)

MAX_BYTES = 8 * 1024 * 1024
MAX_REDIRECTS = 3
_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif",
        "image/avif": "avif", "image/heic": "heic"}
_ID = re.compile(r"^[A-Z]{2}-\d{6,}$")
PHONE_DONE = ("SOLD", "SHIPPED", "COMPLETE", "SCRAPPED")


def photo_root() -> Path:
    return Path(settings.extension_photo_dir)


def photo_dir(entity_id: str) -> Path:
    """The folder for one item. The id is checked so a crafted value can never point outside the photo root."""
    if not _ID.match(entity_id or ""):
        raise ValueError(f"Not an inventory id: {entity_id!r}")
    return photo_root() / entity_id


async def host_is_public(host: Optional[str]) -> bool:
    """False for anything that resolves to your own network (localhost, 192.168.x.x, 10.x.x.x ...). The API accepts
    photo addresses from a browser; without this check it could be made to fetch pages from inside your LAN."""
    if not host:
        return False
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    return all(ipaddress.ip_address(info[4][0]).is_global for info in infos)


async def _fetch_image(client: httpx.AsyncClient, url: str, referer: Optional[str]) -> tuple[bytes, str]:
    for _ in range(MAX_REDIRECTS + 1):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not await host_is_public(parsed.hostname):
            raise ValueError("address not allowed")
        headers = {"Referer": referer} if referer else {}
        async with client.stream("GET", url, headers=headers) as resp:
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                url = urljoin(url, resp.headers["location"])
                continue
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            if ctype not in _EXT:
                raise ValueError(f"not an image ({ctype or 'no content type'})")
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > MAX_BYTES:
                    raise ValueError("image too large")
            return bytes(buf), _EXT[ctype]
    raise ValueError("too many redirects")


async def download_photos(urls: list[str], entity_id: str, *, referer: Optional[str] = None,
                          client: Optional[httpx.AsyncClient] = None) -> list[str]:
    """Best effort: fetch each photo, skip the ones that fail. Returns the file names that were saved."""
    if not urls:
        return []
    dest = photo_dir(entity_id)
    dest.mkdir(parents=True, exist_ok=True)
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(15.0), follow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                     "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"})
    saved: list[str] = []
    try:
        for url in urls[:settings.extension_photos_per_listing]:
            try:
                data, ext = await _fetch_image(client, url, referer)
            except Exception as e:  # noqa: BLE001 - a dead photo link must never fail the import
                logger.info("Photo skipped for %s (%s): %s", entity_id, urlparse(url).netloc, e)
                continue
            name = f"{len(saved) + 1:02d}.{ext}"
            (dest / name).write_bytes(data)
            saved.append(name)
    finally:
        if owns_client:
            await client.aclose()
    if not saved:
        shutil.rmtree(dest, ignore_errors=True)
    return saved


def delete_photo_dir(entity_id: str) -> None:
    shutil.rmtree(photo_dir(entity_id), ignore_errors=True)


async def _photos_no_longer_needed(session: AsyncSession, row: ListingImport, today: dt.date) -> bool:
    if row.entity_type == "PHONE":
        phone = (await session.execute(select(Phone).where(Phone.internal_id == row.entity_id))).scalar_one_or_none()
        if phone is None:
            return False
        if phone.current_status in PHONE_DONE:
            return True
        sold = (await session.execute(select(Sale.id).where(Sale.phone_id == phone.id).limit(1))).first()
        return sold is not None
    if row.entity_type == "DONOR":
        donor = (await session.execute(select(Donor).where(Donor.internal_id == row.entity_id))).scalar_one_or_none()
        return donor is not None and donor.current_status == "TORN_DOWN"
    if row.entity_type == "ORDER":
        order = (await session.execute(select(Order).where(Order.internal_id == row.entity_id))).scalar_one_or_none()
        if order is None:
            return False
        if order.status == "CANCELLED":
            return True
        return bool(order.status == "RECEIVED" and order.received_date
                    and order.received_date <= today - dt.timedelta(days=settings.extension_part_photo_days))
    return False


async def cleanup_photos(session: AsyncSession, *, today: Optional[dt.date] = None) -> list[str]:
    """Delete the photos of items that no longer need them. Returns the ids that were cleaned."""
    today = today or dt.date.today()
    rows = (await session.execute(
        select(ListingImport).where(ListingImport.photos_deleted_at.is_(None), ListingImport.entity_id.is_not(None))
    )).scalars().all()
    cleaned: list[str] = []
    for row in rows:
        if not row.photo_files:
            continue
        if not await _photos_no_longer_needed(session, row, today):
            continue
        try:
            delete_photo_dir(row.entity_id)
        except ValueError:
            continue
        row.photos_deleted_at = dt.datetime.now(dt.timezone.utc)
        row.photo_files = []
        cleaned.append(row.entity_id)
    await session.flush()
    return cleaned

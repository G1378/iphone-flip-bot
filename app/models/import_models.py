from __future__ import annotations

import datetime as dt
from typing import Optional

from sqlalchemy import JSON, BigInteger, DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class ListingImport(Base, TimestampMixin):
    """One marketplace listing that was imported through the browser extension.

    This is the record of *where* an inventory item came from: the listing URL, a frozen copy of what the
    listing said (listings get deleted once they sell), and the photos saved from it. `listing_key` is the
    listing's identity (e.g. "vinted:123456", never the raw URL, so tracking parameters can't create a
    second row) and is unique, which is what stops the same listing being imported twice.

    It points at the inventory item by its internal id (IP-000001 / DF-000001 / PO-000001) rather than a
    foreign key, the same way the audit ledger does.
    """

    __tablename__ = "listing_imports"

    id: Mapped[int] = mapped_column(primary_key=True)
    listing_key: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)
    site: Mapped[str] = mapped_column(String(60), nullable=False)
    url: Mapped[str] = mapped_column(String(1000), nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)             # PHONE | DONOR | PART
    entity_type: Mapped[Optional[str]] = mapped_column(String(10))           # PHONE | DONOR | ORDER
    entity_id: Mapped[Optional[str]] = mapped_column(String(20), index=True)
    title: Mapped[Optional[str]] = mapped_column(String(300))
    snapshot: Mapped[Optional[dict]] = mapped_column(JSON)                    # what the listing said at purchase time
    photo_urls: Mapped[Optional[list]] = mapped_column(JSON)                  # where the photos came from
    photo_files: Mapped[Optional[list]] = mapped_column(JSON)                 # file names saved under <photo dir>/<entity_id>/
    photos_deleted_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    actor_discord_id: Mapped[Optional[int]] = mapped_column(BigInteger)

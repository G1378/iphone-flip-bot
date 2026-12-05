from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin
from app.models.enums import AcquisitionType, FaultStatus, LockStatus, PartSourceType, TestOutcome


class Phone(Base, TimestampMixin):
    """A complete phone unit (resale or repair-and-resell). Internal ID: IP-000001."""

    __tablename__ = "phones"

    id: Mapped[int] = mapped_column(primary_key=True)
    internal_id: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)

    manufacturer: Mapped[str] = mapped_column(String(50), default="Apple")
    model: Mapped[str] = mapped_column(String(80), nullable=False)
    variant: Mapped[Optional[str]] = mapped_column(String(50))
    # The exact catalog model ("iPhone 13 Pro" is not "iPhone 13"). Parts are matched
    # to a phone through this id, never through the free-text `model` above.
    phone_model_id: Mapped[Optional[int]] = mapped_column(ForeignKey("phone_models.id"), index=True)
    storage: Mapped[Optional[str]] = mapped_column(String(20))   # "128GB"
    colour: Mapped[Optional[str]] = mapped_column(String(40))

    imei: Mapped[Optional[str]] = mapped_column(String(20), index=True)
    serial_number: Mapped[Optional[str]] = mapped_column(String(40), index=True)

    carrier: Mapped[Optional[str]] = mapped_column(String(60))  # network/carrier status
    lock_status: Mapped[LockStatus] = mapped_column(default=LockStatus.UNKNOWN)

    battery_health: Mapped[Optional[int]] = mapped_column()  # percentage
    # True when this phone has no readable battery health (e.g. a non-genuine battery): the
    # listing then says so instead of nagging for a number. See services/cosmetics.py.
    battery_health_na: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Visual condition, graded per part so a damaged frame and a damaged back glass are told
    # apart: A*, A, B, C or D (see services/cosmetics.py). Frame = the "Housing" part type.
    frame_grade: Mapped[Optional[str]] = mapped_column(String(2))
    back_glass_grade: Mapped[Optional[str]] = mapped_column(String(2))
    # eBay-hosted photo URLs, in the order they'll show on a listing (first = main image).
    photo_urls: Mapped[Optional[list]] = mapped_column(JSON)
    cosmetic_condition: Mapped[Optional[str]] = mapped_column(String(100))
    functional_condition: Mapped[Optional[str]] = mapped_column(String(100))

    purchase_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=0)
    purchase_date: Mapped[Optional[dt.date]] = mapped_column(Date)
    seller_source: Mapped[Optional[str]] = mapped_column(String(150))
    acquisition_type: Mapped[AcquisitionType] = mapped_column(default=AcquisitionType.RESALE)

    current_status: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    location_id: Mapped[Optional[int]] = mapped_column(ForeignKey("locations.id"))

    notes: Mapped[Optional[str]] = mapped_column(Text)

    location: Mapped[Optional["Location"]] = relationship(lazy="selectin")
    catalog_model: Mapped[Optional["PhoneModelConfig"]] = relationship(lazy="selectin", foreign_keys=[phone_model_id])
    faults: Mapped[list["PhoneFault"]] = relationship(lazy="selectin", back_populates="phone", cascade="all, delete-orphan")
    test_results: Mapped[list["TestResult"]] = relationship(lazy="selectin", back_populates="phone", cascade="all, delete-orphan")
    repairs: Mapped[list["Repair"]] = relationship(lazy="selectin", back_populates="phone")
    installed_parts: Mapped[list["Part"]] = relationship(lazy="selectin", back_populates="installed_phone", foreign_keys="Part.installed_phone_id")
    # The virtual parts list, created when the phone is marked for parts (empty until then).
    components: Mapped[list["PhoneComponent"]] = relationship(lazy="selectin", back_populates="phone", cascade="all, delete-orphan",
                                                              order_by="PhoneComponent.id")

    def display_name(self) -> str:
        bits = [self.manufacturer, self.model, self.variant, self.storage, self.colour]
        return " ".join(b for b in bits if b)


class PartCompatibleModel(Base):
    """Which phone models a part is compatible with (many-to-many)."""

    __tablename__ = "part_compatible_models"

    part_id: Mapped[int] = mapped_column(ForeignKey("parts.id"), primary_key=True)
    phone_model_id: Mapped[int] = mapped_column(ForeignKey("phone_models.id"), primary_key=True)

    phone_model: Mapped["PhoneModelConfig"] = relationship(lazy="selectin")


class Part(Base, TimestampMixin):
    """A single physical component with full provenance. Internal ID: PT-000001."""

    __tablename__ = "parts"

    id: Mapped[int] = mapped_column(primary_key=True)
    internal_id: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)

    part_type_id: Mapped[int] = mapped_column(ForeignKey("part_types.id"), nullable=False)

    source_type: Mapped[PartSourceType] = mapped_column(nullable=False)
    # For HARVESTED parts: the phone it was pulled out of.
    source_phone_id: Mapped[Optional[int]] = mapped_column(ForeignKey("phones.id"))
    source_order_line_id: Mapped[Optional[int]] = mapped_column(ForeignKey("order_lines.id"))

    # Cost basis of this part. For a HARVESTED part it is fixed when the phone is marked for parts: that phone's
    # total cost (item + postage) divided by its working parts (see services/harvest.py).
    cost: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=0)

    condition: Mapped[Optional[str]] = mapped_column(String(100))
    grade_code: Mapped[Optional[str]] = mapped_column(String(10))
    # Frames and back glass only: a replacement frame and back glass must match each other
    # (they need not match the phone's original colour). Unset = can't be verified, so unused.
    colour: Mapped[Optional[str]] = mapped_column(String(40))
    testing_status: Mapped[TestOutcome] = mapped_column(default=TestOutcome.NOT_TESTED)  # legacy: parts are no longer pre-tested

    # Set when someone confirms the part worked after fitting it. Parts are never
    # tested beforehand: they're fitted and either work or they don't.
    confirmed_working_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    confirmed_working_in: Mapped[Optional[str]] = mapped_column(String(20))  # e.g. "IP-000004"

    location_id: Mapped[Optional[int]] = mapped_column(ForeignKey("locations.id"))
    status: Mapped[str] = mapped_column(String(30), nullable=False, index=True)

    installed_phone_id: Mapped[Optional[int]] = mapped_column(ForeignKey("phones.id"))
    reserved_for_repair_id: Mapped[Optional[int]] = mapped_column(ForeignKey("repairs.id"))

    purchase_date: Mapped[Optional[dt.date]] = mapped_column(Date)
    notes: Mapped[Optional[str]] = mapped_column(Text)

    part_type: Mapped["PartTypeConfig"] = relationship(lazy="selectin")
    source_phone: Mapped[Optional["Phone"]] = relationship(lazy="selectin", foreign_keys=[source_phone_id])
    location: Mapped[Optional["Location"]] = relationship(lazy="selectin")
    installed_phone: Mapped[Optional["Phone"]] = relationship(lazy="selectin", back_populates="installed_parts", foreign_keys=[installed_phone_id])
    compatible_model_links: Mapped[list["PartCompatibleModel"]] = relationship(lazy="selectin", cascade="all, delete-orphan")

    def compatible_model_ids(self) -> set[int]:
        return {link.phone_model_id for link in self.compatible_model_links}

    def fits_model(self, phone_model_id: Optional[int]) -> bool:
        """True only if this part is explicitly tagged for that exact model.

        A part with no tags fits NOTHING (there is no "universal" part), and a
        phone with no catalog model can't be matched to anything.
        """
        return phone_model_id is not None and phone_model_id in self.compatible_model_ids()

    def model_label(self) -> str:
        names = sorted(l.phone_model.model for l in self.compatible_model_links if l.phone_model)
        return " / ".join(names) if names else "NO MODEL SET"

    def display_name(self) -> str:
        """e.g. 'Battery (iPhone 13 Pro)'."""
        base = f"{self.part_type.name if self.part_type else 'Part'} ({self.model_label()})"
        return f"{base} · {self.colour}" if self.colour else base


class PhoneFault(Base, TimestampMixin):
    """A recorded fault on a phone, optionally mapped to a required part type."""

    __tablename__ = "phone_faults"

    id: Mapped[int] = mapped_column(primary_key=True)
    phone_id: Mapped[int] = mapped_column(ForeignKey("phones.id"), nullable=False)
    description: Mapped[str] = mapped_column(String(200), nullable=False)
    required_part_type_id: Mapped[Optional[int]] = mapped_column(ForeignKey("part_types.id"))
    # Set when the fault was raised automatically by a failed test, so a later
    # PASS on the same test can resolve it again.
    test_definition_id: Mapped[Optional[int]] = mapped_column(ForeignKey("test_definitions.id"), nullable=True)
    status: Mapped[FaultStatus] = mapped_column(default=FaultStatus.OPEN)
    repair_id: Mapped[Optional[int]] = mapped_column(ForeignKey("repairs.id"))
    resolved_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))

    phone: Mapped["Phone"] = relationship(lazy="selectin", back_populates="faults")
    required_part_type: Mapped[Optional["PartTypeConfig"]] = relationship(lazy="selectin")


class TestResult(Base):
    """Append-only ledger of phone test outcomes. Latest row per
    (phone_id, test_definition_id) is the 'current' result."""

    __tablename__ = "test_results"

    id: Mapped[int] = mapped_column(primary_key=True)
    phone_id: Mapped[int] = mapped_column(ForeignKey("phones.id"), nullable=False, index=True)
    test_definition_id: Mapped[int] = mapped_column(ForeignKey("test_definitions.id"), nullable=False)
    result: Mapped[TestOutcome] = mapped_column(nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(String(300))
    tested_by_discord_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    tested_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    phone: Mapped["Phone"] = relationship(lazy="selectin", back_populates="test_results")
    test_definition: Mapped["TestDefinition"] = relationship(lazy="selectin")


class PhoneComponent(Base, TimestampMixin):
    """One part inside a phone that has been marked for parts: the 'virtual parts list'.

    Created for every part the phone has when it is marked for parts (after testing). Working parts get an equal
    share of the phone's total cost (item + postage); parts that don't work get nothing and are never pulled.
    A component stays virtual (status IN_PHONE) until you physically remove it and press pull, which creates a real
    stock `Part` (source HARVESTED) carrying this cost. Other phones' repairs can already be matched against the
    virtual list, so a battery that is still in the donor phone shows up as the answer to another phone's need.
    """

    __tablename__ = "phone_components"
    __table_args__ = (UniqueConstraint("phone_id", "part_type_id", name="uq_phone_component"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    phone_id: Mapped[int] = mapped_column(ForeignKey("phones.id"), nullable=False, index=True)
    part_type_id: Mapped[int] = mapped_column(ForeignKey("part_types.id"), nullable=False)

    working: Mapped[bool] = mapped_column(Boolean, default=True)
    why_not: Mapped[Optional[str]] = mapped_column(String(120))     # why a part is not counted (failed test, locked board ...)
    cost: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=0)
    # IN_PHONE (still inside, can be pulled) | PULLED (a stock Part exists) | NOT_WORKING (never pulled)
    status: Mapped[str] = mapped_column(String(20), default="IN_PHONE", index=True)
    part_id: Mapped[Optional[int]] = mapped_column(ForeignKey("parts.id"))
    marked_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    pulled_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))
    # Set once when the part has sat unused for harvest_sell_after_days and a "sell it" ticket was raised.
    sell_flagged_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime(timezone=True))

    phone: Mapped["Phone"] = relationship(lazy="selectin", back_populates="components")
    part_type: Mapped["PartTypeConfig"] = relationship(lazy="selectin")
    part: Mapped[Optional["Part"]] = relationship(lazy="selectin", foreign_keys=[part_id])

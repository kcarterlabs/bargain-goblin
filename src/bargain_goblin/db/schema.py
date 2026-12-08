"""SQLAlchemy table definitions. Alembic migrations in alembic/versions mirror these."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from bargain_goblin.models import (
    Availability,
    Condition,
    ExtractionStatus,
    ExtractionStrategy,
    Shipping,
)
from bargain_goblin.rules import EventKind, Reason

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


def _enum(cls: type[enum.StrEnum], name: str) -> Enum:
    # Stored as text + CHECK constraint, so adding a value is a plain migration.
    return Enum(
        cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda e: [m.value for m in e],
        validate_strings=True,
    )


Money = Numeric(12, 2)
TS = DateTime(timezone=True)


class NotificationStatus(enum.StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"


class ExecutionStatus(enum.StrEnum):
    RUNNING = "running"
    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"


class ProductRow(Base):
    __tablename__ = "products"

    id: Mapped[str] = mapped_column(String(63), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    manufacturer: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class RetailerRow(Base):
    __tablename__ = "retailers"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean)
    support_level: Mapped[str] = mapped_column(String(32))
    updated_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class ListingRow(Base):
    __tablename__ = "listings"
    __table_args__ = (UniqueConstraint("retailer_id", "url", name="uq_listings_retailer_url"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    product_id: Mapped[str] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), index=True
    )
    retailer_id: Mapped[str] = mapped_column(ForeignKey("retailers.id", ondelete="CASCADE"))
    url: Mapped[str] = mapped_column(Text)
    retailer_sku: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    mpn: Mapped[str | None] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())


class ExecutionRow(Base):
    __tablename__ = "scrape_executions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    job: Mapped[str] = mapped_column(String(32))
    started_at: Mapped[datetime] = mapped_column(TS, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(TS)
    status: Mapped[ExecutionStatus] = mapped_column(_enum(ExecutionStatus, "execution_status"))
    summary: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class ObservationRow(Base):
    __tablename__ = "price_observations"
    __table_args__ = (Index("ix_price_observations_listing_time", "listing_id", "observed_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    listing_id: Mapped[int] = mapped_column(ForeignKey("listings.id", ondelete="CASCADE"))
    execution_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("scrape_executions.id", ondelete="SET NULL"), index=True
    )
    observed_at: Mapped[datetime] = mapped_column(TS, index=True)
    price: Mapped[Decimal | None] = mapped_column(Money)
    list_price: Mapped[Decimal | None] = mapped_column(Money)
    shipping_cost: Mapped[Decimal | None] = mapped_column(Money)
    currency: Mapped[str] = mapped_column(String(3))
    availability: Mapped[Availability] = mapped_column(_enum(Availability, "availability"))
    shipping: Mapped[Shipping] = mapped_column(_enum(Shipping, "shipping"))
    pickup: Mapped[Shipping] = mapped_column(_enum(Shipping, "pickup"))
    condition: Mapped[Condition] = mapped_column(_enum(Condition, "condition"))
    seller: Mapped[str | None] = mapped_column(Text)
    is_marketplace: Mapped[bool | None] = mapped_column(Boolean)
    seller_feedback_score: Mapped[int | None] = mapped_column(Integer)
    seller_feedback_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    identity_verified: Mapped[bool] = mapped_column(Boolean)
    strategy: Mapped[ExtractionStrategy] = mapped_column(_enum(ExtractionStrategy, "strategy"))
    status: Mapped[ExtractionStatus] = mapped_column(_enum(ExtractionStatus, "status"))
    qualifies: Mapped[bool] = mapped_column(Boolean)
    offer_candidate: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    failures: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)


class NotificationRow(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("listing_id", "dedup_key", name="uq_notifications_listing_dedup"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    listing_id: Mapped[int] = mapped_column(
        ForeignKey("listings.id", ondelete="CASCADE"), index=True
    )
    observation_id: Mapped[int | None] = mapped_column(
        ForeignKey("price_observations.id", ondelete="SET NULL")
    )
    kind: Mapped[EventKind] = mapped_column(_enum(EventKind, "event_kind"))
    reason: Mapped[Reason] = mapped_column(_enum(Reason, "reason"))
    dedup_key: Mapped[str] = mapped_column(Text)
    price: Mapped[Decimal | None] = mapped_column(Money)
    status: Mapped[NotificationStatus] = mapped_column(
        _enum(NotificationStatus, "notification_status")
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TS, server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(TS)

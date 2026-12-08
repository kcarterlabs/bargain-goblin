"""Persistence operations. Each function takes a Session; callers own the transaction."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import CursorResult, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from bargain_goblin.config import Config, Retention
from bargain_goblin.db.schema import (
    ExecutionRow,
    ExecutionStatus,
    ListingRow,
    NotificationRow,
    NotificationStatus,
    ObservationRow,
    ProductRow,
    RetailerRow,
)
from bargain_goblin.models import Availability, ExtractionStatus, Observation
from bargain_goblin.rules import (
    Decision,
    EventKind,
    ListingHistory,
    NotifyEvent,
    SentNotification,
)

NOT_AVAILABLE = (Availability.OUT_OF_STOCK, Availability.BACKORDERED)


def sync_config(session: Session, config: Config, support_levels: dict[str, str]) -> None:
    """Upsert products and retailers from YAML so foreign keys and dashboards have names."""
    for p in config.products:
        stmt = insert(ProductRow).values(id=p.id, name=p.name, manufacturer=p.manufacturer)
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=[ProductRow.id],
                set_={"name": p.name, "manufacturer": p.manufacturer, "updated_at": func.now()},
            )
        )
    for name, level in support_levels.items():
        enabled = config.retailers[name].enabled if name in config.retailers else False
        stmt = insert(RetailerRow).values(id=name, enabled=enabled, support_level=level)
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=[RetailerRow.id],
                set_={"enabled": enabled, "support_level": level, "updated_at": func.now()},
            )
        )


def upsert_listing(session: Session, obs: Observation) -> int:
    base = insert(ListingRow).values(
        product_id=obs.product_id,
        retailer_id=obs.retailer,
        url=obs.url,
        retailer_sku=obs.retailer_sku,
        title=obs.title,
        mpn=obs.mpn,
        first_seen_at=obs.observed_at,
        last_seen_at=obs.observed_at,
    )
    stmt = base.on_conflict_do_update(
        constraint="uq_listings_retailer_url",
        set_={
            "title": base.excluded.title,
            "retailer_sku": func.coalesce(base.excluded.retailer_sku, ListingRow.retailer_sku),
            "mpn": func.coalesce(base.excluded.mpn, ListingRow.mpn),
            "last_seen_at": func.greatest(ListingRow.last_seen_at, base.excluded.last_seen_at),
        },
    ).returning(ListingRow.id)
    return int(session.execute(stmt).scalar_one())


def listing_history(session: Session, listing_id: int, before: datetime) -> ListingHistory:
    """Everything the notification rules need about a listing's past. Failed scrapes are
    ignored, so a broken scraper can never fake an out-of-stock -> in-stock transition."""
    ok = ObservationRow.status != ExtractionStatus.FAILED
    last = session.execute(
        select(ObservationRow.availability, ObservationRow.qualifies)
        .where(ObservationRow.listing_id == listing_id, ok, ObservationRow.observed_at < before)
        .order_by(ObservationRow.observed_at.desc())
        .limit(1)
    ).first()

    deal_row = session.execute(
        select(NotificationRow)
        .where(
            NotificationRow.listing_id == listing_id,
            NotificationRow.kind == EventKind.DEAL,
            NotificationRow.status == NotificationStatus.SENT,
        )
        .order_by(NotificationRow.sent_at.desc())
        .limit(1)
    ).scalar_one_or_none()

    last_deal = None
    went_oos = False
    if deal_row is not None and deal_row.sent_at is not None:
        last_deal = SentNotification(
            id=deal_row.id, kind=deal_row.kind, price=deal_row.price, sent_at=deal_row.sent_at
        )
        went_oos = (
            session.execute(
                select(func.count())
                .select_from(ObservationRow)
                .where(
                    ObservationRow.listing_id == listing_id,
                    ok,
                    ObservationRow.observed_at > deal_row.sent_at,
                    ObservationRow.observed_at < before,
                    ObservationRow.availability.in_(NOT_AVAILABLE),
                )
            ).scalar_one()
            > 0
        )

    offer_row = session.execute(
        select(NotificationRow)
        .where(
            NotificationRow.listing_id == listing_id,
            NotificationRow.kind == EventKind.OFFER,
            NotificationRow.status == NotificationStatus.SENT,
        )
        .order_by(NotificationRow.sent_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    last_offer = None
    if offer_row is not None and offer_row.sent_at is not None:
        last_offer = SentNotification(
            id=offer_row.id, kind=offer_row.kind, price=offer_row.price, sent_at=offer_row.sent_at
        )

    last_any = session.execute(
        select(func.max(NotificationRow.id)).where(NotificationRow.listing_id == listing_id)
    ).scalar_one()

    return ListingHistory(
        seen_before=last is not None,
        last_availability=last.availability if last else None,
        last_qualified=last.qualifies if last else None,
        went_out_of_stock_since_last_deal=went_oos,
        last_deal=last_deal,
        last_offer=last_offer,
        last_notification_id=int(last_any or 0),
    )


def previous_price(session: Session, listing_id: int, before: datetime) -> Decimal | None:
    return session.execute(
        select(ObservationRow.price)
        .where(
            ObservationRow.listing_id == listing_id,
            ObservationRow.status != ExtractionStatus.FAILED,
            ObservationRow.price.is_not(None),
            ObservationRow.observed_at < before,
        )
        .order_by(ObservationRow.observed_at.desc())
        .limit(1)
    ).scalar_one_or_none()


def record_observation(
    session: Session,
    listing_id: int,
    obs: Observation,
    decision: Decision,
    execution_id: uuid.UUID | None,
) -> int:
    row = ObservationRow(
        listing_id=listing_id,
        execution_id=execution_id,
        observed_at=obs.observed_at,
        price=obs.price,
        list_price=obs.list_price,
        shipping_cost=obs.shipping_cost,
        currency=obs.currency,
        availability=obs.availability,
        shipping=obs.shipping,
        pickup=obs.pickup,
        condition=obs.condition,
        seller=obs.seller,
        is_marketplace=obs.is_marketplace,
        seller_feedback_score=obs.seller_feedback_score,
        seller_feedback_percent=obs.seller_feedback_percent,
        identity_verified=obs.identity_verified,
        strategy=obs.strategy,
        status=obs.status,
        qualifies=decision.qualifies,
        offer_candidate=decision.offer_candidate,
        failures=list(decision.failures),
    )
    session.add(row)
    session.flush()
    return row.id


def claim_notification(
    session: Session,
    listing_id: int,
    observation_id: int,
    event: NotifyEvent,
    price: Decimal | None,
) -> int | None:
    """Insert a pending notification. Returns None if another run already claimed the same
    event (unique listing_id + dedup_key), so it is never sent twice."""
    stmt = (
        insert(NotificationRow)
        .values(
            listing_id=listing_id,
            observation_id=observation_id,
            kind=event.kind,
            reason=event.reason,
            dedup_key=event.dedup_key,
            price=price,
            status=NotificationStatus.PENDING,
            attempts=0,
        )
        .on_conflict_do_nothing(constraint="uq_notifications_listing_dedup")
        .returning(NotificationRow.id)
    )
    found = session.execute(stmt).scalar_one_or_none()
    return None if found is None else int(found)


def finish_notification(
    session: Session,
    notification_id: int,
    *,
    sent: bool,
    attempts: int,
    error: str | None,
    at: datetime,
) -> None:
    session.execute(
        update(NotificationRow)
        .where(NotificationRow.id == notification_id)
        .values(
            status=NotificationStatus.SENT if sent else NotificationStatus.FAILED,
            attempts=attempts,
            last_error=error,
            sent_at=at if sent else None,
        )
    )


@dataclass
class Execution:
    id: uuid.UUID
    job: str
    started_at: datetime


def start_execution(session: Session, job: str, at: datetime) -> Execution:
    ex = Execution(id=uuid.uuid4(), job=job, started_at=at)
    session.add(
        ExecutionRow(id=ex.id, job=job, started_at=at, status=ExecutionStatus.RUNNING, summary={})
    )
    return ex


def finish_execution(
    session: Session,
    execution_id: uuid.UUID,
    status: ExecutionStatus,
    summary: dict[str, Any],
    at: datetime,
) -> None:
    session.execute(
        update(ExecutionRow)
        .where(ExecutionRow.id == execution_id)
        .values(status=status, summary=summary, finished_at=at)
    )


@dataclass(frozen=True)
class PruneResult:
    observations: int
    executions: int


def prune(session: Session, retention: Retention, now: datetime) -> PruneResult:
    obs_cutoff = now - timedelta(days=retention.observations_days)
    ex_cutoff = now - timedelta(days=retention.executions_days)
    obs: CursorResult[Any] = session.execute(  # type: ignore[assignment]
        delete(ObservationRow).where(ObservationRow.observed_at < obs_cutoff)
    )
    ex: CursorResult[Any] = session.execute(  # type: ignore[assignment]
        delete(ExecutionRow).where(ExecutionRow.started_at < ex_cutoff)
    )
    return PruneResult(observations=obs.rowcount or 0, executions=ex.rowcount or 0)


def known_listing_urls(session: Session, product_id: str, retailer: str) -> list[str]:
    """URLs previously found (e.g. by discovery) for a product at a retailer."""
    return list(
        session.execute(
            select(ListingRow.url)
            .where(ListingRow.product_id == product_id, ListingRow.retailer_id == retailer)
            .order_by(ListingRow.id)
        ).scalars()
    )

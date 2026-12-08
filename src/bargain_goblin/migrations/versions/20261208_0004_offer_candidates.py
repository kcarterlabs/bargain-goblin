"""offer candidates: price_observations.offer_candidate; notification kind and reason "offer"

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-08

Enums are text + a CHECK constraint (db/schema.py _enum), so a new value is a new constraint.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = ("deal", "restock", "new_listing")
REASONS = (
    "first_qualifying",
    "newly_eligible",
    "price_drop",
    "exceptional_price",
    "back_in_stock",
    "repeat_interval",
    "restock",
    "new_listing",
)


def _constraint(name: str, column: str, values: tuple[str, ...]) -> None:
    op.drop_constraint(op.f(name), "notifications", type_="check")
    allowed = ", ".join(f"'{v}'" for v in values)
    op.create_check_constraint(op.f(name), "notifications", f"{column} IN ({allowed})")


def upgrade() -> None:
    op.add_column(
        "price_observations",
        sa.Column("offer_candidate", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    _constraint("ck_notifications_event_kind", "kind", (*KINDS, "offer"))
    _constraint("ck_notifications_reason", "reason", (*REASONS, "offer_candidate"))


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE kind = 'offer'")
    _constraint("ck_notifications_event_kind", "kind", KINDS)
    _constraint("ck_notifications_reason", "reason", REASONS)
    op.drop_column("price_observations", "offer_candidate")

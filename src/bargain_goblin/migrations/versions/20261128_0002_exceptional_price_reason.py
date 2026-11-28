"""notifications.reason: add exceptional_price

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-28

Enums are text + a CHECK constraint (db/schema.py _enum), so a new value is a new constraint.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = (
    "first_qualifying",
    "newly_eligible",
    "price_drop",
    "back_in_stock",
    "repeat_interval",
    "restock",
    "new_listing",
)
NEW = (*OLD[:3], "exceptional_price", *OLD[3:])


def _check(values: tuple[str, ...]) -> str:
    return "reason IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_notifications_reason"), "notifications", type_="check")
    op.create_check_constraint(op.f("ck_notifications_reason"), "notifications", _check(NEW))


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE reason = 'exceptional_price'")
    op.drop_constraint(op.f("ck_notifications_reason"), "notifications", type_="check")
    op.create_check_constraint(op.f("ck_notifications_reason"), "notifications", _check(OLD))

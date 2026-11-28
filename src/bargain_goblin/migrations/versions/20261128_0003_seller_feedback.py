"""price_observations: seller feedback score and percent

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-28 06:24:25.035794
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "price_observations", sa.Column("seller_feedback_score", sa.Integer(), nullable=True)
    )
    op.add_column(
        "price_observations",
        sa.Column("seller_feedback_percent", sa.Numeric(precision=5, scale=2), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("price_observations", "seller_feedback_percent")
    op.drop_column("price_observations", "seller_feedback_score")

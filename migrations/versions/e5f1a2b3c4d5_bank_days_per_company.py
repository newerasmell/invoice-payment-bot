"""bank days per company

Revision ID: e5f1a2b3c4d5
Revises: c7b9b7d42341
Create Date: 2026-11-30

bank_days is only a cache of which days were fetched; it is recreated per company (the old
rows were shared by all companies, so a company connected later never got its history).
Every day is fetched again once, which is idempotent.
"""

import sqlalchemy as sa
from alembic import op

revision = "e5f1a2b3c4d5"
down_revision = "c7b9b7d42341"
branch_labels = None
depends_on = None


def _create(with_company: bool) -> None:
    cols = [
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
    ]
    if with_company:
        cols.append(sa.Column("company", sa.String(length=32), server_default="", nullable=False))
    cols += [
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("transfers", sa.Integer(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            *(("provider", "company", "day") if with_company else ("provider", "day"))
        ),
    ]
    op.create_table("bank_days", *cols)


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS bank_days")
    _create(with_company=True)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS bank_days")
    _create(with_company=False)

"""Add approvals table for human approval gates.

Revision ID: 0003_approvals_table
Revises: 0002_eval_tables
Create Date: 2026-12-31 00:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_approvals_table"
down_revision: str | None = "0002_eval_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

bigint_fk = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    """Create approvals table and index."""
    op.create_table(
        "approvals",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("run_id", sa.Uuid(as_uuid=True), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("event_id", bigint_fk, sa.ForeignKey("events.id"), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("decided_by", sa.String(length=255), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_approvals_run_id_status", "approvals", ["run_id", "status"])


def downgrade() -> None:
    """Drop approvals table and index."""
    op.drop_index("ix_approvals_run_id_status", table_name="approvals")
    op.drop_table("approvals")

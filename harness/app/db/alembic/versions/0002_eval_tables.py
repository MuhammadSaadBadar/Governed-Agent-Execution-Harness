"""Add eval_suites and eval_results tables plus agent eval_suite FK.

Revision ID: 0002_eval_tables
Revises: 0001_initial_schema
Create Date: 2026-12-31 00:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_eval_tables"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

json_type = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    """Create eval_suites and eval_results tables and link agents.eval_suite_id."""
    op.create_table(
        "eval_suites",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("criteria", json_type, nullable=False),
        sa.Column(
            "pass_threshold",
            sa.Numeric(precision=5, scale=4),
            nullable=False,
            server_default="0.8000",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("name", name="uq_eval_suites_name"),
    )

    op.create_table(
        "eval_results",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("run_id", sa.Uuid(as_uuid=True), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column(
            "suite_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("eval_suites.id"),
            nullable=False,
        ),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("score", sa.Numeric(precision=5, scale=4), nullable=False),
        sa.Column("details", json_type, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_eval_results_run_id", "eval_results", ["run_id"])

    with op.batch_alter_table("agents") as batch_op:
        batch_op.create_foreign_key(
            "fk_agents_eval_suite_id",
            "eval_suites",
            ["eval_suite_id"],
            ["id"],
        )


def downgrade() -> None:
    """Drop agent FK and eval tables."""
    with op.batch_alter_table("agents") as batch_op:
        batch_op.drop_constraint("fk_agents_eval_suite_id", type_="foreignkey")

    op.drop_index("ix_eval_results_run_id", table_name="eval_results")
    op.drop_table("eval_results")
    op.drop_table("eval_suites")

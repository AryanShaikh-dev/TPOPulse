"""Add auth_state table and monitoring_logs.trigger column.

Revision ID: 0002_auth_state_and_log_trigger
Revises: 0001_initial_schema
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_auth_state_and_log_trigger"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "auth_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.add_column(
        "monitoring_logs",
        sa.Column(
            "trigger",
            sa.String(length=32),
            nullable=False,
            server_default="scheduled",
        ),
    )


def downgrade() -> None:
    op.drop_column("monitoring_logs", "trigger")
    op.drop_table("auth_state")

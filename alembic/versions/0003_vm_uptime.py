"""Add vm_uptime table for cost estimation.

Revision ID: 0003_vm_uptime
Revises: 0002_auth_state_and_log_trigger
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003_vm_uptime"
down_revision: str | None = "0002_auth_state_and_log_trigger"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "vm_uptime",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("boot_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("shutdown_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    op.drop_table("vm_uptime")

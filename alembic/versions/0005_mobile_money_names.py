"""Add mobile_money_mtn_name and mobile_money_orange_name to organization_settings

Revision ID: 0005_mobile_money_names
Revises: 0004_organization_settings
Create Date: 2026-12-12 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005_mobile_money_names"
down_revision: str | Sequence[str] | None = "0004_organization_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("organization_settings") as batch_op:
        batch_op.add_column(
            sa.Column("mobile_money_mtn_name", sa.String(length=160), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column("mobile_money_orange_name", sa.String(length=160), nullable=False, server_default="")
        )


def downgrade() -> None:
    with op.batch_alter_table("organization_settings") as batch_op:
        batch_op.drop_column("mobile_money_orange_name")
        batch_op.drop_column("mobile_money_mtn_name")

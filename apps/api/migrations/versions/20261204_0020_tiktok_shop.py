"""TikTok Shop: dados não secretos da conta do canal (shop_cipher)

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # expand: coluna opcional; a versão anterior ignora
    op.add_column("channel_accounts", sa.Column("extra", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("channel_accounts", "extra")

"""ML: cor do anúncio (cada cor é um item da mesma família no modelo User Products)

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # expand: coluna opcional; a versão anterior ignora
    op.add_column("channel_listings", sa.Column("color", sa.String(30), nullable=True))


def downgrade() -> None:
    op.drop_column("channel_listings", "color")

"""browser extension: listing_imports (where each imported item came from, plus duplicate protection)

Revision ID: e7b9c1d3f456
Revises: d4a6b8c0e235
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e7b9c1d3f456"
down_revision: Union[str, None] = "d4a6b8c0e235"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "listing_imports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("listing_key", sa.String(length=320), nullable=False),
        sa.Column("site", sa.String(length=60), nullable=False),
        sa.Column("url", sa.String(length=1000), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("entity_type", sa.String(length=10), nullable=True),
        sa.Column("entity_id", sa.String(length=20), nullable=True),
        sa.Column("title", sa.String(length=300), nullable=True),
        sa.Column("snapshot", sa.JSON(), nullable=True),
        sa.Column("photo_urls", sa.JSON(), nullable=True),
        sa.Column("photo_files", sa.JSON(), nullable=True),
        sa.Column("photos_deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("actor_discord_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_listing_imports_listing_key", "listing_imports", ["listing_key"], unique=True)
    op.create_index("ix_listing_imports_entity_id", "listing_imports", ["entity_id"])


def downgrade() -> None:
    op.drop_index("ix_listing_imports_entity_id", table_name="listing_imports")
    op.drop_index("ix_listing_imports_listing_key", table_name="listing_imports")
    op.drop_table("listing_imports")

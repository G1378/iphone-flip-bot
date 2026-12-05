"""no donor category: any phone can be harvested for parts

Replaces the separate donors table and the pro-rata cost allocation with the virtual parts list on a phone
(`phone_components`): a phone marked for parts has its total cost split equally over its working parts.

WARNING: existing donors, their cost allocations and the link from parts to their donor are DELETED. This was written
for a database that only holds test data (the parts themselves stay, with their cost, as HARVESTED parts). Back the
database up first if it holds anything you need.

Revision ID: f8c2d4e6a710
Revises: e7b9c1d3f456
Create Date: 2026-12-05 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'f8c2d4e6a710'
down_revision: Union[str, None] = 'e7b9c1d3f456'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # New enum values must be committed before anything uses them.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE acquisitiontype ADD VALUE IF NOT EXISTS 'PARTS'")
        op.execute("ALTER TYPE partsourcetype ADD VALUE IF NOT EXISTS 'HARVESTED'")

    # Parts that came from a donor are now simply harvested parts; the donor itself goes.
    op.execute("UPDATE parts SET source_type = 'HARVESTED' WHERE source_type = 'DONOR'")
    op.drop_table('cost_allocations')
    op.drop_column('parts', 'source_donor_id')
    op.drop_column('expenses', 'donor_id')
    op.drop_table('donors')
    op.execute("DROP TYPE IF EXISTS allocationmethod")

    op.alter_column('sale_profit_breakdowns', 'donor_allocated_cost', new_column_name='harvested_part_cost')

    op.create_table(
        'phone_components',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('phone_id', sa.Integer(), sa.ForeignKey('phones.id', ondelete='CASCADE'), nullable=False),
        sa.Column('part_type_id', sa.Integer(), sa.ForeignKey('part_types.id'), nullable=False),
        sa.Column('working', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('why_not', sa.String(120)),
        sa.Column('cost', sa.Numeric(10, 2), nullable=False, server_default='0'),
        sa.Column('status', sa.String(20), nullable=False, server_default='IN_PHONE'),
        sa.Column('part_id', sa.Integer(), sa.ForeignKey('parts.id')),
        sa.Column('marked_at', sa.DateTime(timezone=True)),
        sa.Column('pulled_at', sa.DateTime(timezone=True)),
        sa.Column('sell_flagged_at', sa.DateTime(timezone=True)),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('phone_id', 'part_type_id', name='uq_phone_component'),
    )
    op.create_index('ix_phone_components_phone_id', 'phone_components', ['phone_id'])
    op.create_index('ix_phone_components_status', 'phone_components', ['status'])

    # Configurable phone statuses (seeded once, so an existing database needs the new ones added).
    op.execute("""
        INSERT INTO workflow_statuses (entity_type, code, label, sort_order, is_terminal, active, created_at, updated_at)
        SELECT 'PHONE', 'FOR_PARTS', 'Marked For Parts', 5, false, true, now(), now()
        WHERE NOT EXISTS (SELECT 1 FROM workflow_statuses WHERE entity_type = 'PHONE' AND code = 'FOR_PARTS')
    """)
    op.execute("""
        INSERT INTO workflow_statuses (entity_type, code, label, sort_order, is_terminal, active, created_at, updated_at)
        SELECT 'PHONE', 'HARVESTED', 'Harvested', 11, true, true, now(), now()
        WHERE NOT EXISTS (SELECT 1 FROM workflow_statuses WHERE entity_type = 'PHONE' AND code = 'HARVESTED')
    """)
    op.execute("DELETE FROM workflow_statuses WHERE entity_type = 'DONOR'")

    # Things that pointed at donors.
    op.execute("UPDATE bot_channels SET purpose = 'parts' WHERE purpose = 'donors-parts'")
    op.execute("UPDATE listing_imports SET kind = 'PHONE', entity_type = NULL, entity_id = NULL WHERE kind = 'DONOR'")
    op.execute("DELETE FROM id_sequences WHERE prefix = 'DF'")


def downgrade() -> None:
    raise NotImplementedError("Donors were deleted by this migration: restore from a backup instead.")

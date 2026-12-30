"""Shared HWID policy and scan journal. No background actions on upgrade."""

import sqlalchemy as sa
from alembic import op


revision = 'tdl_hwid_guard'
down_revision = 'tdl_broadcast_schedule'
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table('hwid_guard_state'):
        op.create_table(
            'hwid_guard_state',
            sa.Column('id', sa.Integer, primary_key=True, autoincrement=False),
            sa.Column('version', sa.Integer, nullable=False),
            sa.Column('policy', sa.JSON, nullable=False),
            sa.Column('runtime', sa.JSON, nullable=False),
        )


def downgrade():
    op.drop_table('hwid_guard_state')

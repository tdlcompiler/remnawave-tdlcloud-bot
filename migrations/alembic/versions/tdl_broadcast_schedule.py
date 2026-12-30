"""Persist scheduled broadcasts in the shared history."""

import sqlalchemy as sa
from alembic import op


revision = 'tdl_broadcast_schedule'
down_revision = 'tdl_merge_0158'
branch_labels = None
depends_on = None


def upgrade():
    table = 'broadcast_history'
    inspector = sa.inspect(op.get_bind())
    existing = {c['name'] for c in inspector.get_columns(table)}
    if 'scheduled_at' not in existing:
        op.add_column(table, sa.Column('scheduled_at', sa.DateTime(timezone=True)))
        op.create_index('ix_broadcast_history_scheduled_at', table, ['scheduled_at'])
    if 'schedule_key' not in existing:
        op.add_column(table, sa.Column('schedule_key', sa.String(100)))
        op.create_index('ix_broadcast_history_schedule_key', table, ['schedule_key'], unique=True)
    if 'schedule_version' not in existing:
        op.add_column(table, sa.Column('schedule_version', sa.Integer(), nullable=False, server_default='0'))
    if 'schedule_buttons' not in existing:
        op.add_column(table, sa.Column('schedule_buttons', sa.JSON()))


def downgrade():
    table = 'broadcast_history'
    op.drop_index('ix_broadcast_history_scheduled_at', table_name=table)
    op.drop_index('ix_broadcast_history_schedule_key', table_name=table)
    for name in ('scheduled_at', 'schedule_key', 'schedule_version', 'schedule_buttons'):
        op.drop_column(table, name)

"""Persist SMTP retry counters. NULL denotes a broadcast not claimed by the email worker."""

import sqlalchemy as sa
from alembic import op


revision = 'tdl_smtp_retries'
down_revision = 'tdl_hwid_guard'
branch_labels = None
depends_on = None


def upgrade():
    if not any(c['name'] == 'email_retry_stats' for c in sa.inspect(op.get_bind()).get_columns('broadcast_history')):
        op.add_column('broadcast_history', sa.Column('email_retry_stats', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('broadcast_history', 'email_retry_stats')

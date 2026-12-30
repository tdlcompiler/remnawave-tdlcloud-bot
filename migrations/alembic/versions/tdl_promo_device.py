"""Optional per-device promo reservations tied to the activation transaction."""

import sqlalchemy as sa
from alembic import op

revision = 'tdl_promo_device'
down_revision = 'tdl_smtp_retries'
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not any(c['name'] == 'one_per_hwid' for c in inspector.get_columns('promocodes')):
        op.add_column('promocodes', sa.Column('one_per_hwid', sa.Boolean(), nullable=False, server_default=sa.false()))
    if not inspector.has_table('promo_device_claims'):
        op.create_table(
            'promo_device_claims',
            sa.Column(
                'promocode_id', sa.Integer(), sa.ForeignKey('promocodes.id', ondelete='CASCADE'), primary_key=True
            ),
            sa.Column('fingerprint', sa.String(64), primary_key=True),
            sa.Column(
                'use_id',
                sa.Integer(),
                sa.ForeignKey('promocode_uses.id', ondelete='SET NULL'),
                nullable=True,
                index=True,
            ),
        )


def downgrade():
    op.drop_table('promo_device_claims')
    op.drop_column('promocodes', 'one_per_hwid')

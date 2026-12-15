"""add outbox_events.event_id

Reviewed by hand. Rows written before this migration were never published (there was no relay),
so each gets a fresh event_id here. They are real-time events that are stale by now, and the
gateway and notification service would present them as new, so they are marked as published
without having been: nothing ever consumed them, and the relay starts with a clean slate.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-15 10:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('outbox_events', sa.Column('event_id', sa.Uuid(), nullable=True))
    op.execute("UPDATE outbox_events SET event_id = gen_random_uuid()")
    op.execute("UPDATE outbox_events SET published_at = now() WHERE published_at IS NULL")
    op.alter_column('outbox_events', 'event_id', nullable=False)
    op.create_unique_constraint(op.f('uq_outbox_events_event_id'), 'outbox_events', ['event_id'])


def downgrade():
    op.drop_constraint(op.f('uq_outbox_events_event_id'), 'outbox_events', type_='unique')
    op.drop_column('outbox_events', 'event_id')

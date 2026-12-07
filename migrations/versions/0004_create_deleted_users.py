"""create deleted_users

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-04 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('deleted_users',
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('deleted_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('user_id', name=op.f('pk_deleted_users'))
    )


def downgrade():
    op.drop_table('deleted_users')

"""create folders and attachments

Reviewed by hand against design.md, "Message Service: database". Differs from the first
DrawSQL sketch: attachments also carry conversation_id and folder_id, and both are tied to their
parents with composite foreign keys so a file cannot cross conversations.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-02 10:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade():
    op.create_unique_constraint('uq_messages_id_conversation_id', 'messages', ['id', 'conversation_id'])

    op.create_table('folders',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('conversation_id', sa.Uuid(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('created_by', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['conversation_id'], ['conversations.id'], name=op.f('fk_folders_conversation_id_conversations'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_folders')),
    sa.UniqueConstraint('id', 'conversation_id', name='uq_folders_id_conversation_id')
    )
    op.create_index('uq_folders_conversation_id_name_lower', 'folders', ['conversation_id', sa.text('lower(name)')], unique=True)

    op.create_table('attachments',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('message_id', sa.Uuid(), nullable=False),
    sa.Column('conversation_id', sa.Uuid(), nullable=False),
    sa.Column('folder_id', sa.Uuid(), nullable=True),
    sa.Column('position', sa.SmallInteger(), nullable=False),
    sa.Column('object_key', sa.String(length=255), nullable=False),
    sa.Column('file_name', sa.String(length=255), nullable=False),
    sa.Column('content_type', sa.String(length=100), nullable=False),
    sa.Column('size_bytes', sa.BigInteger(), nullable=False),
    sa.Column('width', sa.Integer(), nullable=True),
    sa.Column('height', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('size_bytes > 0', name=op.f('ck_attachments_size')),
    sa.CheckConstraint('position >= 0', name=op.f('ck_attachments_position')),
    sa.CheckConstraint('width IS NULL OR width > 0', name=op.f('ck_attachments_width')),
    sa.CheckConstraint('height IS NULL OR height > 0', name=op.f('ck_attachments_height')),
    sa.ForeignKeyConstraint(['message_id', 'conversation_id'], ['messages.id', 'messages.conversation_id'], name='fk_attachments_message_id_messages', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['folder_id', 'conversation_id'], ['folders.id', 'folders.conversation_id'], name='fk_attachments_folder_id_folders'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_attachments')),
    sa.UniqueConstraint('object_key', name=op.f('uq_attachments_object_key'))
    )
    op.create_index('ix_attachments_message_id', 'attachments', ['message_id'])
    op.create_index('ix_attachments_conversation_id', 'attachments', ['conversation_id'])
    op.create_index('ix_attachments_folder_id', 'attachments', ['folder_id'], postgresql_where=sa.text('folder_id IS NOT NULL'))


def downgrade():
    op.drop_index('ix_attachments_folder_id', table_name='attachments', postgresql_where=sa.text('folder_id IS NOT NULL'))
    op.drop_index('ix_attachments_conversation_id', table_name='attachments')
    op.drop_index('ix_attachments_message_id', table_name='attachments')
    op.drop_table('attachments')
    op.drop_index('uq_folders_conversation_id_name_lower', table_name='folders')
    op.drop_table('folders')
    op.drop_constraint('uq_messages_id_conversation_id', 'messages', type_='unique')

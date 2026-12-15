import uuid

from sqlalchemy.dialects.postgresql import JSONB

from app.extensions import db

MAX_GROUP_MEMBERS = 15
MAX_INVITED_MEMBERS = MAX_GROUP_MEMBERS - 1


class Conversation(db.Model):
    __tablename__ = "conversations"
    __table_args__ = (db.CheckConstraint("type IN ('direct', 'group')", name="type"),)

    id = db.Column(db.Uuid, primary_key=True, default=uuid.uuid4)
    type = db.Column(db.String(10), nullable=False)
    title = db.Column(db.String(100), nullable=True)
    direct_key = db.Column(db.String(80), unique=True, nullable=True)
    created_by = db.Column(db.Uuid, nullable=False)  # Keycloak sub, no FK
    last_seq = db.Column(db.BigInteger, default=0, server_default="0", nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), onupdate=db.func.now(), nullable=False,)
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)

    members = db.relationship("ConversationMember", back_populates="conversation", cascade="all, delete-orphan", passive_deletes=True,)


class ConversationMember(db.Model):
    __tablename__ = "conversation_members"
    __table_args__ = (
        db.CheckConstraint("role IN ('member', 'admin')", name="role"),
        db.Index("ix_conversation_members_user_id", "user_id"),
    )

    conversation_id = db.Column(db.Uuid,db.ForeignKey("conversations.id", ondelete="CASCADE"),primary_key=True,)
    user_id = db.Column(db.Uuid, primary_key=True)  # Keycloak sub, no FK
    role = db.Column(db.String(10), default="member", server_default="member", nullable=False)
    joined_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), nullable=False)
    left_at = db.Column(db.DateTime(timezone=True), nullable=True)
    muted_until = db.Column(db.DateTime(timezone=True), nullable=True)
    last_read_seq = db.Column(db.BigInteger, default=0, server_default="0", nullable=False)

    conversation = db.relationship("Conversation", back_populates="members")


class Message(db.Model):
    __tablename__ = "messages"
    __table_args__ = (
        db.UniqueConstraint("conversation_id", "seq", name="uq_messages_conversation_id_seq"),
        db.UniqueConstraint("sender_id", "client_msg_id", name="uq_messages_sender_id_client_msg_id"),
        # Target of the composite FK from attachments, so an attachment can never point at a message
        # of another conversation.
        db.UniqueConstraint("id", "conversation_id", name="uq_messages_id_conversation_id"),
        db.CheckConstraint("kind IN ('text', 'image', 'file', 'system')", name="kind"),
        db.CheckConstraint("char_length(body) <= 4000", name="body_length"),
    )

    id = db.Column(db.Uuid, primary_key=True, default=uuid.uuid4)
    conversation_id = db.Column(db.Uuid, db.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False,)
    seq = db.Column(db.BigInteger, nullable=False)
    sender_id = db.Column(db.Uuid, nullable=False)  # Keycloak sub, no FK
    client_msg_id = db.Column(db.Uuid, nullable=False)
    kind = db.Column(db.String(10), default="text", server_default="text", nullable=False)
    body = db.Column(db.Text, nullable=True)
    reply_to_id = db.Column(db.Uuid, db.ForeignKey("messages.id"), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), nullable=False)
    edited_at = db.Column(db.DateTime(timezone=True), nullable=True)
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)

    # Loaded together with the messages (one extra query per batch), because every response that
    # shows a message also shows its files.
    attachments = db.relationship(
        "Attachment",
        back_populates="message",
        order_by="(Attachment.position, Attachment.id)",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
    )


class Folder(db.Model):
    """A flat label inside one conversation that members use to organize its files."""

    __tablename__ = "folders"
    __table_args__ = (
        # Target of the composite FK from attachments (a file can only be filed in a folder of its own conversation).
        db.UniqueConstraint("id", "conversation_id", name="uq_folders_id_conversation_id"),
        # Names are unique per conversation, ignoring case.
        db.Index(
            "uq_folders_conversation_id_name_lower",
            "conversation_id",
            db.text("lower(name)"),
            unique=True,
        ),
    )

    id = db.Column(db.Uuid, primary_key=True, default=uuid.uuid4)
    conversation_id = db.Column(db.Uuid, db.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False)
    name = db.Column(db.String(100), nullable=False)
    created_by = db.Column(db.Uuid, nullable=False)  # Keycloak sub, no FK
    created_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), nullable=False)


class Attachment(db.Model):
    """File metadata. The bytes live in object storage under object_key."""

    __tablename__ = "attachments"
    __table_args__ = (
        db.ForeignKeyConstraint(
            ["message_id", "conversation_id"],
            ["messages.id", "messages.conversation_id"],
            name="fk_attachments_message_id_messages",
            ondelete="CASCADE",
        ),
        # No ON DELETE action: a folder that still holds files cannot be deleted (the database enforces
        # it, also against a concurrent upload). Not enforced while folder_id is NULL.
        db.ForeignKeyConstraint(
            ["folder_id", "conversation_id"],
            ["folders.id", "folders.conversation_id"],
            name="fk_attachments_folder_id_folders",
        ),
        db.CheckConstraint("size_bytes > 0", name="size"),
        db.CheckConstraint("position >= 0", name="position"),
        db.CheckConstraint("width IS NULL OR width > 0", name="width"),
        db.CheckConstraint("height IS NULL OR height > 0", name="height"),
        db.Index("ix_attachments_message_id", "message_id"),
        db.Index("ix_attachments_conversation_id", "conversation_id"),
        db.Index("ix_attachments_folder_id", "folder_id", postgresql_where=db.text("folder_id IS NOT NULL")),
    )

    id = db.Column(db.Uuid, primary_key=True, default=uuid.uuid4)
    message_id = db.Column(db.Uuid, nullable=False)
    conversation_id = db.Column(db.Uuid, nullable=False)  # copy of messages.conversation_id (quota, listing, FK checks)
    folder_id = db.Column(db.Uuid, nullable=True)  # an optional label; the owner is messages.sender_id
    position = db.Column(db.SmallInteger, nullable=False)  # order within the message (rows of one transaction share created_at)
    object_key = db.Column(db.String(255), nullable=False, unique=True)
    file_name = db.Column(db.String(255), nullable=False)
    content_type = db.Column(db.String(100), nullable=False)
    size_bytes = db.Column(db.BigInteger, nullable=False)
    width = db.Column(db.Integer, nullable=True)
    height = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), nullable=False)

    message = db.relationship("Message", back_populates="attachments")

    @property
    def owner_id(self):
        """The uploader is the sender of the message the file was sent with."""
        return self.message.sender_id


class DeletedUser(db.Model):
    """Accounts that are permanently gone, from user.deleted. (left_at only means gone from one conversation.)"""

    __tablename__ = "deleted_users"

    user_id = db.Column(db.Uuid, primary_key=True)  # Keycloak sub, no FK
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=False)


class OutboxEvent(db.Model):  # same shape in both services
    __tablename__ = "outbox_events"
    __table_args__ = (
        # Partial index for the relay: only rows that still have to be published.
        db.Index("ix_outbox_unpublished", "id", postgresql_where=db.text("published_at IS NULL")),
    )

    id = db.Column(db.BigInteger, primary_key=True, autoincrement=True)
    event_id = db.Column(db.Uuid, nullable=False, unique=True, default=uuid.uuid4)
    aggregate_id = db.Column(db.Uuid, nullable=False)
    event_type = db.Column(db.String(50), nullable=False)
    payload = db.Column(JSONB, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now(), nullable=False)
    published_at = db.Column(db.DateTime(timezone=True), nullable=True)

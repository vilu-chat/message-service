import uuid
from datetime import datetime

from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models import Attachment


def get(conversation_id: uuid.UUID, attachment_id: uuid.UUID) -> Attachment | None:
    """Scoped to the conversation, so a file of another conversation looks like it does not exist."""
    return db.session.scalar(
        select(Attachment)
        .options(joinedload(Attachment.message))
        .where(Attachment.id == attachment_id, Attachment.conversation_id == conversation_id)
    )


def total_size(conversation_id: uuid.UUID) -> int:
    """Bytes of every file stored for the conversation (for its quota)."""
    return db.session.scalar(
        select(func.coalesce(func.sum(Attachment.size_bytes), 0)).where(Attachment.conversation_id == conversation_id)
    )


def keys_in_use(object_keys: list[str]) -> set[str]:
    if not object_keys:
        return set()
    return set(db.session.scalars(select(Attachment.object_key).where(Attachment.object_key.in_(object_keys))))


def count_in_folder(conversation_id: uuid.UUID, folder_id: uuid.UUID) -> int:
    return db.session.scalar(
        select(func.count())
        .select_from(Attachment)
        .where(Attachment.conversation_id == conversation_id, Attachment.folder_id == folder_id)
    )


def list_in_folder(
    conversation_id: uuid.UUID,
    folder_id: uuid.UUID,
    limit: int,
    after: tuple[datetime, uuid.UUID] | None = None,
) -> list[Attachment]:
    """The folder's files, newest first, by (created_at, id) descending.

    `after` is the (created_at, id) of the last item of the previous page (keyset pagination).
    """
    query = (
        select(Attachment)
        .options(joinedload(Attachment.message))
        .where(Attachment.conversation_id == conversation_id, Attachment.folder_id == folder_id)
    )
    if after is not None:
        query = query.where(tuple_(Attachment.created_at, Attachment.id) < tuple_(*after))
    return list(db.session.scalars(query.order_by(Attachment.created_at.desc(), Attachment.id.desc()).limit(limit)))

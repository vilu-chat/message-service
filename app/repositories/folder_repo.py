import uuid

from sqlalchemy import and_, func, select

from app.extensions import db
from app.models import Attachment, Folder


def add(folder: Folder) -> Folder:
    db.session.add(folder)
    db.session.flush()
    return folder


def get(conversation_id: uuid.UUID, folder_id: uuid.UUID) -> Folder | None:
    """Scoped to the conversation, so a folder of another conversation looks like it does not exist."""
    return db.session.scalar(
        select(Folder).where(Folder.id == folder_id, Folder.conversation_id == conversation_id)
    )


def count(conversation_id: uuid.UUID) -> int:
    return db.session.scalar(select(func.count()).select_from(Folder).where(Folder.conversation_id == conversation_id))


def list_with_counts(conversation_id: uuid.UUID) -> list[tuple[Folder, int]]:
    """Every folder of the conversation with its number of files, ordered by name."""
    return list(
        db.session.execute(
            select(Folder, func.count(Attachment.id))
            .outerjoin(
                Attachment,
                and_(Attachment.folder_id == Folder.id, Attachment.conversation_id == Folder.conversation_id),
            )
            .where(Folder.conversation_id == conversation_id)
            .group_by(Folder.id)
            .order_by(func.lower(Folder.name), Folder.id)
        ).all()
    )


def delete(folder: Folder) -> None:
    db.session.delete(folder)
    db.session.flush()

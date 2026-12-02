import uuid

from flask import current_app
from sqlalchemy.exc import IntegrityError

from app.errors import ConflictError, InvalidRequestError, NotFoundError
from app.extensions import db
from app.models import ConversationMember, Folder
from app.pagination import decode_cursor, encode_cursor
from app.repositories import attachment_repo, folder_repo


def _dict(folder: Folder, attachment_count: int) -> dict:
    return {
        "id": folder.id,
        "conversation_id": folder.conversation_id,
        "name": folder.name,
        "created_by": folder.created_by,
        "created_at": folder.created_at,
        "attachment_count": attachment_count,
    }


def _get(conversation_id: uuid.UUID, folder_id: uuid.UUID) -> Folder:
    folder = folder_repo.get(conversation_id, folder_id)
    if folder is None:
        raise NotFoundError("Folder not found")
    return folder


def create(membership: ConversationMember, name: str) -> dict:
    conversation_id = membership.conversation_id
    limit = current_app.config["FOLDERS_PER_CONVERSATION"]
    if folder_repo.count(conversation_id) >= limit:
        raise InvalidRequestError(f"A conversation can have at most {limit} folders.")
    try:
        folder = folder_repo.add(Folder(conversation_id=conversation_id, name=name, created_by=membership.user_id))
        db.session.commit()
    except IntegrityError:  # UNIQUE (conversation_id, lower(name))
        db.session.rollback()
        raise ConflictError("A folder with this name already exists.") from None
    return _dict(folder, 0)


def list_all(conversation_id: uuid.UUID) -> dict:
    return {"items": [_dict(folder, count) for folder, count in folder_repo.list_with_counts(conversation_id)]}


def rename(membership: ConversationMember, folder_id: uuid.UUID, name: str) -> dict:
    conversation_id = membership.conversation_id
    folder = _get(conversation_id, folder_id)
    folder.name = name
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise ConflictError("A folder with this name already exists.") from None
    return _dict(folder, attachment_repo.count_in_folder(conversation_id, folder.id))


def delete(membership: ConversationMember, folder_id: uuid.UUID) -> None:
    """Hard delete. Only an empty folder can go; the FK from attachments also guards against a race."""
    conversation_id = membership.conversation_id
    folder = _get(conversation_id, folder_id)
    if attachment_repo.count_in_folder(conversation_id, folder.id):
        raise ConflictError("The folder is not empty. Remove its files first.")
    try:
        folder_repo.delete(folder)
        db.session.commit()
    except IntegrityError:  # a file was added between the check and the delete
        db.session.rollback()
        raise ConflictError("The folder is not empty. Remove its files first.") from None


def list_files(membership: ConversationMember, folder_id: uuid.UUID, limit: int, cursor: str | None) -> dict:
    conversation_id = membership.conversation_id
    _get(conversation_id, folder_id)
    after = decode_cursor(cursor) if cursor else None
    rows = attachment_repo.list_in_folder(conversation_id, folder_id, limit + 1, after)
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {
        "items": rows,
        "next_cursor": encode_cursor(rows[-1].created_at, rows[-1].id) if has_more else None,
    }

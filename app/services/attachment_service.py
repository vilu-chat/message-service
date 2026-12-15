import logging
import uuid
from datetime import datetime, timezone

from flask import current_app
from sqlalchemy.exc import IntegrityError

from app.attachment_types import message_kind
from app.errors import (
    ConflictError,
    ForbiddenError,
    InvalidRequestError,
    NotFoundError,
    PayloadTooLargeError,
    StorageUnavailableError,
)
from app.extensions import db
from app.models import Attachment, ConversationMember, Message, OutboxEvent
from app.repositories import attachment_repo, folder_repo, member_repo, outbox_repo
from app.schemas import AttachmentDeletedDataSchema
from app.services import deleted_user_service
from app.storage import get_storage
from app.storage.s3 import StorageError

logger = logging.getLogger(__name__)


def key_prefix(conversation_id: uuid.UUID, user_id: uuid.UUID) -> str:
    """Every key issued to a user for a conversation starts with this, so keys cannot be borrowed."""
    return f"attachments/{conversation_id}/{user_id}/"


def _check_size(size_bytes: int, file_name: str) -> None:
    limit = current_app.config["ATTACHMENT_MAX_BYTES"]
    if size_bytes > limit:
        raise PayloadTooLargeError(f"{file_name} is larger than the limit of {limit} bytes.")


def _check_quota(conversation_id: uuid.UUID, new_bytes: int) -> None:
    limit = current_app.config["CONVERSATION_QUOTA_BYTES"]
    if attachment_repo.total_size(conversation_id) + new_bytes > limit:
        raise PayloadTooLargeError("The file storage of this conversation is full.")


def request_upload(membership: ConversationMember, data: dict) -> dict:
    """A presigned PUT for one file. Nothing is stored yet: the file counts once it is sent in a message."""
    deleted_user_service.require_recipient(membership.conversation_id, membership.user_id)
    storage = get_storage()
    _check_size(data["size_bytes"], data["file_name"])
    _check_quota(membership.conversation_id, data["size_bytes"])

    key = f"{key_prefix(membership.conversation_id, membership.user_id)}{uuid.uuid4()}"
    return {
        "upload_url": storage.presigned_put(key, data["content_type"]),
        "object_key": key,
        "expires_in": storage.upload_ttl,
        "headers": {"Content-Type": data["content_type"]},
    }


def _same_type(stored: str, declared: str) -> bool:
    return stored.split(";")[0].strip().lower() == declared


def validate_for_message(membership: ConversationMember, items: list[dict]) -> None:
    """Check the files a client wants to attach. Call it BEFORE the send transaction: it talks to storage.

    The client chooses object_key, so nothing about it is trusted: it must be a key this service issued
    to this user for this conversation, unused, and the stored object must match what was declared.
    """
    if not items:
        return
    storage = get_storage()
    conversation_id = membership.conversation_id
    prefix = key_prefix(conversation_id, membership.user_id)

    keys = [item["object_key"] for item in items]
    if len(set(keys)) != len(keys):
        raise InvalidRequestError("The same file was attached more than once.")
    for key in keys:
        if not key.startswith(prefix):
            raise InvalidRequestError("Invalid object_key.")
        try:
            uuid.UUID(key[len(prefix):])
        except ValueError:
            raise InvalidRequestError("Invalid object_key.") from None

    for item in items:
        _check_size(item["size_bytes"], item["file_name"])
    _check_quota(conversation_id, sum(item["size_bytes"] for item in items))

    if attachment_repo.keys_in_use(keys):
        raise ConflictError("A file was already attached to another message.")

    for item in items:
        try:
            stored = storage.head(item["object_key"])
        except StorageError:
            logger.warning("Storage check failed for %s", item["object_key"], exc_info=True)
            raise StorageUnavailableError("File storage is not reachable.") from None
        if stored is None:
            raise InvalidRequestError(f"{item['file_name']} was not uploaded.")
        if stored.size != item["size_bytes"]:
            raise InvalidRequestError(f"{item['file_name']} does not have the declared size.")
        if not _same_type(stored.content_type, item["content_type"]):
            raise InvalidRequestError(f"{item['file_name']} does not have the declared content type.")


def add_to_message(message: Message, items: list[dict]) -> None:
    """Insert the attachment rows for a message that was just added (inside the send transaction)."""
    for position, item in enumerate(items):
        db.session.add(
            Attachment(
                message=message,
                position=position,
                conversation_id=message.conversation_id,
                object_key=item["object_key"],
                file_name=item["file_name"],
                content_type=item["content_type"],
                size_bytes=item["size_bytes"],
                width=item.get("width"),
                height=item.get("height"),
            )
        )
    db.session.flush()


def get(membership: ConversationMember, attachment_id: uuid.UUID) -> Attachment:
    attachment = attachment_repo.get(membership.conversation_id, attachment_id)
    if attachment is None:
        raise NotFoundError("Attachment not found")
    return attachment


def move(membership: ConversationMember, attachment_id: uuid.UUID, folder_id: uuid.UUID | None) -> Attachment:
    """Put a file into a folder of the same conversation, or take it out (folder_id None). Any member may."""
    attachment = get(membership, attachment_id)
    if folder_id is not None and folder_repo.get(membership.conversation_id, folder_id) is None:
        raise NotFoundError("Folder not found")
    attachment.folder_id = folder_id
    try:
        db.session.commit()
    except IntegrityError:  # the folder was deleted at the same moment
        db.session.rollback()
        raise NotFoundError("Folder not found") from None
    return attachment


def delete(membership: ConversationMember, attachment_id: uuid.UUID) -> None:
    """Delete one file: its owner (the sender of its message) or a group admin may.

    If it was the last file of a message without text, the message is soft-deleted too. The stored
    object is removed after the commit, best effort.
    """
    attachment = get(membership, attachment_id)
    message = attachment.message
    owner_id = message.sender_id
    if membership.user_id != owner_id and membership.role != "admin":
        raise ForbiddenError("Only the owner of a file or a group admin can delete it.")

    object_key = attachment.object_key
    attachment_id = attachment.id
    message.attachments.remove(attachment)  # delete-orphan removes the row

    remaining = [a.content_type for a in message.attachments]
    message_deleted = not remaining and not (message.body and message.body.strip())
    if message_deleted:
        message.deleted_at = datetime.now(timezone.utc)
    message.kind = message_kind(remaining)

    payload = AttachmentDeletedDataSchema().dump(
        {
            "attachment_id": attachment_id,
            "message_id": message.id,
            "conversation_id": message.conversation_id,
            "owner_id": owner_id,
            "deleted_by": membership.user_id,
            "message_deleted": message_deleted,
            "recipient_user_ids": [m.user_id for m in member_repo.list_active(message.conversation_id)],
        }
    )
    outbox_repo.add(
        OutboxEvent(aggregate_id=message.conversation_id, event_type="attachment.deleted", payload=payload)
    )
    db.session.commit()

    storage = get_storage(required=False)
    if storage is not None:
        storage.delete(object_key)

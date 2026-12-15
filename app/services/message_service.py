from sqlalchemy.exc import IntegrityError

from app.attachment_types import message_kind
from app.errors import ConflictError
from app.extensions import db
from app.models import ConversationMember, Message, OutboxEvent
from app.repositories import conversation_repo, member_repo, message_repo, outbox_repo
from app.schemas import MessageCreatedDataSchema
from app.services import attachment_service, deleted_user_service


def _already_sent(existing: Message, conversation_id) -> tuple[Message, bool]:
    # UNIQUE (sender_id, client_msg_id) spans all conversations, so a reused id is a client bug.
    if existing.conversation_id != conversation_id:
        raise ConflictError("client_msg_id was already used for a message in another conversation.")
    return existing, False


SENDER_NAME_MAX_LENGTH = 64


def sender_name_from(claims: dict) -> str | None:
    """The sender's name for message.created, from the validated token and never from the request.

    The `name` claim, else `preferred_username`, trimmed and cut to 64 characters; None when neither is a
    non-empty string. It is the name when the token was issued, so a rename shows up after the next refresh.
    """
    for claim in ("name", "preferred_username"):
        value = claims.get(claim)
        if isinstance(value, str) and value.strip():
            return value.strip()[:SENDER_NAME_MAX_LENGTH]
    return None


def send(membership: ConversationMember, data: dict, sender_name: str | None = None) -> tuple[Message, bool]:
    """Send a message with optional files. Returns (message, created); created is False for a retried client_msg_id.

    One transaction: bump last_seq, insert the message and its attachment rows, advance the sender's
    read position, insert the outbox row, commit. The files were uploaded earlier (presigned URL); they
    are checked against storage before the transaction starts, so the sequence lock is held briefly.
    """
    conversation_id = membership.conversation_id
    sender_id = membership.user_id
    client_msg_id = data["client_msg_id"]

    existing = message_repo.get_by_client_msg_id(sender_id, client_msg_id)
    if existing is not None:
        return _already_sent(existing, conversation_id)

    items = data.get("attachments", [])
    attachment_service.validate_for_message(membership, items)

    try:
        seq = conversation_repo.next_seq(conversation_id)
        # Checked while holding the conversation's row lock, which the user.deleted consumer also
        # takes, so no message slips in while a deletion is being applied.
        deleted_user_service.require_recipient(conversation_id, sender_id)
        message = message_repo.add(
            Message(
                conversation_id=conversation_id,
                seq=seq,
                sender_id=sender_id,
                client_msg_id=client_msg_id,
                kind=message_kind([item["content_type"] for item in items]),
                body=data.get("body"),
            )
        )
        attachment_service.add_to_message(message, items)
        # The sender has obviously seen everything up to their own message.
        member_repo.advance_read(conversation_id, sender_id, seq)
        recipient_ids = [m.user_id for m in member_repo.list_active(conversation_id)]
        conversation = membership.conversation
        payload = MessageCreatedDataSchema().dump(
            {
                "message": message,
                "recipient_user_ids": recipient_ids,
                "sender_name": sender_name,
                "conversation_type": conversation.type,
                "conversation_title": conversation.title,
            }
        )
        outbox_repo.add(
            OutboxEvent(aggregate_id=conversation_id, event_type="message.created", payload=payload)
        )
        db.session.commit()
    except IntegrityError:
        # A concurrent retry of the same client_msg_id won. Rolling back also undoes our seq bump.
        db.session.rollback()
        existing = message_repo.get_by_client_msg_id(sender_id, client_msg_id)
        if existing is None:
            if items:  # no concurrent retry won, so a file was attached to another message at the same moment
                raise ConflictError("A file was already attached to another message.") from None
            raise
        return _already_sent(existing, conversation_id)
    return message, True


def history(membership: ConversationMember, after_seq=None, before_seq=None, limit=50) -> dict:
    """A page of messages, oldest first within the page."""
    conversation_id = membership.conversation_id
    if after_seq is not None:
        rows = message_repo.after(conversation_id, after_seq, limit + 1)
        return {"items": rows[:limit], "has_more": len(rows) > limit}

    rows = message_repo.before(conversation_id, before_seq, limit + 1)
    return {"items": list(reversed(rows[:limit])), "has_more": len(rows) > limit}

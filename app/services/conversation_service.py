import uuid

from sqlalchemy.exc import IntegrityError

from app.errors import InvalidRequestError, NotFoundError, UserDeletedError
from app.extensions import db
from app.models import Conversation, ConversationMember, OutboxEvent
from app.pagination import decode_cursor, encode_cursor
from app.repositories import conversation_repo, deleted_user_repo, member_repo, message_repo, outbox_repo
from app.schemas import ConversationCreatedDataSchema
from app.services import deleted_user_service


def direct_key(user_a: uuid.UUID, user_b: uuid.UUID) -> str:
    """The two user IDs sorted and joined, so a pair never gets two direct conversations."""
    return ":".join(sorted((str(user_a), str(user_b))))


def _add_created_event(conversation: Conversation, member_user_ids: list[uuid.UUID]) -> None:
    payload = ConversationCreatedDataSchema().dump(
        {
            "conversation_id": conversation.id,
            "type": conversation.type,
            "title": conversation.title,
            "created_by": conversation.created_by,
            "member_user_ids": member_user_ids,
            "recipient_user_ids": member_user_ids,
        }
    )
    outbox_repo.add(
        OutboxEvent(aggregate_id=conversation.id, event_type="conversation.created", payload=payload)
    )


def _details(conversation: Conversation, user_id: uuid.UUID) -> dict:
    """The conversation as seen by user_id."""
    recipient_id = deleted_user_service.recipient_id(conversation, user_id)
    return {
        "id": conversation.id,
        "type": conversation.type,
        "title": conversation.title,
        "created_by": conversation.created_by,
        "last_seq": conversation.last_seq,
        "created_at": conversation.created_at,
        "updated_at": conversation.updated_at,
        "members": member_repo.list_active(conversation.id),
        "recipient_id": recipient_id,
        "recipient_deleted": bool(recipient_id and deleted_user_repo.which_deleted([recipient_id])),
    }


def get_or_create_direct(user_id: uuid.UUID, other_user_id: uuid.UUID) -> tuple[dict, bool]:
    """Returns (conversation details, created). Does not check that other_user_id exists.

    An existing conversation is returned even when the other account is deleted; a new one is not created.
    """
    if user_id == other_user_id:
        raise InvalidRequestError("You cannot start a direct conversation with yourself.")

    key = direct_key(user_id, other_user_id)
    conversation = conversation_repo.get_by_direct_key(key)
    if conversation is not None:
        return _details(conversation, user_id), False
    if deleted_user_service.lock_and_find_deleted([other_user_id]):
        raise NotFoundError("User not found.")

    try:
        conversation = conversation_repo.add(
            Conversation(type="direct", direct_key=key, created_by=user_id)
        )
        member_repo.add_all(
            [
                ConversationMember(conversation_id=conversation.id, user_id=user_id),
                ConversationMember(conversation_id=conversation.id, user_id=other_user_id),
            ]
        )
        _add_created_event(conversation, [user_id, other_user_id])
        db.session.commit()
    except IntegrityError:
        # The other participant created it at the same moment (UNIQUE direct_key).
        db.session.rollback()
        conversation = conversation_repo.get_by_direct_key(key)
        if conversation is None:
            raise
        return _details(conversation, user_id), False
    return _details(conversation, user_id), True


def create_group(user_id: uuid.UUID, title: str, member_ids: list[uuid.UUID]) -> dict:
    others = list(dict.fromkeys(m for m in member_ids if m != user_id))
    if deleted_user_service.lock_and_find_deleted(others):
        raise UserDeletedError()
    conversation = conversation_repo.add(Conversation(type="group", title=title, created_by=user_id))
    member_repo.add_all(
        [ConversationMember(conversation_id=conversation.id, user_id=user_id, role="admin")]
        + [ConversationMember(conversation_id=conversation.id, user_id=m) for m in others]
    )
    _add_created_event(conversation, [user_id, *others])
    db.session.commit()
    return _details(conversation, user_id)


def get_details(conversation_id: uuid.UUID, user_id: uuid.UUID) -> dict:
    return _details(conversation_repo.get(conversation_id), user_id)


def list_mine(user_id: uuid.UUID, limit: int, cursor: str | None = None) -> dict:
    after = decode_cursor(cursor) if cursor else None
    rows = conversation_repo.list_for_user(user_id, limit + 1, after)
    has_more = len(rows) > limit
    rows = rows[:limit]

    last_messages = message_repo.get_many(
        [(conversation.id, conversation.last_seq) for conversation, _ in rows if conversation.last_seq > 0]
    )
    by_key = {(m.conversation_id, m.seq): m for m in last_messages}
    previews = member_repo.preview_for([conversation.id for conversation, _ in rows], user_id)
    recipients = {
        conversation.id: deleted_user_service.recipient_id(conversation, user_id) for conversation, _ in rows
    }
    deleted = deleted_user_repo.which_deleted([r for r in recipients.values() if r])
    items = [
        {
            "id": conversation.id,
            "type": conversation.type,
            "title": conversation.title,
            "last_seq": conversation.last_seq,
            "unread_count": max(conversation.last_seq - member.last_read_seq, 0),
            "last_message": by_key.get((conversation.id, conversation.last_seq)),
            "updated_at": conversation.updated_at,
            "last_read_seq": member.last_read_seq,
            "member_count": previews.get(conversation.id, (1, []))[0],
            "member_preview_ids": previews.get(conversation.id, (1, []))[1],
            "recipient_id": recipients[conversation.id],
            "recipient_deleted": recipients[conversation.id] in deleted,
        }
        for conversation, member in rows
    ]
    last = rows[-1][0] if has_more else None
    return {
        "items": items,
        "next_cursor": encode_cursor(last.updated_at, last.id) if last else None,
    }

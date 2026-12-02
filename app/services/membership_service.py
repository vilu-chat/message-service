import uuid
from datetime import datetime, timezone

from app.errors import ConflictError, ForbiddenError, InvalidRequestError, NotFoundError
from app.extensions import db
from app.models import Conversation, ConversationMember, OutboxEvent
from app.repositories import conversation_repo, member_repo, outbox_repo
from app.schemas import MemberRemovedDataSchema, MemberRoleChangedDataSchema


def mark_read(membership: ConversationMember, seq: int) -> int:
    """Move the caller's read position forward; an older seq leaves it unchanged."""
    conversation = conversation_repo.get(membership.conversation_id)
    if seq > conversation.last_seq:
        raise InvalidRequestError("seq is beyond the last message of the conversation.")
    last_read_seq = member_repo.advance_read(membership.conversation_id, membership.user_id, seq)
    db.session.commit()
    return last_read_seq


def _find_active(members: list[ConversationMember], user_id: uuid.UUID) -> ConversationMember:
    member = next((m for m in members if m.user_id == user_id), None)
    if member is None:
        raise NotFoundError("Member not found.")
    return member


def _require_group(conversation: Conversation) -> None:
    if conversation.type != "group":
        raise InvalidRequestError("Only group conversations have admins and can be left.")


def _add_event(conversation_id: uuid.UUID, event_type: str, payload: dict) -> None:
    outbox_repo.add(OutboxEvent(aggregate_id=conversation_id, event_type=event_type, payload=payload))


def promote_to_admin(membership: ConversationMember, user_id: uuid.UUID) -> ConversationMember:
    conversation = conversation_repo.get(membership.conversation_id)
    _require_group(conversation)
    members = member_repo.lock_active(conversation.id)
    if _find_active(members, membership.user_id).role != "admin":
        raise ForbiddenError("Only a group admin can promote members.")

    promoted = _find_active(members, user_id)
    if promoted.role != "admin":
        promoted.role = "admin"
        _add_event(
            conversation.id,
            "conversation.member_role_changed",
            MemberRoleChangedDataSchema().dump(
                {
                    "conversation_id": conversation.id,
                    "user_id": user_id,
                    "role": "admin",
                    "changed_by": membership.user_id,
                    "recipient_user_ids": [m.user_id for m in members],
                }
            ),
        )
    db.session.commit()
    return promoted


def remove_member(membership: ConversationMember, user_id: uuid.UUID) -> None:
    if user_id == membership.user_id:
        _leave(membership)
    else:
        _kick(membership, user_id)


def _add_member_removed_event(
    conversation_id: uuid.UUID,
    user_id: uuid.UUID,
    removed_by: uuid.UUID,
    members_before_removal: list[ConversationMember],
    conversation_deleted: bool,
) -> None:
    _add_event(
        conversation_id,
        "conversation.member_removed",
        MemberRemovedDataSchema().dump(
            {
                "conversation_id": conversation_id,
                "user_id": user_id,
                "removed_by": removed_by,
                "conversation_deleted": conversation_deleted,
                "recipient_user_ids": [m.user_id for m in members_before_removal],
            }
        ),
    )


def _kick(membership: ConversationMember, user_id: uuid.UUID) -> None:
    conversation = conversation_repo.get(membership.conversation_id)
    _require_group(conversation)
    members = member_repo.lock_active(conversation.id)
    if _find_active(members, membership.user_id).role != "admin":
        raise ForbiddenError("Only a group admin can remove members.")
    kicked = _find_active(members, user_id)
    if kicked.role == "admin":
        raise ForbiddenError("Admins cannot be removed.")

    kicked.left_at = datetime.now(timezone.utc)
    _add_member_removed_event(conversation.id, kicked.user_id, membership.user_id, members, conversation_deleted=False)
    db.session.commit()


def _leave(membership: ConversationMember) -> None:
    conversation = conversation_repo.get(membership.conversation_id)
    _require_group(conversation)
    members = member_repo.lock_active(conversation.id)
    leaver = _find_active(members, membership.user_id)
    remaining = [m for m in members if m is not leaver]
    if leaver.role == "admin" and remaining and not any(m.role == "admin" for m in remaining):
        raise ConflictError("Promote another member to admin before you leave the group.")

    now = datetime.now(timezone.utc)
    leaver.left_at = now
    if not remaining:
        conversation.deleted_at = now
    _add_member_removed_event(
        conversation.id, leaver.user_id, leaver.user_id, members, conversation_deleted=not remaining
    )
    db.session.commit()

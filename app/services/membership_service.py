import uuid
from datetime import datetime, timezone

from app.errors import ConflictError, ForbiddenError, InvalidRequestError, NotFoundError, UserDeletedError
from app.extensions import db
from app.models import MAX_GROUP_MEMBERS, Conversation, ConversationMember, OutboxEvent
from app.repositories import conversation_repo, deleted_user_repo, member_repo, outbox_repo
from app.schemas import MemberAddedDataSchema, MemberRemovedDataSchema, MemberRoleChangedDataSchema
from app.services import deleted_user_service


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
        raise InvalidRequestError("Only group conversations support this.")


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
        _make_admin(conversation.id, promoted, membership.user_id, members)
    db.session.commit()
    return promoted


def _make_admin(
    conversation_id: uuid.UUID, member: ConversationMember, changed_by: uuid.UUID, members: list[ConversationMember]
) -> None:
    member.role = "admin"
    _add_event(
        conversation_id,
        "conversation.member_role_changed",
        MemberRoleChangedDataSchema().dump(
            {
                "conversation_id": conversation_id,
                "user_id": member.user_id,
                "role": "admin",
                "changed_by": changed_by,
                "recipient_user_ids": [m.user_id for m in members],
            }
        ),
    )


def add_members(membership: ConversationMember, user_ids: list[uuid.UUID]) -> list[ConversationMember]:
    if deleted_user_service.lock_and_find_deleted(user_ids):
        raise UserDeletedError()
    # Locked before the member rows, the same order as sending a message, to avoid deadlocks.
    conversation = conversation_repo.lock(membership.conversation_id)
    _require_group(conversation)
    members = member_repo.lock_active(conversation.id)
    if all(m.user_id != membership.user_id for m in members):
        raise NotFoundError("Conversation not found")

    active_ids = {m.user_id for m in members}
    new_ids = [user_id for user_id in dict.fromkeys(user_ids) if user_id not in active_ids]
    if not new_ids:
        db.session.commit()
        return []
    if len(members) + len(new_ids) > MAX_GROUP_MEMBERS:
        raise ConflictError(f"A group can have at most {MAX_GROUP_MEMBERS} members.")

    added = _activate(conversation, new_ids)
    _add_event(
        conversation.id,
        "conversation.member_added",
        MemberAddedDataSchema().dump(
            {
                "conversation_id": conversation.id,
                "user_ids": new_ids,
                "added_by": membership.user_id,
                "recipient_user_ids": [*(m.user_id for m in members), *new_ids],
            }
        ),
    )
    db.session.commit()
    return added


def _activate(conversation: Conversation, user_ids: list[uuid.UUID]) -> list[ConversationMember]:
    former = {m.user_id: m for m in member_repo.get_including_left(conversation.id, user_ids)}
    joined_at = datetime.now(timezone.utc)
    activated = []
    for user_id in user_ids:
        member = former.get(user_id) or ConversationMember(conversation_id=conversation.id, user_id=user_id)
        member.role = "member"
        member.joined_at = joined_at
        member.left_at = None
        member.last_read_seq = conversation.last_seq
        activated.append(member)
    member_repo.add_all(activated)
    return activated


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


def remove_deleted_user(user_id: uuid.UUID, deleted_at: datetime) -> None:
    """Apply user.deleted: record the account as gone and end all its memberships. Safe to repeat.

    Unlike leaving, this cannot be refused: a group's only admin is replaced by the longest-standing
    other member, and a group with nobody left is soft-deleted. Messages, files and folders stay.
    """
    deleted_user_repo.lock_user(user_id)
    deleted_user_repo.add_if_missing(user_id, deleted_at)
    now = datetime.now(timezone.utc)
    for conversation_id in member_repo.active_conversation_ids(user_id):
        # The conversation before its member rows, the same order as sending a message.
        conversation = conversation_repo.lock(conversation_id)
        members = member_repo.lock_active(conversation.id)
        leaver = next((m for m in members if m.user_id == user_id), None)
        if leaver is None:  # left or was removed since the list was read
            continue
        others = [m for m in members if m is not leaver]
        group_emptied = conversation.type == "group" and not others
        if conversation.type == "group" and leaver.role == "admin" and others:
            if not any(m.role == "admin" for m in others):
                successor = min(others, key=lambda m: (m.joined_at, m.user_id))
                _make_admin(conversation.id, successor, user_id, members)
        leaver.left_at = now
        if group_emptied:
            conversation.deleted_at = now
        _add_member_removed_event(conversation.id, user_id, user_id, members, conversation_deleted=group_emptied)
    db.session.commit()

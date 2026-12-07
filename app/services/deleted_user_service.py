"""What other services must check about deleted accounts (recorded by the user.deleted consumer)."""
import uuid

from app.errors import RecipientDeletedError
from app.models import Conversation
from app.repositories import conversation_repo, deleted_user_repo


def recipient_id(conversation: Conversation, user_id: uuid.UUID) -> uuid.UUID | None:
    """The other participant of a direct conversation, None for a group.

    Read from direct_key, because a deleted user is no longer among the active members.
    """
    if conversation.type != "direct":
        return None
    return next(other for other in map(uuid.UUID, conversation.direct_key.split(":")) if other != user_id)


def require_recipient(conversation_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Refuse to add anything to a direct conversation whose other participant is deleted."""
    other = recipient_id(conversation_repo.get(conversation_id), user_id)
    if other is not None and deleted_user_repo.which_deleted([other]):
        raise RecipientDeletedError()


def lock_and_find_deleted(user_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Call before adding users to a conversation, and before taking any conversation lock.

    The users stay locked until the transaction ends, so none of them can be deleted in between.
    """
    ordered = sorted(set(user_ids))  # one order for everyone, so two requests cannot deadlock
    for user_id in ordered:
        deleted_user_repo.lock_user(user_id)
    return deleted_user_repo.which_deleted(ordered)

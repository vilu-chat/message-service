import uuid
from datetime import datetime

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app.extensions import db
from app.models import DeletedUser


def lock_user(user_id: uuid.UUID) -> None:
    """Hold a lock on this user ID until the transaction ends; it needs no row to exist.

    Whatever records a deletion, or adds a user to conversations, takes it first and before any
    conversation lock, so a user cannot be added while their deletion is being applied.
    """
    db.session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:id, 0))"), {"id": str(user_id)})


def add_if_missing(user_id: uuid.UUID, deleted_at: datetime) -> None:
    db.session.execute(
        insert(DeletedUser).values(user_id=user_id, deleted_at=deleted_at).on_conflict_do_nothing()
    )


def which_deleted(user_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Those of the given users whose account is recorded as deleted."""
    if not user_ids:
        return set()
    return set(db.session.scalars(select(DeletedUser.user_id).where(DeletedUser.user_id.in_(user_ids))))

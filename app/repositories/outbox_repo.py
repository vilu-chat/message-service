from sqlalchemy import select

from app.extensions import db
from app.models import OutboxEvent


def add(event: OutboxEvent) -> OutboxEvent:
    db.session.add(event)
    db.session.flush()
    return event


def next_unpublished(event_types: list[str]) -> OutboxEvent | None:
    """The oldest unpublished row of one of these types."""
    return db.session.scalar(
        select(OutboxEvent)
        .where(OutboxEvent.published_at.is_(None), OutboxEvent.event_type.in_(event_types))
        .order_by(OutboxEvent.id)
        .limit(1)
    )

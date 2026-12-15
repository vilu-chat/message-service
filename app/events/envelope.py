"""Building the messages this service publishes and reading the ones it consumes (docs/events.md)."""
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from marshmallow import ValidationError

from app.models import OutboxEvent
from app.schemas import EventEnvelopeSchema, UserDeletedDataSchema

USER_DELETED = "user.deleted"


def build(event: OutboxEvent, version: int) -> dict:
    """The message published for an outbox row."""
    return EventEnvelopeSchema().dump(
        {
            "id": event.event_id,
            "type": event.event_type,
            "version": version,
            "occurred_at": event.created_at.astimezone(timezone.utc),
            "data": event.payload,
        }
    )


class InvalidEvent(Exception):
    """The message can never be processed: malformed, or a type or version this service does not know."""


@dataclass(frozen=True)
class UserDeleted:
    id: uuid.UUID
    user_id: uuid.UUID
    deleted_at: datetime


def parse_user_deleted(body: bytes) -> UserDeleted:
    try:
        envelope = EventEnvelopeSchema().load(json.loads(body))
        if (envelope["type"], envelope["version"]) != (USER_DELETED, 1):
            raise InvalidEvent(f"unknown event {envelope['type']!r} version {envelope['version']}")
        data = UserDeletedDataSchema().load(envelope["data"])
    except (ValueError, RecursionError) as error:  # not JSON, or not UTF-8
        raise InvalidEvent(f"not a JSON document: {error}") from error
    except ValidationError as error:
        raise InvalidEvent(f"invalid fields: {error.messages}") from error
    return UserDeleted(id=envelope["id"], user_id=data["user_id"], deleted_at=data["deleted_at"])

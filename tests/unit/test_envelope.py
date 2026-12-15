import json
import uuid
from datetime import datetime, timezone

import pytest

from app.events import envelope

USER_ID = "0b1f6a4e-5c1d-4e8a-9a57-3f2d8c1a0001"


def message(**changes):
    event = {
        "id": "6f1c2b0e-3a4d-4f5e-8b7a-9c0d1e2f3a4b",
        "type": "user.deleted",
        "version": 1,
        "occurred_at": "2026-12-03T11:52:00+00:00",
        "data": {"user_id": USER_ID, "deleted_at": "2026-12-03T11:52:00Z"},
    }
    event.update(changes)
    return {k: v for k, v in event.items() if v is not ...}


def test_reads_a_user_deleted_event_and_ignores_unknown_fields():
    parsed = envelope.parse_user_deleted(json.dumps(message(extra="x")).encode())
    assert parsed.user_id == uuid.UUID(USER_ID)
    assert parsed.deleted_at == datetime(2026, 12, 3, 11, 52, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"\xff\xfe",
        b"[]",
        b"null",
        b"[" * 100_000,
        json.dumps(message(id=...)).encode(),
        json.dumps(message(id="nope")).encode(),
        json.dumps(message(version=2)).encode(),
        json.dumps(message(version="1")).encode(),
        json.dumps(message(type="user.updated")).encode(),
        json.dumps(message(data=...)).encode(),
        json.dumps(message(data={"user_id": USER_ID})).encode(),
        json.dumps(message(data={"user_id": "nope", "deleted_at": "2026-12-03T11:52:00Z"})).encode(),
        json.dumps(message(data={"user_id": USER_ID, "deleted_at": "2026-12-03T11:52:00"})).encode(),  # no zone
    ],
    ids=lambda body: body[:60].decode(errors="replace"),
)
def test_rejects_what_can_never_be_processed(body):
    with pytest.raises(envelope.InvalidEvent):
        envelope.parse_user_deleted(body)


def test_build_follows_the_contract():
    from datetime import timedelta

    from app.models import OutboxEvent

    event_id = uuid.uuid4()
    data = {"recipient_user_ids": [USER_ID], "conversation_type": "direct", "conversation_title": None}
    # The database returns timestamps in its own time zone, for example Europe/Stockholm in Kubernetes.
    created_at = datetime(2026, 12, 15, 10, 30, tzinfo=timezone(timedelta(hours=1)))
    event = OutboxEvent(event_id=event_id, event_type="message.created", payload=data, created_at=created_at)

    assert envelope.build(event, 1) == {
        "id": str(event_id),
        "type": "message.created",
        "version": 1,
        "occurred_at": "2026-12-15T09:30:00+00:00",
        "data": data,
    }

import uuid

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models import OutboxEvent
from app.services import outbox_service
from tests.conftest import ANNA, BOB


def outbox(app, event_type=None):
    with app.app_context():
        query = select(OutboxEvent).order_by(OutboxEvent.id)
        if event_type:
            query = query.where(OutboxEvent.event_type == event_type)
        return list(db.session.scalars(query))


def publish_all(app, publish):
    with app.app_context():
        count = 0
        while outbox_service.publish_next(publish):
            count += 1
        return count


def test_publishes_in_order_and_skips_types_that_are_not_published(app, client, as_user, make_group, send):
    group = make_group(owner=ANNA, members=(BOB,))  # conversation.created
    send(group["id"], ANNA, body="one")
    send(group["id"], BOB, body="two")
    with app.app_context():  # message.updated is written by no code yet and is not published
        db.session.add(OutboxEvent(aggregate_id=uuid.UUID(group["id"]), event_type="message.updated", payload={}))
        db.session.commit()
    sent = []

    assert publish_all(app, sent.append) == 3

    assert [m["type"] for m in sent] == ["conversation.created", "message.created", "message.created"]
    assert [m["data"]["message"]["body"] for m in sent[1:]] == ["one", "two"]
    assert all(m["version"] == 1 for m in sent)
    rows = outbox(app)
    assert [m["id"] for m in sent] == [str(r.event_id) for r in rows if r.event_type != "message.updated"]
    assert [r.published_at is not None for r in rows] == [True, True, True, False]
    assert publish_all(app, sent.append) == 0  # nothing is published twice


def test_a_failed_publish_keeps_the_row_and_its_id(app, client, as_user, make_group, send):
    group = make_group(owner=ANNA, members=(BOB,))
    send(group["id"], ANNA)
    attempts = []

    def refuse(message):
        attempts.append(message["id"])
        raise RuntimeError("not confirmed")

    for _ in range(2):
        with pytest.raises(RuntimeError):
            publish_all(app, refuse)

    assert attempts[0] == attempts[1]  # the same event again; the later one waits its turn
    assert [r.published_at for r in outbox(app)] == [None, None]


def test_every_published_type_may_be_dropped_when_unroutable():
    # Real-time events only: add a type to PUBLISHED_VERSIONS without DROP_WHEN_UNROUTABLE only when
    # it must wait for a consumer (like user.deleted in the User Service).
    assert outbox_service.DROP_WHEN_UNROUTABLE == set(outbox_service.PUBLISHED_VERSIONS)

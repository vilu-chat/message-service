"""Applying user.deleted to the database (the consumer's transaction)."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.extensions import db
from app.models import Conversation, ConversationMember, DeletedUser, Message, OutboxEvent
from app.services import membership_service
from tests.conftest import ANNA, BOB, CECILIA, DAVE

BASE = "/api/v1/conversations"
DELETED_AT = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)


def apply(app, user_id=ANNA, deleted_at=DELETED_AT):
    with app.app_context():
        membership_service.remove_deleted_user(user_id, deleted_at)


def snapshot(app):
    """Everything the handler may touch, as plain values."""
    with app.app_context():
        members = db.session.execute(
            select(
                ConversationMember.conversation_id,
                ConversationMember.user_id,
                ConversationMember.role,
                ConversationMember.left_at,
            ).order_by(ConversationMember.conversation_id, ConversationMember.user_id)
        ).all()
        conversations = db.session.execute(
            select(Conversation.id, Conversation.deleted_at, Conversation.updated_at).order_by(Conversation.id)
        ).all()
        deleted = db.session.execute(select(DeletedUser.user_id, DeletedUser.deleted_at)).all()
        events = db.session.execute(select(OutboxEvent.event_type, OutboxEvent.payload).order_by(OutboxEvent.id)).all()
        return members, conversations, deleted, events


def member(app, conversation_id, user_id):
    with app.app_context():
        row = db.session.get(ConversationMember, (conversation_id, user_id))
        db.session.expunge(row)
        return row


def conversation(app, conversation_id):
    with app.app_context():
        row = db.session.get(Conversation, conversation_id)
        db.session.expunge(row)
        return row


def events(app, event_type):
    with app.app_context():
        return list(
            db.session.scalars(
                select(OutboxEvent.payload).where(OutboxEvent.event_type == event_type).order_by(OutboxEvent.id)
            )
        )


def set_joined_at(app, conversation_id, user_id, days_ago):
    with app.app_context():
        row = db.session.get(ConversationMember, (conversation_id, user_id))
        row.joined_at = datetime.now(timezone.utc) - timedelta(days=days_ago)
        db.session.commit()


def test_ends_every_membership_and_records_the_account(app, client, as_user, make_group, make_direct, send):
    group = make_group(owner=BOB, members=(ANNA, CECILIA))
    direct = make_direct(ANNA, BOB)
    send(group["id"], user=ANNA, body="still here")

    apply(app)

    assert member(app, group["id"], ANNA).left_at is not None
    assert member(app, direct["id"], ANNA).left_at is not None
    assert member(app, group["id"], BOB).left_at is None
    assert member(app, direct["id"], BOB).left_at is None
    assert conversation(app, direct["id"]).deleted_at is None
    with app.app_context():
        assert db.session.get(DeletedUser, ANNA).deleted_at == DELETED_AT
        assert db.session.scalar(select(Message.body)) == "still here"  # messages stay

    removed = {p["conversation_id"]: p for p in events(app, "conversation.member_removed")}
    assert set(removed) == {group["id"], direct["id"]}
    for payload in removed.values():
        assert payload["user_id"] == payload["removed_by"] == str(ANNA)
        assert payload["conversation_deleted"] is False
        assert str(ANNA) in payload["recipient_user_ids"]
    assert events(app, "conversation.member_role_changed") == []  # a plain member needs no successor


def test_only_admin_is_replaced_by_the_longest_standing_member(app, make_group):
    group = make_group(owner=ANNA, members=(BOB, CECILIA, DAVE))
    for user_id, days in ((BOB, 1), (CECILIA, 30), (DAVE, 10)):
        set_joined_at(app, group["id"], user_id, days)

    apply(app)

    assert member(app, group["id"], CECILIA).role == "admin"
    assert member(app, group["id"], BOB).role == "member"
    assert member(app, group["id"], DAVE).role == "member"
    [payload] = events(app, "conversation.member_role_changed")
    assert (payload["user_id"], payload["changed_by"], payload["role"]) == (str(CECILIA), str(ANNA), "admin")


def test_someone_who_left_is_not_promoted(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB, CECILIA))
    set_joined_at(app, group["id"], BOB, 30)
    assert client.delete(f"{BASE}/{group['id']}/members/{BOB}", headers=as_user(BOB)).status_code == 204

    apply(app)

    assert member(app, group["id"], BOB).role == "member"
    assert member(app, group["id"], CECILIA).role == "admin"


def test_no_promotion_when_another_admin_remains(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB, CECILIA))
    client.patch(f"{BASE}/{group['id']}/members/{CECILIA}", json={"role": "admin"}, headers=as_user(ANNA))
    before = len(events(app, "conversation.member_role_changed"))

    apply(app)

    assert member(app, group["id"], BOB).role == "member"
    assert len(events(app, "conversation.member_role_changed")) == before


def test_a_group_with_no_other_members_is_soft_deleted(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    client.delete(f"{BASE}/{group['id']}/members/{BOB}", headers=as_user(ANNA))

    apply(app)

    assert conversation(app, group["id"]).deleted_at is not None
    assert events(app, "conversation.member_removed")[-1]["conversation_deleted"] is True


def test_applying_twice_gives_the_same_state(app, make_group, make_direct):
    make_group(owner=ANNA, members=(BOB, CECILIA))
    make_group(owner=ANNA, members=(DAVE,))
    make_direct(ANNA, BOB)
    apply(app)
    first = snapshot(app)

    apply(app, deleted_at=DELETED_AT + timedelta(hours=1))

    assert snapshot(app) == first


def test_a_user_without_conversations_is_only_recorded(app):
    apply(app, DAVE)
    members, conversations, deleted, outbox = snapshot(app)
    assert (members, conversations, outbox) == ([], [], [])
    assert deleted == [(DAVE, DELETED_AT)]


def test_a_failure_changes_nothing(app, make_group, monkeypatch):
    make_group(owner=ANNA, members=(BOB,))
    make_group(owner=ANNA, members=(CECILIA,))
    before = snapshot(app)
    real = membership_service._add_member_removed_event
    calls = []

    def fail_on_the_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("boom")
        real(*args, **kwargs)

    monkeypatch.setattr(membership_service, "_add_member_removed_event", fail_on_the_second)
    with pytest.raises(RuntimeError):
        apply(app)

    assert snapshot(app) == before

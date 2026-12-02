from sqlalchemy import select

from app.extensions import db
from app.models import Conversation, OutboxEvent
from tests.conftest import ANNA, BOB, CECILIA, DAVE

BASE = "/api/v1/conversations"


def member_url(conversation_id, user_id):
    return f"{BASE}/{conversation_id}/members/{user_id}"


def promote(client, as_user, conversation_id, target, caller=ANNA, role="admin"):
    return client.patch(member_url(conversation_id, target), json={"role": role}, headers=as_user(caller))


def leave(client, as_user, conversation_id, user=ANNA, target=None):
    return client.delete(member_url(conversation_id, target or user), headers=as_user(user))


def roles_of(client, as_user, conversation_id, viewer=ANNA):
    body = client.get(f"{BASE}/{conversation_id}", headers=as_user(viewer)).get_json()
    return {m["user_id"]: m["role"] for m in body["members"]}


def event_types(app):
    with app.app_context():
        return list(db.session.scalars(select(OutboxEvent.event_type).order_by(OutboxEvent.id)))


def test_admin_promotes_member_and_stays_admin(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB, CECILIA))
    response = promote(client, as_user, group["id"], BOB)

    assert response.status_code == 200
    assert response.get_json()["role"] == "admin"
    assert roles_of(client, as_user, group["id"]) == {
        str(ANNA): "admin",
        str(BOB): "admin",
        str(CECILIA): "member",
    }
    assert "conversation.member_role_changed" in event_types(app)


def test_promoting_an_admin_again_changes_nothing(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    promote(client, as_user, group["id"], BOB)
    again = promote(client, as_user, group["id"], BOB)

    assert again.status_code == 200
    assert event_types(app).count("conversation.member_role_changed") == 1


def test_member_cannot_promote(client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB, CECILIA))
    assert promote(client, as_user, group["id"], CECILIA, caller=BOB).status_code == 403


def test_promoting_a_non_member_is_404(client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    assert promote(client, as_user, group["id"], DAVE).status_code == 404


def test_promote_only_accepts_the_admin_role(client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    assert promote(client, as_user, group["id"], BOB, role="member").status_code == 422


def test_promote_in_direct_conversation_is_rejected(client, as_user, make_direct):
    direct = make_direct(ANNA, BOB)
    assert promote(client, as_user, direct["id"], BOB).status_code == 400


def test_only_admin_cannot_leave_while_others_remain(client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    response = leave(client, as_user, group["id"], ANNA)

    assert response.status_code == 409
    assert client.get(f"{BASE}/{group['id']}", headers=as_user(ANNA)).status_code == 200


def test_admin_can_leave_after_promoting_another(client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    promote(client, as_user, group["id"], BOB)

    assert leave(client, as_user, group["id"], ANNA).status_code == 204
    assert client.get(f"{BASE}/{group['id']}", headers=as_user(ANNA)).status_code == 404
    assert client.get(BASE, headers=as_user(ANNA)).get_json()["items"] == []
    assert roles_of(client, as_user, group["id"], viewer=BOB) == {str(BOB): "admin"}


def test_plain_member_can_leave(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB, CECILIA))

    assert leave(client, as_user, group["id"], BOB).status_code == 204
    assert set(roles_of(client, as_user, group["id"])) == {str(ANNA), str(CECILIA)}
    assert "conversation.member_removed" in event_types(app)


def test_last_member_leaving_soft_deletes_the_group(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    assert leave(client, as_user, group["id"], BOB).status_code == 204
    assert leave(client, as_user, group["id"], ANNA).status_code == 204

    with app.app_context():
        conversation = db.session.get(Conversation, group["id"])
        assert conversation is not None
        assert conversation.deleted_at is not None
        last_event = db.session.scalars(
            select(OutboxEvent).where(OutboxEvent.event_type == "conversation.member_removed").order_by(OutboxEvent.id.desc())
        ).first()
        assert last_event.payload["conversation_deleted"] is True


def test_group_with_remaining_members_is_not_deleted(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    leave(client, as_user, group["id"], BOB)

    with app.app_context():
        assert db.session.get(Conversation, group["id"]).deleted_at is None


def last_removed_event(app):
    with app.app_context():
        return db.session.scalars(
            select(OutboxEvent).where(OutboxEvent.event_type == "conversation.member_removed").order_by(OutboxEvent.id.desc())
        ).first()


def test_admin_kicks_a_member(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB, CECILIA))

    assert leave(client, as_user, group["id"], user=ANNA, target=BOB).status_code == 204
    assert client.get(f"{BASE}/{group['id']}", headers=as_user(BOB)).status_code == 404
    assert client.get(BASE, headers=as_user(BOB)).get_json()["items"] == []
    assert set(roles_of(client, as_user, group["id"])) == {str(ANNA), str(CECILIA)}

    payload = last_removed_event(app).payload
    assert payload["user_id"] == str(BOB)
    assert payload["removed_by"] == str(ANNA)
    assert payload["conversation_deleted"] is False
    assert str(BOB) in payload["recipient_user_ids"]


def test_member_cannot_kick(client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB, CECILIA))

    assert leave(client, as_user, group["id"], user=BOB, target=CECILIA).status_code == 403
    assert str(CECILIA) in roles_of(client, as_user, group["id"])


def test_admin_cannot_kick_another_admin(client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    promote(client, as_user, group["id"], BOB)

    assert leave(client, as_user, group["id"], user=ANNA, target=BOB).status_code == 403
    assert str(BOB) in roles_of(client, as_user, group["id"])


def test_kicking_a_non_member_or_an_already_kicked_member_is_404(client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))

    assert leave(client, as_user, group["id"], user=ANNA, target=DAVE).status_code == 404
    assert leave(client, as_user, group["id"], user=ANNA, target=BOB).status_code == 204
    assert leave(client, as_user, group["id"], user=ANNA, target=BOB).status_code == 404


def test_cannot_kick_in_a_direct_conversation(client, as_user, make_direct):
    direct = make_direct(ANNA, BOB)
    assert leave(client, as_user, direct["id"], user=ANNA, target=BOB).status_code == 400


def test_kicking_the_last_member_keeps_the_group_until_the_admin_leaves(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    leave(client, as_user, group["id"], user=ANNA, target=BOB)

    with app.app_context():
        assert db.session.get(Conversation, group["id"]).deleted_at is None
    assert leave(client, as_user, group["id"], ANNA).status_code == 204
    with app.app_context():
        assert db.session.get(Conversation, group["id"]).deleted_at is not None


def test_created_by_is_unchanged_after_a_kick(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    leave(client, as_user, group["id"], user=ANNA, target=BOB)

    with app.app_context():
        assert db.session.get(Conversation, group["id"]).created_by == ANNA


def test_cannot_leave_a_direct_conversation(client, as_user, make_direct):
    direct = make_direct(ANNA, BOB)
    assert leave(client, as_user, direct["id"], ANNA).status_code == 400


def test_non_member_gets_404_on_member_endpoints(client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    assert promote(client, as_user, group["id"], BOB, caller=DAVE).status_code == 404
    assert leave(client, as_user, group["id"], user=DAVE).status_code == 404


def test_created_by_never_changes(app, client, as_user, make_group):
    group = make_group(owner=ANNA, members=(BOB,))
    promote(client, as_user, group["id"], BOB)
    leave(client, as_user, group["id"], ANNA)

    with app.app_context():
        assert db.session.get(Conversation, group["id"]).created_by == ANNA
    assert client.get(f"{BASE}/{group['id']}", headers=as_user(BOB)).get_json()["created_by"] == str(ANNA)

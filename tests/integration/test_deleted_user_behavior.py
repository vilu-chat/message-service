"""What the API does once user.deleted has been applied."""
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.extensions import db
from app.models import Conversation, ConversationMember, Message, OutboxEvent
from app.services import membership_service
from tests.conftest import ANNA, BOB, CECILIA, DAVE

BASE = "/api/v1/conversations"
UPLOAD = {"file_name": "report.pdf", "content_type": "application/pdf", "size_bytes": 5000}


def delete_account(app, user_id=BOB):
    with app.app_context():
        membership_service.remove_deleted_user(user_id, datetime.now(timezone.utc))


def count(app, model, *where):
    with app.app_context():
        return db.session.scalar(select(func.count()).select_from(model).where(*where))


def last_seq(app, conversation_id):
    with app.app_context():
        return db.session.get(Conversation, conversation_id).last_seq


def active_user_ids(app, conversation_id):
    with app.app_context():
        return set(
            db.session.scalars(
                select(ConversationMember.user_id).where(
                    ConversationMember.conversation_id == conversation_id, ConversationMember.left_at.is_(None)
                )
            )
        )


def create_direct(client, as_user, user=ANNA, other=BOB):
    return client.post(f"{BASE}/direct", json={"user_id": str(other)}, headers=as_user(user))


def create_group(client, as_user, members, user=ANNA):
    return client.post(BASE, json={"title": "Team", "member_ids": [str(m) for m in members]}, headers=as_user(user))


def add_members(client, as_user, conversation_id, user_ids, user=ANNA):
    return client.post(
        f"{BASE}/{conversation_id}/members", json={"user_ids": [str(u) for u in user_ids]}, headers=as_user(user)
    )


def request_upload(client, as_user, conversation_id, user=ANNA):
    return client.post(f"{BASE}/{conversation_id}/attachments/upload-url", json=UPLOAD, headers=as_user(user))


def assert_refused(response, error_code):
    assert response.status_code == 409, response.get_json()
    body = response.get_json()
    assert (body["code"], body["status"], body["error_code"]) == (409, "Conflict", error_code)
    assert body["message"]


# --- direct chats are read-only ---------------------------------------------------


def test_sending_to_a_deleted_user_is_refused_and_changes_nothing(app, make_direct, send):
    cid = make_direct()["id"]
    send(cid, ANNA, "before")
    delete_account(app)
    events = count(app, OutboxEvent)

    assert_refused(send(cid, ANNA, "after"), "recipient_deleted")

    assert last_seq(app, cid) == 1  # no sequence number is used up
    assert count(app, Message) == 1
    assert count(app, OutboxEvent) == events


def test_a_file_uploaded_before_the_deletion_cannot_be_sent_after_it(app, make_direct, upload, send_files):
    cid = make_direct()["id"]
    item = upload(cid)
    delete_account(app)

    assert_refused(send_files(cid, [item]), "recipient_deleted")
    assert count(app, Message) == 0


def test_upload_url_is_refused(app, client, as_user, make_direct, storage):
    cid = make_direct()["id"]
    delete_account(app)

    assert_refused(request_upload(client, as_user, cid), "recipient_deleted")


def test_history_and_downloads_still_work(app, client, as_user, make_direct, upload, send_files, send):
    cid = make_direct()["id"]
    send(cid, BOB, "from bob")
    sent = send_files(cid, [upload(cid)], body="from anna").get_json()
    delete_account(app)

    history = client.get(f"{BASE}/{cid}/messages", headers=as_user(ANNA))
    assert history.status_code == 200
    assert [(m["sender_id"], m["body"]) for m in history.get_json()["items"]] == [
        (str(BOB), "from bob"),
        (str(ANNA), "from anna"),
    ]
    [attachment] = sent["attachments"]
    download = client.get(f"{BASE}/{cid}/attachments/{attachment['id']}", headers=as_user(ANNA))
    assert download.status_code == 200
    assert download.get_json()["url"]


def test_retrying_a_stored_message_still_returns_it(app, make_direct, send):
    cid = make_direct()["id"]
    client_msg_id = uuid.uuid4()
    first = send(cid, ANNA, "hello", client_msg_id)
    delete_account(app)

    retry = send(cid, ANNA, "hello", client_msg_id)

    assert retry.status_code == 200
    assert retry.get_json() == first.get_json()


def test_a_group_that_had_the_deleted_user_keeps_working(app, client, as_user, make_group, send, storage):
    cid = make_group(owner=ANNA, members=(BOB, CECILIA))["id"]
    delete_account(app)

    assert send(cid, ANNA).status_code == 201
    assert request_upload(client, as_user, cid).status_code == 200


# --- creating and adding ------------------------------------------------------------


def test_group_create_with_a_deleted_user_is_refused(app, client, as_user):
    delete_account(app)

    assert_refused(create_group(client, as_user, [CECILIA, BOB]), "user_deleted")

    assert count(app, Conversation) == 0
    assert count(app, OutboxEvent) == 0


@pytest.mark.parametrize("was_a_member", [True, False])
def test_adding_a_deleted_user_is_refused_for_the_whole_request(app, client, as_user, make_group, was_a_member):
    cid = make_group(owner=ANNA, members=(BOB, CECILIA) if was_a_member else (CECILIA,))["id"]
    delete_account(app)

    assert_refused(add_members(client, as_user, cid, [DAVE, BOB]), "user_deleted")

    assert active_user_ids(app, cid) == {ANNA, CECILIA}


def test_direct_create_returns_an_existing_chat(app, client, as_user, make_direct):
    cid = make_direct()["id"]
    delete_account(app)

    response = create_direct(client, as_user)

    assert response.status_code == 200
    body = response.get_json()
    assert (body["id"], body["recipient_id"], body["recipient_deleted"]) == (cid, str(BOB), True)


def test_direct_create_does_not_start_a_chat_with_a_deleted_user(app, client, as_user):
    delete_account(app)

    response = create_direct(client, as_user)

    assert response.status_code == 404
    assert count(app, Conversation) == 0


# --- what clients can see ------------------------------------------------------------


def listed(client, as_user, user=ANNA):
    return {c["id"]: c for c in client.get(BASE, headers=as_user(user)).get_json()["items"]}


def details(client, as_user, conversation_id, user=ANNA):
    return client.get(f"{BASE}/{conversation_id}", headers=as_user(user)).get_json()


def test_list_and_details_identify_the_peer_before_and_after(app, client, as_user, make_direct):
    created = make_direct()
    cid = created["id"]
    other = make_direct(ANNA, CECILIA)["id"]
    assert (created["recipient_id"], created["recipient_deleted"]) == (str(BOB), False)
    assert details(client, as_user, cid, BOB)["recipient_id"] == str(ANNA)  # seen from the other side
    assert listed(client, as_user, BOB)[cid]["recipient_id"] == str(ANNA)

    delete_account(app)

    for view in (details(client, as_user, cid), listed(client, as_user)[cid]):
        assert (view["recipient_id"], view["recipient_deleted"]) == (str(BOB), True)
    for view in (details(client, as_user, other), listed(client, as_user)[other]):
        assert (view["recipient_id"], view["recipient_deleted"]) == (str(CECILIA), False)
    # The member fields still list active members only.
    assert [m["user_id"] for m in details(client, as_user, cid)["members"]] == [str(ANNA)]
    assert listed(client, as_user)[cid]["member_preview_ids"] == []


def test_groups_have_no_recipient(app, client, as_user, make_group):
    created = make_group(owner=ANNA, members=(BOB,))
    delete_account(app)

    for view in (created, details(client, as_user, created["id"]), listed(client, as_user)[created["id"]]):
        assert view["recipient_id"] is None
        assert view["recipient_deleted"] is False


# --- a request that arrives while the other transaction is still open -----------------


def race(monkeypatch, first, second):
    """Run `first` up to its commit, start `second`, check that it waits, then let both finish."""
    reached, release = threading.Event(), threading.Event()
    real_commit = Session.commit

    def commit(session):
        if threading.current_thread().name.startswith("first") and not reached.is_set():
            reached.set()
            assert release.wait(10)
        real_commit(session)

    monkeypatch.setattr(Session, "commit", commit)
    with ThreadPoolExecutor(1, thread_name_prefix="first") as one, ThreadPoolExecutor(1) as two:
        try:
            leading = one.submit(first)
            assert reached.wait(10)
            following = two.submit(second)
            with pytest.raises(FutureTimeout):
                following.result(timeout=0.5)
        finally:
            release.set()
        return leading.result(10), following.result(10)


def test_send_waits_for_a_deletion_in_progress(app, monkeypatch, make_direct, send):
    cid = make_direct()["id"]

    _, response = race(monkeypatch, lambda: delete_account(app), lambda: send(cid, ANNA))

    assert_refused(response, "recipient_deleted")
    assert count(app, Message) == 0


def test_group_create_waits_for_a_deletion_in_progress(app, monkeypatch, client, as_user):
    _, response = race(monkeypatch, lambda: delete_account(app), lambda: create_group(client, as_user, [BOB]))

    assert_refused(response, "user_deleted")


def test_adding_waits_for_a_deletion_in_progress(app, monkeypatch, client, as_user, make_group):
    cid = make_group(owner=ANNA, members=(CECILIA,))["id"]

    _, response = race(monkeypatch, lambda: delete_account(app), lambda: add_members(client, as_user, cid, [BOB]))

    assert_refused(response, "user_deleted")


def test_direct_create_waits_for_a_deletion_in_progress(app, monkeypatch, client, as_user):
    _, response = race(monkeypatch, lambda: delete_account(app), lambda: create_direct(client, as_user))

    assert response.status_code == 404


def test_a_deletion_waits_for_an_add_in_progress_and_then_removes_the_user(
    app, monkeypatch, client, as_user, make_group
):
    cid = make_group(owner=ANNA, members=(CECILIA,))["id"]

    response, _ = race(monkeypatch, lambda: add_members(client, as_user, cid, [BOB]), lambda: delete_account(app))

    assert response.status_code == 200
    assert active_user_ids(app, cid) == {ANNA, CECILIA}


@pytest.mark.parametrize("create", [create_direct, lambda client, as_user: create_group(client, as_user, [BOB])])
def test_a_deletion_waits_for_a_create_in_progress_and_then_removes_the_user(
    app, monkeypatch, client, as_user, create
):
    response, _ = race(monkeypatch, lambda: create(client, as_user), lambda: delete_account(app))

    assert response.status_code == 201
    assert active_user_ids(app, response.get_json()["id"]) == {ANNA}

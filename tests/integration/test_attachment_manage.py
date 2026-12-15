import uuid

from sqlalchemy import select

from app.extensions import db
from app.models import Attachment, Message, OutboxEvent
from tests.conftest import ANNA, BOB, CECILIA, DAVE

BASE = "/api/v1/conversations"


def file_url(conversation_id, attachment_id):
    return f"{BASE}/{conversation_id}/attachments/{attachment_id}"


def one_file(group, upload, send_files, user=ANNA, **upload_args):
    message = send_files(group["id"], [upload(group["id"], user=user, **upload_args)], user=user).get_json()
    return message, message["attachments"][0]


# --- read ----------------------------------------------------------------------------------------


def test_get_returns_the_file_with_a_fresh_url(client, as_user, make_group, upload, send_files):
    group = make_group()
    _, attachment = one_file(group, upload, send_files, name="cat.png")
    response = client.get(file_url(group["id"], attachment["id"]), headers=as_user(CECILIA))
    assert response.status_code == 200
    body = response.get_json()
    assert body["file_name"] == "cat.png" and body["url"]


def test_non_members_and_other_conversations_get_404(client, as_user, make_group, upload, send_files):
    group = make_group()
    other = make_group(title="Other")
    _, attachment = one_file(group, upload, send_files)
    assert client.get(file_url(group["id"], attachment["id"]), headers=as_user(DAVE)).status_code == 404
    # right file id, wrong conversation: the file does not exist there
    assert client.get(file_url(other["id"], attachment["id"]), headers=as_user(ANNA)).status_code == 404
    assert client.get(file_url(group["id"], uuid.uuid4()), headers=as_user(ANNA)).status_code == 404


# --- folders: add, move, remove ---------------------------------------------------------------------


def test_any_member_can_put_a_file_in_a_folder_and_take_it_out(
    client, as_user, make_group, make_folder, upload, send_files
):
    group = make_group()
    folder = make_folder(group["id"])
    _, attachment = one_file(group, upload, send_files, user=ANNA)
    url = file_url(group["id"], attachment["id"])

    moved = client.patch(url, json={"folder_id": folder["id"]}, headers=as_user(BOB))  # BOB did not upload it
    assert moved.status_code == 200
    assert moved.get_json()["folder_id"] == folder["id"]

    removed = client.patch(url, json={"folder_id": None}, headers=as_user(CECILIA))
    assert removed.status_code == 200
    assert removed.get_json()["folder_id"] is None


def test_move_between_folders(client, as_user, make_group, make_folder, upload, send_files):
    group = make_group()
    one, two = make_folder(group["id"], "One"), make_folder(group["id"], "Two")
    _, attachment = one_file(group, upload, send_files)
    url = file_url(group["id"], attachment["id"])
    client.patch(url, json={"folder_id": one["id"]}, headers=as_user(ANNA))
    assert client.patch(url, json={"folder_id": two["id"]}, headers=as_user(ANNA)).get_json()["folder_id"] == two["id"]
    counts = {f["name"]: f["attachment_count"] for f in client.get(f"{BASE}/{group['id']}/folders", headers=as_user(ANNA)).get_json()["items"]}
    assert counts == {"One": 0, "Two": 1}


def test_a_folder_of_another_conversation_or_a_missing_one_is_404(
    client, as_user, make_group, make_folder, upload, send_files
):
    group = make_group(title="Mine")
    other = make_group(title="Other")
    foreign = make_folder(other["id"])
    _, attachment = one_file(group, upload, send_files)
    url = file_url(group["id"], attachment["id"])
    assert client.patch(url, json={"folder_id": foreign["id"]}, headers=as_user(ANNA)).status_code == 404
    assert client.patch(url, json={"folder_id": str(uuid.uuid4())}, headers=as_user(ANNA)).status_code == 404


def test_the_folder_id_field_is_required(client, as_user, make_group, upload, send_files):
    group = make_group()
    _, attachment = one_file(group, upload, send_files)
    response = client.patch(file_url(group["id"], attachment["id"]), json={}, headers=as_user(ANNA))
    assert response.status_code == 422  # {} would otherwise silently mean "do nothing"


def test_non_members_cannot_move_files(client, as_user, make_group, make_folder, upload, send_files):
    group = make_group()
    folder = make_folder(group["id"])
    _, attachment = one_file(group, upload, send_files)
    response = client.patch(
        file_url(group["id"], attachment["id"]), json={"folder_id": folder["id"]}, headers=as_user(DAVE)
    )
    assert response.status_code == 404


def test_list_files_in_a_folder_newest_first_with_pagination(
    client, as_user, make_group, make_folder, upload, send_files
):
    group = make_group()
    folder = make_folder(group["id"])
    names = ["a.png", "b.png", "c.png", "d.png", "e.png"]
    for name in names:  # one message each, so they have different created_at
        _, attachment = one_file(group, upload, send_files, name=name)
        client.patch(file_url(group["id"], attachment["id"]), json={"folder_id": folder["id"]}, headers=as_user(ANNA))
    # a file outside the folder must not show up
    one_file(group, upload, send_files, name="elsewhere.png")

    url = f"{BASE}/{group['id']}/folders/{folder['id']}/attachments"
    page1 = client.get(url, query_string={"limit": 2}, headers=as_user(BOB)).get_json()
    assert [a["file_name"] for a in page1["items"]] == ["e.png", "d.png"]
    assert page1["items"][0]["url"]
    assert page1["next_cursor"]

    page2 = client.get(url, query_string={"limit": 2, "cursor": page1["next_cursor"]}, headers=as_user(BOB)).get_json()
    assert [a["file_name"] for a in page2["items"]] == ["c.png", "b.png"]

    page3 = client.get(url, query_string={"limit": 2, "cursor": page2["next_cursor"]}, headers=as_user(BOB)).get_json()
    assert [a["file_name"] for a in page3["items"]] == ["a.png"]
    assert page3["next_cursor"] is None


def test_an_invalid_cursor_is_a_400(client, as_user, make_group, make_folder):
    group = make_group()
    folder = make_folder(group["id"])
    response = client.get(
        f"{BASE}/{group['id']}/folders/{folder['id']}/attachments",
        query_string={"cursor": "garbage"},
        headers=as_user(ANNA),
    )
    assert response.status_code == 400


# --- delete ----------------------------------------------------------------------------------------


def outbox(app, event_type):
    with app.app_context():
        return list(db.session.scalars(select(OutboxEvent).where(OutboxEvent.event_type == event_type)))


def test_the_owner_can_delete_a_file(app, client, as_user, make_group, storage, upload, send_files):
    group = make_group()
    message, attachment = one_file(group, upload, send_files, user=BOB)
    key = storage_key(app, attachment["id"])

    response = client.delete(file_url(group["id"], attachment["id"]), headers=as_user(BOB))
    assert response.status_code == 204
    assert storage.deleted == [key]  # the object is gone from storage too
    assert client.get(file_url(group["id"], attachment["id"]), headers=as_user(BOB)).status_code == 404
    (event,) = outbox(app, "attachment.deleted")
    assert event.payload["owner_id"] == str(BOB) and event.payload["deleted_by"] == str(BOB)
    assert set(event.payload["recipient_user_ids"]) == {str(ANNA), str(BOB), str(CECILIA)}


def storage_key(app, attachment_id):
    with app.app_context():
        return db.session.scalar(select(Attachment.object_key).where(Attachment.id == uuid.UUID(attachment_id)))


def test_another_member_cannot_delete_it(app, client, as_user, make_group, storage, upload, send_files):
    group = make_group()
    _, attachment = one_file(group, upload, send_files, user=BOB)
    response = client.delete(file_url(group["id"], attachment["id"]), headers=as_user(CECILIA))
    assert response.status_code == 403
    assert storage.deleted == []
    assert client.get(file_url(group["id"], attachment["id"]), headers=as_user(CECILIA)).status_code == 200


def test_a_group_admin_can_delete_anyones_file_and_it_is_recorded(
    app, client, as_user, make_group, storage, upload, send_files
):
    group = make_group(owner=ANNA)  # ANNA is the admin
    _, attachment = one_file(group, upload, send_files, user=BOB)
    response = client.delete(file_url(group["id"], attachment["id"]), headers=as_user(ANNA))
    assert response.status_code == 204
    (event,) = outbox(app, "attachment.deleted")
    assert event.payload["owner_id"] == str(BOB)
    assert event.payload["deleted_by"] == str(ANNA)  # visible later that an admin removed someone else's file


def test_in_a_direct_chat_only_the_owner_can_delete(client, as_user, make_direct, upload, send_files):
    direct = make_direct(ANNA, BOB)
    _, attachment = one_file(direct, upload, send_files, user=ANNA)
    assert client.delete(file_url(direct["id"], attachment["id"]), headers=as_user(BOB)).status_code == 403
    assert client.delete(file_url(direct["id"], attachment["id"]), headers=as_user(ANNA)).status_code == 204


def test_non_members_get_404_on_delete(client, as_user, make_group, upload, send_files):
    group = make_group()
    _, attachment = one_file(group, upload, send_files)
    assert client.delete(file_url(group["id"], attachment["id"]), headers=as_user(DAVE)).status_code == 404


def test_deleting_twice_is_a_404(client, as_user, make_group, upload, send_files):
    group = make_group()
    _, attachment = one_file(group, upload, send_files)
    url = file_url(group["id"], attachment["id"])
    assert client.delete(url, headers=as_user(ANNA)).status_code == 204
    assert client.delete(url, headers=as_user(ANNA)).status_code == 404


def message_row(app, message_id):
    with app.app_context():
        message = db.session.get(Message, uuid.UUID(message_id))
        return message.kind, message.deleted_at, message.body


def test_deleting_the_last_file_of_a_message_without_text_deletes_the_message(
    app, client, as_user, make_group, upload, send_files
):
    group = make_group()
    message, attachment = one_file(group, upload, send_files)
    client.delete(file_url(group["id"], attachment["id"]), headers=as_user(ANNA))
    kind, deleted_at, _ = message_row(app, message["id"])
    assert deleted_at is not None
    assert kind == "text"
    (event,) = outbox(app, "attachment.deleted")
    assert event.payload["message_deleted"] is True


def test_a_message_with_text_stays_when_its_files_are_gone(app, client, as_user, make_group, upload, send_files):
    group = make_group()
    message = send_files(group["id"], [upload(group["id"])], body="look at this").get_json()
    client.delete(file_url(group["id"], message["attachments"][0]["id"]), headers=as_user(ANNA))
    kind, deleted_at, body = message_row(app, message["id"])
    assert deleted_at is None
    assert (kind, body) == ("text", "look at this")
    history = client.get(f"{BASE}/{group['id']}/messages", headers=as_user(ANNA)).get_json()["items"]
    assert history[0]["attachments"] == []


def test_the_kind_is_recomputed_when_one_of_several_files_goes(app, client, as_user, make_group, upload, send_files):
    group = make_group()
    png = upload(group["id"], name="a.png")
    pdf = upload(group["id"], name="b.pdf", content_type="application/pdf")
    message = send_files(group["id"], [png, pdf]).get_json()
    assert message["kind"] == "file"
    pdf_id = next(a["id"] for a in message["attachments"] if a["file_name"] == "b.pdf")

    client.delete(file_url(group["id"], pdf_id), headers=as_user(ANNA))
    kind, deleted_at, _ = message_row(app, message["id"])
    assert (kind, deleted_at) == ("image", None)  # only the image is left, and the message stays

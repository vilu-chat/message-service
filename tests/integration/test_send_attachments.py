import uuid

import pytest
from sqlalchemy import func, select

from app.extensions import db
from app.models import Attachment, Message, OutboxEvent
from tests.conftest import ANNA, BOB, CECILIA

BASE = "/api/v1/conversations"


def attachment_rows(app):
    with app.app_context():
        return list(db.session.scalars(select(Attachment)))


def message_created_events(app):
    with app.app_context():
        return list(
            db.session.scalars(
                select(OutboxEvent).where(OutboxEvent.event_type == "message.created").order_by(OutboxEvent.id)
            )
        )


def test_send_a_message_with_files(app, client, as_user, make_group, storage, upload, send_files):
    group = make_group()
    png = upload(group["id"], name="cat.png", content_type="image/png", size=2048, width=640, height=480)
    pdf = upload(group["id"], name="report.pdf", content_type="application/pdf", size=4096)
    response = send_files(group["id"], [png, pdf], body="see attached")

    assert response.status_code == 201
    message = response.get_json()
    assert message["kind"] == "file"  # one non-image makes it a file message
    assert message["body"] == "see attached"
    first, second = message["attachments"]
    assert (first["file_name"], first["content_type"], first["size_bytes"]) == ("cat.png", "image/png", 2048)
    assert (first["width"], first["height"]) == (640, 480)
    assert (second["width"], second["height"]) == (None, None)
    assert first["owner_id"] == str(ANNA)
    assert first["folder_id"] is None
    assert first["message_id"] == message["id"] and first["conversation_id"] == group["id"]
    # download URLs: images inline, other files as downloads
    assert first["url"].startswith("https://files.test/") and "inline=1" in first["url"]
    assert "inline=0" in second["url"]
    assert len(attachment_rows(app)) == 2


def test_a_message_of_only_images_has_kind_image_and_the_body_is_optional(client, as_user, make_group, upload, send_files):
    group = make_group()
    response = send_files(group["id"], [upload(group["id"])])  # no body at all
    assert response.status_code == 201
    message = response.get_json()
    assert message["kind"] == "image"
    assert message["body"] is None


def test_a_blank_body_with_files_is_stored_as_none(client, as_user, make_group, upload, send_files):
    group = make_group()
    response = send_files(group["id"], [upload(group["id"])], body="   ")
    assert response.status_code == 201
    assert response.get_json()["body"] is None


def test_a_message_needs_a_body_or_a_file(client, as_user, make_group, send_files):
    group = make_group()
    assert send_files(group["id"], []).status_code == 422
    assert send_files(group["id"], [], body="  ").status_code == 422


def test_kind_image_or_file_needs_attachments(client, as_user, make_group):
    group = make_group()
    response = client.post(
        f"{BASE}/{group['id']}/messages",
        json={"client_msg_id": str(uuid.uuid4()), "body": "hi", "kind": "image"},
        headers=as_user(ANNA),
    )
    assert response.status_code == 422


def test_at_most_ten_files(client, as_user, make_group, upload, send_files):
    group = make_group()
    items = [upload(group["id"], name=f"f{i}.txt", content_type="text/plain", size=10) for i in range(11)]
    assert send_files(group["id"], items).status_code == 422
    assert send_files(group["id"], items[:10]).status_code == 201


def test_the_message_created_event_carries_file_metadata_but_no_urls(
    app, client, as_user, make_group, upload, send_files
):
    group = make_group()
    send_files(group["id"], [upload(group["id"], name="cat.png")])
    (event,) = message_created_events(app)
    (attachment,) = event.payload["message"]["attachments"]
    assert attachment["file_name"] == "cat.png"
    assert "url" not in attachment  # presigned URLs expire; they must never be stored or published
    assert "files.test" not in str(event.payload)


def test_history_and_conversation_list_include_files(client, as_user, make_group, upload, send_files):
    group = make_group()
    send_files(group["id"], [upload(group["id"], name="a.png"), upload(group["id"], name="b.pdf", content_type="application/pdf")])
    client.post(
        f"{BASE}/{group['id']}/messages",
        json={"client_msg_id": str(uuid.uuid4()), "body": "plain text"},
        headers=as_user(ANNA),
    )
    history = client.get(f"{BASE}/{group['id']}/messages", headers=as_user(BOB)).get_json()["items"]
    assert [a["file_name"] for a in history[0]["attachments"]] == ["a.png", "b.pdf"]
    assert all(a["url"] for a in history[0]["attachments"])
    assert history[1]["attachments"] == []

    # the list shows metadata for the last message, without URLs
    send_files(group["id"], [upload(group["id"], name="last.png")])
    listed = client.get(BASE, headers=as_user(BOB)).get_json()["items"]
    (last_file,) = listed[0]["last_message"]["attachments"]
    assert last_file["file_name"] == "last.png"
    assert "url" not in last_file


def test_retrying_the_same_message_does_not_duplicate_files(app, client, as_user, make_group, upload, send_files):
    group = make_group()
    items = [upload(group["id"])]
    cmid = uuid.uuid4()
    first = send_files(group["id"], items, client_msg_id=cmid)
    retry = send_files(group["id"], items, client_msg_id=cmid)
    assert (first.status_code, retry.status_code) == (201, 200)
    assert first.get_json()["id"] == retry.get_json()["id"]
    assert len(retry.get_json()["attachments"]) == 1
    assert len(attachment_rows(app)) == 1
    assert len(message_created_events(app)) == 1


def test_503_when_storage_is_not_configured(client, as_user, make_group, send_files):
    group = make_group()
    item = {
        "object_key": f"attachments/{group['id']}/{ANNA}/{uuid.uuid4()}",
        "file_name": "a.txt",
        "content_type": "text/plain",
        "size_bytes": 5,
    }
    assert send_files(group["id"], [item]).status_code == 503
    # plain text keeps working without storage
    plain = client.post(
        f"{BASE}/{group['id']}/messages",
        json={"client_msg_id": str(uuid.uuid4()), "body": "hi"},
        headers=as_user(ANNA),
    )
    assert plain.status_code == 201


# --- the client chooses object_key, so none of it can be trusted ----------------------------------


def item_for(group_id, user=ANNA, **overrides):
    base = {
        "object_key": f"attachments/{group_id}/{user}/{uuid.uuid4()}",
        "file_name": "a.txt",
        "content_type": "text/plain",
        "size_bytes": 10,
    }
    return {**base, **overrides}


def test_a_key_from_another_conversation_is_rejected(client, as_user, make_group, storage, upload, send_files):
    mine = make_group(title="Mine")
    other = make_group(title="Other")
    foreign = upload(other["id"])  # a real, uploaded file, but of another conversation
    response = send_files(mine["id"], [foreign])
    assert response.status_code == 400
    assert response.get_json()["message"] == "Invalid object_key."


def test_a_key_issued_to_another_user_is_rejected(client, as_user, make_group, storage, upload, send_files):
    group = make_group()
    bobs_upload = upload(group["id"], user=BOB)
    response = send_files(group["id"], [bobs_upload], user=CECILIA)
    assert response.status_code == 400
    assert response.get_json()["message"] == "Invalid object_key."


@pytest.mark.parametrize("suffix", ["not-a-uuid", "../../etc/passwd", ""])
def test_a_malformed_key_is_rejected(client, as_user, make_group, storage, send_files, suffix):
    group = make_group()
    item = item_for(group["id"], object_key=f"attachments/{group['id']}/{ANNA}/{suffix}")
    assert send_files(group["id"], [item]).status_code == 400


def test_a_file_that_was_never_uploaded_is_rejected(client, as_user, make_group, storage, send_files):
    group = make_group()
    response = send_files(group["id"], [item_for(group["id"])])  # key has the right shape but nothing was PUT
    assert response.status_code == 400
    assert "was not uploaded" in response.get_json()["message"]


def test_a_size_that_does_not_match_the_stored_file_is_rejected(client, as_user, make_group, storage, upload, send_files):
    group = make_group()
    item = upload(group["id"], size=1000)
    response = send_files(group["id"], [{**item, "size_bytes": 999}])
    assert response.status_code == 400
    assert "declared size" in response.get_json()["message"]


def test_a_content_type_that_does_not_match_is_rejected(client, as_user, make_group, storage, upload, send_files):
    group = make_group()
    item = upload(group["id"], name="x.png", content_type="image/png")
    response = send_files(group["id"], [{**item, "content_type": "application/pdf"}])
    assert response.status_code == 400
    assert "content type" in response.get_json()["message"]


def test_stored_content_type_parameters_are_ignored(client, as_user, make_group, storage, upload, send_files):
    group = make_group()
    item = upload(group["id"], name="n.txt", content_type="text/plain", size=10)
    storage.put(item["object_key"], 10, "text/plain; charset=utf-8")  # some stores echo parameters back
    assert send_files(group["id"], [item]).status_code == 201


def test_the_same_key_twice_in_one_message_is_rejected(client, as_user, make_group, storage, upload, send_files):
    group = make_group()
    item = upload(group["id"])
    assert send_files(group["id"], [item, item]).status_code == 400


def test_a_key_cannot_be_reused_in_a_second_message(client, as_user, make_group, storage, upload, send_files):
    group = make_group()
    item = upload(group["id"])
    assert send_files(group["id"], [item]).status_code == 201
    response = send_files(group["id"], [item])
    assert response.status_code == 409
    assert "already attached" in response.get_json()["message"]


def test_a_failed_send_leaves_nothing_behind(app, client, as_user, make_group, storage, upload, send_files):
    group = make_group()
    good = upload(group["id"])
    bad = item_for(group["id"])  # never uploaded
    assert send_files(group["id"], [good, bad]).status_code == 400
    with app.app_context():
        assert db.session.scalar(select(func.count()).select_from(Message)) == 0
        assert db.session.scalar(select(func.count()).select_from(Attachment)) == 0
    # and the sequence was not burned: the next message is seq 1
    assert send_files(group["id"], [good]).get_json()["seq"] == 1


@pytest.mark.parametrize(
    "extra",
    [
        {"width": 100},  # width without height
        {"height": 100},
        {"width": 0, "height": 10},
        {"width": 20001, "height": 10},
    ],
)
def test_image_dimensions_are_validated(client, as_user, make_group, storage, upload, send_files, extra):
    group = make_group()
    item = upload(group["id"], **extra)
    assert send_files(group["id"], [item]).status_code == 422


def test_dimensions_are_only_allowed_for_inline_images(client, as_user, make_group, storage, upload, send_files):
    group = make_group()
    item = upload(group["id"], name="a.pdf", content_type="application/pdf", width=10, height=10)
    assert send_files(group["id"], [item]).status_code == 422


def test_file_size_and_quota_are_checked_again_at_send_time(
    app, client, as_user, make_group, storage, upload, send_files, monkeypatch
):
    group = make_group()
    first = upload(group["id"], size=2000)
    second = upload(group["id"], size=2000)  # both URLs were issued while the quota was still empty
    monkeypatch.setitem(app.config, "CONVERSATION_QUOTA_BYTES", 3000)
    assert send_files(group["id"], [first]).status_code == 201
    assert send_files(group["id"], [second]).status_code == 413  # 2000 + 2000 > 3000

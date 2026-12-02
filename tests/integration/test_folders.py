import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import Folder
from tests.conftest import ANNA, BOB, CECILIA, DAVE

BASE = "/api/v1/conversations"


def test_create_list_rename_delete(client, as_user, make_group):
    group = make_group()
    url = f"{BASE}/{group['id']}/folders"

    created = client.post(url, json={"name": "  Designs  "}, headers=as_user(ANNA))
    assert created.status_code == 201
    folder = created.get_json()
    assert folder["name"] == "Designs"  # trimmed
    assert folder["conversation_id"] == group["id"]
    assert folder["created_by"] == str(ANNA)
    assert folder["attachment_count"] == 0

    listed = client.get(url, headers=as_user(BOB)).get_json()["items"]
    assert [f["name"] for f in listed] == ["Designs"]

    renamed = client.patch(f"{url}/{folder['id']}", json={"name": "Final designs"}, headers=as_user(BOB))
    assert renamed.status_code == 200
    assert renamed.get_json()["name"] == "Final designs"

    assert client.delete(f"{url}/{folder['id']}", headers=as_user(CECILIA)).status_code == 204
    assert client.get(url, headers=as_user(ANNA)).get_json()["items"] == []


def test_list_is_ordered_by_name_ignoring_case(client, as_user, make_group, make_folder):
    group = make_group()
    for name in ("beta", "Alpha", "gamma"):
        make_folder(group["id"], name)
    items = client.get(f"{BASE}/{group['id']}/folders", headers=as_user(ANNA)).get_json()["items"]
    assert [f["name"] for f in items] == ["Alpha", "beta", "gamma"]


def test_any_member_may_manage_folders_in_a_direct_chat(client, as_user, make_direct, make_folder):
    direct = make_direct(ANNA, BOB)
    folder = make_folder(direct["id"], "Shared", user=BOB)  # BOB is a plain member, not an admin
    url = f"{BASE}/{direct['id']}/folders/{folder['id']}"
    assert client.patch(url, json={"name": "Ours"}, headers=as_user(ANNA)).status_code == 200
    assert client.delete(url, headers=as_user(BOB)).status_code == 204


def test_non_members_get_404_everywhere(client, as_user, make_group, make_folder):
    group = make_group()
    folder = make_folder(group["id"])
    url = f"{BASE}/{group['id']}/folders"
    headers = as_user(DAVE)
    assert client.get(url, headers=headers).status_code == 404
    assert client.post(url, json={"name": "x"}, headers=headers).status_code == 404
    assert client.patch(f"{url}/{folder['id']}", json={"name": "x"}, headers=headers).status_code == 404
    assert client.delete(f"{url}/{folder['id']}", headers=headers).status_code == 404
    assert client.get(f"{url}/{folder['id']}/attachments", headers=headers).status_code == 404


def test_a_folder_of_another_conversation_looks_missing(client, as_user, make_group, make_folder):
    first = make_group(title="One")
    second = make_group(title="Two")
    folder = make_folder(first["id"])
    url = f"{BASE}/{second['id']}/folders/{folder['id']}"
    assert client.patch(url, json={"name": "x"}, headers=as_user(ANNA)).status_code == 404
    assert client.delete(url, headers=as_user(ANNA)).status_code == 404
    assert client.get(f"{url}/attachments", headers=as_user(ANNA)).status_code == 404


def test_names_are_unique_per_conversation_ignoring_case(client, as_user, make_group, make_folder):
    group = make_group()
    other = make_group(title="Other")
    make_folder(group["id"], "Docs")
    url = f"{BASE}/{group['id']}/folders"

    duplicate = client.post(url, json={"name": "dOCS"}, headers=as_user(BOB))
    assert duplicate.status_code == 409

    second = make_folder(group["id"], "Other docs")
    clash = client.patch(f"{url}/{second['id']}", json={"name": "docs"}, headers=as_user(ANNA))
    assert clash.status_code == 409

    make_folder(other["id"], "Docs")  # the same name in another conversation is fine


@pytest.mark.parametrize("name", ["", "   ", "x" * 101, "bad\nname"])
def test_invalid_names_are_rejected(client, as_user, make_group, name):
    group = make_group()
    response = client.post(f"{BASE}/{group['id']}/folders", json={"name": name}, headers=as_user(ANNA))
    assert response.status_code == 422


def test_folder_limit(app, client, as_user, make_group, make_folder, monkeypatch):
    monkeypatch.setitem(app.config, "FOLDERS_PER_CONVERSATION", 2)
    group = make_group()
    make_folder(group["id"], "a")
    make_folder(group["id"], "b")
    response = client.post(f"{BASE}/{group['id']}/folders", json={"name": "c"}, headers=as_user(ANNA))
    assert response.status_code == 400
    assert "at most 2" in response.get_json()["message"]


def test_delete_is_a_hard_delete(app, client, as_user, make_group, make_folder):
    group = make_group()
    folder = make_folder(group["id"])
    assert client.delete(f"{BASE}/{group['id']}/folders/{folder['id']}", headers=as_user(ANNA)).status_code == 204
    with app.app_context():
        assert db.session.scalar(select(Folder).where(Folder.id == uuid.UUID(folder["id"]))) is None
    # gone for good: a second delete is a 404
    assert client.delete(f"{BASE}/{group['id']}/folders/{folder['id']}", headers=as_user(ANNA)).status_code == 404


def test_a_folder_with_files_cannot_be_deleted(
    client, as_user, make_group, make_folder, upload, send_files
):
    group = make_group()
    folder = make_folder(group["id"])
    message = send_files(group["id"], [upload(group["id"])]).get_json()
    attachment_id = message["attachments"][0]["id"]
    file_url = f"{BASE}/{group['id']}/attachments/{attachment_id}"
    folder_url = f"{BASE}/{group['id']}/folders/{folder['id']}"

    assert client.patch(file_url, json={"folder_id": folder["id"]}, headers=as_user(ANNA)).status_code == 200
    blocked = client.delete(folder_url, headers=as_user(BOB))
    assert blocked.status_code == 409
    assert "not empty" in blocked.get_json()["message"]
    assert client.get(f"{BASE}/{group['id']}/folders", headers=as_user(ANNA)).get_json()["items"][0][
        "attachment_count"
    ] == 1

    # taking the file out makes the folder deletable
    assert client.patch(file_url, json={"folder_id": None}, headers=as_user(ANNA)).status_code == 200
    assert client.delete(folder_url, headers=as_user(BOB)).status_code == 204


def test_database_refuses_to_delete_a_folder_that_still_holds_files(
    app, client, as_user, make_group, make_folder, upload, send_files
):
    """The service checks first, but the foreign key is what really guards against a race."""
    group = make_group()
    folder = make_folder(group["id"])
    message = send_files(group["id"], [upload(group["id"])]).get_json()
    client.patch(
        f"{BASE}/{group['id']}/attachments/{message['attachments'][0]['id']}",
        json={"folder_id": folder["id"]},
        headers=as_user(ANNA),
    )
    with app.app_context():
        with pytest.raises(IntegrityError):
            db.session.execute(text("DELETE FROM folders WHERE id = :id"), {"id": folder["id"]})
        db.session.rollback()


def test_database_refuses_a_file_in_a_folder_of_another_conversation(
    app, client, as_user, make_group, make_folder, upload, send_files
):
    first = make_group(title="One")
    second = make_group(title="Two")
    foreign_folder = make_folder(second["id"])
    message = send_files(first["id"], [upload(first["id"])]).get_json()
    with app.app_context():
        with pytest.raises(IntegrityError):
            db.session.execute(
                text("UPDATE attachments SET folder_id = :folder WHERE id = :id"),
                {"folder": foreign_folder["id"], "id": message["attachments"][0]["id"]},
            )
        db.session.rollback()

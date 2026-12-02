import uuid

import pytest

from tests.conftest import ANNA, BOB, DAVE

BASE = "/api/v1/conversations"
PAYLOAD = {"file_name": "report.pdf", "content_type": "application/pdf", "size_bytes": 5000}


def request(client, as_user, conversation_id, payload=None, user=ANNA):
    return client.post(
        f"{BASE}/{conversation_id}/attachments/upload-url",
        json=PAYLOAD if payload is None else payload,
        headers=as_user(user),
    )


def test_returns_a_presigned_put_and_a_key_scoped_to_user_and_conversation(client, as_user, make_group, storage):
    group = make_group()
    response = request(client, as_user, group["id"], user=BOB)
    assert response.status_code == 200
    body = response.get_json()
    prefix = f"attachments/{group['id']}/{BOB}/"
    assert body["object_key"].startswith(prefix)
    uuid.UUID(body["object_key"][len(prefix):])  # the rest is a random UUID, never the file name
    assert body["upload_url"].startswith("https://files.test/")
    assert body["expires_in"] == 300
    assert body["headers"] == {"Content-Type": "application/pdf"}


def test_every_call_gets_a_new_key(client, as_user, make_group, storage):
    group = make_group()
    keys = {request(client, as_user, group["id"]).get_json()["object_key"] for _ in range(3)}
    assert len(keys) == 3


def test_503_when_storage_is_not_configured(client, as_user, make_group):
    # no `storage` fixture: the app's real Storage has no endpoint or keys in the tests
    group = make_group()
    response = request(client, as_user, group["id"])
    assert response.status_code == 503
    assert response.get_json()["message"] == "File storage is not configured."


def test_non_members_get_404(client, as_user, make_group, storage):
    group = make_group()
    assert request(client, as_user, group["id"], user=DAVE).status_code == 404


@pytest.mark.parametrize(
    "change",
    [
        {"file_name": ""},
        {"file_name": "x" * 256},
        {"file_name": "bad\r\nname.txt"},
        {"content_type": "text/plain; charset=utf-8"},  # parameters are not allowed
        {"content_type": "nonsense"},
        {"content_type": "x" * 101},
        {"size_bytes": 0},
        {"size_bytes": -5},
    ],
)
def test_invalid_input_is_rejected(client, as_user, make_group, storage, change):
    group = make_group()
    response = request(client, as_user, group["id"], {**PAYLOAD, **change})
    assert response.status_code == 422


def test_content_type_is_lowercased(client, as_user, make_group, storage):
    group = make_group()
    response = request(client, as_user, group["id"], {**PAYLOAD, "content_type": "Application/PDF"})
    assert response.get_json()["headers"] == {"Content-Type": "application/pdf"}


def test_file_size_limit(app, client, as_user, make_group, storage, monkeypatch):
    monkeypatch.setitem(app.config, "ATTACHMENT_MAX_BYTES", 1000)
    group = make_group()
    assert request(client, as_user, group["id"], {**PAYLOAD, "size_bytes": 1000}).status_code == 200
    too_big = request(client, as_user, group["id"], {**PAYLOAD, "size_bytes": 1001})
    assert too_big.status_code == 413


def test_conversation_quota(app, client, as_user, make_group, storage, upload, send_files, monkeypatch):
    monkeypatch.setitem(app.config, "CONVERSATION_QUOTA_BYTES", 3000)
    group = make_group()
    assert send_files(group["id"], [upload(group["id"], size=2000)]).status_code == 201
    # 2000 stored + 1000 requested = exactly the quota: allowed
    assert request(client, as_user, group["id"], {**PAYLOAD, "size_bytes": 1000}).status_code == 200
    # one byte more: refused
    full = request(client, as_user, group["id"], {**PAYLOAD, "size_bytes": 1001})
    assert full.status_code == 413
    assert "full" in full.get_json()["message"]
    # the quota is per conversation
    other = make_group(title="Other")
    assert request(client, as_user, other["id"], {**PAYLOAD, "size_bytes": 3000}).status_code == 200

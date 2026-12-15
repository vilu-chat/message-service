# message-service

Flask service that owns conversations, membership, messages and read positions (see `../design.md`).
Direct and group conversations, sending and reading messages (text and files), read positions,
folders for organizing a conversation's files, and the outbox rows. Layers: Blueprint → service (owns the commit) → repository.

## Run with Docker (from `vilu-chat/`)

```bash
cp .env.example .env                      # once; set passwords (URL-safe)
docker compose up -d --build --wait message-service auth-stub
```

Starts Postgres, the auth stub (port 8081) and this service (port 8002). With `RUN_MIGRATIONS=true`
(set in compose only) the container runs `flask --app app db upgrade` before gunicorn. In Kubernetes
leave it unset and run the migration as a Job or init container.

```bash
tok() { curl -s -X POST localhost:8081/realms/chat/protocol/openid-connect/token -d username=$1 \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])'; }
BOB=0b1f6a4e-5c1d-4e8a-9a57-3f2d8c1a0002
curl -s -X POST localhost:8002/api/v1/conversations/direct -H "Authorization: Bearer $(tok anna)" \
  -H 'Content-Type: application/json' -d "{\"user_id\": \"$BOB\"}"
```

Swagger UI: <http://localhost:8002/docs> (assets load from a CDN). Health: `/healthz`, `/readyz`.

## Endpoints (all under `/api/v1/conversations`, bearer token required)

| Method | Path | Notes |
| --- | --- | --- |
| POST | `/direct` | `{user_id}`; 201 when created, 200 when it already existed. 404 instead of creating a chat with a deleted user |
| POST | `` | Create a group: `{title, member_ids}` (at most 14, 15 members in total); the caller becomes admin. 409 `user_deleted` |
| GET | `` | My conversations with `last_message` and `unread_count`, newest activity first. Query: `limit` (default 30, max 100), `cursor`. Returns `{items, next_cursor}`. Each item also has `last_read_seq` (the caller's), `member_count` (active members, caller included) and `member_preview_ids` (up to 4 other active members, oldest join first; for a direct chat, the peer), plus `recipient_id` and `recipient_deleted` |
| GET | `/{id}` | Details and active members, plus `recipient_id` and `recipient_deleted` |
| POST | `/{id}/members` | `{user_ids}`: any member adds users to a group; active members are skipped; returns `{items}` with those added; 409 above 15 members in total, 409 `user_deleted` |
| POST | `/{id}/messages` | `{client_msg_id, body?, attachments?}` (needs a body or at least one file, at most 10 files); 201 when created, 200 when `client_msg_id` was already sent. `kind` is derived: `text`, `image` (only inline images) or `file`. 409 `recipient_deleted` |
| GET | `/{id}/messages` | `after_seq` or `before_seq` (not both), `limit` (default 50, max 100); oldest first, with `has_more` |
| PUT | `/{id}/read` | `{seq}`; `last_read_seq` only moves forward |
| POST | `/{id}/attachments/upload-url` | `{file_name, content_type, size_bytes}`; returns a presigned PUT `upload_url`, the `object_key` and the `headers` to send. 409 `recipient_deleted` |
| GET | `/{id}/attachments/{attachment_id}` | One file with a fresh download `url` |
| PATCH | `/{id}/attachments/{attachment_id}` | `{folder_id}`: put the file into a folder of this conversation, or `null` to take it out. Any member |
| DELETE | `/{id}/attachments/{attachment_id}` | The file's owner or a group admin; 403 for others. 204 |
| GET | `/{id}/folders` | All folders with `attachment_count`, ordered by name |
| POST | `/{id}/folders` | `{name}`; any member. 409 when the name exists (ignoring case) |
| PATCH | `/{id}/folders/{folder_id}` | `{name}`; any member |
| DELETE | `/{id}/folders/{folder_id}` | Hard delete of an empty folder; 409 while it holds files. Any member |
| GET | `/{id}/folders/{folder_id}/attachments` | The folder's files, newest first, with download URLs. Query: `limit`, `cursor` |

Everything under `/{id}` returns 404 to callers who are not active members, whether or not the conversation exists.

Sending a message also sets the sender's `last_read_seq` to the new `seq` (never backwards), so a sender's own messages are never unread for them.

A new conversation (group create, or a direct create that did not exist yet) writes a `conversation.created` outbox row with
`aggregate_id` = the conversation ID and payload `ConversationCreatedDataSchema`:
`{conversation_id, type, title, created_by, member_user_ids}`.

The `message.created` outbox row has `aggregate_id` = the conversation ID and, as payload, `MessageCreatedDataSchema`:
`{"message": {...}, "recipient_user_ids": [all active members, including the sender], "conversation_type": "direct"|"group",
"conversation_title": str|null, "sender_name": str|null (the token's name claim)}`.

## Relay

A separate process from the same image publishes the outbox rows to RabbitMQ (`docs/events.md` lists the event types
and payloads). Run exactly one. In compose it is the `message-service-relay` service:

```bash
python -m app.events.relay
```

It publishes the oldest unpublished row, waits for the broker's confirm, then marks the row published, so delivery is
at least once and consumers deduplicate on the event `id`. These are real-time events: they are published without
`mandatory`, so with no queue bound the broker discards them and the relay moves on, instead of delivering stale
events to a consumer that starts later. While the database or RabbitMQ is unavailable the relay waits and retries; the
web app never waits for it. Migration `0005` marked the rows written before the relay existed as published.

## Consumer

A separate process from the same image applies `user.deleted` from the User Service (`docs/events.md` has the
queue names). In compose it is the `message-service-consumer` service:

```bash
python -m app.events.consumers
```

In one transaction it records the account in `deleted_users` and sets `left_at` on all its memberships. Where it
was a group's only admin, the longest-standing other member is promoted, and a group with nobody left is
soft-deleted. Messages, files and folders are kept. It writes `conversation.member_role_changed` and
`conversation.member_removed` outbox rows (the latter for direct chats too). Applying an event twice changes nothing.

A message is acknowledged only after the commit. Invalid events and unknown versions are dead-lettered at once,
and an event that keeps failing unexpectedly after 5 attempts. While the database or RabbitMQ is unavailable the
consumer waits and retries. The web app itself never connects to RabbitMQ.

## Deleted users

Once the consumer has applied `user.deleted`:

- A direct chat with that user is read-only. History and downloads work; sending and `upload-url` return 409 with
  `error_code: "recipient_deleted"`. Retrying a message that was already stored still returns it with 200.
- Creating a group with that user, or adding them to one, returns 409 with `error_code: "user_deleted"`.
- `POST /direct` returns an existing chat with 200, and 404 rather than creating one.
- Direct chats carry `recipient_id` (the peer, who is no longer in `members` or `member_preview_ids`) and
  `recipient_deleted`. Groups have `null` and `false`.

The deleted user's access token stays valid for up to 5 minutes, and what they do in that time is not blocked.

## Files and folders

Files go straight between the browser and the object store; this service only hands out short-lived
presigned URLs and keeps the metadata.

1. `POST /{id}/attachments/upload-url` with the file's name, type and size. The caller must be a member. The
   key in the answer is `attachments/<conversation_id>/<user_id>/<uuid>`: it is never derived from the file name.
2. The browser `PUT`s the file to `upload_url` with the returned `headers` (the `Content-Type` is part of the signature).
3. `POST /{id}/messages` with the files in `attachments`: `{object_key, file_name, content_type, size_bytes, width?, height?}`.
   `width` and `height` are layout hints from the client (only for jpeg, png, gif and webp) and are not verified.

Because the client sends `object_key`, nothing about it is trusted. Before the send transaction starts, each
file must have a key this service issued to this user for this conversation, must not be attached anywhere yet,
and the stored object must exist with the declared size and content type (a `HEAD` request to storage).

- A file belongs to the message it was sent with, so its **owner** is that message's sender. Only the owner or a
  group admin can delete it (direct chats have no admins). Deleting the last file of a message without text
  soft-deletes the message; the stored object is removed after the commit, best effort.
- **Folders** are flat labels, unique per conversation (case-insensitive). Any member can create, rename and delete
  them and move files in and out. A folder with files in it cannot be deleted: the service answers 409, and a
  foreign key makes the database refuse it too. Direct chats have folders as well.
- Download URLs live `DOWNLOAD_URL_TTL_SECONDS` (default 600) and are never stored or put in events; fetch the
  message or `GET .../attachments/{id}` again for a new one. Images are served inline, everything else as a download.
- Limits (see `.env.example`): 25 MiB per file, 10 files per message, 500 MiB per conversation, 100 folders per conversation.
- Without the `STORAGE_*` settings the service still runs: folders and text messages work, and upload-url or sending
  files answers 503.

Outbox rows: `message.created` now carries each file's metadata (no URLs), and deleting a file writes
`attachment.deleted` with `{attachment_id, message_id, conversation_id, owner_id, deleted_by, message_deleted}`;
`deleted_by` differs from `owner_id` when an admin removed someone else's file.

## Known limitations

- **User IDs are not validated.** `POST /direct` and group creation accept any UUID. The Message Service
  does not call the User Service, so a conversation can contain a user that does not exist.
- No renaming, editing or deleting messages. When message deletion
  arrives it must also delete the message's files (rows, then objects after the commit).
- Uploads that are never attached to a message stay in storage; a cleanup job is not written yet.
- The conversation quota is checked at upload-url and again at send, but two concurrent sends can still both pass it.

## Run outside Docker (Python 3.12)

```bash
docker compose up -d --wait postgres auth-stub     # from vilu-chat/
cd message-service
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env                               # database on localhost:5432
flask --app app db upgrade
flask --app app run --port 8002
```

## Tests

Need the Postgres container and the `message_service_test` database (created by the parent init script).
`TEST_DATABASE_URL` comes from `.env` and its database name must end in `_test`, because data is truncated
between tests. Migrations run (downgrade to base, then upgrade) at session start. The auth stub is not needed:
tests sign tokens with a generated RSA key and the JWKS lookup returns its public key.

```bash
pytest
```

Some consumer and relay tests also need RabbitMQ and are skipped unless `TEST_RABBITMQ_URL` is set. They delete the queues, so
they use their own virtual host. Create it once, from `vilu-chat/`:

```bash
docker compose up -d --wait rabbitmq
docker compose exec rabbitmq rabbitmqctl add_vhost message_service_test
docker compose exec rabbitmq rabbitmqctl set_permissions -p message_service_test vilu_chat '.*' '.*' '.*'
```

### Coverage

Coverage is opt-in so plain `pytest` stays fast; settings are in `.coveragerc`.

```bash
pytest --cov                    # per-file summary with missing lines
pytest --cov --cov-report=html  # browsable report at htmlcov/index.html
```

The report for `main` is published by CI to <https://vilu-chat.github.io/message-service/>.

## Configuration (environment variables)

| Variable | Purpose |
| --- | --- |
| `SQLALCHEMY_DATABASE_URI` | Database URL (role `message_svc`, database `message_service`) |
| `RABBITMQ_URL` | Consumer and relay only |
| `RELAY_POLL_INTERVAL_SECONDS` | Relay only, default `1` |
| `TEST_RABBITMQ_URL` | Tests only, optional |
| `KEYCLOAK_ISSUER` | Compared as a string with the token's `iss` |
| `KEYCLOAK_JWKS_URL` | Where the signing keys are fetched |
| `KEYCLOAK_AUDIENCE` | Expected `aud` |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | Optional, per worker; default 3 and 2 |
| `RUN_MIGRATIONS` | `true` runs `flask db upgrade` at container start (compose only) |
| `TEST_DATABASE_URL` | Tests only |

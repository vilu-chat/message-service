from marshmallow import (
    EXCLUDE,
    Schema,
    ValidationError,
    fields,
    post_load,
    pre_load,
    validate,
    validates_schema,
)

from app.attachment_types import is_inline_image
from app.models import MAX_INVITED_MEMBERS
from app.storage import get_storage

MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_IMAGE_DIMENSION = 20000


def _strip_strings(data, *names):
    """Trim named string fields first, so padding never counts towards a length or makes a blank value look filled."""
    if isinstance(data, dict):
        data = dict(data)
        for name in names:
            if isinstance(data.get(name), str):
                data[name] = data[name].strip()
    return data


def _no_control_characters(value: str) -> None:
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValidationError("Must not contain control characters.")


# ---------------------------------------------------------------------------
# Attachments and folders
# ---------------------------------------------------------------------------

_CONTENT_TYPE = validate.Regexp(
    r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$",
    error="Must be a plain type/subtype such as image/png (no parameters).",
)


class AttachmentUploadRequestSchema(Schema):
    file_name = fields.String(required=True, validate=[validate.Length(min=1, max=255), _no_control_characters])
    content_type = fields.String(required=True, validate=[validate.Length(max=100), _CONTENT_TYPE])
    size_bytes = fields.Integer(required=True, validate=validate.Range(min=1))

    @pre_load
    def normalize(self, data, **kwargs):
        data = _strip_strings(data, "file_name", "content_type")
        if isinstance(data, dict) and isinstance(data.get("content_type"), str):
            data["content_type"] = data["content_type"].lower()
        return data


class AttachmentUploadSchema(Schema):
    upload_url = fields.String(dump_only=True)  # presigned PUT
    object_key = fields.String(dump_only=True)  # send this back when attaching the file to a message
    expires_in = fields.Integer(dump_only=True)  # seconds
    headers = fields.Dict(keys=fields.String(), values=fields.String(), dump_only=True)  # send these with the PUT


class AttachmentCreateSchema(AttachmentUploadRequestSchema):
    """One file in a message: what the client got from upload-url, plus optional image dimensions."""

    object_key = fields.String(required=True, validate=validate.Length(min=1, max=255))
    width = fields.Integer(allow_none=True, validate=validate.Range(min=1, max=MAX_IMAGE_DIMENSION))
    height = fields.Integer(allow_none=True, validate=validate.Range(min=1, max=MAX_IMAGE_DIMENSION))

    @validates_schema
    def dimensions(self, data, **kwargs):
        width, height = data.get("width"), data.get("height")
        if (width is None) != (height is None):
            raise ValidationError("width and height must be given together.", "width")
        if width is not None and not is_inline_image(data.get("content_type", "")):
            raise ValidationError("width and height are only allowed for image files.", "width")


class AttachmentMetaSchema(Schema):
    """File metadata without a download URL; also what events and conversation previews carry."""

    id = fields.UUID(dump_only=True)
    message_id = fields.UUID(dump_only=True)
    conversation_id = fields.UUID(dump_only=True)
    folder_id = fields.UUID(allow_none=True, dump_only=True)
    owner_id = fields.UUID(dump_only=True)  # the sender of the message the file belongs to
    file_name = fields.String(dump_only=True)
    content_type = fields.String(dump_only=True)
    size_bytes = fields.Integer(dump_only=True)
    width = fields.Integer(allow_none=True, dump_only=True)
    height = fields.Integer(allow_none=True, dump_only=True)
    created_at = fields.DateTime(dump_only=True)


class AttachmentSchema(AttachmentMetaSchema):
    url = fields.Method("get_url", dump_only=True)  # presigned download URL, short-lived: never store it

    def get_url(self, attachment):
        storage = get_storage(required=False)
        if storage is None:
            return None
        return storage.presigned_get(
            attachment.object_key, attachment.file_name, inline=is_inline_image(attachment.content_type)
        )


class AttachmentUpdateSchema(Schema):
    # null takes the file out of its folder. No load_default: the field must be sent.
    folder_id = fields.UUID(required=True, allow_none=True)


class AttachmentPageSchema(Schema):
    items = fields.List(fields.Nested(AttachmentSchema), dump_only=True)
    next_cursor = fields.String(allow_none=True, dump_only=True)


class AttachmentListArgsSchema(Schema):
    limit = fields.Integer(load_default=50, validate=validate.Range(min=1, max=100))
    cursor = fields.String()  # opaque; returned as next_cursor by the previous page


class FolderCreateSchema(Schema):
    name = fields.String(required=True, validate=[validate.Length(min=1, max=100), _no_control_characters])

    @pre_load
    def trim(self, data, **kwargs):
        return _strip_strings(data, "name")


class FolderUpdateSchema(FolderCreateSchema):
    pass


class FolderSchema(Schema):
    id = fields.UUID(dump_only=True)
    conversation_id = fields.UUID(dump_only=True)
    name = fields.String(dump_only=True)
    created_by = fields.UUID(dump_only=True)
    created_at = fields.DateTime(dump_only=True)
    attachment_count = fields.Integer(dump_only=True)


class FolderListSchema(Schema):
    items = fields.List(fields.Nested(FolderSchema), dump_only=True)


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


class MessageCreateSchema(Schema):
    client_msg_id = fields.UUID(required=True)
    # The stored kind is derived from the attachments (text, image or file). A client may still send
    # it; "image" and "file" only make sense together with attachments.
    kind = fields.String(load_default="text", validate=validate.OneOf(["text", "image", "file"]))
    body = fields.String(allow_none=True, validate=validate.Length(max=4000))
    attachments = fields.List(
        fields.Nested(AttachmentCreateSchema),
        load_default=list,
        validate=validate.Length(max=MAX_ATTACHMENTS_PER_MESSAGE),
    )

    @post_load
    def blank_body_is_none(self, data, **kwargs):
        if data.get("body") is not None and not data["body"].strip():
            data["body"] = None
        return data

    @validates_schema
    def body_or_attachment(self, data, **kwargs):
        body = data.get("body")
        if not (body and body.strip()) and not data.get("attachments"):
            raise ValidationError("A message needs a body or an attachment.", "body")
        if data.get("kind", "text") != "text" and not data.get("attachments"):
            raise ValidationError("kind image or file needs attachments.", "kind")


class MessageHistoryArgsSchema(Schema):
    after_seq = fields.Integer(validate=validate.Range(min=0))
    before_seq = fields.Integer(validate=validate.Range(min=1))
    limit = fields.Integer(load_default=50, validate=validate.Range(min=1, max=100))

    @validates_schema
    def one_direction(self, data, **kwargs):
        if "after_seq" in data and "before_seq" in data:
            raise ValidationError("Use either after_seq or before_seq, not both.")


class MessageSchema(Schema):
    id = fields.UUID(dump_only=True)
    conversation_id = fields.UUID(dump_only=True)
    seq = fields.Integer(dump_only=True)
    sender_id = fields.UUID(dump_only=True)
    client_msg_id = fields.UUID(dump_only=True)
    kind = fields.String(dump_only=True)
    body = fields.String(allow_none=True, dump_only=True)  # None when deleted
    reply_to_id = fields.UUID(allow_none=True, dump_only=True)
    created_at = fields.DateTime(dump_only=True)
    edited_at = fields.DateTime(allow_none=True, dump_only=True)
    deleted_at = fields.DateTime(allow_none=True, dump_only=True)
    attachments = fields.List(fields.Nested(AttachmentSchema), dump_only=True)


class MessageMetaSchema(MessageSchema):
    """A message whose files have no download URLs: for events and conversation previews."""

    attachments = fields.List(fields.Nested(AttachmentMetaSchema), dump_only=True)


class MessagePageSchema(Schema):
    items = fields.List(fields.Nested(MessageSchema), dump_only=True)
    has_more = fields.Boolean(dump_only=True)


class GroupCreateSchema(Schema):
    title = fields.String(required=True, validate=validate.Length(min=1, max=100))
    member_ids = fields.List(
        fields.UUID(), required=True, validate=validate.Length(min=1, max=MAX_INVITED_MEMBERS)
    )


class DirectCreateSchema(Schema):
    user_id = fields.UUID(required=True)


class ReadUpdateSchema(Schema):
    seq = fields.Integer(required=True, validate=validate.Range(min=0))


class ReadPositionSchema(Schema):
    last_read_seq = fields.Integer(dump_only=True)


class ConversationSummarySchema(Schema):
    id = fields.UUID(dump_only=True)
    type = fields.String(dump_only=True)
    title = fields.String(allow_none=True, dump_only=True)
    last_seq = fields.Integer(dump_only=True)
    unread_count = fields.Integer(dump_only=True)
    last_message = fields.Nested(MessageMetaSchema, allow_none=True, dump_only=True)
    updated_at = fields.DateTime(dump_only=True)
    last_read_seq = fields.Integer(dump_only=True)  # the caller's read position
    member_count = fields.Integer(dump_only=True)  # active members, caller included
    # Up to 4 active members other than the caller, oldest join first: names a direct chat
    # (its only entry is the peer) and draws a group avatar without fetching the details.
    member_preview_ids = fields.List(fields.UUID(), dump_only=True)
    # Direct chats only (null and false for groups): the peer, also after they deleted their account.
    recipient_id = fields.UUID(allow_none=True, dump_only=True)
    recipient_deleted = fields.Boolean(dump_only=True)  # true: the chat is read-only


class ConversationListArgsSchema(Schema):
    limit = fields.Integer(load_default=30, validate=validate.Range(min=1, max=100))
    cursor = fields.String()  # opaque; returned as next_cursor by the previous page


class ConversationPageSchema(Schema):
    items = fields.List(fields.Nested(ConversationSummarySchema), dump_only=True)
    next_cursor = fields.String(allow_none=True, dump_only=True)


class MemberSchema(Schema):
    user_id = fields.UUID(dump_only=True)
    role = fields.String(dump_only=True)
    joined_at = fields.DateTime(dump_only=True)


class MemberAddSchema(Schema):
    user_ids = fields.List(fields.UUID(), required=True, validate=validate.Length(min=1, max=MAX_INVITED_MEMBERS))


class MemberListSchema(Schema):
    items = fields.List(fields.Nested(MemberSchema), dump_only=True)


class MemberRoleUpdateSchema(Schema):
    role = fields.String(required=True, validate=validate.OneOf(["admin"]))


class ConversationSchema(Schema):
    # Details: the conversation and its active members
    id = fields.UUID(dump_only=True)
    type = fields.String(dump_only=True)
    title = fields.String(allow_none=True, dump_only=True)
    created_by = fields.UUID(dump_only=True)
    last_seq = fields.Integer(dump_only=True)
    created_at = fields.DateTime(dump_only=True)
    updated_at = fields.DateTime(dump_only=True)
    members = fields.List(fields.Nested(MemberSchema), dump_only=True)
    recipient_id = fields.UUID(allow_none=True, dump_only=True)  # as in the list
    recipient_deleted = fields.Boolean(dump_only=True)


# Events: the payload stored in outbox_events for message.created
class MessageCreatedDataSchema(Schema):
    message = fields.Nested(MessageMetaSchema, required=True)
    recipient_user_ids = fields.List(fields.UUID(), required=True)  # active members, the sender included
    sender_name = fields.String(allow_none=True)  # from the sender's token; None when it has no usable name
    conversation_type = fields.String(required=True)  # direct or group
    conversation_title = fields.String(allow_none=True)  # None for a direct conversation


# Events: the payload stored in outbox_events for conversation.created
class ConversationCreatedDataSchema(Schema):
    conversation_id = fields.UUID(required=True)
    type = fields.String(required=True)
    title = fields.String(allow_none=True)
    created_by = fields.UUID(required=True)
    member_user_ids = fields.List(fields.UUID(), required=True)
    recipient_user_ids = fields.List(fields.UUID(), required=True)  # the same users as member_user_ids


# Events: the payload stored in outbox_events for attachment.deleted
class AttachmentDeletedDataSchema(Schema):
    attachment_id = fields.UUID(required=True)
    message_id = fields.UUID(required=True)
    conversation_id = fields.UUID(required=True)
    owner_id = fields.UUID(required=True)  # who sent the message the file belonged to
    deleted_by = fields.UUID(required=True)  # differs from owner_id when a group admin removed it
    message_deleted = fields.Boolean(required=True)  # the last file of a text-less message went too
    recipient_user_ids = fields.List(fields.UUID(), required=True)  # active members


# Events: the payload stored in outbox_events for conversation.member_added
class MemberAddedDataSchema(Schema):
    conversation_id = fields.UUID(required=True)
    user_ids = fields.List(fields.UUID(), required=True)
    added_by = fields.UUID(required=True)
    recipient_user_ids = fields.List(fields.UUID(), required=True)  # active members, the new ones included


# Events: the payload stored in outbox_events for conversation.member_removed
class MemberRemovedDataSchema(Schema):
    conversation_id = fields.UUID(required=True)
    user_id = fields.UUID(required=True)
    removed_by = fields.UUID(required=True)  # differs from user_id when an admin removed the member
    conversation_deleted = fields.Boolean(required=True)
    recipient_user_ids = fields.List(fields.UUID(), required=True)  # the remaining members and the one who left


# Events: the payload stored in outbox_events for conversation.member_role_changed
class MemberRoleChangedDataSchema(Schema):
    conversation_id = fields.UUID(required=True)
    user_id = fields.UUID(required=True)
    role = fields.String(required=True)
    changed_by = fields.UUID(required=True)
    recipient_user_ids = fields.List(fields.UUID(), required=True)


# Events consumed from RabbitMQ (docs/events.md). Unknown fields are ignored.
class EventEnvelopeSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    id = fields.UUID(required=True)
    type = fields.String(required=True)
    version = fields.Integer(required=True, strict=True)
    occurred_at = fields.AwareDateTime(required=True)
    data = fields.Dict(required=True)


class UserDeletedDataSchema(Schema):
    class Meta:
        unknown = EXCLUDE

    user_id = fields.UUID(required=True)
    deleted_at = fields.AwareDateTime(required=True)

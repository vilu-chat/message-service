from flask import g
from flask.views import MethodView
from flask_smorest import Blueprint

from app.auth import require_auth, require_member
from app.schemas import (
    AttachmentSchema,
    AttachmentUpdateSchema,
    AttachmentUploadRequestSchema,
    AttachmentUploadSchema,
)
from app.services import attachment_service

blp = Blueprint("attachments", __name__, url_prefix="/api/v1/conversations", description="Files in a conversation")

SECURITY = [{"bearerAuth": []}]


@blp.route("/<uuid:conversation_id>/attachments/upload-url")
class UploadUrl(MethodView):
    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.arguments(AttachmentUploadRequestSchema)
    @blp.response(200, AttachmentUploadSchema)
    def post(self, data, conversation_id):
        """A presigned PUT URL for one file. Upload with the returned headers, then send a message with the object_key. 409 recipient_deleted in a direct chat with a deleted user."""
        return attachment_service.request_upload(g.membership, data)


@blp.route("/<uuid:conversation_id>/attachments/<uuid:attachment_id>")
class AttachmentDetail(MethodView):
    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.response(200, AttachmentSchema)
    def get(self, conversation_id, attachment_id):
        """One file with a fresh download URL (the URLs in earlier responses expire)."""
        return attachment_service.get(g.membership, attachment_id)

    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.arguments(AttachmentUpdateSchema)
    @blp.response(200, AttachmentSchema)
    def patch(self, data, conversation_id, attachment_id):
        """Put the file into a folder of this conversation, or out of it with folder_id null. Any member may."""
        return attachment_service.move(g.membership, attachment_id, data["folder_id"])

    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.response(204)
    def delete(self, conversation_id, attachment_id):
        """Delete a file. Only its owner or a group admin may (403 otherwise)."""
        attachment_service.delete(g.membership, attachment_id)

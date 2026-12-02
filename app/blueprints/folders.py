from flask import g
from flask.views import MethodView
from flask_smorest import Blueprint

from app.auth import require_auth, require_member
from app.schemas import (
    AttachmentListArgsSchema,
    AttachmentPageSchema,
    FolderCreateSchema,
    FolderListSchema,
    FolderSchema,
    FolderUpdateSchema,
)
from app.services import folder_service

blp = Blueprint("folders", __name__, url_prefix="/api/v1/conversations", description="Folders for files")

SECURITY = [{"bearerAuth": []}]


@blp.route("/<uuid:conversation_id>/folders")
class Folders(MethodView):
    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.response(200, FolderListSchema)
    def get(self, conversation_id):
        """All folders of the conversation with their file counts, ordered by name."""
        return folder_service.list_all(conversation_id)

    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.arguments(FolderCreateSchema)
    @blp.response(201, FolderSchema)
    def post(self, data, conversation_id):
        """Create a folder. Any member may. Names are unique per conversation, ignoring case (409)."""
        return folder_service.create(g.membership, data["name"])


@blp.route("/<uuid:conversation_id>/folders/<uuid:folder_id>")
class FolderDetail(MethodView):
    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.arguments(FolderUpdateSchema)
    @blp.response(200, FolderSchema)
    def patch(self, data, conversation_id, folder_id):
        """Rename a folder. Any member may."""
        return folder_service.rename(g.membership, folder_id, data["name"])

    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.response(204)
    def delete(self, conversation_id, folder_id):
        """Delete an empty folder. Any member may. 409 while it still holds files."""
        folder_service.delete(g.membership, folder_id)


@blp.route("/<uuid:conversation_id>/folders/<uuid:folder_id>/attachments")
class FolderAttachments(MethodView):
    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.arguments(AttachmentListArgsSchema, location="query")
    @blp.response(200, AttachmentPageSchema)
    def get(self, args, conversation_id, folder_id):
        """The files in a folder, newest first, with download URLs (cursor pagination)."""
        return folder_service.list_files(g.membership, folder_id, args["limit"], args.get("cursor"))

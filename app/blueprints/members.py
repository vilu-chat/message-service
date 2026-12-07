from flask import g
from flask.views import MethodView
from flask_smorest import Blueprint

from app.auth import require_auth, require_member
from app.schemas import MemberAddSchema, MemberListSchema, MemberRoleUpdateSchema, MemberSchema
from app.services import membership_service

blp = Blueprint("members", __name__, url_prefix="/api/v1/conversations", description="Members and roles")

SECURITY = [{"bearerAuth": []}]


@blp.route("/<uuid:conversation_id>/members")
class MemberCollection(MethodView):
    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.arguments(MemberAddSchema)
    @blp.response(200, MemberListSchema)
    def post(self, data, conversation_id):
        """Add users to a group. Any member may; users who are already active are skipped. 409 when the group would exceed its member limit, or with user_deleted for a deleted account."""
        return {"items": membership_service.add_members(g.membership, data["user_ids"])}


@blp.route("/<uuid:conversation_id>/members/<uuid:user_id>")
class MemberDetail(MethodView):
    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.arguments(MemberRoleUpdateSchema)
    @blp.response(200, MemberSchema)
    def patch(self, data, conversation_id, user_id):
        """Promote an active member to admin. Only admins may (403); the caller stays admin."""
        return membership_service.promote_to_admin(g.membership, user_id)

    @require_auth
    @require_member
    @blp.doc(security=SECURITY)
    @blp.response(204)
    def delete(self, conversation_id, user_id):
        """Leave a group (yourself) or, as an admin, remove a plain member. 409 for the last admin leaving while others remain; the last member leaving soft-deletes the group."""
        membership_service.remove_member(g.membership, user_id)

import json

from flask_migrate import downgrade, upgrade
from sqlalchemy import text

from tests.conftest import ANNA, BOB


def test_0005_gives_old_rows_an_id_and_marks_them_handled(app):
    from app.extensions import db

    with app.app_context():
        downgrade(revision="0004")
        try:
            for aggregate_id, event_type in [(ANNA, "message.created"), (BOB, "conversation.created")]:
                db.session.execute(
                    text(
                        "INSERT INTO outbox_events (aggregate_id, event_type, payload) "
                        "VALUES (:id, :type, CAST(:payload AS jsonb))"
                    ),
                    {"id": aggregate_id, "type": event_type, "payload": json.dumps({"old": True})},
                )
            db.session.commit()
        finally:
            db.session.remove()  # the migration needs the table lock
            upgrade()

        rows = db.session.execute(text("SELECT event_id, payload, published_at FROM outbox_events ORDER BY id")).all()

    first, second = rows
    assert first.event_id and second.event_id and first.event_id != second.event_id
    assert first.payload == {"old": True}  # left alone
    # Stale real-time events must not be shown to users as new ones when the relay starts.
    assert first.published_at is not None and second.published_at is not None

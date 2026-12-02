"""Opaque keyset cursors: a timestamp plus an ID, base64 of a small JSON list."""

import base64
import binascii
import json
import uuid
from datetime import datetime

from app.errors import InvalidRequestError


def encode_cursor(timestamp: datetime, item_id: uuid.UUID) -> str:
    raw = json.dumps([timestamp.isoformat(), str(item_id)])
    return base64.urlsafe_b64encode(raw.encode()).decode()


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        timestamp_text, id_text = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        timestamp = datetime.fromisoformat(timestamp_text)
        if timestamp.tzinfo is None:
            raise ValueError("naive timestamp")
        return timestamp, uuid.UUID(id_text)
    except (ValueError, TypeError, binascii.Error, UnicodeError):
        raise InvalidRequestError("Invalid cursor.") from None

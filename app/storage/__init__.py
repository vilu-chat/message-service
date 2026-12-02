from flask import current_app

from app.errors import StorageUnavailableError


def get_storage(*, required: bool = True):
    """The Storage for this app. With required=True, 503 when file storage is not configured."""
    storage = current_app.extensions["storage"]
    if required and not storage.configured:
        raise StorageUnavailableError("File storage is not configured.")
    return storage if storage.configured else None

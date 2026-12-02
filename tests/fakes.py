from app.storage.s3 import StoredObject


class FakeStorage:
    """In-memory stand-in for app.storage.s3.Storage: same methods, no network.

    Tests act as the browser with `put()`, which is what a PUT to the presigned URL would do.
    """

    configured = True
    upload_ttl = 300
    download_ttl = 600

    def __init__(self) -> None:
        self.objects: dict[str, StoredObject] = {}
        self.deleted: list[str] = []

    def put(self, key: str, size: int, content_type: str) -> None:
        self.objects[key] = StoredObject(size=size, content_type=content_type)

    def presigned_put(self, key: str, content_type: str) -> str:
        return f"https://files.test/{key}?put&type={content_type}"

    def presigned_get(self, key: str, file_name: str, *, inline: bool) -> str:
        return f"https://files.test/{key}?get&inline={int(inline)}&name={file_name}"

    def head(self, key: str) -> StoredObject | None:
        return self.objects.get(key)

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)
        self.deleted.append(key)

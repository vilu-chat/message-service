"""Object storage through the S3 API (RustFS, or any S3-compatible store).

Two clients on purpose:
  * the public one only SIGNS URLs. A presigned URL is bound to the host it was signed for, so it
    must use the address browsers reach (for example https://files.example.com). Signing is a
    local computation; this client never makes a request.
  * the internal one makes the real calls (HEAD, DELETE), usually over the cluster network.

RustFS only supports path-style addressing, hence addressing_style="path".
"""

import logging
from dataclasses import dataclass
from urllib.parse import quote

import boto3
from botocore.client import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StoredObject:
    size: int
    content_type: str


class StorageError(Exception):
    """The storage backend could not be reached or answered with an unexpected error."""


def content_disposition(file_name: str, inline: bool) -> str:
    """A Content-Disposition value that is safe for any file name (RFC 6266 / 5987)."""
    ascii_name = file_name.encode("ascii", "replace").decode().replace("?", "_")
    ascii_name = ascii_name.replace('"', "'").replace("\\", "_")
    kind = "inline" if inline else "attachment"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(file_name, safe='')}"


class Storage:
    def __init__(self, config) -> None:
        self.bucket = config["STORAGE_BUCKET_ATTACHMENTS"]
        self.upload_ttl = config["UPLOAD_URL_TTL_SECONDS"]
        self.download_ttl = config["DOWNLOAD_URL_TTL_SECONDS"]
        self.configured = bool(
            config["STORAGE_ENDPOINT_PUBLIC"] and config["STORAGE_ACCESS_KEY"] and config["STORAGE_SECRET_KEY"]
        )
        self._config = config
        self._public = None
        self._internal = None

    def _client(self, endpoint: str):
        return boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=self._config["STORAGE_ACCESS_KEY"],
            aws_secret_access_key=self._config["STORAGE_SECRET_KEY"],
            region_name=self._config["STORAGE_REGION"],
            config=BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=3,
                read_timeout=10,
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        )

    @property
    def public(self):
        if self._public is None:
            self._public = self._client(self._config["STORAGE_ENDPOINT_PUBLIC"])
        return self._public

    @property
    def internal(self):
        if self._internal is None:
            self._internal = self._client(self._config["STORAGE_ENDPOINT_INTERNAL"])
        return self._internal

    def presigned_put(self, key: str, content_type: str) -> str:
        """The browser must send exactly this Content-Type, or the signature does not match."""
        return self.public.generate_presigned_url(
            "put_object",
            Params={"Bucket": self.bucket, "Key": key, "ContentType": content_type},
            ExpiresIn=self.upload_ttl,
        )

    def presigned_get(self, key: str, file_name: str, *, inline: bool) -> str:
        return self.public.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": self.bucket,
                "Key": key,
                "ResponseContentDisposition": content_disposition(file_name, inline),
            },
            ExpiresIn=self.download_ttl,
        )

    def head(self, key: str) -> StoredObject | None:
        """The stored object's size and type, or None when it does not exist."""
        try:
            response = self.internal.head_object(Bucket=self.bucket, Key=key)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
                return None
            raise StorageError(str(error)) from error
        except BotoCoreError as error:
            raise StorageError(str(error)) from error
        return StoredObject(size=response["ContentLength"], content_type=response.get("ContentType", ""))

    def delete(self, key: str) -> None:
        """Best effort: a failure is logged, never raised (a leftover object is only wasted space)."""
        try:
            self.internal.delete_object(Bucket=self.bucket, Key=key)
        except (ClientError, BotoCoreError):
            logger.warning("Could not delete object %s from storage", key, exc_info=True)

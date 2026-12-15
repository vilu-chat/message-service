import os


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Environment variable {name} is required")
    return value


class Config:
    """All settings come from environment variables, read when the object is created."""

    def __init__(self) -> None:
        self.SQLALCHEMY_DATABASE_URI = _required("SQLALCHEMY_DATABASE_URI")
        # Each gunicorn worker has its own pool (design: 3 + 2 overflow per worker).
        self.SQLALCHEMY_ENGINE_OPTIONS = {
            # An unreachable database must fail quickly: the consumer cannot answer RabbitMQ's
            # heartbeats while a connection attempt hangs.
            "connect_args": {"connect_timeout": 10},
            "pool_size": int(os.environ.get("DB_POOL_SIZE", "3")),
            "max_overflow": int(os.environ.get("DB_MAX_OVERFLOW", "2")),
        }

        self.KEYCLOAK_ISSUER = _required("KEYCLOAK_ISSUER")
        self.KEYCLOAK_JWKS_URL = _required("KEYCLOAK_JWKS_URL")
        self.KEYCLOAK_AUDIENCE = _required("KEYCLOAK_AUDIENCE")

        # Comma-separated exact origins allowed to call /api/* from a browser, for example
        # "https://app.example.com". Empty (default): no CORS headers (same-origin setups).
        self.CORS_ALLOWED_ORIGINS = [
            origin.strip()
            for origin in os.environ.get("CORS_ALLOWED_ORIGINS", "").split(",")
            if origin.strip()
        ]

        # File storage (RustFS or any S3-compatible store). Optional: without it, folders and message
        # text work, and everything that needs a file answers 503.
        # PUBLIC is the address browsers use (presigned URLs are signed for it). INTERNAL is what this
        # service itself calls (HEAD and DELETE); it defaults to PUBLIC.
        self.STORAGE_ENDPOINT_PUBLIC = os.environ.get("STORAGE_ENDPOINT_PUBLIC", "").rstrip("/")
        self.STORAGE_ENDPOINT_INTERNAL = (
            os.environ.get("STORAGE_ENDPOINT_INTERNAL", "").rstrip("/") or self.STORAGE_ENDPOINT_PUBLIC
        )
        self.STORAGE_ACCESS_KEY = os.environ.get("STORAGE_ACCESS_KEY", "")
        self.STORAGE_SECRET_KEY = os.environ.get("STORAGE_SECRET_KEY", "")
        self.STORAGE_REGION = os.environ.get("STORAGE_REGION", "us-east-1")  # S3 needs one; RustFS ignores it
        self.STORAGE_BUCKET_ATTACHMENTS = os.environ.get("STORAGE_BUCKET_ATTACHMENTS", "attachments")

        # Limits and lifetimes.
        self.ATTACHMENT_MAX_BYTES = int(os.environ.get("ATTACHMENT_MAX_BYTES", str(25 * 1024 * 1024)))
        self.CONVERSATION_QUOTA_BYTES = int(os.environ.get("CONVERSATION_QUOTA_BYTES", str(500 * 1024 * 1024)))
        self.FOLDERS_PER_CONVERSATION = int(os.environ.get("FOLDERS_PER_CONVERSATION", "100"))
        self.UPLOAD_URL_TTL_SECONDS = int(os.environ.get("UPLOAD_URL_TTL_SECONDS", "300"))
        self.DOWNLOAD_URL_TTL_SECONDS = int(os.environ.get("DOWNLOAD_URL_TTL_SECONDS", "600"))

        # RabbitMQ. Only the consumer and the relay need it: the web app never connects, so it starts and
        # serves without it.
        self.RABBITMQ_URL = os.environ.get("RABBITMQ_URL", "")
        self.RELAY_POLL_INTERVAL_SECONDS = float(os.environ.get("RELAY_POLL_INTERVAL_SECONDS", "1"))

        # flask-smorest: OpenAPI spec at /openapi.json, Swagger UI at /docs
        self.API_TITLE = "Message Service"
        self.API_VERSION = "v1"
        self.OPENAPI_VERSION = "3.0.3"
        self.OPENAPI_URL_PREFIX = "/"
        self.OPENAPI_JSON_PATH = "openapi.json"
        self.OPENAPI_SWAGGER_UI_PATH = "/docs"
        self.OPENAPI_SWAGGER_UI_URL = "https://cdn.jsdelivr.net/npm/swagger-ui-dist/"

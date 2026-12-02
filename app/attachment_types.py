"""Which content types the chat shows inline. Everything else is a downloadable file card."""

# No SVG: it can carry scripts.
INLINE_IMAGE_TYPES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})


def is_inline_image(content_type: str) -> bool:
    return content_type.lower() in INLINE_IMAGE_TYPES


def message_kind(content_types: list[str]) -> str:
    """text without files, image when every file is an inline image, otherwise file."""
    if not content_types:
        return "text"
    return "image" if all(is_inline_image(t) for t in content_types) else "file"

import pytest

from app.attachment_types import is_inline_image, message_kind


@pytest.mark.parametrize("content_type", ["image/jpeg", "image/png", "image/gif", "image/webp", "IMAGE/PNG"])
def test_inline_images(content_type):
    assert is_inline_image(content_type)


@pytest.mark.parametrize("content_type", ["image/svg+xml", "application/pdf", "text/plain", "text/html", ""])
def test_not_inline(content_type):
    assert not is_inline_image(content_type)


def test_message_kind():
    assert message_kind([]) == "text"
    assert message_kind(["image/png", "image/jpeg"]) == "image"
    assert message_kind(["application/pdf"]) == "file"
    assert message_kind(["image/png", "application/pdf"]) == "file"  # one non-image makes it a file message

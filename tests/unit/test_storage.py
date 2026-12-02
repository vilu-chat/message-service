from urllib.parse import parse_qs, urlparse

import pytest

from app.storage.s3 import Storage, content_disposition


def make_storage(**overrides):
    config = {
        "STORAGE_ENDPOINT_PUBLIC": "https://files.example.test",
        "STORAGE_ENDPOINT_INTERNAL": "http://rustfs:9000",
        "STORAGE_ACCESS_KEY": "test-access",
        "STORAGE_SECRET_KEY": "test-secret",
        "STORAGE_REGION": "us-east-1",
        "STORAGE_BUCKET_ATTACHMENTS": "attachments",
        "UPLOAD_URL_TTL_SECONDS": 300,
        "DOWNLOAD_URL_TTL_SECONDS": 600,
        **overrides,
    }
    return Storage(config)


def test_presigned_urls_use_the_public_address_and_path_style():
    # Signing is local: no network is touched, so this runs without any storage server.
    storage = make_storage()
    put = urlparse(storage.presigned_put("attachments/c/u/k", "image/png"))
    assert (put.scheme, put.netloc) == ("https", "files.example.test")  # not the internal address
    assert put.path == "/attachments/attachments/c/u/k"  # path-style: /<bucket>/<key>
    query = parse_qs(put.query)
    assert query["X-Amz-Expires"] == ["300"]
    assert "X-Amz-Signature" in query
    assert "content-type" in query["X-Amz-SignedHeaders"][0]  # the Content-Type is part of the signature


def test_presigned_get_sets_the_disposition_and_expiry():
    storage = make_storage()
    url = urlparse(storage.presigned_get("attachments/c/u/k", "report.pdf", inline=False))
    query = parse_qs(url.query)
    assert query["X-Amz-Expires"] == ["600"]
    assert query["response-content-disposition"][0].startswith("attachment;")


def test_inline_disposition_for_images():
    assert content_disposition("a.png", inline=True).startswith("inline;")


def test_disposition_is_safe_for_odd_file_names():
    value = content_disposition('we"ird\\name å.txt', inline=False)
    assert '"we\'ird_name _.txt"' in value  # quote, backslash and non-ASCII are neutralized in the plain name
    assert "filename*=UTF-8''we%22ird%5Cname%20%C3%A5.txt" in value  # the real name, percent-encoded
    assert "\n" not in value and "\r" not in value


@pytest.mark.parametrize(
    "overrides, configured",
    [
        ({}, True),
        ({"STORAGE_ENDPOINT_PUBLIC": ""}, False),
        ({"STORAGE_ACCESS_KEY": ""}, False),
        ({"STORAGE_SECRET_KEY": ""}, False),
    ],
)
def test_configured_needs_endpoint_and_keys(overrides, configured):
    assert make_storage(**overrides).configured is configured

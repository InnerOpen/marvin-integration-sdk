"""The helpers beside ``HttpHelper``: response headers, Retry-After, multipart bodies and image sniffing."""

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest

from marvin_integration_sdk import Response
from marvin_integration_sdk import http as sdk_http
from marvin_integration_sdk.http import FormPart, encode_multipart, header, retry_after, safe_filename
from marvin_integration_sdk.media import sniff_image


def test_header_ignores_case_and_blanks():
    resp = Response(200, {"Content-TYPE": " image/png "})
    assert header(resp, "content-type") == "image/png"
    assert header(resp, "x-missing") == ""


@pytest.mark.parametrize(("value", "seconds"), [("30", 30.0), ("0", 0.0), ("-5", 0.0), ("1.5", 1.5), ("soon", None), ("", None)])
def test_retry_after_delta_seconds(value, seconds):
    assert retry_after(Response(429, {"retry-after": value})) == seconds


def test_retry_after_reads_an_http_date():
    later = format_datetime(datetime.now(UTC) + timedelta(seconds=120), usegmt=True)
    assert 100 < retry_after(Response(429, {"Retry-After": later})) <= 120
    assert retry_after(Response(429)) is None


def test_multipart_writes_the_parts_in_order_with_only_the_headers_given():
    body, content_type = encode_multipart(
        [
            FormPart("note", "alt ✓"),
            FormPart("file", b"\x00\x01", filename="a.png", content_type="image/png"),
            FormPart("j", "{}", content_type="a/j"),
        ]
    )
    b = content_type.split("boundary=")[1]
    assert content_type == f"multipart/form-data; boundary={b}"
    assert body == (
        f'--{b}\r\nContent-Disposition: form-data; name="note"\r\n\r\nalt ✓\r\n'.encode()
        + f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="a.png"\r\nContent-Type: image/png\r\n\r\n'.encode()
        + b"\x00\x01\r\n"
        + f'--{b}\r\nContent-Disposition: form-data; name="j"\r\nContent-Type: a/j\r\n\r\n{{}}\r\n--{b}--\r\n'.encode()
    )


def test_the_boundary_is_never_inside_the_data(monkeypatch):
    drawn = iter(["a" * 32, "b" * 32])

    class Fixed:
        def __init__(self):
            self.hex = next(drawn)

    monkeypatch.setattr(sdk_http.uuid, "uuid4", Fixed)
    _body, content_type = encode_multipart([FormPart("file", b"marvin-" + b"a" * 32)])
    assert content_type.endswith("b" * 32)


def test_safe_filename():
    assert safe_filename('../a b\r\n".png') == "a_b_.png"
    assert safe_filename("...", "image") == "image"
    assert len(safe_filename("x" * 300)) == 100


@pytest.mark.parametrize(
    ("data", "mime"),
    [
        (b"\xff\xd8\xff\xe0", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n....", "image/png"),
        (b"GIF87a..", "image/gif"),
        (b"GIF89a..", "image/gif"),
        (b"GIF8 is not a signature", None),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
        (b"RIFF\x00\x00\x00\x00WAVE", None),
        (b"<html>", None),
        (b"", None),
    ],
)
def test_sniff_image(data, mime):
    assert sniff_image(data) == mime

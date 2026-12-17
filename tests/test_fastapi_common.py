import unittest

from starlette.requests import Request

from fastapi_app.common import ApiError, read_json, read_uploads


def request_with_body(body, content_type, content_length=None):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({
        "type": "http", "method": "POST", "path": "/", "query_string": b"",
        "headers": [
            (b"content-type", content_type.encode()),
            (b"content-length", str(len(body) if content_length is None else content_length).encode()),
        ],
    }, receive)


class SharedRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_non_string_json_fields(self):
        request = request_with_body(b'{"value":1}', "application/json")
        with self.assertRaises(ApiError) as error:
            await read_json(request)
        self.assertEqual((error.exception.status, error.exception.code), (400, "invalid_fields"))

    async def test_accepts_configured_array_fields(self):
        request = request_with_body(b'{"items":[{"name":"cotton"}]}', "application/json")
        self.assertEqual(await read_json(request, array_fields=("items",)), {"items": [{"name": "cotton"}]})

    async def test_reads_multiple_uploads(self):
        body = (
            b'--boundary\r\nContent-Disposition: form-data; name="file"; filename="one.txt"\r\n\r\none\r\n'
            b'--boundary\r\nContent-Disposition: form-data; name="file"; filename="two.pdf"\r\n\r\ntwo\r\n'
            b'--boundary--\r\n'
        )
        request = request_with_body(body, "multipart/form-data; boundary=boundary")
        self.assertEqual(
            await read_uploads(request),
            [("one.txt", "text/plain", b"one"), ("two.pdf", "application/pdf", b"two")],
        )

    async def test_rejects_oversized_upload_before_parsing(self):
        request = request_with_body(b"x", "multipart/form-data", 10 * 1024 * 1024 + 1)
        with self.assertRaises(ApiError) as error:
            await read_uploads(request)
        self.assertEqual((error.exception.status, error.exception.code), (413, "file_too_large"))

    async def test_rejects_incomplete_upload(self):
        request = request_with_body(b"x", "multipart/form-data", 2)
        with self.assertRaises(ApiError) as error:
            await read_uploads(request)
        self.assertEqual((error.exception.status, error.exception.code), (400, "incomplete_upload"))

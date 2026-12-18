import io
import unittest
from unittest.mock import patch

from fastapi import FastAPI, File, UploadFile
from fastapi.testclient import TestClient
from PIL import Image

from app import upload_checks
from app.upload_checks import UploadBodyLimit, UploadRejected, read_upload


class UploadFileTests(unittest.TestCase):
    def test_real_images_match_supported_extensions(self):
        for image_format, filename, suffix in (
            ("PNG", "C:\\incoming\\invoice.PNG", ".png"),
            ("JPEG", "invoice.jpeg", ".jpeg"),
            ("JPEG", "invoice.jpg", ".jpg"),
        ):
            with self.subTest(filename=filename):
                stream = io.BytesIO()
                Image.new("RGB", (5, 5), "white").save(stream, image_format)
                data = stream.getvalue()
                name, checked_suffix, contents = read_upload(filename, io.BytesIO(data))
                self.assertEqual(name, filename.rsplit("\\", 1)[-1])
                self.assertEqual(checked_suffix, suffix)
                self.assertEqual(contents, data)

    def test_pdf_header_preserves_suffix_with_long_name(self):
        name, suffix, data = read_upload("X" * 300 + ".PDF", io.BytesIO(b"%PDF-1.7\n"))
        self.assertEqual((len(name), name[-4:], suffix), (240, ".PDF", ".pdf"))
        self.assertEqual(data, b"%PDF-1.7\n")

    def test_rejects_empty_unsupported_and_mislabeled_uploads(self):
        for filename, contents, status in (
            ("empty.pdf", b"", 400),
            ("invoice.txt", b"invoice text", 415),
            ("invoice.pdf", b"invoice text", 415),
            ("invoice.jpeg", b"\x89PNG\r\n\x1a\n", 415),
        ):
            with self.subTest(filename=filename), self.assertRaises(UploadRejected) as error:
                read_upload(filename, io.BytesIO(contents))
            self.assertEqual(error.exception.status_code, status)

    def test_reads_only_one_byte_past_file_limit(self):
        stream = io.BytesIO(b"%PDF-" + b" " * 50)
        with patch.object(upload_checks, "MAX_UPLOAD_BYTES", 20), self.assertRaises(UploadRejected) as error:
            read_upload("invoice.pdf", stream)
        self.assertEqual(error.exception.status_code, 413)
        self.assertEqual(stream.tell(), 21)


class UploadBodyLimitTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.add_middleware(UploadBodyLimit)

        @app.post("/upload")
        async def upload(file: UploadFile = File()):
            return {"length": len(await file.read())}

        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_normal_multipart_body_reaches_endpoint(self):
        response = self.client.post("/upload", files={"file": ("invoice.pdf", b"%PDF-1.7\n")})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"length": 9})

    def test_preflight_rejects_oversized_declared_body(self):
        with patch.object(upload_checks, "MAX_REQUEST_BYTES", 256):
            response = self.client.post("/upload", files={"file": ("invoice.pdf", b"x" * 500)})
        self.assertEqual(response.status_code, 413)

    def test_preflight_rejects_oversized_stream_body(self):
        def chunks():
            yield b"a" * 200
            yield b"b" * 200

        with patch.object(upload_checks, "MAX_REQUEST_BYTES", 256):
            response = self.client.post("/upload", content=chunks())
        self.assertEqual(response.status_code, 413)


if __name__ == "__main__":
    unittest.main()

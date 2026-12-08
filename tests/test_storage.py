import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import storage


class _Response:
    def __init__(self, payload: bytes):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return self.payload


class SupabaseStorageTest(unittest.TestCase):
    def setUp(self):
        storage._ensure_private_bucket.cache_clear()
        self.config = {
            "backend": "supabase",
            "url": "https://projectref.supabase.co",
            "secret_key": "server-secret-test",
            "bucket": "chill-point-archives",
        }

    def tearDown(self):
        storage._ensure_private_bucket.cache_clear()

    def test_private_bucket_upload_download_and_delete(self):
        requests = []

        def fake_urlopen(request, timeout):
            requests.append(request)
            if request.method == "GET" and "/bucket/" in request.full_url:
                return _Response(json.dumps({"public": False}).encode())
            if request.method == "GET" and "/object/" in request.full_url:
                return _Response(b"archive-content")
            return _Response(b"{}")

        with patch("core.storage._secret_storage_section", return_value=self.config), patch(
            "core.storage.urlopen", side_effect=fake_urlopen
        ), tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage.put_archive_bytes(root, "object.pdf", b"archive-content", "application/pdf")
            self.assertEqual(storage.get_archive_bytes(root, "object.pdf"), b"archive-content")
            storage.delete_archive_bytes(root, "object.pdf")

        methods = [request.method for request in requests]
        self.assertEqual(methods, ["GET", "POST", "GET", "DELETE"])
        self.assertTrue(all("chill-point-archives" in request.full_url for request in requests))
        self.assertEqual(requests[1].headers["X-upsert"], "false")
        self.assertNotIn("server-secret-test", " ".join(request.full_url for request in requests))

    def test_public_bucket_is_refused(self):
        with patch("core.storage._secret_storage_section", return_value=self.config), patch(
            "core.storage.urlopen",
            return_value=_Response(json.dumps({"public": True}).encode()),
        ):
            with self.assertRaises(storage.ArchiveStorageError):
                storage.ensure_storage_ready()

    def test_missing_supabase_secret_fails_closed(self):
        with patch(
            "core.storage._secret_storage_section",
            return_value={"backend": "supabase", "url": "https://projectref.supabase.co"},
        ):
            with self.assertRaises(storage.ArchiveStorageError):
                storage.storage_config()


if __name__ == "__main__":
    unittest.main()

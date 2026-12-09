# SPDX-License-Identifier: MPL-2.0
"""Tests for the Application Center REST client (no network)."""

import io
import json
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_client.appcenter import AppCenterClient, AppCenterError  # noqa: E402


class _Response:
    def __init__(self, payload, status=200):
        self._body = json.dumps(payload).encode()
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class PayloadTests(unittest.TestCase):
    def test_install_uses_system_parameters_and_verified_spellings(self):
        calls = []

        class Stub(AppCenterClient):
            def _request(self, method, path, body=None):
                calls.append((method, path, body))
                return {"taskId": "t-1"}

        client = Stub("token")
        result = client.install("trim.seek", "1.3.2", install_volume_id=0,
                                data_volume_id=1)
        self.assertEqual(result, {"taskId": "t-1"})
        method, path, body = calls[0]
        self.assertEqual((method, path), ("POST", "/app-center/v1/install/task"))
        self.assertEqual(body["systemParameters"]["installVolumeID"], 0)
        self.assertEqual(body["systemParameters"]["dataVolumeId"], 1)
        self.assertNotIn("volumeID", body)
        self.assertEqual(body["customParameters"], [])
        self.assertEqual(body["packageType"], "cloud")
        self.assertTrue(body["systemParameters"]["immediateStart"])

    def test_remember_volume_and_lifecycle_bodies(self):
        calls = []

        class Stub(AppCenterClient):
            def _request(self, method, path, body=None):
                calls.append((method, path, body))
                return None

        client = Stub("token")
        client.remember_volume(1)
        client.stop_app("trim.seek")
        client.start_app("trim.seek")
        self.assertEqual(calls[0], ("POST", "/app-center/v1/common/remember-volume",
                                    {"volumeID": 1}))
        self.assertEqual(calls[1][2], {"appName": "trim.seek",
                                       "ignoreDependencies": True})
        self.assertEqual(calls[1][1], "/app-center/v1/stop/start")
        self.assertEqual(calls[2][1], "/app-center/v1/start/start")

    def test_download_payload_and_status_query(self):
        calls = []

        class Stub(AppCenterClient):
            def _request(self, method, path, body=None):
                calls.append((method, path, body))
                return {"downloadTaskId": "d-1"}

        client = Stub("token")
        self.assertEqual(client.download("trim.seek", "1.3.2", "177", volume_id=1), "d-1")
        client.download_status("d-1")
        self.assertEqual(calls[0], ("POST", "/app-center/v1/download/task", {
            "packageSourceType": "cloud", "appName": "trim.seek",
            "sourceID": "177", "version": "1.3.2", "volumeID": 1,
        }))
        self.assertEqual(calls[1], ("GET",
                                    "/app-center/v1/download/status?downloadTaskId=d-1",
                                    None))

    def test_list_query_is_encoded(self):
        calls = []

        class Stub(AppCenterClient):
            def _request(self, method, path, body=None):
                calls.append((method, path, body))
                return {}

        Stub("token").list_apps(page=2, limit=50)
        self.assertEqual(calls[0][1], "/app-center/v1/app/list?page=2&limit=50")


class ResponseTests(unittest.TestCase):
    def test_token_is_sent_as_cookie(self):
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["cookie"] = req.get_header("Cookie")
            seen["url"] = req.full_url
            return _Response({"code": 0, "data": {"total": 1}})

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            data = AppCenterClient("abc").installed()
        self.assertEqual(data, {"total": 1})
        self.assertEqual(seen["cookie"], "fnos-token=abc")

    def test_non_zero_code_raises_with_code(self):
        def fake_urlopen(req, timeout=None):
            return _Response({"code": 10208, "msg": "volume id is invalid"})

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(AppCenterError) as ctx:
                AppCenterClient("abc").install_status("t")
        self.assertEqual(ctx.exception.code, 10208)
        self.assertIn("volume", str(ctx.exception))

    def test_http_error_body_is_parsed(self):
        body = json.dumps({"code": 10030, "msg": "bad request"}).encode()

        def fake_urlopen(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {},
                                         io.BytesIO(body))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(AppCenterError) as ctx:
                AppCenterClient("abc").installed()
        self.assertEqual(ctx.exception.code, 10030)
        self.assertEqual(ctx.exception.status, 400)


if __name__ == "__main__":
    unittest.main()
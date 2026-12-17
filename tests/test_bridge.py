# SPDX-License-Identifier: MPL-2.0
import asyncio
import struct
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_bridge.protocol import (  # noqa: E402
    HttpHead,
    MessageAssembler,
    OP_PING,
    OP_TEXT,
    encode_frame,
    parse_rpc_request,
    parse_rpc_response,
    read_frame,
)
from fnos_bridge.proxy import (
    ConnectionAuth,
    _is_login_method,
    _netloc,
    _origin_allowed,
    SYNTHESIZE_ON_FAILURE,
    synthetic_release_verdict,
)
from fnos_bridge.providers import (
    BridgeState,
    NetworkProvider,
    ProviderRegistry,
    StorageProvider,
    SysinfoProvider,
    default_providers,
)


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_frame_roundtrip_masked_and_unmasked(self):
        payload = b'{"reqid":"1","req":"util.getSI"}'
        for mask in (False, True):
            reader = asyncio.StreamReader()
            reader.feed_data(encode_frame(OP_TEXT, payload, mask=mask))
            reader.feed_eof()
            frame = await read_frame(reader)
            self.assertIsNotNone(frame)
            self.assertEqual(frame.opcode, OP_TEXT)
            self.assertEqual(frame.payload, payload)

    async def test_invalid_control_frame_is_rejected(self):
        oversized = bytes([0x80 | OP_PING, 126]) + struct.pack("!H", 126) + b"x" * 126
        fragmented = encode_frame(OP_PING, b"x", fin=False)
        for data in (oversized, fragmented):
            reader = asyncio.StreamReader()
            reader.feed_data(data)
            reader.feed_eof()
            self.assertIsNone(await read_frame(reader))

    async def test_fragmented_message_reassembly(self):
        assembler = MessageAssembler()
        self.assertIsNone(
            assembler.feed(type("F", (), {"is_control": False, "opcode": OP_TEXT, "payload": b"a", "fin": False})())
        )
        result = assembler.feed(
            type("F", (), {"is_control": False, "opcode": 0, "payload": b"b", "fin": True})()
        )
        self.assertEqual(result, (OP_TEXT, b"ab"))

    async def test_signed_request_parsing(self):
        text = "A" * 44 + '{"reqid":"9","req":"stor.listStor"}'
        req = parse_rpc_request(text)
        self.assertEqual(req["req"], "stor.listStor")
        self.assertEqual(req["reqid"], "9")

    async def test_signed_response_parsing(self):
        text = "A" * 44 + '{"reqid":"9","result":"succ"}'
        resp = parse_rpc_response(text)
        self.assertEqual(resp["result"], "succ")

    async def test_http_head_rewrite(self):
        head = HttpHead(
            "HTTP/1.1 200 OK",
            [("Content-Length", "2"), ("Connection", "keep-alive"), ("Server", "nginx")],
        )
        out = head.without("connection", "keep-alive")
        out.append(("Connection", "close"))
        rendered = head.rendered(out).decode("latin-1")
        self.assertIn("Connection: close", rendered)
        self.assertNotIn("keep-alive", rendered)


class ProxyHelperTests(unittest.TestCase):
    def test_ipv6_netloc_is_bracketed(self):
        self.assertEqual(_netloc("::1", 5668), "[::1]:5668")
        self.assertEqual(_netloc("127.0.0.1", 5668), "127.0.0.1:5668")

    def test_origin_must_match_bridge_endpoint(self):
        self.assertTrue(_origin_allowed("http://127.0.0.1:5668", "127.0.0.1", 5668))
        self.assertTrue(_origin_allowed("http://localhost:5668", "127.0.0.1", 5668))
        self.assertTrue(_origin_allowed("http://[::1]:5668", "::1", 5668))
        self.assertFalse(_origin_allowed("http://evil.example:5668", "127.0.0.1", 5668))
        self.assertFalse(_origin_allowed("http://127.0.0.1:5666", "127.0.0.1", 5668))
        self.assertFalse(_origin_allowed("null", "127.0.0.1", 5668))

    def test_origin_matches_request_host_for_published_port(self):
        # In-container bridge behind `-p 5666:5668`: the browser may use a LAN
        # name, so same-origin is defined by Origin == Host.
        self.assertTrue(_origin_allowed(
            "http://nas.local:5666", "0.0.0.0", 5668, "nas.local:5666"))
        self.assertFalse(_origin_allowed(
            "http://evil.example:5666", "0.0.0.0", 5668, "nas.local:5666"))
        self.assertFalse(_origin_allowed(
            "http://nas.local:5667", "0.0.0.0", 5668, "nas.local:5666"))
        self.assertFalse(_origin_allowed(
            "null", "0.0.0.0", 5668, "nas.local:5666"))


ADMIN = {"uid": 1000, "admin": True, "authenticated": True}
USER = {"uid": 2000, "admin": False, "authenticated": True}

READY_STATS = {
    "ready": True,
    "error": "",
    "total": 8 * 1024**3,
    "free": 6 * 1024**3,
    "used": 2 * 1024**3,
    "read_only": False,
    "fstype": "xfs",
    "disk_type": "ssd",
    "fsid": 12345,
    "major_minor": "8:1",
}

MISSING_STATS = {
    "ready": False,
    "error": "No such file or directory",
    "total": 0,
    "free": 0,
    "used": 0,
    "read_only": False,
    "fstype": "",
    "disk_type": "unknown",
    "fsid": None,
    "major_minor": None,
}


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.stats = dict(READY_STATS)
        self.stats_patch = mock.patch(
            "fnos_bridge.providers.volume_stats",
            side_effect=lambda mount: dict(self.stats),
        )
        self.stats_patch.start()
        self.addCleanup(self.stats_patch.stop)
        self.state = BridgeState(
            virtual_volume=True,
            volume_name="vol1",
            volume_mount="/vol1",
        )

    def test_network_list_has_required_shape(self):
        replies = NetworkProvider().immediate(
            "appcgi.network.net.list",
            {"reqid": "1", "req": "appcgi.network.net.list"},
            self.state, context=ADMIN,
        )
        self.assertEqual(replies[0]["result"], "succ")
        ifs = replies[0]["data"]["net"]["ifs"]
        self.assertEqual(ifs[0]["name"], "eth0")
        self.assertIn("ipv4Addr", ifs[0])

    def test_storage_list_has_mounted_volume(self):
        replies = StorageProvider().immediate(
            "stor.listStor", {"reqid": "2", "req": "stor.listStor"}, self.state,
            context=ADMIN,
        )
        self.assertEqual(len(replies), 2)
        volume = replies[0]["array"][0]
        self.assertEqual(volume["storId"], 1)
        self.assertEqual(volume["mountpoint"], "/vol1")
        self.assertEqual(volume["mountPoint"], "/vol1")
        self.assertEqual(volume["tagStatus"], "mounted")
        self.assertEqual(volume["fssize"], 8 * 1024**3)
        self.assertIn("inSyncDisks", volume)
        self.assertIn("spareDisks", volume)

    def test_storage_transform_preserves_upstream_failure(self):
        failed = {"reqid": "x", "result": "fail", "errno": 1}
        patched = StorageProvider().transform(
            "stor.getUserStorage", {"reqid": "x"}, failed, self.state,
            context=ADMIN,
        )
        self.assertEqual(patched["result"], "fail")
        self.assertNotIn("stor", patched)

    def test_storage_general_reports_normal_volume(self):
        # The desktop status bar calls stor.general; the real backend marks
        # the bind-mounted directory as removed=1.
        replies = StorageProvider().immediate(
            "stor.general", {"reqid": "2a", "req": "stor.general"}, self.state,
            context=ADMIN,
        )
        entry = replies[0]["array"][0]
        self.assertEqual(entry["removed"], 0)
        self.assertEqual(entry["storId"], 1)
        self.assertEqual(entry["mountpoint"], "/vol1")
        self.assertEqual(entry["name"], "vol1")
        self.assertIn("fssize", entry)

    def test_storage_id_follows_mount_point(self):
        state = BridgeState(
            virtual_volume=True,
            volume_name="vol2",
            volume_id=2,
            volume_mount="/vol2",
            volume_size=1024**3,
        )
        volume = StorageProvider().immediate(
            "stor.listStor", {"reqid": "2b", "req": "stor.listStor"}, state,
            context=ADMIN,
        )[0]["array"][0]
        self.assertEqual(volume["storId"], 2)
        self.assertEqual(volume["mountpoint"], "/vol2")

    def test_calc_space_contains_virtual_volume(self):
        patched = StorageProvider().transform(
            "stor.calcSpace",
            {"reqid": "3"},
            {"result": "succ", "fssizeSys": 100, "frsizeSys": 50},
            self.state, context=ADMIN,
        )
        self.assertEqual(patched["result"], "succ")
        self.assertEqual(patched["storTotal"], 1)
        self.assertEqual(patched["fssizeStor"], 8 * 1024**3)
        self.assertEqual(patched["frsizeStor"], 6 * 1024**3)
        self.assertEqual(patched["SSD"], 1)
        self.assertEqual(patched["HDD"], 0)
        # The UI uses this as an i18n key (deviceInformation.ssd/.hdd); an
        # empty value would render the raw "tips.unknown" literal.
        self.assertEqual(patched["sysDiskType"], "ssd")
        self.assertEqual(patched["data"]["sysDiskType"], "ssd")

    def test_calc_space_reports_real_system_partition_capacity(self):
        patched = StorageProvider().transform(
            "stor.calcSpace", {"reqid": "3c"},
            {"result": "succ", "fssizeSys": 0, "frsizeSys": 0},
            self.state, context=ADMIN,
        )
        # The native backend has no system disk inside the container; the
        # root filesystem is still real and must not be reported as 0 B.
        self.assertEqual(patched["fssizeSys"], 8 * 1024**3)
        self.assertEqual(patched["frsizeSys"], 6 * 1024**3)

    def test_calc_space_disk_type_ignores_missing_volumes(self):
        state = BridgeState(virtual_volume=True, volumes=[
            {"name": "vol1", "mount": "/vol1", "id": 1,
             "uuid": "11111111-1111-1111-1111-111111111111"},
            {"name": "vol2", "mount": "/vol2", "id": 2,
             "uuid": "22222222-2222-2222-2222-222222222222"},
        ])
        stats = {"/vol1": dict(MISSING_STATS),
                 "/vol2": dict(READY_STATS, disk_type="hdd")}
        self.stats_patch.stop()
        with mock.patch("fnos_bridge.providers.volume_stats",
                        side_effect=lambda mount: dict(
                            stats.get(mount, MISSING_STATS))):
            patched = StorageProvider().transform(
                "stor.calcSpace", {"reqid": "3b"}, {"result": "succ"}, state,
                context=ADMIN)
        # The first volume is not ready; the type comes from the ready one.
        self.assertEqual(patched["sysDiskType"], "hdd")

    def test_hardware_info_is_completed(self):
        response = {
            "result": "succ",
            "data": {
                "mem": {"num": 0, "total": 1, "frequency": 0, "type": "", "vendor": ""},
                "sysdisk": {"size": 0, "model": "Unknown", "protocol": "Unknown", "serialNumber": "Unknown"},
            },
        }
        patched = SysinfoProvider().transform(
            "appcgi.sysinfo.getHardwareInfo", {"reqid": "4"}, response,
            self.state, context=ADMIN,
        )
        self.assertEqual(patched["data"]["mem"]["type"], "DDR5")
        self.assertGreater(patched["data"]["sysdisk"]["size"], 0)
        self.assertNotEqual(patched["data"]["sysdisk"]["model"], "Unknown")

    def test_registry_routes_immediate_and_transform(self):
        registry = ProviderRegistry(default_providers(self.state))
        immediate = registry.immediate(
            "stor.listStor", {"reqid": "5", "req": "stor.listStor"}, self.state,
            context=ADMIN,
        )
        self.assertIsNotNone(immediate)
        transformed = registry.transform(
            "stor.calcSpace", {"reqid": "6"}, {"result": "succ"}, self.state,
            context=ADMIN,
        )
        self.assertEqual(transformed["storTotal"], 1)

    def test_missing_mount_is_reported_not_ready(self):
        self.stats = dict(MISSING_STATS)
        replies = StorageProvider().immediate(
            "stor.general", {"reqid": "6a", "req": "stor.general"}, self.state,
            context=ADMIN,
        )
        entry = replies[0]["array"][0]
        self.assertEqual(entry["removed"], 1)
        self.assertEqual(entry["tagStatus"], "notReady")
        transformed = StorageProvider().transform(
            "stor.getUserStorage", {"reqid": "6b"},
            {"result": "succ", "stor": []}, self.state, context=ADMIN,
        )
        self.assertEqual(transformed["stor"][0]["state"], "notReady")
        self.assertEqual(transformed["stor"][0]["total"], 0)

    def test_capacity_is_not_double_counted_for_shared_filesystem(self):
        state = BridgeState(
            virtual_volume=True,
            volumes=[
                {"name": "vol1", "mount": "/vol1", "id": 1,
                 "uuid": "11111111-1111-1111-1111-111111111111"},
                {"name": "vol2", "mount": "/vol2", "id": 2,
                 "uuid": "22222222-2222-2222-2222-222222222222"},
            ],
        )
        patched = StorageProvider().transform(
            "stor.calcSpace", {"reqid": "6c"},
            {"result": "succ", "data": {}}, state, context=ADMIN,
        )
        self.assertEqual(patched["storTotal"], 2)
        self.assertEqual(patched["fssizeStor"], 8 * 1024**3)
        self.assertEqual(patched["frsizeStor"], 6 * 1024**3)

    def test_immediate_replies_require_authorization(self):
        registry = ProviderRegistry(default_providers(self.state))
        self.assertIsNone(registry.immediate(
            "stor.listStor", {"reqid": "6d"}, self.state, authorized=False))
        self.assertIsNotNone(registry.immediate(
            "stor.listStor", {"reqid": "6e"}, self.state, authorized=True,
            context=ADMIN))

    def test_storage_provider_inactive_without_flag(self):
        state = BridgeState(virtual_volume=False)
        self.assertIsNone(
            StorageProvider().immediate("stor.listStor", {"reqid": "7"}, state,
                                       context=ADMIN)
        )

    def test_virtual_volume_is_enabled_by_default(self):
        state = BridgeState()
        self.assertTrue(state.virtual_volume)
        self.assertIsNotNone(
            StorageProvider().immediate("stor.listStor", {"reqid": "8"}, state,
                                       context=ADMIN)
        )

    def test_cli_enables_virtual_volume_by_default(self):
        from fnos_container.cli import build_parser

        parser = build_parser()
        args = parser.parse_args(["bridge", "--upstream-port", "5666"])
        self.assertTrue(args.virtual_volume)
        args = parser.parse_args(
            ["bridge", "--upstream-port", "5666", "--no-virtual-volume"]
        )
        self.assertFalse(args.virtual_volume)

    def test_non_admin_does_not_get_system_volume_list(self):
        registry = ProviderRegistry(default_providers(self.state))
        for method in ("stor.listStor", "stor.state", "stor.state2",
                       "stor.general", "stor.getStorGeneral"):
            self.assertIsNone(
                registry.immediate(method, {"reqid": "u1"}, self.state,
                                   authorized=True, context=USER),
                method,
            )

    def test_unknown_subject_gets_no_synthetic_user_storage(self):
        response = {"result": "succ", "stor": []}
        patched = StorageProvider().transform(
            "stor.getUserStorage", {"reqid": "u2"}, response, self.state,
            context={"uid": None, "admin": False},
        )
        self.assertIs(patched, response)
        self.assertNotIn("stor", patched.get("data", {}))

    def test_user_storage_only_contains_volumes_owned_by_subject(self):
        state = BridgeState(
            virtual_volume=True,
            volumes=[
                {"name": "vol1", "mount": "/vol1", "id": 1,
                 "uuid": "11111111-1111-1111-1111-111111111111"},
                {"name": "vol2", "mount": "/vol2", "id": 2,
                 "uuid": "22222222-2222-2222-2222-222222222222"},
            ],
        )

        class FakeStat:
            def __init__(self, uid, mode):
                self.st_uid = uid
                self.st_mode = mode

        import stat as stat_module

        def fake_stat(path):
            if path == "/vol1/2000":
                return FakeStat(2000, stat_module.S_IFDIR | 0o700)
            raise FileNotFoundError(path)

        with mock.patch("fnos_bridge.providers.os.lstat",
                        side_effect=fake_stat):
            patched = StorageProvider().transform(
                "stor.getUserStorage", {"reqid": "u3"},
                {"result": "succ", "stor": []}, state, context=USER,
            )
        ids = [entry["id"] for entry in patched["stor"]]
        self.assertEqual(ids, [1])
        self.assertEqual(patched["data"]["stor"][0]["mountPoint"], "/vol1")

    def test_user_storage_capacity_in_settings(self):
        with mock.patch("fnos_bridge.providers.volume_stats",
                        return_value={"ready": True, "total": 8192, "free": 2048}):
            reply = StorageProvider().transform(
                "stor.getUserStorage", {"reqid": "size"},
                {"result": "succ", "stor": []}, self.state, context={"admin": True},
            )
        row = reply["stor"][0]
        self.assertEqual((row["fssize"], row["frsize"]), (8192, 2048))

    def test_user_storage_requires_directory_owner_match(self):
        import stat as stat_module

        def fake_stat_dir(path):
            return type("S", (), {"st_uid": 9999,
                                  "st_mode": stat_module.S_IFDIR | 0o700})()

        with mock.patch("fnos_bridge.providers.os.lstat",
                        side_effect=fake_stat_dir):
            patched = StorageProvider().transform(
                "stor.getUserStorage", {"reqid": "u4"},
                {"result": "succ", "stor": []}, self.state, context=USER,
            )
        self.assertEqual(patched.get("stor"), [])
        self.assertNotIn("/vol1", [entry.get("mountPoint")
                                   for entry in patched.get("stor", [])])

    def test_failed_upstream_array_is_not_replaced(self):
        failed = {"reqid": "f1", "result": "fail", "errno": 65534,
                  "array": [{"storId": 1}]}
        patched = StorageProvider().transform(
            "stor.listStor", {"reqid": "f1"}, failed, self.state,
            context=ADMIN,
        )
        self.assertEqual(patched["result"], "fail")
        self.assertEqual(patched["array"], [{"storId": 1}])


class AuthRegressionTests(unittest.TestCase):
    def test_login_method_matching_is_exact(self):
        self.assertTrue(_is_login_method("user.login"))
        self.assertTrue(_is_login_method("user.2fa.loginVerify"))
        self.assertFalse(_is_login_method("evil.login"))
        self.assertFalse(_is_login_method("user.fakeVerify"))
        self.assertFalse(_is_login_method("stor.listStor"))

    def test_concurrent_success_is_not_login_proof(self):
        from fnos_bridge.proxy import encrypted_login_verdict

        auth = ConnectionAuth(login_pending=True)
        response = {"reqid": "known", "result": "succ"}
        # The bridge knows this reqid, so it is some other request's success.
        self.assertIsNone(encrypted_login_verdict(response, "known", ("x", {}, False), auth))
        self.assertFalse(auth.authenticated)

    def test_login_requires_encrypted_payload(self):
        from fnos_bridge.proxy import encrypted_login_verdict

        auth = ConnectionAuth(login_pending=True)
        verbose = {"reqid": "unknown", "result": "succ"}
        self.assertIsNone(encrypted_login_verdict(verbose, "unknown", None, auth))
        with_aes = {"reqid": "unknown", "result": "succ", "aes": "ciphertext"}
        self.assertEqual(
            encrypted_login_verdict(with_aes, "unknown", None, auth), "succ")

    def test_login_failure_is_consumed(self):
        from fnos_bridge.proxy import encrypted_login_verdict

        auth = ConnectionAuth(login_pending=True)
        verdict = encrypted_login_verdict(
            {"reqid": "unknown", "result": "fail", "errno": 131072},
            "unknown", None, auth,
        )
        self.assertEqual(verdict, "fail")

    def test_identity_learning_ignores_absence(self):
        auth = ConnectionAuth()
        auth.learn_identity({"result": "succ", "data": {}})
        self.assertIsNone(auth.uid)
        self.assertIsNone(auth.admin)
        auth.learn_identity({"result": "succ", "data": {"uid": 1000,
                                                        "admin": True}})
        self.assertEqual(auth.uid, 1000)
        self.assertTrue(auth.admin)

    def test_identity_learning_handles_userinfo_wrapper(self):
        # fnOS user.info returns the visible subject as a top-level
        # userInfo, and some variants nest it under data.
        auth = ConnectionAuth(authenticated=True)
        auth.learn_identity({"result": "succ",
                             "userInfo": {"uid": 1000, "isAdmin": True}})
        self.assertEqual(auth.uid, 1000)
        self.assertTrue(auth.admin)
        nested = ConnectionAuth(authenticated=True)
        nested.learn_identity({"result": "succ",
                               "data": {"userInfo": {"uid": 2000,
                                                     "isAdmin": 0}}})
        self.assertEqual(nested.uid, 2000)
        self.assertFalse(nested.admin)

    def test_is_admin_response_supplies_admin_flag(self):
        auth = ConnectionAuth(authenticated=True)
        auth.learn_identity({"result": "succ", "admin": True})
        self.assertTrue(auth.admin)

    def test_logout_clears_identity_and_session(self):
        auth = ConnectionAuth(authenticated=True, uid=1000, admin=True)
        auth.reset()
        self.assertFalse(auth.authorized())
        self.assertIsNone(auth.uid)
        self.assertIsNone(auth.admin)


class _CaptureWriter:
    def __init__(self):
        self.blobs = []

    def write(self, data):
        self.blobs.append(bytes(data))

    async def drain(self):
        pass


async def _decode_frames(blobs):
    frames = []
    for blob in blobs:
        reader = asyncio.StreamReader()
        reader.feed_data(blob)
        reader.feed_eof()
        frame = await read_frame(reader)
        if frame is not None:
            frames.append(frame)
    return frames


class PumpTests(unittest.IsolatedAsyncioTestCase):
    """End-to-end pump test with a scripted upstream, no network needed."""

    def _proxy(self):
        from fnos_bridge.proxy import BridgeProxy
        state = BridgeState(
            virtual_volume=True,
            volume_name="vol1",
            volume_mount="/vol1",
        )
        return BridgeProxy(
            "127.0.0.1", 0, "127.0.0.1", 0,
            ProviderRegistry(default_providers(state)), state,
        )

    def _pending(self, method="stor.listStor", synthetic=None):
        return {
            "5": {
                "method": method,
                "request": {"reqid": "5", "req": method},
                "synthetic": synthetic if synthetic is not None
                             else [{"reqid": "5", "result": "succ",
                                    "marker": "synthetic"}],
                "sent": False,
            }
        }

    async def _run_upstream(self, proxy, texts, pending, auth):
        reader = asyncio.StreamReader()
        for text in texts:
            reader.feed_data(encode_frame(OP_TEXT, text.encode("utf-8"),
                                          fin=True, mask=False))
        reader.feed_eof()
        writer = _CaptureWriter()
        await proxy._pump_upstream_to_client(
            reader, writer, asyncio.Lock(), pending, auth)
        return await _decode_frames(writer.blobs)

    async def test_synthetic_released_only_after_upstream_success(self):
        proxy = self._proxy()
        auth = ConnectionAuth(authenticated=True, uid=1000, admin=True)
        pending = self._pending()
        frames = await self._run_upstream(
            proxy, ['{"reqid":"5","result":"succ"}'], pending, auth)
        self.assertEqual(len(frames), 1)
        self.assertEqual(parse_rpc_response(frames[0].payload.decode("utf-8"))["marker"],
                         "synthetic")
        self.assertTrue(pending["5"]["done"])

    async def test_auth_failure_never_releases_synthetic_data(self):
        proxy = self._proxy()
        auth = ConnectionAuth(authenticated=True, uid=1000, admin=True)
        # Even a hardware-missing method must not synthesize when fnOS
        # rejected the request itself (wrong signature / dead session).
        pending = self._pending(method="appcgi.sysinfo.getTrimDisk")
        frames = await self._run_upstream(
            proxy, ['{"reqid":"5","result":"fail","errno":65534}'],
            pending, auth)
        self.assertEqual(len(frames), 1)
        response = parse_rpc_response(frames[0].payload.decode("utf-8"))
        self.assertEqual(response["result"], "fail")
        self.assertNotIn("marker", response)
        self.assertFalse(auth.authorized())

    async def test_observable_frame_waits_for_result(self):
        proxy = self._proxy()
        auth = ConnectionAuth(authenticated=True, uid=1000, admin=True)
        pending = self._pending()
        frames = await self._run_upstream(proxy, [
            '{"reqid":"5","array":[]}',
            '{"reqid":"5","result":"succ"}',
        ], pending, auth)
        self.assertEqual(len(frames), 1)
        self.assertEqual(parse_rpc_response(frames[0].payload.decode("utf-8"))["marker"],
                         "synthetic")

    async def test_client_pump_defers_synthesis_but_forwards(self):
        proxy = self._proxy()
        auth = ConnectionAuth(authenticated=True, uid=1000, admin=True)
        pending = {}
        request = "A" * 44 + '{"reqid":"7","req":"stor.listStor"}'
        reader = asyncio.StreamReader()
        reader.feed_data(encode_frame(OP_TEXT, request.encode("utf-8"),
                                      fin=True, mask=True))
        reader.feed_eof()
        writer = _CaptureWriter()
        with mock.patch("fnos_bridge.providers.volume_stats",
                        side_effect=lambda mount: dict(READY_STATS)):
            await proxy._pump_client_to_upstream(reader, writer, pending, auth)
        self.assertEqual(len(writer.blobs), 1)
        self.assertIsNotNone(pending["7"]["synthetic"])
        self.assertFalse(pending["7"]["sent"])


class DeferredSynthesisTests(unittest.TestCase):
    """The upstream verdict gates every synthetic reply.

    A wrong HMAC / expired session can only produce the upstream failure; the
    bridge must never fabricate data before fnOS accepted the same request.
    """

    def test_wrong_signature_is_forwarded_not_synthesized(self):
        for method in ("stor.listStor", "appcgi.sysinfo.getTrimDisk"):
            for errno in (4224, 65534):
                response = {"result": "fail", "errno": errno}
                self.assertEqual(
                    synthetic_release_verdict(response, method, True),
                    "forward", (method, errno),
                )

    def test_success_releases_synthetic_data(self):
        self.assertEqual(
            synthetic_release_verdict({"result": "succ"}, "stor.listStor", True),
            "send",
        )

    def test_success_on_unauthenticated_connection_is_forwarded(self):
        # The upstream accepted the request, but this connection no longer has
        # an authenticated subject; its success is not grounds to invent data.
        self.assertEqual(
            synthetic_release_verdict({"result": "succ"}, "stor.listStor", False),
            "forward",
        )

    def test_hardware_missing_failure_releases_trim_metadata(self):
        for method in SYNTHESIZE_ON_FAILURE:
            self.assertEqual(
                synthetic_release_verdict(
                    {"result": "fail", "errno": 1}, method, True),
                "send", method,
            )

    def test_unexpected_failure_is_forwarded(self):
        self.assertEqual(
            synthetic_release_verdict(
                {"result": "fail", "errno": 1}, "stor.listStor", True),
            "forward",
        )

    def test_observable_update_waits_for_verdict(self):
        self.assertEqual(
            synthetic_release_verdict({"reqid": "1", "array": []},
                                       "stor.listStor", True),
            "wait",
        )


if __name__ == "__main__":
    unittest.main()
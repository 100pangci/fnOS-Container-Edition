# SPDX-License-Identifier: MPL-2.0
import asyncio
import struct
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fnos_bridge import providers as providers_module  # noqa: E402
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
from fnos_bridge.proxy import _netloc, _origin_allowed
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
            self.state,
        )
        self.assertEqual(replies[0]["result"], "succ")
        ifs = replies[0]["data"]["net"]["ifs"]
        self.assertEqual(ifs[0]["name"], "eth0")
        self.assertIn("ipv4Addr", ifs[0])

    def test_storage_list_has_mounted_volume(self):
        replies = StorageProvider().immediate(
            "stor.listStor", {"reqid": "2", "req": "stor.listStor"}, self.state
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
            "stor.getUserStorage", {"reqid": "x"}, failed, self.state
        )
        self.assertEqual(patched["result"], "fail")
        self.assertNotIn("stor", patched)

    def test_storage_general_reports_normal_volume(self):
        # The desktop status bar calls stor.general; the real backend marks
        # the bind-mounted directory as removed=1.
        replies = StorageProvider().immediate(
            "stor.general", {"reqid": "2a", "req": "stor.general"}, self.state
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
            "stor.listStor", {"reqid": "2b", "req": "stor.listStor"}, state
        )[0]["array"][0]
        self.assertEqual(volume["storId"], 2)
        self.assertEqual(volume["mountpoint"], "/vol2")

    def test_calc_space_contains_virtual_volume(self):
        patched = StorageProvider().transform(
            "stor.calcSpace",
            {"reqid": "3"},
            {"result": "succ", "fssizeSys": 100, "frsizeSys": 50},
            self.state,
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
                        side_effect=lambda mount: dict(stats[mount])):
            patched = StorageProvider().transform(
                "stor.calcSpace", {"reqid": "3b"}, {"result": "succ"}, state)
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
            "appcgi.sysinfo.getHardwareInfo", {"reqid": "4"}, response, self.state
        )
        self.assertEqual(patched["data"]["mem"]["type"], "DDR5")
        self.assertGreater(patched["data"]["sysdisk"]["size"], 0)
        self.assertNotEqual(patched["data"]["sysdisk"]["model"], "Unknown")

    def test_registry_routes_immediate_and_transform(self):
        registry = ProviderRegistry(default_providers(self.state))
        immediate = registry.immediate(
            "stor.listStor", {"reqid": "5", "req": "stor.listStor"}, self.state
        )
        self.assertIsNotNone(immediate)
        transformed = registry.transform(
            "stor.calcSpace", {"reqid": "6"}, {"result": "succ"}, self.state
        )
        self.assertEqual(transformed["storTotal"], 1)

    def test_missing_mount_is_reported_not_ready(self):
        self.stats = dict(MISSING_STATS)
        replies = StorageProvider().immediate(
            "stor.general", {"reqid": "6a", "req": "stor.general"}, self.state
        )
        entry = replies[0]["array"][0]
        self.assertEqual(entry["removed"], 1)
        self.assertEqual(entry["tagStatus"], "notReady")
        transformed = StorageProvider().transform(
            "stor.getUserStorage", {"reqid": "6b"},
            {"result": "succ", "stor": []}, self.state,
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
            {"result": "succ", "data": {}}, state,
        )
        self.assertEqual(patched["storTotal"], 2)
        self.assertEqual(patched["fssizeStor"], 8 * 1024**3)
        self.assertEqual(patched["frsizeStor"], 6 * 1024**3)

    def test_immediate_replies_require_authorization(self):
        registry = ProviderRegistry(default_providers(self.state))
        self.assertIsNone(registry.immediate(
            "stor.listStor", {"reqid": "6d"}, self.state, authorized=False))
        self.assertIsNotNone(registry.immediate(
            "stor.listStor", {"reqid": "6e"}, self.state, authorized=True))

    def test_storage_provider_inactive_without_flag(self):
        state = BridgeState(virtual_volume=False)
        self.assertIsNone(
            StorageProvider().immediate("stor.listStor", {"reqid": "7"}, state)
        )

    def test_virtual_volume_is_enabled_by_default(self):
        state = BridgeState()
        self.assertTrue(state.virtual_volume)
        self.assertIsNotNone(
            StorageProvider().immediate("stor.listStor", {"reqid": "8"}, state)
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


if __name__ == "__main__":
    unittest.main()
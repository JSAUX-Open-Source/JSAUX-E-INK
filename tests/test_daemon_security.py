"""Security regression tests for the local daemon API, client and path policy.

These run without BLE hardware: the daemon is started on a random loopback
port with a fake core, and main.py path helpers run against temp directories.
"""

import asyncio
import importlib.util
import json
import os
import socket
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "py_modules"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

import daemon_auth  # noqa: E402


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class FakeCore:
    def __init__(self):
        self.calls = []

    async def _main(self):
        return None

    async def _unload(self):
        return None

    async def get_status(self):
        return {"connected": True, "address": "AA:BB:CC:DD:EE:FF"}

    async def get_control_state(self):
        return {"status": {}, "settings": {"custom_selected_path": "/home/deck/a.png"}}

    async def explode(self):
        raise RuntimeError("/secret/internal/path")

    def __getattr__(self, name):
        async def method(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if name == "get_settings":
                raise RuntimeError("/secret/internal/path")
            return True

        return method


class DaemonSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.daemon = load_module("eink_daemon_security_test", "eink_daemon.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.settings_dir = Path(self.tmp.name) / "settings"
        self.port = free_port()
        self.core = FakeCore()
        self.app = self.daemon.create_app(
            core=self.core, settings_dir=self.settings_dir, port=self.port
        )
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.token = daemon_auth.read_token(self.settings_dir / daemon_auth.TOKEN_FILENAME)
        self.session = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.session.close()
        await self.runner.cleanup()
        self.tmp.cleanup()

    def auth(self, **extra):
        return {daemon_auth.TOKEN_HEADER: self.token, **extra}

    async def rpc(self, method, body=None, headers=None, data=None):
        kwargs = {"headers": headers or {}}
        if data is not None:
            kwargs["data"] = data
        else:
            kwargs["json"] = body if body is not None else {}
        async with self.session.post(f"{self.base}/v1/rpc/{method}", **kwargs) as response:
            return response.status, await response.json()

    # ── token file ──────────────────────────────────────────────────────────
    def test_token_file_is_private_and_trusted(self):
        path = self.settings_dir / daemon_auth.TOKEN_FILENAME
        self.assertTrue(self.token and len(self.token) >= 40)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.settings_dir.stat().st_mode), 0o700)

    def test_read_token_rejects_loose_permissions_and_symlinks(self):
        loose = Path(self.tmp.name) / "loose.token"
        loose.write_text("abc")
        loose.chmod(0o644)
        self.assertIsNone(daemon_auth.read_token(loose))
        target = Path(self.tmp.name) / "target.token"
        target.write_text("abc")
        target.chmod(0o600)
        link = Path(self.tmp.name) / "link.token"
        link.symlink_to(target)
        self.assertIsNone(daemon_auth.read_token(link))
        self.assertEqual(daemon_auth.read_token(target), "abc")

    def test_new_token_on_every_start(self):
        first = self.token
        second = daemon_auth.write_new_token(self.settings_dir)
        self.assertNotEqual(first, second)

    # ── authentication ──────────────────────────────────────────────────────
    async def test_rpc_requires_valid_token(self):
        status, _ = await self.rpc("set_mode", {"args": ["clock", 5]})
        self.assertEqual(status, 401)
        status, _ = await self.rpc(
            "set_mode", {"args": ["clock", 5]}, {daemon_auth.TOKEN_HEADER: "wrong"}
        )
        self.assertEqual(status, 401)
        self.assertEqual(self.core.calls, [])
        status, payload = await self.rpc("set_mode", {"args": ["clock", 5]}, self.auth())
        self.assertEqual((status, payload["ok"]), (200, True))
        self.assertEqual(self.core.calls[0][0], "set_mode")

    async def test_health_is_public_but_minimal(self):
        async with self.session.get(f"{self.base}/v1/health") as response:
            payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertTrue(payload["ok"])
        self.assertNotIn("pid", payload)
        self.assertNotIn("settings_dir", payload)

    # ── Host / Origin / content type ────────────────────────────────────────
    async def test_dns_rebinding_host_is_rejected(self):
        status, _ = await self.rpc(
            "get_status", headers=self.auth(Host=f"rebind.evil.example:{self.port}")
        )
        self.assertEqual(status, 403)
        async with self.session.get(
            f"{self.base}/v1/health", headers={"Host": "rebind.evil.example"}
        ) as response:
            self.assertEqual(response.status, 403)
        for host in (f"localhost:{self.port}", f"[::1]:{self.port}"):
            status, _ = await self.rpc("get_status", headers=self.auth(Host=host))
            self.assertEqual(status, 200, host)

    async def test_browser_origin_is_rejected_even_with_token(self):
        for origin in ("https://evil.example", "null", f"http://127.0.0.1:{self.port}"):
            status, _ = await self.rpc("get_status", headers=self.auth(Origin=origin))
            self.assertEqual(status, 403, origin)

    async def test_csrf_simple_request_content_types_are_rejected(self):
        body = json.dumps({"args": ["clock", 5]})
        for content_type in (
            "text/plain",
            "application/x-www-form-urlencoded",
            "multipart/form-data; boundary=x",
        ):
            status, _ = await self.rpc(
                "set_mode", headers=self.auth(**{"Content-Type": content_type}), data=body
            )
            self.assertEqual(status, 415, content_type)
        self.assertEqual(self.core.calls, [])

    # ── WebSocket ───────────────────────────────────────────────────────────
    async def test_websocket_requires_token_and_no_origin(self):
        url = f"ws://127.0.0.1:{self.port}/v1/events"
        for headers, origin in (({}, None), (self.auth(), "https://evil.example")):
            with self.assertRaises(aiohttp.WSServerHandshakeError):
                async with self.session.ws_connect(url, headers=headers, origin=origin):
                    pass
        async with self.session.ws_connect(url, headers=self.auth()) as ws:
            events = [json.loads((await ws.receive(timeout=3)).data)["event"] for _ in range(3)]
        self.assertEqual(events, ["daemon_ready", "status_update", "control_state_update"])

    # ── payload validation / error hygiene ──────────────────────────────────
    async def test_internal_errors_do_not_leak_details(self):
        status, payload = await self.rpc("get_settings", headers=self.auth())
        self.assertEqual(status, 500)
        self.assertNotIn("/secret", payload["error"])

    async def test_freeform_payload_limits(self):
        status, _ = await self.rpc(
            "set_module_data", {"args": ["../../x", {}]}, headers=self.auth()
        )
        self.assertEqual(status, 400)
        status, _ = await self.rpc(
            "set_agent_status", {"args": [{"text": "x" * 70000}]}, headers=self.auth()
        )
        self.assertEqual(status, 400)
        status, _ = await self.rpc(
            "set_module_data", {"args": ["P3", {"temp": 20}]}, headers=self.auth()
        )
        self.assertEqual(status, 200)
        status, _ = await self.rpc("get_status", {"args": []}, headers=self.auth())
        self.assertEqual(status, 200)
        async with self.session.post(
            f"{self.base}/v1/rpc/get_status", json=[1, 2], headers=self.auth()
        ) as response:
            self.assertEqual(response.status, 400)

    # ── official client ─────────────────────────────────────────────────────
    async def test_official_client_authenticates_and_recovers_from_rotation(self):
        client_module = load_module("daemon_client_security_test", "daemon_client.py")
        token_file = self.settings_dir / daemon_auth.TOKEN_FILENAME
        client = client_module.AsyncDaemonClient(
            base_url=self.base,
            ws_url=f"ws://127.0.0.1:{self.port}/v1/events",
            token_file=token_file,
        )
        try:
            self.assertTrue(await client.call("set_mode", "clock", 5, timeout=5))
            original = client._auth_headers
            attempts = []

            def stale_then_fresh(url):
                attempts.append(url)
                if len(attempts) == 1:
                    return {daemon_auth.TOKEN_HEADER: "stale"}
                return original(url)

            client._auth_headers = stale_then_fresh
            self.assertTrue(await client.call("set_mode", "clock", 5, timeout=5))
            self.assertEqual(len(attempts), 2)
            received = []
            done = asyncio.Event()

            def on_event(event, payload):
                received.append(event)
                if len(received) >= 3:
                    done.set()

            client._auth_headers = original
            await client.start_events(on_event)
            await asyncio.wait_for(done.wait(), timeout=5)
            self.assertIn("control_state_update", received)
        finally:
            await client.close()

    def test_client_never_sends_token_off_loopback(self):
        client_module = load_module("daemon_client_security_test2", "daemon_client.py")
        client = client_module.AsyncDaemonClient(
            token_file=self.settings_dir / daemon_auth.TOKEN_FILENAME
        )
        self.assertEqual(client._auth_headers("http://example.com:39062/v1/rpc/x"), {})
        self.assertEqual(client._auth_headers("http://127.0.0.1.evil.example/v1"), {})
        self.assertIn(
            daemon_auth.TOKEN_HEADER, client._auth_headers("http://127.0.0.1:39062/v1/rpc/x")
        )


async def _noop_emit(*args, **kwargs):
    return None


class PathPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.home = base / "home"
        cls.outside = base / "outside"
        cls.settings_dir = cls.home / "homebrew" / "settings" / "jsaux-eink-display"
        for directory in (cls.home / "Pictures", cls.home / ".ssh", cls.outside, cls.settings_dir):
            directory.mkdir(parents=True)
        cls.picture = cls.home / "Pictures" / "photo.png"
        cls.picture.write_bytes(b"\x89PNG\r\n\x1a\n")
        (cls.home / "Pictures" / "notes.txt").write_text("x")
        (cls.home / ".ssh" / "key.png").write_bytes(b"x")
        cls.outside_picture = cls.outside / "outside.png"
        cls.outside_picture.write_bytes(b"x")
        cls.old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(cls.home)
        sys.modules["decky"] = types.SimpleNamespace(
            DECKY_PLUGIN_SETTINGS_DIR=str(cls.settings_dir),
            logger=types.SimpleNamespace(
                info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None
            ),
            emit=_noop_emit,
        )
        cls.main = load_module("main_path_policy_test", "main.py")

    @classmethod
    def tearDownClass(cls):
        if cls.old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = cls.old_home
        cls.tmp.cleanup()

    def test_validated_user_path(self):
        images = self.main.PHOTO_FRAME_IMAGE_EXTENSIONS
        check = self.main._validated_user_path
        self.assertEqual(check(str(self.picture), suffixes=images), self.picture.resolve())
        self.assertIsNone(check(str(self.home / "Pictures" / "notes.txt"), suffixes=images))
        self.assertIsNone(check(str(self.home / ".ssh" / "key.png"), suffixes=images))
        self.assertIsNone(check(str(self.outside_picture), suffixes=images))
        self.assertIsNone(check(str(self.home / "Pictures" / ".." / ".." / "outside" / "outside.png")))
        self.assertIsNone(check("/etc", directory=True))
        self.assertIsNone(check("", directory=True))
        self.assertIsNone(check("a\x00b"))
        self.assertIsNone(check(None))
        link = self.home / "Pictures" / "escape.png"
        link.symlink_to(self.outside_picture)
        try:
            self.assertIsNone(check(str(link), suffixes=images))
        finally:
            link.unlink()
        self.assertEqual(
            check(str(self.home / "pictures"), directory=True, case_insensitive=True),
            (self.home / "Pictures").resolve(),
        )

    def test_core_file_apis_enforce_policy(self):
        core = self.main.EInkCore()
        core.settings = self.main._default_settings()
        with self.assertRaises(ValueError):
            asyncio.run(core.import_custom_asset(str(self.outside_picture)))
        with self.assertRaises(ValueError):
            asyncio.run(core.import_custom_asset(str(self.home / "missing.png")))
        self.assertEqual(asyncio.run(core.list_user_files(str(self.outside))), [])
        self.assertFalse(core._is_selectable_image(str(self.outside_picture)))
        self.assertFalse(core._is_selectable_image("/etc/passwd"))
        self.assertTrue(core._is_selectable_image(str(self.picture)))
        imported = asyncio.run(core.import_custom_asset(str(self.picture)))
        self.assertTrue(Path(imported["path"]).is_relative_to(self.settings_dir))

    def test_existing_library_outside_roots_stays_selectable(self):
        core = self.main.EInkCore()
        core.settings = self.main._default_settings()
        core.settings["photo_frame_folder"] = str(self.outside)
        self.assertTrue(core._is_selectable_image(str(self.outside_picture)))

    def test_save_settings_allowlist(self):
        core = self.main.EInkCore()
        core.settings = self.main._default_settings()
        filtered = core._filter_settings_update(
            {
                "mode": "clock",
                "display_time_format": "12",
                "photo_frame_interval_minutes": 5,
                "device_address": "11:22:33:44:55:66",
                "custom_asset_sources": {"/etc/shadow": "x"},
                "evil_key": "x",
                "photo_frame_folder": str(self.outside),
                "custom_selected_path": "/etc/passwd",
            }
        )
        self.assertEqual(
            filtered,
            {"mode": "clock", "display_time_format": "12", "photo_frame_interval_minutes": 5},
        )
        self.assertEqual(
            core._filter_settings_update({"photo_frame_folder": str(self.home / "Pictures")}),
            {"photo_frame_folder": str((self.home / "Pictures").resolve())},
        )
        with self.assertRaises(ValueError):
            core._filter_settings_update(["not", "a", "dict"])

    def test_all_client_settings_keys_are_allowed(self):
        """Every key the shipped UIs send through save_settings must survive the filter."""
        core = self.main.EInkCore()
        core.settings = self.main._default_settings()
        client_keys = {
            "mode": "carousel",
            "display_mode": "multi",
            "stay_duration": 300,
            "photo_frame_interval_minutes": 5,
            "photo_frame_interval_enabled": True,
            "module_switch_interval_minutes": 10,
            "module_switch_enabled": False,
            "game_time_display_mode": "auto",
            "display_auto_dst": True,
            "display_time_format": "24",
            "display_timezone": "system",
            "weather_temperature_unit": "celsius",
            "weather_location_mode": "auto",
            "weather_manual_location": None,
        }
        self.assertEqual(core._filter_settings_update(client_keys), client_keys)


if __name__ == "__main__":
    unittest.main()

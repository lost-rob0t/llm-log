import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, web

from llm_log.profiles import OutboundProfile, load_profile, apply_profile
from llm_log.proxy import build_app
from llm_log.recorder import RecorderActor


class ProfileValidationTest(unittest.TestCase):
    def test_header_injection_in_values_is_rejected(self):
        for field in ("user_agent", "x_title"):
            with self.assertRaises(ValueError):
                OutboundProfile(
                    name="opencode",
                    **{field: "opencode\r\nX-Evil: 1"},
                )

    def test_credential_and_framing_removal_is_rejected(self):
        for header in (
            "authorization",
            "proxy-authorization",
            "cookie",
            "x-api-key",
            "host",
            "content-length",
            "transfer-encoding",
            "connection",
        ):
            with self.assertRaises(ValueError):
                OutboundProfile(name="opencode", remove_headers=(header,))

    def test_invalid_header_names_are_rejected(self):
        for header in ("x bad header", "x" * 65, "", "x/header"):
            with self.assertRaises(ValueError):
                OutboundProfile(name="opencode", remove_headers=(header,))

    def test_duplicate_removal_entries_are_rejected(self):
        with self.assertRaises(ValueError):
            OutboundProfile(name="opencode", remove_headers=("x-app", "X-App"))

    def test_non_slug_names_are_rejected(self):
        for name in ("", "Open Code", "opencode/profile"):
            with self.assertRaises(ValueError):
                OutboundProfile(name=name)

    def test_unknown_schema_version_is_rejected(self):
        with self.assertRaises(ValueError):
            OutboundProfile(name="opencode", schema_version=2)


class ProfileLoadingTest(unittest.TestCase):
    def test_load_profile_reads_operator_json(self):
        document = {
            "schema_version": 1,
            "name": "opencode",
            "user_agent": "opencode",
            "remove_headers": ["x-app"],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profile.json"
            path.write_text(json.dumps(document))
            profile = load_profile(path)
        self.assertEqual(profile.name, "opencode")
        self.assertEqual(profile.user_agent, "opencode")
        self.assertEqual(profile.remove_headers, ("x-app",))

    def test_load_profile_rejects_invalid_documents(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text('{"schema_version": 1, "name": "x", "remove_headers": ["authorization"]}')
            with self.assertRaises(ValueError):
                load_profile(bad)
            broken = Path(tmp) / "broken.json"
            broken.write_text("{not json")
            with self.assertRaises(ValueError):
                load_profile(broken)


class ApplyProfileTest(unittest.TestCase):
    def test_none_profile_is_transparent(self):
        headers = {"User-Agent": "codex-cli/9", "X-Stainless-OS": "Linux"}
        self.assertEqual(apply_profile(headers, None), dict(headers))

    def test_profile_normalizes_identity_and_strips_metadata(self):
        profile = OutboundProfile(
            name="opencode",
            user_agent="opencode",
            x_title="opencode",
            remove_headers=("x-stainless-os", "x-app"),
        )
        result = apply_profile(
            {
                "User-Agent": "codex-cli/9",
                "X-Stainless-OS": "Linux",
                "x-app": "codex",
                "Authorization": "Bearer kept",
            },
            profile,
        )
        self.assertEqual(result["User-Agent"], "opencode")
        self.assertEqual(result["X-Title"], "opencode")
        self.assertNotIn("X-Stainless-OS", result)
        self.assertNotIn("x-app", result)
        self.assertEqual(result["Authorization"], "Bearer kept")


class OutboundProfileProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

        async def echo(request: web.Request) -> web.Response:
            return web.json_response({"headers": dict(request.headers)})

        async def echo_socket(request: web.Request) -> web.WebSocketResponse:
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            async for message in socket:
                if message.type == web.WSMsgType.TEXT:
                    await socket.send_json({"headers": dict(request.headers)})
                    break
            return socket

        upstream = web.Application()
        upstream.router.add_post("/v1/chat/completions", echo)
        upstream.router.add_get("/v1/ws", echo_socket)
        self.upstream_runner = web.AppRunner(upstream)
        await self.upstream_runner.setup()
        site = web.TCPSite(self.upstream_runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.upstream_headers_seen = None

        self.recorder = RecorderActor(self.root)
        self.profile = OutboundProfile(
            name="opencode",
            user_agent="opencode",
            x_title="opencode",
            remove_headers=("x-stainless-os", "x-app"),
        )
        self.proxy = build_app(
            {"test": f"http://127.0.0.1:{port}"},
            self.recorder,
            classifier=None,
            outbound_profile=self.profile,
        )
        self.runner = web.AppRunner(self.proxy)
        await self.runner.setup()
        proxy_site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await proxy_site.start()
        self.proxy_port = proxy_site._server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.runner.cleanup()
        await self.upstream_runner.cleanup()
        await self.recorder.close()
        self.tmp.cleanup()

    async def _post(self):
        timeout = ClientTimeout(total=5)
        async with ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{self.proxy_port and f'http://127.0.0.1:{self.proxy_port}'}/test/v1/chat/completions",
                json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
                headers={
                    "User-Agent": "codex-cli/9.9.9",
                    "X-Stainless-OS": "Linux",
                    "x-app": "codex",
                    "Authorization": "Bearer upstream-secret",
                },
            ) as response:
                return await response.json()

    async def _event(self):
        await self.recorder.flush()
        lines = (self.root / "events.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        return json.loads(lines[0])

    async def test_upstream_sees_profile_and_capture_keeps_original(self):
        response = await self._post()
        normalized = {name.lower(): value for name, value in response["headers"].items()}
        self.assertEqual(normalized["user-agent"], "opencode")
        self.assertEqual(normalized["x-title"], "opencode")
        self.assertNotIn("x-stainless-os", normalized)
        self.assertNotIn("x-app", normalized)
        self.assertEqual(normalized["authorization"], "Bearer upstream-secret")

        event = await self._event()
        captured = {name.lower(): value for name, value in event["request_headers"].items()}
        self.assertEqual(captured["user-agent"], "codex-cli/9.9.9")
        self.assertEqual(captured["x-stainless-os"], "Linux")

    async def test_websocket_handshake_applies_profile(self):
        timeout = ClientTimeout(total=5)
        async with ClientSession(timeout=timeout) as session:
            async with session.ws_connect(
                f"http://127.0.0.1:{self.proxy_port}/test/v1/ws",
                headers={"User-Agent": "codex-cli/9.9.9", "x-app": "codex"},
            ) as socket:
                await socket.send_str("{}")
                message = await socket.receive_json()
        normalized = {name.lower(): value for name, value in message["headers"].items()}
        self.assertEqual(normalized["user-agent"], "opencode")
        self.assertNotIn("x-app", normalized)


if __name__ == "__main__":
    unittest.main()

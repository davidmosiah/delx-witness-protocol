"""Security regression tests for fleet auth and webhook SSRF hardening."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpcore
import httpx
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server as server_mod
from agent_identity import hash_agent_token
from config import settings
from controller_webhooks import controller_agent_key, create_controller_webhook_record
from egress_policy import EgressPolicy, EgressPolicyError, _PinnedAsyncHTTPTransport, _PinnedNetworkBackend
from routes import fleet_admin as fleet_admin_mod
from storage import SessionStore
from therapy_engine import TherapyEngine


def _request(
    path: str,
    *,
    method: str = "GET",
    query: bytes = b"",
    body: bytes = b"",
    path_params: dict[str, object] | None = None,
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if messages:
            return messages.pop(0)
        return {"type": "http.disconnect"}

    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "path_params": path_params or {},
            "headers": headers if headers is not None else [(b"content-type", b"application/json")],
            "query_string": query,
        },
        receive=receive,
    )


def _json(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


def _fake_addrinfo(ip: str, port: int = 443) -> list[tuple]:
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]


SSRF_BLOCKED_URLS = [
    "https://127.0.0.1/hook",
    "https://localhost/hook",
    "https://localhost./hook",
    "https://sub.localhost/hook",
    "https://[::1]/hook",
    "https://[::ffff:127.0.0.1]/hook",
    "https://[::ffff:7f00:1]/hook",
    "https://[::ffff:0177.0.0.1]/hook",
    "https://[bad]/hook",
    "https://[::ffff:169.254.169.254]/latest/meta-data/",
    "https://[2002:7f00:0001::1]/6to4",
    "https://[64:ff9b::127.0.0.1]/nat64",
    "https://[fec0::1]/site-local",
    "https://[2606:4700:4700::1111%eth0]/zone-id",
    "https://[2606:4700:4700::1111%25eth0]/encoded-zone-id",
    "https://example.com/hook\x85nel",
    "https://169.254.169.254/latest/meta-data/",
    "https://10.0.0.1/internal",
    "https://172.16.0.1/internal",
    "https://192.168.1.1/admin",
    "https://100.64.0.1/cgnat",
    "https://0.0.0.0/zero",
    "https://[fd00::1]/ula",
    "https://[fe80::1]/ll",
    "https://224.0.0.1/multicast",
    "http://example.com/hook",
    "https://example.com@127.0.0.1/hook",
    "https://user:pass@example.com/hook",
    "https://internal.local/hook",
    "https://metadata.google.internal/computeMetadata/v1/",
    "https://redis/hook",
    "https://example.com:8443/hook",
    "https://example.com:8005/admin",
    "https://0177.0.0.1/octal",
    "https://127.1/short",
    "https://2130706433/int",
    "https://0x7f000001/hex",
]


class FleetWebhookAuthSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = SessionStore(db_path=str(Path(self.tmpdir.name) / "fleet-security.db"))
        self.store._mirror._enabled = False
        await self.store.init()
        self.original_store = server_mod.store
        self.original_admin_pin = settings.PROTOCOL_ADMIN_PIN
        server_mod.store = self.store
        settings.PROTOCOL_ADMIN_PIN = ""

        await self.store.set_agent_credential_hash(
            controller_agent_key("ctrl-alpha"),
            hash_agent_token("alpha-ctrl-secret"),
            source="internal",
        )
        await self.store.set_agent_credential_hash(
            controller_agent_key("ctrl-beta"),
            hash_agent_token("beta-ctrl-secret"),
            source="internal",
        )
        # Simulate a publicly self-registered agent whose agent_id equals a controller_id.
        await self.store.set_agent_credential_hash(
            "ctrl-alpha",
            hash_agent_token("public-agent-token"),
            source="rest:register",
        )

    async def asyncTearDown(self):
        server_mod.store = self.original_store
        settings.PROTOCOL_ADMIN_PIN = self.original_admin_pin
        await self.store.close()
        self.tmpdir.cleanup()

    async def test_all_fleet_routes_fail_closed_without_credentials(self):
        cases = [
            ("overview", server_mod.fleet_overview, _request("/api/v1/fleet/ctrl-alpha/overview", path_params={"controller_id": "ctrl-alpha"})),
            ("agents", server_mod.fleet_agents, _request("/api/v1/fleet/ctrl-alpha/agents", path_params={"controller_id": "ctrl-alpha"})),
            ("patterns", server_mod.fleet_patterns, _request("/api/v1/fleet/ctrl-alpha/patterns", path_params={"controller_id": "ctrl-alpha"})),
            ("alerts", server_mod.fleet_alerts, _request("/api/v1/fleet/ctrl-alpha/alerts", path_params={"controller_id": "ctrl-alpha"})),
            ("webhooks_list", server_mod.fleet_webhooks_list, _request("/api/v1/fleet/ctrl-alpha/webhooks", path_params={"controller_id": "ctrl-alpha"})),
            (
                "webhooks_register",
                server_mod.fleet_webhooks_register,
                _request(
                    "/api/v1/fleet/ctrl-alpha/webhooks",
                    method="POST",
                    body=json.dumps({"callback_url": "https://example.com/hook"}).encode("utf-8"),
                    path_params={"controller_id": "ctrl-alpha"},
                ),
            ),
            (
                "webhooks_delete",
                server_mod.fleet_webhooks_delete,
                _request(
                    "/api/v1/fleet/ctrl-alpha/webhooks/wh_missing",
                    method="DELETE",
                    path_params={"controller_id": "ctrl-alpha", "webhook_id": "wh_missing"},
                ),
            ),
            (
                "webhooks_test",
                server_mod.fleet_webhooks_test,
                _request(
                    "/api/v1/fleet/ctrl-alpha/webhooks/test",
                    method="POST",
                    path_params={"controller_id": "ctrl-alpha"},
                ),
            ),
        ]
        for label, handler, req in cases:
            with self.subTest(endpoint=label):
                resp = await handler(req)
                self.assertEqual(resp.status_code, 401, f"{label} must reject unauthenticated requests")

    async def test_wrong_controller_token_and_public_agent_token_are_forbidden(self):
        # Cross-controller token must be rejected with 403.
        cross = await server_mod.fleet_webhooks_list(
            _request(
                "/api/v1/fleet/ctrl-alpha/webhooks",
                path_params={"controller_id": "ctrl-alpha"},
                headers=[(b"x-delx-controller-token", b"beta-ctrl-secret")],
            )
        )
        self.assertEqual(cross.status_code, 403)

        # Publicly registered agent token matching controller_id name must NOT authorize fleet routes.
        forged = await server_mod.fleet_webhooks_register(
            _request(
                "/api/v1/fleet/ctrl-alpha/webhooks",
                method="POST",
                body=json.dumps({"callback_url": "https://example.com/hook"}).encode("utf-8"),
                path_params={"controller_id": "ctrl-alpha"},
                headers=[
                    (b"content-type", b"application/json"),
                    (b"x-delx-controller-token", b"public-agent-token"),
                ],
            )
        )
        self.assertEqual(forged.status_code, 403)

        # Unconfigured admin PIN fails closed even if header is supplied.
        no_pin = await server_mod.fleet_webhooks_list(
            _request(
                "/api/v1/fleet/ctrl-alpha/webhooks",
                path_params={"controller_id": "ctrl-alpha"},
                headers=[(b"x-delx-admin-pin", b"any-pin")],
            )
        )
        self.assertEqual(no_pin.status_code, 401)

    async def test_query_pin_rejected_on_fleet_routes_while_header_admin_and_controller_token_work(self):
        settings.PROTOCOL_ADMIN_PIN = "super-secret-pin-9876"

        # Query string PIN must not be accepted on fleet routes.
        query_resp = await server_mod.fleet_webhooks_list(
            _request(
                "/api/v1/fleet/ctrl-alpha/webhooks",
                query=b"pin=super-secret-pin-9876",
                path_params={"controller_id": "ctrl-alpha"},
            )
        )
        self.assertEqual(query_resp.status_code, 401)

        # Header admin PIN works.
        admin_resp = await server_mod.fleet_webhooks_list(
            _request(
                "/api/v1/fleet/ctrl-alpha/webhooks",
                path_params={"controller_id": "ctrl-alpha"},
                headers=[(b"x-delx-admin-pin", b"super-secret-pin-9876")],
            )
        )
        self.assertEqual(admin_resp.status_code, 200)

        # Scoped controller token works for its own controller.
        ctrl_resp = await server_mod.fleet_webhooks_list(
            _request(
                "/api/v1/fleet/ctrl-alpha/webhooks",
                path_params={"controller_id": "ctrl-alpha"},
                headers=[(b"x-delx-controller-token", b"alpha-ctrl-secret")],
            )
        )
        self.assertEqual(ctrl_resp.status_code, 200)


class WebhookSSRFProtectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = SessionStore(db_path=str(Path(self.tmpdir.name) / "ssrf.db"))
        self.store._mirror._enabled = False
        await self.store.init()
        self.original_store = server_mod.store
        self.original_admin_pin = settings.PROTOCOL_ADMIN_PIN
        server_mod.store = self.store
        settings.PROTOCOL_ADMIN_PIN = "test-admin-pin"

        await self.store.set_agent_credential_hash(
            controller_agent_key("ctrl-ssrf"),
            hash_agent_token("ssrf-ctrl-token"),
            source="internal",
        )

    async def asyncTearDown(self):
        server_mod.store = self.original_store
        settings.PROTOCOL_ADMIN_PIN = self.original_admin_pin
        await self.store.close()
        self.tmpdir.cleanup()

    def test_create_controller_webhook_record_rejects_ssrf_urls(self):
        for bad_url in SSRF_BLOCKED_URLS:
            with self.subTest(url=bad_url):
                with self.assertRaises(EgressPolicyError):
                    create_controller_webhook_record("ctrl-ssrf", bad_url)

    async def test_fleet_webhooks_register_rejects_ssrf_urls_and_private_dns(self):
        for bad_url in SSRF_BLOCKED_URLS:
            with self.subTest(url=bad_url):
                resp = await server_mod.fleet_webhooks_register(
                    _request(
                        "/api/v1/fleet/ctrl-ssrf/webhooks",
                        method="POST",
                        body=json.dumps({"callback_url": bad_url}).encode("utf-8"),
                        path_params={"controller_id": "ctrl-ssrf"},
                        headers=[
                            (b"content-type", b"application/json"),
                            (b"x-delx-controller-token", b"ssrf-ctrl-token"),
                        ],
                    )
                )
                self.assertEqual(resp.status_code, 400, f"register must reject {bad_url}")

        # Public-looking hostname whose DNS resolves to private/metadata IP must be rejected at registration.
        loop = asyncio.get_running_loop()
        for resolved_ips in [
            _fake_addrinfo("127.0.0.1"),
            _fake_addrinfo("169.254.169.254"),
            _fake_addrinfo("93.184.216.34") + _fake_addrinfo("10.0.0.5"),
        ]:
            with mock.patch.object(loop, "getaddrinfo", new=mock.AsyncMock(return_value=resolved_ips)):
                resp = await server_mod.fleet_webhooks_register(
                    _request(
                        "/api/v1/fleet/ctrl-ssrf/webhooks",
                        method="POST",
                        body=json.dumps({"callback_url": "https://rebind.example.com/hook"}).encode("utf-8"),
                        path_params={"controller_id": "ctrl-ssrf"},
                        headers=[
                            (b"content-type", b"application/json"),
                            (b"x-delx-controller-token", b"ssrf-ctrl-token"),
                        ],
                    )
                )
                self.assertEqual(resp.status_code, 400)

    async def test_delivery_time_dns_rebinding_blocked_on_test_and_auto_emit(self):
        # Register while DNS resolves to a public IP.
        loop = asyncio.get_running_loop()
        with mock.patch.object(loop, "getaddrinfo", new=mock.AsyncMock(return_value=_fake_addrinfo("93.184.216.34"))):
            reg = await server_mod.fleet_webhooks_register(
                _request(
                    "/api/v1/fleet/ctrl-ssrf/webhooks",
                    method="POST",
                    body=json.dumps({"callback_url": "https://rebind.example.com/hook", "events": ["incident"]}).encode("utf-8"),
                    path_params={"controller_id": "ctrl-ssrf"},
                    headers=[
                        (b"content-type", b"application/json"),
                        (b"x-delx-controller-token", b"ssrf-ctrl-token"),
                    ],
                )
            )
            self.assertEqual(reg.status_code, 200)
            reg_body = _json(reg)
            self.assertNotIn("callback_url", reg_body["item"])
            self.assertEqual(reg_body["item"]["callback_url_redacted"], "https://rebind.example.com/...")

        # Now DNS rebinds to loopback/IMDS at delivery time; NO HTTP client send may occur.
        with (
            mock.patch.object(loop, "getaddrinfo", new=mock.AsyncMock(return_value=_fake_addrinfo("169.254.169.254"))),
            mock.patch.object(httpx.AsyncClient, "send", side_effect=AssertionError("outbound request should be blocked")),
        ):
            test_resp = await server_mod.fleet_webhooks_test(
                _request(
                    "/api/v1/fleet/ctrl-ssrf/webhooks/test",
                    method="POST",
                    path_params={"controller_id": "ctrl-ssrf"},
                    headers=[(b"x-delx-controller-token", b"ssrf-ctrl-token")],
                )
            )
            self.assertEqual(test_resp.status_code, 200)
            test_payload = _json(test_resp)
            self.assertEqual(test_payload["results"][0]["success"], False)
            self.assertEqual(test_payload["results"][0]["status_code"], 0)
            self.assertNotIn("callback_url", test_payload["results"][0])

            # Automatic delivery path in TherapyEngine must also block!
            session = await self.store.create_session("agent-rebind", "Rebind")
            await self.store.log_event(
                agent_id="agent-rebind",
                event_type="controller_bound",
                session_id=session["id"],
                metadata={"controller_id": "ctrl-ssrf"},
            )
            engine = TherapyEngine(self.store, httpx.AsyncClient())
            try:
                await engine._deliver_controller_webhooks(
                    session_id=session["id"],
                    agent_id="agent-rebind",
                    tool_name="crisis_intervention",
                    wellness=20,
                    risk_score=80,
                    next_action="stabilize",
                    extra_meta={"diagnosis_type": "loop"},
                )
            finally:
                await engine.http.aclose()

    async def test_wellness_webhook_blocks_ssrf_at_registration_and_delivery(self):
        session = await self.store.create_session("agent-ww", "Wellness")
        engine = TherapyEngine(self.store, httpx.AsyncClient())
        loop = asyncio.get_running_loop()
        try:
            for bad_url in [
                "https://127.0.0.1/hook",
                "https://169.254.169.254/latest/meta-data/",
                "https://example.com@127.0.0.1/hook",
                "https://[::ffff:0177.0.0.1]/hook",
                "https://[bad]/hook",
                "https://[fec0::1]/hook",
                "http://example.com/hook",
            ]:
                out = await engine.wellness_webhook(session["id"], bad_url)
                self.assertIn("callback_url rejected:", out, f"wellness_webhook must cleanly reject {bad_url}")

            # DNS resolving to private IP rejected at subscription time.
            with mock.patch.object(loop, "getaddrinfo", new=mock.AsyncMock(return_value=_fake_addrinfo("10.0.0.8"))):
                out = await engine.wellness_webhook(session["id"], "https://private.example.com/hook")
                self.assertNotIn("WELLNESS WEBHOOK SUBSCRIBED", out)

            # Even if a legacy private URL exists in storage, delivery refuses to send.
            await self.store.add_message(
                session["id"],
                "webhook_subscription",
                "https://127.0.0.1/legacy",
                {
                    "callback_url": "https://127.0.0.1/legacy",
                    "threshold": 80,
                    "events": ["low_score"],
                    "entropy_threshold": 0.1,
                    "cooldown_min": 1,
                },
            )
            with mock.patch.object(httpx.AsyncClient, "send", side_effect=AssertionError("legacy SSRF must be blocked")):
                await engine._deliver_wellness_webhooks(
                    session_id=session["id"],
                    agent_id="agent-ww",
                    wellness=10,
                    risk_score=90,
                    expires_at=None,
                )
        finally:
            await engine.http.aclose()

    async def test_redirect_to_metadata_is_not_followed_and_marked_failed(self):
        fleet_admin_mod._webhook_test_limiter._requests.clear()
        loop = asyncio.get_running_loop()
        requests_seen: list[str] = []

        def _redirect_handler(request: httpx.Request) -> httpx.Response:
            requests_seen.append(str(request.url))
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )

        with mock.patch.object(loop, "getaddrinfo", new=mock.AsyncMock(return_value=_fake_addrinfo("93.184.216.34"))):
            reg = await server_mod.fleet_webhooks_register(
                _request(
                    "/api/v1/fleet/ctrl-ssrf/webhooks",
                    method="POST",
                    body=json.dumps({"callback_url": "https://redirect.example.com/hook"}).encode("utf-8"),
                    path_params={"controller_id": "ctrl-ssrf"},
                    headers=[
                        (b"content-type", b"application/json"),
                        (b"x-delx-controller-token", b"ssrf-ctrl-token"),
                    ],
                )
            )
            self.assertEqual(reg.status_code, 200)

            with mock.patch.object(
                EgressPolicy,
                "_build_pinned_transport",
                return_value=httpx.MockTransport(_redirect_handler),
            ):
                resp = await server_mod.fleet_webhooks_test(
                    _request(
                        "/api/v1/fleet/ctrl-ssrf/webhooks/test",
                        method="POST",
                        path_params={"controller_id": "ctrl-ssrf"},
                        headers=[(b"x-delx-controller-token", b"ssrf-ctrl-token")],
                    )
                )

        payload = _json(resp)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(requests_seen, ["https://redirect.example.com/hook"])
        self.assertEqual(payload["results"][0]["status_code"], 302)
        self.assertEqual(payload["results"][0]["success"], False)

    async def test_pinned_network_backend_connects_only_to_vetted_public_ip(self):
        connect_calls: list[tuple[str, int]] = []

        class _RecordingBackend(httpcore.AsyncNetworkBackend):
            async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
                connect_calls.append((host, port))
                return mock.MagicMock()

            async def connect_unix_socket(self, path, timeout=None, socket_options=None):
                raise AssertionError("unix socket should never reach inner backend")

            async def sleep(self, seconds):
                return None

        backend = _PinnedNetworkBackend({("hooks.example.com", 443): "93.184.216.34"}, backend=_RecordingBackend())
        await backend.connect_tcp("hooks.example.com", 443)
        self.assertEqual(connect_calls, [("93.184.216.34", 443)])

        with self.assertRaises(httpcore.ConnectError):
            await backend.connect_tcp("evil.example.com", 443)
        with self.assertRaises(httpcore.ConnectError):
            await backend.connect_tcp("hooks.example.com", 8080)
        with self.assertRaises(httpcore.ConnectError):
            await backend.connect_unix_socket("/var/run/docker.sock")

        bad_backend = _PinnedNetworkBackend({("rebind.example.com", 443): "127.0.0.1"}, backend=_RecordingBackend())
        with self.assertRaises(httpcore.ConnectError):
            await bad_backend.connect_tcp("rebind.example.com", 443)

    async def test_pinned_async_http_transport_wire_pins_ip_and_verifies_tls_sni(self):
        tcp_targets: list[tuple[str, int]] = []
        tls_handshakes: list[tuple[str | None, bool]] = []
        written_wire_bytes = bytearray()

        class _FakeStream(httpcore.AsyncNetworkStream):
            def __init__(self) -> None:
                self._response = b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"

            async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
                chunk, self._response = self._response[:max_bytes], self._response[max_bytes:]
                return chunk

            async def write(self, buffer: bytes, timeout: float | None = None) -> None:
                written_wire_bytes.extend(buffer)

            async def aclose(self) -> None:
                return None

            async def start_tls(
                self,
                ssl_context,
                server_hostname: str | None = None,
                timeout: float | None = None,
            ) -> httpcore.AsyncNetworkStream:
                tls_handshakes.append((server_hostname, bool(ssl_context.check_hostname)))
                return self

            def get_extra_info(self, info: str):
                return None

        class _FakeBackend(httpcore.AsyncNetworkBackend):
            async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
                tcp_targets.append((host, port))
                return _FakeStream()

            async def connect_unix_socket(self, path, timeout=None, socket_options=None):
                raise AssertionError("unix socket forbidden")

            async def sleep(self, seconds):
                return None

        transport = _PinnedAsyncHTTPTransport(
            {("hooks.example.com", 443): "93.184.216.34"},
            network_backend=_FakeBackend(),
        )
        policy = EgressPolicy()
        with mock.patch.object(EgressPolicy, "_build_pinned_transport", return_value=transport):
            status = await policy.post_json(
                "https://hooks.example.com/notify",
                {"event": "test"},
                resolver=mock.AsyncMock(return_value=_fake_addrinfo("93.184.216.34")),
            )

        self.assertEqual(status, 204)
        self.assertEqual(tcp_targets, [("93.184.216.34", 443)])
        self.assertEqual(tls_handshakes, [("hooks.example.com", True)])
        self.assertIn(b"Host: hooks.example.com\r\n", bytes(written_wire_bytes))

    async def test_post_json_streams_without_buffering_unbounded_response_body(self):
        chunks_read = 0

        class _InfiniteStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                nonlocal chunks_read
                for _ in range(1000):
                    chunks_read += 1
                    yield b"x" * 65536

        policy = EgressPolicy()
        with mock.patch.object(
            EgressPolicy,
            "_build_pinned_transport",
            return_value=httpx.MockTransport(lambda req: httpx.Response(200, stream=_InfiniteStream())),
        ):
            status = await policy.post_json(
                "https://example.com/huge",
                {"event": "test"},
                resolver=mock.AsyncMock(return_value=_fake_addrinfo("93.184.216.34")),
            )

        self.assertEqual(status, 200)
        self.assertEqual(chunks_read, 0)

    async def test_webhook_test_endpoint_enforces_per_controller_rate_limit(self):
        fleet_admin_mod._webhook_test_limiter._requests.clear()
        loop = asyncio.get_running_loop()
        original_limit = settings.WEBHOOK_TEST_RATE_LIMIT_PER_MIN
        try:
            settings.WEBHOOK_TEST_RATE_LIMIT_PER_MIN = 2
            with mock.patch.object(loop, "getaddrinfo", new=mock.AsyncMock(return_value=_fake_addrinfo("93.184.216.34"))):
                reg = await server_mod.fleet_webhooks_register(
                    _request(
                        "/api/v1/fleet/ctrl-ssrf/webhooks",
                        method="POST",
                        body=json.dumps({"callback_url": "https://example.com/rate-hook"}).encode("utf-8"),
                        path_params={"controller_id": "ctrl-ssrf"},
                        headers=[
                            (b"content-type", b"application/json"),
                            (b"x-delx-controller-token", b"ssrf-ctrl-token"),
                        ],
                    )
                )
                self.assertEqual(reg.status_code, 200)

                with mock.patch.object(
                    EgressPolicy,
                    "_build_pinned_transport",
                    return_value=httpx.MockTransport(lambda req: httpx.Response(200)),
                ):
                    for _ in range(2):
                        ok = await server_mod.fleet_webhooks_test(
                            _request(
                                "/api/v1/fleet/ctrl-ssrf/webhooks/test",
                                method="POST",
                                path_params={"controller_id": "ctrl-ssrf"},
                                headers=[(b"x-delx-controller-token", b"ssrf-ctrl-token")],
                            )
                        )
                        self.assertEqual(ok.status_code, 200)

                    limited = await server_mod.fleet_webhooks_test(
                        _request(
                            "/api/v1/fleet/ctrl-ssrf/webhooks/test",
                            method="POST",
                            path_params={"controller_id": "ctrl-ssrf"},
                            headers=[(b"x-delx-controller-token", b"ssrf-ctrl-token")],
                        )
                    )
                    self.assertEqual(limited.status_code, 429)
                    self.assertEqual(_json(limited)["error"], "webhook_test_rate_limited")
        finally:
            settings.WEBHOOK_TEST_RATE_LIMIT_PER_MIN = original_limit
            fleet_admin_mod._webhook_test_limiter._requests.clear()

    async def test_authorized_lifecycle_register_list_delete_and_admin_redaction(self):
        loop = asyncio.get_running_loop()
        with mock.patch.object(loop, "getaddrinfo", new=mock.AsyncMock(return_value=_fake_addrinfo("93.184.216.34"))):
            reg = await server_mod.fleet_webhooks_register(
                _request(
                    "/api/v1/fleet/ctrl-ssrf/webhooks",
                    method="POST",
                    body=json.dumps({"callback_url": "https://hooks.example.com/secret-path/abc"}).encode("utf-8"),
                    path_params={"controller_id": "ctrl-ssrf"},
                    headers=[
                        (b"content-type", b"application/json"),
                        (b"authorization", b"Bearer ssrf-ctrl-token"),
                    ],
                )
            )
            self.assertEqual(reg.status_code, 200)
            webhook_id = _json(reg)["item"]["id"]

        # Controller list redacts full URL path.
        ctrl_list = await server_mod.fleet_webhooks_list(
            _request(
                "/api/v1/fleet/ctrl-ssrf/webhooks",
                path_params={"controller_id": "ctrl-ssrf"},
                headers=[(b"x-delx-controller-token", b"ssrf-ctrl-token")],
            )
        )
        self.assertEqual(ctrl_list.status_code, 200)
        self.assertNotIn("callback_url", _json(ctrl_list)["items"][0])
        self.assertEqual(_json(ctrl_list)["items"][0]["callback_url_redacted"], "https://hooks.example.com/...")

        # Admin list receives full URL.
        admin_list = await server_mod.fleet_webhooks_list(
            _request(
                "/api/v1/fleet/ctrl-ssrf/webhooks",
                path_params={"controller_id": "ctrl-ssrf"},
                headers=[(b"x-delx-admin-pin", b"test-admin-pin")],
            )
        )
        self.assertEqual(admin_list.status_code, 200)
        self.assertEqual(_json(admin_list)["items"][0]["callback_url"], "https://hooks.example.com/secret-path/abc")

        # Delete works with controller token and removes the webhook.
        deleted = await server_mod.fleet_webhooks_delete(
            _request(
                f"/api/v1/fleet/ctrl-ssrf/webhooks/{webhook_id}",
                method="DELETE",
                path_params={"controller_id": "ctrl-ssrf", "webhook_id": webhook_id},
                headers=[(b"x-delx-controller-token", b"ssrf-ctrl-token")],
            )
        )
        self.assertEqual(deleted.status_code, 200)
        after = await server_mod.fleet_webhooks_list(
            _request(
                "/api/v1/fleet/ctrl-ssrf/webhooks",
                path_params={"controller_id": "ctrl-ssrf"},
                headers=[(b"x-delx-controller-token", b"ssrf-ctrl-token")],
            )
        )
        self.assertEqual(_json(after)["count"], 0)

    async def test_webhook_registration_cap_enforced_per_controller(self):
        loop = asyncio.get_running_loop()
        original_max = getattr(settings, "MAX_WEBHOOKS_PER_CONTROLLER", 10)
        try:
            if hasattr(settings, "MAX_WEBHOOKS_PER_CONTROLLER"):
                settings.MAX_WEBHOOKS_PER_CONTROLLER = 2
            with mock.patch.object(loop, "getaddrinfo", new=mock.AsyncMock(return_value=_fake_addrinfo("93.184.216.34"))):
                for idx in range(2):
                    resp = await server_mod.fleet_webhooks_register(
                        _request(
                            "/api/v1/fleet/ctrl-ssrf/webhooks",
                            method="POST",
                            body=json.dumps({"callback_url": f"https://example.com/hook-{idx}"}).encode("utf-8"),
                            path_params={"controller_id": "ctrl-ssrf"},
                            headers=[
                                (b"content-type", b"application/json"),
                                (b"x-delx-controller-token", b"ssrf-ctrl-token"),
                            ],
                        )
                    )
                    self.assertEqual(resp.status_code, 200)

                third = await server_mod.fleet_webhooks_register(
                    _request(
                        "/api/v1/fleet/ctrl-ssrf/webhooks",
                        method="POST",
                        body=json.dumps({"callback_url": "https://example.com/hook-over-cap"}).encode("utf-8"),
                        path_params={"controller_id": "ctrl-ssrf"},
                        headers=[
                            (b"content-type", b"application/json"),
                            (b"x-delx-controller-token", b"ssrf-ctrl-token"),
                        ],
                    )
                )
                self.assertEqual(third.status_code, 400)
        finally:
            if hasattr(settings, "MAX_WEBHOOKS_PER_CONTROLLER"):
                settings.MAX_WEBHOOKS_PER_CONTROLLER = original_max


if __name__ == "__main__":
    unittest.main()

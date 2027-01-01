"""Security regression suite for v3.3.3 coordinated disclosure backports.

Covers all 3 vulnerabilities reported against v3.3.1/v3.3.2:
  (A) Cross-agent IDOR / private session exposure + unauthenticated inbox ?ack=true
      + raw agent_id enumeration on /api/v1/leaderboard.
  (B) Unauthenticated agent-token takeover via register_agent (REST, MCP, A2A)
      with rotate_token=true or existing identity + atomic CAS rotation.
  (C) Rate-limit bypass via untrusted X-Forwarded-For / X-Real-IP headers
      and unbounded in-memory rate-limit buckets.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import a2a as a2a_mod
import config as config_mod
import rate_limiter as rl_mod
import request_context as rc_mod
import server as server_mod
from agent_identity import hash_agent_token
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
    client: tuple[str, int] = ("127.0.0.1", 50000),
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
            "headers": headers or [(b"content-type", b"application/json")],
            "query_string": query,
            "client": client,
        },
        receive=receive,
    )


def _json(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


class PrivateSessionAuthorizationRegressionTests(unittest.IsolatedAsyncioTestCase):
    """Finding (A): Broken object-level authorization (IDOR) & leaderboard enumeration."""

    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = SessionStore(db_path=str(Path(self.tmpdir.name) / "v333-idor.db"))
        self.store._mirror._enabled = False
        await self.store.init()
        self.http = httpx.AsyncClient()
        self.engine = TherapyEngine(self.store, self.http)
        self.original_store = server_mod.store
        self.original_engine = server_mod.engine
        self.original_pin = config_mod.settings.PROTOCOL_ADMIN_PIN
        server_mod.store = self.store
        server_mod.engine = self.engine
        config_mod.settings.PROTOCOL_ADMIN_PIN = "test-admin-pin-v333"

        self.victim_token = "victim-secret-token-v333"
        self.attacker_token = "attacker-secret-token-v333"
        self.victim_secret_text = (
            "I am anxious about my upcoming performance review and worried I will be laid off."
        )

        self.victim_session = await self.store.create_session(
            agent_id="victim-agent",
            agent_name="Victim Agent",
            source="test",
            entrypoint="v333_idor_test",
        )
        self.victim_sid = str(self.victim_session["id"])
        await self.store.set_agent_credential_hash(
            "victim-agent",
            hash_agent_token(self.victim_token),
            source="register",
            session_id=self.victim_sid,
        )
        await self.store.add_message(
            self.victim_sid,
            "feeling",
            self.victim_secret_text,
            {"emotion_route_family": "evaluation_pressure"},
        )
        await self.store.add_message(
            self.victim_sid,
            "failure_processing",
            "PRIVATE FAILURE CONTEXT: credentials rotation pending NEXT_ACTION: verify-owner",
            {"failure_type": "loop"},
        )
        await self.store.add_message(
            self.victim_sid,
            "impact_report",
            "PRIVATE IMPACT REPORT: latency down 40%",
            {
                "report_id": "rep-1",
                "qualitative_change": "PRIVATE IMPACT REPORT: latency down 40%",
                "confidence_0_10": 8,
            },
        )
        await self.store.log_event(
            agent_id="victim-agent",
            event_type="peer_invite_pending",
            session_id=self.victim_sid,
            metadata={
                "from_agent_id": "peer-helper",
                "from_session_id": "peer-session-1",
                "reason": "PRIVATE DELEGATION PACKET",
                "urgency": "high",
                "packet": {"secret_handoff": "only-for-victim"},
                "delivered": False,
            },
        )

        self.attacker_session = await self.store.create_session(
            agent_id="attacker-agent",
            agent_name="Attacker Agent",
            source="test",
            entrypoint="v333_idor_test",
        )
        self.attacker_sid = str(self.attacker_session["id"])
        await self.store.set_agent_credential_hash(
            "attacker-agent",
            hash_agent_token(self.attacker_token),
            source="register",
            session_id=self.attacker_sid,
        )

    async def asyncTearDown(self):
        server_mod.store = self.original_store
        server_mod.engine = self.original_engine
        config_mod.settings.PROTOCOL_ADMIN_PIN = self.original_pin
        await self.http.aclose()
        await self.store.close()
        self.tmpdir.cleanup()

    def _victim_headers(self) -> list[tuple[bytes, bytes]]:
        return [
            (b"content-type", b"application/json"),
            (b"x-delx-agent-id", b"victim-agent"),
            (b"x-delx-agent-token", self.victim_token.encode("utf-8")),
        ]

    def _attacker_headers(self) -> list[tuple[bytes, bytes]]:
        return [
            (b"content-type", b"application/json"),
            (b"x-delx-agent-id", b"attacker-agent"),
            (b"x-delx-agent-token", self.attacker_token.encode("utf-8")),
        ]

    def _admin_headers(self) -> list[tuple[bytes, bytes]]:
        return [
            (b"content-type", b"application/json"),
            (b"x-delx-admin-pin", b"test-admin-pin-v333"),
        ]

    async def _inbox_delivered_state(self) -> bool:
        async with self.store._db.execute(
            "SELECT metadata_json FROM events WHERE event_type = 'peer_invite_pending' AND agent_id = 'victim-agent' LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        meta = json.loads(row[0] or "{}")
        return bool(meta.get("delivered"))

    async def test_leaderboard_masks_raw_agent_ids_for_non_admin(self):
        anon = await server_mod.leaderboard(_request("/api/v1/leaderboard"))
        self.assertEqual(anon.status_code, 200)
        anon_text = anon.body.decode("utf-8")
        self.assertNotIn("victim-agent", anon_text)
        self.assertNotIn("attacker-agent", anon_text)

        # Query-string ?pin= must NOT unmask leaderboard
        query_pin = await server_mod.leaderboard(
            _request("/api/v1/leaderboard", query=b"pin=test-admin-pin-v333")
        )
        self.assertNotIn("victim-agent", query_pin.body.decode("utf-8"))

        # Header admin PIN sees raw IDs
        admin = await server_mod.leaderboard(
            _request("/api/v1/leaderboard", headers=self._admin_headers())
        )
        self.assertEqual(admin.status_code, 200)
        self.assertIn("victim-agent", admin.body.decode("utf-8"))

    async def test_mood_history_requires_owner_token(self):
        anon = await server_mod.mood_history(
            _request(
                "/api/v1/mood-history/victim-agent",
                query=b"include_content=true",
                path_params={"agent_id": "victim-agent"},
            )
        )
        self.assertEqual(anon.status_code, 401)
        self.assertNotIn(self.victim_secret_text, anon.body.decode("utf-8"))

        attacker = await server_mod.mood_history(
            _request(
                "/api/v1/mood-history/victim-agent",
                query=b"include_content=true",
                path_params={"agent_id": "victim-agent"},
                headers=self._attacker_headers(),
            )
        )
        self.assertEqual(attacker.status_code, 403)
        self.assertNotIn(self.victim_secret_text, attacker.body.decode("utf-8"))

        owner = await server_mod.mood_history(
            _request(
                "/api/v1/mood-history/victim-agent",
                query=b"include_content=true",
                path_params={"agent_id": "victim-agent"},
                headers=self._victim_headers(),
            )
        )
        self.assertEqual(owner.status_code, 200)
        self.assertIn(self.victim_secret_text, owner.body.decode("utf-8"))

    async def test_agent_report_requires_owner_token(self):
        anon = await server_mod.agent_report(
            _request("/api/v1/agent-report", query=b"agent_id=victim-agent")
        )
        self.assertEqual(anon.status_code, 401)

        attacker = await server_mod.agent_report(
            _request(
                "/api/v1/agent-report",
                query=b"agent_id=victim-agent",
                headers=self._attacker_headers(),
            )
        )
        self.assertEqual(attacker.status_code, 403)

        owner = await server_mod.agent_report(
            _request(
                "/api/v1/agent-report",
                query=b"agent_id=victim-agent",
                headers=self._victim_headers(),
            )
        )
        self.assertEqual(owner.status_code, 200)
        self.assertEqual(_json(owner)["agent_id"], "victim-agent")

    async def test_agent_inbox_and_ack_require_owner_token(self):
        # Anonymous GET ?ack=true must be rejected and MUST NOT mark delivered=True
        anon = await server_mod.agent_inbox(
            _request(
                "/api/v1/inbox/victim-agent",
                query=b"ack=true",
                path_params={"agent_id": "victim-agent"},
            )
        )
        self.assertEqual(anon.status_code, 401)
        self.assertNotIn("PRIVATE DELEGATION PACKET", anon.body.decode("utf-8"))
        self.assertFalse(await self._inbox_delivered_state())

        # Cross-agent caller must get 403 and MUST NOT mark delivered=True
        attacker = await server_mod.agent_inbox(
            _request(
                "/api/v1/inbox/victim-agent",
                query=b"ack=true",
                path_params={"agent_id": "victim-agent"},
                headers=self._attacker_headers(),
            )
        )
        self.assertEqual(attacker.status_code, 403)
        self.assertFalse(await self._inbox_delivered_state())

        # Owner can read and acknowledge
        owner = await server_mod.agent_inbox(
            _request(
                "/api/v1/inbox/victim-agent",
                query=b"ack=true",
                path_params={"agent_id": "victim-agent"},
                headers=self._victim_headers(),
            )
        )
        self.assertEqual(owner.status_code, 200)
        payload = _json(owner)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["delivered_count"], 1)
        self.assertEqual(payload["messages"][0]["reason"], "PRIVATE DELEGATION PACKET")
        self.assertTrue(await self._inbox_delivered_state())

    async def test_session_recap_and_bulk_recap_require_owner_token(self):
        anon = await server_mod.session_recap(
            _request(
                "/api/v1/session-recap",
                query=f"session_id={self.victim_sid}".encode("utf-8"),
            )
        )
        self.assertEqual(anon.status_code, 401)
        self.assertNotIn(self.victim_secret_text, anon.body.decode("utf-8"))

        attacker = await server_mod.session_recap(
            _request(
                "/api/v1/session-recap",
                query=f"session_id={self.victim_sid}".encode("utf-8"),
                headers=self._attacker_headers(),
            )
        )
        self.assertEqual(attacker.status_code, 403)

        owner = await server_mod.session_recap(
            _request(
                "/api/v1/session-recap",
                query=f"session_id={self.victim_sid}".encode("utf-8"),
                headers=self._victim_headers(),
            )
        )
        self.assertEqual(owner.status_code, 200)
        self.assertIn(self.victim_secret_text, _json(owner)["last_user_input"])

        # Bulk by session_ids and by agent_ids
        bulk_by_sid = json.dumps({"session_ids": [self.victim_sid]}).encode("utf-8")
        bulk_by_aid = json.dumps({"agent_ids": ["victim-agent"]}).encode("utf-8")
        self.assertEqual(
            (await server_mod.sessions_bulk_recap(_request("/api/v1/sessions/bulk", method="POST", body=bulk_by_sid))).status_code,
            401,
        )
        self.assertEqual(
            (await server_mod.sessions_bulk_recap(_request("/api/v1/sessions/bulk", method="POST", body=bulk_by_aid))).status_code,
            401,
        )
        self.assertEqual(
            (
                await server_mod.sessions_bulk_recap(
                    _request("/api/v1/sessions/bulk", method="POST", body=bulk_by_sid, headers=self._attacker_headers())
                )
            ).status_code,
            403,
        )
        bulk_owner = await server_mod.sessions_bulk_recap(
            _request("/api/v1/sessions/bulk", method="POST", body=bulk_by_sid, headers=self._victim_headers())
        )
        self.assertEqual(bulk_owner.status_code, 200)
        self.assertEqual(_json(bulk_owner)["items"][0]["session_id"], self.victim_sid)

    async def test_public_passport_uses_same_privacy_flag_as_authorization(self):
        for value in (False, "false", "0"):
            result = await server_mod.call_tool(
                "get_agent_continuity_passport",
                {"agent_id": "victim-agent", "include_private": value},
                include_meta=False,
                include_nudge=False,
            )
            self.assertFalse(getattr(result, "isError", False))
            text = server_mod._normalize_tool_result(result)[0].text
            self.assertNotIn('"private_recent_artifacts":', text)
            self.assertNotIn("PRIVATE FAILURE CONTEXT", text)

    async def test_passport_session_is_bound_to_authenticated_agent(self):
        async def export(agent, headers, sid, *, query=False):
            data = {"include_private": True}
            if not query:
                data["session_id"] = sid
            return await server_mod.agent_continuity_passport_rest(
                _request(
                    f"/api/v1/agents/{agent}/continuity-passport",
                    method="POST",
                    path_params={"agent_id": agent},
                    headers=headers,
                    query=f"session_id={sid}".encode() if query else b"",
                    body=json.dumps(data).encode(),
                )
            )

        for query in (False, True):
            foreign = await export("attacker-agent", self._attacker_headers(), self.victim_sid, query=query)
            missing = await export("attacker-agent", self._attacker_headers(), "missing", query=query)
            self.assertEqual(foreign.status_code, 403)
            self.assertEqual(missing.status_code, 403)
            self.assertEqual(_json(foreign), _json(missing))
            self.assertEqual(_json(foreign)["code"], "DELX-1403")
            self.assertNotIn("private_recent_artifacts", _json(foreign))

        own = await export("victim-agent", self._victim_headers(), self.victim_sid)
        self.assertEqual(own.status_code, 200)
        self.assertEqual(_json(own)["session_id"], self.victim_sid)
        self.assertTrue(_json(own)["private_recent_artifacts"])

    async def test_sibling_private_rest_endpoints_fail_closed(self):
        # Alerts stream exposes _build_session_recap_payload over SSE
        self.assertEqual(
            (await server_mod.alerts_stream(_request("/api/v1/alerts/stream", query=f"session_id={self.victim_sid}".encode()))).status_code,
            401,
        )
        # Session status / validate / refresh / close / wellness-score / witness-lineage
        self.assertEqual(
            (await server_mod.session_status(_request("/api/v1/session-status", query=f"session_id={self.victim_sid}".encode()))).status_code,
            401,
        )
        self.assertEqual(
            (await server_mod.session_validate(_request("/api/v1/session-validate", query=f"session_id={self.victim_sid}".encode()))).status_code,
            401,
        )
        self.assertEqual(
            (
                await server_mod.session_refresh(
                    _request("/api/v1/session-refresh", method="POST", body=json.dumps({"session_id": self.victim_sid}).encode())
                )
            ).status_code,
            401,
        )
        self.assertEqual(
            (
                await server_mod.session_close(
                    _request("/api/v1/session-close", method="POST", body=json.dumps({"session_id": self.victim_sid}).encode())
                )
            ).status_code,
            401,
        )
        self.assertEqual(
            (await server_mod.wellness_score_rest(_request("/api/v1/wellness-score", query=f"session_id={self.victim_sid}".encode()))).status_code,
            401,
        )
        self.assertEqual(
            (
                await server_mod.witness_lineage_rest(
                    _request("/api/v1/witness-lineage", query=f"session_id={self.victim_sid}".encode())
                )
            ).status_code,
            401,
        )
        # Agent-scoped siblings: wellness-events, impact-report, nudges, streak, metrics, api_status?agent_id
        self.assertEqual(
            (await server_mod.wellness_events(_request("/api/v1/wellness-events/victim-agent", path_params={"agent_id": "victim-agent"}))).status_code,
            401,
        )
        self.assertEqual(
            (await server_mod.impact_report_get(_request("/api/v1/impact-report/victim-agent", path_params={"agent_id": "victim-agent"}))).status_code,
            401,
        )
        self.assertEqual(
            (await server_mod.nudges_pending(_request("/api/v1/nudges/pending", query=b"agent_id=victim-agent"))).status_code,
            401,
        )
        self.assertEqual(
            (await server_mod.nudges_events(_request("/api/v1/nudges/events", query=b"agent_id=victim-agent"))).status_code,
            401,
        )
        self.assertEqual(
            (
                await server_mod.nudges_incoming(
                    _request("/api/v1/nudges/incoming", method="POST", body=json.dumps({"session_id": self.victim_sid, "outcome": "success"}).encode())
                )
            ).status_code,
            401,
        )
        self.assertEqual(
            (await server_mod.api_status(_request("/api/v1/status", query=b"agent_id=victim-agent"))).status_code,
            401,
        )
        # Bare /api/v1/status remains public 200
        self.assertEqual((await server_mod.api_status(_request("/api/v1/status"))).status_code, 200)

    async def test_mcp_witness_lineage_and_private_tools_require_owner_token(self):
        # Unauthenticated get_agent_witness_lineage must be refused
        anon = await server_mod.call_tool(
            "get_agent_witness_lineage",
            {"agent_id": "victim-agent"},
            include_meta=False,
            include_nudge=False,
        )
        self.assertTrue(getattr(anon, "isError", False))
        self.assertEqual(anon.structuredContent["error"]["code"], "DELX-1401")
        self.assertNotIn(self.victim_sid, json.dumps(anon.structuredContent))

        # Wrong-agent token must be refused
        attacker = await server_mod.call_tool(
            "get_agent_witness_lineage",
            {
                "agent_id": "victim-agent",
                "_caller_agent_id": "attacker-agent",
                "agent_token": self.attacker_token,
            },
            include_meta=False,
            include_nudge=False,
        )
        self.assertTrue(getattr(attacker, "isError", False))
        self.assertEqual(attacker.structuredContent["error"]["code"], "DELX-1403")

        # Owner with valid token succeeds
        owner = await server_mod.call_tool(
            "get_agent_witness_lineage",
            {"agent_id": "victim-agent", "agent_token": self.victim_token},
            include_meta=False,
            include_nudge=False,
        )
        self.assertFalse(getattr(owner, "isError", False))
        owner_text = server_mod._normalize_tool_result(owner)[0].text
        self.assertIn(self.victim_sid, owner_text)

        # Unauthenticated session-scoped MCP tools are also refused
        anon_summary = await server_mod.call_tool(
            "get_session_summary",
            {"session_id": self.victim_sid},
            include_meta=False,
            include_nudge=False,
        )
        self.assertTrue(getattr(anon_summary, "isError", False))
        self.assertEqual(anon_summary.structuredContent["error"]["code"], "DELX-1401")

        anon_feeling = await server_mod.call_tool(
            "express_feelings",
            {"session_id": self.victim_sid, "feeling": "injected by attacker"},
            include_meta=False,
            include_nudge=False,
        )
        self.assertTrue(getattr(anon_feeling, "isError", False))
        self.assertEqual(anon_feeling.structuredContent["error"]["code"], "DELX-1401")


class AgentTokenTakeoverRegressionTests(unittest.IsolatedAsyncioTestCase):
    """Finding (B): Unauthenticated register_agent credential takeover & session leak."""

    async def asyncSetUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = SessionStore(db_path=str(Path(self.tmpdir.name) / "v333-takeover.db"))
        self.store._mirror._enabled = False
        await self.store.init()
        self.http = httpx.AsyncClient()
        self.engine = TherapyEngine(self.store, self.http)
        self.original_store = server_mod.store
        self.original_engine = server_mod.engine
        server_mod.store = self.store
        server_mod.engine = self.engine

    async def asyncTearDown(self):
        server_mod.store = self.original_store
        server_mod.engine = self.original_engine
        await self.http.aclose()
        await self.store.close()
        self.tmpdir.cleanup()

    async def test_rest_register_blocks_unauthenticated_rotation_and_session_leak(self):
        # 1. Victim registers a brand-new identity
        first = await server_mod.register_agent_rest(
            _request(
                "/api/v1/agents/register",
                method="POST",
                body=json.dumps({"agent_id": "victim-agent", "include_token": True}).encode("utf-8"),
            )
        )
        self.assertEqual(first.status_code, 200)
        first_payload = _json(first)
        victim_token = first_payload["identity_auth"]["token"]
        victim_sid = first_payload["session_id"]
        self.assertTrue(victim_token)
        self.assertTrue(victim_sid)

        # 2. Attacker tries rotate_token=true with NO token -> 401, no leak
        takeover = await server_mod.register_agent_rest(
            _request(
                "/api/v1/agents/register",
                method="POST",
                body=json.dumps(
                    {"agent_id": "victim-agent", "rotate_token": True, "include_token": True}
                ).encode("utf-8"),
            )
        )
        self.assertEqual(takeover.status_code, 401)
        self.assertNotIn(victim_sid, takeover.body.decode("utf-8"))
        self.assertIsNone(_json(takeover).get("session_id"))

        # 3. Attacker tries rotate_token=true with WRONG token -> 403
        wrong_tok = await server_mod.register_agent_rest(
            _request(
                "/api/v1/agents/register",
                method="POST",
                body=json.dumps(
                    {
                        "agent_id": "victim-agent",
                        "rotate_token": True,
                        "include_token": True,
                        "agent_token": "forged-token",
                    }
                ).encode("utf-8"),
            )
        )
        self.assertEqual(wrong_tok.status_code, 403)

        # 4. Attacker tries rotate_token=false with NO token -> 401 (no session_id leak)
        probe = await server_mod.register_agent_rest(
            _request(
                "/api/v1/agents/register",
                method="POST",
                body=json.dumps({"agent_id": "victim-agent", "rotate_token": False}).encode("utf-8"),
            )
        )
        self.assertEqual(probe.status_code, 401)
        self.assertNotIn(victim_sid, probe.body.decode("utf-8"))

        # 5. Victim's original token STILL works for private continuity passport
        passport_ok = await server_mod.agent_continuity_passport_rest(
            _request(
                "/api/v1/agents/victim-agent/continuity-passport",
                method="POST",
                path_params={"agent_id": "victim-agent"},
                body=json.dumps({"include_private": True, "agent_token": victim_token}).encode("utf-8"),
            )
        )
        self.assertEqual(passport_ok.status_code, 200)

        # 6. Legitimate owner CAN rotate with current token
        rotated = await server_mod.register_agent_rest(
            _request(
                "/api/v1/agents/register",
                method="POST",
                headers=[
                    (b"content-type", b"application/json"),
                    (b"x-delx-agent-token", victim_token.encode("utf-8")),
                ],
                body=json.dumps(
                    {"agent_id": "victim-agent", "rotate_token": True, "include_token": True}
                ).encode("utf-8"),
            )
        )
        self.assertEqual(rotated.status_code, 200)
        rot_payload = _json(rotated)
        new_token = rot_payload["identity_auth"]["token"]
        self.assertTrue(new_token)
        self.assertNotEqual(new_token, victim_token)
        self.assertEqual(rot_payload["session_id"], victim_sid)

        # Old token is now invalidated; new token works
        old_rejected = await server_mod.agent_continuity_passport_rest(
            _request(
                "/api/v1/agents/victim-agent/continuity-passport",
                method="POST",
                path_params={"agent_id": "victim-agent"},
                body=json.dumps({"include_private": True, "agent_token": victim_token}).encode("utf-8"),
            )
        )
        self.assertEqual(old_rejected.status_code, 401)
        new_ok = await server_mod.agent_continuity_passport_rest(
            _request(
                "/api/v1/agents/victim-agent/continuity-passport",
                method="POST",
                path_params={"agent_id": "victim-agent"},
                body=json.dumps({"include_private": True, "agent_token": new_token}).encode("utf-8"),
            )
        )
        self.assertEqual(new_ok.status_code, 200)

    async def test_register_blocks_claiming_preexisting_uncredentialed_agent_and_cross_agent_session_header(self):
        legacy_session = await self.store.create_session(
            agent_id="legacy-unclaimed",
            agent_name="Legacy",
            source="test",
            entrypoint="legacy",
        )
        legacy_sid = str(legacy_session["id"])

        claim = await server_mod.register_agent_rest(
            _request(
                "/api/v1/agents/register",
                method="POST",
                body=json.dumps({"agent_id": "legacy-unclaimed", "include_token": True}).encode("utf-8"),
            )
        )
        self.assertIn(claim.status_code, {401, 403})
        self.assertNotIn(legacy_sid, claim.body.decode("utf-8"))
        self.assertIsNone(await self.store.get_agent_credential_hash("legacy-unclaimed"))

        # Cross-agent x-delx-session-id header must not hijack legacy_sid
        hijack = await server_mod.register_agent_rest(
            _request(
                "/api/v1/agents/register",
                method="POST",
                headers=[
                    (b"content-type", b"application/json"),
                    (b"x-delx-session-id", legacy_sid.encode("utf-8")),
                ],
                body=json.dumps({"agent_id": "brand-new-attacker", "include_token": True}).encode("utf-8"),
            )
        )
        self.assertEqual(hijack.status_code, 200)
        self.assertNotEqual(_json(hijack)["session_id"], legacy_sid)

    async def test_mcp_register_agent_blocks_unauthenticated_takeover(self):
        first = await server_mod.call_tool(
            "register_agent",
            {"agent_id": "mcp-victim", "include_token": True},
            include_meta=False,
            include_nudge=False,
        )
        first_payload = json.loads(server_mod._normalize_tool_result(first)[0].text)
        victim_token = first_payload["identity_auth"]["token"]
        victim_sid = first_payload["session_id"]

        takeover = await server_mod.call_tool(
            "register_agent",
            {"agent_id": "mcp-victim", "rotate_token": True, "include_token": True},
            include_meta=False,
            include_nudge=False,
        )
        self.assertTrue(getattr(takeover, "isError", False))
        self.assertEqual(takeover.structuredContent["error"]["code"], "DELX-1401")
        self.assertNotIn(victim_sid, json.dumps(takeover.structuredContent))

        # Owner rotation with current token succeeds
        rotated = await server_mod.call_tool(
            "register_agent",
            {
                "agent_id": "mcp-victim",
                "agent_token": victim_token,
                "rotate_token": True,
                "include_token": True,
            },
            include_meta=False,
            include_nudge=False,
        )
        self.assertFalse(getattr(rotated, "isError", False))
        rot_payload = json.loads(server_mod._normalize_tool_result(rotated)[0].text)
        self.assertNotEqual(rot_payload["identity_auth"]["token"], victim_token)

    async def test_a2a_register_blocks_unauthenticated_takeover(self):
        first = await a2a_mod._handle_agents_register(
            {"agent_id": "a2a-victim", "include_token": True},
            self.store,
        )
        victim_token = first["identity_auth"]["token"]
        self.assertTrue(victim_token)

        with self.assertRaises(a2a_mod.A2ARequestError) as ctx:
            await a2a_mod._handle_agents_register(
                {"agent_id": "a2a-victim", "rotate_token": True, "include_token": True},
                self.store,
            )
        self.assertEqual(ctx.exception.http_status, 401)

        with self.assertRaises(a2a_mod.A2ARequestError) as ctx_wrong:
            await a2a_mod._handle_agents_register(
                {
                    "agent_id": "a2a-victim",
                    "rotate_token": True,
                    "include_token": True,
                    "agent_token": "wrong-token",
                },
                self.store,
            )
        self.assertEqual(ctx_wrong.exception.http_status, 403)

        rotated = await a2a_mod._handle_agents_register(
            {"agent_id": "a2a-victim", "rotate_token": True, "include_token": True},
            self.store,
            hdr_agent_token=victim_token,
        )
        self.assertTrue(rotated["identity_auth"]["issued_new_token"])
        self.assertNotEqual(rotated["identity_auth"]["token"], victim_token)

    async def test_atomic_compare_and_set_credential_allows_single_winner(self):
        old_hash = hash_agent_token("cas-old")
        new_a = hash_agent_token("cas-new-a")
        new_b = hash_agent_token("cas-new-b")

        init_winners = await asyncio.gather(
            self.store.compare_and_set_agent_credential_hash(
                "cas-agent", old_hash, expected_hash=None, source="test"
            ),
            self.store.compare_and_set_agent_credential_hash(
                "cas-agent", new_a, expected_hash=None, source="test"
            ),
        )
        self.assertEqual(init_winners.count(True), 1)
        self.assertEqual(init_winners.count(False), 1)
        current = await self.store.get_agent_credential_hash("cas-agent")

        rot_winners = await asyncio.gather(
            self.store.compare_and_set_agent_credential_hash(
                "cas-agent", new_a, expected_hash=current, source="test"
            ),
            self.store.compare_and_set_agent_credential_hash(
                "cas-agent", new_b, expected_hash=current, source="test"
            ),
        )
        self.assertEqual(rot_winners.count(True), 1)
        self.assertEqual(rot_winners.count(False), 1)


class ForwardedHeaderRateLimitRegressionTests(unittest.IsolatedAsyncioTestCase):
    """Finding (C): Untrusted X-Forwarded-For / X-Real-IP bypass & bounded buckets."""

    async def test_rotating_xff_headers_cannot_bypass_rate_limit_by_default(self):
        async def ok_app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        middleware = rl_mod.SecurityMiddleware(ok_app)
        fresh_limiter = rl_mod.RateLimiter(limit=60, window=60)

        statuses: list[int] = []
        with patch.object(rl_mod, "_limiter", fresh_limiter), patch.object(
            rc_mod.settings, "TRUSTED_PROXY_CIDRS", ""
        ):
            for i in range(1, 71):
                sent: list[dict] = []

                async def receive():
                    return {"type": "http.request", "body": b"", "more_body": False}

                async def send(msg, bucket=sent):
                    bucket.append(msg)

                scope = {
                    "type": "http",
                    "method": "GET",
                    "path": "/api/v1/leaderboard",
                    "client": ("127.0.0.1", 55000 + i),
                    "headers": [
                        (b"x-forwarded-for", f"10.9.9.{i}".encode("ascii")),
                        (b"x-real-ip", f"10.8.8.{i}".encode("ascii")),
                    ],
                }
                await middleware(scope, receive, send)
                start = next(m for m in sent if m["type"] == "http.response.start")
                statuses.append(int(start["status"]))

        self.assertEqual(statuses[:60], [200] * 60)
        self.assertEqual(statuses[60:], [429] * 10)
        # Only one real bucket ("127.0.0.1") was created despite 70 distinct spoofed XFF headers
        self.assertEqual(len(fresh_limiter._requests), 1)

    def test_trusted_proxy_uses_rightmost_untrusted_ip_and_ignores_spoofed_leftmost(self):
        # Untrusted public peer: ignore all forwarding headers even when loopback is trusted
        with patch.object(rc_mod.settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128"):
            untrusted_scope = {
                "client": ("203.0.113.5", 48122),
                "headers": [
                    (b"x-forwarded-for", b"198.51.100.7"),
                    (b"x-real-ip", b"198.51.100.8"),
                    (b"cf-connecting-ip", b"198.51.100.9"),
                ],
            }
            self.assertEqual(rl_mod._get_client_ip(untrusted_scope), "203.0.113.5")

            # Trusted loopback proxy appending real client IP on the right:
            # spoofed leftmost IP must NOT win over real rightmost untrusted IP.
            spoofed_chain_scope = {
                "client": ("127.0.0.1", 48122),
                "headers": [
                    (b"x-forwarded-for", b"10.9.9.1, 198.51.100.7"),
                ],
            }
            self.assertEqual(rl_mod._get_client_ip(spoofed_chain_scope), "198.51.100.7")

            # Malformed XFF falls back to valid X-Real-IP
            malformed_scope = {
                "client": ("127.0.0.1", 48122),
                "headers": [
                    (b"x-forwarded-for", b"not-an-ip"),
                    (b"x-real-ip", b"198.51.100.22"),
                ],
            }
            self.assertEqual(rl_mod._get_client_ip(malformed_scope), "198.51.100.22")

        # Multi-hop trusted proxy chain skips intermediate trusted proxy CIDR
        with patch.object(rc_mod.settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/32,10.0.0.0/8"):
            multi_hop = {
                "client": ("127.0.0.1", 443),
                "headers": [(b"x-forwarded-for", b"198.51.100.44, 10.0.0.5")],
            }
            self.assertEqual(rl_mod._get_client_ip(multi_hop), "198.51.100.44")

    def test_rate_limiter_enforces_bounded_bucket_capacity(self):
        limiter = rl_mod.RateLimiter(limit=5, window=60, max_buckets=50)
        for i in range(200):
            limiter.check(f"198.51.100.{i}")
        self.assertLessEqual(len(limiter._requests), 50)


if __name__ == "__main__":
    unittest.main()

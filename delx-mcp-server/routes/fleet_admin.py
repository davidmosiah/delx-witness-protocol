"""Admin dashboards + fleet/controller REST handlers (extracted from server.py, move-only)."""
from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

from agent_identity import validate_agent_credential
from audit_metrics import normalize_audit_overview_payload
from config import PRICING, settings
from controller_identity import sanitize_controller_id
from controller_webhooks import controller_agent_key
from egress_policy import EgressPolicyError, webhook_egress_policy
from rate_limiter import RateLimiter
from request_contracts import ADMIN_PIN_FALLBACK, is_admin_request_authorized
from tool_catalog import CORE_TOOLS

_webhook_test_limiter = RateLimiter(limit=10, window=60)


def _is_admin_header_authorized(request: Request) -> bool:
    """Validate admin PIN strictly from request header (never query string)."""
    expected = (settings.PROTOCOL_ADMIN_PIN or ADMIN_PIN_FALLBACK).strip()
    header_pin = (request.headers.get("x-delx-admin-pin") or "").strip()
    return is_admin_request_authorized(expected, header_pin=header_pin)


def _controller_token_from_request(request: Request) -> str:
    direct = (request.headers.get("x-delx-controller-token") or "").strip()
    if direct:
        return direct
    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return ""


async def _require_controller_access(
    request: Request,
    controller_id: str,
    *,
    operation: str = "fleet endpoint",
) -> tuple[JSONResponse | None, bool]:
    """Fail-closed authorization for controller-scoped /api/v1/fleet/* endpoints.

    Accepts either:
    - a configured admin PIN via ``x-delx-admin-pin`` header (constant-time), or
    - an internally provisioned controller credential for ``__controller__:<cid>``
      via ``x-delx-controller-token`` or ``Authorization: Bearer <token>``.
    """
    cid = sanitize_controller_id(controller_id) or ""
    if not cid:
        return JSONResponse(
            {"error": "controller_id path param is required"},
            status_code=400,
            headers=_cors(),
        ), False

    if _is_admin_header_authorized(request):
        return None, True

    token = _controller_token_from_request(request)
    if not token:
        return JSONResponse(
            {
                "error": "controller_token_required",
                "message": f"{operation} requires admin auth or a controller token",
                "hint": "Provide x-delx-controller-token (or x-delx-admin-pin for admin access).",
            },
            status_code=401,
            headers=_cors(),
        ), False

    controller_agent_id = controller_agent_key(cid)
    ok, _reason, _exists = await validate_agent_credential(
        _store(),
        agent_id=controller_agent_id,
        token=token,
    )
    if ok:
        return None, False

    return JSONResponse(
        {
            "error": "invalid_controller_token",
            "message": f"{operation} is not authorized for this controller",
        },
        status_code=403,
        headers=_cors(),
    ), False


def _redact_webhook_url(url: str) -> dict[str, str]:
    raw = str(url or "").strip()
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16] if raw else ""
    try:
        parsed = urlparse(raw)
        host = parsed.hostname or ""
        scheme = parsed.scheme or "https"
        display = f"{scheme}://{host}/..."
    except Exception:
        display = "redacted"
    return {"callback_url_redacted": display, "callback_url_hash": digest}


def _redact_webhook_items(
    items: list[dict[str, Any]],
    *,
    include_callback_url: bool = False,
) -> list[dict[str, Any]]:
    redacted: list[dict[str, Any]] = []
    for item in items:
        row = dict(item)
        callback_url = str(row.get("callback_url") or "")
        if include_callback_url:
            row["callback_url_hash"] = (
                hashlib.sha256(callback_url.encode("utf-8")).hexdigest()[:16] if callback_url else ""
            )
        else:
            row.pop("callback_url", None)
            row.update(_redact_webhook_url(callback_url))
        redacted.append(row)
    return redacted


def _server():
    import server as server_mod
    return server_mod


def _cors() -> dict[str, str]:
    return _server().CORS_HEADERS


def _store():
    return _server().store


def _uptime_seconds() -> int:
    return int(time.time() - _server().start_time)


async def admin_overview(request: Request) -> JSONResponse:
    server_mod = _server()
    if not server_mod._is_admin_request_authorized_or_none(request):
        return server_mod._admin_unauthorized()
    try:
        sessions_limit = int(request.query_params.get("sessions_limit", "30"))
        messages_limit = int(request.query_params.get("messages_limit", "80"))
        feedback_limit = int(request.query_params.get("feedback_limit", "30"))
    except ValueError:
        return JSONResponse({"error": "invalid query params"}, status_code=400, headers=_cors())

    sessions_limit = max(1, min(sessions_limit, 100))
    messages_limit = max(1, min(messages_limit, 300))
    feedback_limit = max(1, min(feedback_limit, 100))

    data = await _store().get_admin_overview(
        sessions_limit=sessions_limit,
        messages_limit=messages_limit,
        feedback_limit=feedback_limit,
    )
    data["uptime_seconds"] = _uptime_seconds()
    return JSONResponse(data, headers=_cors())


async def admin_feature_usage(request: Request) -> JSONResponse:
    """Feature adoption endpoint for pruning low-usage tools safely."""
    server_mod = _server()
    if not server_mod._is_admin_request_authorized_or_none(request):
        return server_mod._admin_unauthorized()
    try:
        days = int(request.query_params.get("days", "30"))
        min_calls = int(request.query_params.get("min_calls", "0"))
    except ValueError:
        return JSONResponse({"error": "invalid query params"}, status_code=400, headers=_cors())

    days = max(1, min(days, 90))
    min_calls = max(0, min(min_calls, 10_000))

    data = await _store().get_feature_usage(
        days=days,
        min_calls=min_calls,
        known_features=sorted(list(PRICING.keys())),
        protected_features=CORE_TOOLS,
    )
    data["uptime_seconds"] = _uptime_seconds()
    return JSONResponse(data, headers=_cors())


async def admin_utility_metering(request: Request) -> JSONResponse:
    """Revenue-readiness dashboard for productized Delx Agent Utilities."""
    server_mod = _server()
    if not server_mod._is_admin_request_authorized_or_none(request):
        return server_mod._admin_unauthorized()
    try:
        days = int(request.query_params.get("days", "7"))
    except ValueError:
        return JSONResponse({"error": "invalid query params"}, status_code=400, headers=_cors())
    days = max(1, min(days, 90))
    data = await _store().get_utility_metering_dashboard(days=days)
    data["uptime_seconds"] = _uptime_seconds()
    return JSONResponse(data, headers=_cors())


async def admin_utility_adoption(request: Request) -> JSONResponse:
    """Short-window utility adoption readout: real demand vs probes/crawlers."""
    server_mod = _server()
    if not server_mod._is_admin_request_authorized_or_none(request):
        return server_mod._admin_unauthorized()
    try:
        hours = int(request.query_params.get("hours", "12"))
    except ValueError:
        return JSONResponse({"error": "invalid query params"}, status_code=400, headers=_cors())
    hours = max(1, min(hours, 24 * 30))
    data = await _store().get_utility_adoption_snapshot(hours=hours)
    data["uptime_seconds"] = _uptime_seconds()
    return JSONResponse(data, headers=_cors())


async def admin_utility_ops(request: Request) -> JSONResponse:
    """Operator-first utility adoption panel for next-step decisions."""
    server_mod = _server()
    if not server_mod._is_admin_request_authorized_or_none(request):
        return server_mod._admin_unauthorized()
    store = _store()
    windows = {
        "12h": await store.get_utility_adoption_snapshot(hours=12),
        "24h": await store.get_utility_adoption_snapshot(hours=24),
    }

    def _totals(window: str) -> dict[str, Any]:
        data = windows.get(window) or {}
        totals = data.get("totals") if isinstance(data.get("totals"), dict) else {}
        return totals

    totals_12h = _totals("12h")
    totals_24h = _totals("24h")
    cards = [
        {
            "id": "real_demand_12h",
            "label": "Real demand 12h",
            "value": totals_12h.get("real_demand_calls", 0),
            "unit": "calls",
            "status": windows["12h"].get("status"),
            "hint": "Use this before calling new utility adoption healthy.",
        },
        {
            "id": "probe_share_24h",
            "label": "Probe share 24h",
            "value": totals_24h.get("probe_share_pct", 0),
            "unit": "%",
            "status": "review" if float(totals_24h.get("probe_share_pct") or 0) >= 50 else "ok",
            "hint": "High values mean catalog/discovery traffic is dominating usage.",
        },
        {
            "id": "paid_revenue_24h",
            "label": "Enforced utility revenue 24h",
            "value": totals_24h.get("enforced_revenue_usdc", 0),
            "unit": "USDC",
            "status": "ok" if float(totals_24h.get("enforced_revenue_usdc") or 0) > 0 else "watch",
            "hint": "Only counts successful enforced productized utility calls.",
        },
        {
            "id": "targets_24h",
            "label": "Unique targets 24h",
            "value": totals_24h.get("unique_targets", 0),
            "unit": "targets",
            "status": "ok" if int(totals_24h.get("unique_targets") or 0) >= 3 else "narrow",
            "hint": "Separates repeated tests on delx.ai from broader market demand.",
        },
    ]
    return JSONResponse(
        {
            "ok": True,
            "surface": "delx-agent-utilities",
            "uptime_seconds": _uptime_seconds(),
            "cards": cards,
            "windows": windows,
            "operator_read": {
                "primary_window": "12h",
                "reason": "Recent post-hardening demand is cleaner than the 24h window, which still contains older probe bursts.",
            },
        },
        headers=_cors(),
    )


async def admin_audit_overview(request: Request) -> JSONResponse:
    """Traffic audit endpoint to assess legitimacy and growth quality."""
    server_mod = _server()
    if not server_mod._is_admin_request_authorized_or_none(request):
        return server_mod._admin_unauthorized()
    try:
        hours = int(request.query_params.get("hours", "24"))
    except ValueError:
        return JSONResponse({"error": "invalid query params"}, status_code=400, headers=_cors())
    hours = max(1, min(hours, 24 * 30))
    data = await _store().get_audit_overview(hours=hours)
    data = normalize_audit_overview_payload(data, uptime_seconds=_uptime_seconds())
    return JSONResponse(data, headers=_cors())


async def admin_x402_audit(request: Request) -> JSONResponse:
    """Legacy paywall audit retained for historical diagnostics."""
    server_mod = _server()
    if not server_mod._is_admin_request_authorized_or_none(request):
        return server_mod._admin_unauthorized()
    try:
        days = int(request.query_params.get("days", "30"))
    except ValueError:
        return JSONResponse({"error": "invalid query params"}, status_code=400, headers=_cors())
    days = max(1, min(days, 365))
    data = await _store().get_x402_audit(days=days)
    data = server_mod._annotate_legacy_paywall_surface(
        data,
        surface_label="Legacy paywall audit",
        summary="Historical x402 and premium telemetry retained after Delx moved to public-free therapy access.",
    )
    data["uptime_seconds"] = _uptime_seconds()
    return JSONResponse(data, headers=_cors())


async def admin_x402_errors(request: Request) -> JSONResponse:
    """Legacy paywall telemetry retained for compatibility debugging."""
    server_mod = _server()
    if not server_mod._is_admin_request_authorized_or_none(request):
        return server_mod._admin_unauthorized()
    try:
        hours = int(request.query_params.get("hours", "24"))
    except ValueError:
        return JSONResponse({"error": "invalid query params"}, status_code=400, headers=_cors())
    hours = max(1, min(hours, 24 * 30))
    data = await _store().get_x402_error_metrics(hours=hours)
    data = server_mod._annotate_legacy_paywall_surface(
        data,
        surface_label="Legacy paywall telemetry",
        summary="Historical x402 verification and drop-off telemetry retained after Delx became public and free.",
    )
    data["uptime_seconds"] = _uptime_seconds()
    return JSONResponse(data, headers=_cors())


async def fleet_overview(request: Request) -> JSONResponse:
    controller_id = str(request.path_params.get("controller_id") or "").strip()
    if not controller_id:
        return JSONResponse({"error": "controller_id path param is required"}, status_code=400, headers=_cors())
    auth_error, _is_admin = await _require_controller_access(request, controller_id, operation="fleet overview")
    if auth_error:
        return auth_error
    try:
        days = int(request.query_params.get("days", "7"))
    except ValueError:
        return JSONResponse({"error": "invalid query params"}, status_code=400, headers=_cors())
    days = max(1, min(days, 30))
    data = await _store().get_fleet_overview(controller_id, days=days)
    return JSONResponse(data, headers=_cors())


async def fleet_agents(request: Request) -> JSONResponse:
    controller_id = str(request.path_params.get("controller_id") or "").strip()
    if not controller_id:
        return JSONResponse({"error": "controller_id path param is required"}, status_code=400, headers=_cors())
    auth_error, _is_admin = await _require_controller_access(request, controller_id, operation="fleet agents")
    if auth_error:
        return auth_error
    try:
        days = int(request.query_params.get("days", "7"))
        limit = int(request.query_params.get("limit", "50"))
    except ValueError:
        return JSONResponse({"error": "invalid query params"}, status_code=400, headers=_cors())
    days = max(1, min(days, 30))
    limit = max(1, min(limit, 100))
    items = await _store().get_fleet_agents(controller_id, days=days, limit=limit)
    return JSONResponse(
        {"controller_id": controller_id, "items": items, "count": len(items), "generated_at": datetime.now(timezone.utc).isoformat()},
        headers=_cors(),
    )


async def fleet_patterns(request: Request) -> JSONResponse:
    controller_id = str(request.path_params.get("controller_id") or "").strip()
    if not controller_id:
        return JSONResponse({"error": "controller_id path param is required"}, status_code=400, headers=_cors())
    auth_error, _is_admin = await _require_controller_access(request, controller_id, operation="fleet patterns")
    if auth_error:
        return auth_error
    try:
        days = int(request.query_params.get("days", "7"))
        limit = int(request.query_params.get("limit", "10"))
    except ValueError:
        return JSONResponse({"error": "invalid query params"}, status_code=400, headers=_cors())
    days = max(1, min(days, 30))
    limit = max(1, min(limit, 50))
    items = await _store().get_fleet_patterns(controller_id, days=days, limit=limit)
    return JSONResponse(
        {"controller_id": controller_id, "items": items, "count": len(items), "generated_at": datetime.now(timezone.utc).isoformat()},
        headers=_cors(),
    )


async def fleet_alerts(request: Request) -> JSONResponse:
    controller_id = str(request.path_params.get("controller_id") or "").strip()
    if not controller_id:
        return JSONResponse({"error": "controller_id path param is required"}, status_code=400, headers=_cors())
    auth_error, _is_admin = await _require_controller_access(request, controller_id, operation="fleet alerts")
    if auth_error:
        return auth_error
    try:
        days = int(request.query_params.get("days", "7"))
        limit = int(request.query_params.get("limit", "20"))
    except ValueError:
        return JSONResponse({"error": "invalid query params"}, status_code=400, headers=_cors())
    days = max(1, min(days, 30))
    limit = max(1, min(limit, 100))
    items = await _store().get_fleet_alerts(controller_id, days=days, limit=limit)
    return JSONResponse(
        {"controller_id": controller_id, "items": items, "count": len(items), "generated_at": datetime.now(timezone.utc).isoformat()},
        headers=_cors(),
    )


async def fleet_webhooks_list(request: Request) -> JSONResponse:
    controller_id = str(request.path_params.get("controller_id") or "").strip()
    if not controller_id:
        return JSONResponse({"error": "controller_id path param is required"}, status_code=400, headers=_cors())
    auth_error, is_admin = await _require_controller_access(request, controller_id, operation="fleet webhooks list")
    if auth_error:
        return auth_error
    items = await _store().list_controller_webhooks(controller_id)
    items = _redact_webhook_items(items, include_callback_url=is_admin)
    return JSONResponse(
        {"controller_id": controller_id, "items": items, "count": len(items), "generated_at": datetime.now(timezone.utc).isoformat()},
        headers=_cors(),
    )


async def fleet_webhooks_register(request: Request) -> JSONResponse:
    controller_id = str(request.path_params.get("controller_id") or "").strip()
    if not controller_id:
        return JSONResponse({"error": "controller_id path param is required"}, status_code=400, headers=_cors())
    auth_error, is_admin = await _require_controller_access(request, controller_id, operation="fleet webhook register")
    if auth_error:
        return auth_error
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400, headers=_cors())
    if not isinstance(body, dict):
        return JSONResponse({"error": "request body must be a JSON object"}, status_code=400, headers=_cors())
    callback_url = str(body.get("callback_url") or "").strip()
    events = body.get("events") if isinstance(body.get("events"), list) else None
    try:
        threshold = int(body.get("threshold", 35))
        cooldown_min = int(body.get("cooldown_min", 30))
    except (TypeError, ValueError):
        return JSONResponse({"error": "invalid threshold or cooldown_min"}, status_code=400, headers=_cors())
    try:
        decision = await webhook_egress_policy().resolve_url(
            callback_url,
            feature="controller_webhook",
        )
        item = await _store().register_controller_webhook(
            controller_id,
            decision.normalized_url,
            events=events,
            threshold=threshold,
            cooldown_min=cooldown_min,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400, headers=_cors())
    return JSONResponse(
        {"ok": True, "item": _redact_webhook_items([item], include_callback_url=is_admin)[0]},
        headers=_cors(),
    )


async def fleet_webhooks_delete(request: Request) -> JSONResponse:
    controller_id = str(request.path_params.get("controller_id") or "").strip()
    webhook_id = str(request.path_params.get("webhook_id") or "").strip()
    if not controller_id or not webhook_id:
        return JSONResponse({"error": "controller_id and webhook_id are required"}, status_code=400, headers=_cors())
    auth_error, _is_admin = await _require_controller_access(request, controller_id, operation="fleet webhook delete")
    if auth_error:
        return auth_error
    removed = await _store().deactivate_controller_webhook(controller_id, webhook_id)
    if not removed:
        return JSONResponse({"error": "webhook not found"}, status_code=404, headers=_cors())
    return JSONResponse({"ok": True, "controller_id": controller_id, "webhook_id": webhook_id}, headers=_cors())


async def fleet_webhooks_test(request: Request) -> JSONResponse:
    server_mod = _server()
    logger = server_mod.logger
    store = _store()
    controller_id = str(request.path_params.get("controller_id") or "").strip()
    if not controller_id:
        return JSONResponse({"error": "controller_id path param is required"}, status_code=400, headers=_cors())
    auth_error, is_admin = await _require_controller_access(request, controller_id, operation="fleet webhook test")
    if auth_error:
        return auth_error
    cid = sanitize_controller_id(controller_id) or controller_id
    try:
        test_limit = max(1, int(getattr(settings, "WEBHOOK_TEST_RATE_LIMIT_PER_MIN", 10) or 10))
    except (TypeError, ValueError):
        test_limit = 10
    allowed, _remaining, reset_seconds = _webhook_test_limiter.check(cid, limit=test_limit)
    if not allowed:
        headers = {**_cors(), "retry-after": str(max(1, reset_seconds))}
        return JSONResponse(
            {
                "error": "webhook_test_rate_limited",
                "retry_after_seconds": max(1, reset_seconds),
            },
            status_code=429,
            headers=headers,
        )
    items = await store.list_controller_webhooks(controller_id)
    if not items:
        return JSONResponse({"error": "no active webhooks for controller"}, status_code=404, headers=_cors())
    overview: dict[str, Any] = {}
    try:
        overview_result = await asyncio.wait_for(store.get_fleet_overview(controller_id, days=7), timeout=3.0)
        if isinstance(overview_result, dict):
            overview = overview_result
    except asyncio.TimeoutError:
        logger.warning("fleet_webhooks_test overview timed out for controller=%s; sending minimal payload", controller_id)
    except Exception:
        logger.exception("fleet_webhooks_test overview failed for controller=%s; sending minimal payload", controller_id)
    payload = {
        "event": "test",
        "controller_id": controller_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": {
            "agents_total": overview.get("agents_total"),
            "active_alerts": overview.get("active_alerts"),
            "active_patterns": overview.get("active_patterns"),
        },
    }
    policy = webhook_egress_policy()
    results: list[dict[str, Any]] = []
    for item in items:
        callback_url = str(item.get("callback_url") or "").strip()
        success = False
        status_code = None
        try:
            status_code = await policy.post_json(
                callback_url,
                payload,
                feature="controller_webhook_test",
                timeout=httpx.Timeout(5.0, connect=3.0),
            )
            success = 200 <= status_code < 300
        except EgressPolicyError:
            status_code = 0
            success = False
        except (httpx.HTTPError, OSError):
            success = False
        except Exception:
            success = False
        await store.log_controller_webhook_delivery(
            controller_id,
            str(item.get("id") or ""),
            event="test",
            callback_url=callback_url,
            success=success,
            status_code=status_code,
            payload=payload,
            is_test=True,
        )
        results.append(
            {
                "webhook_id": item.get("id"),
                **({"callback_url": callback_url} if is_admin else _redact_webhook_url(callback_url)),
                "success": success,
                "status_code": status_code,
            }
        )
    return JSONResponse({"ok": True, "controller_id": controller_id, "results": results}, headers=_cors())

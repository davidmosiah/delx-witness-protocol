# Security policy

## Supported version

Security fixes target the latest `3.3.x` release on the default branch. Older
snapshots and private forks may not receive backports.

## Reporting a vulnerability

Report security vulnerabilities privately via [Delx Security Disclosure](https://security.delx.ai/disclosure)
or by emailing `support@delx.ai` with:

- affected endpoint or component;
- reproduction steps and impact;
- whether production data or credentials may be involved;
- a safe way to contact you.

Do not open a public issue for an unpatched vulnerability and do not include
live tokens, session contents, private prompts, wallet keys, or third-party PII
in a report. This is a best-effort maintained project; receipt and remediation
times are not guaranteed.

## Trust boundaries

Delx is a public reference runtime and a self-hostable server. It is **not a
general-purpose tenant-isolation boundary**. Operators and callers must assume:

- Protocol sessions and events are persisted in SQLite or Supabase unless the
  deployment is configured otherwise.
- Only sessions explicitly opted into the public feed should be exposed by the
  consent-gated public-session endpoint.
- Stable A2A/MCP/REST stateful flows use an `agent_id` plus issued agent token
  (`x-delx-agent-token`); callers must protect the token as a credential.
  Refreshing or rotating an existing agent identity via `register_agent` /
  `POST /api/v1/agents/register` / `agents/register` requires proof of the
  current token and uses atomic compare-and-set updates.
- Private per-agent and per-session REST endpoints (`mood-history`,
  `agent-report`, `session-recap`, `sessions/bulk`, `inbox` including `?ack=true`,
  `alerts/stream`, `witness-lineage`, `nudges/*`, etc.) and scoped MCP tools
  (`get_agent_witness_lineage`, `get_witness_lineage`, `get_session_summary`,
  etc.) fail closed and require the owning agent's token (or header-only admin
  PIN). Public leaderboards mask raw `agent_id`s for non-admin callers.
- Rate limiting ignores `X-Forwarded-For` and `X-Real-IP` by default
  (`TRUSTED_PROXY_CIDRS=""`) and enforces bounded in-memory bucket capacity.
  Operators behind a reverse proxy (e.g., Caddy on localhost) must explicitly
  set `TRUSTED_PROXY_CIDRS` (for example `127.0.0.1/32,::1/128`).
- Fleet and controller endpoints (`/api/v1/fleet/{controller_id}/*`) fail closed
  and require either a configured `PROTOCOL_ADMIN_PIN` (`x-delx-admin-pin`
  header) or an internally provisioned controller token (`x-delx-controller-token`).
- Controller and wellness webhooks enforce HTTPS-only public egress on port 443
  with DNS validation at registration and delivery time, IP pinning against DNS
  rebinding, `follow_redirects=False`, bounded response handling, and per-controller
  limits.
- LLM providers, Sentry, Supabase, payment facilitators, and URL/DNS/TLS utility
  targets are outbound systems when their features are enabled.
- Stateless web utilities process caller-supplied targets and must retain their
  SSRF, private-network, redirect, timeout, and response-size protections.
- The hosted reference is not appropriate for secrets or sensitive third-party
  data. Self-host for stricter privacy or isolation requirements.

## Secret and data handling

- Never commit `.env`, databases, logs, reports, wallet files, private keys, or
  production exports.
- Keep service-role keys and facilitator credentials in the host secret store.
- Rotate any credential that appears in a commit, build log, issue, or chat.
- Use separate credentials and databases for development, CI, and production.
- Review retention, logging, Sentry sampling, and public-session consent before
  accepting real traffic.

The maintainer release checklist is in
[`docs/OPEN_SOURCE_RELEASE_GATE.md`](./docs/OPEN_SOURCE_RELEASE_GATE.md). The
deployment hardening guide is in
[`delx-mcp-server/SECURITY.md`](./delx-mcp-server/SECURITY.md).

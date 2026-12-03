---
id: 020
title: MCP server — AI agents operate the whole stack
status: in-progress
where: obcell (dev box)
needs_human: yes      # a real session from the owner's MCP client (Claude Code / Desktop) on the tailnet
depends_on: [018]
---

## Goal

An AI agent (Claude Code, Claude Desktop, any MCP client) can check an Obcell's health and run its productions
and crew the way the operator does on the dashboards. It does this through one built-in MCP server and can
never transmit on its own.

## Context

Requested by the owner, 2026-12-03 ("a MCP server built in so it's easier to control the whole stack by Agents").
Design choices, made without a separate overview (the owner asked to build it):

- **Standard library only**, like the crew service, so nothing new to install or pin on 22.04–26.04.
  Transports:
  - **Streamable HTTP** without sessions or server-sent events: one JSON-RPC message per POST, a JSON reply.
  - **stdio** (`obcell mcp serve`, for SSH).
- **Front door:** Caddy serves `/mcp` on the portal names with a **bearer token** (`secrets/<host>/mcp_token`), not
  Authelia, because agents can't log in. The Origin check guards against browser pages on other sites. The server
  is not on the Cloudflare Tunnel.
- **No new privileges:** the tools call what already exists:
  - the `obcell` CLI, as the operator;
  - a new **JSON API in crew** (`/api/state`, `/api/<action>`, behind the same login as the dashboard; JSON
    bodies only, so a browser can't post cross-site);
  - cell control, the radio bridge and Prometheus.
- **Not offered** (CLAUDE.md rule 8):
  - putting the cell on air or enabling it at boot;
  - SIM subscribers;
  - reset, restore and upgrade;
  - arbitrary commands.

  `cell_off_air` is offered: stopping transmission is always safe to allow.
- **`mcp_read_only: true`** offers only the read tools.

## Steps

1. Crew: JSON state and the dashboard actions as an API (one `run_action` for the forms and the API).
2. `roles/mcp`: server, config (token), unit, Caddy route, `obcell mcp` and `obcell mcp serve`, `obcell logs crew|tunnel|mcp`.
3. Unit tests (protocol, auth, read-only, no on-air tool), verify.yml checks, docs.
4. End to end on obcell through Caddy and over stdio.
5. Owner: connect a real client and run a show through it.

## Done when

- An MCP client on the tailnet lists the tools and runs a quick production end to end.
- `verify.yml` passes and a second `site.yml` run reports `changed=0`.
- `tests/matrix.sh` passes on all three releases.

## Findings

- 2026-12-03 (obcell, branch `mcp-server`):
  - **Checks:** ansible-lint 0/0, 25 unit tests (also on Python 3.10), shellcheck clean.
  - **Deploy:** first run, then `changed=0`; verify.yml passed (incl. the MCP checks: health, 401 without the token,
    `tools/list` with it, crew API 403 without a login, `/mcp` and `/crew/api/state` 404 on the public site).
  - **End to end over HTTPS on the tailnet name** (Let's Encrypt certificate, so no CA needed), with the real token.
    The test production `zz-mcp-test` was deleted afterwards:

  | Call | Result |
  |---|---|
  | initialize, notifications/initialized, tools/list | 17 tools; 202 for the notification |
  | obcell_status, list_alerts, query_metrics, list_containers, cell_status, radio_feed, list_productions | ok, real data (cell off air, 14/14 probes, tunnel name in the state) |
  | get_logs talk-bridge / crew | ok / failed at first: the CLI's `logs` didn't know the crew unit; added crew, tunnel, mcp |
  | quick_production (guest, SRT camera, encoder, director; lines Talkback, Radio) | production + Intercom production, everyone with LAN and public links |
  | add_person (phone camera), renew_invite, remove_person | ok |
  | set_production_live false, end_production | inactive; deleted from Open Live and Intercom |
  | restart_service monitoring/homepage | ok |
  | stdio (`obcell mcp serve`): initialize, get_logs crew | ok; call log on stderr; crew log shows `mcp-agent api/...` |

  - **Found on the way: unread request bodies broke the next request.** The HTTP/1.1 server answered 401 without
    reading the body, and Caddy reuses upstream connections. The next request on that connection was then garbage
    ("Bad request syntax"), first seen in verify.yml. The server now reads the body first, and there's a unit test
    for it. Crew and cell control use HTTP/1.0 (one request per connection), so they're unaffected.
  - **Still open:** a real client session (step 5) and the LXD matrix.
- 2026-12-03, review of PR #4 (Copilot). All six points accepted and fixed:

  | Point | Fix | Checked |
  |---|---|---|
  | verify.yml ran the crew API probe with crew off (the condition looked for `crew_port` in an already-templated URL) | item flag `crew: true` | verify.yml passes |
  | `/api/state` handed out invites Open Live had revoked | it renews them first, like opening a personal page | stop, then `list_productions`: new guest link, and the invite exists in Open Live |
  | encoder WHIP settings without a guest session | `/api/state` prepares the slot while the production is live; `encoder_ready` and a note otherwise | `encoder_ready: true` once active |
  | CLI tools fail where sudo needs a password | the role checks `sudo -n true` as the operator; without it the 5 CLI tools are not offered | unit test; `cli_sudo: true` on obcell |
  | tool arguments not checked against the schema (`live` missing meant stop, `"false"` meant go live) | required, unknown, types and enums checked before dispatch, -32602 | unit tests; live server refuses both |
  | non-object `params` crashed stdio / dropped HTTP | -32602, and `safe_handle` turns any unexpected error into -32603 | unit tests; live server |

  28 unit tests (also 3.10), ansible-lint 0/0, deploy then `changed=0`, verify.yml passed.

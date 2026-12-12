"""Obcell MCP server: lets AI agents (Claude Code, Claude Desktop, any MCP client) see and run the Obcell stack.

Model Context Protocol over two transports, Python standard library only:
  HTTP   POST https://<obcell>/mcp (Caddy -> 127.0.0.1:<port>), "Authorization: Bearer <token>" (secrets/<host>/mcp_token).
         Streamable HTTP without sessions or server-sent events: each POST carries one JSON-RPC message and gets a
         JSON reply. On the LAN and tailnet names only, never on the Cloudflare Tunnel.
  stdio  `obcell mcp` on the box, e.g. `ssh obcell obcell mcp` as the client's command. No token: the SSH login is the key.

What agents can do is the same as the operator on the dashboards, minus anything that transmits or loses data
nobody can get back:
  read     status, alerts, metrics (PromQL), containers, logs, the cell's state, productions and crew with their links
  change   quick production, go live / stop, end a production, add / remove people, renew invites,
           radio feed on/off, restart a stack or service, take a backup, take the cell OFF air
  never    put the cell ON air or enable it at boot (licensed spectrum: a human does that), SIM subscribers,
           reset / restore / upgrade, arbitrary shell commands
With "read_only": true in the config only the read tools are offered.

Every call is logged to the journal (obcell-mcp) with the tool name and its arguments.
"""
import hmac
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG = os.environ.get("OBCELL_MCP_CONFIG", "/etc/obcell-mcp/config.json")
C = json.load(open(CONFIG))
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")   # newest first
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
MAX_TEXT = 60000   # characters of tool output handed back


class ToolError(Exception):
    pass


def log(text):
    """Call log: stderr (the journal under systemd; never stdout, which is the protocol in stdio mode)."""
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


# ---------------------------------------------------------------- helpers
def http(method, url, body=None, headers=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Accept": "application/json", **({"Content-Type": "application/json"} if data else {}), **(headers or {})}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, method=method, headers=h), timeout=timeout) as r:
            text = r.read().decode()
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace")
        try:
            msg = json.loads(text).get("error") or text
        except (ValueError, AttributeError):
            msg = text
        raise ToolError(f"{e.code}: {str(msg)[:500]}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ToolError(f"{url.split('?')[0]} not reachable: {e}") from None
    try:
        return json.loads(text) if text else None
    except ValueError:
        return text


def cli(*args, timeout=120):
    """The obcell command (the same one the operator types), without prompts or colours."""
    env = {**os.environ, "ASSUME_YES": "0", "NO_COLOR": "1", "TERM": "dumb"}
    try:
        r = subprocess.run([C["obcell_cli"], *args], capture_output=True, text=True, timeout=timeout,
                           env=env, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ToolError(f"obcell {' '.join(args)}: no answer after {timeout} s") from None
    out = ANSI.sub("", (r.stdout or "") + (("\n" + r.stderr) if r.stderr.strip() else "")).strip()
    if r.returncode != 0:
        raise ToolError(f"obcell {' '.join(args)} failed (exit {r.returncode}):\n{out[-4000:]}")
    return out


def operator_headers():
    """For the loopback services that only accept requests Caddy marked as logged in (cell control, radio, crew)."""
    return {"Remote-User": C.get("remote_user", "mcp-agent"), "Origin": C["origin"]}


def prom(path, params):
    d = http("GET", f"{C['prometheus']}{path}?{urllib.parse.urlencode(params)}", timeout=15)
    if not isinstance(d, dict) or d.get("status") != "success":
        raise ToolError(f"Prometheus: {d.get('error') if isinstance(d, dict) else d}")
    return d["data"]


def crew(method, path, body=None, timeout=60):
    if not C.get("crew"):
        raise ToolError("crew onboarding is not enabled on this Obcell (crew_enabled)")
    out = http(method, C["crew"] + path, body, operator_headers(), timeout=timeout)
    if isinstance(out, dict) and out.get("ok") is False:
        raise ToolError(out.get("error", "failed"))
    return out


def need_name(v, what):
    v = str(v or "")
    if not NAME_RE.match(v):
        raise ToolError(f"{what} must be a plain name (lowercase letters, digits, - _ .)")
    return v


# ---------------------------------------------------------------- tools
def t_status(_a):
    return cli("status", timeout=60)


def t_alerts(_a):
    alerts = [a for a in prom("/api/v1/alerts", {}).get("alerts", []) if a.get("state") == "firing"]
    return [{"alert": a["labels"].get("alertname"), "severity": a["labels"].get("severity"),
             "summary": a.get("annotations", {}).get("summary"), "since": a.get("activeAt"),
             "labels": {k: v for k, v in a["labels"].items() if k not in ("alertname", "severity")}} for a in alerts]


def t_query(a):
    q = str(a.get("query") or "").strip()
    if not q or len(q) > 2000:
        raise ToolError("query: a PromQL expression is required (at most 2000 characters)")
    d = prom("/api/v1/query", {"query": q})
    res = d.get("result")
    if isinstance(res, list) and len(res) > 200:
        return {"resultType": d["resultType"], "note": f"first 200 of {len(res)} series", "result": res[:200]}
    return d


def t_containers(a):
    stack = a.get("stack") or "all"
    if stack != "all" and stack not in C["stacks"]:
        raise ToolError(f"stack must be one of {', '.join(C['stacks'])} or all")
    return cli("ps", stack, timeout=60)


def t_logs(a):
    name = need_name(a.get("name"), "name")
    lines = max(10, min(int(a.get("lines") or 100), 500))
    return cli("logs", name, "-n", str(lines), timeout=60)


def t_cell(_a):
    return http("GET", C["control"] + "/status", headers=operator_headers(), timeout=10)


def t_offair(_a):
    return http("POST", C["control"] + "/stop", headers=operator_headers(), timeout=60)


def t_radio(a):
    if "on" in a:
        http("POST", C["radio"] + ("/on" if a["on"] else "/off"), headers=operator_headers(), timeout=10)
        time.sleep(1)
    return http("GET", C["radio"] + "/status", timeout=10)


def t_restart(a):
    stack = a.get("stack")
    if stack not in C["stacks"]:
        raise ToolError(f"stack must be one of {', '.join(C['stacks'])}")
    args = ["restart", stack] + ([need_name(a["service"], "service")] if a.get("service") else [])
    return cli(*args, timeout=300)


def t_backup(_a):
    return cli("backup", timeout=600)


def t_productions(_a):
    return crew("GET", "/api/state")


def t_quick(a):
    roster = a.get("people") or ""
    if isinstance(roster, list):
        roster = "\n".join(str(x) for x in roster)
    lines = a.get("intercom_lines")
    if isinstance(lines, list):
        lines = ", ".join(str(x) for x in lines)
    body = {"name": a.get("name", ""), "roster": roster, "lines": "Talkback, Production, Radio" if lines is None else lines,
            "golive": bool(a.get("go_live", True))}
    out = crew("POST", "/api/quick", body, timeout=300)
    state = crew("GET", "/api/state")
    prod = next((p for p in state["productions"] if p["id"] == out.get("production")), None)
    return {"notes": out.get("notes", []), "production": prod, "tunnel": state.get("tunnel")}


def t_live(a):
    crew("POST", "/api/live", {"production": a.get("production", ""), "on": bool(a.get("live"))}, timeout=180)
    state = crew("GET", "/api/state")
    return next(({"id": p["id"], "name": p["name"], "status": p["status"]} for p in state["productions"]
                 if p["id"] == a.get("production")), None)


def t_end(a):
    crew("POST", "/api/end", {"production": a.get("production", "")}, timeout=300)
    return "ended: everyone removed, production deleted"


def t_add(a):
    role, feed = a.get("role"), a.get("feed") or "srt"
    ingest = {"srt": "srt", "phone": "whip", "browser": "whip", "encoder": "whipenc"}.get(feed, feed)
    return crew("POST", "/api/add", {"production": a.get("production", ""), "name": a.get("name", ""), "role": role,
                                    "ingest": ingest, "position": a.get("position", ""), "tid": a.get("tracker_id", "")},
                timeout=120)["person"]


def t_remove(a):
    crew("POST", "/api/delete", {"id": int(a.get("person_id", 0))}, timeout=120)
    return "removed: their links stop working"


def t_renew(a):
    crew("POST", "/api/renew", {"id": int(a.get("person_id", 0))}, timeout=60)
    return "invite renewed for 7 days (an encoder's bearer token changed: see list_productions)"


def t_sender(a):
    crew("POST", "/api/sender_on", {"id": int(a.get("sender_id", 0)), "on": bool(a.get("on"))}, timeout=60)
    state = crew("GET", "/api/state")
    return next(({"production": p["name"], **x} for p in state["productions"] for x in p.get("senders", [])
                 if x["id"] == a.get("sender_id")), None)


S = {"type": "string"}
PROD = {"type": "string", "description": "Production id (the 'id' from list_productions)"}
PERSON = {"type": "integer", "description": "Person id (from list_productions)"}

# name -> (function, read_only, destructive, description, properties, required)
TOOLS = {
    "obcell_status": (t_status, True, False,
                      "One-screen overview of the Obcell: cell on/off air, phones, 5G core, containers per stack, service probes, "
                      "firing alerts, radio feed, Tailscale, OwnTracks, host load/memory/disk/temperature. Start here.", {}, []),
    "list_alerts": (t_alerts, True, False, "Prometheus alerts that are firing now, with summary and labels.", {}, []),
    "query_metrics": (t_query, True, False,
                      "Instant PromQL query against the Obcell's Prometheus (Open5GS, gNB, host, ntopng, SDR, probes). "
                      "Examples: up, probe_success == 0, sum(ran_ue{nf=\"amf\"}), node_load1.",
                      {"query": {**S, "description": "PromQL expression"}}, ["query"]),
    "list_containers": (t_containers, True, False, "Containers and their status, per Docker Compose stack.",
                        {"stack": {**S, "description": "openlive, intercom, monitoring, owntracks or all (default)"}}, []),
    "get_logs": (t_logs, True, False,
                 "Recent log lines of a service: gnb, control, tailscale, crew, tunnel, mcp, open5gs-amfd (any open5gs-*), or a container's "
                 "service name (caddy, authelia, open-live, strom, sfu, radio-bridge, talk-bridge, prometheus, grafana, homepage, ...).",
                 {"name": {**S, "description": "Service name"}, "lines": {"type": "integer", "description": "10-500, default 100"}},
                 ["name"]),
    "cell_status": (t_cell, True, False,
                    "The radio cell: gNB unit state, whether it is on air (NG link to the AMF), connected phones, SDR plugged in, "
                    "whether it starts at boot. Agents cannot put the cell on air; a human does that.", {}, []),
    "list_productions": (t_productions, True, False,
                         "Open Live productions with status (active = live), their Intercom production and everyone on them: "
                         "role, feed, personal page links (LAN/tailnet and public via the Cloudflare Tunnel), guest links, "
                         "SRT URLs, WHIP URLs and bearer tokens for encoders. These links are what you send to people. "
                         "Per person a check-in (page opened, feed arriving, on Intercom, on the map); per production the "
                         "program feed (SRT pull URLs) and its senders (YouTube, RTMP, SRT push) with their state.", {}, []),
    "quick_production": (t_quick, False, False,
                         "Start a production in one step: creates the Open Live production and an Intercom production with "
                         "lines, adds the people, and goes live. Returns the production with everyone's links.",
                         {"name": {**S, "description": "Production name (unique)"},
                          "people": {"type": "array", "items": S,
                                     "description": "One per person: 'Name, role[, tracker id]'. Roles: guest, camera (SRT), "
                                                    "camera phone (browser), encoder (OBS/Larix over WHIP), or a position such "
                                                    "as director, producer, audio (production staff)."},
                          "intercom_lines": {"type": "array", "items": S,
                                             "description": "Default: Talkback, Production, Radio. A line called Radio gets the radio feed."},
                          "go_live": {"type": "boolean", "description": "Default true"}}, ["name"]),
    "set_production_live": (t_live, False, False,
                            "Go live (activate: SRT listeners open, guests can join) or stop a production. Stopping drops "
                            "feeds and guests.", {"production": PROD, "live": {"type": "boolean"}}, ["production", "live"]),
    "end_production": (t_end, False, True,
                       "End a production: removes everyone (their links stop working), deletes it from Open Live, and deletes "
                       "its Intercom production if it was made by quick_production. Cannot be undone.",
                       {"production": PROD}, ["production"]),
    "add_person": (t_add, False, False, "Add one person to a production and return their links.",
                   {"production": PROD, "name": {**S, "description": "Full name"},
                    "role": {"type": "string", "enum": ["guest", "camera", "staff"]},
                    "feed": {"type": "string", "enum": ["srt", "phone", "encoder"],
                             "description": "camera only: srt (default), phone (browser) or encoder (OBS/Larix WHIP)"},
                    "position": {**S, "description": "staff only, e.g. Director"},
                    "tracker_id": {**S, "description": "2 letters for OwnTracks (default: initials)"}},
                   ["production", "name", "role"]),
    "remove_person": (t_remove, False, True, "Remove a person: revokes their invite and source; their links stop working.",
                      {"person_id": PERSON}, ["person_id"]),
    "renew_invite": (t_renew, False, False, "Renew a guest's or WHIP camera's invite for 7 days.", {"person_id": PERSON},
                     ["person_id"]),
    "set_sender": (t_sender, False, False,
                   "Start or stop one of a production's senders (from list_productions): a sender pushes the program out "
                   "to YouTube, an RTMP server or an SRT receiver, so starting one publishes the show there. Senders and "
                   "their stream keys are added on the Crew dashboard; this only switches them.",
                   {"sender_id": {"type": "integer", "description": "Sender id (from list_productions)"}, "on": {"type": "boolean"}},
                   ["sender_id", "on"]),
    "radio_feed": (t_radio, False, False,
                   "Radio into Intercom: whatever OpenWebRX is tuned to goes into every Intercom line called Radio. "
                   "Without 'on' it only reports the state.", {"on": {"type": "boolean"}}, []),
    "restart_service": (t_restart, False, False,
                        "Restart a Docker Compose stack, or one service in it (e.g. stack openlive, service strom). "
                        "Live productions on that stack are interrupted.",
                        {"stack": {**S, "description": "openlive, intercom, monitoring or owntracks"},
                         "service": {**S, "description": "Optional compose service name"}}, ["stack"]),
    "take_backup": (t_backup, False, False,
                    "obcell backup: SIM subscribers, productions, configs and the CA into ~/obcell-backups on the box "
                    "(keeps the newest few). The archive holds secrets; it stays on the box.", {}, []),
    "cell_off_air": (t_offair, False, True,
                     "Take the radio cell OFF air (stops the gNB). Connected phones drop. Putting it back on air is a "
                     "human's job (licensed spectrum).", {}, []),
}


# These run the obcell command, which uses sudo (docker, journalctl). Offered only when the operator's sudo works
# without a password (the role checks and sets "cli_sudo"); otherwise they could only fail.
CLI_TOOLS = {"obcell_status", "list_containers", "get_logs", "restart_service", "take_backup"}


def offered(name):
    t = TOOLS.get(name) if isinstance(name, str) else None
    return bool(t) and (t[1] or not C.get("read_only")) and (name not in CLI_TOOLS or C.get("cli_sudo", True))


class BadArgs(Exception):
    pass


TYPES = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict}


def check_args(name, args):
    """Enforce the advertised input schema before anything runs: required fields, no unknown ones, types, enums.
    (A missing or string "live" must not silently mean "stop" or "go live".)"""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise BadArgs("arguments must be an object")
    _f, _ro, _d, _desc, props, req = TOOLS[name]
    missing = [k for k in req if k not in args]
    if missing:
        raise BadArgs(f"missing required argument(s): {', '.join(missing)}")
    for k, v in args.items():
        spec = props.get(k)
        if spec is None:
            raise BadArgs(f"unknown argument {k!r} (allowed: {', '.join(props) or 'none'})")
        want = TYPES[spec["type"]]
        if not isinstance(v, want) or (want is int and isinstance(v, bool)):
            raise BadArgs(f"{k} must be a {spec['type']}")
        if "enum" in spec and v not in spec["enum"]:
            raise BadArgs(f"{k} must be one of {', '.join(spec['enum'])}")
        if want is list and not all(isinstance(x, str) for x in v):
            raise BadArgs(f"{k} must be a list of strings")
    return args


def tool_list():
    out = []
    for name, (_f, ro, destructive, desc, props, req) in TOOLS.items():
        if not offered(name):
            continue
        out.append({"name": name, "description": desc,
                    "inputSchema": {"type": "object", "properties": props, "required": req, "additionalProperties": False},
                    "annotations": {"readOnlyHint": ro, "destructiveHint": destructive, "openWorldHint": False}})
    return out


def call_tool(name, args, who):
    if not offered(name):
        raise KeyError(name)
    t = TOOLS[name]
    args = check_args(name, args)
    shown = args
    log(f"{who} {name} {json.dumps(shown)[:300]}")
    try:
        out = t[0](args)
        text = out if isinstance(out, str) else json.dumps(out, indent=1)
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT] + f"\n… ({len(text) - MAX_TEXT} more characters cut)"
        return {"content": [{"type": "text", "text": text}], "isError": False}
    except (ToolError, ValueError, TypeError) as e:
        log(f"  -> error: {str(e)[:300]}")
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}


# ---------------------------------------------------------------- JSON-RPC
INSTRUCTIONS = (f"This is {C.get('name', 'an Obcell')}: a private 5G/4G cell ({C.get('cell', 'radio cell')}) plus remote "
                "production (Open Live Studio, Open Intercom, crew onboarding) and monitoring. Start with obcell_status. "
                "To run a show: quick_production, then send each person their link from the result. The radio cell transmits "
                "in licensed spectrum: you can read its state and take it off air, never put it on air."
                + ("" if C.get("cli_sudo", True) else " Status, container, log, restart and backup tools are not offered: "
                   "the operator's sudo needs a password on this box."))


def handle(msg, who):
    """One JSON-RPC message in; the reply dict, or None for notifications and responses."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params")
    if method is None or mid is None:
        return None   # a notification (initialized, cancelled) or a response to us: nothing to answer

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code, text):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if params is None:
        params = {}
    if not isinstance(params, dict):
        return err(-32602, "params must be an object")
    if method == "initialize":
        want = params.get("protocolVersion")
        return ok({"protocolVersion": want if want in VERSIONS else VERSIONS[0],
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "obcell", "title": C.get("name", "Obcell"), "version": "1.0.0"},
                   "instructions": INSTRUCTIONS})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": tool_list()})
    if method == "tools/call":
        try:
            return ok(call_tool(params.get("name"), params.get("arguments"), who))
        except KeyError:
            return err(-32602, f"unknown tool {params.get('name')}")
        except BadArgs as e:
            return err(-32602, f"{params.get('name')}: {e}")
    if method in ("resources/list", "prompts/list"):
        return ok({method.split("/")[0]: []})
    return err(-32601, f"method not found: {method}")


def safe_handle(msg, who):
    """handle(), but an unexpected error becomes a JSON-RPC error instead of ending the session or the connection."""
    try:
        return handle(msg, who)
    except Exception as e:  # noqa: BLE001
        log(f"  -> internal error: {e!r}")
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32603, "message": "internal error"}}


# ---------------------------------------------------------------- transports
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, code, obj=None, extra=None):
        data = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code)
        if obj is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorised(self):
        given = (self.headers.get("Authorization") or "")
        return given.startswith("Bearer ") and hmac.compare_digest(given[7:].strip().encode(), C["token"].encode())

    def checks(self):
        if urllib.parse.urlsplit(self.path).path.rstrip("/") not in ("", "/mcp"):
            return self.reply(404, {"error": "not found"}) or False
        origin = self.headers.get("Origin")
        if origin and origin not in C["origins"]:   # DNS rebinding / browser pages on other sites
            return self.reply(403, {"error": "origin not allowed"}) or False
        if not self.authorised():
            return self.reply(401, {"error": "bearer token required"}, {"WWW-Authenticate": 'Bearer realm="obcell"'}) or False
        return True

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, {"ok": True})
        if self.checks():
            self.reply(405, {"error": "no server-sent event stream; POST JSON-RPC messages"}, {"Allow": "POST"})

    def do_DELETE(self):
        if self.checks():
            self.reply(405, {"error": "no sessions"}, {"Allow": "POST"})

    def do_POST(self):
        # Read the body before any answer: Caddy keeps the connection open, and an unread body would be taken for
        # the start of the next request.
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= 1_000_000:
            self.close_connection = True
            return self.reply(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "empty or too large"}},
                              {"Connection": "close"})
        raw = self.rfile.read(length)
        if not self.checks():
            return None
        try:
            msg = json.loads(raw.decode())
        except ValueError:
            return self.reply(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
        who = f"http {self.headers.get('X-Forwarded-For') or self.client_address[0]}"
        if isinstance(msg, list):   # batches (2025-03-26)
            out = [r for r in (safe_handle(m, who) for m in msg) if r]
            return self.reply(200, out) if out else self.reply(202)
        out = safe_handle(msg, who)
        return self.reply(200, out) if out else self.reply(202)

    def log_message(self, *args):
        pass


def stdio():
    who = f"stdio {os.environ.get('SSH_CLIENT', 'local').split(' ')[0]}"
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            out = safe_handle(msg, who)
        if out:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    if "--stdio" in sys.argv:
        stdio()
    else:
        ThreadingHTTPServer(("127.0.0.1", int(C["port"])), Handler).serve_forever()

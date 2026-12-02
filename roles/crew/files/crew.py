"""Crew onboarding for an Obcell: one place to add and remove the people who contribute signals to a production.

Runs on 127.0.0.1 (port from config.json) behind Caddy:
  /crew/            admin dashboard, behind the Authelia login (Caddy passes Remote-User)
  /crew/p/<token>   a person's own page, no login: the random token in the link is the key

Adding a person creates what their role needs, in the other Obcell services:
  guest            an Open Live WHIP source on a guest slot (with a return feed) + a guest invite link
  camera, srt      an Open Live SRT listener source on its own port, with its own passphrase
  camera, whip     like a guest: a browser/phone camera via the guest page
and on their page: the Intercom lines of the linked Intercom production (camera operators) and an
OwnTracks setup QR code with their name and tracker ID (everyone).
Deleting a person revokes the invite, removes the source from the production, deletes the source and
the page. Secrets (SRT passphrases, invite tokens) live only in the SQLite file (mode 600) and on the
person's page.
"""
import html
import json
import os
import re
import secrets
import sqlite3
import subprocess
import base64
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG = os.environ.get("CREW_CONFIG", "/etc/obcell-crew/config.json")
C = json.load(open(CONFIG))
DB_PATH = C["db"]
OL = C["openlive_api"]              # http://127.0.0.1:3000/api/v1
IC = C.get("intercom_api")          # http://127.0.0.1:8000/api/v1, or null without Intercom
LOCK = threading.Lock()             # serialises changes (port / mixer input allocation)
MAX_INPUTS = int(C.get("max_mixer_inputs", 16))
INVITE_TTL = 7 * 86400              # Open Live's maximum


# ---------------------------------------------------------------- storage
def db():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    old = os.umask(0o077)
    try:
        with db() as con:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS people (
              id INTEGER PRIMARY KEY, token TEXT UNIQUE NOT NULL, name TEXT NOT NULL, tid TEXT NOT NULL,
              role TEXT NOT NULL, ingest TEXT NOT NULL, production_id TEXT NOT NULL, mixer_input TEXT,
              source_id TEXT, srt_port INTEGER, srt_passphrase TEXT,
              invite_id TEXT, invite_token TEXT, invite_expires TEXT, created INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS links (production_id TEXT PRIMARY KEY, intercom_id TEXT);
            """)
    finally:
        os.umask(old)
    os.chmod(DB_PATH, 0o600)


# ---------------------------------------------------------------- other services
class ApiError(Exception):
    pass


def api(base, method, path, body=None, host=None, ok404=False):
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if host:
        headers["Host"] = host
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            text = r.read().decode()
            return json.loads(text) if text else None
    except urllib.error.HTTPError as e:
        if ok404 and e.code == 404:
            return None
        msg = e.read().decode(errors="replace")[:300]
        try:
            msg = json.loads(msg).get("error", msg)
        except (ValueError, AttributeError):
            pass
        raise ApiError(f"{method} {path}: {e.code} {msg}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise ApiError(f"{method} {path}: {e}") from None


def ol_productions():
    try:
        return sorted(api(OL, "GET", "/productions") or [], key=lambda p: p.get("name", ""))
    except ApiError:
        return None


def ol_production(pid):
    return api(OL, "GET", f"/productions/{urllib.parse.quote(pid)}", ok404=True)


def ic_productions():
    if not IC:
        return []
    try:
        return (api(IC, "GET", "/productionlist?limit=200") or {}).get("productions", [])
    except ApiError:
        return []


def ic_production(iid):
    if not IC:
        return None
    try:
        return api(IC, "GET", f"/production/{urllib.parse.quote(str(iid))}", ok404=True)
    except ApiError:
        return None


def free_mixer_input(prod):
    used = {s.get("mixerInput") for s in prod.get("sources", [])}
    with db() as con:
        used |= {r[0] for r in con.execute("SELECT mixer_input FROM people WHERE production_id=?", (prod["_id"],))}
    for n in range(MAX_INPUTS):
        if f"video_in_{n}" not in used:
            return f"video_in_{n}"
    raise ApiError(f"no free mixer input (all {MAX_INPUTS} in use)")


def free_srt_port():
    lo, hi = C["srt_ports"]
    with db() as con:
        used = {r[0] for r in con.execute("SELECT srt_port FROM people WHERE srt_port IS NOT NULL")}
    for src in api(OL, "GET", "/sources") or []:
        m = re.match(r"srt://:(\d+)", src.get("address", ""))
        if m:
            used.add(int(m.group(1)))
    for port in range(lo, hi + 1):
        if port not in used:
            return port
    raise ApiError(f"no free SRT port in {lo}-{hi}")


def make_invite(pid, mixer_input, label):
    inv = api(OL, "POST", f"/productions/{urllib.parse.quote(pid)}/guests/invites",
              {"mixerInput": mixer_input, "label": label[:100], "expiresInS": INVITE_TTL}, host=C["openlive_host"])
    return inv["id"], inv["token"], inv["expiresAt"]


def initials(name):
    parts = [p for p in re.split(r"[\s._-]+", name) if p]
    tid = "".join(p[0] for p in parts[:2]) if len(parts) > 1 else name[:2]
    return (re.sub(r"[^A-Za-z0-9]", "", tid) or "XX").upper()[:2]


def add_person(name, role, ingest, pid, tid=""):
    name = " ".join(name.split())[:80]
    if not name:
        raise ApiError("name is required")
    if role not in ("guest", "camera"):
        raise ApiError("role must be guest or camera")
    ingest = "whip" if role == "guest" else ingest
    if ingest not in ("srt", "whip"):
        raise ApiError("ingest must be srt or whip")
    tid = re.sub(r"[^A-Za-z0-9]", "", tid).upper()[:2] or initials(name)
    with LOCK:
        prod = ol_production(pid)
        if not prod:
            raise ApiError("production not found")
        mixer_input = free_mixer_input(prod)
        created = []  # rollback list
        try:
            srt_port = passphrase = invite = None
            label = ("Guest" if role == "guest" else "Camera") + f": {name}"
            if ingest == "srt":
                srt_port = free_srt_port()
                passphrase = secrets.token_hex(16)  # 32 chars: within SRT's 10-79
                src = api(OL, "POST", "/sources", {"name": label, "streamType": "srt", "liveCamera": True,
                                                   "address": f"srt://:{srt_port}?mode=listener&passphrase={passphrase}"})
            else:
                src = api(OL, "POST", "/sources", {"name": label, "streamType": "whip", "address": ""})
            created.append(("source", src["id"]))
            assignment = {"sourceId": src["id"], "mixerInput": mixer_input}
            if ingest == "whip":
                assignment["returnFeed"] = {"synced": "program-minus"}  # makes it a guest slot that invites can target
            api(OL, "POST", f"/productions/{urllib.parse.quote(pid)}/sources", assignment)
            created.append(("assignment", mixer_input))
            if ingest == "whip":
                invite = make_invite(pid, mixer_input, name)
        except ApiError:
            for kind, ref in reversed(created):
                try:
                    if kind == "assignment":
                        api(OL, "DELETE", f"/productions/{urllib.parse.quote(pid)}/sources/{ref}", ok404=True)
                    else:
                        api(OL, "DELETE", f"/sources/{ref}", ok404=True)
                except ApiError:
                    pass
            raise
        token = secrets.token_urlsafe(24)
        with db() as con:
            con.execute("""INSERT INTO people (token,name,tid,role,ingest,production_id,mixer_input,source_id,srt_port,
                           srt_passphrase,invite_id,invite_token,invite_expires,created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (token, name, tid, role, ingest, pid, mixer_input, src["id"], srt_port, passphrase,
                         invite[0] if invite else None, invite[1] if invite else None, invite[2] if invite else None,
                         int(time.time())))
    return token


def delete_person(pid_row):
    errors = []
    with LOCK:
        with db() as con:
            p = con.execute("SELECT * FROM people WHERE id=?", (pid_row,)).fetchone()
        if not p:
            return []
        prod = urllib.parse.quote(p["production_id"])
        steps = []
        if p["invite_id"]:
            steps.append(("DELETE", f"/productions/{prod}/guests/invites/{p['invite_id']}"))
        if p["mixer_input"]:
            steps.append(("DELETE", f"/productions/{prod}/sources/{p['mixer_input']}"))
        if p["source_id"]:
            steps.append(("DELETE", f"/sources/{p['source_id']}"))
        for method, path in steps:
            try:
                api(OL, method, path, ok404=True)
            except ApiError as e:
                errors.append(str(e))
        if not errors:
            with db() as con:
                con.execute("DELETE FROM people WHERE id=?", (pid_row,))
    return errors


def renew_invite(pid_row):
    with LOCK:
        with db() as con:
            p = con.execute("SELECT * FROM people WHERE id=?", (pid_row,)).fetchone()
        if not p or p["ingest"] != "whip":
            raise ApiError("no invite to renew")
        if p["invite_id"]:
            api(OL, "DELETE", f"/productions/{urllib.parse.quote(p['production_id'])}/guests/invites/{p['invite_id']}", ok404=True)
        iid, tok, exp = make_invite(p["production_id"], p["mixer_input"], p["name"])
        with db() as con:
            con.execute("UPDATE people SET invite_id=?, invite_token=?, invite_expires=? WHERE id=?", (iid, tok, exp, pid_row))


def intercom_for(pid, prod=None):
    """The Intercom production linked to an Open Live production: chosen on the dashboard, else the one with the same name."""
    with db() as con:
        row = con.execute("SELECT intercom_id FROM links WHERE production_id=?", (pid,)).fetchone()
    if row and row[0]:
        return row[0]
    name = (prod or ol_production(pid) or {}).get("name")
    for ip in ic_productions():
        if ip.get("name") == name:
            return ip.get("productionId")
    return None


# ---------------------------------------------------------------- rendering helpers
E_ = html.escape



def host_of(handler):
    """The host name the browser used (no port), so links stay on the same name (LAN, IP or tailnet)."""
    h = (handler.headers.get("X-Forwarded-Host") or handler.headers.get("Host") or C["default_host"]).split(",")[0].strip()
    h = re.sub(r":\d+$", "", h)
    return h if h in C["hosts"] else C["default_host"]


def qr_svg(data):
    try:
        r = subprocess.run(["qrencode", "-t", "SVG", "-m", "1", "-o", "-", data], capture_output=True, timeout=5)
        svg = r.stdout.decode()
        return svg[svg.find("<svg"):] if "<svg" in svg else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def owntracks_uri(p):
    cfg = {"_type": "configuration", "mode": 3, "url": C["owntracks_url"], "auth": False,
           "username": re.sub(r"[^a-z0-9]+", "-", p["name"].lower()).strip("-") or "crew",
           "deviceId": "phone", "tid": p["tid"]}
    raw = base64.b64encode(json.dumps(cfg, separators=(",", ":")).encode()).decode()
    return "owntracks:///config?inline=" + urllib.parse.quote(raw, safe="")


def guest_url(host, p):
    return f"https://{host}:{C['openlive_port']}/guest/{p['invite_id']}#{p['invite_token']}" if p["invite_id"] else None


def srt_urls(p):
    if not p["srt_port"]:
        return []
    return [(h, f"srt://{h}:{p['srt_port']}?passphrase={p['srt_passphrase']}&latency=200000")
            for h in C["srt_hosts"]]


CSS = """
:root{--bg:#0f1215;--panel:#171b20;--fg:#e8ebee;--muted:#98a2ad;--line:#2a3038;--accent:#6fb3d2;--ok:#4cc47e;--warn:#e3a23b;--bad:#f06a5f;color-scheme:dark}
@media (prefers-color-scheme: light){:root{--bg:#f5f6f8;--panel:#fff;--fg:#16191d;--muted:#5f6872;--line:#e0e3e8;--accent:#2f6f8f;--ok:#1f8a4c;--warn:#b26a00;--bad:#c8352b;color-scheme:light}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;padding:16px}
main{max-width:900px;margin:0 auto;display:grid;gap:18px}main.narrow{max-width:560px}
h1{font-size:1.45rem;margin:0}h2{font-size:.78rem;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:0 0 8px;font-weight:600}
a{color:var(--accent)}.muted{color:var(--muted)}.small{font-size:.82rem}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px;min-width:0}
.mono{font-family:ui-monospace,"SF Mono",Menlo,Consolas,monospace;font-size:.82rem;overflow-wrap:anywhere}
table{width:100%;border-collapse:collapse;font-size:.88rem}td,th{text-align:left;padding:6px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--muted);font-size:.72rem;text-transform:uppercase;letter-spacing:.04em;font-weight:600}
.pill{display:inline-block;font-size:.72rem;padding:1px 8px;border-radius:99px;border:1px solid var(--line);color:var(--muted)}
.pill.ok{color:var(--ok);border-color:var(--ok)}.pill.warn{color:var(--warn);border-color:var(--warn)}.pill.bad{color:var(--bad);border-color:var(--bad)}
form.inline{display:inline}button,.btn{font:600 .85rem system-ui,sans-serif;border-radius:8px;border:1px solid var(--line);background:var(--panel);color:var(--fg);padding:6px 12px;cursor:pointer;text-decoration:none;display:inline-block}
button.primary,.btn.primary{background:var(--accent);border-color:var(--accent);color:#06131a}button.danger{color:var(--bad);border-color:var(--bad)}
.add{display:flex;flex-wrap:wrap;gap:8px;align-items:end;margin-top:10px}.add label{display:grid;gap:3px;font-size:.75rem;color:var(--muted)}
input,select{font:inherit;padding:6px 8px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--fg);min-width:0}
.err{border:1px solid var(--bad);color:var(--bad);border-radius:10px;padding:10px 12px}
.qr{background:#fff;padding:8px;border-radius:10px;width:min(100%,15rem)}.qr svg{display:block;width:100%;height:auto}
.qr.sm{width:min(100%,9rem)}.grid2{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(220px,1fr))}
.big{font-size:1.15rem;font-weight:650}.step{display:grid;gap:8px}
@media (max-width:560px){.hide-sm{display:none}}
"""


def page(title, body, narrow=False):
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="referrer" content="no-referrer"><title>{E_(title)}</title><style>{CSS}</style></head>'
            f'<body><main class="{"narrow" if narrow else ""}">{body}</main></body></html>')


def status_pill(status):
    cls = {"active": "ok", "activating": "warn", "inactive": "", "ended": ""}.get(status, "warn")
    return f'<span class="pill {cls}">{E_(status or "?")}</span>'


def expires_txt(iso):
    if not iso:
        return ""
    try:
        t = time.mktime(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
    except ValueError:
        return iso
    left = t - time.time()
    if left <= 0:
        return '<span class="pill bad">invite expired</span>'
    return f'<span class="pill {"warn" if left < 86400 else ""}">invite {int(left // 86400)} d {int(left % 86400 // 3600)} h left</span>'


def admin_page(handler, error=""):
    host = host_of(handler)
    prods = ol_productions()
    with db() as con:
        people = con.execute("SELECT * FROM people ORDER BY production_id, role DESC, name").fetchall()
        links = {r[0]: r[1] for r in con.execute("SELECT production_id, intercom_id FROM links")}
    icps = ic_productions()
    out = [f'<header><div class="small"><a href="/">← Portal</a></div><h1>Crew</h1>'
           f'<p class="muted" style="margin:4px 0 0">Add the people who contribute signals to a production. Each gets a personal page '
           f'with their links: send them the link or let them scan its QR code.</p></header>']
    if error:
        out.append(f'<div class="err">{E_(error)}</div>')
    if prods is None:
        out.append('<div class="err">Open Live is not reachable (127.0.0.1:3000).</div>')
        prods = []
    if not prods:
        out.append(f'<div class="panel">No productions yet. Create one in <a href="https://{E_(host)}:{C["openlive_port"]}/">Open Live Studio</a>, then come back here.</div>')
    known = {p["_id"] for p in prods}
    for prod in prods:
        pid = prod["_id"]
        crew = [p for p in people if p["production_id"] == pid]
        ic_id = links.get(pid) or intercom_for(pid, prod)
        opts = "".join(f'<option value="{E_(str(i.get("productionId")))}"{" selected" if str(i.get("productionId")) == str(ic_id) else ""}>'
                       f'{E_(i.get("name", "?"))}</option>' for i in icps)
        rows = []
        for p in crew:
            kind = "Guest" if p["role"] == "guest" else f'Camera · {p["ingest"].upper()}' + (f' :{p["srt_port"]}' if p["srt_port"] else "")
            link = f'https://{host}/crew/p/{p["token"]}'
            rows.append(
                f'<tr><td><b>{E_(p["name"])}</b> <span class="muted small">({E_(p["tid"])})</span></td><td>{E_(kind)}</td>'
                f'<td class="mono hide-sm">{E_(p["mixer_input"] or "")}</td>'
                f'<td>{expires_txt(p["invite_expires"]) if p["invite_id"] else ""}</td>'
                f'<td style="white-space:nowrap"><a class="btn" href="person/{p["id"]}">Page &amp; QR</a> '
                f'<a class="btn hide-sm" href="{E_(link)}" target="_blank" rel="noopener">Open</a> '
                f'<form class="inline" method="post" action="delete" onsubmit="return confirm(\'Remove {E_(p["name"])}? Their links stop working.\')">'
                f'<input type="hidden" name="id" value="{p["id"]}"><button class="danger">Remove</button></form></td></tr>')
        table = (f'<table><tr><th>Name</th><th>Role</th><th class="hide-sm">Input</th><th></th><th></th></tr>{"".join(rows)}</table>'
                 if rows else '<p class="muted small" style="margin:0">Nobody added yet.</p>')
        ic_form = "" if not IC else (
            f'<form class="inline" method="post" action="link" style="margin-left:auto"><input type="hidden" name="production" value="{E_(pid)}">'
            f'<label class="small muted">Intercom <select name="intercom" onchange="this.form.submit()"><option value="">— none —</option>{opts}</select></label></form>')
        out.append(f'''<section class="panel"><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:8px">
<span class="big">{E_(prod.get("name", pid))}</span>{status_pill(prod.get("status"))}
{ic_form}</div>
{table}
<form class="add" method="post" action="add"><input type="hidden" name="production" value="{E_(pid)}">
<label>Name<input name="name" required maxlength="80" placeholder="Kari Nordmann"></label>
<label>Role<select name="role" onchange="this.form.ingest.disabled=this.value==='guest'"><option value="guest">Guest</option><option value="camera">Camera operator</option></select></label>
<label>Feed<select name="ingest" disabled><option value="srt">SRT (encoder)</option><option value="whip">Browser / phone</option></select></label>
<label>Tracker ID<input name="tid" maxlength="2" size="3" placeholder="auto"></label>
<button class="primary">Add</button></form></section>''')
    orphans = [p for p in people if p["production_id"] not in known]
    if orphans and prods is not None:
        out.append('<section class="panel"><h2>People whose production is gone</h2><table>' + "".join(
            f'<tr><td>{E_(p["name"])}</td><td><form class="inline" method="post" action="delete"><input type="hidden" name="id" value="{p["id"]}">'
            f'<button class="danger">Remove</button></form></td></tr>' for p in orphans) + '</table></section>')
    out.append('<p class="muted small">SRT feeds listen only while the production is active. Personal pages and invites work on the '
               'Obcell\'s LAN and tailnet; phones need the Obcell root CA (see the runbook) to open them without a warning.</p>')
    return page("Crew", "".join(out))


def person_sections(host, p, prod, admin=False):
    s = []
    pstatus = (prod or {}).get("status")
    live_note = "" if pstatus == "active" else '<p class="small muted" style="margin:0">The production is not live yet; this starts working when it is.</p>'
    if p["ingest"] == "whip":
        gu = guest_url(host, p)
        what = "Join the production" if p["role"] == "guest" else "Send your camera from this phone or browser"
        s.append(f'<section class="panel step"><h2>{"Join as guest" if p["role"] == "guest" else "Your camera feed"}</h2>'
                 f'<p style="margin:0">{what}. Allow camera and microphone when asked.</p>'
                 f'<div><a class="btn primary" href="{E_(gu)}" rel="noopener">Open the {"guest" if p["role"] == "guest" else "camera"} page</a></div>'
                 f'<div class="small">{expires_txt(p["invite_expires"])}</div>{live_note}</section>' if gu else
                 '<section class="panel"><p>The invite is missing; ask the producer to renew it.</p></section>')
    if p["srt_port"]:
        lines = "".join(f'<div style="margin:6px 0"><div class="small muted">{E_(h)}</div><div class="mono">{E_(u)}</div></div>' for h, u in srt_urls(p))
        s.append(f'''<section class="panel step"><h2>Your camera feed · SRT</h2>
<p style="margin:0">Send to this address from your encoder (OBS, Larix, hardware encoder) in <b>caller</b> mode:</p>
<table><tr><th>Host</th><td class="mono">{E_(C["srt_hosts"][0])}</td></tr><tr><th>Port</th><td class="mono">{p["srt_port"]}</td></tr>
<tr><th>Passphrase</th><td class="mono">{E_(p["srt_passphrase"])}</td></tr><tr><th>Encryption</th><td>AES-128 (key length 16)</td></tr>
<tr><th>Latency</th><td>200 ms (raise on bad links)</td></tr><tr><th>Video</th><td>H.264, AAC audio, MPEG-TS</td></tr></table>
<details><summary class="small">Full URLs (LAN and tailnet)</summary>{lines}</details>{live_note}</section>''')
    if p["role"] == "camera" and IC:
        ic_id = intercom_for(p["production_id"], prod)
        icp = ic_production(ic_id) if ic_id else None
        if icp and icp.get("lines"):
            btns = "".join(f'<a class="btn" href="https://{E_(host)}:{C["intercom_port"]}/calls?lines={E_(str(icp["productionId"]))}:{E_(str(l.get("id")))}" '
                           f'rel="noopener">{E_(l.get("name", "line"))}</a> ' for l in icp["lines"])
            s.append(f'<section class="panel step"><h2>Intercom · {E_(icp.get("name", ""))}</h2>'
                     f'<p style="margin:0">Tap a line to talk to the team. Enter <b>{E_(p["name"])}</b> as your name the first time.</p><div>{btns}</div></section>')
        else:
            s.append('<section class="panel"><h2>Intercom</h2><p class="muted" style="margin:0">No Intercom production is linked yet.</p></section>')
    if not C.get("owntracks_url"):
        return "".join(s)
    ot = owntracks_uri(p)
    s.append(f'''<section class="panel step"><h2>Location · OwnTracks</h2>
<p style="margin:0">Install <b>OwnTracks</b> (App Store / Google Play), then {"tap the button on this phone" if not admin else "scan this code with the phone's camera"}.
It sets you up as <b>{E_(p["name"])}</b> ({E_(p["tid"])}) on the production map.</p>
<div class="grid2"><div><a class="btn primary" href="{E_(ot)}">Set up OwnTracks</a></div><div class="qr sm" role="img" aria-label="OwnTracks setup QR code">{qr_svg(ot)}</div></div></section>''')
    return "".join(s)


def personal_page(handler, token):
    with db() as con:
        p = con.execute("SELECT * FROM people WHERE token=?", (token,)).fetchone()
    if not p:
        return 404, page("Not found", '<div class="panel"><h1>Link not valid</h1><p class="muted">This link was removed or mistyped. Ask the producer for a new one.</p></div>', True)
    host = host_of(handler)
    prod = ol_production(p["production_id"])
    head = (f'<header><div class="small muted">{E_((prod or {}).get("name", "Production"))} {status_pill((prod or {}).get("status"))}</div>'
            f'<h1>Hi {E_(p["name"])}</h1><p class="muted" style="margin:4px 0 0">You are '
            f'{"a guest" if p["role"] == "guest" else "a camera operator"} on this production. Keep this page: everything you need is here.</p></header>')
    return 200, page(f'{p["name"]} · crew', head + person_sections(host, p, prod), True)


def admin_person(handler, pid_row, error=""):
    with db() as con:
        p = con.execute("SELECT * FROM people WHERE id=?", (pid_row,)).fetchone()
    if not p:
        return 404, page("Not found", '<div class="panel">Not found. <a href="../">Back</a></div>')
    host = host_of(handler)
    prod = ol_production(p["production_id"])
    link = f"https://{host}/crew/p/{p['token']}"
    renew = (f'<form class="inline" method="post" action="../renew"><input type="hidden" name="id" value="{p["id"]}">'
             f'<button>Renew invite (7 days)</button></form>') if p["ingest"] == "whip" else ""
    body = (f'<header><div class="small"><a href="../">← Crew</a></div><h1>{E_(p["name"])}</h1>'
            f'<p class="muted" style="margin:4px 0 0">{"Guest" if p["role"] == "guest" else "Camera operator"} on '
            f'{E_((prod or {}).get("name", "?"))} · {E_(p["mixer_input"] or "")}</p></header>'
            + (f'<div class="err">{E_(error)}</div>' if error else "")
            + f'<section class="panel step"><h2>Personal page</h2><p style="margin:0">Send this link, or let them scan the code:</p>'
              f'<div class="mono">{E_(link)}</div><div class="qr" role="img" aria-label="QR code for the personal page">{qr_svg(link)}</div>'
              f'<div>{renew}</div></section>'
            + person_sections(host, p, prod, admin=True))
    return 200, page(f'{p["name"]} · crew', body)


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "obcell-crew"

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
                         "form-action 'self'; frame-ancestors 'self'; script-src 'unsafe-inline'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def user(self):
        return self.headers.get("Remote-User")

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            return self.send(200, "ok", "text/plain")
        m = re.fullmatch(r"/p/([A-Za-z0-9_-]{20,64})/?", path)
        if m:
            code, body = personal_page(self, m.group(1))
            return self.send(code, body)
        if not self.user():   # everything else is the dashboard: only via Caddy + Authelia
            return self.send(403, page("Login required", '<div class="panel">Login required.</div>'))
        if path in ("/", ""):
            err = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("error", [""])[0]
            return self.send(200, admin_page(self, err))
        m = re.fullmatch(r"/person/(\d+)/?", path)
        if m:
            err = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("error", [""])[0]
            code, body = admin_person(self, int(m.group(1)), err)
            return self.send(code, body)
        self.send(404, page("Not found", '<div class="panel">Not found.</div>'))

    def do_POST(self):
        if not self.user():
            return self.send(403, "login required", "text/plain")
        if self.headers.get("Origin") not in C["origins"]:   # cross-site request protection
            return self.send(403, "bad origin", "text/plain")
        length = min(int(self.headers.get("Content-Length") or 0), 16384)
        form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(length).decode(errors="replace")).items()}
        action = urllib.parse.urlsplit(self.path).path.strip("/")
        back, error = "./", ""
        try:
            if action == "add":
                add_person(form.get("name", ""), form.get("role", ""), form.get("ingest", "srt"), form.get("production", ""), form.get("tid", ""))
            elif action == "delete":
                errs = delete_person(int(form.get("id", "0")))
                error = "; ".join(errs)
            elif action == "renew":
                renew_invite(int(form.get("id", "0")))
                back = f"person/{int(form.get('id', '0'))}"
            elif action == "link":
                with db() as con:
                    con.execute("INSERT INTO links (production_id, intercom_id) VALUES (?, ?) ON CONFLICT(production_id) "
                                "DO UPDATE SET intercom_id=excluded.intercom_id", (form.get("production", ""), form.get("intercom") or None))
            else:
                return self.send(404, "not found", "text/plain")
        except (ApiError, ValueError) as e:
            error = str(e)
        print(f"{time.strftime('%F %T')} {self.user()} {action} {form.get('name') or form.get('id') or form.get('production', '')}"
              f"{' ERROR ' + error if error else ''}", flush=True)
        loc = back + (("&" if "?" in back else "?") + urllib.parse.urlencode({"error": error}) if error else "")
        self.send(303, "", "text/plain", {"Location": loc})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    init_db()
    ThreadingHTTPServer(("127.0.0.1", int(C["port"])), Handler).serve_forever()

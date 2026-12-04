"""Crew onboarding for an Obcell: one place to start a production and add and remove the people working on it.

Runs on 127.0.0.1 (port from config.json) behind Caddy:
  /crew/            admin dashboard, behind the Authelia login (Caddy passes Remote-User)
  /crew/p/<token>   a person's own page, no login: the random token in the link is the key
  /crew/api/...     the same as JSON, for the Obcell MCP server and scripts (Remote-User required, JSON bodies only):
                    GET api/state; POST api/quick, api/add, api/live, api/end, api/delete, api/renew, api/link

Adding a person creates what their role needs, in the other Obcell services:
  guest            an Open Live WHIP source on a guest slot (with a return feed) + a guest invite link
  camera, srt      an Open Live SRT listener source on its own port, with its own passphrase
  camera, whip     like a guest: a browser/phone camera via the guest page
  camera, whipenc  a guest slot that an encoder (OBS, Larix) pushes to over WHIP, with the invite token as Bearer token
  staff            nothing in Open Live: production personnel (director, producer, audio, ...)
and on their page: the Intercom lines of the linked Intercom production (camera operators and staff) and an
OwnTracks setup QR code with their name and tracker ID (everyone).

Quick production (dashboard, top): one form creates the Open Live production and an Intercom production
with its lines, links them, adds a pasted roster and goes live, so a show needs no Studio panel to set up.
"End" removes everyone and deletes the production (and the Intercom production, if it was made here).

Cloudflare Tunnel (optional): personal pages also answer on the tunnel's public name (Caddy's public site), and
pages opened there use public links throughout. Talkback on those pages goes through the talk bridge, because
the Intercom SFU can't be reached from outside: /p/<token>/talk/config, POST /p/<token>/talk, DELETE
/p/<token>/talk/<id>.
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
IC_KEY = C.get("intercom_key")      # the manager's API_KEY: needed to create and delete Intercom productions
IC_WHIP_KEY = C.get("intercom_whip_key")  # its WHIP_AUTH_KEY: ends WHIP/WHEP participants (radio, talk bridge) on End
TUNNEL = C.get("tunnel")            # {"mode": "quick"|"named", "hostname": ..., "metrics": ...}, or null
TALK = C.get("talk_bridge")         # http://127.0.0.1:9106, or null
TURN = C.get("turn")                # {"key_id", "api_token", "ttl"} for Cloudflare TURN, or null (STUN only)
STUN = [{"urls": ["stun:stun.cloudflare.com:3478"]}]
WHIP_INGESTS = ("whip", "whipenc")  # both are Open Live guest slots with an invite
TALK_LOCK = threading.Lock()        # guards the talks table: a session is registered only while its person exists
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
            CREATE TABLE IF NOT EXISTS talks (sid TEXT PRIMARY KEY, token TEXT NOT NULL);
            """)
            # added with quick productions: staff positions, and which Intercom productions we made ourselves
            if "position" not in {r[1] for r in con.execute("PRAGMA table_info(people)")}:
                con.execute("ALTER TABLE people ADD COLUMN position TEXT")
            if "owned" not in {r[1] for r in con.execute("PRAGMA table_info(links)")}:
                con.execute("ALTER TABLE links ADD COLUMN owned INTEGER NOT NULL DEFAULT 0")
    finally:
        os.umask(old)
    os.chmod(DB_PATH, 0o600)


# ---------------------------------------------------------------- other services
class ApiError(Exception):
    pass


def api(base, method, path, body=None, host=None, ok404=False, headers=None, timeout=15):
    headers = {"Accept": "application/json", **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if host:
        headers["Host"] = host
    if base == IC and IC_KEY:
        headers.setdefault("Authorization", f"Bearer {IC_KEY}")
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode()
            try:
                return json.loads(text) if text else None
            except ValueError:   # some calls (Intercom deletes) answer with plain text
                return text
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


def add_person(name, role, ingest, pid, tid="", position=""):
    name = " ".join(name.split())[:80]
    if not name:
        raise ApiError("name is required")
    if role not in ("guest", "camera", "staff"):
        raise ApiError("role must be guest, camera or staff")
    ingest = {"guest": "whip", "staff": "none"}.get(role, ingest)
    if ingest not in ("srt", "whip", "whipenc", "none"):
        raise ApiError("ingest must be srt, whip or whipenc")
    position = " ".join(position.split())[:40] if role == "staff" else ""
    tid = re.sub(r"[^A-Za-z0-9]", "", tid).upper()[:2] or initials(name)
    with LOCK:
        prod = ol_production(pid)
        if not prod:
            raise ApiError("production not found")
        if role == "staff":   # production personnel: no Open Live source, only their page
            token = secrets.token_urlsafe(24)
            with db() as con:
                con.execute("INSERT INTO people (token,name,tid,role,ingest,production_id,position,created) VALUES (?,?,?,?,?,?,?,?)",
                            (token, name, tid, role, ingest, pid, position or None, int(time.time())))
            return token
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
            if ingest in WHIP_INGESTS:
                assignment["returnFeed"] = {"synced": "program-minus"}  # makes it a guest slot that invites can target
            api(OL, "POST", f"/productions/{urllib.parse.quote(pid)}/sources", assignment)
            created.append(("assignment", mixer_input))
            if ingest in WHIP_INGESTS:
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
    if not errors:
        revoke_talks(p["token"])   # after the row is gone, so a talk session being set up now can't slip through
    return errors


def renew_invite(pid_row):
    with LOCK:
        with db() as con:
            p = con.execute("SELECT * FROM people WHERE id=?", (pid_row,)).fetchone()
        if not p or p["ingest"] not in WHIP_INGESTS:
            raise ApiError("no invite to renew")
        if p["invite_id"]:
            api(OL, "DELETE", f"/productions/{urllib.parse.quote(p['production_id'])}/guests/invites/{p['invite_id']}", ok404=True)
        iid, tok, exp = make_invite(p["production_id"], p["mixer_input"], p["name"])
        with db() as con:
            con.execute("UPDATE people SET invite_id=?, invite_token=?, invite_expires=? WHERE id=?", (iid, tok, exp, pid_row))


def ensure_invites(pid, only=None):
    """Open Live revokes every guest invite of a production when it stops (Stop, End, or an Open Live restart).
    Give everyone whose invite is gone a new one; their personal page link stays the same. Returns the names renewed."""
    try:
        live = {i.get("id") for i in api(OL, "GET", f"/productions/{urllib.parse.quote(pid)}/guests/invites",
                                         host=C["openlive_host"]) or []}
    except ApiError:
        return []
    with db() as con:
        rows = con.execute("SELECT id, name, invite_id FROM people WHERE production_id=? AND ingest IN ('whip','whipenc')",
                           (pid,)).fetchall()
    renewed = []
    for r in rows:
        if (only is None or r["id"] == only) and r["invite_id"] not in live:
            try:
                renew_invite(r["id"])
                renewed.append(r["name"])
            except ApiError as e:
                print(f"{time.strftime('%F %T')} invite for {r['name']}: {e}", flush=True)
    return renewed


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


ROLE_WORDS = {   # roster shorthand -> (role, ingest)
    "guest": ("guest", "whip"), "talent": ("guest", "whip"), "remote guest": ("guest", "whip"),
    "camera": ("camera", "srt"), "cam": ("camera", "srt"), "srt": ("camera", "srt"), "camera srt": ("camera", "srt"),
    "camera phone": ("camera", "whip"), "camera browser": ("camera", "whip"), "camera whip": ("camera", "whip"),
    "cam phone": ("camera", "whip"), "phone": ("camera", "whip"), "browser": ("camera", "whip"), "whip": ("camera", "whip"),
    "encoder": ("camera", "whipenc"), "camera encoder": ("camera", "whipenc"), "whip encoder": ("camera", "whipenc"),
    "obs": ("camera", "whipenc"), "larix": ("camera", "whipenc"),
}


def parse_roster(text):
    """One person per line: `Name, role[, tracker ID]`. Role is guest, camera (SRT), camera phone (browser), encoder (WHIP), or any
    other word, which makes them production staff with that position (director, producer, audio, ...)."""
    people = []
    for n, raw in enumerate(text.splitlines(), 1):
        parts = [p.strip() for p in re.split(r"[,;\t]", raw)]
        if not parts[0]:
            continue
        word = " ".join(parts[1].lower().split()) if len(parts) > 1 and parts[1] else "crew"
        role, ingest = ROLE_WORDS.get(word, ("staff", "none"))
        position = "" if role != "staff" else (parts[1] if len(parts) > 1 and parts[1] else "Crew")
        people.append({"line": n, "name": parts[0], "role": role, "ingest": ingest, "position": position,
                       "tid": parts[2] if len(parts) > 2 else ""})
    if len(people) > 60:
        raise ApiError("the roster has more than 60 people")
    return people


def openlive_fwd(host):
    """Headers that make an activation look like it came through the :7443 front door on the name the operator uses,
    so WHIP links point there (Open Live only accepts its TRUSTED_HOSTS; the LAN IP falls back to the mDNS name)."""
    h = host if host in C["openlive_names"] else C["openlive_host"]
    return {"X-Forwarded-Host": f"{h}:{C['openlive_port']}", "X-Forwarded-Proto": "https"}


def set_live(pid, on, host):
    q = urllib.parse.quote(pid)
    if on:
        ensure_invites(pid)   # a production that was stopped lost its invites
        api(OL, "POST", f"/productions/{q}/activate", headers=openlive_fwd(host))
    else:
        api(OL, "POST", f"/productions/{q}/deactivate", timeout=120)   # may upload a recording first


def quick_production(name, lines_text, roster_text, golive, host):
    """Open Live production + Intercom production with lines + link + roster + go live. Returns (production id, notes)."""
    name = " ".join(name.split())[:100]
    if not name:
        raise ApiError("the production needs a name")
    roster = parse_roster(roster_text)   # before creating anything: a bad roster changes nothing
    lines = []
    for l in re.split(r"[,\n]", lines_text):
        l = " ".join(l.split())[:60]
        if l and l.lower() not in {x.lower() for x in lines}:
            lines.append(l)
    if len(lines) > 12:
        raise ApiError("at most 12 Intercom lines")
    if any(p["name"].lower() == q["name"].lower() for i, p in enumerate(roster) for q in roster[:i]):
        raise ApiError("two people in the roster have the same name")
    if any(p["name"] == name for p in ol_productions() or []):
        raise ApiError(f"a production called {name} already exists")
    prod = api(OL, "POST", "/productions", {"name": name})
    pid, notes, ic_id = prod["_id"], [], None
    if IC and lines:
        try:
            icp = api(IC, "POST", "/production", {"name": name, "lines": [{"name": l} for l in lines]})
            ic_id = str(icp["productionId"])
        except (ApiError, KeyError, TypeError) as e:
            notes.append(f"Intercom production not created: {e}")
    with db() as con:
        con.execute("INSERT INTO links (production_id, intercom_id, owned) VALUES (?, ?, ?) ON CONFLICT(production_id) "
                    "DO UPDATE SET intercom_id=excluded.intercom_id, owned=excluded.owned", (pid, ic_id, 1 if ic_id else 0))
    for p in roster:
        try:
            add_person(p["name"], p["role"], p["ingest"], pid, p["tid"], p["position"])
        except ApiError as e:
            notes.append(f"roster line {p['line']} ({p['name']}): {e}")
    if golive:
        try:
            set_live(pid, True, host)
        except ApiError as e:
            notes.append(f"not live: {e}")
    return pid, notes


def ic_delete(ic_id):
    """Delete an Intercom production. The manager refuses (409) while anyone is on a line; WHIP/WHEP participants
    (the radio bridge joins every line called Radio, the talk bridge) are ended first. The radio bridge rejoins within
    its poll interval (10 s), so end them and delete right away, a few times. People in the Intercom web app can't be
    ended from here. Returns an error text, or None."""
    q = urllib.parse.quote(ic_id)
    whip_auth = {"Authorization": f"Bearer {IC_WHIP_KEY}"} if IC_WHIP_KEY else {}
    for attempt in range(3):
        try:
            api(IC, "DELETE", f"/production/{q}", ok404=True)
            return None
        except ApiError as e:
            if " 409 " not in str(e) or attempt == 2:
                left = [u.get("name") for l in (ic_production(ic_id) or {}).get("lines", []) for u in l.get("participants", [])
                        if not (u.get("isWhip") or u.get("isWhepReceiver"))]
                return f"{e}" + (f" (still on Intercom: {', '.join(left)})" if left else "")
        for l in (ic_production(ic_id) or {}).get("lines", []):
            for u in l.get("participants", []):
                kind = "whip" if u.get("isWhip") else "whep" if u.get("isWhepReceiver") else None
                if kind and u.get("sessionId"):
                    try:
                        api(IC, "DELETE", f"/{kind}/{q}/{urllib.parse.quote(str(l.get('id')))}/{urllib.parse.quote(u['sessionId'])}",
                            ok404=True, headers=whip_auth)
                    except ApiError:
                        pass
    return None


def end_production(pid):
    """Remove everyone, delete the Open Live production (which stops it) and the Intercom production if we made it."""
    errors = []
    with db() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM people WHERE production_id=?", (pid,))]
        link = con.execute("SELECT intercom_id, owned FROM links WHERE production_id=?", (pid,)).fetchone()
    for i in ids:
        errors += delete_person(i)
    if errors:
        return errors
    try:
        api(OL, "DELETE", f"/productions/{urllib.parse.quote(pid)}", ok404=True, timeout=120)
    except ApiError as e:
        return [str(e)]
    if link and link["owned"] and link["intercom_id"] and IC:
        err = ic_delete(str(link["intercom_id"]))
        if err:
            errors.append(f"Open Live production deleted, but the Intercom production is still there: {err}")
    with db() as con:
        con.execute("DELETE FROM links WHERE production_id=?", (pid,))
    return errors


_pub = [0.0, None]


def public_host():
    """The tunnel's public name: fixed for a named tunnel, asked from cloudflared for a quick one (cached 30 s)."""
    if not TUNNEL:
        return None
    if TUNNEL["mode"] == "named":
        return TUNNEL["hostname"]
    if time.time() - _pub[0] > 30:
        try:
            with urllib.request.urlopen(TUNNEL["metrics"] + "/quicktunnel", timeout=2) as r:
                _pub[1] = json.loads(r.read().decode()).get("hostname") or None
        except (OSError, ValueError):
            _pub[1] = None
        _pub[0] = time.time()
    return _pub[1]


_turn = [0.0, None]


def ice_servers():
    """For the browser and the talk bridge: Cloudflare TURN credentials when a key is set (cached for half their life),
    else STUN only."""
    if TURN and TURN.get("key_id") and TURN.get("api_token"):
        if time.time() < _turn[0] and _turn[1]:
            return _turn[1]
        try:
            data = api("https://rtc.live.cloudflare.com/v1", "POST",
                       f"/turn/keys/{urllib.parse.quote(TURN['key_id'])}/credentials/generate-ice-servers",
                       {"ttl": int(TURN.get("ttl", 86400))}, headers={"Authorization": f"Bearer {TURN['api_token']}"})
            servers = data.get("iceServers") if isinstance(data, dict) else None
            servers = [servers] if isinstance(servers, dict) else servers
            if servers:
                _turn[:] = [time.time() + int(TURN.get("ttl", 86400)) / 2, servers]
                return servers
        except (ApiError, AttributeError) as e:
            print(f"{time.strftime('%F %T')} TURN credentials: {e}", flush=True)
    return STUN


def encoder_ready(p):
    """An encoder can't run Open Live's guest page, so join for it: WHIP needs a live guest session. Only while the
    production is active (join refuses otherwise); a session that exists is left alone."""
    if p["ingest"] != "whipenc" or not p["invite_id"]:
        return False
    auth = {"Authorization": f"Bearer {p['invite_token']}"}
    base = f"/guests/{urllib.parse.quote(p['invite_id'])}"
    try:
        api(OL, "GET", base + "/session/status", headers=auth)
        return True
    except ApiError:
        pass
    try:
        api(OL, "POST", base + "/join", {}, headers={**auth, **openlive_fwd(C["openlive_host"])})
        return True
    except ApiError as e:
        print(f"{time.strftime('%F %T')} encoder join for {p['name']}: {e}", flush=True)
        return False


def talk_lines(p):
    """(intercom production, lines) a person may talk on: camera operators and staff, on the linked production."""
    if p["role"] not in ("camera", "staff") or not IC:
        return None, []
    ic_id = intercom_for(p["production_id"])
    icp = ic_production(ic_id) if ic_id else None
    return (icp, icp.get("lines") or []) if icp else (None, [])


# ---------------------------------------------------------------- rendering helpers
E_ = html.escape


def js_confirm(text):
    """onsubmit/onclick attribute value asking `text`: JSON-quoted, then HTML-escaped, so names can't break out."""
    return E_(f"return confirm({json.dumps(text)})")


def raw_host(handler):
    h = (handler.headers.get("X-Forwarded-Host") or handler.headers.get("Host") or "").split(",")[0].strip()
    return re.sub(r":\d+$", "", h).lower()


def is_public(handler):
    """Opened through the Cloudflare Tunnel (its name), not on the LAN or tailnet."""
    ph = public_host()
    return bool(ph) and raw_host(handler) == ph.lower()


def host_of(handler):
    """The host name the browser used (no port), so links stay on the same name (LAN, IP, tailnet or tunnel)."""
    if is_public(handler):
        return public_host()
    h = raw_host(handler)
    return h if h in C["hosts"] else C["default_host"]


def qr_svg(data):
    try:
        r = subprocess.run(["qrencode", "-t", "SVG", "-m", "1", "-o", "-", data], capture_output=True, timeout=5)
        svg = r.stdout.decode()
        return svg[svg.find("<svg"):] if "<svg" in svg else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def owntracks_uri(p, public_name=None):
    url = f"https://{public_name}{C['owntracks_pub_path']}" if public_name and C.get("owntracks_pub_path") else C["owntracks_url"]
    cfg = {"_type": "configuration", "mode": 3, "url": url, "auth": False,
           "username": re.sub(r"[^a-z0-9]+", "-", p["name"].lower()).strip("-") or "crew",
           "deviceId": "phone", "tid": p["tid"]}
    raw = base64.b64encode(json.dumps(cfg, separators=(",", ":")).encode()).decode()
    return "owntracks:///config?inline=" + urllib.parse.quote(raw, safe="")


def guest_url(host, p, public=False):
    if not p["invite_id"]:
        return None
    return f"https://{host}{'' if public else ':' + str(C['openlive_port'])}/guest/{p['invite_id']}#{p['invite_token']}"


def encoder_urls(p):
    """(label, WHIP URL) for an encoder: through the tunnel (works anywhere), and on the Obcell's own network."""
    path = f"/api/v1/guests/{p['invite_id']}/whip"
    out = [("Anywhere (Cloudflare Tunnel)", f"https://{public_host()}{path}")] if public_host() else []
    return out + [(f"On the Obcell network ({C['openlive_host']})", f"https://{C['openlive_host']}:{C['openlive_port']}{path}")]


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
textarea{font:inherit;font-size:.9rem;padding:6px 8px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--fg);width:100%;min-height:9rem}
.quick{display:grid;gap:12px;grid-template-columns:1fr 1fr}.quick label{display:grid;gap:3px;font-size:.75rem;color:var(--muted)}
.quick .wide{grid-column:1/-1}.quick .hint{font-size:.72rem;color:var(--muted);font-weight:normal}
.roster{display:grid;gap:12px;grid-template-columns:minmax(0,3fr) minmax(220px,2fr);align-items:start}
.roles{margin:0;font-size:.8rem;display:grid;grid-template-columns:auto 1fr;gap:4px 10px;align-items:baseline;padding:8px 10px;border:1px solid var(--line);border-radius:8px}
.roles dt{font-family:ui-monospace,monospace;color:var(--fg);white-space:nowrap}.roles dd{margin:0;color:var(--muted)}
.roles .foot{grid-column:1/-1;margin-top:4px;padding-top:6px;border-top:1px solid var(--line);color:var(--muted)}
.quick .go{display:flex;gap:16px;align-items:center;flex-wrap:wrap}
.roles dt.any{font-family:inherit;font-style:italic;color:var(--muted)}
.roster .roles{margin-top:1.3rem}
@media (max-width:640px){.roster,.quick{grid-template-columns:1fr}.roster .roles{margin-top:0}}.check{display:flex!important;gap:6px;align-items:center;font-size:.9rem!important;color:var(--fg)!important}
.note{border:1px solid var(--warn);border-radius:10px;padding:10px 12px}.note li{margin:2px 0}
.bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:8px}
.talk-lines{display:flex;gap:6px;flex-wrap:wrap}button.on{background:var(--ok);border-color:var(--ok);color:#04150b}
#talk-mic{font-size:1rem;padding:12px 18px;width:100%}#talk-mic.live{background:var(--bad);border-color:var(--bad);color:#fff}.bar .end{margin-left:auto;display:flex;gap:6px;flex-wrap:wrap}
@media (max-width:560px){.hide-sm{display:none}}
"""


def page(title, body, narrow=False):
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="referrer" content="same-origin"><title>{E_(title)}</title><style>{CSS}</style></head>'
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


def kind_txt(p):
    if p["role"] == "guest":
        return "Guest"
    if p["role"] == "staff":
        return p["position"] or "Staff"
    return f'Camera · {"WHIP encoder" if p["ingest"] == "whipenc" else p["ingest"].upper()}' + (f' :{p["srt_port"]}' if p["srt_port"] else "")


def role_txt(p):
    return {"guest": "a guest", "camera": "a camera operator"}.get(p["role"]) or f'the {(p["position"] or "crew").lower()}'


QUICK_PLACEHOLDER = "Kari Nordmann, guest\nOla Hansen, camera\nPer Olsen, camera phone\nAnne Berg, director\nTor Lie, audio"


def quick_panel(open_):
    return f'''<section class="panel"><details{" open" if open_ else ""}><summary class="big" style="cursor:pointer">Quick production</summary>
<p class="muted small" style="margin:6px 0 10px">One step to a running show: creates the Open Live production and an Intercom production with these
lines, adds everyone with their own page, and goes live. Switching and graphics stay in Open Live Studio.</p>
<form method="post" action="quick" class="quick" onsubmit="this.querySelector('button').disabled=true;this.querySelector('button').textContent='Setting up…'">
<label>Production name<input name="name" required maxlength="100" placeholder="Saturday match"></label>
<label><span>Intercom lines <span class="hint">· comma separated{'' if IC else ' · Intercom is off'}</span></span><input name="lines" maxlength="400" value="Talkback, Production, Radio"{'' if IC else ' disabled'}></label>
<div class="wide roster">
<label><span>People <span class="hint">· one per line: <span class="mono">Name, role</span></span></span><textarea name="roster" placeholder="{QUICK_PLACEHOLDER}"></textarea></label>
<dl class="roles" aria-label="Roles">
<dt>guest</dt><dd>joins from a browser</dd>
<dt>camera</dt><dd>SRT encoder</dd>
<dt>camera phone</dt><dd>phone camera in the browser</dd>
<dt>encoder</dt><dd>OBS or Larix over WHIP</dd>
<dt class="any">anything else</dt><dd>production staff: director, producer, audio, …</dd>
<dd class="foot">Optional third field: a 2-letter map tracker ID (default: initials), e.g. <span class="mono">Ola Hansen, camera, OL</span></dd>
</dl></div>
<div class="wide go"><button class="primary">Create production</button>
<label class="check"><input type="checkbox" name="golive" value="1" checked> Go live now</label></div></form></details></section>'''


def admin_page(handler, error="", notes=""):
    host = host_of(handler)
    prods = ol_productions()
    with db() as con:
        people = con.execute("SELECT * FROM people ORDER BY production_id, role DESC, name").fetchall()
        links = {r[0]: r[1] for r in con.execute("SELECT production_id, intercom_id FROM links")}
        owned = {r[0]: r[1] for r in con.execute("SELECT production_id, owned FROM links")}
    icps = ic_productions()
    out = [f'<header><div class="small"><a href="/">← Portal</a></div><h1>Crew</h1>'
           f'<p class="muted" style="margin:4px 0 0">Start a production and add the people working on it: guests, camera operators '
           f'and production staff. Each gets a personal page with their links: send them the link or let them scan its QR code.</p></header>']
    if error:
        out.append(f'<div class="err">{E_(error)}</div>')
    if notes:
        out.append('<div class="note"><b>Done, with these exceptions:</b><ul>' + "".join(f"<li>{E_(n)}</li>" for n in notes.split("\n") if n) + '</ul></div>')
    if prods is None:
        out.append('<div class="err">Open Live is not reachable (127.0.0.1:3000).</div>')
        prods = []
    if TUNNEL:
        ph = public_host()
        out.append(f'<div class="small muted">Cloudflare Tunnel: ' + (f'personal pages and links work from any network at <span class="mono">https://{E_(ph)}</span>'
                   + (' (quick tunnel: the name changes when it restarts; links sent before then stop working)' if TUNNEL["mode"] == "quick" else '')
                   if ph else '<span class="pill bad">down</span> links work on the LAN and tailnet only') + '</div>')
    out.append(quick_panel(not prods))
    known = {p["_id"] for p in prods}
    for prod in prods:
        pid = prod["_id"]
        crew = [p for p in people if p["production_id"] == pid]
        ic_id = links.get(pid) or intercom_for(pid, prod)
        opts = "".join(f'<option value="{E_(str(i.get("productionId")))}"{" selected" if str(i.get("productionId")) == str(ic_id) else ""}>'
                       f'{E_(i.get("name", "?"))}</option>' for i in icps)
        rows = []
        for p in crew:
            kind = kind_txt(p)
            link = f'https://{public_host() or host}/crew/p/{p["token"]}'
            rows.append(
                f'<tr><td><b>{E_(p["name"])}</b> <span class="muted small">({E_(p["tid"])})</span></td><td>{E_(kind)}</td>'
                f'<td class="mono hide-sm">{E_(p["mixer_input"] or "")}</td>'
                f'<td>{expires_txt(p["invite_expires"]) if p["invite_id"] else ""}</td>'
                f'<td style="white-space:nowrap"><a class="btn" href="person/{p["id"]}">Page &amp; QR</a> '
                f'<a class="btn hide-sm" href="{E_(link)}" target="_blank" rel="noopener">Open</a> '
                f'<form class="inline" method="post" action="delete" onsubmit="{js_confirm("Remove " + p["name"] + "? Their links stop working.")}">'
                f'<input type="hidden" name="id" value="{p["id"]}"><button class="danger">Remove</button></form></td></tr>')
        table = (f'<table><tr><th>Name</th><th>Role</th><th class="hide-sm">Input</th><th></th><th></th></tr>{"".join(rows)}</table>'
                 if rows else '<p class="muted small" style="margin:0">Nobody added yet.</p>')
        ic_form = "" if not IC else (
            f'<form class="inline" method="post" action="link" style="margin-left:auto"><input type="hidden" name="production" value="{E_(pid)}">'
            f'<label class="small muted">Intercom <select name="intercom" onchange="this.form.submit()"><option value="">— none —</option>{opts}</select></label></form>')
        st = prod.get("status")
        live_btn = (f'<form class="inline" method="post" action="live"><input type="hidden" name="production" value="{E_(pid)}">'
                    + (f'<input type="hidden" name="on" value="0"><button onclick="{js_confirm("Stop the production? Feeds and guests drop off.")}">Stop</button>'
                       if st in ("active", "activating") else '<input type="hidden" name="on" value="1"><button class="primary">Go live</button>')
                    + '</form>')
        end_txt = (f'End {prod.get("name", "")}? Everyone is removed, their links stop working, and the production is deleted '
                   f'from Open Live{" and Intercom" if links.get(pid) and owned.get(pid) else ""}.')
        end_btn = (f'<form class="inline" method="post" action="end" onsubmit="{js_confirm(end_txt)}">'
                   f'<input type="hidden" name="production" value="{E_(pid)}"><button class="danger">End</button></form>')
        studio = f'<a class="btn hide-sm" href="https://{E_(host if host in C["openlive_names"] else C["openlive_host"])}:{C["openlive_port"]}/" target="_blank" rel="noopener">Studio</a>'
        out.append(f'''<section class="panel"><div class="bar">
<span class="big">{E_(prod.get("name", pid))}</span>{status_pill(st)}
{ic_form}<span class="end">{live_btn}{studio}{end_btn}</span></div>
{table}
<form class="add" method="post" action="add"><input type="hidden" name="production" value="{E_(pid)}">
<label>Name<input name="name" required maxlength="80" placeholder="Kari Nordmann"></label>
<label>Role<select name="role" onchange="this.form.ingest.disabled=this.value!=='camera';this.form.position.disabled=this.value!=='staff'"><option value="guest">Guest</option><option value="camera">Camera operator</option><option value="staff">Production staff</option></select></label>
<label>Feed<select name="ingest" disabled><option value="srt">SRT (encoder)</option><option value="whip">Browser / phone</option><option value="whipenc">WHIP encoder (OBS, Larix)</option></select></label>
<label>Position<input name="position" maxlength="40" size="10" placeholder="Director" disabled></label>
<label>Tracker ID<input name="tid" maxlength="2" size="3" placeholder="auto"></label>
<button class="primary">Add</button></form></section>''')
    orphans = [p for p in people if p["production_id"] not in known]
    if orphans and prods is not None:
        out.append('<section class="panel"><h2>People whose production is gone</h2><table>' + "".join(
            f'<tr><td>{E_(p["name"])}</td><td><form class="inline" method="post" action="delete"><input type="hidden" name="id" value="{p["id"]}">'
            f'<button class="danger">Remove</button></form></td></tr>' for p in orphans) + '</table></section>')
    if any(p.get("status") == "activating" for p in prods):   # follow the activation without a manual reload
        out.append('<script>setTimeout(function(){location.reload()},3000)</script>')
    out.append('<p class="muted small">SRT feeds listen only while the production is active. Personal pages and invites work on the '
               'Obcell\'s LAN and tailnet; phones need the Obcell root CA (see the runbook) to open them without a warning.</p>')
    return page("Crew", "".join(out))


TALK_JS = r"""
(function(){
  var box = document.getElementById("talk"); if (!box) return;
  var base = location.pathname.replace(/\/+$/, "") + "/talk";
  var st = document.getElementById("talk-status"), micBtn = document.getElementById("talk-mic"), audio = document.getElementById("talk-audio");
  var pc = null, sid = null, mic = null, current = null;
  function say(t){ st.textContent = t; }
  function setMic(on){ if (!mic) return; mic.enabled = on; micBtn.classList.toggle("live", on);
    micBtn.textContent = on ? "Mic ON \u2014 tap to mute" : "Mic off \u2014 tap to talk"; }
  function mark(){ box.querySelectorAll("[data-line]").forEach(function(b){ b.classList.toggle("on", b.dataset.line === current); }); }
  async function leave(){
    if (pc) { pc.close(); pc = null; }
    if (sid) { fetch(base + "/" + sid, {method: "DELETE"}).catch(function(){}); sid = null; }
    if (mic) { mic.stop(); mic = null; }
    current = null; mark(); micBtn.disabled = true; setMic(false); micBtn.textContent = "Mic off"; say("Not connected.");
  }
  async function join(line){
    await leave(); current = line; mark(); say("Connecting\u2026");
    try {
      var cfg = await (await fetch(base + "/config")).json();
      var stream = await navigator.mediaDevices.getUserMedia({audio: {echoCancellation: true, noiseSuppression: true, autoGainControl: true}});
      mic = stream.getAudioTracks()[0]; mic.enabled = false;
      pc = new RTCPeerConnection({iceServers: cfg.iceServers});
      pc.addTransceiver(mic, {direction: "sendrecv", streams: [stream]});
      pc.ontrack = function(e){ audio.srcObject = e.streams[0] || new MediaStream([e.track]); audio.play().catch(function(){}); };
      pc.onconnectionstatechange = function(){
        if (!pc) return;
        if (pc.connectionState === "connected") { say("Connected: you hear the line. Tap the button to talk."); micBtn.disabled = false; }
        if (pc.connectionState === "failed") { say("Connection failed (network blocks it?). Try again, or another network."); leave(); }
      };
      await pc.setLocalDescription(await pc.createOffer());
      await new Promise(function(ok){ if (pc.iceGatheringState === "complete") return ok();
        pc.addEventListener("icegatheringstatechange", function(){ if (pc.iceGatheringState === "complete") ok(); });
        setTimeout(ok, 5000); });
      var r = await fetch(base, {method: "POST", headers: {"Content-Type": "application/json"},
                                 body: JSON.stringify({line: line, sdp: pc.localDescription.sdp})});
      var a = await r.json();
      if (!r.ok) throw new Error(a.error || r.status);
      sid = a.id;
      await pc.setRemoteDescription({type: "answer", sdp: a.sdp});
    } catch (e) { say("Could not connect: " + e.message); leave(); }
  }
  box.querySelectorAll("[data-line]").forEach(function(b){ b.addEventListener("click", function(){
    if (current === b.dataset.line) leave(); else join(b.dataset.line); }); });
  micBtn.addEventListener("click", function(){ setMic(!(mic && mic.enabled)); });
  window.addEventListener("pagehide", function(){ if (sid) fetch(base + "/" + sid, {method: "DELETE", keepalive: true}); });
})();
"""


def talk_panel(p, icp, lines):
    btns = "".join(f'<button type="button" data-line="{E_(str(l.get("id")))}">{E_(l.get("name", "line"))}</button>' for l in lines)
    return (f'<section class="panel step" id="talk"><h2>Talkback · {E_(icp.get("name", ""))}</h2>'
            f'<p style="margin:0">Pick a line to hear it, then tap the big button to talk. Use headphones. You show up as '
            f'<b>{E_(p["name"])} - remote</b>.</p><div class="talk-lines">{btns}</div>'
            f'<button type="button" id="talk-mic" disabled>Mic off</button>'
            f'<div id="talk-status" class="small muted">Not connected.</div><audio id="talk-audio" autoplay playsinline></audio>'
            f'<script>{TALK_JS}</script></section>')


def person_sections(host, p, prod, admin=False, public=False):
    s = []
    pstatus = (prod or {}).get("status")
    live_note = "" if pstatus == "active" else '<p class="small muted" style="margin:0">The production is not live yet; this starts working when it is.</p>'
    if p["ingest"] == "whipenc":
        ready = pstatus == "active" and not admin and encoder_ready(p)
        rows = "".join(f'<tr><th>{E_(lbl)}</th><td class="mono">{E_(u)}</td></tr>' for lbl, u in encoder_urls(p))
        s.append(f'''<section class="panel step"><h2>Your camera feed · WHIP encoder</h2>
<p style="margin:0">In OBS (Settings → Stream → Service <b>WHIP</b>) or Larix (Connections → WHIP), use:</p>
<table>{rows}<tr><th>Bearer token</th><td class="mono">{E_(p["invite_token"] or "")}</td></tr>
<tr><th>Video</th><td>H.264 (baseline/main), Opus audio; keyframe every 1–2 s</td></tr></table>
<div class="small">{expires_txt(p["invite_expires"])}{' · <span class="pill ok">ready: start streaming</span>' if ready else ''}</div>
{live_note if pstatus != "active" else ('' if ready or admin else '<p class="small muted" style="margin:0">Not ready yet: reload this page in a moment.</p>')}
<p class="small muted" style="margin:0">Open this page once after the production goes live: that gets your slot ready.
If the production was stopped and started again, the Bearer token is new: copy it into the encoder again.</p></section>''')
    if p["ingest"] == "whip":
        gu = guest_url(host, p, public)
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
<details><summary class="small">Full URLs (LAN and tailnet)</summary>{lines}</details>{live_note}
{'<p class="small muted" style="margin:0">SRT only reaches the Obcell on its own network or the tailnet. Elsewhere, ask for a WHIP encoder or phone camera slot.</p>' if public else ''}</section>''')
    if p["role"] == "staff" and not public:
        h = host if host in C["openlive_names"] else C["openlive_host"]
        s.append(f'<section class="panel step"><h2>Open Live Studio</h2><p style="margin:0">Switching, graphics and the program '
                 f'monitor. Needs the operator login.</p><div><a class="btn" href="https://{E_(h)}:{C["openlive_port"]}/" rel="noopener">Open Studio</a></div></section>')
    if p["role"] in ("camera", "staff") and IC and public:
        icp, lines = talk_lines(p)
        if icp and lines and TALK:
            s.append(talk_panel(p, icp, lines))
        elif icp and lines:
            s.append('<section class="panel"><h2>Intercom</h2><p class="muted" style="margin:0">Intercom works on the Obcell\'s own network '
                     'and the tailnet only.</p></section>')
        else:
            s.append('<section class="panel"><h2>Intercom</h2><p class="muted" style="margin:0">No Intercom production is linked yet.</p></section>')
    elif p["role"] in ("camera", "staff") and IC:
        ic_id = intercom_for(p["production_id"], prod)
        icp = ic_production(ic_id) if ic_id else None
        if icp and icp.get("lines"):
            base = f'https://{host}:{C["intercom_port"]}/calls?guest=1&lines='
            ref = lambda l: f'{icp["productionId"]}:{l.get("id")}'
            all_lines = f'<a class="btn primary" href="{E_(base + ",".join(ref(l) for l in icp["lines"]))}" rel="noopener">All lines</a> '
            btns = "".join(f'<a class="btn" href="{E_(base + ref(l))}" rel="noopener">{E_(l.get("name", "line"))}</a> ' for l in icp["lines"])
            s.append(f'<section class="panel step"><h2>Intercom · {E_(icp.get("name", ""))}</h2>'
                     f'<p style="margin:0">Join the lines to talk to the team. Enter <b>{E_(p["name"])}</b> as your name the first time.</p>'
                     f'<div>{all_lines if len(icp["lines"]) > 1 else ""}{btns}</div></section>')
        else:
            s.append('<section class="panel"><h2>Intercom</h2><p class="muted" style="margin:0">No Intercom production is linked yet.</p></section>')
    if not C.get("owntracks_url"):
        return "".join(s)
    ot = owntracks_uri(p, host if public else None)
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
    host, public = host_of(handler), is_public(handler)
    if p["ingest"] in WHIP_INGESTS and ensure_invites(p["production_id"], only=p["id"]):
        p = person_by_token(token)
    prod = ol_production(p["production_id"])
    head = (f'<header><div class="small muted">{E_((prod or {}).get("name", "Production"))} {status_pill((prod or {}).get("status"))}</div>'
            f'<h1>Hi {E_(p["name"])}</h1><p class="muted" style="margin:4px 0 0">You are '
            f'{E_(role_txt(p))} on this production. Keep this page: everything you need is here.</p></header>')
    return 200, page(f'{p["name"]} · crew', head + person_sections(host, p, prod, public=public), True)


def admin_person(handler, pid_row, error=""):
    with db() as con:
        p = con.execute("SELECT * FROM people WHERE id=?", (pid_row,)).fetchone()
    if not p:
        return 404, page("Not found", '<div class="panel">Not found. <a href="../">Back</a></div>')
    if p["ingest"] in WHIP_INGESTS and ensure_invites(p["production_id"], only=p["id"]):
        with db() as con:
            p = con.execute("SELECT * FROM people WHERE id=?", (pid_row,)).fetchone()
    host = host_of(handler)
    prod = ol_production(p["production_id"])
    ph = public_host()
    link = f"https://{ph or host}/crew/p/{p['token']}"
    other = f'<div class="small muted">On the Obcell network or tailnet: <span class="mono">https://{E_(host)}/crew/p/{E_(p["token"])}</span></div>' if ph else ""
    where = ("Works from any network (Cloudflare Tunnel" + (", quick: the name changes when the tunnel restarts" if TUNNEL["mode"] == "quick" else "")
             + ")." if ph else "Works on the Obcell's network and the tailnet.")
    renew = (f'<form class="inline" method="post" action="../renew"><input type="hidden" name="id" value="{p["id"]}">'
             f'<button>Renew invite (7 days)</button></form>') if p["ingest"] in WHIP_INGESTS else ""
    body = (f'<header><div class="small"><a href="../">← Crew</a></div><h1>{E_(p["name"])}</h1>'
            f'<p class="muted" style="margin:4px 0 0">{E_(kind_txt(p))} on '
            f'{E_((prod or {}).get("name", "?"))}{" · " + E_(p["mixer_input"]) if p["mixer_input"] else ""}</p></header>'
            + (f'<div class="err">{E_(error)}</div>' if error else "")
            + f'<section class="panel step"><h2>Personal page</h2><p style="margin:0">Send this link, or let them scan the code:</p>'
              f'<div class="mono">{E_(link)}</div><div class="small muted">{E_(where)}</div>'
              f'<div class="qr" role="img" aria-label="QR code for the personal page">{qr_svg(link)}</div>{other}'
              f'<div>{renew}</div></section>'
            + person_sections(host, p, prod, admin=True))
    return 200, page(f'{p["name"]} · crew', body)


# ---------------------------------------------------------------- talkback through the talk bridge
def person_by_token(token):
    with db() as con:
        return con.execute("SELECT * FROM people WHERE token=?", (token,)).fetchone()


def talk_config(token):
    p = person_by_token(token)
    icp, lines = talk_lines(p) if p else (None, [])
    if not icp or not lines or not TALK:
        return 404, {"error": "no talkback for this link"}
    return 200, {"iceServers": ice_servers(), "lines": [{"id": str(l.get("id")), "name": l.get("name")} for l in lines]}


def talk_start(token, body):
    p = person_by_token(token)
    icp, lines = talk_lines(p) if p else (None, [])
    if not icp or not TALK:
        return 404, {"error": "no talkback for this link"}
    line = str(body.get("line", ""))
    if line not in {str(l.get("id")) for l in lines}:
        return 403, {"error": "not a line of this production"}
    sdp = body.get("sdp")
    if not isinstance(sdp, str) or not sdp.startswith("v=0") or len(sdp) > 65536:
        return 400, {"error": "bad offer"}
    if talk_count(token) >= 3:
        forget_dead_talks(token)
        if talk_count(token) >= 3:
            return 429, {"error": "too many open talk sessions on this link"}
    try:
        r = api(TALK, "POST", "/sessions", {"production": str(icp["productionId"]), "line": line, "name": p["name"],
                                            "sdp": sdp, "iceServers": ice_servers()}, timeout=40)
    except ApiError as e:
        return 502, {"error": str(e)[:200]}
    # Setting up the session can take seconds: the person may have been removed meanwhile. Check again and register
    # under TALK_LOCK. delete_person deletes the row first and then reaps under the same lock, so either this sees the
    # row gone, or the reaping sees this session.
    with TALK_LOCK, db() as con:
        registered = con.execute("SELECT 1 FROM people WHERE token=?", (token,)).fetchone() is not None
        if registered:
            con.execute("INSERT OR REPLACE INTO talks (sid, token) VALUES (?, ?)", (r["id"], token))
    if not registered:
        close_talk(r["id"])
        return 404, {"error": "no talkback for this link"}
    print(f"{time.strftime('%F %T')} talk {p['name']} line {line} ({r['id']})", flush=True)
    return 201, {"id": r["id"], "sdp": r["sdp"]}


def talk_count(token):
    with TALK_LOCK, db() as con:
        return con.execute("SELECT COUNT(*) FROM talks WHERE token=?", (token,)).fetchone()[0]


def forget_dead_talks(token):
    """Drop this link's sessions that the bridge no longer has: a closed tab or a lost phone never says goodbye,
    the bridge ends those itself after ~30 s, and they must not count against the limit (testplan F3).
    Keeps everything if the bridge can't be asked."""
    try:
        live = {x["id"] for x in api(TALK, "GET", "/status").get("sessions", [])}
    except (ApiError, KeyError, TypeError, AttributeError):
        return
    with TALK_LOCK, db() as con:
        rows = [r[0] for r in con.execute("SELECT sid FROM talks WHERE token=?", (token,))]
        con.executemany("DELETE FROM talks WHERE sid=?", [(sid,) for sid in rows if sid not in live])


def close_talk(sid):
    try:
        api(TALK, "DELETE", f"/sessions/{urllib.parse.quote(sid)}", ok404=True)
    except ApiError:
        pass


def talk_stop(token, sid):
    with TALK_LOCK, db() as con:
        if not con.execute("DELETE FROM talks WHERE sid=? AND token=?", (sid, token)).rowcount:
            return 404, {"error": "no such session"}
    close_talk(sid)
    return 200, {"ok": True}


def revoke_talks(token):
    """A removed person's talkback ends now, not when they hang up."""
    with TALK_LOCK, db() as con:
        sids = [r[0] for r in con.execute("SELECT sid FROM talks WHERE token=?", (token,))]
        con.execute("DELETE FROM talks WHERE token=?", (token,))
    for sid in sids:
        close_talk(sid)
    if sids:
        print(f"{time.strftime('%F %T')} talk revoked {len(sids)} session(s) of a removed person", flush=True)
    return sids


def prune_talks():
    """At start: forget sessions the bridge no longer has (it restarted), and end any whose person is gone."""
    if not TALK:
        return
    try:
        live = {x["id"] for x in api(TALK, "GET", "/status").get("sessions", [])}
    except (ApiError, KeyError, TypeError, AttributeError):
        return
    with TALK_LOCK, db() as con:
        rows = con.execute("SELECT t.sid, p.id FROM talks t LEFT JOIN people p ON p.token = t.token").fetchall()
        con.executemany("DELETE FROM talks WHERE sid=?", [(sid,) for sid, pid in rows if sid not in live or pid is None])
    for sid, pid in rows:
        if sid in live and pid is None:
            close_talk(sid)


def person_json(p, host, live=False):
    """One person for the JSON API. live: the production is active, so an encoder's guest session can be prepared."""
    ph = public_host()
    out = {"id": p["id"], "name": p["name"], "role": p["role"], "position": p["position"] or "", "tracker_id": p["tid"],
           "feed": {"srt": "SRT", "whip": "browser/phone (WHIP)", "whipenc": "WHIP encoder (OBS, Larix)"}.get(p["ingest"], ""),
           "mixer_input": p["mixer_input"], "page": f"https://{host}/crew/p/{p['token']}",
           "public_page": f"https://{ph}/crew/p/{p['token']}" if ph else None}
    if p["invite_id"]:
        out["invite_expires"] = p["invite_expires"]
        if p["ingest"] == "whipenc":
            out["whip_urls"] = [u for _, u in encoder_urls(p)]
            out["whip_bearer_token"] = p["invite_token"]
            out["encoder_ready"] = encoder_ready(p) if live else False   # WHIP needs a guest session: join for it
            if not out["encoder_ready"]:
                out["note"] = ("the encoder can push once the production is live: ask for the state again then "
                               "(or open the person's page), which prepares its slot")
        else:
            out["guest_url"] = guest_url(host if host in C["openlive_names"] else C["openlive_host"], p)
    if p["srt_port"]:
        out["srt_urls"] = [u for _, u in srt_urls(p)]
    return out


def state(host):
    """Everything the dashboard shows, as JSON (GET /api/state). Like opening the personal pages, it renews guest
    invites Open Live revoked (stop, restart), so the links and tokens handed out are valid."""
    prods = ol_productions()
    for prod in prods or []:
        ensure_invites(prod["_id"])
    with db() as con:
        people = con.execute("SELECT * FROM people ORDER BY production_id, role DESC, name").fetchall()
        links = {r[0]: (r[1], r[2]) for r in con.execute("SELECT production_id, intercom_id, owned FROM links")}
    icps = {str(i.get("productionId")): i.get("name") for i in ic_productions()}
    out = {"openlive_reachable": prods is not None, "tunnel": public_host() if TUNNEL else None,
           "tunnel_mode": TUNNEL["mode"] if TUNNEL else None, "intercom_productions": icps, "productions": []}
    known = set()
    for prod in prods or []:
        pid = prod["_id"]
        known.add(pid)
        ic_id, owned = links.get(pid, (None, 0))
        out["productions"].append({
            "id": pid, "name": prod.get("name"), "status": prod.get("status"),
            "intercom": {"id": str(ic_id), "name": icps.get(str(ic_id)), "made_here": bool(owned)} if ic_id else None,
            "people": [person_json(p, host, prod.get("status") == "active") for p in people if p["production_id"] == pid]})
    if prods is not None:
        out["people_without_production"] = [person_json(p, host) for p in people if p["production_id"] not in known]
    return out


def run_action(action, form, host):
    """One dashboard action (form fields as strings). Returns a dict for the JSON API; raises ApiError."""
    if action == "add":
        token = add_person(form.get("name", ""), form.get("role", ""), form.get("ingest", "srt"), form.get("production", ""),
                           form.get("tid", ""), form.get("position", ""))
        with db() as con:
            p = con.execute("SELECT * FROM people WHERE token=?", (token,)).fetchone()
        return {"person": person_json(p, host)}
    if action == "quick":
        pid, notes = quick_production(form.get("name", ""), form.get("lines", "") if IC else "", form.get("roster", ""),
                                      form.get("golive") == "1", host)
        return {"production": pid, "notes": notes}
    if action == "live":
        # "on" must be explicit: a missing or misspelt field must not quietly stop a running show (testplan F4)
        if form.get("on") not in ("1", "0"):
            raise ValueError('"on" is required: 1 (go live) or 0 (stop)')
        set_live(form.get("production", ""), form.get("on") == "1", host)
        return {}
    if action == "end":
        errs = end_production(form.get("production", ""))
        if errs:
            raise ApiError("; ".join(errs))
        return {}
    if action == "delete":
        errs = delete_person(int(form.get("id", "0")))
        if errs:
            raise ApiError("; ".join(errs))
        return {}
    if action == "renew":
        renew_invite(int(form.get("id", "0")))
        return {}
    if action == "link":
        with db() as con:
            con.execute("INSERT INTO links (production_id, intercom_id) VALUES (?, ?) ON CONFLICT(production_id) "
                        "DO UPDATE SET intercom_id=excluded.intercom_id", (form.get("production", ""), form.get("intercom") or None))
        return {}
    raise UnknownAction(action)


class UnknownAction(Exception):
    pass


TALK_PATH = re.compile(r"/p/([A-Za-z0-9_-]{20,64})/talk(?:/(config|[0-9a-f]{16}))?/?")


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "obcell-crew"

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # same-origin, not no-referrer: with no-referrer browsers send "Origin: null" on POSTs, and the Origin checks
        # below refuse every form and talk call. Other sites still get no Referer (tokens in /p/ URLs stay private).
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; "
                         "form-action 'self'; frame-ancestors 'self'; script-src 'unsafe-inline'; connect-src 'self'; "
                         "media-src 'self' blob: mediastream:")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def user(self):
        return self.headers.get("Remote-User")

    def send_json(self, code, obj):
        return self.send(code, json.dumps(obj), "application/json")

    def same_origin(self):
        """Talk calls come from the person's own page: the Origin must be the host the request came in on."""
        return self.headers.get("Origin") == f"https://{self.headers.get('X-Forwarded-Host') or self.headers.get('Host')}"

    def talk(self, method):
        m = TALK_PATH.fullmatch(urllib.parse.urlsplit(self.path).path)
        if not m:
            return False
        token, what = m.group(1), m.group(2)
        if method == "GET" and what == "config":
            self.send_json(*talk_config(token))
        elif method == "POST" and what is None and self.same_origin():
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(min(length, 70000)).decode()) if 0 < length <= 70000 else {}
            except ValueError:
                body = {}
            self.send_json(*talk_start(token, body if isinstance(body, dict) else {}))
        elif method == "DELETE" and what and what != "config" and self.same_origin():
            self.send_json(*talk_stop(token, what))
        else:
            self.send_json(403 if method != "GET" else 404, {"error": "not allowed"})
        return True

    def do_DELETE(self):
        if not self.talk("DELETE"):
            self.send(404, "not found", "text/plain")

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/health":
            return self.send(200, "ok", "text/plain")
        if self.talk("GET"):
            return None
        m = re.fullmatch(r"/p/([A-Za-z0-9_-]{20,64})/?", path)
        if m:
            code, body = personal_page(self, m.group(1))
            return self.send(code, body)
        if not self.user():   # everything else is the dashboard: only via Caddy + Authelia
            return self.send(403, page("Login required", '<div class="panel">Login required.</div>'))
        if path == "/api/state":
            return self.send_json(200, state(host_of(self)))
        if path in ("/", ""):
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            return self.send(200, admin_page(self, qs.get("error", [""])[0], qs.get("notes", [""])[0]))
        m = re.fullmatch(r"/person/(\d+)/?", path)
        if m:
            err = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("error", [""])[0]
            code, body = admin_person(self, int(m.group(1)), err)
            return self.send(code, body)
        self.send(404, page("Not found", '<div class="panel">Not found.</div>'))

    def do_POST(self):
        if self.talk("POST"):
            return None
        if not self.user():
            return self.send(403, "login required", "text/plain")
        if urllib.parse.urlsplit(self.path).path.startswith("/api/"):
            return self.api_post()
        if self.headers.get("Origin") not in C["origins"]:   # cross-site request protection
            print(f"{time.strftime('%F %T')} {self.user()} refused POST {self.path}: bad origin {self.headers.get('Origin')!r}", flush=True)
            return self.send(403, "bad origin", "text/plain")
        length = min(int(self.headers.get("Content-Length") or 0), 16384)
        form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(length).decode(errors="replace")).items()}
        action = urllib.parse.urlsplit(self.path).path.strip("/")
        back, error, notes = "./", "", []
        try:
            if action == "renew":
                back = f"person/{int(form.get('id', '0'))}"
            notes = run_action(action, form, host_of(self)).get("notes", [])
        except UnknownAction:
            return self.send(404, "not found", "text/plain")
        except (ApiError, ValueError) as e:
            error = str(e)
        print(f"{time.strftime('%F %T')} {self.user()} {action} {form.get('name') or form.get('id') or form.get('production', '')}"
              f"{' ERROR ' + error if error else ''}", flush=True)
        q = {k: v for k, v in (("error", error), ("notes", "\n".join(notes)[:1500])) if v}
        loc = back + (("&" if "?" in back else "?") + urllib.parse.urlencode(q) if q else "")
        self.send(303, "", "text/plain", {"Location": loc})

    def api_post(self):
        """JSON API: a browser can't send a cross-site JSON POST without a CORS preflight (never answered here), and
        any Origin it does send must be ours."""
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            return self.send_json(415, {"error": "Content-Type must be application/json"})
        if self.headers.get("Origin") not in (None, *C["origins"]):
            return self.send_json(403, {"error": "bad origin"})
        action = urllib.parse.urlsplit(self.path).path[len("/api/"):].strip("/")
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length).decode()) if 0 < length <= 16384 else {}
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.send_json(400, {"error": "body must be a JSON object (at most 16 KiB)"})
        form = {k: ("1" if v is True else "0" if v is False else "" if v is None else str(v)) for k, v in body.items()}
        try:
            out, code = run_action(action, form, host_of(self)), 200
        except UnknownAction:
            return self.send_json(404, {"error": f"unknown action {action}"})
        except (ApiError, ValueError) as e:
            out, code = {"error": str(e)}, 400
        print(f"{time.strftime('%F %T')} {self.user()} api/{action} {form.get('name') or form.get('id') or form.get('production', '')}"
              f"{' ERROR ' + out['error'] if 'error' in out else ''}", flush=True)
        return self.send_json(code, {"ok": code == 200, **out})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    init_db()
    prune_talks()
    ThreadingHTTPServer(("127.0.0.1", int(C["port"])), Handler).serve_forever()

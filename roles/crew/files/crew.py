"""Crew onboarding for an Obcell: one place to start a production and add and remove the people working on it.

Runs on 127.0.0.1 (port from config.json) behind Caddy:
  /crew/            admin dashboard, behind the Authelia login (Caddy passes Remote-User)
  /crew/p/<token>   a person's own page, no login: the random token in the link is the key
  /crew/api/...     the same as JSON, for the Obcell MCP server and scripts (Remote-User required, JSON bodies only):
                    GET api/state, api/cells, api/summary (counts for the portal tile); POST api/quick, api/add, api/live, api/end, api/delete, api/renew,
                    api/link, api/sender_add, api/sender_on, api/sender_delete
  /crew/sheet/<id>  every personal link of a production as a QR code, to show on a screen or print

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

Check-in board: per person, whether they opened their page, their feed is arriving (browser and phone cameras, guests),
they are on an Intercom line, and their phone is on the OwnTracks map. The dashboard refreshes those cells by itself.

Signal out: each production's program feed is an Open Live SRT listener output on its own port (pull it from the LAN
or tailnet). Senders (YouTube, RTMP(S), SRT push) are ffmpeg processes in the senders container that copy that feed out;
crew keeps their keys and tells the container which should run. They start and stop while live, and a failing one never
touches the production (Strom's own RTMP output would stop the whole pipeline).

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
SENDERS = C.get("senders")          # http://127.0.0.1:9108: the senders container (program feed out), or null
OT_API = C.get("owntracks_api")     # http://127.0.0.1:8083/api/0: the OwnTracks Recorder (who is on the map), or null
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
            CREATE TABLE IF NOT EXISTS program_out (production_id TEXT PRIMARY KEY, output_id TEXT NOT NULL,
              port INTEGER NOT NULL, passphrase TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS senders (id INTEGER PRIMARY KEY, production_id TEXT NOT NULL, name TEXT NOT NULL,
              kind TEXT NOT NULL, dest TEXT NOT NULL, hint TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
              created INTEGER NOT NULL);
            """)
            # added with quick productions: staff positions, and which Intercom productions we made ourselves
            if "position" not in {r[1] for r in con.execute("PRAGMA table_info(people)")}:
                con.execute("ALTER TABLE people ADD COLUMN position TEXT")
            if "owned" not in {r[1] for r in con.execute("PRAGMA table_info(links)")}:
                con.execute("ALTER TABLE links ADD COLUMN owned INTEGER NOT NULL DEFAULT 0")
            # added with the check-in board: when the person last opened their page
            if "seen" not in {r[1] for r in con.execute("PRAGMA table_info(people)")}:
                con.execute("ALTER TABLE people ADD COLUMN seen INTEGER")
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
        used |= {r[0] for r in con.execute("SELECT port FROM program_out")}
    for item in (api(OL, "GET", "/sources") or []) + (api(OL, "GET", "/outputs") or []):   # listeners made in Studio too
        m = re.match(r"srt://:(\d+)", item.get("address") or item.get("url") or "")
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
        try:
            ensure_program_out(pid)   # before activating: Open Live builds the outputs into the flow then
        except ApiError as e:   # the show goes on without it; the Signal out panel says so
            print(f"{time.strftime('%F %T')} program feed for {pid}: {e}", flush=True)
        api(OL, "POST", f"/productions/{q}/activate", headers=openlive_fwd(host))
    else:
        api(OL, "POST", f"/productions/{q}/deactivate", timeout=120)   # may upload a recording first
    senders_sync()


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
        out = con.execute("SELECT output_id FROM program_out WHERE production_id=?", (pid,)).fetchone()
        con.execute("DELETE FROM senders WHERE production_id=?", (pid,))
    senders_sync()
    if out:   # its production is gone, so Open Live lets the output go
        try:
            api(OL, "DELETE", f"/outputs/{urllib.parse.quote(out[0])}", ok404=True)
        except ApiError as e:
            errors.append(f"the program feed output is still in Open Live: {e}")
    with db() as con:
        con.execute("DELETE FROM program_out WHERE production_id=?", (pid,))
        con.execute("DELETE FROM links WHERE production_id=?", (pid,))
    return errors


# ---------------------------------------------------------------- signal out
# Every production gets its program feed as an SRT listener output on its own port from crew's SRT range: anyone on
# the LAN or tailnet can pull it, and the senders container pulls it on 127.0.0.1 and pushes copies to YouTube, RTMP(S)
# or SRT destinations. Strom's own RTMP output is not used: when the platform drops the connection it stops the whole
# pipeline (testplan F8); a sender that fails only stops itself.
YOUTUBE_INGEST = "rtmps://a.rtmp.youtube.com/live2/"
SENDER_KINDS = {"youtube": "YouTube", "rtmp": "RTMP(S)", "srt": "SRT push"}


def ensure_program_out(pid):
    """Make or repair the production's program feed output. Outputs only join the flow when the production is
    activated, so this runs before go-live. Returns the program_out row."""
    q = urllib.parse.quote(pid)
    with LOCK:
        prod = ol_production(pid)
        if not prod:
            raise ApiError("production not found")
        with db() as con:
            row = con.execute("SELECT * FROM program_out WHERE production_id=?", (pid,)).fetchone()
        if row and not api(OL, "GET", f"/outputs/{urllib.parse.quote(row['output_id'])}", ok404=True):
            with db() as con:   # deleted in Studio: make a new one
                con.execute("DELETE FROM program_out WHERE production_id=?", (pid,))
            row = None
        if not row:
            port, passphrase = free_srt_port(), secrets.token_hex(16)
            out = api(OL, "POST", "/outputs", {"name": f"Program feed · {prod.get('name', pid)}"[:200], "outputType": "mpegtssrt",
                                               "url": f"srt://:{port}?mode=listener&passphrase={passphrase}"})
            with db() as con:
                con.execute("INSERT INTO program_out (production_id, output_id, port, passphrase) VALUES (?,?,?,?)",
                            (pid, out["id"], port, passphrase))
                row = con.execute("SELECT * FROM program_out WHERE production_id=?", (pid,)).fetchone()
        if not any(a.get("outputId") == row["output_id"] for a in prod.get("outputAssignments") or []):
            api(OL, "POST", f"/productions/{q}/outputs", {"outputId": row["output_id"]})
    return row


def udp_listening(port):
    """Is something on this host bound to UDP port (Strom is on the host network)? Tells whether the program feed is
    in the running flow: an output assigned while the production was live only joins at the next go-live."""
    for name in ("/proc/net/udp", "/proc/net/udp6"):
        try:
            with open(name) as f:
                next(f)
                if any(line.split()[1].rsplit(":", 1)[1] == f"{port:04X}" for line in f):
                    return True
        except (OSError, IndexError, StopIteration):
            pass
    return False


def program_urls(row):
    return [f"srt://{h}:{row['port']}?mode=caller&passphrase={row['passphrase']}&latency=200000" for h in C["srt_hosts"]]


def sender_dest(kind, form):
    """(destination URL, ffmpeg format, hint for the dashboard) from the add form. The URL carries the stream key or
    passphrase: it is stored for the senders container and never shown again."""
    key = (form.get("key") or "").strip()
    url = (form.get("url") or "").strip()
    if kind == "youtube":
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key):
            raise ApiError("paste the stream key from YouTube Studio (Go live → Stream → Stream key)")
        return YOUTUBE_INGEST + key, "flv", f"key …{key[-4:]}"
    if kind == "rtmp":
        m = re.fullmatch(r"(rtmps?)://([A-Za-z0-9.-]+)(:\d{1,5})?(/[!-~]*)?", url)
        if not m:
            raise ApiError("the server URL must look like rtmps://live.example.com/app")
        if key and not re.fullmatch(r"[!-~]{1,512}", key):
            raise ApiError("the stream key has spaces or odd characters")
        return (url.rstrip("/") + "/" + key if key else url), "flv", m.group(2) + (f" · key …{key[-4:]}" if key else "")
    if kind == "srt":
        parts = urllib.parse.urlsplit(url)
        try:
            port = parts.port
        except ValueError:
            port = None
        if parts.scheme != "srt" or not parts.hostname or not port or not re.fullmatch(r"[A-Za-z0-9.:-]+", parts.hostname):
            raise ApiError("the address must look like srt://receiver.example.com:9000")
        given = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        passphrase = (form.get("passphrase") or "").strip() or given.get("passphrase", "")
        if passphrase and not 10 <= len(passphrase) <= 79:
            raise ApiError("an SRT passphrase has 10 to 79 characters")
        try:
            latency = int(form.get("latency") or 0) or int(given.get("latency", 0)) // 1000 or 500
        except ValueError:
            raise ApiError("latency is in milliseconds") from None
        params = {"mode": "caller", "latency": max(20, min(latency, 8000)) * 1000}
        if passphrase:
            params.update(passphrase=passphrase, pbkeylen=16)
        if given.get("streamid"):
            params["streamid"] = given["streamid"]
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        return (f"srt://{host}:{port}?" + urllib.parse.urlencode(params), "mpegts",
                f"{host}:{port}" + (" · encrypted" if passphrase else "") + f" · {params['latency'] // 1000} ms")
    raise ApiError("kind must be youtube, rtmp or srt")


def add_sender(pid, kind, name, form, start):
    if not ol_production(pid):
        raise ApiError("production not found")
    dest, _, hint = sender_dest(kind, form)
    name = " ".join((name or "").split())[:60] or SENDER_KINDS[kind]
    with db() as con:
        if con.execute("SELECT COUNT(*) FROM senders WHERE production_id=?", (pid,)).fetchone()[0] >= 8:
            raise ApiError("at most 8 senders per production")
        cur = con.execute("INSERT INTO senders (production_id, name, kind, dest, hint, enabled, created) VALUES (?,?,?,?,?,?,?)",
                          (pid, name, kind, dest, hint, 1 if start else 0, int(time.time())))
        sid = cur.lastrowid
    senders_sync()
    return sid


def senders_sync(prods=None):
    """Hand the senders container the complete wanted set: switched-on senders of live productions. Returns its
    status by sender id, or None when it can't be reached. Also runs every 10 s (sync_loop), so senders follow
    Stop / Go live made in Studio and come back after a restart of the container."""
    if not SENDERS:
        return None
    with db() as con:
        rows = con.execute("SELECT s.id, s.kind, s.dest, s.production_id, o.port, o.passphrase FROM senders s "
                           "JOIN program_out o ON o.production_id = s.production_id WHERE s.enabled=1").fetchall()
    if rows and prods is None:
        prods = ol_productions()
        if prods is None:   # Open Live not answering: leave running senders alone
            return sender_status()
    active = {p["_id"] for p in prods or [] if p.get("status") == "active"}
    specs = [{"id": str(r["id"]), "format": "mpegts" if r["kind"] == "srt" else "flv", "dest": r["dest"],
              "source": f"srt://127.0.0.1:{r['port']}?mode=caller&passphrase={r['passphrase']}&latency=200000"}
             for r in rows if r["production_id"] in active]
    try:
        return {s["id"]: s for s in api(SENDERS, "PUT", "/senders", {"senders": specs}).get("senders", [])}
    except (ApiError, AttributeError, KeyError, TypeError) as e:
        print(f"{time.strftime('%F %T')} senders: {e}", flush=True)
        return None


def sender_status():
    if not SENDERS:
        return None
    try:
        return {s["id"]: s for s in api(SENDERS, "GET", "/status", timeout=3).get("senders", [])}
    except (ApiError, AttributeError, KeyError, TypeError):
        return None


def sync_loop():
    while True:
        time.sleep(10)
        try:
            senders_sync()
        except Exception as e:   # never let the loop die
            print(f"{time.strftime('%F %T')} senders sync: {e}", flush=True)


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


def ot_user(p):
    """The OwnTracks user name a person's setup link gives their phone (the Recorder files their positions under it)."""
    return re.sub(r"[^a-z0-9]+", "-", p["name"].lower()).strip("-") or "crew"


def owntracks_uri(p, public_name=None):
    url = f"https://{public_name}{C['owntracks_pub_path']}" if public_name and C.get("owntracks_pub_path") else C["owntracks_url"]
    cfg = {"_type": "configuration", "mode": 3, "url": url, "auth": False,
           "username": ot_user(p),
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
:root{--bg:#0d1014;--panel:#151a20;--panel2:#1b2129;--fg:#e6e9ed;--muted:#8d97a3;--line:#252c35;--line2:#343c47;
--accent:#5aa9e6;--accent-fg:#04121d;--ring:rgba(90,169,230,.35);--ok:#3fbf7f;--warn:#e0a03a;--bad:#ef6464;--live:#e5484d;
--ok-bg:rgba(63,191,127,.14);--warn-bg:rgba(224,160,58,.14);--bad-bg:rgba(239,100,100,.14);--mute-bg:rgba(141,151,163,.13);
--shadow:0 1px 2px rgba(0,0,0,.35);color-scheme:dark}
@media (prefers-color-scheme: light){:root{--bg:#f3f4f6;--panel:#fff;--panel2:#f7f8fa;--fg:#14181d;--muted:#5b6571;--line:#e4e7eb;
--line2:#d2d7dd;--accent:#1d6fb8;--accent-fg:#fff;--ring:rgba(29,111,184,.25);--ok:#18794a;--warn:#9a5b00;--bad:#c1292e;--live:#d92d33;
--ok-bg:#e5f3eb;--warn-bg:#fbf0db;--bad-bg:#fbe6e6;--mute-bg:#eef0f3;--shadow:0 1px 2px rgba(16,24,40,.06);color-scheme:light}}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:14.5px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",sans-serif;
-webkit-font-smoothing:antialiased}
p{margin:0}a{color:var(--accent);text-underline-offset:2px}
.top{background:var(--panel);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
.top-in{max-width:1080px;margin:0 auto;padding:0 20px;min-height:52px;display:flex;align-items:center;gap:12px}
.top.narrow .top-in{max-width:600px}
.brand{display:flex;align-items:center;gap:9px;font-weight:700;letter-spacing:-.01em;color:var(--fg);text-decoration:none;font-size:1rem}
.logo{width:12px;height:12px;border-radius:50%;background:var(--accent);box-shadow:0 0 0 3px var(--panel),0 0 0 5px var(--accent)}
.crumb{color:var(--muted);font-weight:500;padding-left:12px;border-left:1px solid var(--line2);min-width:0;overflow:hidden;
text-overflow:ellipsis;white-space:nowrap}.crumb a{color:inherit;text-decoration:none}.crumb a:hover{color:var(--fg)}
.top-r{margin-left:auto;display:flex;gap:8px;align-items:center;min-width:0}
.top-r .pill{max-width:42vw;overflow:hidden;text-overflow:ellipsis}
main{max-width:1080px;margin:0 auto;padding:28px 20px 48px;display:grid;gap:20px}
main.narrow{max-width:600px;padding-top:22px;gap:14px}
h1{font-size:1.6rem;line-height:1.2;margin:0;font-weight:700;letter-spacing:-.02em}
h2{font-size:1.02rem;line-height:1.3;margin:0;font-weight:600;letter-spacing:-.005em}
h3{font-size:.7rem;margin:0;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--muted)}
.lead{color:var(--muted);margin-top:6px;max-width:72ch}
.eyebrow{display:flex;gap:8px;align-items:center;color:var(--muted);font-size:.84rem;margin-bottom:8px;flex-wrap:wrap}
.muted{color:var(--muted)}.small{font-size:.83rem}.grow{flex:1}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.stack{display:grid;gap:10px}
.card,.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:var(--shadow);min-width:0}
.panel{padding:18px}
.card-h{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:14px 18px;border-bottom:1px solid var(--line)}
.card-h .sub{color:var(--muted);font-size:.84rem}
details:not([open])>.card-h{border-bottom:0}
.card-b{padding:16px 18px;display:grid;gap:14px}
.card-s{padding:14px 18px;border-top:1px solid var(--line);display:grid;gap:12px}
.n{width:24px;height:24px;border-radius:50%;background:var(--accent);color:var(--accent-fg);font-size:.78rem;font-weight:700;
display:inline-flex;align-items:center;justify-content:center;flex:none}
.sec-h{display:flex;align-items:center;gap:10px;flex-wrap:wrap;min-height:28px}
summary{cursor:pointer;list-style:none}summary::-webkit-details-marker{display:none}
.disc::before{content:"";width:6px;height:6px;border-right:2px solid var(--muted);border-bottom:2px solid var(--muted);
transform:rotate(-45deg);transition:transform .15s;margin:0 4px 0 2px;flex:none;display:inline-block}
details[open]>.disc::before{transform:rotate(45deg)}
summary.small{display:inline-flex;align-items:center;gap:6px;color:var(--muted)}summary.small:hover{color:var(--fg)}
.mono,code{font-family:ui-monospace,"SF Mono","Cascadia Mono",Menlo,Consolas,monospace;font-size:.82rem}.mono{overflow-wrap:anywhere}
.t-wrap{margin:0 -18px;overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:.9rem}
th{text-align:left;font-size:.68rem;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);padding:8px 10px;
border-bottom:1px solid var(--line);white-space:nowrap;background:var(--panel2)}
td{padding:10px;border-bottom:1px solid var(--line);vertical-align:middle}tbody tr:last-child td{border-bottom:0}
.t-wrap th:first-child,.t-wrap td:first-child{padding-left:18px}.t-wrap th:last-child,.t-wrap td:last-child{padding-right:18px}
tbody tr:hover td{background:var(--panel2)}
.name{font-weight:600}.tid{margin-left:6px;font:600 .7rem ui-monospace,Menlo,monospace;color:var(--muted);background:var(--mute-bg);
padding:2px 5px;border-radius:4px}
.actions{white-space:nowrap;text-align:right}
.pill{display:inline-flex;align-items:center;gap:6px;font-size:.74rem;font-weight:600;line-height:1;padding:5px 9px;border-radius:99px;
background:var(--mute-bg);color:var(--muted);white-space:nowrap}
.pill.ok{background:var(--ok-bg);color:var(--ok)}.pill.warn{background:var(--warn-bg);color:var(--warn)}.pill.bad{background:var(--bad-bg);color:var(--bad)}
.dot::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor;flex:none}
.ci{display:flex;flex-wrap:wrap;gap:4px}
.badge{display:inline-flex;align-items:center;gap:6px;font-size:.68rem;font-weight:800;letter-spacing:.08em;text-transform:uppercase;
padding:5px 8px;border-radius:5px;background:var(--mute-bg);color:var(--muted);line-height:1;white-space:nowrap}
.badge::before{content:"";width:7px;height:7px;border-radius:50%;background:currentColor}
.badge.live{background:var(--live);color:#fff}.badge.live::before{animation:pulse 1.6s ease-in-out infinite}
.badge.warn{background:var(--warn-bg);color:var(--warn)}
@keyframes pulse{50%{opacity:.3}}@media (prefers-reduced-motion:reduce){.badge.live::before{animation:none}}
button,.btn{font:600 .84rem/1 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;height:34px;padding:0 14px;border-radius:8px;
border:1px solid var(--line2);background:var(--panel);color:var(--fg);cursor:pointer;text-decoration:none;display:inline-flex;
align-items:center;justify-content:center;gap:6px;white-space:nowrap;transition:background .12s,border-color .12s,color .12s}
button:hover,.btn:hover{background:var(--panel2);border-color:var(--muted)}
button:disabled{opacity:.5;cursor:default}
button.primary,.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-fg)}
button.golive{background:var(--live);border-color:var(--live);color:#fff}
button.primary:hover,.btn.primary:hover,button.golive:hover{filter:brightness(1.08)}
button.danger,.btn.danger{color:var(--bad)}button.danger:hover,.btn.danger:hover{background:var(--bad-bg);border-color:var(--bad)}
.ghost{background:transparent!important;border-color:transparent!important}.ghost:hover{background:var(--mute-bg)!important}
.sm{height:28px;padding:0 10px;font-size:.8rem;border-radius:7px}.lg{height:44px;padding:0 18px;font-size:.95rem}
button.done{color:var(--ok);border-color:var(--ok)}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
form.inline{display:inline}
input,select,textarea{font:inherit;font-size:.9rem;height:34px;padding:0 10px;border-radius:8px;border:1px solid var(--line2);
background:var(--bg);color:var(--fg);min-width:0}
textarea{height:auto;min-height:9.5rem;padding:8px 10px;width:100%;resize:vertical;line-height:1.5}
input:focus,select:focus,textarea:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px var(--ring)}
input:disabled,select:disabled{opacity:.45}input[type=checkbox]{height:16px;width:16px;accent-color:var(--accent);margin:0}
.add{display:flex;flex-wrap:wrap;gap:10px;align-items:end}
.add label,.quick label{display:grid;gap:5px;font-size:.76rem;font-weight:600;color:var(--muted)}
.add label[hidden]{display:none}
label.check{display:flex;flex-direction:row;gap:8px;align-items:center;font-size:.88rem;font-weight:500;color:var(--fg);height:34px}
.err,.note{border-radius:10px;padding:12px 14px;font-size:.9rem}
.err{background:var(--bad-bg);color:var(--bad);border:1px solid var(--bad)}
.note{background:var(--warn-bg);border:1px solid var(--warn)}.note ul{margin:6px 0 0;padding-left:18px}
.page-h{display:flex;align-items:flex-end;gap:16px;flex-wrap:wrap}.page-h>div:first-child{flex:1;min-width:240px}
.quick{display:grid;gap:14px;grid-template-columns:1fr 1fr}.quick .wide{grid-column:1/-1}
.quick .hint{font-weight:500;color:var(--muted)}
.roster{display:grid;gap:14px;grid-template-columns:minmax(0,3fr) minmax(220px,2fr);align-items:start}
.roles{margin:21px 0 0;font-size:.8rem;display:grid;grid-template-columns:auto 1fr;gap:5px 12px;align-items:baseline;padding:10px 12px;
border:1px solid var(--line);border-radius:8px;background:var(--panel2)}
.roles dt{font-family:ui-monospace,Menlo,monospace;color:var(--fg);white-space:nowrap}.roles dd{margin:0;color:var(--muted)}
.roles dt.any{font-family:inherit;font-style:italic;color:var(--muted)}
.roles .foot{grid-column:1/-1;margin-top:4px;padding-top:8px;border-top:1px solid var(--line)}
.go{display:flex;gap:16px;align-items:center;flex-wrap:wrap}
.toolbar{display:flex;flex-wrap:wrap;gap:8px;align-items:flex-start}.addp{flex:0 1 auto}
.addp[open]{flex-basis:100%;order:2;border-top:1px solid var(--line);padding-top:14px}
.addp[open]>summary{margin-bottom:12px}
.feedline{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.lbl{font-size:.84rem;color:var(--muted);font-weight:600}
.out-b{display:grid;gap:12px;margin-top:12px}
.field{display:grid;gap:4px;min-width:0}.field-l{font-size:.74rem;font-weight:600;color:var(--muted)}
.field-v{display:flex;gap:8px;align-items:center;background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:5px 5px 5px 11px}
.field-v code{flex:1;overflow-wrap:anywhere;font-size:.8rem;line-height:1.45;padding:3px 0;min-width:0}
.fields2{display:grid;gap:10px;grid-template-columns:2fr 1fr}
.kv{display:grid;grid-template-columns:max-content 1fr;gap:6px 18px;margin:0;font-size:.88rem}.kv dt{color:var(--muted)}.kv dd{margin:0}
.qr{background:#fff;padding:10px;border-radius:10px;width:14rem;max-width:100%;border:1px solid var(--line)}.qr svg{display:block;width:100%;height:auto;aspect-ratio:1/1}
.qr.qsm{width:10rem}
.share-grid{display:grid;gap:18px;grid-template-columns:auto 1fr;align-items:start}
.hero{padding:4px 0 6px}
.empty{text-align:center;padding:36px 22px}.empty p{margin-top:8px}
.pfoot{color:var(--muted);font-size:.8rem;text-align:center;max-width:80ch;margin:0 auto}
.talk-lines{display:flex;gap:6px;flex-wrap:wrap}button.on{background:var(--ok);border-color:var(--ok);color:#fff}
#talk-mic{height:56px;font-size:1rem;width:100%}#talk-mic.live{background:var(--live);border-color:var(--live);color:#fff}
.sheet{display:grid;gap:14px;grid-template-columns:repeat(auto-fill,minmax(220px,1fr))}
.sheet .panel{display:grid;gap:6px;justify-items:center;text-align:center;break-inside:avoid}.sheet .qr{width:12rem;margin:6px 0}
@media (max-width:640px){main{padding:18px 12px 36px}.top-in{padding:0 12px}.quick,.roster,.share-grid,.fields2{grid-template-columns:1fr}
.roles{margin-top:0}.card-h,.card-b,.card-s{padding-left:14px;padding-right:14px}.t-wrap{margin:0 -14px}
.t-wrap th:first-child,.t-wrap td:first-child{padding-left:14px}.t-wrap th:last-child,.t-wrap td:last-child{padding-right:14px}
.hide-sm{display:none}h1{font-size:1.4rem}
.rows thead{display:none}.rows tr{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:6px 10px;padding:12px 14px;border-bottom:1px solid var(--line)}
.rows tbody tr:last-child{border-bottom:0}.rows td,.t-wrap .rows td:first-child,.t-wrap .rows td:last-child{display:block;padding:0;border:0;background:none!important}
.rows .c-name{grid-area:1/1}.rows .c-role{grid-area:2/1}.rows .c-act{grid-area:1/2/3/3;align-self:center}
.rows .c-ci,.rows .c-inv,.rows .c-st{grid-column:1/-1}.rows td:empty,.rows td.c-in{display:none!important}}
@media print{.top,.noprint{display:none}body{background:#fff;color:#000}.panel,.card{box-shadow:none;border-color:#bbb}main{padding:0}}
"""


COPY_JS = ('<script>document.addEventListener("click",function(e){var b=e.target.closest("[data-copy]");if(!b||!navigator.clipboard)return;'
           'navigator.clipboard.writeText(b.getAttribute("data-copy")).then(function(){var t=b.textContent;b.textContent="Copied";'
           'b.classList.add("done");setTimeout(function(){b.textContent=t;b.classList.remove("done")},1500)})})</script>')


def topbar(crumbs="Crew", right="", narrow=False, home=None):
    """The bar on top of every page. home: where the brand links to (the portal); None on pages that can be opened
    through the tunnel, which serves nothing else."""
    mark = '<span class="logo" aria-hidden="true"></span>Obcell'
    brand = f'<a class="brand" href="{E_(home)}">{mark}</a>' if home else f'<span class="brand">{mark}</span>'
    return (f'<nav class="top{" narrow" if narrow else ""}"><div class="top-in">{brand}<span class="crumb">{crumbs}</span>'
            f'<span class="top-r">{right}</span></div></nav>')


def page(title, body, narrow=False, top=None):
    top = topbar(narrow=narrow) if top is None else top
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="referrer" content="same-origin"><title>{E_(title)}</title><style>{CSS}</style></head>'
            f'<body>{top}<main class="{"narrow" if narrow else ""}">{body}</main>{COPY_JS}</body></html>')


def card(title, body, sub="", n=None, attrs=""):
    """A titled card. title and body are HTML; sub is plain text next to the title; n numbers it as a step."""
    num = f'<span class="n">{n}</span>' if n else ""
    sub = f'<span class="sub">{E_(sub)}</span>' if sub else ""
    return f'<section class="card"{attrs}><div class="card-h">{num}<h2>{title}</h2>{sub}</div><div class="card-b">{body}</div></section>'


def field(label, value):
    """A value someone has to type into a device (URL, token, passphrase), with a copy button."""
    return (f'<div class="field"><div class="field-l">{E_(label)}</div><div class="field-v"><code>{E_(value)}</code>'
            f'<button type="button" class="sm" data-copy="{E_(value)}">Copy</button></div></div>')


STATUS = {"active": ("live", "Live"), "activating": ("warn", "Starting"), "inactive": ("", "Not live"), "ended": ("", "Ended")}


def status_pill(status):
    cls, label = STATUS.get(status, ("warn", status or "unknown"))
    return f'<span class="badge {cls}">{E_(label)}</span>'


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
    txt = f"{int(left // 86400)} d" if left >= 86400 else f"{int(left // 3600)} h"
    return f'<span class="pill {"warn" if left < 86400 else ""}" title="The guest page link expires; the personal page renews it">invite {txt}</span>'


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
    return f'''<section class="card"><details{" open" if open_ else ""}><summary class="card-h disc"><h2>Quick production</h2>
<span class="sub">Production, Intercom lines and crew in one form, then live</span></summary>
<div class="card-b"><form method="post" action="quick" class="quick" onsubmit="this.querySelector('button').disabled=true;this.querySelector('button').textContent='Setting up…'">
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
<label class="check"><input type="checkbox" name="golive" value="1" checked> Go live now</label>
<span class="small muted">Switching and graphics stay in Open Live Studio.</span></div></form></div></details></section>'''


MAP_FRESH = 30 * 60   # a position older than this counts as gone from the map
FEED_UP = ("joined", "previewing", "on-air")   # Open Live guest session states with media arriving


def ago(ts):
    left = int(time.time() - ts)
    return "just now" if left < 60 else f"{left // 60} min ago" if left < 3600 else f"{left // 3600} h ago" if left < 86400 else f"{left // 86400} d ago"


def checkin(prod, people, ic_id):
    """Who has turned up, by person id: a list of (check, state, detail), state "ok", "warn" or "" (not yet). Only the
    checks that apply to the person: their page, their feed (browser and phone cameras, guests), Intercom (camera
    operators and staff) and the map (OwnTracks). SRT and encoder feeds can't be told from here: Studio shows them."""
    feeds, voices, fixes = {}, set(), {}
    if prod.get("status") == "active" and any(p["ingest"] == "whip" for p in people):
        try:
            feeds = {s.get("inviteId"): s.get("state") for s in api(OL, "GET", f"/productions/{urllib.parse.quote(prod['_id'])}/guests") or []
                     if isinstance(s, dict) and s.get("state") != "left"}
        except ApiError:
            pass
    if IC and ic_id and any(p["role"] in ("camera", "staff") for p in people):
        voices = {" ".join(str(u.get("name", "")).lower().split()) for l in (ic_production(ic_id) or {}).get("lines", [])
                  for u in l.get("participants", []) if u.get("isActive", True)}
    if OT_API and people:
        try:
            fixes = {x.get("username"): x.get("tst") for x in api(OT_API, "GET", "/last", timeout=3) or [] if isinstance(x, dict)}
        except ApiError:
            pass
    out = {}
    for p in people:
        checks = [("page", "ok", f"opened their page {ago(p['seen'])}") if p["seen"] else ("page", "", "has not opened their page yet")]
        if p["ingest"] == "whip":
            st = feeds.get(p["invite_id"])   # Open Live: joined = arriving; previewing / on-air = cut to preview / program
            checks.append(("feed", "ok", {"on-air": "on air", "previewing": "arriving, in preview"}.get(st, "arriving")) if st in FEED_UP else
                          ("feed", "warn", f"feed problem ({st})") if st else
                          ("feed", "", "no feed" + ("" if prod.get("status") == "active" else ": the production is not live")))
        if IC and ic_id and p["role"] in ("camera", "staff"):
            n = " ".join(p["name"].lower().split())
            on = n in voices or f"{n} - remote" in voices
            checks.append(("intercom", "ok" if on else "", "on an Intercom line" if on else "not on Intercom"))
        if OT_API:
            tst = fixes.get(ot_user(p))
            checks.append(("map", "ok", f"position {ago(tst)}") if tst and time.time() - tst < MAP_FRESH else
                          ("map", "warn", f"last position {ago(tst)}") if tst else ("map", "", "not on the map yet"))
        out[p["id"]] = checks
    return out


def checkin_cell(checks):
    return '<div class="ci">' + "".join(f'<span class="pill dot {st}" title="{E_(detail)}">{E_(name)}</span>' for name, st, detail in checks) + '</div>'


def checkin_summary(people, ci):
    done = sum(1 for p in people if all(st == "ok" for _, st, _ in ci.get(p["id"], [])))
    if not people:
        return ""
    return (f'<span class="pill dot {"ok" if done == len(people) else "warn"}" title="Everyone with every check green">'
            f'{done}/{len(people)} checked in</span>')


def sender_cell(srow, status, live, feed_on):
    if not srow["enabled"]:
        return '<span class="pill">off</span>'
    if not live:
        return '<span class="pill" title="Starts when the production is live">waiting for go-live</span>'
    if status is None:
        return '<span class="pill bad">senders service not answering</span>'
    st = status.get(str(srow["id"]))
    if not st:
        return '<span class="pill warn">starting</span>'
    if st["state"] == "sending":
        rate = f' · {st["kbps"]} kb/s' if st.get("kbps") else ""
        return f'<span class="pill ok">sending{rate}</span>'
    err = st.get("error") or ""
    if not feed_on:
        err = "the program feed is not in the running flow yet: Stop, then Go live"
    return (f'<span class="pill {"warn" if st["state"] == "connecting" else "bad"}">{E_(st["state"])}</span>'
            + (f' <span class="small muted">{E_(err)}</span>' if err and st["state"] != "connecting" else ""))


def signal_summary(rows, status, live):
    on = [r for r in rows if r["enabled"]]
    sending = [r for r in on if live and status and (status.get(str(r["id"])) or {}).get("state") == "sending"]
    if not rows:
        return '<span class="pill">no senders</span>'
    return (f'<span class="pill {"ok" if on and len(sending) == len(on) else "warn" if on and live else ""}">'
            f'{len(sending)}/{len(on)} sending</span>' if on else '<span class="pill">all off</span>')


def signal_panel(prod, prow, rows, status):
    pid, live = prod["_id"], prod.get("status") == "active"
    feed_on = bool(prow) and live and udp_listening(prow["port"])
    if not prow:
        feed = '<span class="pill">starts at go-live</span>' if not live else \
               '<span class="pill warn dot">not set up</span> <span class="small muted">Stop, then Go live, to add the program feed</span>'
    elif feed_on:
        feed = f'<span class="pill ok dot">on air · SRT :{prow["port"]}</span>'
    elif live:
        feed = '<span class="pill warn dot">not in the running flow</span> <span class="small muted">Stop, then Go live, once</span>'
    else:
        feed = '<span class="pill">starts at go-live</span>'
    pull = "" if not prow else (
        '<details><summary class="small disc">Pull the program feed over SRT (LAN and tailnet)</summary><div class="stack" style="margin-top:10px">'
        + "".join(field(f"SRT · {h}", u) for h, u in zip(C["srt_hosts"], program_urls(prow)))
        + '<p class="small muted">VLC, ffplay, OBS (Media Source), vMix: SRT caller, 200 ms latency. H.264 1280×720 and AAC. '
        'Several receivers can pull at once.</p></div></details>')
    trs = []
    for r in rows:
        toggle = (f'<form class="inline" method="post" action="sender_on"><input type="hidden" name="id" value="{r["id"]}">'
                  + ('<input type="hidden" name="on" value="0"><button class="sm">Stop</button>' if r["enabled"] else
                     '<input type="hidden" name="on" value="1"><button class="sm primary">Start</button>') + '</form>')
        trs.append(f'<tr><td class="c-name name">{E_(r["name"])}</td><td class="c-role muted small">{E_(SENDER_KINDS.get(r["kind"], r["kind"]))} · {E_(r["hint"])}</td>'
                   f'<td class="c-st" data-cell="x{r["id"]}">{sender_cell(r, status, live, feed_on)}</td><td class="c-act actions">{toggle} '
                   f'<form class="inline" method="post" action="sender_delete" onsubmit="{js_confirm("Remove the sender " + r["name"] + "? It stops now, and its key is forgotten.")}">'
                   f'<input type="hidden" name="id" value="{r["id"]}"><button class="sm ghost danger">Remove</button></form></td></tr>')
    table = f'<div class="t-wrap"><table class="rows"><tbody>{"".join(trs)}</tbody></table></div>' if trs else ""
    return f'''<details class="out"{" open" if rows or live else ""}><summary class="sec-h disc"><h3>Signal out</h3><span data-cell="o{E_(pid)}">{signal_summary(rows, status, live)}</span></summary>
<div class="out-b"><div class="feedline"><span class="lbl">Program feed</span>{feed}</div>{pull}{table}
<form class="add" method="post" action="sender_add" autocomplete="off"><input type="hidden" name="production" value="{E_(pid)}">
<label>Send to<select name="kind" onchange="var f=this.form,k=this.value;f.url.parentNode.hidden=k==='youtube';f.passphrase.parentNode.hidden=k!=='srt';f.key.parentNode.hidden=k==='srt';f.url.placeholder=k==='srt'?'srt://receiver:9000':'rtmps://live.example.com/app'">
<option value="youtube">YouTube</option><option value="rtmp">RTMP(S) server</option><option value="srt">SRT receiver (push)</option></select></label>
<label>Name<input name="name" maxlength="60" size="12" placeholder="YouTube"></label>
<label hidden>Server URL<input name="url" maxlength="600" size="26" placeholder="rtmps://live.example.com/app"></label>
<label>Stream key<input name="key" type="password" maxlength="512" size="18" placeholder="xxxx-xxxx-xxxx-xxxx"></label>
<label hidden>Passphrase<input name="passphrase" type="password" maxlength="79" size="12" placeholder="optional"></label>
<label class="check"><input type="checkbox" name="start" value="1" checked> Start now</label>
<button class="primary">Add sender</button></form>
<p class="small muted">Each sender pushes a copy of the program (no re-encode) and retries by itself; one that fails never touches the show
or the other senders. Start and stop them any time, also while live. Keys are kept on the Obcell and not shown again.</p></div></details>'''


def share_links(host, people):
    base = public_host() or host
    return "\n".join(f'{p["name"]} ({kind_txt(p)}): https://{base}/crew/p/{p["token"]}' for p in people)


def admin_page(handler, error="", notes=""):
    host = host_of(handler)
    prods = ol_productions()
    with db() as con:
        people = con.execute("SELECT * FROM people ORDER BY production_id, role DESC, name").fetchall()
        links = {r[0]: r[1] for r in con.execute("SELECT production_id, intercom_id FROM links")}
        owned = {r[0]: r[1] for r in con.execute("SELECT production_id, owned FROM links")}
        prog = {r["production_id"]: r for r in con.execute("SELECT * FROM program_out")}
        sends = con.execute("SELECT * FROM senders ORDER BY id").fetchall()
    icps = ic_productions()
    sstatus = sender_status() if sends else {}
    right, quick_note = "", ""
    if TUNNEL:
        ph = public_host()
        right = (f'<span class="pill ok dot" title="Personal pages and links work from any network">Public<span class="hide-sm"> · {E_(ph)}</span></span>' if ph else
                 '<span class="pill bad dot" title="Links work on the LAN and tailnet only">Tunnel down</span>')
        if ph and TUNNEL["mode"] == "quick":
            quick_note = ('<p class="small muted" style="margin-top:6px">Quick tunnel: the public name changes when it restarts, '
                          'and links sent before then stop working.</p>')
    right += '<a class="btn sm ghost" href="/">Portal</a>'
    out = [f'<div class="page-h"><div><h1>Productions</h1><p class="lead">Start a show, enrol the crew and get the signal out. '
           f'Everyone gets a personal page with their links: send it, or let them scan its QR code.</p>{quick_note}</div></div>']
    if error:
        out.append(f'<div class="err">{E_(error)}</div>')
    if notes:
        out.append('<div class="note"><b>Done, with these exceptions:</b><ul>' + "".join(f"<li>{E_(n)}</li>" for n in notes.split("\n") if n) + '</ul></div>')
    if prods is None:
        out.append('<div class="err">Open Live is not reachable (127.0.0.1:3000).</div>')
        prods = []
    out.append(quick_panel(not prods))
    known = {p["_id"] for p in prods}
    for prod in prods:
        pid = prod["_id"]
        crew = [p for p in people if p["production_id"] == pid]
        ic_id = links.get(pid) or intercom_for(pid, prod)
        opts = "".join(f'<option value="{E_(str(i.get("productionId")))}"{" selected" if str(i.get("productionId")) == str(ic_id) else ""}>'
                       f'{E_(i.get("name", "?"))}</option>' for i in icps)
        rows = []
        ci = checkin(prod, crew, ic_id)
        for p in crew:
            link = f'https://{public_host() or host}/crew/p/{p["token"]}'
            rows.append(
                f'<tr><td class="c-name" style="white-space:nowrap"><span class="name">{E_(p["name"])}</span><span class="tid">{E_(p["tid"])}</span></td>'
                f'<td class="c-role muted">{E_(kind_txt(p))}</td>'
                f'<td class="c-in mono muted hide-sm" style="white-space:nowrap">{E_((p["mixer_input"] or "").replace("video_in_", "in "))}</td>'
                f'<td class="c-ci" data-cell="p{p["id"]}">{checkin_cell(ci.get(p["id"], []))}</td>'
                f'<td class="c-inv">{expires_txt(p["invite_expires"]) if p["invite_id"] else ""}</td>'
                f'<td class="c-act actions"><a class="btn sm" href="person/{p["id"]}">Page &amp; QR</a> '
                f'<a class="btn sm ghost hide-sm" href="{E_(link)}" target="_blank" rel="noopener" title="Open their page">Open ↗</a> '
                f'<form class="inline" method="post" action="delete" onsubmit="{js_confirm("Remove " + p["name"] + "? Their links stop working.")}">'
                f'<input type="hidden" name="id" value="{p["id"]}"><button class="sm ghost danger">Remove</button></form></td></tr>')
        table = (f'<div class="t-wrap"><table class="rows"><thead><tr><th>Name</th><th>Role</th><th class="hide-sm">Input</th><th>Check-in</th><th></th><th></th>'
                 f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div>' if rows else
                 '<p class="muted small">Nobody on this production yet.</p>')
        share = "" if not crew else (
            f'<button type="button" class="sm" data-copy="{E_(share_links(host, crew))}" title="One line per person, for a group chat">Copy all links</button>'
            f'<a class="btn sm" href="sheet/{E_(urllib.parse.quote(pid))}" target="_blank" rel="noopener" '
            f'title="Every code on one page, to show on a screen or print">QR sheet</a>')
        add_form = f'''<details class="addp"{" open" if not crew else ""}><summary class="btn sm">+ Add person</summary>
<form class="add" method="post" action="add"><input type="hidden" name="production" value="{E_(pid)}">
<label>Name<input name="name" required maxlength="80" placeholder="Kari Nordmann"></label>
<label>Role<select name="role" onchange="this.form.ingest.disabled=this.value!=='camera';this.form.position.disabled=this.value!=='staff'"><option value="guest">Guest</option><option value="camera">Camera operator</option><option value="staff">Production staff</option></select></label>
<label>Feed<select name="ingest" disabled><option value="srt">SRT (encoder)</option><option value="whip">Browser / phone</option><option value="whipenc">WHIP encoder (OBS, Larix)</option></select></label>
<label>Position<input name="position" maxlength="40" size="10" placeholder="Director" disabled></label>
<label>Tracker ID<input name="tid" maxlength="2" size="3" placeholder="auto"></label>
<button class="primary">Add</button></form></details>'''
        ic_form = "" if not IC else (
            f'<form class="inline" method="post" action="link" style="margin-left:auto"><input type="hidden" name="production" value="{E_(pid)}">'
            f'<label class="small muted">Intercom <select name="intercom" onchange="this.form.submit()"><option value="">— none —</option>{opts}</select></label></form>')
        st = prod.get("status")
        live_btn = (f'<form class="inline" method="post" action="live"><input type="hidden" name="production" value="{E_(pid)}">'
                    + (f'<input type="hidden" name="on" value="0"><button onclick="{js_confirm("Stop the production? Feeds and guests drop off.")}">Stop</button>'
                       if st in ("active", "activating") else '<input type="hidden" name="on" value="1"><button class="golive">Go live</button>')
                    + '</form>')
        end_txt = (f'End {prod.get("name", "")}? Everyone is removed, their links stop working, and the production is deleted '
                   f'from Open Live{" and Intercom" if links.get(pid) and owned.get(pid) else ""}.')
        end_btn = (f'<form class="inline" method="post" action="end" onsubmit="{js_confirm(end_txt)}">'
                   f'<input type="hidden" name="production" value="{E_(pid)}"><button class="danger">End</button></form>')
        studio = f'<a class="btn hide-sm" href="https://{E_(host if host in C["openlive_names"] else C["openlive_host"])}:{C["openlive_port"]}/" target="_blank" rel="noopener">Studio ↗</a>'
        out.append(f'''<section class="card"><div class="card-h"><h2>{E_(prod.get("name", pid))}</h2>{status_pill(st)}
<span data-cell="c{E_(pid)}">{checkin_summary(crew, ci)}</span><span class="grow"></span><div class="row">{live_btn}{studio}{end_btn}</div></div>
<div class="card-b"><div class="sec-h"><h3>People</h3><span class="small muted">{len(crew) or ""}</span>{ic_form}</div>{table}
<div class="toolbar">{add_form}<div class="row">{share}</div></div></div>
<div class="card-s">{signal_panel(prod, prog.get(pid), [r for r in sends if r["production_id"] == pid], sstatus)}</div></section>''')
    orphans = [p for p in people if p["production_id"] not in known]
    if orphans and prods is not None:
        out.append(card("People whose production is gone", '<div class="t-wrap"><table><tbody>' + "".join(
            f'<tr><td class="name">{E_(p["name"])}</td><td class="actions"><form class="inline" method="post" action="delete">'
            f'<input type="hidden" name="id" value="{p["id"]}"><button class="sm danger">Remove</button></form></td></tr>' for p in orphans)
            + '</tbody></table></div>'))
    if any(p.get("status") == "activating" for p in prods):   # follow the activation without a manual reload
        out.append('<script>setTimeout(function(){location.reload()},3000)</script>')
    elif prods:   # check-ins and senders change on their own: refresh just those cells
        out.append(CELLS_JS)
    out.append('<p class="pfoot">SRT feeds listen only while the production is live. Personal pages and invites work on the '
               'Obcell\'s LAN and tailnet (and from anywhere through the tunnel); on the LAN, phones need the Obcell root CA '
               '(see the runbook) to open them without a warning.</p>')
    return page("Crew", "".join(out), top=topbar("Crew", right, home="/"))


CELLS_JS = """<script>setInterval(function(){if(document.hidden)return;fetch("api/cells").then(function(r){return r.ok?r.json():null})
.then(function(d){if(!d)return;for(var k in d.cells){var e=document.querySelector('[data-cell="'+k+'"]');if(e&&e.innerHTML!==d.cells[k])e.innerHTML=d.cells[k]}})
.catch(function(){})},5000)</script>"""


def cells():
    """The parts of the dashboard that change by themselves (check-ins, senders), as HTML by data-cell key."""
    prods = ol_productions() or []
    with db() as con:
        people = con.execute("SELECT * FROM people").fetchall()
        prog = {r["production_id"]: r for r in con.execute("SELECT * FROM program_out")}
        sends = con.execute("SELECT * FROM senders").fetchall()
    sstatus = sender_status() if sends else {}
    out = {}
    for prod in prods:
        pid, live = prod["_id"], prod.get("status") == "active"
        crew = [p for p in people if p["production_id"] == pid]
        ci = checkin(prod, crew, intercom_for(pid, prod))
        out[f"c{pid}"] = checkin_summary(crew, ci)
        out.update({f"p{p['id']}": checkin_cell(ci.get(p["id"], [])) for p in crew})
        rows = [r for r in sends if r["production_id"] == pid]
        feed_on = pid in prog and live and udp_listening(prog[pid]["port"])
        out[f"o{pid}"] = signal_summary(rows, sstatus, live)
        out.update({f"x{r['id']}": sender_cell(r, sstatus, live, feed_on) for r in rows})
    return {"cells": out}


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
    return (f'<p>Pick a line to hear it, then tap the big button to talk. Use headphones. You show up as '
            f'<b>{E_(p["name"])} - remote</b>.</p><div class="talk-lines">{btns}</div>'
            f'<button type="button" id="talk-mic" disabled>Mic off</button>'
            f'<div id="talk-status" class="small muted">Not connected.</div><audio id="talk-audio" autoplay playsinline></audio>'
            f'<script>{TALK_JS}</script>')


def person_sections(host, p, prod, admin=False, public=False):
    """The cards on a person's page (and on the producer's view of it). On their own page they are numbered steps."""
    items = []   # (title HTML, subtitle text, body HTML, section attributes)
    pstatus = (prod or {}).get("status")
    live_note = "" if pstatus == "active" else '<p class="small muted">The production is not live yet; this starts working when it is.</p>'
    if p["ingest"] == "whipenc":
        ready = pstatus == "active" and not admin and encoder_ready(p)
        fields = "".join(field(f"WHIP URL · {lbl}", u) for lbl, u in encoder_urls(p)) + field("Bearer token", p["invite_token"] or "")
        hint = live_note if pstatus != "active" else ("" if ready or admin else '<p class="small muted">Not ready yet: reload this page in a moment.</p>')
        items.append(("Camera feed", "WHIP encoder", (
            f'<p>In OBS (Settings → Stream → Service <b>WHIP</b>) or Larix (Connections → WHIP), use:</p>{fields}'
            '<dl class="kv"><dt>Video</dt><dd>H.264 (baseline/main), Opus audio, keyframe every 1–2 s</dd></dl>'
            f'<div class="row">{expires_txt(p["invite_expires"])}'
            f'{READY_PILL if ready else ""}</div>{hint}'
            '<p class="small muted">Open this page once after the production goes live: that gets your slot ready. If the production '
            'was stopped and started again, the Bearer token is new: copy it into the encoder again.</p>'), ""))
    if p["ingest"] == "whip":
        gu = guest_url(host, p, public)
        guest = p["role"] == "guest"
        if gu:
            items.append(("Join as guest" if guest else "Camera feed", "" if guest else "phone or browser", (
                f'<p>{"Join the production" if guest else "Send your camera from this phone or browser"}. Allow camera and microphone when asked.</p>'
                f'<div class="row"><a class="btn primary lg" href="{E_(gu)}" rel="noopener">Open the {"guest" if guest else "camera"} page</a>'
                f'{expires_txt(p["invite_expires"])}</div>{live_note}'), ""))
        else:
            items.append(("Join as guest" if guest else "Camera feed", "", '<p>The invite is missing; ask the producer to renew it.</p>', ""))
    if p["srt_port"]:
        urls = "".join(field(f"Full URL · {h}", u) for h, u in srt_urls(p))
        items.append(("Camera feed", "SRT", (
            '<p>Send to this address from your encoder (OBS, Larix, hardware encoder) in <b>caller</b> mode:</p>'
            f'<div class="fields2">{field("Host", C["srt_hosts"][0])}{field("Port", str(p["srt_port"]))}</div>{field("Passphrase", p["srt_passphrase"])}'
            '<dl class="kv"><dt>Encryption</dt><dd>AES-128 (key length 16)</dd><dt>Latency</dt><dd>200 ms (raise on bad links)</dd>'
            '<dt>Video</dt><dd>H.264, AAC audio, MPEG-TS</dd></dl>'
            f'<details><summary class="small disc">Full URLs (LAN and tailnet)</summary><div class="stack" style="margin-top:10px">{urls}</div></details>{live_note}'
            + ('<p class="small muted">SRT only reaches the Obcell on its own network or the tailnet. Elsewhere, ask for a WHIP encoder '
               'or phone camera slot.</p>' if public else "")), ""))
    if p["role"] == "staff" and not public:
        h = host if host in C["openlive_names"] else C["openlive_host"]
        items.append(("Open Live Studio", "switching and graphics", (
            '<p>Switching, graphics and the program monitor. Needs the operator login.</p>'
            f'<div><a class="btn" href="https://{E_(h)}:{C["openlive_port"]}/" rel="noopener">Open Studio ↗</a></div>'), ""))
    if p["role"] in ("camera", "staff") and IC and public:
        icp, lines = talk_lines(p)
        if icp and lines and TALK:
            items.append(("Talkback", icp.get("name", ""), talk_panel(p, icp, lines), ' id="talk"'))
        elif icp and lines:
            items.append(("Intercom", "", '<p class="muted">Intercom works on the Obcell\'s own network and the tailnet only.</p>', ""))
        else:
            items.append(("Intercom", "", '<p class="muted">No Intercom production is linked yet.</p>', ""))
    elif p["role"] in ("camera", "staff") and IC:
        ic_id = intercom_for(p["production_id"], prod)
        icp = ic_production(ic_id) if ic_id else None
        if icp and icp.get("lines"):
            base = f'https://{host}:{C["intercom_port"]}/calls?guest=1&lines='
            ref = lambda l: f'{icp["productionId"]}:{l.get("id")}'
            all_lines = f'<a class="btn primary" href="{E_(base + ",".join(ref(l) for l in icp["lines"]))}" rel="noopener">All lines</a>'
            btns = "".join(f'<a class="btn" href="{E_(base + ref(l))}" rel="noopener">{E_(l.get("name", "line"))}</a>' for l in icp["lines"])
            items.append(("Intercom", icp.get("name", ""), (
                f'<p>Join the lines to talk to the team. Enter <b>{E_(p["name"])}</b> as your name the first time.</p>'
                f'<div class="row">{all_lines if len(icp["lines"]) > 1 else ""}{btns}</div>'), ""))
        else:
            items.append(("Intercom", "", '<p class="muted">No Intercom production is linked yet.</p>', ""))
    if C.get("owntracks_url"):
        ot = owntracks_uri(p, host if public else None)
        qr = f'<div class="qr qsm" role="img" aria-label="OwnTracks setup QR code">{qr_svg(ot)}</div>'
        who = f'<b>{E_(p["name"])}</b> ({E_(p["tid"])})'
        if admin:
            body = (f'<p>Install <b>OwnTracks</b> (App Store / Google Play), then scan this code with the phone’s camera. It puts '
                    f'{who} on the production map.</p>{qr}')
        else:
            body = (f'<p>Install <b>OwnTracks</b> (App Store / Google Play), then tap the button on this phone. It puts you on the '
                    f'production map as {who}.</p><div><a class="btn primary lg" href="{E_(ot)}">Set up OwnTracks</a></div>'
                    f'<details><summary class="small disc">On another device? Scan this code with the phone instead</summary>'
                    f'<div style="margin-top:10px">{qr}</div></details>')
        items.append(("Location", "OwnTracks", body, ""))
    return "".join(card(E_(t), b, sub, n=None if admin else i + 1, attrs=a) for i, (t, sub, b, a) in enumerate(items))


READY_PILL = '<span class="pill ok dot">ready: start streaming</span>'


def personal_page(handler, token):
    with db() as con:
        p = con.execute("SELECT * FROM people WHERE token=?", (token,)).fetchone()
    if not p:
        return 404, page("Not found", '<div class="panel empty"><h1>Link not valid</h1><p class="muted">This link was removed or '
                         'mistyped. Ask the producer for a new one.</p></div>', True)
    host, public = host_of(handler), is_public(handler)
    with db() as con:   # the producer's check-in board shows who has opened their page
        con.execute("UPDATE people SET seen=? WHERE id=?", (int(time.time()), p["id"]))
    if p["ingest"] in WHIP_INGESTS and ensure_invites(p["production_id"], only=p["id"]):
        p = person_by_token(token)
    prod = ol_production(p["production_id"])
    head = (f'<header class="hero"><div class="eyebrow">{E_((prod or {}).get("name", "Production"))} {status_pill((prod or {}).get("status"))}</div>'
            f'<h1>Hi {E_(p["name"])}</h1><p class="lead">You are {E_(role_txt(p))} on this production. Keep this page: everything '
            f'you need is here, step by step.</p></header>')
    return 200, page(f'{p["name"]} · crew', head + person_sections(host, p, prod, public=public), True)


def sheet_page(handler, pid):
    """Every personal link of a production as a QR code: show it on a screen or print it, and the crew scan their own."""
    prod = ol_production(pid)
    if not prod:
        return 404, page("Not found", '<div class="panel empty"><h1>Production not found</h1></div>', True)
    base = public_host() or host_of(handler)
    with db() as con:
        people = con.execute("SELECT * FROM people WHERE production_id=? ORDER BY role DESC, name", (pid,)).fetchall()

    def one(p):
        url = f"https://{base}/crew/p/{p['token']}"
        return (f'<div class="panel"><h2>{E_(p["name"])}</h2><div class="small muted">{E_(kind_txt(p))}</div>'
                f'<div class="qr" role="img" aria-label="QR code for {E_(p["name"])}">{qr_svg(url)}</div>'
                '<div class="small muted">Scan with the phone camera</div></div>')
    where = ("They open from any network" + (". The quick tunnel's name changes when it restarts: print this shortly before the show."
                                              if TUNNEL["mode"] == "quick" else ".")
             if public_host() else "They open on the Obcell's LAN and tailnet.")
    name = prod.get("name", pid)
    head = (f'<div class="page-h"><div><div class="eyebrow">Crew links {status_pill(prod.get("status"))}</div><h1>{E_(name)}</h1>'
            f'<p class="lead">Find your name and scan your code: your page has everything you need. {E_(where)}</p></div></div>')
    top = topbar(f'<a href="../">Crew</a> / {E_(name)}', '<button type="button" class="sm" onclick="print()">Print</button>', home="/")
    return 200, page(f'{name} · crew links', head + f'<div class="sheet">{"".join(one(p) for p in people) or "<p>Nobody added yet.</p>"}</div>', top=top)


def admin_person(handler, pid_row, error=""):
    with db() as con:
        p = con.execute("SELECT * FROM people WHERE id=?", (pid_row,)).fetchone()
    if not p:
        return 404, page("Not found", '<div class="panel empty"><h1>Not found</h1><p><a href="../">Back to Crew</a></p></div>', True)
    if p["ingest"] in WHIP_INGESTS and ensure_invites(p["production_id"], only=p["id"]):
        with db() as con:
            p = con.execute("SELECT * FROM people WHERE id=?", (pid_row,)).fetchone()
    host = host_of(handler)
    prod = ol_production(p["production_id"])
    ph = public_host()
    link = f"https://{ph or host}/crew/p/{p['token']}"
    other = field("On the Obcell network or tailnet", f"https://{host}/crew/p/{p['token']}") if ph else ""
    where = ("Works from any network (Cloudflare Tunnel" + (", quick: the name changes when the tunnel restarts" if TUNNEL["mode"] == "quick" else "")
             + ")." if ph else "Works on the Obcell's network and the tailnet.")
    renew = (f'<form class="inline" method="post" action="../renew"><input type="hidden" name="id" value="{p["id"]}">'
             f'<button>Renew invite (7 days)</button></form>') if p["ingest"] in WHIP_INGESTS else ""
    pname = (prod or {}).get("name", "?")
    head = (f'<div class="page-h"><div><div class="eyebrow">{E_(pname)} {status_pill((prod or {}).get("status"))}</div>'
            f'<h1>{E_(p["name"])}</h1><p class="lead">{E_(kind_txt(p))}{" · " + E_(p["mixer_input"]) if p["mixer_input"] else ""}'
            f' · tracker ID {E_(p["tid"])}</p></div></div>')
    share = card("Personal page", (
        f'<div class="share-grid"><div class="qr" role="img" aria-label="QR code for the personal page">{qr_svg(link)}</div>'
        f'<div class="stack">{field("Link to send", link)}<p class="small muted">{E_(where)} Send the link, or let them scan the code.</p>'
        f'{other}<div class="row"><a class="btn" href="{E_(link)}" target="_blank" rel="noopener">Open their page ↗</a>{renew}</div></div></div>'))
    body = head + (f'<div class="err">{E_(error)}</div>' if error else "") + share + person_sections(host, p, prod, admin=True)
    top = topbar(f'<a href="../">Crew</a> / {E_(p["name"])}', '<a class="btn sm ghost" href="/">Portal</a>', home="/")
    return 200, page(f'{p["name"]} · crew', body, top=top)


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
        prog = {r["production_id"]: r for r in con.execute("SELECT * FROM program_out")}
        sends = con.execute("SELECT * FROM senders ORDER BY id").fetchall()
    sstatus = sender_status() if sends else {}
    icps = {str(i.get("productionId")): i.get("name") for i in ic_productions()}
    out = {"openlive_reachable": prods is not None, "tunnel": public_host() if TUNNEL else None,
           "tunnel_mode": TUNNEL["mode"] if TUNNEL else None, "intercom_productions": icps, "productions": []}
    known = set()
    for prod in prods or []:
        pid = prod["_id"]
        known.add(pid)
        ic_id, owned = links.get(pid, (None, 0))
        crew = [p for p in people if p["production_id"] == pid]
        ci = checkin(prod, crew, ic_id or intercom_for(pid, prod))
        live, row = prod.get("status") == "active", prog.get(pid)
        out["productions"].append({
            "id": pid, "name": prod.get("name"), "status": prod.get("status"),
            "intercom": {"id": str(ic_id), "name": icps.get(str(ic_id)), "made_here": bool(owned)} if ic_id else None,
            "people": [{**person_json(p, host, live), "checkin": {name: {"ok": st == "ok", "detail": detail} for name, st, detail in ci.get(p["id"], [])}}
                       for p in crew],
            "program_feed": {"srt_urls": program_urls(row), "on_air": live and udp_listening(row["port"])} if row else None,
            "senders": [{"id": r["id"], "name": r["name"], "kind": r["kind"], "target": r["hint"], "on": bool(r["enabled"]),
                         **({k: v for k, v in ((sstatus or {}).get(str(r["id"])) or {}).items() if k in ("state", "error", "kbps")} if live and r["enabled"] else {})}
                        for r in sends if r["production_id"] == pid]})
    if prods is not None:
        out["people_without_production"] = [person_json(p, host) for p in people if p["production_id"] not in known]
    return out


def summary():
    """Counts for the Crew tile on the Homepage portal (GET /api/summary): no names, links or keys. Check-ins and senders
    count the live productions only."""
    prods = ol_productions()
    if prods is None:
        return {"live": "Open Live down", "checked_in": "–", "sending": "–"}
    live = [p for p in prods if p.get("status") == "active"]
    with db() as con:
        people = con.execute("SELECT * FROM people").fetchall()
        sends = con.execute("SELECT * FROM senders WHERE enabled=1").fetchall()
    done = total = 0
    for prod in live:
        crew = [p for p in people if p["production_id"] == prod["_id"]]
        ci = checkin(prod, crew, intercom_for(prod["_id"], prod))
        total += len(crew)
        done += sum(1 for p in crew if all(st == "ok" for _, st, _ in ci.get(p["id"], [])))
    on = [r for r in sends if r["production_id"] in {p["_id"] for p in live}]
    st = sender_status() if on else {}
    sending = sum(1 for r in on if ((st or {}).get(str(r["id"])) or {}).get("state") == "sending")
    return {"live": f"{len(live)} / {len(prods)}", "checked_in": f"{done} / {total}", "sending": f"{sending} / {len(on)}"}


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
    if action == "sender_add":
        sid = add_sender(form.get("production", ""), form.get("kind", ""), form.get("name", ""), form, form.get("start") == "1")
        return {"sender": sid}
    if action == "sender_on":
        if form.get("on") not in ("1", "0"):
            raise ValueError('"on" is required: 1 (start) or 0 (stop)')
        with db() as con:
            if not con.execute("UPDATE senders SET enabled=? WHERE id=?", (int(form["on"]), int(form.get("id") or 0))).rowcount:
                raise ApiError("sender not found")
        senders_sync()
        return {}
    if action == "sender_delete":
        with db() as con:
            con.execute("DELETE FROM senders WHERE id=?", (int(form.get("id") or 0),))
        senders_sync()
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
            return self.send(403, page("Login required", '<div class="panel empty"><h1>Login required</h1><p class="muted">Sign in through the Obcell portal first.</p></div>', True))
        if path == "/api/state":
            return self.send_json(200, state(host_of(self)))
        if path == "/api/cells":
            return self.send_json(200, cells())
        if path == "/api/summary":
            return self.send_json(200, summary())
        m = re.fullmatch(r"/sheet/([A-Za-z0-9_-]{1,80})/?", path)
        if m:
            code, body = sheet_page(self, m.group(1))
            return self.send(code, body)
        if path in ("/", ""):
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            return self.send(200, admin_page(self, qs.get("error", [""])[0], qs.get("notes", [""])[0]))
        m = re.fullmatch(r"/person/(\d+)/?", path)
        if m:
            err = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("error", [""])[0]
            code, body = admin_person(self, int(m.group(1)), err)
            return self.send(code, body)
        self.send(404, page("Not found", '<div class="panel empty"><h1>Not found</h1><p class="muted">Nothing lives at this address.</p></div>', True))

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
    threading.Thread(target=sync_loop, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", int(C["port"])), Handler).serve_forever()

"""Unit tests for the pure parts of roles/crew/files/crew.py.  Run: python3 -m unittest discover -s tests/unit"""
import importlib.util
import json
import os
import pathlib
import tempfile
import unittest

_dir = tempfile.mkdtemp()
_cfg = os.path.join(_dir, "config.json")
with open(_cfg, "w") as f:
    json.dump({"db": os.path.join(_dir, "crew.db"), "openlive_api": "http://127.0.0.1:9/api/v1", "intercom_api": None,
               "openlive_host": "obcell.local", "openlive_names": ["obcell.local", "obcell.example.ts.net"],
               "openlive_port": 7443, "hosts": ["obcell.local", "10.0.0.5"], "default_host": "obcell.local",
               "origins": [], "srt_hosts": ["10.0.0.5"], "srt_ports": [9010, 9049], "port": 0}, f)
os.environ["CREW_CONFIG"] = _cfg
_path = pathlib.Path(__file__).resolve().parents[2] / "roles" / "crew" / "files" / "crew.py"
_spec = importlib.util.spec_from_file_location("crew", _path)
crew = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(crew)


class Roster(unittest.TestCase):
    def test_roles(self):
        r = crew.parse_roster("Kari Nordmann, guest\nOla, camera\nPer, Camera  Phone, PO\n\nAnne Berg, Director\nTor\n")
        self.assertEqual([(p["name"], p["role"], p["ingest"], p["position"], p["tid"]) for p in r], [
            ("Kari Nordmann", "guest", "whip", "", ""),
            ("Ola", "camera", "srt", "", ""),
            ("Per", "camera", "whip", "", "PO"),
            ("Anne Berg", "staff", "none", "Director", ""),
            ("Tor", "staff", "none", "Crew", ""),
        ])
        self.assertEqual([p["line"] for p in r], [1, 2, 3, 5, 6])

    def test_separators(self):
        r = crew.parse_roster("A;guest\nB\tsrt")
        self.assertEqual([(p["role"], p["ingest"]) for p in r], [("guest", "whip"), ("camera", "srt")])

    def test_encoder(self):
        r = crew.parse_roster("Eva, encoder\nOle, OBS\nLiv, larix")
        self.assertEqual({(p["role"], p["ingest"]) for p in r}, {("camera", "whipenc")})

    def test_limit(self):
        with self.assertRaises(crew.ApiError):
            crew.parse_roster("\n".join(f"P{i}, guest" for i in range(61)))

class TalkRevocation(unittest.TestCase):
    """Removing a person ends their talkback at once, including a session still being set up (issue #6)."""
    OFFER = "v=0\r\n"

    def setUp(self):
        crew.init_db()
        self.calls, self.n = [], 0
        self.saved = (crew.api, crew.talk_lines, crew.TALK)
        self.on_create = None
        crew.TALK = "http://talk"
        crew.talk_lines = lambda p: ({"productionId": 7}, [{"id": 1, "name": "Talkback"}])

        def fake_api(base, method, path, body=None, **kw):
            self.calls.append((method, path))
            if base == crew.TALK and method == "POST":
                self.n += 1
                if self.on_create:
                    self.on_create()
                return {"id": f"s{self.n}", "sdp": "v=0"}
            if base == crew.TALK and method == "GET":
                if self.bridge_live is None:
                    raise crew.ApiError("bridge down")
                return {"sessions": [{"id": sid} for sid in self.bridge_live]}
            return None
        crew.api = fake_api
        self.bridge_live = []
        with crew.db() as con:
            con.execute("DELETE FROM talks")
            con.execute("DELETE FROM people")
            cur = con.execute("INSERT INTO people (token,name,tid,role,ingest,production_id,created) "
                              "VALUES ('tok','Ann','AN','camera','srt','prod-1',0)")
            self.pid = cur.lastrowid

    def tearDown(self):
        crew.api, crew.talk_lines, crew.TALK = self.saved

    def start(self):
        return crew.talk_start("tok", {"line": "1", "sdp": self.OFFER})

    def closed(self):
        return [path for method, path in self.calls if method == "DELETE" and path.startswith("/sessions/")]

    def test_delete_ends_active_sessions(self):
        self.assertEqual(self.start()[0], 201)
        self.assertEqual(self.start()[0], 201)
        self.assertEqual(crew.delete_person(self.pid), [])
        self.assertEqual(sorted(self.closed()), ["/sessions/s1", "/sessions/s2"])
        with crew.db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM talks").fetchone()[0], 0)

    def test_delete_while_session_is_being_set_up(self):
        # the person is removed while the bridge is still connecting: the new session must be closed, not registered
        self.on_create = lambda: crew.delete_person(self.pid)
        code, body = self.start()
        self.assertEqual(code, 404, body)
        self.assertEqual(self.closed(), ["/sessions/s1"])
        with crew.db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM talks").fetchone()[0], 0)

    def test_sessions_survive_a_crew_restart(self):
        # sessions are in the database, so a restart (every deploy) doesn't lose track of them
        self.assertEqual(self.start()[0], 201)
        self.bridge_live = ["s1"]
        crew.prune_talks()
        crew.delete_person(self.pid)
        self.assertEqual(self.closed(), ["/sessions/s1"])

    def test_dead_sessions_dont_block_the_link(self):
        # three tabs closed without hanging up: the bridge ended them, so a fourth call must still work (F3)
        for _ in range(3):
            self.assertEqual(self.start()[0], 201)
        self.bridge_live = []
        self.assertEqual(self.start()[0], 201)
        with crew.db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM talks").fetchone()[0], 1)

    def test_limit_holds_if_the_bridge_cant_be_asked(self):
        for _ in range(3):
            self.assertEqual(self.start()[0], 201)
        self.bridge_live = None   # GET /status fails
        self.assertEqual(self.start()[0], 429)

    def test_prune_forgets_sessions_the_bridge_lost(self):
        self.assertEqual(self.start()[0], 201)
        crew.prune_talks()   # the bridge restarted and has none
        with crew.db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM talks").fetchone()[0], 0)

    def test_limit_and_stop(self):
        for _ in range(3):
            self.assertEqual(self.start()[0], 201)
        self.bridge_live = ["s1", "s2", "s3"]   # all three really open on the bridge
        self.assertEqual(self.start()[0], 429)
        self.assertEqual(crew.talk_stop("other", "s1")[0], 404)
        self.assertEqual(crew.talk_stop("tok", "s1")[0], 200)
        self.assertEqual(self.start()[0], 201)


class Helpers(unittest.TestCase):
    def test_openlive_fwd(self):
        self.assertEqual(crew.openlive_fwd("obcell.example.ts.net")["X-Forwarded-Host"], "obcell.example.ts.net:7443")
        self.assertEqual(crew.openlive_fwd("10.0.0.5")["X-Forwarded-Host"], "obcell.local:7443")   # not a TRUSTED_HOST

    def test_js_confirm_escapes(self):
        out = crew.js_confirm("Remove O'Brien \"x\" </script>?")
        self.assertNotIn("'", out)
        self.assertNotIn('"', out)
        self.assertNotIn("<", out)

    def test_public_host_without_tunnel(self):
        self.assertIsNone(crew.public_host())
        self.assertEqual(crew.ice_servers(), crew.STUN)

    def test_owntracks_public_url(self):
        p = {"name": "Kari Nordmann", "tid": "KN"}
        crew.C["owntracks_url"], crew.C["owntracks_pub_path"] = "https://10.0.0.5:2443/pub/secret", "/pub/secret"
        import base64, urllib.parse
        def url(uri):
            return json.loads(base64.b64decode(urllib.parse.unquote(uri.split("inline=")[1])))["url"]
        self.assertEqual(url(crew.owntracks_uri(p)), "https://10.0.0.5:2443/pub/secret")
        self.assertEqual(url(crew.owntracks_uri(p, "x.trycloudflare.com")), "https://x.trycloudflare.com/pub/secret")

    def test_talk_path(self):
        tok = "A" * 32
        self.assertEqual(crew.TALK_PATH.fullmatch(f"/p/{tok}/talk/config").groups(), (tok, "config"))
        self.assertEqual(crew.TALK_PATH.fullmatch(f"/p/{tok}/talk").groups(), (tok, None))
        self.assertEqual(crew.TALK_PATH.fullmatch(f"/p/{tok}/talk/0123456789abcdef").groups(), (tok, "0123456789abcdef"))
        self.assertIsNone(crew.TALK_PATH.fullmatch(f"/p/{tok}/talk/../x"))

    def test_initials(self):
        self.assertEqual(crew.initials("Kari Nordmann"), "KN")
        self.assertEqual(crew.initials("ola"), "OL")

class LiveNeedsOn(unittest.TestCase):
    """POST /api/live without "on" used to stop the production (testplan F4)."""
    def test_on_is_required(self):
        calls = []
        saved = crew.set_live
        crew.set_live = lambda pid, on, host: calls.append(on)
        try:
            for form in ({"production": "p"}, {"production": "p", "live": "1"}, {"production": "p", "on": "yes"}):
                with self.assertRaises(ValueError):
                    crew.run_action("live", form, "h")
            crew.run_action("live", {"production": "p", "on": "1"}, "h")
            crew.run_action("live", {"production": "p", "on": "0"}, "h")
        finally:
            crew.set_live = saved
        self.assertEqual(calls, [True, False])


class ReferrerPolicy(unittest.TestCase):
    """no-referrer makes browsers send "Origin: null" on POSTs, which the Origin checks refuse (every dashboard form
    and talk call failed). same-origin keeps tokens in page URLs away from other sites and keeps the Origin header."""
    def test_page_meta(self):
        html = crew.page("t", "b")
        self.assertIn('<meta name="referrer" content="same-origin">', html)
        self.assertNotIn("no-referrer", html)

    def test_header(self):
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        srv = ThreadingHTTPServer(("127.0.0.1", 0), crew.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            try:
                r = urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/nope", timeout=5)
            except urllib.error.HTTPError as e:
                r = e
            self.assertEqual(r.headers.get("Referrer-Policy"), "same-origin")
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()


class SignalOut(unittest.TestCase):
    """Senders: destinations are checked and their keys never shown; the senders container gets only what should run."""

    def setUp(self):
        crew.init_db()
        self.saved = (crew.api, crew.SENDERS, crew.ol_productions, crew.ol_production)
        self.put = []
        crew.SENDERS = "http://senders"
        self.prods = [{"_id": "prod-1", "name": "Show", "status": "active"}]
        crew.ol_productions = lambda: self.prods
        crew.ol_production = lambda pid: next((p for p in self.prods if p["_id"] == pid), None)

        def fake_api(base, method, path, body=None, **kw):
            if base == crew.SENDERS and method == "PUT":
                self.put.append(body["senders"])
                return {"senders": [{"id": s["id"], "state": "sending", "kbps": 4200} for s in body["senders"]]}
            if base == crew.SENDERS:
                return {"senders": []}
            return None
        crew.api = fake_api
        with crew.db() as con:
            con.execute("DELETE FROM senders")
            con.execute("DELETE FROM program_out")
            con.execute("INSERT INTO program_out VALUES ('prod-1', 'output-1', 9049, 'p4ssphrase0123456789')")

    def tearDown(self):
        crew.api, crew.SENDERS, crew.ol_productions, crew.ol_production = self.saved

    def test_youtube(self):
        dest, fmt, hint = crew.sender_dest("youtube", {"key": "abcd-efgh-ijkl-mnop"})
        self.assertEqual((dest, fmt), ("rtmps://a.rtmp.youtube.com/live2/abcd-efgh-ijkl-mnop", "flv"))
        self.assertNotIn("abcd-efgh-ijkl", hint)
        for bad in ("", "has space", "a/b", "x" * 200):
            with self.assertRaises(crew.ApiError):
                crew.sender_dest("youtube", {"key": bad})

    def test_rtmp(self):
        dest, fmt, hint = crew.sender_dest("rtmp", {"url": "rtmps://live.example.com:443/app/", "key": "s3cret-key"})
        self.assertEqual((dest, fmt), ("rtmps://live.example.com:443/app/s3cret-key", "flv"))
        self.assertEqual(hint, "live.example.com · key …-key")
        for bad in ("http://x/app", "rtmp://", "rtmp://ho st/app", "file:///etc/passwd"):
            with self.assertRaises(crew.ApiError):
                crew.sender_dest("rtmp", {"url": bad})

    def test_srt(self):
        dest, fmt, hint = crew.sender_dest("srt", {"url": "srt://rx.example.com:9000", "passphrase": "0123456789ab"})
        self.assertEqual(fmt, "mpegts")
        self.assertEqual(dest, "srt://rx.example.com:9000?mode=caller&latency=500000&passphrase=0123456789ab&pbkeylen=16")
        self.assertEqual(hint, "rx.example.com:9000 · encrypted · 500 ms")
        # a pasted URL keeps its passphrase, stream id and latency (microseconds, as ffmpeg and Strom write it)
        dest, _, _ = crew.sender_dest("srt", {"url": "srt://10.0.0.9:9000?passphrase=abcdefghijk&streamid=cam1&latency=200000"})
        self.assertEqual(dest, "srt://10.0.0.9:9000?mode=caller&latency=200000&passphrase=abcdefghijk&pbkeylen=16&streamid=cam1")
        for form in ({"url": "srt://rx:abc"}, {"url": "udp://rx:9000"}, {"url": "srt://rx:9000", "passphrase": "short"}):
            with self.assertRaises(crew.ApiError):
                crew.sender_dest("srt", form)
        with self.assertRaises(crew.ApiError):
            crew.sender_dest("ftp", {})

    def test_sync_sends_only_switched_on_senders_of_live_productions(self):
        on = crew.add_sender("prod-1", "youtube", "", {"key": "abcd-efgh"}, True)
        crew.add_sender("prod-1", "srt", "Broadcaster", {"url": "srt://rx.example.com:9000"}, False)
        spec = self.put[-1]
        self.assertEqual([s["id"] for s in spec], [str(on)])
        self.assertEqual(spec[0]["format"], "flv")
        self.assertTrue(spec[0]["source"].startswith("srt://127.0.0.1:9049?mode=caller&passphrase=p4ssphrase"))
        self.prods[0]["status"] = "inactive"
        crew.senders_sync()
        self.assertEqual(self.put[-1], [])

    def test_open_live_down_leaves_senders_alone(self):
        crew.add_sender("prod-1", "youtube", "", {"key": "abcd-efgh"}, True)
        n = len(self.put)
        crew.ol_productions = lambda: None
        crew.senders_sync()
        self.assertEqual(len(self.put), n)

    def test_actions_and_state_hide_the_key(self):
        crew.run_action("sender_add", {"production": "prod-1", "kind": "youtube", "key": "zzzz-yyyy-xxxx", "start": "1"}, "h")
        with crew.db() as con:
            sid = con.execute("SELECT id FROM senders").fetchone()[0]
        with self.assertRaises(ValueError):
            crew.run_action("sender_on", {"id": str(sid)}, "h")   # like live: "on" must be explicit
        crew.run_action("sender_on", {"id": str(sid), "on": "0"}, "h")
        self.assertEqual(self.put[-1], [])
        row = crew.db().execute("SELECT * FROM senders").fetchone()
        html = crew.signal_panel(self.prods[0], crew.db().execute("SELECT * FROM program_out").fetchone(), [row], {})
        self.assertNotIn("zzzz-yyyy", html)
        self.assertIn("key …xxxx", html)
        crew.run_action("sender_delete", {"id": str(sid)}, "h")
        self.assertIsNone(crew.db().execute("SELECT * FROM senders").fetchone())

    def test_limit(self):
        for i in range(8):
            crew.add_sender("prod-1", "youtube", f"Y{i}", {"key": f"key-{i}-abcd"}, False)
        with self.assertRaises(crew.ApiError):
            crew.add_sender("prod-1", "youtube", "one more", {"key": "key-x-abcd"}, False)

    def test_sender_cell(self):
        row = {"id": 3, "enabled": 1}
        self.assertIn("sending · 4200 kb/s", crew.sender_cell(row, {"3": {"state": "sending", "kbps": 4200}}, True, True))
        self.assertIn("waiting for go-live", crew.sender_cell(row, {}, False, False))
        self.assertIn("not answering", crew.sender_cell(row, None, True, True))
        cell = crew.sender_cell(row, {"3": {"state": "retrying", "error": "Connection refused"}}, True, False)
        self.assertIn("Stop, then Go live", cell)   # the feed isn't in the flow: that's the reason, not the ffmpeg error
        self.assertIn("off", crew.sender_cell({"id": 3, "enabled": 0}, {}, True, True))


class UdpListening(unittest.TestCase):
    def test_reads_proc_net_udp(self):
        f = os.path.join(_dir, "udp")
        with open(f, "w") as fh:
            fh.write("  sl  local_address rem_address   st\n   7: 00000000:2369 00000000:0000 07 00000000:00000000\n")
        real_open = open
        crew.open = lambda name, *a, **k: real_open(f if name.startswith("/proc/net/udp") else name, *a, **k)
        try:
            self.assertTrue(crew.udp_listening(0x2369))
            self.assertFalse(crew.udp_listening(9010))
        finally:
            del crew.open


class CheckIn(unittest.TestCase):
    """The producer's check-in board: page opened, feed sending, on Intercom, on the map; only the checks that apply."""

    def setUp(self):
        crew.init_db()
        self.saved = (crew.api, crew.IC, crew.OT_API, crew.ic_production)
        crew.IC, crew.OT_API = "http://ic", "http://ot"
        now = crew.time.time()
        crew.ic_production = lambda iid: {"lines": [{"participants": [{"name": "Ola  Hansen - remote", "isActive": True},
                                                                       {"name": "Gone", "isActive": False}]}]}

        def fake_api(base, method, path, body=None, **kw):
            if path.endswith("/guests"):
                return [{"inviteId": "inv-k", "state": "on-air"}, {"inviteId": "inv-p", "state": "joined"}, {"inviteId": "inv-x", "state": "left"}]
            if base == crew.OT_API:
                return [{"username": "ola-hansen", "tst": now - 60}, {"username": "per", "tst": now - 7200}]
            return None
        crew.api = fake_api
        with crew.db() as con:
            con.execute("DELETE FROM people")
            for name, role, ingest, inv, seen in (("Kari", "guest", "whip", "inv-k", 1), ("Per", "camera", "whip", "inv-p", None),
                                                  ("Ola Hansen", "staff", "none", None, 1), ("Sven", "camera", "srt", None, None)):
                con.execute("INSERT INTO people (token,name,tid,role,ingest,production_id,invite_id,seen,created) VALUES (?,?,?,?,?,?,?,?,0)",
                            (f"t-{name}", name, "XX", role, ingest, "prod-1", inv, seen))
            self.people = {p["name"]: p for p in con.execute("SELECT * FROM people")}

    def tearDown(self):
        crew.api, crew.IC, crew.OT_API, crew.ic_production = self.saved

    def states(self, ci, name):
        return {c: st for c, st, _ in ci[self.people[name]["id"]]}

    def test_checks(self):
        ci = crew.checkin({"_id": "prod-1", "status": "active"}, list(self.people.values()), "12")
        self.assertEqual(self.states(ci, "Kari"), {"page": "ok", "feed": "ok", "map": ""})          # guests: no Intercom
        self.assertEqual(self.states(ci, "Per"), {"page": "", "feed": "ok", "intercom": "", "map": "warn"})   # joined = arriving
        self.assertEqual(self.states(ci, "Ola Hansen"), {"page": "ok", "intercom": "ok", "map": "ok"})   # "- remote": talk bridge
        self.assertEqual(self.states(ci, "Sven"), {"page": "", "intercom": "", "map": ""})         # SRT feed: Studio shows it
        self.assertIn("1/4 checked in", crew.checkin_summary(list(self.people.values()), ci))
        self.assertEqual(ci[self.people["Kari"]["id"]][1][2], "on air")

    def test_summary(self):
        saved = (crew.ol_productions, crew.intercom_for)
        crew.ol_productions = lambda: [{"_id": "prod-1", "status": "active"}, {"_id": "prod-2", "status": "inactive"}]
        crew.intercom_for = lambda pid, prod=None: "12"
        with crew.db() as con:
            con.execute("DELETE FROM senders")
        try:
            self.assertEqual(crew.summary(), {"live": "1 / 2", "checked_in": "1 / 4", "sending": "0 / 0"})
            crew.ol_productions = lambda: None
            self.assertEqual(crew.summary()["live"], "Open Live down")
        finally:
            crew.ol_productions, crew.intercom_for = saved

    def test_not_live(self):
        ci = crew.checkin({"_id": "prod-1", "status": "inactive"}, [self.people["Kari"]], None)
        self.assertEqual(ci[self.people["Kari"]["id"]][1], ("feed", "", "no feed: the production is not live"))

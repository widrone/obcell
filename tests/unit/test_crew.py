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

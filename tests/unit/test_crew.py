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

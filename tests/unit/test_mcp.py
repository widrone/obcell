"""Unit tests for roles/mcp/files/obcell_mcp.py (protocol and guards, no services).  Run: python3 -m unittest discover -s tests/unit"""
import importlib.util
import json
import os
import pathlib
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

_dir = tempfile.mkdtemp()
_cfg = os.path.join(_dir, "mcp.json")
with open(_cfg, "w") as f:
    json.dump({"name": "obcell", "cell": "n40 (2350 MHz)", "port": 0, "token": "t0ken-abc", "read_only": False,
               "origins": ["https://obcell.local"], "origin": "https://obcell.local", "obcell_cli": "/bin/false",
               "stacks": ["openlive", "intercom", "monitoring"], "prometheus": "http://127.0.0.1:9",
               "control": "http://127.0.0.1:9", "radio": "http://127.0.0.1:9", "crew": "http://127.0.0.1:9"}, f)
os.environ["OBCELL_MCP_CONFIG"] = _cfg
_path = pathlib.Path(__file__).resolve().parents[2] / "roles" / "mcp" / "files" / "obcell_mcp.py"
_spec = importlib.util.spec_from_file_location("obcell_mcp", _path)
mcp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mcp)


def rpc(method, params=None, mid=1):
    return mcp.handle({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}, "test")


class Protocol(unittest.TestCase):
    def test_initialize(self):
        r = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}})["result"]
        self.assertEqual(r["protocolVersion"], "2025-06-18")
        self.assertIn("tools", r["capabilities"])
        self.assertEqual(rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"], mcp.VERSIONS[0])

    def test_notification_gets_no_reply(self):
        self.assertIsNone(mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, "test"))

    def test_tools_and_never_on_air(self):
        names = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
        self.assertIn("cell_off_air", names)
        self.assertFalse({n for n in names if "on_air" in n or "onair" in n})
        for t in rpc("tools/list")["result"]["tools"]:
            self.assertEqual(t["inputSchema"]["type"], "object")

    def test_read_only(self):
        mcp.C["read_only"] = True
        try:
            tools = rpc("tools/list")["result"]["tools"]
            self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))
            self.assertIn("error", rpc("tools/call", {"name": "cell_off_air", "arguments": {}}))
        finally:
            mcp.C["read_only"] = False

    def test_unknown(self):
        self.assertEqual(rpc("tools/call", {"name": "nope"})["error"]["code"], -32602)
        self.assertEqual(rpc("bogus/method")["error"]["code"], -32601)

    def test_arguments_checked_before_anything_runs(self):
        bad = [("set_production_live", {"production": "p1"}),               # missing "live" must not mean "stop"
               ("set_production_live", {"production": "p1", "live": "false"}),   # a string must not mean "go live"
               ("add_person", {"production": "p", "name": "A", "role": "boss"}),
               ("remove_person", {"person_id": True}),
               ("set_sender", {"sender_id": 1}),                     # missing "on" must not mean "stop"
               ("set_sender", {"sender_id": "1", "on": True}),
               ("quick_production", {"name": "x", "people": [1, 2]}),
               ("cell_status", {"extra": 1}),
               ("cell_status", [1])]
        for name, args in bad:
            r = rpc("tools/call", {"name": name, "arguments": args})
            self.assertEqual(r.get("error", {}).get("code"), -32602, (name, args, r))

    def test_bad_params_are_errors_not_crashes(self):
        self.assertEqual(rpc("initialize", [1])["error"]["code"], -32602)
        self.assertEqual(mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": [1]}, "t")["error"]["code"], -32602)
        self.assertEqual(rpc("tools/call", {"name": ["x"]})["error"]["code"], -32602)
        self.assertEqual(mcp.safe_handle("not an object", "t")["error"]["code"], -32600)

    def test_no_cli_tools_without_passwordless_sudo(self):
        mcp.C["cli_sudo"] = False
        try:
            names = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
            self.assertFalse(names & mcp.CLI_TOOLS)
            self.assertIn("list_productions", names)
            self.assertIn("error", rpc("tools/call", {"name": "get_logs", "arguments": {"name": "gnb"}}))
        finally:
            mcp.C["cli_sudo"] = True

    def test_tool_errors_are_results(self):
        r = rpc("tools/call", {"name": "get_logs", "arguments": {"name": "-f; rm -rf /"}})["result"]
        self.assertTrue(r["isError"])
        r = rpc("tools/call", {"name": "restart_service", "arguments": {"stack": "../etc"}})["result"]
        self.assertTrue(r["isError"])


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), mcp.Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}/mcp"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def post(self, body, headers):
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_token(self):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(self.post(msg, {})[0], 401)
        self.assertEqual(self.post(msg, {"Authorization": "Bearer wrong"})[0], 401)
        code, body = self.post(msg, {"Authorization": "Bearer t0ken-abc"})
        self.assertEqual((code, json.loads(body)["result"]), (200, {}))

    def test_keepalive_after_401(self):
        """A refused request's body must not leak into the next request on the same connection (Caddy reuses them)."""
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=5)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        c.request("POST", "/mcp", body, {"Content-Type": "application/json"})
        r = c.getresponse(); r.read()
        self.assertEqual(r.status, 401)
        c.request("POST", "/mcp", body, {"Content-Type": "application/json", "Authorization": "Bearer t0ken-abc"})
        r = c.getresponse()
        self.assertEqual((r.status, json.loads(r.read())["result"]), (200, {}))
        c.close()

    def test_origin(self):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(self.post(msg, {"Authorization": "Bearer t0ken-abc", "Origin": "https://evil.example"})[0], 403)

    def test_notification_202(self):
        code, _ = self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}, {"Authorization": "Bearer t0ken-abc"})
        self.assertEqual(code, 202)


if __name__ == "__main__":
    unittest.main()

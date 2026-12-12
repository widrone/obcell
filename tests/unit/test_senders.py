"""Unit tests for roles/openlive/files/senders/senders.py, with a fake ffmpeg.  Run: python3 -m unittest discover -s tests/unit"""
import importlib.util
import json
import os
import pathlib
import stat
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

_dir = tempfile.mkdtemp()
_fake = os.path.join(_dir, "ffmpeg")
# Prints two -progress blocks (nothing sent, then sending) and keeps running, unless the destination says "fail".
with open(_fake, "w") as f:
    f.write("""#!/bin/sh
for a; do last=$a; done
case "$last" in *fail*) echo "[tls] Error in the push function: $last" >&2; echo "Error opening output $last: I/O error" >&2; exit 1;; esac
printf 'total_size=0\\nprogress=continue\\n'
sleep 0.2
printf 'fps=30.00\\nbitrate=4512.3kbits/s\\ntotal_size=900000\\nprogress=continue\\n'
exec sleep 30
""")
os.chmod(_fake, os.stat(_fake).st_mode | stat.S_IEXEC)
os.environ["FFMPEG"] = _fake
_path = pathlib.Path(__file__).resolve().parents[2] / "roles" / "openlive" / "files" / "senders" / "senders.py"
_spec = importlib.util.spec_from_file_location("senders", _path)
senders = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(senders)

SRC = "srt://127.0.0.1:9049?mode=caller&passphrase=0123456789abcdef&latency=200000"


def spec(sid, dest="rtmps://a.rtmp.youtube.com/live2/secret-key", fmt="flv"):
    return {"id": sid, "source": SRC, "dest": dest, "format": fmt}


def wait_for(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


class Checks(unittest.TestCase):
    def test_check(self):
        self.assertEqual(senders.check(spec("7")), spec("7"))
        senders.check(spec("8", "srt://rx.example.com:9000?mode=caller", "mpegts"))
        for bad in (spec("x y"), spec("7", fmt="mp4"), spec("7", "srt://rx:9000"), spec("7", "rtmp://a b/c"),
                    {**spec("7"), "source": "file:///etc/passwd"}, {**spec("7"), "source": "srt://10.0.0.9:9000"}, "nope"):
            with self.assertRaises(ValueError):
                senders.check(bad)

    def test_redact(self):
        dest = "rtmps://a.rtmp.youtube.com/live2/secret-key"
        line = senders.redact(f"Error opening output {dest}: I/O error; input {SRC}", SRC, dest)
        self.assertEqual(line, "Error opening output <destination>: I/O error; input <program>")
        self.assertNotIn("abc", senders.redact("srt://other:1?passphrase=abcdefghij x"))

    def test_command(self):
        cmd = senders.command(SRC, "rtmps://h/app/k", "flv")
        self.assertEqual(cmd[-1], "rtmps://h/app/k")
        self.assertIn("copy", cmd)          # remux only: no re-encode on the box
        self.assertIn("no_duration_filesize", cmd)
        self.assertNotIn("no_duration_filesize", senders.command(SRC, "srt://h:1", "mpegts"))


class Supervisor(unittest.TestCase):
    def tearDown(self):
        senders.apply([])

    def test_sending_then_stop(self):
        senders.apply([spec("a")])
        self.assertTrue(wait_for(lambda: senders.status()["senders"][0]["state"] == "sending"))
        st = senders.status()["senders"][0]
        self.assertEqual((st["kbps"], st["fps"]), (4512, 30))
        proc = senders.SENDERS["a"].proc
        senders.apply([])
        self.assertEqual(senders.status(), {"senders": []})
        self.assertIsNotNone(proc.poll())   # ffmpeg is gone, not orphaned

    def test_failing_destination_retries_alone(self):
        senders.BACKOFF = (0.2,)
        senders.apply([spec("ok"), spec("bad", "rtmps://fail.example.com/app/secret-key")])
        self.assertTrue(wait_for(lambda: senders.SENDERS["bad"].restarts >= 2))
        st = {s["id"]: s for s in senders.status()["senders"]}
        self.assertEqual(st["ok"]["state"], "sending")
        self.assertEqual(st["bad"]["state"] in ("retrying", "connecting"), True)
        self.assertIn("<destination>", st["bad"]["error"])
        self.assertNotIn("secret-key", json.dumps(st))

    def test_changed_spec_restarts(self):
        senders.apply([spec("a")])
        first = senders.SENDERS["a"]
        senders.apply([spec("a")])
        self.assertIs(senders.SENDERS["a"], first)
        senders.apply([spec("a", "rtmps://other.example.com/app/k2")])
        self.assertIsNot(senders.SENDERS["a"], first)


class Http(unittest.TestCase):
    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), senders.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        senders.apply([])
        self.srv.shutdown()
        self.srv.server_close()

    def put(self, body):
        req = urllib.request.Request(self.base + "/senders", data=json.dumps(body).encode(), method="PUT")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_put_and_status(self):
        code, out = self.put({"senders": [spec("h1")]})
        self.assertEqual((code, [s["id"] for s in out["senders"]]), (200, ["h1"]))
        with urllib.request.urlopen(self.base + "/status") as r:
            self.assertNotIn("secret-key", r.read().decode())
        self.assertEqual(self.put({"nope": 1})[0], 400)
        self.assertEqual(self.put({"senders": [spec("h1", "http://x")]})[0], 400)
        self.assertEqual(list(senders.SENDERS), ["h1"])   # a bad request changes nothing


if __name__ == "__main__":
    unittest.main()

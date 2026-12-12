"""Senders: push a production's program feed out of the Obcell, one ffmpeg per destination (YouTube, RTMP(S), SRT).

Why a separate service: Strom's own RTMP output is part of the production's pipeline, and when the platform drops the
connection the whole pipeline stops (program, multiview, every other output). Here each destination is its own ffmpeg
that pulls the program feed (Open Live's SRT listener output, which survives callers coming and going) and pushes a
copy, remuxed and not re-encoded. A destination that fails only stops its own ffmpeg, which is retried with backoff.

The crew service is the only caller and holds the configuration (stream keys stay in its database); this service keeps
nothing on disk. It listens on 127.0.0.1 only:
  PUT /senders   {"senders": [{"id": "7", "source": "srt://127.0.0.1:9049?...", "dest": "rtmps://...", "format": "flv"}]}
                 the complete wanted set: new ones start, missing ones stop, changed ones restart
  GET /status    {"senders": [{"id", "state", "since", "restarts", "error", "kbps", "fps"}]}   (never the URLs)
States: connecting (ffmpeg started, nothing sent yet), sending, retrying (ffmpeg exited; see error).
"""
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("SENDERS_PORT", "9108"))
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
FORMATS = ("flv", "mpegts")
SCHEMES = {"flv": ("rtmp://", "rtmps://"), "mpegts": ("srt://",)}
BACKOFF = (2, 5, 10, 20, 30)


def redact(text, *urls):
    """Error lines from ffmpeg quote the URLs, which hold stream keys and passphrases."""
    for u, name in zip(urls, ("<program>", "<destination>")):
        if u:
            text = text.replace(u, name)
    text = re.sub(r"(rtmps?|srt)://\S+", r"\1://…", text)
    return re.sub(r"(passphrase|streamid|key)=[^&\s]*", r"\1=…", text)


def command(source, dest, fmt):
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats", "-progress", "pipe:1",
           "-rw_timeout", "10000000", "-i", source, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", fmt]
    if fmt == "flv":
        cmd += ["-flvflags", "no_duration_filesize"]
    return cmd + [dest]


class Sender:
    def __init__(self, spec):
        self.spec = spec
        self.state, self.since, self.restarts, self.error = "connecting", time.time(), 0, ""
        self.kbps = self.fps = None
        self.proc = None
        self.stopped = threading.Event()
        threading.Thread(target=self.run, daemon=True).start()

    def status(self):
        return {"id": self.spec["id"], "state": self.state, "since": int(self.since), "restarts": self.restarts,
                "error": self.error, "kbps": self.kbps, "fps": self.fps}

    def set_state(self, state):
        if state != self.state:
            self.state, self.since = state, time.time()
            print(f"{time.strftime('%F %T')} sender {self.spec['id']}: {state}" + (f" ({self.error})" if state == "retrying" else ""),
                  flush=True)

    def run(self):
        fails = 0
        while not self.stopped.is_set():
            self.set_state("connecting")
            self.kbps = self.fps = None
            started = time.time()
            try:
                self.proc = subprocess.Popen(command(self.spec["source"], self.spec["dest"], self.spec["format"]),
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            except OSError as e:
                self.error = f"ffmpeg did not start: {e}"
                self.set_state("retrying")
                self.stopped.wait(30)
                continue
            if self.stopped.is_set():   # stop() ran while this one was starting
                self.proc.terminate()
            errors = []
            reader = threading.Thread(target=self.read_errors, args=(self.proc, errors), daemon=True)
            reader.start()
            self.read_progress(self.proc)
            code = self.proc.wait()
            reader.join(2)
            self.proc.stdout.close()
            self.proc.stderr.close()
            if self.stopped.is_set():
                break
            self.restarts += 1
            last = [l for l in errors if l.strip()][-2:]
            self.error = redact(" / ".join(last), self.spec["source"], self.spec["dest"])[:300] or f"ffmpeg exited ({code})"
            self.set_state("retrying")
            fails = 0 if time.time() - started > 60 else fails + 1   # a long run resets the backoff
            self.stopped.wait(BACKOFF[min(fails, len(BACKOFF) - 1)])

    def read_progress(self, proc):
        """ffmpeg -progress: key=value lines, a block per ~0.5 s ending in progress=continue."""
        block = {}
        for line in proc.stdout:
            k, _, v = line.strip().partition("=")
            block[k] = v
            if k != "progress":
                continue
            try:
                if int(block.get("total_size", "0") or 0) > 0:
                    self.set_state("sending")
                    self.error = ""
                rate = block.get("bitrate", "")
                self.kbps = round(float(rate[:-7])) if rate.endswith("kbits/s") else None
                self.fps = round(float(block.get("fps", "0") or 0))
            except ValueError:
                pass
            block = {}

    @staticmethod
    def read_errors(proc, errors):
        try:
            for line in proc.stderr:
                errors.append(line.rstrip())
                del errors[:-20]
        except (ValueError, OSError):   # closed under us
            pass

    def stop(self):
        self.stopped.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


SENDERS = {}
LOCK = threading.Lock()


def check(spec):
    if not isinstance(spec, dict):
        raise ValueError("each sender is an object")
    sid, source, dest, fmt = (str(spec.get(k, "")) for k in ("id", "source", "dest", "format"))
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", sid):
        raise ValueError("id: letters, digits, - and _")
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    if not source.startswith("srt://127.0.0.1:"):
        raise ValueError("source must be the program feed on srt://127.0.0.1")
    if not dest.startswith(SCHEMES[fmt]) or any(c.isspace() for c in dest) or len(dest) > 1000:
        raise ValueError(f"dest for {fmt} must start with {' or '.join(SCHEMES[fmt])}")
    return {"id": sid, "source": source, "dest": dest, "format": fmt}


def apply(specs):
    wanted = {s["id"]: s for s in (check(x) for x in specs)}
    with LOCK:
        for sid in list(SENDERS):
            if sid not in wanted or SENDERS[sid].spec != wanted[sid]:
                SENDERS.pop(sid).stop()
        for sid, spec in wanted.items():
            if sid not in SENDERS:
                SENDERS[sid] = Sender(spec)


def status():
    with LOCK:
        return {"senders": [s.status() for s in SENDERS.values()]}


class Handler(BaseHTTPRequestHandler):
    server_version = "obcell-senders"

    def reply(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in ("/status", "/health"):
            return self.reply(200, status())
        self.reply(404, {"error": "not found"})

    def do_PUT(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if 0 < length <= 65536 else b""   # read it all before answering, even an error
        if self.path != "/senders":
            return self.reply(404, {"error": "not found"})
        try:
            data = json.loads(body.decode())
            if not isinstance(data, dict) or not isinstance(data.get("senders"), list):
                raise ValueError('body must be {"senders": [...]}')
            apply(data["senders"])
        except ValueError as e:
            return self.reply(400, {"error": str(e)})
        self.reply(200, status())

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print(f"senders on 127.0.0.1:{PORT}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()

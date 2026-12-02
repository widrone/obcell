"""Talk bridge: crew members on any network talk on an Intercom line from their crew page.

The Intercom SFU is ICE-lite on one UDP port at a private address. It never connects out, so a browser outside
the LAN/tailnet can't reach it, not even through a TURN relay. This bridge does full ICE with the browser
(STUN, or TURN when the crew service hands it servers) and joins the line on the SFU itself, locally:
WHIP carries the person's voice in, WHEP brings the line out. Both use the same username, which the SFU treats
as one party, so nobody hears their own voice back.

HTTP API on 127.0.0.1 only. The crew service is the only caller: it checks the person's token and the line.
  POST   /sessions       {"production": "2", "line": "1", "name": "Anne Berg", "sdp": "<offer>", "iceServers": [...]}
                         -> 201 {"id": "<session id>", "sdp": "<answer>"}
  DELETE /sessions/<id>
  GET    /health         "ok"
  GET    /status         {"sessions": [{"id", "production", "line", "name", "state", "since"}]}
"""
import asyncio
import logging
import os
import re
import secrets
import time

import aiohttp
from aiohttp import web
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.contrib.media import MediaRelay

MANAGER = os.environ.get("INTERCOM_MANAGER", "http://127.0.0.1:8000")
WHIP_KEY = os.environ.get("WHIP_AUTH_KEY", "")
PORT = int(os.environ.get("TALK_BRIDGE_PORT", "9106"))
MAX_SESSIONS = int(os.environ.get("TALK_MAX_SESSIONS", "24"))
CONNECT_TIMEOUT = 30          # s for the browser's ICE to connect, else the session is dropped

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("talk-bridge")
logging.getLogger("aioice").setLevel(logging.WARNING)

SESSIONS = {}


def sfu_sdp(sdp):
    """Make aiortc's offer look like a browser's where the Intercom manager needs it (as in the radio bridge):
    an "a=ssrc:<id> msid:" line for our audio SSRC, and only the sha-256 fingerprint."""
    out, msid = [], None
    for line in sdp.splitlines():
        if line.startswith("a=fingerprint:") and not line.startswith("a=fingerprint:sha-256 "):
            continue
        if line.startswith("a=msid:"):
            msid = line[len("a=msid:"):]
        out.append(line)
        m = re.match(r"a=ssrc:(\d+) cname:", line)
        if m and msid and f"a=ssrc:{m.group(1)} msid:" not in sdp:
            out.append(f"a=ssrc:{m.group(1)} msid:{msid}")
    return "\r\n".join(out) + "\r\n"


def ice_config(servers):
    out = []
    for s in servers or []:
        urls = s.get("urls")
        urls = [urls] if isinstance(urls, str) else list(urls or [])
        urls = [u for u in urls if re.match(r"^(stun|turns?):", u)]
        if urls:
            out.append(RTCIceServer(urls=urls, username=s.get("username"), credential=s.get("credential")))
    return RTCConfiguration(iceServers=out)


def participant(name):
    """The manager accepts [\\w .-]{1,200}; mark remote talkers so the team can tell them apart."""
    clean = re.sub(r"[^\w .-]+", " ", name, flags=re.UNICODE)
    clean = " ".join(clean.split())[:60] or "Crew"
    return f"{clean} - remote"


class Session:
    def __init__(self, sid, production, line, name):
        self.id, self.production, self.line, self.name = sid, production, line, participant(name)
        self.browser = self.whip = self.whep = None
        self.whip_loc = self.whep_loc = self.mic = None
        self.relay = MediaRelay()
        self.since = time.time()
        self.closed = False

    def headers(self):
        h = {"Content-Type": "application/sdp"}
        if WHIP_KEY:
            h["Authorization"] = f"Bearer {WHIP_KEY}"
        return h

    async def _post(self, http, kind, pc):
        await pc.setLocalDescription(await pc.createOffer())
        url = f"{MANAGER}/api/v1/{kind}/{self.production}/{self.line}/{self.name}"
        async with http.post(url, data=sfu_sdp(pc.localDescription.sdp), headers=self.headers()) as r:
            body = await r.text()
            if r.status != 201:
                raise web.HTTPBadGateway(text=f"Intercom {kind.upper()} {r.status}: {body[:200]}")
            loc = r.headers.get("Location", "")
        await pc.setRemoteDescription(RTCSessionDescription(body, "answer"))
        return loc

    async def start(self, http, offer, ice_servers):
        # 1. Hear the line: WHEP from the SFU, on the LAN (no ICE servers needed).
        self.whep = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.whep.addTransceiver("audio", direction="recvonly")
        line_track = asyncio.get_running_loop().create_future()
        self.whep.on("track", lambda t: line_track.done() or line_track.set_result(t))
        self.whep_loc = await self._post(http, "whep", self.whep)
        line_audio = await asyncio.wait_for(line_track, 10)

        # 2. The browser: its offer brings the mic; answer with the line's audio. Full ICE, STUN/TURN as given.
        self.browser = RTCPeerConnection(ice_config(ice_servers))
        mic = asyncio.get_running_loop().create_future()
        self.browser.on("track", lambda t: t.kind == "audio" and not mic.done() and mic.set_result(t))
        self.browser.on("connectionstatechange", self._browser_state)
        await self.browser.setRemoteDescription(RTCSessionDescription(offer, "offer"))
        self.browser.addTrack(self.relay.subscribe(line_audio))
        await self.browser.setLocalDescription(await self.browser.createAnswer())   # gathers all candidates

        # 3. Talk into the line once the browser is connected (an idle WHIP endpoint would be reaped).
        self.mic = await asyncio.wait_for(mic, 5)
        asyncio.create_task(self._talk_when_connected(http))
        return self.browser.localDescription.sdp

    async def _talk_when_connected(self, http):
        t0 = time.time()
        while self.browser.connectionState != "connected":
            if self.closed or self.browser.connectionState in ("failed", "closed") or time.time() - t0 > CONNECT_TIMEOUT:
                log.info("%s: browser never connected (%s)", self.id, self.browser.connectionState)
                await stop_session(self.id)
                return
            await asyncio.sleep(0.2)
        try:
            self.whip = RTCPeerConnection(RTCConfiguration(iceServers=[]))
            self.whip.addTransceiver(self.relay.subscribe(self.mic), direction="sendonly")
            async with aiohttp.ClientSession() as h:
                self.whip_loc = await self._post(h, "whip", self.whip)
            log.info("%s: '%s' talking on %s/%s", self.id, self.name, self.production, self.line)
        except Exception as e:  # noqa: BLE001
            log.warning("%s: WHIP into the line failed: %s", self.id, e)
            await stop_session(self.id)

    def _browser_state(self):
        if self.browser and self.browser.connectionState in ("failed", "closed"):
            asyncio.create_task(stop_session(self.id))

    def state(self):
        return self.browser.connectionState if self.browser else "new"

    async def stop(self):
        if self.closed:
            return
        self.closed = True
        headers = {"Authorization": f"Bearer {WHIP_KEY}"} if WHIP_KEY else {}
        async with aiohttp.ClientSession() as http:
            for loc in (self.whip_loc, self.whep_loc):
                if loc:
                    try:
                        async with http.delete(MANAGER + loc, headers=headers) as r:
                            await r.read()
                    except Exception as e:  # noqa: BLE001
                        log.warning("%s: delete %s: %s", self.id, loc, e)
        for pc in (self.browser, self.whip, self.whep):
            if pc:
                await pc.close()
        log.info("%s: '%s' left %s/%s after %d s", self.id, self.name, self.production, self.line, time.time() - self.since)


async def stop_session(sid):
    s = SESSIONS.pop(sid, None)
    if s:
        await s.stop()


async def create(request):
    try:
        body = await request.json()
        production, line = str(body["production"]), str(body["line"])
        name, offer = str(body.get("name") or "Crew"), str(body["sdp"])
    except (ValueError, KeyError, TypeError):
        raise web.HTTPBadRequest(text="production, line, sdp required")
    if not (production.isdigit() and line.isdigit()) or len(offer) > 65536:
        raise web.HTTPBadRequest(text="bad production, line or sdp")
    if len(SESSIONS) >= MAX_SESSIONS:
        raise web.HTTPServiceUnavailable(text="too many talk sessions")
    sid = secrets.token_hex(8)
    s = Session(sid, production, line, name)
    SESSIONS[sid] = s
    try:
        async with aiohttp.ClientSession() as http:
            answer = await asyncio.wait_for(s.start(http, offer, body.get("iceServers")), 25)
    except web.HTTPException:
        await stop_session(sid)
        raise
    except Exception as e:  # noqa: BLE001
        await stop_session(sid)
        log.warning("%s: start failed: %r", sid, e)
        raise web.HTTPBadGateway(text=f"could not join the line: {e!r}"[:300])
    log.info("%s: '%s' connecting to %s/%s", sid, s.name, production, line)
    return web.json_response({"id": sid, "sdp": answer}, status=201)


async def delete(request):
    await stop_session(request.match_info["sid"])
    return web.Response(text="ok")


async def status(_request):
    return web.json_response({"sessions": [
        {"id": s.id, "production": s.production, "line": s.line, "name": s.name, "state": s.state(),
         "talking": s.whip_loc is not None, "since": int(s.since)} for s in SESSIONS.values()]})


async def health(_request):
    return web.Response(text="ok")


async def shutdown(_app):
    for sid in list(SESSIONS):
        await stop_session(sid)


def main():
    app = web.Application(client_max_size=128 * 1024)
    app.add_routes([web.post("/sessions", create), web.delete("/sessions/{sid}", delete),
                    web.get("/status", status), web.get("/health", health)])
    app.on_shutdown.append(shutdown)
    web.run_app(app, host="127.0.0.1", port=PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()

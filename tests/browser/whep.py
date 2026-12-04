"""Subscribe to a Strom WHEP output (program: /whep/pgm-<id>, multiview: /whep/mv-<id>) and print decoded video
frames every 4 s. Arg: WHEP URL. Pass: framesDecoded grows, 1280x720."""
import json
import os
import sys
from playwright.sync_api import sync_playwright
url = sys.argv[1]
JS = """async (url) => {
  const pc = new RTCPeerConnection();
  pc.addTransceiver('video', {direction: 'recvonly'}); pc.addTransceiver('audio', {direction: 'recvonly'});
  await pc.setLocalDescription(await pc.createOffer());
  await new Promise(r => { if (pc.iceGatheringState === 'complete') r(); pc.onicegatheringstatechange = () => pc.iceGatheringState === 'complete' && r(); setTimeout(r, 3000); });
  const res = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/sdp'}, body: pc.localDescription.sdp});
  if (!res.ok) return {http: res.status, body: (await res.text()).slice(0, 200)};
  await pc.setRemoteDescription({type: 'answer', sdp: await res.text()});
  const out = {http: res.status, samples: []};
  for (let i = 0; i < 4; i++) {
    await new Promise(r => setTimeout(r, 4000));
    const s = await pc.getStats(); const v = {};
    s.forEach(x => { if (x.type === 'inbound-rtp' && x.kind === 'video') Object.assign(v, {decoded: x.framesDecoded, w: x.frameWidth, h: x.frameHeight, fps: x.framesPerSecond, codec: x.codecId}); });
    out.samples.push({ice: pc.iceConnectionState, ...v});
  }
  return out;
}"""
with sync_playwright() as p:
    b = p.chromium.launch(channel=os.environ.get("PW_CHANNEL") or None)
    pg = b.new_page()
    pg.goto("http://127.0.0.1:8080/")
    print(json.dumps(pg.evaluate(JS, url)))
    b.close()

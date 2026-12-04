"""Crew personal page (tunnel name): join a talkback line, turn the mic on, print the panel, hold.
Args: URL LINE_ID SCREENSHOT HOLD_SECONDS. Pass: "Mic ON"; the talk bridge's /status shows the session connected."""
import os, sys, time
from playwright.sync_api import sync_playwright
url, line, out, hold = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
with sync_playwright() as p:
    b = p.chromium.launch(channel=os.environ.get("PW_CHANNEL") or None, args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"])
    ctx = b.new_context(viewport={"width": 420, "height": 900}, ignore_https_errors=True, bypass_csp=True, permissions=["microphone"])
    pg = ctx.new_page()
    pg.on("console", lambda m: m.type in ("error", "warning") and print("console:", m.type, m.text[:200], flush=True))
    pg.on("response", lambda r: r.status >= 400 and print("http", r.status, r.url[:120], flush=True))
    pg.goto(url, wait_until="networkidle")
    pg.click(f"button[data-line='{line}']")
    pg.wait_for_function("() => !document.querySelector('#talk-mic').disabled", timeout=45000)
    time.sleep(2)
    pg.click("#talk-mic")
    time.sleep(3)
    print("mic:", pg.inner_text("#talk-mic"), "| panel:", pg.evaluate("() => document.querySelector('#talk-mic').closest('section').innerText.replace(/\\n/g,' | ').slice(0,200)"), flush=True)
    pg.screenshot(path=out, full_page=True)
    for i in range(hold // 5):
        time.sleep(5)
        print(f"t+{5*(i+1)}:", pg.evaluate("() => document.querySelector('#talk-mic').closest('section').innerText.replace(/\\n/g,' | ').slice(0,140)"), flush=True)
    b.close()

"""Intercom web app link (/calls?guest=1&lines=P:L,...): fresh browser, type the name, Join, screenshot, hold.
Args: URL NAME SCREENSHOT HOLD_SECONDS. Pass: the name is on each line exactly once (manager API)."""
import sys, time
from playwright.sync_api import sync_playwright
url, name, out, hold = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
with sync_playwright() as p:
    import os
    b = p.chromium.launch(channel=os.environ.get("PW_CHANNEL") or None, args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"])
    ctx = b.new_context(viewport={"width": 420, "height": 900}, ignore_https_errors=True, permissions=["camera", "microphone"])
    pg = ctx.new_page()
    pg.on("console", lambda m: m.type in ("error", "warning") and print("console:", m.type, m.text[:200]))
    pg.goto(url, wait_until="networkidle")
    pg.fill("input[name=username]", name)
    pg.click("button:has-text('Join')")
    time.sleep(12)
    pg.screenshot(path=out, full_page=True)
    print("joined; holding", flush=True)
    time.sleep(hold)
    b.close()

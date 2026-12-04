"""Camera or guest page: press Go live, print the page status every 5 s for 30 s, screenshot, then hold.
Args: URL HOLD_SECONDS. Pass: "You are live" stays; Strom logs a video_0 pad and no inactivity timeout."""
import sys, time
from playwright.sync_api import sync_playwright
url, hold = sys.argv[1], int(sys.argv[2])
with sync_playwright() as p:
    import os
    b = p.chromium.launch(channel=os.environ.get("PW_CHANNEL") or None, args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"])
    ctx = b.new_context(viewport={"width": 420, "height": 900}, ignore_https_errors=True, permissions=["camera", "microphone"])
    pg = ctx.new_page()
    pg.on("console", lambda m: m.type in ("error", "warning") and print("console:", m.type, m.text[:200], flush=True))
    pg.goto(url, wait_until="networkidle")
    pg.click("#golive")
    for i in range(6):
        time.sleep(5)
        print(f"t+{5*(i+1)}s status:", pg.evaluate("() => (document.querySelector('[role=status], .status, #status') || document.body).innerText.slice(0,160).replace(/\\n/g,' | ')"), flush=True)
    pg.screenshot(path="cam_live.png", full_page=True)
    print("holding", flush=True)
    time.sleep(hold)
    b.close()

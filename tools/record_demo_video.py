"""Record the GateFlow demo web UI with Playwright (headless Chromium video).

Prereq: `PYTHONPATH=src python3 -m gateflow serve --port 8787` is running (the UI
talks to the real Stellar testnet through that gateway).

Usage:
    python3 record_demo_video.py --url http://127.0.0.1:8787 --out demo_raw

Writes <out>/raw.webm (Playwright video, 1280x800).
"""
from __future__ import annotations

import argparse
import os
import shutil

from playwright.sync_api import sync_playwright

STEPS = [
    ("#s1", "402 challenge"),
    ("#s2", "pay + retry -> 200"),
    ("#s3", "policy guard blocks"),
    ("#s4", "prepaid top-up"),
    ("#s5", "credit call"),
    ("#s6", "claimable-balance refund"),
]


def scroll_to(page, y: int, pause_ms: int = 900) -> None:
    page.evaluate("(y) => window.scrollTo({top: y, behavior: 'smooth'})", y)
    page.wait_for_timeout(pause_ms)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8787")
    ap.add_argument("--out", default="demo_raw")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    video_dir = os.path.join(args.out, "video_tmp")
    os.makedirs(video_dir, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = browser.new_context(
            viewport={"width": 1280, "height": 800},
            device_scale_factor=1,
            record_video_dir=video_dir,
            record_video_size={"width": 1280, "height": 800},
        )
        page = ctx.new_page()
        page.goto(args.url + "/", wait_until="networkidle")
        page.wait_for_timeout(3000)          # title / header
        scroll_to(page, 380, 1200)            # the 6 step cards
        page.wait_for_timeout(1500)

        done = 0
        for selector, label in STEPS:
            print("step", done + 1, label, flush=True)
            page.click(selector)
            done += 1
            page.wait_for_function(
                f"document.querySelectorAll('#journal .j').length >= {done}", timeout=120_000)
            page.wait_for_timeout(1200)
            # show the fresh journal entry at the bottom of the page
            page.evaluate("() => window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'})")
            page.wait_for_timeout(3200)
            # back up to the step list for the next click
            scroll_to(page, 380, 700)

        # final: show stats + journal
        page.evaluate("() => window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'})")
        page.wait_for_timeout(2500)
        scroll_to(page, 380, 1500)
        page.wait_for_timeout(800)

        video = page.video
        ctx.close()
        raw = video.path()
        dst = os.path.join(args.out, "raw.webm")
        shutil.copyfile(raw, dst)
        browser.close()
    print("saved", dst)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

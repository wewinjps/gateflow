"""Drive the GateFlow demo web UI with local Playwright and save screenshots.

Usage (with `PYTHONPATH=src python3 -m gateflow serve` already running on :8787):

    python3 tools/make_screenshots.py --url http://127.0.0.1:8787 --out results/screenshots
"""
from __future__ import annotations

import argparse
import os

from playwright.sync_api import sync_playwright

STEPS = [
    ("#s1", "02_402_challenge.png"),
    ("#s2", "03_paid_200.png"),
    ("#s3", "04_policy_guard_blocked.png"),
    ("#s4", "05_prepaid_topup.png"),
    ("#s5", "06_credit_call.png"),
    ("#s6", "07_claimable_balance_refund.png"),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8787")
    ap.add_argument("--out", default="results/screenshots")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 1440, "height": 980}, device_scale_factor=1)
        page.goto(args.url + "/", wait_until="networkidle")
        page.wait_for_timeout(800)
        page.screenshot(path=os.path.join(args.out, "01_landing.png"), full_page=True)

        done = 0
        for selector, filename in STEPS:
            page.click(selector)
            done += 1
            page.wait_for_function(
                f"document.querySelectorAll('#journal .j').length >= {done}", timeout=120_000)
            page.wait_for_timeout(1500)
            page.screenshot(path=os.path.join(args.out, filename), full_page=True)
            print("saved", filename)

        page.wait_for_timeout(500)
        page.screenshot(path=os.path.join(args.out, "08_final_full_page.png"), full_page=True)
        print("saved 08_final_full_page.png")
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

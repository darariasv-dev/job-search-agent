#!/usr/bin/env python3
"""Screenshots of the local app for a release demo (Release 1 addendum): opens the Feed and
the first posting's detail pane in headless Chromium and writes PNGs under
data/pipeline/screenshots/. Plain local HTTP against 127.0.0.1 only -- no model calls, no
external network. Usage: python scripts/screenshot_app.py [--base http://127.0.0.1:8000]
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

OUT_DIR = Path("data/pipeline/screenshots")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    written: list[Path] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.goto(f"{args.base}/feed", wait_until="networkidle")
        path = OUT_DIR / f"{stamp}_feed.png"
        page.screenshot(path=str(path), full_page=False)
        written.append(path)
        card = page.locator("[data-feed-card]").first
        if card.count():
            card.click()
            page.wait_for_timeout(800)
            path = OUT_DIR / f"{stamp}_posting.png"
            page.screenshot(path=str(path), full_page=False)
            written.append(path)
        browser.close()
    for w in written:
        print(w)
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Is the browser the downloader will use installed? Exit 0 ready, 10 bundled Chromium missing, 11 browser missing.

Used by ensure_env.sh. Prints which browser would be used. Never launches it.
"""
import json
import os
import sys

REPO = os.environ.get("LIBBY_REPO") or os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)

import libby_download as ld  # noqa: E402

config_path = os.environ.get("LIBBY_CONFIG", os.path.join(REPO, "libby_config.json"))
cfg = {}
try:
    with open(config_path, "r", encoding="utf-8") as handle:
        cfg = json.load(handle)
except (OSError, ValueError):
    cfg = {}

channel, label = ld.resolve_browser_channel(cfg)
print(f"Browser: {label}.")
if channel is None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        path = p.chromium.executable_path
    if path and os.path.exists(path):
        sys.exit(0)
    print("Playwright's Chromium is not downloaded yet.")
    sys.exit(10)
if channel == "chrome" and not ld.chrome_installed():
    print(ld.browser_launch_help("chrome", "executable doesn't exist"))
    sys.exit(11)
sys.exit(0)

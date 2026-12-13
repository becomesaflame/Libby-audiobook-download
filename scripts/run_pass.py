#!/usr/bin/env python3
"""Run one --sync pass and mask the card number and PIN in all output.

The process touches LIBBY_HEARTBEAT on every write so a stall watchdog can
watch a file even when stdout is a pipe or the systemd journal.
"""
import json
import os
import sys

REPO = os.environ.get("LIBBY_REPO") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")
)
os.chdir(REPO)
sys.path.insert(0, REPO)

CONFIG = os.environ.get("LIBBY_CONFIG", os.path.join(REPO, "libby_config.json"))
HEARTBEAT = os.environ.get("LIBBY_HEARTBEAT", "")


def touch_heartbeat():
    if not HEARTBEAT:
        return
    try:
        directory = os.path.dirname(HEARTBEAT)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(HEARTBEAT, "a", encoding="utf-8"):
            pass
        os.utime(HEARTBEAT, None)
    except OSError:
        pass


touch_heartbeat()

if not os.path.isfile(CONFIG):
    print(
        f"{CONFIG} not found. Copy libby_config.example.json to libby_config.json and fill it in.",
        file=sys.stderr,
    )
    sys.exit(2)

with open(CONFIG, "r", encoding="utf-8") as handle:
    config = json.load(handle)

secrets = {}
card = str(config.get("LIBRARY_CARD_NUMBER") or "")
pin = str(config.get("LIBBY_PASSWORD") or "")
if card:
    secrets[card] = "****" + card[-4:]
if pin:
    secrets[pin] = "****"


class Mask:
    def __init__(self, stream):
        self.stream = stream

    def write(self, text):
        for secret, replacement in secrets.items():
            text = text.replace(secret, replacement)
        touch_heartbeat()
        return self.stream.write(text)

    def flush(self):
        return self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


sys.stdout = Mask(sys.__stdout__)
sys.stderr = Mask(sys.__stderr__)

import libby_download as ld  # noqa: E402

ld.install_termination_handlers()  # SIGTERM from libby-start.sh --stop closes the browser and releases claims

args = ["--sync"]
recheck = os.environ.get("LIBBY_RECHECK_DAYS")
if recheck in (None, ""):
    raw = config.get("LIBBY_RECHECK_DAYS")
    if raw not in (None, ""):
        recheck = str(raw)
if recheck not in (None, ""):
    args += ["--recheck-days", str(recheck)]
root = os.environ.get("LIBBY_AUDIOBOOKS_ROOT") or ""
if root:
    args += ["--audiobooks-root", root]
limit = os.environ.get("LIBBY_LIMIT") or ""
if limit:
    args += ["--limit", str(limit)]

if os.environ.get("LIBBY_MASK_CHECK") == "1":
    sys.stdout.write("card=" + card + " pin=" + pin + "\n")
    sys.exit(0)

sys.exit(ld.main(args) or 0)

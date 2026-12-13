#!/usr/bin/env python3
"""
Runs on the scanning PC. Reads the Pi installer's output on stdin, shows it, and stores the
link it reports (server address and scanner key) in data/remote.json without displaying the
key. The one-time back office setup code, if there is one, goes to data/pi-setup-code.txt.

    ... | ssh <pi> "sudo bash .../deploy/pi/install.sh --print-link" | python deploy/pi/save_link.py
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import config  # noqa: E402

MARK = "GOWILD-RESULT "


def main() -> int:
    result = None
    for line in sys.stdin:
        line = line.rstrip("\r\n")
        if line.startswith(MARK):
            try:
                result = json.loads(line[len(MARK):])
            except ValueError:
                print("[pc] The installer's result line could not be read")
        else:
            print(line)
    if not result:
        print("[pc] No result from the installer; nothing was saved")
        return 1
    saved = False
    if result.get("server") and result.get("worker_key"):
        config.save_remote(result["server"], result["worker_key"])
        print(f"[pc] Saved the scanner link: this PC's scanner will report to {result['server']}")
        saved = True
    else:
        print("[pc] The Pi has no address yet, so the scanner link was not saved")
    if result.get("setup_code"):
        path = config.DATA_DIR / "pi-setup-code.txt"
        path.write_text(
            f"{result['setup_code']}\n\nGoWild Scanner back office setup code (the copy on the Pi).\n"
            f"Open {result.get('server') or 'the Pi address'}/admin from a device on your Tailscale network,\n"
            "type this code and choose your password. It stops working once the password is set.\n",
            "utf-8")
        print(f"[pc] Saved the one-time setup code to {path}")
    return 0 if saved else 1


if __name__ == "__main__":
    sys.exit(main())

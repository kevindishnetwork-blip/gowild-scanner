"""
Where GoWild Scanner keeps its data on this machine, and the secrets it makes for itself.

Everything that has to survive a restart lives in DATA_DIR (default: ./data):

    gowild.db        flights, usage counts, donations, scan history, settings
    config.json      generated worker key + session secret, back office password hash
    setup-code.txt   one-time code for creating the back office password (deleted once used)
    logs/            server and scanner logs

Hosted deployments can point GOWILD_DATA_DIR / GOWILD_DB_PATH somewhere else and pass
GOWILD_WORKER_KEY / GOWILD_ADMIN_PASSWORD as environment variables instead.
"""

import json
import os
import secrets
import threading
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("GOWILD_DATA_DIR") or APP_DIR / "data")
DB_PATH = Path(os.environ.get("GOWILD_DB_PATH") or DATA_DIR / "gowild.db")
CONFIG_PATH = DATA_DIR / "config.json"
SETUP_CODE_PATH = DATA_DIR / "setup-code.txt"
LOG_DIR = DATA_DIR / "logs"

_lock = threading.Lock()


def _read() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text("utf-8"))
    except FileNotFoundError:
        return {}


def _write(cfg: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), "utf-8")
    os.replace(tmp, CONFIG_PATH)


def load() -> dict:
    """Read config.json, creating it (and any missing generated secret) on first use."""
    with _lock:
        cfg = _read()
        changed = False
        for key in ("worker_key", "session_secret"):
            if not cfg.get(key):
                cfg[key] = secrets.token_urlsafe(32)
                changed = True
        if changed:
            _write(cfg)
        return cfg


def update(**values) -> dict:
    """Set (or, with None, remove) keys in config.json."""
    with _lock:
        cfg = _read()
        for key, value in values.items():
            if value is None:
                cfg.pop(key, None)
            else:
                cfg[key] = value
        _write(cfg)
        return cfg


def worker_key() -> str:
    """The shared secret scanners use. An environment variable wins over the generated one."""
    return os.environ.get("GOWILD_WORKER_KEY") or load()["worker_key"]

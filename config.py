"""
Where GoWild Scanner keeps its data on this machine, and the secrets it makes for itself.

Everything that has to survive a restart lives in DATA_DIR (default: ./data):

    gowild.db        flights, usage counts, donations, scan history, settings
    config.json      generated worker key + session secret, back office password hash
    setup-code.txt   one-time code for creating the back office password (deleted once used)
    remote.json      only on a scanner-only machine: the server it reports to, and that server's key;
                     also the public copy this machine carries the flight list to, and its key
    standby.json     only on a backup: its name, its key, and the addresses of home and the public copy
    logs/            server and scanner logs

Hosted deployments can point GOWILD_DATA_DIR / GOWILD_DB_PATH somewhere else and pass
GOWILD_WORKER_KEY / GOWILD_ADMIN_PASSWORD as environment variables instead.
"""

import hashlib
import hmac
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
REMOTE_PATH = DATA_DIR / "remote.json"
MIRROR_KEY_HASH_PATH = APP_DIR / "deploy" / "mirror" / "relay-key.sha256"
STANDBY_KEYS_PATH = APP_DIR / "deploy" / "mirror" / "standby-keys.sha256"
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


def _read_remote() -> dict:
    try:
        cfg = json.loads(REMOTE_PATH.read_text("utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _write_remote(cfg: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = REMOTE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), "utf-8")
    os.replace(tmp, REMOTE_PATH)


def _usable_url(value) -> str:
    url = str(value or "").rstrip("/")
    return url if url.startswith(("https://", "http://127.0.0.1", "http://localhost")) else ""


def remote() -> dict | None:
    """Where this machine's scanner reports when the server runs on another machine:
    {"server": "https://...", "worker_key": "..."} from remote.json, or None when the
    server is on this machine."""
    cfg = _read_remote()
    server = _usable_url(cfg.get("server"))
    key = str(cfg.get("worker_key") or "")
    if not key or not server:
        return None
    return {"server": server, "worker_key": key}


def save_remote(server: str, key: str) -> None:
    cfg = _read_remote()
    cfg.update(server=server.rstrip("/"), worker_key=key)
    _write_remote(cfg)


# ── the public copy ──────────────────────────────────────────────────────────
#
# A "public copy" is this same server started with GOWILD_MIRROR=1 on a host the public can
# reach. It has no back office and takes no scanners: it only shows the flight list it is
# handed. A carrier (mirror_relay.py) on the scanning PC brings that list from the private
# server and takes the usage counts back, so the two servers never talk to each other.

def mirror_mode() -> bool:
    return os.environ.get("GOWILD_MIRROR", "").strip().lower() in ("1", "true", "yes", "on")


def mirror_target() -> dict | None:
    """The public copy this machine feeds: {"url": "https://...", "key": "..."}, or None."""
    cfg = _read_remote()
    url = _usable_url(cfg.get("mirror"))
    key = str(cfg.get("mirror_key") or "")
    return {"url": url, "key": key} if url and key else None


def save_mirror(url: str | None = None, key: str | None = None) -> None:
    cfg = _read_remote()
    if url is not None:
        cfg["mirror"] = url.rstrip("/")
    if key is not None:
        cfg["mirror_key"] = key
    _write_remote(cfg)


def key_fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def mirror_key_hash() -> str | None:
    """The fingerprint (SHA-256) of the carrier's key. The public copy holds only this, in
    GOWILD_MIRROR_KEY_SHA256 or in the file kept with the code; the key itself stays on the
    PC that runs the carrier. So nothing secret lives on the public host, and the fingerprint
    is safe to publish: it cannot be turned back into the key."""
    text = os.environ.get("GOWILD_MIRROR_KEY_SHA256") or ""
    if not text:
        try:
            text = MIRROR_KEY_HASH_PATH.read_text("utf-8")
        except OSError:
            return None
    for line in text.splitlines():
        value = line.strip().lower()
        if value and not value.startswith("#"):
            ok = len(value) == 64 and all(c in "0123456789abcdef" for c in value)
            return value if ok else None
    return None


def mirror_key_ok(key: str) -> bool:
    """Is this the carrier's key? Short keys are refused outright: with the fingerprint
    public, only a long random key is safe."""
    expected = mirror_key_hash()
    if not expected or not isinstance(key, str) or not 32 <= len(key) <= 200:
        return False
    return hmac.compare_digest(key_fingerprint(key), expected)


# A backup (standby.py) is another machine, on another internet line, that carries on when
# home goes dark. Each one has a key of its own, made on that machine and never leaving it.
# Home and the public copy hold only the fingerprints, in the order the backups stand in
# line; taking a line out of the file shuts that backup out. The file is published with the
# code, so the names in it say nothing about where a backup stands.

def standbys() -> list[tuple[str, str]]:
    """The backups in line, the first to step in first, as (name, key fingerprint)."""
    try:
        text = STANDBY_KEYS_PATH.read_text("utf-8")
    except OSError:
        return []
    found = []
    for line in text.splitlines():
        parts = line.split("#", 1)[0].split()
        if len(parts) != 2:
            continue
        name, value = parts[0], parts[1].lower()
        if (is_standby_name(name) and len(value) == 64
                and all(c in "0123456789abcdef" for c in value)):
            found.append((name, value))
    return found


def is_standby_name(name) -> bool:
    return (isinstance(name, str) and 0 < len(name) <= 40 and name[0].isalnum() and name.isascii()
            and all(c.isalnum() or c == "-" for c in name))


def standby_for(key: str) -> tuple[int, str] | None:
    """The backup this key belongs to, as (its place in line from 1, its name), or None."""
    if not isinstance(key, str) or not 32 <= len(key) <= 200:
        return None
    given = key_fingerprint(key)
    for place, (name, expected) in enumerate(standbys(), 1):
        if hmac.compare_digest(given, expected):
            return place, name
    return None


def worker_key() -> str:
    """The shared secret scanners use. An environment variable wins over the generated one."""
    return os.environ.get("GOWILD_WORKER_KEY") or load()["worker_key"]

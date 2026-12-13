#!/usr/bin/env python3
"""
Runs GoWild Scanner on this PC: the server and the scanner, each restarted if it stops.

    python run_local.py       run in this window (Ctrl+C to stop)
    pythonw run_local.py      run with no window (what the "GoWild Scanner" scheduled task uses)

The server listens on this PC only (127.0.0.1); other devices reach it through
Tailscale. Logs are in data/logs/.

When data/remote.json names a server on another machine (for example a Raspberry Pi that
serves the public), only the scanner runs here and it reports there. Nothing on this PC
listens for connections in that mode.
"""

import ctypes
import logging
import os
import subprocess
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import config

APP_DIR = Path(__file__).resolve().parent
HOST = os.environ.get("GOWILD_HOST", "127.0.0.1")
PORT = int(os.environ.get("GOWILD_PORT", "8000"))
WINDOWS = os.name == "nt"


def _python() -> str:
    """The console interpreter next to whichever one started us (pythonw has no output)."""
    exe = Path(sys.executable)
    console = exe.with_name("python.exe" if WINDOWS else "python")
    return str(console if console.exists() else exe)


def _log_to(name: str) -> logging.Logger:
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger(f"gowild.run.{name}")
    log.setLevel(logging.INFO)
    log.propagate = False
    handler = RotatingFileHandler(config.LOG_DIR / f"{name}.log", maxBytes=2_000_000,
                                  backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(handler)
    if sys.stdout is not None and sys.stdout.isatty():
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter(f"[{name}] %(message)s"))
        log.addHandler(console)
    return log


def _single_instance():
    """Hold a lock for as long as we run, so a second copy backs out."""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(config.DATA_DIR / "run.lock", "a+")
    try:
        if WINDOWS:
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return None
    return handle


def _tie_children_to_us():
    """On Windows, put this process in a job that is torn down when it exits, so the
    server, the scanner and the scanner's browser never outlive it."""
    if not WINDOWS:
        return None
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
    ok = ok and kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())
    return job if ok else None


class Child:
    """One long-running process whose output goes to a log file."""

    def __init__(self, name: str, args: list[str], env: dict):
        self.name, self.args, self.env = name, args, env
        self.log = _log_to(name)
        self.process = None
        self.started = 0.0
        self.delay = 3

    def start(self):
        flags = subprocess.CREATE_NO_WINDOW if WINDOWS else 0
        self.process = subprocess.Popen(
            self.args, cwd=APP_DIR, env=self.env, creationflags=flags,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        self.started = time.time()
        threading.Thread(target=self._pump, args=(self.process,), daemon=True).start()

    def _pump(self, process):
        for line in process.stdout:
            self.log.info(line.rstrip())

    def check(self, main_log: logging.Logger):
        """Restart the process if it has stopped, waiting longer each time it fails fast."""
        if self.process.poll() is None:
            return
        ran = time.time() - self.started
        self.delay = 3 if ran > 300 else min(self.delay * 2, 60)
        main_log.info("%s  %s stopped (exit %s) after %ds; restarting in %ds",
                      time.strftime("%Y-%m-%d %H:%M:%S"), self.name, self.process.returncode, ran, self.delay)
        time.sleep(self.delay)
        self.start()

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()


def planned_children(python: str, base_env: dict) -> tuple[list[tuple[str, list[str], dict]], str]:
    """What to run, as (name, command, environment) plus a line for the log: the server and
    the scanner, or only the scanner when the server lives on another machine. When a public
    copy is set up, the carrier that keeps it up to date runs too."""
    env = dict(base_env, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    browsers = APP_DIR / ".browsers"
    if browsers.is_dir():
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers)
    scanner = [python, "local_scanner.py"]
    mirror = config.mirror_target()
    carrier = [("relay", [python, "mirror_relay.py"], env)] if mirror else []
    also = f", and the carrier to {mirror['url']}" if mirror else ""
    remote = config.remote()
    if remote:
        env["GOWILD_SERVER"] = remote["server"]
        env["GOWILD_WORKER_KEY"] = remote["worker_key"]
        return ([("scanner", scanner, env)] + carrier,
                f"the scanner only; it reports to {remote['server']}{also}")
    env["GOWILD_SERVER"] = f"http://127.0.0.1:{PORT}"
    server = [python, "-m", "uvicorn", "server:app", "--host", HOST, "--port", str(PORT), "--no-access-log"]
    return ([("server", server, env), ("scanner", scanner, env)] + carrier,
            f"GoWild Scanner on http://{HOST}:{PORT}{also}")


def main() -> int:
    lock = _single_instance()
    if lock is None:
        print("GoWild Scanner is already running on this PC.")
        return 1
    job = _tie_children_to_us()  # keep a reference for as long as we run
    main_log = _log_to("run")
    config.load()
    specs, what = planned_children(_python(), dict(os.environ))
    main_log.info("%s  Starting %s", time.strftime("%Y-%m-%d %H:%M:%S"), what)
    children = [Child(name, args, env) for name, args, env in specs]
    try:
        for child in children:
            child.start()
        while True:
            time.sleep(2)
            for child in children:
                child.check(main_log)
    except KeyboardInterrupt:
        pass
    finally:
        for child in children:
            child.stop()
        main_log.info("%s  Stopped", time.strftime("%Y-%m-%d %H:%M:%S"))
        del job
        lock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

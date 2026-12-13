#!/usr/bin/env bash
# Installs or updates the GoWild Scanner server on a Raspberry Pi (or any Debian box) as a
# fenced-off service, and can open it to the public through Tailscale Funnel.
#
#   sudo bash deploy/pi/install.sh [--funnel] [--port 8600] [--min-password 10] [--check-fence] [--print-link]
#
# Run it from a copy of the project folder on the Pi. It is safe to run again: it replaces
# the program files and keeps the data in /var/lib/gowild.
#
# What it sets up
#   /opt/gowild/app      the server's program files (owned by root, read-only to the service)
#   /opt/gowild/venv     its own Python packages
#   /var/lib/gowild      its data: flights, settings, donations, keys (only the service reads it)
#   gowild.service       runs as the unprivileged user "gowild", listening on 127.0.0.1 only
#
# The fence (the [Service] section below): no admin rights, almost no view of the rest of the
# machine, no network except this machine itself, capped memory and CPU. The only way in from
# outside is Tailscale's proxy, and the server refuses the back office and the scanners' API
# to anyone Tailscale does not vouch for (GOWILD_PRIVATE=tailscale).
#
# Without --funnel the link is private (your Tailscale devices only). Other Tailscale forwards
# already set up on the machine are never touched: GoWild only ever uses HTTPS port 443, and
# only if that port is free or already its own.
#
# --check-fence runs a probe under the same limits and prints what it could see and reach.
# --print-link ends the output with one line holding the scanner key and the one-time setup
# code, for deploy/pi/save_link.py on the scanning PC to store. Leave it off otherwise.
set -euo pipefail

PORT=8600
FUNNEL=0
MIN_PASSWORD=10
PRINT_LINK=0
CHECK_FENCE=0
while [ $# -gt 0 ]; do
    case "$1" in
        --funnel) FUNNEL=1 ;;
        --print-link) PRINT_LINK=1 ;;
        --check-fence) CHECK_FENCE=1 ;;
        --port) PORT="${2:-}"; shift ;;
        --min-password) MIN_PASSWORD="${2:-}"; shift ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done
for number in "$PORT" "$MIN_PASSWORD"; do
    case "$number" in '' | *[!0-9]*) echo "--port and --min-password take numbers" >&2; exit 2 ;; esac
done
[ "$(id -u)" = 0 ] || { echo "Run this with sudo." >&2; exit 1; }

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BASE=/opt/gowild
APP=$BASE/app
VENV=$BASE/venv
DATA=/var/lib/gowild
UNIT=/etc/systemd/system/gowild.service
say() { echo "[gowild] $*"; }

for f in server.py backoffice.py cache.py config.py requirements.txt static/index.html; do
    [ -e "$SRC/$f" ] || { echo "Missing $f in $SRC" >&2; exit 1; }
done

if ! systemctl is-active --quiet gowild 2>/dev/null \
        && ss -ltnH 2>/dev/null | awk '{print $4}' | grep -q -E "[:.]$PORT\$"; then
    echo "Port $PORT is already used by something else on this machine. Pick another with --port." >&2
    exit 1
fi

say "Account and folders"
id gowild >/dev/null 2>&1 || useradd --system --home-dir "$BASE" --no-create-home --shell /usr/sbin/nologin gowild
install -d -o root -g root -m 755 "$BASE"
install -d -o gowild -g gowild -m 700 "$DATA"

say "Program files"
rm -rf "$APP.new"
install -d -o root -g root -m 755 "$APP.new"
cp -r "$SRC/server.py" "$SRC/backoffice.py" "$SRC/cache.py" "$SRC/config.py" \
      "$SRC/requirements.txt" "$SRC/static" "$APP.new/"
if [ -f "$SRC/deploy/mirror/standby-keys.sha256" ]; then   # the backups it lets in, by key fingerprint
    install -d -o root -g root -m 755 "$APP.new/deploy" "$APP.new/deploy/mirror"
    cp "$SRC/deploy/mirror/standby-keys.sha256" "$APP.new/deploy/mirror/"
fi
chown -R root:root "$APP.new"
chmod -R u=rwX,go=rX "$APP.new"
rm -rf "$APP.old"
[ ! -d "$APP" ] || mv "$APP" "$APP.old"
mv "$APP.new" "$APP"
rm -rf "$APP.old"

say "Python packages"
if ! python3 -c "import ensurepip" 2>/dev/null; then
    say "Installing python3-venv"
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv >/dev/null
fi
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
if ! "$VENV/bin/pip" install --quiet --disable-pip-version-check -r "$APP/requirements.txt"; then
    say "The full package set did not install; using the plain one"
    "$VENV/bin/pip" install --quiet --disable-pip-version-check "fastapi==0.115.6" "uvicorn==0.34.0"
fi

say "Service"
PYETC="/etc/python$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
write_unit() {   # $1 = full | standard
    local strict=""
    if [ "$1" = full ]; then
        strict="# Strictest part. Only ordinary system calls, and it can never open a connection of its
# own, not even to another service on this machine. It only answers.
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallFilter=~connect
SystemCallErrorNumber=EPERM
MemoryDenyWriteExecute=yes
ProtectProc=invisible
ProcSubset=pid
RestrictNamespaces=yes
LockPersonality=yes
# It sees its own files and the system's programs. Other services' files and settings on
# this machine are hidden from it.
TemporaryFileSystem=/opt:ro /srv:ro /mnt:ro /media:ro /var/lib:ro /etc:ro
BindReadOnlyPaths=$APP $VENV
BindReadOnlyPaths=-/etc/ld.so.cache -/etc/localtime -/etc/passwd -/etc/group -/etc/nsswitch.conf -/etc/mime.types -$PYETC
BindPaths=$DATA
InaccessiblePaths=-/var/www -/var/log -/var/backups -/var/spool -/var/mail -/var/cache -/var/opt -/var/local -/usr/local -/boot -/lost+found"
    fi
    cat > "$UNIT" <<UNIT_EOF
[Unit]
Description=GoWild Scanner server (app, API and back office)
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
User=gowild
Group=gowild
WorkingDirectory=$APP
Environment=GOWILD_DATA_DIR=$DATA
Environment=GOWILD_PRIVATE=tailscale
Environment=GOWILD_MIN_PASSWORD=$MIN_PASSWORD
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV/bin/python -m uvicorn server:app --host 127.0.0.1 --port $PORT --no-access-log
Restart=always
RestartSec=3

# The fence. No admin rights and no way to gain them:
NoNewPrivileges=yes
CapabilityBoundingSet=
AmbientCapabilities=
RestrictSUIDSGID=yes
# Sees its own data folder and little else of this machine:
ProtectSystem=strict
ReadWritePaths=$DATA
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
RestrictRealtime=yes
UMask=0077
# Network: this machine only. Tailscale's proxy reaches it on 127.0.0.1; it cannot reach
# anything else on your network or the internet:
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
IPAddressDeny=any
IPAddressAllow=localhost
# Cannot crowd out the other services here:
MemoryMax=512M
CPUQuota=100%
Nice=5
TasksMax=64
$strict

[Install]
WantedBy=multi-user.target
UNIT_EOF
    systemctl daemon-reload
}

wait_up() {   # the server answers, reads its database and serves the back office locally
    local _
    for _ in $(seq 1 25); do
        if "$VENV/bin/python" - "$PORT" 2>/dev/null <<'PY_EOF'
import sys, urllib.request
for path in ("/health", "/api/scan-all?origin=DEN&auto=1", "/api/admin/session"):
    urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}{path}", timeout=3).read()
PY_EOF
        then
            return 0
        fi
        sleep 1
    done
    return 1
}

FENCE=full
write_unit full
systemctl enable --quiet gowild
systemctl restart gowild
if ! wait_up; then
    say "It did not start with the strictest limits. Its log said:"
    journalctl -u gowild -n 12 --no-pager 2>/dev/null | sed 's/^/    /' || true
    say "Trying again with the standard limits"
    FENCE=standard
    write_unit standard
    systemctl restart gowild
    if ! wait_up; then
        echo "The service did not come up. Last log lines:" >&2
        journalctl -u gowild -n 25 --no-pager >&2 || true
        exit 1
    fi
fi
say "Server is up on 127.0.0.1:$PORT as user gowild (fence: $FENCE)"
if journalctl -u gowild -n 80 --no-pager 2>/dev/null | grep -q -i -E "bpf|ip firewall"; then
    say "NOTE: this kernel may not enforce the network part of the fence; the other limits still apply"
fi

if [ "$CHECK_FENCE" = 1 ]; then
    # Run a probe with exactly the service's limits and report what it could see and reach.
    props=()
    while IFS= read -r line; do
        case "$line" in
            ExecStart=* | Restart=* | RestartSec=* | Environment=*) ;;
            [A-Z]*=*) props+=(-p "$line") ;;
        esac
    done < <(sed -n '/^\[Service\]/,/^\[Install\]/p' "$UNIT")
    systemd-run --wait --pipe --quiet --collect "${props[@]}" "$VENV/bin/python" - <<'PY_EOF' || say "The fence check could not run"
import os, socket, time

def see(path):
    try:
        names = sorted(os.listdir(path))
    except OSError as e:
        return "hidden (" + (e.strerror or "error") + ")"
    return "%d entries%s" % (len(names), ": " + " ".join(names[:14]) if names else "")

def write(path):
    probe = os.path.join(path, ".gowild-probe")
    try:
        open(probe, "w").close()
        os.remove(probe)
        return "WRITABLE"
    except OSError as e:
        return "no (" + (e.strerror or "error") + ")"

def reach(host, port):
    s = socket.socket()
    s.settimeout(3)
    try:
        s.connect((host, port))
        return "REACHED"
    except OSError as e:
        return "blocked (" + (e.strerror or type(e).__name__) + ")"
    finally:
        s.close()

print("[fence] user id %d, local time %s, sees %d running programs" % (
    os.getuid(), time.strftime("%H:%M %Z"), len([d for d in os.listdir("/proc") if d.isdigit()])))
print("[fence] top level: " + " ".join(sorted(os.listdir("/"))))
for path in ("/home", "/root", "/opt", "/srv", "/var/lib", "/var/www", "/var/log", "/etc", "/usr/local", "/boot", "/mnt", "/media"):
    print("[fence] sees %s: %s" % (path, see(path)))
for path in ("/opt/gowild/app", "/etc", "/var/lib", "/var/lib/gowild"):
    print("[fence] can write %s: %s" % (path, write(path)))
for host, port in (("127.0.0.1", 22), ("127.0.0.1", 8110), ("192.168.1.254", 80), ("1.1.1.1", 443)):
    print("[fence] can connect to %s:%d: %s" % (host, port, reach(host, port)))
PY_EOF
fi

URL=""
if ! command -v tailscale >/dev/null 2>&1; then
    say "Tailscale is not installed here, so there is no link from outside yet"
else
    NAME="$(tailscale status --json 2>/dev/null \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || true)"
    serve_json() { tailscale serve status --json 2>/dev/null || echo '{}'; }
    look() {   # what this machine's HTTPS port 443 does now, and how many other forwards there are
        serve_json | python3 -c '
import json, sys
name, port = sys.argv[1], sys.argv[2]
try:
    cfg = json.load(sys.stdin) or {}
except ValueError:
    cfg = {}
tcp = cfg.get("TCP") or {}
handlers = ((cfg.get("Web") or {}).get(name + ":443") or {}).get("Handlers") or {}
if "443" not in tcp and not handlers:
    state = "free"
elif list(handlers) == ["/"] and (handlers["/"].get("Proxy") or "") in ("http://127.0.0.1:" + port, "http://localhost:" + port):
    state = "public" if (cfg.get("AllowFunnel") or {}).get(name + ":443") else "private"
else:
    state = "other"
print(state, len([p for p in tcp if p != "443"]))
' "$NAME" "$PORT"
    }
    read -r STATE OTHERS <<<"$(look 2>/dev/null || echo 'unknown 0')"
    if [ -z "$NAME" ] || [ "$STATE" = unknown ]; then
        say "Could not read this machine's Tailscale setup, so no link was set up"
    elif [ "$STATE" = other ]; then
        say "This machine's Tailscale already uses port 443 for something else, so I left it alone"
    else
        if [ "$OTHERS" -gt 0 ] && [ ! -e /root/tailscale-serve-before-gowild.json ]; then
            serve_json > /root/tailscale-serve-before-gowild.json
            chmod 600 /root/tailscale-serve-before-gowild.json
            say "This machine has $OTHERS other Tailscale forwards. They are left as they are (a copy of that setup: /root/tailscale-serve-before-gowild.json)"
        fi
        if [ "$FUNNEL" = 1 ] && [ "$STATE" != public ]; then
            if ! timeout 45 tailscale funnel --bg "$PORT" >/tmp/gowild-link.log 2>&1; then
                say "Could not switch the public link on. Tailscale said:"
                head -8 /tmp/gowild-link.log | sed 's/^/    /'
            fi
            rm -f /tmp/gowild-link.log
        elif [ "$STATE" = free ]; then
            timeout 45 tailscale serve --bg "$PORT" >/dev/null 2>&1 || say "Could not set up the Tailscale link"
        fi
        read -r STATE NOW <<<"$(look 2>/dev/null || echo 'unknown 0')"
        case "$STATE" in
            public) URL="https://$NAME"; say "Public link is on: $URL/ (the back office and the scanner link stay private)" ;;
            private) URL="https://$NAME"; say "Private link is on: $URL/ (your Tailscale devices only, nothing is public)" ;;
            *) say "No Tailscale link is set up" ;;
        esac
        [ "$NOW" = "$OTHERS" ] || say "WARNING: the other Tailscale forwards went from $OTHERS to $NOW. Check 'tailscale serve status'."
    fi
fi

if [ "$PRINT_LINK" = 1 ]; then
    "$VENV/bin/python" - "$URL" "$DATA" <<'PY_EOF'
import json, pathlib, sys
data = pathlib.Path(sys.argv[2])
key = json.loads((data / "config.json").read_text())["worker_key"]
code_file = data / "setup-code.txt"
code = code_file.read_text().split()[0] if code_file.exists() else ""
print("GOWILD-RESULT " + json.dumps({"server": sys.argv[1], "worker_key": key, "setup_code": code}))
PY_EOF
fi
say "Done"

#!/usr/bin/env bash
# Installs or updates a GoWild backup (standby.py) on a small Raspberry Pi somewhere else.
#
#   sudo bash deploy/pi/install-standby.sh --name NAME --home URL --public URL
#   sudo bash deploy/pi/install-standby.sh --remove
#
# Run it from a copy of the project folder on that Pi. It is safe to run again: it replaces
# the program files and keeps the key and the data.
#
# What it sets up
#   /opt/gowild-standby/app     the program files (owned by root, read-only to the service)
#   /opt/gowild-standby/venv    its own Python packages
#   /var/lib/gowild-standby     its copy of the data, and its key (only the service reads it)
#   gowild-standby.service      runs as the unprivileged user "gowild"; nothing listens
#
# That Pi usually has a job of its own, so the backup is last in line there for processor and
# disk, and when memory runs out the system stops the backup first. It gets no admin rights,
# sees nobody's home folder, and on the Tailscale network it can reach home's server only.
#
# The last line printed is the fingerprint of its key. It goes into
# deploy/mirror/standby-keys.sha256 after a plain name such as "backup-1": that file is
# published with the code, so it should not say where the backup stands. NAME is only told to
# home, for its back office. The key itself never leaves the machine.
set -euo pipefail

NAME="" HOME_URL="" PUBLIC_URL="" REMOVE=0
while [ $# -gt 0 ]; do
    case "$1" in
        --name) NAME="${2:-}"; shift ;;
        --home) HOME_URL="${2:-}"; shift ;;
        --public) PUBLIC_URL="${2:-}"; shift ;;
        --remove) REMOVE=1 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done
[ "$(id -u)" = 0 ] || { echo "Run this with sudo." >&2; exit 1; }

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BASE=/opt/gowild-standby
APP=$BASE/app
VENV=$BASE/venv
DATA=/var/lib/gowild-standby
UNIT=/etc/systemd/system/gowild-standby.service
FILES="standby.py local_scanner.py actions_scanner.py mirror_relay.py backoffice.py cache.py config.py"
say() { echo "[backup] $*"; }

if [ "$REMOVE" = 1 ]; then
    systemctl disable --now gowild-standby >/dev/null 2>&1 || true
    rm -f "$UNIT"
    systemctl daemon-reload
    rm -rf "$BASE" "$DATA"
    say "Removed. Take its line out of deploy/mirror/standby-keys.sha256 as well."
    exit 0
fi

[ -n "$NAME" ] && [ -n "$HOME_URL" ] && [ -n "$PUBLIC_URL" ] \
    || { echo "Needs --name, --home and --public" >&2; exit 2; }
for f in $FILES requirements-local.txt; do
    [ -e "$SRC/$f" ] || { echo "Missing $f in $SRC" >&2; exit 1; }
done
CHROMIUM="$(command -v chromium || command -v chromium-browser || true)"
NODE="$(command -v node || command -v nodejs || true)"
[ -n "$CHROMIUM" ] && [ -n "$NODE" ] \
    || { echo "This machine needs these two first:  sudo apt install chromium nodejs" >&2; exit 1; }
HOME_IP="$(getent ahostsv4 "$(printf '%s' "$HOME_URL" | sed -E 's#^https://([^/:]+).*#\1#')" | awk '{print $1; exit}')"
[ -n "$HOME_IP" ] || { echo "Cannot find home's address for $HOME_URL" >&2; exit 1; }

say "Account and folders"
id gowild >/dev/null 2>&1 || useradd --system --home-dir "$BASE" --no-create-home --shell /usr/sbin/nologin gowild
install -d -o root -g root -m 755 "$BASE"
install -d -o gowild -g gowild -m 700 "$DATA" "$DATA/home"

say "Program files"
rm -rf "$APP.new"
install -d -o root -g root -m 755 "$APP.new"
for f in $FILES; do install -o root -g root -m 644 "$SRC/$f" "$APP.new/$f"; done
rm -rf "$APP.old"
[ ! -d "$APP" ] || mv "$APP" "$APP.old"
mv "$APP.new" "$APP"
rm -rf "$APP.old"

say "Python packages (a few minutes on a small Pi)"
PLAYWRIGHT="$(tr -d '\r' < "$SRC/requirements-local.txt" | grep -E '^playwright==[0-9.]+$')"
[ -x "$VENV/bin/python" ] || nice -n 15 python3 -m venv "$VENV"
nice -n 15 "$VENV/bin/pip" install --quiet --disable-pip-version-check --only-binary=:all: "$PLAYWRIGHT"

LINE="$(cd "$APP" && runuser -u gowild -- env GOWILD_DATA_DIR="$DATA" PYTHONDONTWRITEBYTECODE=1 \
        "$VENV/bin/python" standby.py --setup --name "$NAME" --home "$HOME_URL" --public "$PUBLIC_URL")"

say "Service"
# 100.64.0.0/10 and fd7a:... are the Tailscale network; 100.100.100.100 is its name service.
DENY="100.64.0.0/10 fd7a:115c:a1e0::/48"
ALLOW="127.0.0.0/8 ::1/128 100.100.100.100 $HOME_IP"
cat > "$UNIT" <<UNIT_EOF
[Unit]
Description=GoWild backup (waits, and carries on when home goes dark)
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
User=gowild
Group=gowild
WorkingDirectory=$APP
Environment=GOWILD_DATA_DIR=$DATA
Environment=GOWILD_WORKER_ID=$NAME
Environment=GOWILD_CHROMIUM=$CHROMIUM
Environment=PLAYWRIGHT_NODEJS_PATH=$NODE
Environment=HOME=$DATA/home
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONUNBUFFERED=1
ExecStart=$VENV/bin/python standby.py
Restart=always
RestartSec=30
TimeoutStopSec=30

# Last in line on this machine, behind whatever it is really here for:
Nice=15
CPUWeight=20
CPUQuota=200%
IOSchedulingClass=idle
OOMScoreAdjust=900
MemoryMax=650M
TasksMax=400

# The fence. No admin rights and no way to gain them:
NoNewPrivileges=yes
CapabilityBoundingSet=
AmbientCapabilities=
RestrictSUIDSGID=yes
# Sees its own data folder, and nobody's home folder or running programs:
ProtectSystem=strict
ReadWritePaths=$DATA
ProtectHome=yes
ProtectProc=invisible
InaccessiblePaths=-/var/lib/tailscale -/boot -/root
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
# The internet, and home's server. No other device on the Tailscale network:
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
IPAddressDeny=$DENY
IPAddressAllow=$ALLOW

[Install]
WantedBy=multi-user.target
UNIT_EOF
systemctl daemon-reload
systemctl enable --quiet gowild-standby
SINCE="$(date '+%Y-%m-%d %H:%M:%S')"
systemctl restart gowild-standby

say "Waiting for it to start and try its browser"
LOG=""
for _ in $(seq 1 100); do
    LOG="$(journalctl -u gowild-standby --since "$SINCE" --no-pager -o cat 2>/dev/null || true)"
    case "$LOG" in *"Browser check:"*) break ;; esac
    sleep 2
done
printf '%s\n' "$LOG" | grep -E 'gowild\.|Error|error' | tail -n 10 | cut -c1-220 | sed 's/^/    /' || true
systemctl is-active --quiet gowild-standby || { echo "The service did not come up." >&2; exit 1; }

say "The fence, tried from inside:"
systemd-run --quiet --wait --pipe --collect --uid=gowild -p "IPAddressDeny=$DENY" -p "IPAddressAllow=$ALLOW" \
    "$VENV/bin/python" - "$HOME_IP" <<'PY_EOF' | sed 's/^/    /' || say "Could not run the fence check"
import socket, sys
def udp(host):        # the fence refuses the packet at once; without it, it just goes out
    try:
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", (host, 9))
        return "OPEN"
    except PermissionError:
        return "closed"
    except OSError as e:
        return f"no route ({e.errno})"
def tcp(host, port):
    try:
        socket.create_connection((host, port), 6).close()
        return "reachable"
    except OSError:
        return "NOT reachable"
print("other Tailscale devices:", udp("100.64.0.1"))
print("home's server:", tcp(sys.argv[1], 443))
PY_EOF
say "Done. The fingerprint of its key:"
echo "$LINE"

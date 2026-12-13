# GoWild Scanner

Finds Frontier GoWild seats for today and tomorrow and shows them in a phone-friendly app.
The app is free; it only asks for an optional donation.

| Part | File | What it does |
|---|---|---|
| App | `static/index.html` | What people use. Reads flights from the server. |
| Landing page | `static/landing.html` | Served at `/landing`. |
| Back office | `static/admin.*`, `backoffice.py` | Served at `/admin`. Usage, donations, scanner switch and pace, settings. |
| Server | `server.py`, `cache.py`, `config.py` | Stores what the scanners find and serves everything above. |
| Scanner on this PC | `local_scanner.py` | Asks the server what to search next and runs those searches. |
| Launcher | `run_local.py` | Starts the server and the scanner, and restarts either if it stops. |
| Older scanners | `actions_scanner.py`, `pi_scanner.py` | GitHub Actions and Raspberry Pi workers. They still work. |

## Running it on a Windows PC

One-time setup, from this folder:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r requirements-local.txt
$env:PLAYWRIGHT_BROWSERS_PATH = "$PWD\.browsers"; .venv\Scripts\python -m playwright install chromium
```

Start it in a window (Ctrl+C stops it):

```powershell
.venv\Scripts\python run_local.py
```

The server listens on `http://127.0.0.1:8000` on this PC only. To reach it from other
devices, share that port over your private network, for example with Tailscale:

```powershell
tailscale serve --bg 8000
```

To have it start by itself when you sign in to Windows (and start it now):

```powershell
powershell -ExecutionPolicy Bypass -File install-task.ps1
```

That adds a task called "GoWild Scanner" that runs as you, with no window. Stop or start
it with `Stop-ScheduledTask "GoWild Scanner"` and `Start-ScheduledTask "GoWild Scanner"`,
or take it away with `install-task.ps1 -Remove`. Logs are in `data\logs`.

## The back office

Open `/admin`. The first time, it asks for the one-time code in `data\setup-code.txt`
and lets you choose a password. Forgot the password? Run `reset-password.bat`.

- **Scanner** is off until you switch it on there. When Frontier's site refuses a
  search, the scanner stops and waits (10 minutes, then longer each time).
- **Donations**: paste your donation link. Until there is one, the app never asks.
  The pop-up appears after a person's 4th lookup, then their 10th, 20th, 30th and so on.

## Where things are kept

Everything this install stores is in `data\` (not in git): `gowild.db` (flights, usage
counts, donations, settings), `config.json` (generated keys and the password hash) and
`logs\`. Back up `data\` to keep your history.

## Tests and demo

```powershell
.venv\Scripts\python -m unittest discover -s tests
.venv\Scripts\python tests\demo_server.py
```

The tests never contact Frontier. The demo runs on `http://127.0.0.1:8010` with made-up
numbers in a separate folder, so you can look around without touching real data.

## Hosted copy

`Dockerfile` runs just the server. Set `GOWILD_WORKER_KEY` (shared with the scanners) and,
to use the back office there, `GOWILD_ADMIN_PASSWORD`. Behind the host's own proxy, also
set `FORWARDED_ALLOW_IPS=*` so sign-in limits and counts apply per visitor instead of to
everyone at once. Without a persistent disk the hosted copy forgets its data on every
restart.

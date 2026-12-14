# GoWild Scanner

Finds Frontier GoWild seats for today and tomorrow and shows them in a phone-friendly app.
The app is free; it only asks for an optional donation.

| Part | File | What it does |
|---|---|---|
| App | `static/index.html` | What people use. Reads flights from the server. |
| Landing page | `static/landing.html` | Served at `/landing`. Shows the score card. |
| Backup | `standby.py` | A small Pi on another internet line that carries on when home goes dark. |
| Back office | `static/admin.*`, `backoffice.py` | Served at `/admin`. Usage, donations, scanner switch and pace, settings. |
| Server | `server.py`, `cache.py`, `config.py` | Stores what the scanners find and serves everything above. |
| Scanner on this PC | `local_scanner.py` | Asks the server what to search next and runs those searches. |
| Launcher | `run_local.py` | Starts the server and the scanner, and restarts either if it stops. |
| Carrier | `mirror_relay.py` | Takes the flight list to a public copy and brings usage counts back. |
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

## Serving the public from a Raspberry Pi

The scanning PC and the machine the public reaches can be two machines with a wall
between them: the PC only scans and sends what it finds out; the Pi holds the data and
serves the app; the Pi never connects to the PC.

From the scanning PC, one command (Git Bash) copies the program to the Pi over SSH, runs
the installer there and saves the scanner link on the PC:

```bash
tar -czf - server.py backoffice.py cache.py config.py requirements.txt static deploy \
  | ssh <user>@<pi> 'd=$(mktemp -d) && trap "rm -rf $d" EXIT && tar -xzf - -C "$d" && sudo bash "$d/deploy/pi/install.sh" --print-link' \
  | .venv/Scripts/python deploy/pi/save_link.py
```

Run the same command again to update the Pi; its data in `/var/lib/gowild` is kept.
`deploy/pi/install.sh` explains itself at the top. In short:

- The server runs as its own locked-down service: no admin rights, it cannot open a
  connection to anything, and it sees none of the machine's other files. Add
  `--check-fence` to have the installer test that and print the result.
- The link is `https://<pi-name>.<tailnet>.ts.net`, private to your Tailscale devices.
  Add `--funnel` to open it to the public with Tailscale Funnel. Other Tailscale forwards
  on the machine are left alone: only HTTPS port 443 is used, and only if it is free.
- Through a public link people get the app only. The back office (`/admin`) and the
  scanners' API answer just to people signed in to your Tailscale network.

On the PC, `data\remote.json` (`{"server": "https://...", "worker_key": "..."}`) switches
`run_local.py` to scanner-only: nothing on the PC listens any more, and the scanner
reports to that server. `deploy/pi/save_link.py` writes that file from the installer's
output. Delete the file to go back to running everything on the PC.

## A backup on another internet line

The scanning PC and the private server usually share one power line and one internet line, so
one outage stops both. A backup is a small Raspberry Pi somewhere else that carries on alone
until they are back. It is one program, `standby.py`, with nothing listening for connections.

- **While home works** it waits. Every five minutes it takes a copy of the flights, what is
  known about each route, the settings and any pause. Donations, the people counts and the
  password are never in the copy.
- **When home goes dark** it steps in after ten quiet minutes: it feeds the public site from its
  copy, and searches if the scanning PC has gone quiet as well.
- **When home is back** it stops, and hands over what it found. For each route and day the
  newer check wins.

The public site is the referee, because both places can reach it: it ignores a backup for as
long as home is feeding it. Only one place works at a time, and a backup goes by home's On/Off
switch and hourly limit and counts on from home's last search. A pause, or a scanner that is
switched off, is not an outage, so a backup never steps in because of one, and a pause goes
along when there is an outage.

To set one up, copy the project folder to the Pi and run:

```
sudo bash deploy/pi/install-standby.sh --name NAME --home https://your-private-server --public https://your-public-site
```

It prints the fingerprint of a key made on that Pi. Add a line with a plain name and that
fingerprint to `deploy/mirror/standby-keys.sha256` (the file is published with the code, so the
name should not say where the backup stands), then update the private server and the public
site. Several backups stand in line in the order of that file: the second steps in only when
home and the first are both quiet. `--remove` takes a backup off a Pi again.

The Pi usually has a job of its own, so the backup is last in line there for processor and
disk, is the first thing stopped when memory runs out, and on the Tailscale network can reach
the private server only. The Scanner page shows each backup: ready, covering, or not answering.
Once a day it makes sure its browser still starts, and the page says so when it does not.

## A public copy on a web host

The server that holds your data does not have to be the one the public visits. A **public
copy** is the same code started with `GOWILD_MIRROR=1` (the `Dockerfile` does this): it
serves the app and the flight list it is handed, and nothing else. It has no back office
and takes no scanners, so `/admin` and the scanners' API answer "not found" there.

A **carrier** on the scanning PC keeps it up to date. Every 30 seconds it asks the private
server what has been checked since last time, hands that to the public copy, and brings
back what people did there (lookup counts, pop-up counts, which cities they are looking
at). Every connection starts from the PC: the private server and the public copy never
talk to each other, and nothing connects in to the PC.

```powershell
.venv\Scripts\python mirror_relay.py --setup https://your-site.example.com
```

That saves the address and a new key in `data\remote.json`, and writes the key's
fingerprint to `deploy/mirror/relay-key.sha256`. Commit that file and deploy the
`Dockerfile` on the host. The host needs no settings and holds no secret: it knows only
the fingerprint, which cannot be turned back into the key. `run_local.py` starts the
carrier from then on (log: `data\logs\relay.log`), and the back office shows a "Public
site" line with how long ago the public copy was brought up to date.

- A host without a disk forgets everything when it restarts. The carrier notices and
  hands it the whole list again, and usage it has already brought home is not lost.
- `python mirror_relay.py --new-key` replaces the key. Commit and deploy the new
  fingerprint afterwards; the old key stops working when the host has it.
- `python mirror_relay.py --once` does one trip and says how it went.

## The back office

Open `/admin`. The first time, it asks for the one-time code in `data\setup-code.txt`
and lets you choose a password. Forgot the password? Run `reset-password.bat`.

- **Scanner** is off until you switch it on there. When Frontier's site refuses a
  search, the scanner stops and waits (10 minutes, then longer each time).
- **Speed limit**: the scanner starts slow, at most 8 searches an hour, one at a time and
  evenly spaced. Frontier's site stops answering a scanner that asks too fast (at full
  speed it gave up after about 14 searches). Raise the limit on the Scanner page once a
  slower pace has held for a day; 0 means no limit. The same page shows the last 24 hours
  hour by hour: searches, how many worked, and flights found. With a limit there is no
  keeping up with every target, so each search goes where it is worth most: a city with
  nothing to show for that day first, then every route in turn, popular ones three times as
  often. In the evening tomorrow goes before today, and nothing is spent on a day whose
  nonstops have all left.
- **Never an empty page**: in a city with few or no flights the app shows the cities that do
  have some, each one tap away, and opens on the day that has flights.
- **$16 flights only**: the app shows a flight only when its GoWild fare is $16 or less.
  That is the nonstops: a GoWild seat on a nonstop costs about $15, and a trip with a
  layover costs $25 to $45 because each leg adds its own taxes. Flights abroad cost more
  too. The public copy is only sent the flights the app shows. Change the amount on the
  Scanner page; 0 shows every GoWild flight.
- **Nonstop routes only**: the scanner searches a route only when it has seen a nonstop
  flight on it in the last 21 days. Frontier's route list names every city pair it sells,
  most of them only with a change of planes, and does not say which fly nonstop, so the
  scanner finds out as it goes: one search in four goes to a route it has not looked at
  yet, the biggest routes first. It learns from every search, because a one-stop trip is
  two nonstop flights. A route where no nonstop was found is looked at again after 3 days,
  then 6, 12, 24 and every 30. The Scanner page shows how many routes are known to fly
  nonstop, how many have not been looked at, and how many had none. Untick "Only search
  routes that fly nonstop" there to search every route.
- **Score card**: every search passes on each nonstop flight the page lists, with or
  without a GoWild seat, and the server keeps the latest list for each route and day. The
  score card sets one against the other: "Today 24 of 78 direct flights are available for
  $16". It counts flights checked lately (the same age limit as the app) that have not
  left yet. It is on the landing page, which shows a day once at least 10 nonstop flights
  are checked for it, and on the Scanner page. Under it the landing page lists where the
  seats are: the departure cities with the most, each a link that opens the app at that
  city (`/?from=LAS`). The landing page's table of real fares is filled from the flights in
  the app, and its badge says how long ago a search last worked. The public copy is sent
  the counts, not the list; `/api/scorecard` returns what the page shows.
- **Pace**: without a limit, popular routes are checked every 5 minutes. When someone looks up a city in
  the app, that city's other routes go to the front of the line and are checked again
  every 30 to 60 minutes for the next hour. Everything else is checked in the background,
  longest wait first. The app shows when each flight was last checked and links to
  Frontier's site for anything newer.
- **Donations**: paste your donation link. Until there is one, the app never asks.
  The pop-up appears after a person's 4th lookup, then their 10th, 20th, 30th and so on.

## Where things are kept

Everything this install stores is in `data\` (not in git): `gowild.db` (flights, usage
counts, donations, settings), `config.json` (generated keys and the password hash) and
`logs\`. Back up `data\` to keep your history.

## Tests and demo

```powershell
.venv\Scripts\python -m unittest discover -s tests
.venv\Scripts\python tests\phone_check.py
.venv\Scripts\python tests\demo_server.py
```

The tests never contact Frontier. The demo runs on `http://127.0.0.1:8010` with made-up
numbers in a separate folder, so you can look around without touching real data.
`tests\phone_check.py` uses the app at iPhone and Android sizes and tries to break it: weak
signal, midnight, fast taps, the Back button, small screens, odd links. Run it before
publishing a change to the app or the landing page. It starts the demo by itself.
`tests\demo_server.py --public` adds a public copy on port 8011, and `--carry` does one
trip of the carrier between the two.

## Hosting the whole thing

The `Dockerfile` builds a public copy (above). To run the full server on a host instead,
set `GOWILD_MIRROR=0` there, plus `GOWILD_WORKER_KEY` (shared with the scanners) and, to
use the back office, `GOWILD_ADMIN_PASSWORD`. Behind the host's own proxy, also set
`FORWARDED_ALLOW_IPS=*` so sign-in limits and counts apply per visitor instead of to
everyone at once. Without a persistent disk it forgets its data on every restart.

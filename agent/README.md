# Drobo Agent

The always-on piece. It watches the Drobo, keeps history, raises alerts, and
serves all of it as plain JSON. It also has a photo-upload API of its own,
which no phone app uses today (see [Photo backup](#photo-backup)).

The Windows app, the browser dashboard and any companion service (see
[`../docs/companion-services.md`](../docs/companion-services.md)) are clients
of this, and none of them knows the Drobo protocol exists. The protocol itself
lives in the separate library in [`../sdk/`](../sdk/); inside the agent,
[`drobo_agent/drivers.py`](drobo_agent/drivers.py) uses it for the regular
readings and `drobo_agent/api.py` for on-demand requests such as settings
changes, shares and DroboApps.

Python 3.10 or newer, standard library only; developed and tested on 3.14,
and the installer bundles 3.14.2 so nothing needs installing on a tester's
machine.

The full list of what the agent exposes, with the status of each part, is
[`../docs/capabilities.md`](../docs/capabilities.md); how it came to be built
this way is [`../docs/development-history.md`](../docs/development-history.md).

## In this folder

| | |
|---|---|
| `run_agent.py` | Start here: the one file that runs the agent |
| `check_updates.py` | What the installed "Check for Updates" shortcut runs: the update check in `drobo_agent/updates.py`, from any folder and on the bundled Python, which will not find the agent's code the way `python -m` expects. Exit status 0 up to date or switched off, 1 an update is available, 2 could not tell, 3 the check could not run |
| `config.json` | Your own settings, created beside `run_agent.py` on the first run from source: the access token and, if you set up email alerts, your email server's password. Only on your PC, and git ignores it. Never share or commit it |
| `config.example.json` | A sample settings file to read or copy; the agent never reads it by itself. Note that it sets `"driver": "mock"` (the simulator), while the `config.json` the agent creates on its first run uses your real Drobo (`"driver": "drobo5n"`) |
| `config.mock.json` | Appears after the first run of `START WITH SIMULATED DROBO (testing).bat`: the simulated Drobo's settings and its own access token. Git ignores it |
| `paired_devices.json` | Appears beside `config.json` once a phone is paired: each phone's name and the SHA-256 of its photo-upload token, never the token itself. The simulator's phones are in `paired_devices.mock.json`, beside `config.mock.json`. Git ignores both |
| `status_tokens.json` | Appears beside `config.json` once a status token is issued for a companion service: each token's name and SHA-256, never the token. The simulator's are in `status_tokens.mock.json`. Git ignores both |
| `drobo_agent/` | The agent's code, one file per job: `api.py` (the web API; its opening comment lists every route), `webui.py` (the web dashboard page), `monitor.py` (polls the Drobo, keeps history, decides alerts), `drivers.py` (the real Drobo driver and the simulator), `notify.py` (sends alerts: console, ntfy, email), `photos.py` (receives phone photo backups), `backup.py` (copies the Drobo to an external drive), `updates.py` (the update check, off by default), `config.py` (reads `config.json` and makes the token), `selection.py` (who `POST /api/drobo/select` may point the agent at), `pairing.py` (the one-time pairing codes and each paired phone's photo-only token), `status_tokens.py` (the read-only status tokens companion services read the Drobo's health with), `status_listener.py` (the separate status-only port a companion on another machine reads from, off by default), `status_alerts.py` (the fixed sentence a status token reads for each alert), `relayed_requests.py` (spots a request a proxy or tunnel relayed, so both ports refuse it), `qr.py` (the pairing QR code), `tester_notes.py` (the sentences that tell a tester which writes are not yet proven on a real Drobo, shared by the page and the API's replies), `models.py` (the data shapes the agent adds), `__init__.py` (makes the agent use the `sdk/` beside it). It speaks the Drobo's protocol only through the library in [`../sdk/`](../sdk/), `drobo_nasd`; photo and drive backups use the Drobo's shares like any other network folder |
| `tests/` | Ten test suites that need no hardware. Only in the source repository, not in an installed copy |

---

## Run it

The commands on this page run from inside this `agent` folder. From the
repository's top folder, put `agent/` in front of the file name instead, for
example `py agent/run_agent.py`.

```bash
py run_agent.py
```

First run generates `config.json` with an access token and prints the
dashboard's address. Open it and the page asks once for that token, or start
with `--open` to have the browser opened already signed in. The token itself
is never printed: that console is what testers are asked to paste when
something goes wrong. Running from source, that file sits next
to `run_agent.py`; the **installed** copy is started with
`--config "%LOCALAPPDATA%\DroboDashboardReborn\config.json"` so the token
survives an uninstall or upgrade of the program folder (see
`../windows/installer/TESTING.md`).

## The web dashboard

Served at `/`. One self-contained page — no frameworks, no CDN, no build step.
Device header with live state, capacity bar, a card per drive bay with
temperatures, active alerts sorted worst-first, and a 24-hour temperature
sparkline. Updates arrive over Server-Sent Events, so it changes the moment the
Drobo does rather than on a refresh timer. Light and dark follow the system
setting.

**This is the fastest route to a Drobo UI on your iPhone**: open the agent's
address in Safari (after changing `agent.bind`, see [Security](#security)) and
it works today — no Xcode, no Mac, no developer account.
It also served as the layout prototype for the Windows app (which shipped as
WPF, not WinUI 3); if a panel doesn't
work here it won't work there.

The page shell carries no data and needs no token, so you can bookmark it. It
asks for the token once and keeps it in `sessionStorage`. If you pass
`?token=...` in the URL it's saved and then scrubbed out of the address bar so
it doesn't linger in history.

When the mock driver is running, a simulator panel appears with buttons to fail
or pull any bay — the quickest way to see the whole alert path work end to end.

```bash
py run_agent.py --once
```

Takes a single reading, prints it as JSON, exits. Useful for checking a driver.
When it can read no Drobo -- none found, one that is not yours, a reply that
is not a Drobo's, or nothing answering at a fixed address -- it says why on
stderr, in the words the agent uses at start-up, and exits with status 1.

The agent claims its port before it looks for the Drobo. When the port is
taken it says so in one sentence instead of a traceback, and closes:
"An agent is already running on port 7420; this one will close." (exit
status 3, which `Run-Agent.bat` treats as nothing wrong), or "Another program
is using port 7420; change agent.port in <its config.json>." (exit status 1).
On Windows it does not ask for `SO_REUSEADDR`, which there would let a second
agent listen beside the first; `drobo_agent/api.py`'s `AgentHTTPServer` says
why.

```bash
py tests/test_agent.py
```

Starts a real agent on port 7431 of this PC (a fixed port, so run one copy
of the tests at a time), exercises every endpoint, checks the answers, and
stops the agent again. Right after its status-token checks it checks the
time the three companion answers give for their reading, before the first
reading, after one, while the Drobo cannot be reached and once it answers
again, and runs `tools/companion_examples.py`, which reads those answers in
ten simulated states on both ports and compares them with
`docs/companion-services-examples.json`; then it refuses requests a proxy
or tunnel relayed on every route in the agent's route tables, the open
routes and a path with no route, by every method the agent has a handler
for, closing the connection so that a request hidden in a
refused one's body is never read, and refuses header blocks that hide a
header and request targets that are no URL. Then, on port 7432, it starts
the real Drobo driver with discovery made to find nothing, and checks the
agent still serves and raises the "cannot reach" alert while its search of
this PC's own networks runs, and that `--once` says why it took no reading
or waits for that search and reads the Drobo it found, and that the picker's
`/api/discover` runs that search and lists what it found, and that
`POST /api/drobo/select` watches the Drobo picked and refuses the rest, and
that a change made against the Drobo watched before a switch is refused with
nothing sent. Then it starts a second agent on a port a simulated agent
already holds, and on one a bare socket holds, and checks the sentence each
closes with; no Drobo is contacted, and the search of this PC's networks is
replaced by a stand-in, so no network is either. Last, it runs the status
listener on loopback addresses: off by default, three reads to a status
token and nothing else, a client not listed refused before any HTTP, a
refused setting or a port in use reported in the state
`GET /api/status-tokens` gives, a status read answered while the main port
logs a 60,000-character query, a token in a request line kept off its
console wherever it sits, and the listener serving on when its console
note about a refused client cannot be printed. 543 checks as of 2026-12-19
(the number grows with the API; to count it yourself in PowerShell:
`(py tests\test_agent.py | Select-String -SimpleMatch "  PASS ").Count`, or in
Git Bash: `py tests/test_agent.py | grep -c "  PASS "`), no hardware needed.
Run it after any change.

This is one of thirty-one test suites in the project: ten under
`agent/tests/` (`test_agent`, `test_backup`, `test_config_api`,
`test_drivers`, `test_droboapps_api`, `test_identify_api`,
`test_notification_simulation`, `test_notify`, `test_shares_api`,
`test_updates`), sixteen under
`sdk/tests/` (the protocol: esatm, discovery, config, config writes, shares,
share writes and lifecycle, write arbitration, sysinfo, event log, identify
and friends), and five under `tools/`. Every suite runs standalone with
`py <file>`, from its own folder or from the repository's top folder, and none
needs real hardware.

---

## Two drivers: fake data for testing, real data for the actual Drobo

`Drobo5NDriver` is real and works against real hardware — it reads the status
greeting the device pushes on TCP 5000, looks for the device again when its
address changes (by an address it knows, mDNS, or a search of this PC's own
networks; only finding it at an address it was given has been seen on real
hardware so far), and tops up chassis temperature/uptime from the command
channel on TCP 5001. `config.json` uses `"driver": "drobo5n"` unless you
change it, and every layer above it (API, alerts, notifications, both apps)
runs on the real array, nothing further to build.

The `mock` driver still exists, and is still useful: it simulates a Drobo 5N
(five bays, four populated, drifting temperatures, capacity creeping upward)
so the whole stack can be built and tested without a physical device on hand,
and so failure paths can be triggered on demand rather than waited for.

You can break the fake Drobo on demand to prove the alert path works:

```bash
curl -X POST -H "X-Agent-Token: YOUR_TOKEN" http://127.0.0.1:7420/api/mock/fail/3
curl -X POST -H "X-Agent-Token: YOUR_TOKEN" http://127.0.0.1:7420/api/mock/reset
```

The actions: `fail/<bay>`, `warn/<bay>`, `pull/<bay>`,
`battery/<warning|failed>`, `power/<warning|failed>`,
`write/<none|hangs_up|refused|unconfirmable>` (how every simulated settings or
share change ends, until reset), and `reset`.

The simulated Drobo also has one account, **user `admin`, password `admin`**,
with read/write on every share. `POST /api/mock/sign-in` with
`{"share", "username", "password"}` says whether that login would open that
share, as `{"ok", "win32_error", "error"}`, and the Windows app's Connect dialog
uses it whenever the agent runs the mock driver. It refuses with 409 on any
other driver, so it can never be aimed at a real device.

**Still simulated, even against the real driver:** cache battery, fan and PSU
(the device event log left this list on 2026-08-21; it is fetched for real
now). That's a hardware/protocol limit, not a gap in this
codebase: on a real 5N those commands are accepted and then answer empty or
time out, measured repeatedly, and the chassis plausibly has no such sensors
to report. The UI labels these fields as simulated rather than passing fake
readings off as measurements.

---

## API

Everything except `/api/ping` and `/api/pair/claim` needs the `X-Agent-Token`
header. `/api/events` also accepts `?token=` because browsers can't set headers
on an EventSource. A paired phone never gets that token: it sends its own, as
the `X-Device-Token` header, which opens the seven photo-upload routes marked
*phone* below and nothing else (every other route that asks for a token answers
it 401). A companion service sends a status token of its own, as the
`X-Status-Token` header, which opens the three routes marked *status* below,
read-only, and nothing else; it is answered 401 on every other route that asks
for a token, and never accepted in the URL; see
[`../docs/companion-services.md`](../docs/companion-services.md). A status
token reads each alert's `message` as a fixed sentence chosen by its key, so
no drive model, path or address reaches a companion. A GET, POST, HEAD,
PUT, PATCH, DELETE or OPTIONS that carries a header a proxy or tunnel adds
(`Via`, `Forwarded`, `X-Forwarded-*` and the others listed there) is
answered 403 before any route, token or not; any other method is a 501
from Python's HTTP server, with no route run.

The routes most people touch. The complete list — over fifty today, including
the config writes, share create/delete, DroboApps, the event log and
DroboSync — is the module docstring at the top of `drobo_agent/api.py`, which
is kept current; `../docs/capabilities.md` maps each to its status.

| Method | Path | What it does |
|---|---|---|
| GET | `/` | The web dashboard. No auth — the shell holds no data. |
| GET | `/api/ping` | Liveness and version. No auth — safe for discovery. |
| GET | `/api/status` | Everything: device, capacity, drives, overall state |
| GET | `/api/device` | Identity and firmware |
| GET | `/api/drives` | Per-bay detail |
| GET | `/api/capacity` | *Status.* Capacity numbers, including `used_fraction`, and when they were read (`reading_taken_at`, `reading_age_seconds`) |
| GET | `/api/health` | *Status.* Pack health: relayout and double-degraded counts, the Drobo's own capacity levels, raw status codes, and when they were read (`reading_taken_at`, `reading_age_seconds`) |
| GET | `/api/alerts?all=1` | *Status.* Active alerts, or the full history, with when the Drobo was last read |
| GET | `/api/history?limit=N` | Trimmed series for graphing |
| POST | `/api/drobo/select` | `{"host": H, "esa_id": S}` (`esa_id` optional): watch the Drobo at H from now on, with no restart, and keep it in `config.json` (`manual_discovery_ips` or `host`, and `expected_esa_id`). It reads H's status greeting first — no login, nothing that changes the Drobo — and refuses, changing nothing, when nothing answers (502), when the serial is not S, or when S is left out and the Drobo is not the one this agent is paired with (409); a body that is not an address is a 400. Choosing the Drobo already being read, and answering, changes nothing and leaves `config.json` as it is (`"already_watching": true`), so the app's reconnect at every launch never rewrites it. Switching to a different Drobo forgets the previous one's alerts and graph without sending them as resolved. What the app's and the browser's address boxes call. Every route that changes a Drobo (listed in `api.py`) takes an optional `esa_id` too, the serial of the Drobo the change was made against, and refuses the change (409, `"reason": "another_drobo"`, nothing sent) when the agent now watches another; `/api/shares` says which Drobo its list is from in its own `esa_id` |
| GET | `/api/netcheck?host=` | Whether this PC is even on the Drobo's network — the usual reason one "vanishes". `/api/status` already carries this as `network_hint`; this is for a device picker with an address and no snapshot. |
| GET | `/api/events` | Server-sent events — live snapshots and alerts |
| GET | `/api/photos/stats` | *Phone.* How much has been backed up |
| POST | `/api/photos/have` | *Phone.* `{"hashes":[...]}` → `{"missing":[...]}` |
| POST | `/api/photos` | *Phone.* Raw file body; `X-Filename` + `X-Taken-At` headers |
| POST | `/api/photos/begin` | *Phone.* Start a chunked upload (videos) |
| POST | `/api/photos/chunk` | *Phone.* Append a chunk; `X-Upload-Id` + `X-Offset` |
| POST | `/api/photos/finish` | *Phone.* Verify hash and file it; `X-Upload-Id` |
| GET | `/api/photos/session?id=` | *Phone.* How many bytes of an upload we already hold |
| GET | `/api/pair` | A new one-time pairing code for a phone, with this agent's address: `{"url", "pairing_code", "pairing_expires_at", ...}`. Never the admin token. Each request withdraws the code before it |
| GET | `/api/pair.svg` | The waiting code as a scannable QR code of `<url>/#pair=<code>` |
| POST | `/api/pair/claim` | No auth — the code is the credential. `{"code", "device_name"}` → `{"device_id", "device_token"}`, the phone's own token, shown this once. The code works once, for ten minutes, and five wrong claims withdraw it |
| GET | `/api/photos/devices` | The paired phones: id, name, when paired and last used. Never a token |
| POST | `/api/photos/devices/revoke` | `{"device_id"}`: unpair one phone; its token stops working at once |
| POST | `/api/status-tokens` | `{"token_name"}` → `{"token_id", "token_name", "created_at", "status_token"}`: a read-only token for a companion service, shown this once. At most eight |
| GET | `/api/status-tokens` | The status tokens issued: id, name, when issued and last used since the agent started, and the status listener's state. Never a token |
| POST | `/api/status-tokens/revoke` | `{"token_id"}`: the token stops working at once |
| POST | `/api/mock/<action>/<bay>` | Fault injection, mock driver only |

---

## Photo backup

The agent's own photo-upload API; no phone app uses it today. Photo backup
from the iPhone moved to a separate project on 2026-12-06 (see the roadmap),
whose photo server does its own uploads and does not use these routes, which
stay here, working and tested. The API talks to the Drobo purely as a file
share, so **it needs no protocol reverse engineering at all.**

Set `photos.target_dir` to a share on the Drobo — a mapped drive (`Z:\Photos`)
or a UNC path (`\\drobo\Photos`).

The upload flow is two steps, and the first one is what makes it cheap:

1. The phone sends the SHA-256 hashes of photos it's holding to
   `/api/photos/have`. The agent replies with just the ones it has never seen.
2. The phone uploads only those, one at a time, to `/api/photos`.

That means an interrupted backup resumes for free, and reinstalling the app
doesn't re-upload your entire camera roll.

Files are filed as `target_dir/YYYY/YYYY-MM/name`, using the `X-Taken-At` date
the phone supplies. Duplicates are detected by content, so the same photo sent
twice is stored once — but two *different* photos that happen to share a name
(`IMG_0042.JPG` is not unique across devices) are both kept, with `~1`
appended. Uploads are written to a `.part` file and renamed into place, so a
dropped connection can't leave a half-written photo in your library.

Filenames from the phone are stripped to a safe basename before use — a
filename like `../../../escape.jpg` lands inside the target directory, not
outside it. Only image and video extensions are accepted; this is not a
general-purpose file drop.

---

## Alerts

Alerts are sticky: they stay active until the condition clears, so the apps can
show "here's what's wrong right now" rather than a stream of one-off messages.
Long-running problems are re-sent every `resend_seconds` so they don't get
forgotten, and a "Resolved:" message goes out when a condition clears.

Rules that fire today — plus battery, PSU and fan warning/failed rules, which
stay silent on a 5N that reports none of those sensors but fire from the mock
and the notification simulation: drive failed, drive reporting a problem, drive over the
temperature thresholds, **chassis temperature over threshold** (warning at
50 °C, critical at 60 °C, from the real `eCmdGetSysInfo` reading), array over
the capacity thresholds, and Drobo unreachable.

To get alerts on your phone, add `"ntfy"` to `notify.backends` and set a topic:

```json
"notify": {
  "backends": ["console", "ntfy"],
  "ntfy": { "server": "https://ntfy.sh", "topic": "drobo-<pick-a-long-random-name>" }
}
```

Install the ntfy app, subscribe to that topic, done. **Pick a long random topic
name and treat it like a password** — on the public ntfy.sh server, anyone who
knows the topic can read it.

This is how alerts reach a phone, and it needs no app of this project's: only
the ntfy app.

---

## Security

- **Binds to `127.0.0.1` by default** — this PC only. Change `agent.bind` to
  `0.0.0.0` only when a phone on your own LAN must reach it. A companion
  service on another machine does not need that: switch on the status
  listener instead, which serves its three reads and nothing else to the
  addresses you list (see
  [`../docs/companion-services.md`](../docs/companion-services.md#the-status-listener)).
- **Never port-forward this.** For access away from home, put Tailscale on the
  machine running the agent.
- The token is a shared secret in plain HTTP. That's fine on a home LAN;
  it is not fine on an untrusted network.
- **A phone never holds the admin token.** Pairing gives it a one-time code
  that it trades for a token of its own, good for the photo-upload routes
  only; the agent keeps just that token's SHA-256, and revoking the phone
  ends it. Until 2026-11-05 `/api/pair` handed out the admin token itself.
- **A companion service never holds the admin token either.** A status token
  opens three read-only routes and changes nothing; the agent keeps only its
  SHA-256, and revoking it ends it at once. Never put the agent on the
  internet for a companion's sake, through a port forward, a reverse proxy or
  a tunnel that publishes it, even when the companion itself is reachable
  from away.
- **A relayed request is refused (403) on both ports**, whatever its
  method (one neither port has a handler for is a 501 with no route run),
  and its connection closed, so nothing hidden in its body is read as a
  request of its own; a request with a header line that cannot be read as
  one is refused (400) the same way, and so is a `multipart/*` or
  `message/*` one (415), under which Python could hide such a header.
  That catches a proxy or tunnel that labels what it relays, the usual
  ones; one set up to strip those headers, or a port forward, looks like a
  direct connection and is not caught, so this is a guard against
  mistakes, not a reason to try.
- `config.json` contains the access token and, if you set up email alerts,
  your email server's password. It's in `.gitignore` — keep it that way.

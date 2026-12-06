# Companion services

For another program on your own machine or network that wants the Drobo's
health from the agent: a read-only **status token**, the three routes it
opens, every key a companion may rely on, and how to keep the agent off the
internet while it does. On every push, the agent's tests check every key
this page lists against the agent's real answers, and every alert id
against the alert rules in its code.

## What a companion is

A companion service (a companion, for short) is a program that runs on the
same machine as the agent or on your home network, reads the Drobo's health
from the agent, and never talks to the Drobo itself. It gets a status token
of its own. That token opens three routes that read the agent's last
reading, and nothing else: with it a companion can neither reach the Drobo
nor change anything, not the Drobo, the agent's settings, the photo
library, a paired phone or the tokens themselves.

The first companion is the photo server of **Drobo Pic REBORN, the
maintainer's separate photo project, private for now** (2026-12-06). Its
photo server keeps photos on the Drobo as an ordinary share, and asks the
agent for two things it cannot learn from that share: the real free space
(Drobo volumes are thin provisioned, so the free space a share reports is
not real) and whether the pack is rebuilding.

A companion never gets the admin token, the `X-Agent-Token` the Windows app
and the browser dashboard use. That token opens everything, deleting a
share included.

## Issue, store, revoke

Status tokens are issued and revoked with the admin token, on the PC that
runs the agent. The admin token is `agent.token` in the agent's
`config.json`: `%LOCALAPPDATA%\DroboDashboardReborn\config.json` for an
installed copy, `agent/config.json` in a copy run from the repository.
The examples use the agent's usual port, 7420; if you changed `agent.port`
in `config.json`, use yours.

In PowerShell on that PC, reading the admin token from the file so that it
never lands in the console or its history (for a copy run from the
repository, put the path of its `agent\config.json` in place of the
installed one):

```powershell
$admin = @{ "X-Agent-Token" = (Get-Content -Raw "$env:LOCALAPPDATA\DroboDashboardReborn\config.json" | ConvertFrom-Json).agent.token }
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:7420/api/status-tokens -Headers $admin -ContentType application/json -Body '{"token_name": "my photo server"}'
```

Or with curl, in a Linux or macOS shell in the repository's folder,
reading it from the file the same way. `printf` is built into the shell
and `curl -H @-` reads the header from what it prints, so the token is in
neither the shell's history nor the list of running programs:

```bash
admin_token=$(python3 -c 'import json; print(json.load(open("agent/config.json"))["agent"]["token"])')
printf 'X-Agent-Token: %s\n' "$admin_token" | curl -X POST -H @- -H "Content-Type: application/json" -d '{"token_name": "my photo server"}' http://127.0.0.1:7420/api/status-tokens
```

The answer is `{"token_id", "token_name", "created_at", "status_token"}`.
The `status_token` is in that answer and nowhere else: the agent keeps only
its SHA-256, in `status_tokens.json` beside `config.json`, so it cannot show
the token again. Put it straight into the companion's own secret settings
(an environment file kept out of git, a secrets store), and never into a
repository, a URL, a log, an issue or a screenshot. `token_name` is 1 to 64
printable characters and says which companion the token is for. An agent
keeps at most eight status tokens. `created_at`, like `last_used_at` in the
list below, is in whole Unix seconds.

| Route (admin token only) | What it does |
|---|---|
| `POST /api/status-tokens` | `{"token_name"}`: issues a status token and answers with it, this once. 409 when eight are issued already |
| `GET /api/status-tokens` | Lists them: `token_id`, `token_name`, `created_at`, and `last_used_at` since the agent started (`null` until then). Never a token |
| `POST /api/status-tokens/revoke` | `{"token_id"}`: the token is refused from the next request on, with no restart. 404 for an id no token has |

To replace a token, issue a new one, switch the companion to it, then revoke
the old one. The admin token, the paired phones and every other status
token are untouched by a revoke. `status_tokens.json` is kept when the
program is uninstalled, as `config.json` is; the simulator's are in
`status_tokens.mock.json`.

Reads answered for a status token stay out of the agent's console, because
a companion polls and would fill it; a request refused is printed like any
other. So the list is where use shows: `last_used_at` moves with every
read, and is `null` again after the agent restarts. A token that may have
leaked is revoked and replaced, as above.

## Sending it

Send the token as the `X-Status-Token` header on every request. For
example with curl, in a Linux or macOS shell. `read -rs` waits for you to
paste the token and press Enter, showing nothing, and the header is piped
in as above, so the token is in neither the shell's history nor the list
of running programs:

```bash
read -rs status_token
printf 'X-Status-Token: %s\n' "$status_token" | curl -H @- http://127.0.0.1:7420/api/health
```

- **Header only.** In a URL, as `?token=`, `?status_token=` or anything else,
  it opens nothing and the request is refused (401).
- **Its own header.** Sent as `X-Agent-Token` or `X-Device-Token` it is
  refused, and so is the admin token or a phone's token sent as
  `X-Status-Token`.
- **Server to server.** The agent sends no CORS headers, so a web page in a
  browser cannot read these routes from another origin, by design. A
  companion reads them from its own server.

A refusal is a 401 with a JSON `error` that says why: a token this agent did
not issue or has revoked, or a route the status token does not open.

## The routes

A status token opens these three, and only as GETs. Each is answered from
the agent's last reading, in memory, so a companion's request never opens a
connection to the Drobo, sends nothing else onto the network, and changes
nothing. The admin token opens them too.

### `GET /api/capacity`

| Key | Meaning | Unit |
|---|---|---|
| `usable_bytes` | The pack's protected capacity: what can be filled. The real total, not a volume's thin-provisioned size | bytes (integer) |
| `used_bytes` | Protected capacity in use | bytes |
| `free_bytes` | Protected capacity still free | bytes |
| `used_fraction` | `used_bytes / usable_bytes`, rounded to 4 places; `0.0` when `usable_bytes` is 0 | fraction 0-1 |
| `raw_bytes` | The drives' raw sizes added up: more than can be stored, because of protection | bytes |

Before the agent's first reading this answers `{}`. While the Drobo is
unreachable every number is `0` (see [Reading it safely](#reading-it-safely)).
`protection_bytes` and `protection_reported` are in the answer too, but a
real 5N reports no protection figure (`protection_reported` is `false` and
`protection_bytes` is `0`), so do not build on them.

### `GET /api/health`

| Key | Meaning | Unit |
|---|---|---|
| `relayout_count` | Above zero while the pack is re-laying out its data: a rebuild after a drive was replaced, added or lost | count (integer) |
| `double_degraded_count` | Above zero when two drives were degraded at once; protection may be exhausted | count |
| `yellow_threshold_fraction` | The Drobo's own "getting full" level, or `null` when it reports none (one real 5N reported 0.85) | fraction 0-1 or null |
| `red_threshold_fraction` | The Drobo's own "nearly full" level, or `null` (one real 5N reported 0.95) | fraction 0-1 or null |

The other keys in this answer (raw status codes, unprotected capacity) are
not decoded, and a companion should not build on them. Before the first
reading this answers `{}`; while the Drobo is unreachable the counts read
`0` and the levels `null`.

A rebuild has not yet been observed through these fields on real hardware.
The counts are read from the Drobo's own status message and are unambiguous
as counts, but the only values a real 5N has reported so far are zeros.

### `GET /api/alerts`

| Key | Meaning | Unit |
|---|---|---|
| `alerts` | The alerts standing now (with `?all=1`: every alert since the agent started, cleared ones included) | list |
| `alerts[].key` | A stable id, listed below. Decide by this, never by the message | text |
| `alerts[].severity` | `info`, `warning` or `critical` | text |
| `alerts[].message` | Display text for the owner. A drive's message may name its model, and the `unreachable` message can carry your Drobo's serial, the serial and name of a Drobo that answered in its place, addresses with their ports, MAC addresses and this PC's networks (see below) | text |
| `alerts[].active` | `true` until the condition clears | boolean |
| `alerts[].first_seen` | When it was first raised | Unix seconds (may have a fraction) |
| `alerts[].last_seen` | The last reading that still saw it | Unix seconds (may have a fraction) |
| `alerts[].cleared_at` | When it cleared, or `null` while it stands | Unix seconds (may have a fraction) or null |

Messages are written for the Drobo's owner, the same text the agent sends
to their phone. The `unreachable` message ends with what the agent tried,
in its own words, and that can name your Drobo's serial, the serial and
name of a Drobo that answered in its place, the addresses and ports it
tried, MAC addresses, the hostname it looked up and this PC's networks.
`?all=1` still lists that alert, message and all, after it has cleared.
Show messages to the owner if you like; do not publish them anywhere
public, and a companion that is reachable from away shows its users a
conclusion of its own, never these messages (see
[Reachability](#reachability)).

### Alert keys

Every id the agent can raise. `<bay>` is a bay number counted from 1 (the
Drobo's own slot numbers start at 0, and the agent adds one). `<field>` is
one of the four raw pack status codes the agent compares with what a
healthy pack has been seen to report: `disk_pack_status`, `dnas_status`,
`device_status` and `status_ex`.

| Key | Severity | Means |
|---|---|---|
| `unreachable` | critical | The agent's last reading could not reach the Drobo. Every other number is then not current |
| `drive-failed-<bay>` | critical | A drive reported failed. Raised by the simulator; a real 5N reports a failing disk as the warning on the next row |
| `drive-warning-<bay>` | warning | A drive reports a state other than healthy. On a real 5N this is how a failing or failed disk shows |
| `drive-errors-<bay>` | warning | A drive has reported errors |
| `temp-warning-<bay>` | warning | A drive is warm |
| `temp-critical-<bay>` | critical | A drive is over the critical temperature |
| `chassis-temp-warning` | warning | The Drobo is warm inside |
| `chassis-temp-critical` | critical | The Drobo is over the critical temperature inside |
| `battery-warning` | warning | The cache battery needs attention. A 5N reports no battery, so this appears only on a model that does |
| `battery-failed` | critical | The cache battery has failed (likewise) |
| `fan-warning` | warning | A fan needs attention. A 5N reports no fan reading, so this appears only on a model that does |
| `fan-failed` | critical | A fan has failed (likewise) |
| `power-warning` | warning | The power supply needs attention. A 5N reports no power-supply reading, so this appears only on a model that does |
| `power-failed` | critical | The power supply has failed (likewise) |
| `capacity-warning` | warning | `used_fraction` reached the Drobo's own yellow level, or the agent's `capacity_warning_fraction` (0.85 unless changed) when it reports none |
| `capacity-critical` | critical | The same for the red level (0.95 unless changed) |
| `relayout` | info | `relayout_count` is above zero: the pack is rebuilding |
| `double-degraded` | critical | `double_degraded_count` is above zero |
| `pack-status-<field>` | warning | A raw pack status code differs from the one value a healthy pack has been seen to report; what it means is not known |

## What it does not open

Every other route, each for a reason:

- **`/api/status`, `/api/device`, `/api/drives`, `/api/volumes`.** They
  carry identity in every answer: the Drobo's serial, name and address,
  every drive's serial and model, the volume names. (The alerts carry some
  of it too, but only in the `unreachable` alert, raised when the agent
  cannot read the Drobo: its message can name your Drobo's serial, the
  serial and name of a Drobo that answered in its place, addresses and MAC
  addresses; see `alerts[].message` above.) They say nothing about health
  that the three routes do not: "reachable" is the absence of an active
  `unreachable` alert, and a bad drive is a `drive-*` alert. A volume's
  size is its thin-provisioned maximum, exactly the misleading figure a
  companion is trying to avoid.
- **`/api/eventlog`, `/api/history`, `/api/battery`, `/api/performance`.**
  Nothing a companion needs: the Drobo's own event log is undecoded and may
  hold names, the history is a record of use, a 5N reports no battery, and
  throughput says nothing about health.
- **`/api/events`.** A stream held open for ever, and the one route that
  takes a token in its URL, only because a browser's `EventSource` cannot
  send a header. A status token is never taken from a URL; poll instead.
- **Every route that reads the Drobo on demand or sends anything onto the
  network**: the configuration, shares, DroboApps, lights, spin-down and
  DroboSync reads, discovery, and the update check when it is switched on.
  Each opens a connection to a Drobo that tires easily, or sends something
  onto the network, and no companion may cause either.
- **`/api/netcheck`, `/api/emailalerts`, `/api/backup/status`.** This PC's
  own networks, the mail server and its recipients, the backup folders:
  facts about the PC and its owner, not about the Drobo's health.
- **The photo-upload routes, pairing and the status-token list.** The
  agent's own photo-upload API is not a companion's to use, `/api/pair`
  issues a pairing code although it is a GET, and a companion must not see
  the other companions.
- **Every POST.** Each changes something, or is the simulator's fault
  injection.

## Reading it safely

The companion decides what to do with what it reads. This is the
conservative reading, in order:

1. **No answer** (connection refused, or nothing within about 5 seconds), or
   a 401: the Drobo's health is **unknown**. Never read silence as healthy.
2. `/api/capacity` without `usable_bytes`, or with `usable_bytes` of `0`:
   no reading yet, so **unknown**.
3. An active `unreachable` alert: **unknown**. The capacity and health
   numbers are then zeros, not readings. Alerts raised before the Drobo went
   quiet stay active while it is unreachable, so a standing `relayout` still
   means rebuilding.
4. `relayout_count` above zero, or an active `relayout`: **rebuilding**.
   This is the moment to pause uploads.
5. `double_degraded_count` above zero, or any active `drive-failed-*` or
   `drive-warning-*`: **protection at risk**. Pause too.
6. An active `pack-status-*`: a code whose meaning is unknown. Worth
   showing the owner; whether to pause is the companion's call.
7. Capacity: warn when `used_fraction` reaches `yellow_threshold_fraction`
   (0.85 when it is `null`), and treat `red_threshold_fraction` (0.95 when
   `null`) as critical; or follow `capacity-warning` and
   `capacity-critical`, which use exactly those levels unless the agent's
   settings were changed.

Asking once a minute is plenty. The agent reads the Drobo every
`poll_seconds` (10 by default), and these routes answer from that reading,
so asking more often costs the Drobo nothing but tells the companion
nothing new. None of the three answers carries the reading's time; an
alert's `last_seen` is the closest.

## Reachability

- The agent listens on `127.0.0.1` by default (`agent.bind` in
  `config.json`), so a companion on the same PC reaches it at
  `http://127.0.0.1:7420`.
- A Docker container on Linux cannot reach the host's `127.0.0.1` unless it
  uses host networking (`network_mode: host`). With Docker Desktop on Windows
  or macOS, the address to try from inside the container is
  `http://host.docker.internal:7420`; check there that `GET /api/ping`
  answers before relying on it, and if it does, so will the status routes.
- A companion on another machine needs the agent listening on every
  address: set `agent.bind` to `0.0.0.0` and restart the agent. Not this
  PC's own LAN address: the launchers and the Windows app look for the
  agent at `127.0.0.1`, which a bind to one LAN address takes away, so they
  would not find it. Narrow who can reach it with the firewall instead: a
  rule on the **private** profile only, limited to the companion's address
  (192.0.2.20 here), added in PowerShell run as administrator:

  ```powershell
  netsh advfirewall firewall add rule name="Drobo Agent (companion)" dir=in action=allow protocol=TCP localport=7420 profile=private remoteip=192.0.2.20
  ```

  A broader rule for the same port, such as the one the phone steps of
  [`running-the-agent.md`](running-the-agent.md) add, would still let
  every device on the private network in. Every token sent from another
  machine crosses the network in plain HTTP, the admin token included
  whenever the app or a browser there uses it. That is acceptable on a
  home network you control, and on no other.
- **Never put the agent on the internet**: not through a port forward, a
  reverse proxy, or a tunnel that publishes it, even when the companion
  itself is reachable from away. A companion that is reachable from outside
  keeps the agent behind it: route only to the companion, never add the
  agent as a destination, and never pass the agent's answers or a token
  through. A companion may show its own users a conclusion it drew ("the
  Drobo is rebuilding, so uploads are paused"); it must not relay the agent.

## Stability

The header name, the three routes, and every key and alert id listed on
this page never change. New keys may be added to these answers, so ignore
keys you do not know. On every push the agent's tests check every key
listed here against its real answers, and every alert id against the
alert rules in its code, so a change that broke this page would fail them.

Nothing has yet been tried with a real companion: this page and the routes
are checked by the agent's own tests, against the simulated Drobo.

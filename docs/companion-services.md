# Companion services

For another program on your own machine or network that wants the Drobo's
health from the agent: a read-only **status token**, the three routes it
opens, every key a companion may rely on, and how to keep the agent off the
internet while it does. A companion on another machine reads them from the
**status listener**, a separate listener that serves those three reads and
nothing else, off until you switch it on. The agent refuses any request a
proxy or tunnel relayed. On every push, the agent's tests check every key
this page lists against the agent's real answers, every alert id and fixed
sentence against the alert rules in its code, the listener's settings, its
state and the refused headers against the code that uses them, and the
example answers published beside this page against the agent's real answers
in each of their states.

## What a companion is

A companion service (a companion, for short) is a program that runs on the
same machine as the agent or on your home network, reads the Drobo's health
from the agent, and never talks to the Drobo itself. It gets a status token
of its own. That token opens three routes that read the agent's last
reading, and nothing else: with it a companion can neither reach the Drobo
nor change anything, not the Drobo, the agent's settings, the photo
library, a paired phone or the tokens themselves.

The first companion is the photo server of **Drobo Pix REBORN, the
maintainer's separate photo project, kept private** (2026-12-06; named
Drobo Pic REBORN until 2026-12-18). Its photo server keeps photos on the
Drobo as an ordinary share, and asks the agent for two things it cannot
learn from that share: the real free space (Drobo volumes are thin
provisioned, so the free space a share reports is not real) and whether
the pack is rebuilding.

A companion never gets the admin token, the `X-Agent-Token` the Windows app
and the browser dashboard use. That token opens everything, deleting a
share included.

## Issue, store, revoke

Status tokens are issued and revoked with the admin token, on the PC that
runs the agent. The easiest way is the Windows app: the **Tools** tab,
**Advanced Configuration**, sign in, then the **Companion services: status
tokens** card, which issues a token (shown once, with a Copy button),
lists them and revokes one. Without the app, send the requests yourself.
The admin token is `agent.token` in the agent's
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
| `GET /api/status-tokens` | Lists them: `token_id`, `token_name`, `created_at`, and `last_used_at` since the agent started (`null` until then). Never a token. Also `status_listener`, the status listener's state (see [Listener state](#listener-state)) |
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
not issue or has revoked, a token sent in the URL or under another header,
or a route the status token does not open. Before any token is looked at
and before any route runs, the agent's port refuses four kinds of request,
each with a JSON `error` and with its connection closed: one that came
through a proxy or tunnel (403), one whose headers could not all be read
(400), a `multipart/*` or `message/*` one (415; see
[Relayed requests are refused](#relayed-requests-are-refused)), and one
whose target cannot be read as a URL (400). A request Python's HTTP server
cannot use at all (a malformed request line, a method it has no handler
for) is refused by that server itself, before the agent sees it.

## The routes

A status token opens these three, and only as GETs. Each is answered from
the agent's last reading, in memory, so a companion's request never opens a
connection to the Drobo, sends nothing else onto the network, and changes
nothing. The admin token opens them too. Each answer also says when that
reading was taken; see [When the reading was taken](#when-the-reading-was-taken).

### `GET /api/capacity`

| Key | Meaning | Unit |
|---|---|---|
| `usable_bytes` | The pack's protected capacity: what can be filled. The real total, not a volume's thin-provisioned size | bytes (integer) |
| `used_bytes` | Protected capacity in use | bytes |
| `free_bytes` | Protected capacity still free | bytes |
| `used_fraction` | `used_bytes / usable_bytes`, rounded to 4 places; `0.0` when `usable_bytes` is 0 | fraction 0-1 |
| `raw_bytes` | The drives' raw sizes added up: more than can be stored, because of protection | bytes |
| `reading_taken_at` | When the agent took the reading these numbers come from: its latest poll of the Drobo. `null` while the Drobo is unreachable, when the numbers are zeros and not a reading | Unix seconds (may have a fraction) or null |
| `reading_age_seconds` | How old that reading was when the agent answered, worked out on the agent's own clock. `null` when `reading_taken_at` is, or when the agent's clock was set back after the reading | whole seconds (integer) or null |

Before the agent's first reading this answers `{}`, with no reading-time
keys. While the Drobo is unreachable every number is `0` and
`reading_taken_at` is `null` (see [Reading it safely](#reading-it-safely)).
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
| `reading_taken_at` | When the agent took the reading these counts and levels come from: its latest poll of the Drobo. `null` while the Drobo is unreachable, when the counts are zeros and not a reading | Unix seconds (may have a fraction) or null |
| `reading_age_seconds` | How old that reading was when the agent answered, worked out on the agent's own clock. `null` when `reading_taken_at` is, or when the agent's clock was set back after the reading | whole seconds (integer) or null |

The other keys in this answer (raw status codes, unprotected capacity) are
not decoded, and a companion should not build on them. Before the first
reading this answers `{}`; while the Drobo is unreachable the counts read
`0`, the levels `null`, and `reading_taken_at` `null`.

A rebuild has not yet been observed through these fields on real hardware.
The counts are read from the Drobo's own status message and are unambiguous
as counts, but the only values a real 5N has reported so far are zeros.

### `GET /api/alerts`

| Key | Meaning | Unit |
|---|---|---|
| `alerts` | The alerts standing now (with `?all=1`: every alert since the agent started, cleared ones included) | list |
| `alerts[].key` | A stable id, listed below. Decide by this, never by the message | text |
| `alerts[].severity` | `info`, `warning` or `critical` | text |
| `alerts[].message` | For a status token, a fixed sentence per alert kind, with a bay number at most (see the next table). The admin token reads the owner's full text | text |
| `alerts[].active` | `true` until the condition clears | boolean |
| `alerts[].first_seen` | When it was first raised | Unix seconds (may have a fraction) |
| `alerts[].last_seen` | The last reading that still saw it | Unix seconds (may have a fraction) |
| `alerts[].cleared_at` | When it cleared, or `null` while it stands | Unix seconds (may have a fraction) or null |
| `reading_taken_at` | When the agent took the reading these alerts were last checked against. `null` while the Drobo is unreachable: an `unreachable` alert then stands, and the others are as the last reading that reached it left them (their `last_seen` says when) | Unix seconds (may have a fraction) or null |
| `reading_age_seconds` | How old that reading was when the agent answered, worked out on the agent's own clock. `null` when `reading_taken_at` is, or when the agent's clock was set back after the reading | whole seconds (integer) or null |

Before the agent's first reading this answers `{"alerts": []}` with no
reading-time keys, so an empty list without `reading_taken_at` is no
reading, not health.

A status token never reads the owner's own text. That text, the one the
agent sends to the owner's phone, can name a drive's model, and the
`unreachable` message ends with what the agent tried, in its own words:
your Drobo's serial, the serial and name of a Drobo that answered in its
place, the addresses and ports it tried, MAC addresses and this PC's
networks. So for a status token, on the agent's own port and on the status
listener alike, each alert keeps its `key`, `severity` and times as they
are, and its `message` is the fixed sentence below for its kind. A bay
number is filled in from the alert's key, never taken from the owner's
text, so a message carries no serial, name, address or MAC address. The
admin token, the Windows app and the browser dashboard keep the full text.
Decide by `key`; a companion that is reachable from away still shows its
users a conclusion of its own (see
[Never through a tunnel](#never-through-a-tunnel)).

### What a status token reads as the message

| Key | Sentence |
|---|---|
| `unreachable` | The agent cannot reach the Drobo, so its other readings are not current. |
| `drive-failed-<bay>` | The drive in bay `<bay>` has failed. Replace it as soon as possible. |
| `drive-warning-<bay>` | The drive in bay `<bay>` reports a problem. |
| `drive-errors-<bay>` | The drive in bay `<bay>` has reported errors. |
| `temp-warning-<bay>` | The drive in bay `<bay>` is running warm. |
| `temp-critical-<bay>` | The drive in bay `<bay>` is above the critical temperature. |
| `chassis-temp-warning` | The Drobo is running warm inside. |
| `chassis-temp-critical` | The Drobo is above the critical temperature inside. |
| `battery-warning` | The cache battery is weak. |
| `battery-failed` | The cache battery has failed. |
| `fan-warning` | A cooling fan reports a problem. |
| `fan-failed` | A cooling fan has failed. |
| `power-warning` | The power supply reports a problem. |
| `power-failed` | The power supply has failed. |
| `capacity-warning` | The Drobo is filling up. |
| `capacity-critical` | The Drobo is nearly full. |
| `relayout` | The Drobo is rebuilding (relayout). This is normal after a drive change. |
| `double-degraded` | Two drives were degraded at once; the Drobo's protection may be exhausted. |
| `pack-status-<field>` | A pack status code differs from the only healthy value this software has seen; what it means is not known. |

`<bay>` in a sentence is the bay number from the key. The sentences carry
no percentages or temperatures, because `/api/capacity` and `/api/health`
carry the numbers exactly. An alert kind added to the agent later, before
its sentence is, reads "The Drobo has an alert this agent has no fixed
sentence for; its owner can read it in the Windows app or the browser
dashboard."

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

### When the reading was taken

Each of the three answers ends with two keys that say how current it is:
`reading_taken_at`, when the agent took the reading the answer comes from
(its latest poll of the Drobo, in Unix seconds on the agent's own clock),
and `reading_age_seconds`, how old that reading was when the agent
answered, in whole seconds, rounded down. They are the same on the agent's
own port and on the status listener, and for every token. Two requests
answered from the same poll differ only in the age. Decide staleness by
`reading_age_seconds`, which the agent works out on its own clock, never by
comparing `reading_taken_at` with the companion's own clock: the two
machines' clocks need not agree.

| When | `reading_taken_at` | `reading_age_seconds` |
|---|---|---|
| Before the agent's first reading (just after it starts, or after it was pointed at another Drobo) | absent: capacity and health answer `{}`, alerts `{"alerts": []}` | absent |
| The latest poll read the Drobo | that poll's time | its age now |
| The latest poll could not reach the Drobo | `null`: the numbers are then zeros, not a reading | `null` |
| The agent's clock was set back after the latest poll | that poll's time | `null` until the next poll |

When the Drobo answers again, the next poll's time comes back, and the
`unreachable` alert clears at that same poll. An alert raised, seen or
cleared by the latest poll carries a time at or a little after
`reading_taken_at` (up to several seconds after it on a real 5N, whose
chassis temperature and event log are asked for after its status is read),
so compare an alert's times with each other, never for equality with
`reading_taken_at`. With the admin token, `taken_at` in
`/api/status` is the same time while the Drobo answers; while it does not,
`taken_at` there is the failed poll's time and `reading_taken_at` is
`null`.

### Example answers

[`companion-services-examples.json`](companion-services-examples.json),
beside this page, holds what a status token reads from the three routes
and `/api/alerts?all=1` in each state below, as data a companion can build
a stand-in for the agent from: `states[<state>]["answers"][<request>]` is
the answer, and every answer is a 200. The values are the simulator's,
never a real Drobo's, and the times are made up: the polls are at
`first_poll_at` and then every `seconds_between_polls`, and each request is
made `asked_seconds_after_last_poll` after the last one (see the file's
`made_up_times`). The examples give each poll one time, so an alert's times
there can equal `reading_taken_at`; from the agent they can be a little
later (see above). Each message is its key's fixed sentence. On every push
the agent's tests read the agent's real answers in each state, on its own
port and on the status listener, and compare them with the file. To
regenerate it, run `py tools/companion_examples.py --write` from the
repository's top folder; `py tools/companion_examples.py` checks it.

| State | What it shows |
|---|---|
| `no-reading-yet` | The agent has started and its first reading has not finished: capacity and health answer `{}`, there are no alerts, and no answer has a reading time. |
| `healthy` | Four healthy drives and an empty bay, the pack about 57% full: no alerts. |
| `rebuilding` | The pack is re-laying out its data after a drive change: `relayout_count` is 1 and the `relayout` alert stands. |
| `drive-warning` | The drive in bay 3 reports a problem, which is how a real 5N shows a failing or failed disk. |
| `drive-failed` | The drive in bay 3 has failed, as the simulator shows it (a real 5N shows `drive-warning-3` instead). The pack loses its space and is then 85% full, so `capacity-warning` stands too. |
| `filling-up` | The pack is 90% full, past the warning level (0.85, since the simulator reports no levels of its own): `capacity-warning`. |
| `nearly-full` | The pack is 97% full, past the critical level (0.95): `capacity-critical`. |
| `unreachable` | The agent's last two polls could not reach the Drobo: capacity's numbers and health's counts are zeros and its levels null, with a null reading time, and the `unreachable` alert stands. |
| `unreachable-while-rebuilding` | The Drobo stopped answering while the pack was rebuilding: health's `relayout_count` reads 0, which is not a reading, while the `relayout` alert raised before stays active. |
| `reachable-again` | The Drobo answered again after one poll it missed: a fresh reading, no active alerts, and with `?all=1` the `unreachable` alert, cleared. |

The simulator is not a 5N in every respect: its health answer leaves the
raw status codes and the Drobo's own levels `null` where a real 5N reports
them, it raises `drive-failed-<bay>` where a real 5N shows a failing disk as
`drive-warning-<bay>`, and it reports a `protection_bytes` figure a real 5N
does not. Build on the keys and rules on this page, not on a value only the
simulator gives.

## What it does not open

Every other route, each for a reason:

- **`/api/status`, `/api/device`, `/api/drives`, `/api/volumes`.** They
  carry identity in every answer: the Drobo's serial, name and address,
  every drive's serial and model, the volume names. (The alerts' own text
  carries some of it too, which is why a status token reads each message
  as a fixed sentence instead; see `alerts[].message` above. Every value
  `/api/capacity` and `/api/health` answer is a number, `true`, `false` or
  `null`.) They say nothing about health
  that the three routes do not: "reachable" is an active `unreachable`
  alert being absent and a `reading_taken_at` that is present and not
  `null`, and a bad drive is a `drive-*` alert. A volume's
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

1. **No answer** (connection refused or closed, or nothing within about 5
   seconds), or a 401 or 403: the Drobo's health is **unknown**. Never read
   silence as healthy.
2. **No reading, or an old one**: `reading_taken_at` missing or `null`, or
   `reading_age_seconds` `null` or above 120: **unknown**. The agent reads
   the Drobo every `poll_seconds` (10 by default), so a reading two minutes
   old means it has stopped reading the Drobo though it still answers; if
   the owner set `poll_seconds` above 60, allow twice that.
3. `/api/capacity` without `usable_bytes`, or with `usable_bytes` of `0`:
   no reading yet, so **unknown**.
4. An active `unreachable` alert: **unknown**. The capacity and health
   numbers are then zeros, not readings, and `reading_taken_at` is then
   `null`. Alerts raised before the Drobo went quiet stay active while it
   is unreachable, so a standing `relayout` still means rebuilding.
5. `relayout_count` above zero, or an active `relayout`: **rebuilding**.
   This is the moment to pause uploads.
6. `double_degraded_count` above zero, or any active `drive-failed-*` or
   `drive-warning-*`: **protection at risk**. Pause too.
7. An active `pack-status-*`: a code whose meaning is unknown. Worth
   showing the owner; whether to pause is the companion's call.
8. Capacity: warn when `used_fraction` reaches `yellow_threshold_fraction`
   (0.85 when it is `null`), and treat `red_threshold_fraction` (0.95 when
   `null`) as critical; or follow `capacity-warning` and
   `capacity-critical`, which use exactly those levels unless the agent's
   settings were changed.

Asking once a minute is plenty. The agent reads the Drobo every
`poll_seconds` (10 by default), and these routes answer from that reading,
so asking more often costs the Drobo nothing but tells the companion
nothing new. Each answer carries the reading's time and its age when the
agent answered; decide by the age, which the agent works out on its own
clock.

## Reachability

- **On this PC.** The agent listens on `127.0.0.1` by default
  (`agent.bind` in `config.json`), so a companion on the same PC reaches it
  at `http://127.0.0.1:7420` with its status token.
- **In a container under Docker Desktop on this PC.** The agent's own port
  through `host.docker.internal`, or the status listener; see
  [Docker](#docker) for which, and what has not been checked.
- **On another machine, or in a container that cannot reach this PC's
  `127.0.0.1`: the status listener**, never `agent.bind` set to
  `0.0.0.0`. The listener is a second, separate port that serves the three
  reads to a status token and nothing else, and lets in only the addresses
  you list; see
  [The status listener](#the-status-listener). `agent.bind` stays
  `127.0.0.1`, so the admin token's routes, the writes, the dashboard and
  the event stream stay on this PC. With the listener switched on, the
  agent's console warns whenever `agent.bind` is anything but a loopback
  address.
- **Undoing an earlier setup.** An earlier version of this page said to set
  `agent.bind` to `0.0.0.0` and add a firewall rule named
  `Drobo Agent (companion)`. That put the whole agent on the network. Set
  `agent.bind` back to `127.0.0.1` (unless a phone still needs it), restart
  the agent, and remove the rule in PowerShell run as administrator:

  ```powershell
  netsh advfirewall firewall delete rule name="Drobo Agent (companion)"
  ```

Every token sent from another machine crosses the network in plain HTTP.
That is acceptable on a home network you control, and on no other.

## The status listener

A second HTTP listener in the agent, with its own address and port (7421
unless you change it), **off by default**. It exists so that a companion
on another machine, or in a container, can read the Drobo's health without
the whole agent being on the network. It answers `GET /api/capacity`,
`/api/health` and `/api/alerts` to an `X-Status-Token`, the same answers
as the agent's own port gives a status token, alerts as fixed sentences,
and nothing else:

- **Only the addresses you list.** A connection from any other address is
  closed before a byte of HTTP is read or sent, so a stranger learns
  nothing, not even that a Drobo agent is there. The agent's console names
  each such address once (`refused a connection from ...`).
- **Private addresses only.** Its own address and every allowed one must be
  loopback (127.0.0.0/8), a home or office network (10.0.0.0/8,
  172.16.0.0/12, 192.168.0.0/16) or link-local (169.254.0.0/16), and IPv4.
  It refuses anything the internet routes, and also 100.64.0.0/10: that is
  a carrier's shared space, or a mesh VPN's (Tailscale gives every device on
  a tailnet, a phone away from home included, an address there). IPv6 is
  refused for the same reason: Tailscale's own IPv6 addresses sit inside
  the range that looks private.
- **Never the admin token.** A request that carries an `X-Agent-Token` or
  an `X-Device-Token`, even an empty one and even beside a good status
  token, is refused (401). Keep the admin token off the companion's machine.
- **No token in the URL.** A query parameter whose name ends in `token` is
  refused (401) rather than ignored: a token in a URL ends up in logs, so
  revoke that one and issue another.
- **GET only, three paths only.** POST, PUT, PATCH, DELETE, OPTIONS and
  HEAD are a 405; a method Python's HTTP server has no handler for (TRACE,
  CONNECT, a made-up one) is a 501, and a malformed request a 400. Any
  other path is a 404, `/api/ping` included: the listener has no route a
  request without a token can use, so it says nothing about the agent, its
  version or how long it has been running. Every answer is the listener's
  own JSON, and none repeats anything the request sent. To check that a
  companion can reach it, read `GET /api/health` with the token: a 200
  proves the address, the allow-list, the firewall and the token at once.
  It serves no web page, no event stream and no CORS headers.
- **A few connections at a time.** A connection beyond 16 open at once is
  closed with no answer, even from an allowed address: a companion needs one
  or two, and the bound keeps one that misbehaves from holding the agent's
  threads.

Reads answered on the listener count as the token's use (`last_used_at`)
and stay out of the console, as on the agent's own port; every refusal is
printed, marked `[status-listener]`, with nothing of its request line
but words the listener already knows: a standard method, one of its
three paths and the HTTP version. Everything else is printed as
`<redacted>`: whatever follows a path, a query string included, and a
whole target that is not one of the three paths, so no token sent in a
request line reaches the console, wherever it sits. When the listener
cannot start, the agent runs on without it and says why on its console
and in `GET /api/status-tokens`. A port another program holds, or an
address this PC does not have yet (an agent started at boot before the
network is up), is tried again every 30 seconds; a setting it cannot use
is not.

### Listener settings

The `status_listener` block of the agent's `config.json`. These names never
change.

| Key | Default | What it is |
|---|---|---|
| `status_listener.enabled` | `false` | `true` switches the listener on. Anything else leaves it off; a value that is neither `true` nor `false` is reported as the reason |
| `status_listener.bind` | `"127.0.0.1"` | The one IPv4 address it listens on: `127.0.0.1`, or this PC's own address on the companion's network. Never `0.0.0.0`, a host name, IPv6 or a public address |
| `status_listener.port` | `7421` | Its port, a whole number from 1 to 65535, and never the agent's own `agent.port` |
| `status_listener.allowed_clients` | `[]` | The companions let in: 1 to 16 IPv4 addresses (`"a.b.c.d"`) or networks (`"a.b.c.d/nn"`), private only. Empty, the listener does not start. With a `bind` other than loopback, no entry may include the listener's own address or be a loopback one: a tunnel or relay running on this PC would connect from either. The console adds a note, and the listener starts all the same, for a network wider than `/24` (a VPN server at home often gives devices away from home addresses in such a range) and for an entry that is not loopback behind a loopback `bind` (only this PC can reach that) |

For a companion on another machine on your home network:

```json
"status_listener": {
  "enabled": true,
  "bind": "THIS_PC_ADDRESS",
  "port": 7421,
  "allowed_clients": ["COMPANION_ADDRESS"]
}
```

`THIS_PC_ADDRESS` is the address of the PC that runs the agent on that
network, and `COMPANION_ADDRESS` the companion machine's own address. List
the companion's own address, never this PC's and never the whole network.

The own-address rule knows only the address `bind` names: if this PC has a
second address inside an allowed network (a second network card, a VPN
adapter), a relay running on this PC that sends from that address passes
the allow-list, and only the relayed-request check and the status token
stand in its way.

### Setting it up on Windows

1. Give the companion's machine and this PC addresses that do not change:
   a DHCP reservation for each in your router. The listener binds one
   address; if this PC's address changes, it stops being reachable there.
2. Edit the agent's `config.json`
   (`%LOCALAPPDATA%\DroboDashboardReborn\config.json` for an installed copy,
   `agent\config.json` in a copy run from the repository), setting
   `enabled` to `true`, `bind` to this PC's address on that network and
   `allowed_clients` to the companion's own address, as above. A
   `config.json` the agent created on its first run, from this version on,
   already has a `status_listener` block, switched off: change that block.
   One created by an earlier version has none, and the agent does not add
   it later: add the block after the last one in the file, with a comma
   after the block before it. Never add a second one: of two blocks with
   the same name, the agent reads only the last, without a word.
3. Restart the agent. Its console says
   `[status-listener] listening on ...`, or why not; the Windows app shows
   the same in the Tools tab, under Advanced Configuration, in the status
   tokens card.
4. Let the companion's address in through Windows Firewall, on the
   **private** profile and that port only, in PowerShell run as
   administrator, with the companion's address in place of
   `COMPANION_ADDRESS`. `localport=7421` is the default port; if you set
   `status_listener.port` to another, put yours there instead:

   ```powershell
   netsh advfirewall firewall add rule name="Drobo Agent status listener" dir=in action=allow protocol=TCP localport=7421 profile=private remoteip=COMPANION_ADDRESS
   ```

   The rule applies only while this PC's network is set to **Private**.
   Windows puts a network it has not been told about on Public, and then
   the rule does nothing. Check it in Settings, Network & internet, the
   network's Properties, or in PowerShell with `Get-NetConnectionProfile`
   (`NetworkCategory` should say `Private`).

5. On the companion's machine, read `/api/health` with the status token,
   with this PC's address in place of `THIS_PC_ADDRESS` (and your port in
   place of 7421 if you changed it). A 200 means everything is in place.
   In a Linux or macOS shell, as under [Sending it](#sending-it):

   ```bash
   read -rs status_token
   printf 'X-Status-Token: %s\n' "$status_token" | curl -H @- http://THIS_PC_ADDRESS:7421/api/health
   ```

   Or in PowerShell on Windows. `Read-Host -AsSecureString` waits for you
   to paste the token and press Enter, showing nothing, and
   `Invoke-RestMethod` runs inside PowerShell, so the token is in neither
   PowerShell's history nor the list of running programs:

   ```powershell
   $statusToken = Read-Host -AsSecureString "Status token"
   Invoke-RestMethod -Uri http://THIS_PC_ADDRESS:7421/api/health -Headers @{ "X-Status-Token" = [System.Net.NetworkCredential]::new("", $statusToken).Password }
   ```

The firewall may already let Python in. If Windows once asked whether to
allow Python on networks and it was allowed on Private (the discovery step
in [`running-the-agent.md`](running-the-agent.md)), Python is let in on
every port it listens on, on that profile; the listener's own allow-list is
then what keeps other machines out. If it was refused there, Windows may
have added a rule that **blocks** Python, and a block rule wins over the
rule above: look in Windows Defender Firewall with Advanced Security, under
Inbound Rules. Neither case has been checked on a real PC.

### Docker

- **Docker Desktop on this PC.** Docker Desktop is expected to deliver a
  container's connections to `host.docker.internal` to this PC's
  `127.0.0.1`, coming from `127.0.0.1`. If it does, the container can use
  the agent's own port (`http://host.docker.internal:7420`) with its status
  token, which needs no setting at all, or the listener with
  `"bind": "127.0.0.1"` and `"allowed_clients": ["127.0.0.1"]` at
  `http://host.docker.internal:7421`; the two answer it alike. Neither has
  been checked on a real Docker Desktop, and some versions have pointed
  `host.docker.internal` at this PC's network address instead, which
  nothing bound to `127.0.0.1` ever receives. So check from inside the
  container, with the status token, that `/api/health` answers 200 before
  relying on it:
  - **Connection refused**: `host.docker.internal` does not reach
    `127.0.0.1` on that Docker Desktop. Set the listener up as for another
    machine, with `bind` set to this PC's network address.
  - **The connection closed with no answer** (on the listener): the
    agent's console names the address Docker Desktop connected from
    (`refused a connection from ...`); list that address if it is private.
    If it is this PC's own address, the one `bind` is set to, the listener
    refuses to list it (a tunnel on this PC would connect from it too):
    then the agent's own port through `host.docker.internal` is the route
    if it answered the check above, and otherwise a companion on another
    machine.

  Docker Desktop lets every container reach every port this PC serves on
  `127.0.0.1`, the agent's own included, so the admin token is what keeps
  a container out of the agent's own routes: never put it in a container.
- **Docker on the same Linux machine as the agent.** Give the companion's
  container a fixed address on a user-defined Docker network (Compose's
  `ipv4_address`, on a network with a fixed subnet), set `bind` to that
  network's gateway address on the host (`ip -4 addr show` lists it), and
  list the container's address only: a subnet that holds the gateway is
  refused, by the own-address rule. If a host firewall such as ufw is on,
  allow the listener's port from that address only.
- **Another machine, with Docker or without.** The Windows steps above.
  Docker on another machine sends a container's connections from that
  machine's own address, so that is the address to list.

### Listener state

`GET /api/status-tokens` (admin token only) answers `status_listener` beside
the tokens, so you can see why a companion cannot connect without reading
the console. It never holds a token. These names never change.

| Key | Type | Meaning |
|---|---|---|
| `status_listener.enabled` | boolean | `status_listener.enabled` is `true` |
| `status_listener.listening` | boolean | The listener is serving now |
| `status_listener.bind` | text or null | The address, as configured (normalised when it can be used) |
| `status_listener.port` | integer or null | The port, as configured; `null` when it is not a whole number |
| `status_listener.allowed_clients` | list of text | The allowed addresses and networks, as configured (at most 16 shown) |
| `status_listener.not_listening_reason` | text or null | Why it is not listening, when it is switched on and is not, or when `status_listener` is not a block of settings or its `enabled` is neither `true` nor `false`; `null` otherwise |

### What it answers

- **200**: the reading, as above.
- **The connection closed, with no answer**: the client's address is not
  in `allowed_clients` (the agent's console names it), or 16 connections
  are open already.
- **400**: `refused: a header line in this request could not be read ...`
  (see [Relayed requests are refused](#relayed-requests-are-refused)), or
  `the status listener could not use this request ...` for a malformed
  request line or a target that cannot be read as a URL.
- **401**: `the status listener needs an X-Status-Token ...`, `this
  X-Status-Token is not one this agent issued, or it was revoked ...`,
  `the status listener never accepts the X-Agent-Token or an
  X-Device-Token ...`, or `a token is never accepted in the URL here ...`.
- **403**: `refused: this request came through a proxy or tunnel ...`,
  with `"reason": "relayed_request"`.
- **404** (with a good token): `the status listener serves GET
  /api/capacity, /api/health and /api/alerts only`.
- **405**: `the status listener answers GET only ...`, with `Allow: GET`,
  for POST, PUT, PATCH, DELETE, OPTIONS and HEAD.
- **415**: `refused: the agent takes no multipart/* or message/* request
  ...` (see [Relayed requests are refused](#relayed-requests-are-refused)).
- **414, 431, 501 and 505**: `the status listener could not use this
  request ...`, for a request line too long (414) or a header block too
  long (431), a method Python's HTTP server has no handler for (TRACE,
  CONNECT, a made-up one; 501), or an HTTP version it does not speak
  (505).

Every refusal closes the connection, except a 401 for a missing or unknown
status token and a 404.

## Relayed requests are refused

A tunnel client or a reverse proxy running on the agent's own PC
(cloudflared, ngrok, Tailscale serve or Funnel, IIS, nginx, Caddy)
connects to the agent from `127.0.0.1`, so a request it relayed from
anywhere in the world would look like one from this PC. The headers such a
relay adds to say who the real client was are the one sign left. So the
agent refuses a request that carries one of them, on its own port and on
the status listener, before any route runs, `/` and `/api/ping`
included: a 403 with `"reason": "relayed_request"` and an `error` that
says the agent must never be published through a proxy or tunnel. That
holds for a GET, POST, HEAD, PUT, PATCH, DELETE and OPTIONS; a method
neither port has a handler for (TRACE, CONNECT, a made-up one) is a 501
from Python's HTTP server instead, before anything reads it. The
header counts whatever its value, an empty one included. The console says
so once, and shows later refusals as 403 lines. No client of the agent
sends any of these: not the Windows app, a browser, the launchers or an
ordinary request of the test suites, which send them only to check the
refusal. Docker Desktop's port forwarding is expected to add none
either, but that has not been checked ([Docker](#docker)).

The connection is closed after the refusal, so nothing sent after the
refused request on that connection is read: a relay that forwards a
request's body could otherwise hide a second request inside it, one that
carries no relay header of its own. And a request with a header line the
agent cannot read as one (a space before the colon, no colon, a name with
a character no name may hold, a header folded onto a second line, a line
that ends the header block early) is refused with a 400 on both ports,
its connection closed too: Python's parser stops at such a line, so a
relay's header after it would never be seen. A `multipart/*` or
`message/*` request is refused with a 415 the same way: Python reads
whatever follows its header block as a message or as parts, each with
headers of its own, where a relay's header could hide with no sign at
all. No route takes either type.

### Relayed requests

| Header | Added by |
|---|---|
| `Forwarded` | RFC 7239; nginx, Caddy, Traefik and HAProxy when set to add it |
| `Via` | Any proxy that follows RFC 9110; Squid, Varnish, Apache, Akamai, CloudFront |
| `X-Real-IP` | nginx configurations, Traefik |
| `True-Client-IP` | Cloudflare, Akamai |
| `X-Client-IP` | Assorted load balancers |
| `X-Cluster-Client-IP` | Rackspace and Riverbed load balancers |
| `Fastly-Client-IP` | Fastly |
| `CDN-Loop` | RFC 8586; Cloudflare and other CDNs |
| `X-Original-Forwarded-For` | Kubernetes ingress-nginx |
| `X-Forwarded-*` | Any header starting `X-Forwarded-` (`-For`, `-Host`, `-Proto` ...): nginx, Caddy, Traefik, HAProxy, Apache, IIS, ngrok, cloudflared, Tailscale serve |
| `CF-*` | Any header starting `CF-` (`CF-Connecting-IP`, `CF-Ray` ...): Cloudflare and cloudflared |
| `Tailscale-*` | Any header starting `Tailscale-`: Tailscale serve and Funnel |
| `X-ARR-*` | Any header starting `X-ARR-`: IIS Application Request Routing |

The refusal names a header by the label in the first column, never by the
name as sent. Which product adds which header is taken from their
published behaviour, not from a capture here.

This is a seat belt, not a lock. It cannot see a reverse proxy set up to
add none of these headers (nginx's plain `proxy_pass` adds none, nor does
HAProxy without `option forwardfor`), or a raw TCP tunnel or port forward
(`ssh -R`, `ngrok tcp`, `netsh interface portproxy`, a router's port
forward), which add nothing at all.

The `Host` header is not checked. The names a legitimate client uses are
many (`127.0.0.1`, `localhost`, `host.docker.internal`, this PC's address,
its name, its `.local` name) and no list is right in every home. What a
`Host` check usually defends against, a web page that rebinds a name to
`127.0.0.1`, gets nothing here, because every route that returns data
needs a token sent in a header such a page cannot know. And a tunnel can
rewrite `Host`, so it would not catch one anyway.

## Never through a tunnel

A tunnel or reverse proxy that makes anything reachable from away must end
**at the companion**, never at the agent, the status listener or the
Drobo. Do not put the agent on the internet: not through a port forward, a
reverse proxy, or a tunnel that publishes it, even when the companion
itself is reachable from away. Route only to the companion, never add the
agent as a destination, and never pass the agent's answers or a token
through. A companion may show its own users a conclusion it drew ("the
Drobo is rebuilding, so uploads are paused"); it must not relay the agent.

The status listener is for your own network only. It refuses any address
outside the private ranges, and the agent refuses relayed requests, but
neither can see a raw TCP tunnel, so this rule is yours to keep.

The same goes for a VPN on the companion's own machine that forwards
onward into your home network (a subnet router, a WireGuard server). Set
up that way, it usually hands a device away from home onto your network
under the companion's own address, so the listener's allow-list cannot
tell that device from the companion, and the status token is then the
only thing in its way. Keep this PC's address out of what such a VPN
routes, or limit it with the VPN's own access rules so that nothing away
from home reaches this PC.

## Stability

These never change: the header names, the three routes, every key and
alert id listed on this page, the listener's settings
(`status_listener.*`), the `status_listener` keys `GET /api/status-tokens`
answers, `"reason": "relayed_request"`, the headers refused, and the example
file's name, its keys (`about`, `made_up_times` and the three in it,
`states`, each state's `description` and `answers`, and the four requests
that key the answers) and its state names. New keys may be added to these
answers, so ignore keys you do not know, and new states may be added to the
examples, whose values follow the agent. The fixed sentences may be
reworded, but only together with this page. On every push the agent's tests
check every key listed here against its real answers, every alert id and
fixed sentence against the alert rules in its code, the listener's
settings, its state and the refused headers against the code, and the
example answers against its real answers in each state, on both ports, so a
change that broke this page would fail them.

Nothing has yet been tried with a real companion: this page, the routes,
the example answers and the status listener are checked by the agent's own
tests, against the simulated Drobo and on this PC's own loopback addresses.

# Changelog

Every release lists what changed since the one before, so anyone building on
this can see what moved. Dates are the day the work landed, not the day it was
released. Every push to this repository carries this file.

## Unreleased

### Added
- **The three companion answers say when their reading was taken.**
  `GET /api/capacity`, `/api/health` and `/api/alerts` (and `?all=1`)
  now end with `reading_taken_at`, when the agent took the reading the
  answer comes from (Unix seconds on the agent's own clock), and
  `reading_age_seconds`, how old it was when the agent answered (whole
  seconds, worked out on the agent's clock). Both are `null` while the
  Drobo is unreachable, because the zeros served then are not a reading;
  the age is `null` too when the agent's clock was set back after the
  reading; and before the first reading capacity and health still answer
  `{}`, and the alerts `{"alerts": []}`, with neither key. The keys are
  the same on the agent's own port and on the status listener, and for
  every token. Until now none of the three said when, and the companion
  page pointed at an alert's `last_seen`, which says nothing when no alert
  stands. The Windows app and the browser dashboard read neither key.
  (2026-12-19)
- **Example answers for companion services.**
  `docs/companion-services-examples.json`, beside the companion page,
  holds what a status token reads from the three routes in ten states (no
  reading yet, healthy, rebuilding, a drive warning, a failed drive,
  filling up, nearly full, unreachable, unreachable while rebuilding, and
  reachable again), from the simulated Drobo with made-up times, so a
  companion can build a stand-in for the agent from data.
  `py tools/companion_examples.py --write` makes it by reading both the
  agent's own port and the status listener, and refuses if they differ;
  `test_agent.py` runs the tool's check and fails when the file no
  longer matches the agent's real answers or the page. The simulator has
  three new faults for it, a relayout, a fill level and not answering at
  all, each cleared by its reset. Tried only offline, against the
  simulator: no real companion has read the examples or the new keys, and
  no real Drobo has given them. `test_agent.py` 530 checks to 543,
  `test_drivers.py` 147 to 152. (2026-12-19)
- **A status-only listener for companion services, off by default.** A
  companion on another machine, or in a container, used to reach the
  agent only by binding the whole agent to the network, which put the
  admin token's routes, the writes and the dashboard there too. The agent
  can now open a second, separate port (7421 unless changed) that answers
  `GET /api/capacity`, `/api/health` and `/api/alerts` to an
  `X-Status-Token` and nothing else, while `agent.bind` stays
  `127.0.0.1`. It is off until `config.json`'s new `status_listener`
  block says `"enabled": true`, and does not start, saying why, without
  an `allowed_clients` list. It binds one IPv4 address and lets in only
  the addresses and networks listed (at most 16), all of them loopback,
  10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 or 169.254.0.0/16: anything
  the internet routes is refused, and so are 100.64.0.0/10 and all of
  IPv6, because a mesh VPN such as Tailscale gives a phone away from home
  an address in either. A connection from any other address is closed
  before a byte of HTTP. With a bind other than loopback, an entry that
  holds the listener's own address or a loopback one is refused, since a
  tunnel on the same PC would connect from either. It refuses the admin
  token and a phone's token (401, even beside a good status token, in
  words that never repeat a token), a token in the URL, every method but
  GET, and every other path, `/api/ping` included, so a request without a
  token learns nothing about the agent; it serves no page, no event
  stream and no CORS, and at most 16 connections at once. When it cannot
  start the agent runs on without it, says why on its console and in
  `GET /api/status-tokens` (a new `status_listener` key beside the
  tokens), and tries a taken port or a missing address again every 30
  seconds. Reads there count as the token's use and stay out of the
  console, as on the agent's own port. A refused request's small body is
  read before the refusal, as on the agent's own port, so the client gets
  the refusal rather than a reset connection. Switched on, the listener
  warns on the console whenever `agent.bind` is anything but a loopback
  address, since a network address puts the admin routes on that network
  too. `docs/companion-services.md` has the settings, a Windows Firewall
  rule scoped to the companion's address, and Docker on the same machine
  or another. Proven by `test_agent.py` on this PC's own loopback
  addresses (458 checks to 530 with the changes below); it has never run
  on a real home network, no real companion has used it, and the firewall
  rule and Docker Desktop's path have not been checked. (2026-12-10)
- **The Windows app issues, lists and revokes status tokens.** A new
  card in the Tools tab's Advanced Configuration area, behind the in-app
  sign-in: a name, then the token shown once with a Copy button and a
  sentence saying it will not be shown again (put away on Lock, on a
  change of Drobo, on every reload of the card and when the window is
  hidden to the tray); the issued tokens with when each was issued and
  last used since the agent started, in local time; Revoke, after a
  confirmation. It shows the status listener's state when the agent
  reports it: off, listening with its address, port and allowed clients,
  or why it is not, the agent's reason after a colon as on its console.
  Copy asks Windows to keep the token out of clipboard history. A revoke
  answered after the card was locked, reloaded or moved to another Drobo
  is not reported on the card that replaced it, and one that got no
  answer says it cannot tell whether the token was revoked and reads the
  list again, which shows it. Each row's Revoke button tells a screen
  reader which token it revokes, by name and issue date. Nothing on the
  card reaches the Drobo. Its parsing and words live in
  `StatusTokenText.cs`, checked in the app's own tests, including that the
  app's error log never keeps a status token; the card itself has not yet
  been seen on a Windows screen. (2026-12-10)
- **A read-only status token for companion services.** Another program on
  your own machine or network can now read the Drobo's real capacity, its
  pack health and the alerts standing now, without the admin token. The
  admin issues one at `POST /api/status-tokens` (shown once), lists them
  at `GET /api/status-tokens` and revokes one at
  `POST /api/status-tokens/revoke`, effective at once. The token is sent
  as its own header, `X-Status-Token`, never in a URL, and is never taken
  for the admin token or a phone's; it opens `GET /api/capacity`,
  `GET /api/health` and `GET /api/alerts` and opens nothing else: every
  other route that asks for a token refuses it, every POST included, with
  a 401 that names the three routes. Those
  three are answered from the agent's last reading, so a companion never
  causes a connection to the Drobo or a write of any kind. The agent keeps
  only each token's SHA-256, in `status_tokens.json` beside `config.json`
  (at most eight), and when it was last used only in memory; a status
  token's routine reads stay out of the agent's console, its refusals do
  not. Alert messages are written for the owner: the `unreachable` one can
  name the Drobo's serial, addresses and MAC addresses, so a companion
  shows its own conclusion, never the messages.
  `docs/companion-services.md` lists every key and alert id a companion
  may rely on; the tests check each key against the agent's real answers
  and each alert id against the alert rules in its code. The first
  companion is Drobo Pic REBORN, the maintainer's separate photo project,
  kept private: Drobo volumes are thin provisioned, so the free space a
  share reports is not real. Never put the agent on the internet for a
  companion, through a port forward, a reverse proxy or a tunnel that
  publishes it, even when the companion itself is reachable from away. No
  app screen issues tokens yet. (2026-12-06; on 2026-12-10 the Windows app
  gained a card that issues them, and a status token began reading each
  alert's message as a fixed sentence: see the entries above and under
  Changed.)
- **The agent searches this PC's own networks when nothing else finds the
  Drobo.** On the maintainer's own PC, with a fresh clone and no address
  saved, the agent found no Drobo by mDNS, and the records showed that
  mDNS had never been seen to find a real Drobo: it was built from the
  firmware's `/etc/avahi/services/nasd.service` and tested only against
  simulated replies, and every run on real hardware had the Drobo's
  address saved. The maintainer approved a search that looks "in the most
  common ways first then scale up". Its steps, in order: the devices this
  PC already knows of (its ARP table), the /24 of the adapter that routes
  outward, the /24s of other private adapters with devices on them, and,
  only when the app's picker asks, the rest of a wider network whose mask
  was read from the PC. It touches private (RFC 1918) addresses, plus
  self-assigned 169.254.x.x neighbours from the ARP table only when this
  PC itself has a self-assigned address (those are never swept), never
  this PC's own, at most 1024 addresses and 15 seconds per run, 64
  probes at once, with a 1-second connect and a 3-second wait for the
  greeting, and writes nothing: each probe connects to port 5000 and reads
  what the Drobo pushes, as a reading does, and a test now fails if a
  probe writes a byte. The picker's reply can list two runs together, so
  its counts can add up to more than 1024. It runs at the first miss, then
  at most every 10 minutes for as long as the Drobo is missing, on
  whatever network the PC is on. After the Drobo was found and lost again,
  the next run may come 60 seconds after the last one, until a run right
  after a loss finds it nowhere new; a Drobo that keeps dropping off at
  its own address is then searched for every 10 minutes, not every
  minute. A fixed `"host"` that stops answering is looked for the same
  way, this search included; `"discovery_sweep": false` keeps the agent to
  the addresses it knows, the hostname and mDNS. What it finds is kept in
  memory only. It has not yet run on a real network. (2026-12-02)
- **A private way to report.** A new `SECURITY.md` says how to report
  something that should not be public -- a security problem, or
  diagnostics a tester cannot redact -- through the repository's
  **Security** tab -> **Report a vulnerability** (GitHub's private
  vulnerability reporting). Only the tester, the maintainer and anyone
  the maintainer adds can see it. It asks for no password, access token
  or capture even there. The tester guide, the tester tasks, the report
  form, the README and the release text link it. (2026-11-20)
- **The tester guide says how far each change to a Drobo is proven.**
  `TESTING.md`, which ships in the install folder, now has a table of
  every change the app can make on a Drobo -- Identify, LED brightness,
  spin-down, share access, share create, share delete and DroboApps
  Start/Stop -- with where it is in each app and whether it is proven on
  a Drobo 5N, in the same sentences both apps show. It asks testers to
  use a throwaway share for create and delete and to report the result's
  words and colour, and to close the original Drobo Dashboard first. A
  new "If your Drobo is not a 5N" section says which warnings may look
  odd there and asks for a first session of reading only. (2026-11-20)
- **The tester guide covers the first session's dead ends.** `TESTING.md`
  now says how to type the Drobo's address when it is not found
  (disconnect any VPN and press Refresh first), what happens with two
  Drobos, what to copy from the agent's window if the app never gets past
  the first screen, what to do when another program holds the agent's
  port (the app's AGENT address does not follow a changed `agent.port`,
  so it is set by hand), what Copy diagnostics masks and that the error
  dialog's text copies with Ctrl+C, what the browser's download warning
  looks like, and, in a new Updates section, that Check for Updates is
  off on purpose and new versions are on the Releases page. (2026-11-20)
- **The tester tasks say what each one needs.** `docs/testers-tasks.md`
  has a "What you need" section: the installed app for some tasks, and
  for the `py` commands and the capture a copy of the repository and
  Python 3, which the installer does not carry. It says where the
  Drobo's address is shown, and gives other models an installer route.
  (2026-11-20)
- **Both apps say which writes are not yet proven on a real Drobo, where
  the buttons are.** Nothing a tester could see said that share delete
  and DroboApps Start/Stop have never been sent to a real Drobo, or that
  share create was applied once, before its acknowledgement fix, and not
  re-run since. Now the Windows app's New share dialog and the browser's
  "Add or remove shares" say creating a share is not yet proven and to
  try a throwaway name first; both delete confirmations say this app's
  delete has never been sent to a real Drobo and to try it first on an
  empty share made for the purpose; the DroboApps card and the browser's
  "Installed on the Drobo" panel say Start and Stop have not yet been
  tried and ask for a Tester report if one misbehaves; and the share
  access editor in both says, in one sentence, that only the Everyone
  row is proven and that rows for named accounts, and share changes on a
  Drobo with user accounts, are untried. The create and delete notes
  also say share changes on a Drobo with user accounts have not been
  tried, because every share write resends the Drobo's user list as it
  was read and a list with accounts in it has never been seen. These are
  labels, not refusals: nothing is hidden or blocked, no gate moves, and
  nothing sent to a Drobo changes. The sentences live in
  `agent/drobo_agent/tester_notes.py` for the agent and the browser and
  in `TesterNotes.cs` for the Windows app, and `test_agent.py` checks the
  two copies say the same words. (2026-11-20)
- **The Drobo picked is the Drobo watched.** A new agent route, `POST
  /api/drobo/select`, takes `{"host": ..., "esa_id": ...}` (`esa_id`
  optional). It reads that address's status greeting -- no login, and
  nothing sent that changes the Drobo -- checks the serial, keeps the
  choice in `config.json`, and switches the running agent with no
  restart. On a first run it accepts whatever answers and pins its
  serial; the paired Drobo is accepted at any new address; a different
  Drobo only when `esa_id` names it; and nothing is saved when nothing
  answers, the serial is not the one asked for, or the file cannot be
  written. In automatic discovery the address goes first in
  `manual_discovery_ips` and `host` stays `"auto"`, so mDNS still finds a
  Drobo that later moves; a fixed `host` is replaced. Choosing the Drobo
  the agent is already reading, and that answers, changes nothing and
  rewrites nothing. The browser dashboard gains a "Find the Drobo"
  address box while the Drobo cannot be reached; a Drobo that is not the
  paired one is refused there with both serials named, and the box then
  offers a deliberate "Watch <name> (<serial>) instead" button. On the
  simulated Drobo, a real address is refused with advice to exit the
  app, which stops the simulator, and start the real agent. Tested
  against loopback fakes, not yet on a real Drobo or in the Windows app
  on a PC. A change made afterwards from a page or window still showing
  the first Drobo is refused, not sent to the second (see Fixed,
  2026-11-21). (2026-11-20)
- **A Tester report issue form.** Opening an issue on this repository now
  offers a form that asks for what `TESTING.md` already called the most
  useful report: the app's version, how it was run (the MSI, from source,
  or the simulated Drobo), the Windows app or the browser dashboard, the
  Drobo model and firmware, the Windows version, what was done, and what
  happened against what was expected, with an optional box for Tools >
  Copy diagnostics or the agent window's output. Before it can be sent,
  two boxes must be ticked: that serial numbers, IP and MAC addresses, the
  Drobo's name, share names and the tester's Windows user name have been
  removed (the agent's window can print a path under `C:\Users\`), and
  that no packet capture is attached, since one can hold the Drobo's
  password. A blank issue was still allowed (blank issues were switched
  off on 2026-11-20, below, under Changed), and the issue chooser links
  the tester guide. `TESTING.md` and `docs/testers-tasks.md` now point at
  the form, and `TESTING.md`, which ships in the install folder, now names
  what to remove before sending diagnostics instead of saying "anything
  you would rather not publish". (2026-11-08)
- **Screenshots in the README.** A short "What it looks like" section
  shows the browser dashboard's status overview, its alert list with a
  drive failed on purpose, and its network and shares panel, all taken
  against the simulated Drobo, so every name, serial and address in them
  is made up. They are in `docs/images/`. Screenshots of the Windows app
  are still to come: they need a Windows PC. (2026-11-08)

### Fixed
- **A request target that is no URL is a 400, not a dropped
  connection.** A GET or POST to the agent's own port whose target
  Python cannot read as a URL (a `[` with no `]`, as in
  `http://[::1/api/status`) raised an error in its handler: the agent
  printed a traceback on its console and closed the connection with no
  answer, and, the target being read first, a relayed one got no 403.
  It is now a 400 whose `error` repeats nothing the request sent, its
  connection closed, after the relayed-request check, so a relayed one
  is still the 403; the new status listener answers such a target the
  same way. Found in review; proven offline by `test_agent.py`. (2026-12-10)
- **The installer test no longer lets msiexec close programs itself,
  the likeliest cause of the CI runs that hung.** The sampler's first
  six runs, on 2026-12-11, went one passed and five hung, and its
  once-a-second record placed four of the five freezes at the uninstall
  (`msiexec /x`) and none in the second launch: those four went silent
  within about two seconds of it starting, and the fifth a second or so
  before it, while checking the update shortcut. The section statuses
  had lagged a section or two behind the test, so the reading in the
  entry below was wrong. Memory never ran short. A quiet msiexec that
  must remove a file another program holds shuts that program down
  through Windows Restart Manager, which, by Microsoft's documentation,
  sends a console program a Ctrl+C. Windows delivers a Ctrl+C to every
  process attached to that console, and on a GitHub runner the
  runner's own processes presumably share one (not checked), so this
  would end the runner, the test and the sampler together, as every
  hung run showed. Every msiexec call in `windows/test-installer.ps1`
  now passes `MSIRESTARTMANAGERCONTROL=Disable`, so msiexec closes
  nothing. Before each one the test asks Restart Manager which
  processes hold the product's files, names them, and waits up to a
  minute for them to let go. A holder still there makes msiexec exit
  3010, which fails its check with the holder named, and a question
  Restart Manager cannot answer mid-wait ends the wait saying so,
  rather than that the holder let go. Its first six runs on Windows,
  the same day, all passed with 85 checks each, against five of six
  hung on the commit before. In one of them, at the first uninstall,
  Restart Manager named the holder: `provjobd`, a process of the GitHub
  runner's own, which it counts as a console program, the kind a quiet
  msiexec sends a Ctrl+C. The test waited 3.4 seconds for it to let go,
  and the uninstall then exited 0. The same process was the busiest in
  at least one of the sampler's last three samples before the silence
  in four of the five hung runs, and never showed up in the passing
  one. That such a Ctrl+C is what ended those runs is inferred, not
  seen: a run that hangs leaves no word, and the fix stops it from
  happening. Which of the product's files `provjobd` held, and why the
  companion listener's commit made that more likely, are not known.
  (2026-12-11)
- **A hung installer run leaves its trail on the commit.** The first
  four runs of the watched lifecycle step, on 2026-12-10, went two
  passed and two hung exactly as before: the step's 12-minute stop never
  ran, the job ran out its new 30-minute limit, and not one of its
  section notices reached GitHub, while a passing run showed all nine.
  So the runner itself stopped, not only the test, and a notice from a
  step that never ends is never shown. The step now also sets a status
  on the commit, one context per run: when it starts, at each section
  ("reached <section> at <time>"), every 20 seconds with the free memory
  and the three largest processes, and when it ends, saying what the
  step decided. A status reaches GitHub the moment it is sent, so a run
  that hangs shows where it stopped and what the machine looked like
  just before. The job gains `statuses: write` for this and nothing
  else. Tried only on Linux with stand-ins for PowerShell and curl.
  Its first six runs, the same morning, went four passed and two hung,
  and both hung trails end the same way: a status saying the test had
  reached "Second launch while the first agent runs", about three
  seconds after that section began, then nothing at all, the step's
  own heartbeat included; a passing run gets through the whole section
  in about two seconds. (That placed the freeze in the second launch,
  which was wrong: the sampler below found it at the uninstall that
  follows; see the entry above.) The same morning six runs of the code
  before the companion listener's commit, side by side on the same runner
  image, went five passed and one hung, against four of six hung on
  the working branch: the change makes a freeze that was already there
  far more likely, and whatever stops the run stops the runner too,
  and everything the job started with it. The step now also runs a
  sampler beside the test, its own process, which about every second
  sets a status of its own with the free memory, the process that used
  the most CPU since the last sample, the largest process and the test
  log's last line, so the next freeze shows which step it happened in
  and whether memory ran out. Not yet run on Windows when written;
  tried on Linux under PowerShell 7 against a stand-in for GitHub.
  (2026-12-11)
- **The installer lifecycle test can no longer restart the machine it
  runs on, and a stuck one is stopped with a trail.** Every msiexec call
  in `windows/test-installer.ps1` is quiet, and a quiet Windows Installer
  that needs a restart, because a file it must replace or delete is in
  use, can restart the machine by itself. The test passed neither
  `/norestart` nor `REBOOT=ReallySuppress`, so a tester running it by
  hand could have had their PC restart without warning. It now passes
  both: such an install or uninstall exits 3010 and fails its "exit code
  is 0" check, printing the lines of msiexec's log that name the file and
  the process holding it. msiexec is waited on for at most ten minutes
  instead of without limit, each process query for at most 30 seconds,
  and stopping the app and the agent before an uninstall waits until
  both have exited (at most 15 seconds) instead of a fixed 0.8. In CI,
  five runs of the installer job from 2026-11-08 to 2026-12-10 ran into
  the job's 45-minute limit and left no log, each ending exactly 55
  minutes after it started: two on the companion listener's commit, one
  the first run of the network-search change (whose code passed an hour
  later), and two on commits that changed no code and had already
  passed on the working branch. In the two on the companion listener's
  commit the lifecycle step was still running past the 20-minute limit
  the 2026-12-03 fix below gave it, so that fix never caught them; the
  three earlier runs came before that limit. Their cause is unproven; a
  quiet msiexec restarting the runner is the leading suspect. The step
  now runs the test in the background and watches it: it shows the log
  as it grows, leaves a notice at each section but Preflight and the two
  Verify sections, and after 12 minutes lists every process and stops
  the test itself. The job's limit drops from 45 minutes to 30. The step
  also ended silently when the log held no result line, before its
  summary and error could say so; it now prints both. None of this had
  run on Windows when it was written: the step was tried only on Linux
  with a stand-in for PowerShell, so the installer job on this push is
  its first run, and the restart-reason lines and the 12-minute stop
  run only when an install needs a restart or the test hangs.
  (2026-12-10)
- **A hung installer lifecycle test now leaves a log.** On 2026-12-03 the
  lifecycle test of the network-search change ran into the installer
  job's 45-minute limit. The test writes its output to a file that is
  printed only when it ends, so the runner was stopped with nothing
  printed, and no log of that job could be read. The test step now has
  its own 20-minute limit; a later step prints whatever the test wrote
  when it did not finish by itself, and the logs are still uploaded. Each
  section heading in the test's output now carries the time, so a stall
  shows where it happened and for how long. (2026-12-03)
- **`allowed_subnets` applies before the sweep connects.** It used to be
  checked only after the sweep had connected to the whole /24. This
  affects SDK callers only, since the agent has no such setting.
  (2026-12-02)
- **The sweep never touches a public address**, and with no network it no
  longer sweeps 127.0.0.0/24. A non-private range is refused before any
  socket opens. (2026-12-02)
- **"Could not find the Drobo" says what really happened.** It lists the
  steps in the order they run, says what the network search did, and no
  longer names a hostname that is not set. (2026-12-02)
- **The Windows app's messages can be selected and copied.** Every
  status, result and error line a tester might quote -- the picker's
  status, search error and manual-add result; the line under the device
  name, where an agent-unreachable or token message appears; the
  Network, Firmware, guest-access, link-speed, rebuild and
  hardware-health notes and the footer; the Shares, Alerts, Settings,
  DroboApps and event-log errors and results; each alert's and
  event-log line's message; the Settings and Tools values and versions
  and every action and status line there; the new-share, delete-share
  and connect dialogs' error line; and the file browser's path and
  state lines -- is now a read-only text box that looks like the plain
  text it replaced (`CopyableText`, styled in `App.xaml` so the dialogs
  get it too). Ctrl+C and Ctrl+A work, and its right-click menu has
  Copy (the selection, or the whole message when nothing is selected)
  and Select all; it is never a tab stop. Labels, headings, rows inside
  clickable lists and the drive-bay rows stay plain text, and no
  message's wording changed. Until now every message was a WPF
  TextBlock, which cannot be selected, so on the maintainer's own PC an
  error could only be retyped into a report. The Alerts tab no longer
  rebuilds its rows on every 10-second poll while they read the same
  (key, severity, message, "since" and "cleared"; `AlertRowText`), so
  a selection in an alert is not taken away mid-copy; the rows still
  refresh when an alert comes, goes or changes, and about once a minute
  as "since Nm ago" moves on. The line under the device name now wraps,
  so a long refusal or the agent's "could not find the Drobo" error is
  read in full rather than cut off at the buttons. Built with no
  warnings; how it looks and behaves on a Windows screen awaits a
  Windows run. (2026-11-25)
- **A refused token is read again once, and the refusal says where to
  look.** When the agent answers 401 to `/api/status` or to the
  picker's network search (`/api/discover`; not the typed-address check,
  `/api/discover?host=`, which still reports the HTTP error), the
  Windows app reads its token again from the same
  config files (a launcher's `--agent-config` still wins outright and is
  the only one) and retries once, only if the token changed; it never
  loops. If the agent still refuses, the status line no longer says
  "Token rejected. Check the token from the agent's config.json." and
  the picker -- its search, and a row's Connect -- no longer says "The
  agent rejected that token. Enter the right one below." All three now
  say which agent refused, which config file
  the token was read from -- the user's own folders written as
  `%LOCALAPPDATA%`, `%OneDriveCommercial%`, `%OneDrive%` or
  `%USERPROFILE%`, so neither a user name nor a work OneDrive's
  organisation name is shown -- that another agent on the port (an
  installed copy, or the simulated Drobo) is the other usual cause, and
  to check that file; a typed or missing token is said as such.
  Connect does not read the token again or resend its request: the
  search that listed the row has already done that. On the
  maintainer's own PC `START DROBO DASHBOARD.bat` started the app before
  the agent, so on a fresh clone the app read no token, the agent then
  wrote `config.json` with a new one, and every request was refused
  until a restart, under a message that pointed at neither cause. This
  fix is in the app; the repository launcher's start order is fixed in
  the next entry. The wording is checked by the Windows test program;
  the retry against a real agent awaits a Windows run. (2026-11-25)
- **`START DROBO DASHBOARD.bat` starts the agent first and waits for
  it.** The repository launcher opened the Windows app and only then ran
  `py agent\run_agent.py` in its own window. The app reads its token
  once, as it starts, so on a fresh clone, where the agent had not yet
  written `agent\config.json`, the app started with no token, the agent
  then wrote one, and every request was refused with "Token rejected"
  until the app was restarted; this is what happened on the maintainer's
  own PC. The launcher now asks the agent's `/api/ping` first, as the
  installed launcher has since 2026-11-20, on `agent.port` from
  `agent\config.json` (7420 by default). If an agent already answers it
  starts none and says so: the app uses this checkout's token, so an
  installed copy's or the simulated Drobo's agent will refuse it, and it
  says which window to close or to exit the app, and to restart the PC if
  an agent still answers after that (a simulated Drobo whose launcher
  window was closed is a `python.exe` with no window, which exiting the
  app no longer stops; the README and the tester tasks say the same).
  Otherwise it starts the agent in its own minimised window, **Drobo
  Dashboard REBORN - Agent (from source)**, which stays open with the
  reason if the agent stops, waits up to 20 seconds for an answer, and
  then opens the app with `--agent-config` as before; if the agent never
  answers it says so and opens the app anyway. Without `curl.exe` it
  waits 5 seconds. With no app built it prints the browser dashboard's
  address itself. The agent no longer runs in the launcher's window:
  testers close the "(from source)" window to stop it, and the
  launcher's own window closes by itself unless a message needs
  reading. The agent's window is started on the checkout's full path,
  quoted so that an `&` in it -- a work OneDrive folder carries the
  organisation's name, which often has one -- or a `^`, `|`, `<` or `>`
  cannot split the command and leave no agent running. The README and
  the hardware-session steps describe the new window. The simulator
  launcher already waited, and is unchanged. Read
  twice for syntax here; only a Windows PC can prove it. (2026-11-25)
- **"Could not find the Drobo" names the Windows firewall.** On the
  maintainer's own PC the agent found no Drobo by mDNS on a fresh config,
  for a reason not yet known. One possibility, unconfirmed, is Windows
  Defender Firewall dropping the search's replies to Python, after a
  first-run firewall prompt closed with Cancel or with Python not allowed
  on the Private profile; an installed copy's bundled `python.exe` is new
  to every tester's firewall in the same way. The agent's advice, which
  is also the text of its "cannot reach" alert, now says after the VPN
  check that the firewall may block the search's replies to Python, and
  how to allow it: Windows Security, Firewall & network protection,
  Allow an app through firewall, press Change settings, and tick
  Private, never Public, for `python.exe` (for an installed copy, the one
  in its folder). The step that says to type the Drobo's address adds
  that this skips the search altogether. `TESTING.md` and
  `docs/running-the-agent.md` give the same steps in short.
  `test_drivers.py` checks the sentence's place and its Private-only
  wording (92 checks, from 88). (2026-11-25)
- **A change made from a view of the other Drobo is refused, not sent
  to it.** `POST /api/drobo/select` (above) can switch the Drobo a
  running agent watches, and no change said which Drobo it was made
  against, so a share deleted from a browser page or window still
  showing the first Drobo went to the second Drobo's share of the same
  name; the same could happen when an agent with no serial pinned
  restarted and found the other unit. Every route that changes a Drobo
  -- Identify, LED brightness, spin-down, share access, share create,
  share delete and DroboApps Start/Stop -- now takes an optional
  `esa_id`, the serial of the Drobo the change was made against (in the
  JSON body; Identify's body carries nothing else), and answers 409 with
  `"reason": "another_drobo"` and `"outcome": "failed"`, naming both
  serials and sending nothing, when the agent now watches another. A
  change without `esa_id` goes ahead as before, so a script or an older
  front end still works. `GET /api/shares` gains `esa_id`, the Drobo its
  list was read from, and a cached list of another Drobo is read again
  rather than handed out. Both apps send the serial: share changes the
  one their share list came from (an armed delete the one its row was
  armed on), the rest the Drobo of the latest reading. A reading of
  another Drobo puts away what was read from the first: the browser
  dashboard disarms an armed delete, reads its shares and settings
  again, and puts its app list away until it is asked for again; the
  Windows app clears its DroboApps list and the
  Settings tab's network settings and re-reads the Advanced
  Configuration card's values. Nothing sent to a Drobo changed, and no
  route, key or gate was renamed or moved. Tested against two loopback
  fakes and the simulator, with every SDK write replaced by a recorder;
  the Windows app's half compiles and its rules are tested off Windows,
  but it has not been watched on a PC. (2026-11-21)
- **Opening the app again no longer starts a second agent.** The Start
  Menu and desktop launcher started the agent every time and then waited
  a fixed 2 seconds. The agent's window stays open after the app closes,
  so every later launch added another agent, and 2 seconds is shorter
  than the agent's own start-up (looking for the Drobo alone listens for
  3 seconds), so the app could open to "Is the agent running?" or ask
  for a token the agent had not yet written. The launcher now reads
  `agent.port` from `%LOCALAPPDATA%\DroboDashboardReborn\config.json`
  (7420 if it is not there yet) and asks the agent's `/api/ping` on it.
  If the agent answers, it only opens the app. Otherwise it starts the
  agent and waits up to about 20 seconds for it to answer before opening
  the app; if it never answers, the app opens anyway and the launcher
  says to look at the agent's window. On a Windows 10 older than version
  1803, which has no `curl.exe`, it starts the agent and waits 5 seconds
  instead. The checks for this run only in CI's installer job, which had
  not run them when this was written, and it has not been tried on a
  tester's PC. (2026-11-20)
- **A second agent explains itself and closes.** The agent now claims
  its port before it looks for the Drobo. When the port is taken it
  prints one sentence instead of a traceback: "An agent is already
  running on port N; this one will close." (exit status 3), or "Another
  program is using port N; change agent.port in <config path>." (exit
  status 1). It tells the two apart by asking `/api/ping` on that port,
  and waits long enough to recognise an agent that is itself still
  starting. In an installed copy, `Run-Agent.bat` treats exit status 3
  as nothing wrong: it says the agent is already running and closes its
  own window after 10 seconds. On Windows the agent's server no longer
  asks for `SO_REUSEADDR`, which there lets a second agent bind beside
  the first, both then reading the Drobo (reasoned from Windows'
  documented behaviour; the check that the second bind now fails runs
  only on CI's Windows runner, which had not run it when this was
  written); `SO_REUSEPORT` is refused everywhere. `test_agent.py` gains
  twelve checks for this, all on loopback, and
  `windows/test-installer.ps1` gains thirteen for the launcher, the guide
  and the tooltip below. Their first CI run (2026-11-21) failed five of
  them through a fault in the test itself, which read a count of one
  agent as blank; the behaviour they check had worked, and the test is
  fixed. (2026-11-20)
- **The Uninstall shortcut no longer claims to remove your settings.**
  Its tooltip said it removed "its settings and its access token". It
  never did: both are kept in `%LOCALAPPDATA%\DroboDashboardReborn`, as
  `TESTING.md` says. The tooltip now says they are kept. (2026-11-20)
- **The shares guide is in the installed copy.** The Tools tab's "Open
  the guide" button appears only where the app finds
  `docs\accessing-your-files.md`, and no install carried that file, so
  the button was hidden in every installed copy. The MSI now puts the
  guide in a `docs` folder beside the app. (2026-11-20)
- **An unexpected error in the Windows app shows the whole error, and
  leaves it in `app.log`.** The last-chance handler showed the
  exception's message alone, and errors in background tasks were
  swallowed, so a tester had nothing to report. The message box now
  shows the error's type, message and stack (up to 6000 characters), and
  Ctrl+C copies it; since the box asks for it to be posted, names,
  addresses, serials and the Windows user name in it are replaced with
  placeholders, and if masking fails the box shows the full text and
  asks for it to be read before posting. The full text, with the app
  version and the time, is appended to
  `%LOCALAPPDATA%\DroboDashboardReborn\app.log`, with only the agent
  token and passwords removed, for the tester's own use; the folder is
  created if needed, writing it never throws, and past 1 MB the file is
  cut back to its newest half. An error on one of the app's own threads,
  which still ends the app, is now logged and shown first, and an
  unobserved background-task error is logged rather than swallowed.
  Like `config.json` and `settings.json`, `app.log` is kept on
  uninstall. The formatting, masking and trimming
  are tested off Windows; the handlers firing in the running app have
  not yet been seen on a PC. (2026-11-20)
- **Connect in the Windows app opens the Drobo that was clicked.** The
  "type its address" box probed the address, said "Found <name>", and
  Connect then opened a dashboard that stayed unreachable, because
  nothing could change the address the agent used; with two Drobos,
  clicking the second opened the first. Connect on any picker row --
  found, typed, or the remembered Drobo at start-up -- now asks the agent
  for that row's Drobo first, and the dashboard opens only once the
  agent has switched; otherwise the agent's sentence is shown and the
  rows stay. While the agent answers, the picker says "Asking the agent
  to watch <name>…" and its rows are disabled. The start-up reconnect to
  the remembered Drobo sends the address alone, so launching the app
  never moves the agent onto another Drobo, and it leaves `config.json`
  as it is; only a click switches. (2026-11-20)
- **Switching to another Drobo never reports the first one's problems as
  resolved.** A change of Drobo forgets the previous Drobo's alerts,
  latest reading and graph without sending any notification, so a failed
  drive in the Drobo just left is not reported "Resolved" by the new
  one's first reading. A reading begun before the switch is dropped.
  (2026-11-20)
- **A malformed name in the address box is answered.** `/api/discover?host=`
  with a name such as `drobo..local` used to drop the connection without
  an answer, and the app said it could not reach the agent; it now
  answers that nothing was found. (2026-11-20)
- **Protection no longer shows a measured-looking "0 B".** A real Drobo
  5N's status greeting carries no protection figure, yet the browser
  dashboard, the Windows app's Status tab and the diagnostics report
  printed "Protection 0 B" beside real figures, which reads as "my data
  is unprotected". The agent's status now carries a new key,
  `capacity.protection_reported`: false from a real Drobo, true from the
  simulated one, which computes its own figure; `protection_bytes` is
  sent as before. Where the key is false, all three show "not reported by
  this Drobo". A Windows app talking to an agent older than the key reads
  a 0 as not reported too. `test_esatm.py`, `test_drivers.py`,
  `test_agent.py` and the Windows test program gain checks for this.
  (2026-11-20)
- **A disk that is present but reports state code 0 is now a warning.**
  The parser mapped `mDiskState` 0 to "empty", so a bay that holds a disk
  and reports 0 was badged empty and raised no alert, against the
  parser's own rule that a code it does not know is shown as a warning,
  and in a way that could hide a failing disk. Whether a bay is empty is
  still decided first, from `mStatus` 128 or no reported size; after
  that only 16 reads as healthy. A present disk reporting 0 now reads as
  a warning with the note "disk state code 0 (not seen on a healthy
  disk)" and raises the existing drive warning for its bay, once, not on
  every poll. Empty bays and the 5N's phantom sixth slot still read
  empty. A populated bay reporting 0 has not been seen on hardware; this
  was tested against the sanitised status sample with one bay's code
  changed. The drive warning's text now starts the note with a capital
  letter, so it reads "... reports a problem. Disk state code 0 ...".
  (2026-11-20)
- **The pack status alert is true on any Drobo.** When one of the four
  pack status codes differs from the values a healthy unit reports, the
  alert said the code had "changed from the healthy baseline ... different
  from before". That is untrue for a Drobo seen for the first time: the
  baseline is the values of one Drobo 5N, not this unit's past. It now
  reads: "This Drobo reports <field>=<value>. The only healthy value this
  software has seen is <baseline>, from one Drobo 5N on firmware 4.3.1;
  on another model or firmware this may be normal. What the code means
  is not known. Please report it." The alert's name, its severity
  (warning) and the baseline values are unchanged, and nothing is refused
  by model. The Windows app's "Disk pack health" notification setting now
  describes these as status codes that differ from the only healthy
  Drobo seen so far. (2026-11-20)
- **`run_agent.py --once` says why it took no reading instead of ending in
  a Python traceback.** `--once` takes one reading and exits, and
  `docs/testers-tasks.md` gives it to testers as the quick "can it see my
  Drobo?" check, so what it prints is what gets pasted into an issue. When
  it could read no Drobo -- automatic discovery finding nothing, a device
  that is not your Drobo, something answering that is not a Drobo, or
  nothing answering at a fixed address -- it ended in a traceback, because
  the 2026-09-26 fix that keeps the agent running without a Drobo changed
  only how the agent starts, and `--once` never goes through that. It now
  prints the reason and advice the agent gives at start-up, from the same
  code, on stderr, without "starting anyway", and it still exits with
  status 1. A reading prints exactly as before, with status 0, and so
  does a reading marked unreachable, which is what `--once` prints if
  the Drobo stops answering after it was found. Any other exception from
  the connection step still shows its traceback, as a bug should.
  `test_agent.py` gains sixteen checks for this. (2026-11-06)
- **Closing a browser-dashboard tab no longer leaves a traceback in the
  agent's window on Windows.** The dashboard's live updates come over one
  long-lived connection. When the tab closed or reloaded, the agent ended
  that stream and then went back to read another request from the same
  connection, which the browser had already reset. On Windows that read
  raised `ConnectionResetError` or `ConnectionAbortedError`, and a
  traceback appeared in the agent's console, the window testers are asked
  to copy into an issue. Nothing was wrong underneath, and on Linux
  nothing was printed. The agent now closes the connection when its
  stream ends. GitHub's Windows test runner shows both sides: at 1.2.0
  the agent suite's output there carried the traceback (WinError 10054 in
  one run, 10053 in another), and with the fix it carries none. It has
  not yet been watched on a tester's own PC. `test_agent.py` gains two
  checks for this, which with the sixteen above takes it from 333 checks
  to 351. (2026-11-06)

### Changed
- **The photo project is now called Drobo Pix REBORN.** The maintainer's
  separate photo project, the first companion service, was called Drobo
  Pic REBORN until 2026-12-18. The companion page, the README, the
  roadmap, the capabilities list, the testers' tasks, the iPhone app's
  old plan and the status-token code's own comments now use the new
  name. Entries written before the rename, here and in the development
  history, keep the name they were written with. Nothing a companion
  relies on changed: no route, header, key or setting. (2026-12-18)
- **A status token reads each alert as a fixed sentence.** An alert's
  message is written for the owner and can carry identity: a drive's
  names its model, and the `unreachable` one ends with the driver's own
  error, which can name the Drobo's serial, the serial and name of a
  Drobo that answered in its place, addresses, ports, MAC addresses and
  this PC's networks. Now a reader let in by a status token, on the
  agent's own port or on the status listener, gets each alert's `key`,
  `severity` and times as they are and a fixed sentence per alert kind as
  its `message`, with at most a bay number, taken from the key and never
  from the text; no percentages or temperatures, which `/api/capacity`
  and `/api/health` carry exactly (every value those two answer is a
  number, `true`, `false` or `null`, so neither carries identity). The
  admin token, the Windows app and the browser dashboard keep the full
  text. `test_agent.py` fails if `monitor.py` gains an alert key with no
  sentence, or if the sentences and `docs/companion-services.md`'s table
  differ. (2026-12-10)
- **The iPhone app and the photo library moved to a separate project.**
  Roadmap Phases 3 (the iPhone upload app) and 4 (the Drobo Pix
  replacement) are now built in Drobo Pic REBORN, the maintainer's
  separate photo project, kept private, with a photo server of its own
  that stores photos on the Drobo as an ordinary share and never speaks
  the Drobo's protocol. This project's part is the status token above. The
  agent's own photo-upload API is unchanged, working and tested; no phone
  app is planned for it. `ios/README.md` is kept as the history of the
  plan. (2026-12-06)
- `docs/running-the-agent.md` shows the firewall rule for the phone steps
  as a PowerShell command, run as administrator. (2026-12-06)
- **mDNS asks on the OS's own choice and on every private or
  self-assigned adapter (up to 8), three times within its 3-second
  window.**
  The old browse sent one question from one socket and let Windows choose
  the adapter, so a VPN, Hyper-V, WSL, VirtualBox or Docker adapter could
  take it, and one lost packet meant nothing was found. On the first
  browse, and then at most once every 10 minutes, it also listens for
  answers sent to the multicast group; on Windows that listener shares UDP
  5353 with the PC's own mDNS service, so it is not opened on every poll.
  The question is the same read-only one. Windows may show its firewall
  prompt for Python at the first search; allow Private only.
  (2026-12-02)
- **Known addresses, then the hostname, are tried before mDNS.** The
  hostname used to come after mDNS. A typed or saved address that answers
  no longer waits 3 seconds. (2026-12-02)
- **`discovery_sweep` is on by default.** On a laptop that joins networks
  you do not own (work, a hotel, a cafe), set it to false in the
  `"drobo"` block of `config.json`
  (`%LOCALAPPDATA%\DroboDashboardReborn\config.json` for an installed copy)
  and start again, or close the agent window: on those networks the
  search's connections reach other people's machines and can look like a
  port scan. An agent that has never been paired (no Drobo picked in the
  app, no serial saved) adopts the first Drobo the search finds, so on a
  network you do not own it could pair with someone else's Drobo and make
  its usual read-only logins to it; pick your own Drobo once at home, or
  set `discovery_sweep` to false. Only `false` or `0`, or the words
  `"false"`, `"0"`, `"no"` or `"off"` in any case, switch it off; a
  missing line or `null` leaves it on. A `config.json` copied from the old
  example says false, which keeps the search off; set it to true or remove
  the line. `TESTING.md` and the README say so. (2026-12-02)
- **The app's picker waits up to 45 seconds**, and its caption says the
  agent may check this PC's networks, which can take up to about 40
  seconds. The picker's search can now find a Drobo where mDNS did not, so
  the app's start-up reconnect to the Drobo chosen before can save its
  address, as it already does when mDNS finds it. (2026-12-02)
- **Wait half a minute before pressing Refresh.** `TESTING.md` and the
  README say so, because the agent answers a Refresh with its last search
  for 30 seconds. (2026-12-02)
- **The agent window says which way found the Drobo.** The
  `discovered ... via` line also appears when a poll finds the Drobo at a
  new address, and each network search prints one line on stderr.
  (2026-12-02)
- **The "cannot reach" advice** says the firewall can block the mDNS
  replies, and points to the router's list of connected devices for the
  Drobo's address. `--once` no longer promises a later search or reading,
  since it ends. (2026-12-02)
- **For SDK scripts:** `sweep_subnet` keeps its signature but reads each
  greeting instead of only connecting, refuses non-private ranges without
  opening a socket, caps at 1024 addresses and 64 threads, and returns []
  when there is no route. `resolve` tries known addresses before mDNS and
  takes `found_candidates`. `discover_mdns` opens its group listener at
  most once every 10 minutes per process
  (`MDNS_LISTENER_INTERVAL_SECONDS`). The private `_gather_candidates` is
  gone; `search_networks` is new. `/api/discover` has a new
  `network_search` key. (2026-12-02)
- **The records no longer call discovery Complete.** `docs/capabilities.md`
  graded all of discovery Complete, which was never true of mDNS. Finding
  the Drobo at an address it is given, checked by its serial, stays
  Complete; finding it with no address given (mDNS, the hostname, the
  network search) is Built, unverified, there and in `ROADMAP.md`.
  (2026-12-02)
- **The Tester report form asks what was changed, and blank issues are
  off.** The form now asks whether the app found the Drobo (by itself,
  only after the address was typed, or not at all), what was changed on
  the Drobo, and what the app said about each change, with its colour.
  The privacy checkbox accepts the copy Copy diagnostics makes for
  posting, as well as values removed by hand. Blank issues are switched
  off, and the issue chooser links `SECURITY.md` beside the tester
  guide. (2026-11-20)
- **One rule for pasting tool output.** `TESTING.md`,
  `docs/testers-tasks.md` and `docs/captures/README.md` now say the same
  thing: the console output of `nasd_sweep.py` and `drobo_probe.py` may
  be pasted after reading; the decoded command list and
  `access_codes.py`'s output only with share names, user names, serials
  and addresses removed; and a capture file or the sweep's JSON report
  never. (2026-11-20)
- **The tester tasks no longer ask for anything wrong or risky.**
  `docs/testers-tasks.md` gives the sweep its address argument
  (`py tools/nasd_sweep.py <address>`) and `access_codes.py` its
  `--host`; it no longer says the sweep asks for the cache battery (it
  leaves that command out on purpose) or that the agent logs every
  status document; it no longer asks anyone to pull a drive, since
  nothing the agent shows or saves would keep the codes, and asks
  instead for repeated Copy diagnostics from a Drobo that is already
  degraded or rebuilding; and its Identify step is labelled as a write,
  for real hardware only, after a first read-only session. (2026-11-20)
- **Upgrading and uninstalling, said correctly.** `TESTING.md` and the
  README say to close the app and the **Drobo Dashboard REBORN - Agent**
  window before upgrading or uninstalling, the release text says it for
  installing over an older version, and all three say that 1.1.0 and
  1.2.0 upgrade in place. `TESTING.md`'s uninstall
  description said a window waits for Enter; the Start Menu entry runs
  Windows' own removal, the same as Settings > Apps, and it now says so.
  (2026-11-20)
- **The release text and the README say what is proven.** Every
  Release's notes now say reading is verified on a Drobo 5N and that
  share create, share delete and DroboApps Start/Stop are built but not
  yet proven; that a tester on another model should keep to reading;
  what to do when the Drobo is not found; and where to report privately
  and find new versions. The README's write list gives each write's
  status, no longer says Identify "stops on its own", says a real 5N
  does not report Protection, and links the not-a-5N advice and
  `SECURITY.md`. (2026-11-20)
- **Copy diagnostics is safe to post in a public issue.** The Windows
  app's Copy diagnostics put the raw status JSON on the clipboard, and
  the saved file held a summary followed by the same JSON, so the
  Drobo's serial, name and address, every drive serial, volume names and
  event-log lines appeared twice, and testers were asked to remove them
  by hand. The copy on the clipboard and in the saved file is now
  masked: the Drobo's serial becomes `SERIAL-1`, its name `NAME-n` and
  its address `ADDRESS-n`; every drive serial `DRIVE-SERIAL-n`, volume
  names `VOLUME-n` and event-log messages `EVENT-n`; the PC's addresses
  and networks in the network hint `ADDRESS-n` and `NETWORK-n`. Free
  text such as the error keeps its meaning, but any of those values
  inside it, both serials and the other unit's name in an
  identity-mismatch error, IPv4, IPv6 and MAC addresses, emails, a UNC
  server and share, `.local` host names and the Windows user name in a
  profile path (a name with a space in it included) become placeholders
  too. The Drobo this PC remembers in `settings.json` is masked as
  well, even when the reply's device block is empty, as it is after an
  identity mismatch. The same value always gets the same placeholder in
  one report; models, firmware, states and figures are kept. The
  clipboard now holds the readable report (summary plus masked JSON)
  instead of bare JSON, and the saved file no longer carries a second,
  raw copy. A labelled "Unmasked copy (not for posting)" button gives the
  real values for the tester's own use; its file name contains UNMASKED.
  The Tools tab's warning now says the copy is safe to post and the
  unmasked one is for the tester's own use. `TESTING.md` says the same,
  and still asks testers to read what they paste, the agent's window
  most of all, which is not masked. The masking is tested by the
  Windows test program, which runs off Windows; the buttons themselves
  have not yet been clicked on a PC. (2026-11-20)
- **Check for Updates names the next step.** The update check stays
  switched off. Where it says so, the Start Menu shortcut now adds the
  Releases page's address,
  https://github.com/LoopEriksen/Drobo-Dashboard-REBORN/releases, and the
  Windows app's Updates card says new versions are published there, with
  an "Open the Releases page" button. `test_updates.py` gains a check
  for the shortcut's sentence. (2026-11-20)
- **Identify no longer promises that the lights are blinking.** The
  Windows app's Identify card, the browser dashboard and the agent's
  reply after a click said the lights should be blinking now, which
  nobody has seen on the one Drobo 5N tested (2026-08-07: interval 15,
  this app's default, and the empty control case; neither blinked). The
  card text in both apps now says that on that unit the lights did not
  visibly change at the setting this app sends, and asks the tester to
  say in their report whether theirs blinked. The reply says the same
  at interval 15; any other interval, 900 included, is called untried
  on a real Drobo; and a send to the simulated Drobo says there are no
  lights to watch and asks for no report. The browser's "Blink the
  lights" button now reads "Identify", as in the Windows app; its id is
  unchanged. The interval sent stays 15 until part F of
  `docs/hardware-session.md` has tried 900. (2026-11-20)
- **The agent names the config file it really uses.** The browser's token
  page said `agent/config.json` and the agent's start-up banner "this
  agent's config.json"; both now name the file the agent was started with,
  with the user's own folder written as `%LOCALAPPDATA%`, `%USERPROFILE%`
  or `~` (an installed copy's is
  `%LOCALAPPDATA%\DroboDashboardReborn\config.json`). The "cannot reach"
  advice names that file too, says to disconnect a VPN, points to the
  address box, and gives the `py tools/drobo_probe.py mdns` hint only in a
  copy of the source, the only place that tool exists. An agent that finds
  only a different Drobo at start-up still refuses to start, and its
  message now names the actual file to edit. (2026-11-20)
- **Release notes say what this is and where to start.** Every Release's
  notes now open with one sentence on what the software is and which
  Drobos it has been verified on, and link the tester guide, the tester
  tasks and the Tester report form. They say what to do when Smart App
  Control will not run the app: start the agent from the Start Menu entry
  and use the browser dashboard at http://127.0.0.1:7420, or switch Smart
  App Control off while testing. "Report problems" now links the form.
  The README's Installing section links the latest release. (2026-11-08)

### Security
- **The status listener's console never prints a token sent in a request
  line.** The listener prints each refused request's line, and what it
  hid of the URL left a token whole in several places: after the first
  double quote, space or tab in the request target (`?"&status_token=`,
  or a space before it, which is answered with a 400 that is printed
  too), after `&` typed for `?` (`/api/capacity&status_token=`), as a
  path segment (`/api/capacity/` and the token), or as a word of its own
  before the HTTP version. The console now prints a request line only in
  words it already knows: a standard method, one of the listener's three
  paths, and the HTTP version. Everything else is printed as
  `<redacted>`: whatever follows a path, and a whole target that is not
  one of the three. Found in review before release; proven offline by
  `test_agent.py`. (2026-12-10)
- **The agent's console escapes control characters in a request line.**
  The agent's own port printed each request line in its access log as
  the client sent it, so a client could put terminal escape sequences
  into the console testers are asked to copy into an issue: clear it,
  recolour it, or hide lines from it. Every control character is now
  printed as `\xNN`, and a backslash doubled so that one cannot be faked,
  as Python's own HTTP server does and as the status listener already
  did, through one function both ports share. Found in review; proven
  offline by `test_agent.py`. (2026-12-10)
- **The status listener keeps serving when its console fails.** The
  listener prints its note about a refused address on the thread that
  accepts connections, and a console that could not be written to (a
  closed pipe, a full disk, a closed file) ended that thread at the first
  stranger: the port stayed bound, `GET /api/status-tokens` still said
  `"listening": true`, and no companion was answered again. A console
  line that cannot be printed is now dropped, and the stranger is still
  closed on with nothing sent. The listener's settings also no longer
  raise an error when `config.json` gives `agent.port` as `Infinity`.
  Found in review before release; proven offline by `test_agent.py`.
  (2026-12-10)
- **The agent refuses a request a proxy or tunnel relayed.** A tunnel
  client or reverse proxy on the agent's own PC connects from
  `127.0.0.1`, so a request it relayed from anywhere would look local.
  Now a request carrying a header such a relay adds -- `Forwarded`, `Via`,
  `X-Real-IP`, `True-Client-IP`, `X-Client-IP`, `X-Cluster-Client-IP`,
  `Fastly-Client-IP`, `CDN-Loop`, `X-Original-Forwarded-For`, and any
  header starting `X-Forwarded-`, `CF-`, `Tailscale-` or `X-ARR-` -- is
  answered 403 with `"reason": "relayed_request"`, on the agent's own
  port and on the status listener, before any route runs (`/` and
  `/api/ping` included), whatever its value, and its connection is closed
  so a second request hidden in its body is never read. A header line
  that cannot be read as one is a 400 and a `multipart/*` or `message/*`
  request a 415, each closed the same way, because Python's parser would
  hide a relay's header behind either. The `Host` header is not checked:
  legitimate clients use many names for this PC (`127.0.0.1`,
  `localhost`, `host.docker.internal`, its address, its name) and a
  tunnel can rewrite it anyway. No client of the agent sends any of these
  headers: not the Windows app, a browser, the launchers or an ordinary
  request of the test suites, which send them only to check the refusal.
  This is a guard against mistakes, not a lock: a proxy
  set up to add none of these headers, or a raw port forward, is not
  caught. Proven offline by `test_agent.py`. (2026-12-10)
- **The access log scrubs a token whose parameter name is %-escaped**
  (`?%74oken=`, `?status%5Ftoken=`), and does so in linear time: the
  first version of that pattern let one 60,000-character query hold the
  agent for about 27 seconds, a stall caught in review before it shipped,
  and a check now sends that query to the main port while a status read
  on the listener gets through. (2026-12-10)

## 1.2.0 -- 2026-11-05

Everything below has landed since 1.1.0.

**Upgrading from 1.1.0: install 1.2.0 over it.** Both install into Program
Files for everyone on the PC and share the same upgrade identity, so Windows
Installer replaces 1.1.0 in place; there is nothing to remove first. Your
settings and access token are kept: they live in your own profile, not in the
program folder. **Still on 1.0.0? Uninstall it first,** exactly as for 1.1.0
(why, under 1.1.0 below).

**If you have scripts of your own that import the SDK, they will need
changing.** Many public names in `drobo_nasd`, the agent and the tools are
renamed, first to follow PEP 8 and then by the readability pass, and some
keyword parameters are renamed too. No old name is kept alongside its new
one, so a script that uses an old name stops with an `ImportError` or
`AttributeError` naming it, and a call that passes an old keyword stops with
a `TypeError` (positional calls are unaffected). Both lists, old name to new,
are under Changed below: the PEP 8 renames in "Names follow PEP 8 and say
what they mean", and the readability pass's names and keyword parameters in
"Readability pass: names with units...". The apps themselves, the agent's
routes and JSON keys, `config.json` and the command-line options do not
change, and nothing sent to a Drobo does.

### Added
- **A `.flake8` settings file at the top of the repository.** It holds the
  limits the PEP 8 pass below works to (79 columns for code, 72 for
  comments and docstrings, exception names ending in `Error`), exempts
  only the dashboard page's HTML in `agent/drobo_agent/webui.py` from the
  line limit, and skips the local-only `vendor/` folder, so a plain
  `python3 -m flake8` checks the same thing the pass was held to.
  (2026-10-19)
- **A style check on every push.** A new workflow,
  `.github/workflows/style.yml`, runs flake8 with the settings in
  `.flake8` on every push and pull request, so a line over the limits or
  a name out of PEP 8's style turns the run red instead of piling up
  until the next pass. It is separate from `lint.yml`, which still
  compiles every file and installs nothing, and it pins flake8 and each
  of its plugins to an exact version, so a new upstream release cannot
  turn it red on a commit that changed nothing. Nothing the software does
  changes. (2026-10-23)
- **Kept activity figures show how old they are.** When a fetch of the
  Drobo's read/write counters fails, the agent keeps serving the last
  figures, and the command port can stop answering for half an hour. Until
  now those kept figures looked as fresh as a new reading everywhere they
  appeared. The agent's performance data (`/api/performance`, and
  `performance` in `/api/status`) gains `measured_at`, the time the Drobo
  sent the figures, in Unix seconds, or null before it ever has; no
  existing key changes. When the figures are more than three minutes old
  (the agent's two-minute refresh plus a minute's slack), the browser
  dashboard's Recent activity panel and the Windows app's Status tab say
  "Last read ... ago" beside them, and the Windows app's saved diagnostics
  report gives the time under PERFORMANCE. Nothing sent to the Drobo
  changes, nor how often. `test_drivers.py` gains nine checks for this
  (54 to 63) and `test_agent.py` one (271 to 272). CI's Windows job
  compiles the Windows changes with the rest of the app on every push, and
  on 2026-11-05 they were first built into an MSI, installed and launched
  against the simulated Drobo by the installer workflow's elevated
  lifecycle test (72 checks, all passing); no check looks at the age line
  itself. (2026-10-19)
- **The installer is built and tested on every change to it or to what
  it carries, and a release tag publishes it.** A new CI workflow,
  `.github/workflows/installer.yml`, builds the MSI on a fresh Windows
  runner (which runs as an administrator, as the per-machine install
  needs), builds a throwaway copy numbered one higher, and runs
  `windows/test-installer.ps1` with both: install, launch against the
  simulated Drobo, uninstall, the no-desktop-shortcut install, and an
  upgrade that keeps the user's settings. It runs on every push that
  changes the installer, its build or test script, the Windows app, or
  the agent and SDK the MSI carries. Until now that test had only
  ever been run by hand, on the maintainer's PC. The MSI, its
  `SHA256SUMS.txt` and the test's log are kept with each run. When a
  `v*` tag matching the app's version is pushed, the same tested MSI and
  its checksum are published as that tag's GitHub Release, with notes
  from `.github/release-notes.md`, which say the installer is unsigned
  on purpose and how to check the download against its SHA-256 (with
  PowerShell's `Get-FileHash` or `sha256sum`). Nothing is signed, by the
  decision of 2026-09-05. The version and file names reach the
  workflow's scripts as environment variables, the version must be
  numbers without leading zeros (with an optional suffix) before it is
  used, the release job checks the tag against it a second time, and
  neither job's checkout keeps its token. The lifecycle test also
  checks, for the first time, that `LICENSE` reaches the install folder,
  as a file holding the GPL's text (one more check). Its first runs
  passed: 72 checks, `LICENSE` included, when that check still asked
  only that something named `LICENSE` was there. The run recorded for
  this release, on 2026-11-05 against commit 1483daf on GitHub's
  `windows-latest` runner (elevated), with the upgrade leg from 1.2.0 to
  a throwaway 1.2.1, passed all 72 checks, the GPL-text `LICENSE` check
  included, and exited 0. (2026-11-05)

### Fixed
- **The Dashboard string miner hides every key it promised to hide.**
  `tools/dashboard_strings.py` reads the original Dashboard's program
  files, which carry a hardcoded key for Drobo's dead API Gateway, and its
  notes (and `docs/command-surface.md`) said credentials were redacted from
  its output on sight. Two kinds were not. A key given with its field name,
  such as `x-api-key: ...` or a URL ending `?api_key=...`, was printed in
  clear by `--near` and `--endpoints`, and so was the separate string that
  follows a bare `x-api-key` in `--near` output. And a long key-shaped
  string was let through whenever it started like a tag, so a 40-character
  key beginning with a letter passed. Now a field name followed directly
  by `:` or `=` and a value is redacted, the string after such a name in
  `--near` output is too, and a long key-shaped string is kept only when
  it is all letters, as a long tag name is. `--near` now also hides the
  literal after any credential-named tag, such as the tag after
  `SMTPPassword`, so it shows a little less than before; that is
  deliberate. A URL whose path merely says `/token` is still shown. The
  tool reads files on this PC only, so nothing sent to a Drobo changes.
  A new suite, `tools/test_dashboard_strings.py`, checks it with made-up
  strings (25 checks), which makes thirty-one suites, five of them under
  `tools/`. (2026-10-19)
- **A status-channel test can no longer pass without testing what it
  names.** Three socket cases in `sdk/tests/test_esatm.py` sent from
  threads that looked their socket up when they ran, not when they were
  started, so a sender slow to run could close the next case's socket
  instead of its own. The bad-signature case then passed on a hang-up,
  because a short header raises the same error class. The cases now send
  before they read, from the test itself, as `test_config_cmd.py`
  already did, and the bad-signature check requires the bad-signature
  error. Tests only: nothing the software sends to a Drobo changes, and
  the suite still has 60 checks. (2026-10-19)
- **The notification test now notices a category missing from the
  Windows app.** `agent/tests/test_notification_simulation.py` listed the
  seven notification categories its port of the app's routing can return,
  but never used the list, so it did not check the app's own Categories
  list in `AlertNotifier.cs`. The app builds its Settings switches from
  that list and keeps saved settings only for the categories in it, so a
  category dropped from it could never be switched on. The test now reads
  that list's ids and fails if they are not exactly its own seven. Tests
  only: the app and agent are unchanged, and nothing is sent to a Drobo.
  The suite gains three checks for this (54 to 57). (2026-10-19)
- **The capture dissector finishes instead of crashing.**
  `tools/nasd_dissect.py` stopped with a Python `NameError` whenever it
  could not work out a frame layout. That happened on an empty capture, on
  any recording of the command port (5001), which
  `tools/capture-identify.ps1` asks it to read, and on the status port's
  real greeting, whose confirmed layout is outside the shapes it tries. So
  its `-o` report was never written. It now prints its "no framing could
  be inferred" note and finishes, and it names the port it looked on
  instead of always saying 5000. It still works out no layout from either
  port's real traffic; `tools/extract_commands.py` is the tool for the
  command port. Its test suite gains seven checks for this (51 to 58).
  (2026-10-19)
- **The pairing QR encoder states its real limit.** Its notes and its
  error message said it held about 270 characters. The most it holds is
  213 bytes (version 10 at error-correction level M, in byte mode), and
  the error now says so along with the size it was given. The pairing
  link is well inside that, so no QR code changes. `test_agent.py` gains
  three checks for this (268 to 271): a 213-byte round trip, which is the
  first to reach version 10, the stated limit, and the refusal of 214
  bytes. (2026-10-19)
- **Uptime no longer runs fast or slow when one reading is missing.**
  The Drobo reports its temperature and uptime in one reply, and the
  agent counted uptime on from the time of the last *temperature*
  reading. A reply with an uptime but no usable temperature (one outside
  1-95 C is dropped as implausible) therefore counted the time since
  that temperature twice, and more with every such reply. A reply with a
  temperature but no uptime restarted an old uptime from that moment, so
  it read low. Each reading now keeps its own time, and the status no
  longer gives a reading time to a temperature that never arrived.
  Nothing sent to the Drobo changed, nor how often. `test_drivers.py`
  gains seven checks for this (47 to 54). (2026-10-19)
- **Four SDK readers no longer test an XML element's truth value.** The
  readers for the Drobo's temperature and uptime, its throughput, its
  DroboApps list and its shop-demo flag each found their section with
  `find(...) or` the enclosing element. An element with no children
  counts as false, so an empty section fell back to the one around it,
  and Python 3.12 and later warn on every such test. With that warning
  made an error (as `-W error` or `PYTHONWARNINGS=error` does), a
  reply whose section was not escaped stopped the reader with an
  exception; from the temperature reader, that would have shown the
  Drobo as unreachable. They now test `is not None`, which also matches
  what Python 3.13 and later announce: that an element will always
  count as true. The Drobo's real replies escape these sections, so no
  value read from it changes, and nothing sent to it changes.
  `test_sysinfo.py` gains five checks for this (45 to 50). (2026-10-19)
- **A config.json that is not UTF-8 is reported, not misread.** One saved
  as UTF-16 (Windows PowerShell 5.1's `>` and Out-File write that, and
  Notepad does when asked) stopped the agent at start-up with a raw
  traceback, and the Check for Updates shortcut said update checks were
  off, with exit status 0, even when the file switched them on. Both now
  say the file is not UTF-8 text and to save it as UTF-8, and the
  shortcut exits 3, as it does for a file that is not valid JSON.
  Separately, `py -m drobo_agent.updates` exits 2 (could not tell), not
  1 (an update is available), on a config.json it cannot read; the
  shortcut, which runs `check_updates.py`, keeps its 3. A file of valid
  JSON but the wrong shape is handled as before. The comment in the
  update check that described how a missing or broken config was handled
  had been wrong for both and now says what happens. `test_updates.py`
  gains two checks for this (77 to 79). (2026-10-19)
- **`tools/fwtool.py` names JFFS2 compression types correctly.** When it
  met firmware nodes it cannot unpack, it labelled type 8 as LZO. In
  JFFS2's own numbering (`linux/jffs2.h`) LZO is 7, so real LZO nodes were
  reported as a bare "7", and type 8, which has no mainline meaning, as
  LZO. It is a research tool for firmware files and never contacts a
  Drobo. (2026-10-19)
- **Comments that no longer matched the code**, corrected with no change
  in behaviour: the example alert key (`drive-failed-3`, not
  `drive-failed-bay3`) in the agent's `models.py` and the Windows app's
  `AlertRow.cs`; and the ways discovery can find a Drobo, which also
  include an address typed in (`manual`) and the one already in use
  (`in-use`), and which front-ends receive as `found_by`. (2026-10-19)
- **Security: pairing a phone no longer hands it the agent's admin
  token.** `GET /api/pair` answered with the agent's own access token,
  and `GET /api/pair.svg` drew it into a QR code of
  `<address>/?token=<token>`, which was also a link that signed whoever
  opened it in to the whole dashboard. A phone paired that way, or
  anyone who photographed that QR code on a screen, could have done
  everything the dashboard can: read every reading and setting, change
  the Drobo's settings, start and stop its apps, run a backup with
  mirror on, and create or delete shares. Nothing used pairing yet (no
  phone app exists, and neither the browser dashboard nor the Windows
  app shows the QR code), so nothing had handed the token to a phone.
  Now `/api/pair` issues a one-time pairing code instead: 128 random
  bits, claimable once and only for ten minutes, and withdrawn by the
  next code asked for or by five wrong claims. The QR code carries it
  after `#pair=`, the part of a link a browser never sends to a server,
  so it cannot reach a log. The phone trades the code at the new
  `POST /api/pair/claim` (no admin token needed) for a token of its
  own, sent as the `X-Device-Token` header. That token opens the seven
  photo-upload routes and nothing else, and every other route answers
  it with a 401. The agent keeps only its SHA-256, in
  `paired_devices.json` beside `config.json`, never on a Drobo share
  (git ignores it: a phone's name is often a person's).
  `GET /api/photos/devices` lists the paired phones, never with a
  token, and `POST /api/photos/devices/revoke` unpairs one at once. The
  admin token still opens everything, the photo routes included, and
  the access log now hides a pairing code in a URL as it already hid
  the token. For testers' own scripts: `/api/pair`'s answer has
  `pairing_code` and `pairing_expires_at` where it had `token`.
  `agent/tests/test_agent.py` gains thirty checks (303 to 333), and its
  pairing check now requires a code and no token where it required the
  token. (2026-11-05)
- **Identify no longer credits the original Dashboard with this app's
  value.** After a blink, the agent's reply, which both the Windows app and
  the browser dashboard show, said the original Dashboard "used this
  value". The value is 15 by default, this project's own guess; the
  original Dashboard's one captured press (2026-07-25) sent 900. The reply
  now says which interval was sent and that the original Dashboard sent
  900, and the help text beside the button in both apps says the 15
  minutes comes from the original Dashboard's own warning. The default
  stays 15 and nothing sent to the Drobo changes; it moves to 900 only if
  900 is seen to blink the lights. (2026-10-29)
- **A garbled configuration read before a share write is reported
  instead of dropping the connection.** Every share write (access, create,
  delete) reads the share section first. When that reply was not valid
  XML, the SDK let a parser error out that neither the SDK's callers nor
  the agent catch, so the agent hung up without answering. It is now the
  SDK's ordinary configuration error, the one the brightness and
  spin-down writes already gave for the same garbled read, and the agent
  answers it the same way: the change may have applied, so look before
  trying again (the agent cannot tell this read apart from a write the
  device took and then hung up on). In fact nothing is sent to the Drobo
  in this case, before or after the fix. The same read now also asks the
  do-not-send list first, as the other configuration read always did.
  (2026-11-02)
- **Credential redaction catches CamelCase and snake_case key names, and
  every unreadable escaped blob.** Configuration reads mask any field whose
  name looks like a credential before it reaches the agent, a log or a
  sweep report. The rule for "key" only matched the word on its own, so
  fields named like `ApiKey`, `PrivateKey`, `SSHKey`, `KeyData` or
  `api_key` came back in clear; they are now masked, while names that only
  contain the letters (such as `Monkey`) are not. And an escaped XML blob
  that could not be parsed was masked only when it held a
  credential-looking word, though the code promised to mask it whatever
  it held; it now always is. Only what is read and shown changes: write
  baselines are read unmasked, as before, and nothing sent to the Drobo
  changes. (2026-11-02)
- **A serial the Drobo could not have sent is refused before anything is
  sent.** The login carries the device serial, and every request repeats it.
  A non-ASCII character in it was dropped without a word, so a mistyped
  serial logged in as a different one, and a character XML gives a meaning
  to (`<`, `>`, `&`, quotes) or a space went into the request as it was.
  Such a serial is now refused before the login goes out. A real serial
  (letters, digits, dashes) sends exactly the bytes it always did.
  (2026-11-02)
- **The command gate's own integrity checks run under `python -O`.** When
  the SDK loads, it checks that the command table is whole and that no
  command is both refused and allowed, and the DroboSync module checks that
  its three write commands are still refused. These were `assert`
  statements, which `python -O` removes, so under it a damaged gate would
  have loaded without a word. They now raise an error whatever the Python
  options. The gate's members are unchanged. (2026-11-02)
- **A brightness or spin-down change the Drobo accepted is no longer
  reported as failed when the check afterwards cannot be made.** After the
  Drobo accepts one of these writes, the software reads the setting back to
  confirm it. When that read failed, the read's own error came out, and
  two of those answers were wrong: a Drobo that stopped answering got a
  502 saying the command port could not be reached, as if nothing had been
  sent, and a reply without the setting in it (no General block, or a
  FeatureStates that is not a number) got a 400 "refusing", which blames
  the request. Both invite sending the change again. (A reply that could
  not be read at all was already answered "unsettled".) It is now
  reported the way an unconfirmed share write already was: the Drobo took
  the change, it most likely applied, look before trying again. A
  FeatureStates that only looks like a number, such as "²", is refused
  with the same message as any other instead of escaping as an error the
  agent does not answer. Nothing sent to the Drobo changes, and nothing is
  ever sent twice. (2026-11-02)
- **Two shares with the same name are refused with a message that says
  so.** Asking to change access on a share when the Drobo lists two shares
  of exactly that name was already refused, rather than editing one of them
  at random, but the message said none of them matched the name exactly,
  which was the opposite of the problem. It now says that several shares
  carry exactly that name. The refusal and its answer from the agent are as
  before, and nothing is sent to the Drobo. (2026-11-02)
- **The SDK's offline share-edit helper refuses duplicates the way the real
  write does.** `shareedit.set_user_access`, which builds an edited share
  document without sending anything, changed the first of two shares with
  the same name, and the first of two user entries whose names differ only
  by case. The write that actually reaches the Drobo already refused both;
  the helper now does too. Only scripts that call the helper directly see a
  difference: the software itself does not use it to write. (2026-11-02)
- **The experimental client's message parser reports malformed messages as
  malformed.** `envelope.parse`, used only by the older experimental client
  that cannot talk to a real Drobo, let other kinds of error out for a
  malformed message: a non-numeric error code, an XML declaration with no
  end, and a command number too long to read (over 4300 digits). Each is
  now its own "malformed message" error. Nothing the software sends or
  shows changes. (2026-11-02)
- **The experimental client's frame reader has a size limit.** The frame
  reader used only by the older experimental client (which cannot talk to a
  real Drobo) accepted any declared length, so a peer announcing a
  four-gigabyte frame kept it waiting and buffering without end. Frames are
  now capped at 4 MiB, the limit the working command channel already uses,
  and a larger one is reported at once. (2026-11-02)
- **The Identify command line refuses options it would have ignored, and a
  bad pause, before contacting the Drobo.** `py -m drobo_nasd.identify
  <ip> --compare` sends the empty form and then 15, whatever `--interval`
  said, so `--compare --interval 900` quietly sent 15. That combination,
  and `--compare --none`, is now a usage error (exit code 2) instead of
  being ignored. A negative, NaN, infinite or enormous `--gap` used to end
  in a traceback after the first Identify had already gone out; a pause
  outside 0 to 86400 seconds (a day) is now a usage error too, before
  anything is sent. Every other command line that was valid sends exactly
  what it did. (2026-11-02)
- **The half-duplex network warning no longer starts with a space.** When the
  Drobo's port ran at full speed but in half duplex, the warning shown beside
  the network settings began with a stray space. Its text is otherwise the
  same, and so is when it appears. (2026-11-02)
- **Account names that differ only by case are listed in a fixed order.**
  The list of the Drobo's accounts is sorted ignoring case, and names such as
  `Bob` and `bob` came out in whatever order Python happened to hold them,
  which could change each time the agent started. They now always come out
  in the same order. (2026-11-02)
- **DroboSync no longer claims there is no partner when it could not ask.**
  When the DroboSync settings could not be read (the Drobo did not answer,
  for instance), the explanation shown in its place still said the Drobo had
  no DroboSync partner set up, which nothing had measured. It now says the
  settings could not be read, why, and that whether a partner is set up is
  not known. A Drobo that answers with no partner gets the same explanation
  as before. The same reads are made as before. (2026-11-02)
- **A lost performance reading no longer throws away the temperature.**
  The agent asks for temperature, uptime and throughput over one
  connection. When the throughput reply was cut short or never came, the
  frame reader's error escaped, and the temperature and uptime already
  read were dropped with it, so the chassis temperature and its alert
  went stale for that poll. They are now kept and only throughput is
  left empty, as the code always said it would be. Nothing sent to the
  Drobo changes. `test_sysinfo.py` gains four checks against a fake
  device on this PC. (2026-11-02)
- **One malformed mDNS reply no longer stops the search for the Drobo.**
  A reply on the network carrying an address record of the wrong length,
  or a service record too short to hold its port, raised an error that
  ended the whole mDNS browse, so the hostname and last-known address
  were never tried and the Drobo could go unfound. Such a record is now
  skipped and the search carries on; the replying address itself is
  still tried. The browse's listen window is also timed on the
  monotonic clock instead of the wall clock, so a clock change during a
  search can no longer stretch it without end or cut it short. The query
  sent is unchanged. `test_discovery.py` gains four checks, run on this
  PC only. (2026-11-02)
- **A device that answers the Drobo search with malformed XML no longer
  breaks it.** When something on the network answered on the Drobo's
  status port with a greeting the agent could not parse, the search the
  apps run to list Drobos (`/api/discover`, behind "Change Drobo" and
  typing an address) ended with the agent hanging up and no answer at
  all. That peer is now skipped like any other device that is not a
  usable Drobo, and the rest of the list is returned. Nothing sent
  changes. `test_agent.py` gains two checks. (2026-11-02)
- **Event-log entries no longer carry a 1970 date.** The Drobo's own
  event log is fetched, but the time on each line is not decoded yet, so
  each entry carries a "not decoded" marker. The agent still turned that
  marker into a readable date, 1 January 1970, and served it beside the
  marker; the Windows app's copied diagnostics printed that date under
  RECENT EVENTS. The readable date (`ts_iso`) is now empty when the time
  was not decoded, and the diagnostics leave that column blank. The JSON
  keys are unchanged, and entries with a real time (the simulated Drobo's)
  read as before. `test_eventlog.py` gains two checks. (2026-11-02)
- **The firmware note no longer calls every 4.3.x unit's array healthy.**
  On a Drobo running the withdrawn 4.3.0 or 4.3.1 firmware, both apps
  show a note about it, and the note said "this one is reporting a
  healthy array right now". It was written from the firmware version
  alone and shown whatever the array's state, so a unit with a failed
  disk was told the same. It now says a version number says nothing
  about how the unit's own disks are doing; the rest of the note is as
  it was. `test_firmware.py` gains one check. (2026-11-02)
- **The event-log error no longer blames a cause that cannot apply.**
  When the connection dropped while the agent read the Drobo's event
  log, the message in the agent's console said this was the hang-up the
  device gives a request sent without its log path. The request always
  carries that path, so the message now says the connection was lost
  after the request went out and that the Drobo may be busy or the
  network may have dropped. Wording only: the request and the error type
  are unchanged. `test_eventlog.py` gains three checks against a fake
  device on this PC. (2026-11-02)
- **A network blip no longer tells you a failed drive was fixed.** When
  the agent could not reach the Drobo, it cleared every standing drive,
  capacity, temperature, battery and pack alert and sent each one as
  "Resolved", then sent them all again as new when the Drobo answered.
  A poll that cannot reach the Drobo now leaves those alerts exactly as
  they stand and raises only "cannot reach"; when the Drobo answers
  again, "cannot reach" clears, anything that was really fixed meanwhile
  clears, and what still holds stays without being sent again.
  `test_agent.py` gains five checks. (2026-11-02)
- **Stopping the agent no longer closes the Drobo connection under a
  reading.** Shutdown gives the poll a few seconds to finish and then
  closed the driver whether or not a reading was still in progress. It
  now leaves the close to the poll itself when the reading outlasts
  that wait, so the driver is closed once, after the reading, provided
  the agent is still running then (if it exits first, the close never
  happens). Nothing visible changes today, because no driver holds a
  connection open between readings. `test_agent.py` gains three
  checks. (2026-11-02)
- **The browser dashboard's 24-hour graph shows a temperature on a 5N.**
  The graph plotted the warmest drive, and a Drobo 5N reports no drive
  temperatures, so on real hardware it stayed empty while the chassis
  temperature went unplotted. It now plots the warmest of the drive and
  chassis readings, its heading says "temperature" rather than
  "warmest drive", and the note under an empty graph no longer says the
  chassis reading is shown only elsewhere. The `max_temp_c` key in
  `/api/history` keeps its name. `test_agent.py` gains three checks.
  (2026-11-02)
- **The agent checks on every poll that it is still reading your Drobo.**
  The serial was checked at startup and whenever discovery ran, but a
  poll at the address that last worked never compared the serial it
  read. If the network handed that address to another Drobo, the agent
  would have shown that Drobo's status as yours and logged in to it
  with your Drobo's serial. A greeting with another serial is now
  treated like an address that stopped answering: discovery runs again,
  which refuses the stranger, and the "cannot reach" alert names both
  serials when your Drobo is not found elsewhere. Until your Drobo
  answers again, nothing is sent to the stranger's command port: not by
  the poll, and not by the dashboard's own requests (shares, settings,
  DroboApps, Identify and every write), which answer 503 instead. What a
  normal poll sends is unchanged. `test_drivers.py` gains twelve checks.
  (2026-11-02)
- **The simulated Drobo logs a failure as critical.** Injecting a failed
  cache battery into the simulator wrote an info line to its event log,
  milder than the warning line a battery warning wrote, and a failed PSU
  was logged only as a warning. Both failures are now logged as
  critical and both warnings as warnings. Simulator only; a real Drobo's
  event log is untouched. `test_drivers.py` gains four checks.
  (2026-11-02)
- **The simulated Drobo's settings reads are copies.** For testers who
  drive the simulator from their own scripts: its DroboSync, network
  and admin answers were tables shared by every simulated Drobo in the
  process, so changing one answer changed it for all of them, and its
  DroboApps and share answers were its own live tables, which changed
  under whoever held them. Each read now returns a copy, as a real
  device's answer is a fresh one each time; the simulator's own writes
  are unchanged. `test_drivers.py` gains five checks. (2026-11-02)
- **"Could not find the Drobo" lists the search in the order it ran.**
  The message put mDNS first and the addresses typed into `config.json`
  second, though the typed addresses are tried first. It now names each
  step in the order discovery takes them: typed addresses, mDNS,
  hostname, last-known address, subnet sweep. Wording only.
  `test_drivers.py` gains two checks. (2026-11-02)
- **A request body that is JSON but not an object gets an answer.** A
  body of `[]`, `1` or `null` sent to the backup, photo, settings-write,
  share create and delete, or DroboApps routes made the agent drop the
  connection with no answer. Each now answers 400 with an `error` that
  says the body must be a JSON object, like any other unreadable body.
  Nothing reached the Drobo before or after. `test_agent.py` gains one
  check covering eleven routes. (2026-11-02)
- **The pairing link works when the dashboard is opened over IPv6.** The
  address the phone is given was cut at the first colon of the address
  the browser used, so `http://[fd00::5]:7431` became
  `http://[fd00:7431`, in the link and in its QR code. The address is
  now read whole, and IPv6 loopback falls back to this PC's network
  address the way `127.0.0.1` does. `test_agent.py` gains three checks.
  (2026-11-02)
- **The simulator's bay controls answer an odd bay number.** A bay
  written with a character that counts as a digit but is not 0-9, such
  as a superscript two, made `/api/mock/fail/...` and its neighbours
  drop the connection. Only 0-9 count as a bay now, and anything else
  gets the usual usage answer. Simulator only. `test_agent.py` gains one
  check. (2026-11-02)
- **A malformed update setting no longer breaks the update check.** A
  `check_seconds` in the `updates` block of `config.json` that is not a
  number (`"daily"`, `null`), or an `updates` entry that is not a block
  at all, made every `/api/update` drop the connection, so both apps
  could not show the update state. A missing, non-numeric, zero or
  negative value now means the default of one day, and a malformed
  block reads as switched off. `test_agent.py` gains one check.
  (2026-11-02)
- **Errors on the live event stream reach the agent's console.** The
  stream the browser dashboard listens on was left out of the console
  log entirely, so a refused stream (a wrong token) or an error on it
  left no line in the window testers copy into an issue. Only its
  ordinary successful line is left out now, and the token is still
  scrubbed from every line printed. `test_agent.py` gains two checks.
  (2026-11-02)
- **Searching a typed address no longer holds up the device picker.**
  While the agent probed an address typed into the picker, which takes
  several seconds when nothing answers there, every other request for
  the list of Drobos waited behind it, even one whose answer was
  already to hand. A typed search now runs on its own, and the
  automatic search shares one look at the network among the callers
  that arrive together, as before. `test_agent.py` gains one check.
  (2026-11-02)
- **A DroboApps Start or Stop whose answer was lost says it may have
  happened.** When the Drobo took a Start or Stop and then hung up
  without answering, the pattern seen on share create, the agent
  dropped the connection and the Windows app said in red that it could
  not reach the agent; a timeout waiting for the answer was reported as
  "could not reach the command port". Both read as if nothing had been
  sent, for an action the Drobo may have carried out. The agent now
  answers that the action may have been taken and to refresh the app
  list before sending it again, labelled `"outcome": "unknown"`, and
  both the Windows app and the browser dashboard show it in amber. A
  refusal the Drobo answered stays red. The same hang-up while the app
  list was being read dropped the connection too: on the check before
  the action, on the read-back after an accepted one (so an action the
  Drobo had taken was reported as the agent being unreachable), and on
  the app list itself. These now answer as their other read failures
  do: "could not read the app list", "accepted, unconfirmed", and a 502
  with no apps. Nothing sent to the Drobo changes, and nothing is ever
  re-sent. `test_droboapps_api.py` gains twelve checks: eight with the
  fix and four more for the two app-list reads. (2026-11-02)
- **A Drobo that hangs up during the brightness or DroboSync reads is
  answered.** `/api/leds` and `/api/drobosync` only read, but when the
  Drobo closed the connection without replying, or sent a short frame,
  the SDK's error got past both routes and the agent dropped the
  connection with no answer, which the apps show as the agent being
  unreachable. `/api/leds` now answers as it does for its other read
  failures (no brightness reading, with the reason), and
  `/api/drobosync` answers a 502 with the reason and "not configured".
  Nothing sent to the Drobo changes. `test_agent.py` gains five checks.
  (2026-11-05)
- **A photo-library rescan keeps what it cannot vouch for.** For the
  photo-upload API, which waits for a phone app: a rescan dropped from
  its index any photo it could not open at that moment (a share
  hiccup, a file in use), so the phone would have been asked to send it
  again, and it lost any upload that finished while it was reading the
  library. A photo it cannot read now stays in the index and counts as
  unchanged, and an upload that lands during the rescan is kept.
  `test_agent.py` gains two checks. (2026-11-02)
- **The photo index is saved soon after a burst of uploads, not only at
  the next upload.** The index of received photos is saved at most every
  five seconds, and a save that fell inside that window waited for the
  next upload or a clean shutdown, however long that took, so a crash
  after a burst could lose the burst's last uploads from the saved index
  and the phone would send them again. The skipped save is now made as
  soon as the five seconds have passed. `test_agent.py` gains one check.
  (2026-11-02)
- **The largest resumable photo upload is a setting you can see.** The
  agent refuses a chunked upload over `photos.max_file_gb` (32 GB unless
  set), but the key was missing from the defaults and from
  `config.example.json`, so a generated `config.json` never showed it.
  Both now carry it, at the same 32; what the agent accepts is
  unchanged. `test_agent.py` gains one check. (2026-11-02)
- **A broken reply from the update server is reported, not a crash.**
  When update checking is switched on and the server's reply broke off
  part-way or made no sense as HTTP, the error escaped the check, so the
  "Check for Updates" shortcut ended in a traceback and `/api/update`
  dropped the connection. It is now the same "Could not check for
  updates" answer as an unreachable server. Update checking stays off
  by default. `test_updates.py` gains two checks. (2026-11-02)
- **A malformed update setting or manifest is explained, not a crash.**
  With update checking switched on, an `updates` block in `config.json`
  that is not a block, a `manifest_url` or `channel` that is not text,
  or a manifest whose channel entry is not an object raised an error out
  of the check, so `/api/update` dropped the connection and the "Check
  for Updates" shortcut printed a traceback. The settings now answer
  "switched off" with the setting that is wrong, checked before
  anything is fetched, and the manifest answers "could not check" with
  what was wrong with it. `test_updates.py` gains five checks.
  (2026-11-02)
- **`"use_tls": "false"` in the email settings means false.** The
  setting was read as a yes/no of whatever was written, and any text
  counts as yes, so `"false"` written in quotes switched TLS on. Text is
  now read as the word it is (true/yes/on/1 or false/no/off/0, in any
  case); anything else keeps TLS on, the safe direction, and the agent's
  console says so. That changes the meaning of the empty values that
  used to switch TLS off, such as `null`, `""` and `[]`: they now keep
  it on, with the console line. `test_notify.py` gains nine checks.
  (2026-11-02)
- **Email alerts work with a mail server on port 465.** Port 465 speaks
  TLS from the first byte, and the agent only knew how to start plain
  and switch to TLS (STARTTLS), so a server offering only port 465 could
  not be used. Port 465 now connects over TLS from the start, whatever
  `use_tls` says; every other port is unchanged. While doing this, a
  separate weakness was found and recorded in the roadmap for the
  maintainer rather than changed: neither way checks the mail server's
  certificate. `test_notify.py` gains two checks. (2026-11-02)
- **A failed ntfy push is reported the way a failed email is, without
  its topic.** When the ntfy server could not be reached, the ntfy
  backend printed the error itself and carried on as if the push had
  gone, so nothing calling it could tell, and the printed error could
  include the push address with the topic in it, which is the secret. A
  server written without `https://` was worse: its error escaped the
  backend and the agent's console printed the whole address, topic
  included. Every failure is now reported to its caller, naming the
  server but never the topic; the agent's console still shows it, and
  the other alert channels still send. `test_notify.py` gains six
  checks. (2026-11-02)
- **An ntfy topic with a space or a `?`, `#` or `/` in it posts to that
  topic.** The topic went into the push address as typed, so those
  characters sent the push somewhere else. It is now quoted into the
  address whole; an ordinary topic of letters, digits, `-` and `_` is
  unchanged. `test_notify.py` gains three checks. (2026-11-02)
- **A backup from a folder to itself gives one reason, not two.** The
  same folder at both ends was refused as "the same folder" and also as
  "the destination is inside the source", which it is not. It now gets
  the first reason only; every other refusal is unchanged.
  `test_backup.py` gains one check. (2026-11-02)
- **Starting a backup from a network path no longer freezes its status.**
  Before a backup starts, the agent checks that the source folder
  exists, and on a network path that can wait out a network timeout.
  It did that while holding the lock the backup-status route reads
  through, so the apps' backup progress stopped answering for as long
  as the check took. The check now happens first, and two starts at
  once still make only one backup. `test_backup.py` gains two checks.
  (2026-11-02)
- **A backup stopped by an unexpected error says it stopped.** Only the
  errors of a copy that could not start were caught, so any other error
  left the finished backup showing "Running..." with no result, in both
  apps, for good. It now ends as failed, "Stopped by an unexpected
  error.", with the error named. `test_backup.py` gains two checks.
  (2026-11-02)
- **Backup progress reads robocopy in its own code page.** robocopy
  writes its progress in the Windows console's OEM code page, and the
  agent read it as UTF-8, so a file name with an accent or umlaut came
  out garbled in the progress both apps show. It is now read in the OEM
  code page on Windows. Found by reading the code: the tests check the
  choice and that it reaches robocopy, but no test copies a file with
  such a name, so the decode itself is unverified. Display only; what
  is copied is unchanged. `test_backup.py` gains two checks here and
  three on Windows. (2026-11-02)
- **"Change Drobo" in the Windows app no longer cancels its own search.**
  The button started a new device search and only then marked everything
  in flight as out of date, the search included, so the search threw its
  own result away and the picker stayed on "Searching..."; with automatic
  discovery off, the manually added Drobos never appeared. The old
  Drobo's work is now marked out of date first and the search starts
  last. There is no automated check for this (the window is not in the
  Windows test program); `docs/testers-tasks.md` section 7 has the steps.
  (2026-11-02)
- **The Windows app no longer paints a Drobo you have left, and its polls
  no longer pile up.** An answer that arrived after "Change Drobo" could
  still fill the Shares and Alerts tabs with the old Drobo's rows, hand
  its alerts to the notifier, or show its "Token rejected"; and a device
  search that failed after a newer one had started emptied the newer
  one's list. Each of those answers is now dropped once the user has
  moved on. The 10-second status poll and the 2-second backup poll each
  run one at a time, skipping a tick while the last one is still out,
  where before a slow agent let them stack up; a backup reading that
  lands after the backup finished no longer repaints its message.
  Checked by reading and by the Windows build, not by a test (see
  `docs/testers-tasks.md` section 7). (2026-11-02)
- **A JSON null in the agent's answer no longer reads as "Cannot reach the
  agent".** Where the Windows app expected a number, a flag or an object
  (`"capacity": null`, `"reachable": null`, a temperature of 41.5 where a
  whole number was expected), reading it threw, and the status poll
  reported the throw as the agent being unreachable. Every reader now
  falls back instead, and a payload whose `capacity` or `drives` is not
  the expected kind is treated as no reading, which leaves the last real
  figures on screen. A `port` in the agent's `config.json` written as
  text (`"port": "7420"`), which the agent itself runs with, no longer
  makes the app skip that file and miss its token. The Windows test
  program gains 24 checks for this. (2026-11-02)
- **Connect as... no longer reports a connected share as not connected
  when only saving the login failed.** The dialog said the login could not
  be saved and stayed open, as it should; but Cancel then told the app the
  share was not connected, so the Shares tab was not refreshed and Open
  gave up, and pressing Connect again tried a second connection, which
  Windows refuses while the first one stands. Now the share counts as
  connected however the dialog is closed, Cancel reads Close, the button
  reads "Try saving again" and only retries the save, and the fields are
  locked so the login saved is the one that connected. How and where the
  password is stored is unchanged. Checked by reading and by the Windows
  build; see `docs/testers-tasks.md` section 7. (2026-11-02)
- **One bad value in the Windows app's settings no longer resets the rest,
  and a save can no longer leave the file cut short.** A typed Drobo
  address saved with a port such as 7.5 made the app read every setting
  after it as its first-launch default (automatic discovery, the
  diagnostics choice, close to tray, notifications), and the next change
  to any setting wrote those defaults back over the user's choices. Now a
  bad port counts as no port for that one address, and each part of the
  file is read on its own. `settings.json` was also rewritten in place,
  so a crash or power cut during a save could leave a truncated file
  that read as a first launch; it is now written beside the old one and
  moved over it in one step. The file's name and contents are unchanged.
  The Windows test program gains 18 checks, working in a temporary
  folder. (2026-11-02)
- **A write whose answer is slow is no longer shown as a failure in the
  Windows app.** The app gave up on every agent request after 8 seconds,
  the same as one of the agent's own waits for the Drobo, so when the
  Drobo took a write and stayed silent the app showed "Could not reach
  the agent" in red, the colour kept for "nothing happened", and the
  share create and delete dialogs stayed ready to send it again, while
  the agent went on to settle the write with nobody listening. Writes
  (brightness, spin-down, share access, share create and delete,
  DroboApps Start and Stop) now wait 120 seconds, longer than the
  agent's worst case of 96, and reads keep 8. When no answer arrives
  anyway, the app says in amber that the change may have been done and
  to refresh and look before trying again, and the share dialogs close;
  only an agent that could not be reached at all is still red. Nothing
  sent to the Drobo changes. The Windows test program gains 7 checks,
  and `test_config_api.py` 2 (23 to 25), which fail if the agent's
  timeout is raised past what the app waits. (2026-11-02)
- **The Windows diagnostics report keeps its "why it could not be
  reached" section, and no longer calls an unknown uptime "just
  started".** A status reply with no device in it, which is what the agent
  answers in its first seconds before any reading, made the saved report
  drop that section and say the agent's reply could not be read as JSON.
  It now writes the section, then a DEVICE block saying there is no
  reading yet, with the agent's reason. A missing uptime read "just
  started", so a Drobo whose uptime read failed was reported as just
  booted; it now reads "unknown". An event whose time the agent could not
  decode prints "time not decoded" rather than a blank. The Windows test
  program gains 8 checks. (2026-11-02)
- **The Windows app's file browser shows sizes as the Status tab does,
  and its share-root check means the share.** The browser counted file
  sizes in 1024s under the same KB, MB and GB labels the Status tab uses
  for 1000s, so one app showed two figures for the same number of bytes;
  it now uses the Status tab's figures (Explorer counts in 1024s, so its
  column can read differently). Its guard against leaving the share
  accepted any path that began with the share's, so `\\host\Photos2` passed
  for `\\host\Photos`, as did a path with `..` in it; nothing navigated
  that way, but the guard now requires the share's own folder and refuses
  `.` and `..`. The Windows test program gains 9 checks. (2026-11-02)
- **`tools/nasd_sweep.py` checks its report path and the greeting
  before it sends anything.** `-o report.json`, a bare file name, failed
  only after every command had been sent, so the report of the whole
  sweep was lost; the report's folder is now made and its file opened
  first, so a path that cannot be written (a folder's own name, or a
  folder without write access) stops the run (exit 2) before the Drobo
  is contacted. A first greeting that could not be read (a refused
  connection, a frame that is not a Drobo's, XML that does not parse)
  ended in a traceback; it now stops with a plain message, as an empty
  serial already did. The commands sent and their bytes are unchanged.
  `tools/test_nasd_sweep.py` gains seven checks. (2026-11-02)
- **`tools/sweep_last_six.py` reads its arguments first and logs in
  with the serial of the host it sends to.** The serial used to be read
  from `sys.argv[1]` by hand before the arguments were parsed, so
  `sweep_last_six.py HOST --help` contacted the Drobo before printing
  help, an option before the host took the serial from
  `agent/config.json`'s address rather than from HOST, and calling
  `main()` from another script raised `NameError`. The arguments are now
  parsed first, the serial comes from HOST's own greeting, and a Drobo
  that reports no serial stops the run before any command. For the
  ordinary `sweep_last_six.py HOST` run the six commands, their order,
  the guard check and their bytes are unchanged. Two runs send different
  bytes, both measured against loopback fakes. With no usable address in
  `agent/config.json` (none, an empty one, or the shipped default
  `auto`), `sweep_last_six.py --timeout N HOST` used to take an empty
  serial, which the SDK refuses before sending, so it opened six
  connections and sent nothing (with `auto` it first looked up a host of
  that name to read its greeting on port 5000, and the serial was empty
  only because that name does not resolve); it now logs in with HOST's
  own serial and sends all six commands (ids 58, 67, 75, 79, 48 and 26:
  ModeSense, CacheBattery, DoPoll, AuthenticateUser, GetUpdate and
  Identify), each a 236-byte login and a 96-byte command, 332 bytes for
  a real Drobo's 15-character serial, as the tool was always meant to.
  With `agent/config.json` naming a different Drobo, the same run used
  to read that Drobo's greeting first and then send HOST six logins
  carrying the other Drobo's serial (a fake that accepts any login got
  the six commands with that serial too); it now contacts only HOST and
  sends HOST's own serial. Runs that sent nothing either way now also
  open nothing they did not need: `sweep_last_six.py --help`, with or
  without HOST, no longer reads a greeting (without HOST it read the
  greeting of the Drobo named in `agent/config.json`, when one was), and
  a HOST whose greeting gives no serial no longer gets six empty command
  connections. This entry first described these differences wrongly;
  corrected 2026-11-05. `tools/test_nasd_sweep.py` gains five checks.
  (2026-11-02)
- **`tools/access_codes.py` exits 1 when it has no Drobo address.**
  With no `--host` and no address in `agent/config.json` it said
  "No Drobo address" and exited 0, so a script running it took the
  failure for success. Nothing is sent on this path.
  `tools/test_nasd_sweep.py` gains a check. (2026-11-02)
- **`tools/access_codes.py`, `tools/sweep_last_six.py` and
  `tools/sweep_remainder.py` report a reply that is not a Drobo's
  instead of crashing.** Each caught only a network error, so a status
  greeting with the wrong framing or XML that did not parse (and, in
  `access_codes.py`, a shares config the SDK could not use) ended in a
  traceback. They now print why, as a network error at the same point
  already did: `access_codes.py`, and either sweep when the problem
  comes before its first command, exit 1; `sweep_last_six.py` stops
  after the command the device stopped greeting on, and
  `sweep_remainder.py`'s closing health check reports the problem, each
  still exiting 0 as they always have after a network error there.
  `access_codes.py` and `sweep_remainder.py` now report a reply that
  arrived but could not be read as that, not as "Could not reach the
  Drobo"; `sweep_last_six.py` keeps its one wording for both ("Drobo
  not reachable before we start: ...", "NOT ANSWERING -- ..."), with
  the reason after it. Only what is caught and what is printed change;
  nothing sent changes.
  `tools/test_nasd_sweep.py` gains eleven checks. (2026-11-02)
- **`tools/extract_commands.py` counts what was sent, and survives text
  after `<Params>`.** The device's replies have the same root as the
  commands, so they were all filed as commands sent (a 2026-08-06
  capture read as 564 requests and 0 responses), and the `<Result>`
  inside each reply was counted again as a phantom command. Documents
  are now filed by direction, what went to the Drobo against what came
  back, and a reply is one document. The printed "N command(s) sent"
  and the `--json` request and response lists change for any capture
  that holds replies, on purpose. Text between `</Params>` and the next
  element used to end the whole run with a `ParseError`; the parameters
  are now read as usual. `tools/test_extract_commands.py` gains five
  checks; `docs/protocol-map.md`'s tooling note says it is fixed.
  (2026-11-02)
- **`tools/fwtool.py rootfs` keeps everything inside the `-o` folder,
  and an image with nothing in it is not a crash.** The file listing,
  `rootfs-listing.txt`, was written one folder above the one named with
  `-o`, so with `-o .` or a top-level folder it landed in the parent
  folder or the drive's root; it is now written inside it
  (`vendor/README.md`'s layout says so). An image from which nothing
  could be extracted crashed writing that listing into a folder that
  had never been made; the folder is now made once the image has been
  read (so a mistyped image path makes none), and such an image reports
  0 paths and exits 0. `tools/test_fw_params.py` gains four checks.
  (2026-11-02)
- **`tools/dashboard_strings.py` keeps long tags in its vocabulary.**
  Every letters-only tag of 24 characters or more (a long CamelCase
  name such as a share-limit setting) was dropped from the tag counts
  and from `--gaps` as if it were a key, although the redaction applied
  to everything printed lets pure letters through. The counts now use
  that same rule, so such tags are listed, in narrow and wide strings
  alike; a long run with a digit or symbol in it is still left out.
  `tools/test_dashboard_strings.py` gains three checks. (2026-11-02)
- **`tools/nasd_dissect.py --max-preview` counts characters, as its
  help says.** It cut the payload's bytes before decoding them, so a
  preview of non-ASCII text came out short and could end in a character
  split in half (shown as `�`). Previews of ASCII payloads are
  unchanged. The flag, its default and the report's JSON keys are as
  they were; for testers who call `analyse_direction` by keyword, its
  `max_preview_bytes` parameter is now `max_preview_characters`.
  `tools/test_nasd_dissect.py` gains three checks. (2026-11-02)
- **`tools/nasd_tap.py` leaves no empty capture files when it cannot
  listen.** It made both capture files before binding its port, so a
  port already in use (most often by the agent) left two empty
  `nasd-tap-*` files behind in the capture folder. The port is now
  bound first; the relay and what it records are unchanged.
  `tools/test_nasd_dissect.py` gains three checks. (2026-11-02)
- **`scripts/check_versions.py --help` prints help.** The script only
  looked for `--quiet` among its arguments, so `--help` ran the check
  and printed the version table, and a misspelt flag such as `--quite`
  was ignored without a word. It now reads its arguments properly:
  `--help` prints usage, an unknown flag is refused (exit 2), and runs
  with no arguments (how `windows/README.md` says to run it before a
  release) or with `--quiet` behave as before.
  `agent/tests/test_updates.py` gains three checks. (2026-11-02)
- **`scripts/scan_for_pii.py` masks an email address's domain too.** A
  hit masked only the part before the `@` and printed the domain in
  full, and a personal domain is often a surname, so it reached the
  console and the CI log. The domain is now masked after its first
  letter, keeping its last label (`so*****@p**********.net`); the file
  and line number still say where to look. What is found is unchanged.
  `agent/tests/test_updates.py` gains a check. (2026-11-02)
- **`scripts/scan_for_pii.py` reads UTF-16 files, and says when it
  could not read one.** Every file was read as UTF-8, which turns a
  UTF-16 file (as PowerShell and other Windows tools write them) into
  text with a NUL between every pair of characters, so nothing in it
  could ever match; a file that could not be opened at all was left
  out without a word, and the scan could still call the tree clean.
  UTF-16 files are now decoded as UTF-16 -- always when they start with
  a byte-order mark, as PowerShell writes them, and without one when
  their first 4 KB is mostly Latin-1 text (UTF-16 in another script
  with no mark is still read as before) -- and every file that could
  not be read is listed with the reason; a scan that missed any is not
  called clean (exit 1). Every other file is read exactly as before.
  `agent/tests/test_updates.py` gains six checks. (2026-11-02)
- **`scripts/scan_for_pii.py --path` uses this machine's private name
  list.** Scanning another checkout took the private list from that
  checkout, so name detection was off (the list is never committed, so
  there usually is none) or used whatever list that tree carried. The
  list is now always read from the scanner's own checkout, and the scan
  prints which file it used; the reviewed exceptions in
  `scripts/pii_allow.txt` still come from the tree being scanned, which
  is the tree they were reviewed for. `agent/tests/test_updates.py`
  gains two checks. (2026-11-02)
- **`generate_icon.py` no longer claims byte-identical output.** Its
  docstring said the icons it writes reproduce identically on any
  machine. The pixels do; the compressed PNG bytes inside the `.ico`
  files depend on the zlib build, and with zlib 1.3 the larger frames
  come out a few bytes different from the committed ones while decoding
  to the same image. The docstring now says so. The icons are unchanged
  and were not regenerated. (2026-11-02)

### Changed
- **The browser dashboard's activity note no longer promises a refresh.**
  It said the figures were "refreshed every couple of minutes", which is
  false while the Drobo is not answering. It now says the agent asks for
  them every couple of minutes, and the age line above covers the rest.
  (2026-10-19)
- **The project is now free software: GPL-3.0-or-later.** Until now no
  licence had been granted and all rights were reserved. The full text is
  `LICENSE` at the top of the repository, the README's License section says
  the same, and the SDK's package metadata declares it (it said
  "Proprietary" before). The installer now puts a copy of `LICENSE` in the
  program folder, beside `TESTING.md`; on 2026-11-05 the installer
  workflow's elevated lifecycle test found it there, in
  `C:\Program Files\Drobo Dashboard REBORN`. (2026-10-19)
- **Names follow PEP 8 and say what they mean.** Classes, functions,
  variables and constants in the SDK, the agent, the tools and the tests
  are renamed so that each name says what it holds or does, and
  every exception's name ends in `Error`. This is a rename only: nothing
  sent to a Drobo, no agent route or JSON key, no `config.json` key and no
  command-line option changes, and every suite keeps its check counts.
  There are no compatibility aliases, so a script of your own that
  imports an old name from `drobo_nasd` stops at the import with an
  `ImportError` or `AttributeError` naming it. The list below gives the
  new name for every public name, keyword parameter and module constant
  that changed in the SDK and the agent, for the private helpers a
  script of your own is most likely to reach into, and for the names in
  the repository's scripts and tools that changed in a way a caller
  would notice; the tools' other functions and constants, local
  variables and the remaining private names are summarised by area at
  the end. Renamed (2026-10-19):
  - `drobo_nasd.config_cmd.ConfigWriteOutcomeUnknown` ->
    `ConfigWriteOutcomeUnknownError`
  - `drobo_nasd.sharewrite.ShareVerifyUnavailable` ->
    `ShareWriteOutcomeUnknownError` (the new name says what it means: the
    write went out and its outcome could not be established)
  - `drobo_nasd.discovery.IdentityMismatch` -> `IdentityMismatchError`
  - agent `drivers.DroboNotFound` -> `DroboNotFoundError`
  - agent `drivers.SimulatedWriteUnconfirmed` ->
    `SimulatedWriteUnconfirmedError`
  - `drobo_nasd.config_cmd.HEADER_LEN` -> `HEADER_BYTES`,
    `MAX_PAYLOAD` -> `MAX_PAYLOAD_BYTES` and `LOGIN_LEN` ->
    `LOGIN_PAYLOAD_BYTES`
  - `drobo_nasd.esatm.HEADER_LEN` -> `HEADER_BYTES` and `MAX_PAYLOAD` ->
    `MAX_PAYLOAD_BYTES`
  - `drobo_nasd.config_cmd.set_config`'s parameter `build_inner` ->
    `build_section_document` (only a call that passes it by keyword
    changes)
  - `drobo_nasd.droboapps.get_scalar` -> `_query_reply_body`, now
    private, as nothing outside the module calls it; its parameter
    `command` -> `command_name`
  - `tools/nasd_sweep.py`: `send_one_command`'s parameter `cmd_id` ->
    `command_id`; `tools/nasd_tap.py`: `HEADER_LEN` -> `HEADER_BYTES`
  - `drobo_nasd.shares.ACCESS_CONFIRMED` -> `CONFIRMED_ACCESS_CODES`
  - `drobo_nasd.shareedit.ACCESS_NONE` -> `NO_ACCESS_CODE`
  - `drobo_nasd.droboapps.COMMAND` -> `APPS_STATUS_COMMAND_NAME` and
    `drobo_nasd.identify.COMMAND` -> `COMMAND_NAME`
  - `drobo_nasd.drobosync.read`'s parameter `what` -> `read_kind` (only a
    call that passes it by keyword changes; the `"what"` key in the
    result stays)
  - `drobo_nasd.envelope.Envelope.esaid` -> `esa_id`, and the `esaid`
    parameter of `envelope.build_command` and `build_response` ->
    `esa_id`
  - `drobo_nasd.client.NasdClient`'s `esaid` parameter and attribute ->
    `esa_id`, and `drobo_nasd.client.State` -> `ConnectionState`, so
    `NasdClient`'s wrong-state errors now say `ConnectionState.NEW` and
    so on where they said `State.NEW`
  - `drobo_nasd.models.SEV_INFO` / `SEV_WARNING` / `SEV_CRITICAL` ->
    `SEVERITY_INFO` / `SEVERITY_WARNING` / `SEVERITY_CRITICAL`, and the
    same in the agent's `drobo_agent.models`, which re-exports them (the
    values `"info"`, `"warning"` and `"critical"` stay)
  - `drobo_nasd.models._gb` -> `gigabytes_to_bytes`, now public; its
    parameter `n` -> `gigabytes`
  - `drobo_nasd.framing.decode_frame`'s first parameter `buf` -> `data`
    (only a call that passes it by keyword changes)
  - `drobo_nasd.discovery.Verified` -> `VerificationResult`
  - `drobo_nasd.discovery.QTYPE_A` / `QTYPE_PTR` / `QTYPE_SRV` ->
    `RECORD_TYPE_A` / `RECORD_TYPE_PTR` / `RECORD_TYPE_SRV`, and
    `MDNS_ADDR` -> `MDNS_MULTICAST_ADDRESS`
  - `drobo_nasd.eventlog.TS_NOT_DECODED` -> `TIMESTAMP_NOT_DECODED`,
    `UEL_PATH` -> `USER_EVENT_LOG_PATH` and `COMMAND` -> `COMMAND_NAME`
    (`SEVERITY_NOT_DECODED` stays)
  - `drobo_nasd.sysinfo.PLAUSIBLE_C` -> `PLAUSIBLE_TEMPERATURE_RANGE_C`
  - `drobo_nasd.firmware.PULLED` -> `WITHDRAWN_RELEASES`, and the
    `Advisory` field `parsed` -> `release_numbers` (its place among the
    fields, and the `"release"` key in `Advisory.to_dict()`, stay)
  - `drobo_nasd.netcheck.DEFAULT_PREFIX` -> `DEFAULT_PREFIX_LENGTH`, the
    `Interface` field `prefix_len` -> `prefix_length` (its place among
    the fields stays), and `Interface.holds(ip)` ->
    `network_contains(address)`
  - agent `monitor.Monitor`'s `cfg` parameter and attribute -> `config`
  - agent `api._Handler` -> `_ApiRequestHandler`, and its class
    attributes `SHARES_TTL` -> `SHARES_CACHE_SECONDS`, `DISCOVER_TTL` ->
    `DISCOVERY_CACHE_SECONDS`, `DISCOVER_TIMEOUT` ->
    `DISCOVERY_LISTEN_SECONDS`, `CONFIG_TIMEOUT` ->
    `COMMAND_TIMEOUT_SECONDS` and `photos` -> `photo_store` (the
    `searched_for_seconds` key that `/api/discover` answers with stays)
  - agent `api.MAX_JSON_BODY` -> `MAX_JSON_BODY_BYTES`, and
    `api.serve(cfg, monitor, photos)` -> `serve(config, monitor,
    photo_store)`
  - agent `monitor.Monitor.NETWORK_HINT_TTL` ->
    `NETWORK_HINT_TTL_SECONDS`, and `Monitor.unsubscribe`'s parameter
    `q` -> `subscriber_queue`
  - agent `notify.EmailNotifier.TIMEOUT` -> `TIMEOUT_SECONDS`, and
    `notify.build`'s parameter `cfg` -> `notify_config`
  - agent `updates.DEFAULT_TIMEOUT` -> `DEFAULT_TIMEOUT_SECONDS`
  - agent `photos.PhotoStore.session()` -> `session_progress()`
  - agent `backup.BackupRunner.TAIL_LINES` -> `MAX_TAIL_LINES`, and
    `backup.interpret_exit_code`'s parameter `code` -> `exit_code`
  - agent `qr.svg(text, scale=6, quiet=4)` -> `svg(text,
    pixels_per_module=6, quiet_zone_modules=4)`; a call that passes the
    sizes by keyword must use the new names
  - agent `config.save(path, cfg)` -> `save(path, config_data)`,
    `drivers.build(cfg)` -> `build(drobo_config)`, and
    `drivers.MockDriver.fail_write`'s parameter `mode` -> `write_fault`
  - `agent/run_agent.py`: `DEFAULT_CONFIG` -> `DEFAULT_CONFIG_PATH`
  - `scripts/check_versions.py`: `PLACES` -> `VERSION_PLACES`, `collect`
    -> `collect_versions`, `problems` -> `find_problems`, `read` ->
    `read_repo_file`, `CSPROJ` -> `APP_CSPROJ_PATH`, `FOUR_PART` ->
    `FOUR_PART_LABELS`, `REFERENCE` -> `REFERENCE_LABEL` and `REPO` ->
    `REPO_ROOT` (what it prints and its exit codes stay)
  - `scripts/scan_for_pii.py`: `scan` -> `scan_files`, `PATTERNS` ->
    `BUILTIN_PATTERNS`, `REPO` -> `REPO_ROOT`, `SKIP_EXT` ->
    `SKIP_EXTENSIONS`, `EMAIL_OK` -> `ALLOWED_EMAIL_DOMAIN` and
    `ALLOW_CONTEXT` -> `CREDIT_CONTEXT` (what it reports and its exit
    codes stay)
  - `tools/nasd_dissect.py`: `print_proposed_header(report)` now takes
    the port too, `print_proposed_header(report, port)` (part of the
    dissector fix under Fixed above)
  - The SDK modules that read XML (`config_cmd`, `discovery`,
    `droboapps`, `drobosync`, `envelope`, `esatm`, `eventlog`,
    `sharewrite` and `sysinfo`) import `ElementTree` under its own name
    instead of as `ET`, so `drobo_nasd.<module>.ET` -> `ElementTree`;
    the same in `tools/extract_commands.py` and `tools/nasd_sweep.py`,
    whose SDK aliases `C` and `cc` also go (`nasd_sweep.commands` and
    `nasd_sweep.config_cmd` now)
  - Private helpers that scripts of your own may reach into:
    `config_cmd._frame` -> `_build_frame`, `config_cmd._send_inner` ->
    `_send_section_document`, `_recv_exact` (in `config_cmd` and
    `esatm`) -> `_receive_exactly`, `config_cmd._to_dict` ->
    `_element_to_dict`, `config_cmd._result_code` ->
    `_parse_result_code`, `sysinfo._ask` -> `_send_and_read_result`,
    `sharewrite._NAME_PATTERN` / `_NAME_RULE` -> `_SHARE_NAME_PATTERN` /
    `_SHARE_NAME_RULE`, `sharewrite._reads_back_as` ->
    `_access_reads_back_as`, `sharewrite._derive_volume` ->
    `_derive_volume_name`, `droboapps._DIM_MIN` / `_DIM_MAX` ->
    `_DIMMING_MIN` / `_DIMMING_MAX`, `droboapps._general_block` ->
    `_extract_general_block`, `identify._interval_xml` ->
    `_interval_params_xml`, `models.Volume._SCHEMES` ->
    `_PARTITION_SCHEME_NAMES`. Because `_send_inner`'s parameter is now
    `build_section_document`, the `ConfigWriteError` that `set_config`
    raises when that callable returns nothing now reads
    "build_section_document must return a non-empty document string"
    (it said `build_inner`)
  - Internal names in the SDK's write path (commands, config, share,
    DroboApps, DroboSync and Identify modules, the envelope and the older
    client and framing code); no behaviour changes
  - Internal names in the SDK's read side (the status greeting, system
    information, event log, discovery, firmware, model and network-check
    modules); no behaviour changes
  - Internal names in the SDK's sixteen test suites (their fake Drobos,
    fixtures, reply builders and local variables); no behaviour changes
  - Internal names in the agent's core (its configuration, driver,
    model, monitor and notification modules, and the agent's start-up
    script); no behaviour changes
  - Internal names in the agent's API and its helpers (the backup,
    photo-upload, QR-code and update-check modules); no behaviour
    changes
  - Internal names in the agent's ten test suites (their shared harness,
    stand-ins for the SDK and discovery, and local variables); no
    behaviour changes
  - Internal names in the tools and their five test suites (`tools/`:
    the network probe, the capture dissector and command extractor, the
    firmware and string tools, the command sweeps, the probe and the
    tap); among them `nasd_dissect.py`'s `SIG4` / `SIG` ->
    `SIGNATURE_DRINASD4` / `SIGNATURE_DRINASD` and `TCP_PORT` ->
    `DEFAULT_STATUS_PORT`, `fwtool.py`'s `J_*` / `C_*` / `DTYPE` ->
    the `JFFS2_*` names, after `linux/jffs2.h`, and `DIRENT_TYPE_NAMES`,
    and `drobo_probe.py`'s mDNS helpers, which take the SDK's names
    (`_encode_dns_name`, `_decode_dns_name`, `_build_mdns_query`,
    `MDNS_MULTICAST_ADDRESS`), and `test_nasd_dissect.py`'s `tmp_dir`
    -> `temp_dir`; every option, `--help` text and printed line stays
  - Internal names in the repository's scripts (the privacy scanner, its
    pre-commit hook's notes and the version checker) and the Windows
    app's icon generator; no behaviour changes
- **Code fits in 79 columns and comments in 72 (PEP 8); no behaviour
  changes.** Long lines are wrapped and long comments and docstrings
  reflowed, and the remaining style-checker findings are cleared. Nothing
  sent to a Drobo, no agent route or JSON key and no message the software
  prints changes, and every suite keeps its check counts. The one
  visible difference: ten command-line programs print their module
  docstring as the description in `--help`, so `run_agent.py`,
  `scripts/scan_for_pii.py` and the tools `access_codes.py`,
  `drobo_probe.py`, `fwtool.py`, `nasd_dissect.py`, `nasd_probe.py`,
  `nasd_sweep.py`, `nasd_tap.py` and `sweep_remainder.py` show that
  description re-wrapped to the new line lengths, with the same words and
  their usage and option lines unchanged; `nasd_sweep.py`'s also names the
  renamed `_build_frame` where it said `_frame`. With this done, a plain
  `python3 -m flake8` from the top of the repository reports nothing.
  Done (2026-10-19):
  - The SDK's config and share-write modules (`config_cmd.py`,
    `sharewrite.py`)
  - The SDK's DroboApps, Identify, DroboSync and share modules
    (`droboapps.py`, `identify.py`, `drobosync.py`, `shares.py`,
    `shareedit.py`)
  - The rest of the SDK (`sdk/drobo_nasd/`: the package's
    `__init__.py`, `commands.py`, `envelope.py`, `framing.py`,
    `client.py`, `esatm.py`, `sysinfo.py`, `eventlog.py`,
    `discovery.py`, `firmware.py`, `models.py` and `netcheck.py`); a
    docstring's closing quotes are back on their own line wherever the
    reflow had joined them to its last sentence
  - The agent's HTTP API (`agent/drobo_agent/api.py`)
  - The agent's driver layer (`agent/drobo_agent/drivers.py`)
  - The rest of the agent: its monitor, backup, photo, notification,
    update-check, QR and config modules, the web page's code, the package
    entry points and `run_agent.py` / `check_updates.py`
  - The agent's end-to-end test suite (`agent/tests/test_agent.py`)
  - The agent's other nine test suites (`agent/tests/`: backup, config
    API, drivers, DroboApps API, Identify API, notification simulation,
    notify, shares API and updates)
  - Eight of the SDK's test suites (`sdk/tests/`: config command,
    config write, discovery, DroboSync, status greeting, event log,
    firmware and Identify)
  - The SDK's other eight test suites and their shared fixtures
    (`sdk/tests/`: command channel, network check, share edit, share
    lifecycle, shares, share write, system info and write arbitration,
    and `conftest.py`)
  - The command-channel probing tools and their tests (`tools/`:
    `nasd_probe.py`, `nasd_sweep.py`, `nasd_tap.py`,
    `sweep_last_six.py`, `sweep_remainder.py` and the command-extract,
    firmware-parameter, dissector and sweep test suites)
  - The other tools (`tools/`: `access_codes.py`,
    `dashboard_strings.py`, `drobo_probe.py`, `extract_commands.py`,
    `fw_params.py`, `fwtool.py` and `nasd_dissect.py`)
  - The repository's own scripts and the icon generator
    (`scripts/check_versions.py`, `scripts/scan_for_pii.py`,
    `windows/DroboDashboardReborn/Assets/generate_icon.py`)
  - A tidy-up of what the reflow left behind, across the SDK, the
    agent, the tools, the scripts and their tests: `#:` comment blocks
    are one block again, every line starting `#:`; a docstring the
    reflow wrapped onto a second line closes on its own line; a
    two-line comment or docstring paragraph no longer ends in a
    one-word line; split strings break between phrases instead of
    leaving a word or two on a line of its own; a comment explaining a
    `# noqa` is an ordinary comment above it; section rules are one
    line again, with shorter dash runs; and the last few lines that
    only fitted behind a `# noqa: E501` or wrapped awkwardly work their
    value out in a local first. A `# noqa` that hid nothing goes, and so
    do the ones that only kept a needless import or a crowded line: the
    end-to-end suite imports one module per line, and the brightness
    write no longer imports a `ConfigWriteError` it never uses. The
    notification simulation's C# category list is held in
    `app_category_ids` where it was `cs_category_ids`. `eCmd` names the
    earlier renames missed in two tools and a test are called
    `command_name`, and
    `tools/access_codes.py`'s `read_share_access_codes` docstring now
    gives the dictionary's real key shape, a tab-joined `"share\tuser"`
    string. Messages, labels and printed text are unchanged; four
    programs' `--help` descriptions (`run_agent.py`, `nasd_dissect.py`,
    `nasd_sweep.py`, `sweep_remainder.py`) re-wrap a line differently,
    with the same words
- **Backup is graded Built, unverified in both records.** The roadmap
  called it Working and `docs/capabilities.md` Built, unverified, a split
  flagged on 2026-09-26. Its test suite copies real files between ordinary
  folders on every push (on the Windows runner, where robocopy exists), but
  no record shows it ever copying from a real Drobo share, and Working means
  working against the real device. Nothing the software does changes; one
  copy of a real share to an external drive moves it. (2026-10-29)
- **The readability rules the code follows are written down.** `CLAUDE.md`
  gains a section of its own: names that say what they hold, units
  included; guard clauses and at most two levels of nesting; functions of
  about 40 lines; docstrings that say why; and the names that never change
  because something outside the code reads them (routes, JSON and config
  keys, CLI flags, environment variables, file and registry names).
  Nothing the software does changes. (2026-10-29)
- **Write-path parameters name the thing they set.** For testers who call
  the SDK or the simulated driver from their own scripts by keyword, these
  parameter names changed (positional calls are unaffected):
  `droboapps.set_dimming(value)` -> `set_dimming(brightness)`;
  `sharewrite.create_share(name)` -> `create_share(share_name)`;
  `sharewrite.delete_share(name)` -> `delete_share(share_name)`;
  `MockDriver.set_dimming(value)` -> `set_dimming(brightness)`;
  `MockDriver.set_share_access(share, user, access)` ->
  `set_share_access(share_name, username, access_code)`. A rename only:
  every check, its order, every error message and every byte sent to the
  Drobo are as they were. (2026-10-29)
- **Readability pass: names with units, guard clauses, shallow nesting, short functions; no behaviour changes.**
  The code is now written to the rules in `CLAUDE.md`, one module per
  commit, with nothing the software does changed. Each commit was held
  to the 31 Python suites with the same counts, the same bytes sent to
  a simulated Drobo, the same dashboard and QR fingerprints, the same
  JSON keys on every read-only route and the same `--help` from every
  program. Faults found along the way were recorded, not fixed: they are
  listed under Phase 6 in `ROADMAP.md`. For testers whose own scripts
  use them, every public name and keyword parameter that changed, here
  and in the other entries of 2026-10-29 above, in one place (the PEP 8
  renames of 2026-10-19 to 24 are in their own entry). Renamed names:
  `api.serve` -> `build_http_server`; `Monitor.history_dicts` ->
  `history_points`; `Drobo5NDriver.timeout` -> `timeout_seconds` and
  `try_sweep` -> `discovery_sweep_enabled`; `BackupJob.plan` ->
  `backup_plan`; `extract_commands.extract` -> `extract_from_capture`
  and `DEFAULT_PORT` -> `DEFAULT_COMMAND_PORT`; `fw_params.analyse` ->
  `analyse_command`; `drobo_probe.SWEEP_RANGE` -> `SWEEP_PORT_RANGE`
  and `PROBES` -> `FINGERPRINT_PROBES`; `fwtool.Section`'s `offset`,
  `size`, `build` and `kind` -> `absolute_offset`, `size_bytes`,
  `build_number` and `payload_format`; `nasd_tap.Tap` -> `TrafficTap`;
  `generate_icon.ICON_SIZES`, `PLATE` and `WORDMARK` ->
  `ICON_SIZES_PIXELS`, `PLATE_COLOUR` and `WORDMARK_COLOUR`. Renamed
  keyword parameters (positional calls are unaffected):
  `droboapps.set_dimming(value)` and `MockDriver.set_dimming(value)` ->
  `brightness`; `sharewrite.create_share(name)` and
  `delete_share(name)` -> `share_name`;
  `MockDriver.set_share_access(share, user, access)` ->
  `(share_name, username, access_code)`;
  `config_cmd.set_config_raw(edit)` -> `edit_section`;
  `commands.is_safe_write(name)` -> `command_name`;
  `framing.decode_frame(data)` -> `buffered_bytes` and
  `FrameAssembler.feed(data)` -> `received_bytes`;
  `discovery.parse_mdns_response(data)` -> `packet`;
  `Monitor.history_points(limit)` -> `max_points`;
  `PhotoStore.ingest(data)` -> `file_bytes`;
  `drobo_probe.is_tcp_port_open(timeout)` and
  `fingerprint_port(timeout)` -> `timeout_seconds`,
  `mdns_discover(wait)` -> `wait_seconds`, `port_sweep(workers)` and
  `scan_subnet(workers)` -> `worker_count`, `hexdump(limit)` ->
  `max_bytes`; `fw_params.analyse_command`, `extract_strings` and
  `validate`'s `blob` -> `binary_bytes`;
  `dashboard_strings.strings_near(span)` -> `neighbour_count`;
  `nasd_dissect.read_pcap_classic(data)` and `read_pcapng(data)` ->
  `capture_bytes`, and `analyse_direction(label, report, max_preview)`
  -> `(direction_label, stream_report, max_preview_bytes)`;
  `nasd_probe.read_available(first_timeout, idle_timeout)` ->
  `(first_timeout_seconds, idle_timeout_seconds)`,
  `connect_to_status_port(timeout)` -> `timeout_seconds`,
  `classify_response(data)` -> `reply_bytes` and `hexdump(limit)` ->
  `limit_bytes`; `nasd_tap.TrafficTap(bin_path)` ->
  `client_bytes_path`, `handle_connection(client)` -> `client_socket`
  and `hexdump(limit)` -> `limit_bytes`; `generate_icon.build_shapes`
  and `render`'s `size` -> `size_pixels`, `word_width` and
  `word_predicate`'s `dot_size` -> `dot_size_pixels`. `set_spindown`
  keeps its `delay`. The sub-lines below say what changed in each
  module. (2026-10-29)
  - Private helpers that scripts of your own may reach into:
    `eventlog._command_xml` -> `_build_request_payload`. A rename only:
    every byte sent to the Drobo is unchanged. (2026-10-29)
  - Agent names that say what they return or hold, for testers who run
    the agent from scripts of their own: `api.serve` ->
    `api.build_http_server` (it builds the server and leaves starting it
    to the caller, as before); `monitor.Monitor.history_dicts` ->
    `history_points` (the `/api/history` route, its `?limit=` query
    and the `points` key it answers with stay);
    `photos.PhotoStore.ingest(data)` -> `ingest(file_bytes)` (positional
    calls are unaffected). A rename only: every route, JSON key and
    message is as it was. (2026-10-29)
  - Capture and firmware tools name what they process, for testers who
    import them from scripts of their own: `extract_commands.extract` ->
    `extract_from_capture`; `fw_params.analyse` -> `analyse_command`.
    The command lines, their flags and their `--json` output are
    unchanged, as are the `port=` and `window=` parameters. (2026-10-29)
  - `sdk/drobo_nasd/config_cmd.py`: the write path reads as its steps,
    each a named helper; for testers who call it by keyword,
    `set_config_raw(edit)` -> `set_config_raw(edit_section)`
    (positional calls are unaffected). Every except clause, its order,
    the read-back that decides an unacknowledged write, and every byte
    sent to the Drobo are as they were. (2026-10-29)
  - `sdk/drobo_nasd/commands.py`: the gate helpers say what they check
    and why; for testers who call it by keyword, `is_safe_write(name)`
    -> `is_safe_write(command_name)`. The write-gate sets, their
    members and every refusal are as they were. (2026-10-29)
  - `sdk/drobo_nasd/envelope.py`: building and parsing a request read
    as named steps. Private helpers only; every byte and every XML
    element sent to the Drobo is unchanged. (2026-10-29)
  - `sdk/drobo_nasd/framing.py`: frame decoding names its lengths and
    offsets; for testers who call it by keyword, `decode_frame(data)`
    -> `decode_frame(buffered_bytes)` and `FrameAssembler.feed(data)` ->
    `feed(received_bytes)` (positional calls are unaffected).
    (2026-10-29)
  - `sdk/drobo_nasd/client.py`: the speculative client says why its
    request and state machine work the way they do, in docstrings and
    local names only. (2026-10-29)
  - `sdk/drobo_nasd/sharewrite.py`: each share write reads as its
    steps, and each refusal is a named check. Private helpers and local
    names only; every check, every except clause and its order, the
    read-back that decides an unacknowledged write, and every byte sent
    to the Drobo are as they were. (2026-10-29)
  - `sdk/drobo_nasd/shareedit.py`: `set_user_access` and
    `describe_change` read as their steps. Private helpers and local
    names only; every check and message is as it was, and the module
    still sends nothing to the Drobo. (2026-10-29)
  - `sdk/drobo_nasd/shares.py`: the account and share walks are
    flat, and the access advice and link report are built by named
    helpers. Every user-visible string, JSON key and key order is as
    it was. (2026-10-29)
  - `sdk/drobo_nasd/droboapps.py`: the readers share one parse,
    and each writer reads as its checks. Private helpers and local
    names only (`set_spindown` keeps its `delay` parameter); every
    check, its order, every message, the read-backs and every byte
    sent to the Drobo are as they were. (2026-10-29)
  - `sdk/drobo_nasd/drobosync.py`: `parse_sync_reply` and
    `summary` read as their steps. The reads happen in the same order
    with the same skips, and their keys are unchanged. (2026-10-29)
  - `sdk/drobo_nasd/identify.py`: the command line reads as its
    steps and the result parse is its own helper; a docstring that
    contradicted the no-retry policy now matches it. The request
    bytes, every printed line, exit code and the `--help` text are as
    they were. (2026-10-29)
  - `sdk/drobo_nasd/esatm.py`: the status-greeting parser reads as
    its parts (device info, drives, capacity, pack health), in the
    same order as before. Private helpers and local names only; the
    timeout message and every field read are as they were. (2026-10-29)
  - `sdk/drobo_nasd/sysinfo.py`: one login helper and one
    result-element reader replace two copies of each. The same frames
    go out in the same order, the same errors are raised in the same
    order, and the socket still closes however the call ends.
    (2026-10-29)
  - `sdk/drobo_nasd/eventlog.py`: the reply's refusals read as named
    steps, and the login goes through sysinfo's shared helper. Every
    refusal, its order and message, and every byte sent to the Drobo
    are as they were. (2026-10-29)
  - `sdk/drobo_nasd/discovery.py`: browsing, verifying and resolving
    read as named steps; for testers who call it by keyword,
    `parse_mdns_response(data)` -> `parse_mdns_response(packet)`
    (positional calls are unaffected). Every message, the order in
    which candidates are tried and the identity check are as they
    were. (2026-10-29)
  - `sdk/drobo_nasd/firmware.py`: the withdrawn-build advisory is
    built by its own helper; its headline, detail text and JSON keys
    are byte-identical. (2026-10-29)
  - `sdk/drobo_nasd/models.py`: the shapes say why they look the way
    they do, and units the field names cannot carry are comments.
    Every field keeps its name and order, so the agent's JSON keys are
    unchanged. (2026-10-29)
  - `sdk/drobo_nasd/netcheck.py`: the interface parser reads one line
    at a time through named helpers, taking the same decisions in the
    same order. Private helpers and local names only; every
    user-visible text is byte-identical. (2026-10-29)
  - `agent/drobo_agent/drivers.py`: the long methods read as their
    steps, and the bare numbers are named constants; for testers whose
    scripts read the real driver's attributes,
    `Drobo5NDriver.timeout` -> `timeout_seconds` and `try_sweep` ->
    `discovery_sweep_enabled`. The config keys `timeout` and
    `discovery_sweep`, every JSON key and message, the simulator's
    random draws and their order, and every call into the SDK are as
    they were. (2026-10-29)
  - `agent/drobo_agent/api.py`: the routes read as a table, each
    answered by a named method, and the long handlers read as their
    steps; the bare numbers are named constants. Every route, JSON key,
    header, message and status is as it was, and the config-write
    path's order of refusals is unchanged. (2026-10-29)
  - `agent/drobo_agent/models.py`: `Alert.active` and `Alert.to_dict`
    say why "active" is derived from `cleared_at` and added to the JSON
    by hand. Docstrings only; no code changed. (2026-10-29)
  - `agent/drobo_agent/monitor.py`: each alert rule is its own function,
    called in the same order, and the fire/resend/clear loop is its own
    step; for testers who call it by keyword,
    `Monitor.history_points(limit)` -> `history_points(max_points)`
    (positional calls, the `/api/history` route and its `?limit=` query
    are unaffected). Every alert key, message and the order
    notifications go out in are as they were. (2026-10-29)
  - `agent/drobo_agent/config.py`: reading the file is its own step, and
    the docstrings say why the merge is deep and the save atomic. Both
    error messages, their order, the first-run token and every config
    key are as they were. (2026-10-29)
  - `agent/drobo_agent/notify.py`: one builder per notification backend
    and one SMTP path, with STARTTLS, login and send in the same order
    as before. Every skip message, timeout and config key is as it was.
    (2026-10-29)
  - `agent/drobo_agent/backup.py`: the destination refusals and the copy
    are named steps; for testers whose scripts read it, `BackupJob.plan`
    -> `backup_plan`, which no longer shadows the module's `plan()`
    function. Every refusal, its wording and order, the robocopy command
    and the JSON keys are as they were. (2026-10-29)
  - `agent/drobo_agent/photos.py`: the upload steps the single-shot and
    chunked paths share are named helpers, and the limits are named with
    their units. Private helpers and local names only; every check,
    refusal message, its order, the lock and every JSON key are as they
    were. (2026-10-29)
  - `agent/drobo_agent/qr.py`: each stage of the QR encoder is its own
    named step, with the specification's reasons in the docstrings.
    Private helpers and local names only; every matrix and SVG it draws
    is identical. (2026-10-29)
  - `agent/drobo_agent/updates.py`: `check()` and `main()` read as named
    steps, and a helper that only checks a checksum's shape is no longer
    called "verified". Every message, exit status and the order of the
    checks are as they were, and nothing is downloaded or installed.
    (2026-10-29)
  - `agent/run_agent.py`: `main()` reads as its start-up steps, and says
    why `--once` connects by itself and why shutdown runs on its own
    thread. The flags, `--help` text, banner lines and shutdown order
    are as they were. (2026-10-29)
  - `agent/check_updates.py`: `main()` says why any failure to run
    becomes exit status 3 rather than Python's 1. Docstring only; no
    code changed. (2026-10-29)
  - `tools/nasd_dissect.py`: the capture readers and reports are split
    into named steps, and the header-shape search is one walk in the
    same order as before, so a tie still keeps the same shape. Private
    helpers and local names only; the printed output, the `-o` JSON
    report and its keys, and the command line are as they were.
    (2026-10-29)
  - `tools/extract_commands.py`: one helper per printed section and per
    scan; for testers who import it, `DEFAULT_PORT` ->
    `DEFAULT_COMMAND_PORT` (still 5001). The printed report, the
    `--json` file, the exit codes, the command line and the `port=`
    keyword are as they were. (2026-10-29)
  - `tools/drobo_probe.py`: one runner per sub-command, and the
    timeouts and sizes are named with their units; for testers who
    import it, `SWEEP_RANGE` -> `SWEEP_PORT_RANGE` and `PROBES` ->
    `FINGERPRINT_PROBES`. Every sub-command prints the same lines,
    sends the same bytes and writes the same report, and the command
    line and `--help` are unchanged. (2026-10-29)
  - `tools/fwtool.py`: the JFFS2 rebuild reads as its steps; for testers
    who import it, `Section`'s fields `offset`, `size`, `build` and
    `kind` -> `absolute_offset`, `size_bytes`, `build_number` and
    `payload_format`. Every sub-command prints the same lines and
    writes the same files, and the command line and `--help` are
    unchanged. (2026-10-29)
  - `tools/fw_params.py`: `main` reads as three steps and the binary is
    named as bytes. The listing, the `--validate` report, the exit
    codes, the `--min` and `--window` flags, the `window=` keyword and
    the returned keys are as they were. (2026-10-29)
  - `tools/dashboard_strings.py`: one function per report, and the
    credential regexes are named for what they match (same patterns
    and flags). Every report prints the same lines and returns the
    same exit code, and the command line is unchanged. (2026-10-29)
  - `tools/nasd_probe.py`: one helper per attempt, and the timeouts are
    named in seconds; for testers who import it, `read_available`'s
    `first_timeout` and `idle_timeout` -> `first_timeout_seconds` and
    `idle_timeout_seconds`, `connect_to_status_port(timeout)` ->
    `timeout_seconds` and `hexdump(limit)` -> `limit_bytes` (positional
    calls are unaffected). The bytes sent, the order of attempts, the
    console output, the JSON report and the command line are as they
    were. (2026-10-29)
  - `tools/nasd_sweep.py`: the login, the command and the reply are each
    their own helper. Every except clause and its order, the bytes sent,
    every record and its keys (`elapsed_s` included), the console output,
    the report and the command line are as they were, and the keyword
    parameters other tools pass keep their names. (2026-10-29)
  - `tools/nasd_tap.py`: `main` reads as its steps, and the tap's file
    writing and console printing are apart; for testers who import it,
    `Tap` -> `TrafficTap` and its `bin_path` -> `client_bytes_path`. The
    relayed bytes, both capture files and their JSONL keys, the console
    output, the exit codes and the command line are as they were.
    (2026-10-29)
  - `tools/sweep_last_six.py`: one helper per step, and the port and
    waits are named with their units. The commands sent, their order,
    the health checks between them, the console output, the report and
    the exit codes are as they were. (2026-10-29)
  - `tools/sweep_remainder.py`: `main` reads as its steps, and its
    timeouts and pauses are named in seconds. The safety check, the
    commands sent and their order, the console output, the report and
    the exit codes are as they were. (2026-10-29)
  - `tools/access_codes.py`: one function per step, and the snapshot's
    `share<TAB>user` key is explained. The reads from the device, the
    `before.json` snapshot and its keys, the console output, the exit
    codes and the command line are as they were. (2026-10-29)
  - `scripts/check_versions.py`: the version map is named, and the
    per-file read and the four-part comparison are their own steps. The
    files read, the table, the problem sentences and the exit codes are
    as they were. (2026-10-29)
  - `scripts/scan_for_pii.py`: the six-deep scan loop and the long
    `main` are split into named steps. Every label, note, message, exit
    code, command-line option and the order of the accept rules are as
    they were. (2026-10-29)
  - `windows/DroboDashboardReborn/Assets/generate_icon.py`: the shape
    builder and the renderer are split into named steps, and sizes are
    named in pixels. Both icons it draws come out byte-identical; the
    committed `.ico` files were not regenerated. (2026-10-29)
  - `windows/DroboDashboardReborn/AlertNotifier.cs`: the remembered
    alert keys and the first-pass flag are named for what they hold.
    Private names only; every category id, key prefix and the rules
    that decide which alerts notify are as they were. (2026-10-29)
  - `windows/DroboDashboardReborn/AlertRow.cs`: each alert-row property
    says what it is for. Doc comments only; no property is renamed here
    (`SortTime` -> `SortTimeUnixSeconds` came with the app's earlier
    names commit, and nothing binds to it). (2026-10-29)
  - `windows/DroboDashboardReborn/App.xaml.cs`: start-up reads as its
    steps, reading `--agent-config` and installing the last-chance
    error handlers in the same order as before. The flag, the message
    and its caption are as they were. (2026-10-29)
  - `windows/DroboDashboardReborn/ConnectShareDialog.xaml.cs`: the
    dialog's set-up and its Connect button read as named steps, with
    early returns in place of nested branches. Every message, the drive
    letters offered and the order of connect, save and close are as
    they were. (2026-10-29)
  - `windows/DroboDashboardReborn/CredentialStore.cs`: the unmanaged
    pointers are named as pointers, and zeroing and freeing them are
    their own helpers, called in the same order. Every message and the
    Windows API calls are as they were. (2026-10-29)
  - `windows/DroboDashboardReborn/DeleteShareDialog.xaml.cs`: the
    delete callback and the typed-name check are named for what they
    do. The route, its `confirm_name` key, the comparison and every
    string the dialog shows are as they were. (2026-10-29)
  - `windows/DroboDashboardReborn/DiagnosticsChoiceDialog.xaml.cs`: the
    choice and why it defaults to Cancelled are documented. Doc
    comments only. (2026-10-29)
  - `windows/DroboDashboardReborn/DiagnosticsReport.cs`: one helper per
    report section, in the same order as before. Every heading, label,
    format and JSON key read is as it was. (2026-10-29)
  - `windows/DroboDashboardReborn/DiscoveredDeviceRow.cs`: each
    picker-row property says what it holds and where it comes from. Doc
    comments only; no property is renamed. (2026-10-29)
  - `windows/DroboDashboardReborn/DriveRow.cs`: each bay-row property
    says what it shows and what an empty bay gets. Doc comments only;
    no property is renamed. (2026-10-29)
  - `windows/DroboDashboardReborn/DroboAppRow.cs`: each DroboApp-row
    property says what it is for, including why an app's name is never
    reworded. Doc comments only; no property is renamed. (2026-10-29)
  - `windows/DroboDashboardReborn/DroboSettings.cs`: one reader per
    `settings.json` section, called in the same order inside the same
    error handling. Every settings key and value is as it was.
    (2026-10-29)
  - `windows/DroboDashboardReborn/EventLogRow.cs`: the chip fields say
    what they hold and why the label falls back to "LOG". Comments
    only; no property is renamed. (2026-10-29)
  - `windows/DroboDashboardReborn/JsonHelpers.cs`: the getters say why
    a missing or mistyped key falls back instead of throwing; locals
    spelled out. Every formatted size is as it was. (2026-10-29)
  - `windows/DroboDashboardReborn/MarkdownGuide.cs`: one helper per kind
    of block, tried in the same order as before. The HTML written for
    the Shares guide is unchanged. (2026-10-29)
  - `windows/DroboDashboardReborn/NewShareDialog.xaml.cs`: names say
    what they return or hold, and the 27-character limit is named.
    Every message is as it was. (2026-10-29)
  - `windows/DroboDashboardReborn/NotificationCategoryRow.cs`: `Id`
    says it is the key saved in `settings.json`; bound properties keep
    their names. (2026-10-29)
  - `windows/DroboDashboardReborn/ShareBrowserWindow.xaml.cs`: the
    folder read and its failures get a method of their own, called at
    the same point. Every message is as it was. (2026-10-29)
  - `windows/DroboDashboardReborn/ShareRow.cs`: each plain field says
    what it holds. Comments only; no property is renamed here
    (`TimeMachine` -> `IsTimeMachine` came with the app's earlier names
    commit, and nothing binds to it). (2026-10-29)
  - `windows/DroboDashboardReborn/SmbConnections.cs`: the connection
    enumeration is split into named steps with the same cleanup on
    every path, and its buffer size is named in bytes. (2026-10-29)
  - `windows/DroboDashboardReborn/SplashWindow.xaml.cs`: `Done` ->
    `Dismiss` and `Report` -> `ReportStatus`, callers moved with them.
    (2026-10-29)
  - `windows/DroboDashboardReborn/TrayIconManager.cs`: the tooltip,
    balloon and timeout limits are named constants with their reasons;
    every value is as it was. (2026-10-29)
  - `windows/DroboDashboardReborn/WriteOutcome.cs`: the two verdicts a
    write's answer is weighed by have names. The outcome strings and
    their mapping are unchanged. (2026-10-29)
  - `windows/DroboDashboardReborn/MainWindow.xaml.cs`: fields, brushes,
    helpers and poll intervals say what they are. Every JSON key, route,
    user-visible string and XAML name is as it was. (2026-10-29)
  - `windows/DroboDashboardReborn/MainWindow.xaml.cs`: every doc
    comment sits on the member it describes. Comments only.
    (2026-10-29)
  - `windows/DroboDashboardReborn/MainWindow.xaml.cs`: the start-up,
    device picker and settings methods are split into named helpers
    called at the same points. (2026-10-29)
  - `windows/DroboDashboardReborn/MainWindow.xaml.cs`: the Status,
    Alerts and Shares renderers are split into named helpers; every
    control is written in the same order. (2026-10-29)
  - `windows/DroboDashboardReborn/MainWindow.xaml.cs`: the Settings and
    Tools tab handlers are split into named helpers. Every JSON key,
    string and message is as it was. (2026-10-29)
  - `windows/DroboDashboardReborn/MainWindow.xaml.cs`: no method nests
    more than two levels deep. (2026-10-29)
- **The command gate refuses anything it does not know.** The SDK's
  check for a command that must never be sent answered "not refused" for
  an id the firmware's table does not hold (such as 200 or -1) and for a
  misspelt name, and the older experimental client would have framed and
  sent such an id. Now an unknown id, an unknown name, or a value that is
  neither a name nor a plain number counts as refused, and that client asks
  the same check before anything is sent. Stricter only: every command the
  software sends is in the table, so nothing it sends today changes.
  (2026-11-02)
- **`eCmdGetNASUsernamePassword` is refused.** By its name this command
  returns share usernames and passwords. It was sent once, by the second
  command sweep on 2026-07-27, and answered empty, but one empty answer on
  one firmware is no promise for another, and nothing here needs what it
  would return. It is now in the list of commands that are never sent, in a
  group of its own (it is a read, not a write), which takes that list from
  53 names to 54. `tools/sweep_remainder.py` no longer lists it (its own
  safety check would otherwise stop the sweep) and records why. Nothing the
  software sends otherwise changes. (2026-11-02)

### Removed
- **Five pieces of code that nothing used.** An unused `_text` helper in
  `sdk/drobo_nasd/drobosync.py`, a copy of the photo settings that
  `agent/drobo_agent/photos.py` stored and never read, the same kind of
  copy of the Drobo settings that the agent's base driver class kept as
  `cfg` and nothing read (2026-10-24), three palette
  colours the icon generator no longer draws with, and an unused helper
  in `sdk/tests/test_discovery.py`. The DroboSync module's notes also
  said its field names were read defensively. No field is named there:
  every value in a reply is read generically, and the notes now say so.
  Nothing the software does or sends to a Drobo changes, the icons are
  byte-for-byte the same, and no suite's check count moves. (2026-10-19)

## 1.1.0 -- 2026-10-15

Everything below has landed since 1.0.0.

**Before you install 1.1.0: uninstall 1.0.0 first.** 1.1.0 installs into
Program Files for everyone on the PC, and 1.0.0 installed into your own user
profile; Windows Installer cannot upgrade one of those in place with the
other, so installing 1.1.0 over it leaves two copies that do not know about
each other. Remove 1.0.0 from Settings > Apps, then install 1.1.0. Your
settings and access token are kept: they were never in the program folder.
(Why, under Changed below.)

**Where releases come from now.** 1.1.0 and every later release are published
on this repository's own Releases page. 1.0.0 came from a separate, code-only
copy of this repository, which is retired and will get no further releases:
on 2026-10-08 this repository itself became the public one. The advice above
does not change -- uninstall 1.0.0 first, wherever you got it.

### Added
- **Every push runs the tests by itself.** The repository now carries a
  workflow that runs all thirty Python suites and the Windows app's own checks
  on every push, on Windows, as well as the secrets-and-personal-data scan and
  the compile check it already ran. A release is no longer the first time they
  have all been run together. (First green run on GitHub 2026-09-20, both
  jobs.)
- **The privacy guard knows the Drobo's own identifiers.** The scanner
  (`scripts/scan_for_pii.py`) recognises the shape of a Drobo serial number
  and a Drobo MAC address alongside the user-folder paths and email addresses
  it already caught, and masks what it finds instead of reprinting it.
- **Settings shows versions.** The Drobo page under Settings now lists this
  app's version and the connected Drobo's firmware, beside its network
  configuration. The firmware line follows every status reading, so it names
  the Drobo actually connected, and says so when none is.
- **The simulated Drobo has an account: user `admin`, password `admin`.** It
  has read/write access to every simulated share, including Private, where
  Everyone has none. With no account, "Connect as..." was greyed out and the
  sign-in flow could not be tried without hardware. When the app is attached to
  the simulator, the Connect dialog asks the simulator to check the login
  (`POST /api/mock/sign-in`, mock driver only) instead of Windows, because the
  simulated shares point at an address with no file server behind it. A wrong
  password fails with the same message a real Drobo would give. Nothing
  simulated is ever handed to Windows: no drive is mapped and no login is
  saved to Credential Manager, where a pretend login could shadow a real one.
- **Save a share login on this PC.** Ticking "Save this login on this PC" in
  the connect dialog stores the Drobo username and password in Windows'
  Credential Manager, encrypted by Windows under your Windows account, so you
  are not asked again -- in this app or in File Explorer. It is optional and
  off unless ticked, it can be removed from the dialog or from Control Panel,
  and this project still writes no password file of its own and invents no
  encryption. The box used to be greyed out unless you were mapping a drive
  letter, because the only mechanism then was a flag Windows applies to mapped
  drives and silently ignores otherwise; it now works either way.
- **Configuration writes**, the first changes this software makes to the
  device: LED brightness and drive spin-down delay, written as a
  read-modify-write of the device's live settings block that refuses if the
  block holds an unrecognised field.
- **Per-user share access** writes, verified on hardware. Only the confirmed
  read/write level (code 1), code 0 (most likely "no access", but not
  confirmed -- written because no access is the safe direction to be wrong
  in), or a level already set on the device can be written; the SDK never
  invents a code.
- **Create and delete a share**, from a capture of the original Dashboard doing
  both. Delete requires the share name confirmed twice. Create has been
  applied to a real device once; delete has not yet been sent to one.
- **Start / stop an installed DroboApp**, validated against the device's own
  list. Built from a capture of the original Dashboard; this software has not
  yet sent it to a real device.
- **The device's event log** (`eCmdGetUserEventLog`) fetched and shown in both
  the Windows app and the browser dashboard. The reply's per-line timestamp
  and severity format is still undecoded, so those fields are marked as not
  decoded rather than invented.
- **PSU and fan alerts**, plus an end-to-end notification simulation so the
  alert path can be exercised without a fault on real hardware.
- **Advanced Configuration** panel in the Windows app, behind the admin login;
  a **health card**, **event log viewer**, and **per-share user lists**.
- **In-app file browser** for a mounted share, and an explicit mount flow.
- Browser dashboard brought to **write parity** with the Windows app.
- A **PII scanner** and pre-commit guard for the repository.
- `docs/testers-tasks.md`: what needs hardware the maintainer does not have,
  with read-only steps a tester can run and report.
- **An installer testers can actually use.** The MSI now bundles its own
  Python runtime (the embeddable 3.14 distribution from python.org, version
  and SHA-256 pinned in `windows/installer/python-embed.lock`), so nothing
  else needs installing. The agent's `config.json` -- with the access token
  it generates -- lives in `%LOCALAPPDATA%\DroboDashboardReborn`, so an
  uninstall removes the program folder completely (including the files the
  agent generated in it), while your settings are kept the way most apps
  keep them, and a reinstall or upgrade picks up where you left off. A Start
  Menu **Uninstall** entry. `TESTING.md` ships inside the install folder.
  The lifecycle test (`windows/test-installer.ps1`) runs the installed
  product through its own launcher against the simulated driver, waits for
  the agent to answer, checks the token gate, and -- given a second, higher-
  numbered MSI -- proves an upgrade keeps user data and wipes the old
  program files.
- `docs/capabilities.md`: what the software is meant to do and how far each
  part has got, every row checked against the code; and
  `docs/development-history.md`: how it was built, in order, including the
  turns that were wrong. Both ship with each release. Every other project
  document now points at them.
- This changelog.

### Fixed
- **The agent no longer stops when it cannot find the Drobo at start-up.**
  With automatic discovery, the default, an agent that found no Drobo when it
  started exited before serving anything: a Drobo that was off or still
  booting, or a PC whose own network was not up yet, meant no dashboard, no
  alerts and no monitoring -- and an agent started at boot stayed that way.
  It now starts anyway, says it cannot reach the Drobo, and looks again on
  every poll; when the Drobo appears it is picked up with no restart. A
  device that answers but is not your Drobo still stops the agent, now with a
  plain message naming both serial numbers instead of a Python traceback, and
  a fixed address that answers with something other than a Drobo is treated
  like any other unreachable Drobo instead of ending in one. The message the
  agent's window shows when it does stop is updated to match.
- **Something on the network that answers but never finishes replying can no
  longer stall the app.** A socket timeout bounds each read, not the whole
  read, so anything on the network that answered and then trickled one byte
  at a time could hold a frame open for hours -- on the status channel that
  was enough to wedge the device picker until a restart, because the agent
  holds the discovery lock across that read. The status channel, and the
  settings reads and writes on the command channel, now give each reply a
  time limit that covers the header and the payload together. The other
  command-channel requests -- temperature and uptime, the event log,
  Identify, DroboApps and DroboSync -- do not have it yet and still rely on
  the per-read timeout alone. A device that answers normally is unaffected.
- **The share-permission help text no longer calls code 0 confirmed.** Both
  the Windows app and the browser dashboard said "only the two confirmed
  levels are offered: 1 = read/write and 0 = no access". Only code 1 has
  been confirmed against the original Dashboard. Code 0 is most likely no
  access (every share seen with it was unreachable), and the text now says
  exactly that, as does the README's list of what the software writes.
  What can be set has not changed.
- **A build made with `-Version` now says that version everywhere.** The
  option changed the package, the folder and `version.txt` but never reached
  the compiled program, so a release built that way would have reported a
  version its own Add/Remove Programs entry disagreed with -- and Windows
  Installer compares that file version when deciding whether to replace a
  file. A build with no `-Version` is byte-for-byte what it was. A new check
  (`scripts/check_versions.py`, also run by the test sweep) compares the seven
  places the release number is written and fails if any of them disagree.
- **The installer's testing guide no longer describes a version that was
  never released.** It told testers that "versions up to 1.0.1" installed
  into their user profile; the only release so far is 1.0.0, and the package
  became per-machine on 2026-09-08. The upgrade examples now read as
  examples rather than as a build anyone can get.
- **The iOS entry in the testers' task list explains itself.** It pointed at
  a file that the separate, code-only public copy of the time did not ship.
  It now says the substance:
  no third-party iOS app may run continuously in the background, so an iOS
  client would back up on arriving home and catch up overnight while
  charging -- a platform limit, not an agent limit -- and there is nothing
  for a tester to run today.
- **The simulated Drobo gets a random access token.** `START WITH SIMULATED
  DROBO (testing).bat` used to write one fixed token into the simulator's
  settings and print it, and the launcher that wrote it is a published file,
  so that value was readable by anyone -- which made it the same as no token
  at all. It was never demo-scoped either: one token opens every route on the
  agent, including the one that starts a backup. The launcher now leaves the
  token empty and lets the agent generate a random one, exactly as it already
  does for the real `config.json`, then reads that value back for the
  dashboard link and the examples it prints. A PC still carrying the old fixed
  value is moved onto a fresh random one at the next launch, with nothing else
  in those settings touched. A saved simulator bookmark with the old
  `?token=...` in it will need the new token from the launcher's banner.
- **The simulated launcher starts again.** `START WITH SIMULATED DROBO
  (testing).bat` said "The simulated agent did not start" on a PC with
  Microsoft's Python install manager. Given the agent's script, the `py`
  launcher follows its first line, `#!/usr/bin/env python3`, searches PATH for
  `python3`, and finds the install manager's Store alias first. Started hidden,
  as this launcher does, the alias cannot run and `py` exits with code 101. The
  launcher now asks `py` once where the real interpreter is and starts that
  directly. That also makes "stop the simulator when the app exits" stop the
  agent itself: it used to stop the `py` wrapper, which could leave the real
  agent holding port 7420.
- **The app connects to the simulator it was launched with.** The app finds
  its access token by looking for an agent config, and in a checkout the first
  one it finds belongs to the real agent, so the simulator refused every
  request. The launcher now names its config with `--agent-config`, and given
  that option the app reads that file and no other.
- **`START DROBO DASHBOARD.bat` connects the app to the agent it starts.** On
  a PC where the installed copy had also been used, the app took the
  installed agent's access token, and the agent this launcher starts refused
  every request. The launcher now names its agent's config with
  `--agent-config` too.
- **The agent no longer prints its access token at startup.** The request log
  was fixed on 2026-09-08, but the startup line `open http://.../?token=...`
  was missed and still printed the real token into the console that testers
  are asked to paste. It now prints the address alone. `--open` still opens the
  browser signed in, without printing the token.
- **An idle connection no longer leaves a traceback in the agent's console.**
  A connection that timed out before sending anything reached the request log
  with no path, which raised an error. It is now logged as the timeout it is.
- **The Alerts tab has a name screen readers can read.** It was announced as
  "System.Windows.Controls.TabItem Header: Content:".
- **Every button and drop-down is readable in every state.** No button or
  drop-down in the app had a template of its own, so Windows' stock one took
  over on hover, press and disable, painting light backgrounds under this
  app's light text. Drop-down lists opened white with near-white items. One
  set of app-wide templates now covers every window and dialog, with every
  colour pair measured at WCAG's 4.5 to 1 for normal text or better in every
  state, a readable disabled state, and a visible keyboard focus ring. The
  app's blue and its delete red are each a shade darker, because white on the
  old ones measured 4.4 and 3.7.
- **The fallback installer's uninstaller removes what the installer
  created.** The PowerShell installer used when WiX is unavailable became
  per-machine along with the MSI, but its uninstaller still looked in the
  per-user places. It left the all-users Start Menu and Desktop shortcuts
  and the Add/Remove Programs entry behind, and without administrator
  rights it could not delete the program folder. It now removes the same
  four things the installer creates, and asks Windows for administrator
  approval when it is started without it.
- **The fallback installer's uninstaller no longer half-removes a running
  copy.** With the app or its agent window still open, it removed the
  shortcuts and the Add/Remove Programs entry, left the program folder behind,
  and reported success, so there was nothing left to uninstall it from. It now
  says to close them first and removes nothing until they are closed.
- **The fallback installer's uninstaller leaves no empty program folder, and
  its last message can be read.** The helper that deletes the folder itself
  tried once, half a second after the script ended, and gave up silently if
  something still held it -- an exiting PowerShell, or a leftover agent window
  sitting in the folder. It now keeps trying for about twenty seconds. Started
  from the Start Menu shortcut or Settings > Apps, the window also closed the
  instant it finished, so nobody could read "Done" or the line before it
  saying the settings folder and its access token were kept; it now waits for
  Enter, exactly as its two "nothing was removed" messages already did.
- **"Check for Updates" works in an installed copy.** From the day the
  installer began bundling its own Python (2026-09-02) the Start Menu
  shortcut failed in every installed copy: it ran
  `python -m drobo_agent.updates` from inside the agent's folder, and the
  bundled Python never looks in the folder it is started from, so it stopped
  with "No module named 'drobo_agent'" -- and closed its window at once, so
  nothing was seen. 1.0.0, which used the Python already on the PC, did not
  have this fault. It now runs `agent\check_updates.py` by its path, which
  finds the agent's code itself. The window waits for a key before closing,
  whatever the answer, and a check that cannot run says why and exits 3
  rather than Python's 1, which is the check's own "an update is available".
  The installer's lifecycle test now runs the shortcut and requires its
  answer. (Proven against a copy of the bundled runtime, then in a real elevated
  install on 2026-10-08.)
- **`Check-ForUpdates.bat` also works inside a copy of the source.** That
  fault was the source copy's alone; the installed copy's is the entry
  above. Double-clicked where it sits in the source, `windows/installer/`,
  it looked for the agent in a folder that does not exist and failed without
  checking; it now uses the source's `agent/`
  folder, and the `agent/config.json` beside it: the settings path had been
  left pointing at an installed copy's file, so a run from the source read
  another install's settings, and created that install's folder and an unused
  access token when there was none.
- A write the device accepts but never acknowledges (it closes the connection
  instead of answering) is now decided by reading the device back, instead of
  being reported as a failure it was not.
- Duplicate user rows in a share's access list are refused instead of being
  half-changed.
- Spin-down "off": the device coerces a bare delay of 0, so disabling now
  clears the feature bit and zeroes the delay together.
- Share-name ambiguity and the accepted-but-unverified outcome are named
  explicitly instead of collapsing into success or failure.
- The dark scrollbar, the empty landing area, and double-click to open a
  share in the Windows app.
- A permission code that has never been observed on the wire was being
  described as "access allowed"; it is now labelled as the unknown it is.

### Privacy (the audit of 2026-09-08)

A privacy audit went looking for what this project could reveal about the
person who wrote it and the people who test it. Nothing found had reached the
separate public repository of the time, which was clean. All of it
would have shipped in the next release.

- **The Windows app no longer carries the build machine's identity.** The
  compiler records where it built, so the shipped executable embedded the full
  project path, naming a Windows account and a cloud-sync folder, and that
  string travelled to every tester inside the MSI. Fixed at the compiler
  (`PathMap`, and no PDB in a Release build). The installer build now searches
  the compiled binaries for a user-profile path and refuses to package one,
  which it could not do before: the check it already had skipped `.exe`,
  `.dll` and `.pdb`, the only files that carry this.
- **Two real share names are out of the test fixtures.** They were recorded
  from a live capture, and a scrub in August had already removed them once. They came back on 2026-08-26 in fixtures that ship with
  the code. Replaced with the same Alpha and Beta placeholders as before.
- **The access token stays out of the agent's console.** The token is accepted
  as a URL parameter on every route, and the access log printed the whole
  request line, so it appeared in the window testers are told to copy into a
  public issue when the agent stops. The log now redacts it. The token itself
  is unchanged and still works.
- **The testing guide says what a diagnostics report contains.** It said the
  report holds no passwords and no token, which was true and not the whole
  story: it also carries drive serial numbers, the device serial and, when the
  Drobo is unreachable, the PC's private addresses. Testers are asked to read
  it before pasting it into a public issue.
- **The two guards that missed all of this now work.** Name detection was
  entirely off, because the pattern list it reads is per-machine and gitignored
  and simply did not exist; both the scanner and the pre-commit hook treated
  that as success and printed "clean". They now say so loudly. The scanner also
  looks only at files git tracks, which cut 1,900 hits to nothing by dropping
  build output nobody can commit, and it no longer prints the name it finds.

### Hardening and tests (the audit; landed 2026-09-02)
- The agent's HTTP handler times out a stalled connection after 60 seconds
  instead of holding a thread for ever.
- The Windows app installs a last-resort exception handler: an error that
  escapes an event handler now shows a message and the app keeps running,
  instead of the Windows crash dialog.
- API-level tests for the brightness, spin-down and backup-plan routes, which
  had none: bad bodies are 400s, the token gate holds, simulated writes say
  so (`agent/tests/test_config_api.py`).
- A test pinning that a volume name with an XML-special character is refused
  rather than guessed at.
- The SDK's version said 0.1.0 while everything else said 1.0.0
  (`pyproject.toml` fixed 09-02; `drobo_nasd.__version__` fixed 09-04).
- `run_agent.py --open` and `--config` documented; the test-suite inventory
  in `agent/README.md` corrected (29 suites, not 21).

### Changed
- **The Windows app runs on .NET 10** (2026-10-08). It was built for .NET 8,
  whose support ends on 2026-11-10; .NET 10 is supported until November 2028.
  The installer still carries its own copy of the runtime, so there is nothing
  extra to install. Building the app from source now needs the .NET 10 SDK.
- **The installer now installs like an ordinary Windows program**, into
  `C:\Program Files\Drobo Dashboard REBORN` for everyone on the PC, instead
  of into one user's profile. Windows asks for administrator approval, which
  it did not before. Settings stay per Windows account in
  `%LOCALAPPDATA%\DroboDashboardReborn`, so two people sharing a PC keep
  separate configurations and access tokens.

  **Upgrading from 1.0.x needs the old copy uninstalled first.** Windows
  Installer cannot upgrade a per-user install with a per-machine package; the
  two live in different installation contexts and neither can see the other.
  Settings and tokens survive, having never been in the program folder.

  The PowerShell fallback installer, used only when WiX is unavailable, moved
  with it, so both paths install to the same place rather than disagreeing.
- **This software will not be code-signed** (decided 2026-09-05). It is not a
  for-profit project, and a certificate is a recurring cost that would also put
  a private individual's legal name inside every file distributed. The
  consequence is documented rather than hidden: Windows SmartScreen calls the
  publisher unknown on first run, and a machine with Smart App Control switched
  on will not run the Windows app until its owner switches that off -- which,
  since the April 2026 Windows update, no longer requires reinstalling Windows.
  The browser dashboard is unaffected either way, because the bundled Python
  carries the Python Software Foundation's own signature.
- The README's safety statement. 1.0.0 described the software as read-only
  apart from Identify; that stopped being true when the writes above landed,
  and the README now lists exactly what it will and will not change.
- The capture tooling stops a recording early on request and never leaves
  `pktmon` running; it finds the Drobo again when its address has moved.
- **The agent's test suites moved to `agent/tests/`**, beside the SDK's in
  `sdk/tests/`. `tools/`, `scripts/`, `windows/installer/` and
  `.github/workflows/` each have a README saying what is in them, and the
  agent, SDK and Windows READMEs now have an "In this folder" table.
- **The whole repository is public now** (decided 2026-10-08), documents
  included: the roadmap, the protocol reference and the research notes ship
  as they are, instead of a stripped copy with a roadmap derived from the
  working one. It starts from one fresh commit; the earlier history is kept
  privately, so commit hashes quoted in the documents will not resolve here.
  Personal and device detail was scrubbed from every file first.

## 1.0.0 -- 2026-08-10

First public release, published as a code-only copy in a separate repository
that has since been retired (see 1.1.0). The MVP bar -- find the Drobo, show
its real health and capacity, get you to your files -- met on real hardware.

### What it does
- Finds the Drobo by its permanent hardware serial (mDNS, hostname, last-known
  address, optional subnet sweep, or a typed address), and refuses anything
  else answering on that address.
- Reads live status from the device's push channel: identity, per-bay drive
  health, capacity, volumes, chassis temperature and uptime, throughput.
- Alerts, worst-first, with desktop notifications and optional ntfy and email
  channels -- all off by default.
- Lists network shares and connects as a named user, which is what Windows 11
  requires now that it refuses the Drobo's guest logon.
- Identify, the "blink the front lights" command: accepted by the device,
  though on the unit tested it produces no visible effect (established
  2026-08-07). And a list of installed DroboApps.
- Backs the Drobo up to an external drive.
- A background agent exposing all of this as a local JSON API, a browser
  dashboard, and a native Windows app with an MSI installer and a dormant
  auto-updater.
- A photo-upload API on the agent side (pairing by QR, hash-first dedupe,
  resumable chunked upload) ready for a mobile app that does not exist yet.

### Deliberately not in 1.0.0
- Any write to the device beyond Identify.
- Renaming the Drobo, creating or deleting users, firmware of any kind.

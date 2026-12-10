# Running the agent in the background

**Short answer: yes — and it should be a separate background process, not code
living inside the Dashboard window.**

That's not extra work; it's less. The agent and the Dashboard app want opposite
lifetimes: you want monitoring to run all the time, and you want the window to
be openable and closable without consequence. Keeping them separate gets both,
and it's why the agent talks HTTP instead of being a library.

```
   Drobo 5N
      |
      | (the old proprietary protocol -- one place, one implementation)
      |
   Drobo Agent  ---- runs at boot, no window, always watching
      |
      |  http://127.0.0.1:7420  (plain JSON)
      |
      +---- Dashboard window   -- open it, close it, doesn't matter
      +---- companion service  -- reads the Drobo's health, nothing else
      |
      +---- status listener (off by default, :7421) -- a companion on
                                another machine, three reads only
```

What you get by splitting them:

- **Alerts work when the window is closed.** A drive failing at 3am is exactly
  when nobody has the Dashboard open.
- **It answers when nobody is logged in.** A companion service can read the
  Drobo's health as soon as the PC is on, whether or not anyone has touched
  it.
- **Crashing the UI doesn't stop monitoring**, and restarting the UI is instant.
- **The Dashboard becomes easy to build** — it just draws JSON.
- **You can move the agent to a Raspberry Pi later** and change nothing else.
  Only the address the apps point at changes.

---

## Pick a start-up method

### Option A — Task Scheduler, at boot (recommended)

Runs whether or not anyone is logged in, which is the whole point.

Use `pythonw.exe` rather than `python.exe` so no console window appears. Find
its path with:

```bash
py -c "import sys,os;print(os.path.join(os.path.dirname(sys.executable),'pythonw.exe'))"
```

Then create the task (run this in an **Administrator** PowerShell, and
substitute the real paths):

```bash
schtasks /create /tn "Drobo Agent" /sc onstart /ru SYSTEM /rl HIGHEST /f /tr "\"C:\Path\To\pythonw.exe\" \"C:\Users\<you>\...\Drobo Dashboard REBORN\agent\run_agent.py\""
```

Start it now without rebooting:

```bash
schtasks /run /tn "Drobo Agent"
```

Check it's alive:

```bash
curl http://127.0.0.1:7420/api/ping
```

That answers once the agent is up, whether or not it has found the Drobo;
`/api/status` (with the token) says which, in `reachable`.

**It starts whether or not the Drobo can be found.** A PC that boots before
its Drobo, or before its own network is up, runs the agent anyway: the
dashboard answers, the critical "Cannot reach the Drobo" alert is raised, and
discovery runs again on every poll until the Drobo answers, with no restart.
Until 2026-09-26 the agent exited instead when automatic discovery found
nothing -- and since this task has no window and no restart, a PC that booted
first ran no monitoring at all.

**How it looks for the Drobo** (since 2026-12-02). Every poll that cannot
find it tries, in this order, the addresses it knows (any typed in the app
or saved in `config.json`, then any its network search found, then the last
one that worked), the `hostname` if one is set, and mDNS, asked on the
adapter the OS picks and on every private or self-assigned adapter (up to
8). When none of those finds it, the agent also searches this PC's own
networks, on its own thread so the dashboard is never held up: the
devices this PC already knows of, then the rest of its own network (a /24),
then other private networks of this PC's that have devices on them, and only
when you open the app's picker, the rest of a wider network. That search
runs at the first miss, then at most every ten minutes while the Drobo is
missing -- a minute after the last one if the Drobo was found and lost again,
unless a search right after a loss found it nowhere new, as with a link that
keeps dropping. It touches only private addresses (and self-assigned
169.254.x.x neighbours when this PC itself has a self-assigned address),
never more than 1024 in one run, and does to each exactly what a reading
does to the Drobo: it connects to port 5000 and reads what is sent, writing
nothing. It is on by
default; set `"discovery_sweep": false` in the `"drobo"` block on a laptop
that joins networks you do not own, where those connection attempts could
look like a port scan. A fixed `"host"` does not switch it off: when that
address stops answering, the agent looks for the Drobo the same way, this
search included, so it can follow a Drobo whose address changed;
`"discovery_sweep": false` keeps it to the addresses it knows, the hostname
and mDNS. Only `false` or `0`, or the words `"false"`, `"0"`, `"no"` or `"off"`
in any case, switch it off; a missing line, `null` or anything else
leaves it on. Nothing it finds is written to `config.json`, so a start with no
address saved there searches again (one search of up to about 20 seconds,
alongside the dashboard). An address saved there --
the one the app's Connect saves in `manual_discovery_ips`, or a `"host"` --
is what lets a start find the Drobo straight away with no search at all.
None of this has yet been seen working on a real network: every Drobo found
so far was found at an address it was given.

If it never finds the Drobo although both are on the same network with no
VPN, the Windows firewall may be blocking the search's replies to Python: in
Windows Security, open Firewall & network protection, then Allow an app
through firewall, press Change settings, and tick **Private**, never Public,
for the Python that runs the agent (`pythonw.exe` for this task, `python.exe`
in a terminal). That is about mDNS: the search of this PC's networks uses
ordinary outgoing connections, which the firewall allows. Typing the Drobo's
address in the app or the browser dashboard skips the search altogether.
Allowing Python on Private lets it in on every port it listens on, on that
profile, which is one more reason the status listener for companions checks
each client's address itself (see
[`companion-services.md`](companion-services.md#the-status-listener)).

What still stops it at start-up is a device that answers but is provably not
your Drobo (a different serial from the `expected_esa_id` in `config.json`),
or a `config.json` that is not valid JSON or not UTF-8 text. `pythonw` has no
window to show the reason in, so if `/api/ping` does not answer, run
`py agent/run_agent.py` once in a terminal and read it there.

Stop or remove it:

```bash
schtasks /end /tn "Drobo Agent"
```

```bash
schtasks /delete /tn "Drobo Agent" /f
```

> **One catch with `/ru SYSTEM`:** the SYSTEM account has no mapped drives, so
> `photos.target_dir` must be a **UNC path** (`\\drobo\Photos`), not a mapped
> letter (`Z:\Photos`). If the share needs a password, run the task as your own
> user account instead — replace `/ru SYSTEM` with `/ru <your-username>` and
> add `/rp *` to be prompted, plus `/it` if you'd rather it only run while
> you're logged in.

### Option B — Startup folder, at login (simplest)

Good enough while you're still developing, and much easier to see what's going
on. Press `Win+R`, type `shell:startup`, and drop in a shortcut to:

```
"C:\Path\To\pythonw.exe" "...\agent\run_agent.py"
```

Downside: nothing runs until someone logs in.

### Option C — a real Windows Service (later)

Cleanest for a shipped product: proper service lifecycle, recovery on crash,
`services.msc` integration. Needs a wrapper such as NSSM or `pywin32`, so it's
worth doing if it is ever wanted. The MSI exists (built 2026-07-25,
tester-ready 2026-09-02) and deliberately does **not** install a service: the
Start Menu entry runs `Launch-DroboDashboardReborn.bat`, which starts the
agent in its own minimised window and then the app. A service remains an
option, not a plan.

---

## While you're developing

Just run it in a terminal and watch the log:

```bash
py agent/run_agent.py
```

Ctrl-C stops it cleanly. Set up Option A once things are stable.

---

## How the Dashboard app will talk to it

Three things it needs, from the agent's `config.json` (the installed app looks
in `%LOCALAPPDATA%\DroboDashboardReborn\config.json` first, and walks up to
`agent/config.json` only for the dev-tree layout):

- the address — `http://127.0.0.1:7420`
- the token — sent as the `X-Agent-Token` header on every request
- that's it

Draw the main screen from `GET /api/status`, subscribe to `GET /api/events` for
live updates instead of polling, and read `GET /api/history` for graphs. If the
agent isn't running, the app says so in its state pills and stays usable; it
does not try to talk to the Drobo itself, and it starts no scheduled task —
the launcher starts the agent alongside the app, unless one already answers
on its port. **Only one component
ever speaks the Drobo protocol.**

Another program can read the Drobo's health too, with a status token of its
own that opens three read-only routes: see
[`companion-services.md`](companion-services.md). One on another machine
reads them from the **status listener**, a separate port (7421) that is off
until `config.json` switches it on, serves those three reads and nothing
else, and lets in only the addresses listed there; see
[The status listener](companion-services.md#the-status-listener). A
container under Docker Desktop on this PC may use either port; see
[Docker](companion-services.md#docker).
`agent.bind` stays `127.0.0.1` for a companion: it never needs the whole
agent on the network, and with the listener switched on the agent's console
warns whenever `agent.bind` is anything but a loopback address. The agent
refuses (403) a request a proxy or tunnel relayed, on both ports.

---

## Reaching it from the iPhone

No phone app uses this today; the iPhone app moved to a separate project on
2026-12-06 (see the roadmap). The agent's own pairing and photo-upload routes
are still there, working and tested, and these steps still reach them.

1. Change `agent.bind` to `0.0.0.0` in `config.json` and restart the agent.
2. Allow the port through Windows Firewall on the **private** profile only,
   in PowerShell run as administrator:

```powershell
netsh advfirewall firewall add rule name="Drobo Agent" dir=in action=allow protocol=TCP localport=7420 profile=private
```

3. Pair the phone. It scans the QR code from `/api/pair.svg`, which holds
   `http://<pc-lan-ip>:7420` and a one-time pairing code, and trades the code
   at `POST /api/pair/claim` for a token of its own. That token opens the
   photo-upload routes and nothing else; the agent's own token is never sent
   to the phone. (Until 2026-11-05 this step handed the phone the agent's own
   token.)

**Never forward this port on your router.** For access away from home, install
Tailscale on the PC running the agent and on the phone — then the phone reaches
the same LAN address from anywhere, with no ports open to the internet. That is
the replacement for Drobo's dead myDrobo relay, and it's faster than the
original was.

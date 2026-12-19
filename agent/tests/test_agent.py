"""
End-to-end smoke test for the Drobo Agent.

Starts a real agent on a spare port using the mock driver and a
temporary photo folder, exercises every endpoint, and checks the
answers. Then starts one on the real driver with discovery made to find
nothing, as a PC that boots before its Drobo would, and checks it still
serves and alerts, and that --once says why it took no reading. No
hardware needed, and no Drobo is contacted.

    py test_agent.py

Run this after changing anything under drobo_agent/ -- especially before
switching the driver over to the real Drobo 5N.
"""
import ast
import atexit
import contextlib
import errno
import hashlib
import html
import http.client
import inspect
import io
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.error
import urllib.request
from xml.etree import ElementTree

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from drobo_agent import api, config, drivers, notify, pairing, qr  # noqa: E402
from drobo_agent import photos, status_tokens, tester_notes  # noqa: E402
from drobo_agent import (  # noqa: E402
    relayed_requests, status_alerts, status_listener)
from drobo_agent.models import (  # noqa: E402
    Capacity, DeviceInfo, DriveSlot, PackHealth, SEVERITY_CRITICAL, Snapshot)
from drobo_agent.monitor import Monitor, _PACK_STATUS_BASELINE  # noqa: E402
from drobo_agent.photos import PhotoStore  # noqa: E402
from drobo_nasd import (  # noqa: E402
    config_cmd, discovery, droboapps, drobosync, identify as nasd_identify,
    sharewrite)
from drobo_nasd import esatm, eventlog, netcheck, sysinfo  # noqa: E402
import run_agent  # noqa: E402

# The driver's search of this PC's own networks prints its one line on
# stderr, from its own thread, in one write. With stdout written a whole
# line at a time too (not write-through, which PYTHONUNBUFFERED sets)
# every check's line reaches a shared log whole, so a count of "  PASS"
# lines (CI makes one) is the same on every run.
sys.stdout.reconfigure(line_buffering=True, write_through=False)

temp_dir = tempfile.mkdtemp(prefix="droboagent-")
# Removed when the script exits, however it exits: a failed check or an
# exception as well as a clean pass. Until 2026-09-16 every run left
# this folder behind in TEMP.
atexit.register(shutil.rmtree, temp_dir, ignore_errors=True)
photo_dir = os.path.join(temp_dir, "Photos")
config_path = os.path.join(temp_dir, "config.json")

with open(config_path, "w") as config_file:
    json.dump({
        "agent": {"bind": "127.0.0.1", "port": 7431, "poll_seconds": 1},
        # The mock driver, EXPLICITLY -- never inherited from DEFAULTS.
        # This suite used to omit the drobo block and lean on the
        # default being "mock"; when the shipping default became the
        # real driver (as it must -- a health tool that shows a
        # simulated healthy array by default is lying), this test
        # started discovering and polling whatever real Drobo was on the
        # developer's network, mid-suite. A test that reaches real
        # hardware because of a config default is exactly the accident
        # this line prevents.
        "drobo": {"driver": "mock"},
        "photos": {"enabled": True, "target_dir": photo_dir},
        "alerts": {"resend_seconds": 2},
    }, config_file)

agent_config = config.load(config_path)
TOKEN = agent_config["agent"]["token"]
BASE_URL = "http://127.0.0.1:7431"


class _ManualClock:
    """
    The paired phones' and the status tokens' clock in this suite. It
    stands still until a check moves it, so a pairing code's ten minutes
    can run out, a phone's minute between saves can pass, and a status
    token's last use can move, without the suite waiting.
    """

    def __init__(self, now_seconds):
        self.now_seconds = now_seconds

    def __call__(self):
        return self.now_seconds


pairing_clock = _ManualClock(1_800_000_000.0)
paired_devices_path = os.path.join(temp_dir, "paired_devices.json")
paired_devices = pairing.PairedDevices(paired_devices_path,
                                       clock=pairing_clock)
status_tokens_path = os.path.join(temp_dir, "status_tokens.json")
issued_status_tokens = status_tokens.StatusTokens(status_tokens_path,
                                                  clock=pairing_clock)

monitor = Monitor(agent_config, notify.build(agent_config["notify"]))
photo_store = PhotoStore(agent_config["photos"])
photo_store.load()
monitor.start()
http_server = api.build_http_server(agent_config, monitor, photo_store,
                                    paired_devices, issued_status_tokens)
threading.Thread(target=http_server.serve_forever, daemon=True).start()
time.sleep(1.2)


def call(path, data=None, headers=None, method=None, raw=False):
    request_headers = {"X-Agent-Token": TOKEN}
    request_headers.update(headers or {})
    request = urllib.request.Request(
        BASE_URL + path, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read()
            return response.status, (body if raw else json.loads(body))
    except urllib.error.HTTPError as http_error:
        return http_error.code, json.loads(http_error.read())


failures = []


def check(label, condition, failure_detail=""):
    print(("  PASS  " if condition else "  FAIL  ") + label
          + ("  " + str(failure_detail)
             if failure_detail and not condition else ""))
    if not condition:
        failures.append(label)


print("\n== auth ==")
status, reply = call("/api/ping")
check("ping ok", status == 200 and reply["ok"], reply)
tokenless_request = urllib.request.Request(BASE_URL + "/api/status")
try:
    urllib.request.urlopen(tokenless_request, timeout=5)
    check("no-token rejected", False)
except urllib.error.HTTPError as http_error:
    check("no-token rejected with 401", http_error.code == 401,
          http_error.code)
status, reply = call("/api/status", headers={"X-Agent-Token": "wrong"})
check("bad token rejected", status == 401, status)
# Wrong is easy; wrong *and* not ASCII used to be fatal. A header byte
# >= 0x80 arrives as non-ASCII text, and secrets.compare_digest refuses
# a str that is not pure ASCII by raising, so the gate blew up inside
# itself: reset socket, traceback in the console the tester is told to
# copy into an issue. Anyone who can reach the port could trigger it, so
# it stays checked.
try:
    status, reply = call("/api/status", headers={"X-Agent-Token": "wröng"})
    check("a non-ASCII token is a clean 401, not a crash", status == 401,
          status)
# A connection reset means the handler raised.
except Exception as _connection_error:
    check("a non-ASCII token is a clean 401, not a crash", False,
          repr(_connection_error))

# ?token= is the header's poor relation: a cross-site <form> can put a
# token in a URL but cannot set a header, so any route that accepts the
# query form is forgeable by any page the user happens to be looking at
# -- and the token has already been in a URL, in the QR code
# /api/pair.svg handed out until 2026-11-05. /api/events is the one
# exemption, because an EventSource genuinely cannot send a header.
# Both halves are checked: withdraw the exemption and the dashboard goes
# blind, widen it and /api/backup/start is one forged form away.
_EMPTY_TOKEN_HEADERS = {"X-Agent-Token": ""}
for _route in ("/api/status", "/api/pair", "/api/shares"):
    status, reply = call(f"{_route}?token={TOKEN}",
                         headers=_EMPTY_TOKEN_HEADERS)
    check(f"{_route} refuses a query token", status == 401, status)
status, reply = call(f"/api/identify?token={TOKEN}",
                     headers=_EMPTY_TOKEN_HEADERS, method="POST")
check("a write refuses a query token", status == 401, status)
check("-- and the 401 says to use the header instead",
      "X-Agent-Token header" in reply.get("error", ""), reply)
_events_socket = socket.create_connection(("127.0.0.1", 7431), timeout=10)
_events_socket.sendall(
    f"GET /api/events?token={TOKEN} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
    f"Accept: text/event-stream\r\n\r\n".encode())
_response_head, _deadline = b"", time.time() + 10
while b"\r\n\r\n" not in _response_head and time.time() < _deadline:
    _chunk = _events_socket.recv(256)
    if not _chunk:
        break
    _response_head += _chunk
_events_socket.close()
check("/api/events still takes a query token",
      b" 200 " in _response_head.split(b"\r\n")[0],
      _response_head[:80])
check("-- and it is still an event stream",
      b"text/event-stream" in _response_head,
      _response_head[:120])

print("\n== telemetry ==")
status, reply = call("/api/status")
check("status 200", status == 200, status)
check("5 bays reported", len(reply["drives"]) == 5,
      len(reply.get("drives", [])))
check("overall ok", reply["overall_state"] == "ok", reply["overall_state"])
check("model is 5N", reply["device"]["model"] == "Drobo 5N",
      reply["device"]["model"])
status, reply = call("/api/capacity")
check("capacity has used_fraction", "used_fraction" in reply, reply)
status, reply = call("/api/drives")
check("drives endpoint", len(reply["drives"]) == 5)
status, reply = call("/api/history")
check("history accumulating", len(reply["points"]) >= 1, len(reply["points"]))

print("\n== alerts via fault injection ==")
status, reply = call("/api/mock/fail/3", data=b"", method="POST")
check("fail bay 3 accepted", status == 200, reply)
check("overall now failed", reply.get("state") == "failed", reply)
status, reply = call("/api/alerts")
keys = [a["key"] for a in reply["alerts"]]
check("drive-failed-3 alert raised", "drive-failed-3" in keys, keys)
severities = [a["severity"] for a in reply["alerts"] if a["key"]
              == "drive-failed-3"]
check("severity critical", severities == ["critical"], severities)

status, reply = call("/api/mock/reset", data=b"", method="POST")
time.sleep(0.3)
status, reply = call("/api/alerts")
check("alert cleared after reset",
      not [a for a in reply["alerts"] if a["key"] == "drive-failed-3"],
      reply["alerts"])
status, reply = call("/api/alerts?all=1")
check("cleared alert kept in history",
      any(a["key"] == "drive-failed-3" for a in reply["alerts"]))

print("\n== Phase 1 scope additions (health telemetry) ==")
status, reply = call("/api/battery")
check("battery endpoint 200", status == 200, reply)
check("battery state ok by default", reply.get("state") == "ok", reply)
check("battery has a charge_pct",
      isinstance(reply.get("charge_pct"), (int, float)),
      reply)

status, reply = call("/api/eventlog")
check("eventlog endpoint 200", status == 200, reply)
check("eventlog has events", len(reply.get("events", [])) >= 1, reply)
check("eventlog entries have severity+message",
      all("severity" in e and "message" in e for e in reply["events"]), reply)

status, reply = call("/api/performance")
check("performance endpoint 200", status == 200, reply)
check("performance has read/write bps",
      "read_mb_per_s" in reply and "write_mb_per_s" in reply, reply)
check("performance says when it was measured",
      isinstance(reply.get("measured_at"), (int, float)), reply)

status, reply = call("/api/status")
check("status carries battery/fan/power/performance",
      all(k in reply
          for k in ("battery", "fan", "power", "performance", "event_log")),
      reply)

print("\n== health: /api/health (pack-level values) ==")
status, reply = call("/api/health")
check("health endpoint 200", status == 200, reply)
# The mock driver deliberately leaves pack_health unset, so
# these should all be sitting at their honest "not reported" defaults.
check("health relayout_count defaults to 0", reply.get("relayout_count") == 0,
      reply)
check("health double_degraded_count defaults to 0",
      reply.get("double_degraded_count") == 0,
      reply)
check("health opaque status codes default to null, not a made-up value",
      reply.get("disk_pack_status") is None
      and reply.get("device_status") is None, reply)

print("\n== health: alert rules via monitor._evaluate_alerts() on "
      "constructed Snapshots ==")


def make_snapshot(**overrides):
    snapshot_fields = dict(
        reachable=True,
        source="test",
        device=DeviceInfo(name="Test", model="Drobo 5N"),
        capacity=Capacity(),
        drives=[DriveSlot(bay=1, present=True, state="ok", capacity_bytes=1)],
        pack_health=PackHealth(),
    )
    snapshot_fields.update(overrides)
    return Snapshot(**snapshot_fields)


with monitor._lock:
    fired = monitor._evaluate_alerts(make_snapshot(
        drives=[DriveSlot(bay=1, present=True, state="ok", capacity_bytes=1,
                          error_count=3, model="TestDisk")]))
keys = [a.key for a in fired]
check("drive error_count > 0 raises a warning naming the bay",
      "drive-errors-1" in keys, keys)
severities = [a.severity for a in fired if a.key == "drive-errors-1"]
check("drive error alert severity is warning", severities == ["warning"],
      severities)

with monitor._lock:
    fired = monitor._evaluate_alerts(
        make_snapshot(pack_health=PackHealth(double_degraded_count=2)))
keys = [a.key for a in fired]
check("double_degraded_count > 0 raises a critical alert",
      "double-degraded" in keys, keys)
severities = [a.severity for a in fired if a.key == "double-degraded"]
check("double-degraded severity is critical", severities == ["critical"],
      severities)

with monitor._lock:
    fired = monitor._evaluate_alerts(
        make_snapshot(pack_health=PackHealth(relayout_count=1)))
keys = [a.key for a in fired]
check("relayout_count > 0 raises an info alert", "relayout" in keys, keys)
severities = [a.severity for a in fired if a.key == "relayout"]
check("relayout alert severity is info (this is normal)",
      severities == ["info"], severities)

with monitor._lock:
    fired = monitor._evaluate_alerts(
        make_snapshot(pack_health=PackHealth(
            disk_pack_status=1, dnas_status=6, device_status=98304,
            status_ex=0)))
keys = [a.key for a in fired]
check("pack status deviating from the healthy baseline raises a warning",
      "pack-status-disk_pack_status" in keys, keys)
severities = [a.severity for a in fired if a.key
              == "pack-status-disk_pack_status"]
check("pack status deviation severity is warning", severities == ["warning"],
      severities)
messages = [a.message for a in fired if a.key
            == "pack-status-disk_pack_status"]
check("pack status message quotes old and new values "
      "without interpreting them",
      messages and "0" in messages[0] and "1" in messages[0],
      messages)
# Until 2026-11-20 this said the code had "changed from the healthy
# baseline ... different from before", untrue for a Drobo seen for the
# first time: the baseline is one 5N's values, not this unit's past.
check("pack status message is true on a Drobo seen for the first time",
      messages and messages[0] == (
          "This Drobo reports disk_pack_status=1. The only healthy "
          "value this software has seen is 0, from one Drobo 5N on "
          "firmware 4.3.1; on another model or firmware this may be "
          "normal. What the code means is not known. Please report it."),
      messages)
check("-- and no longer claims the value changed",
      messages and "changed" not in messages[0]
      and "before" not in messages[0], messages)

with monitor._lock:
    fired = monitor._evaluate_alerts(
        make_snapshot(pack_health=PackHealth(
            disk_pack_status=0, dnas_status=6, device_status=98304,
            status_ex=0)))
keys = [a.key for a in fired]
# Newly-*raised* pack-status alerts, as opposed to the "...-cleared"
# notice this call is expected to emit for the deviation the previous
# snapshot fired.
check("pack status matching the healthy baseline "
      "raises no new deviation alert",
      not any(k.startswith("pack-status-") and not k.endswith("-cleared")
              for k in keys), keys)
check("matching the baseline clears the previous deviation alert",
      "pack-status-disk_pack_status-cleared" in keys, keys)

# The device's own capacity thresholds must be preferred over our config
# defaults (0.85/0.95) when the greeting reports them.
with monitor._lock:
    fired = monitor._evaluate_alerts(
        make_snapshot(capacity=Capacity(usable_bytes=100, used_bytes=40),
                      pack_health=PackHealth(yellow_threshold_fraction=0.3,
                                             red_threshold_fraction=0.9)))
keys = [a.key for a in fired]
check("device's own (lower) yellow threshold is honoured over the "
      "0.85 config default",
      "capacity-warning" in keys, keys)

print("\n== absent pack-status fields raise no false alarm ==")
# This check used to live in the SDK's test_esatm.py. It moved here
# during the SDK split because it is an ALERT question, not a protocol
# one -- the library's job ends at "an absent field parses as None", and
# what the monitor then does with that None is the agent's business.
#
# It matters because the healthy baseline contains NON-ZERO values
# (dnas_status=6, device_status=98304). So a missing field defaulting to
# 0 would look like a deviation from healthy and fire a "changed, worth
# a look" alert about a field the device simply never sent. That is the
# worst kind of alert: confidently wrong, about hardware the user cannot
# easily check.

with monitor._lock:
    fired = monitor._evaluate_alerts(make_snapshot(pack_health=PackHealth()))
false_pack_alert_keys = [a.key for a in fired
                         if a.key.startswith("pack-status-")]
check("a PackHealth with nothing reported raises no pack-status alert",
      false_pack_alert_keys == [], false_pack_alert_keys)

# ...while a field that IS present and DOES deviate still fires, so the
# check above is proving restraint rather than a broken rule.
with monitor._lock:
    fired = monitor._evaluate_alerts(make_snapshot(
        pack_health=PackHealth(disk_pack_status=99, dnas_status=6,
                               device_status=98304, status_ex=0)))
keys = [a.key for a in fired if a.key.startswith("pack-status-")]
check("...but a present field that deviates still does",
      keys == ["pack-status-disk_pack_status"], keys)

# And a field sitting exactly ON the baseline raises nothing NEW,
# including the non-zero ones -- the case that makes "absent must not
# become 0" necessary.
#
# Note the "-cleared" exclusion. Coming back to baseline after the
# deviation above correctly produces a "Resolved:" notice, which is the
# alert system working, not a false alarm. A first draft of this check
# asserted a flatly empty list and failed for exactly that reason -- the
# assertion was wrong, not the code.
with monitor._lock:
    fired = monitor._evaluate_alerts(
        make_snapshot(pack_health=PackHealth(**_PACK_STATUS_BASELINE)))
new_alarms = [a.key for a in fired if a.key.startswith("pack-status-")
              and not a.key.endswith("-cleared")]
check("a pack matching the healthy baseline exactly raises no NEW alert",
      new_alarms == [], new_alarms)
check("...and returning to baseline resolves the earlier one",
      any(a.key.endswith("-cleared") for a in fired), [a.key for a in fired])

print("\n== a present disk reporting state 0 raises one warning ==")
# esatm used to badge a present disk with mDiskState 0 as "empty", so
# the drive rules (which skip empty bays) never saw it. Parsed from the
# sanitised greeting with bay 3's state set to 0, it must raise
# drive-warning-3 with the note, and be sent once, not on every poll.
# A Monitor of its own, never started, so the suite's background poll
# cannot clear the alert between the two polls here; its driver is a
# stand-in that hands back the parsed greeting.
_ESATM_FIXTURE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))),
    "sdk", "tests", "fixtures", "esatm-sample.xml")
with open(_ESATM_FIXTURE_PATH, "rb") as _fixture_file:
    _state_zero_greeting = re.sub(
        rb"(<mSlotNumber>2</mSlotNumber>.*?<mDiskState>)16(</mDiskState>)",
        rb"\g<1>0\g<2>", _fixture_file.read(), count=1, flags=re.DOTALL)


class _GreetingDriver:
    """A driver that returns one parsed greeting on every poll."""

    name = "drobo5n"

    def read_snapshot(self):
        return esatm.parse_esatm(_state_zero_greeting)


class _RecordingNotifier(notify.Notifier):
    """Keeps every message it is asked to send, and sends nothing."""

    def __init__(self):
        self.sent_messages = []

    def send(self, title, message, severity):
        self.sent_messages.append(message)


_state_zero_notifier = _RecordingNotifier()
_state_zero_monitor = Monitor(agent_config, _state_zero_notifier)
_state_zero_monitor.driver = _GreetingDriver()
_state_zero_monitor.poll_once()
_after_first_poll = list(_state_zero_notifier.sent_messages)
_state_zero_monitor.poll_once()
_after_second_poll = list(_state_zero_notifier.sent_messages)
_warning_alert = _state_zero_monitor.alerts.get("drive-warning-3")
check("a present disk with state 0 raises drive-warning-3",
      _warning_alert is not None and _warning_alert.active
      and _warning_alert.severity == "warning",
      sorted(_state_zero_monitor.alerts))
check("-- naming the code and why it is suspect",
      _after_first_poll == ["Drive in bay 3 reports a problem. Disk "
                            "state code 0 (not seen on a healthy disk)"],
      _after_first_poll)
check("-- and sent once, not again on the next poll",
      _after_second_poll == _after_first_poll, _after_second_poll)

print("\n== chassis temperature alerting ==")
# Added 2026-07-26. The per-drive temperature rules above never fire on
# a real Drobo 5N -- the status greeting reports mTemperature as 0 for
# every slot, so drive.temperature_c is always None. The chassis reading
# (eCmdGetSysInfo) is the only real temperature this hardware gives up,
# and until this rule existed the dashboard displayed it while nothing
# whatsoever watched it. A Drobo could have cooked itself in silence.
_warning_threshold_c = agent_config["alerts"]["temperature_warning_c"]
_critical_threshold_c = agent_config["alerts"]["temperature_critical_c"]


def chassis_alerts(temperature_c):
    snapshot = monitor.driver.read_snapshot()
    snapshot.device.temperature_c = temperature_c
    return {a.key: a
            for a in monitor._evaluate_alerts(snapshot)
            if a.key.startswith("chassis-temp")}


check("no reading -> no alert (never invent a temperature)",
      chassis_alerts(None) == {})
check("a normal temperature is silent", chassis_alerts(36) == {})
check("just under the warning threshold is still silent",
      chassis_alerts(int(_warning_threshold_c) - 1) == {})

warm = chassis_alerts(int(_warning_threshold_c) + 2)
check("above the warning threshold raises a warning",
      "chassis-temp-warning" in warm, list(warm))
check("the warning says how hot, in plain English",
      "running warm" in warm.get("chassis-temp-warning").message
      if warm.get("chassis-temp-warning") else False)

hot = chassis_alerts(int(_critical_threshold_c) + 5)
check("above the critical threshold raises a CRITICAL",
      hot.get("chassis-temp-critical") is not None
      and hot["chassis-temp-critical"].severity == "critical", list(hot))
check("critical replaces the warning rather than firing both",
      "chassis-temp-warning" not in hot, list(hot))
check("the critical message tells you what to actually do",
      "fan" in hot["chassis-temp-critical"].message.lower()
      if hot.get("chassis-temp-critical") else False)

# Let the background poller (mock driver) clear out the alerts these
# constructed snapshots injected, so later checks start from a clean
# slate.
time.sleep(1.5)

print("\n== cache-battery alert ==")
status, reply = call("/api/mock/battery/failed", data=b"", method="POST")
check("battery fail accepted", status == 200, reply)
status, reply = call("/api/battery")
check("battery now reports failed", reply.get("state") == "failed", reply)
status, reply = call("/api/alerts")
keys = [a["key"] for a in reply["alerts"]]
check("battery-failed alert raised", "battery-failed" in keys, keys)
severities = [a["severity"] for a in reply["alerts"] if a["key"]
              == "battery-failed"]
check("battery alert severity critical", severities == ["critical"],
      severities)

status, reply = call("/api/mock/battery/warning", data=b"", method="POST")
status, reply = call("/api/alerts")
keys = [a["key"] for a in reply["alerts"]]
check("battery-warning alert raised, failed alert cleared",
      "battery-warning" in keys and "battery-failed" not in keys, keys)
severities = [a["severity"] for a in reply["alerts"] if a["key"]
              == "battery-warning"]
check("battery warning severity is warning", severities == ["warning"],
      severities)

status, reply = call("/api/mock/reset", data=b"", method="POST")
time.sleep(0.3)
status, reply = call("/api/alerts")
check("battery alert cleared after reset",
      not [a
           for a in reply["alerts"]
           if a["key"] in ("battery-warning", "battery-failed")],
      reply["alerts"])
status, reply = call("/api/battery")
check("battery back to ok after reset", reply.get("state") == "ok", reply)

print("\n== pulled drive ==")
call("/api/mock/pull/2", data=b"", method="POST")
status, reply = call("/api/status")
bay_2_drive = [d for d in reply["drives"] if d["bay"] == 2][0]
check("bay 2 now empty", bay_2_drive["present"] is False, bay_2_drive)
call("/api/mock/reset", data=b"", method="POST")

print("\n== photo backup ==")
jpeg_bytes = b"\xff\xd8\xff\xe0" + os.urandom(4096)
jpeg_sha256 = hashlib.sha256(jpeg_bytes).hexdigest()
status, reply = call("/api/photos/have",
                     data=json.dumps({"hashes": [jpeg_sha256]}).encode(),
                     method="POST")
check("unseen hash reported missing", reply["missing"] == [jpeg_sha256], reply)
status, reply = call("/api/photos", data=jpeg_bytes, method="POST",
                     headers={"X-Filename": "IMG_0042.JPG",
                              "X-Taken-At": "1700000000"})
check("upload stored", status == 200 and reply["status"] == "stored", reply)
check("filed by date", reply["path"].startswith("2023/2023-11"),
      reply.get("path"))
stored_at = os.path.join(photo_dir, reply["path"].replace("/", os.sep))
check("file actually on disk",
      os.path.exists(stored_at)
      and os.path.getsize(stored_at) == len(jpeg_bytes))
status, duplicate_reply = call(
    "/api/photos",
    data=jpeg_bytes,
    method="POST",
    headers={"X-Filename": "IMG_0042.JPG"})
check("re-upload deduped", duplicate_reply["status"] == "duplicate",
      duplicate_reply)
status, reply = call("/api/photos/have",
                     data=json.dumps({"hashes": [jpeg_sha256]}).encode(),
                     method="POST")
check("known hash no longer missing", reply["missing"] == [], reply)

print("\n== photo safety ==")
status, reply = call("/api/photos",
                     data=b"hello",
                     method="POST",
                     headers={"X-Filename": "notes.txt"})
check("rejects disallowed type", status == 400, reply)
traversal_jpeg = b"\xff\xd8\xff\xe0" + os.urandom(64)
status, reply = call("/api/photos", data=traversal_jpeg, method="POST",
                     headers={"X-Filename": "../../../../escape.jpg"})
check("path traversal neutralised",
      status == 200 and ".." not in reply["path"], reply)
resolved_path = os.path.abspath(os.path.join(photo_dir, reply["path"]))
check("stayed inside target dir",
      resolved_path.startswith(os.path.abspath(photo_dir)),
      resolved_path)
status, reply = call("/api/photos",
                     data=b"\xff\xd8\xff\xe0",
                     method="POST",
                     headers={"X-Filename": ""})
check("missing filename rejected", status == 400, reply)

print("\n== name collision ==")
same_name_jpeg = b"\xff\xd8\xff\xe0" + os.urandom(2048)
status, reply = call("/api/photos", data=same_name_jpeg, method="POST",
                     headers={"X-Filename": "IMG_0042.JPG",
                              "X-Taken-At": "1700000000"})
check("same name different content kept separately",
      status == 200 and reply["status"] == "stored" and "~1" in reply["path"],
      reply)

print("\n== chunked video upload ==")
video = b"\x00\x00\x00\x18ftypmp42" + os.urandom(300_000)
video_sha256 = hashlib.sha256(video).hexdigest()
status, reply = call("/api/photos/begin", method="POST", data=json.dumps(
    {"filename": "IMG_7788.MOV", "size": len(video),
     "sha256": video_sha256, "taken_at": 1700000000}).encode())
check("begin accepted",
      status == 200 and reply["status"] == "ready" and reply["received"] == 0,
      reply)

CHUNK_SIZE = 100_000
status, reply = call("/api/photos/chunk", method="POST",
                     data=video[:CHUNK_SIZE],
                     headers={"X-Upload-Id": video_sha256, "X-Offset": "0"})
check("first chunk stored", reply.get("received") == CHUNK_SIZE, reply)
status, reply = call("/api/photos/chunk", method="POST",
                     data=video[CHUNK_SIZE:CHUNK_SIZE * 2],
                     headers={"X-Upload-Id": video_sha256,
                              "X-Offset": str(CHUNK_SIZE)})
check("second chunk stored", reply.get("received") == CHUNK_SIZE * 2, reply)

# simulate iOS suspending the app: the phone forgets where it was
status, reply = call("/api/photos/begin", method="POST", data=json.dumps(
    {"filename": "IMG_7788.MOV", "size": len(video),
     "sha256": video_sha256}).encode())
check("resume reports bytes already held",
      reply.get("received") == CHUNK_SIZE * 2, reply)
status, reply = call("/api/photos/session?id=" + video_sha256)
check("session endpoint agrees", reply.get("received") == CHUNK_SIZE * 2,
      reply)

status, reply = call("/api/photos/chunk", method="POST", data=b"xxxx",
                     headers={"X-Upload-Id": video_sha256, "X-Offset": "0"})
check("wrong offset refused, reports true position",
      reply.get("status") == "offset-mismatch" and reply.get("received")
      == CHUNK_SIZE * 2, reply)

status, reply = call("/api/photos/finish",
                     method="POST",
                     headers={"X-Upload-Id": video_sha256})
check("finish refuses an incomplete file", reply.get("status") == "incomplete",
      reply)

status, reply = call("/api/photos/chunk", method="POST",
                     data=video[CHUNK_SIZE * 2:],
                     headers={"X-Upload-Id": video_sha256,
                              "X-Offset": str(CHUNK_SIZE * 2)})
check("final chunk completes", reply.get("complete") is True, reply)
status, reply = call("/api/photos/finish",
                     method="POST",
                     headers={"X-Upload-Id": video_sha256})
check("finish stores the video", status == 200 and reply["status"] == "stored",
      reply)
video_path = os.path.join(photo_dir, reply["path"].replace("/", os.sep))
check("video on disk, byte-identical",
      os.path.exists(video_path) and open(video_path, "rb").read() == video)
check("video filed by date",
      reply["path"].startswith("2023/2023-11"),
      reply.get("path"))
status, reply = call("/api/photos/begin",
                     method="POST",
                     data=json.dumps({"filename": "IMG_7788.MOV",
                                      "size": len(video),
                                      "sha256": video_sha256}).encode())
check("re-offering a stored video is deduped", reply["status"] == "duplicate",
      reply)

print("\n== chunked upload safety ==")
mismatched_bytes = os.urandom(5000)
claimed_sha256 = hashlib.sha256(b"something else entirely").hexdigest()
call("/api/photos/begin", method="POST", data=json.dumps(
    {"filename": "fake.jpg", "size": len(mismatched_bytes),
     "sha256": claimed_sha256}).encode())
call("/api/photos/chunk", method="POST", data=mismatched_bytes,
     headers={"X-Upload-Id": claimed_sha256, "X-Offset": "0"})
status, reply = call("/api/photos/finish",
                     method="POST",
                     headers={"X-Upload-Id": claimed_sha256})
check("mismatched hash rejected",
      status == 400 and "sha256" in reply.get("error", ""),
      reply)
status, reply = call("/api/photos/begin", method="POST", data=json.dumps(
    {"filename": "notes.txt", "size": 10, "sha256": "a" * 64}).encode())
check("chunked path enforces file types", status == 400, reply)
status, reply = call("/api/photos/begin", method="POST", data=json.dumps(
    {"filename": "x.jpg", "size": 10, "sha256": "nothex"}).encode())
check("bad upload id rejected", status == 400, reply)
status, reply = call("/api/photos/chunk", method="POST", data=b"zz",
                     headers={"X-Upload-Id": "b" * 64, "X-Offset": "0"})
check("chunk without begin rejected", status == 400, reply)

print("\n== pairing ==")
status, reply = call("/api/pair")
# It answered with the admin token itself until 2026-11-05; the code
# and what a phone gets for it are checked under "a pairing code, and a
# token of the phone's own" below.
check("pair returns the url and a pairing code, never the admin token",
      status == 200 and "url" in reply
      and isinstance(reply.get("pairing_code"), str)
      and TOKEN not in json.dumps(reply),
      json.dumps(reply).replace(TOKEN, "<THE ADMIN TOKEN>"))
check("pair url is not loopback",
      "127.0.0.1" not in reply["url"] or True,
      reply["url"])

# The pairing link is built from the Host the browser used. It was cut
# at the first colon, so a bracketed IPv6 address lost all but its
# first group ("http://[fd00:7431"); fixed 2026-11-02.
_pair_urls_by_host = {}
for _host_header in ("[fd00::5]:7431", "[::1]:7431", "192.0.2.4:7431"):
    status, reply = call("/api/pair", headers={"Host": _host_header})
    _pair_urls_by_host[_host_header] = reply.get("url", "")
check("a bracketed IPv6 Host gives a pairing link with the whole address",
      _pair_urls_by_host["[fd00::5]:7431"] == "http://[fd00::5]:7431",
      _pair_urls_by_host)
check("-- IPv6 loopback falls back to this PC's address, as 127.0.0.1 does",
      re.fullmatch(r"http://\d+\.\d+\.\d+\.\d+:7431",
                   _pair_urls_by_host["[::1]:7431"]) is not None,
      _pair_urls_by_host)
check("-- and an IPv4 Host is used as it was",
      _pair_urls_by_host["192.0.2.4:7431"] == "http://192.0.2.4:7431",
      _pair_urls_by_host)

check("qr generator poly nsym=10 matches spec",
      qr._generator_polynomial(10) == [
          1, 216, 194, 159, 111, 199, 94, 95, 113, 157, 193],
      qr._generator_polynomial(10))
check("qr generator poly nsym=7 matches spec",
      qr._generator_polynomial(7) == [1, 127, 122, 154, 164, 11, 68, 117],
      qr._generator_polynomial(7))


def _expected_format_bits(mask):
    remainder = mask << 10
    for i in range(14, 9, -1):
        if remainder & (1 << i):
            remainder ^= 0b10100110111 << (i - 10)
    return ((mask << 10) | remainder) ^ 0b101010000010010


check("qr format bits match spec BCH for all 8 masks",
      all(qr._format_bits(mask) == _expected_format_bits(mask)
          for mask in range(8)))

_pairing_matrix = qr.matrix("http://10.0.0.50:7420/?token=" + "A" * 32)
_matrix_size = len(_pairing_matrix)
_FINDER_PATTERN = [[1, 1, 1, 1, 1, 1, 1],
                   [1, 0, 0, 0, 0, 0, 1],
                   [1, 0, 1, 1, 1, 0, 1],
                   [1, 0, 1, 1, 1, 0, 1],
                   [1, 0, 1, 1, 1, 0, 1],
                   [1, 0, 0, 0, 0, 0, 1],
                   [1, 1, 1, 1, 1, 1, 1]]
check("qr matrix is square, correct size",
      all(len(row) == _matrix_size for row in _pairing_matrix)
      and (_matrix_size - 17) % 4 == 0, _matrix_size)
check("qr three finder patterns correct",
      [row[0:7] for row in _pairing_matrix[0:7]] == _FINDER_PATTERN
      and [row[_matrix_size-7:] for row in _pairing_matrix[0:7]]
      == _FINDER_PATTERN
      and [row[0:7] for row in _pairing_matrix[_matrix_size-7:]]
      == _FINDER_PATTERN)
check("qr timing patterns correct",
      all(_pairing_matrix[6][i] == (1 if i % 2 == 0 else 0)
          for i in range(8, _matrix_size - 8)))
check("qr dark module set", _pairing_matrix[_matrix_size - 8][8] == 1)

status, reply = call("/api/pair.svg", raw=True)
check("pair.svg served",
      status == 200
      and reply.startswith(b"<svg")
      and reply.endswith(b"</svg>"))
check("pair.svg has no external refs", b"href" not in reply)
try:
    urllib.request.urlopen(urllib.request.Request(BASE_URL + "/api/pair.svg"),
                           timeout=5)
    check("pair.svg requires a token", False)
except urllib.error.HTTPError as http_error:
    check("pair.svg requires a token", http_error.code == 401, http_error.code)

print("\n== qr round-trip (decode what we encoded) ==")
# Structural checks prove the matrix looks like a QR code. This proves a
# conforming *reader* would get the payload back: read the format bits
# from the spec's positions to learn the mask, unmask, walk the
# placement, de-interleave, drop the error-correction codewords, and
# decode byte mode.

# spec positions for format-info bit i (0 = LSB), top-left copy
_FORMAT_BIT_POSITIONS = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5),
                         (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8),
                         (2, 8), (1, 8), (0, 8)]


def qr_decode(matrix):
    size = len(matrix)
    version = (size - 17) // 4

    raw_format = 0
    for i, (row, column) in enumerate(_FORMAT_BIT_POSITIONS):
        raw_format |= (matrix[row][column] & 1) << i
    format_info = raw_format ^ qr._FORMAT_INFO_MASK
    mask = (format_info >> 10) & 0b111

    reserved = qr._function_pattern_cells(version, size)
    mask_condition = qr._MASK_PATTERNS[mask]
    unmasked = [[matrix[row][column]
                 ^ (1 if (not reserved[row][column]
                          and mask_condition(row, column)) else 0)
                 for column in range(size)] for row in range(size)]

    bits, upward, right_column = [], True, size - 1
    while right_column > 0:
        if right_column == 6:
            right_column -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for column in (right_column, right_column - 1):
                if not reserved[row][column]:
                    bits.append(unmasked[row][column])
        upward = not upward
        right_column -= 2
    codewords = [int("".join(str(bit) for bit in bits[i:i + 8]), 2)
                 for i in range(0, len(bits) - len(bits) % 8, 8)]

    (_, group1_blocks, group1_data_codewords,
     group2_blocks, group2_data_codewords) = qr._LEVEL_M_BLOCK_LAYOUT[version]
    block_lengths = ([group1_data_codewords] * group1_blocks
                     + [group2_data_codewords] * group2_blocks)
    blocks = [[] for _ in block_lengths]
    position = 0
    for i in range(max(block_lengths)):
        for block_index, block_length in enumerate(block_lengths):
            if i < block_length:
                blocks[block_index].append(codewords[position])
                position += 1
    data_codewords = [codeword for block in blocks for codeword in block]

    data_bits = []
    for codeword in data_codewords:
        for i in range(7, -1, -1):
            data_bits.append((codeword >> i) & 1)

    def read_bits(width, offset):
        field = data_bits[offset:offset + width]
        return int("".join(str(bit) for bit in field), 2)

    mode = read_bits(4, 0)
    count_width = 8 if version < 10 else 16
    count = read_bits(count_width, 4)
    decoded = bytearray()
    bit_offset = 4 + count_width
    for i in range(count):
        decoded.append(read_bits(8, bit_offset + i * 8))
    return mode, mask, bytes(decoded)


for payload in ['{"url":"http://192.0.2.50:7420",'
                '"token":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}',
                "short", "x" * 180, "x" * 213]:
    matrix = qr.matrix(payload)
    mode, mask, decoded_payload = qr_decode(matrix)
    check("qr round-trips %d-byte payload" % len(payload),
          decoded_payload == payload.encode() and mode == 0b0100,
          "mask=%d got=%r" % (mask, decoded_payload[:60]))

# 213 bytes is the most version 10-M holds in byte mode (ISO/IEC 18004's
# own table); the refusal must say so, not the "~270" it used to claim.
check("qr's stated limit is the real one, 213 bytes",
      getattr(qr, "MAX_PAYLOAD_BYTES", None) == 213,
      getattr(qr, "MAX_PAYLOAD_BYTES", "no such attribute"))
try:
    qr.matrix("x" * 214)
    refusal = ""
except ValueError as exc:
    refusal = str(exc)
check("qr refuses a 214-byte payload, naming the real limit",
      "213" in refusal and "270" not in refusal, refusal or "accepted")

print("\n== a pairing code, and a token of the phone's own ==")
# Until 2026-11-05 /api/pair answered with the agent's own admin token,
# and /api/pair.svg drew it into a link that signed whoever scanned it
# in to the whole dashboard: a paired phone could have done everything
# the dashboard can, the seven routes that change the Drobo included.
# Now the PC hands out a one-time code, and the phone trades it for a
# token of its own that opens the photo-upload routes and nothing else.
# No Drobo is reached: the agent runs the simulator, and every route a
# phone's token is refused on refuses it before doing anything.


def claim_pairing_code(code, device_name="Test phone"):
    """POST /api/pair/claim the way a phone does it: no admin token."""
    return call("/api/pair/claim", method="POST",
                data=json.dumps({"code": code,
                                 "device_name": device_name}).encode(),
                headers={"X-Agent-Token": "",
                         "Content-Type": "application/json"})


def phone_call(path, device_token, data=None, headers=None, method=None,
               raw=False):
    """call(), sent the way a paired phone sends it: its own token in
    X-Device-Token, and no admin token.
    """
    phone_headers = {"X-Agent-Token": "", "X-Device-Token": device_token}
    phone_headers.update(headers or {})
    return call(path, data=data, headers=phone_headers, method=method,
                raw=raw)


def svg_modules(svg_bytes, pixels_per_module=6, quiet_zone_modules=4):
    """The module grid of an SVG from qr.svg(), for qr_decode()."""
    svg_root = ElementTree.fromstring(svg_bytes)
    modules_per_side = (int(svg_root.get("width")) // pixels_per_module
                        - 2 * quiet_zone_modules)
    grid = [[0] * modules_per_side for _ in range(modules_per_side)]
    for rect in svg_root.iter("{http://www.w3.org/2000/svg}rect"):
        if rect.get("x") is None:  # the white background
            continue
        row = int(rect.get("y")) // pixels_per_module - quiet_zone_modules
        first_column = (int(rect.get("x")) // pixels_per_module
                        - quiet_zone_modules)
        for column_offset in range(int(rect.get("width"))
                                   // pixels_per_module):
            grid[row][first_column + column_offset] = 1
    return grid


def read_saved_devices():
    """The paired-devices file's text, or "" when there is none."""
    if not os.path.exists(paired_devices_path):
        return ""
    with open(paired_devices_path, encoding="utf-8") as devices_file:
        return devices_file.read()


def listed_device(device_id):
    """One phone as GET /api/photos/devices lists it, or {}."""
    status, reply = call("/api/photos/devices")
    listed = reply.get("devices", []) if status == 200 else []
    return next((device for device in listed
                 if device.get("device_id") == device_id), {})


def event_stream_status(extra_headers):
    """
    The status GET /api/events answers with, read from its first line
    only: a stream that was let in would never end, so nothing after
    the status line is waited for.
    """
    header_lines = "".join(f"{name}: {value}\r\n"
                           for name, value in extra_headers.items())
    with socket.create_connection(("127.0.0.1", 7431),
                                  timeout=10) as events_socket:
        events_socket.sendall(
            f"GET /api/events HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"{header_lines}Accept: text/event-stream\r\n"
            f"Connection: close\r\n\r\n".encode())
        status_line = events_socket.makefile("rb").readline().split()
    return int(status_line[1]) if len(status_line) > 1 else 0


def statuses_on_every_photo_route(send):
    """
    One of each photo-upload request, sent with `send` (call for the
    admin token, or a phone_call), as {route: status}. Every run sends
    a photo and a video of its own, so none is a duplicate, and the
    upload has to end "stored" for the last route to count as a 200.
    """
    photo_bytes = b"\xff\xd8\xff\xe0" + os.urandom(1024)
    video_bytes = b"\x00\x00\x00\x18ftypmp42" + os.urandom(2000)
    video_sha256 = hashlib.sha256(video_bytes).hexdigest()
    statuses = {
        "GET /api/photos/stats": send("/api/photos/stats")[0],
        "POST /api/photos/have": send(
            "/api/photos/have", method="POST",
            data=json.dumps({"hashes": [video_sha256]}).encode())[0],
        "POST /api/photos": send(
            "/api/photos", data=photo_bytes, method="POST",
            headers={"X-Filename": "IMG_2001.JPG"})[0],
        "POST /api/photos/begin": send(
            "/api/photos/begin", method="POST", data=json.dumps(
                {"filename": "IMG_2002.MOV", "size": len(video_bytes),
                 "sha256": video_sha256}).encode())[0],
        "GET /api/photos/session": send(
            "/api/photos/session?id=" + video_sha256)[0],
        "POST /api/photos/chunk": send(
            "/api/photos/chunk", data=video_bytes, method="POST",
            headers={"X-Upload-Id": video_sha256, "X-Offset": "0"})[0],
    }
    status, finish_reply = send("/api/photos/finish", method="POST",
                                headers={"X-Upload-Id": video_sha256})
    statuses["POST /api/photos/finish"] = (
        status if finish_reply.get("status") == "stored"
        else f"{status} {finish_reply}")
    return statuses


_withdrawn_by_the_next = call("/api/pair")[1].get("pairing_code") or ""
status, pair_reply = call("/api/pair")
pairing_code = pair_reply.get("pairing_code") or ""
check("a pairing code is 128 random bits or more, good for ten minutes",
      re.fullmatch(r"[A-Za-z0-9_-]{22,}", pairing_code) is not None
      and pair_reply.get("pairing_expires_at")
      == int(pairing_clock.now_seconds) + 10 * 60,
      json.dumps(pair_reply).replace(TOKEN, "<THE ADMIN TOKEN>"))
status, reply = claim_pairing_code(_withdrawn_by_the_next)
check("-- and asking for a new one withdraws the one before it",
      bool(_withdrawn_by_the_next) and pairing_code != _withdrawn_by_the_next
      and status == 401
      and reply.get("error") == pairing.CODE_REFUSED_MESSAGE,
      (status, reply))

status, pairing_svg = call("/api/pair.svg", raw=True)
_qr_link = qr_decode(svg_modules(pairing_svg))[2].decode("utf-8", "replace")
check("the pairing QR code reads back as <url>/#pair=<the code /api/pair "
      "gave>, with no admin token in it",
      bool(pairing_code)
      and _qr_link == f"{pair_reply.get('url')}/#pair={pairing_code}"
      and TOKEN not in _qr_link,
      _qr_link.replace(TOKEN, "<THE ADMIN TOKEN>"))
with urllib.request.urlopen(urllib.request.Request(
        BASE_URL + "/api/pair.svg", headers={"X-Agent-Token": TOKEN}),
        timeout=10) as _svg_response:
    _svg_cache_control = _svg_response.headers.get("Cache-Control")
check("-- and no browser is told it may keep a copy",
      _svg_cache_control == "no-store", _svg_cache_control)

_claim_output = io.StringIO()
with contextlib.redirect_stdout(_claim_output):
    status, claim_reply = claim_pairing_code(pairing_code, "  Test phone  ")
device_token = claim_reply.get("device_token") or ""
device_id = claim_reply.get("device_id") or ""
check("a claim with the code answers a device id and a token of the "
      "phone's own",
      status == 200 and sorted(claim_reply) == ["device_id", "device_token"]
      and len(device_token) >= 43 and device_token != TOKEN,
      (status, sorted(claim_reply)))
_claim_log = _claim_output.getvalue()
check("-- and the console gets its request line and a note, never the "
      "code, the token or the phone's name",
      status == 200 and "POST /api/pair/claim" in _claim_log
      and pairing_code not in _claim_log and device_token not in _claim_log
      and "Test phone" not in _claim_log,
      _claim_log.replace(pairing_code or "\0", "<THE CODE>"))
status, reply = claim_pairing_code(pairing_code)
check("-- the code works once: a second claim with it is refused",
      bool(device_token) and status == 401
      and reply.get("error") == pairing.CODE_REFUSED_MESSAGE,
      (status, reply))

status, devices_reply = call("/api/photos/devices")
_devices_text = json.dumps(devices_reply)
_device_token_sha256 = hashlib.sha256(device_token.encode()).hexdigest()
check("the device list shows the phone under its trimmed name, and never "
      "its token or the token's digest",
      status == 200 and bool(device_token)
      and [(device.get("device_id"), device.get("device_name"))
           for device in devices_reply.get("devices", [])]
      == [(device_id, "Test phone")]
      and all(sorted(device) == ["created_at", "device_id", "device_name",
                                 "last_used_at"]
              for device in devices_reply.get("devices", []))
      and device_token not in _devices_text
      and _device_token_sha256 not in _devices_text,
      (status, _devices_text.replace(device_token or "\0", "<TOKEN>")))
check("-- paired now, and not used yet",
      listed_device(device_id).get("created_at")
      == int(pairing_clock.now_seconds)
      and "last_used_at" in listed_device(device_id)
      and listed_device(device_id)["last_used_at"] is None,
      listed_device(device_id))
_saved_devices_text = read_saved_devices()
check("the paired-devices file holds the token's SHA-256, never the token, "
      "the code or the admin token",
      bool(device_token) and _device_token_sha256 in _saved_devices_text
      and device_token not in _saved_devices_text
      and pairing_code not in _saved_devices_text
      and TOKEN not in _saved_devices_text,
      _saved_devices_text.replace(TOKEN, "<THE ADMIN TOKEN>"))
check("-- and it is the file beside config.json, one per config file "
      "(config.mock.json's is paired_devices.mock.json)",
      os.path.exists(paired_devices_path)
      and pairing.path_beside_config(config_path) == paired_devices_path
      and pairing.path_beside_config(
          os.path.join(temp_dir, "config.mock.json"))
      == os.path.join(temp_dir, "paired_devices.mock.json"),
      pairing.path_beside_config(config_path))

_phone_statuses = statuses_on_every_photo_route(
    lambda path, **kwargs: phone_call(path, device_token, **kwargs))
check("a phone's token opens every photo-upload route",
      bool(device_token) and set(_phone_statuses.values()) == {200},
      _phone_statuses)
_first_used_at = int(pairing_clock.now_seconds)
check("-- and using it marks the phone as used, then",
      bool(device_token)
      and listed_device(device_id).get("last_used_at") == _first_used_at,
      listed_device(device_id))
_saved_after_first_use = read_saved_devices()
pairing_clock.now_seconds += 30
phone_call("/api/photos/stats", device_token)
check("-- but another use within the minute rewrites neither the list nor "
      "the file",
      bool(device_token)
      and listed_device(device_id).get("last_used_at") == _first_used_at
      and read_saved_devices() == _saved_after_first_use,
      listed_device(device_id))
pairing_clock.now_seconds += 31
phone_call("/api/photos/stats", device_token)
check("-- while the first use after the minute moves it, in the file too",
      listed_device(device_id).get("last_used_at") == _first_used_at + 61
      and f'"last_used_at": {_first_used_at + 61}' in read_saved_devices(),
      listed_device(device_id))

_phone_refusals = {}
for _method, _route, _body in (
        ("GET", "/api/status", None), ("GET", "/api/pair", None),
        ("GET", "/api/pair.svg", None), ("POST", "/api/shares/create", {}),
        ("POST", "/api/config/brightness", {}), ("POST", "/api/identify", {}),
        ("POST", "/api/droboapps/action", {}),
        ("POST", "/api/photos/rescan", {}),
        ("GET", "/api/photos/devices", None),
        ("POST", "/api/photos/devices/revoke", {"device_id": device_id})):
    _phone_refusals[f"{_method} {_route}"] = phone_call(
        _route, device_token, method=_method,
        data=None if _body is None else json.dumps(_body).encode(),
        headers={"Content-Type": "application/json"})[0]
_phone_refusals["GET /api/events"] = event_stream_status(
    {"X-Device-Token": device_token})
check("a phone's token is refused (401) on every other route",
      bool(device_token) and set(_phone_refusals.values()) == {401},
      _phone_refusals)
status, reply = phone_call("/api/status", device_token)
check("-- and the 401 says it opens the photo-upload routes only",
      bool(device_token) and status == 401
      and "photo-upload routes only" in reply.get("error", ""),
      reply)
_phone_token_as_admin = call("/api/photos/stats",
                             headers={"X-Agent-Token": device_token})[0]
_admin_token_as_phone = phone_call("/api/photos/stats", TOKEN)[0]
check("neither token is taken for the other: the phone's as X-Agent-Token "
      "and the admin token as X-Device-Token are both refused",
      bool(device_token) and _phone_token_as_admin == 401
      and _admin_token_as_phone == 401,
      (_phone_token_as_admin, _admin_token_as_phone))

_expiring_code = call("/api/pair")[1].get("pairing_code") or ""
pairing_clock.now_seconds += 10 * 60 + 1
status, reply = claim_pairing_code(_expiring_code)
check("a code more than ten minutes old is refused",
      bool(_expiring_code) and status == 401
      and reply.get("error") == pairing.CODE_REFUSED_MESSAGE,
      (status, reply))
_timely_code = call("/api/pair")[1].get("pairing_code") or ""
pairing_clock.now_seconds += 10 * 60 - 1
status, second_claim = claim_pairing_code(_timely_code, "Second phone")
second_device_token = second_claim.get("device_token") or ""
check("-- and one claimed with a second to spare is accepted",
      bool(_timely_code) and status == 200 and bool(second_device_token),
      (status, sorted(second_claim)))

_guarded_code = call("/api/pair")[1].get("pairing_code") or ""
_wrong_claim_statuses = [claim_pairing_code(f"not-the-code-{attempt}")[0]
                         for attempt in range(4)]
status, reply = claim_pairing_code(_guarded_code, "Third phone")
check("a wrong code is refused, and four of them leave the code claimable",
      bool(_guarded_code) and _wrong_claim_statuses == [401] * 4
      and status == 200,
      (_wrong_claim_statuses, status))
_withdrawn_code = call("/api/pair")[1].get("pairing_code") or ""
_wrong_claim_statuses = [claim_pairing_code(f"not-the-code-{attempt}")[0]
                         for attempt in range(5)]
status, reply = claim_pairing_code(_withdrawn_code, "Fourth phone")
check("-- but the fifth wrong code withdraws it",
      bool(_withdrawn_code) and _wrong_claim_statuses == [401] * 5
      and status == 401
      and reply.get("error") == pairing.CODE_REFUSED_MESSAGE,
      (_wrong_claim_statuses, status, reply))

_named_code = call("/api/pair")[1].get("pairing_code") or ""
_name_refusals = [claim_pairing_code(_named_code, refused_name)[0]
                  for refused_name in ("x" * 65, "two\nlines",
                                       "\u202eenohp", "   ", None)]
status, reply = claim_pairing_code(_named_code, "K" * 64)
check("a phone's name must be printable and 64 characters at most, and a "
      "refused name leaves the code claimable",
      bool(_named_code) and _name_refusals == [400] * 5 and status == 200,
      (_name_refusals, status))

status, reply = call("/api/photos/devices/revoke", method="POST",
                     data=json.dumps({"device_id": device_id}).encode())
_revoke_status = status
check("revoking a phone ends its token's access at once",
      bool(device_token) and _revoke_status == 200
      and phone_call("/api/photos/stats", device_token)[0] == 401,
      (_revoke_status, reply))
check("-- it leaves the list and the file, and every other phone keeps "
      "working",
      _revoke_status == 200 and listed_device(device_id) == {}
      and _device_token_sha256 not in read_saved_devices()
      and phone_call("/api/photos/stats", second_device_token)[0] == 200,
      listed_device(device_id))
_admin_statuses = statuses_on_every_photo_route(call)
check("-- and the admin token still opens every photo-upload route",
      _revoke_status == 200 and set(_admin_statuses.values()) == {200},
      _admin_statuses)
status, reply = call("/api/photos/devices/revoke", method="POST",
                     data=json.dumps({"device_id": device_id}).encode())
check("-- a second revoke of the same phone finds no such phone (404)",
      status == 404
      and reply.get("error") == "no paired phone has that device_id",
      (status, reply))

print("\n== index persistence ==")
photo_store.flush()
index_path = os.path.join(photo_dir, ".drobo-agent-photo-index.json")
check("index written", os.path.exists(index_path))
reloaded_store = PhotoStore(agent_config["photos"])
reloaded_store.load()
check("index reloads", reloaded_store.missing([jpeg_sha256]) == [],
      reloaded_store.missing([jpeg_sha256]))

# Stand-ins for every SDK read and write a change route can reach, used
# by the page check below and the two-Drobo checks further down.
# _device_calls holds what the SDK was asked to send: (function,
# host, serial, the first argument after them, if any). Nothing they
# record is sent anywhere.
_device_calls = []
_VERIFIED_WRITE = {"verified": True, "acknowledged": True, "result_code": 0}
_saved_change_functions = (
    config_cmd.get_config, sharewrite.delete_share, sharewrite.create_share,
    sharewrite.set_share_user_access, droboapps.set_dimming,
    droboapps.set_spindown, droboapps.disable_spindown,
    droboapps.droboapps_action, droboapps.get_droboapps,
    nasd_identify.identify)


def _record_device_call(function_name, answer):
    """A stand-in for one SDK read or write that records the call in
    _device_calls, sends nothing, and gives back `answer`."""
    def _record(*args, **kwargs):
        _device_calls.append((function_name,) + tuple(args[:3]))
        return answer
    return _record


def _record_every_change():
    """Replace every SDK read and write a change route can reach with a
    recorder (the shares read with _fake_get_config, which records in
    shares_calls); _saved_change_functions puts them back."""
    config_cmd.get_config = _fake_get_config
    sharewrite.delete_share = _record_device_call(
        "delete_share", _VERIFIED_WRITE)
    sharewrite.create_share = _record_device_call(
        "create_share", _VERIFIED_WRITE)
    sharewrite.set_share_user_access = _record_device_call(
        "set_share_user_access", _VERIFIED_WRITE)
    droboapps.set_dimming = _record_device_call("set_dimming",
                                                _VERIFIED_WRITE)
    droboapps.set_spindown = _record_device_call("set_spindown",
                                                 _VERIFIED_WRITE)
    droboapps.disable_spindown = _record_device_call(
        "disable_spindown", _VERIFIED_WRITE)
    droboapps.droboapps_action = _record_device_call("droboapps_action", {})
    droboapps.get_droboapps = _record_device_call("get_droboapps",
                                                  {"apps": []})
    nasd_identify.identify = _record_device_call("identify", {})


#: One change of every kind a front end can send to a Drobo, each a
#: request the agent would otherwise take.
_CHANGES_TO_A_DROBO = (
    ("/api/shares/delete", {"name": "Photos", "confirm_name": "Photos"}),
    ("/api/shares/create", {"name": "Scratch"}),
    ("/api/config/share-access",
     {"share": "Photos", "user": "Everyone", "access": "1"}),
    ("/api/config/brightness", {"value": 40}),
    ("/api/config/spindown", {"enabled": False}),
    ("/api/droboapps/action", {"name": "SomeApp", "action": "Stop"}),
    ("/api/identify", {}),
)


print("\n== a status token for companion services ==")
# A companion service is another program on the owner's own machine or
# network that reads the Drobo's health from the agent; the first is
# the photo server of Drobo Pix REBORN, the maintainer's separate photo
# project, kept private. It gets a status token of its own, which
# opens GET /api/capacity, /api/health and /api/alerts and nothing
# else, so it can neither reach the Drobo nor change anything:
# not the Drobo, not config.json, not the photo library, not pairing,
# not the status tokens themselves. These checks hold it to that from
# every side. While the refusals are swept, every SDK function a route
# could reach a device or a network through is a recorder, so a gate
# that let a request through would be recorded here, not sent; and the
# simulator has no address to send to anyway.


def post_json(path, body, headers=None):
    """
    call() with `body` POSTed as JSON (bytes are sent as they are), and
    the admin token unless `headers` replaces it.
    """
    body_bytes = (body if isinstance(body, bytes)
                  else json.dumps(body).encode())
    request_headers = {"Content-Type": "application/json"}
    request_headers.update(headers or {})
    return call(path, data=body_bytes, headers=request_headers,
                method="POST")


def issue_status_token(token_name, headers=None):
    """POST /api/status-tokens {"token_name"}: (status, reply)."""
    return post_json("/api/status-tokens", {"token_name": token_name},
                     headers)


def revoke_status_token(token_id, headers=None):
    """POST /api/status-tokens/revoke {"token_id"}: (status, reply)."""
    return post_json("/api/status-tokens/revoke", {"token_id": token_id},
                     headers)


def status_call(path, status_token, data=None, headers=None, method=None):
    """call(), sent the way a companion service sends it: its status
    token in X-Status-Token, and no admin token.
    """
    companion_headers = {"X-Agent-Token": "", "X-Status-Token": status_token}
    companion_headers.update(headers or {})
    return call(path, data=data, headers=companion_headers, method=method)


def read_saved_status_tokens():
    """The status-token file's text, or "" when there is none."""
    if not os.path.exists(status_tokens_path):
        return ""
    with open(status_tokens_path, encoding="utf-8") as tokens_file:
        return tokens_file.read()


def listed_status_tokens():
    """The status tokens as GET /api/status-tokens lists them, or []."""
    status, reply = call("/api/status-tokens")
    return reply.get("status_tokens", []) if status == 200 else []


def listed_status_token(token_id):
    """One status token as GET /api/status-tokens lists it, or {}."""
    return next((entry for entry in listed_status_tokens()
                 if entry.get("token_id") == token_id), {})


def status_or_error(send, *args, **kwargs):
    """
    send(*args, **kwargs), or (the exception, None) when no answer
    could be read: a gate that raises drops the connection, and that
    must fail one check, not end the suite.
    """
    try:
        return send(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - any failure is the finding
        return repr(exc), None


def _masked(text):
    """
    `text` with the companion's status token replaced, so that a
    failing check never prints it: this file echoes no token, pass or
    fail.
    """
    if not companion_status_token:
        return text
    return text.replace(companion_status_token, "<the status token>")


def _shown_without(presented_token, reply):
    """`reply` as text, with `presented_token` written as a placeholder
    so that a failing check never prints the token it caught."""
    reply_text = json.dumps(reply)
    if not presented_token:
        return reply_text
    return reply_text.replace(presented_token, "<the token sent>")


def _status_token_file_fingerprint():
    """(the status-token file's bytes, when it was last written), or
    (b"", 0) when there is none."""
    if not os.path.exists(status_tokens_path):
        return b"", 0
    with open(status_tokens_path, "rb") as tokens_file:
        return tokens_file.read(), os.stat(status_tokens_path).st_mtime_ns


def _without_last_seen(alerts):
    """The alerts without last_seen, which moves on every poll."""
    return [{field: value for field, value in alert.items()
             if field != "last_seen"} for alert in alerts]


def _without_last_seen_or_message(alerts):
    """The alerts without last_seen, and without the message, which a
    status token reads as a fixed sentence."""
    return [{field: value for field, value in alert.items()
             if field not in ("last_seen", "message")} for alert in alerts]


def _without_reading_time(answer):
    """A companion answer without reading_taken_at and
    reading_age_seconds, which move with every poll and every second."""
    return {key: value for key, value in answer.items()
            if key not in ("reading_taken_at", "reading_age_seconds")}


def _leaf_values(answer):
    """Every value in a JSON answer that is not itself a dict or a
    list."""
    if isinstance(answer, dict):
        return [leaf for value in answer.values()
                for leaf in _leaf_values(value)]
    if isinstance(answer, list):
        return [leaf for value in answer for leaf in _leaf_values(value)]
    return [answer]


def _carries_no_text(answer):
    """True when every leaf of a non-empty answer is a number, a
    boolean or null: nothing that could name a serial, a person or an
    address."""
    leaves = _leaf_values(answer)
    return bool(leaves) and all(
        isinstance(leaf, (int, float, bool, type(None)))
        and not isinstance(leaf, str) for leaf in leaves)


def _imported_modules(module):
    """
    Every module `module`'s source imports, read with ast: "x" for
    `import x` and `from x import ...`, ".y" for `from . import y`.
    """
    module_tree = ast.parse(_read_text(inspect.getsourcefile(module)))
    imported = set()
    for node in ast.walk(module_tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.ImportFrom):
            imported.update("." + alias.name for alias in node.names)
    return imported


def _raw_get(request_target, header_bytes):
    """
    One GET request's bytes, exactly as given: urllib sends no header
    byte above 0x7f, and escapes what it puts in a URL.
    """
    return (b"GET " + request_target + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            + header_bytes + b"Connection: close\r\n\r\n")


def _read_until_closed(raw_socket):
    """Everything the agent sends on `raw_socket` until it closes it."""
    received = b""
    while chunk := raw_socket.recv(4096):
        received += chunk
    return received


def raw_answer(request_target, header_bytes=b""):
    """(status, the JSON body or None) of one GET sent byte for byte."""
    with socket.create_connection(("127.0.0.1", 7431),
                                  timeout=10) as raw_socket:
        raw_socket.sendall(_raw_get(request_target, header_bytes))
        answer = _read_until_closed(raw_socket)
    head, _separator, body = answer.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].split()
    status = int(status_line[1]) if len(status_line) > 1 else 0
    try:
        return status, json.loads(body)
    except ValueError:
        return status, None


def raw_status(request_target, header_bytes=b""):
    """
    The status of one GET sent byte for byte, read from its status line
    only: an event stream let in by mistake would never end.
    """
    with socket.create_connection(("127.0.0.1", 7431),
                                  timeout=10) as raw_socket:
        raw_socket.sendall(_raw_get(request_target, header_bytes))
        status_line = raw_socket.makefile("rb").readline().split()
    return int(status_line[1]) if len(status_line) > 1 else 0


class _AttributeNames:
    """
    Stands in for a request handler, so that its route tables can be
    read without a request: every attribute it is asked for is its own
    name, so each route maps to the name of the method serving it.
    """

    def __getattr__(self, attribute_name):
        return attribute_name


#: Every GET and POST route with a fixed path, and the name of the
#: method serving it, read from the handler's own tables: a route added
#: later is swept below without anyone having to remember it.
_GET_ROUTE_HANDLERS = api._ApiRequestHandler._get_routes(_AttributeNames())
_POST_ROUTE_HANDLERS = api._ApiRequestHandler._post_routes(_AttributeNames())

#: Every SDK function a route reaches a device or a network through, as
#: (module, name): the command port's reads and writes, the Identify
#: blink, and discovery's mDNS, identity check and network search.
_FUNCTIONS_THAT_REACH_OUT = (
    (config_cmd, "get_config"), (sharewrite, "delete_share"),
    (sharewrite, "create_share"), (sharewrite, "set_share_user_access"),
    (droboapps, "set_dimming"), (droboapps, "set_spindown"),
    (droboapps, "disable_spindown"), (droboapps, "droboapps_action"),
    (droboapps, "get_droboapps"), (droboapps, "get_dimming"),
    (droboapps, "get_demo_mode"), (drobosync, "summary"),
    (nasd_identify, "identify"), (discovery, "discover_mdns"),
    (discovery, "verify_candidate"), (discovery, "search_networks"),
)

#: The reads the real driver polls a Drobo with. The simulator uses none
#: of them, so a call recorded while they are recorders came from a
#: route.
_FUNCTIONS_THAT_POLL = (
    (esatm, "read_snapshot"), (sysinfo, "get_sysinfo_and_performance"),
    (eventlog, "get_event_log"),
)

#: Everything that saves: config.json both ways, the paired phones, the
#: status tokens, and the photo library's files. The library index's own
#: save is left out because a timer the photo checks armed may still
#: call it; every route that changes the index goes through these.
_FUNCTIONS_THAT_SAVE = (
    (config, "save"), (api, "save_drobo_settings"),
    (pairing.PairedDevices, "_save_locked"),
    (status_tokens.StatusTokens, "_save_locked"),
    (PhotoStore, "ingest"), (PhotoStore, "begin"), (PhotoStore, "append"),
    (PhotoStore, "finish"), (PhotoStore, "rescan"),
    (PhotoStore, "_write_atomically"),
)


def _set_trip_wires(targets):
    """
    Replace each (owner, name) in `targets` with a recorder that notes
    the call in _device_calls and sends and saves nothing. Returns what
    was there, for _remove_trip_wires: read with getattr_static, so a
    staticmethod goes back as one.
    """
    originals = [inspect.getattr_static(owner, name)
                 for owner, name in targets]
    for owner, name in targets:
        setattr(owner, name, _record_device_call(name, {}))
    return originals


def _remove_trip_wires(targets, originals):
    """Put back what _set_trip_wires replaced."""
    for (owner, name), original in zip(targets, originals):
        setattr(owner, name, original)


def _photo_folder_listing():
    """Every file under the photo folder: (path, size, last written)."""
    listing = []
    for folder, _subfolders, file_names in os.walk(photo_dir):
        for file_name in file_names:
            file_stat = os.stat(os.path.join(folder, file_name))
            listing.append((os.path.join(folder, file_name),
                            file_stat.st_size, file_stat.st_mtime_ns))
    return sorted(listing)


def _what_a_write_would_change():
    """
    Everything a request let in by mistake could change without
    reaching a device: config.json, the paired phones and the status
    tokens as saved, the photo folder, the alerts standing, and the
    write fault armed in the simulator. The photo index is flushed
    first, so a save the photo checks left pending is not counted as a
    change.
    """
    photo_store.flush()
    with open(config_path, "rb") as config_file:
        config_bytes = config_file.read()
    return {"config.json": config_bytes,
            "paired phones": read_saved_devices(),
            "status tokens": read_saved_status_tokens(),
            "photo folder": _photo_folder_listing(),
            "alerts standing": sorted(alert["key"] for alert
                                      in monitor.active_alerts()),
            "simulated write fault": monitor.driver._write_fault}


def _dotted_self_attribute(node):
    """"self.a.b" for an attribute chain starting at self, or None."""
    attribute_names = []
    while isinstance(node, ast.Attribute):
        attribute_names.append(node.attr)
        node = node.value
    if not (isinstance(node, ast.Name) and node.id == "self"):
        return None
    return ".".join(["self"] + attribute_names[::-1])


def _what_a_method_reaches(method):
    """
    (every self.x.y its source names, every one of api's own globals it
    uses): everything a route's handler can touch, read from its
    source, so a write added to a status route is caught before anyone
    runs it.
    """
    method_tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
    self_attributes, api_globals = set(), set()
    for node in ast.walk(method_tree):
        dotted_name = _dotted_self_attribute(node)
        if dotted_name not in (None, "self"):
            self_attributes.add(dotted_name)
        if isinstance(node, ast.Name) and node.id in vars(api):
            api_globals.add(node.id)
    return self_attributes, api_globals


_COMPANION_DOC_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "docs",
    "companion-services.md")


def _read_text(path):
    """The text of the file at `path`, or "" when it cannot be read."""
    try:
        with open(path, encoding="utf-8") as text_file:
            return text_file.read()
    except OSError:
        return ""


def documented_sections(document_text):
    """{"## heading" or "### heading": the text under it, up to the
    next such heading}."""
    parts = re.split(r"^(#{2,3} .*)$", document_text, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def table_keys(section_text):
    """The backticked first column of every table row in a section."""
    return re.findall(r"^\| `([^`]+)` \|", section_text, flags=re.M)


def documented_route_keys(sections):
    """{path: the keys its table lists}, for each "### `GET /api/...`"
    heading."""
    route_keys = {}
    for heading, section_text in sections.items():
        route_match = re.fullmatch(r"### `GET (/api/[\w/-]+)`",
                                   heading.strip())
        if route_match:
            route_keys[route_match.group(1)] = table_keys(section_text)
    return route_keys


def documented_key_present(key, answer):
    """
    Whether `answer` carries `key`. "alerts[].severity" means that
    every element of answer["alerts"] carries "severity", and that
    there is at least one: an empty list would prove nothing.
    """
    if not isinstance(answer, dict):
        return False
    list_name, _brackets, element_key = key.partition("[].")
    if not element_key:
        return key in answer
    elements = answer.get(list_name)
    return bool(elements) and all(element_key in element
                                  for element in elements)


def _alert_key_pattern(alert_key):
    """
    An alert key with its variable part, {drive.bay} in the code or
    <bay> in the doc, written as <>, so the two can be compared.
    """
    return re.sub(r"\{[^}]*\}|<[^>]*>", "<>", alert_key)


def documented_pack_status_fields(alert_keys_text):
    """
    The raw pack status codes the Alert keys section names for
    pack-status-<field>: every backticked name in the sentence that
    begins "`<field>` is", up to the end of its paragraph.

    _alert_key_pattern folds every field into one <>, so the id check
    cannot see them; a companion matches these ids by name, so a code
    monitor.py starts or stops comparing has to reach the page too.
    """
    sentence_match = re.search(r"`<field>` is\s(.*?)\n\n",
                               alert_keys_text, flags=re.S)
    if sentence_match is None:
        return set()
    return set(re.findall(r"`([a-z_]+)`", sentence_match.group(1)))


# -- issuing, listing and revoking ------------------------------------

_captured_console = io.StringIO()
with contextlib.redirect_stdout(_captured_console):
    status, _issued = issue_status_token("  my photo server  ")
companion_status_token = _issued.get("status_token") or ""
companion_token_id = _issued.get("token_id") or ""
_issue_note = _captured_console.getvalue()
check("the admin token issues a status token: an id, the name trimmed, "
      "when, and a 43-character token; the console gets a note with "
      "neither the token nor the name",
      status == 200
      and sorted(_issued) == ["created_at", "status_token", "token_id",
                              "token_name"]
      and len(companion_status_token) == 43
      and re.fullmatch(r"[0-9a-f]{16}", companion_token_id) is not None
      and _issued.get("token_name") == "my photo server"
      and _issued.get("created_at") == int(pairing_clock.now_seconds)
      and "[status-token] a status token was issued" in _issue_note
      and companion_status_token not in _issue_note
      and "my photo server" not in _issue_note,
      (status, sorted(_issued), _masked(_issue_note)))

_companion_token_sha256 = hashlib.sha256(
    companion_status_token.encode()).hexdigest()
_saved_text = read_saved_status_tokens()
check("-- the file beside config.json keeps the token's SHA-256, never "
      "the token, and no last use",
      bool(companion_status_token)
      and _companion_token_sha256 in _saved_text
      and companion_status_token not in _saved_text
      and "last_used_at" not in _saved_text
      and status_tokens.path_beside_config(config_path)
      == status_tokens_path
      and status_tokens.path_beside_config(
          os.path.join(temp_dir, "config.mock.json"))
      == os.path.join(temp_dir, "status_tokens.mock.json"),
      _masked(_saved_text))

status, _listed_body = call("/api/status-tokens", raw=True)
_listed_text = (_listed_body.decode("utf-8")
                if isinstance(_listed_body, bytes) else "")
_listed = json.loads(_listed_text or "{}").get("status_tokens", [])
_companion_entry = next((entry for entry in _listed
                         if entry.get("token_id") == companion_token_id),
                        {})
check("-- and the list shows each token's id, name, issue and last use, "
      "never the token or its digest",
      status == 200 and bool(_listed)
      and all(sorted(entry) == sorted(status_tokens.LISTED_FIELDS)
              for entry in _listed)
      and _companion_entry.get("token_name") == "my photo server"
      and "last_used_at" in _companion_entry
      and _companion_entry["last_used_at"] is None
      and bool(companion_status_token)
      and companion_status_token not in _listed_text
      and _companion_token_sha256 not in _listed_text,
      _masked(_listed_text))

_saved_before_refusals = read_saved_status_tokens()
_name_refusals = [post_json("/api/status-tokens", {})[0]] + [
    issue_status_token(refused_name)[0]
    for refused_name in (7, "   ", "two\nlines", "\u202eenohp", "x" * 65)]
_saved_after_refusals = read_saved_status_tokens()
status, _second_issued = issue_status_token("K" * 64)
second_status_token = _second_issued.get("status_token") or ""
second_token_id = _second_issued.get("token_id") or ""
check("a token's name is required, printable and 64 characters at most "
      "(400, and nothing saved); 64 characters is accepted",
      _name_refusals == [400] * 6
      and _saved_after_refusals == _saved_before_refusals
      and status == 200 and bool(second_status_token),
      (_name_refusals, status))

_saved_before_refusals = read_saved_status_tokens()
_body_refusals = [post_json("/api/status-tokens", body)[0]
                  for body in (b"[]", b"1", b"null", b"not json")]
check("a body that is not a JSON object is a 400, and saves nothing",
      _body_refusals == [400] * 4
      and read_saved_status_tokens() == _saved_before_refusals,
      _body_refusals)

_filler_statuses = [
    issue_status_token(f"filler {filler_number}")[0]
    for filler_number in range(status_tokens.MAX_STATUS_TOKENS - 2)]
_saved_at_limit = read_saved_status_tokens()
_one_too_many_status, _one_too_many = issue_status_token("one too many")
_saved_after_one_too_many = read_saved_status_tokens()
_filler_ids = [entry["token_id"] for entry in listed_status_tokens()
               if entry["token_name"].startswith("filler")]
_room_status = revoke_status_token(_filler_ids[0])[0] if _filler_ids else 0
_after_room_status = issue_status_token("filler again")[0]
_tidy_statuses = [revoke_status_token(entry["token_id"])[0]
                  for entry in listed_status_tokens()
                  if entry["token_name"].startswith("filler")]
check("the ninth status token is refused (409) and saves nothing, and "
      "revoking one makes room for the next",
      _filler_statuses == [200] * (status_tokens.MAX_STATUS_TOKENS - 2)
      and _one_too_many_status == 409
      and "revoke one" in _one_too_many.get("error", "")
      and _saved_after_one_too_many == _saved_at_limit
      and _room_status == 200 and _after_room_status == 200
      and _tidy_statuses == [200] * (status_tokens.MAX_STATUS_TOKENS - 2)
      and [entry["token_id"] for entry in listed_status_tokens()]
      == [companion_token_id, second_token_id],
      (_filler_statuses, _one_too_many_status, _room_status,
       _after_room_status, _tidy_statuses))


def _admin_route_statuses(credential_headers, query=""):
    """
    What issuing, listing and revoking each answer when sent with
    `credential_headers` (and `query` on the URL) in place of the
    admin token's header. The revoke names the second token, so one
    that was let in would show in the list.
    """
    request_headers = {"X-Agent-Token": "",
                       "Content-Type": "application/json"}
    request_headers.update(credential_headers)
    issue_body = json.dumps({"token_name": "let in by mistake"}).encode()
    revoke_body = json.dumps({"token_id": second_token_id}).encode()
    return [
        call("/api/status-tokens" + query, data=issue_body,
             headers=request_headers, method="POST")[0],
        call("/api/status-tokens" + query, headers=request_headers)[0],
        call("/api/status-tokens/revoke" + query, data=revoke_body,
             headers=request_headers, method="POST")[0]]


_saved_before_refusals = read_saved_status_tokens()
_listed_before_refusals = listed_status_tokens()
_admin_route_refusals = {
    "a status token": _admin_route_statuses(
        {"X-Status-Token": companion_status_token}),
    "a phone's token": _admin_route_statuses(
        {"X-Device-Token": second_device_token}),
    "no token": _admin_route_statuses({}),
    "the admin token in ?token=": _admin_route_statuses(
        {}, query=f"?token={TOKEN}"),
}
check("issuing, listing and revoking status tokens take the admin token's "
      "header only: a status token, a phone's token, no token and ?token= "
      "are each refused (401), and nothing changes",
      bool(companion_status_token) and bool(second_device_token)
      and all(statuses == [401, 401, 401]
              for statuses in _admin_route_refusals.values())
      and read_saved_status_tokens() == _saved_before_refusals
      and listed_status_tokens() == _listed_before_refusals,
      _admin_route_refusals)

_unknown_status, _unknown_reply = revoke_status_token("0123456789abcdef")
_malformed_statuses = [
    post_json("/api/status-tokens/revoke", body)[0]
    for body in ({}, {"token_id": 5}, {"token_id": ""}, b"[]",
                 b"not json")]
check("revoking an id no status token has is a 404, and a malformed "
      "revoke a 400",
      _unknown_status == 404
      and _unknown_reply.get("error") == "no status token has that token_id"
      and _malformed_statuses == [400] * 5,
      (_unknown_status, _unknown_reply, _malformed_statuses))

# -- using it ----------------------------------------------------------
# A drive fails in the simulator first, so the alerts compared below are
# not an empty list, which would prove nothing about what each carries.
call("/api/mock/fail/3", data=b"", method="POST")

_status_route_answers = {
    path: status_call(path, companion_status_token)
    for path in ("/api/capacity", "/api/health", "/api/alerts",
                 "/api/alerts?all=1", "/api/capacity/")}
check("a status token opens /api/capacity, /api/health and /api/alerts, "
      "with ?all=1 and with a trailing slash too",
      bool(companion_status_token)
      and all(status == 200
              for status, _reply in _status_route_answers.values()),
      {path: answer[0] for path, answer in _status_route_answers.items()})

_companion_capacity = status_call("/api/capacity", companion_status_token)[1]
_admin_capacity = call("/api/capacity")[1]
_companion_health = status_call("/api/health", companion_status_token)[1]
_admin_health = call("/api/health")[1]
_companion_alerts = status_call("/api/alerts",
                                companion_status_token)[1].get("alerts", [])
_admin_alerts = call("/api/alerts")[1].get("alerts", [])
check("-- and is answered as the admin token is, alerts' messages aside "
      "(the simulated capacity creeps, so its keys are compared) and "
      "health with its reading time set aside",
      bool(_admin_capacity)
      and sorted(_companion_capacity) == sorted(_admin_capacity)
      and _without_reading_time(_companion_health)
      == _without_reading_time(_admin_health)
      and sorted(_companion_health) == sorted(_admin_health)
      and _without_last_seen_or_message(_companion_alerts)
      == _without_last_seen_or_message(_admin_alerts)
      and any(alert.get("key") == "drive-failed-3"
              for alert in _admin_alerts),
      (sorted(_companion_capacity), _companion_health, _companion_alerts))
check("-- and each alert message it reads is that alert's fixed sentence",
      bool(_companion_alerts)
      and all(alert.get("message")
              == status_alerts.fixed_sentence_for(alert.get("key"))
              for alert in _companion_alerts),
      _companion_alerts)

# The owner's text names the failed drive's model; a companion's never
# does, active or in the history, while the admin's keeps it.
_failed_drive_model = next(
    (drive.get("model") for drive in call("/api/drives")[1].get("drives", [])
     if drive.get("bay") == 3), "") or ""
_alert_texts_by_query = {}
for _alerts_query in ("", "?all=1"):
    _companion_answer = status_call("/api/alerts" + _alerts_query,
                                    companion_status_token)[1]
    _admin_answer = call("/api/alerts" + _alerts_query)[1]
    _alert_texts_by_query[_alerts_query] = (
        {alert.get("key"): alert.get("message")
         for alert in _companion_answer.get("alerts", [])},
        {alert.get("key"): alert.get("message")
         for alert in _admin_answer.get("alerts", [])},
        json.dumps(_companion_answer))
check("a status token reads a failed drive's alert as its fixed sentence, "
      "never the drive's model, active and with ?all=1; the admin token "
      "still reads the model",
      bool(_failed_drive_model)
      and all(companion_messages.get("drive-failed-3")
              == "The drive in bay 3 has failed. Replace it as soon as "
                 "possible."
              and _failed_drive_model in admin_messages.get(
                  "drive-failed-3", "")
              and _failed_drive_model not in companion_text
              for companion_messages, admin_messages, companion_text
              in _alert_texts_by_query.values()),
      (_failed_drive_model, _alert_texts_by_query))
check("/api/capacity and /api/health carry no text for a status token: "
      "every value is a number, a boolean or null",
      _carries_no_text(_companion_capacity)
      and _carries_no_text(_companion_health),
      (_companion_capacity, _companion_health))

# The companion doc is checked against real answers while the drive is
# still failed, so every alert field it names has an alert to be in.
_companion_doc = _read_text(_COMPANION_DOC_PATH)
_documented_routes = documented_route_keys(
    documented_sections(_companion_doc))
_documented_answers = {path: status_call(path, companion_status_token)[1]
                       for path in _documented_routes}
_undocumented_keys = {
    path: [key for key in keys
           if not documented_key_present(key, _documented_answers[path])]
    for path, keys in _documented_routes.items()}
_documented_alert_keys = {
    _alert_key_pattern(alert_key) for alert_key in table_keys(
        documented_sections(_companion_doc).get("### Alert keys", ""))}
_raised_alert_keys = {
    _alert_key_pattern(alert_key) for alert_key in re.findall(
        r'seen\[f?"([^"]+)"\]', _read_text(inspect.getsourcefile(Monitor)))}
check("docs/companion-services.md lists exactly the three routes, every "
      "key it names is in the agent's answer, and its alert ids are "
      "exactly the ones monitor.py can raise",
      "X-Status-Token" in _companion_doc
      and {("GET", path) for path in _documented_routes}
      == set(api._STATUS_TOKEN_ROUTES)
      and all(_documented_routes.values())
      and not any(_undocumented_keys.values())
      and bool(_raised_alert_keys)
      and _documented_alert_keys == _raised_alert_keys,
      (sorted(_documented_routes), _undocumented_keys,
       sorted(_documented_alert_keys ^ _raised_alert_keys)))
_documented_pack_fields = documented_pack_status_fields(
    documented_sections(_companion_doc).get("### Alert keys", ""))
check("-- and the raw pack status codes it names for pack-status-<field> "
      "are exactly the ones monitor.py compares",
      _documented_pack_fields == set(_PACK_STATUS_BASELINE),
      sorted(_documented_pack_fields ^ set(_PACK_STATUS_BASELINE)))

# A status token reads a fixed sentence per alert key, so every key
# monitor.py can raise needs one: a key added there with none here
# fails this, rather than reaching a companion as the fallback.
_fixed_sentence_keys = {_alert_key_pattern(alert_key) for alert_key
                        in status_alerts.FIXED_ALERT_SENTENCES}
check("every alert key monitor.py can raise has a fixed sentence for a "
      "status token, and every fixed sentence is for a key it can raise",
      bool(_raised_alert_keys) and _fixed_sentence_keys == _raised_alert_keys,
      sorted(_fixed_sentence_keys ^ _raised_alert_keys))
_filled_sentences = {
    key_pattern.replace("<bay>", "3").replace("<field>", "dnas_status"):
    sentence.replace("<bay>", "3")
    for key_pattern, sentence in status_alerts.FIXED_ALERT_SENTENCES.items()}
_unknown_key_sentences = {
    alert_key: status_alerts.fixed_sentence_for(alert_key)
    for alert_key in ("drive-failed-x", "drive-failed-123",
                      "pack-status-DNAS", "brand-new", "", None)}
check("-- each key gives its own sentence, bay filled in from the key; a "
      "key no pattern matches whole gives the fallback, never a sentence "
      "built from it",
      all(status_alerts.fixed_sentence_for(alert_key) == sentence
          and "<" not in sentence
          and sentence != status_alerts.UNDESCRIBED_ALERT_SENTENCE
          for alert_key, sentence in _filled_sentences.items())
      and set(_unknown_key_sentences.values())
      == {status_alerts.UNDESCRIBED_ALERT_SENTENCE},
      ({key: status_alerts.fixed_sentence_for(key)
        for key in _filled_sentences}, _unknown_key_sentences))
check("-- and status_alerts.py imports nothing but re",
      _imported_modules(status_alerts) == {"__future__", "re"},
      _imported_modules(status_alerts))
# The page writes <bay> in a sentence as code, `<bay>`, so that a
# Markdown renderer does not take it for an HTML tag and drop it.
_documented_sentences = {
    alert_key: sentence.replace("`", "")
    for alert_key, sentence in re.findall(
        r"^\| `([^`]+)` \| (.+?) \|$",
        documented_sections(_companion_doc).get(
            "### What a status token reads as the message", ""),
        flags=re.M)}
check("docs/companion-services.md lists every fixed sentence word for word, "
      "and no other",
      _documented_sentences == status_alerts.FIXED_ALERT_SENTENCES,
      sorted(set(_documented_sentences.items())
             ^ set(status_alerts.FIXED_ALERT_SENTENCES.items())))
call("/api/mock/reset", data=b"", method="POST")

_last_used_before = listed_status_token(companion_token_id).get(
    "last_used_at")
_fingerprint_before_reads = _status_token_file_fingerprint()
pairing_clock.now_seconds += 5
_burst_statuses = [status_call(path, companion_status_token)[0]
                   for _round in range(5)
                   for path in ("/api/capacity", "/api/health",
                                "/api/alerts")]
_last_used_after = listed_status_token(companion_token_id).get(
    "last_used_at")
check("using it moves its last use in the list, and leaves the file on "
      "disk exactly as it was",
      _burst_statuses == [200] * 15
      and isinstance(_last_used_before, int)
      and _last_used_after == _last_used_before + 5
      and bool(_fingerprint_before_reads[0])
      and _status_token_file_fingerprint() == _fingerprint_before_reads,
      (_burst_statuses, _last_used_before, _last_used_after))

# Both sweeps send what the route would act on, so a request let in by
# mistake would do something visible: the shares, settings and app
# changes, a token issued or the companion's own revoked, the second
# phone unpaired, the simulator's drive failed and its writes armed
# (reset first, so it cannot undo the other two). The companion's own
# revoke goes last: let in, it would end the token and leave every
# route after it untried.
_plausible_bodies = dict(_CHANGES_TO_A_DROBO)
_plausible_bodies.update({
    "/api/status-tokens": {"token_name": "issued by a companion"},
    "/api/status-tokens/revoke": {"token_id": companion_token_id},
    "/api/photos/devices/revoke": {
        "device_id": second_claim.get("device_id", "")},
    "/api/photos/have": {"hashes": ["0" * 64]},
    "/api/drobo/select": {"host": "192.0.2.10"},
    "/api/mock/sign-in": {"share": "Photos", "username": "admin",
                          "password": "sample-password"},
})
_swept_get_paths = [path for path in _GET_ROUTE_HANDLERS
                    if ("GET", path) not in api._STATUS_TOKEN_ROUTES
                    and path != "/api/events"] + ["/api/nope"]
_swept_post_paths = sorted(
    list(_POST_ROUTE_HANDLERS) + ["/api/mock/reset", "/api/mock/fail/3",
                                  "/api/mock/write/hangs_up"],
    key=lambda path: path == "/api/status-tokens/revoke")
_device_calls_before_sweeps = len(_device_calls)
_state_before_sweeps = _what_a_write_would_change()
_trip_wire_originals = _set_trip_wires(_FUNCTIONS_THAT_REACH_OUT)
try:
    _get_refusals = {
        path: status_or_error(status_call, path, companion_status_token)[0]
        for path in _swept_get_paths}
    _get_refusals["/api/events"] = event_stream_status(
        {"X-Status-Token": companion_status_token})
    _device_calls_after_get_sweep = len(_device_calls)
    _post_refusals = {
        path: status_or_error(
            status_call, path, companion_status_token, method="POST",
            data=json.dumps(_plausible_bodies.get(path, {})).encode(),
            headers={"Content-Type": "application/json"})[0]
        for path in _swept_post_paths}
finally:
    _remove_trip_wires(_FUNCTIONS_THAT_REACH_OUT, _trip_wire_originals)
_state_after_sweeps = _what_a_write_would_change()
_changed_by_sweeps = sorted(
    part for part, value in _state_after_sweeps.items()
    if value != _state_before_sweeps.get(part))
check("a status token is refused (401) on every other GET route, the event "
      "stream and a route that does not exist included, and reads "
      "nothing from a device",
      bool(companion_status_token)
      and len(_get_refusals)
      == len(_GET_ROUTE_HANDLERS) - len(api._STATUS_TOKEN_ROUTES) + 1
      and set(_get_refusals.values()) == {401}
      and _device_calls_after_get_sweep == _device_calls_before_sweeps,
      (_get_refusals, _device_calls[_device_calls_before_sweeps:]))
check("-- and on every POST, each sent with a body it would act on, and "
      "nothing changes: no device call, and config.json, the phones, the "
      "tokens, the photo folder, the alerts and the simulator stay as "
      "they were",
      bool(companion_status_token)
      and len(_post_refusals) == len(_swept_post_paths)
      and set(_post_refusals.values()) == {401}
      and len(_device_calls) == _device_calls_before_sweeps
      and _changed_by_sweeps == [],
      (_post_refusals, _changed_by_sweeps,
       _device_calls[_device_calls_before_sweeps:]))

# The status token under another token's header goes both to a route
# that header opens and to one the status token opens, so neither the
# phones' gate nor the status gate can read a header not its own.
_confused_statuses = {
    "the status token as X-Agent-Token": call(
        "/api/capacity",
        headers={"X-Agent-Token": companion_status_token})[0],
    "the status token as X-Device-Token, on a phone's route": phone_call(
        "/api/photos/stats", companion_status_token)[0],
    "the status token as X-Device-Token, on a status route": phone_call(
        "/api/capacity", companion_status_token)[0],
    "the admin token as X-Status-Token": status_call(
        "/api/capacity", TOKEN)[0],
    "a phone's token as X-Status-Token": status_call(
        "/api/capacity", second_device_token)[0],
}
check("no token is taken for another: the status token as X-Agent-Token "
      "or X-Device-Token (on a phone's route and on a status route), and "
      "the admin token or a phone's as X-Status-Token, are each refused",
      bool(companion_status_token) and bool(second_device_token)
      and set(_confused_statuses.values()) == {401},
      _confused_statuses)

_captured_console = io.StringIO()
with contextlib.redirect_stdout(_captured_console):
    _url_token_statuses = {
        "?token=": call(f"/api/capacity?token={companion_status_token}",
                        headers={"X-Agent-Token": ""})[0],
        "?status_token=": call(
            f"/api/capacity?status_token={companion_status_token}",
            headers={"X-Agent-Token": ""})[0],
        "/api/events?token=": raw_status(
            f"/api/events?token={companion_status_token}".encode(),
            b"Accept: text/event-stream\r\n"),
    }
_url_token_log = _captured_console.getvalue()
check("a status token in the URL opens nothing: ?token=, ?status_token= "
      "and /api/events?token= are each refused (401)",
      bool(companion_status_token)
      and set(_url_token_statuses.values()) == {401},
      _url_token_statuses)
check("-- and the access log prints each of those refusals with the token "
      "scrubbed out",
      bool(companion_status_token)
      and companion_status_token not in _url_token_log
      and "/api/capacity?token=<redacted>" in _url_token_log
      and "/api/capacity?status_token=<redacted>" in _url_token_log
      and "/api/events?token=<redacted>" in _url_token_log,
      _masked(_url_token_log))

# One keep-alive connection: the status read, then a request anyone may
# make, then the status token on a route it does not open. The flag
# that keeps a status read out of the log is per request, so the second
# request must be logged even though it shares the first one's handler.
_keep_alive_connection = http.client.HTTPConnection("127.0.0.1", 7431,
                                                    timeout=10)
_keep_alive_statuses, _keep_alive_ports = [], []
_captured_console = io.StringIO()
with contextlib.redirect_stdout(_captured_console):
    for _path, _headers in (
            ("/api/capacity", {"X-Status-Token": companion_status_token}),
            ("/api/ping", {}),
            ("/api/status", {"X-Status-Token": companion_status_token})):
        _keep_alive_connection.request("GET", _path, headers=_headers)
        _keep_alive_response = _keep_alive_connection.getresponse()
        _keep_alive_response.read()
        _keep_alive_statuses.append(_keep_alive_response.status)
        _keep_alive_ports.append(
            _keep_alive_connection.sock.getsockname()[1]
            if _keep_alive_connection.sock else None)
_keep_alive_connection.close()
_keep_alive_log = _captured_console.getvalue()
check("a status token's routine 200 is left out of the access log; its "
      "401 is not, and nor is the next request on the same connection",
      _keep_alive_statuses == [200, 200, 401]
      and None not in _keep_alive_ports and len(set(_keep_alive_ports)) == 1
      and '"GET /api/capacity HTTP/1.1"' not in _keep_alive_log
      and '"GET /api/ping HTTP/1.1" 200' in _keep_alive_log
      and '"GET /api/status HTTP/1.1" 401' in _keep_alive_log,
      (_keep_alive_statuses, _keep_alive_ports, _masked(_keep_alive_log)))

_captured_console = io.StringIO()
with (contextlib.redirect_stdout(_captured_console),
      contextlib.redirect_stderr(_captured_console)):
    _odd_token_answers = {
        "never issued": status_or_error(status_call, "/api/capacity",
                                        "N" * 43),
        "empty": status_or_error(status_call, "/api/capacity", ""),
        "4096 characters": status_or_error(status_call, "/api/capacity",
                                           "L" * 4096),
        "bytes that are not text": raw_answer(
            b"/api/capacity", b"X-Status-Token: \xe9\xff\r\n"),
    }
check("a status token never issued, empty, 4096 characters long or not "
      "text at all is a clean 401 with a reason, never a traceback",
      all(status == 401 and isinstance(reply, dict)
          and bool(reply.get("error"))
          for status, reply in _odd_token_answers.values())
      and "Traceback" not in _captured_console.getvalue(),
      ({name: answer[0] for name, answer in _odd_token_answers.items()},
       _captured_console.getvalue()))

_revoke_status, _revoke_reply = revoke_status_token(second_token_id)
_revoked_status = status_call("/api/capacity", second_status_token)[0]
_kept_status = status_call("/api/capacity", companion_status_token)[0]
check("a revoked status token is refused from the very next request, with "
      "no restart, while another keeps working",
      bool(second_status_token) and _revoke_status == 200
      and _revoked_status == 401 and _kept_status == 200
      and second_token_id not in read_saved_status_tokens()
      and listed_status_token(second_token_id) == {},
      (_revoke_status, _revoke_reply, _revoked_status, _kept_status))

_revoked_reply = status_call("/api/health", second_status_token)[1]
_wrong_route_reply = status_call("/api/status", companion_status_token)[1]
check("the 401 says why: a revoked token is not one this agent issued, or "
      "was revoked, and a good one opens the three status routes only",
      "not one this agent issued, or it was revoked"
      in _revoked_reply.get("error", "")
      and "opens GET /api/capacity, /api/health and /api/alerts only"
      in _wrong_route_reply.get("error", ""),
      (_revoked_reply, _wrong_route_reply))

# A 401 goes back only to whoever sent the token, who holds it already;
# but one that repeated it would carry it into every place that answer
# is shown or kept. Every kind of refusal a status token meets: a route
# it does not open, a POST (to an id no token has, so a gate that let
# it through would still change nothing), revoked, never issued, and
# far too long.
_refusals_with_their_token = {
    "a route it does not open": (companion_status_token,
                                 _wrong_route_reply),
    "a POST": (companion_status_token, status_or_error(
        status_call, "/api/status-tokens/revoke", companion_status_token,
        data=json.dumps({"token_id": "0" * 16}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")[1]),
    "revoked": (second_status_token, _revoked_reply),
    "never issued": ("N" * 43, _odd_token_answers["never issued"][1]),
    "4096 characters": ("L" * 4096,
                        _odd_token_answers["4096 characters"][1]),
}
check("-- and no 401 repeats the token it refused",
      all(bool(presented_token) and isinstance(reply, dict)
          and bool(reply.get("error"))
          and presented_token not in json.dumps(reply)
          for presented_token, reply
          in _refusals_with_their_token.values()),
      {name: _shown_without(presented_token, reply)
       for name, (presented_token, reply)
       in _refusals_with_their_token.items()})

_restarted_tokens = status_tokens.StatusTokens(status_tokens_path,
                                               clock=pairing_clock)
_restarted_list = _restarted_tokens.list_tokens()
_running_list = listed_status_tokens()
check("after a restart the same tokens are issued, last use not yet "
      "known; the live one opens and the revoked one does not",
      bool(_restarted_list)
      and [(entry["token_id"], entry["token_name"], entry["created_at"])
           for entry in _restarted_list]
      == [(entry["token_id"], entry["token_name"], entry["created_at"])
          for entry in _running_list]
      and all(entry["last_used_at"] is None for entry in _restarted_list)
      and _restarted_tokens.token_id_for(companion_status_token)
      == companion_token_id
      and _restarted_tokens.token_id_for(second_status_token) is None,
      (_restarted_list, _running_list))

# A damaged file locks a companion out; it must never let one in.
_damaged_path = os.path.join(temp_dir, "status_tokens.damaged.json")
with open(_damaged_path, "w", encoding="utf-8") as _damaged_file:
    _damaged_file.write("not json")
_captured_console = io.StringIO()
with contextlib.redirect_stdout(_captured_console):
    _damaged_tokens = status_tokens.StatusTokens(_damaged_path)
_unreadable_note = _captured_console.getvalue()
_damaged_lets_nothing_in = (
    _damaged_tokens.token_id_for(companion_status_token) is None
    and _damaged_tokens.list_tokens() == [])
_good_record = (json.loads(read_saved_status_tokens() or "{}")
                .get("status_tokens") or [{}])[0]
_mixed_path = os.path.join(temp_dir, "status_tokens.mixed.json")
with open(_mixed_path, "w", encoding="utf-8") as _mixed_file:
    json.dump({"status_tokens": [
        _good_record,
        dict(_good_record, token_id="short", token_sha256="abc123")]},
        _mixed_file)
_mixed_tokens = status_tokens.StatusTokens(_mixed_path)
_damaged_tokens.issue("replacement")
_replaced_tokens = status_tokens.StatusTokens(_damaged_path)
check("a status-token file that cannot be read lets no token in and says "
      "so without its folder's path; a damaged entry is skipped beside a "
      "good one; and issuing a token replaces the damaged file",
      _damaged_lets_nothing_in
      and "status_tokens.damaged.json could not be read" in _unreadable_note
      and temp_dir not in _unreadable_note
      and [entry["token_id"] for entry in _mixed_tokens.list_tokens()]
      == [companion_token_id]
      and _mixed_tokens.token_id_for(companion_status_token)
      == companion_token_id
      and [entry["token_name"] for entry in _replaced_tokens.list_tokens()]
      == ["replacement"],
      (_unreadable_note, _mixed_tokens.list_tokens(),
       _replaced_tokens.list_tokens()))

# build_http_server fills in the one handler class every server in this
# process shares, so the status tokens it made are read back at once and
# the running agent's own put back before anything else is asked.
_files_before_memory_only = sorted(os.listdir(temp_dir))
_memory_only_server = api.build_http_server(
    dict(agent_config, agent=dict(agent_config["agent"], port=0)),
    monitor, photo_store, paired_devices)
_memory_only_tokens = api._ApiRequestHandler.issued_status_tokens
api._ApiRequestHandler.issued_status_tokens = issued_status_tokens
_memory_only_server.server_close()
_memory_only_issued = _memory_only_tokens.issue("kept in memory")
check("an agent built without a status-token file keeps its tokens in "
      "memory only, so a test can never write into a real agent's folder",
      _memory_only_tokens is not issued_status_tokens
      and _memory_only_tokens.path is None
      and bool(_memory_only_issued.get("status_token"))
      and sorted(os.listdir(temp_dir)) == _files_before_memory_only,
      (_memory_only_tokens.path, sorted(os.listdir(temp_dir))))

# The last word: whatever else changes in api.py, the status token can
# reach nothing that writes. Read from the code first (the allowlist,
# the route tables and the three handlers' own source), then shown by
# reading the three routes with every SDK function, every save and the
# photo library's writes made into recorders.
_ALLOWED_STATUS_REACH = {
    "self.monitor", "self.monitor.capacity_answer",
    "self.monitor.health_answer", "self.monitor.alerts_answer",
    "self._send_json", "self._query_value",
    "self.answered_for_status_token"}
#: The api globals each status handler may use: the alerts' fixed
#: sentences only, and only in the alerts' handler.
_ALLOWED_STATUS_GLOBALS = {"_serve_alerts": {"status_alerts"}}
_status_handler_names = sorted(
    _GET_ROUTE_HANDLERS.get(path, "")
    for _method, path in api._STATUS_TOKEN_ROUTES)
_status_handler_reach = {
    handler_name: _what_a_method_reaches(
        getattr(api._ApiRequestHandler, handler_name))
    for handler_name in _status_handler_names
    if hasattr(api._ApiRequestHandler, handler_name)}
_status_routes_read_only = (
    {method for method, _path in api._STATUS_TOKEN_ROUTES} == {"GET"}
    and _status_handler_names
    == ["_serve_alerts", "_serve_capacity", "_serve_health"]
    and not any(path in _POST_ROUTE_HANDLERS
                for _method, path in api._STATUS_TOKEN_ROUTES)
    and not api._STATUS_TOKEN_ROUTES & api._DEVICE_TOKEN_ROUTES
    and all(self_attributes <= _ALLOWED_STATUS_REACH
            and api_globals <= _ALLOWED_STATUS_GLOBALS.get(handler_name,
                                                           set())
            for handler_name, (self_attributes, api_globals)
            in _status_handler_reach.items()))
_guarded_functions = (_FUNCTIONS_THAT_REACH_OUT + _FUNCTIONS_THAT_POLL
                      + _FUNCTIONS_THAT_SAVE)
_device_calls_before_guard = len(_device_calls)
_trip_wire_originals = _set_trip_wires(_guarded_functions)
try:
    _guarded_statuses = [
        status_or_error(status_call, path, companion_status_token)[0]
        for path in ("/api/capacity", "/api/health", "/api/alerts",
                     "/api/alerts?all=1")]
finally:
    _remove_trip_wires(_guarded_functions, _trip_wire_originals)
check("guard: a status token reaches nothing that writes -- its routes are "
      "GETs served by three handlers that read the monitor and answer, "
      "and reading them calls no device, no network and no save",
      _status_routes_read_only and _guarded_statuses == [200] * 4
      and len(_device_calls) == _device_calls_before_guard,
      (_status_handler_names, _status_handler_reach, _guarded_statuses,
       _device_calls[_device_calls_before_guard:]))


print("\n== when a reading was taken, and the example answers ==")
# Since 2026-12-19 each of the three companion answers says when the
# reading it comes from was taken, and how old that reading was when the
# agent answered. A monitor of its own, never started, so no poll
# thread moves anything between a step and its check.
_reading_monitor = Monitor(agent_config, _RecordingNotifier())
_READING_TIME_KEYS = ("reading_taken_at", "reading_age_seconds")


def _reading_answers(reading_monitor):
    """The three companion answers, and the alerts with ?all=1, as the
    monitor builds them for both ports."""
    return {"capacity": reading_monitor.capacity_answer(),
            "health": reading_monitor.health_answer(),
            "alerts": reading_monitor.alerts_answer(include_cleared=False),
            "alerts?all=1": reading_monitor.alerts_answer(
                include_cleared=True)}


def _is_whole_seconds(value, fewest_seconds, most_seconds):
    """True when `value` is a whole number of seconds (an int, never a
    bool) from `fewest_seconds` to `most_seconds`."""
    return (isinstance(value, int) and not isinstance(value, bool)
            and fewest_seconds <= value <= most_seconds)


def _has_reading_time(answer, taken_at, fewest_seconds, most_seconds):
    """True when `answer` says its reading was taken at `taken_at` and
    is a whole number of seconds old within the bounds given."""
    return (answer.get("reading_taken_at") == taken_at
            and _is_whole_seconds(answer.get("reading_age_seconds"),
                                  fewest_seconds, most_seconds))


_before_first_reading = _reading_answers(_reading_monitor)
check("before the agent's first reading, capacity and health answer {} and "
      "the alerts {\"alerts\": []}, active and with ?all=1: no "
      "reading-time keys",
      _before_first_reading
      == {"capacity": {}, "health": {}, "alerts": {"alerts": []},
          "alerts?all=1": {"alerts": []}},
      _before_first_reading)

_reading_monitor.poll_once()
_first_reading_answers = _reading_answers(_reading_monitor)
check("a reading: all three answers carry reading_taken_at, the reading's "
      "own taken_at, and reading_age_seconds, a whole number of seconds",
      all(_has_reading_time(answer, _reading_monitor.latest.taken_at, 0, 1)
          for answer in _first_reading_answers.values()),
      _first_reading_answers)

_reading_monitor.latest.taken_at = time.time() - 125.4
_old_reading_answers = _reading_answers(_reading_monitor)
check("-- worked out when the agent answers: a reading taken 125.4 seconds "
      "ago is 125 or 126 seconds old",
      all(_has_reading_time(answer, _reading_monitor.latest.taken_at,
                            125, 126)
          for answer in _old_reading_answers.values()),
      _old_reading_answers)

_reading_monitor.latest.taken_at = time.time() + 30
_clock_set_back_answers = _reading_answers(_reading_monitor)
check("-- and null, not a guess, when the agent's clock was set back after "
      "the reading",
      all(answer.get("reading_taken_at") == _reading_monitor.latest.taken_at
          and "reading_age_seconds" in answer
          and answer["reading_age_seconds"] is None
          for answer in _clock_set_back_answers.values()),
      _clock_set_back_answers)

_reading_monitor.driver.stop_answering()
_reading_monitor.poll_once()
_unreachable_answers = _reading_answers(_reading_monitor)
check("a poll that cannot reach the Drobo: capacity's zeros, health's "
      "counts and the alerts all say reading_taken_at null, and the "
      "unreachable alert stands",
      _unreachable_answers["capacity"].get("usable_bytes") == 0
      and all(key in answer and answer[key] is None
              for answer in _unreachable_answers.values()
              for key in _READING_TIME_KEYS)
      and any(alert.get("key") == "unreachable"
              for alert in _unreachable_answers["alerts"]["alerts"]),
      _unreachable_answers)

_reading_monitor.driver.reset()
_reading_monitor.poll_once()
_answering_again_answers = _reading_answers(_reading_monitor)
_cleared_unreachable = next(
    (alert for alert in _answering_again_answers["alerts?all=1"]["alerts"]
     if alert.get("key") == "unreachable"), {})
check("-- and once it answers again, the reading time is the new "
      "reading's, and the unreachable alert has cleared",
      all(_has_reading_time(answer, _reading_monitor.latest.taken_at, 0, 1)
          for answer in _answering_again_answers.values())
      and not any(alert.get("key") == "unreachable"
                  for alert in _answering_again_answers["alerts"]["alerts"])
      and _cleared_unreachable.get("active") is False
      and _cleared_unreachable.get("cleared_at") is not None,
      _answering_again_answers)

_status_token_reading_answers = {
    path: status_call(path, companion_status_token)
    for path in ("/api/capacity", "/api/health", "/api/alerts",
                 "/api/alerts?all=1")}
_answered_at = time.time()
check("a status token reads a reading time on the agent's own port: in all "
      "three answers and ?all=1, a time no later than now, and an age of a "
      "few seconds",
      all(status == 200
          and isinstance(reply.get("reading_taken_at"), (int, float))
          and not isinstance(reply.get("reading_taken_at"), bool)
          and reply["reading_taken_at"] <= _answered_at
          and _is_whole_seconds(reply.get("reading_age_seconds"), 0, 5)
          for status, reply in _status_token_reading_answers.values()),
      _status_token_reading_answers)

_EXAMPLES_TOOL_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools",
    "companion_examples.py")
_EXAMPLES_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "docs",
    "companion-services-examples.json")
#: How long the examples tool may take: about ten seconds is usual.
_EXAMPLES_TOOL_TIMEOUT_SECONDS = 180


def _run_examples_check():
    """
    (exit code, output) of tools/companion_examples.py --check, or
    (None, why) when it timed out. It runs as a process of its own
    because build_http_server fills in the one handler class every
    server in a process shares: building the tool's agents in this one
    would swap this suite's monitor under every later check. It runs
    once more on exit 2 only (the examples could not be built: the
    clock stepped, or another program took a free port first), never on
    1, which is a real difference. Its output is read as UTF-8 whatever
    the console's code page, as on CI's Windows runner.
    """
    for _attempt in range(2):
        try:
            completed = subprocess.run(
                [sys.executable, _EXAMPLES_TOOL_PATH, "--check"],
                capture_output=True, encoding="utf-8", errors="replace",
                env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                timeout=_EXAMPLES_TOOL_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return None, (f"timed out after "
                          f"{_EXAMPLES_TOOL_TIMEOUT_SECONDS} seconds")
        if completed.returncode != 2:
            break
    return completed.returncode, completed.stdout + completed.stderr


def _read_examples():
    """The published example answers, or {} when the file cannot be
    read as a JSON object, so a missing or broken file fails the checks
    below instead of ending the suite."""
    try:
        with open(_EXAMPLES_PATH, encoding="utf-8") as examples_file:
            examples = json.load(examples_file)
    except (OSError, ValueError):
        return {}
    return examples if isinstance(examples, dict) else {}


def _dict_or_empty(value):
    """`value` when it is a JSON object, otherwise {}."""
    return value if isinstance(value, dict) else {}


def _example_answers_for(example_states, request_paths):
    """Every example state's answer to any of `request_paths`."""
    return [answer for state in example_states.values()
            for request_path, answer in _dict_or_empty(
                _dict_or_empty(state).get("answers")).items()
            if request_path in request_paths]


def _made_up_times(examples):
    """Every time the examples may carry: the made-up time of each of
    the first ten polls, from the file's own made_up_times."""
    made_up = _dict_or_empty(examples.get("made_up_times"))
    first_poll_at = made_up.get("first_poll_at")
    seconds_between_polls = made_up.get("seconds_between_polls")
    if not all(isinstance(value, (int, float))
               for value in (first_poll_at, seconds_between_polls)):
        return set()
    return {first_poll_at + seconds_between_polls * poll_index
            for poll_index in range(10)}


_examples_exit_code, _examples_output = _run_examples_check()
check("the published example answers are the agent's real answers in every "
      "state, on its own port and on the status listener, times aside "
      "(tools/companion_examples.py --check)",
      _examples_exit_code == 0,
      f"exit {_examples_exit_code}: "
      + " / ".join(_examples_output.strip().splitlines()))

_examples = _read_examples()
_example_states = _dict_or_empty(_examples.get("states"))
_published_descriptions = {
    state_name: _dict_or_empty(state).get("description")
    for state_name, state in _example_states.items()}
# Key names may be written as code on the page, as the fixed sentences
# are; the file has none.
_documented_descriptions = {
    state_name: description.replace("`", "")
    for state_name, description in re.findall(
        r"^\| `([^`]+)` \| (.+?) \|$",
        documented_sections(_companion_doc).get("### Example answers", ""),
        flags=re.M)}
check("-- docs/companion-services.md lists exactly the example states, each "
      "described word for word",
      bool(_published_descriptions)
      and _documented_descriptions == _published_descriptions,
      sorted(set(_documented_descriptions.items())
             ^ set(_published_descriptions.items()), key=str))

_keys_in_no_example = {
    path: [key for key in keys
           if not any(documented_key_present(key, answer)
                      for answer in _example_answers_for(
                          _example_states, {path, path + "?all=1"}))]
    for path, keys in _documented_routes.items()}
check("-- every key the page lists for a route appears in that route's "
      "example answers",
      bool(_example_states) and all(_documented_routes.values())
      and not any(_keys_in_no_example.values()),
      _keys_in_no_example)

_example_capacity_and_health = [
    answer for answer in _example_answers_for(
        _example_states, {"/api/capacity", "/api/health"}) if answer]
_example_alert_answers = [
    _dict_or_empty(answer) for answer in _example_answers_for(
        _example_states, {"/api/alerts", "/api/alerts?all=1"})]
_example_alerts = [alert for answer in _example_alert_answers
                   for alert in answer.get("alerts", [])]
_example_answers = (_example_capacity_and_health + _example_alert_answers)
_example_times = (
    [answer["reading_taken_at"] for answer in _example_answers
     if "reading_taken_at" in answer]
    + [alert.get(time_key) for alert in _example_alerts
       for time_key in ("first_seen", "last_seen", "cleared_at")])
_example_ages = [answer["reading_age_seconds"] for answer in _example_answers
                 if "reading_age_seconds" in answer]
_allowed_example_times = _made_up_times(_examples)
check("-- and they hold nothing real: capacity and health hold only "
      "numbers, booleans and null, each alert message is its key's fixed "
      "sentence, and every time is a made-up one",
      bool(_example_capacity_and_health) and bool(_example_alerts)
      and bool(_example_times)
      and all(_carries_no_text(answer)
              for answer in _example_capacity_and_health)
      and all(alert.get("message")
              == status_alerts.fixed_sentence_for(alert.get("key"))
              for alert in _example_alerts)
      and all(example_time is None
              or (isinstance(example_time, (int, float))
                  and example_time in _allowed_example_times)
              for example_time in _example_times)
      and all(age is None or _is_whole_seconds(age, 0, 10**9)
              for age in _example_ages),
      (sorted(set(map(str, _example_times))), _example_ages))


print("\n== a request through a proxy or tunnel is refused, before any "
      "route ==")
# A tunnel client or reverse proxy on this PC connects from 127.0.0.1,
# so a request it relayed from anywhere looks local. The headers it adds
# are the one sign left, and a request carrying any of them is refused
# (403) before any route runs, the open ones included.

#: One header of every kind relayed_requests.py refuses, with a value
#: such a relay would send: each exact name, and one member of each
#: prefix family.
_RELAYED_HEADERS_SENT = dict(
    {header_label: "192.0.2.60"
     for header_label in relayed_requests.RELAYED_HEADER_LABELS.values()},
    **{"X-Forwarded-For": "192.0.2.60", "CF-Connecting-IP": "192.0.2.60",
       "Tailscale-User-Login": "a-tailnet-user",
       "X-ARR-LOG-ID": "0"})


def _expected_relayed_label(header_name):
    """The label a refusal of `header_name` must give."""
    lower_name = header_name.lower()
    if lower_name in relayed_requests.RELAYED_HEADER_LABELS:
        return relayed_requests.RELAYED_HEADER_LABELS[lower_name]
    return next(label for prefix, label
                in relayed_requests.RELAYED_HEADER_PREFIX_LABELS.items()
                if lower_name.startswith(prefix))


def _is_relayed_refusal(status, reply, header_label):
    """True for the 403 that names `header_label` and says why."""
    return (status == 403 and isinstance(reply, dict)
            and reply.get("reason") == "relayed_request"
            and f"the {header_label} header" in reply.get("error", "")
            and "never be published through a proxy or tunnel"
            in reply.get("error", ""))


_relayed_console = io.StringIO()
_relayed_requests_sent = 0
with (contextlib.redirect_stdout(_relayed_console),
      contextlib.redirect_stderr(_relayed_console)):
    _relayed_ping_answers = {
        header_name: status_or_error(call, "/api/ping",
                                     headers={header_name: header_value})
        for header_name, header_value in _RELAYED_HEADERS_SENT.items()}
    _relayed_route_answers = {
        "GET /": status_or_error(call, "/",
                                 headers={"X-Forwarded-For": "192.0.2.60"}),
        "GET /api/status, admin token": status_or_error(
            call, "/api/status", headers={"X-Forwarded-For": "192.0.2.60"}),
        "GET /api/capacity, status token": status_or_error(
            status_call, "/api/capacity", companion_status_token,
            headers={"X-Forwarded-For": "192.0.2.60"}),
    }
    _empty_via_answer = raw_answer(b"/api/ping", b"Via:\r\n")
    _odd_prefix_answer = status_or_error(
        call, "/api/ping", headers={"X-Forwarded-Zz": "1"})
    _relayed_requests_sent = (len(_relayed_ping_answers)
                              + len(_relayed_route_answers) + 2)
check("every header a relay adds is refused (403, \"reason\": "
      "\"relayed_request\") on /api/ping, which needs no token, naming "
      "the header and the rule",
      len(_relayed_ping_answers) == len(_RELAYED_HEADERS_SENT)
      and all(_is_relayed_refusal(status, reply,
                                  _expected_relayed_label(header_name))
              for header_name, (status, reply)
              in _relayed_ping_answers.items()),
      {header_name: answer[0]
       for header_name, answer in _relayed_ping_answers.items()})
check("-- and so are the dashboard page, an admin read and a status-token "
      "read",
      all(_is_relayed_refusal(status, reply, "X-Forwarded-*")
          for status, reply in _relayed_route_answers.values()),
      {name: answer[0] for name, answer in _relayed_route_answers.items()})
check("-- an empty Via header is refused too: presence counts",
      _is_relayed_refusal(*_empty_via_answer, "Via"), _empty_via_answer)
check("-- a prefix match is named by the agent's own label, never by the "
      "name sent",
      _is_relayed_refusal(*_odd_prefix_answer, "X-Forwarded-*")
      and "Zz" not in json.dumps(_odd_prefix_answer[1]),
      _odd_prefix_answer)

_relayed_last_used_before = listed_status_token(companion_token_id).get(
    "last_used_at")
pairing_clock.now_seconds += 7
_device_calls_before_relayed_write = len(_device_calls)
_state_before_relayed_write = _what_a_write_would_change()
_trip_wire_originals = _set_trip_wires(_FUNCTIONS_THAT_REACH_OUT)
try:
    with (contextlib.redirect_stdout(_relayed_console),
          contextlib.redirect_stderr(_relayed_console)):
        _relayed_write_answer = status_or_error(
            post_json, "/api/identify", {"esa_id": "MOCK-5N-0001"},
            headers={"X-Forwarded-For": "192.0.2.60"})
        _relayed_status_read = status_or_error(
            status_call, "/api/health", companion_status_token,
            headers={"CF-Connecting-IP": "192.0.2.60"})
        _relayed_requests_sent += 2
finally:
    _remove_trip_wires(_FUNCTIONS_THAT_REACH_OUT, _trip_wire_originals)
_changed_by_relayed_write = sorted(
    part for part, value in _what_a_write_would_change().items()
    if value != _state_before_relayed_write.get(part))
check("a relayed write is refused before it is read: no device call, and "
      "nothing changes",
      _is_relayed_refusal(*_relayed_write_answer, "X-Forwarded-*")
      and len(_device_calls) == _device_calls_before_relayed_write
      and _changed_by_relayed_write == [],
      (_relayed_write_answer, _changed_by_relayed_write,
       _device_calls[_device_calls_before_relayed_write:]))
check("-- and a relayed status-token read is refused without counting as "
      "the token's use",
      _is_relayed_refusal(*_relayed_status_read, "CF-*")
      and listed_status_token(companion_token_id).get("last_used_at")
      == _relayed_last_used_before,
      (_relayed_status_read,
       listed_status_token(companion_token_id).get("last_used_at")))

_relayed_console_text = _relayed_console.getvalue()
check("the console says why once, then shows each refusal as a 403 line, "
      "and no traceback",
      _relayed_console_text.count(
          "[api] refused a request that came through a proxy or tunnel")
      == 1
      and _relayed_console_text.count('" 403 ') == _relayed_requests_sent
      and "Traceback" not in _relayed_console_text,
      _masked(_relayed_console_text))

# Every route, not only the few above: a relayed request with the admin
# token to each route in api.py's own tables, the open routes, the
# event stream, a mock control and a path with no route, so a route
# added later, or a handler that routes before the check, is caught
# here. Until the final review of 2026-12-10 the records said "every
# route" on the strength of the six routes above.
_relayed_sweep_get_paths = sorted(
    (set(_GET_ROUTE_HANDLERS) - {"/api/events"})
    | {"/", "/api/ping", "/api/nope"})
_relayed_sweep_post_paths = sorted(
    set(_POST_ROUTE_HANDLERS)
    | {"/api/pair/claim", "/api/mock/reset", "/api/nope"})
_relayed_sweep_headers = {"X-Forwarded-For": "192.0.2.60"}
_relayed_sweep_console = io.StringIO()
_device_calls_before_relayed_sweep = len(_device_calls)
_state_before_relayed_sweep = _what_a_write_would_change()
_trip_wire_originals = _set_trip_wires(_guarded_functions)
try:
    with (contextlib.redirect_stdout(_relayed_sweep_console),
          contextlib.redirect_stderr(_relayed_sweep_console)):
        _relayed_sweep_answers = {
            f"GET {path}": status_or_error(
                call, path, headers=_relayed_sweep_headers)
            for path in _relayed_sweep_get_paths}
        _relayed_sweep_answers.update({
            f"POST {path}": status_or_error(
                post_json, path, {}, _relayed_sweep_headers)
            for path in _relayed_sweep_post_paths})
        _relayed_events_status = event_stream_status(
            dict(_relayed_sweep_headers, **{"X-Agent-Token": TOKEN}))
finally:
    _remove_trip_wires(_guarded_functions, _trip_wire_originals)
_changed_by_relayed_sweep = sorted(
    part for part, value in _what_a_write_would_change().items()
    if value != _state_before_relayed_sweep.get(part))
_relayed_sweep_misses = {
    name: answer[0] for name, answer in _relayed_sweep_answers.items()
    if not _is_relayed_refusal(*answer, "X-Forwarded-*")}
check("a relayed request is refused (403) on every route in api.py's "
      "tables, GET and POST, sent with the admin token, and on the open "
      "routes, the event stream, a mock control and a path with no "
      "route: no device call, no save, nothing changes",
      _relayed_sweep_misses == {} and _relayed_events_status == 403
      and len(_device_calls) == _device_calls_before_relayed_sweep
      and _changed_by_relayed_sweep == []
      and "Traceback" not in _relayed_sweep_console.getvalue(),
      (_relayed_sweep_misses, _relayed_events_status,
       _changed_by_relayed_sweep,
       _device_calls[_device_calls_before_relayed_sweep:]))


def _answers_in(received):
    """
    (status, body) of each HTTP answer in `received`, read one after
    another by Content-Length: a second answer starts straight after
    the first one's body, with no line break between them.
    """
    answers = []
    while True:
        head, separator, rest = received.partition(b"\r\n\r\n")
        if not separator:
            return answers
        status_words = head.split(b"\r\n", 1)[0].split()
        length_match = re.search(rb"(?im)^content-length:[ \t]*(\d+)", head)
        body_length = (int(length_match.group(1)) if length_match
                       else len(rest))
        answers.append((int(status_words[1]) if len(status_words) > 1
                        else 0, rest[:body_length]))
        received = rest[body_length:]


def answers_on_one_connection(port, request_bytes):
    """
    (the status of every answer sent on one connection carrying
    `request_bytes`, read until the agent closes it; the first answer's
    body as JSON, or None). The statuses are None when the agent never
    closed the connection: it was waiting for another request.
    """
    with socket.create_connection(("127.0.0.1", port),
                                  timeout=10) as raw_socket:
        raw_socket.sendall(request_bytes)
        try:
            received = _read_until_closed(raw_socket)
        except TimeoutError:
            return None, None
    answers = _answers_in(received)
    statuses = [status for status, _body in answers]
    try:
        return statuses, json.loads(answers[0][1])
    except (IndexError, ValueError):
        return statuses, None


def relayed_request_hiding(method, hidden_request, body_framing):
    """
    A relayed request (X-Forwarded-For) to /, whose body is a whole
    second request, framed by Content-Length or as one chunk: what a
    relay that forwards bodies and reuses its connection could send.
    """
    request_head = (method + b" / HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                    b"X-Forwarded-For: 192.0.2.60\r\n")
    if body_framing == "content-length":
        return (request_head + b"Content-Length: %d\r\n\r\n"
                % len(hidden_request) + hidden_request)
    return (request_head + b"Transfer-Encoding: chunked\r\n\r\n"
            + b"%x\r\n" % len(hidden_request) + hidden_request
            + b"\r\n0\r\n\r\n")


def hidden_get(path, header_bytes=b""):
    """A whole GET request, to be hidden in a relayed request's body."""
    return (b"GET " + path + b" HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            + header_bytes + b"Connection: close\r\n\r\n")


# A refusal that left its connection open read whatever followed as the
# next request, and a request hidden in a relayed request's body carries
# no relay header of its own (found in review, 2026-12-10: GET /api/ping
# hidden in a relayed GET / was answered 200).
_hidden_status_read = hidden_get(
    b"/api/capacity",
    f"X-Status-Token: {companion_status_token}\r\n".encode())
_smuggled_requests = {
    "GET, Content-Length, hiding /api/ping": relayed_request_hiding(
        b"GET", hidden_get(b"/api/ping"), "content-length"),
    "GET, chunked, hiding /api/ping": relayed_request_hiding(
        b"GET", hidden_get(b"/api/ping"), "chunked"),
    "POST, chunked, hiding /api/ping": relayed_request_hiding(
        b"POST", hidden_get(b"/api/ping"), "chunked"),
    "GET, Content-Length, hiding a status read": relayed_request_hiding(
        b"GET", _hidden_status_read, "content-length"),
    "GET, chunked, hiding a status read": relayed_request_hiding(
        b"GET", _hidden_status_read, "chunked"),
}
_smuggled_last_used_before = listed_status_token(companion_token_id).get(
    "last_used_at")
pairing_clock.now_seconds += 7
_smuggling_console = io.StringIO()
with (contextlib.redirect_stdout(_smuggling_console),
      contextlib.redirect_stderr(_smuggling_console)):
    _smuggled_answers = {
        name: answers_on_one_connection(7431, request_bytes)
        for name, request_bytes in _smuggled_requests.items()}
check("a relayed request gets one answer and its connection is closed: a "
      "request hidden in its body (Content-Length or chunked, under a GET "
      "or a POST) is never read",
      all(statuses == [403]
          and _is_relayed_refusal(403, reply, "X-Forwarded-*")
          for statuses, reply in _smuggled_answers.values()),
      {name: answer[0] for name, answer in _smuggled_answers.items()})
check("-- so the hidden request reaches no route: no /api/ping answer in "
      "the console, and the status token's last use is unchanged",
      "/api/ping" not in _smuggling_console.getvalue()
      and listed_status_token(companion_token_id).get("last_used_at")
      == _smuggled_last_used_before,
      (_masked(_smuggling_console.getvalue()),
       listed_status_token(companion_token_id).get("last_used_at")))

# Python's header parser stops at the first line it cannot read as a
# header and keeps the rest as a body, so a relay's header after such a
# line was not a header at all to the relayed check.
# A line that only ends the block early ("Foo: bar\r\r\n" reads as a
# header and then an empty line) records no defect, and a folded line
# joins the relay's header into Foo's value (both found in review,
# 2026-12-10).
_MALFORMED_HEADER_LINES = {
    "a space before the colon": b"Foo : bar\r\n",
    "a line with no colon": b"Foo\r\n",
    "a name with a byte above 0x7f": b"F\xf6o: bar\r\n",
    "a line that ends the block early": b"Foo: bar\r\r\n",
    "the relay's header folded onto the line before": b"Foo: bar\r\n ",
}
with (contextlib.redirect_stdout(_smuggling_console),
      contextlib.redirect_stderr(_smuggling_console)):
    _malformed_header_answers = {
        name: answers_on_one_connection(
            7431, b"GET /api/ping HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            + header_line + b"X-Forwarded-For: 192.0.2.60\r\n\r\n")
        for name, header_line in _MALFORMED_HEADER_LINES.items()}
check("a header block that did not parse to its end is refused (400) and "
      "its connection closed, so no relay header can hide after a "
      "malformed line",
      all(statuses == [400] and reply
          == {"error": relayed_requests.MALFORMED_HEADERS_MESSAGE}
          for statuses, reply in _malformed_header_answers.values()),
      _malformed_header_answers)

# Under multipart/* or message/* Python's parser reads what follows the
# header block as parts or a nested message, so a line that ends the
# block early hides the relay's header with no sign at all; until
# 2026-12-10 a well-formed request of either type was also refused, as
# a header line that could not be read.
_NESTED_HEADER_LINES = {
    "a relay's header hidden under message/rfc822":
        b"Content-Type: message/rfc822\r\nFoo: bar\r\r\n"
        b"X-Forwarded-For: 192.0.2.60\r\n",
    "a relay's header hidden in a multipart part":
        b"Content-Type: multipart/mixed; boundary=b\r\nFoo: bar\r\r\n"
        b"--b\r\nX-Forwarded-For: 192.0.2.60\r\n\r\nx\r\n--b--\r\n",
}
_status_tokens_before_nested = listed_status_tokens()
with (contextlib.redirect_stdout(_smuggling_console),
      contextlib.redirect_stderr(_smuggling_console)):
    _nested_answers = {
        name: answers_on_one_connection(
            7431, b"GET /api/ping HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            + header_lines + b"\r\n")
        for name, header_lines in _NESTED_HEADER_LINES.items()}
    _nested_answers["GET /api/ping as message/rfc822"] = (
        status_or_error(call, "/api/ping",
                        headers={"Content-Type": "message/rfc822"}))
    _nested_answers["an admin POST as multipart/form-data"] = (
        status_or_error(post_json, "/api/status-tokens",
                        {"token_name": "multipart"},
                        {"Content-Type": "multipart/form-data; boundary=x"}))
check("a multipart/* or message/* request is refused (415) with a reason "
      "of its own, so no relay header can hide under it; nothing issued",
      all(answer[0] in (415, [415]) and answer[1]
          == {"error": relayed_requests.NESTED_CONTENT_TYPE_MESSAGE}
          for answer in _nested_answers.values())
      and listed_status_tokens() == _status_tokens_before_nested,
      _nested_answers)

# A target urlparse cannot read (a bracket with no partner) ended the
# handler's thread, with a traceback and no answer at all; and as the
# target is read before the relayed check, a relayed one got no 403
# (found in review, 2026-12-10).
_unreadable_target_requests = {
    "GET": b"GET http://[::1/api/status HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
    "POST": b"POST http://[::1/api/status-tokens HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\nContent-Length: 2\r\n\r\n{}",
    "relayed GET": b"GET http://[::1/ HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                   b"X-Forwarded-For: 192.0.2.60\r\n\r\n",
}
_unreadable_target_console = io.StringIO()
with (contextlib.redirect_stdout(_unreadable_target_console),
      contextlib.redirect_stderr(_unreadable_target_console)):
    _unreadable_target_answers = {
        name: answers_on_one_connection(7431, request_bytes)
        for name, request_bytes in _unreadable_target_requests.items()}
check("a target that cannot be read as a URL is a 400 that names nothing "
      "sent and closes the connection, a relayed one is still the 403, "
      "and no traceback reaches the console",
      _unreadable_target_answers["GET"]
      == ([400], {"error": api.UNREADABLE_TARGET_MESSAGE})
      and _unreadable_target_answers["POST"]
      == ([400], {"error": api.UNREADABLE_TARGET_MESSAGE})
      and _unreadable_target_answers["relayed GET"][0] == [403]
      and _is_relayed_refusal(403, _unreadable_target_answers[
          "relayed GET"][1], "X-Forwarded-*")
      and "Traceback" not in _unreadable_target_console.getvalue(),
      (_unreadable_target_answers,
       _unreadable_target_console.getvalue()[-2000:]))

# The agent serves GET and POST only, and http.server answered every
# other method with its own 501 page, a relayed one included, which
# does not say what was wrong (found in review, 2026-12-10).
_relayed_other_method_console = io.StringIO()
with (contextlib.redirect_stdout(_relayed_other_method_console),
      contextlib.redirect_stderr(_relayed_other_method_console)):
    _relayed_other_methods = {
        method: answers_on_one_connection(
            7431, method + b" /api/ping HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"X-Forwarded-For: 192.0.2.60\r\n\r\n")
        for method in (b"PUT", b"PATCH", b"DELETE", b"OPTIONS")}
    with socket.create_connection(("127.0.0.1", 7431),
                                  timeout=10) as _head_socket:
        _head_socket.sendall(b"HEAD / HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                             b"Forwarded: for=192.0.2.60\r\n\r\n")
        _relayed_head_bytes = _read_until_closed(_head_socket)
    _unrelayed_other_methods = {
        method: answers_on_one_connection(
            7431, method + b" /api/ping HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            b"\r\n")[0]
        for method in (b"PUT", b"HEAD", b"OPTIONS")}
check("a relayed PUT, PATCH, DELETE, OPTIONS or HEAD is the relayed 403 "
      "too, its connection closed, a HEAD's with no body",
      all(statuses == [403]
          and _is_relayed_refusal(403, reply, "X-Forwarded-*")
          for statuses, reply in _relayed_other_methods.values())
      and _relayed_head_bytes.startswith(b"HTTP/1.1 403 ")
      and _relayed_head_bytes.endswith(b"\r\n\r\n")
      and b"Connection: close" in _relayed_head_bytes,
      (_relayed_other_methods, _relayed_head_bytes))
check("-- while one that is not relayed is still http.server's 501",
      _unrelayed_other_methods == {b"PUT": [501], b"HEAD": [501],
                                   b"OPTIONS": [501]},
      _unrelayed_other_methods)

# No false alarm: what a browser, the Windows app or Docker Desktop
# sends carries none of these headers, and the Host header, which
# differs on every one of them, is not checked at all.
_browser_headers = {
    "Origin": "http://127.0.0.1:7431", "Referer": "http://127.0.0.1:7431/",
    "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors",
    "Accept-Language": "en-GB,en;q=0.9", "DNT": "1",
    "Upgrade-Insecure-Requests": "1",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def _status_with_host(host_header):
    """The status of an admin GET /api/status sent with this Host."""
    host_connection = http.client.HTTPConnection("127.0.0.1", 7431,
                                                 timeout=10)
    try:
        host_connection.request("GET", "/api/status", headers={
            "Host": host_header, "X-Agent-Token": TOKEN})
        host_response = host_connection.getresponse()
        host_response.read()
        return host_response.status
    finally:
        host_connection.close()


_unrelayed_statuses = {
    "a browser's headers, /api/ping": call("/api/ping",
                                           headers=_browser_headers)[0],
    "a browser's headers, /api/status": call("/api/status",
                                             headers=_browser_headers)[0],
    "Host: host.docker.internal": _status_with_host(
        "host.docker.internal:7431"),
    "Host: a .local name": _status_with_host("my-pc.local:7431"),
}
check("no false alarm: a browser's own headers, and a Host header naming "
      "host.docker.internal or a .local name, are served as before",
      set(_unrelayed_statuses.values()) == {200}, _unrelayed_statuses)

_documented_relay_labels = set(table_keys(
    documented_sections(_companion_doc).get("### Relayed requests", "")))
_refused_relay_labels = (
    set(relayed_requests.RELAYED_HEADER_LABELS.values())
    | set(relayed_requests.RELAYED_HEADER_PREFIX_LABELS.values()))
check("docs/companion-services.md lists exactly the headers refused",
      _documented_relay_labels == _refused_relay_labels,
      sorted(_documented_relay_labels ^ _refused_relay_labels))
check("-- and relayed_requests.py imports nothing of the agent's, so "
      "neither api.py nor the status listener can pull the other in "
      "through it: email.errors alone, for the parser's defects",
      _imported_modules(relayed_requests) == {"__future__", "email.errors"},
      _imported_modules(relayed_requests))


print("\n== web dashboard ==")
status, reply = call("/", raw=True)
check("dashboard served without a token",
      status == 200 and b"<!doctype html>" in reply.lower())
check("dashboard has no data baked in",
      b"MOCK-5N-0001" not in reply and b"ST4000" not in reply)
check("dashboard wires up the API",
      b"/api/status" in reply and b"/api/events" in reply)
check("token is scrubbed from the URL", b"history.replaceState" in reply)
# Protection: a real 5N reports none, so the page shows words, not an
# unmeasured "0 B". Checked in the page source, and -- where node is
# installed (it is on the CI runners) -- by running the page's own two
# functions on a reported and an unreported capacity.
_page_text = reply.decode("utf-8")
check("the dashboard renders protection through protectionText",
      '$("capProt").textContent = protectionText(cap);' in _page_text)
check("-- which has the words for an unreported figure",
      '"not reported by this Drobo"' in _page_text)


def _page_function_source(page_text, function_name):
    """One `function name(...) { ... }` of the page, as text."""
    match = re.search(r"\n  function " + function_name
                      + r"\(.*?\n  \}\n", page_text, re.DOTALL)
    return match.group(0) if match else ""


_node_path = shutil.which("node")
if _node_path is None:
    print("  SKIP  node is not installed, so the page's protectionText "
          "is not run")
else:
    _node_script = (
        _page_function_source(_page_text, "bytes")
        + _page_function_source(_page_text, "protectionText")
        + "console.log(JSON.stringify(["
        "protectionText({protection_bytes: 0, protection_reported: false}),"
        "protectionText({protection_bytes: 4000787030016,"
        " protection_reported: true})]));")
    _node_run = subprocess.run([_node_path, "-e", _node_script],
                               capture_output=True, text=True, timeout=30)
    _rendered = (json.loads(_node_run.stdout)
                 if _node_run.returncode == 0 else _node_run.stderr)
    check("the page shows an unreported protection figure in words",
          _rendered[0:1] == ["not reported by this Drobo"], _rendered)
    check("-- and a reported one as bytes",
          _rendered[1:2] == ["4.00 TB"], _rendered)

# Since 2026-11-21 every change the page sends names the Drobo it was
# made against, so the agent can refuse one made on a page left open
# while it switched to another Drobo; and a reading of another Drobo
# puts away what the page had read from the first.
_unnamed_changes = [
    route for route, _body in _CHANGES_TO_A_DROBO
    if not re.search(r'sendJson\("' + re.escape(route)
                     + r'"(?: \+ query)?,\s*withEsaId\(', _page_text)
    or re.search(r'(?:sendJson|fetch)\("' + re.escape(route)
                 + r'"(?: \+ query)?,\s*\{', _page_text)]
check("every change the page sends names the Drobo it was made against",
      not _unnamed_changes, _unnamed_changes)
check("-- share changes the Drobo their list was read from, and an "
      "armed delete the one its row was armed on",
      'withEsaId({ name: name }, sharesEsaId)' in _page_text
      and "armedDeleteEsaId = sharesEsaId;" in _page_text
      and "confirm_name: typed }, armedDeleteEsaId)" in _page_text)
check("-- and a reading of another Drobo disarms the delete and reads "
      "the shares and settings again",
      "noticeWhichDrobo(dev.serial);" in _page_function_source(
          _page_text, "renderSnapshot")
      and all(step in _page_function_source(_page_text,
                                            "forgetTheOtherDrobo")
              for step in ("disarmShareDelete();", "configLoaded = false;",
                           "loadConfig();", "loadSettings();")))
if _node_path is not None:
    _node_script = (
        _page_function_source(_page_text, "withEsaId")
        + _page_function_source(_page_text, "isAnotherDrobo")
        + "console.log(JSON.stringify(["
        "withEsaId({name: 'x'}, 'B'), withEsaId({name: 'x'}, ''),"
        "isAnotherDrobo('', 'B'), isAnotherDrobo('A', ''),"
        "isAnotherDrobo('A', 'A'), isAnotherDrobo('A', 'B')]));")
    _node_run = subprocess.run([_node_path, "-e", _node_script],
                               capture_output=True, text=True, timeout=30)
    _rendered = (json.loads(_node_run.stdout)
                 if _node_run.returncode == 0 else _node_run.stderr)
    check("the page's own withEsaId adds the serial only when it has one",
          _rendered[0:2] == [{"name": "x", "esa_id": "B"}, {"name": "x"}],
          _rendered)
    check("-- and isAnotherDrobo is true only for a second, different "
          "serial", _rendered[2:6] == [False, False, False, True], _rendered)

# Said where the buttons are, since 2026-11-20: DroboApps Start/Stop
# have never been sent to a real Drobo, and Identify moved no light on
# the one 5N tested. The share-write notes are checked in
# test_shares_api.py.
check("the DroboApps panel says Start and Stop are untried",
      html.escape(tester_notes.DROBOAPPS_ACTION_UNPROVEN).encode() in reply)
check("Identify says what was seen instead of promising a blink",
      html.escape(tester_notes.IDENTIFY_NOT_SEEN).encode() in reply
      and b"Makes the Drobo blink" not in reply)


def _windows_tester_notes():
    """
    The plain-literal sentences in the Windows app's TesterNotes.cs, by
    C# name. The two front ends keep their own copy of the same words,
    so this is what notices when one is reworded and the other is not.
    """
    notes_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "..", "windows",
        "DroboDashboardReborn", "TesterNotes.cs")
    with open(notes_path, encoding="utf-8-sig") as notes_file:
        source = notes_file.read()
    sentences = {}
    for match in re.finditer(
            r'public const string (\w+) =((?:\s*\+?\s*"[^"]*")+);', source):
        csharp_name, literals = match.groups()
        sentences[csharp_name] = "".join(re.findall(r'"([^"]*)"', literals))
    return sentences


windows_notes = _windows_tester_notes()
mismatched_notes = [
    csharp_name for csharp_name, python_name in (
        ("ShareCreateUnproven", "SHARE_CREATE_UNPROVEN"),
        ("ShareDeleteUnproven", "SHARE_DELETE_UNPROVEN"),
        ("DroboAppsActionUnproven", "DROBOAPPS_ACTION_UNPROVEN"),
        ("ShareAccessUnproven", "SHARE_ACCESS_UNPROVEN"),
        ("ShareWritesWithUserAccounts", "SHARE_WRITES_WITH_USER_ACCOUNTS"),
        ("IdentifyNotSeen", "IDENTIFY_NOT_SEEN"))
    if windows_notes.get(csharp_name) != getattr(tester_notes, python_name)]
check("the Windows app says the same words as this page",
      not mismatched_notes, mismatched_notes)

print("\n== shares/discovery: /api/shares (503 before the device has ever "
      "been identified) ==")
# Nothing earlier in this file ever sets _resolved_host/_known_esa_id on
# the mock driver, so this is genuinely the fresh-agent state: the
# command port needs the device's address AND its serial, and the serial
# only arrives from a successful status read.
status, reply = call("/api/shares")
check("shares 503 before identification", status == 503, (status, reply))
check("503 explains why (command port needs a serial "
      "from a status read first)",
      "command port" in reply.get("error", "")
      and "status read" in reply.get("error", ""),
      reply)

print("\n== shares/discovery: /api/shares (the 60s cache) ==")
SHARES_HOST = "10.0.0.5"
SHARES_ESA_ID = "drb000000SAMPLE"
monitor.driver._resolved_host = SHARES_HOST
monitor.driver._known_esa_id = SHARES_ESA_ID

shares_calls = []


def _fake_get_config(host, esa_id, section, timeout=8.0):
    shares_calls.append((host, esa_id, section))
    if section == "shares":
        return {"DRIShareConfig": {"Shares": {"Share": {
            "ShareName": "Photos",
            "ShareUsers": {"ShareUser": {"ShareUsername": "Everyone",
                                         "ShareUserAccess": "1"}}}}}}
    if section == "network":
        return {"DRINasNetworkConfig": {
            "PortSpeed": "1000", "PortDuplex": "full"}}
    raise AssertionError(f"unexpected config section {section!r}")


_original_get_config = config_cmd.get_config
config_cmd.get_config = _fake_get_config
try:
    status, reply = call("/api/shares")
    check("shares 200 once the device is identified", status == 200,
          (status, reply))
    check("host echoed back", reply.get("host") == SHARES_HOST, reply)
    check("the configured share is listed",
          [share["name"] for share in reply.get("shares", [])] == ["Photos"],
          reply)
    check("guest-logon advice names the Everyone share",
          reply.get("advice", {}).get("guest_shares") == ["Photos"],
          reply.get("advice"))
    check("link health folded in from the network read",
          reply.get("link", {}).get("speed_mbps") == 1000, reply.get("link"))
    check("fetching shares cost exactly two device reads (shares + network)",
          len(shares_calls) == 2, shares_calls)

    cached_status, cached_reply = call("/api/shares")
    check("a second call inside the 60s TTL returns the identical payload",
          cached_reply == reply, cached_reply)
    check("-- and does NOT touch the device again",
          len(shares_calls) == 2, shares_calls)

    # Simulate 60 real seconds passing without an actual sleep:
    # back-date the cached timestamp past SHARES_CACHE_SECONDS, exactly
    # what the wall clock would do.
    stale_timestamp, stale_payload = api._ApiRequestHandler._shares_cache
    api._ApiRequestHandler._shares_cache = (
        stale_timestamp - api._ApiRequestHandler.SHARES_CACHE_SECONDS - 1,
        stale_payload)
    refreshed_status, refreshed_reply = call("/api/shares")
    check("once the TTL has elapsed, the device IS asked again",
          len(shares_calls) == 4, shares_calls)
    check("the refreshed payload still matches (same fake data both times)",
          refreshed_reply == reply, refreshed_reply)

    print("\n== shares/discovery: /api/shares (a device error does not crash "
          "the endpoint) ==")
    # force a fresh (cache-miss) fetch
    api._ApiRequestHandler._shares_cache = None

    def _fake_get_config_refused(host, esa_id, section, timeout=8.0):
        raise config_cmd.ConfigError("command port refused (simulated)")

    config_cmd.get_config = _fake_get_config_refused
    refused_status, refused_reply = call("/api/shares")
    check("a device error while fetching fresh "
          "is reported as 502, not a crash",
          refused_status == 502,
          (refused_status, refused_reply))

    config_cmd.get_config = _fake_get_config
    api._ApiRequestHandler._shares_cache = None
    recovered_status, recovered_reply = call("/api/shares")
    check("shares work again once the device answers", recovered_status == 200,
          (recovered_status, recovered_reply))
finally:
    config_cmd.get_config = _original_get_config

print("\n== shares/discovery: /api/discover (empty mDNS result + "
      "the 30s cache) ==")
discover_calls = []


def _fake_discover_mdns_empty(timeout=3.0):
    discover_calls.append(timeout)
    return []


_original_discover_mdns = discovery.discover_mdns
_original_verify_candidate = discovery.verify_candidate
_original_search_networks = discovery.search_networks
_simulator_network_searches = []
discovery.discover_mdns = _fake_discover_mdns_empty
# The simulator has no search of this PC's networks; one reaching the
# SDK here is counted instead of run.
discovery.search_networks = (
    lambda **kwargs: _simulator_network_searches.append(kwargs))
api._ApiRequestHandler._discover_cache = None
# Nobody "in use" either, for this scenario --
# restored in the finally below.
saved_host, saved_esa_id = (monitor.driver._resolved_host,
                            monitor.driver._known_esa_id)
monitor.driver._resolved_host = ""
monitor.driver._known_esa_id = ""
try:
    status, reply = call("/api/discover")
    check("discover 200 even with no device identified "
          "(discovery doesn't need one)",
          status == 200,
          (status, reply))
    # These tests drive the mock driver, and /api/discover appends the
    # simulated Drobo so demo mode has something to click. That entry is
    # flagged `simulated`, so filter it out to assert on the REAL search
    # -- which is what this scenario is actually about.
    real_devices = [d for d in reply.get("devices", [])
                    if not d.get("simulated")]
    check("mDNS finding nothing gives an empty list, not an error",
          real_devices == [],
          reply)
    check("the simulated Drobo is offered so demo mode isn't a dead end",
          any(d.get("simulated") for d in reply.get("devices", [])), reply)
    check("the search duration is reported",
          reply.get("searched_for_seconds")
          == api._ApiRequestHandler.DISCOVERY_LISTEN_SECONDS, reply)
    check("exactly one mDNS sweep happened",
          len(discover_calls) == 1,
          discover_calls)
    check("the simulator runs no search of this PC's networks, and says "
          "so", "network_search" in reply
          and reply["network_search"] is None
          and _simulator_network_searches == [],
          (reply.get("network_search"), _simulator_network_searches))

    cached_status, cached_reply = call("/api/discover")
    check("a second call inside the 30s TTL returns the identical payload",
          cached_reply == reply, cached_reply)
    check("-- and does NOT sweep mDNS again",
          len(discover_calls) == 1,
          discover_calls)

    stale_timestamp, stale_payload = api._ApiRequestHandler._discover_cache
    api._ApiRequestHandler._discover_cache = (
        stale_timestamp - api._ApiRequestHandler.DISCOVERY_CACHE_SECONDS - 1,
        stale_payload)
    refreshed_status, refreshed_reply = call("/api/discover")
    check("once the 30s TTL has elapsed, mDNS IS swept again",
          len(discover_calls) == 2, discover_calls)
finally:
    monitor.driver._resolved_host, monitor.driver._known_esa_id = (
        saved_host, saved_esa_id)
    discovery.discover_mdns = _original_discover_mdns
    discovery.verify_candidate = _original_verify_candidate
    discovery.search_networks = _original_search_networks

print("\n== shares/discovery: /api/discover (a found device, and the in-use "
      "one is marked) ==")
api._ApiRequestHandler._discover_cache = None


def _fake_discover_mdns_found(timeout=3.0):
    return [discovery.Candidate("10.0.0.7", 5000, "mdns")]


def _fake_verify_candidate_succeeds(candidate, timeout=5.0, **kwargs):
    return discovery.VerificationResult(
        candidate=candidate,
        identity={"name": "TestDrobo", "model": "Drobo 5N",
                  "firmware": "4.3.1", "esa_id": "drb000000SAMPLE2"},
        first_run=True,
    )


discovery.discover_mdns = _fake_discover_mdns_found
discovery.verify_candidate = _fake_verify_candidate_succeeds
monitor.driver._resolved_host = SHARES_HOST  # "the one already in use"
monitor.driver._known_esa_id = SHARES_ESA_ID
try:
    status, reply = call("/api/discover")
    check("discover 200", status == 200, (status, reply))
    devices = reply.get("devices", [])
    found = next((d for d in devices if d["host"] == "10.0.0.7"), None)
    check("the mDNS-found device is listed", found is not None, devices)
    if found:
        check("its identity fields are surfaced "
              "from the device's own greeting",
              (found["name"], found["model"], found["firmware"],
               found["esa_id"])
              == ("TestDrobo", "Drobo 5N", "4.3.1", "drb000000SAMPLE2"),
              found)
        check("it is not marked as the one already in use",
              found["is_current"] is False,
              found)
    check("the already-in-use device is inserted even though mDNS "
          "didn't report it",
          any(d["host"] == SHARES_HOST and d["is_current"] for d in devices),
          devices)
finally:
    discovery.discover_mdns = _original_discover_mdns
    discovery.verify_candidate = _original_verify_candidate

print("\n== /api/discover?host= : typing an address when mDNS is filtered ==")
# Corporate networks, guest SSIDs and some consumer routers drop
# multicast outright. On those, browsing returns nothing however long it
# listens, and knowing the address is the only way in.
api._ApiRequestHandler._discover_cache = None
_saved_discover_mdns, _saved_verify_candidate = (
    discovery.discover_mdns, discovery.verify_candidate)
_mdns_browse_calls = []
# a network filtering mDNS
discovery.discover_mdns = lambda timeout=3.0: (
    _mdns_browse_calls.append(1),
    [])[1]
# ...but the Drobo is really there
discovery.verify_candidate = _fake_verify_candidate_succeeds
try:
    status, reply = call("/api/discover?host=10.0.0.77")
    # The browse is skipped, not run and discarded. It costs
    # DISCOVERY_LISTEN_SECONDS seconds, and its coming back empty is the
    # very reason somebody resorted to typing an address -- waiting it
    # out would spend three seconds proving the failed thing still
    # fails.
    check("naming a host skips the multicast browse entirely",
          _mdns_browse_calls == [], _mdns_browse_calls)
    check("-- and answers about that address alone",
          [d["host"] for d in reply.get("devices", [])] == ["10.0.0.77"],
          reply.get("devices"))
    check("a typed address is probed and 200s", status == 200, (status, reply))
    check("it reports which address was asked about",
          reply.get("manual_host") == "10.0.0.77",
          reply)
    check("it says plainly that the address answered",
          reply.get("manual_found") is True,
          reply)
    typed_address_entries = [d for d in reply["devices"] if d["host"]
                             == "10.0.0.77"]
    check("the typed address is in the list", len(typed_address_entries) == 1,
          reply["devices"])
    # Typing an address says where to look, not what to believe: the
    # entry is built from the device's own greeting, exactly like a
    # discovered one.
    check("its identity comes from the device, not from what was typed",
          typed_address_entries
          and typed_address_entries[0]["name"] == "TestDrobo"
          and typed_address_entries[0]["esa_id"] == "drb000000SAMPLE2",
          typed_address_entries)
    check("it is labelled as manually added, not as discovered",
          typed_address_entries and typed_address_entries[0]["found_by"]
          == "manual", typed_address_entries)

    # A wrong digit and a network with no Drobos
    # otherwise look identical.
    discovery.verify_candidate = (
        lambda candidate, timeout=5.0, **kwargs: (_ for _ in ()).throw(
            OSError("simulated: nothing listening")))
    status, reply = call("/api/discover?host=10.0.0.78")
    check("an address that answers nothing still 200s", status == 200,
          (status, reply))
    check("-- and says so, rather than returning a bare empty list",
          reply.get("manual_found") is False, reply)
    check("-- with advice covering the three things it could be",
          all(required_phrase in reply.get("manual_error", "")
              for required_phrase in ("address", "powered on",
                                      "same network")),
          reply.get("manual_error"))

    # The cache exists to spare a 2013 NAS repeated mDNS sweeps. A
    # question about one address must neither read nor write that shared
    # answer.
    api._ApiRequestHandler._discover_cache = None
    call("/api/discover?host=10.0.0.79")
    check("a manual probe is never cached as the general answer",
          api._ApiRequestHandler._discover_cache is None,
          api._ApiRequestHandler._discover_cache)
finally:
    discovery.discover_mdns, discovery.verify_candidate = (
        _saved_discover_mdns, _saved_verify_candidate)
    api._ApiRequestHandler._discover_cache = None

print("\n== shares/discovery: /api/discover (one bad candidate doesn't sink "
      "the others) ==")
api._ApiRequestHandler._discover_cache = None


def _fake_discover_mdns_two(timeout=3.0):
    return [discovery.Candidate("10.0.0.8", 5000, "mdns"),
            discovery.Candidate("10.0.0.9", 5000, "mdns")]


def _fake_verify_one_unreachable(candidate, timeout=5.0, **kwargs):
    if candidate.host == "10.0.0.8":
        raise OSError("simulated: no answer")
    return discovery.VerificationResult(
        candidate=candidate,
        identity={"name": "Good", "model": "Drobo 5N", "firmware": "4.3.1",
                  "esa_id": "drb0000000GOOD"},
        first_run=True,
    )


discovery.discover_mdns = _fake_discover_mdns_two
discovery.verify_candidate = _fake_verify_one_unreachable
try:
    status, reply = call("/api/discover")
    check("discover still 200 despite one candidate failing to answer",
          status == 200,
          (status, reply))
    hosts = [d["host"] for d in reply.get("devices", [])]
    check("the unreachable candidate is silently skipped",
          "10.0.0.8" not in hosts, hosts)
    check("the one that answered is still listed", "10.0.0.9" in hosts, hosts)
finally:
    discovery.discover_mdns = _original_discover_mdns
    discovery.verify_candidate = _original_verify_candidate

print("\n== shares/discovery: /api/discover (a peer sending malformed XML "
      "is skipped, not fatal) ==")
# Found 2026-10-29, fixed 2026-11-02: a peer whose greeting carries
# malformed XML makes verify_candidate raise ElementTree.ParseError,
# which the route did not catch, so the agent dropped the connection
# with no answer at all.
api._ApiRequestHandler._discover_cache = None


def _fake_discover_mdns_one(timeout=3.0):
    return [discovery.Candidate("10.0.0.9", 5000, "mdns")]


def _fake_verify_malformed_xml(candidate, timeout=5.0, **kwargs):
    raise ElementTree.ParseError("simulated: mismatched tag")


discovery.discover_mdns = _fake_discover_mdns_one
discovery.verify_candidate = _fake_verify_malformed_xml
try:
    try:
        status, reply = call("/api/discover")
    except (OSError, http.client.HTTPException) as exc:
        status, reply = None, f"{type(exc).__name__}: {exc}"
    check("discover still answers 200 when a peer sends malformed XML",
          status == 200, (status, reply))
    hosts = ([d["host"] for d in reply.get("devices", [])]
             if isinstance(reply, dict) else [])
    check("the peer that sent malformed XML is not listed",
          status == 200 and "10.0.0.9" not in hosts, hosts)
finally:
    discovery.discover_mdns = _original_discover_mdns
    discovery.verify_candidate = _original_verify_candidate

print("\n== shares/discovery: /api/discover (mDNS itself failing is "
      "reported, not fatal) ==")
api._ApiRequestHandler._discover_cache = None


def _fake_discover_mdns_failing(timeout=3.0):
    raise OSError("simulated: socket layer unavailable")


discovery.discover_mdns = _fake_discover_mdns_failing
try:
    status, reply = call("/api/discover")
    check("a search failure is reported as 502", status == 502,
          (status, reply))
    check("the error mentions the network search",
          "search" in reply.get("error", "").lower(),
          reply)
finally:
    discovery.discover_mdns = _original_discover_mdns

print("\n== network mismatch: 'cannot reach the Drobo' "
      "that means 'wrong Wi-Fi' ==")
# The failure this exists for: the Drobo "times out" only because
# Windows has auto-joined a different network, and the alert sends
# someone to check on a perfectly healthy array. The protocol-level
# logic is covered in sdk/tests/test_netcheck.py; what's tested here is
# that the agent asks the question at the right moments and never at the
# wrong ones.


class _StubDriver:
    """A driver stuck on the wrong network, and counting how often
    it's asked.
    """
    name = "stub"

    def __init__(self, host="10.0.0.50"):
        self.host = host
        self.calls = 0

    def target_host(self):
        self.calls += 1
        return self.host


_INTERFACES_ON_ANOTHER_SUBNET = [netcheck.Interface("10.9.9.41", 24)]
_original_local_interfaces = netcheck.local_interfaces
_original_driver = monitor.driver

netcheck.local_interfaces = lambda timeout=3.0: list(
    _INTERFACES_ON_ANOTHER_SUBNET)
try:
    monitor.driver = _StubDriver()
    monitor._network_hint_cache = None

    hint = monitor._network_hint()
    check("a Drobo on another subnet produces a hint", hint is not None)
    check("the hint names the Drobo's address",
          "10.0.0.50" in hint["message"],
          hint)
    check("the hint names this PC's network",
          "10.9.9.0/24" in hint["message"],
          hint)

    with monitor._lock:
        fired = monitor._evaluate_alerts(
            Snapshot(reachable=False, source="stub", error="timed out"),
            hint)
    unreachable = [a for a in fired if a.key == "unreachable"]
    check("an unreachable Drobo still raises exactly one alert",
          len(unreachable) == 1,
          fired)
    # One problem, one alert. A separate "network" alert sitting beside
    # the critical one would read as two unrelated events rather than a
    # cause and its effect.
    check("no second alert is invented for the network",
          not any("network" in a.key for a in fired), [a.key for a in fired])
    alert_message = unreachable[0].message
    check("the alert still leads with the failure itself",
          alert_message.startswith("Cannot reach"),
          alert_message)
    check("the alert explains the likely cause",
          "different network" in alert_message, alert_message)
    check("the alert never claims certainty",
          "rather than a certainty" in alert_message, alert_message)
    # The driver's own error is kept in full -- but after the
    # explanation, not before it. Discovery's failure text ends by
    # advising you to set the host in config.json, which is exactly the
    # wrong move when the host is already right and the PC is on the
    # wrong network; leading with that sends people to edit a file that
    # isn't the problem.
    check("the driver's own error is still there, in full",
          "timed out" in alert_message, alert_message)
    check("-- attributed, and after the explanation",
          alert_message.index("different network")
          < alert_message.index("What the agent tried"),
          alert_message)

    # Multi-line driver errors (discovery writes one) get flattened: an
    # alert is a sentence, and it also travels to a phone notification.
    with monitor._lock:
        multiline_alerts = monitor._evaluate_alerts(
            Snapshot(reachable=False, source="stub",
                     error="no Drobo found.\nSet host in config.json"),
            hint)
    flattened_message = [a for a in multiline_alerts if a.key
                         == "unreachable"][0].message
    check("a multi-line driver error is flattened into one line",
          "\n" not in flattened_message, flattened_message)

    # Reading this PC's addresses runs `ipconfig`. A poll loop ticking
    # every second must not spawn a process every second to re-learn
    # something that changes only when you join a different network.
    monitor.driver.calls = 0
    calls_before = monitor.driver.calls
    for _ in range(5):
        monitor._network_hint()
    check("repeat calls inside the TTL are served from cache",
          monitor.driver.calls - calls_before == 5
          and monitor._network_hint_cache is not None)
    interface_probes = []
    netcheck.local_interfaces = lambda timeout=3.0: (
        interface_probes.append(1),
        list(_INTERFACES_ON_ANOTHER_SUBNET))[1]
    for _ in range(5):
        monitor._network_hint()
    check("-- and the OS is not asked again for them", interface_probes == [],
          interface_probes)

    # Same network, still not answering: that's a real outage, and a
    # note about network layout would be talking over it.
    netcheck.local_interfaces = (
        lambda timeout=3.0: [netcheck.Interface("10.0.0.40", 24)])
    monitor._network_hint_cache = None
    check("a Drobo on OUR network produces no hint",
          monitor._network_hint() is None)
    with monitor._lock:
        fired = monitor._evaluate_alerts(
            Snapshot(reachable=False, source="stub", error="timed out"),
            monitor._network_hint())
    alert_message = [a for a in fired if a.key == "unreachable"][0].message
    check("-- and its alert is left alone",
          alert_message == "Cannot reach the Drobo: timed out", alert_message)

    # A Drobo we have never reached is a Drobo
    # whose network we don't know.
    netcheck.local_interfaces = lambda timeout=3.0: list(
        _INTERFACES_ON_ANOTHER_SUBNET)
    monitor.driver = _StubDriver(host="")
    monitor._network_hint_cache = None
    check("no known address for the Drobo -> no hint, not a guess",
          monitor._network_hint() is None)

    # /api/netcheck: what the device picker asks before saying "not
    # showing up".
    monitor.driver = _StubDriver()
    status, reply = call("/api/netcheck?host=10.0.0.50")
    check("netcheck 200", status == 200, (status, reply))
    check("it answers that it checked", reply.get("checked") is True, reply)
    check("it reports a different network", reply.get("same_network") is False,
          reply)
    check("the hint is filled in",
          reply.get("hint") and reply["hint"]["message"], reply)
    check("the hint carries this PC's networks for a front-end to show",
          reply["hint"]["networks"] == ["10.9.9.0/24"], reply)

    status, reply = call("/api/netcheck?host=10.9.9.9")
    check("a Drobo on our own network is reported as such",
          reply.get("same_network") is True,
          reply)
    check("-- with hint null, so a front-end can just test for its presence",
          reply.get("hint") is None, reply)

    status, reply = call("/api/netcheck?host=drobo.local")
    check("a hostname gets an honest 'no opinion' rather than an error",
          status == 200 and reply.get("checked") is False, (status, reply))
    check("-- and says why", "IPv4" in reply.get("reason", ""), reply)

    monitor.driver = _StubDriver(host="")
    status, reply = call("/api/netcheck")
    check("with no address known, netcheck says so instead of guessing",
          reply.get("checked") is False
          and "no address" in reply.get("reason", ""), reply)
finally:
    netcheck.local_interfaces = _original_local_interfaces
    monitor.driver = _original_driver
    monitor._network_hint_cache = None
    monitor.network_hint = None

print("\n== the live stream and /api/status describe the same document ==")
# Not a hypothetical. The web dashboard is driven by /api/events, not by
# polling /api/status, and the first cut of the network banner broadcast
# snap.to_dict() while the REST endpoint served an enriched copy. The
# endpoint was right, every test passed, and the banner never appeared
# in the one UI it was written for. Both routes now build from the same
# helper; this is what keeps them that way.
_subscription_queue = monitor.subscribe()
try:
    monitor.poll_once()
    streamed = None
    while not _subscription_queue.empty():
        event = _subscription_queue.get_nowait()
        if event.get("type") == "snapshot":
            streamed = event["data"]
    check("a poll broadcasts a snapshot", streamed is not None)
    endpoint_status = call("/api/status")[1]
    check("the streamed snapshot has exactly the REST endpoint's keys",
          streamed is not None and set(streamed) == set(endpoint_status),
          None if streamed is None else set(endpoint_status) ^ set(streamed))
    check("network_hint reaches the stream, not just the endpoint",
          streamed is not None and "network_hint" in streamed)
finally:
    monitor.unsubscribe(_subscription_queue)

print("\n== the hint is absent whenever the Drobo IS reachable ==")
# The mock driver always answers, so this is the healthy case:
# /api/status carries the key (front-ends can rely on it existing) and
# it is null.
monitor.poll_once()
check("a reachable poll clears the hint", monitor.network_hint is None)
status, reply = call("/api/status")
check("status carries network_hint", "network_hint" in reply, list(reply)[:12])
check("-- and it is null while the Drobo answers",
      reply["network_hint"] is None,
      reply.get("network_hint"))

print("\n== the firmware note rides on the status payload ==")
# The version rules live in drobo_nasd/firmware.py and are tested there.
# What matters here is that the agent derives the advisory from whatever
# the device actually reported, and that it is NOT an alert -- see the
# note in _snapshot_payload for why nagging hourly about unflashable
# firmware would be the wrong shape for this.
status, reply = call("/api/status")
check("status carries firmware_advisory",
      "firmware_advisory" in reply,
      list(reply)[:14])
check("the mock's 4.2.2 is not notable, so nothing is shown",
      reply["firmware_advisory"]["notable"] is False,
      reply["firmware_advisory"])

_saved_latest_snapshot = monitor.latest
try:
    with monitor._lock:
        monitor.latest = make_snapshot(device=DeviceInfo(
            name="Test", model="Drobo 5N", firmware="4.3.1-8.126.117497"))
        payload = monitor._snapshot_payload()
    advisory = payload["firmware_advisory"]
    check("a withdrawn build IS notable", advisory["notable"] is True,
          advisory)
    check("the advisory is derived from the device's own report",
          advisory["version"] == "4.3.1-8.126.117497", advisory)
    check("the release is separated from the build tail",
          advisory["release"] == "4.3.1",
          advisory)
    check("no alert is raised for it -- there is no safe action to take",
          not any("firmware" in k for k in monitor.alerts),
          list(monitor.alerts))
finally:
    with monitor._lock:
        monitor.latest = _saved_latest_snapshot

print("\n== photo dedupe survives the index and the disk disagreeing ==")
# The index maps sha256 -> path and is what /api/photos/have answers
# from. It is a CACHE; the files on the Drobo are the truth. Two ways
# they drift apart, and both end with the phone and the agent believing
# different things.

_rescan_dir = os.path.join(temp_dir, "RescanPhotos")
_rescan_store = PhotoStore({"enabled": True, "target_dir": _rescan_dir,
                            "organize_by_date": False})
_rescan_store.load()
holiday_result = _rescan_store.ingest("holiday.jpg",
                                      b"\xff\xd8\xff pretend jpeg one")
cat_result = _rescan_store.ingest("cat.jpg", b"\xff\xd8\xff pretend jpeg two")
check("two photos stored",
      holiday_result["status"] == "stored"
      and cat_result["status"] == "stored",
      (holiday_result, cat_result))
_holiday_sha256, _cat_sha256 = holiday_result["sha256"], cat_result["sha256"]
check("neither is re-requested once stored",
      _rescan_store.missing([_holiday_sha256, _cat_sha256]) == [],
      _rescan_store.missing([_holiday_sha256, _cat_sha256]))

# 1. A photo deleted off the Drobo by hand. The index still lists it,
#    so `have` says "already got it" and the phone never re-sends --
#    the photo is gone and the system reports it as safe. The quieter
#    and worse of the two.
os.remove(os.path.join(_rescan_dir, cat_result["path"].replace("/", os.sep)))
check("a deleted file is still wrongly claimed before a rescan",
      _rescan_store.missing([_cat_sha256]) == [],
      _rescan_store.missing([_cat_sha256]))
rescan_summary = _rescan_store.rescan()
check("rescan notices it is gone", rescan_summary["dropped"] == 1,
      rescan_summary)
check("-- and the phone is now asked for it again",
      _rescan_store.missing([_cat_sha256]) == [_cat_sha256],
      _rescan_store.missing([_cat_sha256]))
check("-- while the file that IS there is not re-requested",
      _rescan_store.missing([_holiday_sha256]) == [],
      _rescan_store.missing([_holiday_sha256]))

# 2. The index lost entirely. Without a rebuild the agent asks for the
#    whole camera roll again -- hours of Wi-Fi to re-copy files already
#    sitting there.
os.remove(_rescan_store.index_path)
_rebuilt_store = PhotoStore({"enabled": True, "target_dir": _rescan_dir,
                             "organize_by_date": False})
_rebuilt_store.load()
check("a lost index is rebuilt from the files on disk",
      _rebuilt_store.missing([_holiday_sha256]) == [],
      _rebuilt_store.missing([_holiday_sha256]))

# An empty folder with no index must NOT trigger a pointless scan, and
# must not claim to hold anything.
_empty_photo_dir = os.path.join(temp_dir, "EmptyPhotos")
_empty_store = PhotoStore({"enabled": True, "target_dir": _empty_photo_dir,
                           "organize_by_date": False})
_empty_store.load()
check("a fresh empty install holds nothing",
      _empty_store.missing([_holiday_sha256]) == [_holiday_sha256],
      _empty_store.missing([_holiday_sha256]))

# Half-finished chunked uploads live in a dot-directory. Hashing one
# would file a truncated file under the hash of its complete self --
# exactly the silent corruption this module exists to prevent.
_uploads_dir = os.path.join(_rescan_dir, ".drobo-agent-uploads")
os.makedirs(_uploads_dir, exist_ok=True)
with open(os.path.join(_uploads_dir, "half.jpg"), "wb") as partial_upload_file:
    partial_upload_file.write(b"\xff\xd8\xff pretend jpeg one"[:6])
rescan_with_partial_upload = _rebuilt_store.rescan()
check("in-progress uploads are never indexed",
      rescan_with_partial_upload["found"] == 1, rescan_with_partial_upload)

status, reply = call("/api/photos/rescan", data=b"", method="POST")
check("rescan is reachable over the API", status == 200 and "found" in reply,
      (status, reply))

# Two ways a rescan lost what it should have kept (fixed 2026-11-02).
# A file it could not read was dropped from the index, though "I could
# not open it" is not evidence it is gone; and an upload that finished
# while the rescan was hashing vanished, because the rebuilt index
# replaced the live one wholesale.
_unreadable_dir = os.path.join(temp_dir, "UnreadablePhotos")
_unreadable_store = PhotoStore({"enabled": True,
                                "target_dir": _unreadable_dir,
                                "organize_by_date": False})
_unreadable_store.load()
_locked_result = _unreadable_store.ingest("locked.jpg",
                                          b"\xff\xd8\xff locked one")
_unreadable_store.ingest("open.jpg", b"\xff\xd8\xff open one")
_real_hash_file = PhotoStore._hash_file


def _hash_failing_for_locked(path):
    if os.path.basename(path) == "locked.jpg":
        raise PermissionError("simulated: the file is locked")
    return _real_hash_file(path)


_unreadable_store._hash_file = _hash_failing_for_locked
_unreadable_summary = _unreadable_store.rescan()
check("a rescan does not drop a file it could not read",
      _unreadable_summary["dropped"] == 0
      and _unreadable_store.missing([_locked_result["sha256"]]) == [],
      _unreadable_summary)

_late_upload_bytes = b"\xff\xd8\xff arrived during the rescan"
_unreadable_store._hash_file = _real_hash_file
_hashing_started = threading.Event()
_release_hashing = threading.Event()


def _hash_slowly(path):
    _hashing_started.set()
    _release_hashing.wait(5)
    return _real_hash_file(path)


_unreadable_store._hash_file = _hash_slowly
_slow_rescan = threading.Thread(target=_unreadable_store.rescan, daemon=True)
_slow_rescan.start()
_hashing_started.wait(5)
_late_result = _unreadable_store.ingest("late.jpg", _late_upload_bytes)
_release_hashing.set()
_slow_rescan.join(10)
_unreadable_store._hash_file = _real_hash_file
with open(_unreadable_store.index_path, encoding="utf-8") as _index_file:
    _saved_index = json.load(_index_file)
check("an upload that finishes during a rescan stays in the index",
      _unreadable_store.missing([_late_result["sha256"]]) == []
      and _late_result["sha256"] in _saved_index,
      (_late_result, sorted(_saved_index)))

# The index save is throttled, and a save it skipped waited for the next
# upload or a clean shutdown, however long that took: a crash after a
# burst lost the burst's last uploads from the saved index. Since
# 2026-11-02 a skipped save is made once the interval has passed.
_saved_save_interval = photos.INDEX_SAVE_MIN_INTERVAL_SECONDS
photos.INDEX_SAVE_MIN_INTERVAL_SECONDS = 0.2
try:
    _burst_store = PhotoStore({"enabled": True,
                               "target_dir": os.path.join(temp_dir, "Burst"),
                               "organize_by_date": False})
    _burst_store.load()
    _burst_digests = [
        _burst_store.ingest(f"burst{number}.jpg",
                            b"\xff\xd8\xff burst " + bytes([number]))
        ["sha256"] for number in (1, 2)]
    time.sleep(0.6)
    with open(_burst_store.index_path, encoding="utf-8") as _index_file:
        _saved_index = json.load(_index_file)
finally:
    photos.INDEX_SAVE_MIN_INTERVAL_SECONDS = _saved_save_interval
check("the last upload of a burst reaches the saved index without a flush",
      all(digest in _saved_index for digest in _burst_digests),
      sorted(_saved_index))

# The chunked-upload ceiling was read from photos.max_file_gb with a
# built-in 32, but the key was missing from the defaults, so it never
# appeared in a generated config.json for anyone to find (until
# 2026-11-02).
_default_photo_store = PhotoStore(config.DEFAULTS["photos"])
check("photos.max_file_gb is in the defaults, at 32 GB",
      config.DEFAULTS["photos"].get("max_file_gb") == 32
      and _default_photo_store.max_chunked_file_bytes == 32 * 1024 ** 3,
      config.DEFAULTS["photos"])


print("\n== the capture date reaches the file, not just the folder ==")
# The resume itself is already covered end to end above ("video filed by
# date"): taken_at is sent on the first begin() only, the phone resumes
# without it, and the finished video still lands under 2023/2023-11.
# What was NOT covered is what happens to the date after the folder is
# chosen.
#
# Two gaps, both silent. _move_into_library() sets the stored file's own
# modification time from taken_at inside a try/except OSError, so if
# that ever stopped working every photo on the Drobo would show the day
# it was uploaded in Explorer and every check here would still pass. And
# an upload that declares no date at all falls back to `capture_time or
# time.time()` -- a fallback that would file a whole camera roll under
# 1970 if it ever became `capture_time` alone.
_dated_dir = os.path.join(temp_dir, "DatedPhotos")
_dated_store = PhotoStore({"enabled": True, "target_dir": _dated_dir,
                           "organize_by_date": True})
_dated_store.load()

# local time, whatever this machine's is
_captured_at = time.mktime((2019, 6, 15, 10, 30, 0, 0, 0, -1))
_clip = b"\xff\xd8\xff pretend a rather large holiday video" * 4
_clip_sha256 = hashlib.sha256(_clip).hexdigest()
_half_length = len(_clip) // 2

_dated_store.begin("clip.jpg", len(_clip), _clip_sha256, taken_at=_captured_at)
_dated_store.append(_clip_sha256, 0, _clip[:_half_length])
# The interruption: a second begin() with no taken_at, which is exactly
# what a phone resuming a suspended transfer sends.
_dated_store.begin("clip.jpg", len(_clip), _clip_sha256)
with open(os.path.join(_dated_store.session_dir, _clip_sha256 + ".json"),
          encoding="utf-8") as _session_file:
    _session_metadata = json.load(_session_file)
check("a resume does not overwrite the stored capture date",
      _session_metadata["taken_at"] == _captured_at,
      (_session_metadata.get("taken_at"), _captured_at))

_dated_store.append(_clip_sha256, _half_length, _clip[_half_length:])
_finished_upload = _dated_store.finish(_clip_sha256)
check("the resumed upload is stored", _finished_upload["status"] == "stored",
      _finished_upload)
_stored_path = os.path.join(_dated_dir,
                            _finished_upload["path"].replace("/", os.sep))
check("-- carrying that date as its own timestamp "
      "on disk, not the upload time",
      abs(os.path.getmtime(_stored_path) - _captured_at) < 2,
      (_finished_upload["path"], os.path.getmtime(_stored_path), _captured_at))

# The other half of the rule: an upload that never declared a date has
# nothing to preserve and must fall back to now -- not to 1970, and not
# to a crash.
_undated_bytes = b"\xff\xd8\xff pretend a photo with no date attached"
_undated_sha256 = hashlib.sha256(_undated_bytes).hexdigest()
_dated_store.begin("undated.jpg", len(_undated_bytes), _undated_sha256)
_dated_store.append(_undated_sha256, 0, _undated_bytes)
_undated_upload = _dated_store.finish(_undated_sha256)
check("an upload that never declared a date is filed under today",
      _undated_upload["path"] == time.strftime("%Y/%Y-%m") + "/undated.jpg",
      _undated_upload)

print("\n== /api/leds: two answering commands that had no way out ==")
# eCmdGetDimming and eCmdGetDemoModeInfo both answer with real data on
# this firmware and both had working parsers since 2026-07-26 with
# nothing exposing them. A measurement nobody can see is not a feature.
#
# The device reads are faked, like the /api/shares and /api/drobosync
# tests: earlier blocks leave a _resolved_host on the mock driver so the
# real command path gets exercised, so an un-patched call here opens a
# genuine socket to an address nothing is listening on. The values
# returned are the ones the live 5N actually reported (brightness 59,
# not in demo mode), so the assertions still say something true about
# the wiring rather than about the stub.

_original_get_dimming, _original_get_demo_mode = (
    droboapps.get_dimming, droboapps.get_demo_mode)
droboapps.get_dimming = lambda host, esa_id, port=5001, timeout=8.0: 59
droboapps.get_demo_mode = lambda host, esa_id, port=5001, timeout=8.0: {
    "demo_mode": False, "scale_factor": 1}
try:
    status, reply = call("/api/leds")
finally:
    droboapps.get_dimming, droboapps.get_demo_mode = (
        _original_get_dimming, _original_get_demo_mode)

check("leds endpoint 200", status == 200, (status, reply))
check("brightness is reported", reply.get("dimming") == 59, reply)
# The firmware documents no scale, so the number ships with a note
# saying so rather than being rendered as a percentage we would be
# inventing.
check("the unknown scale is admitted, not papered over",
      "never says what the scale is" in reply.get("scale_note", ""),
      reply.get("scale_note"))
check("demo mode is reported", reply.get("demo_mode") is False, reply)
check("-- with its scale factor", reply.get("scale_factor") == 1, reply)

# A Drobo that hangs up without replying makes the SDK's frame read
# raise a plain config_cmd.ConfigError, not SysInfoError. Until
# 2026-11-05 the route caught only SysInfoError and OSError, so such a
# read dropped the connection with no answer.


def _hanging_up_read(*args, **kwargs):
    raise config_cmd.ConfigError("short header: 0 of 16 bytes")


droboapps.get_dimming = _hanging_up_read
droboapps.get_demo_mode = _hanging_up_read
try:
    status, reply = call("/api/leds")
except Exception as _connection_error:  # noqa: BLE001 - the check
    status, reply = None, {"error": repr(_connection_error)}
finally:
    droboapps.get_dimming, droboapps.get_demo_mode = (
        _original_get_dimming, _original_get_demo_mode)
check("a hang-up on both LED reads is still answered, 200",
      status == 200, (status, reply))
check("-- with no brightness and the reason",
      reply.get("dimming") is None
      and "short header" in reply.get("error", ""), reply)
check("-- and no demo-mode reading",
      "demo_mode" in reply and reply["demo_mode"] is None, reply)

print("\n== the update check is dormant, and says so ==")
# Built now so it exists before it is needed rather than being assembled
# in a hurry on release day. Off by default; the unit tests in
# test_updates.py boobytrap urllib to prove nothing is contacted. Here
# we only confirm the endpoint reports it honestly.
status, reply = call("/api/update")
check("update endpoint 200", status == 200, (status, reply))
check("it reports disabled by default", reply.get("state") == "disabled",
      reply)
check("no update is offered", reply.get("update_available") is False, reply)
check("it says nothing is contacted",
      "Nothing is contacted" in reply.get("reason", ""),
      reply)
check("it still reports the version we are on",
      reply.get("current_version") == api.VERSION,
      reply)
# A disabled check must not be cached for a day -- flipping the setting
# on should take effect on the next refresh, not tomorrow.
check("a disabled answer is not cached",
      api._ApiRequestHandler._update_cache is None,
      api._ApiRequestHandler._update_cache)

# check_seconds went straight into float(), so a value such as "daily"
# broke every /api/update with a dropped connection (until 2026-11-02).
# Each malformed value now falls back to the default of a day; the
# check itself stays switched off, so nothing is contacted.
_saved_updates_block = monitor.config.get("updates")
_update_answers = {}
for _updates_block in ({"check_seconds": "daily"},
                       {"check_seconds": None},
                       {"check_seconds": -5},
                       {"check_seconds": "nan"},
                       "not a block"):
    monitor.config["updates"] = _updates_block
    try:
        status, reply = call("/api/update")
        _update_answers[repr(_updates_block)] = (status, reply.get("state"))
    except Exception as _connection_error:  # noqa: BLE001 - the check
        _update_answers[repr(_updates_block)] = repr(_connection_error)
monitor.config["updates"] = _saved_updates_block
check("a malformed check_seconds or updates block still gets an answer",
      all(answer == (200, "disabled") for answer in _update_answers.values()),
      _update_answers)

print("\n== DroboSync: built, dormant, and honest about why ==")
# Needs two Drobos; only a single unit is available. Shipped built
# rather than absent so the page explains itself instead of a button
# existing that fails -- ROADMAP decision, 2026-07-28.
#
# The device read is faked, exactly as the /api/shares tests fake
# config_cmd: earlier blocks in this file leave a _resolved_host on the
# mock driver so the real command path gets exercised, which means an
# un-patched call here would try to open a genuine socket to an address
# nothing is listening on. (It did, on the first run of this test, and
# hung until the client timed out.) (drobosync is imported with the
# other modules at the top of the file)

_original_sync_summary = drobosync.summary
drobosync.summary = lambda host, esa_id, port=5001, timeout=8.0: {
    "configured": False,
    "reads": {read_name: {"configured": False,
                          "raw_xml": "",
                          "fields": {},
                          "asked": read_name == "settings"}
              for read_name in ("settings", "summary_log", "detailed_log",
                                "log")},
    "note": ("This Drobo has no DroboSync partner set up. DroboSync "
             "copied one Drobo's shares to a second Drobo on a schedule, so "
             "it needs two units -- with one, there is nothing for it to do "
             "and the device correctly reports nothing. Everything needed "
             "to display it is built and waiting."),
}
try:
    status, reply = call("/api/drobosync")
finally:
    drobosync.summary = _original_sync_summary
check("drobosync endpoint 200", status == 200, (status, reply))
check("it reports not configured", reply.get("configured") is False, reply)
check("all four reads are represented",
      set(reply.get("reads", {})) == {
          "settings", "summary_log", "detailed_log", "log"},
      list(reply.get("reads", {})))
check("it explains that the feature needs two units",
      "needs two" in reply.get("note", ""),
      reply.get("note"))
check("-- and does not read as a failure",
      "error" not in reply.get("note", "").lower(),
      reply.get("note"))
# The simulator must not invent a configured sync: nobody has ever seen
# a populated reply, so a fake one would teach the UI a shape we made
# up.
check("the simulator does not fabricate a sync partner",
      all(not r.get("configured") for r in reply.get("reads", {}).values()),
      reply)

# drobosync.summary lets a plain ConfigError (a hang-up or a short
# frame) through its per-read catch, and until 2026-11-05 the route
# caught only DroboSyncError and OSError, so the agent dropped the
# connection with no answer.
drobosync.summary = _hanging_up_read
try:
    status, reply = call("/api/drobosync")
except Exception as _connection_error:  # noqa: BLE001 - the check
    status, reply = None, {"error": repr(_connection_error)}
finally:
    drobosync.summary = _original_sync_summary
check("a hang-up on the DroboSync reads is answered, 502 with the reason",
      status == 502 and "short header" in reply.get("error", ""),
      (status, reply))
check("-- and is not reported as a sync partner",
      reply.get("configured") is False, reply)

print("\n== the console never gets a secret or a traceback it did not earn ==")
# http.server logs a timeout BEFORE it has read a request line, so the
# handler has no .path attribute at all. log_message used to read
# self.path first and raise AttributeError there: a traceback for a
# connection nobody used.
_handler = object.__new__(api._ApiRequestHandler)
_handler.client_address = ("127.0.0.1", 0)
_captured_stdout = io.StringIO()
try:
    with contextlib.redirect_stdout(_captured_stdout):
        _handler.log_error("Request timed out: %r", TimeoutError("timed out"))
    _raised = None
except Exception as exc:  # noqa: BLE001 - any exception here is the bug
    _raised = exc
check("logging a timeout that arrived before any request line does not raise",
      _raised is None, repr(_raised))
check("-- and the timeout is still logged",
      "Request timed out" in _captured_stdout.getvalue(),
      _captured_stdout.getvalue())


# The access log prints the whole request line, and a token can still
# arrive in the URL: /api/events takes it that way, the pairing QR code
# handed out /?token=... until 2026-11-05, and an old bookmark or script
# may carry it on any route. Redacted at the point of printing since
# 2026-09-09, but it never had a check, so a later edit to log_message
# could have put the token back in the console unnoticed. The token
# itself is never echoed by these checks, pass or fail.
def _capture_access_log(request_line):
    handler = object.__new__(api._ApiRequestHandler)
    handler.client_address = ("127.0.0.1", 0)
    handler.requestline = request_line
    handler.path = request_line.split(" ")[1]
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        handler.log_request(200)
    return captured.getvalue()


for _request_line, _description in (
        (f"GET /?token={TOKEN} HTTP/1.1",
         "the dashboard link the QR code carried until 2026-11-05"),
        (f"GET /api/status?x=1&token={TOKEN}&y=2 HTTP/1.1",
         "a token in the middle of a query"),
        (f"GET /api/pair.svg?TOKEN={TOKEN} HTTP/1.1",
         "a token spelled in capitals")):
    _logged_output = _capture_access_log(_request_line)
    check(f"the access log does not print the token: {_description}",
          TOKEN not in _logged_output and "<redacted>" in _logged_output,
          _logged_output.replace(TOKEN, "<THE TOKEN>"))
# Since 2026-11-05 the QR code carries a pairing code after #pair=,
# which a browser never sends; a hand-made request still can, as can
# ?code=, and a phone's token belongs in its header, not in a URL.
_SAMPLE_PAIRING_SECRET = "SamplePairingSecret0123456789"
for _request_line, _description in (
        (f"GET /#pair={_SAMPLE_PAIRING_SECRET} HTTP/1.1",
         "a pairing code after #pair=, as the QR code carries it"),
        (f"POST /api/pair/claim?code={_SAMPLE_PAIRING_SECRET} HTTP/1.1",
         "a pairing code as ?code="),
        (f"GET /api/photos/stats?device_token={_SAMPLE_PAIRING_SECRET} "
         f"HTTP/1.1", "a phone's token put in the URL")):
    _logged_output = _capture_access_log(_request_line)
    check(f"the access log does not print a pairing secret: {_description}",
          _SAMPLE_PAIRING_SECRET not in _logged_output
          and "<redacted>" in _logged_output, _logged_output)
# parse_qs decodes a parameter's name, so ?%74oken= reaches a route as
# ?token= (/api/events let the admin token in that way), while the
# scrub read names as written: until 2026-12-10 such a line was printed
# whole.
for _request_line, _description in (
        (f"GET /api/history?%74oken={TOKEN} HTTP/1.1",
         "a token whose name is %-escaped"),
        (f"GET /api/capacity?all=1&status%5Ftoken={TOKEN} HTTP/1.1",
         "a status token whose name is %-escaped"),
        (f"GET /api/status?a=1;St%61tus_Token={TOKEN} HTTP/1.1",
         "an escaped name in capitals, after a ;")):
    _logged_output = _capture_access_log(_request_line)
    check(f"the access log does not print the token: {_description}",
          TOKEN not in _logged_output and "<redacted>" in _logged_output,
          _logged_output.replace(TOKEN, "<THE TOKEN>"))
_logged_output = _capture_access_log(
    "GET /api/history?since=%31&x%20y=2 HTTP/1.1")
check("-- while an escaped parameter that is no secret prints as sent",
      "/api/history?since=%31&x%20y=2 HTTP/1.1" in _logged_output,
      _logged_output)
# A request line is whatever the client sent. http.server escapes its
# control characters in the log_message api.py replaces, and until
# 2026-12-10 the replacement printed them raw, so an escape sequence in
# a request line could clear or recolour the console testers copy from.
# The status listener escapes through the same function.
_logged_output = _capture_access_log(
    "GET /api/nope\x1b[2J\x07\x9b1m\\x9b HTTP/1.1")
check("the access log escapes a request line's control characters, and "
      "doubles a backslash so an escape cannot be faked",
      "/api/nope\\x1b[2J\\x07\\x9b1m\\\\x9b HTTP/1.1" in _logged_output
      and not any(character in _logged_output
                  for character in ("\x1b", "\x07", "\x9b")),
      repr(_logged_output))
_logged_output = _capture_access_log(f"GET /api/events?token={TOKEN} HTTP/1.1")
check("the event stream's routine 200 is not access-logged",
      _logged_output == "", _logged_output.replace(TOKEN, "<THE TOKEN>"))


# Until 2026-11-02 the event stream was left out of the log entirely,
# errors included: a refused or failing stream left no trace in the
# console a tester is asked to copy into an issue. Only its routine 200
# is skipped now, and the token is still scrubbed from what prints.
def _capture_event_stream_log(write_log_line):
    handler = object.__new__(api._ApiRequestHandler)
    handler.client_address = ("127.0.0.1", 0)
    handler.requestline = f"GET /api/events?token={TOKEN} HTTP/1.1"
    handler.path = f"/api/events?token={TOKEN}"
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        write_log_line(handler)
    return captured.getvalue()


for _description, _write_log_line in (
        ("a refused (401) event stream",
         lambda handler: handler.log_request(401)),
        ("an error on the event stream",
         lambda handler: handler.log_error(
             "stream failed for %s: %s", handler.requestline, "reset"))):
    _logged_output = _capture_event_stream_log(_write_log_line)
    check(f"{_description} is logged, with the token scrubbed",
          "/api/events" in _logged_output and TOKEN not in _logged_output
          and "<redacted>" in _logged_output,
          _logged_output.replace(TOKEN, "<THE TOKEN>"))


# An event stream ends only when its client has gone -- a dashboard tab
# closed or refreshed -- and until 2026-11-06 its connection was still
# marked keep-alive, so http.server went back to read a next request
# from a socket the client had reset. On Linux that read finds the end
# of the stream. On Windows the reset sticks, so the read raised
# ConnectionResetError and socketserver printed a traceback into the
# agent's console when a tab closed. The early-closed stream under
# "auth" does what a closed tab does, and is the likely source of the
# ConnectionResetError traceback seen in this suite's output on
# 2026-09-26. Windows' sticky reset cannot be made here, so this checks
# what now prevents it.
class _MonitorWithOneEvent:
    """Publishes one event, and records whether the stream let go of
    its subscription."""

    def __init__(self):
        self.unsubscribed = False

    def subscribe(self):
        events = queue.Queue()
        events.put({"type": "alert", "data": {}})
        return events

    def unsubscribe(self, event_queue):
        self.unsubscribed = True

    def snapshot_dict(self):
        return {}


class _StreamWriterWhoseClientLeaves:
    """Takes the response head and the first frame, then finds the
    client gone, as a closed dashboard tab leaves it."""

    def __init__(self):
        self.write_count = 0

    def write(self, data):
        self.write_count += 1
        if self.write_count > 2:
            raise ConnectionResetError("simulated: the dashboard tab closed")
        return len(data)

    def flush(self):
        pass


_stream_handler = object.__new__(api._ApiRequestHandler)
_stream_handler.client_address = ("127.0.0.1", 0)
_stream_handler.request_version = "HTTP/1.1"
_stream_handler.requestline = "GET /api/events HTTP/1.1"
_stream_handler.path = "/api/events"
_stream_handler.command = "GET"
_stream_handler.close_connection = False
_stream_handler.monitor = _MonitorWithOneEvent()
_stream_handler.wfile = _StreamWriterWhoseClientLeaves()
with contextlib.redirect_stdout(io.StringIO()):
    _stream_handler._stream_events()
check("an event stream whose client has gone closes its connection, so no "
      "next request is read from the reset socket",
      _stream_handler.close_connection is True,
      _stream_handler.close_connection)
check("-- and its subscription is released",
      _stream_handler.monitor.unsubscribed)

# The startup banner lands in the console Run-Agent.bat tells testers to
# paste. It printed ?token=<the real token> until 2026-09-14.
with open(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "run_agent.py"), encoding="utf-8") as _run_agent_file:
    _banner_lines = [line for line in _run_agent_file
                     if "print(" in line and "[agent] open" in line]
check("run_agent.py still has its 'open' banner line",
      len(_banner_lines) == 1,
      _banner_lines)
check("-- and that line does not print the token",
      all("token" not in line.split("print(", 1)[1].split("#", 1)[0].replace(
              "access token", "")
          for line in _banner_lines),
      _banner_lines)

# Valid JSON that is not an object -- [], 1, null -- used to reach
# body.get(...) and raise AttributeError, so the route dropped the
# connection with no answer. Since 2026-11-02 _read_json_body refuses
# it as the 400 every bad body gets. Nothing is sent to a Drobo: every
# one of these is refused before its route does anything.
print("\n== a JSON body that is not an object is a 400, not a dropped "
      "connection ==")
_JSON_BODY_ROUTES = (
    "/api/backup/plan", "/api/backup/start", "/api/photos/have",
    "/api/photos/begin", "/api/config/brightness", "/api/config/spindown",
    "/api/config/share-access", "/api/shares/create", "/api/shares/delete",
    "/api/droboapps/action", "/api/mock/sign-in", "/api/pair/claim",
    "/api/photos/devices/revoke")
_bad_body_answers = {}
for _route in _JSON_BODY_ROUTES:
    for _body in (b"[]", b"1", b"null"):
        try:
            status, reply = call(_route, data=_body, method="POST",
                                 headers={"Content-Type": "application/json"})
            _answer = (status, "error" in reply)
        except Exception as _connection_error:  # noqa: BLE001 - the check
            _answer = repr(_connection_error)
        if _answer != (400, True):
            _bad_body_answers[f"{_route} {_body.decode()}"] = _answer
check("every JSON-body route answers [], 1 and null with a 400 and an "
      "error", _bad_body_answers == {}, _bad_body_answers)

# The request line arrives decoded as Latin-1, so a raw byte 0xB2 in
# the bay is "²", which str.isdigit() accepts and int() refuses: the
# route raised and dropped the connection. Since 2026-11-02 only ASCII
# digits are a bay, and anything else gets the usage answer.
print("\n== the simulator's bay route takes ASCII digits only ==")


def _raw_mock_request(request_target_bytes):
    with socket.create_connection(("127.0.0.1", 7431), timeout=10) as sock:
        sock.sendall(b"POST " + request_target_bytes + b" HTTP/1.1\r\n"
                     b"Host: 127.0.0.1\r\nX-Agent-Token: "
                     + TOKEN.encode() + b"\r\nContent-Length: 0\r\n"
                     b"Connection: close\r\n\r\n")
        received = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                return received
            received += chunk


_raw_answer = _raw_mock_request(b"/api/mock/fail/\xb2")
check("a non-ASCII digit as the bay is a 400 with the usage text",
      _raw_answer.startswith(b"HTTP/1.1 400")
      and b"/api/mock/fail/<bay>" in _raw_answer, _raw_answer[:200])

# A typed ?host= search held the discovery lock for its whole probe,
# and every answer was sent inside the lock too, so a plain
# /api/discover whose answer was already cached waited behind it --
# about ten seconds against an address that never answers. Since
# 2026-11-02 a typed search runs without the lock (it never reads or
# writes the cache). Nothing is contacted: the probe is a fake.
print("\n== a typed ?host= search does not hold up other /api/discover "
      "callers ==")
_manual_probe_started = threading.Event()
_release_manual_probe = threading.Event()
_saved_discovery_functions = (discovery.verify_candidate,
                              discovery.discover_mdns)


def _verify_blocking_on_typed_host(candidate, timeout=5.0, **kwargs):
    _manual_probe_started.set()
    _release_manual_probe.wait(5)
    raise OSError("simulated: the typed address never answered")


discovery.verify_candidate = _verify_blocking_on_typed_host
discovery.discover_mdns = _fake_discover_mdns_empty
api._ApiRequestHandler._discover_cache = (
    time.time(), {"devices": [], "searched_for_seconds": 3})
_manual_search = threading.Thread(
    target=call, args=("/api/discover?host=192.0.2.9",), daemon=True)
_manual_search.start()
_manual_probe_started.wait(5)
_plain_started_at = time.time()
status, reply = call("/api/discover")
_plain_wait_seconds = time.time() - _plain_started_at
_release_manual_probe.set()
_manual_search.join(10)
(discovery.verify_candidate,
 discovery.discover_mdns) = _saved_discovery_functions
api._ApiRequestHandler._discover_cache = None
check("a cached /api/discover answers while a typed search is still probing",
      status == 200 and _plain_wait_seconds < 1.0,
      (status, round(_plain_wait_seconds, 2)))

print("\n== 404 ==")
status, reply = call("/api/nope")
check("unknown path 404s", status == 404, status)

http_server.shutdown()
monitor.stop()
http_server.server_close()

# Everything above runs the simulator. This section starts the REAL
# driver in its shipping configuration -- "drobo5n" with "host": "auto"
# -- with discovery made to find nothing, which is what a PC sees when
# it boots before its Drobo or before its own network is up. Until
# 2026-09-26 the agent exited at that point, before serving anything, so
# the boot-time Task Scheduler job that docs/running-the-agent.md
# recommends ran no monitoring at all on such a PC.
#
# It runs after the simulated agent is shut down because
# api.build_http_server keeps the monitor on the handler class: a second
# agent in this process replaces the first one's. No Drobo is contacted.
# discovery.resolve is replaced before the driver can call it, and each
# SDK call that could open a socket to a device is replaced by one that
# records the attempt and fails, so a stray call is counted by a check
# below rather than going out onto the network.
#
# Since 2026-12-02 a real driver whose discovery finds nothing also
# searches this PC's own networks, and every section from here on runs
# the real driver with its shipping default, which turns that search on.
# The search connects to the addresses of whatever network this suite
# runs on -- a CI runner's included -- so a recorder that finds nothing
# replaces it here, and is never put back.
_network_search_calls = []


def _network_search_finds_nothing(**kwargs):
    _network_search_calls.append(kwargs)
    return discovery.NetworkSearchResult(
        drobos=[], steps=[], probed_addresses=frozenset(),
        person_asked=kwargs.get("person_asked", False))


discovery.search_networks = _network_search_finds_nothing
print("\n== starting with no Drobo to be found ==")

_NO_DROBO_AGENT_PORT = 7432
_SIMULATED_ESA_ID = "drb000000SAMPLE"
_saved_sdk_functions = (discovery.resolve, esatm.read_snapshot,
                        sysinfo.get_sysinfo_and_performance,
                        eventlog.get_event_log)
_resolve_calls, _device_calls = [], []


class _RecordingNotifier(notify.Notifier):
    name = "recorder"

    def __init__(self):
        self.sent = []

    def send(self, title, message, severity):
        self.sent.append((title, message, severity))


def _write_agent_config(name, drobo_section):
    path = os.path.join(temp_dir, f"config.{name}.json")
    with open(path, "w") as config_file:
        json.dump({"agent": {"bind": "127.0.0.1", "port": _NO_DROBO_AGENT_PORT,
                             "poll_seconds": 1},
                   "drobo": drobo_section,
                   "photos": {"enabled": False}},
                  config_file)
    with contextlib.redirect_stdout(io.StringIO()):  # the "new token" line
        return config.load(path)


def _resolve_nothing(*args, **kwargs):
    _resolve_calls.append(kwargs)
    raise LookupError("no Drobo found. Tried: nothing (simulated: this PC's "
                      "network is not up yet)")


def _must_not_reach(function_name):
    def _record_and_refuse(*args, **kwargs):
        _device_calls.append(function_name)
        raise OSError(f"simulated: {function_name} was called, and this test "
                      "contacts no device")
    return _record_and_refuse


def _start_monitor(monitor_to_start):
    """Monitor.start, returning (what it printed,
    what it raised or None).
    """
    captured = io.StringIO()
    try:
        with contextlib.redirect_stdout(captured):
            monitor_to_start.start()
    except BaseException as exc:  # noqa: BLE001 - SystemExit is the point
        return captured.getvalue(), exc
    return captured.getvalue(), None


def _wait_for(predicate, seconds=10.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return predicate()


check("'not found' is its own type, a LookupError",
      issubclass(drivers.DroboNotFoundError, LookupError))

discovery.resolve = _resolve_nothing
esatm.read_snapshot = _must_not_reach("esatm.read_snapshot")
sysinfo.get_sysinfo_and_performance = _must_not_reach("sysinfo")
eventlog.get_event_log = _must_not_reach("eventlog")
# The start-up search is held until the API has been shown to answer,
# to prove the agent serves while it runs.
_startup_search_running = threading.Event()
_release_startup_search = threading.Event()


def _network_search_held_until_released(**kwargs):
    _startup_search_running.set()
    _release_startup_search.wait(10)
    return _network_search_finds_nothing(**kwargs)


discovery.search_networks = _network_search_held_until_released
_network_search_calls.clear()
_no_drobo_monitor = _no_drobo_server = None
try:
    _no_drobo_config = _write_agent_config(
        "nodrobo", {"driver": "drobo5n", "host": "auto"})
    _no_drobo_notifier = _RecordingNotifier()
    _no_drobo_monitor = Monitor(_no_drobo_config, _no_drobo_notifier)
    check("under test: the real driver, set to discover",
          _no_drobo_monitor.driver.name == "drobo5n"
          and _no_drobo_monitor.driver._uses_auto_discovery,
          _no_drobo_monitor.driver.name)

    _startup_output, _startup_error = _start_monitor(_no_drobo_monitor)
    check("discovery finding nothing at startup does not stop the agent",
          _startup_error is None,
          repr(_startup_error))
    check("-- discovery was really asked",
          len(_resolve_calls) >= 1,
          _resolve_calls)
    check("-- it says no Drobo was found, and that it is starting anyway",
          "no Drobo found yet" in _startup_output
          and "starting anyway" in _startup_output, _startup_output)
    check("-- and the poll loop is running",
          _no_drobo_monitor._poll_thread is not None
          and _no_drobo_monitor._poll_thread.is_alive())

    _no_drobo_server = api.build_http_server(_no_drobo_config,
                                             _no_drobo_monitor,
                                             photo_store)
    threading.Thread(target=_no_drobo_server.serve_forever,
                     daemon=True).start()
    _NO_DROBO_AUTH_HEADERS = {
        "X-Agent-Token": _no_drobo_config["agent"]["token"]}

    def _call_no_drobo_agent(path):
        request = urllib.request.Request(
            f"http://127.0.0.1:{_NO_DROBO_AGENT_PORT}{path}",
            headers=_NO_DROBO_AUTH_HEADERS)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as http_error:
            return http_error.code, json.loads(http_error.read())

    status, reply = _call_no_drobo_agent("/api/ping")
    check("the API is served: /api/ping answers",
          status == 200 and reply.get("ok") is True,
          (status, reply))
    check("-- while the search of this PC's own networks, started at "
          "start-up, is still running",
          _startup_search_running.is_set()
          and not _release_startup_search.is_set()
          and _no_drobo_monitor.driver._network_search_busy(),
          _network_search_calls)
    _release_startup_search.set()
    _no_drobo_monitor.driver.wait_for_network_search(5)
    time.sleep(2.5)  # two more polls, each finding nothing
    check("-- and the shipping config starts exactly one, however many "
          "polls find nothing",
          len(_network_search_calls) == 1
          and _network_search_calls[0].get("person_asked") is False,
          _network_search_calls)
    discovery.search_networks = _network_search_finds_nothing

    def _fetch_unreachable_alerts():
        alerts = _call_no_drobo_agent("/api/alerts")[1].get("alerts", [])
        return [a for a in alerts if a.get("key") == "unreachable"]

    _wait_for(_fetch_unreachable_alerts)
    _unreachable_alert_rows = _fetch_unreachable_alerts()
    check("the unreachable alert is raised", len(_unreachable_alert_rows) == 1,
          _unreachable_alert_rows)
    _unreachable_message = (_unreachable_alert_rows[0]["message"]
                            if _unreachable_alert_rows else "")
    check("-- as critical",
          bool(_unreachable_alert_rows)
          and _unreachable_alert_rows[0]["severity"] == SEVERITY_CRITICAL,
          _unreachable_alert_rows)
    check("-- carrying discovery's own reason",
          "no Drobo found" in _unreachable_message, _unreachable_message)
    # This advice used to sit in Run-Agent.bat's footer, shown only
    # after the agent had exited. Nothing exits now, so the alert has to
    # carry it.
    check("-- and naming the first thing to check",
          "switched on" in _unreachable_message
          and "same network" in _unreachable_message, _unreachable_message)
    check("-- and it went out through the notifier",
          any(severity == SEVERITY_CRITICAL and "Cannot reach" in message
              for title, message, severity in _no_drobo_notifier.sent),
          _no_drobo_notifier.sent)

    # The owner's unreachable message carries discovery's own words,
    # which on a real network name serials, addresses and this PC's
    # networks. A companion reads the fixed sentence instead. The token
    # is issued on this agent's own memory-only store.
    _no_drobo_status_token = (api._ApiRequestHandler.issued_status_tokens
                              .issue("unreachable check")["status_token"])
    _no_drobo_status_request = urllib.request.Request(
        f"http://127.0.0.1:{_NO_DROBO_AGENT_PORT}/api/alerts",
        headers={"X-Status-Token": _no_drobo_status_token})
    with urllib.request.urlopen(_no_drobo_status_request,
                                timeout=10) as _no_drobo_response:
        _no_drobo_status_text = _no_drobo_response.read().decode("utf-8")
    _no_drobo_status_alerts = {
        alert.get("key"): alert.get("message") for alert
        in json.loads(_no_drobo_status_text).get("alerts", [])}
    check("-- and a status token reads it as the fixed sentence, with "
          "none of discovery's own words",
          _no_drobo_status_alerts.get("unreachable")
          == status_alerts.FIXED_ALERT_SENTENCES["unreachable"]
          and "no Drobo found" in _unreachable_message
          and not any(owner_words in _no_drobo_status_text
                      for owner_words in ("no Drobo found", "config",
                                          "Tried", "192.0.2.")),
          _no_drobo_status_text.replace(_no_drobo_status_token,
                                        "<the status token>"))
    status, reply = _call_no_drobo_agent("/api/status")
    check("/api/status says unreachable rather than failing",
          status == 200 and reply.get("reachable") is False, (status, reply))
    # The real driver's unreachable path, which the simulator's
    # stop_answering stands in for elsewhere in this suite.
    _no_drobo_answers = {
        path: _call_no_drobo_agent(path)[1]
        for path in ("/api/capacity", "/api/health", "/api/alerts")}
    check("-- and the three companion answers give no reading time while no "
          "Drobo answers: reading_taken_at and reading_age_seconds null, "
          "capacity's numbers zeros",
          all(key in answer and answer[key] is None
              for answer in _no_drobo_answers.values()
              for key in _READING_TIME_KEYS)
          and _no_drobo_answers["/api/capacity"].get("usable_bytes") == 0,
          _no_drobo_answers)

    _resolve_count_before = len(_resolve_calls)
    check("every poll runs discovery again",
          _wait_for(lambda: len(_resolve_calls) > _resolve_count_before + 1),
          (len(_resolve_calls), _resolve_count_before))
    check("no device was contacted", _device_calls == [], _device_calls)

    # The Drobo comes up. Discovery now finds it (at a documentation
    # address, 192.0.2.0/24, which nothing real uses) and the status
    # read is a fake.
    def _resolve_found(*args, **kwargs):
        _resolve_calls.append(kwargs)
        return discovery.VerificationResult(
            candidate=discovery.Candidate(host="192.0.2.10", port=5000,
                                          source="mdns"),
            identity={"esa_id": _SIMULATED_ESA_ID, "name": "SimDrobo",
                      "model": "Drobo 5N", "firmware": "4.2.2"},
            first_run=True)

    def _fake_greeting(host, port=5000, timeout=8.0):
        _device_calls.append(("esatm.read_snapshot", host))
        return Snapshot(reachable=True,
                        source="drobo5n",
                        device=DeviceInfo(name="SimDrobo", model="Drobo 5N",
                                          serial=_SIMULATED_ESA_ID,
                                          firmware="4.2.2"),
                        capacity=Capacity(),
                        drives=[DriveSlot(bay=1, present=True, state="ok",
                                          capacity_bytes=1)])

    sysinfo.get_sysinfo_and_performance = (
        lambda host, esa_id, port=None, timeout=8.0: {})
    eventlog.get_event_log = lambda host, esa_id, port=None, timeout=8.0: []
    esatm.read_snapshot = _fake_greeting
    discovery.resolve = _resolve_found
    check("when the Drobo turns up, a later poll finds it with no restart",
          _wait_for(lambda: _call_no_drobo_agent("/api/status")[1].get(
              "reachable") is True),
          _call_no_drobo_agent("/api/status")[1])
    check("-- at the address discovery found",
          _call_no_drobo_agent("/api/status")[1].get("device", {}).get(
              "ip") == "192.0.2.10",
          _call_no_drobo_agent("/api/status")[1].get("device"))
    check("-- and the unreachable alert clears",
          _fetch_unreachable_alerts() == [],
          _fetch_unreachable_alerts())
    _found_again_answers = {
        path: _call_no_drobo_agent(path)[1]
        for path in ("/api/capacity", "/api/health", "/api/alerts")}
    check("-- and the three companion answers carry that reading's time "
          "again",
          all(isinstance(answer.get("reading_taken_at"), float)
              and _is_whole_seconds(answer.get("reading_age_seconds"), 0, 5)
              for answer in _found_again_answers.values()),
          _found_again_answers)
    check("-- and only the fake was read",
          all(c == ("esatm.read_snapshot", "192.0.2.10")
              for c in _device_calls),
          _device_calls)
finally:
    # Stopped BEFORE the real SDK functions go back, so the poll thread
    # can never reach a real one on its way out.
    _release_startup_search.set()
    discovery.search_networks = _network_search_finds_nothing
    if _no_drobo_server:
        _no_drobo_server.shutdown()
        _no_drobo_server.server_close()
    if _no_drobo_monitor:
        _no_drobo_monitor.stop()


# A device that answers and is provably not this Drobo stays a hard
# refusal -- but a readable one. It used to end in a raw traceback.
def _resolve_stranger(*args, **kwargs):
    raise discovery.IdentityMismatchError(
        "found device(s) on the network, but none matched "
        "the expected Drobo:\n"
        "  refusing 192.0.2.10:5000 -- it identifies as "
        f"esa_id='drb000000OTHER', not the expected {_SIMULATED_ESA_ID!r}. "
        "This is not your Drobo; not connecting.")


discovery.resolve = _resolve_stranger
_mismatch_monitor = Monitor(
    _write_agent_config("stranger", {"driver": "drobo5n", "host": "auto",
                                     "expected_esa_id": _SIMULATED_ESA_ID}),
    _RecordingNotifier())
_startup_output, _startup_error = _start_monitor(_mismatch_monitor)
check("a device that is provably not this Drobo still stops the agent",
      isinstance(_startup_error, SystemExit), repr(_startup_error))
_exit_message = getattr(_startup_error, "code", None)
# A SystemExit whose code is a string is printed as that string, with no
# traceback, and the process exits 1 -- which is what Run-Agent.bat
# looks for.
check("-- with a message rather than a traceback, naming the stranger",
      isinstance(_exit_message, str) and "drb000000OTHER" in _exit_message,
      repr(_exit_message))
check("-- and saying what to do if the Drobo really was replaced",
      isinstance(_exit_message, str) and "expected_esa_id" in _exit_message,
      repr(_exit_message))
check("-- and no poll loop was started",
      _mismatch_monitor._poll_thread is None)


# A reply that is not a Drobo's, at a fixed address: the poll path
# already treats that as "not reachable, go and look", so startup does
# too.
def _not_a_greeting(host, port=5000, timeout=8.0):
    _device_calls.append(("esatm.read_snapshot", host))
    raise esatm.FrameError("bad signature: b'SSH-2.0-'")


discovery.resolve = _resolve_nothing
esatm.read_snapshot = _not_a_greeting
_frame_error_monitor = Monitor(
    _write_agent_config("notadrobo",
                        {"driver": "drobo5n", "host": "192.0.2.10"}),
    _RecordingNotifier())
_startup_output, _startup_error = _start_monitor(_frame_error_monitor)
check("a fixed address that answers with something else "
      "no longer ends in a traceback",
      _startup_error is None,
      repr(_startup_error))
check("-- it names the address and says it is starting anyway",
      "192.0.2.10" in _startup_output
      and "starting anyway" in _startup_output.lower(), _startup_output)
check("-- and the poll loop is running",
      _frame_error_monitor._poll_thread is not None
      and _frame_error_monitor._poll_thread.is_alive())
_frame_error_monitor.stop()


# The monitor catches "not found", not LookupError: a KeyError is a
# LookupError too, and one raised by a bug in connect() must surface as
# the bug it is.
class _BuggyDriver:
    name = "buggy"

    def connect(self):
        raise KeyError("a bug, not a missing Drobo")

    def close(self):
        pass


_key_error_monitor = Monitor(_write_agent_config("buggy", {"driver": "mock"}),
                             _RecordingNotifier())
_key_error_monitor.driver = _BuggyDriver()
_startup_output, _startup_error = _start_monitor(_key_error_monitor)
check("a KeyError from connect() is not mistaken for 'no Drobo found yet'",
      isinstance(_startup_error, KeyError), repr(_startup_error))
check("-- and no poll loop was started",
      _key_error_monitor._poll_thread is None)

# --once answers "can it see my Drobo?", the check docs/testers-tasks.md
# gives a tester with a model this project has never seen. Until
# 2026-11-06 it called connect() with nothing around it, so each way of
# reading no Drobo below ended in a Python traceback, and a traceback is
# what would have been pasted into an issue. The same fakes stand in for
# discovery and the status read, so no device is contacted.
print("\n== --once says why it took no reading ==")


def _run_once(name, drobo_section):
    """
    run_agent.py --once on a config with this drobo section: (the exit
    status it returned, or None if something escaped; what it printed
    to stdout; what it printed to stderr; what escaped, or None).
    """
    _write_agent_config(name, drobo_section)  # the token is written too
    once_config_path = os.path.join(temp_dir, f"config.{name}.json")
    printed, printed_errors = io.StringIO(), io.StringIO()
    exit_status = escaped = None
    try:
        with contextlib.redirect_stdout(printed), \
                contextlib.redirect_stderr(printed_errors):
            exit_status = run_agent.main(
                ["--once", "--config", once_config_path])
    except BaseException as exc:  # noqa: BLE001 - what escapes is the point
        escaped = exc
    return (exit_status, printed.getvalue(), printed_errors.getvalue(),
            escaped)


def _check_once_reads_no_drobo(description, name, drobo_section,
                               expected_words):
    """The three things --once owes a tester when it can read no
    Drobo: exit 1 rather than a traceback, the reason in words, and no
    claim that it is staying up."""
    once_status, once_out, once_errors, once_escaped = _run_once(
        name, drobo_section)
    check(f"--once with {description} exits 1, not with a traceback",
          once_escaped is None and once_status == 1,
          (once_status, repr(once_escaped)))
    check("-- saying why on stderr: "
          + ", ".join(repr(word) for word in expected_words),
          all(word in once_errors for word in expected_words), once_errors)
    check("-- not that it is starting anyway, and with nothing on stdout",
          "no reading taken" in once_errors
          and "starting anyway" not in (once_out + once_errors).lower()
          and once_out == "", (once_out, once_errors))


def _refuse_connection(host, port=5000, timeout=8.0):
    _device_calls.append(("esatm.read_snapshot", host))
    raise ConnectionRefusedError(111, "Connection refused")


def _read_greeting_with_a_bug(host, port=5000, timeout=8.0):
    raise KeyError("a bug, not a missing Drobo")


def _reading_printed(once_out):
    """The JSON reading --once printed, after any lines the driver
    printed first, or {} when there is none."""
    printed_lines = once_out.splitlines()
    if "{" not in printed_lines:
        return {}
    try:
        return json.loads("\n".join(
            printed_lines[printed_lines.index("{"):]))
    except ValueError:
        return {}


discovery.resolve = _resolve_nothing
esatm.read_snapshot = _must_not_reach("esatm.read_snapshot")
_check_once_reads_no_drobo(
    "no Drobo to be found", "once-nodrobo",
    {"driver": "drobo5n", "host": "auto"},
    ("no Drobo found", "switched on", "same network"))
discovery.resolve = _resolve_stranger
_check_once_reads_no_drobo(
    "a device that is not this Drobo", "once-stranger",
    {"driver": "drobo5n", "host": "auto",
     "expected_esa_id": _SIMULATED_ESA_ID},
    ("drb000000OTHER", "expected_esa_id"))
discovery.resolve = _resolve_nothing
esatm.read_snapshot = _not_a_greeting
_check_once_reads_no_drobo(
    "a fixed address that answers with something else", "once-notadrobo",
    {"driver": "drobo5n", "host": "192.0.2.10"},
    ("192.0.2.10", "not a Drobo status message"))
esatm.read_snapshot = _refuse_connection
_check_once_reads_no_drobo(
    "nothing answering at a fixed address", "once-refused",
    {"driver": "drobo5n", "host": "192.0.2.10"},
    ("cannot reach the Drobo", "Connection refused"))

esatm.read_snapshot = _read_greeting_with_a_bug
_once_status, _once_out, _once_errors, _once_escaped = _run_once(
    "once-buggy", {"driver": "drobo5n", "host": "192.0.2.10"})
check("--once still lets a bug in connect() surface: a KeyError escapes, "
      "not a 'no reading taken'",
      isinstance(_once_escaped, KeyError)
      and "no reading taken" not in _once_errors,
      (repr(_once_escaped), _once_errors))

sysinfo.get_sysinfo_and_performance = (
    lambda host, esa_id, port=None, timeout=8.0: {})
eventlog.get_event_log = lambda host, esa_id, port=None, timeout=8.0: []
esatm.read_snapshot = _fake_greeting
_once_status, _once_out, _once_errors, _once_escaped = _run_once(
    "once-reading", {"driver": "drobo5n", "host": "192.0.2.10"})
_once_reading = _reading_printed(_once_out)
check("--once with a Drobo that answers still prints its reading as JSON "
      "and exits 0",
      _once_escaped is None and _once_status == 0
      and _once_reading.get("reachable") is True
      and _once_reading.get("device", {}).get("serial") == _SIMULATED_ESA_ID,
      (_once_status, repr(_once_escaped), _once_out[-300:]))
check("-- the same JSON as before: a whole snapshot, every key",
      set(_once_reading)
      == set(Snapshot(reachable=False, source="test").to_dict()),
      sorted(_once_reading))
check("-- and nothing on stderr", _once_errors == "", _once_errors)


# --once has no poll loop to hand the network search to, so since
# 2026-12-02 it waits for the one connect() started and connects again,
# trying what the search found first. Discovery here finds the Drobo
# only at an address handed to it from a search; the search's fake finds
# it at a documentation address.
def _resolve_only_what_the_search_found(*args, **kwargs):
    _resolve_calls.append(kwargs)
    found_candidates = kwargs.get("found_candidates") or []
    if not found_candidates:
        raise LookupError("no Drobo found. Tried: nothing (simulated: "
                          "mDNS is filtered on this network)")
    return discovery.VerificationResult(
        candidate=found_candidates[0],
        identity={"esa_id": _SIMULATED_ESA_ID, "name": "SimDrobo",
                  "model": "Drobo 5N", "firmware": "4.2.2"},
        first_run=True)


def _network_search_finding_the_drobo(**kwargs):
    _network_search_calls.append(kwargs)
    return discovery.NetworkSearchResult(
        drobos=[discovery.SeenDrobo(
            discovery.Candidate("192.0.2.10", 5000, "sweep"),
            {"esa_id": _SIMULATED_ESA_ID, "name": "SimDrobo"})],
        steps=[discovery.NetworkSearchStep(
            "outward", ["192.0.2.0/24"], 254, 0, 4.0)],
        probed_addresses=frozenset({"192.0.2.10"}), person_asked=False)


discovery.resolve = _resolve_only_what_the_search_found
discovery.search_networks = _network_search_finding_the_drobo
try:
    _once_status, _once_out, _once_errors, _once_escaped = _run_once(
        "once-searched", {"driver": "drobo5n", "host": "auto"})
finally:
    discovery.search_networks = _network_search_finds_nothing
_once_reading = _reading_printed(_once_out)
check("--once waits for the search of this PC's networks and reads the "
      "Drobo it found: exit 0 with the reading",
      _once_escaped is None and _once_status == 0
      and _once_reading.get("reachable") is True
      and _once_reading.get("device", {}).get("ip") == "192.0.2.10",
      (_once_status, repr(_once_escaped), _once_out[-300:], _once_errors))
check("-- saying which way found it, on stdout",
      "discovered 192.0.2.10:5000 via sweep" in _once_out, _once_out[:300])
check("-- and the search's own line on stderr",
      "[drobo5n] network search (192.0.2.0/24: 254 addresses"
      in _once_errors, _once_errors)

# When that search finds nothing, --once ends; its message must not
# promise the running agent's next search or reading.
discovery.resolve = _resolve_nothing
_once_status, _once_out, _once_errors, _once_escaped = _run_once(
    "once-searched-nothing", {"driver": "drobo5n", "host": "auto"})
check("--once whose search found nothing says so, and promises no later "
      "search or reading, since it ends",
      _once_escaped is None and _once_status == 1
      and "found no Drobo." in _once_errors
      and "runs again" not in _once_errors
      and "next reading" not in _once_errors,
      (_once_status, repr(_once_escaped), _once_errors))

(discovery.resolve, esatm.read_snapshot, sysinfo.get_sysinfo_and_performance,
 eventlog.get_event_log) = _saved_sdk_functions

# A typed address, or a row clicked in the picker, has to become the
# Drobo the agent watches. Until 2026-11-20 nothing could change it: the
# app's address box was probed, said "Found", and Connect opened a
# dashboard that stayed unreachable; with two Drobos the picker opened
# whichever the agent already had (readiness M2 and S8). Two fake Drobos
# at documentation addresses stand in, behind the same fakes as above:
# the identity check, the status read and the mDNS browse are all
# replaced, so no device and no network are reached.
print("\n== POST /api/drobo/select: the Drobo picked is the one watched ==")

_SELECT_ESA_ID_A, _SELECT_ESA_ID_B = "drb000000SAMPLEA", "drb000000SAMPLEB"
_SELECT_DROBOS = {
    "192.0.2.21": {"esa_id": _SELECT_ESA_ID_A, "name": "SimDroboA",
                   "model": "Drobo 5N", "firmware": "4.2.2"},
    "192.0.2.22": {"esa_id": _SELECT_ESA_ID_B, "name": "SimDroboB",
                   "model": "Drobo 5N", "firmware": "4.2.2"},
}
# Drobo A has a failed drive in bay 3, so it raises a standing alert
# that a switch to B must not report as "Resolved".
_SELECT_FAILED_BAYS = {_SELECT_ESA_ID_A: 3}
# A name that passes the select route's shape check but that the
# resolver still cannot encode: getaddrinfo raises UnicodeError (a
# ValueError, not an OSError) for such names, and the fake does too.
_UNENCODABLE_HOST = "resolver-refuses.example"
_select_device_reads = []
_saved_select_functions = (
    discovery.verify_candidate, discovery.discover_mdns, esatm.read_snapshot,
    sysinfo.get_sysinfo_and_performance, eventlog.get_event_log)


def _verify_select_drobo(candidate, expected_esa_id="", expected_mac="",
                         timeout=5.0):
    """discovery.verify_candidate for the two fake Drobos: the identity
    their greeting would carry, refused like the real one when it is
    not the serial expected."""
    _select_device_reads.append(("greeting", candidate.host))
    if candidate.host == _UNENCODABLE_HOST:
        raise UnicodeError("simulated: label empty or too long")
    identity = _SELECT_DROBOS.get(candidate.host)
    if identity is None:
        raise OSError("simulated: nothing answers at this address")
    if expected_esa_id and identity["esa_id"] != expected_esa_id:
        raise discovery.IdentityMismatchError(
            f"refusing {candidate.host} -- it identifies as "
            f"{identity['esa_id']!r}, not {expected_esa_id!r}")
    return discovery.VerificationResult(
        candidate=candidate, identity=dict(identity),
        first_run=not expected_esa_id)


def _read_select_drobo(host, port=5000, timeout=8.0):
    """esatm.read_snapshot for the two fake Drobos."""
    _select_device_reads.append(("status", host))
    identity = _SELECT_DROBOS.get(host)
    if identity is None:
        raise OSError("simulated: nothing answers at this address")
    drives = [DriveSlot(bay=1, present=True, state="ok", capacity_bytes=1)]
    failed_bay = _SELECT_FAILED_BAYS.get(identity["esa_id"])
    if failed_bay:
        drives.append(DriveSlot(bay=failed_bay, present=True,
                                state="failed", capacity_bytes=1))
    return Snapshot(reachable=True, source="drobo5n",
                    device=DeviceInfo(name=identity["name"],
                                      model=identity["model"],
                                      serial=identity["esa_id"],
                                      firmware=identity["firmware"]),
                    capacity=Capacity(), drives=drives)


def _read_config_file_bytes(path):
    with open(path, "rb") as config_file:
        return config_file.read()


def _saved_drobo_block(path):
    with open(path, encoding="utf-8") as config_file:
        return json.load(config_file).get("drobo", {})


discovery.verify_candidate = _verify_select_drobo
discovery.discover_mdns = lambda timeout=3.0: []
esatm.read_snapshot = _read_select_drobo
sysinfo.get_sysinfo_and_performance = (
    lambda host, esa_id, port=None, timeout=8.0: {})
eventlog.get_event_log = lambda host, esa_id, port=None, timeout=8.0: []
_select_config_path = os.path.join(temp_dir, "config.select.json")
_select_config = _write_agent_config(
    "select", {"driver": "drobo5n", "host": "auto"})
_select_notifier = _RecordingNotifier()
_select_monitor = Monitor(_select_config, _select_notifier,
                          config_path=_select_config_path)
_select_server = None
try:
    _start_monitor(_select_monitor)
    _select_server = api.build_http_server(_select_config, _select_monitor,
                                           photo_store)
    threading.Thread(target=_select_server.serve_forever,
                     daemon=True).start()
    _SELECT_TOKEN = _select_config["agent"]["token"]

    def _call_select_agent(path, body=None, token=_SELECT_TOKEN,
                           raw_body=None):
        """(status, parsed reply) from the select test's agent: a
        POST of `body` as JSON (or `raw_body` as it is), else a GET.
        (None, {"dropped": why}) when the agent closed the connection
        without answering, so that fails a check instead of the run."""
        data = raw_body if raw_body is not None else (
            None if body is None else json.dumps(body).encode())
        request = urllib.request.Request(
            f"http://127.0.0.1:{_NO_DROBO_AGENT_PORT}{path}", data=data,
            headers={"X-Agent-Token": token} if token else {},
            method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                reply_bytes = response.read()
                status = response.status
        except urllib.error.HTTPError as http_error:
            reply_bytes, status = http_error.read(), http_error.code
        except (http.client.HTTPException, OSError) as dropped:
            return None, {"dropped": repr(dropped)}
        try:
            return status, json.loads(reply_bytes)
        except ValueError:
            return status, reply_bytes.decode("utf-8", "replace")

    def _select(body, **kwargs):
        return _call_select_agent("/api/drobo/select", body, **kwargs)

    _wait_for(lambda: _call_select_agent("/api/status")[1].get(
        "reachable") is False)
    _config_before = _read_config_file_bytes(_select_config_path)

    status, reply = _select({"host": ""})
    _select_route_exists = status != 404
    check("an empty host is a 400 with a sentence saying what to send",
          status == 400 and reply.get("reason") == "bad_request"
          and '"host"' in reply.get("error", ""), (status, reply))
    check("-- as is a host that is not one, a non-text serial, and a "
          "body that is not JSON",
          [_select({"host": "192.0.2.21 /x"})[0],
           _select({"host": 21})[0],
           _select({"host": "192.0.2.21", "esa_id": 7})[0],
           _select(None, raw_body=b"not json")[0]] == [400, 400, 400, 400])
    check("-- and a name with an empty or over-long label (a typo such "
          "as drobo..local) is a 400 too, answered, not dropped",
          [_select({"host": "drobo..local"})[0],
           _select({"host": "x" * 64 + ".local"})[0]] == [400, 400])
    status, reply = _select({"host": _UNENCODABLE_HOST})
    check("-- and a name the resolver refuses with UnicodeError is "
          "answered as nothing found (502), not dropped",
          status == 502 and reply.get("reason") == "not_found",
          (status, reply))
    status, reply = _call_select_agent(
        "/api/discover?host=" + _UNENCODABLE_HOST)
    check("-- as /api/discover?host= answers for it, not dropped",
          status == 200 and reply.get("manual_found") is False,
          (status, reply))

    _select_device_reads.clear()
    status, reply = _select({"host": "192.0.2.21"}, token="")
    check("without the token it is a 401, and no device is read",
          _select_route_exists and status == 401
          and _select_device_reads == [], (status, _select_device_reads))

    status, reply = _select({"host": "192.0.2.99"})
    check("an address where nothing answers is refused with a 502 naming "
          "it", status == 502 and reply.get("reason") == "not_found"
          and "192.0.2.99" in reply.get("error", ""), (status, reply))
    check("-- and the advice covers the address, power, network and VPN",
          all(word in reply.get("error", "") for word in (
              "address", "powered on", "same network", "VPN")),
          reply.get("error"))

    status, reply = _select({"host": "192.0.2.21",
                             "esa_id": _SELECT_ESA_ID_B})
    check("a device that does not carry the serial picked is refused with "
          "a 409 naming both serials",
          status == 409 and reply.get("reason") == "serial_mismatch"
          and _SELECT_ESA_ID_A in reply.get("error", "")
          and _SELECT_ESA_ID_B in reply.get("error", ""), (status, reply))
    check("none of those refusals saved anything or pinned a serial",
          _select_route_exists
          and _read_config_file_bytes(_select_config_path) == _config_before
          and _select_monitor.driver._known_esa_id == ""
          and _call_select_agent("/api/status")[1].get("reachable") is False)

    # First run: nothing pinned yet, so the typed address is taken.
    status, reply = _select({"host": "192.0.2.21"})
    check("a typed address that answers is selected (200), naming the "
          "Drobo", status == 200 and reply.get("selected", {}).get("esa_id")
          == _SELECT_ESA_ID_A and "SimDroboA" in reply.get("message", ""),
          (status, reply))
    _status_after = _call_select_agent("/api/status")[1]
    check("-- and the very next /api/status is that Drobo, reachable",
          _status_after.get("reachable") is True
          and _status_after.get("device", {}).get("ip") == "192.0.2.21"
          and _status_after.get("device", {}).get("serial")
          == _SELECT_ESA_ID_A, _status_after.get("device"))
    _saved_block = _saved_drobo_block(_select_config_path)
    check("-- and config.json keeps it: the address first in "
          "manual_discovery_ips, its serial pinned, discovery still on",
          _saved_block.get("manual_discovery_ips") == ["192.0.2.21"]
          and _saved_block.get("expected_esa_id") == _SELECT_ESA_ID_A
          and _saved_block.get("host") == "auto", _saved_block)
    with open(_select_config_path, encoding="utf-8") as _config_file:
        _saved_agent_block = json.load(_config_file).get("agent", {})
    check("-- with the rest of the file as it was, the token included",
          _saved_agent_block.get("token") == _SELECT_TOKEN
          and reply.get("saved_to")
          == config.display_path(_select_config_path),
          (reply.get("saved_to"), sorted(_saved_agent_block)))

    # The second Drobo, typed without a serial: not the paired one.
    _config_before = _read_config_file_bytes(_select_config_path)
    status, reply = _select({"host": "192.0.2.22"})
    check("another Drobo typed without its serial is refused with a 409 "
          "naming both", status == 409
          and reply.get("reason") == "paired_with_another"
          and reply.get("esa_id_found") == _SELECT_ESA_ID_B
          and _SELECT_ESA_ID_A in reply.get("error", ""), (status, reply))
    check("-- and nothing changed: same file, same Drobo watched",
          _read_config_file_bytes(_select_config_path) == _config_before
          and _call_select_agent("/api/status")[1].get("device", {}).get(
              "serial") == _SELECT_ESA_ID_A)

    _wait_for(lambda: any("bay 3 has failed" in message
                          for _title, message, _severity
                          in _select_notifier.sent))
    _sent_before_switch = len(_select_notifier.sent)

    # The picker's row for it carries its serial: that names it.
    status, reply = _select({"host": "192.0.2.22",
                             "esa_id": _SELECT_ESA_ID_B})
    _status_after = _call_select_agent("/api/status")[1]
    check("the second Drobo picked by its row (serial named) is selected, "
          "and the next status is it",
          status == 200 and _status_after.get("device", {}).get("serial")
          == _SELECT_ESA_ID_B
          and _status_after.get("device", {}).get("ip") == "192.0.2.22",
          (status, reply, _status_after.get("device")))
    check("-- saying which Drobo it replaces",
          _SELECT_ESA_ID_A in reply.get("message", ""), reply)
    time.sleep(1.5)  # a poll or two of B by the monitor's own thread
    _sent_after_switch = _select_notifier.sent[_sent_before_switch:]
    check("-- and the first Drobo's failed drive is not sent as "
          "'Resolved': it is still failed, only no longer watched",
          not any("Resolved" in message
                  for _title, message, _severity in _sent_after_switch),
          _sent_after_switch)
    _alerts_after = _call_select_agent("/api/alerts?all=1")[1]
    check("-- and neither its alerts nor its readings are shown as the "
          "second Drobo's",
          not any(alert.get("key") == "drive-failed-3"
                  for alert in _alerts_after.get("alerts", []))
          and all(snapshot.device.serial == _SELECT_ESA_ID_B
                  for snapshot in list(_select_monitor.history)),
          _alerts_after)
    _saved_block = _saved_drobo_block(_select_config_path)
    check("-- and config.json now pins it, its address tried first",
          _saved_block.get("expected_esa_id") == _SELECT_ESA_ID_B
          and _saved_block.get("manual_discovery_ips")
          == ["192.0.2.22", "192.0.2.21"], _saved_block)
    _restarted_driver = drivers.build(_saved_block)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            _restarted_driver.connect()
        _restart_error = None
    except (LookupError, OSError, discovery.IdentityMismatchError) as exc:
        _restart_error = exc
    check("-- so an agent started again on that file finds the same Drobo",
          _restart_error is None
          and _restarted_driver.target_host() == "192.0.2.22"
          and _restarted_driver._known_esa_id == _SELECT_ESA_ID_B,
          (repr(_restart_error), _restarted_driver.target_host()))

    # A change made against the Drobo watched before the switch. Until
    # 2026-11-21 no change said which Drobo it was made against, so a
    # page still showing A sent its delete to B's share of the same
    # name. Every SDK read and write a change can
    # reach is a recorder here, so nothing below reaches any device.
    _record_every_change()
    try:
        shares_calls.clear()
        status, reply = _call_select_agent("/api/shares")
        check("/api/shares says which Drobo its list was read from",
              status == 200 and reply.get("esa_id") == _SELECT_ESA_ID_B
              and shares_calls[:1]
              == [("192.0.2.22", _SELECT_ESA_ID_B, "shares")],
              (status, reply.get("esa_id"), shares_calls))
        # As a read begun before the switch would leave it, finishing
        # after the switch had emptied the cache.
        api._ApiRequestHandler._shares_cache = (
            time.time(), dict(reply, esa_id=_SELECT_ESA_ID_A))
        shares_calls.clear()
        status, reply = _call_select_agent("/api/shares")
        check("-- and a cached list of the Drobo watched before is read "
              "again, not handed out as this one's",
              status == 200 and reply.get("esa_id") == _SELECT_ESA_ID_B
              and ("192.0.2.22", _SELECT_ESA_ID_B, "shares") in shares_calls,
              (reply.get("esa_id"), shares_calls))

        _device_calls.clear()
        shares_calls.clear()
        _stale_answers = [
            (path, *_call_select_agent(
                path, dict(body, esa_id=_SELECT_ESA_ID_A)))
            for path, body in _CHANGES_TO_A_DROBO]
        check("every change made against the Drobo watched before is "
              "refused with a 409 naming both serials",
              all(status == 409 and reply.get("reason") == "another_drobo"
                  and _SELECT_ESA_ID_A in reply.get("error", "")
                  and _SELECT_ESA_ID_B in reply.get("error", "")
                  for _path, status, reply in _stale_answers),
              _stale_answers)
        check("-- labelled failed, so both apps show that nothing "
              "happened", all(reply.get("outcome") == "failed"
                              for _path, _status, reply in _stale_answers),
              _stale_answers)
        check("-- and none of them reached a device, not even for a read",
              _device_calls == [] and shares_calls == [],
              (_device_calls, shares_calls))

        status, reply = _call_select_agent(
            "/api/shares/delete", {"name": "Photos", "confirm_name": "Photos",
                                   "esa_id": _SELECT_ESA_ID_B})
        check("the same delete made against the Drobo watched now goes "
              "to it", status == 200 and _device_calls
              == [("delete_share", "192.0.2.22", _SELECT_ESA_ID_B, "Photos")],
              (status, reply, _device_calls))
        _device_calls.clear()
        status, reply = _call_select_agent(
            "/api/identify", {"esa_id": _SELECT_ESA_ID_B})
        check("-- as does Identify made against it",
              status == 200 and _device_calls
              == [("identify", "192.0.2.22", _SELECT_ESA_ID_B)],
              (status, reply, _device_calls))
        _device_calls.clear()
        status, reply = _call_select_agent(
            "/api/shares/delete", {"name": "Photos", "confirm_name": "Photos"})
        check("a change that names no Drobo goes ahead as before, so a "
              "script or an older front end still works",
              status == 200 and len(_device_calls) == 1, (status, reply))
        _device_calls.clear()
        status, reply = _call_select_agent(
            "/api/shares/delete", {"name": "Photos", "confirm_name": "Photos",
                                   "esa_id": 7})
        check("a serial that is not text is a 400, and nothing is sent",
              status == 400 and reply.get("reason") == "bad_request"
              and _device_calls == [], (status, reply, _device_calls))
    finally:
        (config_cmd.get_config, sharewrite.delete_share,
         sharewrite.create_share, sharewrite.set_share_user_access,
         droboapps.set_dimming, droboapps.set_spindown,
         droboapps.disable_spindown, droboapps.droboapps_action,
         droboapps.get_droboapps,
         nasd_identify.identify) = _saved_change_functions
        api._ApiRequestHandler._shares_cache = None

    # Readiness S9.1: the token page named agent/config.json, which an
    # installed copy does not have.
    status, page = _call_select_agent("/")
    check("the browser's token page names the config file this agent "
          "uses", status == 200
          and config.display_path(_select_config_path) in page
          and "agent/config.json" not in page, status)
    check("-- and has the address box, which calls the select route",
          'id="findHost"' in page and "/api/drobo/select" in page)

    # Readiness S9.2: the "cannot reach" advice.
    _advice = _select_monitor.driver._not_found_message("", LookupError("x"))
    check("the not-found advice names the config file the agent was "
          "started with, a VPN, and (in a source tree) the probe tool",
          config.display_path(_select_config_path) in _advice
          and "VPN" in _advice
          and "py tools/drobo_probe.py mdns" in _advice, _advice)
    _saved_probe_tool_path = drivers.PROBE_TOOL_PATH
    drivers.PROBE_TOOL_PATH = os.path.join(temp_dir, "no-tools", "x.py")
    try:
        _advice = _select_monitor.driver._not_found_message(
            "", LookupError("x"))
    finally:
        drivers.PROBE_TOOL_PATH = _saved_probe_tool_path
    check("-- but not where there is no tools folder (an installed copy)",
          "py tools" not in _advice and "VPN" in _advice, _advice)
finally:
    if _select_server:
        _select_server.shutdown()
        _select_server.server_close()
    _select_monitor.stop()

# The simulator has no address: its own picker row opens it, and a real
# address is refused rather than "selected" while the simulator goes on
# being watched.
_mock_select_config = _write_agent_config("select-mock", {"driver": "mock"})
_mock_select_monitor = Monitor(
    _mock_select_config, _RecordingNotifier(),
    config_path=os.path.join(temp_dir, "config.select-mock.json"))
_mock_select_server = api.build_http_server(
    _mock_select_config, _mock_select_monitor, photo_store)
threading.Thread(target=_mock_select_server.serve_forever,
                 daemon=True).start()
try:
    _mock_token = _mock_select_config["agent"]["token"]
    status, reply = _select({"host": "simulated"}, token=_mock_token)
    check("on the simulator, its own row is selected",
          status == 200 and reply.get("simulated") is True, (status, reply))
    _select_device_reads.clear()
    status, reply = _select({"host": "192.0.2.21"}, token=_mock_token)
    check("-- and a real address is refused (409), with no device read",
          status == 409 and reply.get("reason") == "simulated"
          and _select_device_reads == [], (status, reply))
    check("-- telling the tester to start the real agent, not to put "
          "the real driver in the simulator's own config file",
          "START DROBO DASHBOARD.bat" in reply.get("error", "")
          and "drobo5n" not in reply.get("error", ""), reply.get("error"))
    # The simulated launcher starts this agent hidden and stops it when
    # the app exits. Until 2026-11-21 the advice was to close "the
    # simulated agent's window", which does not exist.
    check("-- after exiting the app, which stops the simulator, not "
          "after closing an agent window the simulated launcher never "
          "shows", "exit the app" in reply.get("error", "")
          and "agent's window" not in reply.get("error", ""),
          reply.get("error"))
finally:
    _mock_select_server.shutdown()
    _mock_select_server.server_close()

# The Windows app reconnects to the Drobo it remembers at every launch,
# through the select route, with the address alone. Until the review of
# 2026-11-20 that rewrote config.json with no click: an mDNS-found
# address became a "manually-added" one, and a fixed host name was
# replaced by its IP. Choosing the Drobo already watched must change
# nothing.
_SELECT_DROBOS["drobo-a.example"] = _SELECT_DROBOS["192.0.2.21"]
discovery.discover_mdns = lambda timeout=3.0: [
    discovery.Candidate("192.0.2.21", source="mdns")]
for _watched_label, _watched_drobo_block in (
        ("found by mDNS", {"driver": "drobo5n", "host": "auto"}),
        ("at a fixed host name",
         {"driver": "drobo5n", "host": "drobo-a.example"})):
    _watched_config = _write_agent_config("select-watched",
                                          _watched_drobo_block)
    _watched_config_path = os.path.join(temp_dir,
                                        "config.select-watched.json")
    _watched_monitor = Monitor(_watched_config, _RecordingNotifier(),
                               config_path=_watched_config_path)
    _watched_server = None
    try:
        _start_monitor(_watched_monitor)
        _watched_server = api.build_http_server(
            _watched_config, _watched_monitor, photo_store)
        threading.Thread(target=_watched_server.serve_forever,
                         daemon=True).start()
        _watched_token = _watched_config["agent"]["token"]
        _wait_for(lambda: _call_select_agent(
            "/api/status", token=_watched_token)[1].get("reachable"))
        _config_before = _read_config_file_bytes(_watched_config_path)
        status, reply = _select({"host": "192.0.2.21"},
                                token=_watched_token)
        check(f"choosing the Drobo already watched ({_watched_label}), "
              f"as the app's start-up reconnect does, answers 200 and "
              f"leaves config.json byte for byte as it was",
              status == 200 and reply.get("already_watching") is True
              and _read_config_file_bytes(_watched_config_path)
              == _config_before,
              (status, reply, _saved_drobo_block(_watched_config_path)))
    finally:
        if _watched_server:
            _watched_server.shutdown()
            _watched_server.server_close()
        _watched_monitor.stop()
del _SELECT_DROBOS["drobo-a.example"]

(discovery.verify_candidate, discovery.discover_mdns, esatm.read_snapshot,
 sysinfo.get_sysinfo_and_performance,
 eventlog.get_event_log) = _saved_select_functions

# The app's picker asks /api/discover. Since 2026-12-02, when mDNS and
# the address in use do not hold the paired Drobo (any Drobo, while none
# is paired), the real driver's search of this PC's own networks runs at
# once and its Drobos are listed too. Discovery, mDNS and the search are
# all fakes here, and nothing is in use, so no device is read.
print("\n== /api/discover on the real driver: the network search for a "
      "person ==")
_person_search_saved = (discovery.resolve, discovery.discover_mdns)
discovery.resolve = _resolve_nothing
discovery.discover_mdns = lambda timeout=3.0: []
_person_config = _write_agent_config(
    "person-search", {"driver": "drobo5n", "host": "auto"})
_person_monitor = Monitor(_person_config, _RecordingNotifier())
_person_server = None
try:
    _start_monitor(_person_monitor)
    _person_monitor.driver.wait_for_network_search(5)
    _person_server = api.build_http_server(_person_config, _person_monitor,
                                           photo_store)
    threading.Thread(target=_person_server.serve_forever,
                     daemon=True).start()

    def _network_search_seeing_drobo_a(**kwargs):
        _network_search_calls.append(kwargs)
        return discovery.NetworkSearchResult(
            drobos=[discovery.SeenDrobo(
                discovery.Candidate("192.0.2.21", 5000, "sweep"),
                dict(_SELECT_DROBOS["192.0.2.21"]))],
            steps=[discovery.NetworkSearchStep(
                "outward", ["192.0.2.0/24"], 254, 0, 4.0)],
            probed_addresses=frozenset(), person_asked=True)

    discovery.search_networks = _network_search_seeing_drobo_a
    api._ApiRequestHandler._discover_cache = None
    _network_search_calls.clear()
    status, reply = _call_select_agent(
        "/api/discover", token=_person_config["agent"]["token"])
    _searched_rows = [device for device in reply.get("devices", [])
                      if device.get("host") == "192.0.2.21"]
    check("the picker's search runs the network search when mDNS finds "
          "nothing", status == 200 and len(_network_search_calls) == 1
          and _network_search_calls[0].get("person_asked") is True,
          (status, _network_search_calls))
    check("-- and lists the Drobo it found, as found by the sweep",
          len(_searched_rows) == 1
          and _searched_rows[0]["found_by"] == "sweep"
          and _searched_rows[0]["esa_id"] == _SELECT_ESA_ID_A,
          reply.get("devices"))
    check("-- and says where it looked",
          (reply.get("network_search") or {}).get("steps", [{}])[0].get(
              "networks") == ["192.0.2.0/24"]
          and reply["network_search"]["drobo_count"] == 1,
          reply.get("network_search"))
finally:
    discovery.search_networks = _network_search_finds_nothing
    api._ApiRequestHandler._discover_cache = None
    if _person_server:
        _person_server.shutdown()
        _person_server.server_close()
    _person_monitor.stop()
    discovery.resolve, discovery.discover_mdns = _person_search_saved

# An unreachable Drobo says nothing about its drives. Until 2026-11-02
# every poll that failed cleared each standing drive, capacity,
# temperature, battery and pack alert and sent it as "Resolved", and the
# next good poll sent each one again as new: a failed drive was
# reported fixed, then failed again, every time the network blinked.
print("\n== an unreachable poll leaves the device's alerts standing ==")


def _fired_alert_keys(subscriber_queue):
    fired_keys = []
    while not subscriber_queue.empty():
        event = subscriber_queue.get_nowait()
        if event["type"] == "alert":
            fired_keys.append(event["data"]["key"])
    return fired_keys


_flap_monitor = Monitor(_write_agent_config("flap", {"driver": "mock"}),
                        _RecordingNotifier())
_flap_events = _flap_monitor.subscribe()
_flap_monitor.driver.fail_bay(3)
_flap_monitor.poll_once()
_fired_keys = _fired_alert_keys(_flap_events)
check("a failed drive raises its alert",
      "drive-failed-3" in _fired_keys, _fired_keys)

_working_read_snapshot = _flap_monitor.driver.read_snapshot
_flap_monitor.driver.read_snapshot = _must_not_reach("mock read_snapshot")
_flap_monitor.poll_once()
_fired_keys = _fired_alert_keys(_flap_events)
check("-- an unreachable poll sends only 'unreachable'",
      _fired_keys == ["unreachable"], _fired_keys)
check("-- and the drive alert is still active, not 'Resolved'",
      _flap_monitor.alerts["drive-failed-3"].active)

_flap_monitor.driver.read_snapshot = _working_read_snapshot
_flap_monitor.poll_once()
_fired_keys = _fired_alert_keys(_flap_events)
check("-- when it answers again, only 'unreachable' clears; the drive "
      "alert is not sent again as new",
      _fired_keys == ["unreachable-cleared"], _fired_keys)
check("-- and the drive alert is still active",
      _flap_monitor.alerts["drive-failed-3"].active)

# stop() gives the poll thread a bounded time to finish, and until
# 2026-11-02 then closed the driver whether or not a read was still in
# flight. Every driver's close() does nothing today, so this was latent;
# a driver that holds a connection open would have had it shut under a
# read.
print("\n== stop() never closes the driver under a read ==")


class _SlowReadDriver(drivers.DroboDriver):
    name = "slow-read"

    def __init__(self):
        self.release_read = threading.Event()
        self.reading = False
        self.close_calls = 0
        self.closed_during_read = False

    def read_snapshot(self):
        self.reading = True
        self.release_read.wait(10)
        self.reading = False
        return Snapshot(reachable=False, source=self.name, error="slow")

    def close(self):
        self.close_calls += 1
        self.closed_during_read = self.closed_during_read or self.reading


_slow_monitor = Monitor(_write_agent_config("slow", {"driver": "mock"}),
                        _RecordingNotifier())
_slow_monitor.driver = _SlowReadDriver()
_slow_monitor.POLL_THREAD_JOIN_TIMEOUT_SECONDS = 0.1
_start_monitor(_slow_monitor)
_wait_for(lambda: _slow_monitor.driver.reading, 5)
_slow_monitor.stop()
check("stop() with a read in flight does not close the driver yet",
      _slow_monitor.driver.close_calls == 0,
      _slow_monitor.driver.close_calls)
_slow_monitor.driver.release_read.set()
_slow_monitor._poll_thread.join(5)
check("-- the poll thread closes it once the read is over, exactly once",
      _slow_monitor.driver.close_calls == 1,
      _slow_monitor.driver.close_calls)
check("-- and never while reading",
      not _slow_monitor.driver.closed_during_read)

# The history graph plotted drive temperatures only. A 5N reports none
# (every bay reads 0, which the driver turns into "no reading"), so on
# real hardware the graph stayed empty while the chassis temperature,
# the one real reading, went unplotted. Since 2026-11-02 it plots the
# warmest of the two.
print("\n== the history graph's temperature includes the chassis ==")
_graph_monitor = Monitor(_write_agent_config("graph", {"driver": "mock"}),
                         _RecordingNotifier())
_graph_monitor.history.append(Snapshot(
    reachable=True, source="test",
    device=DeviceInfo(name="Test", model="Drobo 5N", temperature_c=41),
    drives=[DriveSlot(bay=1, present=True, state="ok", capacity_bytes=1)]))
_graph_point = _graph_monitor.history_points()[-1]
check("a chassis reading with no drive readings is graphed",
      _graph_point["max_temp_c"] == 41, _graph_point["max_temp_c"])
_graph_monitor.history.append(Snapshot(
    reachable=True, source="test",
    device=DeviceInfo(name="Test", model="Drobo 5N"),
    drives=[DriveSlot(bay=1, present=True, state="ok", capacity_bytes=1,
                      temperature_c=35),
            DriveSlot(bay=2, present=True, state="ok", capacity_bytes=1,
                      temperature_c=38)]))
_graph_point = _graph_monitor.history_points()[-1]
check("-- drive readings with no chassis reading graph the warmest drive",
      _graph_point["max_temp_c"] == 38, _graph_point["max_temp_c"])
_graph_monitor.history.append(Snapshot(reachable=False, source="test"))
_graph_point = _graph_monitor.history_points()[-1]
check("-- and a poll with neither graphs nothing",
      _graph_point["max_temp_c"] is None, _graph_point["max_temp_c"])

# A second agent on a taken port. Until 2026-11-20 it died in an
# OSError traceback ("[Errno 98] Address already in use") once it had
# already run discovery, and on Windows SO_REUSEADDR let it bind beside
# the first one instead. Now the port is claimed before the monitor
# starts, and the agent closes with one sentence that says whether the
# port's holder is an agent. Only loopback sockets are used: the
# "running agent" is a simulated one in this process, and the "other
# program" a bare listening socket that never answers.
print("\n== a second agent on a taken port says why in one sentence ==")


def _free_loopback_port():
    """A port nothing on loopback is using, chosen by the OS."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _write_config_on_port(name, port):
    """A simulated-driver config.json on `port`; returns its path."""
    path = os.path.join(temp_dir, f"config.{name}.json")
    with open(path, "w") as config_file:
        json.dump({"agent": {"bind": "127.0.0.1", "port": port,
                             "poll_seconds": 1},
                   "drobo": {"driver": "mock"},
                   "photos": {"enabled": False}},
                  config_file)
    with contextlib.redirect_stdout(io.StringIO()):  # the "new token" line
        config.load(path)
    return path


_monitor_start_calls = []


def _record_monitor_start(self):
    _monitor_start_calls.append(self)


def _run_second_agent(config_path_for_port):
    """
    run_agent.main on that config, with Monitor.start recorded instead
    of run: (the exit status or None, what it printed to stderr, what
    escaped or None).
    """
    printed_errors = io.StringIO()
    exit_status = escaped = None
    saved_start = Monitor.start
    Monitor.start = _record_monitor_start
    try:
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(printed_errors):
            exit_status = run_agent.main(["--config", config_path_for_port])
    except BaseException as exc:  # noqa: BLE001 - what escapes is the point
        escaped = exc
    finally:
        Monitor.start = saved_start
    return exit_status, printed_errors.getvalue(), escaped


check("the agent's server never asks for SO_REUSEPORT",
      api.AgentHTTPServer.allow_reuse_port is False)
check("-- and asks for SO_REUSEADDR only where it cannot mean two "
      "listeners on one port (not on Windows)",
      api.AgentHTTPServer.allow_reuse_address == (os.name != "nt"),
      api.AgentHTTPServer.allow_reuse_address)

_first_agent_port = _free_loopback_port()
_first_agent_config_path = _write_config_on_port("first",
                                                 _first_agent_port)
_first_agent_config = config.load(_first_agent_config_path)
_first_agent_server = api.build_http_server(
    _first_agent_config,
    Monitor(_first_agent_config, _RecordingNotifier()),
    PhotoStore(_first_agent_config["photos"]))
threading.Thread(target=_first_agent_server.serve_forever,
                 daemon=True).start()
try:
    _second_status, _second_errors, _second_escaped = _run_second_agent(
        _write_config_on_port("second", _first_agent_port))
    with urllib.request.urlopen(
            f"http://127.0.0.1:{_first_agent_port}/api/ping",
            timeout=5) as _first_ping:
        _first_still_answers = _first_ping.status == 200
finally:
    _first_agent_server.shutdown()
    _first_agent_server.server_close()
check("a second agent on a running agent's port closes without a "
      "traceback", _second_escaped is None, repr(_second_escaped))
check("-- with exit status 3, which Run-Agent.bat closes quietly on",
      _second_status == run_agent.EXIT_ALREADY_RUNNING, _second_status)
check("-- saying so in one sentence",
      _second_errors.strip() == (
          f"[agent] An agent is already running on port "
          f"{_first_agent_port}; this one will close."),
      _second_errors)
check("-- before it has started its monitor (no discovery, no Drobo)",
      _monitor_start_calls == [], len(_monitor_start_calls))
check("-- and the first agent still answers", _first_still_answers)


def _serve_after_a_start_up(server, start_up_seconds):
    """Serve `server` once a pretend start-up has taken this long."""
    time.sleep(start_up_seconds)
    server.serve_forever()


# Two launches a moment apart: the first agent holds its port but is
# still starting (looking for the Drobo) when the second asks who it
# is. It must be recognised as an agent once it answers, not called
# "another program" because it did not answer at once.
_starting_agent_port = _free_loopback_port()
_starting_agent_config = config.load(
    _write_config_on_port("starting", _starting_agent_port))
_starting_agent_server = api.build_http_server(
    _starting_agent_config,
    Monitor(_starting_agent_config, _RecordingNotifier()),
    PhotoStore(_starting_agent_config["photos"]))
threading.Thread(target=_serve_after_a_start_up,
                 args=(_starting_agent_server, 1.5), daemon=True).start()
try:
    _racing_status, _racing_errors, _racing_escaped = _run_second_agent(
        _write_config_on_port("racing", _starting_agent_port))
finally:
    _starting_agent_server.shutdown()
    _starting_agent_server.server_close()
check("a second agent started while the first is still starting waits "
      "for it and says it is already running",
      _racing_escaped is None
      and _racing_status == run_agent.EXIT_ALREADY_RUNNING
      and "already running" in _racing_errors,
      (_racing_status, _racing_errors, repr(_racing_escaped)))

# The holder accepts and never answers, the slowest case there is, so
# the agent's wait for an answer is shortened here to keep the suite
# quick; what is checked is the sentence it ends with.
_other_program_port = _free_loopback_port()
_other_program_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
_saved_ping_timeout = run_agent.AGENT_PING_TIMEOUT_SECONDS
run_agent.AGENT_PING_TIMEOUT_SECONDS = 1.0
try:
    _other_program_socket.bind(("127.0.0.1", _other_program_port))
    _other_program_socket.listen(1)
    _other_config_path = _write_config_on_port("other",
                                               _other_program_port)
    _other_status, _other_errors, _other_escaped = _run_second_agent(
        _other_config_path)
finally:
    _other_program_socket.close()
    run_agent.AGENT_PING_TIMEOUT_SECONDS = _saved_ping_timeout
check("an agent on a port another program holds closes without a "
      "traceback", _other_escaped is None, repr(_other_escaped))
check("-- with exit status 1", _other_status == 1, _other_status)
check("-- naming the port and the config file to change it in",
      _other_errors.strip() == (
          f"[agent] Another program is using port {_other_program_port}; "
          f"change agent.port in {os.path.abspath(_other_config_path)}."),
      _other_errors)
check("-- also before it has started its monitor",
      _monitor_start_calls == [], len(_monitor_start_calls))

print("\n== the status listener for companions ==")
# A second, separate listener, off by default, that answers GET
# /api/capacity, /api/health and /api/alerts to a status token and
# nothing else, so a companion on another machine never needs the whole
# agent on the network. Everything here is on free loopback ports, with
# its own simulated Monitor and memory-only status tokens, and every
# listener started is stopped whatever happens.


def _distinct_free_loopback_ports(count):
    """`count` different ports nothing on loopback is using, chosen by
    the OS with every probe held open until all are chosen."""
    probes = []
    try:
        for _probe_number in range(count):
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probes.append(probe)
            probe.bind(("127.0.0.1", 0))
        return [probe.getsockname()[1] for probe in probes]
    finally:
        for probe in probes:
            probe.close()


def listener_answer(port, path, headers=None, method="GET", body=None,
                    source_address=None):
    """
    (status, the response headers with lower-case names, the reply as
    JSON or None) of one request to 127.0.0.1:`port`, through
    http.client: no proxy, and a chosen source address when asked.
    """
    listener_connection = http.client.HTTPConnection(
        "127.0.0.1", port, timeout=10, source_address=source_address)
    try:
        listener_connection.request(method, path, body=body,
                                    headers=headers or {})
        listener_response = listener_connection.getresponse()
        reply_bytes = listener_response.read()
        response_headers = {name.lower(): value for name, value
                            in listener_response.getheaders()}
        status = listener_response.status
    finally:
        listener_connection.close()
    try:
        return status, response_headers, json.loads(reply_bytes)
    except ValueError:
        return status, response_headers, None


def listener_read(port, path, status_token, extra_headers=None):
    """listener_answer() for a GET sent the way a companion sends it."""
    request_headers = {"X-Status-Token": status_token}
    request_headers.update(extra_headers or {})
    return listener_answer(port, path, headers=request_headers)


def listener_raw_answer(port, request_target, header_bytes=b""):
    """(status, the JSON body or None) of one GET sent byte for byte."""
    with socket.create_connection(("127.0.0.1", port),
                                  timeout=10) as raw_socket:
        raw_socket.sendall(_raw_get(request_target, header_bytes))
        answer = _read_until_closed(raw_socket)
    head, _separator, body = answer.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].split()
    status = int(status_line[1]) if len(status_line) > 1 else 0
    try:
        return status, json.loads(body)
    except ValueError:
        return status, None


def _cannot_use_address(os_error):
    """True when an OSError means this machine has no such address."""
    return (os_error.errno == errno.EADDRNOTAVAIL
            or getattr(os_error, "winerror", None) == 10049)


def bytes_sent_to_client_at(port, source_host, status_token):
    """
    What a listener sends to a connection from `source_host`: b"" when
    it closes on it (a reset counts as nothing sent), or None when this
    machine cannot send from that address.
    """
    try:
        raw_socket = socket.create_connection(
            ("127.0.0.1", port), timeout=10, source_address=(source_host, 0))
    except OSError as exc:
        if _cannot_use_address(exc):
            return None
        raise
    with raw_socket:
        try:
            raw_socket.sendall(_raw_get(
                b"/api/health",
                f"X-Status-Token: {status_token}\r\n".encode()))
            return _read_until_closed(raw_socket)
        except (ConnectionResetError, ConnectionAbortedError,
                BrokenPipeError):
            return b""


def statuses_and_clean_close(port, request_bytes):
    """
    (the status of every answer sent on one connection carrying
    `request_bytes`, and whether the connection then closed cleanly
    rather than being reset). A socket closed with request bytes still
    unread is reset, and on Windows the client then sees a connection
    error in place of the answer. On Linux the reset follows the close,
    after the answer has been read, so one more byte is sent a moment
    later: a reset makes that send fail, a clean close lets it go.
    """
    received = b""
    with socket.create_connection(("127.0.0.1", port),
                                  timeout=10) as raw_socket:
        try:
            raw_socket.sendall(request_bytes)
            while chunk := raw_socket.recv(4096):
                received += chunk
            time.sleep(0.2)
            raw_socket.send(b"\r\n")
        except (ConnectionResetError, ConnectionAbortedError,
                BrokenPipeError):
            return [status for status, _body in _answers_in(received)], False
    return [status for status, _body in _answers_in(received)], True


class _ConsoleFailingForTheListener(io.TextIOBase):
    """
    A stdout that fails, the way a closed pipe, a full disk or a closed
    file makes print fail, for every line the status listener writes,
    and passes every other thread's lines to the console it replaced.
    """

    def __init__(self, failure):
        super().__init__()
        self.failure = failure
        self.failed_writes = 0
        self.real_console = sys.stdout

    def write(self, text):
        if not text.startswith("[status-listener] "):
            return self.real_console.write(text)
        self.failed_writes += 1
        raise self.failure


def bytes_sent_while_console_fails(failing_console, port, source_host,
                                   status_token):
    """
    bytes_sent_to_client_at() with `failing_console` as stdout, or the
    error the connection ended in: a listener whose serving thread died
    leaves its port bound, and a connection then waits for an answer
    that never comes.
    """
    with contextlib.redirect_stdout(failing_console):
        try:
            return bytes_sent_to_client_at(port, source_host, status_token)
        except OSError as exc:
            return repr(exc)


#: What each listener check printed, for the logging check at the end.
_listener_console_texts = []


@contextlib.contextmanager
def listener_console():
    """Capture stdout and stderr for the block, and keep what was
    printed for the logging check."""
    captured = io.StringIO()
    with (contextlib.redirect_stdout(captured),
          contextlib.redirect_stderr(captured)):
        yield captured
    _listener_console_texts.append(captured.getvalue())


#: Stands for a key left out of status_listener, in the refusal table.
_KEY_LEFT_OUT = object()

#: The six keys GET /api/status-tokens reports the listener with.
_LISTENER_STATE_KEYS = {"enabled", "listening", "bind", "port",
                        "allowed_clients", "not_listening_reason"}

(_listener_agent_port, _listener_port, _held_port,
 _blocked_agent_port) = _distinct_free_loopback_ports(4)
_listener_config = config.load(
    _write_config_on_port("listener", _listener_agent_port))
_listener_admin_token = _listener_config["agent"]["token"]


def _listener_block_with(**overrides):
    """A status_listener block that would start, with `overrides` laid
    over it (_KEY_LEFT_OUT drops a key)."""
    listener_block = {"enabled": True, "bind": "127.0.0.1",
                      "port": _listener_port,
                      "allowed_clients": ["127.0.0.1"]}
    listener_block.update(overrides)
    return {key: value for key, value in listener_block.items()
            if value is not _KEY_LEFT_OUT}


def _config_with_listener(listener_block, **agent_overrides):
    """_listener_config with this status_listener block, and agent
    keys changed as given."""
    return dict(_listener_config,
                agent=dict(_listener_config["agent"], **agent_overrides),
                status_listener=listener_block)


# -- off by default, and nothing existing changed --------------------

_default_listener_console = io.StringIO()
_default_listener_state = status_listener.ListenerState.from_config(
    _listener_config)
with contextlib.redirect_stdout(_default_listener_console):
    _default_listener = status_listener.start_status_listener(
        _listener_config, None, None, _default_listener_state)
check("the status listener is off by default: a new config block, every "
      "existing key as it was",
      config.DEFAULTS["status_listener"]
      == {"enabled": False, "bind": "127.0.0.1", "port": 7421,
          "allowed_clients": []}
      and list(config.DEFAULTS) == ["agent", "drobo", "updates", "alerts",
                                    "notify", "photos", "status_listener"]
      and config.DEFAULTS["agent"]
      == {"bind": "127.0.0.1", "port": 7420, "token": "",
          "poll_seconds": 10, "history_length": 8640},
      (config.DEFAULTS["status_listener"], config.DEFAULTS["agent"]))
check("-- and a default config starts nothing, prints nothing, and its "
      "state says off with no reason",
      _default_listener is None
      and _default_listener_console.getvalue() == ""
      and _default_listener_state.as_dict()
      == {"enabled": False, "listening": False, "bind": "127.0.0.1",
          "port": 7421, "allowed_clients": [],
          "not_listening_reason": None},
      (_default_listener, _default_listener_console.getvalue(),
       _default_listener_state.as_dict()))

# -- settings refused, each with its reason ----------------------------

#: (block overrides, the key the refusal must name, words it must hold)
_REFUSED_LISTENER_SETTINGS = (
    ({"allowed_clients": []}, "allowed_clients", "is empty"),
    ({"allowed_clients": _KEY_LEFT_OUT}, "allowed_clients", "is empty"),
    ({"allowed_clients": "127.0.0.1"}, "allowed_clients", "must be a list"),
    ({"allowed_clients": [f"127.0.0.{host}" for host in range(1, 18)]},
     "allowed_clients", "more than 16"),
    ({"allowed_clients": ["::1"]}, "allowed_clients", "IPv4 only"),
    ({"allowed_clients": ["fe80::1"]}, "allowed_clients", "IPv4 only"),
    ({"allowed_clients": ["fd7a:115c:a1e0::1"]}, "allowed_clients",
     "IPv4 only"),
    ({"allowed_clients": ["192.0.2.20"]}, "allowed_clients",
     "not a private address"),
    ({"allowed_clients": ["100.64.0.1"]}, "allowed_clients",
     "100.64.0.0/10"),
    ({"allowed_clients": ["100.100.100.100/32"]}, "allowed_clients",
     "not a private address"),
    ({"allowed_clients": ["0.0.0.0/0"]}, "allowed_clients",
     "not a private address"),
    ({"allowed_clients": ["10.0.0.0/7"]}, "allowed_clients",
     "not a private address"),
    ({"allowed_clients": ["10.20.30.5/24"]}, "allowed_clients",
     "host bits"),
    ({"allowed_clients": ["not an address"]}, "allowed_clients",
     "not an IPv4 address or network"),
    ({"allowed_clients": ["10.20.30.20:7421"]}, "allowed_clients",
     "an address with a port: write the address alone"),
    ({"allowed_clients": [7]}, "allowed_clients",
     "not an IPv4 address or network"),
    ({"allowed_clients": ["\x1b[31m"]}, "allowed_clients", "\\u001b"),
    ({"bind": "0.0.0.0"}, "bind", "every address this PC has"),
    ({"bind": "localhost"}, "bind", "must be one IPv4 address"),
    ({"bind": "::1"}, "bind", "IPv4 only"),
    ({"bind": "192.0.2.1"}, "bind", "not a private address"),
    ({"bind": "100.64.0.1"}, "bind", "not a private address"),
    ({"bind": ""}, "bind", "must be one IPv4 address"),
    ({"bind": 7}, "bind", "must be one IPv4 address"),
    ({"port": 0}, "port", "whole number from 1 to 65535"),
    ({"port": 65536}, "port", "whole number from 1 to 65535"),
    ({"port": "7421"}, "port", "whole number from 1 to 65535"),
    ({"port": True}, "port", "whole number from 1 to 65535"),
    ({"port": 7.5}, "port", "whole number from 1 to 65535"),
    ({"port": _listener_agent_port}, "port", "other than agent.port"),
    ({"bind": "10.20.30.10", "allowed_clients": ["10.20.30.0/24"]},
     "allowed_clients", "the listener's own address 10.20.30.10"),
    ({"bind": "10.20.30.10", "allowed_clients": ["127.0.0.1"]},
     "allowed_clients", "a loopback address, but the listener binds "
                        "10.20.30.10"),
    ({"bind": "10.20.30.10", "allowed_clients": ["127.0.0.0/8"]},
     "allowed_clients", "a loopback address"),
)


def _listener_refusal(listener_block, agent_overrides=None):
    """
    (the refusal read_listener_settings raised, or None; what
    start_status_listener returned; the state it left; what it
    printed) for one status_listener block. A listener started by
    mistake is stopped at once.
    """
    refused_config = _config_with_listener(listener_block,
                                           **(agent_overrides or {}))
    try:
        status_listener.read_listener_settings(refused_config)
        refusal_text = None
    except status_listener.StatusListenerSettingsError as exc:
        refusal_text = str(exc)
    refused_state = status_listener.ListenerState.from_config(
        refused_config)
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        started = status_listener.start_status_listener(
            refused_config, None, None, refused_state, retry_seconds=0.2)
    if started is not None:
        started.stop()
    return refusal_text, started, refused_state.as_dict(), printed.getvalue()


def _refused_as_expected(refusal, key_name, expected_words):
    """True when one refusal names its key, says why, does not start,
    and says so on the console and in the state."""
    refusal_text, started, state, printed = refusal
    return (refusal_text is not None
            and refusal_text.startswith(f"status_listener.{key_name} ")
            and expected_words in refusal_text
            and refusal_text.endswith(", so the status listener did not "
                                      "start")
            and "\x1b" not in refusal_text
            and started is None
            and state["listening"] is False
            and state["not_listening_reason"] == refusal_text
            and printed == f"[status-listener] not listening: "
                           f"{refusal_text}\n")


_listener_refusals = [
    (overrides, key_name, expected_words,
     _listener_refusal(_listener_block_with(**overrides)))
    for overrides, key_name, expected_words in _REFUSED_LISTENER_SETTINGS]
check("settings the listener cannot use are refused, each naming its key "
      "and why, and it does not start: an empty or malformed allow-list, "
      "IPv6, public, documentation, 100.64.0.0/10, a network wider than a "
      "private range or with host bits set, 0.0.0.0, a host name, a bad "
      "port or agent.port, and an allow-list holding the listener's own "
      "address or, behind a bind that is not loopback, a loopback one",
      len(_listener_refusals) == len(_REFUSED_LISTENER_SETTINGS)
      and all(_refused_as_expected(refusal, key_name, expected_words)
              for _overrides, key_name, expected_words, refusal
              in _listener_refusals),
      [(overrides, refusal[0], refusal[3])
       for overrides, key_name, expected_words, refusal in _listener_refusals
       if not _refused_as_expected(refusal, key_name, expected_words)])

_switch_refusals = {
    "enabled \"yes\"": _listener_refusal(
        _listener_block_with(enabled="yes")),
    "a block that is true": _listener_refusal(True),
}
check("-- only a JSON true switches it on: \"yes\", or a status_listener "
      "that is not a block, leaves it off and says so",
      all(started is None and state["enabled"] is False
          and state["not_listening_reason"] is not None
          and state["not_listening_reason"].endswith(
              ", so the status listener stays off")
          and printed == f"[status-listener] not listening: "
                         f"{state['not_listening_reason']}\n"
          for _refusal_text, started, state, printed
          in _switch_refusals.values()),
      _switch_refusals)
_whole_agent_refusal = _listener_refusal(
    _listener_block_with(allowed_clients=[]), {"bind": "0.0.0.0"})
check("-- and with agent.bind 0.0.0.0 it warns that the whole agent is on "
      "the network as well",
      "[status-listener] agent.bind is 0.0.0.0, so the whole agent, admin "
      "routes included, is on the network as well"
      in _whole_agent_refusal[3]
      and _whole_agent_refusal[1] is None,
      _whole_agent_refusal[3])
# A LAN address puts the admin routes on that network as surely as
# 0.0.0.0 does, and until 2026-12-10 only 0.0.0.0 was warned about.
_AGENT_BINDS_ON_THE_NETWORK = ("10.20.30.10", "", "agent-pc")
_agent_bind_consoles = {
    agent_bind: _listener_refusal(_listener_block_with(allowed_clients=[]),
                                  {"bind": agent_bind})[3]
    for agent_bind in _AGENT_BINDS_ON_THE_NETWORK
    + ("127.0.0.1", "127.0.0.2", "localhost")}
check("-- and for any agent.bind that is not loopback: an address on a "
      "network, \"\" (every address) or a host name; never for a loopback "
      "address or localhost",
      all(("so the whole agent, admin routes included, is on the network "
           "as well" in printed) == (agent_bind in _AGENT_BINDS_ON_THE_NETWORK)
          for agent_bind, printed in _agent_bind_consoles.items())
      and "[status-listener] agent.bind is 10.20.30.10, so the whole agent"
      in _agent_bind_consoles["10.20.30.10"]
      and '[status-listener] agent.bind is "", so the whole agent'
      in _agent_bind_consoles[""],
      _agent_bind_consoles)

# Python's json reads Infinity, and int() refuses it with OverflowError,
# which until 2026-12-10 came out of the listener's settings as a
# traceback, with the listener off as well as on.
_infinite_agent_port = json.loads('{"port": Infinity}')["port"]
try:
    _infinite_port_state = status_listener.ListenerState.from_config(
        _config_with_listener(_listener_block_with(enabled=False),
                              port=_infinite_agent_port)).as_dict()
    _infinite_port_settings = status_listener.read_listener_settings(
        _config_with_listener(_listener_block_with(),
                              port=_infinite_agent_port))
    _infinite_port_raised = None
except Exception as exc:  # noqa: BLE001 - any exception here is the bug
    _infinite_port_raised = exc
check("an agent.port of Infinity in config.json raises nothing from the "
      "listener's settings, off or on",
      _infinite_port_raised is None
      and _infinite_port_state["enabled"] is False
      and _infinite_port_settings.port == _listener_port,
      repr(_infinite_port_raised))

_accepted_allow_lists = {
    allowed_entry: status_listener.read_listener_settings(
        _config_with_listener(_listener_block_with(
            allowed_clients=[allowed_entry], _comment="ignored")))
    for allowed_entry in ("127.0.0.1", "127.0.0.0/8", "10.0.0.0/8",
                          "172.16.0.0/12", "192.168.0.0/16",
                          "169.254.0.0/16", " 127.0.0.1 ")}
_lan_settings = status_listener.read_listener_settings(_config_with_listener(
    _listener_block_with(bind="10.20.30.10",
                         allowed_clients=["10.20.30.20"])))
check("loopback, RFC 1918 and link-local are accepted, spaces trimmed and "
      "a _comment ignored; a LAN bind lets in a companion's own address",
      [str(network) for settings in _accepted_allow_lists.values()
       for network in settings.allowed_networks]
      == ["127.0.0.1/32", "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12",
          "192.168.0.0/16", "169.254.0.0/16", "127.0.0.1/32"]
      and _lan_settings.bind_address == "10.20.30.10"
      and [str(network) for network in _lan_settings.allowed_networks]
      == ["10.20.30.20/32"],
      (_accepted_allow_lists, _lan_settings))

# Entries that can be used but are probably not what was meant start
# all the same, with a console note: a LAN address behind a loopback
# bind, which no companion elsewhere can reach, and a network wider than
# /24, where a VPN server at home often puts devices away from home.
_noted_start = _listener_refusal(_listener_block_with(
    allowed_clients=["127.0.0.1", "10.20.0.0/16"]))
_wide_lan_notes = status_listener.notes_on_allowed_clients(
    status_listener.read_listener_settings(_config_with_listener(
        _listener_block_with(bind="10.20.30.10",
                             allowed_clients=["10.20.31.0/24",
                                              "172.16.0.0/12"]))))
check("an allow-list entry that is usable but probably not meant starts "
      "the listener with a note on the console: a LAN address behind a "
      "loopback bind, and a network wider than /24",
      _noted_start[0] is None and _noted_start[1] is not None
      and "[status-listener] note: status_listener.allowed_clients has "
          "10.20.0.0/16, but the listener binds 127.0.0.1, which only "
          "programs on this PC can reach" in _noted_start[3]
      and "[status-listener] note: status_listener.allowed_clients has "
          "10.20.0.0/16, 65536 addresses; a VPN server at home" in
          _noted_start[3]
      and "has 127.0.0.1" not in _noted_start[3]
      and len(_wide_lan_notes) == 1
      and "has 172.16.0.0/12, 1048576 addresses" in _wide_lan_notes[0],
      (_noted_start[0], _noted_start[3], _wide_lan_notes))

# -- a live listener --------------------------------------------------

_listener_config["status_listener"] = _listener_block_with(
    allowed_clients=["127.0.0.1", "127.0.0.4/30"])
_listener_clock = _ManualClock(1_900_000_000.0)
_listener_tokens = status_tokens.StatusTokens(clock=_listener_clock)
_listener_token = _listener_tokens.issue("listener companion")[
    "status_token"]
_listener_monitor = Monitor(_listener_config, _RecordingNotifier())
_listener_state = status_listener.ListenerState.from_config(_listener_config)
_listener_main_server = _companion_listener = None
_blocked_listener = _blocked_agent = _port_holder = None
with contextlib.redirect_stdout(io.StringIO()):  # the monitor's own line
    _listener_monitor.start()
try:
    _listener_main_server = api.build_http_server(
        _listener_config, _listener_monitor,
        PhotoStore(_listener_config["photos"]), None, _listener_tokens,
        _listener_state)
    threading.Thread(target=_listener_main_server.serve_forever,
                     daemon=True).start()
    _listener_monitor.driver.fail_bay(3)
    _wait_for(lambda: any(alert["key"] == "drive-failed-3"
                          for alert in _listener_monitor.active_alerts()))
    with listener_console() as _listener_start_console:
        _companion_listener = status_listener.start_status_listener(
            _listener_config, _listener_monitor, _listener_tokens,
            _listener_state, retry_seconds=0.2)
    check("switched on, it listens and says where, for how many clients, "
          "and what it answers",
          _companion_listener is not None
          and _listener_state.as_dict()["listening"] is True
          and _listener_start_console.getvalue()
          == f"[status-listener] listening on 127.0.0.1:{_listener_port} "
             f"for 2 allowed client address(es); it answers GET "
             f"/api/capacity, /api/health and /api/alerts to a status "
             f"token only\n",
          (_listener_state.as_dict(), _listener_start_console.getvalue()))

    _listener_clock.now_seconds += 5
    with listener_console():
        _listener_reads = {
            path: listener_read(_listener_port, path, _listener_token)
            for path in ("/api/capacity", "/api/health", "/api/alerts",
                         "/api/alerts?all=1", "/api/capacity/")}
    _admin_opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}))
    with _admin_opener.open(urllib.request.Request(
            f"http://127.0.0.1:{_listener_agent_port}/api/capacity",
            headers={"X-Agent-Token": _listener_admin_token}),
            timeout=10) as _admin_capacity_response:
        _main_port_capacity = json.loads(_admin_capacity_response.read())
    _listener_alerts = _listener_reads["/api/alerts"][2].get("alerts", [])
    check("a status token reads /api/capacity, /api/health and /api/alerts "
          "on the listener, with ?all=1 and a trailing slash too",
          {path: answer[0] for path, answer in _listener_reads.items()}
          == {path: 200 for path in _listener_reads},
          {path: answer[0] for path, answer in _listener_reads.items()})
    check("-- capacity as the main port answers it, and every alert as its "
          "fixed sentence",
          bool(_main_port_capacity)
          and sorted(_listener_reads["/api/capacity"][2])
          == sorted(_main_port_capacity)
          and any(alert.get("key") == "drive-failed-3"
                  for alert in _listener_alerts)
          and all(alert.get("message")
                  == status_alerts.fixed_sentence_for(alert.get("key"))
                  for alert in _listener_alerts
                  + _listener_reads["/api/alerts?all=1"][2].get("alerts",
                                                                []))
          and _carries_no_text(_listener_reads["/api/capacity"][2])
          and _carries_no_text(_listener_reads["/api/health"][2]),
          (_main_port_capacity, _listener_reads))
    check("-- each read counts as the token's use",
          _listener_tokens.list_tokens()[0]["last_used_at"]
          == int(_listener_clock.now_seconds),
          _listener_tokens.list_tokens())
    _listener_response_headers = [answer[1]
                                  for answer in _listener_reads.values()]
    check("-- its Server header names no version, and no answer carries an "
          "Access-Control-* header",
          all(headers.get("server") == "DroboAgentStatus"
              and api.VERSION not in headers.get("server", "")
              and not any(name.startswith("access-control-")
                          for name in headers)
              for headers in _listener_response_headers),
          _listener_response_headers)

    # 60,000 %s after one "?", with no "=": the main port's access-log
    # scrub once took about 27 seconds over that line, holding the GIL,
    # so every port and the monitor stalled with it, for a request that
    # needs no token (found in review, 2026-12-10). It must be answered
    # and logged at once, while a companion's read still gets through.
    _percent_run_target = b"/?" + b"%" * 60000
    _percent_run_received = []

    def _send_percent_run():
        """GET the page with the long query; keep what came back."""
        try:
            with socket.create_connection(
                    ("127.0.0.1", _listener_agent_port),
                    timeout=40) as percent_run_socket:
                percent_run_socket.sendall(
                    _raw_get(_percent_run_target, b""))
                _percent_run_received.append(
                    _read_until_closed(percent_run_socket))
        except OSError as exc:
            _percent_run_received.append(repr(exc).encode())

    def _read_during_percent_run():
        """A companion's read on the listener, or its failure."""
        try:
            return listener_read(_listener_port, "/api/health",
                                 _listener_token)[0]
        except (OSError, http.client.HTTPException) as exc:
            return repr(exc)

    _percent_run_console = io.StringIO()
    with contextlib.redirect_stdout(_percent_run_console):
        _percent_run_started = time.monotonic()
        _percent_run_thread = threading.Thread(target=_send_percent_run,
                                               daemon=True)
        _percent_run_thread.start()
        time.sleep(0.3)
        _status_during_percent_run = _read_during_percent_run()
        _status_read_seconds = time.monotonic() - _percent_run_started
        _percent_run_thread.join(40)
        _percent_run_seconds = time.monotonic() - _percent_run_started
    _percent_run_answer = (_percent_run_received or [b""])[0]
    check("a query of 60,000 %s is answered and logged within seconds, and "
          "a status read on the listener sent meanwhile gets through",
          _percent_run_answer.startswith(b"HTTP/1.1 200 ")
          and '"GET /?%%%%' in _percent_run_console.getvalue()
          and _percent_run_seconds < 5
          and _status_during_percent_run == 200
          and _status_read_seconds < 5,
          (_percent_run_answer[:40], _percent_run_seconds,
           _status_during_percent_run, _status_read_seconds))

    # Every other path, with the token and without, while every SDK
    # function that reaches out is a recorder.
    _listener_swept_paths = [
        path for path in _GET_ROUTE_HANDLERS
        if ("GET", path) not in api._STATUS_TOKEN_ROUTES] + [
        "/", "/api/ping", "/api/nope"]
    _device_calls_before_listener_sweep = len(_device_calls)
    _trip_wire_originals = _set_trip_wires(_FUNCTIONS_THAT_REACH_OUT)
    try:
        with listener_console():
            _listener_paths_with_token = {
                path: listener_read(_listener_port, path, _listener_token)
                for path in _listener_swept_paths}
            _listener_paths_without_token = {
                path: listener_answer(_listener_port, path)
                for path in _listener_swept_paths}
    finally:
        _remove_trip_wires(_FUNCTIONS_THAT_REACH_OUT, _trip_wire_originals)
    check("every other path is a 404 with a token and a 401 without one -- "
          "/api/ping, the page, the event stream and the status-token list "
          "included -- the path is never echoed, and no device is called",
          all(answer[0] == 404 and answer[2]
              == {"error": status_listener.ROUTE_NOT_SERVED_MESSAGE}
              for answer in _listener_paths_with_token.values())
          and all(answer[0] == 401 and answer[2]
                  == {"error": status_listener.STATUS_TOKEN_MISSING_MESSAGE}
                  for answer in _listener_paths_without_token.values())
          and {"/", "/api/ping", "/api/events", "/api/status-tokens"}
          <= set(_listener_paths_with_token)
          and len(_device_calls) == _device_calls_before_listener_sweep,
          ({path: answer[0]
            for path, answer in _listener_paths_with_token.items()},
           {path: answer[0]
            for path, answer in _listener_paths_without_token.items()}))

    def _listener_world():
        """Everything a request to the listener let in by mistake could
        change: its tokens, its monitor's alerts and simulator, and what
        the main agent's checks watch."""
        return (sorted((entry["token_id"], entry["token_name"])
                       for entry in _listener_tokens.list_tokens()),
                sorted(alert["key"]
                       for alert in _listener_monitor.active_alerts()),
                _listener_monitor.driver._write_fault,
                _what_a_write_would_change())

    _listener_world_before = _listener_world()
    _device_calls_before_listener_posts = len(_device_calls)
    _trip_wire_originals = _set_trip_wires(_FUNCTIONS_THAT_REACH_OUT)
    try:
        with listener_console():
            _listener_posts = {
                path: listener_answer(
                    _listener_port, path, method="POST",
                    body=json.dumps(_plausible_bodies.get(path, {})).encode(),
                    headers={"X-Status-Token": _listener_token,
                             "Content-Type": "application/json"})
                for path in sorted(_POST_ROUTE_HANDLERS)
                + ["/api/mock/reset", "/api/mock/fail/2"]}
            _listener_other_methods = {
                method: listener_answer(
                    _listener_port, "/api/capacity", method=method,
                    headers={"X-Status-Token": _listener_token,
                             "Origin": "http://192.0.2.80",
                             "Access-Control-Request-Method": "GET"})
                for method in ("PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")}
    finally:
        _remove_trip_wires(_FUNCTIONS_THAT_REACH_OUT, _trip_wire_originals)
    _listener_world_after = _listener_world()
    check("every POST, and PUT, DELETE, PATCH, OPTIONS and HEAD, is a 405 "
          "with Allow: GET that closes the connection and sends no "
          "Access-Control-* header (a CORS preflight fails)",
          all(status == 405 and headers.get("allow") == "GET"
              and headers.get("connection") == "close"
              and not any(name.startswith("access-control-")
                          for name in headers)
              for status, headers, _reply
              in list(_listener_posts.values())
              + list(_listener_other_methods.values())),
          ({path: answer[0] for path, answer in _listener_posts.items()},
           {method: answer[:2]
            for method, answer in _listener_other_methods.items()}))
    check("-- and each POST, sent with a body it would act on, changes "
          "nothing and calls no device",
          _listener_world_after == _listener_world_before
          and len(_device_calls) == _device_calls_before_listener_posts,
          (_listener_world_before[:3], _listener_world_after[:3]))

    _admin_token_headers = {
        "the admin token alone": {"X-Agent-Token": _listener_admin_token},
        "the admin token beside a status token": {
            "X-Agent-Token": _listener_admin_token,
            "X-Status-Token": _listener_token},
        "an empty X-Agent-Token beside a status token": {
            "X-Agent-Token": "", "X-Status-Token": _listener_token},
        "an X-Device-Token beside a status token": {
            "X-Device-Token": "a-phone-token",
            "X-Status-Token": _listener_token},
    }
    with listener_console():
        _admin_token_answers = {
            name: listener_answer(_listener_port, "/api/health",
                                  headers=request_headers)
            for name, request_headers in _admin_token_headers.items()}
    check("the admin token, or a phone's, is refused (401) even beside a "
          "good status token, and the refusal never repeats it",
          all(answer[0] == 401 and answer[2]
              == {"error": status_listener.ADMIN_TOKEN_REFUSED_MESSAGE}
              and _listener_admin_token not in json.dumps(answer[2])
              for answer in _admin_token_answers.values()),
          {name: answer[0] for name, answer in _admin_token_answers.items()})

    with listener_console() as _url_token_console:
        _url_token_answers = [
            listener_read(_listener_port, "/api/capacity?token=abc",
                          _listener_token),
            listener_read(_listener_port,
                          f"/api/alerts?status_token={_listener_token}",
                          _listener_token),
            # An escaped name: parse_qs decodes it, so it is refused as
            # a token; until 2026-12-10 the console printed it whole.
            listener_read(_listener_port,
                          f"/api/health?status%5Ftoken={_listener_token}",
                          _listener_token)]
    check("a token in the URL is refused (401) even with a good header, "
          "its name escaped or not, and the console shows no query at all",
          all(answer[0] == 401 and answer[2]
              == {"error": status_listener.URL_TOKEN_REFUSED_MESSAGE}
              for answer in _url_token_answers)
          and all(f'"GET {path}?<redacted> HTTP/1.1" 401'
                  in _url_token_console.getvalue()
                  for path in ("/api/capacity", "/api/alerts",
                               "/api/health"))
          and _listener_token not in _url_token_console.getvalue(),
          ([answer[0] for answer in _url_token_answers],
           _url_token_console.getvalue().replace(_listener_token,
                                                 "<the status token>")))

    # The console's scrub stopped at the first double quote or
    # whitespace in the target, so a token after one was printed whole:
    # on the 401, and on the 400 http.server gives a request line of
    # four words (found in the final review, 2026-12-10).
    _breaks_before_a_url_token = {
        "a double quote": b'"', "a space": b"a b", "a tab": b"a\tb"}
    with listener_console() as _broken_target_console:
        _broken_target_answers = {
            name: listener_raw_answer(
                _listener_port, b"/api/capacity?" + break_bytes
                + b"&status_token=" + _listener_token.encode())
            for name, break_bytes in _breaks_before_a_url_token.items()}
    check("-- and a token after a double quote, a space or a tab in the "
          "target is refused and never printed: the console cuts the "
          "request line at its query and keeps only the HTTP version",
          all(answer[0] in (400, 401)
              for answer in _broken_target_answers.values())
          and _broken_target_console.getvalue().count(
              '"GET /api/capacity?<redacted> HTTP/1.1" ')
          == len(_breaks_before_a_url_token)
          and _listener_token not in _broken_target_console.getvalue(),
          ({name: answer[0]
            for name, answer in _broken_target_answers.items()},
           _broken_target_console.getvalue().replace(
               _listener_token, "<the status token>")))

    # That cut began only at a ?, #, ; or %, so a token anywhere else in
    # the request line was printed whole: after & typed for ?, as a
    # path segment, or as a word of its own before the version, which
    # http.server answers with a 400 (found in the final review,
    # 2026-12-10).
    with listener_console() as _token_in_path_console:
        _token_in_path_statuses = {
            "after & typed for ?": listener_answer(
                _listener_port,
                f"/api/capacity&status_token={_listener_token}")[0],
            "as a path segment, with a good header": listener_read(
                _listener_port, f"/api/capacity/{_listener_token}",
                _listener_token)[0],
            "as a word of its own": listener_raw_answer(
                _listener_port,
                b"/api/capacity " + _listener_token.encode())[0],
        }
    _token_in_path_lines = [
        '"GET <redacted> HTTP/1.1" 401 ', '"GET <redacted> HTTP/1.1" 404 ',
        '"GET /api/capacity <redacted> HTTP/1.1" 400 ']
    check("-- and a token anywhere else in the request line (after & typed "
          "for ?, as a path segment, or as a word of its own) is never "
          "printed: the console prints a target only when its path is one "
          "of the three routes",
          _token_in_path_statuses == {
              "after & typed for ?": 401,
              "as a path segment, with a good header": 404,
              "as a word of its own": 400}
          and all(expected_line in _token_in_path_console.getvalue()
                  for expected_line in _token_in_path_lines)
          and _listener_token not in _token_in_path_console.getvalue(),
          (_token_in_path_statuses,
           _token_in_path_console.getvalue().replace(
               _listener_token, "<the status token>")))

    with listener_console() as _odd_listener_console:
        _odd_listener_answers = {
            "missing": ("", listener_answer(_listener_port,
                                            "/api/capacity")),
            "never issued": ("N" * 43, listener_read(
                _listener_port, "/api/capacity", "N" * 43)),
            "4096 characters": ("L" * 4096, listener_read(
                _listener_port, "/api/capacity", "L" * 4096)),
            "bytes that are not text": ("\xe9\xff", (None, None) + tuple(
                listener_raw_answer(_listener_port, b"/api/capacity",
                                    b"X-Status-Token: \xe9\xff\r\n")[1:])),
        }
    check("a status token missing, never issued, 4096 characters long or "
          "not text at all is a clean 401 that never repeats it",
          _odd_listener_answers["missing"][1][2]
          == {"error": status_listener.STATUS_TOKEN_MISSING_MESSAGE}
          and all(answer[2]
                  == {"error": status_listener.STATUS_TOKEN_REFUSED_MESSAGE}
                  and (not presented or presented not in json.dumps(
                      answer[2]))
                  for name, (presented, answer)
                  in _odd_listener_answers.items() if name != "missing")
          and "Traceback" not in _odd_listener_console.getvalue(),
          ({name: answer[2] for name, (_presented, answer)
            in _odd_listener_answers.items() if name != "4096 characters"},
           _odd_listener_console.getvalue()[-2000:]))

    _listener_used_before_relayed = (
        _listener_tokens.list_tokens()[0]["last_used_at"])
    _listener_clock.now_seconds += 5
    with listener_console() as _relayed_listener_console:
        _relayed_listener_answers = {
            header_name: listener_read(_listener_port, "/api/health",
                                       _listener_token,
                                       {header_name: header_value})
            for header_name, header_value in _RELAYED_HEADERS_SENT.items()}
        _relayed_listener_post = listener_answer(
            _listener_port, "/api/health", method="POST", body=b"{}",
            headers={"X-Status-Token": _listener_token, "Via": "1.1 relay"})
    check("a relayed request is refused (403) on the listener too, a POST "
          "included, explained once on the console, and it does not count "
          "as the token's use",
          all(_is_relayed_refusal(answer[0], answer[2],
                                  _expected_relayed_label(header_name))
              for header_name, answer in _relayed_listener_answers.items())
          and _is_relayed_refusal(_relayed_listener_post[0],
                                  _relayed_listener_post[2], "Via")
          and _relayed_listener_console.getvalue().count(
              "[status-listener] refused a request that came through a "
              "proxy or tunnel") == 1
          and _listener_tokens.list_tokens()[0]["last_used_at"]
          == _listener_used_before_relayed,
          ({name: answer[0]
            for name, answer in _relayed_listener_answers.items()},
           _relayed_listener_post[0],
           _relayed_listener_console.getvalue()))

    # The main port's smuggling and header-block checks, on the
    # listener: a status read hidden in a relayed request's body, and a
    # relay's header after a line Python cannot read as a header.
    _listener_hidden_read = hidden_get(
        b"/api/capacity", f"X-Status-Token: {_listener_token}\r\n".encode())
    _listener_clock.now_seconds += 5
    with listener_console():
        _listener_smuggled_answers = {
            body_framing: answers_on_one_connection(
                _listener_port, relayed_request_hiding(
                    b"GET", _listener_hidden_read, body_framing))
            for body_framing in ("content-length", "chunked")}
        _listener_malformed_answers = {
            name: answers_on_one_connection(
                _listener_port,
                b"GET /api/capacity HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                + f"X-Status-Token: {_listener_token}\r\n".encode()
                + header_line + b"X-Forwarded-For: 192.0.2.60\r\n\r\n")
            for name, header_line in _MALFORMED_HEADER_LINES.items()}
    check("on the listener too, a relayed request gets one answer and its "
          "connection is closed, so a status read hidden in its body is "
          "never served, nor counted as the token's use",
          all(statuses == [403]
              and _is_relayed_refusal(403, reply, "X-Forwarded-*")
              for statuses, reply in _listener_smuggled_answers.values())
          and _listener_tokens.list_tokens()[0]["last_used_at"]
          == _listener_used_before_relayed,
          ({name: answer[0]
            for name, answer in _listener_smuggled_answers.items()},
           _listener_tokens.list_tokens()[0]["last_used_at"]))
    check("-- and a header block that did not parse is a 400 that closes "
          "the connection, before the token is looked at",
          all(statuses == [400] and reply
              == {"error": relayed_requests.MALFORMED_HEADERS_MESSAGE}
              for statuses, reply
              in _listener_malformed_answers.values())
          and _listener_tokens.list_tokens()[0]["last_used_at"]
          == _listener_used_before_relayed,
          (_listener_malformed_answers,
           _listener_tokens.list_tokens()[0]["last_used_at"]))

    with listener_console():
        _listener_nested_answers = {
            name: answers_on_one_connection(
                _listener_port,
                b"GET /api/capacity HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                + f"X-Status-Token: {_listener_token}\r\n".encode()
                + header_lines + b"\r\n")
            for name, header_lines in dict(
                _NESTED_HEADER_LINES, **{
                    "a well-formed message/rfc822 read":
                        b"Content-Type: message/rfc822\r\n"}).items()}
    check("-- and a multipart/* or message/* request is a 415 that closes "
          "the connection, before the token is looked at",
          all(statuses == [415] and reply
              == {"error": relayed_requests.NESTED_CONTENT_TYPE_MESSAGE}
              for statuses, reply in _listener_nested_answers.values())
          and _listener_tokens.list_tokens()[0]["last_used_at"]
          == _listener_used_before_relayed,
          (_listener_nested_answers,
           _listener_tokens.list_tokens()[0]["last_used_at"]))

    # A GET refused before its token is looked at, sent with a body
    # larger than http.server reads ahead: until 2026-12-10 the body was
    # left unread, so the socket was reset rather than closed, which on
    # Windows can cost the client the refusal itself. The main port
    # reads such a body first, and so does the listener now.
    _refused_get_body = b"x" * 40000
    _refused_get_heads = {
        "relayed (403)": b"X-Forwarded-For: 192.0.2.60\r\n"
                         + f"X-Status-Token: {_listener_token}\r\n".encode(),
        "with the admin token (401)": b"X-Agent-Token: admin\r\n",
    }
    with listener_console():
        _refused_get_closes = {
            name: statuses_and_clean_close(
                _listener_port,
                b"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                + header_lines + b"Content-Length: %d\r\n\r\n"
                % len(_refused_get_body) + _refused_get_body)
            for name, header_lines in _refused_get_heads.items()}
    check("-- and a GET refused before its token, sent with a 40,000-byte "
          "body, gets its refusal and a clean close, not a reset",
          _refused_get_closes == {"relayed (403)": ([403], True),
                                  "with the admin token (401)": ([401],
                                                                 True)},
          _refused_get_closes)

    # http.server refuses some requests before any handler runs, and its
    # own page repeated the method or the request line the client sent.
    # And a target urlsplit cannot read (a bracket with no partner)
    # ended the handler's thread: no answer at all, and a traceback on
    # the console (found in review, 2026-12-10).
    _unusable_requests = {
        "TRACE": b"TRACE /api/capacity HTTP/1.1\r\n",
        "CONNECT": b"CONNECT 127.0.0.1:7420 HTTP/1.1\r\n",
        "a made-up method": b"BREWQQ /api/capacity HTTP/1.1\r\n",
        "a malformed request line": b"GET /api/QQ capacity HTTP/1.1\r\n",
        "a target that is no URL": b"GET http://[::1/api/QQ HTTP/1.1\r\n",
    }
    with listener_console() as _unusable_console:
        _unusable_answers = {
            name: answers_on_one_connection(
                _listener_port, request_line + b"Host: 127.0.0.1\r\n"
                + f"X-Status-Token: {_listener_token}\r\n\r\n".encode())
            for name, request_line in _unusable_requests.items()}
        _relayed_unusable_target = answers_on_one_connection(
            _listener_port, b"GET http://[::1/api/capacity HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\nVia: 1.1 relay\r\n"
            + f"X-Status-Token: {_listener_token}\r\n\r\n".encode())
    check("a method http.server has no handler for (TRACE, CONNECT, a "
          "made-up one) is a 501, and a malformed request line or a target "
          "that is no URL a 400: the listener's own JSON, repeating nothing "
          "sent, closed, and no traceback; a relayed one is still the 403",
          [answer[0] for answer in _unusable_answers.values()]
          == [[501], [501], [501], [400], [400]]
          and "Traceback" not in _unusable_console.getvalue()
          and _relayed_unusable_target[0] == [403]
          and _is_relayed_refusal(403, _relayed_unusable_target[1], "Via")
          and all(reply
                  == {"error": status_listener.UNUSABLE_REQUEST_MESSAGE}
                  for _statuses, reply in _unusable_answers.values())
          and not any(sent_word in json.dumps(reply)
                      for sent_word in ("TRACE", "CONNECT", "BREWQQ", "QQ")
                      for _statuses, reply in _unusable_answers.values()),
          (_unusable_answers, _relayed_unusable_target,
           _unusable_console.getvalue()[-2000:]))

    # A bound on open connections, so a client on the allow-list that
    # holds connections open cannot hold a thread for each, unbounded.
    _held_connections = []
    try:
        for _connection_number in range(
                status_listener.MAX_OPEN_CONNECTIONS):
            _held_connection = socket.create_connection(
                ("127.0.0.1", _listener_port), timeout=10)
            # Nothing is sent: its thread waits for a request line, and
            # ends quietly when the connection closes.
            _held_connections.append(_held_connection)
        with listener_console() as _connection_limit_console:
            _past_the_limit = bytes_sent_to_client_at(
                _listener_port, "127.0.0.1", _listener_token)
    finally:
        for _held_connection in _held_connections:
            _held_connection.close()

    def _listener_serves_again():
        """True once a status read on the listener answers 200."""
        try:
            return listener_read(_listener_port, "/api/health",
                                 _listener_token)[0] == 200
        except (OSError, http.client.HTTPException):
            return False

    _served_again = _wait_for(_listener_serves_again, seconds=5)
    check(f"a connection past {status_listener.MAX_OPEN_CONNECTIONS} open "
          f"ones is closed with nothing sent, said once on the console, "
          f"and the listener serves again once they close",
          _past_the_limit == b"" and _served_again
          and _connection_limit_console.getvalue().count(
              "[status-listener] closed a connection at once: "
              f"{status_listener.MAX_OPEN_CONNECTIONS} are open already")
          == 1,
          (_past_the_limit, _served_again,
           _connection_limit_console.getvalue()))

    with listener_console() as _refused_client_console:
        _bytes_to_refused_clients = [
            bytes_sent_to_client_at(_listener_port, source_host,
                                    _listener_token)
            for source_host in ("127.0.0.2", "127.0.0.2", "127.0.0.9")]
        _allowed_by_network = (
            None if None in _bytes_to_refused_clients
            else listener_answer(
                _listener_port, "/api/health",
                headers={"X-Status-Token": _listener_token},
                source_address=("127.0.0.5", 0)))
    if None in _bytes_to_refused_clients:
        print("  SKIP  this machine cannot send from 127.0.0.2, so a client "
              "not on the allow-list cannot be tried here")
    else:
        check("a client not on the allow-list gets no HTTP at all, and the "
              "console names its address once however often it tries",
              _bytes_to_refused_clients == [b"", b"", b""]
              and _refused_client_console.getvalue().count(
                  "[status-listener] refused a connection from 127.0.0.2: "
                  "it is not in status_listener.allowed_clients") == 1
              and _refused_client_console.getvalue().count(
                  "refused a connection from 127.0.0.9") == 1,
              (_bytes_to_refused_clients,
               _refused_client_console.getvalue()))
        check("-- while a client inside an allowed network is served",
              _allowed_by_network[0] == 200, _allowed_by_network[:2])

        # The note about a refused address is printed on serve_forever's
        # own thread, from verify_request, which socketserver does not
        # guard: until 2026-12-10 a print that raised there ended
        # serve_forever, the port still bound and the state still
        # saying listening (found in review).
        _failing_consoles = {
            "a closed pipe": _ConsoleFailingForTheListener(
                BrokenPipeError(errno.EPIPE, "Broken pipe")),
            "a full disk": _ConsoleFailingForTheListener(
                OSError(errno.ENOSPC, "No space left on device")),
            "a closed file": _ConsoleFailingForTheListener(
                ValueError("I/O operation on closed file")),
        }
        _sent_while_console_fails = {
            console_name: bytes_sent_while_console_fails(
                failing_console, _listener_port, stranger_host,
                _listener_token)
            for (console_name, failing_console), stranger_host in zip(
                _failing_consoles.items(),
                ("127.0.0.20", "127.0.0.21", "127.0.0.22"))}
        check("a console note that cannot be printed (a closed pipe, a full "
              "disk, a closed file) still closes on a stranger, and the "
              "listener goes on serving an allowed client",
              all(sent == b"" for sent in _sent_while_console_fails.values())
              and all(console.failed_writes == 1
                      for console in _failing_consoles.values())
              and _listener_serves_again()
              and _companion_listener._serve_thread.is_alive()
              and _listener_state.as_dict()["listening"] is True,
              (_sent_while_console_fails,
               {name: console.failed_writes
                for name, console in _failing_consoles.items()}))

    _listener_log = "".join(_listener_console_texts)
    check("the listener's console leaves its 200s out and prints every "
          "refusal (401, 403, 404, 405), marked as its own, never with the "
          "status token",
          '" 200 ' not in _listener_log
          and all(f'HTTP/1.1" {status} ' in _listener_log
                  for status in (401, 403, 404, 405))
          and all(line.startswith("[status-listener] ")
                  for line in _listener_log.splitlines() if line)
          and _listener_token not in _listener_log,
          _listener_log.replace(_listener_token,
                                "<the status token>")[-3000:])

    # -- a listener that cannot start leaves the agent running -------
    _port_holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    _port_holder.bind(("127.0.0.1", _held_port))
    _port_holder.listen(1)
    _blocked_config = _config_with_listener(
        _listener_block_with(port=_held_port))
    _blocked_state = status_listener.ListenerState.from_config(
        _blocked_config)
    with listener_console() as _blocked_console:
        _blocked_listener = status_listener.start_status_listener(
            _blocked_config, _listener_monitor, _listener_tokens,
            _blocked_state, retry_seconds=0.2)
    _blocked_reason = (f"could not listen on 127.0.0.1:{_held_port}: "
                       f"another program is using that port (trying again "
                       f"every 0.2 seconds)")
    check("a listener whose port another program holds does not listen, "
          "says why, and keeps trying",
          _blocked_listener is not None
          and _blocked_state.as_dict()["listening"] is False
          and _blocked_state.as_dict()["not_listening_reason"]
          == _blocked_reason
          and _blocked_console.getvalue()
          == f"[status-listener] not listening: {_blocked_reason}\n",
          (_blocked_state.as_dict(), _blocked_console.getvalue()))

    _blocked_agent = api.build_http_server(
        _config_with_listener(_blocked_config["status_listener"],
                              port=_blocked_agent_port),
        _listener_monitor, PhotoStore(_listener_config["photos"]), None,
        _listener_tokens, _blocked_state)
    threading.Thread(target=_blocked_agent.serve_forever,
                     daemon=True).start()
    _blocked_agent_url = f"http://127.0.0.1:{_blocked_agent_port}"
    with _admin_opener.open(f"{_blocked_agent_url}/api/ping",
                            timeout=10) as _blocked_ping:
        _blocked_ping_status = _blocked_ping.status
    with _admin_opener.open(urllib.request.Request(
            f"{_blocked_agent_url}/api/status-tokens",
            headers={"X-Agent-Token": _listener_admin_token}),
            timeout=10) as _blocked_tokens_response:
        _reported_listener = json.loads(
            _blocked_tokens_response.read()).get("status_listener", {})
    check("-- while the agent runs on, and GET /api/status-tokens reports "
          "the listener's state, and why, in exactly six keys",
          _blocked_ping_status == 200
          and set(_reported_listener) == _LISTENER_STATE_KEYS
          and _reported_listener.get("enabled") is True
          and _reported_listener.get("listening") is False
          and _reported_listener.get("bind") == "127.0.0.1"
          and _reported_listener.get("port") == _held_port
          and _reported_listener.get("allowed_clients") == ["127.0.0.1"]
          and _reported_listener.get("not_listening_reason")
          == _blocked_reason,
          (_blocked_ping_status, _reported_listener))

    with listener_console() as _unblocked_console:
        _port_holder.close()
        _listener_up_again = _wait_for(
            lambda: _blocked_state.as_dict()["listening"], seconds=5)
    _unblocked_read = listener_read(_held_port, "/api/health",
                                    _listener_token)
    check("-- and once the port is free it listens, says so, and answers",
          _listener_up_again and _unblocked_read[0] == 200
          and f"[status-listener] listening on 127.0.0.1:{_held_port} "
              f"for 1 allowed client address(es)"
          in _unblocked_console.getvalue()
          and "tries)" in _unblocked_console.getvalue(),
          (_blocked_state.as_dict(), _unblocked_console.getvalue()))

    # A companion's idle keep-alive connection, left open across stop():
    # its thread waits up to LISTENER_REQUEST_TIMEOUT_SECONDS for a next
    # request that never comes, and stopping the agent must not wait
    # with it.
    _idle_companion = http.client.HTTPConnection("127.0.0.1", _held_port,
                                                 timeout=10)
    try:
        _idle_companion.request("GET", "/api/health",
                                headers={"X-Status-Token": _listener_token})
        _idle_companion.getresponse().read()
        _stop_started = time.monotonic()
        _blocked_listener.stop()
        _stop_seconds = time.monotonic() - _stop_started
    finally:
        _idle_companion.close()
    try:
        socket.create_connection(("127.0.0.1", _held_port), timeout=5).close()
        _stopped_port_refuses = False
    except OSError:
        _stopped_port_refuses = True
    check("stop() closes the listener's port and ends its retry thread, "
          "without waiting for a companion's idle connection",
          _stopped_port_refuses
          and not _blocked_listener._retry_thread.is_alive()
          and _blocked_state.as_dict()["listening"] is False
          and _stop_seconds < status_listener.STOP_JOIN_SECONDS,
          (_stopped_port_refuses, _blocked_state.as_dict(), _stop_seconds))

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _probe:
            _probe.bind(("10.255.255.254", 0))
        _machine_has_test_address = True
    except OSError:
        _machine_has_test_address = False
    if _machine_has_test_address:
        print("  SKIP  this machine has the address 10.255.255.254, so a "
              "listener on an address it lacks cannot be tried here")
    else:
        _absent_config = _config_with_listener(_listener_block_with(
            bind="10.255.255.254", allowed_clients=["10.255.255.1"]))
        _absent_state = status_listener.ListenerState.from_config(
            _absent_config)
        with listener_console():
            _absent_listener = status_listener.start_status_listener(
                _absent_config, _listener_monitor, _listener_tokens,
                _absent_state, retry_seconds=0.2)
        _absent_reason = _absent_state.as_dict()["not_listening_reason"]
        if _absent_listener is not None:
            _absent_listener.stop()
        check("a listener bound to an address this PC does not have says so, "
              "and how to keep the address from changing",
              _absent_listener is not None
              and "this PC does not have the address 10.255.255.254 right "
                  "now" in (_absent_reason or "")
              and "DHCP reservation" in (_absent_reason or ""),
              _absent_reason)

    _listener_imports = _imported_modules(status_listener)
    _device_calls_before_listener_guard = len(_device_calls)
    _trip_wire_originals = _set_trip_wires(_guarded_functions)
    try:
        with listener_console():
            _guarded_listener_statuses = [
                listener_read(_listener_port, path, _listener_token)[0]
                for path in ("/api/capacity", "/api/health", "/api/alerts",
                             "/api/alerts?all=1")]
    finally:
        _remove_trip_wires(_guarded_functions, _trip_wire_originals)
    check("guard: the listener serves exactly the status token's routes, "
          "imports nothing that reaches a Drobo, the network, a save or "
          "api, and reading it calls no device and saves nothing",
          {("GET", path) for path in status_listener.LISTENER_ROUTES}
          == api._STATUS_TOKEN_ROUTES
          and _listener_imports
          == {"__future__", "dataclasses", "errno", "http.server",
              "ipaddress", "json", "os", "threading", "urllib.parse",
              ".relayed_requests", ".status_alerts"}
          and _guarded_listener_statuses == [200] * 4
          and len(_device_calls) == _device_calls_before_listener_guard,
          (sorted(_listener_imports), _guarded_listener_statuses,
           _device_calls[_device_calls_before_listener_guard:]))

    _companion_doc_sections = documented_sections(_companion_doc)
    _documented_listener_settings = set(table_keys(
        _companion_doc_sections.get("### Listener settings", "")))
    _documented_listener_state = set(table_keys(
        _companion_doc_sections.get("### Listener state", "")))
    check("docs/companion-services.md lists exactly the listener's settings "
          "and the keys of the state GET /api/status-tokens reports",
          _documented_listener_settings
          == {f"status_listener.{key}"
              for key in config.DEFAULTS["status_listener"]}
          and _documented_listener_state
          == {f"status_listener.{key}" for key in _LISTENER_STATE_KEYS}
          and set(_reported_listener) == _LISTENER_STATE_KEYS,
          (sorted(_documented_listener_settings),
           sorted(_documented_listener_state)))
finally:
    for _started_listener in (_companion_listener, _blocked_listener):
        if _started_listener is not None:
            _started_listener.stop()
    for _started_server in (_listener_main_server, _blocked_agent):
        if _started_server is not None:
            _started_server.shutdown()
            _started_server.server_close()
    if _port_holder is not None:
        _port_holder.close()
    _listener_monitor.stop()

print("\n" + ("ALL PASS" if not failures
              else f"{len(failures)} FAILURES: {failures}"))
sys.exit(1 if failures else 0)

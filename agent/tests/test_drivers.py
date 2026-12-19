"""
Tests for Drobo5NDriver -- _read_sysinfo(), the one part of the real
driver that has actually run against a live 5N (see drivers.py's
docstring on it, 2026-07-26), and _read_event_log(), which follows its
pattern.

Runs entirely offline: nasd.sysinfo.get_sysinfo_and_performance and
nasd.eventlog.get_event_log are monkeypatched to fakes that never open a
socket. Covers the things that make these methods worth pinning down:

  * the rate limit (sysinfo_seconds / eventlog_seconds) -- a second call
    inside the window must not reach the device at all
  * a device failure leaves the last-known-good reading (and its
    original timestamp) intact rather than blanking it
  * the derived uptime in read_snapshot() keeps counting between reads
    without asking the device again
  * uptime and temperature each age from their own reading, so a reply
    carrying only one of them leaves the other's time alone
  * performance figures carry the time they were measured, and a failed
    fetch keeps both the figures and that original time
  * an event-log fetch failure degrades the snapshot to the cached
    (possibly empty) log without ever breaking the poll

    py test_drivers.py
"""
import contextlib
import io
import os
import random
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from drobo_agent import api  # noqa: E402
from drobo_agent import config  # noqa: E402
from drobo_agent import drivers  # noqa: E402
from drobo_agent.models import (  # noqa: E402
    SEVERITY_CRITICAL, SEVERITY_WARNING, STATE_FAILED, STATE_WARNING,
    DeviceInfo, Snapshot)
from drobo_nasd import config_cmd  # noqa: E402
from drobo_nasd import discovery as nasd_discovery  # noqa: E402
from drobo_nasd import esatm as nasd_esatm  # noqa: E402
from drobo_nasd import eventlog as nasd_eventlog  # noqa: E402
from drobo_nasd import sysinfo as nasd_sysinfo  # noqa: E402

# The driver's search of this PC's own networks prints its one line on
# stderr, from its own thread, in one write. With stdout written a whole
# line at a time too (not write-through, which PYTHONUNBUFFERED sets)
# every check's line reaches a shared log whole, so a count of "  PASS"
# lines (CI makes one) is the same on every run.
sys.stdout.reconfigure(line_buffering=True, write_through=False)

failures = []


def check(label, condition, failure_detail=""):
    print(("  PASS  " if condition else "  FAIL  ") + label
          + ("  " + str(failure_detail)
             if failure_detail and not condition else ""))
    if not condition:
        failures.append(label)


HOST = "10.0.0.5"
ESA_ID = "drb000000SAMPLE"

_original_get_sysinfo_and_performance = (
    nasd_sysinfo.get_sysinfo_and_performance)
_original_read_snapshot = nasd_esatm.read_snapshot
_original_get_event_log = nasd_eventlog.get_event_log


def _eventlog_quiet(host, esa_id, port=None, timeout=8.0):
    """File-wide default: read_snapshot() now also fetches the device's
    event log, and every section except the dedicated one at the bottom
    is about OTHER reads -- without this stub each fresh driver's first
    snapshot would open a REAL socket to HOST and stall the suite for a
    full timeout."""
    return []


nasd_eventlog.get_event_log = _eventlog_quiet

# Every keyword-argument call the driver made to the network search.
_network_search_calls = []


def _network_search_quiet(**kwargs):
    """File-wide default, like _eventlog_quiet: since 2026-12-02 a
    driver whose discovery finds nothing starts a search of this PC's
    own networks, and several sections below make discovery find
    nothing -- without this stub each of them would start a REAL search
    of whatever network this suite runs on. Records the call and finds
    nothing."""
    _network_search_calls.append(kwargs)
    return nasd_discovery.NetworkSearchResult(
        drobos=[], steps=[], probed_addresses=frozenset(),
        person_asked=kwargs.get("person_asked", False))


nasd_discovery.search_networks = _network_search_quiet


def make_answering_sysinfo(calls, temperature_c, uptime_seconds):
    def _fake(host, esa_id, port=None, timeout=8.0):
        calls.append((host, esa_id))
        return {
            "temperature_c": temperature_c,
            "uptime_seconds": uptime_seconds,
        }
    return _fake


print("== default rate limit is two minutes, as documented ==")
default_driver = drivers.Drobo5NDriver({"host": HOST})
check("sysinfo_seconds defaults to 120.0",
      default_driver.sysinfo_seconds == 120.0,
      default_driver.sysinfo_seconds)
check(
    "no reading yet means temperature_c is None, not 0",
    default_driver._temperature_c is None,
)
check("no reading yet means uptime is None, not 0",
      default_driver._uptime_seconds is None)

print(
    "\n== rate limit: a second call inside the window never "
    "reaches the device =="
)
calls = []
nasd_sysinfo.get_sysinfo_and_performance = make_answering_sysinfo(
    calls, temperature_c=36, uptime_seconds=1000
)
try:
    driver = drivers.Drobo5NDriver({"host": HOST, "sysinfo_seconds": 100000})
    driver._known_esa_id = ESA_ID
    driver._read_sysinfo(HOST)
    check("first call reaches the device", len(calls) == 1, calls)
    check("temperature cached from that call", driver._temperature_c == 36,
          driver._temperature_c)
    check("uptime cached from that call", driver._uptime_seconds == 1000,
          driver._uptime_seconds)
    first_temperature_read_at = driver._temperature_read_at
    check("a timestamp was stamped", first_temperature_read_at is not None)

    driver._read_sysinfo(HOST)
    driver._read_sysinfo(HOST)
    check("further calls inside sysinfo_seconds do not reach the device",
          len(calls) == 1, calls)
    check("cached temperature is unchanged", driver._temperature_c == 36,
          driver._temperature_c)
    check("cached timestamp is unchanged (no fresh read happened)",
          driver._temperature_read_at == first_temperature_read_at,
          (driver._temperature_read_at, first_temperature_read_at))
finally:
    nasd_sysinfo.get_sysinfo_and_performance = (
        _original_get_sysinfo_and_performance
    )

print("\n== rate limit: once the window elapses, a fresh read is allowed ==")
calls = []
nasd_sysinfo.get_sysinfo_and_performance = make_answering_sysinfo(
    calls, temperature_c=40, uptime_seconds=2000
)
try:
    driver = drivers.Drobo5NDriver({"host": HOST, "sysinfo_seconds": 0.05})
    driver._known_esa_id = ESA_ID
    driver._read_sysinfo(HOST)
    check("first call reaches the device", len(calls) == 1, calls)
    time.sleep(0.08)
    driver._read_sysinfo(HOST)
    check("a call after the window elapsed reaches the device again",
          len(calls) == 2, calls)
    check("temperature refreshed to the new value",
          driver._temperature_c == 40,
          driver._temperature_c)
finally:
    nasd_sysinfo.get_sysinfo_and_performance = (
        _original_get_sysinfo_and_performance
    )

print("\n== no esa_id yet: the command port needs a serial we don't have ==")
calls = []
nasd_sysinfo.get_sysinfo_and_performance = make_answering_sysinfo(
    calls, temperature_c=99, uptime_seconds=1
)
try:
    driver = drivers.Drobo5NDriver({"host": HOST, "sysinfo_seconds": 0.01})
    # _known_esa_id left blank -- exactly the state before a status read
    # ever succeeds.
    check("starts blank", driver._known_esa_id == "", driver._known_esa_id)
    driver._read_sysinfo(HOST)
    check("no esa_id means no attempt at all", calls == [], calls)
    check("temperature stays None", driver._temperature_c is None,
          driver._temperature_c)
finally:
    nasd_sysinfo.get_sysinfo_and_performance = (
        _original_get_sysinfo_and_performance
    )

print(
    "\n== last-known-good survives a device failure, "
    "with its original timestamp =="
)
calls = []
nasd_sysinfo.get_sysinfo_and_performance = make_answering_sysinfo(
    calls, temperature_c=42, uptime_seconds=5000
)
try:
    driver = drivers.Drobo5NDriver({"host": HOST, "sysinfo_seconds": 0.05})
    driver._known_esa_id = ESA_ID
    driver._read_sysinfo(HOST)
    check("first good read cached", driver._temperature_c == 42,
          driver._temperature_c)
    good_temperature_read_at = driver._temperature_read_at
    time.sleep(0.08)

    def _device_unreachable(host, esa_id, port=None, timeout=8.0):
        calls.append((host, esa_id))
        raise OSError("device unreachable (simulated)")

    nasd_sysinfo.get_sysinfo_and_performance = _device_unreachable
    driver._read_sysinfo(HOST)
    check(
        "a failed read still counts as an attempt (rate limit still applies)",
        len(calls) == 2,
        calls,
    )
    check(
        "last known good temperature is kept, not blanked",
        driver._temperature_c == 42,
        driver._temperature_c,
    )
    check(
        "its original timestamp is kept too -- "
        "this reading really is that old",
        driver._temperature_read_at == good_temperature_read_at,
        (driver._temperature_read_at, good_temperature_read_at),
    )
    check("uptime is kept too", driver._uptime_seconds == 5000,
          driver._uptime_seconds)

    # ConfigError is the other declared failure mode
    # (get_sysinfo_and_performance raises SysInfoError, a ConfigError
    # subclass, e.g. on a bad login/reply) and must behave identically
    # -- neither wipes the cache.
    def _command_port_refused(host, esa_id, port=None, timeout=8.0):
        calls.append((host, esa_id))
        raise config_cmd.ConfigError("command port refused (simulated)")

    nasd_sysinfo.get_sysinfo_and_performance = _command_port_refused
    time.sleep(0.08)
    driver._read_sysinfo(HOST)
    check(
        "ConfigError also leaves the cached temperature intact",
        driver._temperature_c == 42,
        driver._temperature_c,
    )
    check("ConfigError also leaves the cached timestamp intact",
          driver._temperature_read_at == good_temperature_read_at,
          (driver._temperature_read_at, good_temperature_read_at))
finally:
    nasd_sysinfo.get_sysinfo_and_performance = (
        _original_get_sysinfo_and_performance
    )

print("\n== _read_sysinfo never raises on the two declared failure modes ==")
for declared_error, error_name in (
    (OSError("boom"), "OSError"),
    (config_cmd.ConfigError("boom"), "ConfigError"),
):
    def _raise_declared_error(host, esa_id, port=None, timeout=8.0,
                              _error=declared_error):
        raise _error
    nasd_sysinfo.get_sysinfo_and_performance = _raise_declared_error
    try:
        driver = drivers.Drobo5NDriver({"host": HOST, "sysinfo_seconds": 0.0})
        driver._known_esa_id = ESA_ID
        try:
            driver._read_sysinfo(HOST)
            check(f"{error_name} is swallowed, not propagated", True)
        except Exception as caught:  # noqa: BLE001 -- this IS the check
            check(f"{error_name} is swallowed, not propagated", False, caught)
    finally:
        nasd_sysinfo.get_sysinfo_and_performance = (
            _original_get_sysinfo_and_performance
        )


print("\n== an undeclared exception is NOT silently swallowed ==")


# The docstring promises "never raises" only in the sense of "a device
# failure is not an error" -- the except clause is scoped to
# (OSError, config_cmd.ConfigError). Something else going wrong (a real
# bug) must still surface, not vanish into "no fresh reading".
def _raise_undeclared_bug(host, esa_id, port=None, timeout=8.0):
    raise ValueError("this is a bug, not a device failure")


nasd_sysinfo.get_sysinfo_and_performance = _raise_undeclared_bug
try:
    driver = drivers.Drobo5NDriver({"host": HOST, "sysinfo_seconds": 0.0})
    driver._known_esa_id = ESA_ID
    try:
        driver._read_sysinfo(HOST)
        check(
            "an unexpected exception type propagates rather than being hidden",
            False,
        )
    except ValueError:
        check(
            "an unexpected exception type propagates rather than being hidden",
            True,
        )
finally:
    nasd_sysinfo.get_sysinfo_and_performance = (
        _original_get_sysinfo_and_performance
    )

print(
    "\n== derived uptime keeps counting between reads, "
    "without re-asking the device =="
)
sysinfo_calls = []
esatm_calls = []
nasd_sysinfo.get_sysinfo_and_performance = make_answering_sysinfo(
    sysinfo_calls, temperature_c=33, uptime_seconds=1000
)


def fake_read_snapshot(host, port=None, timeout=8.0):
    esatm_calls.append((host, port))
    return Snapshot(
        reachable=True,
        source="drobo5n",
        device=DeviceInfo(name="TestDrobo", model="Drobo 5N", serial=ESA_ID),
    )


nasd_esatm.read_snapshot = fake_read_snapshot
try:
    driver = drivers.Drobo5NDriver({"host": HOST, "sysinfo_seconds": 100000})
    driver._resolved_host = HOST
    driver._resolved_port = 5000
    driver._known_esa_id = ESA_ID

    first_snapshot = driver.read_snapshot()
    check(
        "temperature carried onto the snapshot",
        first_snapshot.device.temperature_c == 33,
        first_snapshot.device.temperature_c,
    )
    check(
        "temperature_at carried onto the snapshot",
        first_snapshot.device.temperature_at is not None,
    )
    check(
        "uptime derived onto the snapshot",
        first_snapshot.device.uptime_seconds == 1000
        or first_snapshot.device.uptime_seconds
        == 1001,  # a whole second may have ticked
        first_snapshot.device.uptime_seconds,
    )
    check(
        "only one sysinfo call happened so far",
        len(sysinfo_calls) == 1,
        sysinfo_calls,
    )

    time.sleep(1.1)
    second_snapshot = driver.read_snapshot()
    check("a second status read happened", len(esatm_calls) == 2, esatm_calls)
    check("sysinfo was NOT asked again -- still inside the rate-limit window",
          len(sysinfo_calls) == 1, sysinfo_calls)
    check("but the derived uptime kept counting up between reads",
          second_snapshot.device.uptime_seconds
          > first_snapshot.device.uptime_seconds,
          (first_snapshot.device.uptime_seconds,
           second_snapshot.device.uptime_seconds))
    check(
        "the underlying temperature reading is untouched "
        "(still the same cached value)",
        second_snapshot.device.temperature_c == 33,
        second_snapshot.device.temperature_c,
    )
    check(
        "temperature_at is unchanged too -- "
        "it really is the same, aging, reading",
        second_snapshot.device.temperature_at
        == first_snapshot.device.temperature_at,
        (
            first_snapshot.device.temperature_at,
            second_snapshot.device.temperature_at,
        ),
    )
finally:
    nasd_sysinfo.get_sysinfo_and_performance = (
        _original_get_sysinfo_and_performance
    )
    nasd_esatm.read_snapshot = _original_read_snapshot

print(
    "\n== before any successful sysinfo read, the greeting's own uptime is "
    "left alone =="
)
esatm_calls = []


def fake_read_snapshot_with_uptime(host, port=None, timeout=8.0):
    esatm_calls.append((host, port))
    return Snapshot(
        reachable=True,
        source="drobo5n",
        device=DeviceInfo(
            name="TestDrobo",
            model="Drobo 5N",
            serial=ESA_ID,
            uptime_seconds=None,
        ),
    )


def _never_answers(host, esa_id, port=None, timeout=8.0):
    raise OSError("simulated: command port never answers")


nasd_sysinfo.get_sysinfo_and_performance = _never_answers
nasd_esatm.read_snapshot = fake_read_snapshot_with_uptime
try:
    driver = drivers.Drobo5NDriver({"host": HOST, "sysinfo_seconds": 0.0})
    driver._resolved_host = HOST
    driver._resolved_port = 5000
    driver._known_esa_id = ESA_ID
    snapshot = driver.read_snapshot()
    check("no temperature ever obtained -> temperature_c stays None",
          snapshot.device.temperature_c is None, snapshot.device.temperature_c)
    check("no successful sysinfo read -> derived-uptime branch never fires, "
          "greeting's own (None) uptime is left alone",
          snapshot.device.uptime_seconds is None,
          snapshot.device.uptime_seconds)
finally:
    nasd_sysinfo.get_sysinfo_and_performance = (
        _original_get_sysinfo_and_performance
    )
    nasd_esatm.read_snapshot = _original_read_snapshot

print("\n== uptime ages from its own reading, not the temperature's ==")
# A reply may carry one reading without the other: parse_sysinfo drops
# an implausible temperature and keeps the uptime. Until this was fixed,
# both readings shared one timestamp, so an uptime-only reply was
# counted on from the last TEMPERATURE reading -- adding that gap a
# second time -- and a temperature-only reply restarted an old uptime
# from now.


class _FakeClock:
    """Stands in for drivers.time, so no window needs a real sleep."""

    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now


FAKE_START = 1_000_000.0
fake_clock = _FakeClock(FAKE_START)
sysinfo_replies = [
    {"temperature_c": 36, "uptime_seconds": 5000},
    {"temperature_c": None, "uptime_seconds": 5120},
    {"temperature_c": 37, "uptime_seconds": None},
]


def _next_scripted_reply(host, esa_id, port=None, timeout=8.0):
    return sysinfo_replies.pop(0)


_real_time_module = drivers.time
drivers.time = fake_clock
nasd_sysinfo.get_sysinfo_and_performance = _next_scripted_reply
nasd_esatm.read_snapshot = fake_read_snapshot
try:
    driver = drivers.Drobo5NDriver({"host": HOST, "sysinfo_seconds": 100})
    driver._resolved_host = HOST
    driver._resolved_port = 5000
    driver._known_esa_id = ESA_ID

    snapshot = driver.read_snapshot()
    check("both readings together: uptime is the device's own figure",
          snapshot.device.uptime_seconds == 5000,
          snapshot.device.uptime_seconds)

    fake_clock.now = FAKE_START + 120
    snapshot = driver.read_snapshot()
    check("an uptime-only reply is not counted on from the old temperature",
          snapshot.device.uptime_seconds == 5120,
          snapshot.device.uptime_seconds)
    check("-- and the temperature keeps its own, older timestamp",
          snapshot.device.temperature_c == 36
          and snapshot.device.temperature_at == FAKE_START,
          (snapshot.device.temperature_c, snapshot.device.temperature_at))

    fake_clock.now = FAKE_START + 240
    snapshot = driver.read_snapshot()
    check("a temperature-only reply does not restart the old uptime",
          snapshot.device.uptime_seconds == 5240,
          snapshot.device.uptime_seconds)
    check("-- while the temperature and its timestamp move on",
          snapshot.device.temperature_c == 37
          and snapshot.device.temperature_at == FAKE_START + 240,
          (snapshot.device.temperature_c, snapshot.device.temperature_at))

    sysinfo_replies[:] = [{"temperature_c": None, "uptime_seconds": 700}]
    fresh = drivers.Drobo5NDriver({"host": HOST})
    fresh._resolved_host = HOST
    fresh._resolved_port = 5000
    fresh._known_esa_id = ESA_ID
    snapshot = fresh.read_snapshot()
    check("an uptime-only first reply stamps no temperature time",
          snapshot.device.temperature_c is None
          and snapshot.device.temperature_at is None,
          (snapshot.device.temperature_c, snapshot.device.temperature_at))
    check("-- but its uptime is still shown",
          snapshot.device.uptime_seconds == 700,
          snapshot.device.uptime_seconds)
finally:
    drivers.time = _real_time_module
    nasd_sysinfo.get_sysinfo_and_performance = (
        _original_get_sysinfo_and_performance)
    nasd_esatm.read_snapshot = _original_read_snapshot

print("\n== performance figures carry the time they were measured ==")
# A failed fetch keeps the last figures, as it keeps the temperature,
# so their measured_at must stay at the time they arrived: the UIs show
# that age, and kept figures stamped with the poll time would look
# fresh.
PERF_FIGURES = {"read_mb_per_s": 12, "write_mb_per_s": 3, "iops": 40,
                "tier_iops": 0}
PERF_UNANSWERED = {"read_mb_per_s": None, "write_mb_per_s": None,
                   "iops": None, "tier_iops": None}
perf_replies = [
    {"temperature_c": 36, "uptime_seconds": 5000,
     "performance": PERF_FIGURES},
    OSError("simulated: command port stops answering"),
    # sysinfo answered but eCmdGetPerformance did not (sysinfo.py then
    # returns None for it), or answered with no usable figures.
    {"temperature_c": 37, "uptime_seconds": 5240, "performance": None},
    {"temperature_c": 37, "uptime_seconds": 5360,
     "performance": PERF_UNANSWERED},
    {"temperature_c": 38, "uptime_seconds": 5480,
     "performance": {**PERF_FIGURES, "read_mb_per_s": 20}},
]


def _next_perf_reply(host, esa_id, port=None, timeout=8.0):
    reply = perf_replies.pop(0)
    if isinstance(reply, Exception):
        raise reply
    return reply


fake_clock = _FakeClock(FAKE_START)
drivers.time = fake_clock
nasd_sysinfo.get_sysinfo_and_performance = _next_perf_reply
nasd_esatm.read_snapshot = fake_read_snapshot
try:
    driver = drivers.Drobo5NDriver({"host": HOST, "sysinfo_seconds": 100})
    driver._resolved_host = HOST
    driver._resolved_port = 5000
    driver._known_esa_id = ESA_ID

    perf = driver.read_snapshot().performance
    check("a fresh reading is stamped with the time it arrived",
          perf.measured and perf.read_mb_per_s == 12
          and perf.measured_at == FAKE_START,
          perf)
    check("-- and the stamp is served in the snapshot's JSON",
          driver.read_snapshot().to_dict()["performance"]["measured_at"]
          == FAKE_START)

    fake_clock.now = FAKE_START + 120
    perf = driver.read_snapshot().performance
    check("a failed fetch keeps the figures with their OLD time",
          perf.measured and perf.read_mb_per_s == 12
          and perf.measured_at == FAKE_START,
          perf)

    fake_clock.now = FAKE_START + 240
    snapshot = driver.read_snapshot()
    check("a reply without performance keeps the old time too",
          snapshot.performance.read_mb_per_s == 12
          and snapshot.performance.measured_at == FAKE_START,
          snapshot.performance)
    check("-- while the temperature in that reply is stamped afresh",
          snapshot.device.temperature_at == FAKE_START + 240,
          snapshot.device.temperature_at)

    fake_clock.now = FAKE_START + 360
    perf = driver.read_snapshot().performance
    check("figures that are all unanswered keep the old time as well",
          perf.read_mb_per_s == 12 and perf.measured_at == FAKE_START,
          perf)

    fake_clock.now = FAKE_START + 480
    perf = driver.read_snapshot().performance
    check("the next good reading moves figures and time on together",
          perf.read_mb_per_s == 20
          and perf.measured_at == FAKE_START + 480,
          perf)

    never = drivers.Drobo5NDriver({"host": HOST, "sysinfo_seconds": 100})
    never._resolved_host = HOST
    never._resolved_port = 5000
    never._known_esa_id = ESA_ID
    perf_replies[:] = [OSError("simulated: never answers")]
    perf = never.read_snapshot().performance
    check("no reading ever: not measured, and no time either",
          not perf.measured and perf.measured_at is None, perf)

    mock_perf = drivers.MockDriver({}).read_snapshot().performance
    check("the mock driver stamps its simulated figures with now",
          mock_perf.measured
          and mock_perf.measured_at == fake_clock.now,
          mock_perf)
finally:
    drivers.time = _real_time_module
    nasd_sysinfo.get_sysinfo_and_performance = (
        _original_get_sysinfo_and_performance)
    nasd_esatm.read_snapshot = _original_read_snapshot

print(
    "\n== the device's own event log rides the snapshot; a failure never "
    "breaks the poll =="
)
eventlog_calls = []
esatm_calls = []
nasd_sysinfo.get_sysinfo_and_performance = make_answering_sysinfo(
    [], temperature_c=30, uptime_seconds=10
)
nasd_esatm.read_snapshot = fake_read_snapshot


def fake_event_log(host, esa_id, port=None, timeout=8.0):
    eventlog_calls.append((host, esa_id))
    return nasd_eventlog.entries_from_lines(["line one", "line two"])


nasd_eventlog.get_event_log = fake_event_log
try:
    driver = drivers.Drobo5NDriver({"host": HOST})
    driver._resolved_host = HOST
    driver._resolved_port = 5000
    driver._known_esa_id = ESA_ID
    check("eventlog_seconds defaults to 600.0",
          driver.eventlog_seconds == 600.0,
          driver.eventlog_seconds)

    first_snapshot = driver.read_snapshot()
    check(
        "first snapshot fetched the log",
        len(eventlog_calls) == 1,
        eventlog_calls,
    )
    check("entries carried onto the snapshot verbatim",
          [entry.message for entry in first_snapshot.event_log]
          == ["line one", "line two"],
          first_snapshot.event_log)
    check("the SDK's NOT_DECODED markers pass through untouched",
          all(entry.ts == nasd_eventlog.TIMESTAMP_NOT_DECODED
              and entry.severity == nasd_eventlog.SEVERITY_NOT_DECODED
              for entry in first_snapshot.event_log))

    second_snapshot = driver.read_snapshot()
    check("a second snapshot inside eventlog_seconds does not re-fetch",
          len(eventlog_calls) == 1, eventlog_calls)
    check("the cached log still rides the snapshot",
          [entry.message for entry in second_snapshot.event_log]
          == ["line one", "line two"])

    def _eventlog_down(host, esa_id, port=None, timeout=8.0):
        eventlog_calls.append((host, esa_id))
        raise nasd_eventlog.EventLogError("connection torn down (simulated)")

    nasd_eventlog.get_event_log = _eventlog_down
    # step past the rate limit without a 600s sleep
    driver._eventlog_tried_at = 0.0
    after_failure_snapshot = driver.read_snapshot()
    check(
        "the failed fetch was attempted",
        len(eventlog_calls) == 2,
        eventlog_calls,
    )
    check("a failed fetch keeps the last good log, and the poll survives",
          [entry.message for entry in after_failure_snapshot.event_log]
          == ["line one", "line two"],
          after_failure_snapshot.event_log)

    # A driver whose fetch has NEVER succeeded degrades to an empty list
    # -- for both declared failure modes, EventLogError and OSError.
    def _eventlog_unreachable(host, esa_id, port=None, timeout=8.0):
        raise OSError("device unreachable (simulated)")

    for failing_fetch, error_name in ((_eventlog_down, "EventLogError"),
                                      (_eventlog_unreachable, "OSError")):
        nasd_eventlog.get_event_log = failing_fetch
        fresh_driver = drivers.Drobo5NDriver({"host": HOST})
        fresh_driver._resolved_host = HOST
        fresh_driver._resolved_port = 5000
        fresh_driver._known_esa_id = ESA_ID
        never_fetched_snapshot = fresh_driver.read_snapshot()
        check(
            f"{error_name} with nothing cached degrades to an empty list, "
            "not a raise",
            never_fetched_snapshot.event_log == [],
            never_fetched_snapshot.event_log,
        )
finally:
    nasd_eventlog.get_event_log = _original_get_event_log
    nasd_sysinfo.get_sysinfo_and_performance = (
        _original_get_sysinfo_and_performance
    )
    nasd_esatm.read_snapshot = _original_read_snapshot

# DHCP can hand the address the Drobo used to have to another Drobo.
# Until 2026-11-02 read_snapshot trusted whatever answered there: it
# never compared the serial it read with the one it had pinned, and the
# command-port top-ups then logged in to the stranger with our serial.
print("\n== a different Drobo at the remembered address is not trusted ==")
STRANGER_ESA_ID = "drb000000OTHER1"
NEW_HOST = "10.0.0.6"
_original_resolve = nasd_discovery.resolve


def _greeting_from(serial_by_host):
    def fake_read_snapshot(host, port=None, timeout=8.0):
        return Snapshot(
            reachable=True, source="drobo5n",
            device=DeviceInfo(name="TestDrobo", model="Drobo 5N",
                              serial=serial_by_host[host]))
    return fake_read_snapshot


def _resolve_raising(error):
    def fake_resolve(**kwargs):
        raise error
    return fake_resolve


def _resolve_found_at(host):
    def fake_resolve(**kwargs):
        return nasd_discovery.VerificationResult(
            candidate=nasd_discovery.Candidate(host, 5000, "mdns"),
            identity={"esa_id": ESA_ID}, first_run=False)
    return fake_resolve


def _pinned_driver(top_up_calls, configured_host="auto"):
    driver = drivers.Drobo5NDriver({"host": configured_host,
                                    "expected_esa_id": ESA_ID})
    driver._resolved_host = HOST
    driver._resolved_port = 5000
    driver._read_sysinfo = lambda host: top_up_calls.append(("sysinfo", host))
    driver._read_event_log = (
        lambda host: top_up_calls.append(("eventlog", host)))
    return driver


# The API's command routes (shares, config, DroboApps, Identify, the
# writes) take their address from api._command_target, not from the
# poll, so the refusal has to reach it as well.
class _HandlerFor:
    """Just enough of a request handler for _command_target."""

    def __init__(self, driver):
        self.monitor = type("Monitor", (), {"driver": driver})()


def _command_target_of(driver):
    return api._ApiRequestHandler._command_target(_HandlerFor(driver))


def _refuses_commands(driver):
    host, esa_id, unavailable_body = _command_target_of(driver)
    return host == "" and unavailable_body is not None


nasd_esatm.read_snapshot = _greeting_from(
    {HOST: STRANGER_ESA_ID, NEW_HOST: ESA_ID})
try:
    for resolve_error, expected_type in (
            (nasd_discovery.IdentityMismatchError("refusing: not ours"),
             nasd_discovery.IdentityMismatchError),
            (LookupError("nothing answered"), drivers.DroboNotFoundError)):
        nasd_discovery.resolve = _resolve_raising(resolve_error)
        top_up_calls = []
        driver = _pinned_driver(top_up_calls)
        try:
            driver.read_snapshot()
            raised = None
        except Exception as exc:  # noqa: BLE001 - the type is the check
            raised = exc
        label = expected_type.__name__
        check(f"a stranger at our address, nothing else found: raises "
              f"{label}", isinstance(raised, expected_type), repr(raised))
        check(f"-- {label}: the pinned serial is still ours",
              driver._known_esa_id == ESA_ID, driver._known_esa_id)
        check(f"-- {label}: no command-port top-up was sent to the stranger",
              top_up_calls == [], top_up_calls)
        check(f"-- {label}: the API's command routes refuse the address",
              _refuses_commands(driver), _command_target_of(driver))

    # With a typed IP, _command_target falls back to that address even
    # when nothing is resolved, so forgetting the address would not do.
    nasd_discovery.resolve = _resolve_raising(
        nasd_discovery.IdentityMismatchError("refusing: not ours"))
    driver = _pinned_driver([], configured_host=HOST)
    try:
        driver.read_snapshot()
    except nasd_discovery.IdentityMismatchError:
        pass
    check("a stranger at a typed IP: the API's command routes refuse it",
          _refuses_commands(driver), _command_target_of(driver))

    nasd_discovery.resolve = _resolve_found_at(NEW_HOST)
    top_up_calls = []
    driver = _pinned_driver(top_up_calls)
    moved_snapshot = driver.read_snapshot()
    check("a stranger at our address, ours found elsewhere: that reading "
          "is returned", moved_snapshot.device.serial == ESA_ID
          and driver._resolved_host == NEW_HOST,
          (moved_snapshot.device.serial, driver._resolved_host))
    check("-- and the top-ups go to the new address only",
          top_up_calls == [("sysinfo", NEW_HOST), ("eventlog", NEW_HOST)],
          top_up_calls)
    check("-- and the command routes use the new address again",
          _command_target_of(driver) == (NEW_HOST, ESA_ID, None),
          _command_target_of(driver))
finally:
    nasd_discovery.resolve = _original_resolve
    nasd_esatm.read_snapshot = _original_read_snapshot

# The simulator's event log is what the event-log viewers show for an
# injected fault. Until 2026-11-02 a failed cache battery was logged as
# info, milder than a warning one, and a failed PSU only as a warning.
print("\n== the simulator logs a failure more severely than a warning ==")
for inject_name in ("fail_battery", "fail_power"):
    for injected_state, expected_severity in (
            (STATE_FAILED, SEVERITY_CRITICAL),
            (STATE_WARNING, SEVERITY_WARNING)):
        mock_driver = drivers.MockDriver({})
        getattr(mock_driver, inject_name)(injected_state)
        logged_severity = mock_driver.read_snapshot().event_log[-1].severity
        check(f"{inject_name}({injected_state!r}) is logged as "
              f"{expected_severity}", logged_severity == expected_severity,
              logged_severity)

# The simulator's reads handed out its state by reference: the
# DroboSync, network and admin tables are class-level, so one caller's
# change reached every later MockDriver, and the DroboApps and share
# tables changed under whoever held them. Copies since 2026-11-02.
print("\n== the simulator's reads are copies ==")
first_mock = drivers.MockDriver({"simulate_config": True})
first_mock.get_drobosync()["note"] = "CHANGED BY A CALLER"
first_mock.get_config("network")["CHANGED BY A CALLER"] = True
first_mock.get_config("admin")["CHANGED BY A CALLER"] = True
first_mock.get_config("shares")["CHANGED BY A CALLER"] = True
second_mock = drivers.MockDriver({"simulate_config": True})
check("a change to one simulator's DroboSync reply does not reach another",
      second_mock.get_drobosync()["note"] != "CHANGED BY A CALLER")
check("-- nor to its network or admin settings",
      "CHANGED BY A CALLER" not in second_mock.get_config("network")
      and "CHANGED BY A CALLER" not in second_mock.get_config("admin"))
check("-- and a change to a share table read does not reach the "
      "simulator's own", "CHANGED BY A CALLER"
      not in first_mock.get_config("shares"))
apps_before = first_mock.get_droboapps()
app_name = apps_before["apps"][0]["name"]
was_running = apps_before["apps"][0]["running"]
first_mock.droboapps_action(app_name, "Stop" if was_running else "Start")
check("a DroboApps list read before an action keeps what it said",
      apps_before["apps"][0]["running"] == was_running)
check("-- and the simulator's next read shows the action",
      first_mock.get_droboapps()["apps"][0]["running"] != was_running)

# The simulator computes a protection figure, so it is a reported one;
# the real 5N's greeting carries none (sdk/tests/test_esatm.py checks
# that side). The flag is what tells the apps to show the figure.
print("\n== the simulator's protection figure is marked reported ==")
simulated_capacity = drivers.MockDriver({}).read_snapshot().capacity
check("the simulator reports protection_reported true",
      simulated_capacity.to_dict().get("protection_reported") is True,
      simulated_capacity.to_dict())
check("-- with a figure above zero",
      simulated_capacity.protection_bytes > 0,
      simulated_capacity.protection_bytes)

# Three faults added 2026-12-19, so the example answers for companion
# services (tools/companion_examples.py) can show a rebuilding pack, a
# full one and a Drobo that does not answer. Each is sticky until
# reset(), as the bay and PSU faults are.
print("\n== the simulator's relayout, fill level and silence ==")
relayout_mock = drivers.MockDriver({})
relayout_mock.start_relayout()
relayout_count_while_started = (
    relayout_mock.read_snapshot().pack_health.relayout_count)
relayout_mock.reset()
relayout_count_after_reset = (
    relayout_mock.read_snapshot().pack_health.relayout_count)
check("start_relayout makes relayout_count read 1, and reset() puts it "
      "back to 0",
      relayout_count_while_started == 1 and relayout_count_after_reset == 0,
      (relayout_count_while_started, relayout_count_after_reset))

filled_mock = drivers.MockDriver({})
filled_mock.fill_pack(90)
filled_capacity = filled_mock.read_snapshot().capacity
filled_mock.reset()
capacity_after_reset = filled_mock.read_snapshot().capacity
check("fill_pack(90) fills the pack to 90% of its usable space in whole "
      "bytes; reset() lets the creep take over again",
      filled_capacity.used_bytes == filled_capacity.usable_bytes * 90 // 100
      and round(filled_capacity.used_fraction, 4) == 0.9
      and capacity_after_reset.used_bytes
      < capacity_after_reset.usable_bytes * 0.6,
      (filled_capacity.to_dict(), capacity_after_reset.to_dict()))

refused_fill_levels = []
for fill_level in (-1, 101, 90.5, "90", True):
    try:
        drivers.MockDriver({}).fill_pack(fill_level)
    except ValueError:
        refused_fill_levels.append(fill_level)
check("fill_pack refuses a level that is not a whole number from 0 to 100",
      refused_fill_levels == [-1, 101, 90.5, "90", True],
      refused_fill_levels)

silent_mock = drivers.MockDriver({})
silent_mock.stop_answering()
refused_reads = 0
for _attempt in range(2):
    try:
        silent_mock.read_snapshot()
    except OSError:
        refused_reads += 1
silent_mock.reset()
answered_after_reset = silent_mock.read_snapshot()
check("stop_answering makes every reading fail with OSError until reset()",
      refused_reads == 2 and answered_after_reset.reachable,
      (refused_reads, answered_after_reset.reachable))

silent_mock.stop_answering()
random_state_before = random.getstate()
used_bytes_before = silent_mock._used_bytes
try:
    silent_mock.read_snapshot()
except OSError:
    pass
check("-- and a refused reading draws no random number and does not grow "
      "the pack",
      random.getstate() == random_state_before
      and silent_mock._used_bytes == used_bytes_before,
      (silent_mock._used_bytes, used_bytes_before))

# The "cannot reach" alert lists what discovery tried. Until 2026-11-02
# it put mDNS ahead of the typed addresses, which discovery tries first.
# Since 2026-12-02 the known addresses come before the hostname and
# mDNS, and the search of this PC's own networks has a sentence of its
# own after discovery's reason.
print("\n== the not-found message lists the search in discovery's order ==")
ordered_driver = drivers.Drobo5NDriver({
    "host": "auto", "hostname": "drobo.local",
    "manual_discovery_ips": ["192.0.2.8"], "discovery_sweep": True})
not_found_text = ordered_driver._not_found_message(
    "192.0.2.7", LookupError("x"))
tried_positions = [not_found_text.find(step) for step in (
    "manually-added", "last-known", "hostname", "mDNS",
    "this PC's own networks")]
check("typed addresses, last-known IP, hostname, mDNS, then this PC's "
      "own networks, in that order",
      -1 not in tried_positions and tried_positions == sorted(tried_positions),
      not_found_text.split("\n")[0])
plain_driver = drivers.Drobo5NDriver({"host": "auto"})
plain_text = plain_driver._not_found_message("", LookupError("x"))
check("-- and with nothing extra configured it says it tried mDNS",
      plain_text.startswith(
          "Could not find the Drobo automatically (tried mDNS). x"),
      plain_text.split("\n")[0])

# Since 2026-11-25 the advice also names the Windows firewall, which may
# drop the search's replies to python.exe. It goes after the VPN check
# and before the "network may block the search" fallback, and it says
# Private, never Public: the agent belongs on the home network only.
print("\n== the not-found advice names the firewall, Private only ==")
vpn_position = plain_text.find("VPN")
firewall_position = plain_text.find("the firewall can also block")
fallback_position = plain_text.find("If all of that is so")
check("the firewall sentence sits after the VPN one and before the "
      "fallback", -1 < vpn_position < firewall_position < fallback_position,
      (vpn_position, firewall_position, fallback_position))
check("-- says where to allow Python, on Private",
      "Allow an app through firewall" in plain_text
      and "tick Private" in plain_text and "python.exe" in plain_text,
      plain_text)
check("-- never on Public",
      "never Public" in plain_text
      and "tick Public" not in plain_text, plain_text)
check("-- and that typing the address skips the search",
      "skips the search altogether" in plain_text, plain_text)
check("-- says the firewall blocks the mDNS replies, not the network "
      "search's connections, and sends a person to the router's list of "
      "devices for the address",
      "block the mDNS replies to Python" in plain_text
      and "router's list of connected devices" in plain_text, plain_text)


# Since 2026-12-02 a driver that finds nothing searches this PC's own
# networks, on its own thread: at the first miss, then at most every
# ten minutes, sooner after the Drobo was found and lost again, and at
# once when the app's picker asks. Nothing below reaches a network:
# search_networks is the file-wide stub or a fake built here, and
# resolve is faked.
class _SteppedClock:
    """The driver's search clock, moved by hand."""

    def __init__(self, now_seconds):
        self.now_seconds = now_seconds

    def __call__(self):
        return self.now_seconds


def _miss(driver):
    """One discovery that finds nothing, as a poll or connect() meets
    it; the not-found message, or "" if nothing was raised."""
    try:
        driver._discover()
    except drivers.DroboNotFoundError as exc:
        return str(exc)
    return ""


def _searching_driver(drobo_section=None):
    """A real driver set to discover, on a clock moved by hand."""
    driver = drivers.Drobo5NDriver(drobo_section or {"host": "auto"})
    driver._monotonic = _SteppedClock(50_000.0)
    return driver


def _join_searches_still_running():
    """
    Wait for every search thread earlier sections started: a poll that
    meets a stranger or finds nothing starts one, and one that runs a
    moment late would land in the next section's count of searches.
    """
    for running_thread in threading.enumerate():
        if running_thread.name == "drobo-network-search":
            running_thread.join(5)


def _result_seeing(*seen_drobos, person_asked=False, steps=None):
    """A search result that saw these (host, esa_id, name) Drobos."""
    return nasd_discovery.NetworkSearchResult(
        drobos=[nasd_discovery.SeenDrobo(
            nasd_discovery.Candidate(host, 5000, "sweep"),
            {"esa_id": esa_id, "name": name})
            for host, esa_id, name in seen_drobos],
        steps=steps or [], probed_addresses=frozenset(),
        person_asked=person_asked)


nasd_discovery.resolve = _resolve_raising(LookupError("nothing answered"))
_join_searches_still_running()
try:
    print("\n== the network search: when it runs ==")
    _search_released = threading.Event()

    def _search_blocking_until_released(**kwargs):
        _network_search_calls.append(kwargs)
        _search_released.wait(5)
        return _result_seeing()

    nasd_discovery.search_networks = _search_blocking_until_released
    cadence_driver = _searching_driver()
    calls_before = len(_network_search_calls)
    miss_started_at = time.monotonic()
    _miss(cadence_driver)
    miss_seconds = time.monotonic() - miss_started_at
    _search_released.set()
    cadence_driver.wait_for_network_search(5)
    nasd_discovery.search_networks = _network_search_quiet
    check("the first miss starts one network search",
          len(_network_search_calls) == calls_before + 1,
          _network_search_calls[calls_before:])
    check("-- and returns at once, without waiting for it",
          miss_seconds < 1.0, round(miss_seconds, 2))
    check("-- which looks for the serial pinned, on this driver's port, "
          "and stops when the driver closes",
          _network_search_calls[-1].get("port") == 5000
          and _network_search_calls[-1].get("person_asked") is False
          and _network_search_calls[-1].get("cancel_event")
          is cadence_driver._closing, _network_search_calls[-1])
    cadence_driver._monotonic.now_seconds += 60
    calls_before = len(_network_search_calls)
    _miss(cadence_driver)
    cadence_driver.wait_for_network_search(5)
    check("another miss a minute later starts none",
          len(_network_search_calls) == calls_before,
          _network_search_calls[calls_before:])
    cadence_driver._monotonic.now_seconds += 541
    _miss(cadence_driver)
    cadence_driver.wait_for_network_search(5)
    check("-- one 601 seconds after the last ended starts one",
          len(_network_search_calls) == calls_before + 1,
          _network_search_calls[calls_before:])

    found_then_lost_driver = _searching_driver()
    _miss(found_then_lost_driver)
    found_then_lost_driver.wait_for_network_search(5)
    found_then_lost_driver._remember_working_address(ESA_ID, HOST, 5000)
    calls_before = len(_network_search_calls)
    found_then_lost_driver._monotonic.now_seconds += 30
    _miss(found_then_lost_driver)
    found_then_lost_driver.wait_for_network_search(5)
    check("found and then lost: 30 seconds after the last search, none "
          "starts", len(_network_search_calls) == calls_before,
          _network_search_calls[calls_before:])
    found_then_lost_driver._monotonic.now_seconds += 31
    _miss(found_then_lost_driver)
    found_then_lost_driver.wait_for_network_search(5)
    check("-- 61 seconds after it, one does",
          len(_network_search_calls) == calls_before + 1,
          _network_search_calls[calls_before:])

    print("\n== the network search: switched off, and on by default ==")
    for switched_off_value in (False, "false", "OFF", 0):
        off_driver = _searching_driver(
            {"host": "auto", "discovery_sweep": switched_off_value})
        calls_before = len(_network_search_calls)
        off_message = _miss(off_driver)
        off_driver.wait_for_network_search(5)
        check(f"discovery_sweep {switched_off_value!r}: no search starts",
              len(_network_search_calls) == calls_before
              and off_driver.discovery_sweep_enabled is False,
              _network_search_calls[calls_before:])
        check(f"-- {switched_off_value!r}: the picker's search is not run "
              "either", off_driver.search_networks_for_person() is None)
        check(f"-- {switched_off_value!r}: the message says it is "
              "switched off, and where",
              'switched off ("discovery_sweep": false in config.json)'
              in off_message, off_message)
    check("the shipping default turns it on",
          config.DEFAULTS["drobo"].get("discovery_sweep") is True,
          config.DEFAULTS["drobo"])
    check("-- and so does a drobo block that leaves it out",
          drivers.Drobo5NDriver({"host": "auto"}).discovery_sweep_enabled
          is True)
    check("-- and a value that is not a switch keeps the default",
          drivers.Drobo5NDriver(
              {"host": "auto", "discovery_sweep": "perhaps"}
          ).discovery_sweep_enabled is True)

    print("\n== the network search: when a person asks ==")
    person_driver = _searching_driver()
    calls_before = len(_network_search_calls)
    first_person_result = person_driver.search_networks_for_person()
    check("a person's search runs at once, with the wider step",
          len(_network_search_calls) == calls_before + 1
          and _network_search_calls[-1].get("person_asked") is True
          and first_person_result is not None
          and first_person_result.person_asked is True,
          _network_search_calls[calls_before:])
    person_driver._monotonic.now_seconds += 10
    second_person_result = person_driver.search_networks_for_person()
    check("-- asked again ten seconds later, it answers from that search",
          len(_network_search_calls) == calls_before + 1
          and second_person_result is first_person_result,
          _network_search_calls[calls_before:])

    _background_started = threading.Event()
    _background_released = threading.Event()

    def _background_search_seeing_ours(**kwargs):
        _network_search_calls.append(kwargs)
        _background_started.set()
        _background_released.wait(5)
        return _result_seeing(("192.0.2.30", ESA_ID, "TestDrobo"))

    nasd_discovery.search_networks = _background_search_seeing_ours
    waiting_driver = _searching_driver(
        {"host": "auto", "expected_esa_id": ESA_ID})
    calls_before = len(_network_search_calls)
    _miss(waiting_driver)
    # The person asks once the background search is under way, so it is
    # that search the person's waits for.
    _background_started.wait(5)
    person_answers = []
    person_thread = threading.Thread(
        target=lambda: person_answers.append(
            waiting_driver.search_networks_for_person()), daemon=True)
    person_thread.start()
    time.sleep(0.3)
    check("while a background search runs, a person's search waits for "
          "it", person_thread.is_alive() and person_answers == [])
    _background_released.set()
    person_thread.join(5)
    check("-- and answers with it, starting no second search",
          len(_network_search_calls) == calls_before + 1
          and len(person_answers) == 1 and person_answers[0] is not None
          and [seen.candidate.host for seen in person_answers[0].drobos]
          == ["192.0.2.30"], (_network_search_calls[calls_before:],
                              person_answers))
    nasd_discovery.search_networks = _network_search_quiet

    print("\n== the network search: what it found is tried first ==")

    def _search_seeing_ours_and_a_stranger(**kwargs):
        _network_search_calls.append(kwargs)
        return _result_seeing(("192.0.2.30", ESA_ID, "TestDrobo"),
                              ("192.0.2.31", STRANGER_ESA_ID, "OtherDrobo"))

    nasd_discovery.search_networks = _search_seeing_ours_and_a_stranger
    found_driver = _searching_driver(
        {"host": "auto", "expected_esa_id": ESA_ID})
    _miss(found_driver)
    found_driver.wait_for_network_search(5)
    nasd_discovery.search_networks = _network_search_quiet
    resolve_calls = []

    def _resolve_recording(**kwargs):
        resolve_calls.append(kwargs)
        raise LookupError("nothing answered")

    nasd_discovery.resolve = _resolve_recording
    found_message = _miss(found_driver)
    tried_first = [candidate.host for candidate in
                   resolve_calls[-1].get("found_candidates", [])]
    check("the next discovery is handed what the search found, with our "
          "serial", tried_first == ["192.0.2.30"], tried_first)
    check("-- and is the quick search only: the network search never runs "
          "inline, under the reading lock",
          resolve_calls[-1].get("try_sweep") is False,
          resolve_calls[-1].get("try_sweep"))
    check("-- and never the stranger it also saw",
          "192.0.2.31" not in tried_first, tried_first)
    check("-- and the message says the search found the Drobo there",
          "found the Drobo at 192.0.2.30" in found_message
          and "1 address(es) the network search found" in found_message,
          found_message)
    # A search can end while a poll's discovery runs; that discovery was
    # handed none of its addresses, and its message must not say it was.
    handed_none_message = found_driver._not_found_message(
        "", LookupError("x"), found_count=0)
    check("-- but a discovery handed none of them does not claim to have "
          "tried them",
          "address(es) the network search found" not in handed_none_message,
          handed_none_message.split("\n")[0])
    found_driver._remember_working_address(ESA_ID, "192.0.2.30", 5000)
    check("-- which is forgotten once the Drobo has been read",
          found_driver._found_by_network_search == [],
          found_driver._found_by_network_search)
    nasd_discovery.resolve = _resolve_raising(LookupError("nothing answered"))

    print("\n== the network search: one at a time ==")
    _busy_search_released = threading.Event()

    def _search_blocking_until_busy_released(**kwargs):
        _network_search_calls.append(kwargs)
        _busy_search_released.wait(5)
        return _result_seeing()

    nasd_discovery.search_networks = _search_blocking_until_busy_released
    busy_driver = _searching_driver()
    _miss(busy_driver)
    first_search_thread = busy_driver._network_search_thread
    busy_driver._monotonic.now_seconds += 601
    _miss(busy_driver)
    check("a miss while a search runs starts no second search thread, even "
          "when one would otherwise be due",
          busy_driver._network_search_thread is first_search_thread,
          busy_driver._network_search_thread)
    _busy_search_released.set()
    busy_driver.wait_for_network_search(5)
    nasd_discovery.search_networks = _network_search_quiet

    print("\n== the network search: a change of Drobo while it runs ==")
    # The change waits until the search is under way: a search whose
    # thread starts only after a change looks for the Drobo chosen then,
    # and what it finds is rightly handed on.
    _change_search_started = threading.Event()
    _change_search_released = threading.Event()

    def _search_seeing_ours_once_released(**kwargs):
        _network_search_calls.append(kwargs)
        _change_search_started.set()
        _change_search_released.wait(5)
        return _result_seeing(("192.0.2.30", ESA_ID, "TestDrobo"))

    nasd_discovery.search_networks = _search_seeing_ours_once_released
    changed_driver = _searching_driver(
        {"host": "auto", "expected_esa_id": ESA_ID})
    _miss(changed_driver)
    _change_search_started.wait(5)
    changed_driver.watch_drobo_at("192.0.2.40", ESA_ID)
    _change_search_released.set()
    changed_driver.wait_for_network_search(5)
    nasd_discovery.search_networks = _network_search_quiet
    nasd_discovery.resolve = _resolve_recording
    _miss(changed_driver)
    nasd_discovery.resolve = _resolve_raising(LookupError("nothing answered"))
    handed_after_change = [candidate.host for candidate in
                           resolve_calls[-1].get("found_candidates", [])]
    check("a search that ends after a change of Drobo hands the next poll "
          "none of its addresses, though it saw that Drobo elsewhere",
          handed_after_change == [], handed_after_change)
    check("-- but keeps what it saw for the picker",
          changed_driver._network_search_result is not None
          and [seen.candidate.host for seen
               in changed_driver._network_search_result.drobos]
          == ["192.0.2.30"], changed_driver._network_search_result)

    print("\n== the network search: a Drobo that keeps coming back ==")

    def _search_seeing_ours_elsewhere(**kwargs):
        _network_search_calls.append(kwargs)
        return _result_seeing(("192.0.2.30", ESA_ID, "TestDrobo"))

    flapping_driver = _searching_driver(
        {"host": "auto", "expected_esa_id": ESA_ID})
    flapping_driver._remember_working_address(ESA_ID, HOST, 5000)
    calls_before = len(_network_search_calls)
    _miss(flapping_driver)
    flapping_driver.wait_for_network_search(5)
    check("lost after a reading: a search starts at once",
          len(_network_search_calls) == calls_before + 1,
          _network_search_calls[calls_before:])
    flapping_driver._remember_working_address(ESA_ID, HOST, 5000)
    flapping_driver._monotonic.now_seconds += 61
    flapping_message = _miss(flapping_driver)
    flapping_driver.wait_for_network_search(5)
    check("-- back at its own address and lost again a minute later: that "
          "search found it nowhere new, so none starts",
          len(_network_search_calls) == calls_before + 1,
          _network_search_calls[calls_before:])
    check("-- and the message says the next comes within 10 minutes",
          "runs again within 10 minutes while the Drobo is missing."
          in flapping_message, flapping_message)
    nasd_discovery.search_networks = _search_seeing_ours_elsewhere
    flapping_driver._monotonic.now_seconds += 540
    _miss(flapping_driver)
    flapping_driver.wait_for_network_search(5)
    nasd_discovery.search_networks = _network_search_quiet
    check("-- 601 seconds after the last search, one starts",
          len(_network_search_calls) == calls_before + 2,
          _network_search_calls[calls_before:])
    flapping_driver._remember_working_address(ESA_ID, "192.0.2.30", 5000)
    flapping_driver._monotonic.now_seconds += 61
    _miss(flapping_driver)
    flapping_driver.wait_for_network_search(5)
    check("-- and once a search has found it somewhere new, one a minute "
          "after a loss is back",
          len(_network_search_calls) == calls_before + 3,
          _network_search_calls[calls_before:])

    print("\n== the network search: a one-off reading (--once) ==")
    once_driver = _searching_driver(
        {"host": "auto", "expected_esa_id": ESA_ID})
    once_driver.one_reading_only = True
    once_driver._network_search_finished_at = 50_000.0
    once_driver._network_search_result = _result_seeing(steps=[
        nasd_discovery.NetworkSearchStep("outward", ["10.0.0.0/24"], 248,
                                         0, 4.1)])
    once_text = once_driver._not_found_message("", LookupError("x"))
    check("a one-off reading says where its search looked, and promises "
          "no later search or reading",
          "(10.0.0.0/24) found no Drobo." in once_text
          and "runs again" not in once_text
          and "next reading" not in once_text, once_text.split("\n")[0])
    once_driver._network_search_running = True
    once_text = once_driver._not_found_message("", LookupError("x"))
    check("-- nor, while the search runs, a next reading",
          "is running now" in once_text and "next reading" not in once_text,
          once_text.split("\n")[0])

    print("\n== the network search: close() stops it ==")
    closed_driver = _searching_driver()
    closed_driver.close()
    calls_before = len(_network_search_calls)
    _miss(closed_driver)
    closed_driver.wait_for_network_search(5)
    check("after close(), a miss starts no search",
          len(_network_search_calls) == calls_before,
          _network_search_calls[calls_before:])
    check("-- and a person's search is not run",
          closed_driver.search_networks_for_person() is None)

    print("\n== the network search: what the not-found message says ==")
    sentence_driver = _searching_driver(
        {"host": "auto", "expected_esa_id": ESA_ID})

    def _sentence_now():
        return sentence_driver._not_found_message("", LookupError("x"))

    check("not run yet", "has not run yet" in _sentence_now(),
          _sentence_now())
    sentence_driver._network_search_running = True
    check("running", "is running now" in _sentence_now()
          and "the next reading tries it first." in _sentence_now(),
          _sentence_now())
    sentence_driver._network_search_running = False
    sentence_driver._network_search_finished_at = 50_000.0
    sentence_driver._network_search_result = _result_seeing(steps=[
        nasd_discovery.NetworkSearchStep("neighbours", [], 6, 0, 0.4),
        nasd_discovery.NetworkSearchStep("outward", ["10.0.0.0/24"], 248,
                                         0, 4.1)])
    ran_nothing_text = _sentence_now()
    check("ran and found nothing, saying where it looked",
          "(the 6 devices this PC knew of, 10.0.0.0/24) found no Drobo"
          in ran_nothing_text
          and "runs again within 10 minutes" in ran_nothing_text,
          ran_nothing_text)
    check("-- and the sentence sits after discovery's reason and before "
          "the advice", -1 < ran_nothing_text.find("x. A search")
          < ran_nothing_text.find("Check the Drobo is switched on"),
          ran_nothing_text)
    sentence_driver._network_search_result = _result_seeing(steps=[
        nasd_discovery.NetworkSearchStep("rest", ["10.0.4.0/22"], 300,
                                         212, 6.0)])
    check("cut short at a limit",
          "(the rest of 10.0.4.0/22, cut short at its time or address "
          "limit)" in _sentence_now(), _sentence_now())
    sentence_driver._network_search_result = (
        nasd_discovery.NetworkSearchResult(
            drobos=[], steps=[], probed_addresses=frozenset(),
            person_asked=False,
            skipped_reason=nasd_discovery.SKIPPED_NO_POPULATED_NETWORK))
    check("nowhere to look",
          "No search of this PC's own networks ran: none of them is a "
          "private network with other devices on it." in _sentence_now(),
          _sentence_now())
    sentence_driver._network_search_result = _result_seeing(
        ("192.0.2.31", STRANGER_ESA_ID, "OtherDrobo"))
    stranger_text = _sentence_now()
    check("found only another Drobo, named the way the app's masked "
          "copy hides it",
          "not the one this agent watches, esa_id='drb000000OTHER1' "
          "('OtherDrobo'), at 192.0.2.31." in stranger_text, stranger_text)

    print("\n== the network search: a mismatch, and where its line goes ==")
    nasd_discovery.resolve = _resolve_raising(
        nasd_discovery.IdentityMismatchError("refusing: not ours"))
    mismatch_driver = _searching_driver(
        {"host": "auto", "expected_esa_id": ESA_ID})
    calls_before = len(_network_search_calls)
    try:
        mismatch_driver.connect()
    except nasd_discovery.IdentityMismatchError:
        pass
    mismatch_driver.wait_for_network_search(5)
    check("connect() meeting only another Drobo starts no search",
          len(_network_search_calls) == calls_before,
          _network_search_calls[calls_before:])
    try:
        mismatch_driver.read_snapshot()
    except nasd_discovery.IdentityMismatchError:
        pass
    mismatch_driver.wait_for_network_search(5)
    check("-- a poll meeting it starts one",
          len(_network_search_calls) == calls_before + 1,
          _network_search_calls[calls_before:])

    nasd_discovery.search_networks = (
        lambda **kwargs: _result_seeing(
            ("192.0.2.31", STRANGER_ESA_ID, "OtherDrobo")))
    printed, printed_errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(printed), \
            contextlib.redirect_stderr(printed_errors):
        mismatch_driver._run_network_search(person_asked=False)
    check("a search's one summary line goes to stderr, stdout untouched",
          printed.getvalue() == ""
          and printed_errors.getvalue().startswith(
              "[drobo5n] network search (")
          and printed_errors.getvalue().count("\n") == 1,
          (printed.getvalue(), printed_errors.getvalue()))
finally:
    nasd_discovery.resolve = _original_resolve
    nasd_discovery.search_networks = _network_search_quiet

print("\n" + ("ALL PASS" if not failures
              else f"{len(failures)} FAILURES: {failures}"))
sys.exit(1 if failures else 0)

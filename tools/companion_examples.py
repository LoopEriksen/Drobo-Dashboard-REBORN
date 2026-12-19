#!/usr/bin/env python3
"""
companion_examples.py -- make, or check, the example answers published
for companion services in docs/companion-services-examples.json.

WHAT IT DOES
------------
A companion service reads GET /api/capacity, /api/health and
/api/alerts (and /api/alerts?all=1) with its status token. To build
and test against those answers without a Drobo, it needs to know what
each one looks like in each state: no reading yet, healthy, rebuilding,
a drive in trouble, full, unreachable, and back again. This tool runs
the agent against its simulated Drobo, never a real one, puts the
simulator into each state with its fault injection, reads the four
requests with a status token, and either writes what it read to the
file (--write) or checks that the file still says exactly that (the
default, which test_agent.py runs).

WHY BOTH PORTS
--------------
The page promises the same answers on the agent's own port and on the
status listener. Each state is read from both, and a difference is
reported rather than written, so the examples also prove that promise
in every state they show.

WHY THE TIMES ARE MADE UP
-------------------------
Every time in these answers is stamped during a poll, by the Snapshot
and Alert default factories or by the monitor's alert rules, and those
factories capture time.time when their class is defined, so no
injected clock reaches them. So each run's real times are mapped back
to the poll they fell in, and each poll is given a made-up time: the
first at FIRST_POLL_AT, then one every SECONDS_BETWEEN_POLLS, asked
ASKED_SECONDS_AFTER_LAST_POLL after the last. That keeps what matters
(which poll raised, last saw or cleared an alert, and which poll the
reading is) and makes the file the same on every run. A time that falls
in no poll, or a time-like number left over, stops the run instead.

Run from the repository's top folder:

    py tools/companion_examples.py --write   # rebuild and write it
    py tools/companion_examples.py           # check it (or --check)

Exit codes: 0 when the file matches or was written; 1 when it differs
from the agent's answers, or the two ports answer differently; 2 when
the examples could not be built (a port could not be bound, a time fell
outside every poll because the clock stepped mid-run, the clock went
back before the requests, or the driver was not the simulator). Run it
again after a 2.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import http.client
import io
import json
import os
import secrets
import socket
import sys
import threading
import time

_TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_DIR = os.path.abspath(os.path.join(_TOOLS_DIR, ".."))
sys.path.insert(0, os.path.join(_REPO_DIR, "agent"))

from drobo_agent import api, config, drivers, notify  # noqa: E402
from drobo_agent import status_listener, status_tokens  # noqa: E402
from drobo_agent.monitor import Monitor  # noqa: E402

#: The file this tool writes and checks, beside the companion page.
EXAMPLES_PATH = os.path.join(_REPO_DIR, "docs",
                             "companion-services-examples.json")
#: The same path as it is named to the person running the tool.
EXAMPLES_SHOWN_PATH = "docs/companion-services-examples.json"

#: The four requests a status token makes, in the order of the file.
REQUEST_PATHS = ("/api/capacity", "/api/health", "/api/alerts",
                 "/api/alerts?all=1")

#: The made-up time of the first poll: 1 January 2026, 00:00:00.5 UTC.
#: The .5 makes a fake parse the fraction that real times carry.
FIRST_POLL_AT = 1767225600.5
#: The made-up time between two polls, the agent's default poll_seconds.
SECONDS_BETWEEN_POLLS = 10
#: How long after the last poll each request is made, in made-up time.
ASKED_SECONDS_AFTER_LAST_POLL = 4
#: A real pause between polls, so that no two polls' real time spans
#: can touch even on a clock that ticks every 15.6 ms (Windows).
PAUSE_BETWEEN_POLLS_SECONDS = 0.1
#: The oldest a real reading may be when it is read here; anything
#: older means the run stalled, and its examples would not be the ones
#: meant.
LONGEST_REAL_AGE_SECONDS = 60
#: How long one request may take before the run is given up.
REQUEST_TIMEOUT_SECONDS = 10
#: Above this, a number with a fraction is a Unix time, not a fraction
#: or a temperature.
SMALLEST_UNIX_TIME = 1e9

#: A step that takes one reading (Monitor.poll_once); every other step
#: is a MockDriver fault, written as (method name, its arguments...).
POLL = "poll"

#: (state name, its description, its steps). Each state is built on a
#: fresh simulator and agent. The names and descriptions are published
#: in the file and on docs/companion-services.md, word for word.
EXAMPLE_STATES = (
    ("no-reading-yet",
     "The agent has started and its first reading has not finished: "
     "capacity and health answer {}, there are no alerts, and no answer "
     "has a reading time.",
     ()),
    ("healthy",
     "Four healthy drives and an empty bay, the pack about 57% full: no "
     "alerts.",
     (POLL, POLL)),
    ("rebuilding",
     "The pack is re-laying out its data after a drive change: "
     "relayout_count is 1 and the relayout alert stands.",
     (POLL, ("start_relayout",), POLL, POLL)),
    ("drive-warning",
     "The drive in bay 3 reports a problem, which is how a real 5N shows "
     "a failing or failed disk.",
     (POLL, ("warn_bay", 3), POLL, POLL)),
    ("drive-failed",
     "The drive in bay 3 has failed, as the simulator shows it (a real 5N "
     "shows drive-warning-3 instead). The pack loses its space and is "
     "then 85% full, so capacity-warning stands too.",
     (POLL, ("fail_bay", 3), POLL, POLL)),
    ("filling-up",
     "The pack is 90% full, past the warning level (0.85, since the "
     "simulator reports no levels of its own): capacity-warning.",
     (POLL, ("fill_pack", 90), POLL, POLL)),
    ("nearly-full",
     "The pack is 97% full, past the critical level (0.95): "
     "capacity-critical.",
     (POLL, ("fill_pack", 97), POLL, POLL)),
    ("unreachable",
     "The agent's last two polls could not reach the Drobo: capacity's "
     "numbers and health's counts are zeros and its levels null, with a "
     "null reading time, and the unreachable alert stands.",
     (POLL, ("stop_answering",), POLL, POLL)),
    ("unreachable-while-rebuilding",
     "The Drobo stopped answering while the pack was rebuilding: health's "
     "relayout_count reads 0, which is not a reading, while the relayout "
     "alert raised before stays active.",
     (POLL, ("start_relayout",), POLL, ("stop_answering",), POLL, POLL)),
    ("reachable-again",
     "The Drobo answered again after one poll it missed: a fresh reading, "
     "no active alerts, and with ?all=1 the unreachable alert, cleared.",
     (POLL, ("stop_answering",), POLL, ("reset",), POLL)),
)

#: What the file says about itself, in its "about" key.
ABOUT = (
    "What a companion service's status token reads from GET "
    "/api/capacity, /api/health and /api/alerts (and /api/alerts?all=1) "
    "in each state below, on the agent's own port and on the status "
    "listener alike; every answer is a 200. The values come from the "
    "agent's simulated Drobo, never a real one, and every time is made up "
    "as made_up_times says: each poll is given one time, so here an "
    "alert's times can equal reading_taken_at, where from the agent they "
    "can be a few seconds later. Described in docs/companion-services.md, "
    "under Example answers. Made by py tools/companion_examples.py "
    "--write, and the agent's tests fail when its real answers stop "
    "matching these.")

#: The alert keys that hold a time, null or not.
ALERT_TIME_KEYS = ("first_seen", "last_seen", "cleared_at")

#: The last line printed when the file differs from the agent.
WHAT_TO_DO_LINE = (
    "Run py tools/companion_examples.py --write, review the diff, and "
    "update docs/companion-services.md if a key or a meaning moved.")


class ExamplesNotBuiltError(Exception):
    """The examples could not be built this run; running again may
    work (exit 2)."""


class PortsDisagreeError(Exception):
    """The agent's own port and the status listener answered one
    request differently (exit 1)."""


class _NoNotifications(notify.Notifier):
    """The simulated agent's alerts go nowhere: a run of this tool must
    never reach a phone, a mail server or the console."""

    name = "none"

    def send(self, title: str, message: str, severity: str) -> None:
        """Send nothing."""


def main(argv=None) -> int:
    """Build the examples, then write them or check the file."""
    arguments = _parse_args(argv)
    try:
        document = example_document()
    except PortsDisagreeError as exc:
        print(exc)
        return 1
    except ExamplesNotBuiltError as exc:
        print(f"the examples could not be built: {exc}; run it again")
        return 2
    if arguments.write:
        _write_file(document)
        print(f"wrote {EXAMPLES_SHOWN_PATH}: {len(document['states'])} "
              f"states, both ports agreeing in each")
        return 0
    return _check_against_file(document)


def _parse_args(argv):
    """--write or --check, and check when neither is given."""
    parser = argparse.ArgumentParser(
        description="Make or check docs/companion-services-examples.json "
                    "from the agent's simulated Drobo.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true",
                      help="rebuild the examples and write the file")
    mode.add_argument("--check", action="store_true",
                      help="rebuild them and compare with the file "
                           "(the default)")
    return parser.parse_args(argv)


def example_document() -> dict:
    """The whole file's content, every state built on a fresh agent."""
    return {
        "about": ABOUT,
        "made_up_times": {
            "first_poll_at": FIRST_POLL_AT,
            "seconds_between_polls": SECONDS_BETWEEN_POLLS,
            "asked_seconds_after_last_poll": ASKED_SECONDS_AFTER_LAST_POLL,
        },
        "states": {
            state_name: {"description": description,
                         "answers": _answers_in_state(state_name, script)}
            for state_name, description, script in EXAMPLE_STATES},
    }


def _answers_in_state(state_name: str, script) -> dict:
    """
    {request: its answer} after `script`, read from both ports and
    normalised. Both ports must give the same answer, or the run stops
    with PortsDisagreeError: the page promises they do.
    """
    simulated_agent = _SimulatedAgent()
    try:
        simulated_agent.start()
        poll_times = _run_script(simulated_agent.monitor, script)
        return {request_path: _answer_on_both_ports(
                    simulated_agent, request_path, poll_times, state_name)
                for request_path in REQUEST_PATHS}
    finally:
        simulated_agent.stop()


def _answer_on_both_ports(simulated_agent, request_path: str,
                          poll_times: _PollTimes, state_name: str) -> dict:
    """One request's normalised answer, the same from both ports."""
    main_answer, listener_answer = simulated_agent.read(request_path)
    main_normalised = _normalised_answer(main_answer, poll_times)
    if _normalised_answer(listener_answer, poll_times) != main_normalised:
        raise PortsDisagreeError(
            f"the agent's own port and the status listener answer "
            f"{request_path} differently in {state_name}")
    _refuse_unnormalised_times(main_normalised, poll_times, request_path)
    return main_normalised


class _SimulatedAgent:
    """
    One agent on this PC's loopback address: the simulated Drobo, the
    agent's own port on a port the system picks, the status listener on
    a free one, and one status token kept in memory. Nothing is written
    to disk, and nothing listens on anything but 127.0.0.1.
    """

    def __init__(self):
        self.monitor = None
        self._status_token = ""
        self._http_server = None
        self._serve_thread = None
        self._listener = None
        self._listener_port = 0

    def start(self) -> None:
        """Start both ports; ExamplesNotBuiltError when either cannot
        listen, or when the driver is not the simulator."""
        self._listener_port = _free_loopback_port()
        agent_config = _simulated_agent_config(self._listener_port)
        self.monitor = Monitor(agent_config, _NoNotifications())
        if not isinstance(self.monitor.driver, drivers.MockDriver):
            raise ExamplesNotBuiltError(
                "the agent's driver is not the simulator")
        issued_tokens = status_tokens.StatusTokens()
        self._status_token = issued_tokens.issue(
            "example answers")["status_token"]
        self._start_main_port(agent_config, issued_tokens)
        self._start_listener(agent_config, issued_tokens)

    def _start_main_port(self, agent_config: dict, issued_tokens) -> None:
        """The agent's own port, served on a thread."""
        try:
            self._http_server = api.build_http_server(
                agent_config, self.monitor, None, None, issued_tokens)
        except OSError as exc:
            raise ExamplesNotBuiltError(
                f"the agent's own port could not listen ({exc})") from exc
        self._serve_thread = threading.Thread(
            target=self._http_server.serve_forever,
            kwargs={"poll_interval": 0.05}, daemon=True)
        self._serve_thread.start()

    def _start_listener(self, agent_config: dict, issued_tokens) -> None:
        """
        The status listener. It does not raise when its bind fails: it
        keeps trying on a thread and says why in its state, so the
        state is read here, and stop() ends the retrying.
        """
        listener_state = status_listener.ListenerState.from_config(
            agent_config)
        with contextlib.redirect_stdout(io.StringIO()):
            self._listener = status_listener.start_status_listener(
                agent_config, self.monitor, issued_tokens, listener_state)
        state = listener_state.as_dict()
        if self._listener is None or not state["listening"]:
            raise ExamplesNotBuiltError(
                f"the status listener could not listen "
                f"({state['not_listening_reason']})")

    def read(self, request_path: str) -> tuple[dict, dict]:
        """(the agent's own port's answer, the listener's answer)."""
        main_port = self._http_server.server_address[1]
        return (_get_answer(main_port, request_path, self._status_token),
                _get_answer(self._listener_port, request_path,
                            self._status_token))

    def stop(self) -> None:
        """Stop the listener and the agent's port, whichever started."""
        if self._listener is not None:
            self._listener.stop()
        if self._serve_thread is not None:
            self._http_server.shutdown()
        if self._http_server is not None:
            self._http_server.server_close()


def _get_answer(port: int, request_path: str, status_token: str) -> dict:
    """
    One GET to 127.0.0.1 with the status token, parsed. http.client
    goes straight to the address, so no proxy set in the environment
    can stand between the tool and the agent.
    """
    connection = http.client.HTTPConnection(
        "127.0.0.1", port, timeout=REQUEST_TIMEOUT_SECONDS)
    try:
        connection.request("GET", request_path,
                           headers={"X-Status-Token": status_token})
        response = connection.getresponse()
        body = response.read()
    except OSError as exc:
        raise ExamplesNotBuiltError(
            f"GET {request_path} on port {port} got no answer ({exc})"
        ) from exc
    finally:
        connection.close()
    if response.status != 200:
        raise ExamplesNotBuiltError(
            f"GET {request_path} on port {port} answered {response.status}")
    try:
        return json.loads(body)
    except ValueError as exc:
        raise ExamplesNotBuiltError(
            f"GET {request_path} on port {port} did not answer JSON"
        ) from exc


def _simulated_agent_config(listener_port: int) -> dict:
    """The agent's defaults, with the simulator, loopback addresses and
    a token made for this run and written nowhere."""
    agent_config = copy.deepcopy(config.DEFAULTS)
    agent_config["agent"].update(bind="127.0.0.1", port=0,
                                 token=secrets.token_urlsafe(24))
    # Explicitly the simulator: the defaults name the real driver,
    # which would search this PC's networks for a Drobo.
    agent_config["drobo"] = {"driver": "mock"}
    agent_config["status_listener"] = {
        "enabled": True, "bind": "127.0.0.1", "port": listener_port,
        "allowed_clients": ["127.0.0.1"]}
    return agent_config


def _free_loopback_port() -> int:
    """
    A port on 127.0.0.1 that was free a moment ago. Another program
    can take it first; the listener then says so, and the run stops
    with exit 2. A probe socket that cannot be opened or bound (no
    free port, no loopback) stops the run with exit 2 too: left as a
    traceback it would end in exit 1, which test_agent.py reads as a
    real difference and does not retry.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            return probe.getsockname()[1]
    except OSError as exc:
        raise ExamplesNotBuiltError(
            f"no free port on 127.0.0.1 for the status listener ({exc})"
        ) from exc


def _run_script(monitor, script) -> _PollTimes:
    """
    Run a state's steps: a poll is Monitor.poll_once, never the poll
    thread, timed so each time it stamps can be mapped to it; anything
    else is a MockDriver fault. The driver is checked again here, so a
    fault can never be sent to a real one.
    """
    if not isinstance(monitor.driver, drivers.MockDriver):
        raise ExamplesNotBuiltError("the agent's driver is not the simulator")
    poll_times = _PollTimes()
    for step in script:
        if step != POLL:
            fault_name, *fault_arguments = step
            getattr(monitor.driver, fault_name)(*fault_arguments)
            continue
        started_at = time.time()
        monitor.poll_once()
        poll_times.add(started_at, time.time())
        time.sleep(PAUSE_BETWEEN_POLLS_SECONDS)
    return poll_times


class _PollTimes:
    """The real time span of each poll in a state's run, and the
    made-up time each one is given."""

    def __init__(self):
        self.spans: list[tuple[float, float]] = []

    def add(self, started_at: float, finished_at: float) -> None:
        """One more poll, started and finished at these real times."""
        self.spans.append((started_at, finished_at))

    def made_up_times(self) -> list[float]:
        """Each poll's made-up time, in order."""
        return [FIRST_POLL_AT + SECONDS_BETWEEN_POLLS * poll_index
                for poll_index in range(len(self.spans))]

    def made_up(self, real_seconds: float) -> float:
        """
        The made-up time of the one poll whose real span holds
        `real_seconds`. A time in no span, or in two, means the clock
        stepped during the run, so the examples would be wrong.
        """
        matching_polls = [
            poll_index for poll_index, (started_at, finished_at)
            in enumerate(self.spans)
            if started_at <= real_seconds <= finished_at]
        if len(matching_polls) != 1:
            raise ExamplesNotBuiltError(
                f"the time {real_seconds!r} fell in {len(matching_polls)} "
                f"polls, not one; the clock may have stepped")
        return self.made_up_times()[matching_polls[0]]

    def asked_at(self) -> float:
        """The made-up time the requests are made: a little after the
        last poll."""
        return self.made_up_times()[-1] + ASKED_SECONDS_AFTER_LAST_POLL


def _normalised_answer(answer: dict, poll_times: _PollTimes) -> dict:
    """
    A copy of `answer` with every time made up (see the module's
    docstring): each alert's times, reading_taken_at, and
    reading_age_seconds worked out from the made-up times. A null stays
    null, and a key that is absent stays absent. A reading time with
    no age stops the run (exit 2): beside a reading time, the agent
    gives a null age only when the clock went back after the reading,
    so here it can only mean a clock step between a poll and the
    requests, and written down it would put a null age beside a fresh
    reading in the examples.
    """
    normalised = copy.deepcopy(answer)
    for alert in normalised.get("alerts", []):
        _make_up_alert_times(alert, poll_times)
    if normalised.get("reading_taken_at") is not None:
        normalised["reading_taken_at"] = poll_times.made_up(
            normalised["reading_taken_at"])
    if (normalised.get("reading_taken_at") is not None
            and normalised.get("reading_age_seconds") is None):
        raise ExamplesNotBuiltError(
            "an answer has a reading time but no age: the clock went back "
            "during the run")
    if normalised.get("reading_age_seconds") is not None:
        normalised["reading_age_seconds"] = _made_up_age(normalised,
                                                         poll_times)
    return normalised


def _make_up_alert_times(alert: dict, poll_times: _PollTimes) -> None:
    """Put the made-up time in place of each of the alert's times that
    is not null."""
    for time_key in ALERT_TIME_KEYS:
        if alert.get(time_key) is not None:
            alert[time_key] = poll_times.made_up(alert[time_key])


def _made_up_age(normalised: dict, poll_times: _PollTimes) -> int:
    """
    The reading's age when the requests are made, in made-up time. The
    real age must be a whole number of seconds that a run which did not
    stall gives, and a reading time must stand beside it.
    """
    real_age = normalised["reading_age_seconds"]
    if (isinstance(real_age, bool) or not isinstance(real_age, int)
            or not 0 <= real_age <= LONGEST_REAL_AGE_SECONDS):
        raise ExamplesNotBuiltError(
            f"reading_age_seconds was {real_age!r}, not a whole number "
            f"from 0 to {LONGEST_REAL_AGE_SECONDS}")
    if normalised.get("reading_taken_at") is None:
        raise ExamplesNotBuiltError(
            "an answer gave a reading age with no reading time")
    return int(poll_times.asked_at() - normalised["reading_taken_at"])


def _refuse_unnormalised_times(answer: dict, poll_times: _PollTimes,
                               request_path: str) -> None:
    """
    Stop the run when a number with a fraction that looks like a Unix
    time is not one of the made-up times: a time-like key added to an
    answer later must be made up here too, never written as it was.
    Byte counts are whole numbers, so they are never mistaken for one.
    """
    made_up_times = set(poll_times.made_up_times())
    for key_path, leaf in _leaves(answer, ""):
        if (isinstance(leaf, float) and leaf > SMALLEST_UNIX_TIME
                and leaf not in made_up_times):
            raise ExamplesNotBuiltError(
                f"{request_path} carries a time this tool does not make "
                f"up, at {key_path}")


def _leaves(value, key_path: str):
    """(where, value) for every value in a JSON answer that is not a
    dict or a list, where written like alerts[0].first_seen."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _leaves(child, f"{key_path}.{key}".lstrip("."))
        return
    if isinstance(value, list):
        for index, child in enumerate(value):
            yield from _leaves(child, f"{key_path}[{index}]")
        return
    yield key_path, value


def _check_against_file(document: dict) -> int:
    """
    Compare the examples just built with the file: 0 when they match,
    1 with one line per difference. Parsed JSON is compared as compact
    JSON text with its keys sorted, never as the file's bytes, so a
    checkout that turned the line endings into CRLF still matches,
    while true and 1, or 0.0 and 0, still differ, as they do to a
    typed companion. When no per-part sentence names a difference but
    the two still differ, one line says so: "matches" is never printed
    for a file that does not.
    """
    try:
        with open(EXAMPLES_PATH, encoding="utf-8") as examples_file:
            file_document = json.load(examples_file)
    except (OSError, ValueError) as exc:
        print(f"{EXAMPLES_SHOWN_PATH} could not be read ({exc})")
        print(WHAT_TO_DO_LINE)
        return 1
    differences = _differences(file_document, document)
    if not differences and _compact(file_document) != _compact(document):
        differences = [f"{EXAMPLES_SHOWN_PATH} differs from this tool's "
                       f"output"]
    if not differences:
        print(f"{EXAMPLES_SHOWN_PATH} matches the agent's answers in all "
              f"{len(document['states'])} states, on both ports")
        return 0
    for difference in differences:
        print(difference)
    print(WHAT_TO_DO_LINE)
    return 1


def _differences(file_document, document: dict) -> list[str]:
    """One sentence per way the file differs from what was built."""
    if not isinstance(file_document, dict):
        return [f"{EXAMPLES_SHOWN_PATH} is not a JSON object"]
    differences = [
        f"{EXAMPLES_SHOWN_PATH}'s {top_key} differs from this tool's"
        for top_key in ("about", "made_up_times")
        if _compact(file_document.get(top_key)) != _compact(
            document[top_key])]
    differences += [
        f"{EXAMPLES_SHOWN_PATH} has a key this tool does not write: {key}"
        for key in file_document if key not in document]
    file_states = file_document.get("states")
    if not isinstance(file_states, dict):
        return differences + [f"{EXAMPLES_SHOWN_PATH} has no states"]
    differences += [f"{state_name}: missing from the file"
                    for state_name in document["states"]
                    if state_name not in file_states]
    differences += [f"{state_name}: in the file, but no longer an example"
                    for state_name in file_states
                    if state_name not in document["states"]]
    for state_name, state in document["states"].items():
        if state_name in file_states:
            differences += _state_differences(
                state_name, file_states[state_name], state)
    return differences


def _state_differences(state_name: str, file_state, state: dict
                       ) -> list[str]:
    """The differences within one state: its keys, its description,
    each request's answer, and any answer only the file has, which
    would otherwise stay published unchecked."""
    if not isinstance(file_state, dict):
        return [f"{state_name}: not a JSON object in the file"]
    differences = [
        f"{state_name}: the file has a key this tool does not write: {key}"
        for key in file_state if key not in state]
    if _compact(file_state.get("description")) != _compact(
            state["description"]):
        differences.append(f"{state_name}: the description differs")
    file_answers = file_state.get("answers")
    if not isinstance(file_answers, dict):
        file_answers = {}
    for request_path, answer in state["answers"].items():
        file_answer = file_answers.get(request_path)
        if _compact(file_answer) == _compact(answer):
            continue
        differences.append(
            f"{state_name}, GET {request_path}: the file says "
            f"{_compact(file_answer)}; the agent answers {_compact(answer)}")
    differences += [
        f"{state_name}, GET {request_path}: in the file, but not a request "
        f"this tool makes"
        for request_path in file_answers
        if request_path not in state["answers"]]
    return differences


def _compact(answer) -> str:
    """
    An answer on one line, keys sorted, ASCII only. Two of these are
    equal only when the JSON is: Python's == takes True for 1 and 0.0
    for 0, so comparing parsed JSON with it would miss a changed type.
    """
    return json.dumps(answer, sort_keys=True, separators=(",", ":"))


def _write_file(document: dict) -> None:
    """Write the file: two-space indent, the agent's own key order, a
    newline at the end and LF line endings on every system."""
    with open(EXAMPLES_PATH, "w", encoding="utf-8",
              newline="\n") as examples_file:
        examples_file.write(
            json.dumps(document, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    sys.exit(main())

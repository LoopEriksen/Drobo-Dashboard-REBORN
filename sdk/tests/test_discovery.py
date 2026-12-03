"""
Offline tests for finding the Drobo
without a static IP (drobo_nasd/discovery.py).

Everything here runs without a LAN or a real device: mDNS packets are
built by hand, and "the Drobo" for identity-verification tests is a
local TCP server that plays back the real captured greeting at
sdk/tests/fixtures/esatm-sample.xml (esa_id "FAKESERIALFAKES"). The one
exception -- a live end-to-end check against real hardware, at the
address in the DROBO_LIVE_HOST environment variable -- SKIPs gracefully
when no device answers, so this suite passes on a machine with no Drobo
too.

    py test_discovery.py

Run this after changing anything under drobo_nasd/discovery.py or the
identity bits of drobo_nasd/esatm.py.
"""

import contextlib
import errno
import ipaddress
import os
import socket
import struct
import subprocess
import sys
import threading
import time
import types
import warnings

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")))

from drobo_nasd import discovery, esatm, netcheck  # noqa: E402

# The network search connects to the addresses of this PC's own
# networks, and no check here may reach a real one. A recorder stands in
# for it file-wide; the sections that test the real search put it back
# inside try/finally, with its probe replaced or on loopback only.
_real_search_networks = discovery.search_networks
_network_search_calls = []


def _network_search_recorder(**kwargs):
    _network_search_calls.append(kwargs)
    return discovery.NetworkSearchResult(
        drobos=[], steps=[], probed_addresses=frozenset(),
        person_asked=kwargs.get("person_asked", False))


discovery.search_networks = _network_search_recorder

FIXTURE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "fixtures", "esatm-sample.xml")
SAMPLE_ESA_ID = "FAKESERIALFAKES"
# Overridable so no real address needs to live in this file. The default
# is a placeholder; the live check simply SKIPs unless a device answers
# there.
LIVE_HOST = os.environ.get("DROBO_LIVE_HOST", "10.0.0.50")
LIVE_PORT = 5000

failures = []


def check(label, condition, failure_detail=""):
    print(("  PASS  " if condition else "  FAIL  ") + label +
          (f"  {failure_detail}" if failure_detail and not condition else ""))
    if not condition:
        failures.append(label)


GREETING_PAYLOAD = open(FIXTURE_PATH, "rb").read()


# ---------------------------------------------------------------------------
# A tiny fake nasd: serve one DRINASD greeting on localhost, exactly
# like the real device does unprompted on connect, so
# verify_candidate/resolve() can be exercised end-to-end through the
# real socket path.
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def fake_drobo(payload: bytes):
    frame = (esatm.SIGNATURE + b"\x01\x01\x00\x00"
             + struct.pack(">I", len(payload)) + payload)
    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_socket.bind(("127.0.0.1", 0))
    server_socket.listen(1)
    # Set here, before the thread starts, not inside serve(): the
    # with-block below can close server_socket before the thread first
    # runs, and settimeout() on a closed socket raised an uncaught
    # OSError that printed a traceback.
    server_socket.settimeout(2.0)
    host, port = server_socket.getsockname()

    def serve():
        try:
            connection, _ = server_socket.accept()
        except OSError:
            return
        try:
            connection.sendall(frame)
        except OSError:
            pass
        finally:
            connection.close()

    server_thread = threading.Thread(target=serve, daemon=True)
    server_thread.start()
    try:
        yield host, port
    finally:
        server_socket.close()
        server_thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
print("\n== verify_candidate: identity match ==")
# ---------------------------------------------------------------------------

with fake_drobo(GREETING_PAYLOAD) as (host, port):
    candidate = discovery.Candidate(host, port, "test")
    verified = discovery.verify_candidate(candidate,
                                          expected_esa_id=SAMPLE_ESA_ID)
    check("match returns VerificationResult",
          isinstance(verified, discovery.VerificationResult))
    check(
        "match esa_id correct",
        verified.identity["esa_id"] == SAMPLE_ESA_ID,
        verified.identity["esa_id"],
    )
    check("match is not flagged first_run", verified.first_run is False)
    check(
        "identity carries disk_pack_id",
        verified.identity["disk_pack_id"] == "0000000000000000",
        verified.identity["disk_pack_id"],
    )
    check("identity carries name",
          verified.identity["name"] == "TestDrobo", verified.identity["name"])
    check("identity carries model",
          verified.identity["model"] == "Drobo 5N", verified.identity["model"])
    check(
        "identity carries firmware",
        verified.identity["firmware"].startswith("4.3.1"),
        verified.identity["firmware"],
    )

# ---------------------------------------------------------------------------
print("\n== verify_candidate: identity mismatch is REFUSED ==")
# ---------------------------------------------------------------------------

with fake_drobo(GREETING_PAYLOAD) as (host, port):
    candidate = discovery.Candidate(host, port, "test")
    try:
        discovery.verify_candidate(
            candidate, expected_esa_id="drb-not-the-real-one")
        check("mismatch raises IdentityMismatchError", False)
    except discovery.IdentityMismatchError as exc:
        check("mismatch raises IdentityMismatchError", True)
        check(
            "mismatch message names both ids",
            "drb-not-the-real-one" in str(exc) and SAMPLE_ESA_ID in str(exc),
            str(exc),
        )

# ---------------------------------------------------------------------------
print("\n== verify_candidate: first run, no expectation configured ==")
# ---------------------------------------------------------------------------

with fake_drobo(GREETING_PAYLOAD) as (host, port):
    candidate = discovery.Candidate(host, port, "test")
    verified = discovery.verify_candidate(candidate, expected_esa_id="")
    check("first run accepts and reports identity", verified.first_run is True)
    check(
        "first run still reports the real esa_id",
        verified.identity["esa_id"] == SAMPLE_ESA_ID,
        verified.identity["esa_id"],
    )

# ---------------------------------------------------------------------------
print("\n== resolve(): end-to-end refuse-on-mismatch (the safety property) ==")
# ---------------------------------------------------------------------------

_original_discover_mdns, _original_resolve_hostname, _original_sweep_subnet = (
    discovery.discover_mdns,
    discovery.resolve_hostname,
    discovery.sweep_subnet,
)
discovery.discover_mdns = lambda timeout=3.0: []
discovery.resolve_hostname = lambda hostname, port=esatm.DEFAULT_PORT: None
try:
    with fake_drobo(GREETING_PAYLOAD) as (host, port):
        try:
            discovery.resolve(expected_esa_id="drb-someone-elses-drobo",
                              last_known_ip=host, port=port, mdns_timeout=0.1)
            check("resolve() refuses a mismatched device end-to-end", False)
        except discovery.IdentityMismatchError:
            check("resolve() refuses a mismatched device end-to-end", True)

    print("\n== resolve(): end-to-end first-run pairing ==")
    with fake_drobo(GREETING_PAYLOAD) as (host, port):
        verified = discovery.resolve(
            expected_esa_id="", last_known_ip=host, port=port, mdns_timeout=0.1
        )
        check("resolve() accepts and reports on first run",
              verified.first_run is True)
        check(
            "resolve() found it via last-known",
            verified.candidate.source == "last-known",
            verified.candidate.source,
        )
        check(
            "resolve() reports the real esa_id",
            verified.identity["esa_id"] == SAMPLE_ESA_ID,
            verified.identity["esa_id"],
        )

    print("\n== resolve(): nothing found at all ==")
    try:
        discovery.resolve(expected_esa_id="", last_known_ip="",
                          port=59999, mdns_timeout=0.1)
        check("resolve() with no candidates raises LookupError", False)
    except discovery.IdentityMismatchError:
        check(
            "resolve() with no candidates raises LookupError, not "
            "IdentityMismatchError",
            False,
        )
    except LookupError:
        check("resolve() with no candidates raises LookupError", True)
finally:
    (
        discovery.discover_mdns,
        discovery.resolve_hostname,
        discovery.sweep_subnet,
    ) = (
        _original_discover_mdns,
        _original_resolve_hostname,
        _original_sweep_subnet,
    )


# ---------------------------------------------------------------------------
print("\n== mDNS record parsing against synthetic packets (no LAN) ==")
# ---------------------------------------------------------------------------


def _encode_dns_name(name: str) -> bytes:
    encoded_name = b""
    for label in name.split("."):
        if label:
            encoded_name += bytes([len(label)]) + label.encode("ascii")
    return encoded_name + b"\x00"


def _dns_resource_record(name: str, record_type: int,
                         record_data: bytes) -> bytes:
    return (
        _encode_dns_name(name)
        + struct.pack("!HHIH", record_type, 1, 120, len(record_data))
        + record_data
    )


srv_record_data = struct.pack("!HHH", 0, 0,
                              5000) + _encode_dns_name("MyDrobo.local")
a_record_data = socket.inet_aton("10.0.0.50")
plain_packet = (
    struct.pack("!HHHHHH", 0, 0x8400, 0, 2, 0, 0)
    + _dns_resource_record("MyDrobo._nasd._tcp.local",
                           discovery.RECORD_TYPE_SRV, srv_record_data)
    + _dns_resource_record("MyDrobo.local", discovery.RECORD_TYPE_A,
                           a_record_data)
)
plain_records = discovery.parse_mdns_response(plain_packet)
srv_records = [r for r in plain_records if r["type"]
               == discovery.RECORD_TYPE_SRV]
a_records = [r for r in plain_records if r["type"] == discovery.RECORD_TYPE_A]
check("two records parsed", len(plain_records) == 2, plain_records)
check("SRV record extracted with port",
      srv_records and srv_records[0]["port"] == 5000, srv_records)
check("SRV record target name decoded",
      srv_records and srv_records[0]["value"] == "MyDrobo.local", srv_records)
check("A record extracted",
      a_records and a_records[0]["value"] == "10.0.0.50", a_records)

# name compression: a second record whose name is a pointer back into
# the packet points at offset 12, the first record's name
compressed_name_pointer = struct.pack("!H", 0xC000 | 12)
compressed_packet = (
    struct.pack("!HHHHHH", 0, 0x8400, 0, 2, 0, 0)
    + _dns_resource_record("MyDrobo._nasd._tcp.local",
                           discovery.RECORD_TYPE_SRV, srv_record_data)
    + compressed_name_pointer
    + struct.pack("!HHIH", discovery.RECORD_TYPE_A, 1,
                  120, len(a_record_data))
    + a_record_data
)
compressed_records = discovery.parse_mdns_response(compressed_packet)
check(
    "compressed name pointer resolves",
    len(compressed_records) == 2
    and compressed_records[1]["name"] == "MyDrobo._nasd._tcp.local",
    compressed_records,
)

# a short/garbage packet must not raise
check("garbage packet yields no records, no crash",
      discovery.parse_mdns_response(b"\x00" * 4) == [])

# Found 2026-10-29, fixed 2026-11-02: an A record of the wrong length or
# an SRV record too short for its port gives a record with no "value" or
# no "port", and reading it raised KeyError, which aborted the whole
# browse -- so the hostname and last-known candidates were never tried.
# The sender is still a candidate: whoever answers a _nasd._tcp query is
# advertising nasd.
_MALFORMED_SENDER = ("127.0.0.9", discovery.MDNS_PORT)


def _one_record_packet(name: str, record_type: int,
                       record_data: bytes) -> bytes:
    return (struct.pack("!HHHHHH", 0, 0x8400, 0, 1, 0, 0)
            + _dns_resource_record(name, record_type, record_data))


_bad_a_packet = _one_record_packet(
    "MyDrobo.local", discovery.RECORD_TYPE_A, b"\x0a\x00\x00\x32\x00")
_short_srv_packet = _one_record_packet(
    "MyDrobo._nasd._tcp.local", discovery.RECORD_TYPE_SRV, b"\x00" * 4)
for _label, _malformed_packet in (
        ("an A record of 5 bytes", _bad_a_packet),
        ("an SRV record of 4 bytes", _short_srv_packet)):
    try:
        _found = discovery._candidates_from_packet(_malformed_packet,
                                                   _MALFORMED_SENDER)
    except KeyError as exc:
        _found = f"raised KeyError {exc}"
    check(f"{_label} leaves only the sender as a candidate",
          _found == [discovery.Candidate("127.0.0.9",
                                         esatm.DEFAULT_PORT, "mdns")],
          _found)


def _udp_pair() -> tuple[socket.socket, socket.socket]:
    """A receiver bound on 127.0.0.1 and a sender; nothing leaves this
    PC."""
    receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver_socket.bind(("127.0.0.1", 0))
    receiver_socket.settimeout(0.05)
    sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    return receiver_socket, sender_socket


_receiver_socket, _sender_socket = _udp_pair()
try:
    _receiver_address = _receiver_socket.getsockname()
    _sender_socket.sendto(_bad_a_packet, _receiver_address)
    _sender_socket.sendto(
        _one_record_packet("MyDrobo.local", discovery.RECORD_TYPE_A,
                           socket.inet_aton("10.0.0.51")),
        _receiver_address)
    try:
        _collected = discovery._collect_mdns_replies(_receiver_socket, 0.6)
    except KeyError as exc:
        _collected = f"raised KeyError {exc}"
    check("one malformed reply does not stop the replies after it",
          isinstance(_collected, dict) and "10.0.0.51" in _collected,
          _collected)
finally:
    _receiver_socket.close()
    _sender_socket.close()


# The listen window is measured on the monotonic clock. Until 2026-11-02
# it used the wall clock, so a clock step during the browse (an NTP or
# daylight-saving sync, a manual change) could stretch the window
# without bound or cut it to nothing. Here the wall clock is frozen at
# 0.0, as if it had stepped back, and the browse must still end.
# time as discovery sees it, with time() stuck at 0.0.
_FrozenWallClock = types.SimpleNamespace(
    time=lambda: 0.0, monotonic=time.monotonic, sleep=time.sleep)
_receiver_socket, _sender_socket = _udp_pair()
_original_discovery_time = discovery.time
discovery.time = _FrozenWallClock
try:
    _listener = threading.Thread(
        target=discovery._collect_mdns_replies,
        args=(_receiver_socket, 0.3), daemon=True)
    _listener.start()
    _listener.join(3)
    check("a wall clock that stands still does not stretch the listen "
          "window", not _listener.is_alive())
finally:
    # Restored even if the listener is still running: with the real
    # wall clock back, the old code's loop ends on its own.
    discovery.time = _original_discovery_time
    _listener.join(3)
    _receiver_socket.close()
    _sender_socket.close()

# ---------------------------------------------------------------------------
print("\n== discovery ordering: known addresses, hostname, mDNS ==")
# ---------------------------------------------------------------------------


def _quick_candidates(**quick_step_arguments):
    """Every candidate the quick steps give, in the order resolve()
    meets them."""
    return [candidate for _step_name, step_candidates
            in discovery._quick_steps(**quick_step_arguments)
            for candidate in step_candidates]


_original_discover_mdns, _original_resolve_hostname, _original_sweep_subnet = (
    discovery.discover_mdns,
    discovery.resolve_hostname,
    discovery.sweep_subnet,
)
discovery.discover_mdns = lambda timeout=3.0: [
    discovery.Candidate("10.0.0.5", 5000, "mdns")]
discovery.resolve_hostname = lambda hostname, port=esatm.DEFAULT_PORT: (
    discovery.Candidate("10.0.0.6", port, "hostname") if hostname else None
)
discovery.sweep_subnet = lambda **kwargs: [
    discovery.Candidate("10.0.0.7", 5000, "sweep")]
try:
    _network_search_calls.clear()
    candidates = _quick_candidates(
        hostname="drobo.local", last_known_ip="10.0.0.9", mdns_timeout=0.1)
    check("the quick steps never include the network search",
          all(c.source not in ("sweep", "neighbour") for c in candidates)
          and _network_search_calls == [],
          (candidates, _network_search_calls))
    check("order is known addresses, hostname, mDNS",
          [c.source for c in candidates] == ["last-known", "hostname", "mdns"],
          [c.source for c in candidates])

    last_known_only_candidates = _quick_candidates(
        hostname="", last_known_ip="10.0.0.9", mdns_timeout=0.1)
    check("last-known IP is tried even with no hostname",
          any(c.host == "10.0.0.9" and c.source == "last-known"
              for c in last_known_only_candidates),
          last_known_only_candidates)

    discovery.discover_mdns = lambda timeout=3.0: [
        discovery.Candidate("10.0.0.9", 5000, "mdns")]
    deduplicated_candidates = _quick_candidates(
        hostname="", last_known_ip="10.0.0.9", mdns_timeout=0.1)
    check(
        "duplicate host:port collapsed, higher-priority source kept",
        len(deduplicated_candidates) == 1
        and deduplicated_candidates[0].source == "last-known",
        deduplicated_candidates,
    )

    # -- addresses somebody typed, because mDNS doesn't work on their
    # network --
    discovery.discover_mdns = lambda timeout=3.0: [
        discovery.Candidate("10.0.0.5", 5000, "mdns")]
    manual_first_candidates = _quick_candidates(
        hostname="drobo.local", last_known_ip="10.0.0.9",
        mdns_timeout=0.1, manual_ips=["10.0.0.77"])
    check("a typed address is tried FIRST, ahead of the multicast browse",
          [c.source for c in manual_first_candidates] == [
              "manual", "last-known", "hostname", "mdns"],
          [c.source for c in manual_first_candidates])
    # The reason for that order: on a network that filters multicast,
    # mDNS never answers, and making someone wait out a dead browse on
    # every poll when they have told us exactly where the device is
    # would be perverse.
    check("the typed address is the one that was typed",
          manual_first_candidates[0].host == "10.0.0.77",
          manual_first_candidates[0])

    blank_filtered_candidates = _quick_candidates(
        mdns_timeout=0.1,
        manual_ips=["  ", "", "10.0.0.77", None])
    check(
        "blank and None entries are dropped rather than probed",
        [c.host for c in blank_filtered_candidates if c.source == "manual"]
        == ["10.0.0.77"],
        blank_filtered_candidates,
    )
    check("whitespace around a typed address is trimmed",
          all(c.host == c.host.strip() for c in blank_filtered_candidates))

    duplicate_candidates = _quick_candidates(
        mdns_timeout=0.1, manual_ips=["10.0.0.5"])
    check("a typed address that mDNS also found is not probed twice",
          len([c for c in duplicate_candidates if c.host == "10.0.0.5"]) == 1,
          duplicate_candidates)
    check("-- and 'manual' wins, since it was asked for explicitly",
          [c for c in duplicate_candidates if c.host == "10.0.0.5"][0].source
          == "manual", duplicate_candidates)

    candidates_without_manual_ips = _quick_candidates(mdns_timeout=0.1)
    check("no manual_ips changes nothing",
          all(c.source != "manual"
              for c in candidates_without_manual_ips))
finally:
    (
        discovery.discover_mdns,
        discovery.resolve_hostname,
        discovery.sweep_subnet,
    ) = (
        _original_discover_mdns,
        _original_resolve_hostname,
        _original_sweep_subnet,
    )


# ---------------------------------------------------------------------------
print("\n== sweep_subnet: time-bounded and off unless requested ==")
# ---------------------------------------------------------------------------

_sweep_started_at = time.time()
swept = discovery.sweep_subnet(
    cidr="198.51.100.0/28", port=59998, time_budget=1.0, workers=16)
_elapsed = time.time() - _sweep_started_at
check(
    "sweep of a TEST-NET-2 /28 finds nothing (nobody there)",
    swept == [],
    swept,
)
check("sweep stays roughly within its time budget", _elapsed < 6.0, _elapsed)


# ---------------------------------------------------------------------------
print(
    "\n== MAC/ARP corroboration: parsing realistic captured arp output "
    "(no LAN) =="
)
# ---------------------------------------------------------------------------

WINDOWS_ARP_A = """
Interface: 10.0.0.50 --- 0x9
  Internet Address      Physical Address      Type
  10.0.0.1            aa-bb-cc-dd-ee-01     dynamic
  10.0.0.50           e0-ab-cd-12-34-56     dynamic
  169.254.7.77          ff-ee-dd-cc-bb-aa     dynamic
  224.0.0.22             01-00-5e-00-00-16     static
"""

UNIX_ARP_N = """
Address                  HWtype  HWaddress           Flags Mask            Iface
10.0.0.1              ether   aa:bb:cc:dd:ee:01   C                     eth0
10.0.0.50             ether   e0:ab:cd:12:34:56   C                     eth0
"""  # noqa: E501

UNIX_ARP_A = """
? (10.0.0.1) at aa:bb:cc:dd:ee:01 [ether] on eth0
? (10.0.0.50) at e0:ab:cd:12:34:56 [ether] on eth0
"""

windows_arp_table = discovery.parse_arp_table(WINDOWS_ARP_A)
check("windows arp -a: real Drobo IP maps to its MAC",
      windows_arp_table.get("10.0.0.50") == "e0:ab:cd:12:34:56",
      windows_arp_table)
check("windows arp -a: dash-separated MAC normalized to colons",
      ":" in windows_arp_table.get("10.0.0.50", ""),
      windows_arp_table.get("10.0.0.50"))
check("windows arp -a: header/interface line contributes no bogus entry",
      len(windows_arp_table) == 4, windows_arp_table)

unix_arp_n_table = discovery.parse_arp_table(UNIX_ARP_N)
check("unix arp -n: real Drobo IP maps to its MAC",
      unix_arp_n_table.get("10.0.0.50") == "e0:ab:cd:12:34:56",
      unix_arp_n_table)

unix_arp_a_table = discovery.parse_arp_table(UNIX_ARP_A)
check("unix arp -a ('? (ip) at mac' form): real Drobo IP maps to its MAC",
      unix_arp_a_table.get("10.0.0.50") == "e0:ab:cd:12:34:56",
      unix_arp_a_table)

check("garbage arp text yields empty table, no crash",
      discovery.parse_arp_table("nonsense\n\n") == {})

# ---------------------------------------------------------------------------
print(
    "\n== MAC/ARP corroboration: absent/unreadable table "
    "degrades gracefully =="
)
# ---------------------------------------------------------------------------

_original_read_arp_table_text = discovery._read_arp_table_text
discovery._read_arp_table_text = lambda timeout=2.0: None
try:
    observed_mac = discovery.mac_for_ip("10.0.0.50")
    check("mac_for_ip returns None (not an exception) when arp is unreadable",
          observed_mac is None, observed_mac)
finally:
    discovery._read_arp_table_text = _original_read_arp_table_text


# _read_arp_table_text itself must swallow subprocess failure, not just
# callers of it.
_original_subprocess_run = subprocess.run
subprocess.run = lambda *args, **kwargs: (_ for _ in ()).throw(
    FileNotFoundError("no arp on PATH"))
try:
    arp_text = discovery._read_arp_table_text(timeout=0.5)
    check(
        "no 'arp' binary on PATH does not raise "
        "(Windows path degrades to None)",
        arp_text is None or isinstance(arp_text, str),
    )
finally:
    subprocess.run = _original_subprocess_run

# ---------------------------------------------------------------------------
print(
    "\n== verify_candidate: expected_mac REFUSES on mismatch, "
    "WARNS when unknown =="
)
# ---------------------------------------------------------------------------

_original_mac_for_ip = discovery.mac_for_ip

# "observed" MAC, deliberately wrong
discovery.mac_for_ip = lambda ip, timeout=2.0: "aa:bb:cc:dd:ee:ff"
try:
    with fake_drobo(GREETING_PAYLOAD) as (host, port):
        candidate = discovery.Candidate(host, port, "test")
        try:
            discovery.verify_candidate(
                candidate,
                expected_esa_id=SAMPLE_ESA_ID,
                expected_mac="11:22:33:44:55:66",
            )
            check(
                "MAC mismatch raises IdentityMismatchError "
                "even though esa_id matched",
                False,
            )
        except discovery.IdentityMismatchError as exc:
            check(
                "MAC mismatch raises IdentityMismatchError "
                "even though esa_id matched",
                True,
            )
            check(
                "MAC mismatch message names both expected and observed MAC",
                "11:22:33:44:55:66" in str(exc)
                and "aa:bb:cc:dd:ee:ff" in str(exc),
                str(exc),
            )
finally:
    discovery.mac_for_ip = _original_mac_for_ip

# ARP table had nothing for this host
discovery.mac_for_ip = lambda ip, timeout=2.0: None
try:
    with fake_drobo(GREETING_PAYLOAD) as (host, port):
        candidate = discovery.Candidate(host, port, "test")
        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")
            verified = discovery.verify_candidate(
                candidate,
                expected_esa_id=SAMPLE_ESA_ID,
                expected_mac="11:22:33:44:55:66",
            )
            check("expected_mac set but MAC unknown does NOT refuse",
                  isinstance(verified, discovery.VerificationResult))
            check("expected_mac set but MAC unknown still confirms esa_id",
                  verified.first_run is False)
            check(
                "expected_mac set but MAC unknown "
                "emits a warning, not silence",
                any("MAC" in str(w.message) for w in caught_warnings),
                [str(w.message) for w in caught_warnings],
            )
finally:
    discovery.mac_for_ip = _original_mac_for_ip

# ---------------------------------------------------------------------------
print(
    "\n== address sanity: link-local ranks last "
    "even when higher-priority source =="
)
# ---------------------------------------------------------------------------

_original_discover_mdns, _original_resolve_hostname, _original_sweep_subnet = (
    discovery.discover_mdns,
    discovery.resolve_hostname,
    discovery.sweep_subnet,
)
# mDNS (normally highest priority) hands back the link-local address;
# the routable one only shows up as the lower-priority last-known-good
# IP.
discovery.discover_mdns = lambda timeout=3.0: [
    discovery.Candidate("169.254.7.77", 5000, "mdns")]
discovery.resolve_hostname = lambda hostname, port=esatm.DEFAULT_PORT: None
try:
    ranked_candidates = _quick_candidates(
        hostname="", last_known_ip="10.0.0.50", mdns_timeout=0.1)
    check(
        "routable address is ranked before link-local, "
        "despite lower source priority",
        [c.host for c in ranked_candidates] == ["10.0.0.50", "169.254.7.77"],
        [c.host for c in ranked_candidates],
    )
    # Within one step too: mDNS naming a self-assigned address first
    # still has its routable one tried first.
    discovery.discover_mdns = lambda timeout=3.0: [
        discovery.Candidate("169.254.7.77", 5000, "mdns"),
        discovery.Candidate("10.0.0.51", 5000, "mdns")]
    ranked_within_step = _quick_candidates(mdns_timeout=0.1)
    check("-- and within one step, the routable address goes first",
          [c.host for c in ranked_within_step]
          == ["10.0.0.51", "169.254.7.77"],
          [c.host for c in ranked_within_step])
finally:
    (
        discovery.discover_mdns,
        discovery.resolve_hostname,
        discovery.sweep_subnet,
    ) = (
        _original_discover_mdns,
        _original_resolve_hostname,
        _original_sweep_subnet,
    )

# ---------------------------------------------------------------------------
print(
    "\n== allowed_subnets: rejects an out-of-range candidate "
    "before connecting =="
)
# ---------------------------------------------------------------------------

# The two addresses must be in genuinely different /24s, or this test
# passes without testing anything. Using the documentation range
# (RFC 5737) for the out-of-range one makes that impossible to break
# by a search-and-replace.
in_range_candidate = discovery.Candidate("10.0.0.50", 5000, "test")
out_of_range_candidate = discovery.Candidate("203.0.113.5", 5000, "test")
allowed, rejected = discovery.filter_allowed_subnets(
    [in_range_candidate, out_of_range_candidate], ["10.0.0.0/24"])
check("in-range candidate kept", allowed == [in_range_candidate], allowed)
check("out-of-range candidate rejected",
      rejected == [out_of_range_candidate], rejected)

no_restriction_allowed, no_restriction_rejected = (
    discovery.filter_allowed_subnets(
        [in_range_candidate, out_of_range_candidate], None
    )
)
check(
    "no allowed_subnets configured means nothing is rejected",
    no_restriction_allowed == [in_range_candidate, out_of_range_candidate]
    and no_restriction_rejected == [],
    (no_restriction_allowed, no_restriction_rejected),
)

# end-to-end via resolve(): the fake Drobo listens on 127.0.0.1, which
# is outside the allowed range, so resolve() must refuse it WITHOUT ever
# connecting -- if it had connected it would return VerificationResult,
# not raise.
_original_discover_mdns, _original_resolve_hostname, _original_sweep_subnet = (
    discovery.discover_mdns,
    discovery.resolve_hostname,
    discovery.sweep_subnet,
)
discovery.discover_mdns = lambda timeout=3.0: []
discovery.resolve_hostname = lambda hostname, port=esatm.DEFAULT_PORT: None
try:
    with fake_drobo(GREETING_PAYLOAD) as (host, port):
        try:
            discovery.resolve(
                expected_esa_id=SAMPLE_ESA_ID,
                last_known_ip=host,
                port=port,
                mdns_timeout=0.1,
                allowed_subnets=["10.0.0.0/24"],
            )
            check(
                "resolve() refuses an out-of-subnet candidate end-to-end",
                False,
            )
        except discovery.IdentityMismatchError as exc:
            check(
                "resolve() refuses an out-of-subnet candidate end-to-end", True
            )
            check(
                "subnet-refusal message names the allowed range "
                "and the offending host",
                "10.0.0.0/24" in str(exc) and host in str(exc),
                str(exc),
            )
finally:
    (
        discovery.discover_mdns,
        discovery.resolve_hostname,
        discovery.sweep_subnet,
    ) = (
        _original_discover_mdns,
        _original_resolve_hostname,
        _original_sweep_subnet,
    )


# ---------------------------------------------------------------------------
print("\n== the mDNS collector: a socket's timeout is not a failure ==")
# ---------------------------------------------------------------------------

# Passes before and after 2026-12-02. The browse now reads its sockets
# without blocking, but the collector still takes one with a timeout,
# as the checks above hand it: a collector that took that socket's
# TimeoutError for a failure would drop it after its first empty read
# and miss the reply that comes later.
_receiver_socket, _sender_socket = _udp_pair()
try:
    _late_sender = threading.Timer(0.2, lambda: _sender_socket.sendto(
        _one_record_packet("MyDrobo.local", discovery.RECORD_TYPE_A,
                           socket.inet_aton("10.0.0.52")),
        _receiver_socket.getsockname()))
    _late_sender.start()
    _late_collected = discovery._collect_mdns_replies(_receiver_socket, 0.6)
    _late_sender.join(2)
    check("a reply sent after the first empty read is still collected",
          "10.0.0.52" in _late_collected, _late_collected)
finally:
    _receiver_socket.close()
    _sender_socket.close()


# Until 2026-12-02 the browse sent ONE question from one socket and let
# the OS choose the adapter, so a VPN, Hyper-V, WSL or VirtualBox
# adapter could take it, and one lost packet meant nothing found. These
# checks drive the browse with fake sockets: nothing is sent anywhere.
@contextlib.contextmanager
def _replaced(module, **replacements):
    """Module attributes replaced for the with-block, then put back."""
    originals = {name: getattr(module, name) for name in replacements}
    for name, value in replacements.items():
        setattr(module, name, value)
    try:
        yield
    finally:
        for name, value in originals.items():
            setattr(module, name, value)


class _FakeMdnsSocket:
    """An mDNS socket: records each send and the interface it left by,
    and hands back queued (packet, sender) replies."""

    def __init__(self, failing_interface=""):
        self.interface = "0.0.0.0"
        self.failing_interface = failing_interface
        self.sends = []  # (monotonic time, interface, bytes, address)
        self.replies = []
        self.closed = False

    def setsockopt(self, level, option, value):
        if option == socket.IP_MULTICAST_IF:
            self.interface = socket.inet_ntoa(value)

    def sendto(self, data, address):
        if self.interface == self.failing_interface:
            raise OSError("simulated: that adapter went away")
        self.sends.append((time.monotonic(), self.interface, data, address))

    def recvfrom(self, buffer_size):
        if not self.replies:
            raise BlockingIOError
        return self.replies.pop(0)

    def close(self):
        self.closed = True


def _browse_with(asker, listener=None, adapters=("10.0.0.5", "10.9.0.5"),
                 window_seconds=0.3):
    """discovery._browse_mdns over fake sockets; (hosts found, seconds
    it took)."""
    browse_started_at = time.monotonic()
    found = discovery._browse_mdns(
        window_seconds, list(adapters), open_asker=lambda: asker,
        open_listener=lambda adapter_addresses: listener)
    return ([candidate.host for candidate in found],
            time.monotonic() - browse_started_at)


_QUESTION = discovery._build_mdns_query(discovery.NASD_SERVICE,
                                        discovery.RECORD_TYPE_PTR)


def _ptr_answer(service_name):
    """A response (QR set) carrying one PTR record for service_name."""
    return (struct.pack("!HHHHHH", 0, 0x8400, 0, 1, 0, 0)
            + _dns_resource_record(
                service_name, discovery.RECORD_TYPE_PTR,
                _encode_dns_name("MyDrobo." + service_name)))


print("\n== mDNS: asked on every adapter, three times ==")
_asker = _FakeMdnsSocket()
_found_hosts, _browse_seconds = _browse_with(_asker, window_seconds=0.6)
check("each of 3 asks goes out on the default interface and every "
      "adapter: 9 sends for 2 adapters",
      [interface for _, interface, _, _ in _asker.sends]
      == ["0.0.0.0", "10.0.0.5", "10.9.0.5"] * 3,
      [interface for _, interface, _, _ in _asker.sends])
check("-- every send is the same question, to 224.0.0.251:5353",
      all(data == _QUESTION and address == ("224.0.0.251", 5353)
          for _, _, data, address in _asker.sends), _asker.sends[:1])
_ask_offsets = [round(sent_at - _asker.sends[0][0], 2)
                for sent_at, interface, _, _ in _asker.sends
                if interface == "0.0.0.0"]
check("the asks are spread over the window, a third of it apart",
      len(_ask_offsets) == 3 and abs(_ask_offsets[1] - 0.2) < 0.1
      and abs(_ask_offsets[2] - 0.4) < 0.1, _ask_offsets)
check("-- and the browse ends with its window, not three windows later",
      0.55 < _browse_seconds < 0.9, round(_browse_seconds, 2))
check("-- and closes its socket", _asker.closed)

_asker = _FakeMdnsSocket(failing_interface="10.9.0.5")
_browse_with(_asker)
check("a send that fails on one adapter does not stop the others",
      [interface for _, interface, _, _ in _asker.sends]
      == ["0.0.0.0", "10.0.0.5"] * 3,
      [interface for _, interface, _, _ in _asker.sends])

print("\n== mDNS: answers sent to the group are heard ==")
_listener = _FakeMdnsSocket()
_listener.replies = [(_ptr_answer("_nasd._tcp.local"), ("10.0.0.50", 5353))]
_found_hosts, _ = _browse_with(_FakeMdnsSocket(), _listener)
check("a reply multicast to the group is caught by the listener",
      _found_hosts == ["10.0.0.50"], _found_hosts)
check("-- and the listener is closed after the window", _listener.closed)

_listener = _FakeMdnsSocket()
_listener.replies = [
    (_QUESTION, ("10.0.0.61", 5353)),
    (_ptr_answer("_printer._tcp.local"), ("10.0.0.60", 5353))]
_found_hosts, _ = _browse_with(_FakeMdnsSocket(), _listener)
check("the listener ignores a question (our own, looped back) and "
      "another service's answer", _found_hosts == [], _found_hosts)

_asker = _FakeMdnsSocket()
_asker.replies = [(_ptr_answer("_nasd._tcp.local"), ("10.0.0.50", 5353))]
_listener = _FakeMdnsSocket()
_listener.replies = [
    (_ptr_answer("_nasd._tcp.local"), ("10.0.0.50", 5353)),
    (_ptr_answer("_nasd._tcp.local"), ("10.0.0.51", 5353))]
_found_hosts, _ = _browse_with(_asker, _listener)
check("replies from both sockets merge, each host once, first sighting "
      "first", _found_hosts == ["10.0.0.50", "10.0.0.51"], _found_hosts)

# The shared collector on real sockets: two UDP sockets on 127.0.0.1
# and a sender, unicast only -- nothing leaves this PC.
_first_receiver, _sender_socket = _udp_pair()
_second_receiver, _spare_sender = _udp_pair()
try:
    _first_receiver.setblocking(False)
    _second_receiver.setblocking(False)
    _sender_socket.sendto(
        _one_record_packet("MyDrobo.local", discovery.RECORD_TYPE_A,
                           socket.inet_aton("10.0.0.70")),
        _first_receiver.getsockname())
    _sender_socket.sendto(_ptr_answer("_nasd._tcp.local"),
                          _second_receiver.getsockname())
    time.sleep(0.1)
    _real_found = {}
    _until = time.monotonic() + 1.0
    _first_kept = discovery._drain_socket(
        _first_receiver, discovery._candidates_from_packet, _real_found,
        _until)
    _second_kept = discovery._drain_socket(
        _second_receiver, discovery._candidates_from_nasd_answer,
        _real_found, _until)
    check("the collector reads two real sockets into one list",
          _first_kept and _second_kept
          and set(_real_found) == {"127.0.0.1", "10.0.0.70"}, _real_found)
finally:
    for _open_socket in (_first_receiver, _second_receiver, _sender_socket,
                         _spare_sender):
        _open_socket.close()


class _FakeListenerSocket:
    """A listener socket whose bind and group joins can be made to
    fail."""

    def __init__(self, bind_error=None, failing_joins=()):
        self.bind_error = bind_error
        self.failing_joins = failing_joins
        self.joined = []
        self.bound_to = None
        self.closed = False

    def setblocking(self, flag):
        pass

    def setsockopt(self, level, option, value):
        if option != socket.IP_ADD_MEMBERSHIP:
            return
        interface = socket.inet_ntoa(value[4:8])
        if interface in self.failing_joins:
            raise OSError("simulated: no multicast on that adapter")
        self.joined.append(interface)

    def bind(self, address):
        if self.bind_error:
            raise self.bind_error
        self.bound_to = address

    def close(self):
        self.closed = True


def _listener_from(fake_socket, adapters=("10.0.0.5", "10.9.0.5")):
    """_open_mdns_listener over a fake socket; whatever it returned, or
    the exception it raised."""
    try:
        return discovery._open_mdns_listener(
            list(adapters), make_socket=lambda *arguments: fake_socket)
    except Exception as exc:  # noqa: BLE001 - raising is the failure
        return exc


print("\n== mDNS: the listener is skipped quietly when it cannot be had ==")
_port_taken = _FakeListenerSocket(
    bind_error=OSError(errno.EADDRINUSE, "Address already in use"))
check("port 5353 taken: no listener, the socket closed, nothing raised",
      _listener_from(_port_taken) is None and _port_taken.closed)
_one_join_fails = _FakeListenerSocket(failing_joins=("10.9.0.5",))
check("one adapter refusing to join: still a listener, joined on the "
      "other", _listener_from(_one_join_fails) is _one_join_fails
      and _one_join_fails.joined == ["10.0.0.5"], _one_join_fails.joined)
check("-- bound to the group address off Windows, all addresses on it",
      _one_join_fails.bound_to
      == ("" if sys.platform.startswith("win") else "224.0.0.251", 5353),
      _one_join_fails.bound_to)
_every_join_fails = _FakeListenerSocket(
    failing_joins=("10.0.0.5", "10.9.0.5"))
check("every join refused: no listener, the socket closed",
      _listener_from(_every_join_fails) is None and _every_join_fails.closed)


def _socket_refused(*arguments):
    raise OSError("simulated: no sockets left")


check("-- and a socket that cannot be made at all: no listener",
      discovery._open_mdns_listener(["10.0.0.5"],
                                    make_socket=_socket_refused) is None)

# ---------------------------------------------------------------------------
print("\n== this PC's adapters, and which addresses may be probed ==")
# ---------------------------------------------------------------------------

_adapters = discovery._this_pc_adapters(
    interfaces=[netcheck.Interface("10.0.0.5", 24),
                netcheck.Interface("198.51.100.7", 24),
                netcheck.Interface("100.64.1.2", 10)],
    outward_address="10.0.0.5",
    host_addresses=["169.254.3.4", "127.0.0.1"])
check("adapters: the private one (outward, mask measured) and the "
      "self-assigned one are kept",
      [(a.address, a.prefix_length, a.prefix_measured, a.outward)
       for a in _adapters]
      == [("10.0.0.5", 24, True, True), ("169.254.3.4", 16, False, False)],
      _adapters)
check("-- a documentation, a CGNAT and a loopback address are dropped "
      "(ipaddress.is_private is not used)",
      not {"198.51.100.7", "100.64.1.2", "127.0.0.1"}
      & {a.address for a in _adapters}, _adapters)

_link_local_adapter = discovery.Adapter("169.254.3.4", 16, False)
for _address, _expected in (
        ("10.0.0.5", True), ("172.31.255.254", True),
        ("192.168.255.254", True), ("172.32.0.1", False),
        ("192.169.0.1", False), ("192.0.2.7", False),
        ("198.51.100.7", False), ("203.0.113.5", False),
        ("100.64.1.1", False), ("8.8.8.8", False), ("127.0.0.2", False),
        ("224.0.0.251", False), ("169.254.3.9", False)):
    check(f"may probe {_address}: {_expected}",
          discovery._may_probe(_address, []) is _expected)
check("a self-assigned address only inside a self-assigned adapter",
      discovery._may_probe("169.254.3.9", [_link_local_adapter]) is True)

print("\n== sweep_subnet never opens a socket outside a private range ==")
_socket_calls = []


def _record_and_refuse_socket(*arguments, **keywords):
    _socket_calls.append(arguments)
    raise OSError("simulated: no socket may be opened here")


_recording_socket_module = types.ModuleType("socket")
_recording_socket_module.__dict__.update(vars(socket))
_recording_socket_module.socket = _record_and_refuse_socket
_recording_socket_module.create_connection = _record_and_refuse_socket
with _replaced(discovery, socket=_recording_socket_module):
    _swept = discovery.sweep_subnet(cidr="198.51.100.0/28", port=59998,
                                    time_budget=1.0, workers=16)
check("sweep_subnet of TEST-NET-2 opens no socket at all",
      _swept == [] and _socket_calls == [], _socket_calls)

# ---------------------------------------------------------------------------
print("\n== the network search: where it looks, in what order ==")
# ---------------------------------------------------------------------------

_MAC = "02:00:00:00:00:01"
_probe_calls = []
_probe_calls_lock = threading.Lock()


def _probe_recorder(**probe_arguments):
    with _probe_calls_lock:
        _probe_calls.append((probe_arguments["address"],
                             probe_arguments["source"]))
    return discovery.ProbeOutcome(reached=True, accepted=False, seen=None)


def _searched(**search_arguments):
    """The real network search with every probe recorded, one probe at
    a time so the calls come in target order; (result, calls)."""
    _probe_calls.clear()
    with _replaced(discovery, search_networks=_real_search_networks,
                   _probe_one=_probe_recorder, PROBE_WORKERS=1):
        search_result = discovery.search_networks(**search_arguments)
    return search_result, list(_probe_calls)


_outward_adapter = discovery.Adapter("10.0.0.5", 24, True, outward=True)
_search_result, _calls = _searched(
    adapters=[_outward_adapter, discovery.Adapter("10.9.0.5", 24, True),
              discovery.Adapter("10.20.0.5", 20, True),
              discovery.Adapter("198.51.100.7", 24, True)],
    neighbours={"10.20.0.9": _MAC, "10.9.0.1": _MAC, "10.0.0.1": _MAC,
                "198.51.100.1": _MAC})
_addresses = [address for address, _ in _calls]
check("neighbours first, the outward network's first, then by address",
      _calls[:3] == [("10.0.0.1", "neighbour"), ("10.9.0.1", "neighbour"),
                     ("10.20.0.9", "neighbour")], _calls[:3])
check("-- then the outward /24, without this PC or what was tried",
      _addresses[3:255] == [f"10.0.0.{host}" for host in range(2, 255)
                            if host != 5], _addresses[3:8])
check("-- then other adapters with devices, the narrowest network first",
      _addresses[255] == "10.9.0.2" and _addresses[-1] == "10.20.0.254"
      and _addresses.index("10.9.0.254") < _addresses.index("10.20.0.1"),
      (_addresses[255], _addresses[-1]))
check("-- never a public address, never this PC's own",
      all(ipaddress.ip_address(address).is_private
          and not address.startswith("198.51.100.") for address in _addresses)
      and not {"10.0.0.5", "10.9.0.5", "10.20.0.5"} & set(_addresses),
      [address for address in _addresses if address.startswith("198.")])
check("-- each address once",
      len(_addresses) == len(set(_addresses)), len(_addresses))
check("-- and the steps are named, with the networks really searched",
      [(step.name, step.networks) for step in _search_result.steps]
      == [("neighbours", []), ("outward", ["10.0.0.0/24"]),
          ("other", ["10.9.0.0/24", "10.20.0.0/24"])],
      [(step.name, step.networks) for step in _search_result.steps])

_search_result, _calls = _searched(
    adapters=[_outward_adapter, discovery.Adapter("10.9.0.5", 24, True)],
    neighbours={"10.0.0.1": _MAC, "10.9.0.1": _MAC},
    allowed_subnets=["10.0.0.0/24"])
check("allowed_subnets holds before any connection",
      _calls and all(address.startswith("10.0.0.") for address, _ in _calls),
      [address for address, _ in _calls if not address.startswith("10.0.0.")])

_search_result, _calls = _searched(
    adapters=[_outward_adapter, discovery.Adapter("10.8.0.2", 24, True)],
    neighbours={"10.0.0.1": _MAC})
check("an adapter with nothing on it (a VPN tunnel, an idle virtual "
      "switch) is not searched",
      _calls and not any(address.startswith("10.8.0.")
                         for address, _ in _calls),
      [step.networks for step in _search_result.steps])

_search_result, _calls = _searched(
    adapters=[_outward_adapter],
    neighbours={"10.0.0.1": _MAC, "10.20.0.9": _MAC})
check("a neighbour outside every network this PC holds is not dialled",
      ("10.0.0.1", "neighbour") in _calls
      and not any(address == "10.20.0.9" for address, _ in _calls),
      _calls[:3])

_wide_adapter = discovery.Adapter("10.0.4.20", 22, True, outward=True)
_search_result, _calls = _searched(
    adapters=[_wide_adapter], neighbours={"10.0.4.1": _MAC},
    person_asked=True)
_rest_addresses = [address for address, _ in _calls][253:]
check("asked by a person, the rest of a measured /22 comes last, the "
      "nearest /24 first",
      _rest_addresses[:1] == ["10.0.5.0"]
      and [address.rsplit(".", 1)[0] for address
           in _rest_addresses[::256]] == ["10.0.5", "10.0.6", "10.0.7"]
      and "10.0.7.255" not in _rest_addresses,
      _rest_addresses[::256])
check("-- named as that network",
      [(step.name, step.networks) for step in _search_result.steps][-1]
      == ("rest", ["10.0.4.0/22"]), _search_result.steps[-1:])
_search_result, _calls = _searched(
    adapters=[_wide_adapter], neighbours={"10.0.4.1": _MAC})
check("-- never in a background search",
      all(step.name != "rest" for step in _search_result.steps)
      and len(_calls) == 253, len(_calls))
_search_result, _calls = _searched(
    adapters=[discovery.Adapter("10.0.4.20", 22, False, outward=True)],
    neighbours={"10.0.4.1": _MAC}, person_asked=True)
check("-- and never on a mask that was assumed rather than read",
      all(step.name != "rest" for step in _search_result.steps),
      _search_result.steps)

# Step (g) once checked every address of a wide network one by one: a
# /12 with allowed_subnets naming two /24s took 11 seconds to list,
# past the whole time budget, so even what it listed went untried.
_rest_started_at = time.monotonic()
_search_result, _calls = _searched(
    adapters=[discovery.Adapter("10.0.0.5", 12, True, outward=True)],
    neighbours={"10.0.0.1": _MAC},
    allowed_subnets=["10.0.0.0/24", "10.0.1.0/24"],
    person_asked=True, time_budget_seconds=2.0)
_rest_seconds = time.monotonic() - _rest_started_at
_rest_tried = [address for address, _ in _calls
               if address.startswith("10.0.1.")]
check("a wide measured network with narrow allowed_subnets: the rest "
      "step tries all they allow, well inside the time budget",
      len(_rest_tried) == 256 and _rest_seconds < 2.0
      and all(address.startswith(("10.0.0.", "10.0.1."))
              for address, _ in _calls),
      (len(_rest_tried), round(_rest_seconds, 2)))


def _rest_plan(deadline_seconds, cancelled=False):
    """A search plan for step (g) alone: no allowed_subnets, a full
    address budget."""
    cancel_event = threading.Event()
    if cancelled:
        cancel_event.set()
    return discovery._SearchPlan(
        port=5000, deadline_seconds=deadline_seconds, allowed_subnets=None,
        cancel_event=cancel_event, own_addresses=frozenset({"10.0.0.5"}),
        link_local_adapters=[], address_budget_left=1024)


_rest_listed, _ = discovery._rest_targets(
    [discovery.Adapter("10.0.0.5", 16, True, outward=True)],
    {"10.0.0.1": _MAC}, _rest_plan(time.monotonic() + 15, cancelled=True))
check("-- a cancelled search lists nothing more for it",
      _rest_listed == [], len(_rest_listed))
_rest_listed, _ = discovery._rest_targets(
    [discovery.Adapter("10.0.0.5", 16, True, outward=True)],
    {"10.0.0.1": _MAC}, _rest_plan(time.monotonic() - 1))
check("-- nor does one past its deadline",
      _rest_listed == [], len(_rest_listed))
_public_listing_started_at = time.monotonic()
# A documentation address with a /12 mask: a measured network that
# holds no private address at all.
_rest_listed, _ = discovery._rest_targets(
    [discovery.Adapter("198.51.100.7", 12, True, outward=True)],
    {"198.51.100.1": _MAC}, _rest_plan(time.monotonic() + 15))
_public_listing_seconds = time.monotonic() - _public_listing_started_at
check("-- and a public network is passed over a block at a time, not "
      "an address at a time",
      _rest_listed == [] and _public_listing_seconds < 1.0,
      (len(_rest_listed), round(_public_listing_seconds, 2)))

print("\n== the network search: its limits ==")
_in_flight = 0
_peak_in_flight = 0
_budget_calls = []


def _probe_counting_concurrency(**probe_arguments):
    global _in_flight, _peak_in_flight
    with _probe_calls_lock:
        _in_flight += 1
        _peak_in_flight = max(_peak_in_flight, _in_flight)
        _budget_calls.append(probe_arguments["address"])
    time.sleep(0.01)
    with _probe_calls_lock:
        _in_flight -= 1
    return discovery.ProbeOutcome(reached=True, accepted=False, seen=None)


with _replaced(discovery, search_networks=_real_search_networks,
               _probe_one=_probe_counting_concurrency):
    _search_result = discovery.search_networks(
        adapters=[discovery.Adapter("10.1.0.5", 16, True, outward=True)],
        neighbours={f"10.1.{third}.{fourth}": _MAC
                    for third in range(1, 3) for fourth in range(1, 151)},
        person_asked=True)
check("never more than 1024 addresses in one search",
      len(_budget_calls) == 1024 and len(set(_budget_calls)) == 1024,
      len(_budget_calls))
check("-- and what the budget cut is counted as untried",
      _search_result.steps[-1].untried_address_count > 0,
      _search_result.steps[-1:])
check("never more than 64 probes at once",
      1 < _peak_in_flight <= 64, _peak_in_flight)

_timed_calls = []


def _probe_taking_a_fifth_of_a_second(**probe_arguments):
    _timed_calls.append(time.monotonic())
    time.sleep(0.2)
    return discovery.ProbeOutcome(reached=True, accepted=False, seen=None)


_timed_search_started_at = time.monotonic()
with _replaced(discovery, search_networks=_real_search_networks,
               _probe_one=_probe_taking_a_fifth_of_a_second,
               PROBE_WORKERS=2):
    _search_result = discovery.search_networks(
        adapters=[_outward_adapter],
        neighbours={f"10.0.0.{host}": _MAC for host in range(10, 20)},
        time_budget_seconds=0.5)
check("no address is handed out after the time budget",
      _timed_calls and max(_timed_calls)
      < _timed_search_started_at + 0.5 + 0.05,
      [round(called_at - _timed_search_started_at, 2)
       for called_at in _timed_calls])
check("-- and what it left is counted as untried",
      sum(step.untried_address_count for step in _search_result.steps) > 0,
      _search_result.steps)

print("\n== the network search: its probe threads ==")
_probe_released = threading.Event()
_blocked_probe_threads = []


def _probe_blocking_until_released(**probe_arguments):
    _blocked_probe_threads.append(threading.current_thread())
    _probe_released.wait(5)
    return discovery.ProbeOutcome(reached=True, accepted=False, seen=None)


_cancel = threading.Event()
with _replaced(discovery, _probe_one=_probe_blocking_until_released,
               PROBE_WORKERS=2):
    _pool_caller = threading.Thread(
        target=discovery._probe_targets, daemon=True,
        kwargs={"addresses": [f"10.0.0.{host}" for host in range(1, 21)],
                "port": 5000, "source": "sweep",
                "deadline_seconds": time.monotonic() + 10,
                "cancel_event": _cancel})
    _pool_caller.start()
    time.sleep(0.3)
    check("the probe workers are daemon threads, so an exiting agent never "
          "waits for them",
          len(_blocked_probe_threads) == 2
          and all(worker.daemon for worker in _blocked_probe_threads),
          [worker.daemon for worker in _blocked_probe_threads])
    _cancel.set()
    _probe_released.set()
    _pool_caller.join(5)
check("-- and once cancelled they take no further address",
      len(_blocked_probe_threads) == 2 and not _pool_caller.is_alive(),
      len(_blocked_probe_threads))

print("\n== this PC's adapter list is read at most every 30 seconds ==")
_adapter_reads = []


class _SettableClock:
    """discovery.time with a monotonic() moved by hand."""

    def __init__(self, now_seconds):
        self.now_seconds = now_seconds

    def monotonic(self):
        return self.now_seconds

    def time(self):
        return self.now_seconds

    def sleep(self, seconds):
        pass


def _count_interface_reading(timeout=3.0):
    _adapter_reads.append(timeout)
    return [netcheck.Interface("10.0.0.5", 24)]


_settable_clock = _SettableClock(1000.0)
with _replaced(discovery, time=_settable_clock, _adapter_cache=None,
               _local_ipv4=lambda: "10.0.0.5",
               _host_name_addresses=lambda: []):
    with _replaced(netcheck, local_interfaces=_count_interface_reading):
        _first_list = discovery._current_adapters()
        _first_list.clear()
        _settable_clock.now_seconds = 1010.0
        _second_list = discovery._current_adapters()
        _reads_after_two = len(_adapter_reads)
        discovery._this_pc_adapters(
            interfaces=[netcheck.Interface("10.9.0.5", 24)])
        _cache_after_injected = discovery._adapter_cache
        _settable_clock.now_seconds = 1031.0
        discovery._current_adapters()
check("two lists ten seconds apart read this PC's adapters once",
      _reads_after_two == 1
      and [a.address for a in _second_list] == ["10.0.0.5"],
      (_reads_after_two, _second_list))
check("-- 31 seconds after the first, it reads them again",
      len(_adapter_reads) == 2, _adapter_reads)
check("-- and adapters handed in by a test neither read nor fill the "
      "cache", _cache_after_injected is not None
      and [a.address for a in _cache_after_injected[1]] == ["10.0.0.5"],
      _cache_after_injected)

# The listener shares UDP 5353 with this PC's own mDNS service (on
# Windows it may take unicast replies meant for that service), and the
# agent browses on every reading while the Drobo is missing. Five
# browses on a hand-moved clock, with fake sockets and a zero-length
# window: nothing is sent or bound.
print("\n== mDNS: the listener opens on the first browse, then at most "
      "once in ten minutes ==")
_listener_clock = _SettableClock(2000.0)
_listener_openings = []
_listener_browse_askers = []


def _asker_noting_its_browse():
    _listener_browse_askers.append(_FakeMdnsSocket())
    return _listener_browse_askers[-1]


def _listener_noting_when_opened(adapter_addresses):
    _listener_openings.append(_listener_clock.now_seconds)


with _replaced(discovery, time=_listener_clock,
               _group_listener_opened_at=None,
               _open_mdns_asker=_asker_noting_its_browse,
               _open_mdns_listener=_listener_noting_when_opened,
               _mdns_adapter_addresses=lambda: ["10.0.0.5"]):
    for _browse_at_seconds in (2000.0, 2010.0, 2599.0, 2600.0, 2610.0):
        _listener_clock.now_seconds = _browse_at_seconds
        discovery.discover_mdns(0.0)
check("the first browse opens the listener, and the next browse to "
      "open it is the first ten minutes later",
      _listener_openings == [2000.0, 2600.0], _listener_openings)
check("-- while every browse still asks, on the default interface and "
      "the adapter", len(_listener_browse_askers) == 5
      and all([interface for _, interface, _, _ in asker.sends]
              == ["0.0.0.0", "10.0.0.5"]
              for asker in _listener_browse_askers),
      [asker.sends for asker in _listener_browse_askers])

# ---------------------------------------------------------------------------
print("\n== the network search on loopback: a probe reads one greeting ==")
# ---------------------------------------------------------------------------

# Fake hosts on 127.0.0.2-127.0.0.4, on a free port (never 5000): one
# serves the fixture greeting, one accepts and says nothing, one is
# closed. Loopback only; if this OS will not bind 127.0.0.2 the section
# is skipped.
GREETING_FRAME = (esatm.SIGNATURE + b"\x01\x01\x00\x00"
                  + struct.pack(">I", len(GREETING_PAYLOAD))
                  + GREETING_PAYLOAD)
# The most a fake host reads one connection for. Every probe closes its
# end within its greeting read (0.3 s here), so this only bounds a
# probe that never would.
_HOST_READ_LIMIT_SECONDS = 5.0


class _LoopbackHost:
    """
    A listening socket at host:port that, for every connection, sends
    the greeting (greets True) or says nothing (greets False), then
    reads the connection until the probe closes its end, counting the
    connections and every byte that arrives. The network search
    connects to every private address this PC can see, and must write
    nothing to any of them; these counts are what prove it. Until a
    review on 2026-12-02 nothing counted them, and a write added before
    the read failed no check, because the probe still read the greeting.

    Its accept wakes every tenth of a second to see whether it was
    closed: closing a socket does not interrupt an accept() already
    waiting on it, which would go on answering.
    """

    def __init__(self, host, port, greets):
        self.greets = greets
        self.accepted_count = 0
        self.received_byte_count = 0
        self.counts_lock = threading.Lock()
        self.readers = []
        self.stopped = threading.Event()
        self.server_socket = socket.socket(socket.AF_INET,
                                           socket.SOCK_STREAM)
        self.server_socket.bind((host, port))
        self.server_socket.listen(8)
        self.server_socket.settimeout(0.1)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.stopped.is_set():
            try:
                connection, _ = self.server_socket.accept()
            except OSError:
                continue
            self._answer(connection)

    def _answer(self, connection):
        with self.counts_lock:
            self.accepted_count += 1
        if self.greets:
            with contextlib.suppress(OSError):
                connection.sendall(GREETING_FRAME)
        reader = threading.Thread(target=self._count_received,
                                  args=(connection,), daemon=True)
        self.readers.append(reader)
        reader.start()

    def _count_received(self, connection):
        """
        Read `connection` until the probe closes its end, then close it.

        The host that greets used to close straight after sending. Held
        open instead, it shows the probe nothing new: every probe reads
        one frame and closes without waiting for the host to.
        """
        connection.settimeout(_HOST_READ_LIMIT_SECONDS)
        keep_reading = True
        with connection:
            while keep_reading:
                keep_reading = self._count_next_chunk(connection)

    def _count_next_chunk(self, connection):
        """Count what arrives next; False once the probe has closed its
        end, or the read failed or timed out."""
        try:
            chunk = connection.recv(4096)
        except OSError:
            return False
        with self.counts_lock:
            self.received_byte_count += len(chunk)
        return bool(chunk)

    def final_counts(self):
        """(connections accepted, bytes received over all of them),
        read once every connection so far has ended, so that neither
        can still grow."""
        for reader in list(self.readers):
            reader.join(_HOST_READ_LIMIT_SECONDS + 1.0)
        with self.counts_lock:
            return self.accepted_count, self.received_byte_count

    def close(self):
        self.stopped.set()
        self.thread.join(2)
        self.server_socket.close()
        for reader in list(self.readers):
            reader.join(_HOST_READ_LIMIT_SECONDS + 1.0)


def _free_loopback_port():
    """A port free on 127.0.0.2, or None when 127.0.0.2 cannot be
    bound at all."""
    probe_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe_socket.bind(("127.0.0.2", 0))
        return probe_socket.getsockname()[1]
    except OSError:
        return None
    finally:
        probe_socket.close()


_loopback_port = _free_loopback_port()
_loopback_servers = []
try:
    if _loopback_port is not None:
        _loopback_servers = [
            _LoopbackHost("127.0.0.2", _loopback_port, greets=True),
            _LoopbackHost("127.0.0.3", _loopback_port, greets=False)]
except OSError:
    _loopback_port = None
if _loopback_port is None:
    print("  SKIP    this OS will not bind 127.0.0.2/127.0.0.3 -- the "
          "loopback probe checks need it")
else:
    try:
        _probe_started_at = time.monotonic()
        with _replaced(discovery, PROBE_READ_TIMEOUT_SECONDS=0.3):
            _outcomes = discovery._probe_targets(
                addresses=["127.0.0.2", "127.0.0.3", "127.0.0.4"],
                port=_loopback_port, source="sweep",
                deadline_seconds=time.monotonic() + 5, cancel_event=None)
        _probe_seconds = time.monotonic() - _probe_started_at
        check("a probe reads the greeting and knows the Drobo by its serial",
              [outcome.seen.identity["esa_id"] if outcome.seen else None
               for outcome in _outcomes]
              == [SAMPLE_ESA_ID, None, None], _outcomes)
        check("-- one that accepts and says nothing, and one that is "
              "closed, are tried and are not Drobos",
              [(outcome.reached, outcome.accepted) for outcome in _outcomes]
              == [(True, True), (True, True), (True, False)], _outcomes)
        check("-- all within the probe's limits", _probe_seconds < 3.0,
              round(_probe_seconds, 2))
        _probe_counts = [server.final_counts()
                         for server in _loopback_servers]
        check("-- and nothing is written to either: the host that greets "
              "and the one that says nothing each took one connection "
              "and received 0 bytes", _probe_counts == [(1, 0), (1, 0)],
              f"(connections, bytes received): {_probe_counts}")

        print("\n== the network search on loopback: it stops at the "
              "first step that finds the Drobo ==")
        _loopback_adapter = discovery.Adapter("127.0.0.1", 29, True,
                                              outward=True)
        _loopback_networks = discovery._PROBE_ALLOWED_NETWORKS + (
            ipaddress.ip_network("127.0.0.0/8"),)
        with _replaced(discovery, search_networks=_real_search_networks,
                       _PROBE_ALLOWED_NETWORKS=_loopback_networks,
                       PROBE_READ_TIMEOUT_SECONDS=0.3):
            _neighbour_found = discovery.search_networks(
                port=_loopback_port, adapters=[_loopback_adapter],
                neighbours={"127.0.0.2": _MAC})
            # The Drobo moves off the neighbour's address to one this PC
            # has never exchanged traffic with.
            _loopback_servers[0].close()
            _loopback_servers.append(
                _LoopbackHost("127.0.0.5", _loopback_port, greets=True))
            _swept_found = discovery.search_networks(
                port=_loopback_port, adapters=[_loopback_adapter],
                neighbours={"127.0.0.6": _MAC})
        check("a Drobo among the neighbours is found there, and nothing "
              "wider is searched",
              [step.name for step in _neighbour_found.steps]
              == ["neighbours"]
              and [(seen.candidate.host, seen.candidate.source)
                   for seen in _neighbour_found.drobos]
              == [("127.0.0.2", "neighbour")], _neighbour_found)
        check("-- one that is not a neighbour is found on the outward "
              "network", [step.name for step in _swept_found.steps]
              == ["neighbours", "outward"]
              and [(seen.candidate.host, seen.candidate.source)
                   for seen in _swept_found.drobos]
              == [("127.0.0.5", "sweep")], _swept_found)
        # 127.0.0.2 was read by the probes above and the neighbour
        # step; 127.0.0.3, silent, by the probes and the outward step;
        # 127.0.0.5 by the outward step.
        _search_counts = [server.final_counts()
                          for server in _loopback_servers]
        check("-- and neither search writes a byte: every connection to "
              "the hosts that greet and to the one that says nothing "
              "received 0 bytes",
              _search_counts == [(2, 0), (2, 0), (1, 0)],
              f"(connections, bytes received): {_search_counts}")
    finally:
        for _loopback_server in _loopback_servers:
            _loopback_server.close()

# ---------------------------------------------------------------------------
print("\n== resolve(): known addresses first, the network search last ==")
# ---------------------------------------------------------------------------

_mdns_asked = []
with _replaced(discovery,
               discover_mdns=lambda timeout=3.0: _mdns_asked.append(
                   timeout) or [],
               resolve_hostname=lambda hostname, port=5000: None):
    with fake_drobo(GREETING_PAYLOAD) as (host, port):
        _network_search_calls.clear()
        verified = discovery.resolve(
            expected_esa_id=SAMPLE_ESA_ID, last_known_ip=host, port=port,
            try_sweep=True, mdns_timeout=0.1)
    check("a known address that answers is found without waiting for "
          "mDNS", verified.candidate.source == "last-known"
          and _mdns_asked == [], (verified.candidate, _mdns_asked))
    check("-- and without the network search", _network_search_calls == [],
          _network_search_calls)

    _network_search_calls.clear()
    try:
        discovery.resolve(expected_esa_id="", port=59999, mdns_timeout=0.1)
    except discovery.IdentityMismatchError:
        pass
    except LookupError as exc:
        _plain_not_found = str(exc)
    check("without try_sweep there is no network search",
          _network_search_calls == [], _network_search_calls)
    check("-- and the message says nothing was known, without naming a "
          "hostname that is not set",
          _plain_not_found.startswith("no Drobo found. Tried: nothing")
          and "hostname, and last-known" not in _plain_not_found,
          _plain_not_found)

    with fake_drobo(GREETING_PAYLOAD) as (host, port):
        def _search_seeing_the_fake(**kwargs):
            _network_search_calls.append(kwargs)
            return discovery.NetworkSearchResult(
                drobos=[discovery.SeenDrobo(
                    discovery.Candidate(host, port, "sweep"),
                    {"esa_id": SAMPLE_ESA_ID})],
                steps=[], probed_addresses=frozenset(), person_asked=False)

        with _replaced(discovery, search_networks=_search_seeing_the_fake):
            _network_search_calls.clear()
            verified = discovery.resolve(
                expected_esa_id=SAMPLE_ESA_ID, port=port, try_sweep=True,
                mdns_timeout=0.1, allowed_subnets=["127.0.0.0/8"])
    check("with try_sweep, the network search runs once every quick step "
          "has failed, and its Drobo is verified",
          verified.candidate.source == "sweep"
          and verified.identity["esa_id"] == SAMPLE_ESA_ID
          and len(_network_search_calls) == 1, verified)
    check("-- and it is handed allowed_subnets, so they hold before it "
          "connects", _network_search_calls[-1].get("allowed_subnets")
          == ["127.0.0.0/8"], _network_search_calls[-1:])

    with fake_drobo(GREETING_PAYLOAD) as (host, port):
        def _search_seeing_a_stranger(**kwargs):
            return discovery.NetworkSearchResult(
                drobos=[discovery.SeenDrobo(
                    discovery.Candidate(host, port, "sweep"),
                    {"esa_id": SAMPLE_ESA_ID})],
                steps=[], probed_addresses=frozenset(), person_asked=False)

        with _replaced(discovery, search_networks=_search_seeing_a_stranger):
            try:
                discovery.resolve(expected_esa_id="drb-someone-elses-drobo",
                                  port=port, try_sweep=True,
                                  mdns_timeout=0.1)
                _stranger_refused = False
            except discovery.IdentityMismatchError:
                _stranger_refused = True
    check("-- and a Drobo it saw with another serial is refused, never "
          "trusted", _stranger_refused)


# ---------------------------------------------------------------------------
print("\n== live device (optional) ==")
# ---------------------------------------------------------------------------

try:
    probe_socket = socket.create_connection((LIVE_HOST, LIVE_PORT),
                                            timeout=1.5)
    probe_socket.close()
    live_available = True
except OSError:
    live_available = False

if not live_available:
    print(f"  SKIP    no Drobo answered at {LIVE_HOST}:{LIVE_PORT} -- "
          "fine on a machine with no Drobo on the LAN")
else:
    # First-run pairing against the real device: pass no expected id,
    # since hardcoding this unit's serial would both fail on anyone
    # else's Drobo and bake a real device serial into the repo (see
    # ROADMAP.md Phase 6).
    candidate = discovery.Candidate(LIVE_HOST, LIVE_PORT, "config")
    verified = discovery.verify_candidate(
        candidate, expected_esa_id="", timeout=5.0)
    live_esa_id = verified.identity["esa_id"]
    check("live device returns a plausible esa_id",
          isinstance(live_esa_id, str) and len(live_esa_id) > 4, live_esa_id)
    check("live device reports a model", bool(verified.identity["model"]),
          verified.identity["model"])

    # And the safety property that actually matters, proven against real
    # hardware rather than a fake server: a wrong expectation is
    # refused.
    try:
        discovery.verify_candidate(
            candidate, expected_esa_id="drb-definitely-not-this", timeout=5.0
        )
        check("live device refuses a wrong expected esa_id", False,
              "it accepted a serial that does not match")
    except discovery.IdentityMismatchError:
        check("live device refuses a wrong expected esa_id", True)


print("\n" + ("ALL PASS" if not failures
              else f"{len(failures)} FAILURES: {failures}"))
sys.exit(1 if failures else 0)

"""
Finding the Drobo without a static IP.

config.json can hardcode a "host", but DHCP leases change: unplug the
Drobo, plug it back in, or reboot the router, and the address it gets
next time is not guaranteed to be the same one. Rather than ask the
owner to fight their router into handing out a static lease, this module
finds the device -- the ways the real Drobo Dashboard would, and when
those find nothing, by looking on this PC's own networks -- and,
because "found a Drobo" is not the same thing as "found *my* Drobo",
proves the candidate's identity before the driver trusts it.

Discovery is a ladder (resolve), cheapest and most likely first, that
stops at the first step where the Drobo answers:
    a) addresses already known: typed ones, then any the network search
       found, then the last-known address (just Candidates)
    b) a configured hostname, e.g. "MyDrobo.local" (resolve_hostname)
    c) an mDNS browse for "_nasd._tcp" (discover_mdns), asked on every
       private adapter, three times, and on the first browse (then at
       most once every ten minutes) with a listener for answers sent to
       the multicast group
    d)-g) the network search (search_networks), only when the caller
       asks for it: the devices in this PC's ARP table, the /24 of the
       adapter that routes outward, the /24s of other private adapters
       with devices on them, and -- only when a person asks -- the rest
       of a wider network whose mask was measured. Private addresses
       (RFC 1918), plus self-assigned 169.254.x.x neighbours only when
       this PC holds a self-assigned address (never swept), never this
       PC's own, at most 1024 a search, and nothing but a connection and
       the greeting the Drobo pushes.

Until 2026-12-02 the order was mDNS, hostname, last-known address, then
an opt-in sweep of the /24, and every step was gathered before any was
tried, so a known address that answered still waited out the mDNS
window.

What is proven and what is not: every real Drobo found so far was found
at an address it was given. mDNS has not yet been seen to find a real
Drobo -- it was built from the 5N firmware's
/etc/avahi/services/nasd.service and tested against simulated replies --
and the network search is tested against loopback fakes, not yet on a
real network.

Identity verification (verify_candidate) is what turns "something
answered on port 5000" into "this is definitely (or definitely not) the
Drobo we mean".

HONESTY NOTE, because it matters more than the code: nasd has no
authentication and no encryption. Anything on the LAN can open port 5000
and read the greeting, and anything can *serve* a fake greeting with any
mESAID it likes -- mDNS is equally unauthenticated. So none of esa_id
pinning, MAC corroboration, or allowed_subnets below is a security
boundary. They are defense-in-depth CORRECTNESS controls: they catch
DHCP surprises, wrong-IP misconfiguration, and clumsy accidents, and
they raise the bar for a deliberate LAN attacker from "trivial" to "has
to also fake an address and/or a MAC". A hostile party already on the
LAN does not need to spoof any of this, because the Drobo itself has
zero authentication -- the realistic risk here is deception (fake health
readings reaching the dashboard), not data theft. Discovery itself only
ever reads: the greeting nasd pushes on connect. (This note used to say
the agent never writes to the device; that stopped being true on
2026-07-27, when the gated writes in commands.py began.) Comments below
repeat this where it is easy to forget.

The mDNS piece (_encode_dns_name, _decode_dns_name, _build_mdns_query,
parse_mdns_response, discover_mdns) is implemented from the
specifications, not borrowed from any library: DNS message format and
name compression are RFC 1035 section 4.1, multicast DNS is RFC 6762.
Stdlib socket/struct only -- no dnspython, no zeroconf.
"""

from __future__ import annotations

import functools
import ipaddress
import itertools
import queue
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from typing import NamedTuple
from xml.etree import ElementTree

from . import esatm, netcheck

MDNS_MULTICAST_ADDRESS = "224.0.0.251"
MDNS_PORT = 5353
NASD_SERVICE = "_nasd._tcp.local"

# DNS RR types we care about. Same numbering the real protocol uses --
# see tools/drobo_probe.py's mDNS client, which this borrows the
# wire-format approach from (no dependency pulled in; it's ~50 lines of
# stdlib code).
RECORD_TYPE_A = 1
RECORD_TYPE_PTR = 12
RECORD_TYPE_SRV = 33

# Comfortably more labels and pointer jumps than a real name uses. The
# cap is what stops a packet whose compression pointers form a loop
# from spinning forever.
_MAX_NAME_HOPS = 128

# The largest mDNS packet RFC 6762 section 17 allows (9000 bytes,
# headers included), so recvfrom never truncates a reply.
_MDNS_RECEIVE_BUFFER_BYTES = 9000

#: How many times one mDNS browse asks, spread evenly over its window:
#: at its start, a third of the way in and two thirds in. It asked once
#: until 2026-12-02, so one lost packet meant nothing was found.
MDNS_ASK_COUNT = 3

#: The most adapters one ask goes out on, besides the OS's own choice.
#: A PC with WSL, Hyper-V, VirtualBox and a VPN holds six or seven.
_MDNS_MAX_ADAPTERS = 8

#: How long the browse sleeps when no socket has anything waiting. Its
#: sockets do not block, so this is what paces the loop.
_MDNS_WAKE_SECONDS = 0.05

#: The listener for answers sent to the group opens on the first browse
#: and then on at most one browse in this many seconds, whoever asks:
#: see _group_listener_due for why not on every browse.
MDNS_LISTENER_INTERVAL_SECONDS = 600.0

#: The private ranges of RFC 1918, the only addresses the network
#: search connects to. Spelled out rather than taken from
#: ipaddress.is_private, which is also true of the documentation ranges
#: (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24), loopback and more --
#: none of them a network a Drobo sits on.
_PROBE_ALLOWED_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)

#: Self-assigned addresses (APIPA): probed only as neighbours of a
#: self-assigned adapter this PC holds, and never swept.
_LINK_LOCAL_NETWORK = ipaddress.ip_network("169.254.0.0/16")

#: One probe's connect. A wired 5N accepts in about a millisecond and
#: over Wi-Fi in well under 100 ms; one second is what lets 64 probes
#: cover a /24 in about four.
PROBE_CONNECT_TIMEOUT_SECONDS = 1.0

#: How long a probe waits for the greeting once connected: the time the
#: picker already allows one (api.DISCOVERY_LISTEN_SECONDS), so a
#: program that accepts on port 5000 and says nothing -- a router's
#: UPnP service, a Mac's AirPlay receiver -- is let go quickly.
PROBE_READ_TIMEOUT_SECONDS = 3.0

#: Probes at once, each on its own daemon thread.
PROBE_WORKERS = 64

#: The most addresses one network search connects to, all steps counted.
NETWORK_SEARCH_ADDRESS_BUDGET = 1024

#: One network search's time, the adapter listing and the ARP read
#: included. No connection starts after it; a greeting already being
#: read may take its PROBE_READ_TIMEOUT_SECONDS, so a search ends
#: within about 18 seconds.
NETWORK_SEARCH_TIME_BUDGET_SECONDS = 15.0

#: Each step's own limit, inside the search's.
NETWORK_SEARCH_STEP_LIMIT_SECONDS = {
    "neighbours": 4.0, "outward": 5.0, "other": 5.0, "rest": 6.0}

#: What a search reports when it had nowhere to look.
SKIPPED_NO_POPULATED_NETWORK = (
    "none of this PC's networks is a private network with other devices "
    "on it")

#: How long the OS's own listing of this PC's adapters may take.
_ADAPTER_LISTING_TIMEOUT_SECONDS = 2.0

#: How long one reading of this PC's adapters is reused. The mDNS step
#: runs on every poll while the Drobo is missing, and listing adapters
#: means running ipconfig, which the monitor's network hint already
#: limits to once every 30 seconds (Monitor.NETWORK_HINT_TTL_SECONDS)
#: for the same reason.
_ADAPTER_CACHE_SECONDS = 30.0


# ---------------------------------------------------------------------------
# Minimal mDNS client -- query encoding and response decoding.
# ---------------------------------------------------------------------------


def _encode_dns_name(name: str) -> bytes:
    """
    A dotted name as DNS labels (RFC 1035 section 3.1): each label
    length-prefixed, the whole name ended by a zero byte. Empty labels
    are skipped, so a trailing dot does not end the name early.
    """
    encoded = b""
    for label in name.split("."):
        if label:
            encoded += bytes([len(label)]) + label.encode("utf-8")
    return encoded + b"\x00"


def _decode_dns_name(packet: bytes, offset: int) -> tuple[str, int]:
    """
    Decode a (possibly compressed, RFC 1035 sec 4.1.4) DNS name.

    Returns the name and the offset just past it in the record being
    read. After a compression pointer that is the byte after the FIRST
    pointer, not wherever the jumps ended, because only the pointer
    itself sits in the record.
    """
    labels: list[str] = []
    followed_pointer = False
    resume_offset = offset
    label_hops = 0
    while offset < len(packet) and label_hops < _MAX_NAME_HOPS:
        label_hops += 1
        label_length = packet[offset]
        if label_length == 0:
            offset += 1
            break
        if label_length & 0xC0 == 0xC0:
            if offset + 1 >= len(packet):
                break
            pointer = struct.unpack(
                "!H", packet[offset:offset + 2]
            )[0] & 0x3FFF
            resume_offset = (resume_offset if followed_pointer
                             else offset + 2)
            followed_pointer = True
            offset = pointer
            continue
        offset += 1
        labels.append(
            packet[offset:offset + label_length].decode("utf-8", "replace")
        )
        offset += label_length
    return ".".join(labels), (resume_offset if followed_pointer else offset)


def _build_mdns_query(question_name: str,
                      question_type: int = RECORD_TYPE_PTR) -> bytes:
    """
    One mDNS question for `question_name`, asking for a unicast reply.

    A unicast reply comes straight back to the socket that asked, which
    is what lets discover_mdns read it without joining the multicast
    group; its listener, which does join, only adds answers sent to the
    group. These bytes have not changed since the first version.
    """
    header = struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0)
    # qclass 0x8001 = IN with the "unicast response please" bit set, so
    # a responder answers straight back to us instead of multicasting.
    return (header + _encode_dns_name(question_name)
            + struct.pack("!HH", question_type, 0x8001))


def parse_mdns_response(packet: bytes) -> list[dict]:
    """
    Pull PTR/SRV/A records out of one mDNS/DNS response packet.

    Public (not underscore-prefixed) on purpose: tests build synthetic
    packets and hand them straight to this function, so the parsing
    logic is exercised without opening a socket or touching a LAN.

    Each record is {"name": ..., "type": <int record type>, "value":
    ...}; SRV records additionally carry "port".
    """
    records: list[dict] = []
    if len(packet) < 12:
        return records
    (_message_id, _flags, question_count, answer_count, authority_count,
     additional_count) = struct.unpack("!HHHHHH", packet[:12])
    offset = 12
    for _ in range(question_count):
        _, offset = _decode_dns_name(packet, offset)
        offset += 4  # qtype + qclass
    for _ in range(answer_count + authority_count + additional_count):
        if offset >= len(packet):
            break
        name, offset = _decode_dns_name(packet, offset)
        if offset + 10 > len(packet):
            break
        record_type, _record_class, _time_to_live, record_data_length = (
            struct.unpack("!HHIH", packet[offset:offset + 10]))
        offset += 10
        record: dict = {"name": name, "type": record_type}
        record.update(_record_fields(packet, offset, record_type,
                                     record_data_length))
        records.append(record)
        offset += record_data_length
    return records


def _record_fields(packet: bytes, offset: int, record_type: int,
                   record_data_length: int) -> dict:
    """
    The "value" (and, for SRV, "port") of one record whose data starts
    at `offset`; {} for a type discovery has no use for.

    A record whose data is too short for its type also gives {}, so the
    record is still listed by name and type but carries no value read
    from bytes it does not have.
    """
    record_data = packet[offset:offset + record_data_length]
    if record_type == RECORD_TYPE_PTR:
        value, _ = _decode_dns_name(packet, offset)
        return {"value": value}
    if record_type == RECORD_TYPE_A and record_data_length == 4:
        return {"value": socket.inet_ntoa(record_data)}
    if record_type == RECORD_TYPE_SRV and record_data_length >= 6:
        _priority, _weight, port = struct.unpack("!HHH", record_data[:6])
        target, _ = _decode_dns_name(packet, offset + 6)
        return {"value": target, "port": port}
    return {}


@dataclass
class Candidate:
    """One address worth trying, and how we found it."""

    host: str
    port: int = esatm.DEFAULT_PORT
    # How it was found. The quick steps give "manual" (an address a
    # person typed), "last-known", "hostname" or "mdns"; the network
    # search gives "neighbour" (in this PC's ARP table) or "sweep" (an
    # address of one of this PC's networks), and an address it found
    # keeps that source when the next search tries it first. The
    # agent's /api/discover adds "in-use", for the address it is
    # already monitoring, and sends the value to front-ends as
    # "found_by".
    source: str = ""


#: How a packet becomes candidates: (packet, sender address) -> list.
PacketReader = Callable[[bytes, tuple], list[Candidate]]


def discover_mdns(timeout: float = 3.0) -> list[Candidate]:
    """
    c) Browse for _nasd._tcp on every network this PC holds.

    Whoever answers a _nasd._tcp query is, by definition, advertising
    nasd -- so the reply's source address is always a valid candidate,
    even if the packet's own SRV/A records name a different interface.
    Any A record in the same reply is also collected, since real Drobo
    firmware (Avahi) includes one for the SRV target.

    Until 2026-12-02 this sent one question from one socket and let the
    OS choose the adapter, so on a PC with a VPN, Hyper-V, WSL or
    VirtualBox adapter the question could leave by the wrong one, and
    one lost packet meant nothing was found. It now asks three times in
    the same window, each time on the OS's own choice and on every
    private or self-assigned adapter. On the first browse, and then on
    at most one in MDNS_LISTENER_INTERVAL_SECONDS, it also listens for
    answers sent to the multicast group (_group_listener_due). The
    question is the same, byte for byte. Not yet seen to find a real
    Drobo: built from the 5N firmware's nasd.service and tested against
    fake sockets.

    Raises OSError when the asking socket cannot be opened at all, as it
    always has; the listener is an extra, skipped quietly when it cannot
    be had.
    """
    open_listener = None if _group_listener_due() else _no_mdns_listener
    return _browse_mdns(timeout, _mdns_adapter_addresses(),
                        open_listener=open_listener)


_group_listener_opened_at: float | None = None
_group_listener_lock = threading.Lock()


def _group_listener_due() -> bool:
    """
    True when this browse may also open the listener: the first browse,
    or the first after MDNS_LISTENER_INTERVAL_SECONDS. The time is noted
    at once, so a browse on another thread waits its turn too.

    The listener is the one part of the browse that shares a port with
    another program. On Windows it binds all addresses on UDP 5353
    beside the DNS Client or Bonjour, and Windows does not say which of
    two sockets sharing a port gets a unicast datagram, so while it is
    open it may take a reply meant for them (not verified either way).
    The agent browses on every reading while the Drobo is missing (every
    ten seconds by default), so until a review on 2026-12-02 a listener
    on every browse held the port three seconds in every ten. What it
    adds is small: a responder must answer the asking socket directly
    (RFC 6762 section 6.7), as Avahi, the 5N's, is written to, and the
    listener hears only answers sent to the group -- from a responder
    that does not, or to another program's question. Off Windows the
    listener binds the group address and takes no unicast, but the same
    rule applies there, so the browse behaves alike on every system.
    """
    global _group_listener_opened_at
    now_seconds = time.monotonic()
    with _group_listener_lock:
        if (_group_listener_opened_at is not None
                and now_seconds - _group_listener_opened_at
                < MDNS_LISTENER_INTERVAL_SECONDS):
            return False
        _group_listener_opened_at = now_seconds
        return True


def _no_mdns_listener(adapter_addresses: list[str]) -> None:
    """open_listener for a browse that asks without listening to the
    group."""
    return None


def _browse_mdns(
    timeout: float,
    adapter_addresses: list[str],
    open_asker: Callable[[], socket.socket] | None = None,
    open_listener: Callable[[list[str]], socket.socket | None] | None = None,
) -> list[Candidate]:
    """
    One mDNS window of `timeout` seconds: the question asked
    MDNS_ASK_COUNT times on the default interface and on each of
    `adapter_addresses`, replies read from the asking socket, and
    answers sent to the group read from a listener when one could be
    opened. Each host is kept once, at its first sighting.

    open_asker and open_listener are for tests, which hand in fake
    sockets. Nothing here calls select(), so a fake needs only
    recvfrom, sendto, setsockopt and close.
    """
    asker = (open_asker or _open_mdns_asker)()
    listener = None
    try:
        listener = (open_listener or _open_mdns_listener)(adapter_addresses)
        return _read_mdns_window(asker, listener, adapter_addresses, timeout)
    finally:
        asker.close()
        if listener is not None:
            listener.close()


def _read_mdns_window(asker, listener, adapter_addresses: list[str],
                      timeout: float) -> list[Candidate]:
    """
    The browse's loop: send each ask when it is due, read whatever is
    waiting on each socket, sleep a moment, until the window ends.

    The asks are at the window's start and then every timeout /
    MDNS_ASK_COUNT, so with the usual 3 seconds they are a second apart
    and each reply still lands inside the 3 seconds in which the
    Windows firewall admits a unicast answer to a multicast question.
    When the first ask could not be sent at all and there is no
    listener, nothing can arrive, so it returns at once, as the browse
    always has.
    """
    started_at = time.monotonic()
    window_end = started_at + timeout
    ask_count = max(1, MDNS_ASK_COUNT)
    ask_times = [started_at + timeout * ask_number / ask_count
                 for ask_number in range(1, ask_count)]
    sent_count = _send_question_everywhere(asker, adapter_addresses)
    if sent_count == 0 and listener is None:
        return []
    readers: list[tuple[socket.socket, PacketReader]] = [
        (asker, _candidates_from_packet)]
    if listener is not None:
        readers.append((listener, _candidates_from_nasd_answer))
    candidates_by_host: dict[str, Candidate] = {}
    while readers and time.monotonic() < window_end:
        ask_times = _send_due_question(asker, adapter_addresses, ask_times)
        readers = [(sock, read_packet) for sock, read_packet in readers
                   if _drain_socket(sock, read_packet, candidates_by_host,
                                    window_end)]
        time.sleep(_seconds_until_next_look(ask_times, window_end))
    return list(candidates_by_host.values())


def _send_due_question(asker, adapter_addresses: list[str],
                       ask_times: list[float]) -> list[float]:
    """Ask again if the next ask is due; the asks still to come."""
    if not ask_times or time.monotonic() < ask_times[0]:
        return ask_times
    _send_question_everywhere(asker, adapter_addresses)
    return ask_times[1:]


def _seconds_until_next_look(ask_times: list[float],
                             window_end: float) -> float:
    """
    How long the browse may sleep: _MDNS_WAKE_SECONDS, or less when the
    next ask or the window's end comes sooner.
    """
    next_event = min([window_end] + ask_times[:1])
    return max(0.0, min(_MDNS_WAKE_SECONDS, next_event - time.monotonic()))


def _open_mdns_asker() -> socket.socket:
    """
    The socket the question goes out on and the replies come back to.

    Bound to a free port on all addresses before the first send, because
    on Windows a recvfrom on a UDP socket that is not yet bound fails,
    and the browse reads between asks. The port is not 5353, which
    makes the question a "legacy unicast" one (RFC 6762 section 6.7): a
    responder must answer it by unicast straight back to this port,
    which Avahi, the 5N's responder, does. Non-blocking, so the browse
    can read two sockets in turn without select().
    """
    asker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        asker.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        asker.bind(("", 0))
        asker.setblocking(False)
    except OSError:
        asker.close()
        raise
    return asker


def _send_question_everywhere(asker, adapter_addresses: list[str]) -> int:
    """
    Send the question once on the OS's default interface and once on
    each adapter (IP_MULTICAST_IF), and return how many sends went out.

    0.0.0.0 goes first and restores the default interface, so the first
    packet of each ask is exactly the one the browse sent before
    2026-12-02 and the search can only gain reach, never lose it. A send
    that fails -- an adapter that went away a moment ago -- stops
    nothing; the others still go.
    """
    question = _build_mdns_query(NASD_SERVICE, RECORD_TYPE_PTR)
    sent_count = 0
    for interface_address in ("0.0.0.0", *adapter_addresses):
        try:
            asker.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                             socket.inet_aton(interface_address))
            asker.sendto(question, (MDNS_MULTICAST_ADDRESS, MDNS_PORT))
        except OSError:
            continue
        sent_count += 1
    return sent_count


def _open_mdns_listener(
    adapter_addresses: list[str],
    make_socket: Callable[..., socket.socket] | None = None,
) -> socket.socket | None:
    """
    A socket that hears answers sent to the mDNS group on each adapter,
    or None when one cannot be had: it is an extra, and the browse
    works without it.

    Off Windows it binds the group address, so it is handed multicast
    only and never a unicast datagram meant for the PC's own mDNS
    daemon. A failed bind is not retried on all addresses there: on
    Linux the last socket bound with SO_REUSEADDR takes the unicast
    datagrams, and Avahi's own replies would go missing for as long as
    this socket lived. Windows refuses a group address in bind, so
    there it binds all addresses; with SO_REUSEADDR it usually shares
    port 5353 with the DNS Client or Bonjour, and when it cannot,
    nothing is lost. It only ever reads, so it never invites a reply.
    It is not opened on every browse: see _group_listener_due.
    make_socket is for tests.
    """
    try:
        listener = (make_socket or socket.socket)(socket.AF_INET,
                                                  socket.SOCK_DGRAM)
    except OSError:
        return None
    if _prepare_mdns_listener(listener, adapter_addresses):
        return listener
    listener.close()
    return None


def _prepare_mdns_listener(listener, adapter_addresses: list[str]) -> bool:
    """
    Bind the listener to port 5353 and join the group on each adapter;
    True when it is bound and at least one join worked.
    """
    try:
        listener.setblocking(False)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        _share_port_where_possible(listener)
        listener.bind(_mdns_listener_address())
    except OSError:
        return False
    return _join_mdns_group(listener, adapter_addresses) > 0


def _share_port_where_possible(listener) -> None:
    """
    SO_REUSEPORT where the OS has it (not Windows), so the listener can
    share port 5353 with a responder that set it too. Its failure is
    ignored: SO_REUSEADDR alone is often enough, and when the bind
    fails the listener is simply skipped.
    """
    if not hasattr(socket, "SO_REUSEPORT"):
        return
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except OSError:
        pass


def _mdns_listener_address() -> tuple[str, int]:
    """The address the listener binds: see _open_mdns_listener."""
    if sys.platform.startswith("win"):
        return ("", MDNS_PORT)
    return (MDNS_MULTICAST_ADDRESS, MDNS_PORT)


def _join_mdns_group(listener, adapter_addresses: list[str]) -> int:
    """
    Join 224.0.0.251 on each adapter (on the OS's choice when there are
    none) and return how many joins worked. One adapter refusing --
    one that has no multicast, or went away -- leaves the others joined.
    """
    joined_count = 0
    for interface_address in adapter_addresses or ["0.0.0.0"]:
        try:
            membership = (socket.inet_aton(MDNS_MULTICAST_ADDRESS)
                          + socket.inet_aton(interface_address))
            listener.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                membership)
        except OSError:
            continue
        joined_count += 1
    return joined_count


def _drain_socket(sock, read_packet: PacketReader,
                  candidates_by_host: dict[str, Candidate],
                  until_seconds: float) -> bool:
    """
    Read every datagram waiting on `sock` and add the candidates each
    gives (the first sighting of a host kept), until nothing is waiting
    or `until_seconds` passes. False when the socket has failed and
    should not be read again.

    "Nothing waiting" is BlockingIOError on a non-blocking socket and
    TimeoutError (socket.timeout) on one with a timeout: the collector's
    own tests hand it one with settimeout(0.05), and taking that
    timeout for a failure would drop the socket after its first empty
    read. ConnectionResetError is how Windows reports an ICMP error for
    an earlier send; it says nothing about this read, so reading goes
    on. Any other OSError drops this socket only -- until 2026-12-02 one
    error ended the whole browse.
    """
    while time.monotonic() < until_seconds:
        try:
            packet, sender_address = sock.recvfrom(
                _MDNS_RECEIVE_BUFFER_BYTES)
        except (BlockingIOError, TimeoutError):
            return True
        except ConnectionResetError:
            continue
        except OSError:
            return False
        for candidate in read_packet(packet, sender_address):
            candidates_by_host.setdefault(candidate.host, candidate)
    return True


def _collect_mdns_replies(sock: socket.socket,
                          timeout: float) -> dict[str, Candidate]:
    """
    Listen on one socket for `timeout` seconds and collect a Candidate
    per address, the first sighting of each kept: the one-socket form
    of the browse's own collector.

    Every reply that arrives in the window is read, not just the first:
    more than one Drobo can be on the LAN, and one Drobo can answer
    from more than one interface.

    The window is measured on the monotonic clock. On the wall clock,
    as it was until 2026-11-02, a clock step during the browse (an NTP
    or daylight-saving sync, a manual change) could stretch the window
    without bound or cut it to nothing.
    """
    candidates_by_host: dict[str, Candidate] = {}
    listen_deadline = time.monotonic() + timeout
    while time.monotonic() < listen_deadline:
        if not _drain_socket(sock, _candidates_from_packet,
                             candidates_by_host, listen_deadline):
            break
        time.sleep(_seconds_until_next_look([], listen_deadline))
    return candidates_by_host


def _candidates_from_packet(packet: bytes,
                            sender_address: tuple) -> list[Candidate]:
    """
    The candidates one mDNS reply gives: its sender first, then every
    A-record address in it, all on the SRV record's port (or the nasd
    default when the reply has no SRV). [] for a packet with no
    records.

    An A record of the wrong length or an SRV record too short for its
    port is listed by parse_mdns_response with no "value" or "port", and
    is skipped here. Until 2026-11-02 it was indexed anyway, and the
    KeyError aborted the whole browse, so the hostname and last-known
    candidates were never tried. The sender still counts: whoever
    answers a _nasd._tcp query is advertising nasd.
    """
    records = parse_mdns_response(packet)
    if not records:
        return []
    port = esatm.DEFAULT_PORT
    for record in records:
        if record["type"] != RECORD_TYPE_SRV or "port" not in record:
            continue
        port = record["port"]
    candidates = [Candidate(sender_address[0], port, "mdns")]
    for record in records:
        if record["type"] != RECORD_TYPE_A or "value" not in record:
            continue
        candidates.append(Candidate(record["value"], port, "mdns"))
    return candidates


def _candidates_from_nasd_answer(packet: bytes,
                                 sender_address: tuple) -> list[Candidate]:
    """
    The listener's reader: a packet's candidates when it answers the
    _nasd._tcp question, [] for anything else heard on the group.
    """
    if not _answers_nasd(packet):
        return []
    return _candidates_from_packet(packet, sender_address)


def _answers_nasd(packet: bytes) -> bool:
    """
    True when `packet` is a response (its QR bit set) carrying a PTR
    record for _nasd._tcp.local or an SRV record for an instance of it.

    The listener hears every answer sent to the group on the link, and
    this PC's own questions looped back. Without this test every
    printer's and media player's announcement would make its sender a
    candidate. The asking socket needs none: only replies to its own
    question come back to its port.
    """
    if len(packet) < 12 or not packet[2] & 0x80:
        return False
    return any(_names_nasd(record) for record in parse_mdns_response(packet))


def _names_nasd(record: dict) -> bool:
    """True for the PTR record of _nasd._tcp.local, or the SRV record of
    one of its instances, in any letter case."""
    record_name = record.get("name", "").lower().rstrip(".")
    if record["type"] == RECORD_TYPE_PTR:
        return record_name == NASD_SERVICE
    if record["type"] == RECORD_TYPE_SRV:
        return record_name.endswith("." + NASD_SERVICE)
    return False


def _is_link_local(host: str) -> bool:
    """
    True for APIPA/link-local addresses (169.254.0.0/16, fe80::/10).

    A link-local address is what a NIC gives itself when DHCP fails --
    it still answers on the LAN segment, but it is not a routable
    identity worth preferring, and a device advertising both a routable
    and a link-local address should always be reached via the routable
    one. A unit that falls back to a self-assigned address can
    advertise both; that has not been observed on this project's 5N
    (this docstring said it had until 2026-12-02, and no record backs
    it). Non-IP strings (shouldn't happen in practice -- see
    resolve_hostname, which already resolves to an IP) are treated as
    "not link-local" rather than raising.
    """
    try:
        return ipaddress.ip_address(host).is_link_local
    except ValueError:
        return False


def resolve_hostname(
    hostname: str, port: int = esatm.DEFAULT_PORT
) -> Candidate | None:
    """
    b) Resolve a known name, e.g. 'MyDrobo.local', via the OS resolver.

    The OS resolver rather than a lookup of our own, because it already
    knows every source the machine uses for names -- the hosts file, the
    router's DNS, and .local names where the OS speaks mDNS.
    """
    if not hostname:
        return None
    try:
        address = socket.gethostbyname(hostname)
    except OSError:
        return None
    return Candidate(address, port, "hostname")


def _local_ipv4() -> str:
    """
    This machine's IPv4 address on the interface that routes outward,
    or 127.0.0.1 when it has none.

    Connecting a UDP socket sends no packet; it only makes the OS pick
    the interface and source address it would use to reach 8.8.8.8,
    which is the adapter the network search looks around first.
    """
    probe_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe_socket.connect(("8.8.8.8", 53))
        return probe_socket.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe_socket.close()


# ---------------------------------------------------------------------------
# This PC's own adapters -- where the mDNS question goes out, and which
# networks the network search may look in. Read locally (the OS's own
# listing, the routing table, the host name); nothing here sends a
# packet.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Adapter:
    """
    One IPv4 address this PC holds, and how much of the network around
    it is known.

    prefix_measured says whether the mask was read from the OS (True)
    or assumed (False: /24, or /16 for a self-assigned address), because
    only a measured mask may widen a search beyond the address's own
    /24 (step g). outward marks the address the routing table sends
    outward traffic from.
    """

    address: str
    prefix_length: int
    prefix_measured: bool
    outward: bool = False

    @property
    def network(self) -> ipaddress.IPv4Network:
        """The network the address sits in, by its prefix length."""
        return ipaddress.ip_network(f"{self.address}/{self.prefix_length}",
                                    strict=False)

    @property
    def is_link_local(self) -> bool:
        """True for a self-assigned (169.254.x.x) address."""
        return ipaddress.ip_address(self.address) in _LINK_LOCAL_NETWORK

    @property
    def swept_network(self) -> ipaddress.IPv4Network:
        """
        The network steps (e) and (f) look in: the adapter's own network
        when its mask was measured narrower than /24, otherwise the /24
        holding the address -- never wider, so an office /16 costs 254
        connections here, and the rest of it only when a person asks.
        """
        if self.prefix_measured and self.prefix_length > 24:
            return self.network
        return ipaddress.ip_network(f"{self.address}/24", strict=False)


def _this_pc_adapters(
    interfaces: list[netcheck.Interface] | None = None,
    outward_address: str | None = None,
    host_addresses: list[str] | None = None,
) -> list[Adapter]:
    """
    Every private or self-assigned IPv4 address this PC holds: the one
    that routes outward first, then those whose mask was measured, then
    by address.

    Three sources, because each misses something. netcheck's reading
    of the OS's own tool (ipconfig, ip, ifconfig) has the masks. The
    routing probe names the outward address even when that listing
    cannot be read. On Windows the host name's own addresses are the
    only source of a self-assigned (APIPA) one, which netcheck drops by
    design; the lookup is skipped elsewhere, where it can go out to a
    DNS server. Loopback, CGNAT (100.64.0.0/10, Tailscale's among
    others), public and documentation addresses are dropped: nothing
    of this module's ever sends to them.

    The parameters are for tests: when any is given, nothing is read
    from the OS (the netcheck.diagnose(interfaces=...) precedent).
    """
    if (interfaces is None and outward_address is None
            and host_addresses is None):
        interfaces = netcheck.local_interfaces(
            timeout=_ADAPTER_LISTING_TIMEOUT_SECONDS)
        outward_address = _local_ipv4()
        host_addresses = _host_name_addresses()
    adapters_by_address: dict[str, Adapter] = {}
    for interface in interfaces or []:
        adapters_by_address.setdefault(interface.address, Adapter(
            interface.address, interface.prefix_length,
            prefix_measured=not interface.assumed))
    unmeasured_addresses = [outward_address or ""]
    unmeasured_addresses.extend(host_addresses or [])
    for unmeasured_address in unmeasured_addresses:
        _add_assumed_adapter(adapters_by_address, unmeasured_address)
    adapters = [replace(adapter, outward=adapter.address == outward_address)
                for adapter in adapters_by_address.values()
                if _is_private_or_link_local(adapter.address)]
    adapters.sort(key=_adapter_order)
    return adapters


def _add_assumed_adapter(adapters_by_address: dict[str, Adapter],
                         address: str) -> None:
    """
    Add an address the OS listing missed, with the mask a home network
    almost always has: /24, or /16 for a self-assigned address, which
    is the whole of 169.254.0.0/16. Marked unmeasured, so it never
    widens a search.
    """
    parsed_address = _parsed_ipv4(address)
    if parsed_address is None or address in adapters_by_address:
        return
    prefix_length = 16 if parsed_address in _LINK_LOCAL_NETWORK else 24
    adapters_by_address[address] = Adapter(address, prefix_length,
                                           prefix_measured=False)


def _adapter_order(adapter: Adapter) -> tuple:
    """Outward first, then measured masks, then by address."""
    return (not adapter.outward, not adapter.prefix_measured,
            ipaddress.ip_address(adapter.address))


def _host_name_addresses() -> list[str]:
    """
    Windows only: the IPv4 addresses the PC's own name resolves to,
    which Windows answers from its adapters without asking a server.
    The one source of a self-assigned adapter address -- a PC cabled
    straight to a Drobo, with no DHCP server between them. Skipped
    elsewhere, where the same lookup can go out to a DNS server.
    """
    if not sys.platform.startswith("win"):
        return []
    try:
        address_records = socket.getaddrinfo(socket.gethostname(), None,
                                             socket.AF_INET)
    except (OSError, ValueError):
        return []
    return [address_record[4][0] for address_record in address_records]


# (time.monotonic() it was read at, the adapters), or None. Shared by
# every thread that searches, hence the lock.
_adapter_cache: tuple[float, list[Adapter]] | None = None
_adapter_cache_lock = threading.Lock()


def _current_adapters() -> list[Adapter]:
    """
    This PC's adapters, reused for _ADAPTER_CACHE_SECONDS.

    The mDNS step runs on every poll while the Drobo is missing, and
    without the reuse it would run ipconfig every ten seconds to learn
    something that changes when the PC joins another network. A copy is
    returned, so no caller can change what the next one is given.
    """
    global _adapter_cache
    with _adapter_cache_lock:
        cached = _adapter_cache
    now_seconds = time.monotonic()
    if (cached is not None
            and now_seconds - cached[0] < _ADAPTER_CACHE_SECONDS):
        return list(cached[1])
    adapters = _this_pc_adapters()
    with _adapter_cache_lock:
        _adapter_cache = (now_seconds, adapters)
    return list(adapters)


def _mdns_adapter_addresses() -> list[str]:
    """
    The addresses the mDNS question is also sent from: every private or
    self-assigned adapter, outward first, at most _MDNS_MAX_ADAPTERS.
    An adapter with no devices on it is asked on too -- mDNS stays on
    its own link, so asking there costs nothing and reaches nobody
    else, and asking everywhere is the point.
    """
    return [adapter.address
            for adapter in _current_adapters()][:_MDNS_MAX_ADAPTERS]


# ---------------------------------------------------------------------------
# MAC address corroboration -- a second, INDEPENDENT identity signal
# read from the local ARP table after we've connected (the OS only
# populates an ARP entry once there has been traffic to that IP, which a
# completed nasd connection guarantees).
#
# Be honest about what this buys: a MAC address is exactly as spoofable
# as everything else on this unauthenticated LAN protocol. Plenty of
# adapters and OSes let software set an arbitrary MAC, and ARP itself
# has no authentication (that's what makes ARP spoofing a thing). So a
# MAC match does not *prove* anything a determined LAN attacker couldn't
# fake -- it corroborates the esa_id check, catching the far more common
# case of an innocent mix-up (DHCP handed our expected IP to a different
# device) and raising the bar slightly for anyone trying to impersonate
# the Drobo. It is never treated as sufficient on its own; see
# verify_candidate.
# ---------------------------------------------------------------------------

_MAC_RE = re.compile(
    r"\b[0-9A-Fa-f]{2}([:-])"
    r"[0-9A-Fa-f]{2}(?:\1[0-9A-Fa-f]{2}){4}\b"
)
_IPV4_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")


def _normalize_mac(mac: str) -> str:
    """
    One spelling for a MAC address -- colons, lower case -- because
    Windows writes dashes and a person may type capitals, and the same
    address must compare equal however it was written.
    """
    return mac.replace("-", ":").lower()


def parse_arp_table(text: str) -> dict[str, str]:
    """
    Pull an {ip: normalized-mac} map out of ARP table text, whatever OS
    it came from.

    Deliberately format-agnostic rather than one parser per OS: Windows
    'arp -a' pads MACs with dashes and lists IP-then-MAC-then-Type; Unix
    'arp -a' reads "? (ip) at mac [ether] on iface"; Unix 'arp -n' and
    /proc/net/arp are column tables with colons. Every one of them puts
    exactly one IPv4 address and one MAC-shaped token on the same line,
    so matching each independently per line and pairing them handles all
    of the layouts (including header/interface lines, which simply have
    no MAC match and are skipped) without a separate parser per format.
    """
    table: dict[str, str] = {}
    for line in text.splitlines():
        ip_match = _IPV4_RE.search(line)
        mac_match = _MAC_RE.search(line)
        if ip_match and mac_match:
            table[ip_match.group(0)] = _normalize_mac(mac_match.group(0))
    return table


def _read_arp_table_text(timeout: float = 2.0) -> str | None:
    """
    Shell out to whatever ARP tool the OS has. Returns None -- never
    raises -- on any failure: a MAC we can't determine is not an error,
    it's simply absent (see mac_for_ip). Nothing here should ever make
    the agent unusable because 'arp' isn't on PATH or the platform is
    unfamiliar.
    """
    arp_commands = ([["arp", "-a"]] if sys.platform.startswith("win")
                    else [["arp", "-n"], ["arp", "-a"]])
    for arp_command in arp_commands:
        try:
            result = subprocess.run(
                arp_command, capture_output=True, text=True, timeout=timeout
            )
        except (OSError, subprocess.TimeoutExpired, ValueError):
            continue
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout
    if sys.platform.startswith("win"):
        return None
    return _read_proc_net_arp()


def _read_proc_net_arp() -> str | None:
    """
    Linux's ARP table straight from the kernel, or None when it cannot
    be read -- the fallback for a machine with no 'arp' tool installed.
    """
    try:
        with open("/proc/net/arp", "r", encoding="utf-8") as arp_file:
            return arp_file.read()
    except OSError:
        return None


def mac_for_ip(ip: str, timeout: float = 2.0) -> str | None:
    """
    Best-effort MAC for `ip` from the local ARP table, or None if
    unknown.
    """
    text = _read_arp_table_text(timeout)
    if text is None:
        return None
    return parse_arp_table(text).get(ip)


def _arp_neighbours(arp_text: str | None = None) -> dict[str, str] | None:
    """
    The devices in this PC's ARP table, {address: mac}, or None when the
    table cannot be read at all -- the network search's first step and
    its test of which networks have anything on them.

    Only real devices are kept: a broadcast or multicast entry (its
    MAC's first byte odd, as ff:ff:... and 01:00:5e:... are), an
    incomplete one (all zeros) and an address that is not IPv4 are
    dropped, since none of them could answer. `arp_text` is for tests;
    left out, the table is read the way mac_for_ip reads it.
    """
    text = arp_text if arp_text is not None else _read_arp_table_text()
    if text is None:
        return None
    return {address: mac for address, mac in parse_arp_table(text).items()
            if _parsed_ipv4(address) is not None and _is_unicast_mac(mac)}


def _is_unicast_mac(mac: str) -> bool:
    """True for a MAC that names one device: not all zeros, and the
    group bit (the lowest bit of the first byte) clear."""
    if mac == "00:00:00:00:00:00":
        return False
    return int(mac[:2], 16) & 1 == 0


# ---------------------------------------------------------------------------
# Address sanity -- allowed_subnets lets a config say "the Drobo only
# ever lives here"; a candidate outside that range is refused before we
# even open a socket to it. Cheap, and it also means a device appearing
# from somewhere unexpected never gets far enough to have a chance at
# fooling the esa_id/MAC checks. Same honesty caveat as everything else
# here: this blocks devices outside the expected range, it does not stop
# an attacker already inside it.
# ---------------------------------------------------------------------------


def _in_allowed_subnets(host: str, allowed_subnets: list[str]) -> bool:
    """
    True when `host` is inside one of the CIDR ranges. A range that does
    not parse is skipped rather than raised, so one typo in the config
    cannot stop every candidate from being tried against the others.
    """
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Not a bare IP (shouldn't happen -- resolve_hostname already
        # resolves to one). Don't block on something we can't evaluate;
        # identity verification downstream is still the real gate.
        return True
    for cidr in allowed_subnets:
        network = _network_or_none(cidr)
        if network is not None and address in network:
            return True
    return False


def _network_or_none(
    cidr: str,
) -> ipaddress.IPv4Network | ipaddress.IPv6Network | None:
    """The network `cidr` names, or None when it does not parse."""
    try:
        return ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None


def filter_allowed_subnets(
    candidates: list[Candidate], allowed_subnets: list[str] | None
) -> tuple[list[Candidate], list[Candidate]]:
    """
    Split `candidates` into (allowed, rejected) by allowed_subnets. A
    falsy allowed_subnets means "no restriction configured" --
    everything passes.
    """
    if not allowed_subnets:
        return list(candidates), []
    allowed: list[Candidate] = []
    rejected: list[Candidate] = []
    for candidate in candidates:
        (allowed if _in_allowed_subnets(candidate.host, allowed_subnets)
         else rejected).append(candidate)
    return allowed, rejected


def _subnet_reject_message(
    candidate: Candidate, allowed_subnets: list[str]
) -> str:
    """
    Why `candidate` was refused for its address. It names the ranges
    and how to change them, because the usual cause is a Drobo or a
    network moved on purpose, not an impostor.
    """
    return (
        f"refusing {candidate.host}:{candidate.port} -- its address is "
        f"outside the allowed subnet(s) {', '.join(allowed_subnets)}. "
        f"Expected the Drobo to answer from one of those ranges; this one "
        f"didn't, so it was never connected to. If you moved the Drobo (or "
        f"your network) on purpose, update allowed_subnets."
    )


def _parsed_ipv4(address: str) -> ipaddress.IPv4Address | None:
    """`address` as an IPv4 address, or None when it is not one."""
    try:
        parsed_address = ipaddress.ip_address(address)
    except ValueError:
        return None
    return parsed_address if parsed_address.version == 4 else None


def _is_private_or_link_local(address: str) -> bool:
    """True for an RFC 1918 or self-assigned IPv4 address."""
    parsed_address = _parsed_ipv4(address)
    if parsed_address is None:
        return False
    return (parsed_address in _LINK_LOCAL_NETWORK
            or any(parsed_address in network
                   for network in _PROBE_ALLOWED_NETWORKS))


def _address_in(address: str, network: ipaddress.IPv4Network) -> bool:
    """True when `address` is an IPv4 address inside `network`."""
    parsed_address = _parsed_ipv4(address)
    return parsed_address is not None and parsed_address in network


def _may_probe(address: str, link_local_adapters: list[Adapter]) -> bool:
    """
    Whether the network search may connect to `address`: a private
    (RFC 1918) address, or a self-assigned one inside the network of a
    self-assigned adapter this PC holds. Everything else -- public,
    loopback, documentation, CGNAT, multicast -- is refused before a
    socket is opened, which is what keeps a search that went wrong from
    ever reaching beyond the home network.
    """
    parsed_address = _parsed_ipv4(address)
    if parsed_address is None:
        return False
    if any(parsed_address in network for network in _PROBE_ALLOWED_NETWORKS):
        return True
    if parsed_address not in _LINK_LOCAL_NETWORK:
        return False
    return any(parsed_address in adapter.network
               for adapter in link_local_adapters)


# ---------------------------------------------------------------------------
# The network search -- steps (d) to (g), for when nothing cheaper has
# found the Drobo. It looks where a Drobo most likely is first and
# widens only while nothing has been found: the devices this PC already
# knows (its ARP table), the /24 of the adapter that routes outward, the
# /24s of other private adapters with devices on them, and only when a
# person asks, the rest of a wider network whose mask was measured.
#
# What it does to each address is what every poll does to the Drobo:
# connect to port 5000 and read the greeting nasd pushes. Nothing is
# ever written, no login is made, and only private (RFC 1918)
# addresses are touched, plus self-assigned 169.254.x.x neighbours when
# this PC itself holds a self-assigned address (_may_probe); those are
# never swept. Built 2026-12-02 and tested against loopback fakes; not
# yet run on a real network.
# ---------------------------------------------------------------------------


@dataclass
class SeenDrobo:
    """A host whose greeting a search read, and what it said."""

    candidate: Candidate  # source "neighbour" or "sweep"
    identity: dict  # esatm.parse_identity(); never pinned here


class ProbeOutcome(NamedTuple):
    """
    What one probe of one address came to: whether a connection was
    tried at all (not when the search was cancelled or out of time),
    whether the address accepted it, and the Drobo it turned out to be,
    if it was one.
    """

    reached: bool
    accepted: bool
    seen: SeenDrobo | None


_NOT_REACHED = ProbeOutcome(reached=False, accepted=False, seen=None)


@dataclass
class NetworkSearchStep:
    """One step of a network search, as it went."""

    name: str  # "neighbours", "outward", "other" or "rest"
    networks: list[str]  # [] for neighbours
    tried_address_count: int
    untried_address_count: int  # left out at a time or address limit
    duration_seconds: float


@dataclass
class NetworkSearchResult:
    """
    Everything one network search saw: the Drobos whose greetings it
    read (ours or not -- the caller decides), the steps it ran, and
    every address it tried or was told had been tried, so a search
    that follows soon after can skip them.
    """

    drobos: list[SeenDrobo]
    steps: list[NetworkSearchStep]
    probed_addresses: frozenset[str]
    person_asked: bool
    skipped_reason: str = ""


def _is_cancelled(cancel_event: threading.Event | None) -> bool:
    """True when the caller has asked the search to stop."""
    return cancel_event is not None and cancel_event.is_set()


def _probe_one(*, address: str, port: int, source: str,
               deadline_seconds: float,
               cancel_event: threading.Event | None) -> ProbeOutcome:
    """
    Connect to address:port, read the greeting nasd pushes, close.

    Nothing is ever written. It reads the way esatm.fetch_greeting does,
    with a shorter connect: "connect, read one document, close" is what
    every poll has done to a real 5N for months, while connecting and
    closing at once, as the sweep did until 2026-12-02, has never been
    tried on one. Not started when cancelled or past the deadline.
    """
    remaining_seconds = deadline_seconds - time.monotonic()
    if remaining_seconds <= 0 or _is_cancelled(cancel_event):
        return _NOT_REACHED
    try:
        probe_socket = socket.create_connection(
            (address, port),
            timeout=min(PROBE_CONNECT_TIMEOUT_SECONDS, remaining_seconds))
    except OSError:
        return ProbeOutcome(reached=True, accepted=False, seen=None)
    try:
        seen = _greeting_seen(probe_socket, Candidate(address, port, source))
    finally:
        probe_socket.close()
    return ProbeOutcome(reached=True, accepted=True, seen=seen)


def _greeting_seen(probe_socket: socket.socket,
                   candidate: Candidate) -> SeenDrobo | None:
    """
    The Drobo whose greeting arrives on `probe_socket` within
    PROBE_READ_TIMEOUT_SECONDS, or None when what answered is not one:
    silent, not a DRINASD frame, not XML, or with no serial in it.
    """
    try:
        probe_socket.settimeout(PROBE_READ_TIMEOUT_SECONDS)
        payload = esatm.read_frame(
            probe_socket,
            deadline=time.monotonic() + PROBE_READ_TIMEOUT_SECONDS)
        identity = esatm.parse_identity(payload)
    except (OSError, esatm.FrameError, ElementTree.ParseError):
        return None
    if not identity.get("esa_id"):
        return None
    return SeenDrobo(candidate, identity)


@dataclass
class _ProbeJob:
    """What the worker threads of one _probe_targets call share."""

    addresses: list[str]
    port: int
    source: str
    deadline_seconds: float
    cancel_event: threading.Event | None
    outcomes: list[ProbeOutcome]
    pending_indexes: queue.SimpleQueue

    def should_stop(self) -> bool:
        """True once the deadline has passed or the search is
        cancelled: no address is taken after either."""
        return (time.monotonic() >= self.deadline_seconds
                or _is_cancelled(self.cancel_event))


def _probe_targets(*, addresses: list[str], port: int, source: str,
                   deadline_seconds: float,
                   cancel_event: threading.Event | None,
                   worker_count: int | None = None) -> list[ProbeOutcome]:
    """
    Probe every address, up to PROBE_WORKERS at once, and return the
    outcomes in the order of `addresses`. An address never taken
    before the deadline or a cancel comes back as not reached.

    Daemon threads, not ThreadPoolExecutor: since Python 3.9 the
    interpreter joins an executor's workers at exit after they have run
    every queued item, so an agent stopped -- or a --once that returns
    -- during a search would first dial the rest of it (measured on
    3.13: 2.06 s held at exit, against 0.15 s with daemon threads). The
    deadline and the cancel are checked before each address is taken,
    so no connection starts after either. The wait for the workers is
    bounded by the deadline plus one greeting read, so it never outlasts
    a read already under way.
    """
    outcomes = [_NOT_REACHED] * len(addresses)
    job = _ProbeJob(list(addresses), port, source, deadline_seconds,
                    cancel_event, outcomes, queue.SimpleQueue())
    if not addresses or job.should_stop():
        return outcomes
    for address_index in range(len(addresses)):
        job.pending_indexes.put(address_index)
    thread_count = min(worker_count or PROBE_WORKERS, len(addresses))
    workers = [threading.Thread(target=_probe_worker, args=(job,),
                                name="drobo-network-probe", daemon=True)
               for _ in range(max(1, thread_count))]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=max(0.0, deadline_seconds - time.monotonic())
                    + PROBE_READ_TIMEOUT_SECONDS + 1.0)
    return list(outcomes)


def _probe_worker(job: _ProbeJob) -> None:
    """One worker: take the next address and probe it, until none is
    left, the deadline passes or the search is cancelled."""
    while not job.should_stop():
        try:
            address_index = job.pending_indexes.get_nowait()
        except queue.Empty:
            return
        job.outcomes[address_index] = _probe_one(
            address=job.addresses[address_index], port=job.port,
            source=job.source, deadline_seconds=job.deadline_seconds,
            cancel_event=job.cancel_event)


def _is_populated(adapter: Adapter,
                  neighbours: dict[str, str] | None) -> bool:
    """
    True when this PC's ARP table holds a device, other than the
    adapter itself, inside the adapter's network.

    The rule that keeps the search off networks with nothing on them: a
    layer-3 VPN tunnel (WireGuard, OpenVPN's tun, IKEv2) and an idle
    Hyper-V or WSL switch have no neighbours, so they are not searched.
    When the ARP table could not be read at all, only the outward
    adapter counts, because it holds the default route and so the
    network this PC is most likely on.
    """
    if neighbours is None:
        return adapter.outward
    network = adapter.network
    return any(address != adapter.address and _address_in(address, network)
               for address in neighbours)


def _outward_adapter(adapters: list[Adapter]) -> Adapter | None:
    """The adapter the routing table sends outward traffic from."""
    return next((adapter for adapter in adapters if adapter.outward), None)


def _address_order(address: str) -> ipaddress.IPv4Address:
    """Sort key: an address by its numeric value, not as text."""
    return ipaddress.ip_address(address)


def _neighbour_targets(adapters: list[Adapter],
                       neighbours: dict[str, str] | None) -> list[str]:
    """
    Step (d): the devices in the ARP table that sit inside a network
    this PC holds now, those on the outward adapter's network first,
    then the rest, each by address.

    An entry outside every network the PC holds is left out: it is a
    leftover from a network the PC has since left, and dialling it now
    would go out through the default route -- a VPN among others.
    """
    if not neighbours:
        return []
    networks = [adapter.network for adapter in adapters]
    inside = [address for address in neighbours
              if any(_address_in(address, network) for network in networks)]
    outward = _outward_adapter(adapters)
    on_outward_network = [address for address in inside
                          if outward is not None
                          and _address_in(address, outward.network)]
    elsewhere = [address for address in inside
                 if address not in on_outward_network]
    return (sorted(on_outward_network, key=_address_order)
            + sorted(elsewhere, key=_address_order))


def _outward_targets(adapters: list[Adapter],
                     neighbours: dict[str, str] | None,
                     ) -> tuple[list[str], list[str]]:
    """
    Step (e): every address of the outward adapter's swept network
    (its /24, or its own narrower network), with that network as the
    label. Nothing when there is no outward adapter, when it is
    self-assigned, or when nothing else is on its network.
    """
    outward = _outward_adapter(adapters)
    if (outward is None or outward.is_link_local
            or not _is_populated(outward, neighbours)):
        return [], []
    network = outward.swept_network
    return [str(host) for host in network.hosts()], [str(network)]


def _other_targets(adapters: list[Adapter],
                   neighbours: dict[str, str] | None,
                   ) -> tuple[list[str], list[str]]:
    """
    Step (f): the swept networks of the other private adapters with
    devices on them, the narrowest network first (a /24 LAN before a
    /20 virtual switch), then by address -- the case of a VPN or second
    adapter holding the default route while the Drobo's network is on
    another one.
    """
    outward = _outward_adapter(adapters)
    covered_networks = ({outward.swept_network} if outward is not None
                        else set())
    others = [adapter for adapter in adapters
              if not adapter.outward and not adapter.is_link_local
              and _is_populated(adapter, neighbours)]
    others.sort(key=lambda adapter: (-adapter.prefix_length,
                                     _address_order(adapter.address)))
    addresses: list[str] = []
    labels: list[str] = []
    for adapter in others:
        network = adapter.swept_network
        if network in covered_networks:
            continue
        covered_networks.add(network)
        labels.append(str(network))
        addresses.extend(str(host) for host in network.hosts())
    return addresses, labels


def _rest_targets(adapters: list[Adapter],
                  neighbours: dict[str, str] | None,
                  plan: _SearchPlan) -> tuple[list[str], list[str]]:
    """
    Step (g), only when a person asks: the outward adapter's measured
    network beyond its own /24, the /24 blocks nearest the PC's own
    first (the lower of two equally near first), leaving out the
    network's own network and broadcast addresses, until there are as
    many addresses the search may still try as its budget has left.
    Never for a mask that was assumed rather than read: a guess must
    not widen a search into other people's machines.

    A block that can hold no address the search may try is passed over
    whole, and listing stops at the search's deadline or when it is
    cancelled. Checking every address one by one, a /12 with
    allowed_subnets naming two /24s took 11 seconds to list, longer
    than the search's whole budget, so even the addresses it listed
    were never tried, and a measured public /8, which holds no address
    the search may try, took over a minute to list nothing.
    """
    outward = _outward_adapter(adapters)
    if not _may_widen(outward, neighbours):
        return [], []
    network = outward.network
    edge_addresses = {network.network_address, network.broadcast_address}
    addresses: list[str] = []
    for block in _blocks_nearest_first(network, outward.swept_network):
        if (len(addresses) >= plan.address_budget_left
                or plan.out_of_time()):
            break
        if not plan.block_may_hold_targets(block):
            continue
        addresses.extend(str(address) for address in block
                         if address not in edge_addresses
                         and plan.may_connect(str(address)))
    return addresses, [str(network)]


def _may_widen(outward: Adapter | None,
               neighbours: dict[str, str] | None) -> bool:
    """True when step (g) applies: a populated outward adapter whose
    measured mask is wider than /24."""
    return (outward is not None and not outward.is_link_local
            and outward.prefix_measured and outward.prefix_length < 24
            and _is_populated(outward, neighbours))


def _blocks_nearest_first(
    network: ipaddress.IPv4Network, own_block: ipaddress.IPv4Network,
) -> Iterator[ipaddress.IPv4Network]:
    """
    The /24 blocks of `network` other than `own_block`, nearest it
    first. A generator, so a /8 yields only the few blocks the address
    budget can use.
    """
    first_address = int(network.network_address)
    own_index = (int(own_block.network_address) - first_address) >> 8
    block_count = network.num_addresses >> 8
    for block_index in _indexes_nearest_first(own_index, block_count):
        yield ipaddress.ip_network((first_address + (block_index << 8), 24))


def _indexes_nearest_first(own_index: int,
                           block_count: int) -> Iterator[int]:
    """own_index - 1, own_index + 1, own_index - 2, ... within
    0 <= index < block_count."""
    for distance in range(1, block_count):
        yield from (index for index in (own_index - distance,
                                        own_index + distance)
                    if 0 <= index < block_count)


@dataclass
class _SearchPlan:
    """What one network search carries from step to step."""

    port: int
    deadline_seconds: float
    allowed_subnets: list[str] | None
    cancel_event: threading.Event | None
    own_addresses: frozenset[str]
    link_local_adapters: list[Adapter]
    probed_addresses: set[str] = field(default_factory=set)
    address_budget_left: int = 0

    def vetted(self, addresses: list[str]) -> list[str]:
        """
        `addresses` the search may connect to, in order, each once: an
        address it may probe (_may_probe), not this PC's own, not
        already tried, and inside allowed_subnets when the caller gave
        them -- checked before any connection, never after.
        """
        return [address for address in dict.fromkeys(addresses)
                if self.may_connect(address)]

    def may_connect(self, address: str) -> bool:
        """The test vetted() applies to one address."""
        if address in self.own_addresses or address in self.probed_addresses:
            return False
        if not _may_probe(address, self.link_local_adapters):
            return False
        return (not self.allowed_subnets
                or _in_allowed_subnets(address, self.allowed_subnets))

    def out_of_time(self) -> bool:
        """True once the search's deadline has passed or it was
        cancelled: nothing more is worth listing, let alone trying."""
        return (_is_cancelled(self.cancel_event)
                or time.monotonic() >= self.deadline_seconds)

    def block_may_hold_targets(self, block: ipaddress.IPv4Network) -> bool:
        """
        False when no address of the /24 `block` could pass
        may_connect: a block outside the private ranges (a /24 lies
        wholly inside one of them or wholly outside), or outside every
        allowed_subnets range the caller gave. Step (g) passes over such
        a block without checking its 256 addresses one by one. A
        self-assigned block is passed over too: those addresses are
        tried only as neighbours, never swept.
        """
        if not any(block.subnet_of(network)
                   for network in _PROBE_ALLOWED_NETWORKS):
            return False
        if not self.allowed_subnets:
            return True
        return any(block.overlaps(network)
                   for network in self.allowed_networks)

    @functools.cached_property
    def allowed_networks(self) -> list[ipaddress.IPv4Network]:
        """allowed_subnets' IPv4 ranges, parsed once; a range that does
        not parse is left out, as _in_allowed_subnets leaves it out."""
        networks = (_network_or_none(cidr)
                    for cidr in self.allowed_subnets or [])
        return [network for network in networks
                if network is not None and network.version == 4]


_STEP_SOURCES = {"neighbours": "neighbour", "outward": "sweep",
                 "other": "sweep", "rest": "sweep"}


def search_networks(
    *,
    port: int = esatm.DEFAULT_PORT,
    wanted_esa_id: str = "",
    person_asked: bool = False,
    already_probed: frozenset[str] = frozenset(),
    allowed_subnets: list[str] | None = None,
    time_budget_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
    adapters: list[Adapter] | None = None,
    neighbours: dict[str, str] | None = None,
) -> NetworkSearchResult:
    """
    Steps (d) to (f) of the ladder, and (g) when `person_asked`: look
    for a Drobo on this PC's own networks, the likeliest places first,
    widening only while nothing wanted has turned up.

    Stops after the first step that saw a wanted Drobo -- one carrying
    `wanted_esa_id`, or any Drobo when it is "" -- and probes every
    target of that step first, so a picker lists every Drobo the step
    found. Every Drobo seen is returned, wanted or not; trusting one is
    the caller's decision, and resolve() checks each again by its
    serial. Addresses in `already_probed` are skipped, so a search
    that follows another soon after spends its time further out.

    At most NETWORK_SEARCH_ADDRESS_BUDGET addresses and
    NETWORK_SEARCH_TIME_BUDGET_SECONDS (or `time_budget_seconds`, never
    more), the adapter listing and the ARP read included. `adapters`
    and `neighbours` are for tests; left out, they are read from this
    PC. Writes no byte on any connection, and never raises for a
    network failure: an address that cannot be reached is simply not a
    Drobo.
    """
    started_at = time.monotonic()
    budget_seconds = NETWORK_SEARCH_TIME_BUDGET_SECONDS
    if time_budget_seconds is not None:
        budget_seconds = max(0.0, min(budget_seconds, time_budget_seconds))
    adapters = _current_adapters() if adapters is None else list(adapters)
    if neighbours is None:
        neighbours = _arp_neighbours()
    plan = _SearchPlan(
        port=port, deadline_seconds=started_at + budget_seconds,
        allowed_subnets=allowed_subnets, cancel_event=cancel_event,
        own_addresses=frozenset(adapter.address for adapter in adapters),
        link_local_adapters=[adapter for adapter in adapters
                             if adapter.is_link_local],
        probed_addresses=set(already_probed),
        address_budget_left=NETWORK_SEARCH_ADDRESS_BUDGET)
    result = NetworkSearchResult(drobos=[], steps=[],
                                 probed_addresses=frozenset(already_probed),
                                 person_asked=person_asked)
    if not _has_somewhere_to_look(adapters, neighbours):
        result.skipped_reason = SKIPPED_NO_POPULATED_NETWORK
        return result
    _run_steps(_step_names(person_asked), adapters, neighbours, plan,
               wanted_esa_id, result)
    result.probed_addresses = frozenset(plan.probed_addresses)
    return result


def _has_somewhere_to_look(adapters: list[Adapter],
                           neighbours: dict[str, str] | None) -> bool:
    """
    True when some step has anywhere to look: a device in the ARP table
    on a network this PC holds, or a private adapter (not a
    self-assigned one, which is never swept) with devices on it.
    """
    if _neighbour_targets(adapters, neighbours):
        return True
    return any(not adapter.is_link_local
               and _is_populated(adapter, neighbours)
               for adapter in adapters)


def _step_names(person_asked: bool) -> tuple[str, ...]:
    """The steps a search runs, in order: (g) only for a person."""
    if person_asked:
        return ("neighbours", "outward", "other", "rest")
    return ("neighbours", "outward", "other")


def _run_steps(step_names: tuple[str, ...], adapters: list[Adapter],
               neighbours: dict[str, str] | None, plan: _SearchPlan,
               wanted_esa_id: str, result: NetworkSearchResult) -> None:
    """
    Run the steps in order into `result`, stopping after one that saw a
    wanted Drobo, or when the search is cancelled. Each step's targets
    are worked out just before it runs, so what earlier steps tried and
    spent of the budget carries over.
    """
    for step_name in step_names:
        if _is_cancelled(plan.cancel_event):
            return
        addresses, labels = _step_candidates(step_name, adapters, neighbours,
                                             plan)
        step, seen_drobos = _run_step(step_name, addresses, labels, plan)
        if step is not None:
            result.steps.append(step)
        result.drobos.extend(seen_drobos)
        if _saw_wanted_drobo(seen_drobos, wanted_esa_id):
            return


def _step_candidates(step_name: str, adapters: list[Adapter],
                     neighbours: dict[str, str] | None,
                     plan: _SearchPlan) -> tuple[list[str], list[str]]:
    """The addresses one step would try, before vetting, and the
    networks it names."""
    if step_name == "neighbours":
        return _neighbour_targets(adapters, neighbours), []
    if step_name == "outward":
        return _outward_targets(adapters, neighbours)
    if step_name == "other":
        return _other_targets(adapters, neighbours)
    return _rest_targets(adapters, neighbours, plan)


def _run_step(step_name: str, addresses: list[str], labels: list[str],
              plan: _SearchPlan,
              ) -> tuple[NetworkSearchStep | None, list[SeenDrobo]]:
    """
    Probe one step's vetted addresses, within what is left of the
    address budget and before the earlier of the search's deadline and
    the step's own limit. None for a step with nothing left to try.
    """
    vetted_addresses = plan.vetted(addresses)
    if not vetted_addresses:
        return None, []
    budgeted_addresses = vetted_addresses[:max(0, plan.address_budget_left)]
    step_started_at = time.monotonic()
    step_deadline = min(plan.deadline_seconds, step_started_at
                        + NETWORK_SEARCH_STEP_LIMIT_SECONDS[step_name])
    outcomes = _probe_targets(
        addresses=budgeted_addresses, port=plan.port,
        source=_STEP_SOURCES[step_name], deadline_seconds=step_deadline,
        cancel_event=plan.cancel_event)
    tried_addresses = [address for address, outcome
                       in zip(budgeted_addresses, outcomes) if outcome.reached]
    plan.probed_addresses.update(tried_addresses)
    plan.address_budget_left -= len(tried_addresses)
    step = NetworkSearchStep(
        name=step_name,
        networks=_networks_holding(labels, budgeted_addresses),
        tried_address_count=len(tried_addresses),
        untried_address_count=len(vetted_addresses) - len(tried_addresses),
        duration_seconds=round(time.monotonic() - step_started_at, 2))
    return step, [outcome.seen for outcome in outcomes
                  if outcome.seen is not None]


def _networks_holding(labels: list[str], addresses: list[str]) -> list[str]:
    """
    The networks among `labels` that hold at least one of `addresses`,
    so a step never names a network it found nothing in to try -- one
    outside allowed_subnets, or every address of which was tried
    before.
    """
    return [label for label in labels
            if any(_address_in(address, ipaddress.ip_network(label))
                   for address in addresses)]


def _saw_wanted_drobo(seen_drobos: list[SeenDrobo],
                      wanted_esa_id: str) -> bool:
    """True when a step saw the Drobo it is looking for: the one with
    `wanted_esa_id`, or any Drobo when nothing is pinned yet."""
    return any(not wanted_esa_id
               or seen.identity.get("esa_id") == wanted_esa_id
               for seen in seen_drobos)


def sweep_subnet(
    cidr: str | None = None,
    port: int = esatm.DEFAULT_PORT,
    time_budget: float = 3.0,
    workers: int = 256,
) -> list[Candidate]:
    """
    Every address of `cidr` that accepts a connection on `port`, within
    roughly `time_budget` seconds. Kept for scripts that call it; the
    agent uses search_networks.

    Since 2026-12-02 each address is probed the way the network search
    probes one -- connect, read the greeting, close; it used to connect
    and close at once -- and only private (RFC 1918) networks are
    swept: a network reaching outside them returns [] without a socket.
    At most NETWORK_SEARCH_ADDRESS_BUDGET addresses and
    min(workers, PROBE_WORKERS) threads. With no `cidr` it sweeps the
    outward adapter's /24 when that is private, and otherwise nothing;
    with no route at all it used to sweep 127.0.0.0/24.
    """
    network = _sweep_network(cidr)
    if network is None:
        return []
    addresses = [str(host) for host in itertools.islice(
        network.hosts(), NETWORK_SEARCH_ADDRESS_BUDGET)]
    outcomes = _probe_targets(
        addresses=addresses, port=port, source="sweep",
        deadline_seconds=time.monotonic() + time_budget, cancel_event=None,
        worker_count=max(1, min(workers, PROBE_WORKERS)))
    return [Candidate(address, port, "sweep")
            for address, outcome in zip(addresses, outcomes)
            if outcome.accepted]


def _sweep_network(cidr: str | None) -> ipaddress.IPv4Network | None:
    """
    The network sweep_subnet may sweep: `cidr` when it lies wholly
    inside one RFC 1918 range, or with no `cidr` the outward adapter's
    swept network. None for anything else. A `cidr` that does not parse
    raises ValueError, as it always has.
    """
    if cidr is None:
        outward = _outward_adapter(_current_adapters())
        if outward is None or outward.is_link_local:
            return None
        return outward.swept_network
    network = ipaddress.ip_network(cidr, strict=False)
    if network.version != 4:
        return None
    if not any(network.subnet_of(allowed_network)
               for allowed_network in _PROBE_ALLOWED_NETWORKS):
        return None
    return network


# ---------------------------------------------------------------------------
# Identity verification -- the important part. Finding *a* Drobo is
# easy; confirming it is *the* Drobo is what makes auto-discovery safe
# to trust. See the HONESTY NOTE at the top of this module: none of this
# is a security boundary against a determined LAN attacker, only a
# correctness/deception control, because nasd itself has no
# authentication.
# ---------------------------------------------------------------------------


class IdentityMismatchError(Exception):
    """
    A candidate answered, but something about it doesn't match what we
    expect -- esa_id, MAC, or (via allowed_subnets) address range.

    Raised instead of ever silently connecting to a stranger's NAS. The
    message always names what changed, what was expected, and what was
    seen, because this is the moment a user finds out either their Drobo
    was replaced or something is impersonating it -- a vague error here
    would be a real failure of the feature.
    """


@dataclass
class VerificationResult:
    """
    A candidate that passed verify_candidate, with what it said about
    itself.

    Returned whole rather than as a bare identity, because the caller
    needs all of it: where to connect (candidate), what to show and pin
    (identity, mac), and whether there was anything to check against
    yet (first_run).
    """

    candidate: Candidate
    identity: dict
    first_run: bool  # True: no expected_esa_id was configured, so we can't
    #                   confirm identity yet -- caller should report and
    #                   remember `identity["esa_id"]` for next time.
    mac: str | None = None  # Corroborating MAC if the ARP table had one;
    #                         None just means "couldn't be determined",
    #                         not a mismatch -- see mac_for_ip.


def verify_candidate(
    candidate: Candidate,
    expected_esa_id: str = "",
    expected_mac: str = "",
    timeout: float = 5.0,
) -> VerificationResult:
    """
    Connect to `candidate`, read its unprompted greeting, and check
    identity.

      - expected_esa_id set and it MATCHES    -> VerificationResult
        (first_run=False)
      - expected_esa_id set and it MISMATCHES -> raises
        IdentityMismatchError
      - expected_esa_id blank (first run)     -> VerificationResult
        (first_run=True); the caller should surface identity["esa_id"]
        so it can be pinned for next time.

    expected_mac is an optional second signal (see mac_for_ip's
    docstring for why it only corroborates, never proves):
      - expected_mac set, observed MAC known and it DIFFERS ->
        IdentityMismatchError, exactly like an esa_id mismatch --
        refused, not silently accepted.
      - expected_mac set but the MAC could not be read (no arp tool,
        unknown platform, etc.) -> a warnings.warn(), NOT a refusal. We
        never want a missing 'arp' binary to make the agent unusable.
      - expected_mac blank -> MAC is still looked up and returned on
        VerificationResult (for the caller to pin next time) but never
        checked.

    Only ever reads the greeting nasd pushes on connect -- no command
    is sent.
    """
    payload = esatm.fetch_greeting(candidate.host, candidate.port, timeout)
    identity = esatm.parse_identity(payload)
    esa_id = identity.get("esa_id", "")
    if expected_esa_id and esa_id != expected_esa_id:
        raise IdentityMismatchError(
            f"refusing {candidate.host}:{candidate.port} -- it identifies as "
            f"esa_id={esa_id!r} ({identity.get('name', '?')!r}), not the "
            f"expected {expected_esa_id!r}. "
            f"This is not your Drobo; not connecting."
        )

    mac = mac_for_ip(candidate.host)
    if expected_mac:
        _check_mac(candidate, esa_id, mac, expected_mac)

    return VerificationResult(
        candidate, identity, first_run=not expected_esa_id, mac=mac
    )


def _check_mac(candidate: Candidate, esa_id: str, mac: str | None,
               expected_mac: str) -> None:
    """
    Refuse a candidate whose MAC is known and differs from
    expected_mac; warn, and let it through, when the MAC is unknown.

    The warning is attributed to whoever called verify_candidate
    (stacklevel=3: this helper, then verify_candidate, then its
    caller), the same line it pointed at before this check moved out
    of verify_candidate.
    """
    normalized_expected_mac = _normalize_mac(expected_mac)
    if mac is None:
        warnings.warn(
            f"could not confirm MAC address for {candidate.host} "
            f"(expected {normalized_expected_mac}) -- local ARP table "
            f"unavailable or unreadable, so MAC corroboration is skipped "
            f"this time. Proceeding on esa_id alone.",
            RuntimeWarning,
            stacklevel=3,
        )
        return
    if mac != normalized_expected_mac:
        raise IdentityMismatchError(
            f"refusing {candidate.host}:{candidate.port} -- its MAC "
            f"address is {mac}, expected {normalized_expected_mac}. "
            f"esa_id matched (esa_id={esa_id!r}), but the link-layer "
            f"address changed -- usually this means the Drobo's network "
            f"adapter or cable was swapped (or you moved to a different "
            f"unit that happens to share the pinned esa_id by "
            f"coincidence). If this was an intentional hardware change, "
            f"update expected_mac; otherwise treat this as suspicious and "
            f"investigate before trusting it."
        )


def _quick_steps(
    *,
    hostname: str = "",
    last_known_ip: str = "",
    port: int = esatm.DEFAULT_PORT,
    mdns_timeout: float = 3.0,
    manual_ips: list[str] | None = None,
    found_candidates: list[Candidate] | None = None,
) -> Iterator[tuple[str, list[Candidate]]]:
    """
    The quick search, steps (a) to (c), one step at a time:
    ("known", ...), then ("hostname", ...) when a hostname is set, then
    ("mdns", ...). No identity verification here, and nothing needs to
    answer; resolve() verifies each step's candidates in turn.

    Lazy, so the mDNS window is spent only when no known address has
    answered. Until 2026-12-02 every candidate was gathered before any
    was tried, so a typed or remembered address that answered at once
    still waited three seconds for a browse -- on every poll -- although
    the docstring of the function this replaced said it did not.

    Known addresses come first: `manual_ips` (typed by a person, in
    order), then `found_candidates` (what the last network search found,
    keeping their source), then `last_known_ip`. They are the cheapest
    and most likely: a router usually hands the Drobo the same lease
    again, and they need no multicast, which corporate networks, guest
    SSIDs, VPN adapters and some routers filter. Identity verification
    still applies to them in full: knowing an address gets it TRIED,
    never trusted.

    An address found again by a later step is not tried twice; it keeps
    its first, higher-priority source. Within each step a link-local
    (169.254.0.0/16) address goes last: a unit that falls back to a
    self-assigned address can advertise both, and should be reached by
    the routable one (not yet observed on this project's 5N).
    discover_mdns and resolve_hostname are called positionally, exactly
    as before, so a test's stand-in for either still fits.
    """
    already_listed: set[tuple[str, int]] = set()
    known_candidates = _known_candidates(manual_ips, found_candidates,
                                         last_known_ip, port)
    yield "known", _not_yet_listed(known_candidates, already_listed)
    if hostname:
        hostname_candidate = resolve_hostname(hostname, port)
        yield "hostname", _not_yet_listed(
            [hostname_candidate] if hostname_candidate else [],
            already_listed)
    yield "mdns", _not_yet_listed(discover_mdns(mdns_timeout),
                                  already_listed)


def _known_candidates(manual_ips: list[str] | None,
                      found_candidates: list[Candidate] | None,
                      last_known_ip: str, port: int) -> list[Candidate]:
    """
    Step (a)'s addresses in order: typed (blank and None entries
    dropped, whitespace trimmed), found by the network search, then the
    last-known one.
    """
    candidates = [Candidate(typed_address.strip(), port, "manual")
                  for typed_address in manual_ips or []
                  if (typed_address or "").strip()]
    candidates.extend(found_candidates or [])
    if last_known_ip:
        candidates.append(Candidate(last_known_ip, port, "last-known"))
    return candidates


def _not_yet_listed(candidates: list[Candidate],
                    already_listed: set[tuple[str, int]]) -> list[Candidate]:
    """
    `candidates` without any host:port an earlier step listed, each
    kept once, link-local addresses last; records what it lists.
    """
    fresh_candidates = [candidate
                        for candidate in _without_duplicates(candidates)
                        if (candidate.host, candidate.port)
                        not in already_listed]
    already_listed.update((candidate.host, candidate.port)
                          for candidate in fresh_candidates)
    fresh_candidates.sort(key=lambda candidate: _is_link_local(
        candidate.host))
    return fresh_candidates


def _without_duplicates(candidates: list[Candidate]) -> list[Candidate]:
    """
    `candidates` with each host:port kept only at its first, highest
    priority, place -- so an address found two ways is tried once, as
    the better source.
    """
    seen: set[tuple[str, int]] = set()
    ordered: list[Candidate] = []
    for candidate in candidates:
        key = (candidate.host, candidate.port)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(candidate)
    return ordered


@dataclass
class _ResolveAttempt:
    """
    What one resolve() has tried, and what refused it, across its
    steps -- so the error at the end names every address tried and
    every refusal, whichever step met them.
    """

    expected_esa_id: str
    expected_mac: str
    timeout: float
    allowed_subnets: list[str] | None
    tried: list[Candidate] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)

    def first_verified(self, candidates: list[Candidate],
                       ) -> VerificationResult | None:
        """
        The first of `candidates` whose identity checks out, or None.
        One outside allowed_subnets is refused before any connection;
        one that answers with the wrong identity is refused and
        skipped, never trusted.
        """
        for candidate in self._within_allowed_subnets(candidates):
            self.tried.append(candidate)
            try:
                return verify_candidate(candidate, self.expected_esa_id,
                                        self.expected_mac, self.timeout)
            except IdentityMismatchError as exc:
                self.mismatches.append(str(exc))
            except (OSError, esatm.FrameError, ElementTree.ParseError):
                continue  # unreachable, or answered but wasn't a Drobo
        return None

    def _within_allowed_subnets(self, candidates: list[Candidate],
                                ) -> list[Candidate]:
        """The candidates inside allowed_subnets; each one outside is
        recorded as a refusal, without a socket ever being opened."""
        if not self.allowed_subnets:
            return list(candidates)
        allowed, rejected = filter_allowed_subnets(candidates,
                                                   self.allowed_subnets)
        self.mismatches.extend(
            _subnet_reject_message(candidate, self.allowed_subnets)
            for candidate in rejected)
        return allowed

    def failure(self, network_searched: bool) -> Exception:
        """
        The error when nothing verified: IdentityMismatchError when
        anything answered (or was refused) as the wrong device,
        otherwise the "nothing answered" LookupError.
        """
        if self.mismatches:
            return IdentityMismatchError(
                "found device(s) on the network, but none matched the "
                "expected Drobo:\n  " + "\n  ".join(self.mismatches))
        return _not_found_error(self.tried, network_searched)


def resolve(
    expected_esa_id: str = "",
    hostname: str = "",
    last_known_ip: str = "",
    port: int = esatm.DEFAULT_PORT,
    try_sweep: bool = False,
    timeout: float = 5.0,
    mdns_timeout: float = 3.0,
    expected_mac: str = "",
    allowed_subnets: list[str] | None = None,
    manual_ips: list[str] | None = None,
    found_candidates: list[Candidate] | None = None,
) -> VerificationResult:
    """
    Find the Drobo and prove it's the right one.

    Walks the ladder: the quick steps (_quick_steps -- known addresses,
    the hostname, mDNS), verifying each step's candidates and returning
    the first whose identity checks out, then, only if try_sweep, the
    network search (search_networks), whose Drobos are verified the
    same way. A candidate that answers but has the WRONG identity is
    refused (IdentityMismatchError) and skipped, not silently accepted
    -- so this only ever falls through to "not found" territory, it
    never falls through to "connected to the wrong device".

    manual_ips (optional) are addresses a human supplied, tried first.
    They are candidates, not overrides: an address that answers with the
    wrong esa_id is refused exactly as any other would be, and one
    outside allowed_subnets is rejected before a socket is opened.
    Typing an address says where to look, never what to believe.
    found_candidates (optional) are what a network search found before;
    they are tried next, verified again.

    allowed_subnets (optional list of CIDR strings) is applied before
    any candidate is connected to -- and since 2026-12-02 before the
    network search connects to anything too: anything outside those
    ranges is rejected the same way a mismatch is, just without ever
    opening a socket. expected_mac (optional) is checked after esa_id,
    once connected -- see verify_candidate for exactly how it degrades
    when the MAC can't be read.

    Raises:
        IdentityMismatchError  if at least one candidate answered but
                               none matched (esa_id, MAC, or subnet --
                               only when the relevant expectation is
                               configured).
        LookupError            if nothing answered at all.
    """
    attempt = _ResolveAttempt(expected_esa_id, expected_mac, timeout,
                              allowed_subnets)
    quick_steps = _quick_steps(
        hostname=hostname, last_known_ip=last_known_ip, port=port,
        mdns_timeout=mdns_timeout, manual_ips=manual_ips,
        found_candidates=found_candidates)
    for _step_name, step_candidates in quick_steps:
        verified = attempt.first_verified(step_candidates)
        if verified is not None:
            return verified
    if try_sweep:
        verified = attempt.first_verified(_network_search_candidates(
            port, expected_esa_id, allowed_subnets))
        if verified is not None:
            return verified
    raise attempt.failure(try_sweep)


def _network_search_candidates(port: int, expected_esa_id: str,
                               allowed_subnets: list[str] | None,
                               ) -> list[Candidate]:
    """Every Drobo the network search saw, as candidates for resolve()
    to verify; the search stops at the step that saw the one wanted."""
    search_result = search_networks(port=port, wanted_esa_id=expected_esa_id,
                                    allowed_subnets=allowed_subnets)
    return [seen.candidate for seen in search_result.drobos]


def _not_found_error(candidates: list[Candidate],
                     network_searched: bool) -> LookupError:
    """
    The "nothing answered" error, naming every address tried and how it
    was found, and whether the network search ran -- the things someone
    needs to work out why their Drobo was not seen.

    It opens "no Drobo found. Tried: " as it always has, because the
    agent's messages and tests quote it. With nothing to try it says so
    without naming a hostname that may not be set; until 2026-12-02 it
    said "mDNS, hostname, and last-known IP all came up empty" either
    way. The agent runs the network search itself, outside resolve(),
    and says in its own words what that did.
    """
    tried = ", ".join(f"{candidate.host}:{candidate.port} ({candidate.source})"
                      for candidate in candidates)
    return LookupError(
        "no Drobo found. Tried: "
        + (tried if tried else
           "nothing -- no address was known, and neither a hostname nor "
           "mDNS gave one")
        + (" (and a search of this PC's own networks found nothing)"
           if network_searched else "")
    )

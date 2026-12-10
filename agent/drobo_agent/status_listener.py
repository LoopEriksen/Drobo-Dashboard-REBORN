"""
The status listener: a second, separate HTTP listener for companion
services, off by default.

Why it exists. A companion on another machine, or in a container, needs
the Drobo's real capacity and rebuild state. Until this module the
only way to give it that was to set agent.bind to 0.0.0.0, which puts
the WHOLE agent on the network: the admin token's routes, every write
that reaches the Drobo, the web dashboard and the event stream. The
listener is the narrow alternative. It answers exactly three reads,
GET /api/capacity, /api/health and /api/alerts, to a status token, and
nothing else, so agent.bind can stay 127.0.0.1.

What it refuses, each for a reason:

- Any client address not on status_listener.allowed_clients: the
  connection is closed before a byte of HTTP is read or sent, so a
  stranger learns nothing, not even that this is a Drobo agent.
- Addresses the internet routes, a carrier's or mesh VPN's shared
  100.64.0.0/10 (Tailscale gives phones away from home addresses
  there), and IPv6, whether as its bind or in its allow-list: the
  listener is for one private network, never for anything away from
  home.
- The admin token (X-Agent-Token) and a phone's (X-Device-Token),
  even beside a valid status token: a companion configured with the
  admin token is configured wrong, and a 401 says so at once.
- A token in the URL, any method but GET, and every other path. It
  serves no web page, no event stream, no /api/ping and no CORS.
- A request a proxy or tunnel relayed, one whose header block did not
  parse to its end, and one of a multipart/* or message/* type, under
  which a relay's header could hide (relayed_requests.py). The
  connection is closed after any of these refusals, and after every
  refusal that comes before the token is looked at, so nothing hidden
  in a refused request's body is ever read as a request of its own.
- More than MAX_OPEN_CONNECTIONS connections at once, even from an
  allowed client, so a companion that misbehaves cannot hold a thread
  per connection without limit.

Every answer is the listener's own JSON, http.server's own refusals
included (send_error): none repeats anything the client sent.

When it cannot start (a settings problem, the port taken, an address
this PC does not have yet) the agent keeps running without it, says
why on the console, and GET /api/status-tokens tells the admin
(ListenerState). A bind that fails is tried again every
LISTENER_RETRY_SECONDS, because an agent started by Task Scheduler at
boot often starts before its network address exists.

Not a subclass of api's request handler: a subclass would inherit every
route, the page, the event stream and do_POST, and would have to
remember to block each one. This small handler serves only what it
lists. It imports nothing of api (api imports it), config, drivers or
the SDK: it reads the monitor and the status tokens it is handed, and
nothing else. Where it needs something api.py has, it carries its own
copy, whose comment names the twin, as status_tokens.py does with
pairing.py; what both ports need alike lives here once, for api to
import (escaped_for_console). See docs/companion-services.md, "The
status listener".
"""

from __future__ import annotations

import errno
import http.server
import ipaddress
import json
import os
import threading
import urllib.parse
from dataclasses import dataclass

from . import relayed_requests, status_alerts

#: How long a listener that could not bind waits before trying again.
LISTENER_RETRY_SECONDS = 30

#: The longest allow-list accepted. A bound: a list longer than this is
#: not "the companions", it is a network.
MAX_ALLOWED_CLIENTS = 16

#: Refused client addresses printed, once each, before a single line
#: says that further ones are not printed: a scan of the port must not
#: flood the console.
MAX_NOTED_REFUSED_CLIENTS = 32

#: http.server's socket timeout for one request on the listener. There
#: are no uploads here, so it is shorter than the main port's 60.
LISTENER_REQUEST_TIMEOUT_SECONDS = 30

#: A refused request's body is read and dropped when it is this small,
#: so Windows does not reset the socket before the refusal arrives (the
#: reason is api._ApiRequestHandler._drain_request_body's); a larger
#: one is not read at all.
MAX_DRAINED_BODY_BYTES = 64 * 1024

#: The most connections the listener serves at once. A companion
#: polls three routes over one or two connections; the bound keeps even
#: a misbehaving client on the allow-list (one that opens connections
#: and sends a byte just before each timeout) from holding a thread per
#: connection without limit. A connection past it is closed at once,
#: with no byte sent.
MAX_OPEN_CONNECTIONS = 16

#: How long stop() waits for each of the listener's threads to end.
STOP_JOIN_SECONDS = 5

#: The only paths the listener serves: exactly api._STATUS_TOKEN_ROUTES'
#: (a test holds the two together).
LISTENER_ROUTES = ("/api/capacity", "/api/health", "/api/alerts")

#: The networks the listener may bind to and let clients in from. All
#: IPv4; everything else is refused, and these on purpose:
#: 100.64.0.0/10 (RFC 6598) is a carrier-grade NAT space other
#: customers share, or a mesh VPN's (Tailscale gives every device on a
#: tailnet an address there, phones away from home included), so
#: allowing it would let something away from home in; IPv6, all of it,
#: because Tailscale's own IPv6 addresses (fd7a:115c:a1e0::/48) sit
#: inside the unique-local fc00::/7 that looks like the private
#: analogue, link-local needs a scope id, and every home device and
#: Docker's default networks have IPv4 anyway; 0.0.0.0/8, the
#: documentation, benchmarking, multicast and broadcast ranges, none of
#: them private.
PRIVATE_IPV4_NETWORKS = (
    # Loopback: this PC only.
    ipaddress.IPv4Network("127.0.0.0/8"),
    # RFC 1918: home and office networks, and Docker's bridge networks
    # (172.17.0.0/16 and up).
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    # IPv4 link-local: never routed past one link (a direct cable to the
    # companion's machine).
    ipaddress.IPv4Network("169.254.0.0/16"),
)

#: The ranges as the refusals name them.
_PRIVATE_RANGES_TEXT = (
    "loopback 127.0.0.0/8, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, or "
    "link-local 169.254.0.0/16")

#: The state's reason between the agent reading its settings and the
#: listener's first try (start_status_listener runs once the monitor
#: has started).
NOT_STARTED_YET_REASON = "the agent has not started the status listener yet"

#: The state's reason once stop() has run: the agent is stopping.
STOPPED_REASON = "the status listener was stopped"

_NOT_STARTED = ", so the status listener did not start"
_STAYS_OFF = ", so the status listener stays off"

# Exact refusals, compared by the tests. None of them contains
# anything the client sent.
METHOD_NOT_ALLOWED_MESSAGE = (
    "the status listener answers GET only: /api/capacity, /api/health and "
    "/api/alerts, with an X-Status-Token")
ADMIN_TOKEN_REFUSED_MESSAGE = (
    "the status listener never accepts the X-Agent-Token or an "
    "X-Device-Token, not even beside a status token: it answers GET "
    "/api/capacity, /api/health and /api/alerts to an X-Status-Token "
    "alone. Keep the admin token off the companion's machine.")
URL_TOKEN_REFUSED_MESSAGE = (
    "a token is never accepted in the URL here: send the status token as "
    "the X-Status-Token header. A token written into a URL ends up in "
    "logs, so revoke that one and issue another.")
STATUS_TOKEN_MISSING_MESSAGE = (
    "the status listener needs an X-Status-Token: issue one with the admin "
    "token on the agent's own PC (POST /api/status-tokens)")
# Word for word the main port's refusal of an unknown status token on a
# status route (api._ApiRequestHandler._status_refusal).
STATUS_TOKEN_REFUSED_MESSAGE = (
    "this X-Status-Token is not one this agent issued, or it was revoked "
    "-- issue a new one with the X-Agent-Token (POST /api/status-tokens)")
ROUTE_NOT_SERVED_MESSAGE = (
    "the status listener serves GET /api/capacity, /api/health and "
    "/api/alerts only")
# http.server's own refusals, before the listener sees a request: a
# malformed request line (400), an HTTP version it does not speak
# (505), a request line or header block too long (414, 431), or a
# method it has no handler for, such as TRACE or CONNECT (501). Also
# the listener's own 400 for a request target that is no URL
# (_StatusListenerHandler._split_target).
UNUSABLE_REQUEST_MESSAGE = (
    "the status listener could not use this request: it answers GET "
    "/api/capacity, /api/health and /api/alerts, with an X-Status-Token")

# The bind failures meaning "something already has this port", and
# "this PC does not have that address": errno everywhere, and on
# Windows the WSA codes run_agent.PORT_TAKEN_WINERRORS also names
# (10048 WSAEADDRINUSE, 10013 WSAEACCES for a port held exclusively or
# reserved by Windows) and 10049 WSAEADDRNOTAVAIL.
_PORT_TAKEN_ERRNOS = frozenset({errno.EADDRINUSE})
_PORT_TAKEN_WINERRORS = frozenset({10048, 10013})
_ADDRESS_MISSING_ERRNOS = frozenset({errno.EADDRNOTAVAIL})
_ADDRESS_MISSING_WINERRORS = frozenset({10049})

# The characters that end a logged request target's path: the query, a
# fragment, path parameters, anything %-escaped, and the space between
# the words of a target that is more than one word. The console prints
# none of what follows the first of them (_target_for_console).
_PAST_THE_PATH_CHARACTERS = "?#;% "

# The methods the console prints by name: RFC 9110's eight and PATCH.
# Any other first word of a request line is whatever the client put in
# the method's place, and is printed as _REDACTED.
_METHOD_WORDS = frozenset({"GET", "HEAD", "POST", "PUT", "DELETE",
                           "CONNECT", "OPTIONS", "TRACE", "PATCH"})

# The last words of a request line the console prints: "HTTP/" and a
# one-digit version, as every client sends. Anything else there is
# whatever the client put in the version's place, and is not printed.
_HTTP_VERSION_WORDS = frozenset(
    f"HTTP/{major}.{minor}" for major in range(10) for minor in range(10))

# What the console prints in place of anything a client sent that is
# not a word it already knows.
_REDACTED = "<redacted>"

# Control characters, as http.server's own log_message escapes them
# (BaseHTTPRequestHandler._control_char_table, Python 3.12 and later):
# a request line is whatever the client sent, and an escape sequence
# printed raw would drive the operator's terminal. Written out here
# because that table is private to http.server and absent before 3.12.
# Used through escaped_for_console, by api.py's access log as well.
_CONTROL_CHARACTERS_ESCAPED = {
    character_code: f"\\x{character_code:02x}"
    for character_code in [*range(0x20), *range(0x7f, 0xa0)]}
_CONTROL_CHARACTERS_ESCAPED[ord("\\")] = "\\\\"


class StatusListenerSettingsError(ValueError):
    """
    status_listener in config.json cannot be used; the message says
    which key and why. Never retried: a settings problem does not go
    away by waiting.
    """


@dataclass(frozen=True)
class ListenerSettings:
    """The listener's settings, checked: what it binds and who it lets
    in."""

    bind_address: str
    port: int
    allowed_networks: tuple[ipaddress.IPv4Network, ...]


def escaped_for_console(text: str) -> str:
    """
    `text` with every control character written as \\xNN and every
    backslash doubled, so a line built from what a client sent cannot
    drive the terminal of the console testers copy from.

    The one definition, for both ports: api.py's access log prints
    through it too. api imports this module, and this module never
    imports api, so it lives here. Until 2026-12-10 only the listener
    escaped, and the main port printed a request line's escape
    sequences raw (found in review).
    """
    return text.translate(_CONTROL_CHARACTERS_ESCAPED)


def _request_line_for_console(request_line: str) -> str:
    """
    `request_line` as the listener's console prints it: in words the
    console already knows, and _REDACTED for everything else. The
    method is printed when it is one of _METHOD_WORDS, the last word
    when it is one of _HTTP_VERSION_WORDS, and the target as far as
    _target_for_console allows: one of the three routes, or nothing.

    The listener reads no query but ?all=, so its console needs none
    of it. Until 2026-12-10 this scrubbed by parameter name, as api.py
    does (_ApiRequestHandler._SECRET_IN_URL), and missed an escaped
    name: ?status%5Ftoken= was refused with a 401 while its whole token
    was printed. Then a pattern ended its cut at the first double quote
    or whitespace in the target, so a token after one was printed whole
    again (found in the final review). Then the line was cut at its
    first ?, #, ; or %, so a token anywhere else was printed whole:
    after & typed for ?, as a path segment, or as a word of its own
    before the version, which http.server answers with a 400 (found in
    the final review's second round). So nothing a client sends is
    printed unless it is a word the console already has, and no token
    can be one. The words are split as http.server splits them, at any
    whitespace.
    """
    request_words = request_line.split()
    if not request_words:
        return ""
    method_word, *other_words = request_words
    version_shown = ""
    if other_words and other_words[-1] in _HTTP_VERSION_WORDS:
        version_shown = f" {other_words.pop()}"
    method_shown = (method_word if method_word in _METHOD_WORDS
                    else _REDACTED)
    if not other_words:
        return f"{method_shown}{version_shown}"
    target_shown = _target_for_console(" ".join(other_words))
    return f"{method_shown} {target_shown}{version_shown}"


def _target_for_console(request_target: str) -> str:
    """
    `request_target` up to the end of its path, with _REDACTED for
    whatever follows, when that path, trailing slashes aside, is one of
    LISTENER_ROUTES; any other target is _REDACTED whole. So
    /api/alerts?all=1 is printed as /api/alerts?<redacted>, while
    /api/capacity/<a token> and /api/capacity&status_token=<a token>
    are printed as <redacted>: what the console prints of a target is
    one of the three routes, slashes, and the one character that ended
    the path.

    The path is the raw target's, not the one urlsplit reads for the
    listener's routing: in an absolute URL that one comes after a host
    and any user:password@, which would be printed with it. So a target
    in that form is printed as <redacted>, whatever the listener made
    of it.
    """
    cut_positions = [request_target.find(character)
                     for character in _PAST_THE_PATH_CHARACTERS]
    path_length = min((position for position in cut_positions
                       if position >= 0), default=len(request_target))
    if request_target[:path_length].rstrip("/") not in LISTENER_ROUTES:
        return _REDACTED
    if path_length == len(request_target):
        return request_target
    return f"{request_target[:path_length + 1]}{_REDACTED}"


def _print_line(text: str) -> None:
    """
    One console line, marked as the listener's. It never raises.

    verify_request prints through here on serve_forever's own thread,
    and socketserver does not guard verify_request: until 2026-12-10 a
    console that failed (a closed pipe, a full disk, a closed file)
    raised there and ended serve_forever, leaving the port bound and
    GET /api/status-tokens saying listening: true while no connection
    was answered again (found in review). A line that cannot be
    printed is dropped: nothing the listener answers depends on it.
    """
    try:
        print(f"[status-listener] {text}", flush=True)
    except (OSError, ValueError):
        # OSError: a closed pipe or a full disk. ValueError: a closed
        # file, or text the console's encoding cannot hold.
        pass


def _listener_block(config: dict) -> dict:
    """config's status_listener block, or {} when it is missing or is
    not a block of settings."""
    listener_block = config.get("status_listener")
    return listener_block if isinstance(listener_block, dict) else {}


def _type_name(value) -> str:
    """What json.dumps writes for a value JSON has no form for."""
    return type(value).__name__


def _shown_value(value) -> str:
    """
    A value from config.json as a refusal shows it: JSON text, cut to
    64 characters. JSON-escaped, so a control character typed into
    config.json reaches the console as \\u001b, never as a byte that
    drives the terminal.
    """
    return json.dumps(value, default=_type_name)[:64]


def _config_text(value) -> str | None:
    """
    A configured value as GET /api/status-tokens reports it: text as
    text (escaped as _shown_value escapes it, without the quotes), any
    other value as _shown_value shows it, and None for nothing at all.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return json.dumps(value.strip())[1:-1][:64]
    return _shown_value(value)


def _display_network(network: ipaddress.IPv4Network) -> str:
    """"a.b.c.d" for one address, "a.b.c.d/nn" for a network."""
    if network.prefixlen == 32:
        return str(network.network_address)
    return str(network)


def is_private_ipv4_network(network) -> bool:
    """
    True when `network` (an IPv4Network) lies wholly inside one of
    PRIVATE_IPV4_NETWORKS: 10.0.0.0/7, wider than 10.0.0.0/8, is not.
    """
    if not isinstance(network, ipaddress.IPv4Network):
        return False
    return any(network.subnet_of(private_network)
               for private_network in PRIVATE_IPV4_NETWORKS)


def listener_switch(config: dict) -> tuple[bool, str | None]:
    """
    (whether the listener is switched on, and why it stays off when
    config.json says something other than true or false). Only a JSON
    true switches it on: a listener that opens a port must never come
    on by accident, through "yes", 1 or a typo.
    """
    listener_block = config.get("status_listener")
    if listener_block is None:
        return False, None
    if not isinstance(listener_block, dict):
        return False, (f"status_listener is {_shown_value(listener_block)}, "
                       f"not a block of settings{_STAYS_OFF}")
    enabled_value = listener_block.get("enabled", False)
    if enabled_value is True:
        return True, None
    if enabled_value is False:
        return False, None
    return False, (f"status_listener.enabled is {_shown_value(enabled_value)}"
                   f", neither true nor false{_STAYS_OFF}")


def read_listener_settings(config: dict) -> ListenerSettings:
    """
    The listener's settings from config, checked in the order bind,
    port, allowed_clients (bind first, so the own-address rule knows
    it). Raises StatusListenerSettingsError, naming the key and the
    reason, for the first one that cannot be used.
    """
    listener_block = _listener_block(config)
    bind_address = _checked_bind_address(listener_block.get("bind"))
    port = _checked_port(listener_block.get("port"), _agent_port(config))
    allowed_networks = _checked_allowed_networks(
        listener_block.get("allowed_clients"), bind_address)
    return ListenerSettings(bind_address, port, allowed_networks)


def _agent_port(config: dict) -> int | None:
    """
    agent.port as a whole number, or None when it is not one. Python's
    json reads Infinity, which int() refuses with OverflowError: until
    2026-12-10 a config.json saying "port": Infinity raised that from
    here, a traceback from the listener's settings even with the
    listener off (found in review).
    """
    agent_block = config.get("agent")
    if not isinstance(agent_block, dict):
        return None
    try:
        return int(agent_block.get("port"))
    except (TypeError, ValueError, OverflowError):
        return None


def _checked_bind_address(bind_value) -> str:
    """
    status_listener.bind as the one private IPv4 address to listen on.
    Never 0.0.0.0: the listener's reach is one network, not every
    adapter this PC has now or later, a VPN adapter that comes up
    later included.
    """
    shown = _shown_value(bind_value)
    try:
        bind_address = ipaddress.ip_address(bind_value.strip())
    except (AttributeError, ValueError):
        raise StatusListenerSettingsError(
            f"status_listener.bind must be one IPv4 address this PC has "
            f"(127.0.0.1, or its address on the companion's network), not "
            f"{shown}{_NOT_STARTED}") from None
    if bind_address.version == 6:
        raise StatusListenerSettingsError(
            f"status_listener.bind is {shown}, an IPv6 address; the status "
            f"listener takes IPv4 only{_NOT_STARTED}")
    if bind_address.is_unspecified:
        raise StatusListenerSettingsError(
            f"status_listener.bind is 0.0.0.0, every address this PC has; "
            f"it must name one: 127.0.0.1, or this PC's address on the "
            f"companion's network{_NOT_STARTED}")
    if not is_private_ipv4_network(ipaddress.ip_network(bind_address)):
        raise StatusListenerSettingsError(
            f"status_listener.bind is {shown}, which is not a private "
            f"address ({_PRIVATE_RANGES_TEXT}); the status listener never "
            f"listens where the internet routes{_NOT_STARTED}")
    return str(bind_address)


def _checked_port(port_value, agent_port: int | None) -> int:
    """
    status_listener.port: a whole number from 1 to 65535, and never
    agent.port, so a firewall rule for one port never opens the other
    and the console tells the two listeners apart. A JSON true is not
    a number here, though Python counts it as one.
    """
    is_whole_number = (isinstance(port_value, int)
                       and not isinstance(port_value, bool))
    if (is_whole_number and 1 <= port_value <= 65535
            and port_value != agent_port):
        return port_value
    raise StatusListenerSettingsError(
        f"status_listener.port must be a whole number from 1 to 65535 "
        f"other than agent.port ({agent_port}), not "
        f"{_shown_value(port_value)}{_NOT_STARTED}")


def _checked_allowed_networks(
        allowed_value, bind_address: str,
) -> tuple[ipaddress.IPv4Network, ...]:
    """
    status_listener.allowed_clients, each entry checked. An empty list
    is refused rather than read as "nobody", so a listener never runs
    that nobody can use, and never as "everybody".
    """
    if allowed_value is None or allowed_value == []:
        raise StatusListenerSettingsError(
            f"status_listener.allowed_clients is empty: list the address of "
            f"each companion that may read the Drobo's health{_NOT_STARTED}")
    if not isinstance(allowed_value, list):
        raise StatusListenerSettingsError(
            f"status_listener.allowed_clients must be a list of IPv4 "
            f"addresses or networks, each in quotes, not "
            f"{_shown_value(allowed_value)}{_NOT_STARTED}")
    if len(allowed_value) > MAX_ALLOWED_CLIENTS:
        raise StatusListenerSettingsError(
            f"status_listener.allowed_clients lists more than "
            f"{MAX_ALLOWED_CLIENTS} entries: list each companion's own "
            f"address{_NOT_STARTED}")
    return tuple(_checked_allowed_network(entry, bind_address)
                 for entry in allowed_value)


def _checked_allowed_network(entry,
                             bind_address: str) -> ipaddress.IPv4Network:
    """
    One allowed_clients entry, as a network: an IPv4 address or
    network inside the private ranges, and none of this PC's own
    addresses when the bind is not loopback
    (_refuse_this_pc_behind_a_network_bind says why).
    """
    shown = _shown_value(entry)
    if not isinstance(entry, str):
        raise StatusListenerSettingsError(
            f"status_listener.allowed_clients has {shown}, which is not an "
            f"IPv4 address or network (written a.b.c.d or a.b.c.d/nn)"
            f"{_NOT_STARTED}")
    network = _parsed_ipv4_network(entry.strip(), shown)
    if not is_private_ipv4_network(network):
        raise StatusListenerSettingsError(
            f"status_listener.allowed_clients has {shown}, which is not a "
            f"private address ({_PRIVATE_RANGES_TEXT}); the status listener "
            f"never lets in an address the internet routes, a carrier's "
            f"shared 100.64.0.0/10, or a VPN's{_NOT_STARTED}")
    _refuse_this_pc_behind_a_network_bind(network, shown, bind_address)
    return network


def _refuse_this_pc_behind_a_network_bind(
        network: ipaddress.IPv4Network, shown: str,
        bind_address: str) -> None:
    """
    With a bind that is not loopback, refuse an entry that lets this PC
    itself in: one that contains the listener's own address, or a
    loopback one. A tunnel or TCP relay running on this PC connects
    from the PC's own address, and on Linux any program here can also
    connect to that address from 127.0.0.1, so either entry would let
    such a relay in. Behind a loopback bind every client is on this PC
    anyway, and the rule cannot apply.
    """
    own_address = ipaddress.IPv4Address(bind_address)
    if own_address.is_loopback:
        return
    if own_address in network:
        raise StatusListenerSettingsError(
            f"status_listener.allowed_clients has {shown}, which includes "
            f"the listener's own address {bind_address}, the address a "
            f"tunnel or relay running on this PC would connect from (list "
            f"the companion's own address instead){_NOT_STARTED}")
    if network.network_address.is_loopback:
        raise StatusListenerSettingsError(
            f"status_listener.allowed_clients has {shown}, a loopback "
            f"address, but the listener binds {bind_address}: only a "
            f"program on this PC, a tunnel or relay included, could "
            f"connect from it (list the companion's own address "
            f"instead){_NOT_STARTED}")


def _parsed_ipv4_network(entry_text: str,
                         shown: str) -> ipaddress.IPv4Network:
    """
    One entry's text as an IPv4 network, refusing an address with a
    port, IPv6, a network written with host bits set, and anything that
    is not an address, each with its own sentence.
    """
    try:
        loosely_read = ipaddress.ip_network(entry_text, strict=False)
    except ValueError:
        raise StatusListenerSettingsError(
            _unreadable_entry_sentence(entry_text, shown)) from None
    if loosely_read.version == 6:
        raise StatusListenerSettingsError(_ipv6_entry_sentence(shown))
    try:
        return ipaddress.ip_network(entry_text)
    except ValueError:
        # It parses loosely and not strictly: host bits are set. Read
        # loosely, "10.20.30.5/24" would quietly become the whole
        # 10.20.30.0/24, a wider allow-list than the owner wrote.
        raise StatusListenerSettingsError(
            f"status_listener.allowed_clients has {shown}, a network "
            f"written with host bits set: write the network's first "
            f"address, or the one address without /nn{_NOT_STARTED}"
        ) from None


def notes_on_allowed_clients(settings: ListenerSettings) -> list[str]:
    """
    Console notes, not refusals, about allowed_clients entries that are
    usable but probably not what the owner meant. Each is one line, and
    the listener starts all the same:

    - Behind a loopback bind, an entry that is not loopback: only
      programs on this PC can reach a loopback address, so a companion
      at that address never gets through. Not refused, because a port
      forward on this PC that keeps the client's address could still
      bring one.
    - Behind any bind, an entry wider than /24 that is not loopback: a
      VPN server at home (on a router, say) often gives devices away
      from home addresses inside such a range, the reason 100.64.0.0/10
      is refused. Not refused, because a Docker network is usually a
      /16 and its addresses are the ones a container connects from.
    """
    return [note for network in settings.allowed_networks
            for note in _notes_on_allowed_network(network,
                                                  settings.bind_address)]


def _notes_on_allowed_network(network: ipaddress.IPv4Network,
                              bind_address: str) -> list[str]:
    """notes_on_allowed_clients' notes on one entry."""
    if network.network_address.is_loopback:
        return []
    shown = _display_network(network)
    notes = []
    if ipaddress.IPv4Address(bind_address).is_loopback:
        notes.append(
            f"note: status_listener.allowed_clients has {shown}, but the "
            f"listener binds {bind_address}, which only programs on this "
            f"PC can reach; for a companion on another machine, set bind "
            f"to this PC's address on its network")
    if network.prefixlen < 24:
        notes.append(
            f"note: status_listener.allowed_clients has {shown}, "
            f"{network.num_addresses} addresses; a VPN server at home "
            f"often gives devices away from home addresses in such a "
            f"range, so list each companion's own address if you can")
    return notes


def _ipv6_entry_sentence(shown: str) -> str:
    """The refusal of an allowed_clients entry that is IPv6."""
    return (f"status_listener.allowed_clients has {shown}, an IPv6 "
            f"address; the status listener takes IPv4 only{_NOT_STARTED}")


def _unreadable_entry_sentence(entry_text: str, shown: str) -> str:
    """
    Why an allowed_clients entry that is no network at all was refused.
    An IPv4 address with a port ("10.20.30.20:7421") is a likely slip
    and is told so; until 2026-12-10 every entry holding a colon was
    called IPv6, which sent its owner looking for the wrong mistake.
    Any other colon is IPv6 that Python cannot read as a network (one
    with a scope, "fe80::1%eth0").
    """
    address_text, colon, _port_text = entry_text.rpartition(":")
    if colon and _is_ipv4_address_text(address_text):
        return (f"status_listener.allowed_clients has {shown}, an address "
                f"with a port: write the address alone (the port the "
                f"listener answers on is status_listener.port)"
                f"{_NOT_STARTED}")
    if ":" in entry_text:
        return _ipv6_entry_sentence(shown)
    return (f"status_listener.allowed_clients has {shown}, which is not an "
            f"IPv4 address or network (written a.b.c.d or a.b.c.d/nn)"
            f"{_NOT_STARTED}")


def _is_ipv4_address_text(text: str) -> bool:
    """True when `text` is one IPv4 address, written as such."""
    try:
        ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return True


def _seconds_text(seconds: float) -> str:
    """A retry interval as a sentence shows it: 30, or 0.2."""
    if float(seconds).is_integer():
        return str(int(seconds))
    return f"{seconds:.1f}"


def why_listening_failed(bind_error: OSError, settings: ListenerSettings,
                         retry_seconds: float) -> str:
    """The sentence for a bind that failed, with what happens next."""
    where = f"{settings.bind_address}:{settings.port}"
    retrying = f"trying again every {_seconds_text(retry_seconds)} seconds"
    windows_error = getattr(bind_error, "winerror", None)
    if (bind_error.errno in _PORT_TAKEN_ERRNOS
            or windows_error in _PORT_TAKEN_WINERRORS):
        return (f"could not listen on {where}: another program is using "
                f"that port ({retrying})")
    if (bind_error.errno in _ADDRESS_MISSING_ERRNOS
            or windows_error in _ADDRESS_MISSING_WINERRORS):
        return (f"could not listen on {where}: this PC does not have the "
                f"address {settings.bind_address} right now ({retrying}; a "
                f"DHCP reservation keeps a PC's address from changing)")
    detail = bind_error.strerror or type(bind_error).__name__
    return f"could not listen on {where} ({detail}) ({retrying})"


class ListenerState:
    """
    What the listener is doing, for GET /api/status-tokens to report,
    so an admin can see why a companion cannot connect without reading
    the console. Written by StatusListener, read by api.py, both under
    one lock. Never holds a token or a digest.
    """

    def __init__(self, enabled: bool = False, bind: str | None = None,
                 port: int | None = None, allowed_clients=(),
                 not_listening_reason: str | None = None):
        self._lock = threading.Lock()
        self._enabled = enabled
        self._listening = False
        self._bind = bind
        self._port = port
        self._allowed_clients = list(allowed_clients)
        self._not_listening_reason = not_listening_reason

    @classmethod
    def from_config(cls, config: dict) -> "ListenerState":
        """
        The state before the listener has tried to start: switched on
        or not, and the settings as configured, normalised when they
        can be used. A missing block reads as off.
        """
        enabled, switch_problem = listener_switch(config)
        try:
            settings = read_listener_settings(config)
        except StatusListenerSettingsError as exc:
            return cls(enabled=enabled,
                       **_configured_settings(_listener_block(config)),
                       not_listening_reason=(str(exc) if enabled
                                             else switch_problem))
        return cls(enabled=enabled, bind=settings.bind_address,
                   port=settings.port,
                   allowed_clients=[_display_network(network) for network
                                    in settings.allowed_networks],
                   not_listening_reason=(NOT_STARTED_YET_REASON if enabled
                                         else switch_problem))

    def mark_listening(self, settings: ListenerSettings) -> None:
        """The listener is serving now, with these settings."""
        with self._lock:
            self._listening = True
            self._bind = settings.bind_address
            self._port = settings.port
            self._allowed_clients = [_display_network(network) for network
                                     in settings.allowed_networks]
            self._not_listening_reason = None

    def mark_not_listening(self, reason: str) -> None:
        """The listener is not serving, for this reason."""
        with self._lock:
            self._listening = False
            self._not_listening_reason = reason

    def as_dict(self) -> dict:
        """
        The state as GET /api/status-tokens answers it. The six keys are
        named in docs/companion-services.md and never renamed.
        """
        with self._lock:
            return {"enabled": self._enabled,
                    "listening": self._listening,
                    "bind": self._bind,
                    "port": self._port,
                    "allowed_clients": list(self._allowed_clients),
                    "not_listening_reason": self._not_listening_reason}


def _configured_settings(listener_block: dict) -> dict:
    """
    bind, port and allowed_clients as configured, for settings that
    cannot be used: each made safe to show, the allow-list at most
    MAX_ALLOWED_CLIENTS entries, each normalised where it can be.
    """
    port_value = listener_block.get("port")
    allowed_value = listener_block.get("allowed_clients")
    if not isinstance(allowed_value, list):
        allowed_value = []
    return {
        "bind": _config_text(listener_block.get("bind")),
        "port": (port_value if isinstance(port_value, int)
                 and not isinstance(port_value, bool) else None),
        "allowed_clients": [_listed_client_text(entry) for entry
                            in allowed_value[:MAX_ALLOWED_CLIENTS]],
    }


def _listed_client_text(entry) -> str:
    """One configured allowed_clients entry as the state lists it."""
    if not isinstance(entry, str):
        return _shown_value(entry)
    try:
        network = ipaddress.ip_network(entry.strip())
    except ValueError:
        return _config_text(entry)
    if network.version != 4:
        return _config_text(entry)
    return _display_network(network)


def _is_allowed_client(client_host: str, allowed_networks) -> bool:
    """True when `client_host` is an IPv4 address on the allow-list."""
    try:
        client_address = ipaddress.IPv4Address(client_host)
    except ValueError:
        return False
    return any(client_address in network for network in allowed_networks)


class StatusListenerServer(http.server.ThreadingHTTPServer):
    """
    The listener's HTTP server. The monitor, the status tokens and the
    settings are instance attributes, not class attributes as api's
    handler has them, so two listeners in one process (the tests) never
    share state.
    """

    # api.AgentHTTPServer says why: on Windows SO_REUSEADDR would let a
    # second socket listen beside the first, and SO_REUSEPORT is two
    # listeners on one port wherever it exists.
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False
    # Daemon threads, which server_close() does not wait for: stopping
    # the agent must not wait out a companion's idle keep-alive
    # connection (up to LISTENER_REQUEST_TIMEOUT_SECONDS). Each thread
    # ends with its connection.
    daemon_threads = True

    def __init__(self, settings: ListenerSettings, monitor,
                 issued_status_tokens):
        self.settings = settings
        self.monitor = monitor
        self.issued_status_tokens = issued_status_tokens
        self._refused_clients_lock = threading.Lock()
        self._noted_refused_clients: set[str] = set()
        self._refused_clients_limit_noted = False
        self._relayed_refusal_explained = False
        self._connection_slots = threading.BoundedSemaphore(
            MAX_OPEN_CONNECTIONS)
        self._connection_limit_noted = False
        super().__init__((settings.bind_address, settings.port),
                         _StatusListenerHandler)

    def verify_request(self, request, client_address) -> bool:
        """
        Whether this connection may be served at all: only a client on
        the allow-list. Anyone else is closed on before a byte of HTTP
        is read or sent (socketserver closes the socket when this says
        False), and the console names the address once, which is how
        the owner finds the address Docker connects from.
        """
        client_host = client_address[0] if client_address else ""
        if _is_allowed_client(client_host, self.settings.allowed_networks):
            return True
        self._note_refused_client(client_host)
        return False

    def process_request(self, request, client_address) -> None:
        """
        Serve an allowed connection on a thread of its own, unless
        MAX_OPEN_CONNECTIONS are open already: then it is closed at
        once, with no byte sent, and the console says so the first
        time.
        """
        if not self._connection_slots.acquire(blocking=False):
            self._note_connection_limit()
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            # No thread started, so nothing else gives the slot back.
            self._connection_slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        """One connection's thread; its slot is given back as it
        ends."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connection_slots.release()

    def _note_connection_limit(self) -> None:
        """The console's one line, per listener, about a connection
        closed because MAX_OPEN_CONNECTIONS were open already."""
        with self._refused_clients_lock:
            if self._connection_limit_noted:
                return
            self._connection_limit_noted = True
        _print_line(f"closed a connection at once: {MAX_OPEN_CONNECTIONS} "
                    f"are open already, and a companion needs one or two. "
                    f"Later ones closed for this reason are not printed.")

    def _note_refused_client(self, client_host: str) -> None:
        """Print a refused address once, and stop after
        MAX_NOTED_REFUSED_CLIENTS of them."""
        with self._refused_clients_lock:
            if client_host in self._noted_refused_clients:
                return
            if len(self._noted_refused_clients) >= MAX_NOTED_REFUSED_CLIENTS:
                self._note_refused_clients_limit()
                return
            self._noted_refused_clients.add(client_host)
        _print_line(f"refused a connection from {client_host}: it is not "
                    f"in status_listener.allowed_clients")

    def _note_refused_clients_limit(self) -> None:
        """The one line after the last refused address printed. Caller
        holds the lock."""
        if self._refused_clients_limit_noted:
            return
        self._refused_clients_limit_noted = True
        _print_line(f"refused connections from {MAX_NOTED_REFUSED_CLIENTS} "
                    f"addresses; further refused addresses are not printed")

    def explain_relayed_refusal_once(self, header_label: str) -> None:
        """
        The console's one line, per listener, about a relayed request;
        later ones show only as 403 lines in the access log.
        """
        with self._refused_clients_lock:
            if self._relayed_refusal_explained:
                return
            self._relayed_refusal_explained = True
        _print_line(f"refused a request that came through a proxy or "
                    f"tunnel (the {header_label} header): the agent must "
                    f"never be published through one. Later refusals show "
                    f"only as 403 lines.")


class _StatusListenerHandler(http.server.BaseHTTPRequestHandler):
    """
    One request on the status listener: refuse it, in a fixed order,
    unless it is a GET of one of LISTENER_ROUTES with a status token
    this agent issued and nothing else that a companion must not send.
    """

    # No version in the Server header: the listener says what it is,
    # and nothing about which agent or Python is behind it.
    server_version = "DroboAgentStatus"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = LISTENER_REQUEST_TIMEOUT_SECONDS

    def version_string(self) -> str:
        """The Server header: the listener's name alone (http.server
        would add a space and sys_version after it)."""
        return self.server_version

    def do_GET(self) -> None:  # noqa: N802 - required name
        """
        Answer a GET, in this order: a header block that did not parse
        (400) or a multipart/* or message/* one (415), a relayed request
        (403), a target that is no URL (400), the admin or a phone's
        token (401, even beside a good status token), a token in the
        URL (401), no or an unknown status token (401), then the route
        (404 for every path but three). The token is checked before the
        path, so a client without one learns nothing about which paths
        exist; a good token on a wrong path still counts as the token
        being used.

        Every refusal before the token closes the connection. Left
        open, a body sent with the refused request was read as the next
        request: a relay could hide a status read in a relayed GET's
        body and have it answered (found in review, 2026-12-10). A small
        body is read and dropped first, as the main port does before
        such a refusal (_drain_small_body says why).
        """
        refusal = self._refusal_before_token()
        if refusal is not None:
            self._drain_small_body()
            return self._send_json(*refusal, closing=True)
        presented_token = self.headers.get("X-Status-Token", "")
        if not presented_token:
            return self._send_json({"error": STATUS_TOKEN_MISSING_MESSAGE},
                                   401)
        if self.server.issued_status_tokens.token_id_for(
                presented_token) is None:
            return self._send_json({"error": STATUS_TOKEN_REFUSED_MESSAGE},
                                   401)
        return self._serve_route()

    def _refusal_before_token(self) -> tuple[dict, int] | None:
        """(answer, status) for a GET refused before its token is
        looked at, or None."""
        header_block_refusal = self._refusal_of_header_block()
        if header_block_refusal is not None:
            return header_block_refusal
        if self._split_target() is None:
            return {"error": UNUSABLE_REQUEST_MESSAGE}, 400
        if "X-Agent-Token" in self.headers or "X-Device-Token" in self.headers:
            return {"error": ADMIN_TOKEN_REFUSED_MESSAGE}, 401
        if self._url_carries_a_token():
            return {"error": URL_TOKEN_REFUSED_MESSAGE}, 401
        return None

    def _refusal_of_header_block(self) -> tuple[dict, int] | None:
        """
        (answer, status) for a request whose header block did not parse
        to its end (400), one of a multipart/* or message/* content
        type (415), or one a proxy or tunnel relayed (403), or None.
        The header block comes first: a relay's header after a line
        Python cannot read as a header is not a header at all to the
        relayed check (relayed_requests.header_block_refusal).
        """
        header_block_refusal = relayed_requests.header_block_refusal(
            self.headers)
        if header_block_refusal is not None:
            refusal_status, refusal_message = header_block_refusal
            return {"error": refusal_message}, refusal_status
        relayed_header = relayed_requests.relayed_header_label(self.headers)
        if relayed_header is not None:
            return self._relayed_refusal(relayed_header)
        return None

    def _relayed_refusal(self, header_label: str) -> tuple[dict, int]:
        """The 403 for a relayed request, explained once per
        listener."""
        self.server.explain_relayed_refusal_once(header_label)
        return ({"error": relayed_requests.relayed_refusal_message(
                    header_label),
                 "reason": relayed_requests.RELAYED_REQUEST_REASON}, 403)

    def _split_target(self) -> tuple[str, dict] | None:
        """
        (the path without a trailing slash, the query's parameters), or
        None for a target that cannot be read as a URL at all: urlsplit
        raises ValueError for one such as http://[::1/api/capacity, a
        bracket with no partner. Until 2026-12-10 that ValueError ended
        the handler's thread, so the client got no answer at all and
        the console a traceback.
        """
        try:
            split_target = urllib.parse.urlsplit(self.path)
        except ValueError:
            return None
        query_params = urllib.parse.parse_qs(split_target.query,
                                             keep_blank_values=True)
        return split_target.path.rstrip("/") or "/", query_params

    def _url_carries_a_token(self) -> bool:
        """
        True when a query parameter's name ends in "token": refused
        rather than ignored, because a token in a URL lands in logs and
        history, and the owner should hear that the first time.
        """
        split_target = self._split_target()
        if split_target is None:
            return False
        _path, query_params = split_target
        return any(parameter_name.lower().endswith("token")
                   for parameter_name in query_params)

    def _serve_route(self) -> None:
        """
        The three reads, from the monitor's last poll, in memory: the
        same reads as the main port's handlers. Alerts always carry
        fixed sentences here (status_alerts.py). A target that is no
        URL never gets here: _refusal_before_token refused it.
        """
        path, query_params = self._split_target()
        monitor = self.server.monitor
        if path == "/api/capacity":
            return self._send_json(
                monitor.snapshot_dict().get("capacity", {}))
        if path == "/api/health":
            return self._send_json(
                monitor.snapshot_dict().get("pack_health", {}))
        if path == "/api/alerts":
            # The main port's rule for ?all= (api._serve_alerts).
            want_all = ((query_params.get("all") or ["0"])[0]
                        not in ("0", "", "false"))
            alerts = (monitor.all_alerts() if want_all
                      else monitor.active_alerts())
            return self._send_json(
                {"alerts": status_alerts.with_fixed_sentences(alerts)})
        return self._send_json({"error": ROUTE_NOT_SERVED_MESSAGE}, 404)

    def _answer_other_method(self) -> None:
        """
        Every method but GET: a relayed request is still told so (403),
        and a header block that did not parse (400) or is multipart/* or
        message/* (415); anything else is a 405. Each closes the
        connection. No route here takes a body, and OPTIONS failing is
        what keeps a browser's CORS preflight failing.
        """
        self._drain_small_body()
        header_block_refusal = self._refusal_of_header_block()
        if header_block_refusal is not None:
            return self._send_json(*header_block_refusal, closing=True)
        return self._send_json({"error": METHOD_NOT_ALLOWED_MESSAGE}, 405,
                               closing=True)

    # Every other method http.server dispatches by name: refused alike.
    do_POST = _answer_other_method  # noqa: N815 - http.server's name
    do_PUT = _answer_other_method  # noqa: N815 - http.server's name
    do_PATCH = _answer_other_method  # noqa: N815 - http.server's name
    do_DELETE = _answer_other_method  # noqa: N815 - http.server's name
    do_OPTIONS = _answer_other_method  # noqa: N815 - http.server's name
    do_HEAD = _answer_other_method  # noqa: N815 - http.server's name

    def _drain_small_body(self) -> None:
        """
        Read and drop a refused request's body when it is at most
        MAX_DRAINED_BODY_BYTES; a larger or unreadable one is left, and
        the connection closes after the answer either way. A socket
        closed with bytes still unread is reset rather than closed, and
        the client may then see a connection error instead of the
        refusal (api._ApiRequestHandler._drain_request_body's reason;
        until 2026-12-10 a refused GET's body was not read here).
        """
        try:
            body_size_bytes = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return
        if not 0 < body_size_bytes <= MAX_DRAINED_BODY_BYTES:
            return
        try:
            self.rfile.read(body_size_bytes)
        except OSError:
            pass  # the answer is a refusal regardless

    def _send_json(self, payload: dict, status: int = 200,
                   closing: bool = False) -> None:
        """
        Answer with `payload` as JSON: no-store, as the main port's
        answers are, and never an Access-Control-* header. A 405 also
        says Allow: GET. A HEAD gets the headers only.
        """
        body = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if status == 405:
            self.send_header("Allow", "GET")
        if closing:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None) -> None:
        """
        http.server's own refusals, made before the listener sees a
        request (a malformed request line, a method with no handler such
        as TRACE or CONNECT, a header block too long): the listener's
        fixed JSON in their place. http.server's own page repeats the
        method or the request line the client sent, and every answer
        here is the listener's own words. The connection closes after
        it, as http.server closes it after its own. `message` and
        `explain` are the client's text and are not used.
        """
        self._send_json({"error": UNUSABLE_REQUEST_MESSAGE}, code,
                        closing=True)

    def log_request(self, code="-", size="-") -> None:
        """
        The access-log line for one answer, except a 200: every 200 here
        is a companion's status read, and a companion polls (the main
        port's reason, api._ApiRequestHandler.log_request). Refusals
        are printed, in http.server's own form, with the request line
        in words the console already knows (_request_line_for_console):
        this is the one place a request line reaches the console, so no
        token sent in one does, wherever in it the token sits.
        """
        if isinstance(code, int):
            code = int(code)
        if str(code) == "200":
            return
        # getattr: http.server sets requestline only once it starts on
        # a request, and a log line must never raise for want of one.
        request_line = getattr(self, "requestline", "")
        self.log_message('"%s" %s %s',
                         _request_line_for_console(request_line),
                         str(code), str(size))

    def log_message(self, message_format: str, *args) -> None:
        """
        Every line the listener's handler prints: marked as the
        listener's, with any control character escaped, because a
        request line is whatever the client sent. log_request has put
        the request line in words the console knows before it gets
        here.
        """
        line = escaped_for_console(message_format % args)
        _print_line(f"{self.address_string()} {line}")


class StatusListener:
    """
    One listener: bound now if it can be, and otherwise tried again
    every retry_seconds until it is, or until stop().
    """

    def __init__(self, settings: ListenerSettings, state: ListenerState,
                 monitor, issued_status_tokens,
                 retry_seconds: float = LISTENER_RETRY_SECONDS):
        self.settings = settings
        self.state = state
        self.monitor = monitor
        self.issued_status_tokens = issued_status_tokens
        self.retry_seconds = retry_seconds
        self._stop_requested = threading.Event()
        self._server_lock = threading.Lock()
        self._server: StatusListenerServer | None = None
        self._serve_thread: threading.Thread | None = None
        self._retry_thread: threading.Thread | None = None
        self._last_failure: str | None = None

    def _listening_line(self) -> str:
        """The console's line for a listener that is serving."""
        return (f"listening on {self.settings.bind_address}:"
                f"{self.settings.port} for "
                f"{len(self.settings.allowed_networks)} allowed client "
                f"address(es); it answers GET /api/capacity, /api/health "
                f"and /api/alerts to a status token only")

    def start(self) -> None:
        """
        One bind attempt now, so its console line comes in a known
        order; when it fails, the reason, and a thread that tries again.
        """
        if self._try_to_listen():
            _print_line(self._listening_line())
            return
        _print_line(f"not listening: {self._last_failure}")
        self._retry_thread = threading.Thread(
            target=self._keep_trying, name="status-listener-retry",
            daemon=True)
        self._retry_thread.start()

    def _try_to_listen(self) -> bool:
        """Bind and start serving; False, with the reason kept in the
        state, when the bind fails or stop() came first."""
        try:
            server = StatusListenerServer(self.settings, self.monitor,
                                          self.issued_status_tokens)
        except OSError as bind_error:
            self._last_failure = why_listening_failed(
                bind_error, self.settings, self.retry_seconds)
            self.state.mark_not_listening(self._last_failure)
            return False
        with self._server_lock:
            if self._stop_requested.is_set():
                server.server_close()
                return False
            self._server = server
            self._serve_thread = threading.Thread(
                target=server.serve_forever, name="status-listener",
                daemon=True)
            self._serve_thread.start()
        self.state.mark_listening(self.settings)
        return True

    def _keep_trying(self) -> None:
        """
        Every retry_seconds until listening or stopped. Prints only
        when the reason changes, and once on success, so a PC whose
        address is missing for an hour does not fill the console.
        """
        printed_reason = self._last_failure
        tries = 1
        while not self._stop_requested.wait(self.retry_seconds):
            tries += 1
            if self._try_to_listen():
                _print_line(f"{self._listening_line()} (after {tries} "
                            f"tries)")
                return
            if self._last_failure != printed_reason:
                printed_reason = self._last_failure
                _print_line(f"not listening: {printed_reason}")

    def stop(self) -> None:
        """
        Stop retrying, stop serving and close the socket, then wait a
        little for the threads. shutdown() runs here while serve_forever
        runs on its own thread, so it cannot deadlock.
        """
        self._stop_requested.set()
        with self._server_lock:
            server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        for thread in (self._retry_thread, self._serve_thread):
            if thread is not None:
                thread.join(timeout=STOP_JOIN_SECONDS)
        self.state.mark_not_listening(STOPPED_REASON)


def _warn_if_agent_on_the_network(config: dict) -> None:
    """
    A warning, not a refusal, when the whole agent is on the network
    as well: a phone may still need agent.bind off loopback, but a
    companion never does. Until 2026-12-10 only 0.0.0.0 was warned
    about, though a LAN address puts the admin routes on that network
    just the same (found in review).
    """
    agent_block = config.get("agent")
    if not isinstance(agent_block, dict):
        return
    bind_value = agent_block.get("bind")
    if not _agent_bind_reaches_the_network(bind_value):
        return
    shown_bind = _config_text(bind_value) or '""'
    _print_line(f"agent.bind is {shown_bind}, so the whole agent, admin "
                f"routes included, is on the network as well; a companion "
                f"needs only this listener, so set agent.bind back to "
                f"127.0.0.1 unless a phone still needs it")


def _agent_bind_reaches_the_network(bind_value) -> bool:
    """
    True when agent.bind is not loopback: 0.0.0.0, "" (which Python
    binds as every address), an address on a network, or a host name
    other than localhost, which names this PC on a network. A value
    that is not text is left for the agent's own bind to refuse.
    """
    if not isinstance(bind_value, str):
        return False
    bind_text = bind_value.strip()
    if bind_text.lower() == "localhost":
        return False
    try:
        return not ipaddress.ip_address(bind_text).is_loopback
    except ValueError:
        return True


def start_status_listener(config: dict, monitor, issued_status_tokens,
                          listener_state: ListenerState,
                          retry_seconds: float = LISTENER_RETRY_SECONDS
                          ) -> StatusListener | None:
    """
    Start the listener when config switches it on: None when it is off
    or its settings are refused (the reason printed and kept in
    `listener_state`), and otherwise a StatusListener, listening or
    retrying. Only a settings refusal is caught here, and a failed bind
    inside StatusListener.start(): anything else is a bug and surfaces
    as one, as run_agent's other start-up code does.
    """
    enabled, switch_problem = listener_switch(config)
    if switch_problem is not None:
        listener_state.mark_not_listening(switch_problem)
        _print_line(f"not listening: {switch_problem}")
        return None
    if not enabled:
        return None
    _warn_if_agent_on_the_network(config)
    try:
        settings = read_listener_settings(config)
    except StatusListenerSettingsError as exc:
        listener_state.mark_not_listening(str(exc))
        _print_line(f"not listening: {exc}")
        return None
    for note in notes_on_allowed_clients(settings):
        _print_line(note)
    status_listener = StatusListener(settings, listener_state, monitor,
                                     issued_status_tokens, retry_seconds)
    status_listener.start()
    return status_listener

"""
Refusing requests that a reverse proxy or a tunnel relayed.

The agent must never be reachable from away (the project's rule: never
expose the Drobo or the agent to the internet). Its own defence is
where it listens: 127.0.0.1 by default, a private address at most. That
defence has one gap a misconfiguration walks straight through. A tunnel
client (cloudflared, ngrok, Tailscale serve or Funnel) or a reverse
proxy running on this same PC connects to the agent from 127.0.0.1, so
a request from anywhere in the world that came through it looks exactly
like one from this PC.

The one sign left is what such relays add to say who the real client
was: Forwarded, X-Forwarded-For and their relatives. A request that
carries any of them is refused (403) before any route runs, on the main
port and on the status listener alike, with a sentence saying the agent
must never be published through a proxy or tunnel. Presence is what
counts, whatever the value, an empty one included: no legitimate client
of the agent (the Windows app, a browser, the launchers, Docker
Desktop's port forwarding, urllib in the test suites) sends any of
these.

Two things keep the check from being walked around. The connection is
closed after every refusal: a relay that forwards a request body and
reuses its connection could otherwise carry a second request inside
the first one's body, and that second request, carrying no relay
header of its own, would be read next on the same connection and
reach a route. And a header block that did not parse to its end is
refused too (400, headers_are_malformed): Python's parser stops at the
first line it cannot read as a header, so a relay's header after such
a line would never be seen. Both found in review, 2026-12-10. So is a
multipart/* or message/* request (415, header_block_refusal), under
which the same parser can hide such a header with no sign at all.

It is a seat belt, not a lock. A reverse proxy configured to add none
of these headers (nginx's bare proxy_pass, HAProxy without
`option forwardfor`) or a raw TCP tunnel or port forward (ssh -R,
ngrok tcp, netsh portproxy, a router's port forward) adds nothing to
see. docs/companion-services.md says so, under "Relayed requests are
refused".

The Host header is deliberately not checked. The legitimate hosts are
many (127.0.0.1, localhost, host.docker.internal, this PC's LAN address,
its name, its .local name) and no list is right in every home; what a
Host check usually defends against, DNS rebinding, gains a rebinding
page nothing here, because every route that returns data needs a token
sent in a header the page cannot know; and a tunnel can rewrite Host
anyway, so it would not detect one.

Imports nothing of the agent's: both api.py and status_listener.py
use it, and a module that depends on neither can never pull one into
the other. From the standard library it takes email.errors alone, for
the classes of the defects the header parser records.
"""

from __future__ import annotations

import email.errors

#: Header (lower case) -> how a refusal names it. Each is added by a
#: reverse proxy, a CDN or a tunnel, and never by the Windows app, a
#: browser, Docker Desktop's port forwarding or urllib. The names come
#: from each product's published behaviour, not from a capture here: a
#: wrong name costs nothing (a header nobody sends), and a missed one
#: is covered by the prefixes below, and by Via where a product
#: follows RFC 9110.
RELAYED_HEADER_LABELS = {
    # RFC 7239; nginx, Caddy, Traefik and HAProxy when set to add it.
    "forwarded": "Forwarded",
    # RFC 9110 section 7.6.3: a proxy must add it. Squid, Varnish,
    # Apache's ProxyVia, Akamai, CloudFront.
    "via": "Via",
    # nginx configurations, Traefik.
    "x-real-ip": "X-Real-IP",
    # Cloudflare Enterprise, Akamai.
    "true-client-ip": "True-Client-IP",
    # Assorted load balancers.
    "x-client-ip": "X-Client-IP",
    # Rackspace and Riverbed load balancers.
    "x-cluster-client-ip": "X-Cluster-Client-IP",
    # Fastly.
    "fastly-client-ip": "Fastly-Client-IP",
    # RFC 8586; Cloudflare and other CDNs.
    "cdn-loop": "CDN-Loop",
    # Kubernetes ingress-nginx.
    "x-original-forwarded-for": "X-Original-Forwarded-For",
}

#: Prefix (lower case) -> label. A prefix catches the family's other
#: members (X-Forwarded-Prefix, CF-IPCountry ...) without a list that
#: is always one short.
RELAYED_HEADER_PREFIX_LABELS = {
    # For, Host, Proto, Port, Server, Prefix, Ssl: nginx, Caddy,
    # Traefik, HAProxy, Apache mod_proxy, IIS ARR, ngrok, cloudflared,
    # Tailscale serve, Go's ReverseProxy.
    "x-forwarded-": "X-Forwarded-*",
    # CF-Connecting-IP, CF-Ray, CF-Visitor, CF-IPCountry,
    # CF-Warp-Tag-Id: Cloudflare and cloudflared.
    "cf-": "CF-*",
    # Tailscale-User-Login, Tailscale-User-Name,
    # Tailscale-Funnel-Request: Tailscale serve and Funnel.
    "tailscale-": "Tailscale-*",
    # X-ARR-LOG-ID, X-ARR-SSL: IIS Application Request Routing, the
    # Windows reverse proxy.
    "x-arr-": "X-ARR-*",
}

#: The answer's "reason" for a refused relayed request, beside
#: "error". Named once and never renamed: a client may test for it, as
#: it may for "another_drobo".
RELAYED_REQUEST_REASON = "relayed_request"


#: The 400's "error" for a request whose header block did not parse to
#: its end. It names nothing the client sent.
MALFORMED_HEADERS_MESSAGE = (
    "refused: a header line in this request could not be read, so the "
    "agent cannot tell whether a proxy or tunnel relayed it. Send each "
    "header on one line as Name: value, with no space before the colon.")

#: The 415's "error" for a request whose Content-Type is multipart/* or
#: message/* (header_block_refusal says why). It names nothing the
#: client sent.
NESTED_CONTENT_TYPE_MESSAGE = (
    "refused: the agent takes no multipart/* or message/* request. Python "
    "reads what follows such a request's headers as a message or parts "
    "with headers of their own, where a header a proxy or tunnel added "
    "could hide. Send JSON, or no body at all.")

#: The defects Python's header parser records on the request itself
#: when it did not read a header block to its end, each for a line it
#: set aside: a line that is no header (it and every later line became
#: a body), a first line that continues a header before it, a mailbox
#: "From " line among the headers, and a line that starts with its
#: colon. A defect of any other kind is about a body, and an HTTP
#: request's body is never parsed as part of its headers.
_HEADER_BLOCK_DEFECTS = (
    email.errors.MissingHeaderBodySeparatorDefect,
    email.errors.FirstHeaderLineIsContinuationDefect,
    email.errors.MisplacedEnvelopeHeaderDefect,
    email.errors.InvalidHeaderDefect,
)

#: Content types whose "body" Python's header parser reads as a message
#: or as parts, each with headers of its own (_HEADER_BLOCK_DEFECTS'
#: parser; the main type, lower case).
_NESTED_CONTENT_MAINTYPES = ("multipart", "message")


def header_block_refusal(headers) -> tuple[int, str] | None:
    """
    (status, "error") for a request (an http.server message) whose
    header block no route may trust, or None when it can be read.

    A multipart/* or message/* request is a 415. Python's parser reads
    whatever follows the header block it found as a nested message or
    as parts, so a line that ends that block early hides every later
    header inside them, with no defect recorded on the request at all
    ("Foo: x" ended by CR, CR, LF ends it, and a relay's header after
    that line became a nested message's). No route takes either type.
    Until 2026-12-10 this was a 400 saying a header line could not be
    read, for a well-formed request: the parser records defects of its
    own for an empty multipart body, and keeps a message/* request's
    empty nested message as a payload, and both were read as a header
    block cut short.

    A header block that did not parse to its end is a 400
    (headers_are_malformed).
    """
    content_maintype = getattr(headers, "get_content_maintype", None)
    if (content_maintype is not None
            and content_maintype() in _NESTED_CONTENT_MAINTYPES):
        return 415, NESTED_CONTENT_TYPE_MESSAGE
    if headers_are_malformed(headers):
        return 400, MALFORMED_HEADERS_MESSAGE
    return None


def headers_are_malformed(headers) -> bool:
    """
    True when the header block of a request (an http.server message,
    of a content type that is not multipart/* or message/*) was not
    read to its end, or carries a header folded onto a second line.

    http.client reads the whole block, but the parser it hands the
    block to stops at the first line it cannot read as a header (a
    space before the colon, no colon at all, a name with a character
    no name may hold). It records a defect there and keeps every later
    line as a body, so those headers are not headers at all to
    relayed_header_label: a relay that passed such a line through and
    added its own header after it would get past the check. A line
    that only ends the block early ("Foo: x" ended by CR, CR, LF reads
    as a header and then an empty line) records no defect, but leaves
    the later lines as that body, so a body here is refused too.
    Nothing the agent serves sends such a line; the Windows app,
    browsers, curl, PowerShell and urllib never do.

    A folded header (a line that starts with a space or a tab carries
    on the header before it, "obs-fold") is refused as well: the
    parser joins it into that header's value, so a header written on
    it is not one, and RFC 9112 section 5.2 lets a server refuse it.
    """
    if any(isinstance(defect, _HEADER_BLOCK_DEFECTS)
           for defect in getattr(headers, "defects", ())):
        return True
    if _has_folded_header(headers):
        return True
    read_leftover_lines = getattr(headers, "get_payload", None)
    if read_leftover_lines is None:
        return False
    return bool(read_leftover_lines())


def _has_folded_header(headers) -> bool:
    """True when a header's value, as the parser kept it, runs onto a
    second line (the parser keeps the line break of a fold)."""
    read_raw_items = getattr(headers, "raw_items", None)
    if read_raw_items is None:
        return False
    return any("\n" in str(header_value) or "\r" in str(header_value)
               for _header_name, header_value in read_raw_items())


def relayed_header_label(headers) -> str | None:
    """
    The label of the first header in `headers` (an http.server
    message) that a relay adds, or None when there is none.

    Presence counts, whatever the value, even an empty one. The label
    is this module's own (RELAYED_HEADER_LABELS'), never the name as
    sent: a prefix match is a name the client chose, and echoing it
    would put whatever bytes it held into a console and a reply.
    """
    for header_name in headers.keys():
        header_label = _label_for_header_name(header_name)
        if header_label is not None:
            return header_label
    return None


def _label_for_header_name(header_name: str) -> str | None:
    """The label for one header name, or None when no relay adds it."""
    lower_name = header_name.strip().lower()
    exact_label = RELAYED_HEADER_LABELS.get(lower_name)
    if exact_label is not None:
        return exact_label
    for prefix, prefix_label in RELAYED_HEADER_PREFIX_LABELS.items():
        if lower_name.startswith(prefix):
            return prefix_label
    return None


def relayed_refusal_message(header_label: str) -> str:
    """The 403's "error": what was seen, and the rule it breaks."""
    return (
        f"refused: this request came through a proxy or tunnel (it "
        f"carries the {header_label} header). The Drobo agent must never "
        f"be published through a proxy or tunnel; connect to it directly, "
        f"from this PC or your own network (see "
        f"docs/companion-services.md).")

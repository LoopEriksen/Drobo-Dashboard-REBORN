"""
Read-only status tokens for companion services.

A companion service is another program on the owner's own machine or
network that reads the Drobo's health from the agent and never talks to
the Drobo itself. The first is the photo server of Drobo Pic REBORN,
the maintainer's separate photo project, private for now (2026-12-06).
It keeps photos on the Drobo as an ordinary share, and Drobo volumes
are thin provisioned, so the free space that share reports is not
real: it needs the agent's figures to warn before the pack is full and
to pause uploads while the pack rebuilds. It must not need the admin
token for that, which opens everything, deleting a share included.

So a companion gets a status token of its own:

  1. The admin issues it with POST /api/status-tokens (X-Agent-Token
     only). The token is in that one answer and nowhere else: this
     module keeps only its SHA-256.
  2. The companion sends it as X-Status-Token, in the header only,
     never in a URL. It opens three reads from the monitor's last poll
     and nothing else (api.py's _STATUS_TOKEN_ROUTES), so a companion
     can neither reach the Drobo nor change anything.
  3. POST /api/status-tokens/revoke ends it at once, touching neither
     the admin token, a phone's token, nor any other status token.

The tokens are kept in a JSON file beside the agent's config.json
(path_beside_config), never on a Drobo share, and that file is written
only when a token is issued or revoked. When a token was last used is
kept in memory only: a companion polling once a minute would otherwise
rewrite a file on the PC for ever, and a request made with a status
token is meant to change nothing at all, not even this file.

A sibling of pairing.py rather than a generalisation of it. pairing.py
is the phone credential store, with a pairing-code exchange and
wrong-claim counting this has no use for, and a security path that
works is not reshaped to save forty lines. The helpers that look alike
are written again here, each pointing at its pairing twin for the
reason, so either module can change without the other.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time

#: The file the status tokens are kept in, beside a config file named
#: config.json. Other config files get their own; see
#: path_beside_config.
STATUS_TOKENS_FILENAME = "status_tokens.json"

#: Random bytes in a status token: 256 bits, 43 characters once
#: base64url-encoded. Nobody guesses that, so a wrong token is never
#: counted against anyone: a lockout would only let a stranger on the
#: network lock the real companion out.
STATUS_TOKEN_BYTES = 32

#: Random bytes in the id a status token is listed and revoked by. Not
#: a secret: it only has to be unique among one agent's tokens.
TOKEN_ID_BYTES = 8

#: The most status tokens one agent keeps: one per companion, with room
#: to issue a new one before revoking the old. A bound, so a script in
#: a loop cannot grow the file, and every request's lookup stays a
#: handful of comparisons.
MAX_STATUS_TOKENS = 8

#: The longest token name kept. The list only has to say which
#: companion each token is for.
MAX_TOKEN_NAME_CHARACTERS = 64

#: What each status token is listed with, by GET /api/status-tokens.
LISTED_FIELDS = ("token_id", "token_name", "created_at", "last_used_at")

#: What is saved for each status token: the SHA-256 of the token, never
#: the token itself, and never last_used_at, which stays in memory.
SAVED_FIELDS = ("token_id", "token_name", "created_at", "token_sha256")

_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


class InvalidTokenNameError(ValueError):
    """
    A token name that is not printable text of 1 to
    MAX_TOKEN_NAME_CHARACTERS characters. Answered 400.
    """


class StatusTokenLimitError(Exception):
    """
    MAX_STATUS_TOKENS are issued already, so no other is until one is
    revoked. Answered 409.
    """


class StatusTokensNotSavedError(Exception):
    """
    The status-token file could not be written. The message says what
    that means for the token being issued or revoked. Answered 500.
    """


def path_beside_config(config_path: str) -> str:
    """
    Where the status tokens of the agent that runs on `config_path` are
    kept: the same folder, under a name that follows the config's own.
    config.json's are in status_tokens.json, config.mock.json's in
    status_tokens.mock.json, other.json's in status_tokens.other.json.

    One file per config file, for pairing.path_beside_config's reason:
    the simulator's config.mock.json sits in the same folder as the
    real config.json, and a token issued on the simulator must not open
    the real agent.
    """
    folder, config_name = os.path.split(os.path.abspath(config_path))
    config_stem = os.path.splitext(config_name)[0]
    if config_stem == "config":
        return os.path.join(folder, STATUS_TOKENS_FILENAME)
    variant = (config_stem[len("config."):]
               if config_stem.startswith("config.") else config_stem)
    return os.path.join(folder, f"status_tokens.{variant}.json")


def _sha256_hex(text: str) -> str:
    """
    The SHA-256 of `text`'s UTF-8 bytes, in hex. surrogatepass, for
    pairing._sha256_hex's reason: text that cannot be the token has to
    be refused like any other wrong text, never raise.
    """
    return hashlib.sha256(
        text.encode("utf-8", "surrogatepass")).hexdigest()


def _checked_token_name(token_name) -> str:
    """
    The token's name as it is kept: trimmed, and printable text of 1 to
    MAX_TOKEN_NAME_CHARACTERS characters, or InvalidTokenNameError.

    Refused rather than cut or cleaned, and printable, for
    pairing._checked_device_name's reasons: the list is what the owner
    revokes by, and a newline or a right-to-left override in a name
    could make one token read as another there. Two tokens may share a
    name: the id tells them apart, and issuing a new token under the
    old one's name before revoking the old is how one is replaced.
    """
    if not isinstance(token_name, str) or not token_name.strip():
        raise InvalidTokenNameError(
            "token_name is required: a name for the companion service "
            "this token is for, so the list can tell it from any other")
    trimmed_name = token_name.strip()
    if not trimmed_name.isprintable():
        raise InvalidTokenNameError("token_name must be printable text")
    if len(trimmed_name) > MAX_TOKEN_NAME_CHARACTERS:
        raise InvalidTokenNameError(
            f"token_name is longer than {MAX_TOKEN_NAME_CHARACTERS} "
            f"characters")
    return trimmed_name


def _is_token_record(record) -> bool:
    """
    Whether a saved entry has every saved field, each of its kind. A
    token_sha256 that is not 64 lowercase hex digits could never match,
    and is not compared at all.
    """
    if not isinstance(record, dict):
        return False
    return (isinstance(record.get("token_id"), str)
            and bool(record["token_id"])
            and isinstance(record.get("token_name"), str)
            and isinstance(record.get("created_at"), (int, float))
            and isinstance(record.get("token_sha256"), str)
            and _SHA256_HEX_RE.fullmatch(record["token_sha256"]) is not None)


def _failure_reason(exc: Exception) -> str:
    """
    What went wrong with the file, without its path, for
    pairing._failure_reason's reason: an OSError's own text names the
    full path, inside the user's profile folder in an installed copy,
    and this reaches the console a tester may paste into a public
    issue.
    """
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return str(exc) or type(exc).__name__


class StatusTokens:
    """
    The status tokens issued to companion services.

    Every method takes the lock: the API calls in from its request
    threads, and an issue, a revocation and a companion's reads can all
    arrive at once. Built with no path, as build_http_server does for
    the test suites that never issue one, it keeps the tokens in memory
    only, so a test can never write into a real agent's folder.
    """

    def __init__(self, path: str | None = None, clock=time.time):
        self.path = path
        self._clock = clock
        self._lock = threading.Lock()
        # token_id -> the saved record, SAVED_FIELDS.
        self._tokens: dict[str, dict] = {}
        # token_id -> when it was last used, in whole Unix seconds. In
        # memory only, by design: see the module docstring.
        self._last_used_at_by_id: dict[str, int] = {}
        self._load()

    # -- issuing and revoking ------------------------------------------

    def issue(self, token_name) -> dict:
        """
        Issue a status token: check its name, keep it, and return
        {"token_id", "token_name", "created_at", "status_token"} -- the
        one time the token exists anywhere but in the companion's own
        settings.

        Saved before it is returned, so no companion is handed a token
        that a restart would forget: when the save fails the token is
        dropped again and StatusTokensNotSavedError says so.
        """
        trimmed_name = _checked_token_name(token_name)
        with self._lock:
            if len(self._tokens) >= MAX_STATUS_TOKENS:
                raise StatusTokenLimitError(
                    f"{MAX_STATUS_TOKENS} status tokens are issued "
                    f"already, the most this agent keeps -- revoke one "
                    f"(POST /api/status-tokens/revoke) first")
            record, status_token = self._new_token_record(trimmed_name)
            self._tokens[record["token_id"]] = record
            try:
                self._save_locked()
            except OSError as exc:
                del self._tokens[record["token_id"]]
                raise StatusTokensNotSavedError(
                    f"no status token was issued: the list of status "
                    f"tokens could not be saved ({_failure_reason(exc)})"
                ) from exc
        return {"token_id": record["token_id"],
                "token_name": record["token_name"],
                "created_at": record["created_at"],
                "status_token": status_token}

    def _new_token_record(self, token_name: str) -> tuple[dict, str]:
        """
        A new status token's saved record, and the token. The record
        holds the token's SHA-256, never the token.
        """
        status_token = secrets.token_urlsafe(STATUS_TOKEN_BYTES)
        record = {"token_id": secrets.token_hex(TOKEN_ID_BYTES),
                  "token_name": token_name,
                  "created_at": int(self._clock()),
                  "token_sha256": _sha256_hex(status_token)}
        return record, status_token

    def revoke(self, token_id: str) -> bool:
        """
        Revoke one status token; False when none has that id. The token
        is refused from this call on.

        Removed before the save, not after it, for pairing.revoke's
        reason: a file that cannot be written cannot keep a revoked
        token working. A failed save does mean a restart before the next
        good one would bring the token back, and
        StatusTokensNotSavedError says so.
        """
        with self._lock:
            if self._tokens.pop(token_id, None) is None:
                return False
            self._last_used_at_by_id.pop(token_id, None)
            try:
                self._save_locked()
            except OSError as exc:
                raise StatusTokensNotSavedError(
                    f"the status token is refused from now on, but the "
                    f"list of status tokens could not be saved "
                    f"({_failure_reason(exc)}), so restarting the agent "
                    f"before it is saved would let that token back in"
                ) from exc
        return True

    def list_tokens(self) -> list[dict]:
        """
        Every status token, oldest first, with LISTED_FIELDS only:
        never the token's digest. last_used_at is None for a token not
        used since the agent started.
        """
        with self._lock:
            records = sorted(self._tokens.values(),
                             key=lambda record: record["created_at"])
            return [{"token_id": record["token_id"],
                     "token_name": record["token_name"],
                     "created_at": record["created_at"],
                     "last_used_at": self._last_used_at_by_id.get(
                         record["token_id"])}
                    for record in records]

    # -- a companion's token -------------------------------------------

    def token_id_for(self, presented_token: str) -> str | None:
        """
        The id of the status token `presented_token` is, or None. A
        match counts as the token being used: its last_used_at moves,
        in memory only, and nothing is saved.

        Digests are what get compared, so the comparison takes the same
        time whatever was sent and however long it was.
        """
        if not presented_token:
            return None
        presented_sha256 = _sha256_hex(presented_token)
        with self._lock:
            token_id = self._token_id_for_digest_locked(presented_sha256)
            if token_id is not None:
                self._last_used_at_by_id[token_id] = int(self._clock())
            return token_id

    def _token_id_for_digest_locked(
            self, presented_sha256: str) -> str | None:
        """
        The id of the token whose SHA-256 is `presented_sha256`, or
        None. Caller holds the lock.

        Compared with secrets.compare_digest, as ASCII bytes, against
        every record, without stopping at a match (unlike pairing's
        lookup): with at most MAX_STATUS_TOKENS records that costs
        nothing, and the time taken then says nothing about which
        record matched. Bytes, because compare_digest raises on two
        str arguments unless both are ASCII, and a raised exception in
        the gate is a dropped connection rather than a clean 401.
        """
        presented_digest_bytes = presented_sha256.encode("ascii")
        matching_token_id = None
        for record in self._tokens.values():
            if secrets.compare_digest(
                    presented_digest_bytes,
                    record["token_sha256"].encode("ascii")):
                matching_token_id = record["token_id"]
        return matching_token_id

    # -- the file ------------------------------------------------------

    def _load(self) -> None:
        """
        Read the saved tokens. No file means none is issued yet. A file
        that cannot be read is reported and read as no tokens, so a
        damaged file can lock a companion out but never let one in; the
        next token issued replaces it.
        """
        if self.path is None or not os.path.exists(self.path):
            return
        try:
            saved_records = self._read_saved_records()
        except (OSError, ValueError) as exc:
            print(f"[status-token] {os.path.basename(self.path)} could "
                  f"not be read ({_failure_reason(exc)}), so no status "
                  f"token is accepted until it is fixed; issuing a new "
                  f"one replaces it", flush=True)
            return
        for record in saved_records:
            if not _is_token_record(record):
                continue
            self._tokens[record["token_id"]] = {
                field: record[field] for field in SAVED_FIELDS}

    def _read_saved_records(self) -> list:
        """
        The saved file's list of tokens. Raises OSError, or ValueError
        for a file that is not JSON or not the shape _save_locked
        writes.
        """
        with open(self.path, encoding="utf-8") as tokens_file:
            saved = json.load(tokens_file)
        saved_records = (saved.get("status_tokens")
                         if isinstance(saved, dict) else None)
        if not isinstance(saved_records, list):
            raise ValueError("it holds no list of status tokens")
        return saved_records

    def _save_locked(self) -> None:
        """
        Write every token to self.path: a temporary file first, then
        os.replace, so a crash part-way leaves the last good list rather
        than half of one. Raises OSError. Caller holds the lock.
        """
        if self.path is None:
            return
        temporary_path = self.path + ".tmp"
        with open(temporary_path, "w", encoding="utf-8") as tokens_file:
            json.dump({"status_tokens": list(self._tokens.values())},
                      tokens_file, indent=2)
        os.replace(temporary_path, self.path)

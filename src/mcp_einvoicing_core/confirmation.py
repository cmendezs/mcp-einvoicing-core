"""Human-in-the-loop (HITL) confirmation gate for state-changing MCP tools.

Every SIGN, SUBMIT, and DELETE tool uses a two-call pattern:

1. **First call** (no ``confirmation_token``):
   The tool builds a human-readable summary and calls ``require_confirmation()``.
   This stores a pending entry keyed by a random token and returns::

       {
           "status": "awaiting_confirmation",
           "token": "<uuid>",
           "action": "<action_name>",
           "summary": "<human-readable description of what will happen>",
           "expires_in_seconds": 300,
       }

   The LLM must surface this to the user and wait for explicit approval.

2. **Second call** (with ``confirmation_token=<token>``):
   The same tool re-receives the original arguments plus the token.
   It calls ``is_confirmed()``, which validates the token and claims it in one
   atomic step, then executes the action and calls ``consume()``.

Single use
----------
A token authorises one execution. ``is_confirmed()`` returns ``True`` once per
token: a second call with the same token, including one running while the first
action is still in progress, gets ``awaiting_confirmation`` again. An action
that fails or is cancelled leaves the token claimed, so a retry needs a new
confirmation. Call ``release()`` only when the handler knows that nothing was
sent, signed or deleted, to let the same token be used again before it expires.

Binding a token to a call
-------------------------
Pass the same ``action`` and ``payload`` (the arguments that define what the
tool will do) to both ``is_confirmed()`` and ``pending_response()``. The token
then confirms that action with those arguments and nothing else: a different
tool, or any altered argument, gets ``awaiting_confirmation`` again with a new
token. Only a SHA-256 digest of the payload is kept in the store.

``is_confirmed(token)`` with no ``action`` is the unbound form kept for
backwards compatibility. It cannot tell which tool is asking, so it accepts
any live token that was issued without a payload. New and updated tools
should always pass ``action`` and ``payload``.

Configuration
-------------
``EINVOICING_DISABLE_HITL``
    Set to ``1`` / ``true`` / ``yes`` to bypass HITL for trusted local
    deployments or integration tests that call tools programmatically.
    **Never disable in production deployments serving external LLMs.**

Token TTL
---------
Tokens expire after ``ConfirmationStore.TOKEN_TTL_SECONDS`` (default 300 s).
Expired tokens are rejected and must be re-issued by repeating the first call.

Usage in a tool handler
-----------------------
    from mcp_einvoicing_core.confirmation import ConfirmationGate

    async def handle_submit_invoice(xml_content: str, confirmation_token: str | None = None):
        gate = ConfirmationGate.get_default()
        action = "submit_invoice_to_ksef"
        payload = {"xml_content": xml_content}
        if not gate.is_confirmed(confirmation_token, action=action, payload=payload):
            return gate.pending_response(
                action=action,
                summary=f"Submit FA(3) invoice to KSeF ({len(xml_content)} bytes)",
                token=confirmation_token,
                payload=payload,
            )
        # token was valid and is now claimed: execute the action
        result = await _do_submit(xml_content)
        gate.consume(confirmation_token)
        return result
"""

from __future__ import annotations

import datetime
import enum
import hashlib
import json
import logging
import os
import secrets
import threading
import time
import uuid
from collections.abc import Mapping
from decimal import Decimal
from pathlib import PurePath
from typing import Any

from pydantic import BaseModel, SecretBytes, SecretStr

logger = logging.getLogger(__name__)

_HITL_DISABLED: bool = os.environ.get("EINVOICING_DISABLE_HITL", "").strip() in {
    "1",
    "true",
    "yes",
}


def _canonical(value: Any) -> Any:
    """Return a JSON-serialisable form of *value* that keeps types distinct.

    Containers and non-JSON scalars are wrapped in a tagged list, so that for
    example ``Decimal("1")``, ``"1"`` and ``1`` all produce different digests.

    Raises:
        TypeError: *value* has no stable representation.
    """
    if isinstance(value, enum.Enum):
        return ["enum", type(value).__name__, _canonical(value.value)]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        items = [[_canonical(k), _canonical(v)] for k, v in value.items()]
        return ["map", sorted(items, key=json.dumps)]
    if isinstance(value, (list, tuple)):
        return ["seq", [_canonical(v) for v in value]]
    if isinstance(value, (set, frozenset)):
        return ["set", sorted((_canonical(v) for v in value), key=json.dumps)]
    if isinstance(value, (bytes, bytearray)):
        return ["bytes", value.hex()]
    if isinstance(value, (SecretStr, SecretBytes)):
        return ["secret", _canonical(value.get_secret_value())]
    if isinstance(value, BaseModel):
        return ["model", type(value).__name__, _canonical(value.model_dump())]
    if isinstance(value, (Decimal, PurePath, uuid.UUID)):
        kind = "path" if isinstance(value, PurePath) else type(value).__name__
        return [kind, str(value)]
    if isinstance(value, (datetime.date, datetime.time)):
        return [type(value).__name__, value.isoformat()]
    raise TypeError(f"Cannot bind a confirmation token to a {type(value).__name__} value")


def _payload_digest(payload: Any) -> str | None:
    """Return the SHA-256 hex digest of *payload*, or None when there is none."""
    if payload is None:
        return None
    encoded = json.dumps(_canonical(payload), separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


class ConfirmationStore:
    """Thread-safe in-memory store for pending confirmation tokens.

    Tokens are single-use and expire after ``TOKEN_TTL_SECONDS``.
    """

    TOKEN_TTL_SECONDS: int = 300

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # token → {"action": str, "summary": str, "digest": str | None,
        #          "claimed": bool, "expires_at": float}
        self._pending: dict[str, dict[str, Any]] = {}

    def issue(self, action: str, summary: str, payload: Any = None) -> str:
        """Issue a new confirmation token for *action* with *summary*.

        Args:
            action:  Machine-readable action name.
            summary: Human-readable description of the pending action.
            payload: Call arguments to bind the token to. Only their digest is stored.

        Returns the token string (a URL-safe random 32-char hex string).

        Raises:
            TypeError: *payload* contains a value with no stable representation.
        """
        digest = _payload_digest(payload)
        token = secrets.token_hex(16)
        with self._lock:
            self._purge_expired()
            self._pending[token] = {
                "action": action,
                "summary": summary,
                "digest": digest,
                "claimed": False,
                "expires_at": time.monotonic() + self.TOKEN_TTL_SECONDS,
            }
        logger.debug("HITL token issued for action %r: %s", action, token[:8] + "…")
        return token

    def is_valid(self, token: str) -> bool:
        """Return True if *token* exists, has not expired and is unclaimed.

        This does not check what the token was issued for: use ``claim()``
        before executing an action.
        """
        with self._lock:
            return self._usable_entry(token) is not None

    def matches(
        self,
        token: str,
        action: str | None = None,
        summary: str | None = None,
        payload: Any = None,
    ) -> bool:
        """Return True if *token* is usable and was issued for this call.

        This only reads the store: use ``claim()`` before executing an action.

        *action* and *summary* are compared when given. The payload digest is
        always compared, so a token issued with a payload never matches a
        check that omits it, and the reverse. A mismatch leaves the token in
        place for the call it was issued for.

        Raises:
            TypeError: *payload* contains a value with no stable representation.
        """
        digest = _payload_digest(payload)
        with self._lock:
            return self._matching_entry(token, action, summary, digest) is not None

    def claim(
        self,
        token: str,
        action: str | None = None,
        summary: str | None = None,
        payload: Any = None,
    ) -> bool:
        """Like ``matches()``, and mark the token as in use in the same step.

        Only one caller can claim a given token. A mismatch leaves the token
        unclaimed.

        Raises:
            TypeError: *payload* contains a value with no stable representation.
        """
        digest = _payload_digest(payload)
        with self._lock:
            entry = self._matching_entry(token, action, summary, digest)
            if entry is None:
                return False
            entry["claimed"] = True
            return True

    def release(self, token: str) -> bool:
        """Make a claimed *token* usable again.

        Returns True if the token was claimed and has not expired.
        """
        with self._lock:
            entry = self._live_entry(token)
            if entry is None or not entry["claimed"]:
                return False
            entry["claimed"] = False
            return True

    def consume(self, token: str) -> bool:
        """Remove *token* from the store (single-use enforcement).

        Returns True if the token existed and was removed.
        """
        with self._lock:
            removed = self._pending.pop(token, None)
            return removed is not None

    def _live_entry(self, token: str) -> dict[str, Any] | None:
        """Return the unexpired entry for *token*. The caller holds the lock."""
        entry = self._pending.get(token)
        if entry is not None and time.monotonic() > entry["expires_at"]:
            del self._pending[token]
            return None
        return entry

    def _usable_entry(self, token: str) -> dict[str, Any] | None:
        """Return the live, unclaimed entry for *token*. The caller holds the lock."""
        entry = self._live_entry(token)
        if entry is None or entry["claimed"]:
            return None
        return entry

    def _matching_entry(
        self,
        token: str,
        action: str | None,
        summary: str | None,
        digest: str | None,
    ) -> dict[str, Any] | None:
        """Return the usable entry issued for this call. The caller holds the lock."""
        entry = self._usable_entry(token)
        if entry is None:
            return None
        if (
            (action is not None and action != entry["action"])
            or (summary is not None and summary != entry["summary"])
            or digest != entry["digest"]
        ):
            logger.warning(
                "HITL token %s issued for action %r does not match this call (action %r)",
                token[:8] + "…",
                entry["action"],
                action,
            )
            return None
        return entry

    def _purge_expired(self) -> None:
        now = time.monotonic()
        expired = [t for t, e in self._pending.items() if now > e["expires_at"]]
        for t in expired:
            del self._pending[t]


# ---------------------------------------------------------------------------
# High-level gate API
# ---------------------------------------------------------------------------


class ConfirmationGate:
    """Facade used by tool handlers to implement the two-call HITL pattern.

    If ``EINVOICING_DISABLE_HITL=1`` is set the gate is transparent: every call
    to ``is_confirmed()`` returns ``True`` without requiring a token.

    Use ``ConfirmationGate.get_default()`` to obtain the process-wide singleton.
    Inject a custom instance in tests.
    """

    _default: ConfirmationGate | None = None
    _default_lock = threading.Lock()

    def __init__(self, store: ConfirmationStore | None = None) -> None:
        self._store = store if store is not None else ConfirmationStore()

    @classmethod
    def get_default(cls) -> ConfirmationGate:
        """Return the process-wide singleton ``ConfirmationGate``."""
        if cls._default is None:
            with cls._default_lock:
                if cls._default is None:
                    cls._default = cls()
        return cls._default

    def is_confirmed(
        self,
        token: str | None,
        *,
        action: str | None = None,
        payload: Any = None,
        summary: str | None = None,
    ) -> bool:
        """Return True if *token* confirms this call OR if HITL is disabled globally.

        A ``True`` result claims the token, so it is returned at most once per
        token (see ``release()``). Call this once, immediately before the action.

        Args:
            token:   Token supplied by the caller, if any.
            action:  Action name this tool passes to ``pending_response()``.
            payload: Arguments this tool passes to ``pending_response()``.
            summary: Optionally, also require the same summary. Leave unset if
                     the summary holds anything that changes between the two calls.

        Without ``action`` the token is only checked for existence, expiry and
        the absence of a bound payload (see the module docstring).

        Raises:
            ValueError: ``payload`` or ``summary`` is given without ``action``.
            TypeError:  *payload* contains a value with no stable representation.
        """
        if action is None and (payload is not None or summary is not None):
            raise ValueError("action is required when payload or summary is given")
        if _HITL_DISABLED:
            return True
        if token is None:
            return False
        return self._store.claim(token, action=action, summary=summary, payload=payload)

    def release(self, token: str | None) -> None:
        """Make a claimed *token* usable again.

        Only for handlers that know the action did not take place. After a
        timeout or any other uncertain outcome, leave the token claimed.
        """
        if token is not None and not _HITL_DISABLED:
            self._store.release(token)

    def consume(self, token: str | None) -> None:
        """Remove *token* after a confirmed action executes (single-use)."""
        if token is not None and not _HITL_DISABLED:
            self._store.consume(token)

    def pending_response(
        self,
        action: str,
        summary: str,
        token: str | None = None,
        *,
        payload: Any = None,
    ) -> dict[str, Any]:
        """Return the ``awaiting_confirmation`` dict for the first-call response.

        If *token* is live and was issued for the same action, summary and
        payload, it is returned again (avoids forcing a new token when the user
        retries the first call). Otherwise a fresh token is issued.

        Args:
            action:  Machine-readable action name (e.g. ``"submit_invoice_to_ksef"``).
            summary: Human-readable description shown to the user before they confirm.
            token:   Token from a previous first call, if any.
            payload: Call arguments to bind the token to (see ``is_confirmed()``).

        Raises:
            TypeError: *payload* contains a value with no stable representation.
        """
        if token and self._store.matches(token, action=action, summary=summary, payload=payload):
            issued_token = token
        else:
            issued_token = self._store.issue(action, summary, payload)

        return {
            "status": "awaiting_confirmation",
            "token": issued_token,
            "action": action,
            "summary": summary,
            "expires_in_seconds": ConfirmationStore.TOKEN_TTL_SECONDS,
            "instructions": (
                "Return this tool call with the same arguments and "
                f"confirmation_token={issued_token!r} to execute."
            ),
        }

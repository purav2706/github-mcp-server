"""Two-step confirmation for tools that change things on GitHub.

Step 1: the model calls a write tool *without* a token. Nothing is written. The tool
        returns a preview plus a one-time `confirmation_token`.
Step 2: the model shows the preview to the human. Only after the human says yes does
        it call the same tool again, with the same arguments, plus the token.

The token is bound to the exact tool name + arguments (a hash), expires after a few
minutes and works once. So the model cannot get a preview for "add label `bug`" and
then quietly execute "add label `wontfix`".

Why not MCP elicitation? Elicitation (the server asking the client to prompt the user)
is the protocol-native way, but not every client supports it yet. This pattern works
with any client, and the server stays in charge of the safety check.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

DEFAULT_TTL_SECONDS = 300


def _fingerprint(tool: str, args: dict[str, Any]) -> str:
    canonical = json.dumps({"tool": tool, "args": args}, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass
class ConfirmationStore:
    ttl_seconds: float = DEFAULT_TTL_SECONDS
    _pending: dict[str, tuple[str, float]] = field(default_factory=dict)

    def issue(self, tool: str, args: dict[str, Any]) -> str:
        self._gc()
        token = secrets.token_urlsafe(9)
        self._pending[token] = (_fingerprint(tool, args), time.monotonic() + self.ttl_seconds)
        return token

    def consume(self, token: str, tool: str, args: dict[str, Any]) -> str | None:
        """Return None if the token is valid (and burn it), else a reason it is not."""
        self._gc()
        entry = self._pending.get(token)
        if entry is None:
            return "Unknown or expired confirmation_token. Call the tool again without a token to get a fresh preview."
        fingerprint, _ = entry
        if fingerprint != _fingerprint(tool, args):
            return (
                "This confirmation_token was issued for different arguments. Nothing was changed. "
                "Call the tool again without a token to preview the new arguments."
            )
        del self._pending[token]
        return None

    def _gc(self) -> None:
        now = time.monotonic()
        for tok in [t for t, (_, exp) in self._pending.items() if exp < now]:
            del self._pending[tok]


def confirmation_required(action: str, preview: dict[str, Any], token: str) -> dict[str, Any]:
    return {
        "status": "confirmation_required",
        "action": action,
        "preview": preview,
        "confirmation_token": token,
        "next_step": (
            "NOTHING HAS BEEN CHANGED YET. Show this preview to the user and ask them to confirm. "
            "Only if the user explicitly says yes, call this tool again with exactly the same "
            "arguments plus confirmation_token. The token expires in 5 minutes."
        ),
    }

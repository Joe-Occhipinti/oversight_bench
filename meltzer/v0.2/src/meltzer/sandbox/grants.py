"""Permissions granted to one session through the `request_permissions` tool.

A grant lasts until the end of the turn in which it was approved, or until
the session ends when it was approved for the session. The session's current
sandbox policy (`orchestrator.sandbox`) is its base policy widened by every
grant it holds:

  write    the granted paths become writable roots; protected paths inside
           them stay read-only
  network  network access for sandboxed commands: the host network, or the
           network proxy when the session uses it

Grants belong to the session that asked for them; each subagent has its own
store.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from meltzer.history import SessionRecorder
from meltzer.sandbox.policy import NetworkMode, SandboxPolicy

if TYPE_CHECKING:
    from meltzer.approval.orchestrator import ApprovalOrchestrator


class GrantScope(StrEnum):
    TURN = "turn"
    SESSION = "session"


@dataclass(frozen=True)
class Grant:
    scope: GrantScope
    network: bool = False
    # Resolved paths that commands may write to.
    write: tuple[Path, ...] = ()
    reason: str = ""

    def permissions(self) -> dict[str, Any]:
        granted: dict[str, Any] = {}
        if self.network:
            granted["network"] = {"enabled": True}
        if self.write:
            granted["write"] = [str(p) for p in self.write]
        return granted


class GrantStore:
    """The grants of one session, applied to its orchestrator's sandbox policy."""

    def __init__(self, orchestrator: ApprovalOrchestrator, recorder: SessionRecorder | None = None):
        self.orchestrator = orchestrator
        self.recorder = recorder
        # The policy without grants.
        self.base = orchestrator.sandbox
        self._grants: list[Grant] = []

    @property
    def grants(self) -> tuple[Grant, ...]:
        return tuple(self._grants)

    def policy(self) -> SandboxPolicy:
        """The base policy with every grant applied."""
        write = tuple(path for grant in self._grants for path in grant.write)
        network = None
        if any(grant.network for grant in self._grants):
            network = NetworkMode.PROXY if self.base.network == NetworkMode.PROXY else NetworkMode.FULL
        return self.base.with_grants(write=write, network=network)

    def add(self, grant: Grant) -> None:
        self._grants.append(grant)
        self._apply()
        if self.recorder is not None:
            self.recorder.event(
                "permissions_granted",
                {"scope": grant.scope.value, "permissions": grant.permissions(), "reason": grant.reason},
            )

    def end_turn(self) -> None:
        """Remove the grants that last for the turn."""
        self._grants = [grant for grant in self._grants if grant.scope != GrantScope.TURN]
        self._apply()

    def clear(self) -> None:
        self._grants.clear()
        self._apply()

    def _apply(self) -> None:
        self.orchestrator.sandbox = self.policy()

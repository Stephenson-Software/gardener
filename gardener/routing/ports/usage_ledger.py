"""Port: UsageLedger."""
from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from gardener.routing.model import Usage


@runtime_checkable
class UsageLedger(Protocol):
    """How much has this provider used since `since`? Asked only about providers with a
    `budget`, before the readiness and health checks."""

    def usage(self, provider: str, since: datetime) -> Usage: ...

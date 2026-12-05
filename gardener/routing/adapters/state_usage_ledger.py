"""Adapter: UsageLedger over the local run history (`state.provider_usage`).

Counts this device's recorded runs only: the store is local, and a hub is a copy (CLAUDE.md).
A run is recorded under the provider that gave the final answer, so an earlier attempt that
escalated away is not counted.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional

from gardener.routing.model import Usage


class StateUsageLedger:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = db_path

    def usage(self, provider: str, since: datetime) -> Usage:
        from gardener import state

        runs, tokens = state.provider_usage(provider, since, db_path=self.db_path)
        return Usage(runs=runs, tokens=tokens)

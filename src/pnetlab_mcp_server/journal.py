"""Durable record of every mutation, written before it is dispatched.

Each operation leaves ``<id>.intent.json`` and then either ``<id>.completed.json``
or ``<id>.unknown.json``. An intent without a valid completion means the mutation
may have reached PNETLab, so nothing further may be sent until an operator
reconciles it, in this process or any later one.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path


class DispatchJournal:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        # Completions are immutable once valid, so each is parsed once per process.
        # The directory itself is always listed again: other processes write to it.
        self._verified: set[str] = set()

    def unresolved(self) -> str | None:
        """Return the id of an operation whose outcome is not proven, if any.

        A folder that exists but cannot be read raises: its state is not proven either.
        """
        try:
            with os.scandir(self.folder) as entries:
                names = {entry.name for entry in entries}
        except FileNotFoundError:
            return None
        for name in names:
            if not name.endswith(".intent.json"):
                continue
            operation_id = name.split(".", 1)[0]
            completed = f"{operation_id}.completed.json"
            if f"{operation_id}.unknown.json" in names:
                return operation_id
            # Another process may have finished this one since the listing was taken.
            if completed not in names and not (self.folder / completed).exists():
                return operation_id
            if operation_id not in self._verified:
                if not self._is_valid(operation_id, self.folder / completed):
                    return operation_id
                self._verified.add(operation_id)
        return None

    @staticmethod
    def _is_valid(operation_id: str, path: Path) -> bool:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return (isinstance(record, dict) and record.get("operation_id") == operation_id
                and record.get("state") == "completed")

    def record(self, operation_id: str, state: str, details: dict) -> None:
        """Metadata only: never pass request bodies, console input or credentials."""
        self.folder.mkdir(parents=True, exist_ok=True)
        event = {"operation_id": operation_id, "state": state,
                 "at_utc": datetime.now(UTC).isoformat(), **details}
        with (self.folder / f"{operation_id}.{state}.json").open("xb") as stream:
            stream.write((json.dumps(event, sort_keys=True) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())

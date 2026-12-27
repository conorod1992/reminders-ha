"""Store resolved history separately from the mutable HA reminder document.

All filesystem work runs on an executor under the primary store's write lock.
Each file is immutable. The only commit point is replacement of the HA store.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from homeassistant.helpers.json import json_bytes
from homeassistant.util.file import write_utf8_file_atomic

_LOGGER = logging.getLogger(__name__)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_CLOSED = frozenset(
    {"acknowledged", "completed", "failed", "cancelled", "skipped", "expired"}
)
type Record = dict[str, Any]
type Rows = list[tuple[int, Record]]


@dataclass(frozen=True, slots=True)
class Archive:
    """Cache immutable snapshot references so a title edit needs no history I/O."""

    source: Record
    active: Record
    rows: Rows
    digest: str


def _can_archive(record: Record, row: Record) -> bool:
    status = row.get("status")
    if row.get("id") == record.get("current_occurrence_id") or not isinstance(
        status, str
    ):
        return False
    if (
        row.get("retry_delivery")
        or row.get("quiet_hold")
        or row.get("next_escalation_at")
    ):
        return False
    attempts = row.get("escalation_history", [])
    if not isinstance(attempts, list) or any(
        not isinstance(item, dict) or item.get("in_flight") for item in attempts
    ):
        return False
    return status in _CLOSED or (
        status == "delivered"
        and not record.get("allow_manual_completion")
        and not (record.get("external_actions") and not row.get("external_action_id"))
    )


class HistoryFiles:
    """Stage per-reminder snapshots and retire them only after a primary commit."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.committed: dict[str, Archive] = {}
        self.scan_due = False

    def _read(self, key: str, record: Record, digest: str) -> Archive:
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise ValueError("Invalid history reference")
        path = self.path / f"{digest}.json"
        if self.path.is_symlink() or path.is_symlink():
            raise ValueError("Invalid history path")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("History checksum mismatch")
        saved = json.loads(raw)
        if saved["reminder_id"] != key or not isinstance(saved["rows"], list):
            raise ValueError("Mismatched history")
        active = record["occurrence_history"]
        if not isinstance(active, list):
            raise ValueError("Invalid active history")
        rows: Rows = []
        merged: list[Record] = []
        offset = 0
        # Positions preserve order even when older dates still await dismissal.
        for index, row in saved["rows"]:
            if (
                type(index) is not int
                or index < len(merged)
                or index - len(merged) > len(active) - offset
                or not isinstance(row, dict)
            ):
                raise ValueError("Invalid history position")
            end = offset + index - len(merged)
            merged.extend(active[offset:end])
            offset = end
            merged.append(row)
            rows.append((index, row))
        merged.extend(active[offset:])
        return Archive({**record, "occurrence_history": merged}, record, rows, digest)

    def restore(
        self, records: dict[str, Record], references: dict[str, str]
    ) -> tuple[dict[str, Record], dict[str, str]]:
        """Quarantine failed references while keeping all live work available."""
        result = dict(records)
        failed = {}
        restored = {}
        for key, digest in references.items():
            try:
                entry = self._read(key, records[key], digest)
            except (OSError, KeyError, TypeError, ValueError, RecursionError) as err:
                failed[key] = digest
                _LOGGER.error(
                    "Unable to load stored Reminders history (%s)", type(err).__name__
                )
                continue
            result[key] = entry.source
            restored[key] = entry
        self.committed = restored
        return result, failed

    def stage(
        self, records: dict[str, Record]
    ) -> tuple[dict[str, Record], dict[str, Archive]]:
        """Make new files durable before publishing their references."""
        active = dict(records)
        staged: dict[str, Archive] = {}
        for key, record in records.items():
            previous = self.committed.get(key)
            if previous is not None and record is previous.source:
                staged[key] = previous
                active[key] = previous.active
                continue
            if not isinstance(record, dict):
                continue
            history = record.get("occurrence_history")
            if not isinstance(history, list) or len(history) < 2:
                continue
            live, rows = [], []
            for index, row in enumerate(history):
                if isinstance(row, dict) and _can_archive(record, row):
                    rows.append((index, row))
                else:
                    live.append(row)
            if not rows:
                continue
            if previous is not None and rows == previous.rows:
                digest = previous.digest
            else:
                raw = json_bytes({"reminder_id": key, "rows": rows})
                digest = hashlib.sha256(raw).hexdigest()
                if self.path.is_symlink():
                    raise OSError("Invalid Reminders history directory")
                self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
                write_utf8_file_atomic(
                    str(self.path / f"{digest}.json"), raw, private=True, mode="wb"
                )
            active[key] = {**record, "occurrence_history": live}
            staged[key] = Archive(record, active[key], rows, digest)
        return active, staged

    def collect(self, keep: set[str], retired: set[str]) -> None:
        """Also recover abandoned files after a crash, never following links."""
        if self.path.is_symlink():
            return
        if self.scan_due and self.path.is_dir():
            retired.update(
                p.stem
                for p in self.path.iterdir()
                if p.suffix == ".json" and _DIGEST.fullmatch(p.stem)
            )
        self.scan_due = False
        for digest in retired - keep:
            path = self.path / f"{digest}.json"
            if not path.is_symlink():
                path.unlink(missing_ok=True)

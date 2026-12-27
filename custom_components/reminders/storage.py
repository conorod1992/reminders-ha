"""Persistent storage for Reminders."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    SAVE_DELAY,
    STORAGE_KEY,
    STORAGE_MINOR_VERSION,
    STORAGE_VERSION,
)
from .history_storage import HistoryFiles
from .models import (
    ActivationType,
    Occurrence,
    OccurrenceStatus,
    Reminder,
    ReminderStatus,
    TriggerRepeatPolicy,
    UserPreferences,
)

_LOGGER = logging.getLogger(__name__)


class StoredData(TypedDict):
    """Stored reminders schema."""

    reminders: dict[str, dict[str, Any]]
    users: dict[str, dict[str, Any]]
    history_files: NotRequired[dict[str, str]]
    quarantine: NotRequired[list[dict[str, Any]]]


def _repair(hass: HomeAssistant, issue: str, key: str, active: bool) -> None:
    """Never let an unavailable issue registry change a disk transaction."""
    if ir.DATA_REGISTRY not in hass.data:
        return
    try:
        if active:
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=key,
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, issue)
    except Exception:
        _LOGGER.exception("Cannot update the Reminders repair notice")


def _check_collections(data: Any) -> None:
    """Do not normalize nonempty, unknown document shapes into empty storage."""
    if (
        not isinstance(data, dict)
        or (data and not {"reminders", "users", "quarantine"}.intersection(data))
        or any(
            not isinstance(data.get(key, {}), dict) and data[key] != []
            for key in ("reminders", "users")
        )
        or not isinstance(data.get("quarantine", []), list)
        or not isinstance(data.get("history_files", {}), dict)
    ):
        raise HomeAssistantError(
            "Invalid Reminders storage layout. Restore a backup before editing."
        )


class DurableStore[T: Mapping[str, Any] | Sequence[Any]](Store[T]):
    """A store whose awaited writes propagate failure to the transaction owner."""

    async def async_save(self, data: T) -> None:
        await super().async_save(data)
        if self.hass.state is CoreState.stopping:
            await self._async_handle_write_data()

    async def _async_handle_write_data(self, *_args: Any) -> None:
        # Consume this request before yielding. HA also consults _data on
        # load and shutdown, so a failed or cancelled save must not stay
        # pending or be picked up by a different writer.
        self._async_cleanup_delay_listener()
        self._async_cleanup_final_write_listener()
        data, self._data = self._data, None
        if data is not None and "data_func" in data:
            # Capture the cooldown snapshot now. Only serialization and disk
            # I/O belong on the worker, which may run after a later edit.
            data["data"] = data.pop("data_func")()
        async with self._write_lock:
            if data is None:
                return
            issue = f"write_{self.key}"
            try:
                await self._write_locked(data)
            except Exception:
                _repair(self.hass, issue, "storage_write", True)
                raise
            _repair(self.hass, issue, "storage_write", False)

    async def _write_locked(self, data: dict[str, Any]) -> None:
        # HA moved the cache into its I/O backend in 2026.11.
        if (backend := getattr(self, "_io", None)) is not None:
            backend.async_invalidate_cache()
        else:
            legacy = getattr(self, "_manager", None)
            if legacy is None:
                raise HomeAssistantError("Unsupported Home Assistant storage backend")
            legacy.async_invalidate(self.key)
        if self._read_only:
            raise HomeAssistantError("Reminders storage is read-only")
        # Cancellation cannot stop a file replacement already submitted
        # to HA's executor. Keep the lock until the worker has finished,
        # even if the caller is cancelled more than once.
        writer = asyncio.create_task(self._async_write_data(data))
        interrupted = False
        while not writer.done():
            try:
                await asyncio.shield(writer)
            except asyncio.CancelledError:
                interrupted = True
        writer.result()
        if interrupted and (caller := asyncio.current_task()) is not None:
            # The write succeeded. Let the owner commit its in-memory
            # snapshot synchronously, then deliver the same cancellation
            # at the next suspension without increasing its cancel count.
            caller.uncancel()
            caller.cancel()


class ReminderStore(DurableStore[StoredData]):
    """Versioned Home Assistant store."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the store."""
        super().__init__(
            hass,
            STORAGE_VERSION,
            STORAGE_KEY,
            minor_version=STORAGE_MINOR_VERSION,
            atomic_writes=True,
            serialize_in_event_loop=False,
        )
        self._last_requested_data: StoredData | None = None
        self._quarantine: list[dict[str, Any]] = []
        self._history = HistoryFiles(Path(self.path).with_name(f"{DOMAIN}.history"))

    async def async_load(self) -> StoredData | None:
        """Load storage and remember the latest logical state."""
        data = await super().async_load()
        if data is not None:
            _check_collections(data)
            self._quarantine = list(data.get("quarantine", []))
            normalized = _normalize_storage(data)
            if references := data.get("history_files"):
                (
                    normalized["reminders"],
                    failed,
                ) = await self.hass.async_add_executor_job(
                    self._history.restore, normalized["reminders"], references
                )
                if failed:
                    self._quarantine.append({"history_files": failed})
            # An unreadable reference might be the only remaining link to a
            # valid file. Never infer orphanhood from a damaged manifest.
            self._history.scan_due = not self._quarantine
            if self._quarantine:
                normalized["quarantine"] = self._quarantine
            data = normalized
        self._last_requested_data = data
        return data

    def preserve_unreadable(
        self,
        data: StoredData | None,
        reminders: dict[str, Reminder],
        users: dict[str, UserPreferences],
    ) -> None:
        """Carry unparsed records through every later save, outside live data."""
        if data:
            rejected = {
                "reminders": {
                    k: v
                    for k, v in (data.get("reminders") or {}).items()
                    if k not in reminders
                },
                "users": {
                    k: v for k, v in (data.get("users") or {}).items() if k not in users
                },
            }
            if any(rejected.values()) and rejected not in self._quarantine:
                self._quarantine.append(rejected)
        _repair(
            self.hass,
            "unreadable_records",
            "unreadable_records",
            bool(self._quarantine),
        )

    def preferences_quarantined(self, user_id: str) -> bool:
        """Check whether missing preferences could be awaiting recovery."""
        return any(
            isinstance(group, dict)
            and isinstance(group.get("users"), dict)
            and user_id in group["users"]
            for group in self._quarantine
        )

    async def async_save(self, data: StoredData) -> None:
        """Persist state, debouncing diagnostic-only cooldown counter changes."""
        if self._quarantine:
            data = {**data, "quarantine": self._quarantine}
        previous = self._last_requested_data
        self._last_requested_data = data
        if _is_cooldown_counter_only_update(previous, data):
            self.async_delay_save(self._latest_requested_data, SAVE_DELAY)
            return
        try:
            await super().async_save(data)
        except BaseException:
            self._last_requested_data = previous
            raise

    async def _async_write_data(self, data: dict[str, Any]) -> None:
        """Commit live state and history together, including delayed writes."""
        logical: StoredData = data["data"]
        if not isinstance(logical.get("reminders"), dict):
            await super()._async_write_data(data)
            return
        previous = self._history.committed
        try:
            active, staged = await self.hass.async_add_executor_job(
                self._history.stage, logical["reminders"]
            )
            physical: StoredData = {**logical, "reminders": active}
            refs = {key: entry.digest for key, entry in staged.items()}
            if refs:
                physical["history_files"] = refs
            await super()._async_write_data({**data, "data": physical})
        except Exception:
            # Even the first failed save can leave newly staged files behind.
            self._history.scan_due = True
            raise
        self._history.committed = staged
        # No failure after the atomic replacement may roll back runtime state.
        try:
            keep = set(refs.values())
            if logical.get("quarantine"):
                self._history.scan_due = False
            for group in logical.get("quarantine", []):
                if isinstance(group, dict) and isinstance(
                    group.get("history_files"), dict
                ):
                    keep.update(
                        v for v in group["history_files"].values() if isinstance(v, str)
                    )
            retired = {entry.digest for entry in previous.values()} - keep
            if retired or self._history.scan_due:
                await self.hass.async_add_executor_job(
                    self._history.collect, keep, retired
                )
        except Exception:
            self._history.scan_due = True
            _LOGGER.warning("Unable to remove unused reminder history", exc_info=True)

    def _latest_requested_data(self) -> StoredData:
        """Return the most recent state for a delayed write."""
        assert self._last_requested_data is not None
        return self._last_requested_data

    async def async_flush(self) -> None:
        """Drain scheduled and already-running writes before an entry reload."""
        await self._async_handle_write_data()

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: Any
    ) -> StoredData:
        """Migrate old storage versions."""
        if old_major_version == STORAGE_VERSION:
            # HA falls back to re-saving unknown minor versions as-is on a
            # NotImplementedError. A split document must never take that path.
            raise HomeAssistantError("Unsupported Reminders storage layout")
        if old_major_version == 1:
            _check_collections(old_data)
            if "history_files" in old_data:
                raise HomeAssistantError("Unexpected history in legacy storage")
            normalized = _normalize_storage(old_data)
            if old_data.get("quarantine"):
                normalized["quarantine"] = old_data["quarantine"]
            if old_minor_version < 2:
                for raw in normalized["reminders"].values():
                    if not isinstance(raw, dict):
                        continue
                    raw.setdefault("recurrence", None)
                    raw.setdefault("scheduled_due", None)
                    raw.setdefault("last_occurrence_due", None)
                    raw.setdefault("last_occurrence_status", None)
            if old_minor_version < 3:
                for raw in normalized["reminders"].values():
                    if not isinstance(raw, dict):
                        continue
                    raw.setdefault("acknowledgement_policy", "default")
                    raw.setdefault("quiet_hours_policy", "respect")
                    raw.setdefault("current_occurrence_number", 1)
                    due = raw.get("due")
                    occurrence_id = f"legacy-{raw.get('id', 'occurrence')}"
                    raw.setdefault("current_occurrence_id", occurrence_id)
                    if due is None:
                        raw.setdefault("occurrence_history", [])
                        continue
                    status = str(raw.get("status", "pending"))
                    occurrence_status = {
                        "pending": "scheduled",
                        "delivering": "delivering",
                    }.get(status, status)
                    raw.setdefault(
                        "occurrence_history",
                        [
                            {
                                "id": occurrence_id,
                                "scheduled_due": raw.get("scheduled_due") or due,
                                "due": due,
                                "status": occurrence_status,
                                "delivered_at": raw.get("delivered_at"),
                                "succeeded_channels": [],
                                "failed_channels": [],
                                "delivery_errors": raw.get("delivery_errors", []),
                                "suppressed_channels": [],
                                "acknowledgement_required": False,
                                "acknowledged_at": None,
                                "acknowledged_by": None,
                                "snoozed": False,
                                "snoozed_at": None,
                            }
                        ],
                    )
                for raw in normalized["users"].values():
                    if not isinstance(raw, dict):
                        continue
                    raw.setdefault("require_acknowledgement", False)
                    raw.setdefault("configured", True)
                    raw.setdefault("history_retention_days", 90)
                    raw.setdefault("history_max_occurrences", 250)
                    raw.setdefault("quiet_hours_enabled", False)
                    raw.setdefault("quiet_hours_start", "23:00")
                    raw.setdefault("quiet_hours_end", "07:00")
                    raw.setdefault("quiet_hours_channels", ["voice"])
                    raw.setdefault(
                        "quiet_hours_fallback_channels",
                        ["persistent_notification"],
                    )
            if old_minor_version < 4:
                for raw in normalized["reminders"].values():
                    if not isinstance(raw, dict):
                        continue
                    raw.setdefault("activation_type", "time")
                    raw.setdefault("trigger", None)
                    raw.setdefault("trigger_summary", None)
                    raw.setdefault("trigger_description", None)
                    raw.setdefault("repeat_policy", "once")
                    raw.setdefault("fire_if_already_matching", False)
                    raw.setdefault("while_awaiting_acknowledgement", "skip")
                    raw.setdefault("cooldown_seconds", 0)
                    raw.setdefault("available_from", None)
                    raw.setdefault("expires_at", None)
                    raw.setdefault("last_triggered_at", None)
                    raw.setdefault("snoozed_until", None)
                    raw.setdefault("immediate_evaluated", False)
                    raw.setdefault("cooldown_skip_count", 0)
            if old_minor_version < 5:
                for raw in normalized["reminders"].values():
                    if not isinstance(raw, dict):
                        continue
                    raw.setdefault("deliver_when", None)
                    raw.setdefault("deliver_when_summary", None)
                    raw.setdefault("complete_when", None)
                    raw.setdefault("complete_when_summary", None)
                    raw.setdefault("escalation", None)
                    history = raw.get("occurrence_history")
                    if not isinstance(history, list):
                        continue
                    for occurrence in history:
                        if not isinstance(occurrence, dict):
                            continue
                        occurrence.setdefault("completion_source", None)
                        occurrence.setdefault("completion_reason", None)
                        occurrence.setdefault("context_eligible_at", None)
                        occurrence.setdefault("notification_action_token", None)
                        occurrence.setdefault("next_escalation_at", None)
                        occurrence.setdefault("escalation_attempt_count", 0)
                        occurrence.setdefault("escalation_history", [])
            if old_minor_version < 6:
                for raw in normalized["reminders"].values():
                    if not isinstance(raw, dict):
                        continue
                    policy = raw.get("delivery_policy")
                    if isinstance(policy, dict):
                        policy.setdefault("mobile_app_services", [])
                    history = raw.get("occurrence_history")
                    if not isinstance(history, list):
                        continue
                    for occurrence in history:
                        if isinstance(occurrence, dict):
                            occurrence.setdefault("redelivery_count", 0)
                for raw in normalized["users"].values():
                    if not isinstance(raw, dict):
                        continue
                    policy = raw.get("default_delivery_policy")
                    if isinstance(policy, dict):
                        policy.setdefault("mobile_app_services", [])
            if old_minor_version < 7:
                for raw in normalized["reminders"].values():
                    if not isinstance(raw, dict):
                        continue
                    raw.setdefault("trigger_duration_started_at", None)
                    raw.setdefault("trigger_duration_cause", None)
                    raw.setdefault("trigger_duration_context", None)
            if old_minor_version < 8:
                for raw in normalized["reminders"].values():
                    if not isinstance(raw, dict):
                        continue
                    started_at = raw.pop("trigger_duration_started_at", None)
                    cause = raw.pop("trigger_duration_cause", None)
                    context = raw.pop("trigger_duration_context", None)
                    raw.setdefault(
                        "trigger_duration_waits",
                        (
                            [
                                {
                                    "role": "activation",
                                    "started_at": started_at,
                                    "cause": cause or "future_transition",
                                    "context": context
                                    if isinstance(context, dict)
                                    else {},
                                    "observed_value": None,
                                }
                            ]
                            if started_at
                            else []
                        ),
                    )
            return normalized
        raise NotImplementedError(
            f"Cannot migrate reminders storage version {old_major_version}."
        )


def empty_storage() -> StoredData:
    """Return empty storage data."""
    return {"reminders": {}, "users": {}}


def deserialize_storage(
    data: StoredData | None,
) -> tuple[dict[str, Reminder], dict[str, UserPreferences]]:
    """Deserialize storage, isolating malformed individual records."""
    reminders: dict[str, Reminder] = {}
    users: dict[str, UserPreferences] = {}
    normalized = _normalize_storage(data)
    for reminder_id, raw in normalized["reminders"].items():
        try:
            if not isinstance(raw, dict):
                raise ValueError("Reminder record must be an object")
            reminder = Reminder.from_dict(raw)
            if reminder.id != reminder_id:
                raise ValueError("Reminder ID does not match storage key")
            reminder = _repair_lifecycle_state(reminder)
            interrupted_delivery = reminder.status is ReminderStatus.DELIVERING
            recovered_history = tuple(
                _recover_occurrence_state(reminder, occurrence)
                for occurrence in reminder.occurrence_history
            )
            recovered_history = tuple(
                _recover_interrupted_escalation(occurrence)
                for occurrence in recovered_history
            )
            if recovered_history != reminder.occurrence_history:
                reminder = reminder.updated(occurrence_history=recovered_history)
            if interrupted_delivery:
                # No provider currently supplies an idempotency key or delivery
                # receipt. A crash may therefore have happened on either side of
                # the external side effect. Retrying is deliberately conservative:
                # it can duplicate a delivered notification, but never invents
                # success and still recovers a claim whose side effect never ran.
                if reminder.activation_type is ActivationType.TRIGGER:
                    active = next(
                        (
                            occurrence
                            for occurrence in reminder.occurrence_history
                            if occurrence.id == reminder.current_occurrence_id
                        ),
                        None,
                    )
                    reminder = reminder.updated(
                        status=ReminderStatus.WAITING_FOR_TRIGGER,
                        due=active.due if active is not None else reminder.due,
                    )
                else:
                    reminder = reminder.updated(status=ReminderStatus.PENDING)
            if reminder.recurrence and reminder.scheduled_due is None:
                reminder = reminder.updated(scheduled_due=reminder.due)
            if reminder.paused and reminder.status is ReminderStatus.PENDING:
                # Older snooze requests could leave a paused series pending.
                reminder = reminder.updated(status=ReminderStatus.PAUSED, due=None)
            reminders[reminder_id] = reminder
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as err:
            _LOGGER.error("Skipping malformed stored reminder (%s)", type(err).__name__)
    for user_id, raw in normalized["users"].items():
        try:
            if not isinstance(raw, dict):
                raise ValueError("Preferences record must be an object")
            users[user_id] = UserPreferences.from_dict(raw)
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as err:
            _LOGGER.error(
                "Skipping malformed stored user preferences (%s)", type(err).__name__
            )
    return reminders, users


def _repair_lifecycle_state(reminder: Reminder) -> Reminder:
    """Reconcile states written by earlier rule edits and final dismissals."""
    if (
        reminder.activation_type is ActivationType.TRIGGER
        and reminder.repeat_policy is TriggerRepeatPolicy.ONCE
        and reminder.status is ReminderStatus.WAITING_FOR_TRIGGER
        and reminder.current_occurrence_id is None
        and reminder.last_triggered_at is not None
    ):
        return reminder.updated(last_triggered_at=None)
    if reminder.activation_type is not ActivationType.TIME or reminder.paused:
        return reminder
    active = next(
        (
            item
            for item in reversed(reminder.occurrence_history)
            if item.id == reminder.current_occurrence_id
        ),
        None,
    )
    if active is None:
        return reminder
    if (
        reminder.status is ReminderStatus.WAITING_FOR_CONTEXT
        and active.status is OccurrenceStatus.WAITING_FOR_CONTEXT
        and not reminder.delivery_triggers
        and reminder.deliver_when is None
        and (active.expires_at is None or active.expires_at > dt_util.utcnow())
    ):
        # A listener was removed without re-queuing the scheduled occurrence.
        # Expired waits must instead reach the normal expiry processor.
        return reminder.updated(status=ReminderStatus.PENDING, due=active.due)
    if (
        reminder.recurrence is not None
        and reminder.last_occurrence_due == active.scheduled_due
        and reminder.status
        in {
            ReminderStatus.AWAITING_ACKNOWLEDGEMENT,
            ReminderStatus.ACKNOWLEDGED,
            ReminderStatus.DELIVERED,
        }
        and active.status
        in {
            OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
            OccurrenceStatus.COMPLETED,
            OccurrenceStatus.ACKNOWLEDGED,
        }
        and reminder.status.value != active.status.value
    ):
        status = ReminderStatus(active.status.value)
        return reminder.updated(status=status, last_occurrence_status=status)
    return reminder


def _recover_occurrence_state(reminder: Reminder, occurrence: Occurrence) -> Occurrence:
    """Recover interrupted work and stale context waits from durable history."""
    if (
        occurrence.next_escalation_at is not None
        and not occurrence.can_escalate(reminder.escalation)
        and not any(item.in_flight for item in occurrence.escalation_history)
    ):
        occurrence = occurrence.updated(next_escalation_at=None)
    if occurrence.status is OccurrenceStatus.DELIVERING:
        # A committed first delivery already passed its event and condition
        # gates. Preserve the release even if another write precedes retry.
        return occurrence.updated(
            status=OccurrenceStatus.SCHEDULED,
            retry_delivery=(
                reminder.status is ReminderStatus.DELIVERING
                and reminder.current_occurrence_id == occurrence.id
            ),
        )
    if (
        occurrence.status is OccurrenceStatus.WAITING_FOR_CONTEXT
        and occurrence.id == reminder.current_occurrence_id
        and reminder.status is ReminderStatus.PENDING
        and reminder.due is not None
    ):
        # A combined due/expiry edit used to restore the previous wait.
        return occurrence.updated(
            status=OccurrenceStatus.SCHEDULED,
            due=reminder.due,
            scheduled_due=reminder.scheduled_due or reminder.due,
            context_eligible_at=None,
            expires_at=None,
        )
    if (
        occurrence.status is OccurrenceStatus.WAITING_FOR_CONTEXT
        and occurrence.id != reminder.current_occurrence_id
    ):
        return occurrence.updated(
            status=OccurrenceStatus.CANCELLED,
            context_eligible_at=None,
            expires_at=None,
            completion_reason=(
                occurrence.completion_reason or "superseded_context_wait_recovered"
            ),
        )
    return occurrence


def _recover_interrupted_escalation(occurrence: Any) -> Any:
    """Roll back a durable escalation claim whose result was never persisted."""
    in_flight = tuple(
        attempt for attempt in occurrence.escalation_history if attempt.in_flight
    )
    if not in_flight:
        return occurrence
    if occurrence.status is not OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT:
        return occurrence.updated(
            escalation_history=tuple(
                attempt
                if not attempt.in_flight
                else type(attempt)(
                    number=attempt.number,
                    attempted_at=attempt.attempted_at,
                    succeeded_channels=attempt.succeeded_channels,
                    failed_channels=attempt.failed_channels,
                    delivery_errors=attempt.delivery_errors,
                    suppressed_channels=attempt.suppressed_channels,
                    in_flight=False,
                )
                for attempt in occurrence.escalation_history
            )
        )
    completed = tuple(
        attempt for attempt in occurrence.escalation_history if not attempt.in_flight
    )
    retry_at = min(attempt.attempted_at for attempt in in_flight)
    return occurrence.updated(
        # The budget counts only attempts under the current policy. An older
        # policy may have finished several attempts, or changed during a send.
        escalation_attempt_count=max(
            occurrence.escalation_attempt_count - len(in_flight), 0
        ),
        escalation_history=completed,
        next_escalation_at=retry_at
        if occurrence.escalation_attempt_count
        else occurrence.next_escalation_at,
    )


@dataclass(frozen=True, slots=True)
class StorageSnapshot:
    """Pair a committed storage document with its immutable source records."""

    sources: dict[str, Reminder]
    data: StoredData


def prepare_storage(
    reminders: dict[str, Reminder],
    users: dict[str, UserPreferences],
    previous: StorageSnapshot | None,
) -> StorageSnapshot:
    """Build a new document without modifying anything held by an earlier save."""
    if previous is None:
        return StorageSnapshot(dict(reminders), serialize_storage(reminders, users))
    records: dict[str, dict[str, Any]] = {}
    for key, reminder in reminders.items():
        old = previous.sources.get(key)
        if old is None:
            records[key] = reminder.to_dict()
            continue
        stored = previous.data["reminders"][key]
        if reminder is old:
            records[key] = stored
            continue
        # An edit usually changes zero or one rows of a long series. A reused
        # occurrence ID alone is insufficient because its state can change.
        rows = {
            id(item): row
            for item, row in zip(
                old.occurrence_history, stored["occurrence_history"], strict=True
            )
        }
        record = reminder.updated(occurrence_history=()).to_dict()
        record["occurrence_history"] = [
            rows[id(item)] if id(item) in rows else item.to_dict()
            for item in reminder.occurrence_history
        ]
        records[key] = record
    return StorageSnapshot(
        dict(reminders),
        {
            "reminders": records,
            "users": {key: user.to_dict() for key, user in users.items()},
        },
    )


def serialize_storage(
    reminders: dict[str, Reminder], users: dict[str, UserPreferences]
) -> StoredData:
    """Serialize runtime data."""
    return {
        "reminders": {key: value.to_dict() for key, value in reminders.items()},
        "users": {key: value.to_dict() for key, value in users.items()},
    }


def _is_cooldown_counter_only_update(
    previous: StoredData | None, current: StoredData
) -> bool:
    """Return whether only cooldown diagnostics advanced since the last save request."""
    if previous is None or previous["users"] != current["users"]:
        return False
    before_reminders = previous["reminders"]
    after_reminders = current["reminders"]
    if before_reminders.keys() != after_reminders.keys():
        return False

    changed = False
    for reminder_id, before in before_reminders.items():
        after = after_reminders[reminder_id]
        if before is after or before == after:
            continue
        if not isinstance(before, dict) or not isinstance(after, dict):
            return False
        before_count = before.get("cooldown_skip_count")
        after_count = after.get("cooldown_skip_count")
        if (
            not isinstance(before_count, int)
            or not isinstance(after_count, int)
            or after_count <= before_count
        ):
            return False
        before_payload = {
            key: value
            for key, value in before.items()
            if key not in {"cooldown_skip_count", "updated_at"}
        }
        after_payload = {
            key: value
            for key, value in after.items()
            if key not in {"cooldown_skip_count", "updated_at"}
        }
        if before_payload != after_payload:
            return False
        changed = True
    return changed


def _normalize_storage(data: Any) -> StoredData:
    """Normalize a storage document to the current shape."""
    if not isinstance(data, dict):
        return empty_storage()
    reminders = data.get("reminders", {})
    users = data.get("users", {})
    return {
        "reminders": reminders if isinstance(reminders, dict) else {},
        "users": users if isinstance(users, dict) else {},
    }

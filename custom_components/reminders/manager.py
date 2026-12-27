"""Central reminders runtime manager."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from functools import lru_cache, partial
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.event import async_call_later, async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from .const import (
    LIFECYCLE_EVENT,
    MAX_MESSAGE_LENGTH,
    MAX_TITLE_LENGTH,
    MOBILE_ACTION_EVENT,
    MOBILE_ACTION_PREFIX,
    SAVE_DELAY,
    SUPPORTED_CHANNELS,
)
from .delivery import DeliveryDispatcher, DeliveryResult
from .history import finished_cleanup_at, history_page, one_time_schedule, prune_history
from .models import (
    COMPLETION_WINDOW,
    AcknowledgementPolicy,
    ActivationType,
    DeliveryPolicy,
    EscalationAttempt,
    EscalationPolicy,
    MissedOccurrencePolicy,
    Occurrence,
    OccurrenceStatus,
    QuietHoursPolicy,
    Reminder,
    ReminderStatus,
    TriggerDurationWait,
    TriggerRepeatPolicy,
    UserPreferences,
    WhileAwaitingAcknowledgement,
    parse_history_limit,
)
from .permissions import (
    ReminderPermissionError,
    async_filter_delivery_policy_permissions,
    async_trigger_permitted,
    async_validate_delivery_policy_permission,
    async_validate_reminder_permissions,
)
from .persistent_cleanup import (
    async_finalize_persistent_delivery_cleanup,
    async_prepare_persistent_cleanup,
    schedule_mobile_cleanup,
)
from .recurrence import (
    RecurrenceRule,
    first_due,
    next_due_after,
    occurrence_number,
)
from .storage import (
    ReminderStore,
    StorageSnapshot,
    StoredData,
    deserialize_storage,
    prepare_storage,
    serialize_storage,
)
from .triggers.models import TriggerDefinition, TriggerType, trigger_summary
from .triggers.registry import TriggerRegistry

_LOGGER = logging.getLogger(__name__)


class ReminderNotFoundError(KeyError):
    """Raised when a reminder does not exist."""


class ReminderValidationError(ValueError):
    """Raised when reminder input is invalid."""


@dataclass(frozen=True, slots=True, eq=False)
class _DeliveryOutcome:
    """One completed provider call. Only its storage write may be retried."""

    reminder_id: str
    claim: Occurrence
    result: DeliveryResult
    completed_at: datetime
    suppressed: tuple[str, ...]
    ack_required: bool
    historical: bool = False
    attempt: EscalationAttempt | None = None


class ReminderManager:
    """Own reminder state, persistence, scheduling, history, and delivery."""

    def __init__(
        self,
        hass: HomeAssistant,
        store: ReminderStore,
        dispatcher: DeliveryDispatcher,
    ) -> None:
        self._hass = hass
        self._store = store
        self._committed_snapshot: StorageSnapshot | None = None
        self._dispatcher = dispatcher
        self._reminders: dict[str, Reminder] = {}
        self._users: dict[str, UserPreferences] = {}
        self._lock = asyncio.Lock()
        self._unsub_timer: Callable[[], None] | None = None
        self._timer_token: object | None = None
        self._scheduled_for: datetime | None = None
        self._scheduler_retry_at: datetime | None = None
        self._scheduler_failures = 0
        self._pending_results: set[_DeliveryOutcome] = set()
        self._draining = False
        self._active_deliveries: set[asyncio.Future[None]] = set()
        self._unsent_claims: set[tuple[str, str]] = set()
        # The limit applies across overlapping timer callbacks and due-now edits.
        self._delivery_slots = asyncio.Semaphore(4)
        self._retry_slots = asyncio.Semaphore(2)
        self._queued_retries: set[tuple[str, str]] = set()
        self._next_history_cleanup: datetime | None = None
        self._loaded = False
        self._unloaded = False
        self._listeners: set[Callable[[frozenset[str]], None]] = set()
        self._trigger_registry = TriggerRegistry(hass, self._async_trigger_callback)
        self._trigger_duration_timers: dict[tuple[str, str], Callable[[], None]] = {}
        self._trigger_duration_timer_tokens: dict[tuple[str, str], object] = {}
        self._unsub_mobile_actions: Callable[[], None] | None = None

    @property
    def scheduled_for(self) -> datetime | None:
        """Return the timestamp of the sole scheduled callback."""
        return self._scheduled_for

    @property
    def trigger_listener_count(self) -> int:
        """Return the number of deduplicated runtime trigger listeners."""
        return self._trigger_registry.listener_count

    async def async_load(self) -> None:
        """Load once, recover interrupted/overdue work, and schedule next due."""
        async with self._lock:
            if self._loaded:
                return
            data = await self._store.async_load()
            self._reminders, self._users = deserialize_storage(data)
            if isinstance(self._store, ReminderStore):
                self._store.preserve_unreadable(data, self._reminders, self._users)
            now = dt_util.utcnow()
            self._next_history_cleanup = now + timedelta(days=1)
            retained = {
                key: self._prune_history(value, self._users, now)
                for key, value in self._reminders.items()
            }
            if any(
                value is not self._reminders[key] for key, value in retained.items()
            ):
                await self._async_persist_state(retained, self._users)
            self._loaded = True
            bus = getattr(self._hass, "bus", None)
            listen = getattr(bus, "async_listen", None)
            if callable(listen):
                self._unsub_mobile_actions = listen(
                    MOBILE_ACTION_EVENT, self._mobile_action_received
                )
        await self._trigger_registry.async_sync(self._reminders.values())
        await self._async_restore_trigger_durations()
        await self._async_recover_unstarted_waits()
        await self._async_evaluate_immediate()
        await self._async_process_due(dt_util.utcnow(), recover_missed=True)

    @contextmanager
    def _track_delivery(self) -> Iterator[None]:
        """Keep a provider call and its final write together across a reload."""
        done = asyncio.get_running_loop().create_future()
        self._active_deliveries.add(done)
        try:
            yield
        finally:
            self._active_deliveries.remove(done)
            done.set_result(None)

    async def async_unload(self) -> None:
        """Stop new sends and drain calls already handed to a provider."""
        async with self._lock:
            self._draining = True
            self._cancel_timer()
        # The provider has its own timeouts. Its outcome needs the manager
        # lock to commit. Queued claims can be recovered by the next load.
        if self._active_deliveries:
            await asyncio.wait(self._active_deliveries)
        async with self._lock:
            if self._unloaded:
                return
            if self._pending_results:
                try:
                    await self._async_save_pending_results()
                except Exception:
                    _LOGGER.exception("Unable to save delivery results on unload")
            self._unloaded = True
            self._pending_results.clear()
            self._unsent_claims.clear()
            for cancel in self._trigger_duration_timers.values():
                cancel()
            self._trigger_duration_timers.clear()
            self._trigger_duration_timer_tokens.clear()
            self._listeners.clear()
            if self._unsub_mobile_actions is not None:
                self._unsub_mobile_actions()
                self._unsub_mobile_actions = None
            if isinstance(self._store, ReminderStore):
                try:
                    await self._store.async_flush()
                except Exception:
                    _LOGGER.exception("Unable to flush cooldown counts on unload")
        await self._trigger_registry.async_unload()

    async def _async_save_pending_results(self) -> None:
        """Give known outcomes a final write together before losing their timer."""
        candidate = dict(self._reminders)
        recorded: list[_DeliveryOutcome] = []
        for outcome in self._pending_results:
            current = candidate.get(outcome.reminder_id)
            if current is None:
                continue
            item = _find_occurrence(current, outcome.claim.id)
            if item is not None:
                updated = _record_outcome(current, item, outcome)
                if updated is not None:
                    candidate[current.id] = updated
                    recorded.append(outcome)
        if recorded:
            await self._async_persist_state(candidate, self._users)
            for outcome in recorded:
                self._fire_delivery_event(candidate[outcome.reminder_id], outcome)

    def async_subscribe(
        self, listener: Callable[[frozenset[str]], None]
    ) -> Callable[[], None]:
        """Subscribe to privacy-preserving state invalidations."""
        self._listeners.add(listener)

        def unsubscribe() -> None:
            self._listeners.discard(listener)

        return unsubscribe

    async def async_create(
        self,
        *,
        user_id: str,
        title: str,
        due: datetime,
        message: str | None = None,
        delivery_policy: DeliveryPolicy | None = None,
        acknowledgement_policy: AcknowledgementPolicy = AcknowledgementPolicy.DEFAULT,
        quiet_hours_policy: QuietHoursPolicy = QuietHoursPolicy.RESPECT,
        deliver_when: TriggerDefinition | dict[str, Any] | None = None,
        complete_when: TriggerDefinition | dict[str, Any] | None = None,
        escalation: EscalationPolicy | dict[str, Any] | None = None,
        source: str | None = None,
        source_id: str | None = None,
        source_event: str | None = None,
        managed_externally: bool = False,
        allow_manual_completion: bool = False,
        external_actions: list[dict[str, str]] | tuple[dict[str, str], ...] = (),
        expires_after_seconds: int | None = None,
        delivery_triggers: tuple[dict[str, Any], ...] = (),
        delivery_conditions: tuple[dict[str, Any], ...] = (),
        completion_triggers: tuple[dict[str, Any], ...] = (),
    ) -> Reminder:
        """Create and schedule a one-shot reminder."""
        due = _normalize_due(due)
        _validate_policy(delivery_policy)
        _validate_title(title)
        message = _validate_message(message)
        delivery_trigger = _coerce_trigger(deliver_when)
        completion_trigger = _coerce_trigger(complete_when)
        escalation_policy = _coerce_escalation(escalation)
        source, source_id, source_event = _validate_source_metadata(
            source, source_id, source_event
        )
        source_actions = _validate_external_actions(
            external_actions, managed_externally
        )
        expiry_window = _validate_expiry_window(expires_after_seconds)
        now = dt_util.utcnow()
        occurrence = _new_occurrence(due)
        reminder = Reminder(
            id=str(uuid4()),
            user_id=user_id,
            title=title.strip(),
            message=message,
            due=due,
            scheduled_due=due,
            created_at=now,
            updated_at=now,
            delivery_policy=delivery_policy,
            acknowledgement_policy=acknowledgement_policy,
            quiet_hours_policy=quiet_hours_policy,
            current_occurrence_id=occurrence.id,
            occurrence_history=(occurrence,),
            deliver_when=delivery_trigger,
            deliver_when_summary=(
                self._summary(delivery_trigger) if delivery_trigger else None
            ),
            complete_when=completion_trigger,
            complete_when_summary=(
                self._summary(completion_trigger) if completion_trigger else None
            ),
            escalation=escalation_policy,
            source=source,
            source_id=source_id,
            source_event=source_event,
            managed_externally=managed_externally,
            allow_manual_completion=allow_manual_completion,
            external_actions=source_actions,
            expires_after_seconds=expiry_window,
            delivery_triggers=delivery_triggers,
            delivery_conditions=delivery_conditions,
            completion_triggers=completion_triggers,
        )
        await self._async_add(reminder)
        if due <= now:
            await self._async_process_due(now)
        self._notify_changed({user_id})
        return await self.async_get(reminder.id)

    async def async_create_recurring(
        self,
        *,
        user_id: str,
        title: str,
        recurrence: RecurrenceRule,
        message: str | None = None,
        delivery_policy: DeliveryPolicy | None = None,
        acknowledgement_policy: AcknowledgementPolicy = AcknowledgementPolicy.DEFAULT,
        quiet_hours_policy: QuietHoursPolicy = QuietHoursPolicy.RESPECT,
        deliver_when: TriggerDefinition | dict[str, Any] | None = None,
        complete_when: TriggerDefinition | dict[str, Any] | None = None,
        escalation: EscalationPolicy | dict[str, Any] | None = None,
        source: str | None = None,
        source_id: str | None = None,
        source_event: str | None = None,
        managed_externally: bool = False,
        allow_manual_completion: bool = False,
        external_actions: list[dict[str, str]] | tuple[dict[str, str], ...] = (),
        missed_occurrence_policy: MissedOccurrencePolicy = (
            MissedOccurrencePolicy.REMIND_ON_STARTUP
        ),
        expires_after_seconds: int | None = None,
        delivery_triggers: tuple[dict[str, Any], ...] = (),
        delivery_conditions: tuple[dict[str, Any], ...] = (),
        completion_triggers: tuple[dict[str, Any], ...] = (),
    ) -> Reminder:
        """Create and durably persist an anchored recurring reminder."""
        _validate_policy(delivery_policy)
        _validate_title(title)
        message = _validate_message(message)
        delivery_trigger = _coerce_trigger(deliver_when)
        completion_trigger = _coerce_trigger(complete_when)
        escalation_policy = _coerce_escalation(escalation)
        source, source_id, source_event = _validate_source_metadata(
            source, source_id, source_event
        )
        source_actions = _validate_external_actions(
            external_actions, managed_externally
        )
        expiry_window = _validate_expiry_window(expires_after_seconds)
        now = dt_util.utcnow()
        due = first_due(recurrence, now)
        occurrence = _new_occurrence(due)
        reminder = Reminder(
            id=str(uuid4()),
            user_id=user_id,
            title=title.strip(),
            message=message,
            due=due,
            scheduled_due=due,
            created_at=now,
            updated_at=now,
            delivery_policy=delivery_policy,
            recurrence=recurrence,
            acknowledgement_policy=acknowledgement_policy,
            quiet_hours_policy=quiet_hours_policy,
            current_occurrence_id=occurrence.id,
            current_occurrence_number=occurrence_number(recurrence, due),
            occurrence_history=(occurrence,),
            deliver_when=delivery_trigger,
            deliver_when_summary=(
                self._summary(delivery_trigger) if delivery_trigger else None
            ),
            complete_when=completion_trigger,
            complete_when_summary=(
                self._summary(completion_trigger) if completion_trigger else None
            ),
            escalation=escalation_policy,
            source=source,
            source_id=source_id,
            source_event=source_event,
            managed_externally=managed_externally,
            allow_manual_completion=allow_manual_completion,
            external_actions=source_actions,
            missed_occurrence_policy=MissedOccurrencePolicy(missed_occurrence_policy),
            expires_after_seconds=expiry_window,
            delivery_triggers=delivery_triggers,
            delivery_conditions=delivery_conditions,
            completion_triggers=completion_triggers,
        )
        await self._async_add(reminder)
        self._notify_changed({user_id})
        return await self.async_get(reminder.id)

    async def async_create_triggered(
        self,
        *,
        user_id: str,
        title: str,
        trigger: TriggerDefinition | dict[str, Any],
        message: str | None = None,
        delivery_policy: DeliveryPolicy | None = None,
        acknowledgement_policy: AcknowledgementPolicy = AcknowledgementPolicy.DEFAULT,
        quiet_hours_policy: QuietHoursPolicy = QuietHoursPolicy.RESPECT,
        repeat_policy: TriggerRepeatPolicy = TriggerRepeatPolicy.ONCE,
        fire_if_already_matching: bool = False,
        while_awaiting_acknowledgement: WhileAwaitingAcknowledgement = (
            WhileAwaitingAcknowledgement.SKIP
        ),
        cooldown_seconds: int = 0,
        available_from: datetime | None = None,
        expires_at: datetime | None = None,
        trigger_description: str | None = None,
        complete_when: TriggerDefinition | dict[str, Any] | None = None,
        escalation: EscalationPolicy | dict[str, Any] | None = None,
        source: str | None = None,
        source_id: str | None = None,
        source_event: str | None = None,
        managed_externally: bool = False,
        allow_manual_completion: bool = False,
        external_actions: list[dict[str, str]] | tuple[dict[str, str], ...] = (),
    ) -> Reminder:
        """Create and durably arm a listener-backed triggered reminder."""
        _validate_policy(delivery_policy)
        _validate_title(title)
        message = _validate_message(message)
        definition = (
            trigger
            if isinstance(trigger, TriggerDefinition)
            else TriggerDefinition.from_dict(trigger)
        )
        available = _normalize_optional_time(available_from)
        expiry = _normalize_optional_time(expires_at)
        _validate_trigger_options(cooldown_seconds, available, expiry)
        completion_trigger = _coerce_trigger(complete_when)
        escalation_policy = _coerce_escalation(escalation)
        source, source_id, source_event = _validate_source_metadata(
            source, source_id, source_event
        )
        source_actions = _validate_external_actions(
            external_actions, managed_externally
        )
        now = dt_util.utcnow()
        status = _trigger_waiting_status(now, available, expiry)
        reminder = Reminder(
            id=str(uuid4()),
            user_id=user_id,
            title=title.strip(),
            message=message,
            due=None,
            created_at=now,
            updated_at=now,
            status=status,
            delivery_policy=delivery_policy,
            acknowledgement_policy=acknowledgement_policy,
            quiet_hours_policy=quiet_hours_policy,
            activation_type=ActivationType.TRIGGER,
            trigger=definition,
            trigger_summary=self._summary(definition),
            trigger_description=(
                trigger_description.strip() if trigger_description else None
            ),
            repeat_policy=repeat_policy,
            fire_if_already_matching=fire_if_already_matching,
            while_awaiting_acknowledgement=while_awaiting_acknowledgement,
            cooldown_seconds=cooldown_seconds,
            available_from=available,
            expires_at=expiry,
            complete_when=completion_trigger,
            complete_when_summary=(
                self._summary(completion_trigger) if completion_trigger else None
            ),
            escalation=escalation_policy,
            source=source,
            source_id=source_id,
            source_event=source_event,
            managed_externally=managed_externally,
            allow_manual_completion=allow_manual_completion,
            external_actions=source_actions,
        )
        await self._async_add(reminder)
        await self._async_evaluate_immediate({reminder.id})
        self._notify_changed({user_id})
        return await self.async_get(reminder.id)

    async def _async_add(self, reminder: Reminder) -> None:
        if any(
            (
                reminder.delivery_triggers,
                reminder.delivery_conditions,
                reminder.completion_triggers,
            )
        ):
            # Validate the complete native configuration before the first store
            # commit or due-time delivery, avoiding create-then-attach races.
            from .native_automation import (
                async_validate_native_conditions,
                async_validate_native_triggers,
            )
            from .native_manager import _validate_native_rule_resources

            rules = _validate_native_rule_resources(
                delivery_triggers=reminder.delivery_triggers,
                delivery_conditions=reminder.delivery_conditions,
                completion_triggers=reminder.completion_triggers,
            )
            reminder = reminder.updated(**rules)
            await async_validate_native_triggers(
                self._hass, list(reminder.delivery_triggers)
            )
            await async_validate_native_conditions(
                self._hass, list(reminder.delivery_conditions)
            )
            await async_validate_native_triggers(
                self._hass, list(reminder.completion_triggers)
            )
        await self._async_validate_security(reminder)
        async with self._lock:
            candidate = dict(self._reminders)
            candidate[reminder.id] = reminder
            await self._async_persist_state(candidate, self._users)
            if reminder.due is not None:
                self._reschedule_if_needed(reminder.due)
            else:
                self._reschedule(force=True)
        await self._trigger_registry.async_sync(self._reminders.values())

    async def async_get(self, reminder_id: str) -> Reminder:
        """Get one reminder."""
        async with self._lock:
            return self._require(reminder_id)

    async def async_list_page(
        self,
        *,
        user_id: str | None = None,
        pending_only: bool = False,
        due_after: datetime | None = None,
        due_before: datetime | None = None,
        query: str | None = None,
        recurring: bool | None = None,
        activation_type: ActivationType | None = None,
        statuses: set[ReminderStatus] | None = None,
        include_pending_snoozes: bool = False,
        source: str | None = None,
        source_id: str | None = None,
        limit: int = 500,
        offset: int = 0,
        predicate: Callable[[Reminder], bool] | None = None,
        project_due: Callable[[Reminder], datetime | None] | None = None,
    ) -> tuple[list[Reminder], int]:
        """Return one filtered reminder page and its pre-pagination total."""
        after = _normalize_due(due_after) if due_after else None
        before = _normalize_due(due_before) if due_before else None
        needle = query.casefold().strip() if query else None
        if limit < 1 or limit > 1000 or offset < 0:
            raise ReminderValidationError("Invalid list limit or offset")
        async with self._lock:
            values = [
                reminder
                for reminder in self._reminders.values()
                if (user_id is None or reminder.user_id == user_id)
                and (not pending_only or reminder.status is ReminderStatus.PENDING)
                and (
                    recurring is None or (reminder.recurrence is not None) is recurring
                )
                and (
                    statuses is None
                    or reminder.status in statuses
                    or (include_pending_snoozes and bool(reminder.pending_snoozes))
                )
                and (source is None or reminder.source == source)
                and (source_id is None or reminder.source_id == source_id)
                and (predicate is None or predicate(reminder))
                and (
                    activation_type is None
                    or reminder.activation_type is activation_type
                )
                and (
                    needle is None
                    or needle in reminder.title.casefold()
                    or needle in (reminder.message or "").casefold()
                )
            ]

        # Immutable, authorized snapshot. Project and sort before pagination.
        def select() -> tuple[list[Reminder], int]:
            matches = []
            for item in values:
                due = project_due(item) if project_due else item.due
                if after is not None and (due is None or due < after):
                    continue
                if before is not None and (due is None or due > before):
                    continue
                matches.append((due is None, due or item.created_at, item.id, item))
            matches.sort(key=lambda entry: entry[:3])
            return [entry[3] for entry in matches[offset : offset + limit]], len(
                matches
            )

        if project_due is not None and hasattr(self._hass, "async_add_executor_job"):
            return await self._hass.async_add_executor_job(select)
        return select()

    async def async_list(
        self,
        *,
        user_id: str | None = None,
        pending_only: bool = False,
        due_after: datetime | None = None,
        due_before: datetime | None = None,
        query: str | None = None,
        recurring: bool | None = None,
        activation_type: ActivationType | None = None,
        statuses: set[ReminderStatus] | None = None,
        source: str | None = None,
        source_id: str | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> list[Reminder]:
        """List bounded reminders with backend-supported filters."""
        page, _ = await self.async_list_page(
            user_id=user_id,
            pending_only=pending_only,
            due_after=due_after,
            due_before=due_before,
            query=query,
            recurring=recurring,
            activation_type=activation_type,
            statuses=statuses,
            source=source,
            source_id=source_id,
            limit=limit,
            offset=offset,
        )
        return page

    async def async_history(
        self,
        *,
        user_id: str | None,
        query: str | None = None,
        statuses: set[OccurrenceStatus] | None = None,
        due_after: datetime | None = None,
        due_before: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return a filtered bounded occurrence-history page."""
        if limit < 1 or limit > 200 or offset < 0:
            raise ReminderValidationError("Invalid history limit or offset")
        after = _normalize_due(due_after) if due_after else None
        before = _normalize_due(due_before) if due_before else None
        needle = query.casefold().strip() if query else None
        # Snapshot immutable records and user settings in one lock acquisition.
        # Neither the scan nor formatting the selected rows blocks a writer.
        async with self._lock:
            records = tuple(
                item
                for item in self._reminders.values()
                if user_id is None or item.user_id == user_id
            )
            users = dict(self._users)
        select = partial(
            history_page,
            records,
            users,
            now=dt_util.utcnow(),
            needle=needle,
            statuses=frozenset(statuses) if statuses is not None else None,
            after=after,
            before=before,
            limit=limit,
            offset=offset,
        )
        if sum(len(item.occurrence_history) for item in records) >= 1000:
            if not hasattr(self._hass, "async_add_executor_job"):
                return await asyncio.to_thread(select)
            return await self._hass.async_add_executor_job(select)
        return select()

    async def async_update(
        self,
        reminder_id: str,
        *,
        expected_user_id: str | None = None,
        **changes: Any,
    ) -> Reminder:
        """Update mutable fields and reschedule while retaining prior history."""
        expiry_window_changed = "expires_after_seconds" in changes
        async with self._lock:
            current = self._require(reminder_id, expected_user_id=expected_user_id)
            if current.status is ReminderStatus.DELIVERING:
                raise ReminderValidationError("Reminder is currently being delivered")
            allowed = {
                "title",
                "message",
                "due",
                "delivery_policy",
                "user_id",
                "restore_schedule",
                "recurrence",
                "acknowledgement_policy",
                "quiet_hours_policy",
                "activation_type",
                "trigger",
                "trigger_description",
                "repeat_policy",
                "fire_if_already_matching",
                "while_awaiting_acknowledgement",
                "cooldown_seconds",
                "available_from",
                "expires_at",
                "deliver_when",
                "complete_when",
                "escalation",
                "source",
                "source_id",
                "source_event",
                "managed_externally",
                "allow_manual_completion",
                "external_actions",
                "missed_occurrence_policy",
                "expires_after_seconds",
            }
            unknown = set(changes) - allowed
            if unknown:
                raise ReminderValidationError(f"Unsupported fields: {sorted(unknown)}")
            if "title" in changes:
                changes["title"] = str(changes["title"]).strip()
                _validate_title(changes["title"])
            if "message" in changes:
                changes["message"] = _validate_message(changes["message"])
            if {"source", "source_id", "source_event"}.intersection(changes):
                changes["source"], changes["source_id"], changes["source_event"] = (
                    _validate_source_metadata(
                        changes.get("source", current.source),
                        changes.get("source_id", current.source_id),
                        changes.get("source_event", current.source_event),
                    )
                )
            if "managed_externally" in changes or "external_actions" in changes:
                changes["external_actions"] = _validate_external_actions(
                    changes.get("external_actions", current.external_actions),
                    bool(changes.get("managed_externally", current.managed_externally)),
                )
            _validate_policy(changes.get("delivery_policy"))
            _normalize_edit_policies(changes)
            now = dt_util.utcnow()
            history = list(current.occurrence_history)
            active = _find_occurrence(current, current.current_occurrence_id)
            target_type = ActivationType(
                changes.pop("activation_type", current.activation_type)
            )
            time_rearmed = False
            _normalize_schedule_edit(current, changes)
            if "available_from" in changes:
                changes["available_from"] = _normalize_optional_time(
                    changes["available_from"]
                )
            if "expires_at" in changes:
                changes["expires_at"] = _normalize_optional_time(changes["expires_at"])
            available = changes.get("available_from", current.available_from)
            expiry = changes.get("expires_at", current.expires_at)
            cooldown = int(changes.get("cooldown_seconds", current.cooldown_seconds))
            _validate_trigger_options(cooldown, available, expiry)
            changes["cooldown_seconds"] = cooldown
            if "trigger" in changes and not isinstance(
                changes["trigger"], TriggerDefinition
            ):
                changes["trigger"] = TriggerDefinition.from_dict(changes["trigger"])
            for field_name in ("deliver_when", "complete_when"):
                if field_name in changes:
                    changes[field_name] = _coerce_trigger(changes[field_name])
                    if changes[field_name] == getattr(current, field_name):
                        del changes[field_name]
                        continue
                    changes[f"{field_name}_summary"] = (
                        self._summary(changes[field_name])
                        if changes[field_name] is not None
                        else None
                    )
                    changes["trigger_duration_waits"] = tuple(
                        wait
                        for wait in changes.get(
                            "trigger_duration_waits", current.trigger_duration_waits
                        )
                        if wait.role != field_name
                    )
            if "missed_occurrence_policy" in changes:
                changes["missed_occurrence_policy"] = MissedOccurrencePolicy(
                    changes["missed_occurrence_policy"]
                )
            if "expires_after_seconds" in changes:
                changes["expires_after_seconds"] = _validate_expiry_window(
                    changes["expires_after_seconds"]
                )
            if "repeat_policy" in changes:
                changes["repeat_policy"] = TriggerRepeatPolicy(changes["repeat_policy"])
            if "while_awaiting_acknowledgement" in changes:
                changes["while_awaiting_acknowledgement"] = (
                    WhileAwaitingAcknowledgement(
                        changes["while_awaiting_acknowledgement"]
                    )
                )
            for unchanged in (
                "trigger",
                "repeat_policy",
                "fire_if_already_matching",
                "available_from",
                "expires_at",
            ):
                if unchanged in changes and changes[unchanged] == getattr(
                    current, unchanged
                ):
                    changes.pop(unchanged)
            trigger_fields = {
                "trigger",
                "repeat_policy",
                "fire_if_already_matching",
                "available_from",
                "expires_at",
            }
            rearm_trigger = target_type is ActivationType.TRIGGER and (
                current.activation_type is not ActivationType.TRIGGER
                or bool(trigger_fields.intersection(changes))
            )
            if target_type is ActivationType.TRIGGER:
                if changes.get("deliver_when") is not None:
                    raise ReminderValidationError(
                        "Delivery triggers require a time-based reminder"
                    )
                # Converting from HA-native activation to a classic trigger must
                # remove the former listener; never leave two activation paths.
                if "trigger" in changes and current.activation_triggers:
                    changes["activation_triggers"] = ()
                if "due" in changes or "recurrence" in changes:
                    raise ReminderValidationError(
                        "Triggered reminders cannot have due or recurrence fields"
                    )
                definition = changes.get("trigger", current.trigger)
                if (
                    not isinstance(definition, TriggerDefinition)
                    and not current.activation_triggers
                ):
                    raise ReminderValidationError(
                        "A trigger definition is required for trigger activation"
                    )
                if (
                    rearm_trigger
                    and active
                    and active.status
                    in {
                        OccurrenceStatus.SCHEDULED,
                        OccurrenceStatus.WAITING_FOR_CONTEXT,
                    }
                ):
                    history = _replace_occurrence(
                        history, active.updated(status=OccurrenceStatus.CANCELLED)
                    )
                changes.update(
                    activation_type=ActivationType.TRIGGER,
                    trigger=definition,
                    trigger_summary=self._summary(definition)
                    if definition is not None
                    else current.trigger_summary,
                    due=None if rearm_trigger else current.due,
                    recurrence=None,
                    scheduled_due=None if rearm_trigger else current.scheduled_due,
                    current_occurrence_id=(
                        None if rearm_trigger else current.current_occurrence_id
                    ),
                    paused=False,
                    paused_at=None,
                )
                if current.activation_type is ActivationType.TIME:
                    changes.update(
                        delivery_triggers=(),
                        deliver_when=None,
                        deliver_when_summary=None,
                    )
                if rearm_trigger:
                    changes.update(
                        status=_trigger_waiting_status(now, available, expiry),
                        last_triggered_at=None,
                        snoozed_until=None,
                        immediate_evaluated=False,
                        trigger_duration_waits=(),
                    )
                else:
                    changes["status"] = current.status
            elif "recurrence" in changes or "due" in changes:
                history, time_rearmed = _apply_schedule_change(current, changes, now)
            elif target_type is ActivationType.TIME:
                if current.activation_type is ActivationType.TRIGGER:
                    raise ReminderValidationError(
                        "Changing to time activation requires a due time"
                    )
                changes["activation_type"] = ActivationType.TIME
            history, time_rearmed = _apply_occurrence_edits(
                current,
                changes,
                history,
                now,
                time_rearmed,
                gate_changed="deliver_when" in changes and not rearm_trigger,
            )
            changes["occurrence_history"] = tuple(history)
            changes.setdefault(
                "status",
                ReminderStatus.PENDING if time_rearmed else current.status,
            )
            updated = current.updated(**changes, updated_at=now)
            if time_rearmed:
                updated = updated.updated(delivered_at=None, delivery_errors=())
            await self._async_validate_security(updated)
            candidate = dict(self._reminders)
            candidate[reminder_id] = updated
            await self._async_persist_state(candidate, self._users)
            updated = self._reminders[reminder_id]
            self._reschedule(force=True)
        self._cancel_trigger_duration_timers(reminder_id)
        await self._trigger_registry.async_sync(self._reminders.values())
        if expiry_window_changed:
            await self._async_process_occurrence_expiry(dt_util.utcnow())
            updated = await self.async_get(reminder_id)
        if not updated.immediate_evaluated:
            await self._async_evaluate_immediate({updated.id})
        await self._async_restore_trigger_durations({updated.id})
        if updated.due is not None and updated.due <= dt_util.utcnow():
            await self._async_process_due(dt_util.utcnow())
        self._notify_changed({current.user_id, updated.user_id})
        return await self.async_get(updated.id)

    async def async_delete(
        self, reminder_id: str, *, expected_user_id: str | None = None
    ) -> None:
        """Delete a reminder or recurring series using legacy delete semantics."""
        async with self._lock:
            reminder = self._require(reminder_id, expected_user_id=expected_user_id)
            # A failed permission lookup has not contacted any provider. Only
            # this queued claim can be cancelled while marked as delivering.
            unsent = (reminder_id, reminder.current_occurrence_id or "")
            if (
                reminder.status is ReminderStatus.DELIVERING
                and unsent not in self._unsent_claims
            ):
                raise ReminderValidationError("Reminder is currently being delivered")
            candidate = dict(self._reminders)
            del candidate[reminder_id]
            await self._async_persist_state(candidate, self._users)
            self._unsent_claims.discard(unsent)
            self._reschedule(force=True)
        self._cancel_trigger_duration_timers(reminder_id)
        await self._trigger_registry.async_sync(self._reminders.values())
        self._notify_changed({reminder.user_id})
        self._fire_lifecycle_event(reminder, "deleted")

    async def async_pause(
        self, reminder_id: str, *, expected_user_id: str | None = None
    ) -> Reminder:
        """Pause an anchored recurring series without changing its rule."""
        now = dt_util.utcnow()
        async with self._lock:
            current = self._require(reminder_id, expected_user_id=expected_user_id)
            if current.recurrence is None:
                raise ReminderValidationError("Only recurring reminders can be paused")
            if current.status is ReminderStatus.DELIVERING:
                raise ReminderValidationError("Reminder is currently being delivered")
            if current.paused:
                return current
            history = list(current.occurrence_history)
            active = _find_occurrence(current, current.current_occurrence_id)
            preserve_scheduled = (
                active is not None
                and active.status is OccurrenceStatus.SCHEDULED
                and active.due > now
            )
            # A finite series keeps its last delivered row as the target of
            # Dismiss and Done even though there is no later date to schedule.
            preserve_final = active is not None and active.status in {
                OccurrenceStatus.DELIVERED,
                OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
            }
            last_due = current.last_occurrence_due
            last_status = current.last_occurrence_status
            if (
                active is not None
                and active.status is OccurrenceStatus.WAITING_FOR_CONTEXT
            ):
                last_due, last_status = active.scheduled_due, ReminderStatus.CANCELLED
                history = _replace_occurrence(
                    history,
                    active.updated(
                        status=OccurrenceStatus.CANCELLED,
                        completed_at=now,
                        completion_reason="series_paused",
                    ),
                )
            elif (
                active is not None
                and active.status is OccurrenceStatus.SCHEDULED
                and not preserve_scheduled
            ):
                last_due, last_status = active.scheduled_due, ReminderStatus.SKIPPED
                history = _replace_occurrence(
                    history,
                    active.updated(
                        status=OccurrenceStatus.SKIPPED,
                        completed_at=now,
                        completion_reason="paused_occurrence_missed",
                    ),
                )
            preserved_scheduled_due = None
            preserved_occurrence_id = None
            if preserve_scheduled or preserve_final:
                assert active is not None
                preserved_scheduled_due = active.scheduled_due
                preserved_occurrence_id = active.id
            updated = current.updated(
                paused=True,
                paused_at=now,
                status=ReminderStatus.PAUSED,
                due=None,
                scheduled_due=preserved_scheduled_due,
                current_occurrence_id=preserved_occurrence_id,
                last_occurrence_due=last_due,
                last_occurrence_status=last_status,
                occurrence_history=tuple(history),
                trigger_duration_waits=tuple(
                    wait
                    for wait in current.trigger_duration_waits
                    if wait.role != "deliver_when"
                ),
                updated_at=now,
            )
            candidate = dict(self._reminders)
            candidate[reminder_id] = updated
            await self._async_persist_state(candidate, self._users)
            self._reschedule(force=True)
        self._cancel_trigger_duration_timers(reminder_id, "deliver_when")
        await self._trigger_registry.async_sync(self._reminders.values())
        self._notify_changed({current.user_id})
        self._fire_lifecycle_event(updated, "paused")
        return updated

    async def async_resume(
        self, reminder_id: str, *, expected_user_id: str | None = None
    ) -> Reminder:
        """Resume from the next future instant of the unchanged anchored rule."""
        now = dt_util.utcnow()
        async with self._lock:
            current = self._require(reminder_id, expected_user_id=expected_user_id)
            if current.recurrence is None:
                raise ReminderValidationError("Only recurring reminders can be resumed")
            if not current.paused:
                return current
            history = list(current.occurrence_history)
            active = _find_occurrence(current, current.current_occurrence_id)
            if (
                active is not None
                and active.status is OccurrenceStatus.SCHEDULED
                and active.due > now
            ):
                updated = current.updated(
                    paused=False,
                    paused_at=None,
                    status=ReminderStatus.PENDING,
                    due=active.due,
                    scheduled_due=active.scheduled_due,
                    current_occurrence_number=occurrence_number(
                        current.recurrence, active.scheduled_due
                    ),
                    updated_at=now,
                )
            elif active is not None and active.status is OccurrenceStatus.SCHEDULED:
                skipped = active.updated(
                    status=OccurrenceStatus.SKIPPED,
                    completed_at=now,
                    completion_reason="paused_occurrence_missed",
                )
                history = _replace_occurrence(history, skipped)
                updated = _advance_recurring_series(
                    current,
                    history,
                    resolved_due=active.scheduled_due,
                    resolved_status=ReminderStatus.SKIPPED,
                    now=now,
                ).updated(paused=False, paused_at=None)
            elif active is not None and active.status in {
                OccurrenceStatus.DELIVERED,
                OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
            }:
                updated = current.updated(
                    paused=False,
                    paused_at=None,
                    status=_reminder_status(active.status),
                    due=active.due,
                    updated_at=now,
                )
            else:
                # Skip next and Done now can resolve a future date. Never
                # regenerate that date when there was no later occurrence.
                due = next_due_after(
                    current.recurrence, max(now, current.last_occurrence_due or now)
                )
                if due is None:
                    updated = current.updated(
                        paused=False,
                        paused_at=None,
                        status=current.last_occurrence_status or ReminderStatus.SKIPPED,
                        updated_at=now,
                    )
                else:
                    occurrence = _new_occurrence(due)
                    updated = current.updated(
                        paused=False,
                        paused_at=None,
                        status=ReminderStatus.PENDING,
                        due=due,
                        scheduled_due=due,
                        current_occurrence_id=occurrence.id,
                        current_occurrence_number=occurrence_number(
                            current.recurrence, due
                        ),
                        occurrence_history=(*current.occurrence_history, occurrence),
                        updated_at=now,
                    )
            candidate = dict(self._reminders)
            candidate[reminder_id] = updated
            await self._async_persist_state(candidate, self._users)
            self._reschedule(force=True)
        await self._trigger_registry.async_sync(self._reminders.values())
        self._notify_changed({current.user_id})
        self._fire_lifecycle_event(updated, "resumed")
        await self._async_process_due(now)
        return await self.async_get(reminder_id)

    async def async_skip_next(
        self, reminder_id: str, *, expected_user_id: str | None = None
    ) -> Reminder:
        """Skip exactly the active anchored occurrence and retain series phase."""
        now = dt_util.utcnow()
        async with self._lock:
            current = self._require(reminder_id, expected_user_id=expected_user_id)
            if current.recurrence is None:
                raise ReminderValidationError("Only recurring reminders can be skipped")
            if current.paused:
                raise ReminderValidationError("Resume the series before skipping")
            active = _find_occurrence(current, current.current_occurrence_id)
            if active is None or active.status not in {
                OccurrenceStatus.SCHEDULED,
                OccurrenceStatus.WAITING_FOR_CONTEXT,
            }:
                raise ReminderValidationError(
                    "There is no scheduled occurrence to skip"
                )
            skipped = active.updated(
                status=OccurrenceStatus.SKIPPED,
                completed_at=now,
                completion_reason="user_skipped",
            )
            history = _replace_occurrence(list(current.occurrence_history), skipped)
            updated = _advance_recurring_series(
                current,
                history,
                resolved_due=active.scheduled_due,
                resolved_status=ReminderStatus.SKIPPED,
                now=now,
            )
            candidate = dict(self._reminders)
            candidate[reminder_id] = updated
            await self._async_persist_state(candidate, self._users)
            self._reschedule(force=True)
        self._cancel_trigger_duration_timers(reminder_id, "deliver_when")
        await self._trigger_registry.async_sync(self._reminders.values())
        self._notify_changed({current.user_id})
        self._fire_lifecycle_event(updated, "skipped", occurrence_id=active.id)
        return updated

    async def async_snooze(
        self,
        reminder_id: str,
        *,
        expected_user_id: str | None = None,
        due: datetime | None = None,
        duration: timedelta | None = None,
        occurrence_id: str | None = None,
    ) -> Reminder:
        """Prefer the delivered notification to a series' future placeholder."""
        if (due is None) == (duration is None):
            raise ReminderValidationError("Provide exactly one of due or duration")
        current = await self.async_get(reminder_id)
        _validate_expected_owner(current, expected_user_id)
        if current.paused:
            raise ReminderValidationError("Resume the paused series before snoozing")
        if current.status is ReminderStatus.DELIVERING:
            raise ReminderValidationError("Reminder is currently being delivered")
        if duration is not None and duration <= timedelta(0):
            raise ReminderValidationError("Snooze duration must be positive")
        if (
            occurrence_id is not None
            or current.recurrence
            or current.activation_type is ActivationType.TRIGGER
        ):
            target = (
                _snooze_target(current)
                if occurrence_id is None
                else _find_occurrence(current, occurrence_id)
            )
            if occurrence_id is not None and target is None:
                raise ReminderValidationError("Unknown occurrence_id")
            if target is not None:
                if due is not None:
                    duration = _normalize_due(due) - dt_util.utcnow()
                assert duration is not None
                updated = await self.async_snooze_occurrence(
                    reminder_id,
                    target.id,
                    duration,
                    expected_user_id=current.user_id,
                    _expected=current,
                    _due=due,
                )
                if updated is None:
                    raise ReminderValidationError(
                        "Occurrence is no longer available to snooze"
                    )
                return updated
        snapshot = current
        if current.activation_type is ActivationType.TRIGGER:
            if duration is None:
                raise ReminderValidationError(
                    "Triggered reminders can only be snoozed by duration"
                )
            now = dt_util.utcnow()
            snoozed_until = _normalize_due(now + duration)
            async with self._lock:
                current = self._require(reminder_id, expected_user_id=expected_user_id)
                if current is not snapshot:
                    raise ReminderValidationError("Reminder changed before snoozing")
                if current.expires_at is not None and current.expires_at <= now:
                    raise ReminderValidationError("Triggered reminder has expired")
                history = list(current.occurrence_history)
                active = _find_occurrence(current, current.current_occurrence_id)
                if active and active.status is OccurrenceStatus.SCHEDULED:
                    history = _replace_occurrence(
                        history,
                        active.updated(
                            status=OccurrenceStatus.CANCELLED,
                            completed_at=now,
                            completion_reason="waiting_for_next_trigger",
                        ),
                    )
                updated = _replace_trigger_duration_wait(
                    current, "activation", None
                ).updated(
                    status=_trigger_waiting_status(
                        now, current.available_from, current.expires_at
                    ),
                    due=None,
                    scheduled_due=None,
                    snoozed_until=snoozed_until,
                    last_triggered_at=(
                        None
                        if current.repeat_policy is TriggerRepeatPolicy.ONCE
                        else current.last_triggered_at
                    ),
                    occurrence_history=tuple(history),
                    current_occurrence_id=None,
                    updated_at=dt_util.utcnow(),
                )
                candidate = dict(self._reminders)
                candidate[reminder_id] = updated
                await self._async_persist_state(candidate, self._users)
                self._reschedule(force=True)
            self._cancel_trigger_duration_timers(reminder_id, "activation")
            await self._trigger_registry.async_sync(self._reminders.values())
            self._notify_changed({current.user_id})
            return updated
        new_due = due if due is not None else dt_util.utcnow() + duration  # type: ignore[operator]
        new_due = _normalize_due(new_due)
        async with self._lock:
            current = self._require(reminder_id, expected_user_id=expected_user_id)
            if current is not snapshot:
                raise ReminderValidationError("Reminder changed before snoozing")
            occurrence = _find_occurrence(current, current.current_occurrence_id)
            if occurrence is None:
                # The history limit may have removed the old row. A retained
                # one-time card can still request a fresh retry or snooze.
                if current.status is not ReminderStatus.PENDING and not (
                    current.recurrence is None
                    and current.status
                    in {ReminderStatus.FAILED, ReminderStatus.DELIVERED}
                ):
                    raise ReminderValidationError(
                        "Reminder has no occurrence to snooze"
                    )
                if current.due is None:
                    raise ReminderValidationError("Timed reminder has no due time")
                occurrence = _new_occurrence(
                    current.due,
                    scheduled_due=current.scheduled_due or current.due,
                )
                history = [*current.occurrence_history, occurrence]
            else:
                history = list(current.occurrence_history)
            if occurrence.status not in {
                OccurrenceStatus.SCHEDULED,
                OccurrenceStatus.WAITING_FOR_CONTEXT,
                OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
                OccurrenceStatus.DELIVERED,
                OccurrenceStatus.FAILED,
            }:
                raise ReminderValidationError("Reminder has no occurrence to snooze")
            if occurrence.status is OccurrenceStatus.WAITING_FOR_CONTEXT:
                occurrence = occurrence.updated(
                    status=OccurrenceStatus.SCHEDULED,
                    due=new_due,
                    context_eligible_at=None,
                    expires_at=None,
                    snoozed=True,
                    snoozed_at=dt_util.utcnow(),
                )
                history = _replace_occurrence(history, occurrence)
            elif occurrence.status is not OccurrenceStatus.SCHEDULED:
                history = _replace_occurrence(
                    history,
                    occurrence.updated(
                        status=OccurrenceStatus.CANCELLED,
                        completion_source="snooze",
                        next_escalation_at=None,
                    ),
                )
                occurrence = _new_occurrence(
                    new_due,
                    scheduled_due=(
                        current.scheduled_due if current.recurrence else new_due
                    ),
                ).updated(
                    snoozed=True,
                    snoozed_at=dt_util.utcnow(),
                    escalation_attempt_count=occurrence.escalation_attempt_count,
                )
                history.append(occurrence)
            else:
                occurrence = occurrence.updated(
                    due=new_due,
                    snoozed=True,
                    snoozed_at=dt_util.utcnow(),
                    retry_delivery=False,
                )
                history = _replace_occurrence(history, occurrence)
            updated = _replace_trigger_duration_wait(
                current, "deliver_when", None
            ).updated(
                due=new_due,
                status=ReminderStatus.PENDING,
                current_occurrence_id=occurrence.id,
                occurrence_history=tuple(history),
                delivered_at=None,
                delivery_errors=(),
                updated_at=dt_util.utcnow(),
            )
            candidate = dict(self._reminders)
            candidate[reminder_id] = updated
            await self._async_persist_state(candidate, self._users)
            self._reschedule(force=True)
        self._cancel_trigger_duration_timers(reminder_id, "deliver_when")
        if updated.due is not None and updated.due <= dt_util.utcnow():
            await self._async_process_due(dt_util.utcnow())
        await self._trigger_registry.async_sync(self._reminders.values())
        self._notify_changed({current.user_id})
        self._fire_lifecycle_event(
            current, "snoozed", occurrence_id=current.current_occurrence_id
        )
        return await self.async_get(updated.id)

    async def async_wait_for_next_trigger(
        self, reminder_id: str, *, expected_user_id: str | None = None
    ) -> Reminder:
        """Resolve the active occurrence and re-arm for a future transition."""
        async with self._lock:
            current = self._require(reminder_id, expected_user_id=expected_user_id)
            if current.activation_type is not ActivationType.TRIGGER:
                raise ReminderValidationError(
                    "Wait for next trigger is only valid for triggered reminders"
                )
            if current.status is ReminderStatus.DELIVERING:
                raise ReminderValidationError("Reminder is currently being delivered")
            history = list(current.occurrence_history)
            active = _find_occurrence(current, current.current_occurrence_id)
            if active and active.status in {
                OccurrenceStatus.SCHEDULED,
                OccurrenceStatus.DELIVERED,
                OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
                OccurrenceStatus.FAILED,
            }:
                history = _replace_occurrence(
                    history,
                    active.updated(
                        status=OccurrenceStatus.CANCELLED,
                        completed_at=dt_util.utcnow(),
                        next_escalation_at=None,
                        completion_reason="waiting_for_next_trigger",
                    ),
                )
            updated = _replace_trigger_duration_wait(
                current, "activation", None
            ).updated(
                status=_trigger_waiting_status(
                    dt_util.utcnow(), current.available_from, current.expires_at
                ),
                due=None,
                scheduled_due=None,
                current_occurrence_id=None,
                occurrence_history=tuple(history),
                snoozed_until=None,
                last_triggered_at=(
                    None
                    if current.repeat_policy is TriggerRepeatPolicy.ONCE
                    else current.last_triggered_at
                ),
                immediate_evaluated=True,
                updated_at=dt_util.utcnow(),
            )
            candidate = dict(self._reminders)
            candidate[reminder_id] = updated
            await self._async_persist_state(candidate, self._users)
            self._reschedule(force=True)
        self._cancel_trigger_duration_timers(reminder_id, "activation")
        await self._trigger_registry.async_sync(self._reminders.values())
        self._notify_changed({current.user_id})
        return updated

    async def async_snooze_occurrence(
        self,
        reminder_id: str,
        occurrence_id: str,
        duration: timedelta,
        *,
        expected_user_id: str | None = None,
        _expected: Reminder | None = None,
        _due: datetime | None = None,
    ) -> Reminder | None:
        """Snooze exactly one delivered occurrence, idempotently."""
        if duration <= timedelta(0):
            raise ReminderValidationError("Snooze duration must be positive")
        now = dt_util.utcnow()
        new_due = _normalize_due(_due if _due is not None else now + duration)
        async with self._lock:
            current = self._reminders.get(reminder_id)
            if current is None or (_expected is not None and current is not _expected):
                return None
            _validate_expected_owner(current, expected_user_id)
            if (
                current.activation_type is ActivationType.TRIGGER
                and current.expires_at is not None
                and current.expires_at <= now
            ):
                return None
            target = _find_occurrence(current, occurrence_id)
            if target is None or target.status not in {
                OccurrenceStatus.DELIVERED,
                OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
            }:
                return None
            if target.id == current.current_occurrence_id and (
                current.paused or current.status is ReminderStatus.DELIVERING
            ):
                return None
            if (
                current.activation_type is ActivationType.TRIGGER
                and current.expires_at is not None
                and new_due >= current.expires_at
            ):
                raise ReminderValidationError(
                    "Choose a snooze time before this triggered reminder expires"
                )
            history = list(current.occurrence_history)
            if target.id != current.current_occurrence_id:
                retry = target.updated(
                    due=new_due,
                    status=OccurrenceStatus.SCHEDULED,
                    delivered_at=None,
                    succeeded_channels=(),
                    failed_channels=(),
                    delivery_errors=(),
                    suppressed_channels=(),
                    acknowledgement_required=False,
                    acknowledged_at=None,
                    acknowledged_by=None,
                    completion_source=None,
                    completion_reason=None,
                    snoozed=True,
                    snoozed_at=now,
                    notification_action_token=secrets.token_urlsafe(24),
                    next_escalation_at=None,
                    redelivery_count=target.redelivery_count + 1,
                )
                history = _replace_occurrence(history, retry)
                updated = current.updated(
                    occurrence_history=tuple(history), updated_at=now
                )
                candidate = dict(self._reminders)
                candidate[reminder_id] = updated
                await self._async_persist_state(candidate, self._users)
                self._reschedule(force=True)
            else:
                history = _replace_occurrence(
                    history,
                    target.updated(
                        status=OccurrenceStatus.CANCELLED,
                        snoozed=True,
                        snoozed_at=now,
                        completion_source="snooze",
                        completion_reason="mobile_action",
                        next_escalation_at=None,
                    ),
                )
                snoozed = _new_occurrence(
                    new_due, scheduled_due=target.scheduled_due
                ).updated(
                    snoozed=True,
                    snoozed_at=now,
                    escalation_attempt_count=target.escalation_attempt_count,
                )
                history.append(snoozed)
                updated = current.updated(
                    due=new_due,
                    scheduled_due=(
                        target.scheduled_due
                        if current.recurrence is not None
                        else current.scheduled_due
                    ),
                    current_occurrence_number=(
                        occurrence_number(current.recurrence, target.scheduled_due)
                        if current.recurrence is not None
                        else current.current_occurrence_number
                    ),
                    status=(
                        ReminderStatus.WAITING_FOR_TRIGGER
                        if current.activation_type is ActivationType.TRIGGER
                        else ReminderStatus.PENDING
                    ),
                    current_occurrence_id=snoozed.id,
                    occurrence_history=tuple(history),
                    snoozed_until=(
                        new_due
                        if current.activation_type is ActivationType.TRIGGER
                        else None
                    ),
                    delivered_at=None,
                    delivery_errors=(),
                    updated_at=now,
                )
                candidate = dict(self._reminders)
                candidate[reminder_id] = updated
                await self._async_persist_state(candidate, self._users)
                self._reschedule(force=True)
        await self._trigger_registry.async_sync(self._reminders.values())
        self._notify_changed({current.user_id})
        self._fire_lifecycle_event(current, "snoozed", occurrence_id=target.id)
        return updated

    async def async_acknowledge(
        self,
        reminder_id: str,
        *,
        expected_user_id: str | None = None,
        occurrence_id: str | None = None,
        acknowledged_by: str | None = None,
        completion_source: str = "manual",
        completion_reason: str | None = None,
    ) -> Occurrence:
        """Acknowledge one delivered occurrence without changing a series schedule."""
        async with self._lock:
            reminder = self._require(reminder_id, expected_user_id=expected_user_id)
            awaiting = [
                item
                for item in reminder.occurrence_history
                if item.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
                and (occurrence_id is None or item.id == occurrence_id)
            ]
            if not awaiting:
                raise ReminderValidationError(
                    "No matching occurrence is awaiting acknowledgement"
                )
            if len(awaiting) > 1:
                raise ReminderValidationError(
                    "More than one occurrence is awaiting acknowledgement; "
                    "provide occurrence_id"
                )
            now = dt_util.utcnow()
            acknowledged = awaiting[0].updated(
                status=OccurrenceStatus.ACKNOWLEDGED,
                acknowledged_at=now,
                acknowledged_by=acknowledged_by,
                completion_source=completion_source,
                completion_reason=completion_reason,
                next_escalation_at=None,
            )
            history = _replace_occurrence(
                list(reminder.occurrence_history), acknowledged
            )
            if reminder.recurrence is not None:
                updated = _resolve_series_occurrence(
                    reminder, history, acknowledged, now
                )
            else:
                status = reminder.status
                current_occurrence_id = reminder.current_occurrence_id
                if (
                    acknowledged.id == current_occurrence_id
                    and reminder.activation_type is ActivationType.TRIGGER
                    and reminder.repeat_policy
                    is TriggerRepeatPolicy.REARM_AFTER_ACKNOWLEDGEMENT
                ):
                    status = _trigger_waiting_status(
                        now, reminder.available_from, reminder.expires_at
                    )
                    current_occurrence_id = None
                elif reminder.status is ReminderStatus.AWAITING_ACKNOWLEDGEMENT and (
                    current_occurrence_id is None
                    or acknowledged.id == current_occurrence_id
                ):
                    status = ReminderStatus.ACKNOWLEDGED
                updated = reminder.updated(
                    occurrence_history=tuple(history),
                    status=status,
                    current_occurrence_id=current_occurrence_id,
                    updated_at=now,
                )
                updated = _preserve_trigger_attention(updated, now)
            candidate = dict(self._reminders)
            candidate[reminder.id] = updated
            await self._async_persist_state(candidate, self._users)
            self._reschedule(force=True)
        await self._trigger_registry.async_sync(self._reminders.values())
        self._notify_changed({reminder.user_id})
        self._fire_lifecycle_event(
            updated,
            (
                "acknowledged"
                if completion_source != "automatic"
                else "automatically_completed"
            ),
            occurrence_id=acknowledged.id,
        )
        return acknowledged

    async def async_complete(
        self,
        reminder_id: str,
        *,
        expected_user_id: str | None = None,
        occurrence_id: str | None = None,
        completed_by: str | None = None,
        completion_source: str = "manual",
    ) -> Occurrence:
        """Record that a user explicitly completed the underlying task."""
        async with self._lock:
            reminder = self._require(reminder_id, expected_user_id=expected_user_id)
            if not reminder.allow_manual_completion:
                raise ReminderValidationError("Manual completion is not enabled")
            snoozed_ids = {row.id for row in reminder.pending_snoozes}
            candidates = [
                item
                for item in reminder.occurrence_history
                if (
                    item.status
                    in {
                        OccurrenceStatus.DELIVERED,
                        OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
                    }
                    or item.id in snoozed_ids
                    # A provider may still be sending today's retry. Its claim
                    # must not make tomorrow the only candidate for "Done".
                    or (item.snoozed and item.status is OccurrenceStatus.DELIVERING)
                    or (
                        item.status is OccurrenceStatus.SCHEDULED
                        and reminder.activation_type is ActivationType.TIME
                        and reminder.status is ReminderStatus.PENDING
                        and not reminder.paused
                        and item.id == reminder.current_occurrence_id
                    )
                )
                and (occurrence_id is None or item.id == occurrence_id)
            ]
            if occurrence_id is None:
                outstanding = [
                    item
                    for item in candidates
                    if item.status is not OccurrenceStatus.SCHEDULED
                    or item.id in snoozed_ids
                ]
                if outstanding:
                    candidates = outstanding
                elif reminder.recurrence and _recently_resolved(
                    reminder, dt_util.utcnow()
                ):
                    # A second "done" must not consume tomorrow's placeholder.
                    candidates = []
            if len(candidates) != 1:
                raise ReminderValidationError(
                    "Select exactly one active occurrence with occurrence_id."
                )
            now = dt_util.utcnow()
            completed = candidates[0].updated(
                status=OccurrenceStatus.COMPLETED,
                completed_at=now,
                completed_by=completed_by,
                completion_source=completion_source,
                completion_reason="done",
                next_escalation_at=None,
            )
            updated = _resolve_completed_occurrence(reminder, completed, now)
            candidate = dict(self._reminders)
            candidate[reminder.id] = updated
            await self._async_persist_state(candidate, self._users)
            self._reschedule(force=True)
        await self._trigger_registry.async_sync(self._reminders.values())
        self._notify_changed({reminder.user_id})
        self._fire_lifecycle_event(updated, "completed", occurrence_id=completed.id)
        return completed

    async def async_select_external_action(
        self,
        reminder_id: str,
        external_action_id: str,
        *,
        expected_user_id: str | None = None,
        occurrence_id: str | None = None,
        selected_by: str | None = None,
    ) -> Occurrence:
        """Persist and report one bounded source-defined action selection."""
        async with self._lock:
            reminder = self._require(reminder_id, expected_user_id=expected_user_id)
            valid_ids = {item["id"] for item in reminder.external_actions}
            if not reminder.managed_externally or external_action_id not in valid_ids:
                raise ReminderValidationError("Unknown external action")
            candidates = [
                item
                for item in reminder.occurrence_history
                if item.status
                in {
                    OccurrenceStatus.DELIVERED,
                    OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
                }
                and item.external_action_id is None
                and (occurrence_id is None or item.id == occurrence_id)
            ]
            if len(candidates) != 1:
                raise ReminderValidationError(
                    "Exactly one unresolved delivered occurrence is required"
                )
            now = dt_util.utcnow()
            selected = candidates[0].updated(
                external_action_id=external_action_id,
                external_action_selected_at=now,
                external_action_selected_by=selected_by,
            )
            updated = reminder.updated(
                occurrence_history=tuple(
                    _replace_occurrence(list(reminder.occurrence_history), selected)
                ),
                updated_at=now,
            )
            candidate = dict(self._reminders)
            candidate[reminder.id] = updated
            await self._async_persist_state(candidate, self._users)
        self._notify_changed({reminder.user_id})
        self._fire_lifecycle_event(
            reminder,
            "external_action",
            occurrence_id=selected.id,
            external_action_id=external_action_id,
        )
        return selected

    def _mobile_action_received(self, event: Event[Any]) -> None:
        """Dispatch an opaque mobile action token without exposing owner data."""
        action = event.data.get("action")
        if not isinstance(action, str) or not action.startswith(MOBILE_ACTION_PREFIX):
            return
        self._hass.create_task(
            self._async_handle_mobile_action(action), "reminders mobile action"
        )

    async def _async_handle_mobile_action(self, action: str) -> None:
        payload = action.removeprefix(MOBILE_ACTION_PREFIX)
        token, separator, operation = payload.partition(":")
        # The opaque token is ASCII. Other apps can publish arbitrary event
        # data and compare_digest rejects non-ASCII strings.
        if not separator or not token or not token.isascii():
            return
        match: tuple[str, str, str] | None = None
        async with self._lock:
            for reminder in self._reminders.values():
                for occurrence in reminder.occurrence_history:
                    if secrets.compare_digest(
                        occurrence.notification_action_token or "", token
                    ):
                        match = (reminder.id, occurrence.id, reminder.user_id)
                        break
                if match is not None:
                    break
        if match is None:
            return
        reminder_id, occurrence_id, expected_user_id = match
        try:
            if operation == "DONE":
                await self.async_complete(
                    reminder_id,
                    expected_user_id=expected_user_id,
                    occurrence_id=occurrence_id,
                    completed_by=None,
                    completion_source="mobile_action",
                )
            elif operation == "DISMISS":
                await self.async_acknowledge(
                    reminder_id,
                    expected_user_id=expected_user_id,
                    occurrence_id=occurrence_id,
                    acknowledged_by=None,
                    completion_source="mobile_action",
                    completion_reason="dismissed",
                )
            elif operation.startswith("EXTERNAL_"):
                await self.async_select_external_action(
                    reminder_id,
                    operation.removeprefix("EXTERNAL_"),
                    expected_user_id=expected_user_id,
                    occurrence_id=occurrence_id,
                )
            elif operation == "SNOOZE_10":
                await self.async_snooze_occurrence(
                    reminder_id,
                    occurrence_id,
                    timedelta(minutes=10),
                    expected_user_id=expected_user_id,
                )
            elif operation == "SNOOZE_60":
                await self.async_snooze_occurrence(
                    reminder_id,
                    occurrence_id,
                    timedelta(hours=1),
                    expected_user_id=expected_user_id,
                )
        except ReminderNotFoundError, ReminderValidationError:
            # Old, duplicate, forged, and already-resolved actions are safe no-ops.
            return

    async def async_fire_named_trigger(
        self, trigger_id: str, *, user_id: str
    ) -> dict[str, int | str]:
        """Activate one user's reminders indexed under a named trigger."""
        definition = TriggerDefinition.from_dict(
            {"type": TriggerType.NAMED, "trigger_id": trigger_id}
        )
        normalized = definition.trigger_id or ""
        owned = []
        async with self._lock:
            for reference in self._trigger_registry.named_references(normalized):
                reminder_id, _, role = reference.partition("::")
                reminder = self._reminders.get(reminder_id)
                if reminder is not None and reminder.user_id == user_id:
                    trigger = _trigger_for_duration_role(reminder, role or "activation")
                    if trigger == definition:
                        owned.append((reminder, role))
        result: dict[str, int | str] = {
            "trigger_id": normalized,
            "matched": len(owned),
            "activated": 0,
            "skipped_cooldown": 0,
            "skipped_inactive": 0,
            "failed": 0,
        }
        for expected, role in owned:
            try:
                # Another send in this fan-out can yield to a transfer, edit,
                # or deletion. Never apply the old hit to its replacement.
                if self._reminders.get(expected.id) is not expected:
                    outcome = "inactive"
                else:
                    outcome = await self._async_apply_trigger(
                        expected.id,
                        role,
                        "named_trigger_service",
                        {"trigger_id": normalized},
                    )
            except Exception:
                _LOGGER.exception("Error firing named reminder trigger")
                outcome = "failed"
            key = {
                "activated": "activated",
                "completed": "activated",
                "expired": "skipped_inactive",
                "cooldown": "skipped_cooldown",
                "inactive": "skipped_inactive",
                "failed": "failed",
            }[outcome]
            result[key] = int(result[key]) + 1
        return result

    async def _async_trigger_callback(
        self, reminder_id: str, cause: str, context: dict[str, Any]
    ) -> None:
        reminder_id, separator, role = reminder_id.partition("::")
        expected = self._reminders.get(reminder_id)
        if self._unloaded or expected is None:
            return
        duration_role = role if separator else "activation"
        if cause not in {"duration_started", "duration_cancelled"}:
            await self._async_apply_trigger(reminder_id, role, cause, context)
            return
        allowed = await self._async_trigger_permission_allowed(
            reminder_id, duration_role
        )
        if self._reminders.get(reminder_id) is not expected:
            return
        if not allowed or cause == "duration_cancelled":
            await self._async_clear_trigger_duration(reminder_id, duration_role)
            return
        await self._async_start_trigger_duration(
            reminder_id,
            role=duration_role,
            cause="future_transition",
            context=context,
        )

    async def _async_apply_trigger(
        self, reminder_id: str, role: str, cause: str, context: dict[str, Any]
    ) -> str:
        """Return the actual activation, delivery or completion outcome."""
        if not role:
            return await self.async_activate_trigger(
                reminder_id, cause=cause, context=context
            )
        if role == "deliver_when":
            return await self.async_activate_delivery_context(
                reminder_id, cause=cause, context=context
            )
        if role == "complete_when":
            return await self.async_complete_automatically(
                reminder_id, cause=cause, context=context
            )
        return "inactive"

    async def async_activate_delivery_context(
        self,
        reminder_id: str,
        *,
        cause: str,
        context: dict[str, Any],
        _expected_duration_wait: TriggerDurationWait | None = None,
    ) -> str:
        """Claim a context-waiting occurrence and deliver it once."""
        expected = self._reminders.get(reminder_id)
        if not await self._async_trigger_permission_allowed(
            reminder_id, "deliver_when"
        ):
            return "inactive"
        if expected is None or not await self._async_activation_conditions_match(
            expected
        ):
            return "inactive"
        now = dt_util.utcnow()
        expired = False
        async with self._lock:
            current = self._reminders.get(reminder_id)
            if (
                self._unloaded
                or current is None
                or current is not expected
                or current.status is not ReminderStatus.WAITING_FOR_CONTEXT
                or current.deliver_when is None
            ):
                return "inactive"
            current_wait = _trigger_duration_wait(current, "deliver_when")
            if (
                _expected_duration_wait is not None
                and current_wait != _expected_duration_wait
            ):
                return "inactive"
            deliver_when = current.deliver_when
            current = _replace_trigger_duration_wait(current, "deliver_when", None)
            occurrence = _find_occurrence(current, current.current_occurrence_id)
            if (
                occurrence is None
                or occurrence.status is not OccurrenceStatus.WAITING_FOR_CONTEXT
            ):
                return "inactive"
            expired = occurrence.expires_at is not None and now >= occurrence.expires_at
            if not expired:
                activated = _claim_occurrence(
                    occurrence,
                    now,
                    trigger_type=deliver_when.type.value,
                    trigger_summary=current.deliver_when_summary,
                    triggered_at=now,
                    activation_cause=cause,
                    trigger_context=_sanitise_trigger_context(context),
                )
                history = _replace_occurrence(
                    list(current.occurrence_history), activated
                )
                candidate = dict(self._reminders)
                candidate[reminder_id] = current.updated(
                    status=ReminderStatus.DELIVERING,
                    occurrence_history=tuple(history),
                    updated_at=now,
                )
                await self._async_persist_state(candidate, self._users)
        if expired:
            await self._async_process_occurrence_expiry(now)
            return "expired"
        await self._trigger_registry.async_sync(self._reminders.values())
        await self._async_deliver_claimed(reminder_id, now, activated.id)
        await self._trigger_registry.async_sync(self._reminders.values())
        return "activated"

    async def async_complete_automatically(
        self,
        reminder_id: str,
        *,
        cause: str,
        context: dict[str, Any],
        _expected_duration_wait: TriggerDurationWait | None = None,
    ) -> str:
        """Resolve the occurrence affected by a bounded completion trigger."""
        expected = self._reminders.get(reminder_id)
        if not await self._async_trigger_permission_allowed(
            reminder_id, "complete_when"
        ):
            return "inactive"
        now = dt_util.utcnow()
        async with self._lock:
            current = self._reminders.get(reminder_id)
            if (
                self._unloaded
                or current is None
                or current is not expected
                or current.complete_when is None
            ):
                return "inactive"
            current_wait = _trigger_duration_wait(current, "complete_when")
            if (
                _expected_duration_wait is not None
                and current_wait != _expected_duration_wait
            ):
                return "inactive"
            complete_when = current.complete_when
            current = _replace_trigger_duration_wait(current, "complete_when", None)
            occurrence = _automatic_completion_occurrence(current)
            if occurrence is None or occurrence.status not in {
                OccurrenceStatus.DELIVERED,
                OccurrenceStatus.SCHEDULED,
                OccurrenceStatus.WAITING_FOR_CONTEXT,
                OccurrenceStatus.DELIVERING,
                OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
            }:
                return "inactive"
            completed = occurrence.updated(
                status=OccurrenceStatus.COMPLETED,
                completed_at=now,
                completed_by=None,
                completion_source="automatic",
                completion_reason=cause,
                trigger_type=complete_when.type.value,
                trigger_summary=current.complete_when_summary,
                triggered_at=now,
                activation_cause=cause,
                trigger_context=_sanitise_trigger_context(context),
                next_escalation_at=None,
            )
            updated = _resolve_completed_occurrence(current, completed, now)
            candidate = dict(self._reminders)
            candidate[reminder_id] = updated
            await self._async_persist_state(candidate, self._users)
            self._reschedule(force=True)
        await self._trigger_registry.async_sync(self._reminders.values())
        self._notify_changed({current.user_id})
        self._fire_lifecycle_event(
            updated, "automatically_completed", occurrence_id=completed.id
        )
        return "completed"

    async def _async_activation_conditions_match(self, reminder: Reminder) -> bool:
        """Managers without an HA rule evaluator cannot accept a gated hit."""
        return not reminder.delivery_conditions

    async def async_activate_trigger(
        self,
        reminder_id: str,
        *,
        cause: str,
        context: dict[str, Any],
        _expected_duration_wait: TriggerDurationWait | None = None,
    ) -> str:
        """Claim one eligible trigger hit and route it through normal delivery."""
        expected = self._reminders.get(reminder_id)
        if not await self._async_trigger_permission_allowed(reminder_id, "activation"):
            return "inactive"
        if expected is None or not await self._async_activation_conditions_match(
            expected
        ):
            return "inactive"
        now = dt_util.utcnow()
        owner: str | None = None
        async with self._lock:
            current = self._reminders.get(reminder_id)
            if (
                self._unloaded
                or current is None
                or current is not expected
                or not current.activation_armed
                or current.trigger is None
            ):
                return "inactive"
            trigger = current.trigger
            current_wait = _trigger_duration_wait(current, "activation")
            if (
                _expected_duration_wait is not None
                and current_wait != _expected_duration_wait
            ):
                return "inactive"
            duration_pending = current_wait is not None
            if duration_pending:
                current = _replace_trigger_duration_wait(current, "activation", None)
            owner = current.user_id
            if current.expires_at is not None and now >= current.expires_at:
                updated = _expire_trigger(current, now)
                candidate = dict(self._reminders)
                candidate[reminder_id] = updated
                await self._async_persist_state(candidate, self._users)
                self._reschedule(force=True)
                outcome = "inactive"
            elif (
                current.available_from is not None and now < current.available_from
            ) or (current.snoozed_until is not None and now < current.snoozed_until):
                outcome = "inactive"
            elif (
                current.last_triggered_at is not None
                and now
                < current.last_triggered_at
                + timedelta(seconds=current.cooldown_seconds)
            ):
                candidate = dict(self._reminders)
                candidate[reminder_id] = current.updated(
                    cooldown_skip_count=current.cooldown_skip_count + 1,
                    updated_at=now,
                )
                await self._async_persist_state(candidate, self._users)
                outcome = "cooldown"
            else:
                awaiting = any(
                    item.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
                    for item in current.occurrence_history
                )
                if (
                    current.repeat_policy
                    is TriggerRepeatPolicy.REARM_AFTER_ACKNOWLEDGEMENT
                    and awaiting
                ) or (
                    current.repeat_policy is TriggerRepeatPolicy.EVERY_TRIGGER
                    and awaiting
                    and current.while_awaiting_acknowledgement
                    is WhileAwaitingAcknowledgement.SKIP
                ):
                    outcome = "inactive"
                else:
                    occurrence = _claim_occurrence(
                        _new_occurrence(now),
                        now,
                        trigger_type=trigger.type.value,
                        trigger_summary=current.trigger_summary,
                        triggered_at=now,
                        activation_cause=cause,
                        trigger_context=_sanitise_trigger_context(context),
                    )
                    history = [*current.occurrence_history, occurrence]
                    claimed = current.updated(
                        status=ReminderStatus.DELIVERING,
                        current_occurrence_id=occurrence.id,
                        occurrence_history=tuple(history),
                        last_triggered_at=now,
                        snoozed_until=None,
                        updated_at=now,
                    )
                    candidate = dict(self._reminders)
                    candidate[reminder_id] = claimed
                    await self._async_persist_state(candidate, self._users)
                    outcome = "activated"
            if (
                duration_pending
                and self._reminders.get(reminder_id) is not None
                and _trigger_duration_wait(self._reminders[reminder_id], "activation")
                is not None
            ):
                candidate = dict(self._reminders)
                candidate[reminder_id] = current.updated(updated_at=now)
                await self._async_persist_state(candidate, self._users)
        if _expected_duration_wait is None:
            self._cancel_trigger_duration_timers(reminder_id, "activation")
        await self._trigger_registry.async_sync(self._reminders.values())
        if outcome == "activated":
            await self._async_deliver_claimed(reminder_id, now, occurrence.id)
            await self._trigger_registry.async_sync(self._reminders.values())
        if owner is not None:
            self._notify_changed({owner})
        return outcome

    async def _async_evaluate_immediate(
        self, reminder_ids: set[str] | None = None
    ) -> None:
        """Safely perform each reminder's one-time already-matching evaluation."""
        candidates: list[Reminder] = []
        now = dt_util.utcnow()
        async with self._lock:
            proposed = dict(self._reminders)
            changed = False
            for reminder in self._reminders.values():
                if reminder_ids is not None and reminder.id not in reminder_ids:
                    continue
                if (
                    reminder.activation_type is not ActivationType.TRIGGER
                    or reminder.trigger is None
                    or reminder.immediate_evaluated
                    or reminder.trigger.type in {TriggerType.EVENT, TriggerType.NAMED}
                ):
                    continue
                matching = (
                    reminder.fire_if_already_matching
                    and await async_trigger_permitted(
                        self._hass, reminder.user_id, reminder.trigger
                    )
                    and self._trigger_registry.condition_is_currently_matching(
                        reminder.trigger
                    )
                )
                updated = reminder.updated(immediate_evaluated=True, updated_at=now)
                if matching and reminder.trigger.for_seconds:
                    updated = _replace_trigger_duration_wait(
                        updated,
                        "activation",
                        TriggerDurationWait(
                            "activation",
                            now,
                            "already_matching",
                            {"already_matching": True},
                        ),
                    )
                proposed[reminder.id] = updated
                changed = True
                if matching:
                    candidates.append(updated)
            if changed:
                await self._async_persist_state(proposed, self._users)
        for reminder in candidates:
            trigger = reminder.trigger
            if trigger is None:
                continue
            if trigger.for_seconds:
                self._schedule_trigger_duration(reminder, "activation")
            else:
                await self.async_activate_trigger(
                    reminder.id,
                    cause="already_matching",
                    context={"already_matching": True},
                )

    async def _async_start_trigger_duration(
        self,
        reminder_id: str,
        *,
        role: str,
        cause: str,
        context: dict[str, Any],
        expected: Reminder | None = None,
    ) -> None:
        """Persist a transition duration before installing its in-memory timer."""
        now = dt_util.utcnow()
        async with self._lock:
            current = self._reminders.get(reminder_id)
            if (
                self._unloaded
                or current is None
                or (expected is not None and current is not expected)
                or (
                    role == "deliver_when"
                    and current.status is not ReminderStatus.WAITING_FOR_CONTEXT
                )
                or (trigger := _trigger_for_duration_role(current, role)) is None
                or not trigger.for_seconds
            ):
                return
            observed_value = context.get("duration_observed_value")
            stored_context = {
                key: value
                for key, value in context.items()
                if key != "duration_observed_value"
            }
            updated = _replace_trigger_duration_wait(
                current,
                role,
                TriggerDurationWait(
                    role,
                    now,
                    cause,
                    _sanitise_trigger_context(stored_context),
                    observed_value,
                ),
            ).updated(updated_at=now)
            candidate = dict(self._reminders)
            candidate[reminder_id] = updated
            await self._async_persist_state(candidate, self._users)
        self._schedule_trigger_duration(updated, role)

    async def _async_clear_trigger_duration(
        self,
        reminder_id: str,
        role: str,
        *,
        expected_wait: TriggerDurationWait | None = None,
    ) -> None:
        """Discard durable duration progress after the condition stops matching."""
        async with self._lock:
            current = self._reminders.get(reminder_id)
            if current is None:
                return
            current_wait = _trigger_duration_wait(current, role)
            if current_wait is None or (
                expected_wait is not None and current_wait != expected_wait
            ):
                return
            updated = _replace_trigger_duration_wait(current, role, None).updated(
                updated_at=dt_util.utcnow()
            )
            candidate = dict(self._reminders)
            candidate[reminder_id] = updated
            await self._async_persist_state(candidate, self._users)
        if expected_wait is None:
            self._cancel_trigger_duration_timers(reminder_id, role)

    async def _async_restore_trigger_durations(
        self, reminder_ids: set[str] | None = None
    ) -> None:
        """Resume persisted waits from their original matching timestamps."""
        valid: list[tuple[Reminder, str]] = []
        invalid: list[tuple[str, str]] = []
        async with self._lock:
            for reminder in self._reminders.values():
                if reminder_ids is not None and reminder.id not in reminder_ids:
                    continue
                for wait in reminder.trigger_duration_waits:
                    trigger = _trigger_for_duration_role(reminder, wait.role)
                    if (
                        trigger is not None
                        and trigger.for_seconds
                        and (
                            wait.role != "deliver_when"
                            or reminder.status is ReminderStatus.WAITING_FOR_CONTEXT
                        )
                        and await async_trigger_permitted(
                            self._hass, reminder.user_id, trigger
                        )
                        and self._trigger_registry.duration_is_still_matching(
                            trigger, wait.observed_value
                        )
                    ):
                        valid.append((reminder, wait.role))
                    else:
                        invalid.append((reminder.id, wait.role))
            if invalid:
                candidate = dict(self._reminders)
                now = dt_util.utcnow()
                for reminder_id, role in invalid:
                    candidate[reminder_id] = _replace_trigger_duration_wait(
                        candidate[reminder_id], role, None
                    ).updated(updated_at=now)
                await self._async_persist_state(candidate, self._users)
        for reminder, role in valid:
            self._schedule_trigger_duration(reminder, role)

    async def _async_recover_unstarted_waits(self) -> None:
        """Restore older waits saved without a timer, starting conservatively now."""
        for reminder in tuple(self._reminders.values()):
            trigger = reminder.deliver_when
            if (
                reminder.status is ReminderStatus.WAITING_FOR_CONTEXT
                and trigger
                and trigger.for_seconds
                and not _trigger_duration_wait(reminder, "deliver_when")
                and await async_trigger_permitted(self._hass, reminder.user_id, trigger)
                and self._reminders.get(reminder.id) is reminder
                and self._trigger_registry.condition_is_currently_matching(trigger)
            ):
                await self._async_start_trigger_duration(
                    reminder.id,
                    role="deliver_when",
                    cause="already_matching",
                    context={"already_matching": True},
                    expected=reminder,
                )

    def _schedule_trigger_duration(
        self, reminder: Reminder, role: str, *, failures: int = 0
    ) -> None:
        """Install one reminder-local timer for a durable shared-listener wait."""
        trigger = _trigger_for_duration_role(reminder, role)
        wait = _trigger_duration_wait(reminder, role)
        if trigger is None or wait is None:
            return
        key = (reminder.id, role)
        self._cancel_trigger_duration_timer(key)
        token = object()
        self._trigger_duration_timer_tokens[key] = token
        remaining = max(
            0.0,
            (
                wait.started_at
                + timedelta(seconds=trigger.for_seconds)
                - dt_util.utcnow()
            ).total_seconds(),
        )

        async def elapsed(_now: datetime, reminder_id: str = reminder.id) -> None:
            if (
                self._unloaded
                or self._trigger_duration_timer_tokens.get(key) is not token
            ):
                return
            try:
                current = await self.async_get(reminder_id)
            except ReminderNotFoundError:
                self._consume_trigger_duration_timer(key, token)
                return
            if self._trigger_duration_timer_tokens.get(key) is not token:
                return
            current_wait = _trigger_duration_wait(current, role)
            if current_wait != wait:
                self._consume_trigger_duration_timer(key, token)
                return
            current_trigger = _trigger_for_duration_role(current, role)
            if (
                current_trigger is None
                or not await async_trigger_permitted(
                    self._hass, current.user_id, current_trigger
                )
                or not self._trigger_registry.duration_is_still_matching(
                    current_trigger, wait.observed_value
                )
            ):
                if self._consume_trigger_duration_timer(key, token):
                    await self._async_clear_trigger_duration(
                        reminder_id, role, expected_wait=wait
                    )
                return
            if not self._consume_trigger_duration_timer(key, token):
                return
            if role == "activation":
                outcome = await self.async_activate_trigger(
                    reminder_id,
                    cause=wait.cause,
                    context=wait.context,
                    _expected_duration_wait=wait,
                )
                if outcome != "activated":
                    await self._async_clear_trigger_duration(
                        reminder_id, role, expected_wait=wait
                    )
            elif role == "deliver_when":
                outcome = await self.async_activate_delivery_context(
                    reminder_id,
                    cause=wait.cause,
                    context=wait.context,
                    _expected_duration_wait=wait,
                )
                if outcome != "activated":
                    await self._async_clear_trigger_duration(
                        reminder_id, role, expected_wait=wait
                    )
            else:
                outcome = await self.async_complete_automatically(
                    reminder_id,
                    cause=wait.cause,
                    context=wait.context,
                    _expected_duration_wait=wait,
                )
                if outcome != "completed":
                    await self._async_clear_trigger_duration(
                        reminder_id, role, expected_wait=wait
                    )

        async def run_timer(now: datetime) -> None:
            try:
                await elapsed(now)
            except Exception:
                # The callback consumes its timer before the durable transition.
                # A failed write must not strand the old wait or re-send a claim.
                latest = self._reminders.get(key[0])
                if (
                    not self._unloaded
                    and latest is not None
                    and _trigger_duration_wait(latest, role) == wait
                    and self._trigger_duration_timer_tokens.get(key) in (None, token)
                ):
                    self._schedule_trigger_duration(latest, role, failures=failures + 1)
                raise

        if failures:
            remaining = max(remaining, min(300, 5 * 2 ** min(failures - 1, 6)))
        self._trigger_duration_timers[key] = async_call_later(
            self._hass, remaining, run_timer
        )

    def _cancel_trigger_duration_timer(self, key: tuple[str, str]) -> None:
        """Cancel one timer and invalidate any callback already queued for it."""
        self._trigger_duration_timer_tokens.pop(key, None)
        cancel = self._trigger_duration_timers.pop(key, None)
        if cancel is not None:
            cancel()

    def _consume_trigger_duration_timer(
        self, key: tuple[str, str], token: object
    ) -> bool:
        """Detach only the timer instance whose callback is currently running."""
        if self._trigger_duration_timer_tokens.get(key) is not token:
            return False
        self._trigger_duration_timer_tokens.pop(key, None)
        self._trigger_duration_timers.pop(key, None)
        return True

    def _cancel_trigger_duration_timers(
        self, reminder_id: str, role: str | None = None
    ) -> None:
        for key in tuple(self._trigger_duration_timers):
            if key[0] != reminder_id or (role is not None and key[1] != role):
                continue
            self._cancel_trigger_duration_timer(key)

    async def _async_validate_security(self, reminder: Reminder) -> None:
        try:
            await async_validate_reminder_permissions(self._hass, reminder)
        except ReminderPermissionError as err:
            raise ReminderValidationError(str(err)) from err

    async def _async_trigger_permission_allowed(
        self, reminder_id: str, role: str
    ) -> bool:
        async with self._lock:
            reminder = self._reminders.get(reminder_id)
            if reminder is None:
                return False
            trigger = _trigger_for_duration_role(reminder, role)
            if trigger is None:
                return False
            user_id = reminder.user_id
        return await async_trigger_permitted(self._hass, user_id, trigger)

    def _summary(self, trigger: TriggerDefinition) -> str:
        names: dict[str, str] = {}
        for entity_id in (trigger.entity_id, trigger.zone_entity_id):
            if entity_id and (state := self._hass.states.get(entity_id)) is not None:
                names[entity_id] = str(state.attributes.get("friendly_name", entity_id))
        return trigger_summary(trigger, names)

    async def async_set_user_preferences(
        self,
        user_id: str,
        policy: DeliveryPolicy | None = None,
        **changes: Any,
    ) -> UserPreferences:
        """Patch only supplied fields, including individual delivery destinations."""
        base = self._users.get(user_id, UserPreferences()).default_delivery_policy
        fields = {
            key: tuple(changes.pop(key))
            for key in (
                "channels",
                "notify_targets",
                "mobile_app_services",
                "voice_targets",
            )
            if key in changes
        }
        if policy is not None and fields:
            raise ReminderValidationError(
                "Specify a policy or individual delivery fields"
            )
        partial = policy is None
        if policy is None:
            policy = replace(base, **fields)
        _validate_policy(policy)
        try:
            await async_validate_delivery_policy_permission(self._hass, user_id, policy)
        except ReminderPermissionError as err:
            raise ReminderValidationError(str(err)) from err
        allowed = {
            "require_acknowledgement",
            "configured",
            "history_retention_days",
            "history_max_occurrences",
            "remove_finished_one_time",
            "quiet_hours_enabled",
            "quiet_hours_hold",
            "quiet_hours_start",
            "quiet_hours_end",
            "quiet_hours_channels",
            "quiet_hours_fallback_channels",
        }
        unknown = set(changes) - allowed
        if unknown:
            raise ReminderValidationError(f"Unsupported preferences: {sorted(unknown)}")
        if not isinstance(changes.get("remove_finished_one_time", False), bool):
            raise ReminderValidationError(
                "Removal of finished reminders must be boolean"
            )
        try:
            for field in ("history_retention_days", "history_max_occurrences"):
                if field in changes:
                    changes[field] = parse_history_limit(changes[field])
        except ValueError as err:
            raise ReminderValidationError(str(err)) from err
        async with self._lock:
            current = self._users.get(user_id, UserPreferences())
            if partial and current.default_delivery_policy != base:
                raise ReminderValidationError(
                    "Delivery settings changed during validation. Retry."
                )
            preferences = UserPreferences(
                default_delivery_policy=policy,
                require_acknowledgement=bool(
                    changes.get(
                        "require_acknowledgement", current.require_acknowledgement
                    )
                ),
                configured=bool(changes.get("configured", True)),
                history_retention_days=changes.get(
                    "history_retention_days", current.history_retention_days
                ),
                history_max_occurrences=changes.get(
                    "history_max_occurrences", current.history_max_occurrences
                ),
                remove_finished_one_time=changes.get(
                    "remove_finished_one_time", current.remove_finished_one_time
                ),
                quiet_hours_enabled=bool(
                    changes.get("quiet_hours_enabled", current.quiet_hours_enabled)
                ),
                quiet_hours_hold=bool(
                    changes.get("quiet_hours_hold", current.quiet_hours_hold)
                ),
                quiet_hours_start=_coerce_time(
                    changes.get("quiet_hours_start", current.quiet_hours_start)
                ),
                quiet_hours_end=_coerce_time(
                    changes.get("quiet_hours_end", current.quiet_hours_end)
                ),
                quiet_hours_channels=tuple(
                    changes.get("quiet_hours_channels", current.quiet_hours_channels)
                ),
                quiet_hours_fallback_channels=tuple(
                    changes.get(
                        "quiet_hours_fallback_channels",
                        current.quiet_hours_fallback_channels,
                    )
                ),
            )
            _validate_preferences(preferences)
            users = dict(self._users)
            users[user_id] = preferences
            expired = self._finished_one_time(dt_util.utcnow(), users, user_id=user_id)
            candidate = {k: v for k, v in self._reminders.items() if k not in expired}
            await self._async_persist_state(candidate, users)
            self._reschedule(force=True)
        await self._async_finish_cleanup(expired)
        self._notify_changed({user_id})
        return preferences

    def _finished_one_time(
        self,
        now: datetime,
        users: dict[str, UserPreferences],
        *,
        user_id: str | None = None,
    ) -> dict[str, Reminder]:
        return {
            key: item
            for key, item in self._reminders.items()
            if (user_id is None or item.user_id == user_id)
            and (deadline := finished_cleanup_at(item, users.get(item.user_id)))
            is not None
            and deadline <= now
        }

    async def _async_finish_cleanup(self, expired: dict[str, Reminder]) -> None:
        if not expired:
            return
        for key in expired:
            self._cancel_trigger_duration_timers(key)
        await self._trigger_registry.async_sync(self._reminders.values())
        for item in expired.values():
            self._fire_lifecycle_event(item, "deleted")

    async def _async_cleanup_finished(self, now: datetime) -> None:
        if not any(user.remove_finished_one_time for user in self._users.values()):
            return
        async with self._lock:
            expired = self._finished_one_time(now, self._users)
            if not expired:
                return
            candidate = {k: v for k, v in self._reminders.items() if k not in expired}
            await self._async_persist_state(candidate, self._users)
            self._reschedule(force=True)
        await self._async_finish_cleanup(expired)
        self._notify_changed({item.user_id for item in expired.values()})

    async def async_get_user_preferences(self, user_id: str) -> UserPreferences:
        """Return a user's preferences or reliable fallback."""
        async with self._lock:
            return self._users.get(user_id, UserPreferences())

    async def async_test_delivery(
        self, *, user_id: str, policy: DeliveryPolicy
    ) -> DeliveryResult:
        """Exercise real providers without creating a reminder or history record."""
        _validate_policy(policy)
        try:
            await async_validate_delivery_policy_permission(self._hass, user_id, policy)
        except ReminderPermissionError as err:
            raise ReminderValidationError(str(err)) from err
        now = dt_util.utcnow()
        test = Reminder(
            id=f"test-{uuid4()}",
            user_id=user_id,
            title="Test reminder",
            message="This is a test reminder from Home Assistant.",
            due=now,
            created_at=now,
            updated_at=now,
        )
        return await self._dispatcher.async_deliver(test, policy)

    async def _async_process_occurrence_expiry(self, now: datetime) -> None:
        """Resolve context-waiting occurrences at their exact durable deadline."""
        owners: set[str] = set()
        events: list[tuple[Reminder, Occurrence]] = []
        async with self._lock:
            candidate = dict(self._reminders)
            for reminder in self._reminders.values():
                if reminder.status is not ReminderStatus.WAITING_FOR_CONTEXT:
                    continue
                occurrence = _find_occurrence(reminder, reminder.current_occurrence_id)
                if (
                    occurrence is None
                    or occurrence.expires_at is None
                    or now < occurrence.expires_at
                ):
                    continue
                updated, expired = _expire_context(reminder, occurrence, now)
                candidate[reminder.id] = updated
                owners.add(reminder.user_id)
                events.append((updated, expired))
            if events:
                await self._async_persist_state(candidate, self._users)
                self._reschedule(force=True)
        for reminder, occurrence in events:
            self._cancel_trigger_duration_timers(reminder.id, "deliver_when")
            self._fire_lifecycle_event(reminder, "expired", occurrence_id=occurrence.id)
        if events:
            await self._trigger_registry.async_sync(self._reminders.values())
            self._notify_changed(owners)

    async def _async_check_native_delivery(
        self, reminder: Reminder, now: datetime
    ) -> bool:
        """Native managers validate rules before granting a scheduled claim."""
        return False

    async def _async_process_due(
        self, effective_now: datetime, *, recover_missed: bool = False
    ) -> None:
        """Claim and process every reminder due at the effective current time."""
        effective_now = _normalize_due(effective_now)
        await self._async_cleanup_finished(effective_now)
        await self._async_process_trigger_temporal(effective_now)
        await self._async_process_occurrence_expiry(effective_now)
        reserved: set[tuple[str, str]] = set()
        repeats: list[tuple[str, str]] = []
        snoozes: list[tuple[str, str]] = []
        due: list[Reminder] = []
        ready: deque[tuple[str, str]] = deque()
        # Recheck observation permissions when due, not only at creation.
        # This must happen outside the manager lock because user lookup is async.
        forbidden_context_ids: set[str] = set()
        checked: dict[str, Reminder] = {}
        for pending in tuple(self._reminders.values()):
            if (
                pending.activation_type is not ActivationType.TIME
                or pending.status is not ReminderStatus.PENDING
                or pending.paused
                or pending.due is None
                or pending.due > effective_now
            ):
                continue
            if recover_missed and _skip_missed(pending, effective_now):
                checked[pending.id] = pending
                continue
            if (
                pending.delivery_triggers or pending.delivery_conditions
            ) and not await self._async_check_native_delivery(pending, effective_now):
                continue
            if pending.deliver_when is not None and not await async_trigger_permitted(
                self._hass,
                pending.user_id,
                pending.deliver_when,
            ):
                forbidden_context_ids.add(pending.id)
            # If a rule or its owner changes during evaluation, leave the
            # replacement pending for a fresh pass with its own checks.
            checked[pending.id] = pending
        try:
            async with self._lock:
                if self._draining:
                    return
                self._cancel_timer()
                eligible = [
                    reminder
                    for reminder in self._reminders.values()
                    if (
                        (
                            reminder.activation_type is ActivationType.TIME
                            and checked.get(reminder.id) is reminder
                            and not reminder.paused
                            and reminder.status is ReminderStatus.PENDING
                        )
                        or (
                            reminder.status is ReminderStatus.WAITING_FOR_TRIGGER
                            and reminder.pending_trigger_delivery
                        )
                    )
                    and reminder.due is not None
                    and reminder.due <= effective_now
                ]
                candidate = dict(self._reminders)
                missed: list[tuple[Reminder, Occurrence]] = []
                if recover_missed:
                    retained: list[Reminder] = []
                    for reminder in eligible:
                        if not _skip_missed(reminder, effective_now):
                            retained.append(reminder)
                            continue
                        occurrence = _find_occurrence(
                            reminder, reminder.current_occurrence_id
                        )
                        if occurrence is None:
                            assert reminder.due is not None
                            occurrence = _new_occurrence(
                                reminder.due,
                                scheduled_due=reminder.scheduled_due or reminder.due,
                            )
                            reminder = reminder.updated(
                                current_occurrence_id=occurrence.id,
                                occurrence_history=(
                                    *reminder.occurrence_history,
                                    occurrence,
                                ),
                            )
                        skipped = occurrence.updated(
                            status=OccurrenceStatus.SKIPPED,
                            completed_at=effective_now,
                            completion_reason="home_assistant_offline",
                        )
                        history = _replace_occurrence(
                            list(reminder.occurrence_history), skipped
                        )
                        candidate[reminder.id] = _advance_recurring_series(
                            reminder,
                            history,
                            resolved_due=occurrence.scheduled_due,
                            resolved_status=ReminderStatus.SKIPPED,
                            now=effective_now,
                        )
                        missed.append((reminder, skipped))
                    eligible = retained
                # A revoked read permission must not disclose the condition's
                # present state. Resolve the due occurrence without delivery.
                permitted_eligible: list[Reminder] = []
                for reminder in eligible:
                    if reminder.id not in forbidden_context_ids:
                        permitted_eligible.append(reminder)
                        continue
                    occurrence = _find_occurrence(
                        reminder, reminder.current_occurrence_id
                    )
                    if occurrence is None:
                        assert reminder.due is not None
                        occurrence = _new_occurrence(
                            reminder.due,
                            scheduled_due=reminder.scheduled_due or reminder.due,
                        )
                    skipped = occurrence.updated(
                        status=OccurrenceStatus.SKIPPED,
                        completed_at=effective_now,
                        completion_reason="permission_denied",
                    )
                    history = _replace_occurrence(
                        list(reminder.occurrence_history), skipped
                    )
                    if not any(item.id == skipped.id for item in history):
                        history.append(skipped)
                    candidate[reminder.id] = (
                        _advance_recurring_series(
                            reminder,
                            history,
                            resolved_due=occurrence.scheduled_due,
                            resolved_status=ReminderStatus.SKIPPED,
                            now=effective_now,
                        )
                        if reminder.recurrence is not None
                        else reminder.updated(
                            status=ReminderStatus.SKIPPED,
                            due=None,
                            occurrence_history=tuple(history),
                            updated_at=effective_now,
                        )
                    )
                    missed.append((reminder, skipped))
                eligible = permitted_eligible
                waiting: list[Reminder] = []
                expired: list[tuple[Reminder, Occurrence]] = []
                for reminder in eligible:
                    trigger = reminder.deliver_when
                    if trigger is None or _retrying_delivery(reminder):
                        due.append(reminder)
                        continue
                    occurrence = _find_occurrence(
                        reminder, reminder.current_occurrence_id
                    )
                    if occurrence is None:
                        assert reminder.due is not None
                        occurrence = _new_occurrence(
                            reminder.due,
                            scheduled_due=reminder.scheduled_due or reminder.due,
                        )
                        reminder = reminder.updated(
                            current_occurrence_id=occurrence.id,
                            occurrence_history=(
                                *reminder.occurrence_history,
                                occurrence,
                            ),
                        )
                    deadline = _context_deadline(
                        occurrence, reminder.expires_after_seconds
                    )
                    # A late callback (including startup) must check the window
                    # before using the current state to release the occurrence.
                    if deadline is not None and effective_now >= deadline:
                        updated, finished = _expire_context(
                            reminder,
                            occurrence.updated(expires_at=deadline),
                            effective_now,
                        )
                        candidate[reminder.id] = updated
                        expired.append((updated, finished))
                    elif (
                        trigger.type not in {TriggerType.EVENT, TriggerType.NAMED}
                        and not trigger.for_seconds
                        and self._trigger_registry.condition_is_currently_matching(
                            trigger
                        )
                    ):
                        due.append(reminder)
                    else:
                        occurrence = occurrence.updated(
                            status=OccurrenceStatus.WAITING_FOR_CONTEXT,
                            context_eligible_at=effective_now,
                            expires_at=deadline,
                        )
                        history = _replace_occurrence(
                            list(reminder.occurrence_history), occurrence
                        )
                        candidate[reminder.id] = reminder.updated(
                            status=ReminderStatus.WAITING_FOR_CONTEXT,
                            occurrence_history=tuple(history),
                            snoozed_until=None,
                            updated_at=effective_now,
                        )
                        if (
                            trigger.for_seconds
                            and self._trigger_registry.condition_is_currently_matching(
                                trigger
                            )
                        ):
                            candidate[reminder.id] = _start_matching_delivery_wait(
                                candidate[reminder.id], effective_now
                            )
                        waiting.append(candidate[reminder.id])
                if due or waiting or missed or expired:
                    for reminder in due:
                        assert reminder.due is not None
                        occurrence = _find_occurrence(
                            reminder, reminder.current_occurrence_id
                        )
                        history = list(reminder.occurrence_history)
                        if occurrence is None:
                            occurrence = _new_occurrence(
                                reminder.due,
                                scheduled_due=reminder.scheduled_due or reminder.due,
                            )
                            history.append(occurrence)
                        occurrence = _claim_occurrence(occurrence, effective_now)
                        history = _replace_occurrence(history, occurrence)
                        candidate[reminder.id] = reminder.updated(
                            status=ReminderStatus.DELIVERING,
                            current_occurrence_id=occurrence.id,
                            occurrence_history=tuple(history),
                            updated_at=effective_now,
                        )
                    await self._async_persist_state(candidate, self._users)
                    # Only committed claims can be retried if this pass stops.
                    for reminder in due:
                        occurrence_id = candidate[reminder.id].current_occurrence_id
                        assert occurrence_id is not None
                        ready.append((reminder.id, occurrence_id))
                if self._scheduler_retry_at is None:
                    ready.extend(self._unsent_claims)
                    self._unsent_claims.clear()
                for when, key, snoozed in self._secondary_deadlines():
                    if when <= effective_now and key not in self._queued_retries:
                        reserved.add(key)
                        (snoozes if snoozed else repeats).append(key)
                self._queued_retries.update(reserved)
                # Re-arm before waiting on a provider. Another callback can
                # safely dispatch a newly due reminder while these are pending.
                self._reschedule(force=True)
            for waiting_reminder in waiting:
                self._schedule_trigger_duration(waiting_reminder, "deliver_when")
            if waiting or missed or expired:
                owners = {item.user_id for item in waiting}
                for reminder, occurrence in (*missed, *expired):
                    owners.add(reminder.user_id)
                    self._fire_lifecycle_event(
                        self._reminders.get(reminder.id, reminder),
                        "skipped"
                        if occurrence.status is OccurrenceStatus.SKIPPED
                        else "expired",
                        occurrence_id=occurrence.id,
                    )
                self._notify_changed(owners)
                await self._trigger_registry.async_sync(self._reminders.values())
            await self._async_run_due_workers(
                effective_now, ready, repeats, snoozes, reserved
            )
        finally:
            async with self._lock:
                for key in ready:
                    self._retry_unsent_claim(*key)
                self._queued_retries.difference_update(reserved)
                self._reschedule(force=True)

    def _secondary_deadlines(self) -> Iterator[tuple[datetime, tuple[str, str], bool]]:
        """Yield committed repeat and historical snooze deadlines."""
        for reminder in self._reminders.values():
            if reminder.paused:
                continue
            for item in reminder.occurrence_history:
                if item.next_escalation_at is not None and item.can_escalate(
                    reminder.escalation
                ):
                    when, snoozed = item.next_escalation_at, False
                elif _historical_snooze(reminder, item):
                    when, snoozed = item.due, True
                else:
                    continue
                yield when, (reminder.id, item.id), snoozed

    async def _async_run_due_workers(
        self,
        now: datetime,
        ready: deque[tuple[str, str]],
        repeats: list[tuple[str, str]],
        snoozes: list[tuple[str, str]],
        reserved: set[tuple[str, str]],
    ) -> None:
        """Share four provider slots while reserving capacity for first sends."""
        failures: list[Exception] = []

        async def first_deliveries() -> None:
            while ready:
                async with self._delivery_slots:
                    # Cancellation while waiting for a slot must leave the
                    # claim available to the pass's cleanup, not lose it.
                    if not ready:
                        return
                    reminder_id, occurrence_id = ready.popleft()
                    try:
                        await self._async_deliver_claimed(
                            reminder_id, max(now, dt_util.utcnow()), occurrence_id
                        )
                    except Exception as err:
                        _LOGGER.exception(
                            "Unable to finalize due reminder %s", reminder_id
                        )
                        failures.append(err)

        async def retries(
            jobs: list[tuple[str, str]],
            deliver: Callable[[str, str, datetime], Awaitable[None]],
        ) -> None:
            # Only reserve identities in memory until a slot opens. The
            # individual worker must revalidate and persist before dispatch.
            for key in jobs:
                try:
                    async with self._retry_slots, self._delivery_slots:
                        await deliver(*key, max(now, dt_util.utcnow()))
                except Exception as err:
                    _LOGGER.exception(
                        "Unable to finalize retry for reminder %s", key[0]
                    )
                    failures.append(err)
                    continue
                async with self._lock:
                    reserved.remove(key)
                    self._queued_retries.remove(key)
                    self._reschedule(force=True)

        workers = [first_deliveries() for _ in range(min(len(ready), 4))]
        if repeats:
            workers.append(retries(repeats, self._async_deliver_escalation))
        if snoozes:
            workers.append(retries(snoozes, self._async_deliver_snoozed_retry))
        if workers:
            # One cancelled provider must not release other workers' queues
            # while those workers still own them.
            for result in await asyncio.gather(*workers, return_exceptions=True):
                if isinstance(result, BaseException):
                    raise result
        if failures:
            # Finish unrelated work before propagating a failed durable write.
            raise failures[0]

    async def _async_deliver_snoozed_retry(
        self, reminder_id: str, occurrence_id: str, effective_now: datetime
    ) -> None:
        """Claim one eligible retry without replacing the current series row."""
        reminder = self._reminders.get(reminder_id)
        if self._unloaded or reminder is None or reminder.paused:
            return
        item = _find_occurrence(reminder, occurrence_id)
        if (
            item is None
            or not _historical_snooze(reminder, item)
            or item.due > effective_now
        ):
            return
        preferences = self._users.get(reminder.user_id, UserPreferences())
        policy, suppressed = self._delivery_plan(
            reminder,
            reminder.delivery_policy or preferences.default_delivery_policy,
            preferences,
            effective_now,
        )
        permitted, denied = await async_filter_delivery_policy_permissions(
            self._hass, reminder.user_id, policy
        )
        async with self._lock:
            if (
                self._draining
                or self._reminders.get(reminder_id) is not reminder
                or self._users.get(reminder.user_id, UserPreferences()) != preferences
            ):
                return
            ack_required = (
                reminder.acknowledgement_policy is AcknowledgementPolicy.REQUIRED
                or (
                    reminder.acknowledgement_policy is AcknowledgementPolicy.DEFAULT
                    and preferences.require_acknowledgement
                )
            )
            if await self._async_hold_quiet(
                reminder, item, preferences, effective_now, primary=False
            ):
                return
            claimed_item = _claim_occurrence(item, effective_now)
            claimed = reminder.updated(
                occurrence_history=tuple(
                    _replace_occurrence(list(reminder.occurrence_history), claimed_item)
                ),
                updated_at=effective_now,
            )
            candidate = dict(self._reminders)
            candidate[reminder_id] = claimed
            await self._async_persist_state(candidate, self._users)
        delivery_reminder = claimed.updated(
            current_occurrence_id=occurrence_id,
            notification_actions=_notification_actions(
                claimed, claimed_item, ack_required
            ),
        )
        with self._track_delivery():
            result = await self._async_dispatch_filtered(
                delivery_reminder, permitted, denied
            )
            await self._async_finish_delivery(
                _DeliveryOutcome(
                    reminder_id,
                    claimed_item,
                    result,
                    max(effective_now, dt_util.utcnow()),
                    suppressed,
                    ack_required,
                    historical=True,
                )
            )

    async def _async_deliver_escalation(
        self, reminder_id: str, occurrence_id: str, effective_now: datetime
    ) -> None:
        """Consume a single deadline before sending to the provider."""
        reminder = self._reminders.get(reminder_id)
        if self._unloaded or reminder is None or reminder.paused:
            return
        item = _find_occurrence(reminder, occurrence_id)
        if (
            item is None
            or item.next_escalation_at is None
            or item.next_escalation_at > effective_now
            or not item.can_escalate(reminder.escalation)
        ):
            return
        preferences = self._users.get(reminder.user_id, UserPreferences())
        policy, suppressed = self._delivery_plan(
            reminder,
            reminder.delivery_policy or preferences.default_delivery_policy,
            preferences,
            effective_now,
        )
        permitted, denied = await async_filter_delivery_policy_permissions(
            self._hass, reminder.user_id, policy
        )
        async with self._lock:
            # Permission checks can yield. A concurrent edit, deletion, or
            # competing claim invalidates this snapshot. The final scheduling
            # pass will pick up any still-eligible replacement.
            if (
                self._draining
                or self._reminders.get(reminder_id) is not reminder
                or self._users.get(reminder.user_id, UserPreferences()) != preferences
            ):
                return
            if await self._async_hold_quiet(
                reminder, item, preferences, effective_now, primary=False
            ):
                return
            attempt = EscalationAttempt(
                item.escalation_history[-1].number + 1
                if item.escalation_history
                else 1,
                effective_now,
                suppressed_channels=suppressed,
                in_flight=True,
            )
            claimed = item.updated(
                next_escalation_at=None,
                escalation_attempt_count=item.escalation_attempt_count + 1,
                escalation_history=(*item.escalation_history, attempt),
            )
            candidate = dict(self._reminders)
            candidate[reminder_id] = reminder.updated(
                occurrence_history=tuple(
                    _replace_occurrence(list(reminder.occurrence_history), claimed)
                ),
                updated_at=effective_now,
            )
            await self._async_persist_state(candidate, self._users)

        delivery_reminder = reminder.updated(
            current_occurrence_id=occurrence_id,
            notification_actions=_notification_actions(reminder, item, True),
        )
        with self._track_delivery():
            result = await self._async_dispatch_filtered(
                delivery_reminder, permitted, denied
            )
            # A provider may take longer than the entire repeat interval. Space
            # the next attempt from completion, even when other timers have fired.
            await self._async_finish_delivery(
                _DeliveryOutcome(
                    reminder_id,
                    claimed,
                    result,
                    max(effective_now, dt_util.utcnow()),
                    suppressed,
                    True,
                    attempt=attempt,
                )
            )

    async def _async_process_trigger_temporal(self, now: datetime) -> None:
        """Apply exact availability, snooze, and expiry boundaries."""
        changed = False
        owners: set[str] = set()
        expired: list[str] = []
        async with self._lock:
            proposed = dict(self._reminders)
            for reminder in self._reminders.values():
                if reminder.activation_type is not ActivationType.TRIGGER:
                    continue
                updated = reminder
                if reminder.expires_at is not None and now >= reminder.expires_at:
                    if _can_expire_trigger(reminder):
                        updated = _expire_trigger(reminder, now)
                        expired.append(reminder.id)
                else:
                    if (
                        reminder.status is ReminderStatus.INACTIVE_BEFORE_AVAILABLE_FROM
                        and (
                            reminder.available_from is None
                            or now >= reminder.available_from
                        )
                    ):
                        updated = updated.updated(
                            status=ReminderStatus.WAITING_FOR_TRIGGER,
                            updated_at=now,
                        )
                    if (
                        updated.snoozed_until is not None
                        and now >= updated.snoozed_until
                    ):
                        updated = updated.updated(snoozed_until=None, updated_at=now)
                if updated != reminder:
                    proposed[reminder.id] = updated
                    changed = True
                    owners.add(reminder.user_id)
            if changed:
                await self._async_persist_state(proposed, self._users)
        if changed:
            for reminder_id in expired:
                self._cancel_trigger_duration_timers(reminder_id, "activation")
            await self._trigger_registry.async_sync(self._reminders.values())
            self._notify_changed(owners)

    async def _async_deliver_claimed(
        self,
        reminder_id: str,
        effective_now: datetime,
        occurrence_id: str | None = None,
    ) -> None:
        try:
            async with self._lock:
                claimed = self._reminders.get(reminder_id)
                if (
                    self._draining
                    or claimed is None
                    or claimed.paused
                    or claimed.status is not ReminderStatus.DELIVERING
                    or (
                        occurrence_id is not None
                        and claimed.current_occurrence_id != occurrence_id
                    )
                ):
                    return
                preferences = self._users.get(claimed.user_id, UserPreferences())
                policy = claimed.delivery_policy or preferences.default_delivery_policy
                delivery_policy, suppressed = self._delivery_plan(
                    claimed, policy, preferences, effective_now
                )
                ack_required = (
                    claimed.acknowledgement_policy is AcknowledgementPolicy.REQUIRED
                    or (
                        claimed.acknowledgement_policy is AcknowledgementPolicy.DEFAULT
                        and preferences.require_acknowledgement
                    )
                )
                occurrence = _find_occurrence(claimed, claimed.current_occurrence_id)
                if occurrence is None:
                    raise ReminderValidationError(
                        "Active occurrence history is missing"
                    )
                if await self._async_hold_quiet(
                    claimed, occurrence, preferences, effective_now, primary=True
                ):
                    return
                delivery_reminder = claimed.updated(
                    notification_actions=_notification_actions(
                        claimed, occurrence, ack_required
                    )
                )
        except Exception, asyncio.CancelledError:
            if occurrence_id is not None:
                self._retry_unsent_claim(reminder_id, occurrence_id)
            raise
        with self._track_delivery():
            result = await self._async_deliver_with_current_permissions(
                delivery_reminder, delivery_policy
            )
            await self._async_finish_delivery(
                _DeliveryOutcome(
                    reminder_id,
                    occurrence,
                    result,
                    max(effective_now, dt_util.utcnow()),
                    suppressed,
                    ack_required,
                )
            )

    async def _async_finish_delivery(
        self, outcome: _DeliveryOutcome, *, retry: bool = False
    ) -> None:
        """Apply a known outcome to the latest state without replaying the send."""
        reminder_id = outcome.reminder_id
        occurrence_id = outcome.claim.id
        try:
            async with self._lock:
                if retry and outcome not in self._pending_results:
                    return
                current = self._reminders.get(reminder_id)
                item = _find_occurrence(current, occurrence_id) if current else None
                updated = (
                    _record_outcome(current, item, outcome)
                    if not self._unloaded and current is not None and item is not None
                    else None
                )
                if updated is not None:
                    candidate = dict(self._reminders)
                    candidate[reminder_id] = updated
                    await self._async_persist_state(candidate, self._users)
                    self._reschedule(force=True)
                self._pending_results.discard(outcome)
        except Exception, asyncio.CancelledError:
            # A completed provider result is known even if cancellation
            # happened while waiting to acquire the lock for its write.
            if not self._unloaded:
                self._pending_results.add(outcome)
                self._schedule_claim_retry()
            raise
        if updated is not None:
            self._fire_delivery_event(updated, outcome)
        if updated is None or (
            outcome.attempt is not None
            and item is not None
            and item.status is not OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
        ):
            await async_finalize_persistent_delivery_cleanup(
                self._hass, reminder_id, occurrence_id
            )
        if updated is not None:
            self._notify_changed({updated.user_id})
            if outcome.attempt is None and not outcome.historical:
                await self._trigger_registry.async_sync(self._reminders.values())

    def _fire_delivery_event(
        self, reminder: Reminder, outcome: _DeliveryOutcome
    ) -> None:
        """Publish only a committed result, with no text, targets, errors or tokens."""
        try:
            self._fire_lifecycle_event(
                reminder,
                "delivered" if outcome.result.succeeded else "failed",
                occurrence_id=outcome.claim.id,
                delivery={
                    "succeeded_channels": list(outcome.result.succeeded),
                    "failed_channels": list(outcome.result.failed_channels),
                    "suppressed_channels": list(outcome.suppressed),
                    "repeat_attempt": outcome.attempt.number
                    if outcome.attempt
                    else None,
                },
            )
        except Exception:
            # Observer failures must never cause a second delivery or save.
            _LOGGER.exception("Unable to publish committed delivery result")

    def _retry_unsent_claim(self, reminder_id: str, occurrence_id: str) -> None:
        """Recheck a specific committed claim that never reached a provider."""
        current = self._reminders.get(reminder_id)
        if (
            not self._unloaded
            and current is not None
            and current.status is ReminderStatus.DELIVERING
            and current.current_occurrence_id == occurrence_id
        ):
            self._unsent_claims.add((reminder_id, occurrence_id))
            self._schedule_claim_retry()

    def _schedule_claim_retry(self) -> None:
        """Ensure an event-only claim also gets a wake-up after failure."""
        if self._scheduler_retry_at is None:
            self._scheduler_retry_at = dt_util.utcnow() + timedelta(seconds=5)
            self._reschedule(force=True)

    async def _async_hold_quiet(
        self,
        reminder: Reminder,
        item: Occurrence,
        preferences: UserPreferences,
        now: datetime,
        *,
        primary: bool,
    ) -> bool:
        """Hold the entire send once after its gates, before consuming follow-ups."""
        until = _quiet_hold_until(self._hass, reminder, preferences, now)
        if until is None:
            return False
        held = (
            item.updated(next_escalation_at=until, quiet_hold=True)
            if item.next_escalation_at is not None and not primary
            else item.updated(
                status=OccurrenceStatus.SCHEDULED,
                due=until,
                quiet_hold=True,
                retry_delivery=primary
                and reminder.activation_type is ActivationType.TIME,
            )
        )
        updated = reminder.updated(
            occurrence_history=tuple(
                _replace_occurrence(list(reminder.occurrence_history), held)
            ),
            updated_at=now,
        )
        if primary:
            updated = updated.updated(
                status=ReminderStatus.PENDING
                if reminder.activation_type is ActivationType.TIME
                else ReminderStatus.WAITING_FOR_TRIGGER,
                due=until,
                snoozed_until=None,
            )
        await self._async_persist_state(
            {**self._reminders, reminder.id: updated}, self._users
        )
        self._reschedule(force=True)
        self._notify_changed({reminder.user_id})
        return True

    def _delivery_plan(
        self,
        reminder: Reminder,
        policy: DeliveryPolicy,
        preferences: UserPreferences,
        now: datetime,
    ) -> tuple[DeliveryPolicy, tuple[str, ...]]:
        if (
            reminder.quiet_hours_policy is QuietHoursPolicy.IGNORE
            or not preferences.quiet_hours_enabled
            or not _is_quiet_now(self._hass, now, preferences)
        ):
            return policy, ()
        suppressed = tuple(
            channel
            for channel in policy.channels
            if channel in preferences.quiet_hours_channels
        )
        channels = [channel for channel in policy.channels if channel not in suppressed]
        if suppressed:
            suppressed_config = set(preferences.quiet_hours_channels)
            for fallback in preferences.quiet_hours_fallback_channels:
                if fallback in suppressed_config:
                    continue
                if fallback not in channels:
                    channels.append(fallback)

        notify_targets = policy.notify_targets
        mobile_app_services = policy.mobile_app_services
        voice_targets = policy.voice_targets
        defaults = preferences.default_delivery_policy
        if "phone" in channels and not (notify_targets or mobile_app_services):
            notify_targets = defaults.notify_targets
            mobile_app_services = defaults.mobile_app_services
        if "voice" in channels and not voice_targets:
            voice_targets = defaults.voice_targets

        return (
            DeliveryPolicy(
                channels=tuple(channels),
                notify_targets=notify_targets,
                mobile_app_services=mobile_app_services,
                voice_targets=voice_targets,
            ),
            suppressed,
        )

    async def _async_deliver_with_current_permissions(
        self, reminder: Reminder, policy: DeliveryPolicy
    ) -> DeliveryResult:
        """Check owner access and the identity of the still-active claim."""
        try:
            permitted, denied = await async_filter_delivery_policy_permissions(
                self._hass, reminder.user_id, policy
            )
        except Exception, asyncio.CancelledError:
            if reminder.current_occurrence_id is not None:
                self._retry_unsent_claim(reminder.id, reminder.current_occurrence_id)
            raise
        if reminder.current_occurrence_id is not None:
            current = self._reminders.get(reminder.id)
            if (
                self._unloaded
                or current is None
                or current.status is not ReminderStatus.DELIVERING
                or current.current_occurrence_id != reminder.current_occurrence_id
                or current.user_id != reminder.user_id
            ):
                return DeliveryResult((), ())
        return await self._async_dispatch_filtered(reminder, permitted, denied)

    async def _async_dispatch_filtered(
        self, reminder: Reminder, permitted: DeliveryPolicy, denied: tuple[str, ...]
    ) -> DeliveryResult:
        """Combine provider results and permission failures for a checked policy."""
        result = (
            await self._dispatcher.async_deliver(reminder, permitted)
            if permitted.channels
            else DeliveryResult((), ())
        )
        if not denied:
            return result
        return DeliveryResult(
            result.succeeded,
            (*result.errors, *(f"{channel}: permission_denied" for channel in denied)),
            tuple(dict.fromkeys((*result.failed_channels, *denied))),
        )

    def _reschedule_if_needed(self, candidate: datetime) -> None:
        if self._scheduled_for is None or candidate < self._scheduled_for:
            self._reschedule(force=True)

    def _delivery_deadlines(self, *, for_timer: bool = False) -> Iterator[datetime]:
        """Actual scheduled sends, excluding maintenance and expiry timers."""
        for when, (key, occurrence_id), snooze in self._secondary_deadlines():
            # A worker keeps its reservation through the change notification.
            # Only the timer must ignore it. The sensor needs the new deadline.
            if for_timer and (key, occurrence_id) in self._queued_retries:
                continue
            reminder = self._reminders[key]
            if (
                snooze
                and reminder.activation_type is ActivationType.TRIGGER
                and reminder.expires_at is not None
                and when >= reminder.expires_at
                and (row := _find_occurrence(reminder, occurrence_id)) is not None
                and not row.retry_delivery
            ):
                continue
            yield when
        for reminder in self._reminders.values():
            if reminder.paused or reminder.due is None:
                continue
            if (
                reminder.activation_type is ActivationType.TIME
                and reminder.status is ReminderStatus.PENDING
            ) or (
                reminder.status is ReminderStatus.WAITING_FOR_TRIGGER
                and reminder.pending_trigger_delivery
                and (
                    reminder.expires_at is None
                    or reminder.due < reminder.expires_at
                    or _retrying_delivery(reminder)
                )
            ):
                yield reminder.due

    def _timer_deadlines(self) -> list[datetime]:
        """Collect actionable work, excluding already claimed or reserved jobs."""
        candidates = list(self._delivery_deadlines(for_timer=True))
        now = dt_util.utcnow()
        for reminder in self._reminders.values():
            if (until := reminder.completion_deadline) is not None and until > now:
                candidates.append(until)
            if deadline := finished_cleanup_at(
                reminder, self._users.get(reminder.user_id)
            ):
                candidates.append(deadline)
            if reminder.paused:
                continue
            if reminder.status is ReminderStatus.WAITING_FOR_CONTEXT:
                active = _find_occurrence(reminder, reminder.current_occurrence_id)
                if active is not None and active.expires_at is not None:
                    candidates.append(active.expires_at)
            if reminder.activation_type is not ActivationType.TRIGGER:
                continue
            if (
                reminder.status is ReminderStatus.INACTIVE_BEFORE_AVAILABLE_FROM
                and reminder.available_from is not None
            ):
                candidates.append(reminder.available_from)
            if reminder.expires_at is not None and _can_expire_trigger(reminder):
                candidates.append(reminder.expires_at)
            if (
                reminder.snoozed_until is not None
                and reminder.status is ReminderStatus.WAITING_FOR_TRIGGER
            ):
                candidates.append(reminder.snoozed_until)
        return candidates

    def _missing_listener_count(self, reminder: Reminder) -> int:
        return self._trigger_registry.missing_count(reminder)

    def scheduler_health(self) -> dict[str, Any]:
        """Report counts and durations only, never provider or owner information."""
        now = dt_util.utcnow()
        deadlines = self._timer_deadlines()
        retry = self._scheduler_retry_at
        claims: list[datetime] = []
        missing = 0
        for reminder in self._reminders.values():
            missing += self._missing_listener_count(reminder)
            for item in reminder.occurrence_history:
                if item.status is OccurrenceStatus.DELIVERING:
                    claims.append(item.claimed_at or reminder.updated_at)
                claims.extend(
                    attempt.attempted_at
                    for attempt in item.escalation_history
                    if attempt.in_flight
                )
        warnings = []
        if (deadlines or retry is not None) and (
            self._scheduled_for is None or self._unsub_timer is None
        ):
            warnings.append("missing_timer")
        if missing:
            warnings.append("missing_trigger_listener")
        return {
            "overdue_work_count": sum(when < now for when in deadlines),
            "outstanding_claim_count": len(claims),
            "oldest_claim_age_seconds": max(0, int((now - min(claims)).total_seconds()))
            if claims
            else None,
            "queued_retry_count": len(self._queued_retries),
            "scheduler_failures": self._scheduler_failures,
            "scheduler_retry_pending": retry is not None,
            "scheduler_retry_in_seconds": max(0, int((retry - now).total_seconds()))
            if retry is not None
            else None,
            "missing_trigger_listener_count": missing,
            "scheduler_warnings": warnings,
        }

    def _reschedule(self, *, force: bool) -> None:
        now = dt_util.utcnow()
        candidates = self._timer_deadlines()
        if self._scheduler_retry_at is not None:
            # Delay overdue work after a failed pass. Future deadlines can
            # still wake the scheduler earlier than the retry.
            candidates = [candidate for candidate in candidates if candidate > now]
            candidates.append(self._scheduler_retry_at)
        next_due = min(candidates, default=None)
        if not force and next_due == self._scheduled_for:
            return
        if next_due == self._scheduled_for and self._unsub_timer is not None:
            return
        self._cancel_timer()
        if next_due is None or self._draining:
            return
        token = object()

        async def fire_if_current(when: datetime) -> None:
            # A cancelled HA callback may already be queued on the event loop.
            if self._timer_token is token:
                await self._async_timer_fired(when)

        self._unsub_timer = async_track_point_in_utc_time(
            self._hass, fire_if_current, next_due
        )
        self._timer_token = token
        self._scheduled_for = next_due

    async def _async_timer_fired(self, now: datetime) -> None:
        if self._unloaded:
            return
        self._timer_token = None
        self._unsub_timer = None
        self._scheduled_for = None
        effective_now = max(now, dt_util.utcnow())
        retry_due = (
            self._scheduler_retry_at is None
            or self._scheduler_retry_at <= effective_now
        )
        try:
            failure = None
            if retry_due:
                self._scheduler_retry_at = None
                for outcome in tuple(self._pending_results):
                    try:
                        await self._async_finish_delivery(outcome, retry=True)
                    except Exception as err:
                        # Keep independent sends and other pending writes moving.
                        failure = err
            await self._async_process_due(effective_now)
            # A final completion window can close without a state write.
            await self._trigger_registry.async_sync(self._reminders.values())
            if failure is not None:
                raise failure
        except (Exception, asyncio.CancelledError) as err:
            # Cover native gates, expiry and retries before the timed claim
            # loop as well as that loop's own persistence errors.
            async with self._lock:
                if self._unloaded:
                    raise
                if isinstance(err, asyncio.CancelledError):
                    # Preserve a timer already restored by the workers. An
                    # interrupted provider alone has no safe work to retry.
                    if self._scheduled_for is not None:
                        raise
                    if not (
                        self._pending_results
                        or self._unsent_claims
                        or self._timer_deadlines()
                    ):
                        raise
                self._scheduler_failures += 1
                delay = min(300, 5 * 2 ** min(self._scheduler_failures - 1, 6))
                self._scheduler_retry_at = max(
                    effective_now, dt_util.utcnow()
                ) + timedelta(seconds=delay)
                self._reschedule(force=True)
            raise
        else:
            if retry_due and self._scheduler_retry_at is None:
                self._scheduler_failures = 0

    def _cancel_timer(self) -> None:
        self._timer_token = None
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
        self._scheduled_for = None

    def _queue_save(self) -> None:
        """Retained for backwards compatibility with older test doubles."""
        self._store.async_delay_save(self._snapshot, SAVE_DELAY)

    def _prune_history(
        self, reminder: Reminder, users: dict[str, UserPreferences], now: datetime
    ) -> Reminder:
        """Never delete records based on guessed limits after a preferences error."""
        prefs = users.get(reminder.user_id)
        if (
            prefs is None
            and isinstance(self._store, ReminderStore)
            and self._store.preferences_quarantined(reminder.user_id)
        ):
            return reminder
        return prune_history(reminder, prefs or UserPreferences(), now)

    async def _async_persist_state(
        self,
        reminders: dict[str, Reminder],
        users: dict[str, UserPreferences],
    ) -> None:
        """Persist proposed state, then commit it to runtime memory."""
        if self._unloaded:
            raise ReminderValidationError("Reminders has been unloaded")
        now = dt_util.utcnow()
        maintenance_due = (
            self._next_history_cleanup is None or now >= self._next_history_cleanup
        )
        reminder_copy = {
            key: self._prune_history(value, users, now)
            if maintenance_due
            or value is not self._reminders.get(key)
            or users.get(value.user_id) != self._users.get(value.user_id)
            else value
            for key, value in reminders.items()
        }
        user_copy = dict(users)
        for key, new in reminder_copy.items():
            old_reminder = self._reminders.get(key)
            if old_reminder is not None and (
                old_reminder.user_id != new.user_id
                or old_reminder.delivery_policy != new.delivery_policy
                or old_reminder.quiet_hours_policy != new.quiet_hours_policy
                or self._users.get(new.user_id) != users.get(new.user_id)
            ):
                reminder_copy[key] = _refresh_quiet_holds(
                    self._hass, new, users.get(new.user_id, UserPreferences()), now
                )
        await async_prepare_persistent_cleanup(
            self._hass, self._reminders, reminder_copy
        )
        previous = self._committed_snapshot
        changed_rows = sum(
            len(value.occurrence_history) + 1
            for key, value in reminder_copy.items()
            if previous is None or value is not previous.sources.get(key)
        )
        if changed_rows >= 1000 and hasattr(self._hass, "async_add_executor_job"):
            snapshot = await self._hass.async_add_executor_job(
                prepare_storage, reminder_copy, user_copy, previous
            )
        else:
            snapshot = prepare_storage(reminder_copy, user_copy, previous)
        # A failed or cancelled write cannot advance the cache or runtime.
        await self._store.async_save(snapshot.data)
        self._committed_snapshot = snapshot
        self._reminders = reminder_copy
        self._users = user_copy
        schedule_mobile_cleanup(self._hass, reminder_copy)
        if maintenance_due:
            self._next_history_cleanup = now + timedelta(days=1)

    def _snapshot(self) -> StoredData:
        return serialize_storage(dict(self._reminders), dict(self._users))

    def _notify_changed(
        self,
        user_ids: set[str],
        *,
        skip: Callable[[frozenset[str]], None] | None = None,
    ) -> None:
        """Notify API subscribers without exposing reminder data."""
        owners = frozenset(user_ids)
        for listener in tuple(self._listeners):
            if listener == skip:
                continue
            try:
                listener(owners)
            except Exception:
                _LOGGER.exception("Error notifying a reminder state subscriber")

    def _fire_lifecycle_event(
        self,
        reminder: Reminder,
        action: str,
        *,
        occurrence_id: str | None = None,
        external_action_id: str | None = None,
        delivery: dict[str, Any] | None = None,
    ) -> None:
        """Publish a durable lifecycle transition without reminder content."""
        bus = getattr(self._hass, "bus", None)
        fire = getattr(bus, "async_fire", None)
        if not callable(fire):
            return
        payload: dict[str, Any] = {
            "reminder_id": reminder.id,
            "occurrence_id": occurrence_id,
            "user_id": reminder.user_id,
            "source": reminder.source,
            "source_id": reminder.source_id,
            "source_event": reminder.source_event,
            "action": action,
        }
        if external_action_id is not None:
            payload["external_action_id"] = external_action_id
        if delivery is not None:
            payload["delivery"] = delivery
        fire(LIFECYCLE_EVENT, payload)

    def _require(
        self, reminder_id: str, *, expected_user_id: str | None = None
    ) -> Reminder:
        try:
            reminder = self._reminders[reminder_id]
        except KeyError as err:
            raise ReminderNotFoundError(reminder_id) from err
        _validate_expected_owner(reminder, expected_user_id)
        return reminder


def _validate_expected_owner(reminder: Reminder, expected_user_id: str | None) -> None:
    """Reject a stale authorization snapshot after ownership changes."""
    if expected_user_id is not None and reminder.user_id != expected_user_id:
        raise ReminderValidationError(
            "Reminder ownership changed while the action was in progress; retry"
        )


def quiet_hours_active(value: time, start: time, end: time) -> bool:
    """Return whether local wall time falls in a possibly overnight window."""
    if start == end:
        return True
    if start < end:
        return start <= value < end
    return value >= start or value < end


def _is_quiet_now(
    hass: HomeAssistant, now: datetime, preferences: UserPreferences
) -> bool:
    timezone_name = getattr(getattr(hass, "config", None), "time_zone", "UTC")
    local_time = now.astimezone(ZoneInfo(timezone_name)).time().replace(tzinfo=None)
    return quiet_hours_active(
        local_time, preferences.quiet_hours_start, preferences.quiet_hours_end
    )


@lru_cache(maxsize=256)
def _quiet_end(
    minute: datetime, zone: ZoneInfo, start: time, end: time
) -> datetime | None:
    """Search real UTC minutes so both folds and nonexistent end times work."""
    if start == end:
        return None
    candidate = minute
    for _ in range(48 * 60):
        candidate += timedelta(minutes=1)
        if not quiet_hours_active(candidate.astimezone(zone).time(), start, end):
            return candidate
    return None


def _quiet_hold_until(
    hass: HomeAssistant, reminder: Reminder, preferences: UserPreferences, now: datetime
) -> datetime | None:
    if (
        not preferences.quiet_hours_hold
        or not preferences.quiet_hours_enabled
        or reminder.quiet_hours_policy is QuietHoursPolicy.IGNORE
        or not set(
            (reminder.delivery_policy or preferences.default_delivery_policy).channels
        ).intersection(preferences.quiet_hours_channels)
        or not _is_quiet_now(hass, now, preferences)
    ):
        return None
    zone = ZoneInfo(getattr(getattr(hass, "config", None), "time_zone", "UTC"))
    return _quiet_end(
        now.astimezone(UTC).replace(second=0, microsecond=0),
        zone,
        preferences.quiet_hours_start,
        preferences.quiet_hours_end,
    )


def _refresh_quiet_holds(
    hass: HomeAssistant, reminder: Reminder, preferences: UserPreferences, now: datetime
) -> Reminder:
    """Recalculate only previously held deadlines on a policy change."""
    if not any(item.quiet_hold for item in reminder.occurrence_history):
        return reminder
    until = _quiet_hold_until(hass, reminder, preferences, now)
    when = until or now
    due = reminder.due
    history = []
    for item in reminder.occurrence_history:
        if item.quiet_hold:
            if item.next_escalation_at is not None:
                item = item.updated(next_escalation_at=when, quiet_hold=bool(until))
            elif item.status is OccurrenceStatus.SCHEDULED:
                item = item.updated(due=when, quiet_hold=bool(until))
                if reminder.current_occurrence_id == item.id and not reminder.paused:
                    due = when
        history.append(item)
    return reminder.updated(due=due, occurrence_history=tuple(history), updated_at=now)


def _normalize_schedule_edit(current: Reminder, changes: dict[str, Any]) -> None:
    """An unchanged schedule or repeat policy must preserve occurrence state."""
    if "escalation" in changes:
        changes["escalation"] = _coerce_escalation(changes["escalation"])
    for field in ("escalation", "recurrence"):
        if field in changes and changes[field] == getattr(current, field):
            changes.pop(field)
    if changes.pop("restore_schedule", False):
        active = _find_occurrence(current, current.current_occurrence_id)
        if (
            "due" in changes
            or "recurrence" in changes
            or current.paused
            or current.activation_type is not ActivationType.TIME
            or not active
            or not active.snoozed
            or active.status is not OccurrenceStatus.SCHEDULED
        ):
            raise ReminderValidationError(
                "Restore needs a snoozed occurrence and no other schedule change"
            )
        changes["due"] = current.scheduled_due or active.scheduled_due
        return
    if "recurrence" in changes:
        converting = (current.recurrence is None) != (changes["recurrence"] is None)
        if converting and (current.paused or current.managed_externally):
            raise ReminderValidationError(
                "Cannot convert a paused or externally managed reminder"
            )
        if changes["recurrence"] is None and "due" not in changes:
            raise ReminderValidationError(
                "Converting a series to one time requires a due date"
            )
        if changes["recurrence"] is not None and "due" in changes:
            raise ReminderValidationError(
                "Provide either a recurrence or a one-time due date"
            )
    if "due" not in changes or current.recurrence is not None:
        return
    due = _normalize_due(changes["due"])
    if current.activation_type is ActivationType.TIME and due == one_time_schedule(
        current
    ):
        changes.pop("due")
    else:
        changes["due"] = due


def _apply_schedule_change(
    current: Reminder, changes: dict[str, Any], now: datetime
) -> tuple[list[Occurrence], bool]:
    """Apply one intentional schedule change after normalization."""
    history = list(current.occurrence_history)
    active = _find_occurrence(current, current.current_occurrence_id)
    if active is not None and active.status not in {
        OccurrenceStatus.SCHEDULED,
        OccurrenceStatus.WAITING_FOR_CONTEXT,
    }:
        active = None
    if active is not None and active.status is OccurrenceStatus.WAITING_FOR_CONTEXT:
        changes["trigger_duration_waits"] = tuple(
            wait
            for wait in changes.get(
                "trigger_duration_waits", current.trigger_duration_waits
            )
            if wait.role != "deliver_when"
        )
    changes.update(
        activation_type=ActivationType.TIME,
        trigger=None,
        trigger_summary=None,
        activation_triggers=(),
        snoozed_until=None,
        status=ReminderStatus.PENDING,
    )
    if "recurrence" in changes and (
        changes["recurrence"] is None or current.recurrence is None
    ):
        changes.update(
            last_occurrence_due=None,
            last_occurrence_status=None,
            current_occurrence_number=1,
        )
    if changes.get("recurrence") is not None:
        rule = changes["recurrence"]
        if not isinstance(rule, RecurrenceRule):
            raise ReminderValidationError("Recurrence rule is invalid")
        next_due = first_due(rule, now)
        if active is not None:
            history = _replace_occurrence(
                history, active.updated(status=OccurrenceStatus.CANCELLED)
            )
        occurrence = _new_occurrence(next_due)
        history.append(occurrence)
        changes["current_occurrence_number"] = occurrence_number(rule, next_due)
        if current.paused:
            changes.update(
                due=None,
                scheduled_due=next_due,
                current_occurrence_id=occurrence.id,
                status=ReminderStatus.PAUSED,
            )
            return history, False
    else:
        next_due = _normalize_due(changes["due"])
        if (
            current.recurrence is not None
            and "recurrence" not in changes
            and not (active and active.snoozed and next_due == active.scheduled_due)
        ):
            raise ReminderValidationError(
                "Recurring due time is derived from its recurrence rule"
            )
        if active is None:
            occurrence = _new_occurrence(next_due)
            history.append(occurrence)
        else:
            occurrence = active.updated(
                status=OccurrenceStatus.SCHEDULED,
                scheduled_due=next_due,
                due=next_due,
                retry_delivery=False,
                snoozed=False,
                snoozed_at=None,
                escalation_attempt_count=(
                    active.escalation_attempt_count
                    if active.snoozed
                    and next_due == (current.scheduled_due or active.scheduled_due)
                    else 0
                ),
                context_eligible_at=None,
                expires_at=None,
            )
            history = _replace_occurrence(history, occurrence)
    changes.update(
        due=next_due, scheduled_due=next_due, current_occurrence_id=occurrence.id
    )
    return history, True


def _context_deadline(occurrence: Occurrence, window: int | None) -> datetime | None:
    """Start the wait at the effective due time without moving the series anchor."""
    if window is None:
        return None
    base = occurrence.due if occurrence.snoozed else occurrence.scheduled_due
    return base + timedelta(seconds=window)


def _expire_context(
    reminder: Reminder, occurrence: Occurrence, now: datetime
) -> tuple[Reminder, Occurrence]:
    """Apply the same transition to a saved wait and a missed window."""
    expired = occurrence.updated(
        status=OccurrenceStatus.EXPIRED,
        completed_at=now,
        completion_reason="context_wait_expired",
    )
    history = _replace_occurrence(list(reminder.occurrence_history), expired)
    if reminder.recurrence is not None:
        updated = _advance_recurring_series(
            reminder,
            history,
            resolved_due=occurrence.scheduled_due,
            resolved_status=ReminderStatus.EXPIRED,
            now=now,
        )
    else:
        updated = _replace_trigger_duration_wait(
            reminder, "deliver_when", None
        ).updated(
            status=ReminderStatus.EXPIRED,
            due=None,
            occurrence_history=tuple(history),
            updated_at=now,
        )
    return updated, expired


def _apply_occurrence_edits(
    current: Reminder,
    changes: dict[str, Any],
    history: list[Occurrence],
    now: datetime,
    time_rearmed: bool,
    *,
    gate_changed: bool,
) -> tuple[list[Occurrence], bool]:
    """Update the surviving wait, then apply budget and owner changes once."""
    if not time_rearmed and current.status is ReminderStatus.WAITING_FOR_CONTEXT:
        for index, item in enumerate(history):
            if (
                item.id != current.current_occurrence_id
                or item.status is not OccurrenceStatus.WAITING_FOR_CONTEXT
            ):
                continue
            # Editing a gate cannot release a wait that has already expired.
            # Keep its durable deadline for the normal expiry processor.
            if item.expires_at is not None and item.expires_at <= now:
                break
            if gate_changed:
                history[index] = item.updated(
                    status=OccurrenceStatus.SCHEDULED,
                    context_eligible_at=None,
                    expires_at=None,
                )
                changes["status"] = (
                    ReminderStatus.WAITING_FOR_TRIGGER
                    if current.activation_type is ActivationType.TRIGGER
                    else ReminderStatus.PENDING
                )
                time_rearmed = True
            elif "expires_after_seconds" in changes:
                window = changes["expires_after_seconds"]
                history[index] = item.updated(
                    expires_at=_context_deadline(item, window)
                )
            break
    if "escalation" in changes:
        history = _rebase_escalations(history, changes["escalation"], now)
    if changes.get("user_id", current.user_id) != current.user_id:
        history = _rotate_notification_action_tokens(history)
    return history, time_rearmed


def _normalize_edit_policies(changes: dict[str, Any]) -> None:
    """Normalize external action data and typed editor submissions alike."""
    if "acknowledgement_policy" in changes:
        changes["acknowledgement_policy"] = AcknowledgementPolicy(
            changes["acknowledgement_policy"]
        )
    if "quiet_hours_policy" in changes:
        changes["quiet_hours_policy"] = QuietHoursPolicy(changes["quiet_hours_policy"])


def _normalize_due(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise ReminderValidationError("Due time must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ReminderValidationError("Due time must be timezone-aware")
    return value.astimezone(UTC)


def _normalize_optional_time(value: datetime | None) -> datetime | None:
    return _normalize_due(value) if value is not None else None


def _validate_source_metadata(
    source: str | None, source_id: str | None, source_event: str | None
) -> tuple[str | None, str | None, str | None]:
    """Normalize bounded external correlation metadata."""
    values = (
        ("source", source, 128),
        ("source_id", source_id, 255),
        ("source_event", source_event, 128),
    )
    normalized: list[str | None] = []
    for name, value, maximum in values:
        if value is None:
            normalized.append(None)
            continue
        if not isinstance(value, str) or not (item := value.strip()):
            raise ReminderValidationError(f"{name} must be a non-empty string")
        if len(item) > maximum:
            raise ReminderValidationError(
                f"{name} must be at most {maximum} characters"
            )
        normalized.append(item)
    return tuple(normalized)  # type: ignore[return-value]


def _validate_external_actions(
    actions: list[dict[str, str]] | tuple[dict[str, str], ...],
    managed_externally: bool,
) -> tuple[dict[str, str], ...]:
    """Validate inert, bounded action identifiers and labels."""
    if actions and not managed_externally:
        raise ReminderValidationError(
            "External actions are only allowed on externally managed reminders"
        )
    if not isinstance(actions, (list, tuple)) or len(actions) > 5:
        raise ReminderValidationError("External actions must contain at most 5 items")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in actions:
        if not isinstance(item, dict) or set(item) != {"id", "label"}:
            raise ReminderValidationError("External actions require only id and label")
        action_id = item["id"].strip() if isinstance(item["id"], str) else ""
        label = item["label"].strip() if isinstance(item["label"], str) else ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", action_id):
            raise ReminderValidationError(
                "External action IDs must be 1-64 letters, numbers, "
                "underscores, or hyphens"
            )
        if not label or len(label) > 64:
            raise ReminderValidationError(
                "External action labels must be 1-64 characters"
            )
        if action_id in seen:
            raise ReminderValidationError("External action IDs must be unique")
        seen.add(action_id)
        result.append({"id": action_id, "label": label})
    return tuple(result)


def _validate_trigger_options(
    cooldown_seconds: int,
    available_from: datetime | None,
    expires_at: datetime | None,
) -> None:
    if cooldown_seconds < 0 or cooldown_seconds > 31_536_000:
        raise ReminderValidationError("Cooldown must be between 0 and 31536000 seconds")
    if (
        available_from is not None
        and expires_at is not None
        and available_from >= expires_at
    ):
        raise ReminderValidationError("Expiry must be after available_from")


def _validate_expiry_window(value: int | None) -> int | None:
    if value is None:
        return None
    seconds = int(value)
    if seconds < 60 or seconds > 31_536_000:
        raise ReminderValidationError(
            "Stop-waiting duration must be between 60 and 31536000 seconds"
        )
    return seconds


def _can_expire_activation(reminder: Reminder) -> bool:
    """Expiry ends future activation, without cancelling a released delivery."""
    return reminder.status not in {
        ReminderStatus.EXPIRED,
        ReminderStatus.COMPLETED,
        ReminderStatus.CANCELLED,
        ReminderStatus.DELIVERING,
        ReminderStatus.ACKNOWLEDGED,
        ReminderStatus.AWAITING_ACKNOWLEDGEMENT,
        ReminderStatus.FAILED,
    } and not _retrying_delivery(reminder)


def _can_expire_trigger(reminder: Reminder) -> bool:
    """An older snooze can expire independently of the current delivery."""
    return _can_expire_activation(reminder) or any(
        item.status is OccurrenceStatus.SCHEDULED and not item.retry_delivery
        for item in reminder.occurrence_history
    )


def _expire_trigger(reminder: Reminder, now: datetime) -> Reminder:
    """Retire outstanding snoozes and activation waits at the trigger boundary."""
    history = tuple(
        item.updated(
            status=OccurrenceStatus.EXPIRED,
            completed_at=now,
            completion_reason="trigger_expired",
        )
        if item.status is OccurrenceStatus.SCHEDULED and not item.retry_delivery
        else item
        for item in reminder.occurrence_history
    )
    if (
        not _can_expire_activation(reminder)
        and reminder.status is not ReminderStatus.EXPIRED
    ):
        return reminder.updated(occurrence_history=history, updated_at=now)
    expired = _replace_trigger_duration_wait(reminder, "activation", None).updated(
        status=ReminderStatus.EXPIRED,
        occurrence_history=history,
        due=None,
        scheduled_due=None,
        snoozed_until=None,
        updated_at=now,
    )
    return _preserve_trigger_attention(expired, now)


def _preserve_trigger_attention(reminder: Reminder, now: datetime) -> Reminder:
    """An activation deadline does not withdraw alerts already sent."""
    if (
        reminder.activation_type is ActivationType.TRIGGER
        and reminder.expires_at is not None
        and reminder.expires_at <= now
        and reminder.status
        in {
            ReminderStatus.EXPIRED,
            ReminderStatus.ACKNOWLEDGED,
            ReminderStatus.COMPLETED,
        }
    ):
        for row in reminder.occurrence_history:
            if row.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT:
                return reminder.updated(
                    status=ReminderStatus.AWAITING_ACKNOWLEDGEMENT,
                    current_occurrence_id=row.id,
                )
    return reminder


def _trigger_waiting_status(
    now: datetime, available_from: datetime | None, expires_at: datetime | None
) -> ReminderStatus:
    if expires_at is not None and now >= expires_at:
        return ReminderStatus.EXPIRED
    if available_from is not None and now < available_from:
        return ReminderStatus.INACTIVE_BEFORE_AVAILABLE_FROM
    return ReminderStatus.WAITING_FOR_TRIGGER


def _sanitise_trigger_context(context: dict[str, Any]) -> dict[str, Any]:
    """Keep bounded primitive trigger context; never persist full HA events."""
    result: dict[str, Any] = {}
    for key, value in list(context.items())[:16]:
        safe_key = str(key)[:64]
        if isinstance(value, (str, int, float, bool)) or value is None:
            result[safe_key] = value[:256] if isinstance(value, str) else value
        elif isinstance(value, dict):
            result[safe_key] = {
                str(child_key)[:64]: (
                    child_value[:256] if isinstance(child_value, str) else child_value
                )
                for child_key, child_value in list(value.items())[:16]
                if isinstance(child_value, (str, int, float, bool))
                or child_value is None
            }
    return result


def _start_matching_delivery_wait(reminder: Reminder, now: datetime) -> Reminder:
    return _replace_trigger_duration_wait(
        reminder,
        "deliver_when",
        TriggerDurationWait(
            "deliver_when", now, "already_matching", {"already_matching": True}
        ),
    )


def _trigger_for_duration_role(
    reminder: Reminder, role: str
) -> TriggerDefinition | None:
    return {
        "activation": reminder.trigger,
        "deliver_when": reminder.deliver_when,
        "complete_when": reminder.complete_when,
    }.get(role)


def _trigger_duration_wait(reminder: Reminder, role: str) -> TriggerDurationWait | None:
    return next(
        (item for item in reminder.trigger_duration_waits if item.role == role), None
    )


def _replace_trigger_duration_wait(
    reminder: Reminder, role: str, wait: TriggerDurationWait | None
) -> Reminder:
    waits = [item for item in reminder.trigger_duration_waits if item.role != role]
    if wait is not None:
        waits.append(wait)
    return reminder.updated(trigger_duration_waits=tuple(waits))


def _validate_title(title: str) -> None:
    if not title.strip():
        raise ReminderValidationError("Title must not be empty")
    if len(title.strip()) > MAX_TITLE_LENGTH:
        raise ReminderValidationError(
            f"Title must be at most {MAX_TITLE_LENGTH} characters"
        )


def _validate_message(message: object | None) -> str | None:
    if message is None:
        return None
    if not isinstance(message, str):
        raise ReminderValidationError("Message must be a string")
    normalized = message.strip()
    if len(normalized) > MAX_MESSAGE_LENGTH:
        raise ReminderValidationError(
            f"Message must be at most {MAX_MESSAGE_LENGTH} characters"
        )
    return normalized or None


def _validate_policy(policy: DeliveryPolicy | None) -> None:
    if policy is None:
        return
    if not policy.channels:
        raise ReminderValidationError("Delivery policy needs at least one channel")
    unknown = set(policy.channels) - SUPPORTED_CHANNELS
    if unknown:
        raise ReminderValidationError(f"Unknown delivery channels: {sorted(unknown)}")
    if any(not target.startswith("notify.") for target in policy.notify_targets):
        raise ReminderValidationError("Phone targets must be notify entities")
    if any(
        not service.startswith("notify.mobile_app_") or service.count(".") != 1
        for service in policy.mobile_app_services
    ):
        raise ReminderValidationError(
            "Actionable phone targets must be registered notify.mobile_app services"
        )
    if any(
        not target.startswith("assist_satellite.") for target in policy.voice_targets
    ):
        raise ReminderValidationError("Voice targets must be Assist satellites")
    if (
        "phone" in policy.channels
        and not policy.notify_targets
        and not policy.mobile_app_services
    ):
        raise ReminderValidationError("Phone delivery needs at least one notify target")
    if "voice" in policy.channels and not policy.voice_targets:
        raise ReminderValidationError("Voice delivery needs at least one satellite")


def _validate_preferences(preferences: UserPreferences) -> None:
    try:
        preferences.validate_limits()
    except ValueError as err:
        raise ReminderValidationError(str(err)) from err
    unknown = (
        set(preferences.quiet_hours_channels)
        | set(preferences.quiet_hours_fallback_channels)
    ) - SUPPORTED_CHANNELS
    if unknown:
        raise ReminderValidationError(
            f"Unknown quiet-hours channels: {sorted(unknown)}"
        )
    fallback_channels = set(preferences.quiet_hours_fallback_channels)
    overlap = set(preferences.quiet_hours_channels) & fallback_channels
    if overlap:
        raise ReminderValidationError(
            "Quiet-hours fallback channels cannot also be suppressed: "
            f"{sorted(overlap)}"
        )
    defaults = preferences.default_delivery_policy
    if "phone" in fallback_channels and not (
        defaults.notify_targets or defaults.mobile_app_services
    ):
        raise ReminderValidationError(
            "Quiet-hours phone fallback needs at least one default notify target"
        )
    if "voice" in fallback_channels and not defaults.voice_targets:
        raise ReminderValidationError(
            "Quiet-hours voice fallback needs at least one default Assist satellite"
        )


def _coerce_trigger(
    value: TriggerDefinition | dict[str, Any] | None,
) -> TriggerDefinition | None:
    if value is None or isinstance(value, TriggerDefinition):
        return value
    return TriggerDefinition.from_dict(value)


def _rebase_escalations(
    history: list[Occurrence], policy: EscalationPolicy | None, now: datetime
) -> list[Occurrence]:
    """Start a new budget on a policy change without erasing dispatch history."""
    deadline = now + timedelta(minutes=policy.initial_delay_minutes) if policy else None
    return [
        item.updated(
            next_escalation_at=deadline
            if item.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
            else None,
            escalation_attempt_count=0,
        )
        if item.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
        or (
            item.snoozed
            and item.status
            in {
                OccurrenceStatus.SCHEDULED,
                OccurrenceStatus.DELIVERING,
                OccurrenceStatus.WAITING_FOR_CONTEXT,
            }
        )
        else item
        for item in history
    ]


def _coerce_escalation(
    value: EscalationPolicy | dict[str, Any] | None,
) -> EscalationPolicy | None:
    if value is None:
        return None
    policy = (
        value
        if isinstance(value, EscalationPolicy)
        else EscalationPolicy.from_dict(value)
    )
    if not 1 <= policy.initial_delay_minutes <= 10080:
        raise ReminderValidationError(
            "Escalation initial delay must be between 1 and 10080 minutes"
        )
    if not 1 <= policy.repeat_minutes <= 10080:
        raise ReminderValidationError(
            "Escalation repeat must be between 1 and 10080 minutes"
        )
    if not 1 <= policy.max_attempts <= 20:
        raise ReminderValidationError(
            "Escalation max attempts must be between 1 and 20"
        )
    return policy


def _coerce_time(value: time | str) -> time:
    parsed = value if isinstance(value, time) else time.fromisoformat(str(value))
    if parsed.tzinfo is not None:
        raise ReminderValidationError(
            "Quiet-hours times must be local wall-clock times"
        )
    return parsed.replace(second=0, microsecond=0)


def _claim_occurrence(
    occurrence: Occurrence, now: datetime, **changes: Any
) -> Occurrence:
    """Persist the action token in the claim itself, including on legacy rows."""
    return occurrence.updated(
        status=OccurrenceStatus.DELIVERING,
        claimed_at=now,
        notification_action_token=occurrence.notification_action_token
        or secrets.token_urlsafe(24),
        retry_delivery=False,
        **changes,
    )


def _record_outcome(
    current: Reminder, occurrence: Occurrence, outcome: _DeliveryOutcome
) -> Reminder | None:
    """Resolve the exact claim, preserving subsequent changes to other rows."""
    effective_now = outcome.completed_at
    updated_at = max(current.updated_at, effective_now)
    result = outcome.result
    suppressed = outcome.suppressed
    if (attempt := outcome.attempt) is not None:
        if (
            not occurrence.escalation_history
            or occurrence.escalation_history[-1] is not attempt
        ):
            return None
        finished_attempt = EscalationAttempt(
            number=attempt.number,
            attempted_at=attempt.attempted_at,
            succeeded_channels=result.succeeded,
            failed_channels=result.failed_channels,
            delivery_errors=result.errors,
            suppressed_channels=suppressed,
        )
        repeated = occurrence.updated(
            escalation_history=(*occurrence.escalation_history[:-1], finished_attempt),
        )
        escalation = current.escalation
        if (
            repeated.next_escalation_at is None
            and escalation is not None
            and repeated.can_escalate(escalation)
        ):
            repeated = repeated.updated(
                next_escalation_at=effective_now
                + timedelta(minutes=escalation.repeat_minutes)
            )
        return current.updated(
            occurrence_history=tuple(
                _replace_occurrence(list(current.occurrence_history), repeated)
            ),
            updated_at=updated_at,
        )

    if (
        occurrence.status is not OccurrenceStatus.DELIVERING
        or occurrence.notification_action_token
        != outcome.claim.notification_action_token
        or occurrence.claimed_at != outcome.claim.claimed_at
        or (
            not outcome.historical
            and (
                current.status is not ReminderStatus.DELIVERING
                or current.current_occurrence_id != occurrence.id
            )
        )
    ):
        return None
    ack_required = outcome.ack_required
    if result.succeeded:
        occurrence_status = (
            OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
            if ack_required
            else OccurrenceStatus.DELIVERED
        )
    else:
        occurrence_status = OccurrenceStatus.FAILED
    finished = occurrence.updated(
        status=occurrence_status,
        delivered_at=effective_now if result.succeeded else None,
        succeeded_channels=result.succeeded,
        failed_channels=result.failed_channels,
        delivery_errors=result.errors,
        suppressed_channels=suppressed,
        acknowledgement_required=ack_required,
        next_escalation_at=(
            effective_now + timedelta(minutes=current.escalation.initial_delay_minutes)
            if current.escalation is not None
            and occurrence.updated(status=occurrence_status).can_escalate(
                current.escalation
            )
            else None
        ),
    )
    history = _replace_occurrence(list(current.occurrence_history), finished)
    if outcome.historical:
        return current.updated(occurrence_history=tuple(history), updated_at=updated_at)
    updated = current.updated(
        status=_reminder_status(occurrence_status),
        delivered_at=effective_now if result.succeeded else current.delivered_at,
        delivery_errors=result.errors,
        occurrence_history=tuple(history),
        updated_at=updated_at,
    )
    if current.recurrence is not None:
        scheduled_due = current.scheduled_due or occurrence.scheduled_due
        updated = updated.updated(
            last_occurrence_due=scheduled_due,
            last_occurrence_status=updated.status,
        )
        next_due = next_due_after(current.recurrence, max(effective_now, scheduled_due))
        if next_due is None:
            return updated
        next_item = _new_occurrence(next_due)
        return updated.updated(
            status=ReminderStatus.PENDING,
            due=next_due,
            scheduled_due=next_due,
            current_occurrence_id=next_item.id,
            current_occurrence_number=occurrence_number(current.recurrence, next_due),
            occurrence_history=(*history, next_item),
        )
    if current.activation_type is ActivationType.TRIGGER:
        if current.repeat_policy is TriggerRepeatPolicy.ONCE:
            status = (
                ReminderStatus.COMPLETED
                if occurrence_status is OccurrenceStatus.DELIVERED
                else updated.status
            )
        elif (
            current.repeat_policy is TriggerRepeatPolicy.REARM_AFTER_ACKNOWLEDGEMENT
            and occurrence_status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
        ):
            status = ReminderStatus.AWAITING_ACKNOWLEDGEMENT
        else:
            status = _trigger_waiting_status(
                effective_now, current.available_from, current.expires_at
            )
        updated = updated.updated(
            status=status,
            due=None,
            last_occurrence_due=effective_now,
            last_occurrence_status=updated.status,
        )
        if status is ReminderStatus.EXPIRED:
            return _expire_trigger(updated, effective_now)
        return updated
    return updated


def _new_occurrence(
    due: datetime, *, scheduled_due: datetime | None = None
) -> Occurrence:
    return Occurrence(
        str(uuid4()),
        scheduled_due or due,
        due,
        notification_action_token=secrets.token_urlsafe(24),
    )


def _notification_actions(
    reminder: Reminder, occurrence: Occurrence, acknowledgement_required: bool
) -> tuple[dict[str, str], ...]:
    token = occurrence.notification_action_token
    if not token:
        return ()
    actions: list[dict[str, str]] = []
    if reminder.allow_manual_completion:
        actions.append(
            {"action": f"{MOBILE_ACTION_PREFIX}{token}:DONE", "title": "Done"}
        )
    for item in reminder.external_actions:
        if item["id"] == occurrence.external_action_id:
            continue
        actions.append(
            {
                "action": f"{MOBILE_ACTION_PREFIX}{token}:EXTERNAL_{item['id']}",
                "title": item["label"],
            }
        )
    if acknowledgement_required:
        actions.append(
            {"action": f"{MOBILE_ACTION_PREFIX}{token}:DISMISS", "title": "Dismiss"}
        )
    now = dt_util.utcnow()
    for minutes, label in ((10, "Snooze 10 minutes"), (60, "Snooze 1 hour")):
        if (
            reminder.activation_type is ActivationType.TRIGGER
            and reminder.expires_at is not None
            and now + timedelta(minutes=minutes) >= reminder.expires_at
        ):
            continue
        actions.append(
            {
                "action": f"{MOBILE_ACTION_PREFIX}{token}:SNOOZE_{minutes}",
                "title": label,
            }
        )
    return tuple(actions)


def _find_occurrence(
    reminder: Reminder, occurrence_id: str | None
) -> Occurrence | None:
    if occurrence_id is None:
        return None
    return next(
        (item for item in reminder.occurrence_history if item.id == occurrence_id),
        None,
    )


def _skip_missed(reminder: Reminder, now: datetime) -> bool:
    """Only unclaimed dates can be skipped on startup."""
    return (
        reminder.recurrence is not None
        and reminder.missed_occurrence_policy is MissedOccurrencePolicy.SKIP
        and reminder.due is not None
        and reminder.due < now
        and not _retrying_delivery(reminder)
    )


def _retrying_delivery(reminder: Reminder) -> bool:
    """Distinguish a released claim from an unprocessed or missed schedule."""
    active = _find_occurrence(reminder, reminder.current_occurrence_id)
    return active is not None and active.retry_delivery


def _historical_snooze(reminder: Reminder, item: Occurrence) -> bool:
    """A snooze of an older notification cannot displace a newer schedule."""
    return (
        item.snoozed
        and item.status is OccurrenceStatus.SCHEDULED
        and item.id != reminder.current_occurrence_id
        and (reminder.recurrence is not None or item.redelivery_count > 0)
    )


def _resolve_completed_occurrence(
    current: Reminder, completed: Occurrence, now: datetime
) -> Reminder:
    """Finish the selected occurrence without cancelling a newer schedule."""
    history = _replace_occurrence(list(current.occurrence_history), completed)
    if completed.id != current.current_occurrence_id:
        return current.updated(occurrence_history=tuple(history), updated_at=now)
    if current.recurrence is not None:
        return _resolve_series_occurrence(current, history, completed, now)
    if current.activation_type is ActivationType.TRIGGER:
        repeat = current.repeat_policy is not TriggerRepeatPolicy.ONCE
        resolved = current.updated(
            status=_trigger_waiting_status(
                now, current.available_from, current.expires_at
            )
            if repeat
            else ReminderStatus.COMPLETED,
            current_occurrence_id=None if repeat else completed.id,
            due=None,
            scheduled_due=None,
            snoozed_until=None,
            occurrence_history=tuple(history),
            updated_at=now,
        )
        return _preserve_trigger_attention(resolved, now)
    return current.updated(
        status=ReminderStatus.COMPLETED,
        occurrence_history=tuple(history),
        updated_at=now,
    )


def _snooze_target(reminder: Reminder) -> Occurrence | None:
    """Resolve an implicit request only when its target is unambiguous."""
    awaiting = [
        item
        for item in reminder.occurrence_history
        if item.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
    ]
    if len(awaiting) > 1:
        raise ReminderValidationError(
            "Multiple alerts are waiting. Specify occurrence_id."
        )
    if awaiting:
        return awaiting[0]
    active = _find_occurrence(reminder, reminder.current_occurrence_id)
    if not reminder.recurrence:
        if active and active.status is OccurrenceStatus.DELIVERED:
            return active
        return None

    # The latest send can be a retry from an earlier date. Snoozing it
    # clears delivered_at, so a second request must not pick another date.
    latest = reminder.latest_passive_delivery
    for item in reminder.occurrence_history:
        if not _historical_snooze(reminder, item):
            continue
        if latest and latest.delivered_at and item.snoozed_at:
            if latest.delivered_at > item.snoozed_at:
                continue
        elif item.scheduled_due != reminder.last_occurrence_due:
            continue
        raise ReminderValidationError("This occurrence is already snoozed")
    if latest and (
        latest.redelivery_count > 0
        or latest is active
        or (
            latest.scheduled_due == reminder.last_occurrence_due
            and active
            and active.status is OccurrenceStatus.SCHEDULED
            and not active.snoozed
        )
    ):
        return latest
    return None


def _recently_resolved(reminder: Reminder, now: datetime) -> bool:
    return any(
        item.status in {OccurrenceStatus.COMPLETED, OccurrenceStatus.ACKNOWLEDGED}
        and stamp is not None
        and now - COMPLETION_WINDOW <= stamp <= now
        for item in reminder.occurrence_history
        for stamp in (item.completed_at or item.acknowledged_at,)
    )


def _automatic_completion_occurrence(reminder: Reminder) -> Occurrence | None:
    """Prefer the earliest active retry, then older awaiting work, then current."""
    snoozed_retry_statuses = {
        OccurrenceStatus.SCHEDULED,
        OccurrenceStatus.DELIVERING,
        OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
    }
    snoozed_retries = [
        occurrence
        for occurrence in reminder.occurrence_history
        if occurrence.id != reminder.current_occurrence_id
        and occurrence.snoozed
        and occurrence.status in snoozed_retry_statuses
    ]
    if snoozed_retries:
        return min(snoozed_retries, key=_completion_order)
    older_awaiting = [
        occurrence
        for occurrence in reminder.occurrence_history
        if occurrence.id != reminder.current_occurrence_id
        and occurrence.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
    ]
    if older_awaiting:
        return min(older_awaiting, key=_completion_order)
    active = _find_occurrence(reminder, reminder.current_occurrence_id)
    if active and (
        active.status
        in {
            OccurrenceStatus.DELIVERING,
            OccurrenceStatus.WAITING_FOR_CONTEXT,
            OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
        }
        or (
            active.status is OccurrenceStatus.SCHEDULED
            and (active.snoozed or active.quiet_hold)
        )
    ):
        return active
    if reminder.recurrence:
        now = dt_util.utcnow()
        recent = reminder.latest_passive_delivery
        if (
            recent
            and recent.delivered_at
            and timedelta(0) <= now - recent.delivered_at < COMPLETION_WINDOW
        ):
            return recent
        if (
            active
            and active.status is OccurrenceStatus.SCHEDULED
            and (
                active.due > now + COMPLETION_WINDOW
                or _recently_resolved(reminder, now)
            )
        ):
            return None
    if active and active.status is OccurrenceStatus.DELIVERED:
        return None
    return active


def _completion_order(occurrence: Occurrence) -> tuple[datetime, datetime, str]:
    """Order competing historical completion targets without history-order bias."""
    return occurrence.due, occurrence.scheduled_due, occurrence.id


def _replace_occurrence(
    values: list[Occurrence], replacement: Occurrence
) -> list[Occurrence]:
    return [replacement if item.id == replacement.id else item for item in values]


def _rotate_notification_action_tokens(values: list[Occurrence]) -> list[Occurrence]:
    """Invalidate capabilities exposed to a reminder's previous owner."""
    if any(
        item.status is OccurrenceStatus.DELIVERING
        or any(attempt.in_flight for attempt in item.escalation_history)
        for item in values
    ):
        raise ReminderValidationError(
            "Wait for delivery to finish before changing the recipient"
        )
    return [
        item.updated(
            notification_action_token=secrets.token_urlsafe(24),
            # Follow-ups reuse this occurrence. Rotate its tag before a new
            # owner can receive one on the same Companion App service.
            redelivery_count=item.redelivery_count
            + int(
                item.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
                or item.retry_delivery
            ),
        )
        if item.notification_action_token
        else item
        for item in values
    ]


def _reminder_status(status: OccurrenceStatus) -> ReminderStatus:
    return {
        OccurrenceStatus.DELIVERED: ReminderStatus.DELIVERED,
        OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT: (
            ReminderStatus.AWAITING_ACKNOWLEDGEMENT
        ),
        OccurrenceStatus.ACKNOWLEDGED: ReminderStatus.ACKNOWLEDGED,
        OccurrenceStatus.COMPLETED: ReminderStatus.COMPLETED,
        OccurrenceStatus.FAILED: ReminderStatus.FAILED,
        OccurrenceStatus.CANCELLED: ReminderStatus.CANCELLED,
        OccurrenceStatus.SCHEDULED: ReminderStatus.PENDING,
        OccurrenceStatus.WAITING_FOR_CONTEXT: ReminderStatus.WAITING_FOR_CONTEXT,
        OccurrenceStatus.DELIVERING: ReminderStatus.DELIVERING,
        OccurrenceStatus.SKIPPED: ReminderStatus.SKIPPED,
        OccurrenceStatus.EXPIRED: ReminderStatus.EXPIRED,
    }[status]


def _resolve_series_occurrence(
    reminder: Reminder, history: list[Occurrence], resolved: Occurrence, now: datetime
) -> Reminder:
    """Resolve the selected row without advancing or resolving a newer one."""
    status = _reminder_status(resolved.status)
    if resolved.id != reminder.current_occurrence_id:
        return reminder.updated(occurrence_history=tuple(history), updated_at=now)
    if reminder.paused:
        return reminder.updated(
            occurrence_history=tuple(history),
            last_occurrence_status=status,
            last_occurrence_due=resolved.scheduled_due,
            current_occurrence_id=None,
            scheduled_due=None,
            updated_at=now,
        )
    if reminder.status in {
        ReminderStatus.AWAITING_ACKNOWLEDGEMENT,
        ReminderStatus.DELIVERED,
    }:
        # Delivery of the final item already exhausted the rule.
        return reminder.updated(
            occurrence_history=tuple(history),
            status=status,
            last_occurrence_status=status,
            last_occurrence_due=resolved.scheduled_due,
            due=None,
            scheduled_due=None,
            updated_at=now,
        )
    return _advance_recurring_series(
        reminder,
        history,
        resolved_due=resolved.scheduled_due,
        resolved_status=status,
        now=now,
    )


def _advance_recurring_series(
    reminder: Reminder,
    history: list[Occurrence],
    *,
    resolved_due: datetime,
    resolved_status: ReminderStatus,
    now: datetime,
) -> Reminder:
    """Advance one resolved series occurrence without changing its anchored rule."""
    reminder = _replace_trigger_duration_wait(reminder, "deliver_when", None)
    if reminder.recurrence is None:
        raise ReminderValidationError("Reminder is not recurring")
    # Skipping a long snooze or wait must not queue a missed date. Equally,
    # resolving a future occurrence early must never generate that date again.
    next_due = next_due_after(reminder.recurrence, max(now, resolved_due))
    common = {
        "last_occurrence_due": resolved_due,
        "last_occurrence_status": resolved_status,
        "occurrence_history": tuple(history),
        "updated_at": now,
    }
    if next_due is None:
        return reminder.updated(
            status=resolved_status,
            due=None,
            scheduled_due=None,
            current_occurrence_id=None,
            **common,
        )
    occurrence = _new_occurrence(next_due)
    history.append(occurrence)
    return reminder.updated(
        status=ReminderStatus.PENDING,
        due=next_due,
        scheduled_due=next_due,
        current_occurrence_id=occurrence.id,
        current_occurrence_number=occurrence_number(reminder.recurrence, next_due),
        occurrence_history=tuple(history),
        last_occurrence_due=resolved_due,
        last_occurrence_status=resolved_status,
        updated_at=now,
    )

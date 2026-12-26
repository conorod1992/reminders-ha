"""Central, deduplicated Home Assistant trigger listener registry."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from homeassistant.components.zone import in_zone
from homeassistant.core import Event, HomeAssistant, State
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from ..models import (
    ActivationType,
    OccurrenceStatus,
    Reminder,
    ReminderStatus,
    TriggerRepeatPolicy,
)
from .models import (
    TriggerDefinition,
    TriggerType,
    ZoneEvent,
    canonical_trigger_key,
    event_data_matches,
)

_LOGGER = logging.getLogger(__name__)

TriggerCallback = Callable[[str, str, dict[str, Any]], Awaitable[None]]


@dataclass(slots=True)
class _Entry:
    definition: TriggerDefinition
    reminder_ids: set[str] = field(default_factory=set)
    unsubscribe: Callable[[], None] | None = None
    cancel_retry: Callable[[], None] | None = None


class TriggerRegistry:
    """Group equivalent triggers and attach one listener per canonical definition."""

    def __init__(self, hass: HomeAssistant, callback: TriggerCallback) -> None:
        self._hass = hass
        self._callback = callback
        self._entries: dict[str, _Entry] = {}
        self._named: dict[str, set[str]] = {}
        self._unloaded = False
        self._callback_tasks: set[asyncio.Task[Any]] = set()

    @property
    def listener_count(self) -> int:
        """Return registered HA listeners (named triggers need no listener)."""
        return sum(entry.unsubscribe is not None for entry in self._entries.values())

    def missing_count(self, reminder: Reminder) -> int:
        """Check each active role, including named triggers with no HA listener."""
        missing = 0
        for reference, definition in _subscriptions(reminder):
            if definition.type is TriggerType.NAMED:
                missing += reference not in self._named.get(
                    definition.trigger_id or "", ()
                )
                continue
            entry = self._entries.get(canonical_trigger_key(definition))
            if (
                entry is None
                or entry.unsubscribe is None
                or reference not in entry.reminder_ids
            ):
                missing += 1
        return missing

    def named_ids(self, trigger_id: str) -> frozenset[str]:
        """Return reminder IDs indexed for a canonical named trigger ID."""
        return frozenset(
            value for value in self._named.get(trigger_id, ()) if "::" not in value
        )

    def named_references(self, trigger_id: str) -> frozenset[str]:
        """Return activation and contextual subscriptions for a named trigger."""
        return frozenset(self._named.get(trigger_id, ()))

    async def async_sync(self, reminders: Iterable[Reminder]) -> None:
        """Atomically reconcile runtime listeners with persisted reminders."""
        if self._unloaded:
            return
        desired: dict[str, tuple[TriggerDefinition, set[str]]] = {}
        for reminder in reminders:
            for reference, definition in _subscriptions(reminder):
                key = canonical_trigger_key(definition)
                _definition, ids = desired.setdefault(key, (definition, set()))
                ids.add(reference)
        for key in set(self._entries) - set(desired):
            self._remove(key)
        for key, (definition, ids) in desired.items():
            entry = self._entries.get(key)
            if entry is None:
                entry = _Entry(definition=definition, reminder_ids=set(ids))
                self._entries[key] = entry
                self._try_attach(key, entry)
            else:
                entry.reminder_ids = set(ids)
        self._named = {}
        for entry in self._entries.values():
            if entry.definition.type is TriggerType.NAMED:
                self._named.setdefault(entry.definition.trigger_id or "", set()).update(
                    entry.reminder_ids
                )

    async def async_unload(self) -> None:
        """Remove every listener and pending duration timer."""
        self._unloaded = True
        for key in tuple(self._entries):
            self._remove(key)
        self._named.clear()
        tasks = tuple(self._callback_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def condition_is_currently_matching(self, trigger: TriggerDefinition) -> bool:
        """Evaluate durable state/numeric/zone conditions without firing."""
        if trigger.type is TriggerType.STATE:
            state = self._hass.states.get(trigger.entity_id or "")
            if state is None:
                return False
            value = _observed(state, trigger.attribute)
            if trigger.to_value is not None:
                return bool(value == trigger.to_value)
            if trigger.from_value is not None:
                return bool(value != trigger.from_value)
            return False
        if trigger.type is TriggerType.NUMERIC_STATE:
            state = self._hass.states.get(trigger.entity_id or "")
            return _numeric_matches(_number(state, trigger.attribute), trigger)
        if trigger.type is TriggerType.ZONE:
            state = self._hass.states.get(trigger.entity_id or "")
            zone_state = self._hass.states.get(trigger.zone_entity_id or "")
            if state is None or zone_state is None:
                return False
            inside = self._zone_match(trigger, state)
            return (
                inside is True if trigger.event is ZoneEvent.ENTER else inside is False
            )
        return False

    def duration_is_still_matching(
        self, trigger: TriggerDefinition, observed_value: Any
    ) -> bool:
        """Check a restored duration against its original observed state value."""
        if (
            trigger.type is TriggerType.STATE
            and trigger.to_value is None
            and trigger.from_value is None
        ):
            state = self._hass.states.get(trigger.entity_id or "")
            return (
                state is not None
                and _observed(state, trigger.attribute) == observed_value
            )
        return self.condition_is_currently_matching(trigger)

    def _try_attach(self, key: str, entry: _Entry, delay: int = 5) -> None:
        """Recover one failed listener without blocking other claims or listeners."""
        try:
            self._attach(key, entry)
        except Exception:
            _LOGGER.exception(
                "Unable to attach %s reminder listener, retrying in %s seconds",
                entry.definition.type.value,
                delay,
            )

            async def retry(_now: datetime) -> None:
                if self._unloaded or self._entries.get(key) is not entry:
                    return
                entry.cancel_retry = None
                self._try_attach(key, entry, min(300, delay * 2))

            entry.cancel_retry = async_call_later(self._hass, delay, retry)

    def _attach(self, key: str, entry: _Entry) -> None:
        trigger = entry.definition
        if trigger.type in {
            TriggerType.STATE,
            TriggerType.NUMERIC_STATE,
            TriggerType.ZONE,
        }:

            def state_listener(event: Event[Any]) -> None:
                self._hass.create_task(
                    self._async_run_tracked(
                        self._async_state_changed(
                            key, event, entry, entry.reminder_ids
                        ),
                    ),
                    f"reminders trigger {trigger.type.value}",
                )

            entry.unsubscribe = async_track_state_change_event(
                self._hass, [trigger.entity_id or ""], state_listener
            )
        elif trigger.type is TriggerType.EVENT:

            def event_listener(event: Event[Any]) -> None:
                self._hass.create_task(
                    self._async_run_tracked(
                        self._async_event_fired(key, event, entry, entry.reminder_ids),
                    ),
                    "reminders event trigger",
                )

            entry.unsubscribe = self._hass.bus.async_listen(
                trigger.event_type or "", event_listener
            )

    async def _async_state_changed(
        self,
        key: str,
        event: Event[Any],
        source: _Entry | None = None,
        references: set[str] | None = None,
    ) -> None:
        entry = self._entries.get(key)
        if (
            entry is None
            or self._unloaded
            or (source is not None and source is not entry)
        ):
            return
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        if not isinstance(old_state, State) or not isinstance(new_state, State):
            await self._activate(entry, "duration_cancelled", {}, references=references)
            return
        trigger = entry.definition
        matched = False
        remains_matching = False
        if trigger.type is TriggerType.STATE:
            old_value = _observed(old_state, trigger.attribute)
            new_value = _observed(new_state, trigger.attribute)
            if old_value == new_value:
                return
            matched = (
                trigger.from_value is None or old_value == trigger.from_value
            ) and (trigger.to_value is None or new_value == trigger.to_value)
            remains_matching = _state_current_matches(trigger, new_value)
        elif trigger.type is TriggerType.NUMERIC_STATE:
            old_number = _number(old_state, trigger.attribute)
            new_number = _number(new_state, trigger.attribute)
            matched = not _numeric_matches(old_number, trigger) and _numeric_matches(
                new_number, trigger
            )
            remains_matching = _numeric_matches(new_number, trigger)
        elif trigger.type is TriggerType.ZONE:
            old_inside = self._zone_match(trigger, old_state)
            new_inside = self._zone_match(trigger, new_state)
            matched = (
                trigger.event is ZoneEvent.ENTER
                and old_inside is False
                and new_inside is True
            ) or (
                trigger.event is ZoneEvent.LEAVE
                and old_inside is True
                and new_inside is False
            )
            remains_matching = (
                new_inside is True
                if trigger.event is ZoneEvent.ENTER
                else new_inside is False
            )
        if not remains_matching:
            await self._activate(entry, "duration_cancelled", {}, references=references)
        if not matched:
            return
        context = {
            "entity_id": trigger.entity_id,
            "from": _safe_state_value(old_state, trigger.attribute),
            "to": _safe_state_value(new_state, trigger.attribute),
        }
        if trigger.for_seconds:
            context["duration_observed_value"] = _duration_observed_value(
                _observed(new_state, trigger.attribute)
            )
            await self._activate(
                entry, "duration_started", context, references=references
            )
            return
        await self._activate(entry, "future_transition", context, references=references)

    async def _async_event_fired(
        self,
        key: str,
        event: Event[Any],
        source: _Entry | None = None,
        references: set[str] | None = None,
    ) -> None:
        entry = self._entries.get(key)
        if (
            entry is None
            or self._unloaded
            or (source is not None and source is not entry)
        ):
            return
        expected = entry.definition.event_data or {}
        data = dict(event.data)
        if not event_data_matches(expected, data):
            return
        await self._activate(
            entry,
            "home_assistant_event",
            {"event_type": entry.definition.event_type, "matched_data": expected},
            references=references,
        )

    async def _activate(
        self,
        entry: _Entry,
        cause: str,
        context: dict[str, Any],
        *,
        references: set[str] | None = None,
    ) -> None:
        targets = entry.reminder_ids if references is None else references
        limiter = asyncio.Semaphore(4)

        async def activate(reminder_id: str) -> None:
            if self._unloaded:
                return
            try:
                async with limiter:
                    # Check membership again when a slot opens. The listener
                    # may have been retired or a target removed meanwhile.
                    if self._unloaded or reminder_id not in entry.reminder_ids:
                        return
                    await self._callback(reminder_id, cause, context)
            except Exception:
                _LOGGER.exception("Error activating triggered reminder")

        await asyncio.gather(*(activate(reminder_id) for reminder_id in tuple(targets)))

    def _zone_match(
        self, trigger: TriggerDefinition, state: State | None
    ) -> bool | None:
        zone_state = self._hass.states.get(trigger.zone_entity_id or "")
        if state is None or zone_state is None:
            return None
        if state.state in {"unknown", "unavailable"}:
            return None
        try:
            latitude = float(state.attributes["latitude"])
            longitude = float(state.attributes["longitude"])
            gps_accuracy = float(state.attributes.get("gps_accuracy", 0))
            if (
                not all(
                    math.isfinite(value)
                    for value in (latitude, longitude, gps_accuracy)
                )
                or not -90 <= latitude <= 90
                or not -180 <= longitude <= 180
                or gps_accuracy < 0
            ):
                return None
        except KeyError, TypeError, ValueError:
            return None
        try:
            return in_zone(zone_state, latitude, longitude, gps_accuracy)
        except KeyError, TypeError, ValueError:
            return None

    async def _async_run_tracked(self, callback: Awaitable[None]) -> None:
        """Track callback work from inside HA's thread-safe task wrapper."""
        task = asyncio.current_task()
        if task is None:
            await callback
            return
        self._callback_tasks.add(task)
        try:
            await callback
        finally:
            self._callback_tasks.discard(task)

    def _remove(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is None:
            return
        entry.reminder_ids.clear()
        if entry.cancel_retry is not None:
            entry.cancel_retry()
        if entry.unsubscribe is not None:
            entry.unsubscribe()


def _has_pending_trigger_delivery(reminder: Reminder) -> bool:
    """Return whether a claimed/snoozed trigger occurrence still needs delivery."""
    if reminder.due is None or reminder.current_occurrence_id is None:
        return False
    return any(
        occurrence.id == reminder.current_occurrence_id
        and occurrence.status is OccurrenceStatus.SCHEDULED
        for occurrence in reminder.occurrence_history
    )


def _should_listen(reminder: Reminder) -> bool:
    """Return whether the legacy activation trigger remains armed."""
    return (
        reminder.activation_type is ActivationType.TRIGGER
        and reminder.trigger is not None
        and not _has_pending_trigger_delivery(reminder)
        and not (
            reminder.repeat_policy is TriggerRepeatPolicy.ONCE
            and reminder.last_triggered_at is not None
        )
        and reminder.status
        not in {
            ReminderStatus.EXPIRED,
            ReminderStatus.COMPLETED,
            ReminderStatus.CANCELLED,
            ReminderStatus.DELIVERED,
            ReminderStatus.ACKNOWLEDGED,
            ReminderStatus.FAILED,
            ReminderStatus.DELIVERING,
        }
    )


def _subscriptions(reminder: Reminder) -> list[tuple[str, TriggerDefinition]]:
    """Build role-tagged subscriptions while preserving legacy activation IDs."""
    result: list[tuple[str, TriggerDefinition]] = []
    if _should_listen(reminder) and reminder.trigger is not None:
        result.append((reminder.id, reminder.trigger))
    if (
        reminder.deliver_when is not None
        and reminder.status is ReminderStatus.WAITING_FOR_CONTEXT
    ):
        result.append((f"{reminder.id}::deliver_when", reminder.deliver_when))
    if reminder.complete_when is not None and (
        reminder.status
        in {
            ReminderStatus.PENDING,
            ReminderStatus.WAITING_FOR_CONTEXT,
            ReminderStatus.DELIVERING,
            ReminderStatus.AWAITING_ACKNOWLEDGEMENT,
        }
        or any(
            item.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
            for item in reminder.occurrence_history
        )
    ):
        result.append((f"{reminder.id}::complete_when", reminder.complete_when))
    return result


def _observed(state: State, attribute: str | None) -> Any:
    return state.attributes.get(attribute) if attribute else state.state


def _state_current_matches(trigger: TriggerDefinition, value: Any) -> bool:
    if trigger.to_value is not None:
        return bool(value == trigger.to_value)
    if trigger.from_value is not None:
        return bool(value != trigger.from_value)
    return True


def _number(state: State | None, attribute: str | None) -> float | None:
    if state is None:
        return None
    value = _observed(state, attribute)
    if value in (None, "unknown", "unavailable"):
        return None
    try:
        result = float(value)
    except TypeError, ValueError:
        return None
    return (
        result
        if result == result and result not in (float("inf"), float("-inf"))
        else None
    )


def _numeric_matches(value: float | None, trigger: TriggerDefinition) -> bool:
    return (
        value is not None
        and (trigger.above is None or value > trigger.above)
        and (trigger.below is None or value < trigger.below)
    )


def _safe_state_value(state: State, attribute: str | None) -> Any:
    value = _observed(state, attribute)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)[:256]


def _duration_observed_value(value: Any) -> Any:
    """Keep the value needed to resume an attribute-only duration exactly."""
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, dict)):
        return value
    return str(value)[:256]

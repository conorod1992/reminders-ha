"""Bounded reminder history, schedule identity and deterministic pagination."""

from __future__ import annotations

from datetime import datetime, timedelta
from heapq import nlargest
from typing import Any

from .models import (
    ActivationType,
    Occurrence,
    OccurrenceStatus,
    Reminder,
    ReminderStatus,
    UserPreferences,
)

_HIDDEN = frozenset({OccurrenceStatus.SCHEDULED, OccurrenceStatus.DELIVERING})
_DEFAULTS = UserPreferences()


def history_page(
    reminders: tuple[Reminder, ...],
    users: dict[str, UserPreferences],
    *,
    now: datetime,
    needle: str | None,
    statuses: frozenset[OccurrenceStatus] | None,
    after: datetime | None,
    before: datetime | None,
    limit: int,
    offset: int,
) -> tuple[list[dict[str, Any]], int]:
    """Filter lightweight references, then serialize only the selected page."""
    matches: list[tuple[Reminder, Occurrence]] = []
    for reminder in reminders:
        if (
            needle
            and needle not in reminder.title.casefold()
            and needle not in (reminder.message or "").casefold()
        ):
            continue
        preferences = users.get(reminder.user_id, _DEFAULTS)
        cutoff = now - timedelta(days=preferences.history_retention_days)
        for item in reminder.occurrence_history:
            if (
                item.status in _HIDDEN
                or (statuses is not None and item.status not in statuses)
                or (after is not None and item.scheduled_due < after)
                or (before is not None and item.scheduled_due > before)
                or (
                    _history_timestamp(item) < cutoff
                    and not is_outstanding(reminder, item)
                )
            ):
                continue
            matches.append((reminder, item))
    total = len(matches)
    if offset >= total:
        return [], total
    end = offset + limit
    if end * 4 < total:
        matches = nlargest(end, matches, key=_history_key)
    else:
        matches.sort(key=_history_key, reverse=True)
    return [
        {
            "reminder_id": reminder.id,
            "user_id": reminder.user_id,
            "title": reminder.title,
            "message": reminder.message,
            "recurring": reminder.recurrence is not None,
            "allow_manual_completion": reminder.allow_manual_completion,
            "external_actions": [dict(action) for action in reminder.external_actions],
            "activation_type": reminder.activation_type.value,
            "trigger_summary": reminder.trigger_summary,
            "occurrence": item.to_dict(),
        }
        for reminder, item in matches[offset:end]
    ], total


def _history_key(pair: tuple[Reminder, Occurrence]) -> tuple[datetime, str, str]:
    reminder, item = pair
    return item.scheduled_due, reminder.id, item.id


def one_time_schedule(reminder: Reminder) -> datetime | None:
    """Return the requested schedule, independent of temporary snoozes."""
    active = next(
        (
            item
            for item in reversed(reminder.occurrence_history)
            if item.id == reminder.current_occurrence_id
        ),
        None,
    )
    if active is not None and not active.snoozed:
        return active.scheduled_due
    if reminder.scheduled_due is not None:
        return reminder.scheduled_due
    if active is not None:
        # Older post-delivery snoozes created a new row without a parent anchor.
        for item in reversed(reminder.occurrence_history):
            if (
                item.id != active.id
                and item.completion_source == "snooze"
                and not item.snoozed
            ):
                return item.scheduled_due
        return active.scheduled_due
    return reminder.due


def prune_history(
    reminder: Reminder, preferences: UserPreferences, now: datetime
) -> Reminder:
    """Keep live work and bounded terminal history independently of the parent."""
    if not reminder.occurrence_history:
        return reminder
    cutoff = now - timedelta(days=preferences.history_retention_days)
    protected: set[str] = set()
    retained: list[Occurrence] = []
    for item in reminder.occurrence_history:
        if is_outstanding(reminder, item):
            protected.add(item.id)
        elif _history_timestamp(item) < cutoff:
            continue
        retained.append(item)
    excess = len(retained) - preferences.history_max_occurrences
    if excess > 0:
        removable = [item.id for item in retained if item.id not in protected]
        drop = set(removable[:excess])
        retained = [item for item in retained if item.id not in drop]
    if len(retained) == len(reminder.occurrence_history):
        return reminder
    active_id = reminder.current_occurrence_id
    if active_id is not None and not any(item.id == active_id for item in retained):
        active_id = None
    return reminder.updated(
        occurrence_history=tuple(retained),
        current_occurrence_id=active_id,
        scheduled_due=(
            one_time_schedule(reminder)
            if reminder.activation_type is ActivationType.TIME
            and reminder.recurrence is None
            else reminder.scheduled_due
        ),
    )


def is_outstanding(reminder: Reminder, item: Occurrence) -> bool:
    """Match the panel's actionable deliveries and protect outstanding claims."""
    return (
        item.status
        in {
            OccurrenceStatus.SCHEDULED,
            OccurrenceStatus.DELIVERING,
            OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
            OccurrenceStatus.WAITING_FOR_CONTEXT,
        }
        or (
            item.status is OccurrenceStatus.DELIVERED
            and (
                reminder.allow_manual_completion
                or bool(reminder.external_actions and not item.external_action_id)
            )
        )
        or any(attempt.in_flight for attempt in item.escalation_history)
    )


def _history_timestamp(item: Occurrence) -> datetime:
    """Age a late resolution from when it actually happened."""
    return (
        item.completed_at
        or item.acknowledged_at
        or item.delivered_at
        or item.scheduled_due
    )


def finished_cleanup_at(
    reminder: Reminder, preferences: UserPreferences | None
) -> datetime | None:
    """Expire local one-offs only after every action and retention window closes."""
    if (
        preferences is None
        or not preferences.remove_finished_one_time
        or not 1 <= preferences.history_retention_days <= 3650
        or reminder.recurrence is not None
        or reminder.activation_type is not ActivationType.TIME
        or reminder.paused
        or reminder.managed_externally
        or reminder.source is not None
        or reminder.source_id is not None
        or reminder.status
        not in {
            ReminderStatus.DELIVERED,
            ReminderStatus.ACKNOWLEDGED,
            ReminderStatus.COMPLETED,
            ReminderStatus.EXPIRED,
            ReminderStatus.SKIPPED,
        }
        or any(is_outstanding(reminder, item) for item in reminder.occurrence_history)
        or (
            reminder.status is ReminderStatus.DELIVERED
            and not reminder.occurrence_history
            and (reminder.allow_manual_completion or reminder.external_actions)
        )
    ):
        return None
    latest = max(
        (
            reminder.updated_at,
            reminder.delivered_at or reminder.updated_at,
            *(_history_timestamp(item) for item in reminder.occurrence_history),
        )
    )
    try:
        return latest + timedelta(days=preferences.history_retention_days)
    except OverflowError:
        return None


def attention_reason(reminder: Reminder) -> str | None:
    """Return why a reminder currently needs user attention, if it does."""
    if reminder.status is ReminderStatus.FAILED:
        return "delivery_failed"
    if reminder.status is ReminderStatus.AWAITING_ACKNOWLEDGEMENT or any(
        item.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
        for item in reminder.occurrence_history
    ):
        return "awaiting_acknowledgement"
    if (reminder.allow_manual_completion or reminder.external_actions) and (
        reminder.status is ReminderStatus.DELIVERED
        or any(
            item.status is OccurrenceStatus.DELIVERED
            for item in reminder.occurrence_history
        )
    ):
        return "action_available"
    if reminder.last_occurrence_status is ReminderStatus.FAILED:
        return "recent_delivery_failed"
    return None

"""Regression coverage for trigger activation, context release and restart."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from custom_components.reminders import native_automation, native_crud
from custom_components.reminders.interop_services import SET_NATIVE_RULES_SCHEMA
from custom_components.reminders.manager import ReminderValidationError
from custom_components.reminders.models import (
    MissedOccurrencePolicy,
    OccurrenceStatus,
    ReminderStatus,
)
from custom_components.reminders.recurrence import RecurrenceFrequency, RecurrenceRule
from custom_components.reminders.storage import deserialize_storage, serialize_storage
from tests.test_native_rules import _manager, _timed_reminder

pytestmark = pytest.mark.asyncio

NATIVE_EVENT = {"trigger": "event", "event_type": "parcel_ready"}
NAMED_EVENT = {"type": "named", "trigger_id": "parcel_ready"}


@pytest.mark.parametrize("native", [False, True], ids=["named", "native"])
async def test_restart_retries_delivery_already_released_by_event(monkeypatch, native):
    manager, dispatcher = _manager(monkeypatch)
    due = datetime.now(UTC) - timedelta(minutes=1)
    if native:
        reminder = _timed_reminder(due, delivery_triggers=(NATIVE_EVENT,))
        manager._reminders[reminder.id] = reminder
        await manager._async_process_due(datetime.now(UTC))
        release = manager.async_activate_native_delivery
    else:
        reminder = await manager.async_create(
            user_id="user", title="Parcel", due=due, deliver_when=NAMED_EVENT
        )
        release = manager.async_activate_delivery_context
    waiting = await manager.async_get(reminder.id)
    assert waiting.status is ReminderStatus.WAITING_FOR_CONTEXT
    assert dispatcher.calls == []

    # Simulate interruption after the event was claimed but before any send.
    dispatcher.async_deliver = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await release(reminder.id, cause="parcel_ready", context={})
    raw = manager._store.data["reminders"][reminder.id]
    assert raw["status"] == "delivering"
    assert raw["occurrence_history"][-1]["status"] == "delivering"
    assert raw["occurrence_history"][-1]["triggered_at"]

    restarted, retried = _manager(monkeypatch)
    restarted._store = manager._store
    restarted._loaded = False
    await restarted.async_load()
    recovered = await restarted.async_get(reminder.id)
    assert len(retried.calls) == 1, f"Recovered as {recovered.status} without retry"
    assert retried.calls[0][0].current_occurrence_id == waiting.current_occurrence_id


async def test_clearing_last_native_wait_releases_due_occurrence(monkeypatch):
    manager, dispatcher = _manager(monkeypatch)
    now = datetime.now(UTC)
    reminder = _timed_reminder(now, delivery_triggers=(NATIVE_EVENT,))
    manager._reminders[reminder.id] = reminder
    await manager._async_process_due(now)
    waiting = await manager.async_get(reminder.id)
    assert waiting.status is ReminderStatus.WAITING_FOR_CONTEXT
    assert dispatcher.calls == []

    data = SET_NATIVE_RULES_SCHEMA(
        {"reminder_id": reminder.id, "delivery_triggers": []}
    )
    released = await manager.async_set_native_rules(**data)
    assert released.status is ReminderStatus.DELIVERED
    assert len(dispatcher.calls) == 1
    await manager._async_process_due(now + timedelta(days=1))
    after = await manager.async_get(reminder.id)
    assert after.delivery_triggers == ()
    assert len(dispatcher.calls) == 1, (
        f"Status {after.status} with next timer {manager.scheduled_for}"
    )
    assert dispatcher.calls[0][0].current_occurrence_id == waiting.current_occurrence_id


async def _create_triggered(manager, monkeypatch, native):
    if native:
        monkeypatch.setattr(native_crud, "async_validate_native_triggers", AsyncMock())
        return await native_crud.async_create_native_triggered(
            manager, user_id="user", title="Parcel", activation_triggers=[NATIVE_EVENT]
        )
    return await manager.async_create_triggered(
        user_id="user", title="Parcel", trigger=NAMED_EVENT
    )


async def _fire(manager, reminder, native, event_name):
    if native:
        await manager._async_native_trigger_callback(
            reminder.id,
            "activation",
            {"trigger": {"platform": "event", "event": event_name}},
            None,
        )
    else:
        await manager.async_fire_named_trigger(event_name, user_id="user")


@pytest.mark.parametrize("native", [False, True], ids=["named", "native"])
async def test_false_delivery_condition_cannot_be_silently_ignored(monkeypatch, native):
    manager, dispatcher = _manager(monkeypatch)
    reminder = await _create_triggered(manager, monkeypatch, native)
    condition = {
        "condition": "state",
        "entity_id": "input_boolean.ready",
        "state": "on",
    }
    monkeypatch.setattr(
        native_automation, "async_validate_native_conditions", AsyncMock()
    )
    manager._native_runtime.async_conditions_match = AsyncMock(return_value=False)
    data = SET_NATIVE_RULES_SCHEMA(
        {"reminder_id": reminder.id, "delivery_conditions": [condition]}
    )
    await manager.async_set_native_rules(**data)
    await _fire(manager, reminder, native, "parcel_ready")
    assert manager._native_runtime.async_conditions_match.await_count == 1
    assert not dispatcher.calls
    assert (await manager.async_get(reminder.id)).last_triggered_at is None
    manager._native_runtime.async_conditions_match.return_value = True
    await _fire(manager, reminder, native, "parcel_ready")
    assert len(dispatcher.calls) == 1


@pytest.mark.parametrize("native", [False, True], ids=["named", "native"])
async def test_once_reminder_rearmed_by_new_trigger_can_fire_once(monkeypatch, native):
    manager, dispatcher = _manager(monkeypatch)
    reminder = await _create_triggered(manager, monkeypatch, native)
    await _fire(manager, reminder, native, "parcel_ready")
    assert len(dispatcher.calls) == 1
    assert (await manager.async_get(reminder.id)).status is ReminderStatus.COMPLETED
    if native:
        renamed = await native_crud.async_update_native_triggered(
            manager, reminder.id, title="New title", activation_triggers=[NATIVE_EVENT]
        )
    else:
        renamed = await manager.async_update(
            reminder.id, title="New title", trigger=NAMED_EVENT
        )
    assert renamed.last_triggered_at is not None
    await _fire(manager, reminder, native, "parcel_ready")
    assert len(dispatcher.calls) == 1
    if native:
        changed = await native_crud.async_update_native_triggered(
            manager,
            reminder.id,
            activation_triggers=[{"trigger": "event", "event_type": "parcel_arrived"}],
        )
    else:
        changed = await manager.async_update(
            reminder.id, trigger={"type": "named", "trigger_id": "parcel_arrived"}
        )
    assert changed.status is ReminderStatus.WAITING_FOR_TRIGGER
    assert changed.last_triggered_at is None
    assert changed.occurrence_history == renamed.occurrence_history
    await _fire(manager, changed, native, "parcel_arrived")
    assert len(dispatcher.calls) == 2, (
        f"Rearmed with marker {changed.last_triggered_at}"
    )
    await _fire(manager, changed, native, "parcel_arrived")
    assert len(dispatcher.calls) == 2


async def test_removing_native_wait_still_checks_remaining_conditions(monkeypatch):
    manager, dispatcher = _manager(monkeypatch)
    now = datetime.now(UTC) - timedelta(minutes=1)
    reminder = _timed_reminder(
        now,
        delivery_triggers=(NATIVE_EVENT,),
        delivery_conditions=(
            {"condition": "state", "entity_id": "input_boolean.ready", "state": "on"},
        ),
    )
    manager._reminders[reminder.id] = reminder
    manager._native_runtime.async_conditions_match = AsyncMock(return_value=False)
    await manager._async_process_due(now)
    updated = await manager.async_set_native_rules(reminder.id, delivery_triggers=[])
    assert updated.status is ReminderStatus.SKIPPED
    assert updated.occurrence_history[0].completion_reason == "conditions_not_met"
    assert updated.current_occurrence_id == reminder.current_occurrence_id
    assert not dispatcher.calls


async def test_changed_rules_during_condition_evaluation_cannot_bypass_new_gate(
    monkeypatch,
):
    manager, dispatcher = _manager(monkeypatch)
    now = datetime.now(UTC) - timedelta(minutes=1)
    reminder = _timed_reminder(
        now,
        delivery_conditions=(
            {"condition": "state", "entity_id": "input_boolean.ready", "state": "on"},
        ),
    )
    manager._reminders[reminder.id] = reminder
    monkeypatch.setattr(
        native_automation, "async_validate_native_triggers", AsyncMock()
    )

    async def evaluate(_reminder):
        await manager.async_set_native_rules(
            reminder.id, delivery_triggers=[NATIVE_EVENT]
        )
        return True

    manager._native_runtime.async_conditions_match = evaluate
    await manager._async_process_due(now)
    await manager._async_process_due(now)
    assert not dispatcher.calls
    assert (
        await manager.async_get(reminder.id)
    ).status is ReminderStatus.WAITING_FOR_CONTEXT


async def test_released_claim_survives_another_write_and_skip_missed_policy(
    monkeypatch,
):
    manager, _ = _manager(monkeypatch)
    due = datetime.now(UTC) - timedelta(minutes=3)
    reminder = _timed_reminder(
        due,
        delivery_triggers=(NATIVE_EVENT,),
        scheduled_due=due,
        recurrence=RecurrenceRule(
            RecurrenceFrequency.DAILY, 1, "UTC", due.replace(tzinfo=None)
        ),
        missed_occurrence_policy=MissedOccurrencePolicy.SKIP,
        status=ReminderStatus.DELIVERING,
    )
    occurrence = reminder.occurrence_history[0].updated(
        status=OccurrenceStatus.DELIVERING,
        triggered_at=due,
    )
    reminder = reminder.updated(occurrence_history=(occurrence,))
    original = serialize_storage({reminder.id: reminder}, {})
    reloaded, users = deserialize_storage(original)
    assert reloaded[reminder.id].occurrence_history[0].retry_delivery
    manager._store.data = serialize_storage(reloaded, users)
    manager._loaded = False
    await manager.async_load()
    recovered = await manager.async_get(reminder.id)
    assert recovered.occurrence_history[0].status is OccurrenceStatus.DELIVERED
    assert not recovered.occurrence_history[0].retry_delivery
    assert recovered.current_occurrence_id != occurrence.id
    assert manager.scheduled_for is not None and manager.scheduled_for > due


async def test_released_claim_cannot_bypass_revoked_rule_permission(monkeypatch):
    manager, dispatcher = _manager(monkeypatch)
    due = datetime.now(UTC) - timedelta(minutes=1)
    reminder = _timed_reminder(
        due, delivery_triggers=(NATIVE_EVENT,), status=ReminderStatus.DELIVERING
    )
    occurrence = reminder.occurrence_history[0].updated(
        status=OccurrenceStatus.DELIVERING, triggered_at=due
    )
    reminder = reminder.updated(occurrence_history=(occurrence,))
    manager._store.data = serialize_storage({reminder.id: reminder}, {})
    manager._loaded = False
    manager._async_validate_security = AsyncMock(
        side_effect=ReminderValidationError("denied")
    )
    await manager.async_load()
    recovered = await manager.async_get(reminder.id)
    assert not dispatcher.calls
    assert recovered.status is ReminderStatus.SKIPPED
    assert recovered.occurrence_history[0].completion_reason == "permission_denied"


async def test_set_native_rules_rearms_only_when_activation_changes(monkeypatch):
    manager, dispatcher = _manager(monkeypatch)
    monkeypatch.setattr(
        native_automation, "async_validate_native_triggers", AsyncMock()
    )
    original = await _create_triggered(manager, monkeypatch, True)
    await _fire(manager, original, True, "parcel_ready")
    unchanged = await manager.async_set_native_rules(
        original.id, activation_triggers=[NATIVE_EVENT]
    )
    assert unchanged.status is ReminderStatus.COMPLETED
    changed = await manager.async_set_native_rules(
        original.id,
        activation_triggers=[{"trigger": "event", "event_type": "parcel_arrived"}],
    )
    assert changed.status is ReminderStatus.WAITING_FOR_TRIGGER
    await _fire(manager, changed, True, "parcel_arrived")
    await _fire(manager, changed, True, "parcel_arrived")
    assert len(dispatcher.calls) == 2
    with pytest.raises(ReminderValidationError, match="time-based"):
        await manager.async_set_native_rules(
            original.id, delivery_triggers=[NATIVE_EVENT]
        )
    assert not (await manager.async_get(original.id)).delivery_triggers


@pytest.mark.parametrize("expired", [False, True])
async def test_restart_reconciles_old_wait_after_last_listener_was_removed(
    monkeypatch, expired
):
    manager, dispatcher = _manager(monkeypatch)
    due = datetime.now(UTC) - timedelta(minutes=10)
    reminder = _timed_reminder(due, status=ReminderStatus.WAITING_FOR_CONTEXT)
    active = reminder.occurrence_history[0].updated(
        status=OccurrenceStatus.WAITING_FOR_CONTEXT,
        context_eligible_at=due,
        expires_at=due + timedelta(minutes=1) if expired else None,
    )
    reminder = reminder.updated(occurrence_history=(active,))
    manager._store.data = serialize_storage({reminder.id: reminder}, {})
    manager._loaded = False
    await manager.async_load()
    recovered = await manager.async_get(reminder.id)
    assert recovered.current_occurrence_id == active.id
    assert recovered.status is (
        ReminderStatus.EXPIRED if expired else ReminderStatus.DELIVERED
    )
    assert len(dispatcher.calls) == (0 if expired else 1)


async def test_restoring_rearmed_once_trigger_clears_the_spent_marker(monkeypatch):
    manager, _ = _manager(monkeypatch)
    original = await _create_triggered(manager, monkeypatch, False)
    stale = original.updated(last_triggered_at=datetime.now(UTC) - timedelta(days=1))
    records, _ = deserialize_storage(serialize_storage({original.id: stale}, {}))
    assert records[original.id].last_triggered_at is None

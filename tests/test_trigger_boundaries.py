"""Only the intended occurrence and current rule can accept a trigger hit."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from custom_components.reminders import native_automation
from custom_components.reminders.manager import ReminderValidationError
from custom_components.reminders.models import (
    ActivationType,
    OccurrenceStatus,
    ReminderStatus,
    TriggerRepeatPolicy,
)
from custom_components.reminders.storage import deserialize_storage
from tests.test_native_recovery import NATIVE_EVENT, _create_triggered, _fire
from tests.test_native_rules import _manager
from tests.test_scheduler_reliability import MIN, REQUIRED, START
from tests.test_scheduler_reliability import env as env

NAMED = {"type": "named", "trigger_id": "job"}
EVERY = TriggerRepeatPolicy.EVERY_TRIGGER


async def test_expiry_during_accepted_trigger_delivery_does_not_orphan_claim(env):
    manager = env.manager
    task = await manager.async_create_triggered(
        user_id="u1",
        title="Parcel",
        trigger=NAMED,
        repeat_policy=EVERY,
        expires_at=START + MIN,
    )
    send = env.dispatcher.async_deliver

    async def slow_send(*args):
        await env.tick(MIN)
        return await send(*args)

    env.dispatcher.async_deliver = slow_send
    await manager.async_fire_named_trigger("job", user_id="u1")
    current = await manager.async_get(task.id)
    assert current.status is ReminderStatus.EXPIRED
    assert current.occurrence_history[0].status is OccurrenceStatus.DELIVERED
    assert manager.scheduler_health()["outstanding_claim_count"] == 0
    assert manager.scheduled_for is None


@pytest.mark.parametrize("operation", ["expire", "rearm", "silence"])
async def test_trigger_snooze_cannot_leave_unreachable_scheduled_rows(env, operation):
    manager = env.manager
    task = await manager.async_create_triggered(
        user_id="u1",
        title="Parcel",
        trigger=NAMED,
        repeat_policy=EVERY,
        expires_at=START + 2 * MIN,
        acknowledgement_policy=REQUIRED,
    )
    await manager.async_fire_named_trigger("job", user_id="u1")
    delivered = await manager.async_get(task.id)
    await manager.async_snooze_occurrence(
        task.id, delivered.current_occurrence_id, duration=5 * MIN
    )
    if operation == "rearm":
        await manager.async_wait_for_next_trigger(task.id)
    elif operation == "silence":
        await manager.async_snooze(task.id, duration=MIN)
    else:
        await env.tick(2 * MIN)
    current = await manager.async_get(task.id)
    assert current.due is None
    assert all(
        row.status is not OccurrenceStatus.SCHEDULED
        for row in current.occurrence_history
    )
    assert current.occurrence_history[-1].status is (
        OccurrenceStatus.EXPIRED
        if operation == "expire"
        else OccurrenceStatus.CANCELLED
    )
    await env.tick(5 * MIN)
    assert manager.scheduled_for is None
    assert len(env.dispatcher.calls) == 1


async def test_new_event_cannot_replace_due_snooze_before_timer_runs(env):
    manager = env.manager
    task = await manager.async_create_triggered(
        user_id="u1",
        title="Parcel",
        trigger=NAMED,
        repeat_policy=EVERY,
        acknowledgement_policy=REQUIRED,
    )
    await manager.async_fire_named_trigger("job", user_id="u1")
    delivered = await manager.async_get(task.id)
    pending = await manager.async_snooze_occurrence(
        task.id, delivered.current_occurrence_id, duration=MIN
    )
    env.clock.now += MIN
    assert (
        await manager.async_activate_trigger(task.id, cause="queued", context={})
        == "inactive"
    )
    await env.tick(MIN)
    assert [r.current_occurrence_id for r, _ in env.dispatcher.calls] == [
        delivered.current_occurrence_id,
        pending.current_occurrence_id,
    ]


async def test_editing_native_title_preserves_rule_and_changing_mode_removes_it(
    monkeypatch,
):
    manager, _ = _manager(monkeypatch)
    task = await _create_triggered(manager, monkeypatch, True)
    renamed = await manager.async_update(task.id, title="Renamed")
    assert renamed.activation_triggers == (NATIVE_EVENT,)
    assert renamed.trigger_summary == task.trigger_summary
    assert renamed.trigger is None
    assert renamed.activation_armed
    timed = await manager.async_update(
        task.id, activation_type=ActivationType.TIME, due=task.created_at + MIN
    )
    assert timed.activation_type is ActivationType.TIME
    assert not timed.activation_triggers


async def test_changing_to_triggered_retires_timed_listeners(env):
    manager = env.manager
    task = await manager.async_create(
        user_id="u1", title="Timed", due=START, deliver_when=NAMED
    )
    current = await manager.async_update(
        task.id, activation_type=ActivationType.TRIGGER, trigger=NAMED
    )
    assert current.activation_armed and current.deliver_when is None
    assert current.occurrence_history[0].status is OccurrenceStatus.CANCELLED
    assert (await manager.async_fire_named_trigger("job", user_id="u1"))[
        "activated"
    ] == 1
    assert len(env.dispatcher.calls) == 1


async def test_changing_native_rule_cancels_waiting_snooze(monkeypatch):
    manager, dispatcher = _manager(monkeypatch)
    monkeypatch.setattr(
        native_automation, "async_validate_native_triggers", AsyncMock()
    )
    task = await _create_triggered(manager, monkeypatch, True)
    await manager.async_update(task.id, repeat_policy=EVERY)
    await _fire(manager, task, True, "parcel_ready")
    current = await manager.async_get(task.id)
    pending = await manager.async_snooze_occurrence(
        task.id, current.current_occurrence_id, duration=5 * MIN
    )
    assert "activation" not in native_automation._native_subscriptions(pending)
    changed = await manager.async_set_native_rules(
        task.id,
        activation_triggers=[
            {"trigger": "event", "event_type": "delivered", "alias": "New rule"}
        ],
    )
    assert "activation" in native_automation._native_subscriptions(changed)
    assert changed.trigger_summary == "New rule"
    assert changed.occurrence_history[-1].status is OccurrenceStatus.CANCELLED
    assert changed.due is manager.scheduled_for is None
    assert len(dispatcher.calls) == 1


async def test_cannot_supersede_a_claim_while_provider_is_running(env):
    manager = env.manager
    task = await manager.async_create_triggered(
        user_id="u1", title="Parcel", trigger=NAMED
    )
    send = env.dispatcher.async_deliver

    async def rearm(*args):
        with pytest.raises(ReminderValidationError, match="delivered"):
            await manager.async_wait_for_next_trigger(task.id)
        return await send(*args)

    env.dispatcher.async_deliver = rearm
    assert (await manager.async_fire_named_trigger("job", user_id="u1"))[
        "activated"
    ] == 1
    row = (await manager.async_get(task.id)).occurrence_history[0]
    assert row.status is OccurrenceStatus.DELIVERED


async def test_already_claimed_trigger_restarts_after_activation_window_closes(
    env, monkeypatch
):
    manager = env.manager
    task = await manager.async_create_triggered(
        user_id="u1",
        title="Parcel",
        trigger=NAMED,
        repeat_policy=EVERY,
        expires_at=START + MIN,
    )
    with monkeypatch.context() as context:
        context.setattr(
            env.dispatcher,
            "async_deliver",
            AsyncMock(side_effect=asyncio.CancelledError),
        )
        with pytest.raises(asyncio.CancelledError):
            await manager.async_fire_named_trigger("job", user_id="u1")
    env.clock.now += 2 * MIN
    manager._reminders, manager._users = deserialize_storage(manager._store.data)
    await manager._async_process_due(env.clock.now, recover_missed=True)
    current = await manager.async_get(task.id)
    assert current.status is ReminderStatus.EXPIRED
    assert current.occurrence_history[0].status is OccurrenceStatus.DELIVERED
    assert len(env.dispatcher.calls) == 1
    assert manager.scheduled_for is None


async def test_activation_expiry_does_not_replace_a_dismissal(env):
    manager = env.manager
    task = await manager.async_create_triggered(
        user_id="u1",
        title="Parcel",
        trigger=NAMED,
        acknowledgement_policy=REQUIRED,
        expires_at=START + MIN,
    )
    await manager.async_fire_named_trigger("job", user_id="u1")
    await manager.async_acknowledge(task.id)
    await env.tick(MIN)
    current = await manager.async_get(task.id)
    assert current.status is ReminderStatus.ACKNOWLEDGED
    assert manager.scheduled_for is None


async def test_due_trigger_boundaries_cannot_disappear_during_an_unrelated_edit(env):
    manager = env.manager
    task = await manager.async_create_triggered(
        user_id="u1",
        title="Parcel",
        trigger=NAMED,
        available_from=START + MIN,
        expires_at=START + 2 * MIN,
    )
    other = await manager.async_create(
        user_id="u1", title="Other", due=START + 10 * MIN
    )
    for minute, status in (
        (1, ReminderStatus.WAITING_FOR_TRIGGER),
        (2, ReminderStatus.EXPIRED),
    ):
        env.clock.now = START + minute * MIN
        await manager.async_update(other.id, title=str(minute))
        assert manager.scheduled_for == env.clock.now
        await env.tick(minute * MIN)
        assert (await manager.async_get(task.id)).status is status
    assert manager.scheduled_for == other.due

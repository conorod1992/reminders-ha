"""Delivery windows, listener invalidation and duration progress at boundaries."""

from datetime import timedelta

import pytest
from homeassistant.core import State

from custom_components.reminders.models import ReminderStatus
from tests.test_scheduler_reliability import DAY, MIN, START, daily, edit
from tests.test_scheduler_reliability import env as env

HOME = {"type": "state", "entity_id": "person.sam", "to": "home"}


@pytest.mark.parametrize("delay", [timedelta(seconds=59), MIN, DAY])
async def test_matching_state_cannot_release_an_expired_occurrence(env, delay):
    manager = env.manager
    task = await manager.async_create(
        user_id="u1",
        title="Parcel",
        due=START + MIN,
        deliver_when=HOME,
        expires_after_seconds=60,
    )
    manager._hass.states["person.sam"] = State("person.sam", "home")
    await env.tick(MIN + delay)
    current = await manager.async_get(task.id)
    if delay < MIN:
        assert current.status is ReminderStatus.DELIVERED
        assert len(env.dispatcher.calls) == 1
        return
    assert current.status is ReminderStatus.EXPIRED
    assert current.occurrence_history[0].expires_at == START + 2 * MIN
    assert [event["action"] for event in env.events] == ["expired"]
    assert not env.dispatcher.calls
    assert manager.scheduled_for is None


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("clear_window", [False, True])
async def test_removing_gate_at_expiry_resolves_wait_without_delivery(
    env, native, clear_window
):
    manager = env.manager
    task = await manager.async_create_recurring(
        user_id="u1",
        title="Parcel",
        recurrence=daily(),
        deliver_when=HOME,
        expires_after_seconds=60,
    )
    await env.tick(MIN)
    env.clock.now = START + 2 * MIN
    changes = {} if native else {"deliver_when": None}
    if clear_window:
        changes["expires_after_seconds"] = None
    current = await edit(manager, task.id, native, **changes)
    assert not env.dispatcher.calls
    assert current.status is ReminderStatus.PENDING
    assert current.last_occurrence_status is ReminderStatus.EXPIRED
    assert current.due == manager.scheduled_for == START + DAY + MIN
    assert [event["action"] for event in env.events] == ["expired"]
    await env.tick(DAY + MIN)
    assert len(env.dispatcher.calls) == 1


async def test_snoozing_wait_restarts_window_without_inheriting_duration(
    env, monkeypatch
):
    manager = env.manager
    monkeypatch.setattr(
        "custom_components.reminders.manager.async_call_later", lambda *_: lambda: None
    )
    task = await manager.async_create(
        user_id="u1",
        title="Parcel",
        due=START + MIN,
        deliver_when={**HOME, "for_seconds": 30},
        expires_after_seconds=60,
    )
    await env.tick(MIN)
    await manager._async_start_trigger_duration(
        task.id, role="deliver_when", cause="future_transition", context={}
    )
    assert manager._trigger_duration_timers
    current = await manager.async_snooze(task.id, duration=5 * MIN)
    row = current.occurrence_history[0]
    assert row.expires_at is row.context_eligible_at is None
    assert not current.trigger_duration_waits
    assert not manager._trigger_duration_timers
    assert row.scheduled_due == START + MIN
    assert manager.scheduled_for == START + 6 * MIN
    await env.tick(6 * MIN)
    current = await manager.async_get(task.id)
    assert current.status is ReminderStatus.WAITING_FOR_CONTEXT
    assert manager.scheduled_for == START + 7 * MIN
    updated = await manager.async_update(task.id, expires_after_seconds=120)
    assert (
        updated.occurrence_history[0].expires_at
        == manager.scheduled_for
        == START + 8 * MIN
    )
    await env.tick(8 * MIN)
    assert (await manager.async_get(task.id)).status is ReminderStatus.EXPIRED
    assert not env.dispatcher.calls


@pytest.mark.parametrize("skip", [False, True])
async def test_wait_and_skip_do_not_leave_stale_progress_or_a_stale_panel(
    env, monkeypatch, skip
):
    manager = env.manager
    monkeypatch.setattr(
        "custom_components.reminders.manager.async_call_later", lambda *_: lambda: None
    )
    task = await manager.async_create_recurring(
        user_id="u1",
        title="Parcel",
        recurrence=daily(),
        deliver_when={**HOME, "for_seconds": 30},
        expires_after_seconds=60,
    )
    changes = []
    manager.async_subscribe(changes.append)
    await env.tick(MIN)
    assert changes == [frozenset({"u1"})]
    changes.clear()
    await manager._async_start_trigger_duration(
        task.id, role="deliver_when", cause="future_transition", context={}
    )
    if skip:
        await manager.async_skip_next(task.id)
    else:
        await env.tick(2 * MIN)
    assert changes == [frozenset({"u1"})]
    assert not (await manager.async_get(task.id)).trigger_duration_waits
    assert not manager._trigger_duration_timers
    assert manager.scheduled_for == START + DAY + MIN

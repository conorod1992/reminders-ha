"""Trigger callback identity, outcome reporting and listener recovery."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from custom_components.reminders.models import ReminderStatus
from tests.test_scheduler_reliability import MIN, START
from tests.test_scheduler_reliability import env as env

NAMED = {"type": "named", "trigger_id": "job"}


@pytest.mark.parametrize("change", ["user", "rule"])
async def test_named_event_cannot_follow_a_transfer_or_replacement_rule(env, change):
    manager = env.manager
    tasks = [
        await manager.async_create_triggered(user_id="u1", title=title, trigger=NAMED)
        for title in ("First", "Second")
    ]
    send = env.dispatcher.async_deliver

    async def change_other(reminder, policy):
        if not env.dispatcher.calls:
            other = next(task for task in tasks if task.id != reminder.id)
            if change == "user":
                await manager.async_update(other.id, user_id="u2")
            else:
                await manager.async_update(
                    other.id, trigger={"type": "named", "trigger_id": "changed"}
                )
        return await send(reminder, policy)

    env.dispatcher.async_deliver = change_other
    result = await manager.async_fire_named_trigger("job", user_id="u1")
    assert result["matched"] == 2
    assert result["activated"] == result["skipped_inactive"] == 1
    assert [r.user_id for r, _ in env.dispatcher.calls] == ["u1"]
    result = await manager.async_fire_named_trigger(
        "job" if change == "user" else "changed",
        user_id="u2" if change == "user" else "u1",
    )
    assert result["activated"] == 1


async def test_named_delivery_blocked_by_conditions_does_not_report_success(
    env, monkeypatch
):
    manager = env.manager
    task = await manager.async_create(
        user_id="u1", title="Parcel", due=START, deliver_when=NAMED
    )
    monkeypatch.setattr(
        manager, "_async_activation_conditions_match", AsyncMock(return_value=False)
    )
    result = await manager.async_fire_named_trigger("job", user_id="u1")
    assert result["matched"] == result["skipped_inactive"] == 1
    assert result["activated"] == 0
    assert not env.dispatcher.calls
    assert (
        await manager.async_get(task.id)
    ).status is ReminderStatus.WAITING_FOR_CONTEXT


async def test_superseded_completion_cannot_resolve_new_schedule(env, monkeypatch):
    manager = env.manager
    task = await manager.async_create(
        user_id="u1", title="Parcel", due=START + MIN, complete_when=NAMED
    )

    async def change_rule(*_):
        await manager.async_update(
            task.id,
            due=START + 4 * MIN,
            complete_when={"type": "named", "trigger_id": "changed"},
        )
        return True

    monkeypatch.setattr(manager, "_async_trigger_permission_allowed", change_rule)
    result = await manager.async_complete_automatically(
        task.id, cause="named", context={}
    )
    assert result == "inactive"
    assert (await manager.async_get(task.id)).status is ReminderStatus.PENDING
    assert manager.scheduled_for == START + 4 * MIN


async def test_listener_attachment_failure_does_not_strand_unrelated_claim(
    env, monkeypatch
):
    manager = env.manager
    callbacks = []

    def track(_hass, delay, callback):
        callbacks.append((delay, callback))
        return lambda: None

    def fail(*_args):
        raise RuntimeError("Not ready")

    monkeypatch.setattr(
        "custom_components.reminders.triggers.registry.async_track_state_change_event",
        fail,
    )
    monkeypatch.setattr(
        "custom_components.reminders.triggers.registry.async_call_later",
        track,
        raising=False,
    )
    await manager.async_create(
        user_id="u1",
        title="Waiting",
        due=START + MIN,
        deliver_when={"type": "state", "entity_id": "person.sam", "to": "home"},
    )
    other = await manager.async_create(user_id="u1", title="Other", due=START + MIN)
    await env.tick(MIN)
    assert [r.id for r, _ in env.dispatcher.calls] == [other.id]
    assert manager.scheduler_health()["missing_trigger_listener_count"] == 1
    assert len(callbacks) == 1
    monkeypatch.setattr(
        "custom_components.reminders.triggers.registry.async_track_state_change_event",
        lambda *_: lambda: None,
    )
    await callbacks[0][1](env.clock.now)
    assert manager.scheduler_health()["missing_trigger_listener_count"] == 0


@pytest.mark.parametrize("unload", [False, True])
async def test_failed_listener_retries_back_off_and_cannot_reappear_after_removal(
    env, monkeypatch, unload
):
    manager = env.manager
    callbacks = []
    cancelled = []

    def track(_hass, delay, callback):
        callbacks.append((delay, callback))
        return lambda: cancelled.append(delay)

    def fail(*_args):
        raise RuntimeError("Not ready")

    monkeypatch.setattr(
        "custom_components.reminders.triggers.registry.async_track_state_change_event",
        fail,
    )
    monkeypatch.setattr(
        "custom_components.reminders.triggers.registry.async_call_later", track
    )
    task = await manager.async_create_triggered(
        user_id="u1",
        title="Parcel",
        trigger={"type": "state", "entity_id": "person.sam", "to": "home"},
    )
    for delay in (5, 10, 20, 40, 80, 160, 300, 300):
        assert callbacks[-1][0] == delay
        await callbacks[-1][1](env.clock.now)
    assert len(callbacks) == 9
    if unload:
        await manager.async_unload()
    else:
        await manager.async_delete(task.id)
    assert cancelled == [300]
    await callbacks[-1][1](env.clock.now)
    assert len(callbacks) == 9
    assert manager.trigger_listener_count == 0


async def test_queued_listener_callback_does_not_follow_removed_target(
    env, monkeypatch
):
    manager = env.manager
    state = {"type": "state", "entity_id": "person.sam", "to": "home"}
    for index in range(5):
        await manager.async_create_triggered(
            user_id="u1", title=str(index), trigger=state
        )
    (entry,) = manager._trigger_registry._entries.values()
    started = asyncio.Event()
    release = asyncio.Event()
    active = set()

    async def wait_for_others(reminder_id, *_args):
        active.add(reminder_id)
        if len(active) == 4:
            started.set()
        await release.wait()

    monkeypatch.setattr(manager._trigger_registry, "_callback", wait_for_others)
    pending = asyncio.create_task(
        manager._trigger_registry._activate(entry, "future_transition", {})
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        (queued,) = entry.reminder_ids - active
        await manager.async_update(queued, trigger=NAMED)
    finally:
        release.set()
        await pending
    assert len(active) == 4


async def test_new_listener_cannot_receive_an_event_queued_for_an_earlier_registration(
    env, monkeypatch
):
    from homeassistant.core import Event, State

    manager = env.manager
    state = {"type": "state", "entity_id": "person.sam", "to": "home"}
    old = await manager.async_create_triggered(user_id="u1", title="Old", trigger=state)
    ((key, entry),) = manager._trigger_registry._entries.items()
    event = Event(
        "state_changed",
        {
            "old_state": State("person.sam", "not_home"),
            "new_state": State("person.sam", "home"),
        },
    )
    callback = manager._trigger_registry._async_state_changed(
        key, event, entry, entry.reminder_ids
    )
    await manager.async_delete(old.id)
    await manager.async_create_triggered(user_id="u1", title="New", trigger=state)
    await callback
    assert not env.dispatcher.calls

"""Exact timer, expiry and repeat-delivery regression tests."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.core import State

from custom_components.reminders.interop_manager import InteropReminderManager
from custom_components.reminders.manager import ReminderValidationError
from custom_components.reminders.models import (
    AcknowledgementPolicy,
    EscalationPolicy,
    OccurrenceStatus,
    ReminderStatus,
)
from custom_components.reminders.native_scheduled_crud import (
    async_update_native_scheduled,
)
from custom_components.reminders.recurrence import RecurrenceFrequency, RecurrenceRule
from custom_components.reminders.storage import deserialize_storage, serialize_storage
from tests.conftest import FakeDispatcher, FakeStore

MIN = timedelta(minutes=1)
DAY = timedelta(days=1)
START = datetime(2026, 1, 1, 9, tzinfo=UTC)
REQUIRED = AcknowledgementPolicy.REQUIRED


def daily(count=None):
    return RecurrenceRule(
        RecurrenceFrequency.DAILY,
        1,
        "UTC",
        (START + MIN).replace(tzinfo=None),
        occurrence_count=count,
    )


@pytest.fixture
async def env(monkeypatch):
    clock = SimpleNamespace(now=START)
    monkeypatch.setattr(
        "custom_components.reminders.manager.dt_util.utcnow", lambda: clock.now
    )
    monkeypatch.setattr(
        "custom_components.reminders.manager.async_track_point_in_utc_time",
        lambda *args: lambda: None,
    )
    monkeypatch.setattr(
        "custom_components.reminders.triggers.registry.async_track_state_change_event",
        lambda *args: lambda: None,
    )
    events = []
    hass = SimpleNamespace(
        states={"person.sam": State("person.sam", "not_home")},
        bus=SimpleNamespace(async_fire=lambda event, data: events.append(data)),
        create_task=lambda coro, name=None: asyncio.create_task(coro, name=name),
    )
    dispatcher = FakeDispatcher()
    manager = InteropReminderManager(hass, FakeStore(), dispatcher)
    await manager.async_load()

    async def tick(offset):
        clock.now = START + offset
        await manager._async_timer_fired(clock.now)

    yield SimpleNamespace(
        manager=manager, dispatcher=dispatcher, events=events, tick=tick, clock=clock
    )
    await manager.async_unload()


async def test_rescheduling_with_expiry_disarms_old_context_deadline(env):
    manager = env.manager
    reminder = await manager.async_create(
        user_id="u1",
        title="Parcel",
        due=START + MIN,
        deliver_when={"type": "state", "entity_id": "person.sam", "to": "home"},
        expires_after_seconds=300,
    )
    await env.tick(MIN)
    assert manager.scheduled_for == START + 6 * MIN
    new_due = START + 121 * MIN
    await manager.async_update(reminder.id, due=new_due, expires_after_seconds=300)
    # Even if the old callback races with the edit it must not re-arm itself.
    await env.tick(6 * MIN)
    await env.tick(7 * MIN)
    item = (await manager.async_get(reminder.id)).occurrence_history[0]
    assert manager.scheduled_for == new_due
    assert item.status is OccurrenceStatus.SCHEDULED
    assert item.scheduled_due == new_due and item.expires_at is None


async def test_snooze_cannot_silently_resume_a_paused_series(env):
    manager = env.manager
    reminder = await manager.async_create_recurring(
        user_id="u1", title="Daily", recurrence=daily()
    )
    await manager.async_pause(reminder.id)
    with pytest.raises(ReminderValidationError, match="paused"):
        await manager.async_snooze(reminder.id, duration=20 * MIN)
    await env.tick(20 * MIN)
    await env.tick(DAY + 20 * MIN)
    current = await manager.async_get(reminder.id)
    assert current.paused
    assert len(env.dispatcher.calls) == 0
    assert current.status is ReminderStatus.PAUSED and manager.scheduled_for is None


async def test_exhausted_escalation_cannot_rearm_past_deadline_after_snooze(env):
    manager = env.manager
    reminder = await manager.async_create_recurring(
        user_id="u1",
        title="Daily",
        recurrence=daily(),
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(1, 5, 1),
    )
    await env.tick(MIN)
    await env.tick(2 * MIN)
    assert len(env.dispatcher.calls) == 2
    await manager.async_snooze_occurrence(
        reminder.id, reminder.current_occurrence_id, duration=20 * MIN
    )
    await env.tick(22 * MIN)
    assert len(env.dispatcher.calls) == 3
    await env.tick(23 * MIN)
    await env.tick(24 * MIN)
    assert manager.scheduled_for > START + 24 * MIN


async def test_concurrent_due_passes_respect_escalation_repeat_interval(env):
    manager = env.manager
    reminder = await manager.async_create(
        user_id="u1",
        title="Task",
        due=START + MIN,
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(1, 5, 3),
    )
    await env.tick(MIN)
    started, release = asyncio.Event(), asyncio.Event()
    deliver = env.dispatcher.async_deliver

    async def block_first_attempt(*args):
        if not started.is_set():
            started.set()
            await release.wait()
        return await deliver(*args)

    env.dispatcher.async_deliver = block_first_attempt
    task = asyncio.create_task(env.tick(2 * MIN))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        # A newly created due-now reminder also enters the due processor.
        await manager.async_create(user_id="u1", title="Task 2", due=START + 2 * MIN)
    finally:
        release.set()
        await task
    item = (await manager.async_get(reminder.id)).occurrence_history[0]
    assert item.escalation_attempt_count == 1
    assert item.next_escalation_at == START + 7 * MIN


async def test_transient_expiry_save_error_keeps_scheduler_alive(env, monkeypatch):
    manager = env.manager
    await manager.async_create(
        user_id="u1",
        title="Parcel",
        due=START + MIN,
        deliver_when={"type": "state", "entity_id": "person.sam", "to": "home"},
        expires_after_seconds=300,
    )
    other = await manager.async_create(
        user_id="u1", title="Unrelated task", due=START + 12 * MIN
    )
    await env.tick(MIN)
    assert manager.scheduled_for == START + 6 * MIN
    save = manager._store.async_save
    failed = False

    async def fail_once(data):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("Temporary storage failure during expiry")
        await save(data)

    monkeypatch.setattr(manager._store, "async_save", fail_once)
    with suppress(OSError):
        await env.tick(6 * MIN)
    assert failed
    assert (await manager.async_get(other.id)).status is ReminderStatus.PENDING
    assert manager.scheduled_for is not None
    assert START + 6 * MIN < manager.scheduled_for <= other.due
    await env.tick(manager.scheduled_for - START)
    await env.tick(12 * MIN)
    assert [r.id for r, _ in env.dispatcher.calls] == [other.id]


async def test_deleting_a_queued_escalation_before_dispatch_prevents_send(env):
    manager = env.manager
    for name in ("First", "Second"):
        await manager.async_create(
            user_id="u1",
            title=name,
            due=START,
            escalation=EscalationPolicy(1, 5, 1),
            acknowledgement_policy=REQUIRED,
        )
    assert len(env.dispatcher.calls) == 2
    second = env.dispatcher.calls[-1][0].id
    started, release = asyncio.Event(), asyncio.Event()
    deliver = env.dispatcher.async_deliver

    async def block_first(reminder, policy):
        if reminder.title == "First":
            started.set()
            await release.wait()
        return await deliver(reminder, policy)

    env.dispatcher.async_deliver = block_first
    env.clock.now += MIN
    task = asyncio.create_task(manager._async_timer_fired(env.clock.now))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await manager.async_delete(second)
        assert second not in manager._reminders
    finally:
        release.set()
        await task
    assert [r.title for r, _ in env.dispatcher.calls[2:]] == ["First"]


async def test_failed_claim_retries_are_bounded_and_cancelled_on_unload(
    env, monkeypatch
):
    manager = env.manager
    await manager.async_create(user_id="u1", title="Task", due=START + MIN)

    async def fail(_data):
        raise OSError("Storage offline")

    monkeypatch.setattr(manager._store, "async_save", fail)
    for seconds in (5, 10, 20, 40, 80, 160, 300, 300):
        due = manager.scheduled_for
        with pytest.raises(OSError):
            await env.tick(due - START)
        assert manager.scheduled_for == due + timedelta(seconds=seconds)
    assert not env.dispatcher.calls
    await manager.async_unload()
    assert manager.scheduled_for is None


async def test_restart_repairs_saved_wait_and_exhausted_repeat(env):
    manager = env.manager
    reminder = await manager.async_create(
        user_id="u1",
        title="Parcel",
        due=START + DAY,
        escalation=EscalationPolicy(1, 5, 1),
    )
    scheduled = reminder.occurrence_history[0]
    stale = scheduled.updated(
        status=OccurrenceStatus.WAITING_FOR_CONTEXT,
        due=START,
        scheduled_due=START,
        expires_at=START + MIN,
        context_eligible_at=START,
    )
    old = scheduled.updated(
        id="previous",
        status=OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
        escalation_attempt_count=1,
        next_escalation_at=START,
    )
    broken = reminder.updated(occurrence_history=(old, stale))
    data = serialize_storage({broken.id: broken}, {})
    restored, _users = deserialize_storage(data)
    exhausted, repaired = restored[broken.id].occurrence_history
    assert exhausted.next_escalation_at is None
    assert repaired == scheduled


async def test_delete_while_repeat_permissions_are_checked(env, monkeypatch):
    manager = env.manager
    item = await manager.async_create(
        user_id="u1",
        title="Task",
        due=START,
        escalation=EscalationPolicy(1, 5, 1),
        acknowledgement_policy=REQUIRED,
    )

    async def delete_before_claim(_hass, _user, policy):
        await manager.async_delete(item.id)
        return policy, ()

    monkeypatch.setattr(
        "custom_components.reminders.manager.async_filter_delivery_policy_permissions",
        delete_before_claim,
    )
    await env.tick(MIN)
    assert len(env.dispatcher.calls) == 1
    assert manager.scheduled_for is None


async def test_rescheduling_and_removing_a_gate_reuses_new_due(env):
    reminder = await env.manager.async_create(
        user_id="u1",
        title="Task",
        due=START,
        deliver_when={"type": "state", "entity_id": "person.sam", "to": "home"},
        expires_after_seconds=300,
    )
    changed = await env.manager.async_update(
        reminder.id, due=START + DAY, deliver_when=None, expires_after_seconds=None
    )
    occurrence = changed.occurrence_history[0]
    assert occurrence.scheduled_due == occurrence.due == START + DAY
    assert occurrence.expires_at is None
    await env.tick(DAY)
    assert len(env.dispatcher.calls) == 1


async def edit(manager, reminder_id, native, **changes):
    if native:
        return await async_update_native_scheduled(
            manager,
            reminder_id,
            delivery_triggers=[],
            delivery_conditions=[],
            completion_triggers=[],
            **changes,
        )
    return await manager.async_update(reminder_id, **changes)


@pytest.mark.parametrize("native", [True, False])
async def test_identical_recurrence_preserves_skipped_date(env, native):
    manager = env.manager
    reminder = await manager.async_create_recurring(
        user_id="u1", title="Task", recurrence=daily(3)
    )
    skipped = await manager.async_skip_next(reminder.id)
    assert skipped.due == START + DAY + MIN
    updated = await edit(
        manager, reminder.id, native, title="Task renamed", recurrence=daily(3)
    )
    assert updated.title == "Task renamed"
    assert updated.occurrence_history == skipped.occurrence_history
    assert updated.current_occurrence_id == skipped.current_occurrence_id
    assert updated.due == manager.scheduled_for == skipped.due
    await env.tick(MIN)
    assert not env.dispatcher.calls
    await env.tick(DAY + MIN)
    assert len(env.dispatcher.calls) == 1


@pytest.mark.parametrize("native", [True, False])
async def test_unchanged_policy_does_not_restart_exhausted_escalation(env, native):
    manager = env.manager
    item = await manager.async_create(
        user_id="u1",
        title="Example",
        due=START + MIN,
        escalation=EscalationPolicy(1, 5, 1),
        acknowledgement_policy=REQUIRED,
    )
    await env.tick(MIN)
    await env.tick(2 * MIN)
    assert len(env.dispatcher.calls) == 2
    before = await manager.async_get(item.id)
    updated = await edit(
        manager,
        item.id,
        native,
        title="Example renamed",
        escalation={"initial_delay_minutes": 1, "repeat_minutes": 5, "max_attempts": 1},
    )
    assert updated.occurrence_history == before.occurrence_history
    assert manager.scheduled_for is None
    await env.tick(10 * MIN)
    assert len(env.dispatcher.calls) == 2
    # Deliberately changing the policy starts a fresh budget.
    changed = await edit(manager, item.id, native, escalation=EscalationPolicy(2, 5, 3))
    assert changed.occurrence_history[-1].escalation_attempt_count == 0
    assert (
        changed.occurrence_history[-1].escalation_history
        == before.occurrence_history[-1].escalation_history
    )
    assert manager.scheduled_for == START + 12 * MIN
    await env.tick(12 * MIN)
    assert len(env.dispatcher.calls) == 3
    occurrence = (await manager.async_get(item.id)).occurrence_history[-1]
    assert occurrence.escalation_attempt_count == 1
    assert [attempt.number for attempt in occurrence.escalation_history] == [1, 2]

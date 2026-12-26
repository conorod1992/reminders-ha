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


async def test_completing_final_delivery_resolves_series_and_event(env):
    manager = env.manager
    reminder = await manager.async_create_recurring(
        user_id="u1",
        title="Task",
        recurrence=daily(1),
        acknowledgement_policy=REQUIRED,
        allow_manual_completion=True,
    )
    await env.tick(MIN)
    await manager.async_complete(reminder.id)
    current = await manager.async_get(reminder.id)
    assert current.occurrence_history[0].status is OccurrenceStatus.COMPLETED
    assert current.status is ReminderStatus.COMPLETED
    assert current.last_occurrence_status is ReminderStatus.COMPLETED
    assert (await manager.async_list(statuses={ReminderStatus.COMPLETED})) == [current]
    assert env.events[-1]["reminder_status"] == "completed"
    assert env.events[-1]["occurrence_status"] == "completed"


async def test_acknowledging_first_delivery_does_not_resolve_final_delivery(env):
    manager = env.manager
    reminder = await manager.async_create_recurring(
        user_id="u1", title="Task", recurrence=daily(2), acknowledgement_policy=REQUIRED
    )
    await env.tick(MIN)
    await env.tick(DAY + MIN)
    await manager.async_acknowledge(
        reminder.id, occurrence_id=reminder.current_occurrence_id
    )
    current = await manager.async_get(reminder.id)
    assert (
        current.occurrence_history[-1].status
        is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
    )
    assert current.status is ReminderStatus.AWAITING_ACKNOWLEDGEMENT
    assert env.events[-1]["reminder_status"] == "awaiting_acknowledgement"
    assert env.events[-1]["occurrence_status"] == "acknowledged"
    await manager.async_acknowledge(
        reminder.id, occurrence_id=current.current_occurrence_id
    )
    assert (await manager.async_get(reminder.id)).status is ReminderStatus.ACKNOWLEDGED
    assert env.events[-1]["reminder_status"] == "acknowledged"


@pytest.mark.parametrize("final_action", ["acknowledge", "complete"])
async def test_resolving_final_then_older_keeps_final_status_and_events(
    env, final_action
):
    manager = env.manager
    reminder = await manager.async_create_recurring(
        user_id="u1",
        title="Task",
        recurrence=daily(2),
        acknowledgement_policy=REQUIRED,
        allow_manual_completion=True,
    )
    await env.tick(MIN)
    await env.tick(DAY + MIN)
    final = await manager.async_get(reminder.id)
    action = (
        manager.async_acknowledge
        if final_action == "acknowledge"
        else manager.async_complete
    )
    status = (
        ReminderStatus.ACKNOWLEDGED
        if final_action == "acknowledge"
        else ReminderStatus.COMPLETED
    )
    await action(reminder.id, occurrence_id=final.current_occurrence_id)
    assert (
        env.events[-1]["occurrence_status"]
        == env.events[-1]["reminder_status"]
        == status.value
    )
    earlier_action = (
        manager.async_complete
        if final_action == "acknowledge"
        else manager.async_acknowledge
    )
    await earlier_action(reminder.id, occurrence_id=reminder.current_occurrence_id)
    resolved = await manager.async_get(reminder.id)
    assert resolved.status is resolved.last_occurrence_status is status
    assert resolved.due is None and manager.scheduled_for is None
    assert env.events[-1]["occurrence_id"] == reminder.current_occurrence_id
    assert env.events[-1]["reminder_status"] == status.value
    assert (await manager.async_list(statuses={status})) == [resolved]


@pytest.mark.parametrize("native", [False, True])
async def test_automatic_completion_of_final_delivery_reports_consistent_state(
    env, native, monkeypatch
):
    manager = env.manager
    reminder = await manager.async_create_recurring(
        user_id="u1",
        title="Auto",
        recurrence=daily(1),
        acknowledgement_policy=REQUIRED,
        complete_when=None if native else {"type": "named", "trigger_id": "done"},
    )
    if native:
        from unittest.mock import AsyncMock

        monkeypatch.setattr(manager._native_runtime, "async_sync", AsyncMock())
        monkeypatch.setattr(
            "custom_components.reminders.native_automation.async_validate_native_triggers",
            AsyncMock(),
        )
        await manager.async_set_native_rules(
            reminder.id,
            completion_triggers=[{"trigger": "event", "event_type": "done"}],
        )
    await env.tick(MIN)
    action = (
        manager.async_complete_native
        if native
        else manager.async_complete_automatically
    )
    assert await action(reminder.id, cause="done", context={}) == "completed"
    resolved = await manager.async_get(reminder.id)
    assert (
        resolved.status is resolved.last_occurrence_status is ReminderStatus.COMPLETED
    )
    assert resolved.due is None and manager.scheduled_for is None
    assert (
        env.events[-1]["reminder_status"]
        == env.events[-1]["occurrence_status"]
        == "completed"
    )


async def test_restart_reconciles_old_final_acknowledgement_against_actual_row(env):
    item = await env.manager.async_create_recurring(
        user_id="u1",
        title="Task",
        recurrence=daily(2),
        acknowledgement_policy=REQUIRED,
    )
    await env.tick(MIN)
    await env.tick(DAY + MIN)
    latest = await env.manager.async_get(item.id)
    stale = latest.updated(status=ReminderStatus.ACKNOWLEDGED)
    records, _ = deserialize_storage(serialize_storage({item.id: stale}, {}))
    assert records[item.id].status is ReminderStatus.AWAITING_ACKNOWLEDGEMENT
    assert records[item.id].occurrence_history == latest.occurrence_history


@pytest.mark.parametrize("snooze", [False, True])
async def test_blocked_retry_allows_first_sends_and_next_timer(env, snooze):
    manager = env.manager
    earlier = await manager.async_create_recurring(
        user_id="u1",
        title="Earlier",
        recurrence=daily(),
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(1, 5, 2),
    )
    await env.tick(MIN)
    if snooze:
        await manager.async_snooze_occurrence(
            earlier.id, earlier.current_occurrence_id, duration=MIN
        )
    for name, offset in (("Current", 2), ("Later", 3)):
        await manager.async_create(user_id="u1", title=name, due=START + offset * MIN)
    blocked, release, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()
    deliver = env.dispatcher.async_deliver

    async def dispatch(reminder, policy):
        if reminder.id == earlier.id:
            assert reminder.current_occurrence_id == earlier.current_occurrence_id
            blocked.set()
            await release.wait()
        result = await deliver(reminder, policy)
        if reminder.title == "Current":
            sent.set()
        return result

    env.dispatcher.async_deliver = dispatch
    task = asyncio.create_task(env.tick(2 * MIN))
    try:
        await asyncio.wait_for(blocked.wait(), 2)
        await asyncio.wait_for(sent.wait(), 2)
        assert manager.scheduled_for == START + 3 * MIN
        await asyncio.wait_for(env.tick(3 * MIN), 2)
        assert [r.title for r, _ in env.dispatcher.calls] == [
            "Earlier",
            "Current",
            "Later",
        ]
        assert manager.scheduled_for == START + DAY + MIN
    finally:
        release.set()
        await task
    assert len(env.dispatcher.calls) == 4
    assert manager.scheduled_for == START + (4 if snooze else 8) * MIN


async def test_overlapping_due_passes_share_four_slots(env, monkeypatch):
    for index in range(10):
        await env.manager.async_create(
            user_id="u1", title=f"Reminder {index}", due=START + (1 + index // 5) * MIN
        )
    active = peak = 0
    full, release = asyncio.Event(), asyncio.Event()
    deliver = env.dispatcher.async_deliver

    async def block(reminder, policy):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        if active == 4:
            full.set()
        await release.wait()
        active -= 1
        return await deliver(reminder, policy)

    env.dispatcher.async_deliver = block
    second_started = asyncio.Event()
    run_workers = env.manager._async_run_due_workers

    async def observe_workers(now, *args):
        if now == START + 2 * MIN:
            second_started.set()
        await run_workers(now, *args)

    monkeypatch.setattr(env.manager, "_async_run_due_workers", observe_workers)
    tasks = [asyncio.create_task(env.tick(MIN))]
    try:
        await asyncio.wait_for(full.wait(), 2)
        assert env.manager.scheduled_for == START + 2 * MIN
        tasks.append(asyncio.create_task(env.tick(2 * MIN)))
        await asyncio.wait_for(second_started.wait(), 2)
        await asyncio.sleep(0)
        assert active == 4
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert peak == 4
    assert len({r.id for r, _ in env.dispatcher.calls}) == 10
    assert env.manager.scheduled_for is None


async def test_cancellation_releases_unclaimed_retries(env, monkeypatch):
    manager = env.manager
    for name in ("Queued", "Next"):
        await manager.async_create(
            user_id="u1",
            title=name,
            due=START,
            escalation=EscalationPolicy(1, 5, 1),
            acknowledgement_policy=REQUIRED,
        )
    entered = asyncio.Event()

    async def block(_hass, _user, policy):
        entered.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as context:
        context.setattr(
            "custom_components.reminders.manager.async_filter_delivery_policy_permissions",
            block,
        )
        task = asyncio.create_task(env.tick(MIN))
        await asyncio.wait_for(entered.wait(), 2)
        assert manager.scheduled_for is None
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert manager.scheduled_for == START + MIN
    await env.tick(MIN)
    assert len(env.dispatcher.calls) == 4
    assert manager.scheduled_for is None


async def test_delete_while_historical_snooze_permissions_are_checked(env, monkeypatch):
    item = await env.manager.async_create_recurring(
        user_id="u1",
        title="Earlier",
        recurrence=daily(),
        acknowledgement_policy=REQUIRED,
    )
    await env.tick(MIN)
    await env.manager.async_snooze_occurrence(
        item.id, item.current_occurrence_id, duration=MIN
    )

    async def delete_before_claim(_hass, _user, policy):
        await env.manager.async_delete(item.id)
        return policy, ()

    monkeypatch.setattr(
        "custom_components.reminders.manager.async_filter_delivery_policy_permissions",
        delete_before_claim,
    )
    await env.tick(2 * MIN)
    assert len(env.dispatcher.calls) == 1
    assert env.manager.scheduled_for is None


@pytest.mark.parametrize("native", [False, True])
async def test_intentional_reschedule_discards_snooze_and_updates_anchor(env, native):
    manager = env.manager
    item = await manager.async_create(user_id="u1", title="Example", due=START + MIN)
    await manager.async_snooze(item.id, duration=5 * MIN)
    unchanged = await edit(manager, item.id, native, due=START + MIN, title="Renamed")
    assert unchanged.due == START + 5 * MIN
    assert unchanged.occurrence_history[0].snoozed
    changed = await edit(manager, item.id, native, due=START + DAY)
    assert changed.due == changed.scheduled_due == manager.scheduled_for == START + DAY
    row = changed.occurrence_history[0]
    assert not row.snoozed and row.snoozed_at is None
    assert changed.current_occurrence_id == row.id
    assert row.scheduled_due == row.due == changed.due
    await env.tick(5 * MIN)
    assert not env.dispatcher.calls


async def test_scheduler_diagnostics_detect_dropped_timer_and_retry(env, monkeypatch):
    manager = env.manager
    await manager.async_create(
        user_id="private-person", title="Do not disclose", due=START + MIN
    )
    manager._cancel_timer()
    env.clock.now += 2 * MIN
    health = manager.scheduler_health()
    assert health["overdue_work_count"] == 1
    assert health["scheduler_warnings"] == ["missing_timer"]

    async def fail(_data):
        raise OSError("Temporary failure")

    with monkeypatch.context() as context:
        context.setattr(manager._store, "async_save", fail)
        with pytest.raises(OSError):
            await env.tick(2 * MIN)
    health = manager.scheduler_health()
    assert health["scheduler_retry_pending"]
    assert health["scheduler_failures"] == 1
    assert health["scheduler_retry_in_seconds"] == 5
    assert health["scheduler_warnings"] == []
    await env.tick(2 * MIN + timedelta(seconds=5))
    health = manager.scheduler_health()
    assert health["overdue_work_count"] == health["scheduler_failures"] == 0
    assert not health["scheduler_retry_pending"]
    assert health["scheduler_retry_in_seconds"] is None
    assert health["scheduler_warnings"] == []


@pytest.mark.parametrize("repeat", [True, False])
async def test_diagnostics_measure_pending_claim_age_without_details(env, repeat):
    from custom_components.reminders.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    manager = env.manager
    item = await manager.async_create(
        user_id="secret-owner",
        title="Private reminder",
        due=START + MIN,
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(1, 5, 1),
    )
    if repeat:
        await env.tick(MIN)
    entered, release = asyncio.Event(), asyncio.Event()
    deliver = env.dispatcher.async_deliver

    async def blocked(reminder, policy):
        entered.set()
        await release.wait()
        return await deliver(reminder, policy)

    env.dispatcher.async_deliver = blocked
    task = asyncio.create_task(env.tick((2 if repeat else 1) * MIN))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        env.clock.now += timedelta(seconds=35)
        report = await async_get_config_entry_diagnostics(
            manager._hass, SimpleNamespace(runtime_data=manager)
        )
        assert report["outstanding_claim_count"] == 1
        assert report["oldest_claim_age_seconds"] == 35
        assert report["overdue_work_count"] == 0
        assert report["scheduler_warnings"] == []
        for private in (item.id, item.title, item.user_id):
            assert private not in str(report)
    finally:
        release.set()
        await task
    report = manager.scheduler_health()
    assert report["outstanding_claim_count"] == 0
    assert report["oldest_claim_age_seconds"] is None
    assert (
        "claimed_at"
        not in manager._store.data["reminders"][item.id]["occurrence_history"][0]
    )


async def test_diagnostics_count_missing_classic_named_and_native_roles(env):
    manager = env.manager
    for gate in (
        {"type": "state", "entity_id": "person.sam", "to": "home"},
        {"type": "named", "trigger_id": "ready"},
    ):
        await manager.async_create(
            user_id="u1", title="Waiting", due=START + MIN, deliver_when=gate
        )
    await env.tick(MIN)
    assert manager.trigger_listener_count == 1
    assert manager.scheduler_health()["scheduler_warnings"] == []
    await manager._trigger_registry.async_sync([])
    assert manager.scheduler_health()["missing_trigger_listener_count"] == 2
    assert manager.scheduler_health()["scheduler_warnings"] == [
        "missing_trigger_listener"
    ]
    await manager._trigger_registry.async_sync(manager._reminders.values())
    first = next(iter(manager._reminders.values()))
    manager._reminders[first.id] = first.updated(
        delivery_triggers=({"trigger": "event", "event_type": "private-event"},)
    )
    health = manager.scheduler_health()
    assert health["missing_trigger_listener_count"] == 1
    assert "private-event" not in str(health)


async def test_cancelled_callback_cannot_steal_replacement_timer(env, monkeypatch):
    scheduled = []

    def track(_hass, callback, when):
        scheduled.append((callback, when))
        return lambda: None

    monkeypatch.setattr(
        "custom_components.reminders.manager.async_track_point_in_utc_time", track
    )
    item = await env.manager.async_create(
        user_id="u1", title="Example", due=START + MIN
    )
    await env.manager.async_update(item.id, due=START + 3 * MIN)
    assert len(scheduled) == 2
    for _ in range(2):
        await scheduled[0][0](START + 3 * MIN)
        assert not env.dispatcher.calls
        assert env.manager.scheduled_for == START + 3 * MIN
        assert len(scheduled) == 2
    await scheduled[1][0](START + 3 * MIN)
    assert len(env.dispatcher.calls) == 1
    assert env.manager.scheduled_for is None


@pytest.mark.parametrize("snoozed", [True, False])
async def test_transfer_cannot_orphan_an_inflight_historical_claim(env, snoozed):
    manager = env.manager
    item = await manager.async_create_recurring(
        user_id="u1",
        title="Example",
        recurrence=daily(),
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(1, 5, 2),
    )
    await env.tick(MIN)
    if snoozed:
        await manager.async_snooze_occurrence(
            item.id, item.current_occurrence_id, duration=MIN
        )
    entered, release = asyncio.Event(), asyncio.Event()
    deliver = env.dispatcher.async_deliver

    async def blocked(reminder, policy):
        entered.set()
        await release.wait()
        return await deliver(reminder, policy)

    env.dispatcher.async_deliver = blocked
    task = asyncio.create_task(env.tick(2 * MIN))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(ReminderValidationError, match="recipient"):
            await manager.async_update(item.id, user_id="u2")
        env.clock.now += 10 * MIN
    finally:
        release.set()
        await task
    assert manager.scheduler_health()["outstanding_claim_count"] == 0
    assert manager.scheduled_for == env.clock.now + (1 if snoozed else 5) * MIN
    assert (await manager.async_update(item.id, user_id="u2")).user_id == "u2"


@pytest.mark.parametrize("after_provider", [False, True])
async def test_interrupted_historical_redelivery_recovers_exact_row(
    env, monkeypatch, after_provider
):
    manager = env.manager
    item = await manager.async_create_recurring(
        user_id="u1",
        title="Example",
        recurrence=daily(),
        acknowledgement_policy=REQUIRED,
    )
    await env.tick(MIN)
    await manager.async_snooze_occurrence(
        item.id, item.current_occurrence_id, duration=MIN
    )
    anchor = (await manager.async_get(item.id)).current_occurrence_id
    original = manager._store.async_save

    async def fail_at_result(data):
        if (
            data["reminders"][item.id]["occurrence_history"][0]["status"]
            == "awaiting_acknowledgement"
        ):
            raise OSError("Uncommitted provider result")
        await original(data)

    async def interrupt_before_provider(*_args):
        raise asyncio.CancelledError

    with monkeypatch.context() as context:
        if after_provider:
            context.setattr(manager._store, "async_save", fail_at_result)
        else:
            context.setattr(env.dispatcher, "async_deliver", interrupt_before_provider)
        with pytest.raises(OSError if after_provider else asyncio.CancelledError):
            await env.tick(2 * MIN)
    assert len(env.dispatcher.calls) == (2 if after_provider else 1)
    raw = manager._store.data["reminders"][item.id]
    assert raw["current_occurrence_id"] == anchor
    assert raw["occurrence_history"][0]["status"] == "delivering"
    assert raw["occurrence_history"][0]["claimed_at"]
    # A crash leaves the last durable snapshot. A graceful unload can now
    # successfully flush an outcome still known to the running manager.
    interrupted = FakeStore(manager._store.data)
    await manager.async_unload()
    provider = FakeDispatcher()
    recovered = InteropReminderManager(manager._hass, interrupted, provider)
    try:
        await recovered.async_load()
        current = await recovered.async_get(item.id)
        assert current.current_occurrence_id == anchor
        assert (
            current.occurrence_history[0].status
            is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
        )
        assert current.occurrence_history[0].claimed_at is None
        assert [r.current_occurrence_id for r, _ in provider.calls] == [
            item.current_occurrence_id
        ]
        assert recovered.scheduled_for == START + DAY + MIN
    finally:
        await recovered.async_unload()

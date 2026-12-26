"""Finite series, snoozes and repeat limits across lifecycle changes."""

import pytest

from custom_components.reminders.models import (
    EscalationPolicy,
    OccurrenceStatus,
    ReminderStatus,
)
from custom_components.reminders.storage import deserialize_storage
from tests.test_scheduler_reliability import DAY, MIN, REQUIRED, START, daily
from tests.test_scheduler_reliability import env as env


@pytest.mark.parametrize(
    ("kind", "snooze"),
    [
        ("timed", "reminder"),
        ("timed", "occurrence"),
        ("final", "reminder"),
        ("final", "occurrence"),
        ("earlier", "occurrence"),
        ("earlier", "change_policy"),
    ],
)
async def test_snooze_carries_used_attempts_through_storage(env, kind, snooze):
    manager = env.manager
    options = dict(
        user_id="u1",
        title="Parcel",
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(1, 5, 1),
    )
    if kind == "timed":
        task = await manager.async_create(due=START + MIN, **options)
    else:
        task = await manager.async_create_recurring(
            recurrence=daily(1 if kind == "final" else None), **options
        )
    await env.tick(MIN)
    await env.tick(2 * MIN)
    if snooze != "reminder":
        await manager.async_snooze_occurrence(
            task.id, task.current_occurrence_id, duration=MIN
        )
    else:
        await manager.async_snooze(task.id, duration=MIN)
    if snooze == "change_policy":
        await manager.async_update(task.id, escalation=EscalationPolicy(1, 5, 2))
    manager._reminders, manager._users = deserialize_storage(manager._store.data)
    await env.tick(3 * MIN)
    current = await manager.async_get(task.id)
    retry = next(
        item
        for item in current.occurrence_history
        if item.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
    )
    assert sum(len(row.escalation_history) for row in current.occurrence_history) == 1
    assert len(env.dispatcher.calls) == 3
    if snooze == "change_policy":
        assert retry.escalation_attempt_count == 0
        assert retry.next_escalation_at == START + 4 * MIN
        return
    assert retry.escalation_attempt_count == 1
    assert retry.next_escalation_at is None
    await env.tick(4 * MIN)
    assert len(env.dispatcher.calls) == 3
    assert manager.scheduled_for == (START + MIN + DAY if kind == "earlier" else None)


@pytest.mark.parametrize("skip", [False, True])
async def test_pause_resume_cannot_recreate_resolved_final_date(env, skip):
    manager = env.manager
    task = await manager.async_create_recurring(
        user_id="u1", title="Daily", recurrence=daily(1), allow_manual_completion=True
    )
    if skip:
        await manager.async_skip_next(task.id)
    else:
        await manager.async_complete(task.id)
    before = await manager.async_get(task.id)
    await manager.async_pause(task.id)
    resumed = await manager.async_resume(task.id)
    assert resumed.status is before.status
    assert resumed.due is resumed.current_occurrence_id is None
    assert resumed.occurrence_history == before.occurrence_history
    await env.tick(MIN)
    assert not env.dispatcher.calls


@pytest.mark.parametrize("resolve", ["ack", "done", "later"])
async def test_pause_resume_keeps_final_delivery_addressable(env, resolve):
    manager = env.manager
    task = await manager.async_create_recurring(
        user_id="u1",
        title="Daily",
        recurrence=daily(1),
        acknowledgement_policy=REQUIRED,
        allow_manual_completion=True,
    )
    await env.tick(MIN)
    await manager.async_pause(task.id)
    assert (
        await manager.async_snooze_occurrence(
            task.id, task.current_occurrence_id, duration=MIN
        )
        is None
    )
    if resolve == "ack":
        await manager.async_acknowledge(task.id)
    if resolve == "done":
        await manager.async_complete(task.id)
    assert (await manager.async_get(task.id)).status is ReminderStatus.PAUSED
    manager._reminders, manager._users = deserialize_storage(manager._store.data)
    resumed = await manager.async_resume(task.id)
    if resolve == "later":
        assert resumed.current_occurrence_id == task.current_occurrence_id
        await manager.async_acknowledge(task.id)
    current = await manager.async_get(task.id)
    expected = (
        ReminderStatus.COMPLETED if resolve == "done" else ReminderStatus.ACKNOWLEDGED
    )
    assert current.status is current.last_occurrence_status is expected
    assert current.due is manager.scheduled_for is None
    assert len(env.dispatcher.calls) == 1


async def test_snooze_of_older_delivery_does_not_cancel_new_date(env):
    manager = env.manager
    task = await manager.async_create(
        user_id="u1", title="Parcel", due=START, acknowledgement_policy=REQUIRED
    )
    newer = await manager.async_update(task.id, due=START + 10 * MIN)
    await manager.async_snooze_occurrence(
        task.id, task.current_occurrence_id, duration=MIN
    )
    await env.tick(MIN)
    current = await manager.async_get(task.id)
    assert current.current_occurrence_id == newer.current_occurrence_id
    assert current.due == START + 10 * MIN
    assert manager.scheduled_for == current.due
    await env.tick(10 * MIN)
    assert [r.current_occurrence_id for r, _ in env.dispatcher.calls] == [
        task.current_occurrence_id,
        task.current_occurrence_id,
        newer.current_occurrence_id,
    ]


async def test_automatic_completion_of_old_snooze_preserves_new_date(env):
    manager = env.manager
    task = await manager.async_create(
        user_id="u1",
        title="Parcel",
        due=START,
        acknowledgement_policy=REQUIRED,
        complete_when={"type": "named", "trigger_id": "collected"},
    )
    newer = await manager.async_update(task.id, due=START + 10 * MIN)
    await manager.async_snooze_occurrence(
        task.id, task.current_occurrence_id, duration=MIN
    )
    await manager.async_complete_automatically(task.id, cause="collected", context={})
    current = await manager.async_get(task.id)
    assert current.occurrence_history[0].status is OccurrenceStatus.COMPLETED
    assert current.status is ReminderStatus.PENDING
    assert current.current_occurrence_id == newer.current_occurrence_id
    assert manager.scheduled_for == newer.due
    await env.tick(10 * MIN)
    assert [r.current_occurrence_id for r, _ in env.dispatcher.calls] == [
        task.current_occurrence_id,
        newer.current_occurrence_id,
    ]


async def test_new_recurrence_while_paused_has_its_own_first_date(env):
    manager = env.manager
    task = await manager.async_create_recurring(
        user_id="u1", title="Daily", recurrence=daily(2)
    )
    await manager.async_skip_next(task.id)
    await manager.async_skip_next(task.id)
    await manager.async_pause(task.id)
    edited = await manager.async_update(task.id, recurrence=daily(3))
    assert edited.paused and edited.due is manager.scheduled_for is None
    assert edited.last_occurrence_due == START + MIN + DAY
    resumed = await manager.async_resume(task.id)
    assert resumed.due == START + MIN
    await env.tick(MIN)
    assert len(env.dispatcher.calls) == 1


@pytest.mark.parametrize("waiting", [False, True])
@pytest.mark.parametrize("count", [3, 10])
async def test_skipping_an_old_date_does_not_schedule_a_past_occurrence(
    env, waiting, count
):
    manager = env.manager
    task = await manager.async_create_recurring(
        user_id="u1",
        title="Daily",
        recurrence=daily(count),
        deliver_when={"type": "named", "trigger_id": "job"} if waiting else None,
    )
    if not waiting:
        await manager.async_snooze(task.id, duration=6 * DAY)
    await env.tick(4 * DAY + 2 * MIN)
    skipped = await manager.async_skip_next(task.id)
    assert skipped.last_occurrence_due == START + MIN
    assert skipped.occurrence_history[0].status is OccurrenceStatus.SKIPPED
    assert skipped.last_occurrence_status is ReminderStatus.SKIPPED
    if count == 3:
        assert skipped.status is ReminderStatus.SKIPPED
        assert skipped.due is manager.scheduled_for is None
        assert len(skipped.occurrence_history) == 1
    else:
        assert skipped.status is ReminderStatus.PENDING
        assert skipped.due == manager.scheduled_for == START + 5 * DAY + MIN
        assert skipped.current_occurrence_number == 6
    await env.tick(4 * DAY + 3 * MIN)
    assert not env.dispatcher.calls

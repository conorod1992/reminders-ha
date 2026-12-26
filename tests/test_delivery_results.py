"""Recovery of known provider outcomes when the result write fails."""

from datetime import timedelta

import pytest

from custom_components.reminders.manager import ReminderValidationError
from custom_components.reminders.models import (
    EscalationPolicy,
    OccurrenceStatus,
    ReminderStatus,
)
from tests.test_scheduler_reliability import DAY, MIN, REQUIRED, START, daily
from tests.test_scheduler_reliability import env as env

RETRY = timedelta(seconds=5)


def fail_results(monkeypatch, manager, reminder_id, failures=1):
    """Only fail store writes which would record a provider outcome."""
    save = manager._store.async_save

    async def unreliable(data):
        nonlocal failures
        reminder = data["reminders"].get(reminder_id)
        if failures and reminder and reminder["occurrence_history"]:
            row = reminder["occurrence_history"][0]
            if row["status"] in (
                "awaiting_acknowledgement",
                "delivered",
                "failed",
            ) and not any(
                attempt["in_flight"] for attempt in row["escalation_history"]
            ):
                failures -= 1
                raise OSError("Transient result write failure")
        await save(data)

    monkeypatch.setattr(manager._store, "async_save", unreliable)


@pytest.mark.parametrize(
    "kind", ["timed", "failed", "recurring", "historical", "repeat"]
)
async def test_live_retry_records_outcome_without_resending(env, monkeypatch, kind):
    manager = env.manager
    options = dict(
        user_id="u1",
        title="Parcel",
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(1, 5, 3),
    )
    if kind in ("recurring", "historical"):
        task = await manager.async_create_recurring(recurrence=daily(), **options)
    else:
        task = await manager.async_create(due=START + MIN, **options)
    when = MIN
    if kind in ("historical", "repeat"):
        await env.tick(MIN)
        when += MIN
    if kind == "historical":
        await manager.async_snooze_occurrence(
            task.id, task.current_occurrence_id, duration=MIN
        )
    env.dispatcher.succeeds = kind != "failed"
    fail_results(monkeypatch, manager, task.id, failures=2)
    with pytest.raises(OSError, match="Transient"):
        await env.tick(when)
    assert manager.scheduler_health()["outstanding_claim_count"] == 1
    assert manager.scheduled_for == START + when + RETRY
    with pytest.raises(OSError, match="Transient"):
        await env.tick(when + RETRY)
    assert manager.scheduled_for == START + when + 3 * RETRY
    other = await manager.async_create(user_id="u1", title="Other", due=START + 3 * DAY)
    await env.tick(when + 3 * RETRY)
    assert manager.scheduler_health()["outstanding_claim_count"] == 0
    assert manager.scheduler_health()["scheduler_failures"] == 0
    assert other.id in manager._store.data["reminders"]
    assert len(env.dispatcher.calls) == (2 if kind in ("historical", "repeat") else 1)
    current = await manager.async_get(task.id)
    row = current.occurrence_history[0]
    assert row.id == task.current_occurrence_id
    if kind == "failed":
        assert row.status is OccurrenceStatus.FAILED
        assert row.delivery_errors == ("test: RuntimeError",)
        assert manager.scheduled_for == other.due
        return
    assert row.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
    if kind in ("recurring", "historical"):
        assert current.due == START + MIN + DAY
        assert len(current.occurrence_history) == 2
    if kind == "repeat":
        assert row.escalation_attempt_count == 1
        assert row.escalation_history[0].succeeded_channels
        assert manager.scheduled_for == START + when + 5 * MIN
    else:
        assert row.delivered_at == START + when
        assert manager.scheduled_for == START + when + MIN


async def test_triggered_result_failure_arms_timer(env, monkeypatch):
    manager = env.manager
    task = await manager.async_create_triggered(
        user_id="u1",
        title="Printer",
        trigger={"type": "named", "trigger_id": "printer"},
    )
    fail_results(monkeypatch, manager, task.id)
    response = await manager.async_fire_named_trigger("printer", user_id="u1")
    assert response["failed"] == 1
    assert manager.scheduled_for == START + RETRY
    await env.tick(RETRY)
    assert manager.scheduled_for is None
    assert len(env.dispatcher.calls) == 1
    assert (await manager.async_get(task.id)).status is ReminderStatus.COMPLETED
    assert (await manager.async_fire_named_trigger("printer", user_id="u1"))[
        "matched"
    ] == 0


@pytest.mark.parametrize("delete", [False, True])
async def test_retrying_repeat_result_preserves_concurrent_changes(
    env, monkeypatch, delete
):
    manager = env.manager
    task = await manager.async_create(
        user_id="u1",
        title="Parcel",
        due=START,
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(1, 5, 3),
    )
    fail_results(monkeypatch, manager, task.id)
    with pytest.raises(OSError, match="Transient"):
        await env.tick(MIN)
    env.clock.now += timedelta(seconds=1)
    if delete:
        await manager.async_delete(task.id)
    else:
        await manager.async_acknowledge(task.id)
    await env.tick(MIN + RETRY)
    assert len(env.dispatcher.calls) == 2
    assert manager.scheduled_for is None
    if delete:
        assert task.id not in manager._store.data["reminders"]
        return
    current = await manager.async_get(task.id)
    row = current.occurrence_history[0]
    assert row.status is OccurrenceStatus.ACKNOWLEDGED
    assert current.updated_at >= row.acknowledged_at
    assert row.escalation_history[0].succeeded_channels
    assert not row.escalation_history[0].in_flight
    assert row.next_escalation_at is None


async def test_legacy_token_is_saved_in_the_initial_claim(env):
    manager = env.manager
    task = await manager.async_create(
        user_id="u1", title="Parcel", due=START + MIN, acknowledgement_policy=REQUIRED
    )
    row = task.occurrence_history[0].updated(notification_action_token=None)
    manager._reminders[task.id] = task.updated(occurrence_history=(row,))
    writes = len(manager._store.saved)
    await env.tick(MIN)
    claim, result = manager._store.saved[writes:]
    stored = claim["reminders"][task.id]["occurrence_history"][0]
    assert stored["status"] == "delivering"
    assert stored["notification_action_token"]
    assert (
        stored["notification_action_token"]
        == result["reminders"][task.id]["occurrence_history"][0][
            "notification_action_token"
        ]
    )
    assert len(env.dispatcher.calls) == 1


async def test_an_earlier_wakeup_does_not_consume_the_write_retry(env, monkeypatch):
    manager = env.manager
    task = await manager.async_create(user_id="u1", title="Parcel", due=START + MIN)
    sooner = await manager.async_create(
        user_id="u1", title="Other", due=START + MIN + timedelta(seconds=2)
    )
    fail_results(monkeypatch, manager, task.id)
    with pytest.raises(OSError, match="Transient"):
        await env.tick(MIN)
    assert manager.scheduled_for == sooner.due
    await env.tick(sooner.due - START)
    assert (await manager.async_get(sooner.id)).status is ReminderStatus.DELIVERED
    assert (await manager.async_get(task.id)).status is ReminderStatus.DELIVERING
    assert manager.scheduled_for == START + MIN + RETRY
    await env.tick(MIN + RETRY)
    assert (await manager.async_get(task.id)).status is ReminderStatus.DELIVERED
    assert manager.scheduled_for is None
    assert [r.id for r, _ in env.dispatcher.calls] == [task.id, sooner.id]


async def test_graceful_reload_saves_outstanding_results_before_teardown(
    env, monkeypatch
):
    manager = env.manager
    task = await manager.async_create(user_id="u1", title="Parcel", due=START + MIN)
    fail_results(monkeypatch, manager, task.id)
    with pytest.raises(OSError, match="Transient"):
        await env.tick(MIN)
    assert manager._store.data["reminders"][task.id]["status"] == "delivering"
    await manager.async_unload()
    assert manager._store.data["reminders"][task.id]["status"] == "delivered"
    assert manager.scheduled_for is None
    assert len(env.dispatcher.calls) == 1


async def test_unavailable_store_still_allows_unload_and_rejects_late_edits(
    env, monkeypatch
):
    manager = env.manager
    task = await manager.async_create(user_id="u1", title="Parcel", due=START + MIN)
    fail_results(monkeypatch, manager, task.id, failures=2)
    with pytest.raises(OSError, match="Transient"):
        await env.tick(MIN)
    await manager.async_unload()
    assert manager._store.data["reminders"][task.id]["status"] == "delivering"
    assert manager.scheduled_for is None
    with pytest.raises(ReminderValidationError, match="unloaded"):
        await manager.async_create(user_id="u1", title="Stale", due=START + DAY)
    assert list(manager._store.data["reminders"]) == [task.id]

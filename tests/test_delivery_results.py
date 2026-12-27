"""Recovery of known provider outcomes when the result write fails."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.reminders.interop_manager import InteropReminderManager
from custom_components.reminders.manager import ReminderValidationError
from custom_components.reminders.models import (
    DeliveryPolicy,
    EscalationPolicy,
    OccurrenceStatus,
    ReminderStatus,
    TriggerRepeatPolicy,
)
from tests.test_scheduler_reliability import DAY, MIN, REQUIRED, START, daily
from tests.test_scheduler_reliability import env as env
from tests.test_user_boundary_security import user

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


@pytest.mark.parametrize("kind", ["timed", "named", "gate"])
@pytest.mark.parametrize("recovery", ["allowed", "denied", "deleted"])
async def test_failed_access_check_retries_only_the_unsent_claim(env, kind, recovery):
    manager = env.manager
    named = {"type": "named", "trigger_id": "job"}
    options = dict(
        user_id="u1",
        title="Parcel",
        delivery_policy=DeliveryPolicy(("phone",), notify_targets=("notify.parcel",)),
    )
    if kind == "named":
        task = await manager.async_create_triggered(**options, trigger=named)
    else:
        task = await manager.async_create(
            **options,
            due=START + MIN,
            deliver_when=named if kind == "gate" else None,
        )
    owner = user("u1", control={"notify.parcel"})
    calls = 0

    async def lookup(user_id):
        nonlocal calls
        if manager._reminders[task.id].status is ReminderStatus.DELIVERING:
            calls += 1
            if calls <= 2:
                raise RuntimeError("Lookup unavailable")
        return owner

    manager._hass.auth = SimpleNamespace(async_get_user=lookup)
    if kind == "timed":
        with pytest.raises(RuntimeError, match="Lookup unavailable"):
            await env.tick(MIN)
    else:
        if kind == "gate":
            await env.tick(MIN)
        result = await manager.async_fire_named_trigger("job", user_id="u1")
        assert result["failed"] == 1
    assert not env.dispatcher.calls
    claim = await manager.async_get(task.id)
    assert claim.status is ReminderStatus.DELIVERING
    assert manager.scheduled_for == env.clock.now + RETRY
    other = await manager.async_create(
        user_id="u1", title="Other", due=env.clock.now + timedelta(seconds=2)
    )
    await env.tick(other.due - START)
    assert calls == 1
    assert [r.id for r, _ in env.dispatcher.calls] == [other.id]
    with pytest.raises(RuntimeError, match="Lookup unavailable"):
        await env.tick(manager.scheduled_for - START)
    assert manager.scheduled_for > env.clock.now
    if recovery == "denied":
        owner.permissions.control.clear()
    elif recovery == "deleted":
        await manager.async_delete(task.id)
    await env.tick(manager.scheduled_for - START)
    assert manager.scheduled_for is None
    assert manager.scheduler_health()["outstanding_claim_count"] == 0
    assert [r.id for r, _ in env.dispatcher.calls[1:]] == (
        [task.id] if recovery == "allowed" else []
    )
    if recovery != "deleted":
        current = await manager.async_get(task.id)
        assert current.current_occurrence_id == claim.current_occurrence_id
        assert current.occurrence_history[0].status is (
            OccurrenceStatus.FAILED
            if recovery == "denied"
            else OccurrenceStatus.DELIVERED
        )


async def test_active_provider_send_still_blocks_deletion(env):
    manager = env.manager
    task = await manager.async_create(user_id="u1", title="Parcel", due=START + MIN)
    send = env.dispatcher.async_deliver

    async def sending(*args):
        with pytest.raises(ReminderValidationError, match="being delivered"):
            await manager.async_delete(task.id)
        return await send(*args)

    env.dispatcher.async_deliver = sending
    await env.tick(MIN)
    assert (await manager.async_get(task.id)).status is ReminderStatus.DELIVERED


async def test_old_access_retry_cannot_send_a_new_activation_twice(env, monkeypatch):
    manager = env.manager
    task = await manager.async_create_triggered(
        user_id="u1",
        title="Parcel",
        trigger={"type": "named", "trigger_id": "job"},
        complete_when={"type": "named", "trigger_id": "done"},
        repeat_policy=TriggerRepeatPolicy.EVERY_TRIGGER,
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            "custom_components.reminders.manager.async_filter_delivery_policy_permissions",
            AsyncMock(side_effect=RuntimeError("Lookup failed")),
        )
        result = await manager.async_fire_named_trigger("job", user_id="u1")
        assert result["failed"] == 1
    await manager.async_fire_named_trigger("done", user_id="u1")
    send = env.dispatcher.async_deliver

    async def send_during_old_retry(*args):
        env.dispatcher.async_deliver = send
        await env.tick(RETRY)
        return await send(*args)

    env.dispatcher.async_deliver = send_during_old_retry
    result = await manager.async_fire_named_trigger("job", user_id="u1")
    assert result["activated"] == 1
    current = await manager.async_get(task.id)
    assert [row.status for row in current.occurrence_history] == [
        OccurrenceStatus.COMPLETED,
        OccurrenceStatus.DELIVERED,
    ]
    assert [r.current_occurrence_id for r, _ in env.dispatcher.calls] == [
        current.current_occurrence_id
    ]


@pytest.mark.parametrize("stage", ["permissions", "provider", "result"])
async def test_cancelled_batch_retries_only_safe_work(env, monkeypatch, stage):
    """Distinguish queued, in-flight and completed sends within the same batch."""
    manager = env.manager
    reminders = [
        await manager.async_create(user_id="u1", title=f"Job {n}", due=START + MIN)
        for n in range(7)
    ]
    entered, writing = asyncio.Event(), asyncio.Event()
    waiting = 0

    async def hold(*args):
        nonlocal waiting
        waiting += 1
        if waiting == 4:
            entered.set()
        if stage == "result":
            await entered.wait()
        else:
            await asyncio.Event().wait()

    send = env.dispatcher.async_deliver
    save = manager._store.async_save

    async def block_delivery(*args):
        result = await send(*args)
        await hold()
        return result

    async def hold_result(data):
        # One write holds the lock. The three other completed providers
        # are cancelled while waiting to acquire it.
        if entered.is_set():
            writing.set()
            await asyncio.Event().wait()
        await save(data)

    with monkeypatch.context() as patch:
        if stage == "permissions":
            patch.setattr(
                "custom_components.reminders.manager.async_filter_delivery_policy_permissions",
                hold,
            )
        else:
            patch.setattr(env.dispatcher, "async_deliver", block_delivery)
        if stage == "result":
            patch.setattr(manager._store, "async_save", hold_result)
        task = asyncio.create_task(env.tick(MIN))
        try:
            signal = writing if stage == "result" else entered
            await asyncio.wait_for(signal.wait(), 2)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    started = {r.id for r, _ in env.dispatcher.calls}
    assert len(started) == (0 if stage == "permissions" else 4)
    assert manager.scheduled_for == START + MIN + RETRY
    if started:
        with pytest.raises(ReminderValidationError, match="being delivered"):
            await manager.async_delete(next(iter(started)))
    await manager.async_delete(reminders[-1].id)
    await env.tick(MIN + RETRY)
    calls = [r.id for r, _ in env.dispatcher.calls]
    assert sorted(calls) == sorted(r.id for r in reminders[:-1])
    assert manager.scheduled_for is None
    for r in reminders[:-1]:
        current = await manager.async_get(r.id)
        assert current.current_occurrence_id == r.current_occurrence_id
        if r.id in started and stage == "provider":
            # Only a restart can resolve a provider with an unknown outcome.
            assert current.status is ReminderStatus.DELIVERING
        else:
            assert current.status is ReminderStatus.DELIVERED
            assert current.delivered_at == START + MIN + (
                RETRY if r.id not in started else timedelta()
            )


async def test_cancelled_batch_waiting_for_other_providers_rearms(env, monkeypatch):
    """A worker waiting for a shared slot hasn't started the provider yet."""
    manager = env.manager
    for n in range(5):
        await manager.async_create(
            user_id="u1", title=f"Job {n}", due=START + (1 if n < 4 else 2) * MIN
        )
    release, full, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    send = env.dispatcher.async_deliver
    run_workers = manager._async_run_due_workers

    async def block(*args):
        result = await send(*args)
        if len(env.dispatcher.calls) == 4:
            full.set()
        await release.wait()
        return result

    async def observe(now, *args):
        if now == START + 2 * MIN:
            queued.set()
        await run_workers(now, *args)

    monkeypatch.setattr(env.dispatcher, "async_deliver", block)
    monkeypatch.setattr(manager, "_async_run_due_workers", observe)
    first = asyncio.create_task(env.tick(MIN))
    try:
        await asyncio.wait_for(full.wait(), 2)
        second = asyncio.create_task(env.tick(2 * MIN))
        await asyncio.wait_for(queued.wait(), 2)
        await asyncio.sleep(0)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
    finally:
        release.set()
        await first
    assert manager.scheduled_for == START + 2 * MIN + RETRY
    await env.tick(2 * MIN + RETRY)
    assert (
        len({r.id for r, _ in env.dispatcher.calls}) == len(env.dispatcher.calls) == 5
    )
    assert manager.scheduler_health()["outstanding_claim_count"] == 0


async def test_cancellation_before_first_claim_keeps_deadline(env, monkeypatch):
    manager = env.manager
    task = await manager.async_create(
        user_id="u1",
        title="Parcel",
        due=START + MIN,
        deliver_when={"type": "state", "entity_id": "person.sam", "to": "not_home"},
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            "custom_components.reminders.manager.async_trigger_permitted",
            AsyncMock(side_effect=asyncio.CancelledError),
        )
        with pytest.raises(asyncio.CancelledError):
            await env.tick(MIN)
    assert (await manager.async_get(task.id)).status is ReminderStatus.PENDING
    assert manager.scheduled_for == START + MIN + RETRY
    await env.tick(MIN + RETRY)
    assert [r.id for r, _ in env.dispatcher.calls] == [task.id]


async def test_cancelled_provider_does_not_release_sibling_workers(env, monkeypatch):
    manager = env.manager
    for n in range(6):
        await manager.async_create(user_id="u1", title=f"Job {n}", due=START + MIN)
    release, full = asyncio.Event(), asyncio.Event()
    send = env.dispatcher.async_deliver

    async def block(*args):
        result = await send(*args)
        if len(env.dispatcher.calls) == 1:
            raise asyncio.CancelledError
        if len(env.dispatcher.calls) == 4:
            full.set()
        await release.wait()
        return result

    monkeypatch.setattr(env.dispatcher, "async_deliver", block)
    task = asyncio.create_task(env.tick(MIN))
    try:
        await asyncio.wait_for(full.wait(), 2)
        await asyncio.sleep(0)
        assert not task.done()
        assert manager.scheduled_for is None
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert (
        len({r.id for r, _ in env.dispatcher.calls}) == len(env.dispatcher.calls) == 6
    )
    assert manager.scheduler_health()["outstanding_claim_count"] == 1
    assert manager.scheduled_for is None


@pytest.mark.parametrize("stage", ["lock", "permissions"])
async def test_interrupted_named_claim_rechecks_without_another_event(
    env, monkeypatch, stage
):
    manager = env.manager
    task = await manager.async_create_triggered(
        user_id="u1", title="Parcel", trigger={"type": "named", "trigger_id": "job"}
    )
    with monkeypatch.context() as patch:
        if stage == "lock":
            deliver = manager._async_deliver_claimed

            async def block(*args):
                async with manager._lock:
                    worker = asyncio.create_task(deliver(*args))
                    await asyncio.sleep(0)
                    assert not worker.done()
                    worker.cancel()
                    await worker

            patch.setattr(manager, "_async_deliver_claimed", block)
        else:
            patch.setattr(
                "custom_components.reminders.manager.async_filter_delivery_policy_permissions",
                AsyncMock(side_effect=asyncio.CancelledError),
            )
        with pytest.raises(asyncio.CancelledError):
            await manager.async_fire_named_trigger("job", user_id="u1")
    assert not env.dispatcher.calls
    claim = await manager.async_get(task.id)
    assert claim.status is ReminderStatus.DELIVERING
    assert manager.scheduled_for == START + RETRY
    await env.tick(RETRY)
    assert [r.current_occurrence_id for r, _ in env.dispatcher.calls] == [
        claim.current_occurrence_id
    ]
    current = await manager.async_get(task.id)
    assert current.status is ReminderStatus.COMPLETED
    assert current.occurrence_history[0].status is OccurrenceStatus.DELIVERED
    assert manager.scheduled_for is None


@pytest.mark.parametrize("kind", ["timed", "named", "repeat", "historical"])
async def test_reload_during_provider_call_does_not_repeat_send(env, monkeypatch, kind):
    """A graceful reload must not recover a claim already accepted by a provider."""
    manager = env.manager
    options = dict(
        user_id="u1",
        title="Parcel",
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(1, 5, 3),
    )
    if kind == "named":
        task = await manager.async_create_triggered(
            **options, trigger={"type": "named", "trigger_id": "job"}
        )
    elif kind == "historical":
        task = await manager.async_create_recurring(**options, recurrence=daily())
    else:
        task = await manager.async_create(**options, due=START + MIN)
    if kind in {"repeat", "historical"}:
        await env.tick(MIN)
        if kind == "historical":
            await manager.async_snooze_occurrence(
                task.id, task.current_occurrence_id, duration=MIN
            )
    prior = len(env.dispatcher.calls)
    accepted, release = asyncio.Event(), asyncio.Event()
    real_send = env.dispatcher.async_deliver

    async def slow_send(*args):
        result = await real_send(*args)
        accepted.set()
        await release.wait()
        return result

    monkeypatch.setattr(env.dispatcher, "async_deliver", slow_send)
    restored = InteropReminderManager(manager._hass, manager._store, env.dispatcher)

    async def reload_entry():
        await manager.async_unload()
        await restored.async_load()

    async with asyncio.timeout(5):
        original = asyncio.create_task(
            manager.async_fire_named_trigger("job", user_id="u1")
            if kind == "named"
            else env.tick((prior + 1) * MIN)
        )
        await accepted.wait()
        reload = asyncio.create_task(reload_entry())
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(original, reload)
    try:
        assert len(env.dispatcher.calls) == prior + 1
        row = (await restored.async_get(task.id)).occurrence_history[0]
        assert row.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
        assert row.escalation_attempt_count == int(kind == "repeat")
        assert restored.scheduled_for is not None
        assert manager.scheduled_for is None
    finally:
        await restored.async_unload()


async def test_reload_drains_only_active_calls_and_recovers_queued_claims(
    env, monkeypatch
):
    """Four active sends finish and the next manager owns the unsent claims."""
    manager = env.manager
    tasks = [
        await manager.async_create(user_id="u1", title=str(i), due=START + MIN)
        for i in range(6)
    ]
    full, release = asyncio.Event(), asyncio.Event()
    real_send = env.dispatcher.async_deliver

    async def slow_send(*args):
        result = await real_send(*args)
        if len(env.dispatcher.calls) == 4:
            full.set()
        await release.wait()
        return result

    monkeypatch.setattr(env.dispatcher, "async_deliver", slow_send)
    async with asyncio.timeout(5):
        original = asyncio.create_task(env.tick(MIN))
        await full.wait()
        unload = asyncio.create_task(manager.async_unload())
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(original, unload)

    assert len(env.dispatcher.calls) == 4
    restored = InteropReminderManager(manager._hass, manager._store, env.dispatcher)
    await restored.async_load()
    try:
        assert sorted(r.id for r, _ in env.dispatcher.calls) == sorted(
            t.id for t in tasks
        )
        assert restored.scheduled_for is None
        assert manager.scheduled_for is None
    finally:
        await restored.async_unload()

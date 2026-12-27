"""Occurrence choices on shared service, voice and panel paths."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import Event, State

from custom_components.reminders import conversation, native_automation, services
from custom_components.reminders.interop_manager import InteropReminderManager
from custom_components.reminders.manager import ReminderValidationError
from custom_components.reminders.models import (
    OccurrenceStatus,
    ReminderStatus,
    TriggerRepeatPolicy,
    WhileAwaitingAcknowledgement,
)
from tests.test_context_deadlines import HOME
from tests.test_conversation_tools import Auth, context
from tests.test_review_upsert_contract import Services
from tests.test_scheduler_reliability import DAY, MIN, REQUIRED, START, daily, edit
from tests.test_scheduler_reliability import env as env
from tests.test_trigger_boundaries import EVERY, NAMED


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize("relative", [True, False])
async def test_series_snooze_after_delivery_never_reschedules_tomorrow(
    env, required, relative
):
    m = env.manager
    t = await m.async_create_recurring(
        user_id="u1",
        title="Pills",
        recurrence=daily(),
        **({"acknowledgement_policy": REQUIRED} if required else {}),
    )
    await env.tick(MIN)
    tomorrow = (await m.async_get(t.id)).current_occurrence_id
    await m.async_snooze(
        t.id, **({"duration": 10 * MIN} if relative else {"due": START + 11 * MIN})
    )
    await env.tick(11 * MIN)
    assert (await m.async_get(t.id)).current_occurrence_id == tomorrow
    await env.tick(DAY + MIN)
    assert len(env.dispatcher.calls) == 3
    assert env.dispatcher.calls[-1][0].current_occurrence_id == tomorrow


@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("native", [False, True])
async def test_two_completion_hits_never_complete_tomorrow(
    env, required, native, monkeypatch
):
    m = env.manager
    t = await m.async_create_recurring(
        user_id="u1",
        title="Pills",
        recurrence=daily(),
        complete_when=None if native else NAMED,
        **({"acknowledgement_policy": REQUIRED} if required else {}),
    )
    if native:
        monkeypatch.setattr(m._native_runtime, "async_sync", AsyncMock())
        monkeypatch.setattr(
            "custom_components.reminders.native_automation.async_validate_native_triggers",
            AsyncMock(),
        )
        await m.async_set_native_rules(
            t.id,
            completion_triggers=[{"trigger": "event", "event_type": "taken"}],
        )
    complete = m.async_complete_native if native else m.async_complete_automatically
    await env.tick(MIN)
    assert await complete(t.id, cause="taken", context={}) == "completed"
    assert await complete(t.id, cause="taken", context={}) == "inactive"
    updated = await m.async_get(t.id)
    assert updated.occurrence_history[0].status == OccurrenceStatus.COMPLETED
    assert updated.due == START + DAY + MIN


async def test_automatic_window_and_explicit_early_completion(env):
    m = env.manager
    t = await m.async_create_recurring(
        user_id="u1",
        title="Pills",
        recurrence=daily(),
        complete_when=NAMED,
        allow_manual_completion=True,
    )
    env.clock.now = START - 60 * MIN
    assert (
        await m.async_complete_automatically(t.id, cause="early", context={})
        == "inactive"
    )
    env.clock.now += MIN
    assert (
        await m.async_complete_automatically(t.id, cause="early", context={})
        == "completed"
    )
    updated = await m.async_get(t.id)
    result = await m.async_complete(t.id, occurrence_id=updated.current_occurrence_id)
    assert result.scheduled_due == START + DAY + MIN


async def test_manual_done_prefers_only_delivered_task(env):
    m = env.manager
    t = await m.async_create_recurring(
        user_id="u1", title="Pills", recurrence=daily(), allow_manual_completion=True
    )
    await env.tick(MIN)
    assert (await m.async_complete(t.id)).id == t.current_occurrence_id
    with pytest.raises(ReminderValidationError, match="occurrence_id"):
        await m.async_complete(t.id)
    assert (await m.async_get(t.id)).due == START + DAY + MIN


async def test_generic_snooze_requires_target_if_multiple_acknowledgements(env):
    m = env.manager
    t = await m.async_create_recurring(
        user_id="u1", title="Pills", recurrence=daily(), acknowledgement_policy=REQUIRED
    )
    await env.tick(MIN)
    await env.tick(DAY + MIN)
    with pytest.raises(ReminderValidationError, match="occurrence_id"):
        await m.async_snooze(t.id, duration=MIN)
    assert (await m.async_get(t.id)).due == START + 2 * DAY + MIN


@pytest.mark.parametrize("repeat", [TriggerRepeatPolicy.ONCE, EVERY])
async def test_timed_trigger_snooze_redelivers_without_another_event(env, repeat):
    m = env.manager
    t = await m.async_create_triggered(
        user_id="u1", title="Pills", trigger=NAMED, repeat_policy=repeat
    )
    await m.async_fire_named_trigger("job", user_id="u1")
    await m.async_snooze(t.id, duration=MIN)
    await env.tick(MIN)
    assert len(env.dispatcher.calls) == 2


async def test_trigger_expiry_preserves_outstanding_attention(env):
    m = env.manager
    t = await m.async_create_triggered(
        user_id="u1",
        title="Pills",
        trigger=NAMED,
        acknowledgement_policy=REQUIRED,
        expires_at=START + MIN,
        repeat_policy=EVERY,
    )
    await m.async_fire_named_trigger("job", user_id="u1")
    await env.tick(MIN)
    assert (await m.async_get(t.id)).status == ReminderStatus.AWAITING_ACKNOWLEDGEMENT
    assert m.scheduled_for is None
    await m.async_acknowledge(t.id)
    await m.async_fire_named_trigger("job", user_id="u1")
    assert len(env.dispatcher.calls) == 1
    assert not (await m.async_get(t.id)).activation_armed


@pytest.mark.parametrize("native", [False, True])
async def test_convert_and_restore_schedule_keeps_history(env, native):
    m = env.manager
    t = await m.async_create(user_id="u1", title="Pills", due=START + MIN)
    await m.async_snooze(t.id, duration=10 * MIN)
    restored = await edit(m, t.id, native, restore_schedule=True)
    assert restored.due == START + MIN and not restored.occurrence_history[0].snoozed
    await edit(m, t.id, native, recurrence=daily())
    await env.tick(MIN)
    new = await edit(m, t.id, native, recurrence=None, due=START + 2 * DAY)
    assert new.recurrence is None and new.current_occurrence_number == 1
    assert new.due == START + 2 * DAY
    assert any(o.status == OccurrenceStatus.DELIVERED for o in new.occurrence_history)
    await env.tick(DAY + MIN)
    assert len(env.dispatcher.calls) == 1


@pytest.mark.parametrize("fail", [False, True])
async def test_already_true_minimum_duration_begins_at_due(env, monkeypatch, fail):
    timers = []
    monkeypatch.setattr(
        "custom_components.reminders.manager.async_call_later",
        lambda hass, delay, cb: timers.append((delay, cb)) or (lambda: None),
    )
    m = env.manager
    t = await m.async_create(
        user_id="u1",
        title="Pills",
        due=START + MIN,
        deliver_when={**HOME, "for_seconds": 30},
    )
    m._hass.states["person.sam"] = State("person.sam", "home")
    await env.tick(MIN)
    cur = await m.async_get(t.id)
    assert cur.trigger_duration_waits[0].started_at == START + MIN
    assert timers[0][0] == 30 and not env.dispatcher.calls
    env.clock.now += timedelta(seconds=30)
    if fail:
        with monkeypatch.context() as transient:
            transient.setattr(m._store, "async_save", AsyncMock(side_effect=OSError))
            for backoff in (5, 10):
                elapsed = timers[-1][1]
                with pytest.raises(OSError):
                    await elapsed(env.clock.now)
                assert timers[-1][0] == backoff
                env.clock.now += timedelta(seconds=backoff)
        assert not env.dispatcher.calls
    await timers[-1][1](env.clock.now)
    assert len(env.dispatcher.calls) == 1


@pytest.mark.parametrize("bad", ["unknown", "unavailable"])
async def test_reconnection_is_not_a_state_transition(env, bad):
    m = env.manager
    await m.async_create_triggered(user_id="u1", title="Pills", trigger=HOME)
    reg = m._trigger_registry
    key = next(iter(reg._entries))
    for before in [bad, "not_home"]:
        await reg._async_state_changed(
            key,
            Event(
                "state_changed",
                {
                    "old_state": State("person.sam", before),
                    "new_state": State("person.sam", "home"),
                },
            ),
        )
        assert len(env.dispatcher.calls) == int(
            before != "unknown" and before != "unavailable"
        )


@pytest.mark.parametrize("action", ["complete", "ack", "automatic"])
async def test_multiple_outstanding_triggers_at_expiry(env, action):
    m = env.manager
    t = await m.async_create_triggered(
        user_id="u1",
        title="Pills",
        trigger=NAMED,
        acknowledgement_policy=REQUIRED,
        expires_at=START + MIN,
        repeat_policy=EVERY,
        allow_manual_completion=True,
        complete_when={"type": "named", "trigger_id": "finish"},
        while_awaiting_acknowledgement=WhileAwaitingAcknowledgement.DELIVER_NEW_OCCURRENCE,
    )
    for _ in range(2):
        await m.async_fire_named_trigger("job", user_id="u1")
    await env.tick(MIN)
    expired = await m.async_get(t.id)
    assert len(expired.occurrence_history) == 2
    assert not expired.activation_armed
    if action == "complete":
        await m.async_complete(t.id, occurrence_id=expired.current_occurrence_id)
    elif action == "ack":
        await m.async_acknowledge(t.id, occurrence_id=expired.current_occurrence_id)
    else:
        await m.async_complete_automatically(t.id, cause="done", context={})
    assert (await m.async_get(t.id)).status == ReminderStatus.AWAITING_ACKNOWLEDGEMENT
    await m.async_acknowledge(t.id)
    assert (await m.async_get(t.id)).status == ReminderStatus.ACKNOWLEDGED
    assert m.scheduled_for is None


@pytest.mark.parametrize("voice", [False, True])
async def test_public_actions_use_the_same_schedule_and_occurrence(env, voice):
    m = env.manager
    hass = m._hass
    hass.auth = Auth()
    hass.config = SimpleNamespace(time_zone="UTC")
    hass.data = {"reminders": m}
    hass.services = Services()
    services.async_register_services(hass)
    t = await m.async_create(user_id="u1", title="Meeting", due=START + DAY)

    async def call(name, **args):
        data = {"reminder_id": t.id, **args}
        if voice:
            await getattr(conversation, "_" + name)(hass, data, context("u1"))
        else:
            await hass.services.async_call("reminders", name, data)
        return await m.async_get(t.id)

    minutes = {"minutes": 5} if voice else {"duration": 300}
    await call("snooze", **minutes)
    assert (await call("update", restore_schedule=True)).due == START + DAY
    series = await call(
        "update",
        repeat_schedule=True,
        frequency="daily",
        first_reminder=(START + MIN).isoformat(),
    )
    assert series.due == START + MIN
    await env.tick(MIN)
    after = await call("snooze", **minutes)
    assert after.due == START + DAY + MIN
    await env.tick(6 * MIN)
    assert len(env.dispatcher.calls) == 2
    await call(
        "snooze",
        occurrence_id=series.current_occurrence_id,
        due=(START + 10 * MIN).isoformat(),
    )
    await env.tick(10 * MIN)
    assert len(env.dispatcher.calls) == 3
    single = await call(
        "update", repeat_schedule=False, due=(START + 2 * DAY).isoformat()
    )
    assert single.due == START + 2 * DAY and single.recurrence is None


@pytest.mark.parametrize("late", [False, True])
async def test_last_passive_series_delivery_keeps_only_its_completion_window(env, late):
    """The last date has no future placeholder to keep its listener active."""
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1", title="Last dose", recurrence=daily(2), complete_when=NAMED
    )
    await env.tick(MIN)
    await env.tick(DAY + MIN)
    last = await m.async_get(task.id)
    assert last.status is ReminderStatus.DELIVERED
    assert m.summary() == (None, 0)
    if late:
        assert m.scheduled_for is not None
        await env.tick(m.scheduled_for - START)
        assert not m._trigger_registry.named_references("job")
        assert m.scheduled_for is None
        assert (await m.async_fire_named_trigger("job", user_id="u1"))["matched"] == 0
        assert await m.async_get(task.id) == last
        return
    env.clock.now += 30 * MIN
    await m.async_fire_named_trigger("job", user_id="u1")
    resolved = await m.async_get(task.id)
    assert resolved.status is ReminderStatus.COMPLETED
    assert resolved.occurrence_history[-1].status is OccurrenceStatus.COMPLETED
    assert resolved.occurrence_history[0].status is OccurrenceStatus.DELIVERED
    assert not m._trigger_registry.named_references("job")
    assert m.scheduled_for is None


@pytest.mark.parametrize("count", [None, 2])
async def test_snooze_follows_actual_delivery_across_series_dates(env, count):
    """Retry the alert just heard, even when it belongs to an earlier date."""
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1", title="Dose", recurrence=daily(count)
    )
    await env.tick(MIN)
    await m.async_snooze(task.id, duration=DAY + 10 * MIN)
    await env.tick(DAY + MIN)
    await env.tick(DAY + 11 * MIN)
    before = await m.async_get(task.id)
    updated = await m.async_snooze(task.id, duration=5 * MIN)
    first, second = updated.occurrence_history[:2]
    assert first.snoozed and first.status is OccurrenceStatus.SCHEDULED
    assert first.due == START + DAY + 16 * MIN
    assert second == before.occurrence_history[1]
    assert updated.current_occurrence_id == before.current_occurrence_id
    with pytest.raises(ReminderValidationError, match="already snoozed"):
        await m.async_snooze(task.id, duration=10 * MIN)
    assert await m.async_get(task.id) == updated
    await env.tick(DAY + 16 * MIN)
    again = await m.async_get(task.id)
    assert again.occurrence_history[0].status is OccurrenceStatus.DELIVERED
    assert again.occurrence_history[1] == second


async def test_late_retry_can_be_snoozed_while_newer_date_is_sleeping(env):
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1", title="Dose", recurrence=daily()
    )
    await env.tick(MIN)
    await m.async_snooze(task.id, duration=DAY + 10 * MIN)
    await env.tick(DAY + MIN)
    before = await m.async_snooze(task.id, duration=30 * MIN)
    await env.tick(DAY + 11 * MIN)
    after = await m.async_snooze(task.id, duration=5 * MIN)
    assert after.occurrence_history[0].due == START + DAY + 16 * MIN
    assert after.occurrence_history[1] == before.occurrence_history[1]


async def test_completion_tracks_actual_snooze_delivery_after_another_date(env):
    """A late retry can be the most recent send even after a newer scheduled date."""
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1", title="Dose", recurrence=daily(), complete_when=NAMED
    )
    await env.tick(MIN)
    await m.async_snooze(task.id, duration=DAY + 10 * MIN)
    await env.tick(DAY + MIN)
    await env.tick(DAY + 11 * MIN)
    await m.async_fire_named_trigger("job", user_id="u1")
    resolved = await m.async_get(task.id)
    assert resolved.occurrence_history[0].status is OccurrenceStatus.COMPLETED
    assert resolved.occurrence_history[1].status is OccurrenceStatus.DELIVERED
    assert resolved.due == START + 2 * DAY + MIN
    await m.async_fire_named_trigger("job", user_id="u1")
    assert await m.async_get(task.id) == resolved


@pytest.mark.parametrize("late", [True, False])
async def test_native_final_listener_survives_reload_then_detaches(
    env, monkeypatch, late
):
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1", title="Last dose", recurrence=daily(2)
    )
    unsubscribe = Mock()
    initialise = AsyncMock(return_value=unsubscribe)
    monkeypatch.setattr(
        native_automation, "async_validate_native_triggers", AsyncMock()
    )
    monkeypatch.setattr(
        native_automation.trigger_helper, "async_initialize_triggers", initialise
    )
    await m.async_set_native_rules(
        task.id, completion_triggers=[{"trigger": "event", "event_type": "taken"}]
    )
    await env.tick(MIN)
    await env.tick(DAY + MIN)
    await m.async_unload()
    env.clock.now += 30 * MIN
    restored = InteropReminderManager(m._hass, m._store, env.dispatcher)
    await restored.async_load()
    try:
        assert restored.native_trigger_listener_count == 1
        assert restored.scheduled_for == START + DAY + 61 * MIN
        assert restored.summary() == (None, 0)
        callback = initialise.await_args.args[2]
        if late:
            env.clock.now += 30 * MIN
            await restored._async_timer_fired(env.clock.now)
        await callback({})
        status = (await restored.async_get(task.id)).status
        assert status is (
            ReminderStatus.DELIVERED if late else ReminderStatus.COMPLETED
        )
        assert not restored.native_trigger_listener_count
        assert restored.scheduled_for is None
        assert len(env.dispatcher.calls) == 2
    finally:
        await restored.async_unload()


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("offset", [0, 1])
async def test_unreachable_trigger_snooze_preserves_the_delivered_alert(
    env, explicit, offset
):
    """The expiry boundary is exclusive. Never confirm a retry that cannot run."""
    m = env.manager
    task = await m.async_create_triggered(
        user_id="u1",
        title="Parcel",
        trigger=NAMED,
        repeat_policy=EVERY,
        expires_at=START + 10 * MIN,
        acknowledgement_policy=REQUIRED,
    )
    await m.async_fire_named_trigger("job", user_id="u1")
    original = await m.async_get(task.id)
    with pytest.raises(ReminderValidationError, match="expir"):
        await m.async_snooze(
            task.id,
            occurrence_id=original.current_occurrence_id if explicit else None,
            **(
                {"due": START + (10 + offset) * MIN}
                if explicit
                else {"duration": (10 + offset) * MIN}
            ),
        )
    assert (await m.async_get(task.id)) == original
    await env.tick(10 * MIN)
    await m.async_acknowledge(task.id, occurrence_id=original.current_occurrence_id)
    assert len(env.dispatcher.calls) == 1

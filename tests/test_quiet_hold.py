"""A hold defers the first send and follow-ups, keeping context and series phase."""

from datetime import datetime, time
from types import SimpleNamespace

import pytest

from custom_components.reminders.manager import (
    ReminderValidationError,
    _quiet_hold_until,
)
from custom_components.reminders.models import (
    DeliveryPolicy,
    EscalationPolicy,
    QuietHoursPolicy,
    UserPreferences,
)
from custom_components.reminders.storage import deserialize_storage
from tests.test_scheduler_reliability import DAY, MIN, REQUIRED, START, daily
from tests.test_scheduler_reliability import env as env
from tests.test_trigger_boundaries import EVERY, NAMED

MIXED = DeliveryPolicy(
    ("persistent_notification", "voice"), voice_targets=("assist_satellite.test",)
)


async def quiet(m, start="09:00", end="10:00", **fields):
    await m.async_set_user_preferences(
        "u1",
        MIXED,
        quiet_hours_enabled=True,
        quiet_hours_hold=True,
        quiet_hours_start=start,
        quiet_hours_end=end,
        **fields,
    )


@pytest.mark.parametrize(
    "operation", ["release", "cancel", "auto", "shorten", "off", "ignore"]
)
async def test_hold_recurring_survives_reload_and_live_updates(env, operation):
    m = env.manager
    await quiet(m)
    t = await m.async_create_recurring(
        user_id="u1",
        title="Breakfast",
        recurrence=daily(),
        allow_manual_completion=True,
        complete_when=NAMED,
    )
    await env.tick(MIN)
    assert not env.dispatcher.calls
    assert not [
        item for item in env.events if item["action"] in ("failed", "delivered")
    ]
    assert m.scheduled_for == START + 60 * MIN
    m._reminders, m._users = deserialize_storage(m._store.data)
    current = await m.async_get(t.id)
    assert current.due == START + 60 * MIN and current.scheduled_due == START + MIN
    assert current.occurrence_history[0].quiet_hold
    if operation == "cancel":
        await m.async_complete(t.id)
    if operation == "auto":
        assert (
            await m.async_complete_automatically(t.id, cause="done", context={})
            == "completed"
        )
    if operation == "shorten":
        await quiet(m, end="09:12")
        assert m.scheduled_for == START + 12 * MIN
        await env.tick(12 * MIN)
    if operation == "off":
        await m.async_set_user_preferences("u1", MIXED, quiet_hours_enabled=False)
        assert m.scheduled_for == START + MIN
        await env.tick(2 * MIN)
    if operation == "ignore":
        await m.async_update(t.id, quiet_hours_policy=QuietHoursPolicy.IGNORE)
        assert len(env.dispatcher.calls) == 1
    await env.tick(60 * MIN)
    assert (await m.async_get(t.id)).due == START + DAY + MIN
    if operation in ("cancel", "auto"):
        assert not env.dispatcher.calls
    else:
        assert len(env.dispatcher.calls) == 1
        assert env.dispatcher.calls[0][1].channels == MIXED.channels
        assert env.events[-1]["action"] == "delivered"


@pytest.mark.parametrize("triggered", [True, False])
@pytest.mark.parametrize("expire", [True, False])
async def test_hold_after_gates_no_second_trigger(env, triggered, expire):
    m = env.manager
    await quiet(m)
    if triggered:
        task = await m.async_create_triggered(
            user_id="u1",
            title="Door",
            trigger=NAMED,
            repeat_policy=EVERY,
            expires_at=START + (10 if expire else 100) * MIN,
        )
    else:
        task = await m.async_create(
            user_id="u1",
            title="Door",
            due=START + MIN,
            deliver_when=NAMED,
            expires_after_seconds=600 if expire else None,
        )
    await env.tick(MIN)
    await m.async_fire_named_trigger("job", user_id="u1")
    assert not env.dispatcher.calls
    assert (await m.async_get(task.id)).due == START + 60 * MIN
    assert m.summary()[0] == (None if triggered and expire else START + 60 * MIN)
    await m.async_fire_named_trigger("job", user_id="u1")
    await env.tick(60 * MIN)
    # A delivery condition that matched inside its window is satisfied.
    # A trigger's absolute end still retires a timed retry.
    assert len(env.dispatcher.calls) == (0 if triggered and expire else 1)


@pytest.mark.parametrize("historical", [True, False])
async def test_held_repeats_keep_attempts_and_tomorrow(env, historical):
    m = env.manager
    await quiet(m, start="09:02")
    t = await m.async_create_recurring(
        user_id="u1",
        title="Parcel",
        recurrence=daily(),
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(1, 5, 1),
    )
    await env.tick(MIN)
    if historical:
        await m.async_snooze(t.id, duration=MIN)
    await env.tick(2 * MIN)
    result = await m.async_get(t.id)
    assert result.due == START + DAY + MIN
    assert result.occurrence_history[0].quiet_hold
    assert result.occurrence_history[0].escalation_attempt_count == 0
    assert len(env.dispatcher.calls) == 1
    await env.tick(60 * MIN)
    assert len(env.dispatcher.calls) == 2
    latest = await m.async_get(t.id)
    assert not latest.occurrence_history[0].quiet_hold
    assert latest.occurrence_history[0].escalation_attempt_count == int(not historical)
    await m.async_acknowledge(t.id)
    await env.tick(80 * MIN)
    assert len(env.dispatcher.calls) == 2


@pytest.mark.parametrize(
    ("now", "end", "expected"),
    [
        ("2026-03-29T00:30:25+00:00", "01:30", "2026-03-29T01:00:00+00:00"),
        ("2026-10-25T00:20:00+00:00", "01:30", "2026-10-25T00:30:00+00:00"),
        ("2026-10-25T01:18:00+00:00", "01:30", "2026-10-25T01:30:00+00:00"),
        ("2026-12-01T23:12:00+00:00", "07:00", "2026-12-02T07:00:00+00:00"),
    ],
)
async def test_hold_dst_boundaries(env, now, end, expected):
    m = env.manager
    m._hass.config = SimpleNamespace(time_zone="Europe/Dublin")
    reminder = await m.async_create(user_id="u1", title="R", due=START + MIN)
    prefs = UserPreferences(
        default_delivery_policy=MIXED,
        quiet_hours_enabled=True,
        quiet_hours_hold=True,
        quiet_hours_start=time(22),
        quiet_hours_end=time.fromisoformat(end),
    )
    assert _quiet_hold_until(
        m._hass, reminder, prefs, datetime.fromisoformat(now)
    ) == datetime.fromisoformat(expected)


async def test_hold_needs_end_and_does_not_hold_unaffected_channels(env):
    m = env.manager
    with pytest.raises(ReminderValidationError):
        await quiet(m, end="09:00")
    await quiet(m)
    await m.async_create(
        user_id="u1",
        title="Neither",
        due=START + MIN,
        delivery_policy=DeliveryPolicy(("persistent_notification",)),
    )
    await m.async_create(
        user_id="u1",
        title="Important",
        due=START + MIN,
        quiet_hours_policy=QuietHoursPolicy.IGNORE,
    )
    await env.tick(MIN)
    assert len(env.dispatcher.calls) == 2 and m.scheduled_for is None

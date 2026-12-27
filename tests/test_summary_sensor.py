"""Opt-in household sensor, scheduler filtering and listener cleanup."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.components.sensor import SensorDeviceClass

from custom_components.reminders.models import EscalationPolicy
from custom_components.reminders.sensor import async_setup_entry
from tests.test_scheduler_reliability import DAY, MIN, REQUIRED, START, daily
from tests.test_scheduler_reliability import env as env


async def test_single_opt_in_summary_is_content_free_and_not_polled(env, monkeypatch):
    manager = env.manager
    sensors = []
    await async_setup_entry(
        manager._hass,
        SimpleNamespace(entry_id="entry", runtime_data=manager),
        sensors.extend,
    )
    (sensor,) = sensors
    assert sensor.unique_id == "entry_summary"
    assert sensor.device_class == SensorDeviceClass.TIMESTAMP
    assert sensor.should_poll is False
    assert sensor.entity_registry_enabled_default is False
    written = Mock()
    callbacks = []
    monkeypatch.setattr(sensor, "async_write_ha_state", written)
    monkeypatch.setattr(sensor, "async_on_remove", callbacks.append)
    await sensor.async_added_to_hass()
    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"attention_count": 0}
    item = await manager.async_create(
        user_id="u1", title="Secret", due=START + MIN, acknowledgement_policy=REQUIRED
    )
    await manager.async_create(user_id="u2", title="Hidden", due=START + DAY)
    assert sensor.native_value == START + MIN
    await env.tick(MIN)
    assert sensor.native_value == START + DAY
    assert sensor.extra_state_attributes == {"attention_count": 1}
    await manager.async_acknowledge(item.id)
    assert sensor.extra_state_attributes == {"attention_count": 0}
    written.assert_called()
    for unsubscribe in callbacks:
        unsubscribe()
    written.reset_mock()
    await manager.async_delete(item.id)
    written.assert_not_called()


async def test_summary_excludes_housekeeping_expiry_and_waiting_for_context(env):
    m = env.manager
    await m.async_set_user_preferences(
        "u1", remove_finished_one_time=True, history_retention_days=1
    )
    await m.async_create(user_id="u1", title="Old", due=START)
    await m.async_create(
        user_id="u2",
        title="Wait",
        due=START,
        deliver_when={"type": "named", "trigger_id": "job"},
        expires_after_seconds=90,
    )
    await m.async_create_triggered(
        user_id="u1",
        title="Expiry",
        trigger={"type": "named", "trigger_id": "job"},
        expires_at=START + MIN,
    )
    assert m.scheduled_for == START + MIN
    assert m.summary() == (None, 0)
    await m.async_create(user_id="u1", title="Later", due=START + 2 * DAY)
    assert m.summary() == (START + 2 * DAY, 0)


async def test_summary_uses_followups_historical_snooze_and_one_count_per_series(env):
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1",
        title="Repeat",
        recurrence=daily(),
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(5, 5, 1),
    )
    await env.tick(MIN)
    assert m.summary() == (START + 6 * MIN, 1)
    await m.async_snooze(task.id, duration=2 * MIN)
    assert m.summary() == (START + 3 * MIN, 0)
    await env.tick(3 * MIN)
    await env.tick(8 * MIN)
    assert m.summary() == (START + DAY + MIN, 1)
    await env.tick(DAY + MIN)
    assert m.summary() == (START + DAY + 6 * MIN, 1)
    await m.async_pause(task.id)
    assert m.summary() == (None, 1)


async def test_attention_count_updates_on_native_failure_and_recovery(env):
    m = env.manager
    task = await m.async_create(user_id="u1", title="Reminder", due=START + DAY)
    snapshots = []
    m.async_subscribe(lambda _owners: snapshots.append(m.summary()))
    ref = (task.id, "completion")
    m._native_runtime._record_trigger_failure(ref, ("config",))
    m._native_runtime._record_trigger_failure(ref, ("config",))
    m._native_runtime._clear_trigger_failure(ref)
    assert snapshots == [(START + DAY, 1), (START + DAY, 0)]


@pytest.mark.parametrize("kind", ["follow_up", "snooze", "quiet_hold"])
async def test_live_sensor_reports_new_deadline_before_retry_worker_exits(env, kind):
    """The subscription runs while the previous deadline is still reserved."""
    m = env.manager
    changes = []
    m.async_subscribe(lambda _: changes.append(m.summary()))
    task = await m.async_create_recurring(
        user_id="u1",
        title="Repeat",
        recurrence=daily(),
        acknowledgement_policy=REQUIRED,
        escalation=EscalationPolicy(5, 5, 2),
    )
    await env.tick(MIN)
    if kind == "snooze":
        await m.async_snooze(task.id, duration=5 * MIN)
    if kind == "quiet_hold":
        await m.async_set_user_preferences(
            "u1",
            quiet_hours_enabled=True,
            quiet_hours_hold=True,
            quiet_hours_start="09:02",
            quiet_hours_end="09:30",
            quiet_hours_channels=("persistent_notification",),
            quiet_hours_fallback_channels=(),
        )
    changes.clear()
    await env.tick(6 * MIN)
    expected = START + (30 if kind == "quiet_hold" else 11) * MIN
    assert m.scheduled_for == expected
    assert changes[-1] == m.summary() == (expected, 1)

"""Only explicitly opted-in owners may lose old, unambiguously closed cards."""

from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from custom_components.reminders import services, websocket_api
from custom_components.reminders.interop_manager import InteropReminderManager
from custom_components.reminders.manager import ReminderValidationError
from custom_components.reminders.models import DeliveryPolicy, ReminderStatus
from custom_components.reminders.validation import vol
from tests.conftest import FakeDispatcher
from tests.test_scheduler_reliability import DAY, MIN, REQUIRED, START, daily
from tests.test_scheduler_reliability import env as env


async def test_retention_opt_in_disabled_by_default_and_can_be_revoked(env):
    m = env.manager
    item = await m.async_create(user_id="u1", title="Original", due=START)
    assert m.scheduled_for is None
    await env.tick(100 * DAY)
    assert (await m.async_get(item.id)).title == "Original"
    assert not (await m.async_get_user_preferences("u1")).remove_finished_one_time
    await m.async_update(item.id, title="Edited")
    await m.async_set_user_preferences(
        "u1", remove_finished_one_time=True, history_retention_days=1
    )
    assert m.scheduled_for == START + 101 * DAY
    await m.async_set_user_preferences("u1", remove_finished_one_time=False)
    assert m.scheduled_for is None
    await env.tick(102 * DAY)
    assert (await m.async_get(item.id)).title == "Edited"


async def test_finish_timer_recovers_from_save_failure_without_replaying_delivery(
    env, monkeypatch
):
    m = env.manager
    await m.async_set_user_preferences(
        "u1", remove_finished_one_time=True, history_retention_days=1
    )
    item = await m.async_create(user_id="u1", title="Temporary", due=START)
    assert m.scheduled_for == START + DAY
    with monkeypatch.context() as fault:
        fault.setattr(m._store, "async_save", AsyncMock(side_effect=OSError("full")))
        with pytest.raises(OSError):
            await env.tick(DAY)
    assert item.id in m._reminders
    assert not [e for e in env.events if e["action"] == "deleted"]
    assert m.scheduled_for == START + DAY + timedelta(seconds=5)
    await env.tick(DAY + MIN)
    assert item.id not in m._reminders and not m._store.data["reminders"]
    assert m.scheduled_for is None
    assert len(env.dispatcher.calls) == 1
    assert [e["action"] for e in env.events] == ["delivered", "deleted"]


async def test_late_dismissal_starts_a_new_retention_period_across_restart(env):
    m = env.manager
    await m.async_set_user_preferences(
        "u1", remove_finished_one_time=True, history_retention_days=1
    )
    item = await m.async_create(
        user_id="u1", title="Ack", due=START, acknowledgement_policy=REQUIRED
    )
    await env.tick(50 * DAY)
    assert m.scheduled_for is None
    await m.async_acknowledge(item.id)
    assert m.scheduled_for == START + 51 * DAY
    await m.async_unload()
    env.clock.now = START + 52 * DAY
    restored = InteropReminderManager(m._hass, m._store, FakeDispatcher())
    await restored.async_load()
    try:
        assert not restored._reminders and not restored._store.data["reminders"]
        assert (
            await restored.async_get_user_preferences("u1")
        ).remove_finished_one_time
    finally:
        await restored.async_unload()


async def test_enabling_cleanup_is_atomic_scoped_and_protects_live_work(
    env, monkeypatch
):
    m = env.manager
    plain = await m.async_create(user_id="u1", title="Old", due=START)
    protected = [
        await m.async_create(user_id="u2", title="Other", due=START),
        await m.async_create(
            user_id="u1", title="Ack", due=START, acknowledgement_policy=REQUIRED
        ),
        await m.async_create(
            user_id="u1", title="Done", due=START, allow_manual_completion=True
        ),
        await m.async_create(user_id="u1", title="Snoozed", due=START),
        await m.async_create_recurring(
            user_id="u1", title="Ended", recurrence=daily(1)
        ),
        await m.async_create_triggered(
            user_id="u1",
            title="Trigger",
            trigger={"type": "named", "trigger_id": "job"},
        ),
    ]
    await m.async_snooze(protected[3].id, duration=4 * DAY)
    await m.async_fire_named_trigger("job", user_id="u1")
    await env.tick(MIN)
    env.dispatcher.succeeds = False
    protected.append(
        await m.async_create(user_id="u1", title="Failed", due=START + MIN)
    )
    env.clock.now = START + 3 * DAY
    settings = {"remove_finished_one_time": True, "history_retention_days": 1}
    with monkeypatch.context() as fault:
        fault.setattr(m._store, "async_save", AsyncMock(side_effect=OSError))
        with pytest.raises(OSError):
            await m.async_set_user_preferences("u1", **settings)
    assert plain.id in m._reminders
    assert not (await m.async_get_user_preferences("u1")).remove_finished_one_time
    assert not [e for e in env.events if e["action"] == "deleted"]
    await m.async_set_user_preferences("u1", **settings)
    assert set(m._reminders) == {t.id for t in protected}
    assert [e["reminder_id"] for e in env.events if e["action"] == "deleted"] == [
        plain.id
    ]


async def test_concurrent_partial_policy_cannot_overwrite_new_destinations(
    env, monkeypatch
):
    m = env.manager
    first = DeliveryPolicy(("phone",), notify_targets=("notify.old",))
    second = DeliveryPolicy(("phone",), notify_targets=("notify.new",))
    await m.async_set_user_preferences("u1", first)

    async def change_owner_policy(_hass, owner, policy):
        if policy == first:
            await m.async_set_user_preferences(owner, second)

    monkeypatch.setattr(
        "custom_components.reminders.manager.async_validate_delivery_policy_permission",
        change_owner_policy,
    )
    with pytest.raises(ReminderValidationError, match="changed"):
        await m.async_set_user_preferences("u1", history_retention_days=1)
    assert (await m.async_get_user_preferences("u1")).default_delivery_policy == second


@pytest.mark.parametrize("failed", [True, False])
async def test_one_time_card_can_retry_or_snooze_after_history_aged_out(env, failed):
    """Retry now uses the retained card even when its old row has been pruned."""
    m = env.manager
    env.dispatcher.succeeds = not failed
    task = await m.async_create(user_id="u1", title="Parcel", due=START)
    await m.async_unload()
    env.clock.now += 100 * DAY
    dispatcher = FakeDispatcher()
    restored = InteropReminderManager(m._hass, m._store, dispatcher)
    await restored.async_load()
    try:
        retained = await restored.async_get(task.id)
        assert not retained.occurrence_history
        assert retained.status is (
            ReminderStatus.FAILED if failed else ReminderStatus.DELIVERED
        )
        assert not dispatcher.calls
        await restored.async_snooze(task.id, due=env.clock.now)
        assert len(dispatcher.calls) == 1
        updated = await restored.async_get(task.id)
        assert updated.status is ReminderStatus.DELIVERED
        assert updated.scheduled_due == START
        assert updated.current_occurrence_id != task.current_occurrence_id
        assert len(updated.occurrence_history) == 1
        assert restored.scheduled_for is None
    finally:
        await restored.async_unload()


@pytest.mark.parametrize("surface", ["service", "websocket", "manager"])
@pytest.mark.parametrize(
    ("key", "invalid"),
    [
        ("history_retention_days", True),
        ("history_retention_days", 1.5),
        ("history_max_occurrences", 10.1),
        ("remove_finished_one_time", -1),
        ("remove_finished_one_time", 0.1),
    ],
)
async def test_invalid_preferences_cannot_enable_removal_or_reduce_retention(
    env, surface, key, invalid
):
    """Malformed preferences must never shorten history or opt in to removal."""
    m = env.manager
    item = await m.async_create(user_id="u1", title="Keep me", due=START)
    await env.tick(3 * DAY)
    before = m._snapshot()
    data = {"remove_finished_one_time": True, key: invalid}
    if surface == "service":
        with pytest.raises(vol.Invalid):
            services.PREFERENCES_SCHEMA(data)
    elif surface == "websocket":
        with pytest.raises(vol.Invalid):
            websocket_api.websocket_set_preferences._ws_schema(
                {"type": "reminders/set_preferences", "id": 1, **data}
            )
    else:
        with pytest.raises(ReminderValidationError):
            await m.async_set_user_preferences("u1", **data)
    assert m._snapshot() == before
    assert (await m.async_get(item.id)).occurrence_history


async def test_history_limits_accept_integer_settings_from_ha(env):
    data = services.PREFERENCES_SCHEMA(
        {"history_retention_days": "14", "history_max_occurrences": 100.0}
    )
    result = await env.manager.async_set_user_preferences("u1", **data)
    assert result.history_retention_days == 14
    assert result.history_max_occurrences == 100


@pytest.mark.parametrize(
    ("setting", "expected"), [(1, True), (0, False), ("on", True), ("off", False)]
)
def test_explicit_cleanup_switch_accepts_ha_booleans(setting, expected):
    result = services.PREFERENCES_SCHEMA({"remove_finished_one_time": setting})
    assert result["remove_finished_one_time"] is expected

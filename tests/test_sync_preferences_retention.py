"""Registered action, external schedule and preference retention regressions."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.reminders.interop_manager import InteropReminderManager
from custom_components.reminders.interop_services import async_register_interop_services
from custom_components.reminders.models import (
    AcknowledgementPolicy,
    DeliveryPolicy,
    QuietHoursPolicy,
)
from custom_components.reminders.services import async_register_services
from tests.conftest import FakeDispatcher, FakeStore
from tests.test_review_upsert_contract import Services, get_user

NOW = datetime(2026, 12, 1, 10, tzinfo=UTC)
MIN = timedelta(minutes=1)
DAY = timedelta(days=1)


@pytest.fixture
async def env(monkeypatch):
    clock = SimpleNamespace(now=NOW)
    monkeypatch.setattr(
        "custom_components.reminders.manager.dt_util.utcnow", lambda: clock.now
    )
    monkeypatch.setattr(
        "custom_components.reminders.manager.async_track_point_in_utc_time",
        lambda *args: lambda: None,
    )
    hass = SimpleNamespace(
        data={},
        auth=SimpleNamespace(async_get_user=lambda _: get_user()),
        services=Services(),
        bus=SimpleNamespace(async_fire=lambda *args: None),
        states={},
        config=SimpleNamespace(time_zone="UTC"),
        create_task=lambda coro, name=None: asyncio.create_task(coro, name=name),
    )
    dispatcher = FakeDispatcher()
    manager = InteropReminderManager(hass, FakeStore(), dispatcher)
    await manager.async_load()
    hass.data["reminders"] = manager
    async_register_services(hass)
    async_register_interop_services(hass)

    async def dismiss(_call):
        return None

    hass.services.async_register(
        "persistent_notification", "dismiss", dismiss, lambda data: data
    )

    async def upsert(due, **fields):
        payload = {
            "source": "example",
            "source_id": "job",
            "kind": "one_time",
            "data": {
                "title": "Subscription",
                "due": due.isoformat(),
                "allow_manual_completion": True,
                **fields,
            },
        }
        result = await hass.services.async_call("reminders", "upsert", payload)
        return result["reminder"]

    yield SimpleNamespace(
        hass=hass, clock=clock, manager=manager, dispatcher=dispatcher, upsert=upsert
    )
    await manager.async_unload()


@pytest.mark.parametrize(
    ("key", "value"),
    [("acknowledgement_policy", "required"), ("quiet_hours_policy", "ignore")],
)
async def test_upsert_can_change_existing_policy(env, key, value):
    original = await env.upsert(NOW + DAY)
    updated = await env.upsert(NOW + DAY, **{key: value})
    assert updated["id"] == original["id"]
    assert updated[key] == value


async def test_upsert_can_restore_a_previously_used_due_time(env):
    first = await env.upsert(NOW + DAY)
    await env.manager.async_complete(first["id"])
    second = await env.upsert(NOW + 2 * DAY)
    assert second["due"] != first["due"]
    restored = await env.upsert(NOW + DAY)
    assert restored["id"] == first["id"]
    assert restored["due"] == first["due"]


async def test_retention_hides_old_completed_one_off_history(env):
    manager = env.manager
    item = await manager.async_create(
        user_id="u1", title="Task", due=NOW, allow_manual_completion=True
    )
    await manager.async_complete(item.id)
    env.clock.now += 100 * DAY
    await manager.async_set_user_preferences(
        "u1", DeliveryPolicy(("persistent_notification",)), history_retention_days=1
    )
    rows, _ = await manager.async_history(user_id="u1")
    assert [row["title"] for row in rows] == []


@pytest.mark.parametrize("kind", ["one_time", "recurring", "triggered"])
async def test_upsert_normalizes_replaces_and_skips_identical_policies(env, kind):
    spec = {
        "one_time": {"due": (NOW + DAY).isoformat()},
        "recurring": {"frequency": "daily", "first_reminder": (NOW + DAY).isoformat()},
        "triggered": {"trigger": {"type": "named", "trigger_id": "sync"}},
    }[kind]

    async def put(**fields):
        response = await env.hass.services.async_call(
            "reminders",
            "upsert",
            {
                "source": "sync",
                "source_id": "r1",
                "kind": kind,
                "data": {"title": "External", **spec, **fields},
            },
        )
        return response["reminder"]

    first = await put()
    new_policies = {
        "acknowledgement_policy": "required",
        "quiet_hours_policy": "ignore",
    }
    changed = await put(**new_policies)
    assert changed["id"] == first["id"]
    row = await env.manager.async_get(first["id"])
    assert row.acknowledgement_policy is AcknowledgementPolicy.REQUIRED
    assert row.quiet_hours_policy is QuietHoursPolicy.IGNORE
    writes = len(env.manager._store.saved)
    assert await put(**new_policies) == changed
    assert len(env.manager._store.saved) == writes
    defaulted = await put()
    assert defaulted["acknowledgement_policy"] == "default"
    assert defaulted["quiet_hours_policy"] == "respect"
    assert defaulted["current_occurrence_id"] == first["current_occurrence_id"]


@pytest.mark.parametrize("delivered", [False, True])
async def test_external_schedule_keeps_snooze_until_the_source_changes(env, delivered):
    due = NOW if delivered else NOW + DAY
    first = await env.upsert(due)
    await env.manager.async_snooze(first["id"], due=NOW + 2 * DAY)
    existing = await env.manager.async_get(first["id"])
    same = await env.upsert(due)
    assert same["due"] == (NOW + 2 * DAY).isoformat()
    assert same["current_occurrence_id"] == existing.current_occurrence_id
    changed = await env.upsert(NOW + 2 * DAY)
    assert changed["scheduled_due"] == changed["due"] == (NOW + 2 * DAY).isoformat()
    restored = await env.upsert(due)
    assert restored["scheduled_due"] == restored["due"] == due.isoformat()
    assert len(env.dispatcher.calls) == (2 if delivered else 0)


async def test_expired_history_does_not_replay_a_completed_external_reminder(env):
    item = await env.upsert(NOW)
    await env.manager.async_complete(item["id"])
    env.clock.now += 100 * DAY
    assert await env.manager.async_history(user_id="u1") == ([], 0)
    # A normal unrelated write runs overdue maintenance.
    await env.manager.async_create(user_id="u2", title="Other", due=env.clock.now + DAY)
    saved = env.manager._store.data["reminders"][item["id"]]
    assert saved["occurrence_history"] == []
    assert saved["current_occurrence_id"] is None
    assert saved["source_id"] == "job"
    replay = await env.upsert(NOW)
    assert replay["status"] == "completed" and replay["id"] == item["id"]
    assert len(env.dispatcher.calls) == 1
    future = await env.upsert(env.clock.now + DAY)
    assert future["id"] == item["id"] and future["status"] == "pending"


async def test_storage_load_prunes_only_resolved_work_and_persists_cleanup(env):
    closed = await env.manager.async_create(
        user_id="u1", title="Resolved", due=NOW, allow_manual_completion=True
    )
    await env.manager.async_complete(closed.id)
    active = await env.manager.async_create(
        user_id="u1",
        title="Outstanding",
        due=NOW,
        acknowledgement_policy=AcknowledgementPolicy.REQUIRED,
    )
    actionable = await env.manager.async_create(
        user_id="u1", title="Still actionable", due=NOW, allow_manual_completion=True
    )
    env.clock.now += 100 * DAY
    restarted = InteropReminderManager(env.hass, env.manager._store, FakeDispatcher())
    await restarted.async_load()
    try:
        assert not (await restarted.async_get(closed.id)).occurrence_history
        assert not restarted._store.data["reminders"][closed.id]["occurrence_history"]
        assert (await restarted.async_get(active.id)).occurrence_history
        assert (await restarted.async_get(actionable.id)).occurrence_history
        await restarted.async_acknowledge(active.id)
        # A late dismissal is retained for its own full retention period.
        assert (await restarted.async_get(active.id)).occurrence_history[
            0
        ].acknowledged_at == env.clock.now
    finally:
        await restarted.async_unload()


async def test_service_preserves_omitted_quiet_and_retention_fields(env):
    async def save(**fields):
        result = await env.hass.services.async_call(
            "reminders",
            "set_user_preferences",
            {"channels": ["persistent_notification"], **fields},
        )
        return result["preferences"]

    original = await save(
        quiet_hours_enabled=True,
        quiet_hours_channels=["voice", "phone"],
        quiet_hours_fallback_channels=[],
        history_retention_days=160,
        history_max_occurrences=700,
    )
    updated = await save(require_acknowledgement=True)
    assert updated["require_acknowledgement"]
    assert updated == {**original, "require_acknowledgement": True}
    cleared = await save(quiet_hours_channels=[])
    assert cleared["quiet_hours_channels"] == []


async def test_settings_only_service_preserves_targets_and_external_replay_key(env):
    async def save(**fields):
        result = await env.hass.services.async_call(
            "reminders", "set_user_preferences", fields
        )
        return result["preferences"]

    item = await env.upsert(NOW)
    await env.manager.async_complete(item["id"])
    env.clock.now += 10 * DAY
    original = await save(
        channels=["phone", "voice"],
        notify_targets=["notify.example"],
        mobile_app_services=["notify.mobile_app_real"],
        voice_targets=["assist_satellite.test"],
    )
    changed = await save(
        quiet_hours_hold=True, remove_finished_one_time=True, history_retention_days=1
    )
    assert changed == {
        **original,
        "quiet_hours_hold": True,
        "remove_finished_one_time": True,
        "history_retention_days": 1,
    }
    assert (await env.upsert(NOW))["id"] == item["id"]
    cleared = await save(mobile_app_services=[])
    assert cleared["default_delivery_policy"] == {
        **original["default_delivery_policy"],
        "mobile_app_services": [],
    }

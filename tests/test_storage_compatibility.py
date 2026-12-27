"""Exercise Home Assistant storage and notification delivery without fake stores."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.file import WriteError

from custom_components.reminders.delivery import (
    DeliveryDispatcher,
    PersistentNotificationProvider,
)
from custom_components.reminders.manager import ReminderManager
from custom_components.reminders.models import ReminderStatus
from custom_components.reminders.storage import ReminderStore, empty_storage
from tests.conftest import FakeDispatcher
from tests.test_cooldown_storage_coalescing import disk_store as disk_store


async def test_real_ha_disk_overdue_delivery_and_reopen(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    await persistent_notification.async_setup(hass, {})
    clock = datetime.now(UTC)
    monkeypatch.setattr(
        "custom_components.reminders.manager.dt_util.utcnow", lambda: clock
    )
    dispatcher = DeliveryDispatcher([PersistentNotificationProvider(hass)])

    def reopen():
        return ReminderManager(hass, ReminderStore(hass), dispatcher)

    original = reopen()
    await original.async_load()
    task = await original.async_create(
        user_id="u1", title="Test", due=clock + timedelta(minutes=1)
    )
    await original.async_unload()
    clock += timedelta(minutes=2)
    for _ in range(2):
        restored = reopen()
        await restored.async_load()
        try:
            assert (
                await restored.async_get(task.id)
            ).status is ReminderStatus.DELIVERED
            assert (
                len(persistent_notification._async_get_or_create_notifications(hass))
                == 1
            )
            saved = await ReminderStore(hass).async_load()
            assert saved["reminders"][task.id]["status"] == "delivered"
        finally:
            await restored.async_unload()


async def test_repair_tracks_real_write_outcome(disk_store, monkeypatch):
    create, remove = Mock(), Mock()
    monkeypatch.setattr(ir, "async_create_issue", create)
    monkeypatch.setattr(ir, "async_delete_issue", remove)
    disk_store.hass.data[ir.DATA_REGISTRY] = object()
    with monkeypatch.context() as patch:
        patch.setattr(
            disk_store, "_async_write_data", AsyncMock(side_effect=WriteError("full"))
        )
        with pytest.raises(WriteError):
            await disk_store.async_save(empty_storage())
    create.assert_called_once()
    assert create.call_args.kwargs["translation_key"] == "storage_write"
    assert not remove.called
    await disk_store.async_save(empty_storage())
    remove.assert_called_once_with(*create.call_args.args)


async def test_bad_rows_survive_subsequent_valid_edits_and_restarts(
    disk_store, monkeypatch
):
    monkeypatch.setattr(
        "custom_components.reminders.manager.async_track_point_in_utc_time",
        lambda *a: lambda: None,
    )
    raw = {
        "reminders": {"unreadable": {"title": "Private", "due": "invalid"}},
        "users": {"u1": 42},
    }
    await disk_store.async_save(raw)
    for title in ("First", "Second"):
        store = ReminderStore(disk_store.hass)
        m = ReminderManager(disk_store.hass, store, FakeDispatcher())
        await m.async_load()
        assert "unreadable" not in m._reminders
        await m.async_create(
            user_id="u1", title=title, due=datetime.now(UTC) + timedelta(days=1)
        )
        await m.async_unload()
    doc = await ReminderStore(disk_store.hass).async_load()
    assert len(doc["reminders"]) == 2
    assert doc["quarantine"] == [raw]


@pytest.mark.parametrize("section", ["users", "reminders"])
async def test_invalid_collection_blocks_destructive_save(disk_store, section):
    data = empty_storage()
    data[section] = [{"important": "data"}]
    await disk_store.async_save(data)
    before = await asyncio.to_thread(Path(disk_store.path).read_bytes)
    with pytest.raises(HomeAssistantError, match="storage"):
        await ReminderStore(disk_store.hass).async_load()
    assert await asyncio.to_thread(Path(disk_store.path).read_bytes) == before


async def test_persistent_write_failure_uses_bounded_retry_and_recovers(
    disk_store, monkeypatch
):
    now = datetime.now(UTC)
    monkeypatch.setattr(
        "custom_components.reminders.manager.dt_util.utcnow", lambda: now
    )
    monkeypatch.setattr(
        "custom_components.reminders.manager.async_track_point_in_utc_time",
        lambda *a: lambda: None,
    )
    dispatcher = FakeDispatcher()
    manager = ReminderManager(disk_store.hass, disk_store, dispatcher)
    await manager.async_load()
    await manager.async_create(
        user_id="u1", title="Test", due=now + timedelta(minutes=1)
    )
    with monkeypatch.context() as patch:
        writer = AsyncMock(side_effect=WriteError("disk full"))
        patch.setattr(disk_store, "_async_write_data", writer)
        for i, delay in enumerate([5, 10, 20, 40, 80, 160, 300, 300], start=1):
            now = manager.scheduled_for
            with pytest.raises(WriteError):
                await manager._async_timer_fired(now)
            assert manager.scheduled_for == now + timedelta(seconds=delay)
            assert writer.await_count == i
            assert not dispatcher.calls
    now = manager.scheduled_for
    await manager._async_timer_fired(now)
    assert len(dispatcher.calls) == 1
    assert manager.scheduler_health()["scheduler_failures"] == 0
    await manager.async_unload()


async def test_bad_legacy_history_does_not_block_migration(disk_store):
    malformed = {"id": "legacy", "occurrence_history": 7}
    original = {"reminders": {"legacy": malformed}, "users": {}}
    migrated = await disk_store._async_migrate_func(1, 4, original)
    assert migrated["reminders"]["legacy"]["occurrence_history"] == 7
    disk_store.preserve_unreadable(migrated, {}, {})
    await disk_store.async_save(empty_storage())
    saved = await ReminderStore(disk_store.hass).async_load()
    assert saved["quarantine"][0]["reminders"]["legacy"]["occurrence_history"] == 7

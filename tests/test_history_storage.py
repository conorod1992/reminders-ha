"""History files and the HA store must agree after any interrupted update."""

import asyncio
import json
import threading
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError

from custom_components.reminders import history_storage
from custom_components.reminders.const import STORAGE_KEY, STORAGE_VERSION
from custom_components.reminders.manager import ReminderManager
from custom_components.reminders.models import Occurrence, Reminder
from custom_components.reminders.models import OccurrenceStatus as Status
from custom_components.reminders.storage import (
    DurableStore,
    ReminderStore,
    empty_storage,
    serialize_storage,
)
from tests.conftest import FakeDispatcher
from tests.test_cooldown_storage_coalescing import disk_store as disk_store


def series(key="r", *, allow_manual=False):
    now = datetime.now(UTC)
    rows = []
    statuses = (
        Status.COMPLETED,
        Status.AWAITING_ACKNOWLEDGEMENT,
        Status.ACKNOWLEDGED,
        Status.DELIVERED,
        Status.DELIVERING,
        Status.FAILED,
        Status.SCHEDULED,
    )
    for i, status in enumerate(statuses):
        due = now + timedelta(days=i - 5)
        rows.append(Occurrence(f"{key}{i}", due, due, status=status))
    return Reminder(
        id=key,
        user_id="u1",
        title="Example",
        due=rows[-1].due,
        created_at=now,
        updated_at=now,
        current_occurrence_id=rows[-1].id,
        occurrence_history=tuple(rows),
        allow_manual_completion=allow_manual,
    )


async def document(store):
    return json.loads(await asyncio.to_thread(Path(store.path).read_bytes))


async def reopen(store):
    return await ReminderStore(store.hass).async_load()


def file(store, digest):
    return store._history.path / f"{digest}.json"


async def test_real_legacy_migration_and_unchanged_history_edit(
    disk_store, monkeypatch
):
    legacy = Store(disk_store.hass, 1, STORAGE_KEY, minor_version=8, atomic_writes=True)
    original = serialize_storage(
        {"a": series("a"), "b": series("b", allow_manual=True)}, {}
    )
    await legacy.async_save(original)
    assert (await document(disk_store))["version"] == 1
    assert await disk_store.async_load() == original
    doc = await document(disk_store)
    assert doc["version"] == STORAGE_VERSION == 2
    physical = doc["data"]
    refs = physical["history_files"]
    assert set(refs) == {"a", "b"}
    for key, numbers in (("a", (1, 4, 6)), ("b", (1, 3, 4, 6))):
        assert [o["id"] for o in physical["reminders"][key]["occurrence_history"]] == [
            key + str(i) for i in numbers
        ]
    assert await reopen(disk_store) == original
    edited = deepcopy(original)
    edited["reminders"]["a"]["title"] = "Updated"
    writer = Mock(wraps=history_storage.write_utf8_file_atomic)
    monkeypatch.setattr(history_storage, "write_utf8_file_atomic", writer)
    await disk_store.async_save(edited)
    writer.assert_not_called()
    assert await reopen(disk_store) == edited
    # Change an older row without changing its ID. Only one file changes.
    changed = deepcopy(edited)
    changed["reminders"]["a"]["occurrence_history"][0]["completion_reason"] = "late"
    await disk_store.async_save(changed)
    writer.assert_called_once()
    assert await reopen(disk_store) == changed
    updated = (await document(disk_store))["data"]["history_files"]
    assert updated["a"] != refs["a"] and updated["b"] == refs["b"]
    assert not file(disk_store, refs["a"]).exists()
    await disk_store.async_save(empty_storage())
    assert not list(disk_store._history.path.glob("*.json"))


@pytest.mark.parametrize("stage", ["history", "primary", "collect"])
async def test_history_commit_failure_boundary(disk_store, monkeypatch, stage):
    original = serialize_storage({"r": series()}, {})
    await disk_store.async_save(original)
    changed = deepcopy(original)
    changed["reminders"]["r"]["occurrence_history"].pop(0)
    with monkeypatch.context() as fault:
        if stage == "collect":
            fault.setattr(disk_store._history, "collect", Mock(side_effect=OSError))
            await disk_store.async_save(changed)
            assert await reopen(disk_store) == changed
        else:
            if stage == "history":
                fault.setattr(
                    history_storage,
                    "write_utf8_file_atomic",
                    Mock(side_effect=WriteError("full")),
                )
            else:
                fault.setattr(
                    DurableStore,
                    "_async_write_data",
                    AsyncMock(side_effect=WriteError("full")),
                )
            with pytest.raises(WriteError):
                await disk_store.async_save(changed)
            assert await reopen(disk_store) == original
    # Recover abandoned files only after the next valid commit.
    extra = disk_store._history.path / "manual-note.json"
    await asyncio.to_thread(extra.write_text, "keep")
    await disk_store.async_save(changed)
    assert await reopen(disk_store) == changed
    assert len(list(disk_store._history.path.glob("*.json"))) == 2 and extra.exists()


@pytest.mark.parametrize("fault", ["corrupt", "missing", "wrong_owner", "path"])
async def test_damaged_archive_never_overwrites_or_blocks_live_work(disk_store, fault):
    original = serialize_storage({"a": series("a"), "b": series("b")}, {})
    await disk_store.async_save(original)
    doc = await document(disk_store)
    refs = doc["data"]["history_files"]
    target = file(disk_store, refs["a"])
    if fault == "corrupt":
        await asyncio.to_thread(target.write_bytes, b"{}")
    elif fault == "missing":
        await asyncio.to_thread(target.unlink)
    else:
        refs["a"] = refs["b"] if fault == "wrong_owner" else "../outside"
        await asyncio.to_thread(Path(disk_store.path).write_text, json.dumps(doc))
    store = ReminderStore(disk_store.hass)
    restored = await store.async_load()
    assert restored["reminders"]["b"] == original["reminders"]["b"]
    assert restored["reminders"]["a"] == doc["data"]["reminders"]["a"]
    assert restored["quarantine"] == [{"history_files": {"a": refs["a"]}}]
    edited = deepcopy(restored)
    edited["reminders"]["a"]["title"] = "Changed"
    await store.async_save(edited)
    assert await reopen(store) == edited
    if fault == "corrupt":
        assert await asyncio.to_thread(target.read_bytes) == b"{}"
    if fault in ("path", "wrong_owner"):
        assert target.is_file()


async def test_cancellation_during_archive_staging_keeps_single_commit(
    disk_store, monkeypatch
):
    saved = serialize_storage({"r": series()}, {})
    await disk_store.async_save(empty_storage())
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    write = history_storage.write_utf8_file_atomic

    def delayed_write(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        write(*args, **kwargs)

    monkeypatch.setattr(history_storage, "write_utf8_file_atomic", delayed_write)
    async with asyncio.timeout(7):
        task = asyncio.create_task(disk_store.async_save(saved))
        try:
            await started.wait()
            task.cancel()
            await asyncio.sleep(0)
            assert disk_store._write_lock.locked()
            assert await reopen(disk_store) == empty_storage()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert await reopen(disk_store) == saved


async def test_unknown_minor_schema_is_never_rewritten_as_live_data(disk_store):
    await disk_store.async_save(serialize_storage({"r": series()}, {}))
    doc = await document(disk_store)
    doc["minor_version"] += 1
    await asyncio.to_thread(Path(disk_store.path).write_text, json.dumps(doc))
    with pytest.raises(HomeAssistantError, match="storage"):
        await reopen(disk_store)
    assert await document(disk_store) == doc


async def test_crash_after_archive_stage_is_reconciled(
    disk_store,
):
    original = serialize_storage({"r": series()}, {})
    await disk_store.async_save(original)
    old_ref = (await document(disk_store))["data"]["history_files"]["r"]
    proposed = deepcopy(original)
    proposed["reminders"]["r"]["occurrence_history"].pop(0)
    _, staged = await asyncio.to_thread(
        disk_store._history.stage, proposed["reminders"]
    )
    uncommitted = staged["r"].digest
    assert uncommitted != old_ref and file(disk_store, uncommitted).exists()
    fresh = ReminderStore(disk_store.hass)
    assert await fresh.async_load() == original
    assert file(fresh, uncommitted).exists()
    await fresh.async_save(original)
    assert file(fresh, old_ref).exists() and not file(fresh, uncommitted).exists()
    assert await reopen(fresh) == original


async def test_delayed_counter_flush_reuses_split_history(disk_store, monkeypatch):
    original = serialize_storage({"r": series()}, {})
    await disk_store.async_save(original)
    changed = deepcopy(original)
    changed["reminders"]["r"]["cooldown_skip_count"] += 1
    writer = Mock(wraps=history_storage.write_utf8_file_atomic)
    monkeypatch.setattr(history_storage, "write_utf8_file_atomic", writer)
    await disk_store.async_save(changed)
    assert await reopen(disk_store) == original
    await disk_store.async_flush()
    writer.assert_not_called()
    assert await reopen(disk_store) == changed


async def test_failed_first_archive_is_collected_after_next_commit(
    disk_store, monkeypatch
):
    """Staging a first archive and failing its primary write must be recoverable."""
    with monkeypatch.context() as fault:
        fault.setattr(
            DurableStore, "_async_write_data", AsyncMock(side_effect=WriteError("full"))
        )
        with pytest.raises(WriteError):
            await disk_store.async_save(serialize_storage({"r": series()}, {}))
    assert list(disk_store._history.path.glob("*.json"))
    await disk_store.async_save(empty_storage())
    assert not list(disk_store._history.path.glob("*.json"))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("history_retention_days", 1_000_000_000),
        ("history_retention_days", 0),
        ("history_max_occurrences", -1),
        ("history_retention_days", True),
        ("history_retention_days", 1.5),
    ],
)
async def test_invalid_retention_does_not_prune_or_block_startup(
    disk_store, monkeypatch, field, value
):
    """Retain history even beyond the default limit while preferences are damaged."""
    monkeypatch.setattr(
        "custom_components.reminders.manager.async_track_point_in_utc_time",
        lambda *args: lambda: None,
    )
    reminder = series()
    first, *_, last = reminder.occurrence_history
    old = first.due - timedelta(days=180)
    history = (first.updated(due=old, scheduled_due=old), last)
    raw = serialize_storage({"r": reminder.updated(occurrence_history=history)}, {})
    raw["users"]["u1"] = {field: value}
    await disk_store.async_save(raw)
    for title in ("First", "Second"):
        store = ReminderStore(disk_store.hass)
        m = ReminderManager(disk_store.hass, store, FakeDispatcher())
        await m.async_load()
        try:
            assert (await m.async_get("r")).occurrence_history == history
            await m.async_update("r", title=title)
        finally:
            await m.async_unload()
    doc = await reopen(disk_store)
    assert doc["quarantine"] == [{"users": raw["users"], "reminders": {}}]
    assert doc["reminders"]["r"]["occurrence_history"] == [
        item.to_dict() for item in history
    ]

    restored = ReminderManager(
        disk_store.hass, ReminderStore(disk_store.hass), FakeDispatcher()
    )
    await restored.async_load()
    try:
        await restored.async_set_user_preferences("u1", history_retention_days=90)
        assert (await restored.async_get("r")).occurrence_history == (last,)
    finally:
        await restored.async_unload()

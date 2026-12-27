"""Tests for cooldown-only storage write coalescing."""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.file import WriteError

from custom_components.reminders.const import SAVE_DELAY
from custom_components.reminders.manager import ReminderManager
from custom_components.reminders.storage import (
    DurableStore,
    ReminderStore,
    StoredData,
    _is_cooldown_counter_only_update,
)
from tests.conftest import FakeDispatcher


def _data(
    count: int,
    *,
    updated_at: str = "2026-09-03T02:00:00+00:00",
    status: str = "waiting_for_trigger",
    trigger_duration_waits: list[dict[str, Any]] | None = None,
) -> StoredData:
    return {
        "reminders": {
            "reminder": {
                "id": "reminder",
                "status": status,
                "cooldown_skip_count": count,
                "updated_at": updated_at,
                "trigger_duration_waits": trigger_duration_waits or [],
            }
        },
        "users": {},
    }


def test_only_cooldown_counter_and_timestamp_can_be_coalesced() -> None:
    previous = _data(10)
    current = _data(11, updated_at="2026-09-03T02:00:01+00:00")

    assert _is_cooldown_counter_only_update(previous, current) is True


def test_real_reminder_changes_are_never_coalesced() -> None:
    previous = _data(10)

    assert (
        _is_cooldown_counter_only_update(
            previous,
            _data(
                11,
                updated_at="2026-09-03T02:00:01+00:00",
                trigger_duration_waits=[{"role": "activation"}],
            ),
        )
        is False
    )
    assert (
        _is_cooldown_counter_only_update(previous, _data(11, status="expired")) is False
    )
    assert (
        _is_cooldown_counter_only_update(
            previous,
            _data(10, updated_at="2026-09-03T02:00:01+00:00"),
        )
        is False
    )


async def test_cooldown_only_save_is_debounced(
    monkeypatch: pytest.MonkeyPatch,
    disk_store: ReminderStore,
) -> None:
    previous = _data(4)
    current = _data(5, updated_at="2026-09-03T02:00:01+00:00")
    store = disk_store
    store._last_requested_data = previous
    delayed: list[tuple[Any, float]] = []
    immediate: list[StoredData] = []

    def delay_save(data_func: Any, delay: float) -> None:
        delayed.append((data_func, delay))

    async def immediate_save(_self: Any, data: StoredData) -> None:
        immediate.append(data)

    store.async_delay_save = delay_save  # type: ignore[method-assign]
    monkeypatch.setattr(DurableStore, "async_save", immediate_save)

    await store.async_save(current)

    assert immediate == []
    assert len(delayed) == 1
    data_func, delay = delayed[0]
    assert delay == SAVE_DELAY
    assert data_func() is current


async def test_meaningful_save_supersedes_pending_cooldown_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    disk_store: ReminderStore,
) -> None:
    previous = _data(4)
    cooldown = _data(5, updated_at="2026-09-03T02:00:01+00:00")
    meaningful = _data(
        5,
        updated_at="2026-09-03T02:00:02+00:00",
        status="expired",
    )
    store = disk_store
    store._last_requested_data = previous
    delayed: list[Any] = []
    immediate: list[StoredData] = []

    def delay_save(data_func: Any, _delay: float) -> None:
        delayed.append(data_func)

    async def immediate_save(_self: Any, data: StoredData) -> None:
        immediate.append(data)

    store.async_delay_save = delay_save  # type: ignore[method-assign]
    monkeypatch.setattr(DurableStore, "async_save", immediate_save)

    await store.async_save(cooldown)
    await store.async_save(meaningful)

    assert immediate == [meaningful]
    assert delayed[0]() is meaningful


@pytest.fixture
async def disk_store(tmp_path: Path) -> ReminderStore:
    """Use HA's real storage and a disposable on-disk configuration."""
    hass = SimpleNamespace(
        data={},
        state=CoreState.running,
        loop=asyncio.get_running_loop(),
        config=SimpleNamespace(
            config_dir=str(tmp_path), path=lambda *args: str(tmp_path.joinpath(*args))
        ),
        async_add_executor_job=asyncio.to_thread,
        bus=SimpleNamespace(async_listen_once=lambda *args: lambda: None),
    )
    return ReminderStore(hass)


@pytest.mark.parametrize("stopping", [False, True])
async def test_failed_edit_never_reappears_on_reload_or_flush(
    disk_store: ReminderStore, monkeypatch: pytest.MonkeyPatch, stopping: bool
) -> None:
    await disk_store.async_save(_data(1))
    if stopping:
        disk_store.hass.state = CoreState.stopping
    with monkeypatch.context() as patch:
        patch.setattr(
            disk_store, "_async_write_data", AsyncMock(side_effect=WriteError("full"))
        )
        with pytest.raises(WriteError):
            await disk_store.async_save(_data(2, status="expired"))
    assert await disk_store.async_load() == _data(1)
    await disk_store._async_handle_write_data()
    assert await ReminderStore(disk_store.hass).async_load() == _data(1)


async def test_read_only_edit_cannot_replace_the_committed_copy(
    disk_store: ReminderStore,
) -> None:
    await disk_store.async_save(_data(1))
    disk_store.make_read_only()
    with pytest.raises(HomeAssistantError, match="read-only"):
        await disk_store.async_save(_data(2, status="expired"))
    assert await disk_store.async_load() == _data(1)


async def test_cancelled_queued_save_never_reaches_disk(
    disk_store: ReminderStore,
) -> None:
    await disk_store.async_save(_data(1))
    async with disk_store._write_lock:
        task = asyncio.create_task(disk_store.async_save(_data(2, status="expired")))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await disk_store._async_handle_write_data()
    assert await ReminderStore(disk_store.hass).async_load() == _data(1)


async def test_queued_edit_cannot_leak_into_a_running_cooldown_flush(
    disk_store: ReminderStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await disk_store.async_save(_data(1))
    await disk_store.async_save(_data(2))
    write = disk_store._async_write_data
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked_write(data: dict[str, Any]) -> None:
        if started.is_set():
            raise WriteError("edit rejected")
        started.set()
        await release.wait()
        await write(data)

    monkeypatch.setattr(disk_store, "_async_write_data", blocked_write)
    async with asyncio.timeout(5):
        flush = asyncio.create_task(disk_store._async_handle_write_data())
        await started.wait()
        edit = asyncio.create_task(disk_store.async_save(_data(2, status="expired")))
        await asyncio.sleep(0)
        release.set()
        await flush
        with pytest.raises(WriteError):
            await edit
    assert await ReminderStore(disk_store.hass).async_load() == _data(2)
    assert await disk_store.async_load() == _data(2)


async def test_old_cooldown_cannot_undo_changes_after_entry_reload(
    disk_store: ReminderStore,
) -> None:
    manager = ReminderManager(disk_store.hass, disk_store, FakeDispatcher())
    await disk_store.async_save(_data(1))
    await disk_store.async_save(_data(2))
    await manager.async_unload()
    reloaded = ReminderStore(disk_store.hass)
    assert await reloaded.async_load() == _data(2)
    latest = _data(2, status="expired")
    await reloaded.async_save(latest)
    await disk_store._async_handle_write_data()
    assert await ReminderStore(disk_store.hass).async_load() == latest


async def test_unload_drains_a_cooldown_flush_already_in_progress(
    disk_store: ReminderStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ReminderManager(disk_store.hass, disk_store, FakeDispatcher())
    await disk_store.async_save(_data(1))
    await disk_store.async_save(_data(2))
    write = disk_store._async_write_data
    started, release = asyncio.Event(), asyncio.Event()

    async def blocked_write(data: dict[str, Any]) -> None:
        started.set()
        await release.wait()
        await write(data)

    monkeypatch.setattr(disk_store, "_async_write_data", blocked_write)
    async with asyncio.timeout(5):
        flush = asyncio.create_task(disk_store._async_handle_write_data())
        await started.wait()
        unload = asyncio.create_task(manager.async_unload())
        await asyncio.sleep(0)
        pending = not unload.done()
        release.set()
        await asyncio.gather(flush, unload)
    assert pending
    assert await ReminderStore(disk_store.hass).async_load() == _data(2)


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_cancellation_during_disk_io_cannot_detach_an_older_writer(
    disk_store: ReminderStore,
    monkeypatch: pytest.MonkeyPatch,
    cancellations: int,
) -> None:
    monkeypatch.setattr(
        "custom_components.reminders.manager.async_track_point_in_utc_time",
        lambda *args: lambda: None,
    )
    manager = ReminderManager(disk_store.hass, disk_store, FakeDispatcher())
    reminder = await manager.async_create(
        user_id="u1", title="Original", due=datetime.now(UTC) + timedelta(days=1)
    )
    loop = asyncio.get_running_loop()
    started, finished = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    # Block the actual executor operation on both sides of HA's 2026.11 split.
    owner = getattr(disk_store, "_io", disk_store)
    method = "_write_data" if owner is disk_store else "_write"
    write = getattr(owner, method)

    def blocked_write(_self: Any, *args: Any) -> None:
        loop.call_soon_threadsafe(started.set)
        try:
            if not release.wait(5):
                raise TimeoutError("write blocked")
            write(*args)
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(type(owner), method, blocked_write)
    async with asyncio.timeout(7):
        task = asyncio.create_task(
            manager.async_update(reminder.id, title="In progress")
        )
        try:
            await started.wait()
            for _ in range(cancellations):
                task.cancel()
                await asyncio.sleep(0)
            writer_still_owns_lock = disk_store._write_lock.locked()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await finished.wait()
    durable = await ReminderStore(disk_store.hass).async_load()
    assert durable["reminders"][reminder.id]["title"] == "In progress"
    assert durable == manager._snapshot()
    assert writer_still_owns_lock
    assert task.cancelling() == cancellations
    await manager.async_update(reminder.id, title="Final")
    assert await ReminderStore(disk_store.hass).async_load() == manager._snapshot()

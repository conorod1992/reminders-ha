"""Measure synthetic history, snapshots and local atomic saves.

Run with the test dependencies using python -m scripts.benchmark_reminders.
No running Home Assistant, real configuration, accounts or providers are used.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace

from homeassistant.core import CoreState

from custom_components.reminders.interop_manager import InteropReminderManager
from custom_components.reminders.models import (
    Occurrence,
    OccurrenceStatus,
    Reminder,
    UserPreferences,
)
from custom_components.reminders.recurrence import RecurrenceFrequency, RecurrenceRule
from custom_components.reminders.storage import ReminderStore
from tests.conftest import FakeDispatcher


class MemoryStore:
    """Drop the previous snapshot on save, as the real store does."""

    async def async_save(self, data):
        self.data = data


def series_records(series, depth):
    """Use one active row per series in addition to the stated history size."""
    now = datetime.now(UTC)
    day = timedelta(days=1)
    first, due = now - depth * day, now + day
    rule = RecurrenceRule(
        RecurrenceFrequency.DAILY, 1, "UTC", first.replace(tzinfo=None)
    )
    for index in range(series):
        history = []
        for number in range(depth):
            when = first + number * day
            history.append(
                Occurrence(
                    f"{index}-{number}",
                    when,
                    when,
                    status=OccurrenceStatus.COMPLETED,
                    delivered_at=when,
                    completed_at=when + timedelta(minutes=5),
                )
            )
        active = Occurrence(f"pending-{index}", due, due)
        yield Reminder(
            id=str(index),
            user_id="example",
            title=f"Example {index}",
            due=due,
            created_at=first,
            updated_at=now,
            recurrence=rule,
            current_occurrence_id=active.id,
            occurrence_history=(*history, active),
        )


async def sample(operation):
    """Median elapsed and largest heartbeat gap in five runs after warm-up."""
    wall, gaps = [], []
    for index in range(6):
        beats = []

        async def heartbeat(samples):
            while True:
                samples.append(perf_counter())
                await asyncio.sleep(0.002)

        task = asyncio.create_task(heartbeat(beats))
        await asyncio.sleep(0)
        start = perf_counter()
        try:
            await operation(index)
        finally:
            end = perf_counter()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if index:
            wall.append((end - start) * 1000)
            beats.append(end)
            gaps.append(max(b - a for a, b in pairwise(beats)) * 1000)
    return {
        "median_ms": round(median(wall), 2),
        "median_max_gap_ms": round(median(gaps), 2),
    }


async def measure(series, depth, directory):
    hass = SimpleNamespace(
        data={},
        state=CoreState.running,
        loop=asyncio.get_running_loop(),
        bus=SimpleNamespace(async_listen_once=lambda *_: lambda: None),
        config=SimpleNamespace(
            config_dir=directory, path=lambda *parts: str(Path(directory, *parts))
        ),
        async_add_executor_job=asyncio.to_thread,
    )
    manager = InteropReminderManager(hass, MemoryStore(), FakeDispatcher())
    manager._reminders = {item.id: item for item in series_records(series, depth)}
    manager._users = {"example": UserPreferences(history_retention_days=365)}

    async def history(_index):
        rows, total = await manager.async_history(user_id="example", limit=50)
        assert len(rows) == 50 and total == series * depth

    async def update(index):
        async with manager._lock:
            candidate = dict(manager._reminders)
            candidate["0"] = candidate["0"].updated(title=f"Changed {index}")
            await manager._async_persist_state(candidate, manager._users)

    result = {
        "completed": series * depth,
        "history": await sample(history),
        "memory_update": await sample(update),
    }
    store = ReminderStore(hass)
    manager._store = store
    result["atomic_update"] = await sample(update)
    path = Path(store.path)
    raw = await asyncio.to_thread(path.read_bytes)
    result["bytes"] = len(raw)
    files = await asyncio.to_thread(
        lambda: list(path.with_name("reminders.history").glob("*.json"))
    )
    result["history_files"] = len(files)
    result["history_bytes"] = await asyncio.to_thread(
        lambda: sum(p.stat().st_size for p in files)
    )
    loaded = await ReminderStore(hass).async_load()
    assert loaded is not None
    assert loaded == manager._snapshot()
    if files:
        assert len(files) == series
        before = await asyncio.to_thread(
            lambda: {p: p.stat().st_mtime_ns for p in files}
        )
        await update(6)
        assert before == await asyncio.to_thread(
            lambda: {p: p.stat().st_mtime_ns for p in files}
        )
        assert await ReminderStore(hass).async_load() == manager._snapshot()
    content = json.loads(raw)["data"]
    assert content["reminders"]["0"]["title"] == "Changed 5"
    assert len(content["reminders"]) == series
    return result


async def main():
    for series, depth in [(10, 30), (50, 90), (100, 249)]:
        with TemporaryDirectory() as directory:
            result = await measure(series, depth, directory)
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    asyncio.run(main())

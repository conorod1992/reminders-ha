"""Deterministic scale and transaction checks without host timing thresholds."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.reminders.manager import ReminderManager
from custom_components.reminders.models import (
    Occurrence,
    OccurrenceStatus,
    Reminder,
    UserPreferences,
)
from custom_components.reminders.storage import (
    _is_cooldown_counter_only_update,
    prepare_storage,
    serialize_storage,
)
from tests.conftest import FakeDispatcher, FakeStore

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def record(index, depth=249, owner="owner"):
    history = tuple(
        Occurrence(
            id=f"row-{number:03}",
            due=NOW,
            scheduled_due=NOW - timedelta(minutes=number // 2),
            status=OccurrenceStatus.COMPLETED,
            completed_at=NOW,
        )
        for number in range(depth)
    )
    due = NOW + timedelta(days=1)
    return Reminder(
        id=f"series-{index:03}",
        user_id=owner,
        title=f"Example {index:03}",
        due=due,
        created_at=NOW,
        updated_at=NOW,
        current_occurrence_id="active",
        occurrence_history=(*history, Occurrence("active", due, due)),
    )


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(
        "custom_components.reminders.manager.dt_util.utcnow", lambda: NOW
    )
    monkeypatch.setattr(
        "custom_components.reminders.manager.async_track_point_in_utc_time",
        lambda *args: lambda: None,
    )
    return ReminderManager(SimpleNamespace(), FakeStore(), FakeDispatcher())


async def test_history_selects_only_page_at_scale_with_deterministic_ties(
    manager, monkeypatch
):
    records = [record(i) for i in range(100)] + [record(100, owner="other")]
    manager._reminders = {r.id: r for r in records}
    calls = []
    serialize = Occurrence.to_dict

    def track(item):
        calls.append(item.id)
        return serialize(item)

    monkeypatch.setattr(Occurrence, "to_dict", track)
    first, total = await manager.async_history(user_id="owner", limit=50)
    assert total == 24900 and len(calls) == 50
    assert first[0]["reminder_id"] == "series-099"
    assert first[0]["occurrence"]["id"] == "row-001"
    manager._reminders = {r.id: r for r in reversed(records)}
    second, total = await manager.async_history(user_id="owner", limit=50, offset=50)
    assert total == 24900 and len(calls) == 100
    combined, _ = await manager.async_history(
        user_id="owner",
        limit=100,
        due_after=NOW,
        due_before=NOW,
        statuses={OccurrenceStatus.COMPLETED},
        query=" eXampLe ",
    )
    assert combined == first + second
    assert (
        len({(row["reminder_id"], row["occurrence"]["id"]) for row in combined}) == 100
    )
    assert len(calls) == 200
    last, total = await manager.async_history(user_id="owner", limit=50, offset=24899)
    assert total == 24900 and len(last) == 1 and len(calls) == 201
    empty, total = await manager.async_history(user_id="owner", limit=50, offset=24900)
    assert total == 24900 and not empty and len(calls) == 201


async def test_history_releases_lock_before_offloading_and_uses_consistent_snapshot(
    manager,
):
    manager._reminders = {r.id: r for r in (record(i) for i in range(4))}
    started, release = asyncio.Event(), asyncio.Event()

    async def executor(fn, *args):
        assert not manager._lock.locked()
        started.set()
        await release.wait()
        return await asyncio.to_thread(fn, *args)

    manager._hass.async_add_executor_job = executor
    task = asyncio.create_task(manager.async_history(user_id="owner"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        async with asyncio.timeout(2), manager._lock:
            manager._reminders.clear()
            manager._users.clear()
    finally:
        release.set()
    page, total = await task
    assert total == 996 and len(page) == 50
    assert await manager.async_history(user_id="owner") == ([], 0)


def test_incremental_snapshot_matches_full_serialize_after_edits_prune_and_delete():
    first, second = record(0, 4), record(1, 2)
    users = {"owner": UserPreferences()}
    source = {r.id: r for r in (first, second)}
    old = prepare_storage(source, users, None)
    immutable_copy = deepcopy(old.data)
    rows = first.occurrence_history
    edited = first.updated(
        title="Edited",
        occurrence_history=(
            rows[1],
            rows[2].updated(completion_reason="new"),
            rows[-1],
        ),
    )
    changes = {edited.id: edited, second.id: second}
    snapshot = prepare_storage(changes, users, old)
    assert snapshot.data == serialize_storage(changes, users)
    assert snapshot.data["reminders"][second.id] is old.data["reminders"][second.id]
    current_rows = snapshot.data["reminders"][first.id]["occurrence_history"]
    old_rows = old.data["reminders"][first.id]["occurrence_history"]
    assert current_rows[0] is old_rows[1]
    assert current_rows[1] is not old_rows[2]
    users["owner"] = UserPreferences(history_retention_days=45)
    remaining = {edited.id: edited}
    final = prepare_storage(remaining, users, snapshot)
    assert final.data == serialize_storage(remaining, users)
    assert second.id not in final.sources
    assert old.data == immutable_copy
    assert not _is_cooldown_counter_only_update(snapshot.data, final.data)


@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
async def test_rejected_snapshot_never_becomes_cache_baseline(
    manager, monkeypatch, failure
):
    records = {r.id: r for r in (record(i, 2) for i in range(2))}
    await manager._async_persist_state(records, {})
    before = manager._committed_snapshot
    saved = deepcopy(manager._store.data)

    async def reject(data):
        assert data["reminders"]["series-000"]["title"] == "Discarded"
        raise failure()

    with monkeypatch.context() as context:
        context.setattr(manager._store, "async_save", reject)
        with pytest.raises(failure):
            await manager.async_update("series-000", title="Discarded")
    assert manager._committed_snapshot is before
    assert manager._store.data == saved
    assert (await manager.async_get("series-000")).title == "Example 000"
    await manager.async_update("series-001", title="Committed")
    assert manager._store.data == serialize_storage(manager._reminders, {})
    assert manager._store.data["reminders"]["series-000"]["title"] == "Example 000"
    assert before.data == saved
    await manager.async_delete("series-000")
    assert "series-000" not in manager._committed_snapshot.sources
    assert "series-000" not in manager._store.data["reminders"]


def test_nested_native_and_context_data_are_detached_from_cached_json():
    item = record(0, 2)
    context = {"metadata": {"values": ["saved"]}}
    config = {"trigger": "state", "entity_id": ["switch.original"]}
    occurrence = item.occurrence_history[0].updated(trigger_context=context)
    item = item.updated(occurrence_history=(occurrence,), activation_triggers=(config,))
    snapshot = prepare_storage({item.id: item}, {}, None)
    saved = deepcopy(snapshot.data)
    config["entity_id"].append("switch.changed")
    context["metadata"]["values"].append("changed")
    assert snapshot.data == saved

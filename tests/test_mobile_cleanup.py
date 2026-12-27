"""Tagged notifications follow their delivery, including across restart."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.reminders import persistent_cleanup
from custom_components.reminders.delivery import DeliveryDispatcher, NotifyProvider
from custom_components.reminders.models import DeliveryPolicy, EscalationPolicy
from custom_components.reminders.persistent_cleanup import (
    PERSISTENT_CLEANUP_COORDINATOR_DATA,
    PersistentCleanupCoordinator,
)
from tests.conftest import FakeStore
from tests.test_scheduler_reliability import DAY, MIN, REQUIRED, daily
from tests.test_scheduler_reliability import env as env

SERVICE = "notify.mobile_app_real"


@pytest.fixture
async def phones(env):
    m = env.manager
    h = m._hass
    h.data = {"reminders": m}
    h.async_create_task = lambda coro, name, **kwargs: asyncio.create_task(
        coro, name=name
    )
    h.auth = SimpleNamespace(
        async_get_user=AsyncMock(return_value=SimpleNamespace(is_admin=True))
    )
    results = SimpleNamespace(sends=[], clears=[], fail=False)

    async def call(domain, service, data, **kwargs):
        if domain != "notify":
            return
        assert kwargs["context"].user_id == "u1"
        if data["message"] == "clear_notification":
            assert service == "mobile_app_real"
            assert set(data) == {"message", "data"} and list(data["data"]) == ["tag"]
            if results.fail:
                raise TimeoutError
            results.clears.append(data["data"]["tag"])
        elif service == "mobile_app_real":
            results.sends.append(data["data"]["tag"])
        elif service == "mobile_app_fallback":
            if "data" in data:
                raise ServiceValidationError("unsupported")
        elif service == "mobile_app_missing":
            raise RuntimeError("offline")
        else:
            pytest.fail(f"unexpected service {service}")

    h.services = SimpleNamespace(has_service=lambda *args: True, async_call=call)
    m._dispatcher = DeliveryDispatcher([NotifyProvider(h)])
    store = FakeStore()

    async def drain():
        if task := results.cleanup._mobile_task:
            await task

    async def restart():
        if hasattr(results, "cleanup"):
            await results.cleanup.async_stop()
        results.cleanup = PersistentCleanupCoordinator(h, store)
        h.data[PERSISTENT_CLEANUP_COORDINATOR_DATA] = results.cleanup
        await results.cleanup.async_load()
        await results.cleanup.async_reconcile(m._reminders)
        await drain()

    results.drain = drain
    results.restart = restart
    results.store = store
    await restart()
    results.task = await m.async_create_recurring(
        user_id="u1",
        title="Test",
        recurrence=daily(),
        acknowledgement_policy=REQUIRED,
        allow_manual_completion=True,
        delivery_policy=DeliveryPolicy(
            ("phone",),
            mobile_app_services=(
                SERVICE,
                "notify.mobile_app_fallback",
                "notify.mobile_app_missing",
            ),
        ),
    )
    await env.tick(MIN)
    await drain()
    assert len(results.sends) == len(store.data["mobile"]) == 1
    assert not results.clears
    yield results
    await results.cleanup.async_stop()


@pytest.mark.parametrize("operation", ["ack", "done", "snooze", "delete", "transfer"])
async def test_clear_only_original_accepted_tag(env, phones, operation):
    m = env.manager
    task = phones.task
    await phones.restart()
    new = DeliveryPolicy(("phone",), mobile_app_services=("notify.mobile_app_new",))
    await m.async_update(task.id, delivery_policy=new)
    await phones.drain()
    assert not phones.clears
    if operation == "ack":
        await m.async_acknowledge(task.id)
    if operation == "done":
        await m.async_complete(task.id)
    if operation == "snooze":
        await m.async_snooze(task.id, duration=MIN)
    if operation == "delete":
        await m.async_delete(task.id)
    if operation == "transfer":
        await m.async_update(task.id, user_id="u2")
    await phones.drain()
    assert phones.clears == phones.sends
    assert not phones.store.data["mobile"]


async def test_failed_write_preserves_tag_and_failed_clear_retries(
    env, phones, monkeypatch
):
    m = env.manager
    with monkeypatch.context() as transient:
        transient.setattr(m._store, "async_save", AsyncMock(side_effect=OSError))
        with pytest.raises(OSError):
            await m.async_acknowledge(phones.task.id)
    await phones.restart()
    assert not phones.clears
    phones.fail = True
    await m.async_snooze(phones.task.id, duration=MIN)
    await phones.drain()
    await env.tick(2 * MIN)
    await phones.drain()
    assert len(phones.sends) == len(set(phones.sends)) == 2
    assert not phones.clears
    phones.fail = False
    await phones.restart()
    assert phones.clears == phones.sends[:1]
    await env.tick(DAY + MIN)
    await phones.drain()
    assert len(phones.sends) == 3
    await m.async_acknowledge(
        phones.task.id, occurrence_id=phones.task.current_occurrence_id
    )
    await phones.drain()
    assert phones.clears == phones.sends[:2]


async def test_no_clear_after_lost_permission(env, phones):
    env.manager._hass.auth.async_get_user.return_value.is_active = False
    await env.manager.async_delete(phones.task.id)
    await phones.drain()
    assert not phones.clears


async def test_dismissal_during_late_follow_up_clears_the_last_send(
    env, phones, monkeypatch
):
    """The second send can land after the first clear but before it returns."""
    m = env.manager
    await m.async_update(phones.task.id, escalation=EscalationPolicy(1, 5, 2))
    real_call = m._hass.services.async_call
    sending, cleared = asyncio.Event(), asyncio.Event()
    release = asyncio.Event()

    async def delayed_call(domain, service, data, **kwargs):
        if service != "mobile_app_real":
            return await real_call(domain, service, data, **kwargs)
        if data["message"] == "clear_notification":
            await real_call(domain, service, data, **kwargs)
            cleared.set()
            await release.wait()
            return
        sending.set()
        await cleared.wait()
        await real_call(domain, service, data, **kwargs)

    monkeypatch.setattr(m._hass.services, "async_call", delayed_call)
    async with asyncio.timeout(5):
        repeat = asyncio.create_task(env.tick(2 * MIN))
        try:
            await sending.wait()
            await m.async_acknowledge(phones.task.id)
            await repeat
            assert len(phones.clears) == 1
        finally:
            release.set()
        await phones.drain()
    assert len(phones.sends) == 2
    assert phones.clears == phones.sends
    assert not phones.store.data["mobile"]


async def test_delayed_clear_cannot_remove_new_owners_follow_up(
    env, phones, monkeypatch
):
    """A transfer may keep the same device but changes whose alert it is."""
    m = env.manager
    previous = phones.sends[0]
    phones.fail = True
    await m.async_update(
        phones.task.id, user_id="u2", escalation=EscalationPolicy(1, 5, 2)
    )
    await phones.drain()
    real_call = m._hass.services.async_call

    async def shared_device(domain, service, data, **kwargs):
        if kwargs["context"].user_id == "u2":
            if service == "mobile_app_real":
                phones.sends.append(data["data"]["tag"])
            return
        return await real_call(domain, service, data, **kwargs)

    monkeypatch.setattr(m._hass.services, "async_call", shared_device)
    phones.fail = False
    await env.tick(2 * MIN)
    await phones.drain()
    await phones.restart()
    assert len(phones.sends) == 2
    assert phones.clears == [previous]
    assert phones.sends[1] not in phones.clears


@pytest.mark.parametrize("outcome", ["succeed", "stopped", "unavailable"])
async def test_failed_clear_retries_without_an_unrelated_reminder_edit(
    env, phones, monkeypatch, outcome
):
    """The Companion service may still be loading at startup."""
    loop = asyncio.get_running_loop()
    schedule = loop.call_later
    timers = []
    now = 100.0

    def capture(delay, callback, *args, **kwargs):
        if delay >= 299:
            handle = Mock()
            timers.append((delay, callback, handle))
            return handle
        return schedule(delay, callback, *args, **kwargs)

    monkeypatch.setattr(persistent_cleanup, "monotonic", lambda: now)
    monkeypatch.setattr(loop, "call_later", capture)
    phones.fail = True
    await env.manager.async_delete(phones.task.id)
    await phones.drain()
    assert not phones.clears
    delay, wake_up, handle = timers[-1]
    assert delay == 300
    if outcome == "stopped":
        await phones.cleanup.async_stop()
        handle.cancel.assert_called_once()
        wake_up()
        assert phones.cleanup._mobile_task is None
        return
    if outcome == "unavailable":
        for expected in [300, 600, 1200]:
            delay, wake_up, _ = timers[-1]
            assert delay == expected
            now += delay
            wake_up()
            await phones.drain()
        assert len(timers) == 3
        assert phones.store.data["mobile"]
        return
    phones.fail = False
    now += delay
    wake_up()
    await phones.drain()
    assert phones.clears == phones.sends
    assert not phones.store.data["mobile"]
    assert len(timers) == 1

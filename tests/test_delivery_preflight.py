"""Exercise HA destination availability and delivery event boundaries."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant, State

from custom_components.reminders import delivery
from custom_components.reminders.models import DeliveryPolicy
from tests.test_delivery_provider import Services, reminder
from tests.test_delivery_results import RETRY, fail_results
from tests.test_scheduler_reliability import MIN, REQUIRED, START
from tests.test_scheduler_reliability import env as env


async def test_real_ha_skipped_destinations_and_partial_voice(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    calls = []

    async def accept(call):
        calls.append((call.domain, call.data.get("entity_id"), call.context.user_id))

    # Entity services can accept a call while silently skipping all its targets.
    hass.services.async_register("notify", "send_message", accept)
    hass.services.async_register("assist_satellite", "announce", accept)
    hass.states.async_set("notify.offline", "unavailable")
    hass.states.async_set("notify.new", "unknown")
    hass.states.async_set("notify.restored", "idle", {"restored": True})
    hass.states.async_set(
        "assist_satellite.off", "unavailable", {"supported_features": 1}
    )
    hass.states.async_set("assist_satellite.ok", "idle", {"supported_features": 1})
    hass.states.async_set(
        "assist_satellite.unsupported", "idle", {"supported_features": 0}
    )
    dispatcher = delivery.DeliveryDispatcher(
        [delivery.NotifyProvider(hass), delivery.VoiceProvider(hass)]
    )
    failed = await dispatcher.async_deliver(
        reminder(),
        DeliveryPolicy(
            ("phone", "voice"),
            notify_targets=("notify.gone", "notify.offline", "notify.restored"),
            mobile_app_services=("notify.mobile_app_removed",),
            voice_targets=(
                "assist_satellite.off",
                "assist_satellite.unsupported",
                "assist_satellite.missing",
            ),
        ),
    )
    assert not calls and not failed.succeeded
    assert failed.failed_channels == ("phone", "voice")
    assert failed.errors == (
        "phone: notify.gone: missing",
        "phone: notify.offline: unavailable",
        "phone: notify.restored: unavailable",
        "phone: notify.mobile_app_removed: missing",
        "voice: assist_satellite.off: unavailable",
        "voice: assist_satellite.unsupported: announcements unsupported",
        "voice: assist_satellite.missing: missing",
    )
    mixed = await dispatcher.async_deliver(
        reminder(),
        DeliveryPolicy(
            ("phone", "voice"),
            notify_targets=("notify.new", "notify.offline"),
            voice_targets=(
                "assist_satellite.ok",
                "assist_satellite.off",
                "assist_satellite.ok",
            ),
        ),
    )
    await hass.async_stop(force=True)
    assert mixed.succeeded == mixed.failed_channels == ("phone", "voice")
    assert mixed.errors == (
        "phone: notify.offline: unavailable",
        "voice: assist_satellite.off: unavailable",
    )
    assert sorted(calls) == [
        ("assist_satellite", ["assist_satellite.ok"], "user"),
        ("notify", ["notify.new"], "user"),
    ]


async def test_voice_playback_has_its_own_bounded_timeout(monkeypatch):
    class ServicesWithPlayback(Services):
        async def async_call(self, *args, target, **kwargs):
            if "assist_satellite.stuck" in target["entity_id"]:
                await asyncio.Event().wait()
            await asyncio.sleep(0.035)

    assert delivery.VOICE_TIMEOUT_SECONDS > delivery.DELIVERY_TIMEOUT_SECONDS
    monkeypatch.setattr(delivery, "DELIVERY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(delivery, "VOICE_TIMEOUT_SECONDS", 0.2)
    hass = SimpleNamespace(
        services=ServicesWithPlayback(),
        states={
            "assist_satellite." + name: State(
                "assist_satellite." + name, "idle", {"supported_features": 1}
            )
            for name in ("ok", "stuck")
        },
    )
    result = await delivery.DeliveryDispatcher(
        [delivery.VoiceProvider(hass)]
    ).async_deliver(
        reminder(), DeliveryPolicy(("voice",), voice_targets=tuple(hass.states))
    )
    assert result.succeeded == ("voice",)
    assert result.errors == ("voice: assist_satellite.stuck: TimeoutError",)


@pytest.mark.parametrize("succeeds", [False, True])
@pytest.mark.parametrize("unload", [False, True])
async def test_lifecycle_delivery_after_result_commit_only(
    env, monkeypatch, succeeds, unload
):
    manager = env.manager
    task = await manager.async_create(
        user_id="u1",
        title="Secret title",
        message="Secret text",
        due=START + MIN,
        acknowledgement_policy=REQUIRED,
    )
    env.dispatcher.succeeds = succeeds
    fail_results(monkeypatch, manager, task.id)
    with pytest.raises(OSError):
        await env.tick(MIN)
    assert not env.events
    if unload:
        await manager.async_unload()
    else:
        await env.tick(MIN + RETRY)
        await env.tick(2 * MIN)
    assert len(env.dispatcher.calls) == len(env.events) == 1
    event = env.events[0]
    assert event["action"] == ("delivered" if succeeds else "failed")
    assert event["occurrence_id"] == task.current_occurrence_id
    assert event["occurrence_status"] == (
        "awaiting_acknowledgement" if succeeds else "failed"
    )
    assert "Secret" not in json.dumps(event)
    assert task.occurrence_history[0].notification_action_token not in json.dumps(event)
    assert not set(event["delivery"]) - {
        "succeeded_channels",
        "failed_channels",
        "suppressed_channels",
        "repeat_attempt",
    }

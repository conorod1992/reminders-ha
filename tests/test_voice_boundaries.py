"""Voice tool identity, private data minimisation and projected series dates."""

import json
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError

from custom_components.reminders import conversation as voice
from custom_components.reminders import voice_access
from custom_components.reminders.config_flow import SatelliteOptionsFlow
from custom_components.reminders.const import SATELLITE_OWNERS
from custom_components.reminders.recurrence import RecurrenceFrequency, RecurrenceRule
from tests.test_conversation_tools import Auth, context
from tests.test_conversation_tools import runtime as runtime
from tests.test_scheduler_reliability import DAY, MIN, REQUIRED, START, daily
from tests.test_scheduler_reliability import env as env


def satellite(user_id=None):
    return replace(
        context("ignored"),
        context=Context(user_id=user_id),
        assistant="conversation",
        device_id="kitchen",
    )


@pytest.fixture
async def assigned(runtime, monkeypatch):
    hass, m = runtime
    for user in hass.auth.users.values():
        user.is_active = True
        user.system_generated = False
        user.name = user.id
    hass.auth.async_get_users = AsyncMock(return_value=list(hass.auth.users.values()))
    entry = SimpleNamespace(options={SATELLITE_OWNERS: {"kitchen": "admin"}})
    hass.config_entries = SimpleNamespace(async_entries=lambda *a, **kw: [entry])
    entity = SimpleNamespace(
        domain="assist_satellite",
        device_id="kitchen",
        entity_id="assist_satellite.kitchen",
        name="Kitchen",
        disabled_by=None,
    )
    monkeypatch.setattr(
        voice_access.er, "async_get", lambda h: SimpleNamespace(entities={"k": entity})
    )
    return SimpleNamespace(hass=hass, m=m, entry=entry, entity=entity)


async def test_assignment_options_add_remove_validate(assigned, monkeypatch):
    monkeypatch.setattr(
        SatelliteOptionsFlow, "config_entry", property(lambda self: assigned.entry)
    )
    flow = SatelliteOptionsFlow()
    flow.hass = assigned.hass
    flow.context = {}
    data = {"device_id": "kitchen", "user_id": "u1"}
    form = await flow.async_step_init()
    assert form["data_schema"](data) == data
    assigned.entry.options[SATELLITE_OWNERS]["elsewhere"] = "u2"
    assert (await flow.async_step_init(data))["data"][SATELLITE_OWNERS] == {
        "kitchen": "u1",
        "elsewhere": "u2",
    }
    assert (await flow.async_step_init({**data, "user_id": "remove"}))["data"][
        SATELLITE_OWNERS
    ] == {"elsewhere": "u2"}
    assigned.entity.disabled_by = "user"
    assert (await flow.async_step_init(data))["errors"] == {
        "base": "unavailable_assignment"
    }


async def test_userless_satellite_is_never_an_admin(assigned):
    h = assigned.hass
    ctx = satellite()
    tools = {item.name: item for item in voice._tools()}
    created = await tools["create_reminder"].async_call(
        h, SimpleNamespace(tool_args={"title": "Satellite", "delay_minutes": 8}), ctx
    )
    row = await assigned.m.async_get(created["reminder"]["id"])
    assert row.user_id == "admin"
    assert len(json.dumps(created)) < 480
    assert (await voice._list(h, {"limit": 20}, ctx))["total"] == 1
    assert (await voice._list(h, {"limit": 20}, satellite("u1")))["total"] == 2
    with pytest.raises(HomeAssistantError):
        await voice._list(h, {"user_id": "u2", "limit": 20}, ctx)
    with pytest.raises(HomeAssistantError):
        await voice._delete(
            h, {"reminder_id": (await assigned.m.async_list(user_id="u2"))[0].id}, ctx
        )
    with pytest.raises(HomeAssistantError):
        await voice._update(
            h,
            {"reminder_id": row.id, "mobile_app_services": ["notify.mobile_app_other"]},
            ctx,
        )


@pytest.mark.parametrize(
    "reason",
    [
        "unassigned",
        "disabled",
        "system",
        "removed",
        "other",
        "unknown",
        "inactive_login",
    ],
)
async def test_no_satellite_fallback_for_untrusted_contexts(assigned, reason):
    ctx = satellite()
    if reason == "unassigned":
        assigned.entry.options.clear()
    elif reason == "disabled":
        assigned.hass.auth.users["admin"].is_active = False
    elif reason == "system":
        assigned.hass.auth.users["admin"].system_generated = True
    elif reason == "removed":
        assigned.entity.disabled_by = "user"
    elif reason == "other":
        ctx = replace(ctx, assistant="other")
    elif reason == "unknown":
        ctx = satellite("unknown")
    else:
        assigned.hass.auth.users["u1"].is_active = False
        ctx = satellite("u1")
    with pytest.raises(HomeAssistantError):
        await voice._list(assigned.hass, {"limit": 20}, ctx)


async def test_partial_matches_suggest_without_authorizing_mutation(runtime):
    hass, m = runtime
    t = await m.async_create(user_id="u1", title="Take my pills", due=START)
    await m.async_create(user_id="u2", title="Secret Pills", due=START)
    result = await voice._delete(hass, {"title": "PILLS"}, context("u1"))
    assert result["needs_disambiguation"]
    assert [row["id"] for row in result["candidates"]] == [t.id]
    assert (await m.async_get(t.id)).title == "Take my pills"


@pytest.fixture
def local(env):
    h = env.manager._hass
    h.auth = Auth()
    h.data = {"reminders": env.manager}
    h.config = SimpleNamespace(time_zone="UTC")
    return h


async def test_project_before_paging_and_preserve_due(env, local):
    m = env.manager
    await m.async_create_recurring(user_id="u1", title="Ended", recurrence=daily(1))
    task = await m.async_create_recurring(
        user_id="u1", title="Daily", recurrence=daily(2)
    )
    await m.async_create(user_id="u1", title="One", due=START + DAY)
    args = {
        "limit": 1,
        "due_after": (START + DAY).isoformat(),
        "due_before": (START + DAY + MIN).isoformat(),
    }
    result = await voice._list(local, args, context("u1"))
    assert result["total"] == 2 and result["reminders"][0]["title"] == "One"
    forecast = (await voice._list(local, {**args, "offset": 1}, context("u1")))[
        "reminders"
    ][0]
    assert forecast["forecast"] and forecast["due"] == (START + DAY + MIN).isoformat()
    assert await m.async_get(task.id) == task
    assert not env.dispatcher.calls
    await m.async_snooze(task.id, duration=2 * DAY)
    assert (await voice._list(local, args, context("u1")))["total"] == 1


async def test_voice_spring_forward_forecast(env, local):
    rule = RecurrenceRule(
        RecurrenceFrequency.DAILY, 1, "Europe/Dublin", datetime(2026, 3, 28, 8)
    )
    await env.manager.async_create_recurring(
        user_id="u1", title="Breakfast", recurrence=rule
    )
    args = {
        "limit": 1,
        "due_after": "2026-03-29T00:00:00Z",
        "due_before": "2026-03-29T23:59:59Z",
    }
    result = await voice._list(local, args, context("u1"))
    assert result["reminders"][0]["due"] == "2026-03-29T07:00:00+00:00"


async def test_all_voice_outputs_exclude_action_tokens(env, local):
    m = env.manager
    for i in range(20):
        task = await m.async_create(
            user_id="u1",
            title=f"Task {i}",
            due=START + MIN,
            acknowledgement_policy=REQUIRED,
        )
    await env.tick(MIN)
    args = {"reminder_id": task.id}
    ctx = context("u1")
    page = await voice._list(local, {"limit": 20}, ctx)
    assert len(page["reminders"]) == 20 and len(json.dumps(page)) < 4800
    results = [
        page,
        await voice._get(local, args, ctx),
        await voice._update(local, {**args, "new_title": "Renamed"}, ctx),
        await voice._acknowledge(local, args, ctx),
        await voice._history(local, {"limit": 20}, ctx),
    ]
    data = json.dumps(results)
    assert "notification_action_token" not in data and "trigger_context" not in data
    assert task.occurrence_history[0].notification_action_token not in data

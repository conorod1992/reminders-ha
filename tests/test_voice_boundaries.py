"""Voice tool identity, private data minimisation and projected series dates."""

import asyncio
import json
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError

from custom_components.reminders import conversation as voice
from custom_components.reminders import voice_access, websocket_registration
from custom_components.reminders.config_flow import SatelliteOptionsFlow
from custom_components.reminders.const import SATELLITE_OWNERS
from custom_components.reminders.manager import ReminderValidationError
from custom_components.reminders.recurrence import RecurrenceFrequency, RecurrenceRule
from tests.test_conversation_tools import Auth, context
from tests.test_conversation_tools import runtime as runtime
from tests.test_scheduler_reliability import DAY, MIN, REQUIRED, START, daily
from tests.test_scheduler_reliability import env as env
from tests.test_trigger_boundaries import EVERY, NAMED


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


async def test_confirm_and_list_snooze_separately_from_the_next_series_date(env, local):
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1", title="Daily", recurrence=daily()
    )
    await env.tick(MIN)
    # A different reminder falls between the retry and tomorrow's regular alert.
    await m.async_create(user_id="u1", title="Later", due=START + 20 * MIN)
    ctx = context("u1")
    args = {"reminder_id": task.id}
    reply = await voice._snooze(local, {**args, "minutes": 10}, ctx)
    retry = START + 11 * MIN
    regular = START + DAY + MIN
    assert reply["snoozed_until"] == retry.isoformat()
    assert reply["reminder"]["due"] == regular.isoformat()
    details = (await voice._get(local, args, ctx))["reminder"]
    assert details["next_snooze_due"] == retry.isoformat()
    assert "notification_action_token" not in json.dumps([reply, details])
    for filters in ({}, {"due_before": retry.isoformat()}):
        result = await voice._list(local, {"limit": 1, **filters}, ctx)
        first = result["reminders"][0]
        assert first["id"] == task.id and first["due"] == retry.isoformat()
        assert "forecast" not in first
    tomorrow = await voice._list(
        local, {"limit": 1, "due_after": regular.isoformat()}, ctx
    )
    assert tomorrow["reminders"][0]["due"] == regular.isoformat()
    assert "forecast" not in tomorrow["reminders"][0]
    assert "next_snooze_due" not in tomorrow["reminders"][0]
    for after, before in [(None, None), (None, retry), (regular, regular)]:
        page, _ = await websocket_registration._upcoming_page(
            local,
            user_id="u1",
            query=None,
            source=None,
            source_id=None,
            due_after=after,
            due_before=before,
            limit=1,
            offset=0,
        )
        assert page[0].id == task.id
    row = websocket_registration._serialize_summary(page[0], {})
    assert row["next_snooze_due"] == retry.isoformat()
    assert row["due"] == regular.isoformat() and not row["occurrence_history"]
    await env.tick(11 * MIN)
    after_retry = (await voice._get(local, args, ctx))["reminder"]
    assert "next_snooze_due" not in after_retry
    assert "next_snooze_due" not in websocket_registration._serialize_summary(
        await m.async_get(task.id), {}
    )


async def test_confirm_selected_snooze_even_with_an_earlier_retry_pending(env, local):
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1", title="Daily", recurrence=daily(), acknowledgement_policy=REQUIRED
    )
    await env.tick(MIN)
    await env.tick(DAY + MIN)
    ctx = context("u1")
    for minutes, row in zip(
        (10, 20), (await m.async_get(task.id)).occurrence_history[:2], strict=True
    ):
        reply = await voice._snooze(
            local,
            {"reminder_id": task.id, "occurrence_id": row.id, "minutes": minutes},
            ctx,
        )
        assert reply["snoozed_until"] == (env.clock.now + minutes * MIN).isoformat()
        assert (
            reply["reminder"]["next_snooze_due"]
            == (env.clock.now + 10 * MIN).isoformat()
        )
    second = (env.clock.now + 20 * MIN).isoformat()
    result = await voice._list(
        local, {"due_after": second, "due_before": second, "limit": 1}, ctx
    )
    assert result["reminders"][0]["next_snooze_due"] == second
    assert "forecast" not in result["reminders"][0]
    await m.async_pause(task.id)
    assert (
        "next_snooze_due"
        not in (await voice._get(local, {"reminder_id": task.id}, ctx))["reminder"]
    )


async def test_voice_wait_for_trigger_does_not_confirm_a_timed_retry(env, local):
    m = env.manager
    task = await m.async_create_triggered(user_id="u1", title="Parcel", trigger=NAMED)
    await m.async_fire_named_trigger("job", user_id="u1")
    reply = await voice._snooze(
        local, {"reminder_id": task.id, "wait_for_next_trigger": True}, context("u1")
    )
    assert "snoozed_until" not in reply and "next_snooze_due" not in reply["reminder"]
    muted = await voice._snooze(
        local, {"reminder_id": task.id, "minutes": 10}, context("u1")
    )
    assert "snoozed_until" not in muted and muted["reminder"]["due"] is None
    assert muted["reminder"]["triggers_muted_until"] == (START + 10 * MIN).isoformat()


async def test_done_during_a_snooze_cannot_consume_the_following_date(env, local):
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1", title="Daily", recurrence=daily(), allow_manual_completion=True
    )
    await env.tick(MIN)
    ctx = context("u1")
    args = {"reminder_id": task.id}
    await voice._snooze(local, {**args, "minutes": 10}, ctx)
    before = await m.async_get(task.id)
    result = await voice._complete(local, args, ctx)
    assert result["occurrence"]["id"] == task.current_occurrence_id
    assert (
        await m.async_get(task.id)
    ).current_occurrence_id == before.current_occurrence_id
    await env.tick(11 * MIN)
    assert len(env.dispatcher.calls) == 1
    await env.tick(DAY + MIN)
    assert len(env.dispatcher.calls) == 2


async def test_retry_after_a_limited_series_ends_is_still_upcoming(env, local):
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1", title="Daily", recurrence=daily(2)
    )
    await env.tick(MIN)
    await m.async_snooze(task.id, duration=2 * DAY)
    await env.tick(DAY + MIN)
    page = await voice._list(local, {"limit": 1}, context("u1"))
    assert page["total"] == 1
    assert page["reminders"][0]["due"] == (START + 2 * DAY + MIN).isoformat()
    tasks, total = await websocket_registration._upcoming_page(
        local,
        user_id="u1",
        query=None,
        source=None,
        source_id=None,
        due_after=None,
        due_before=None,
        limit=1,
        offset=0,
    )
    assert total == 1 and tasks[0].id == task.id
    await env.tick(2 * DAY + MIN)
    assert len(env.dispatcher.calls) == 3
    assert (await voice._list(local, {"limit": 1}, context("u1")))["total"] == 0


async def test_done_while_retry_is_sending_cannot_complete_tomorrow(
    env, local, monkeypatch
):
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1", title="Timed", recurrence=daily(), allow_manual_completion=True
    )
    await env.tick(MIN)
    await m.async_snooze(task.id, duration=10 * MIN)
    entered, release = asyncio.Event(), asyncio.Event()
    deliver = env.dispatcher.async_deliver

    async def slow(*args, **kwargs):
        entered.set()
        await release.wait()
        return await deliver(*args, **kwargs)

    monkeypatch.setattr(env.dispatcher, "async_deliver", slow)
    sending = asyncio.create_task(env.tick(11 * MIN))
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        reply = await voice._complete(local, {"reminder_id": task.id}, context("u1"))
        assert reply["occurrence"]["id"] == task.current_occurrence_id
    finally:
        release.set()
        await sending
    saved = await m.async_get(task.id)
    assert (
        saved.due == START + DAY + MIN
        and saved.occurrence_history[0].status == "completed"
    )


async def test_manual_trigger_retry_can_finish_before_redelivery(env, local):
    m = env.manager
    task = await m.async_create_triggered(
        user_id="u1",
        title="Parcel",
        trigger=NAMED,
        repeat_policy=EVERY,
        allow_manual_completion=True,
    )
    await m.async_fire_named_trigger("job", user_id="u1")
    ctx = context("u1")
    args = {"reminder_id": task.id}
    reply = await voice._snooze(local, {**args, "minutes": 10}, ctx)
    row = reply["reminder"]["snoozed_occurrences"][0]
    assert row["due"] == reply["snoozed_until"]
    await voice._complete(local, {**args, "occurrence_id": row["id"]}, ctx)
    saved = await m.async_get(task.id)
    assert saved.due is saved.snoozed_until is None
    await env.tick(10 * MIN)
    assert len(env.dispatcher.calls) == 1
    await m.async_fire_named_trigger("job", user_id="u1")
    assert len(env.dispatcher.calls) == 2


async def test_ambiguous_snoozes_require_an_explicit_done_target(env, local):
    m = env.manager
    task = await m.async_create_recurring(
        user_id="u1",
        title="Daily",
        recurrence=daily(),
        acknowledgement_policy=REQUIRED,
        allow_manual_completion=True,
    )
    await env.tick(MIN)
    await env.tick(DAY + MIN)
    for row in (await m.async_get(task.id)).occurrence_history[:2]:
        await m.async_snooze(task.id, occurrence_id=row.id, duration=MIN)
    ctx = context("u1")
    args = {"reminder_id": task.id}
    with pytest.raises(ReminderValidationError, match="occurrence_id"):
        await voice._complete(local, args, ctx)
    retries = (await voice._get(local, args, ctx))["reminder"]["snoozed_occurrences"]
    assert len(retries) == 2
    await voice._complete(local, {**args, "occurrence_id": retries[1]["id"]}, ctx)
    saved = await m.async_get(task.id)
    assert saved.due == START + 2 * DAY + MIN
    assert [row.id for row in saved.pending_snoozes] == [retries[0]["id"]]

"""Rules and observations must belong to the same snapshot as the stored JSON."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from custom_components.reminders import (
    native_automation,
    native_crud,
    native_scheduled_crud,
)
from custom_components.reminders.manager import ReminderValidationError
from custom_components.reminders.models import Reminder, TriggerDurationWait
from custom_components.reminders.storage import serialize_storage
from tests.test_native_rules import _manager, _timed_reminder


@pytest.mark.parametrize("operation", ["create", "edit", "trigger", "rearm", "set"])
async def test_rules_cannot_change_during_or_after_validation(monkeypatch, operation):
    manager, _ = _manager(monkeypatch)
    due = datetime.now(UTC) + timedelta(days=1)
    trigger = {"trigger": "state", "entity_id": ["switch.original"], "to": "on"}
    rules = [trigger]
    expected = deepcopy(rules)

    async def validate(_hass, configs):
        if configs and configs[0] == expected[0]:
            trigger["entity_id"].append("switch.during_validation")
        return []

    for module in (native_automation, native_crud, native_scheduled_crud):
        monkeypatch.setattr(module, "async_validate_native_triggers", validate)
        if hasattr(module, "async_validate_native_conditions"):
            monkeypatch.setattr(module, "async_validate_native_conditions", AsyncMock())
    if operation in ("trigger", "rearm"):
        reminder = await native_crud.async_create_native_triggered(
            manager,
            title="Example",
            user_id="user",
            activation_triggers=rules
            if operation == "trigger"
            else [{"trigger": "time"}],
        )
        if operation == "rearm":
            reminder = await native_crud.async_update_native_triggered(
                manager, reminder.id, activation_triggers=rules
            )
        field = "activation_triggers"
    else:
        reminder = await manager.async_create(
            title="Example",
            user_id="user",
            due=due,
            delivery_triggers=tuple(rules) if operation == "create" else (),
        )
        if operation == "edit":
            reminder = await native_scheduled_crud.async_update_native_scheduled(
                manager,
                reminder.id,
                delivery_triggers=rules,
                delivery_conditions=[],
                completion_triggers=[],
            )
        elif operation == "set":
            reminder = await manager.async_set_native_rules(
                reminder.id, delivery_triggers=rules
            )
        field = "delivery_triggers"

    assert "switch.during_validation" in trigger["entity_id"]
    trigger["entity_id"].append("switch.after_validation")
    assert list(getattr(reminder, field)) == expected
    assert manager._store.data["reminders"][reminder.id][field] == expected
    await manager.async_create(user_id="user", title="Other", due=due)
    assert manager._store.data == serialize_storage(manager._reminders, manager._users)


async def test_non_finite_native_values_fail_before_writing(monkeypatch):
    manager, _ = _manager(monkeypatch)
    monkeypatch.setattr(native_crud, "async_validate_native_triggers", AsyncMock())
    with pytest.raises(ReminderValidationError, match="JSON"):
        await native_crud.async_create_native_triggered(
            manager,
            title="Example",
            user_id="user",
            activation_triggers=[{"trigger": "numeric_state", "above": float("nan")}],
        )
    assert not manager._store.saved


@pytest.mark.parametrize("role", ["trigger", "condition"])
async def test_ha_validator_cannot_mutate_saved_rule_inputs(monkeypatch, role):
    configs = ({role: "state", "entity_id": ["switch.original"]},)

    def normalize(raw):
        raw[0]["entity_id"].append("switch.expanded")
        return raw

    if role == "trigger":
        monkeypatch.setattr(native_automation.cv, "TRIGGER_SCHEMA", normalize)
        validate = native_automation.async_validate_native_triggers
        helper = native_automation.trigger_helper
        target = "async_validate_trigger_config"
    else:
        monkeypatch.setattr(native_automation.cv, "CONDITIONS_SCHEMA", normalize)
        validate = native_automation.async_validate_native_conditions
        helper = native_automation.condition_helper
        target = "async_validate_conditions_config"
    monkeypatch.setattr(helper, target, AsyncMock(side_effect=lambda _, rules: rules))
    validated = await validate(None, configs)
    assert "switch.expanded" in validated[0]["entity_id"]
    assert configs[0]["entity_id"] == ["switch.original"]


def test_reloading_detaches_nested_rules_context_and_observations():
    now = datetime.now(UTC)
    source = _timed_reminder(
        now,
        delivery_triggers=({"trigger": "state", "entity_id": ["switch.one"]},),
        trigger_duration_waits=(
            TriggerDurationWait("deliver_when", now, "state", {"a": {"b": 1}}, [1]),
        ),
    )
    row = source.occurrence_history[0].updated(trigger_context={"a": {"b": 2}})
    snapshot = source.updated(occurrence_history=(row,)).to_dict()
    expected = deepcopy(snapshot)
    loaded = Reminder.from_dict(snapshot)
    snapshot["delivery_triggers"][0]["entity_id"].clear()
    snapshot["trigger_duration_waits"][0]["context"]["a"].clear()
    snapshot["trigger_duration_waits"][0]["observed_value"].clear()
    snapshot["occurrence_history"][0]["trigger_context"]["a"].clear()
    assert loaded.to_dict() == expected

"""Register Reminders WebSocket handlers with compact, view-aware listing."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.components.websocket_api import async_register_command
from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.components.websocket_api.decorators import (
    async_response,
    websocket_command,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .authorization import async_resolve_list_user
from .const import DOMAIN
from .models import ActivationType, OccurrenceStatus, Reminder, ReminderStatus
from .native_websocket import NATIVE_WEBSOCKET_HANDLERS
from .services import _parse_datetime
from .validation import vol
from .websocket_api import (
    _api_errors,
    _manager,
    _user_names,
    websocket_acknowledge,
    websocket_complete,
    websocket_create,
    websocket_create_recurring,
    websocket_create_triggered,
    websocket_delete,
    websocket_external_action,
    websocket_fire_trigger,
    websocket_get,
    websocket_get_preferences,
    websocket_history,
    websocket_pause,
    websocket_preview_recurrence,
    websocket_resume,
    websocket_set_preferences,
    websocket_skip_next,
    websocket_snooze,
    websocket_subscribe,
    websocket_test_delivery,
    websocket_update,
    websocket_users,
)

COMMAND_PREFIX = f"{DOMAIN}/"


def _attention_reason(reminder: Reminder) -> str | None:
    """Return why a reminder currently needs user attention, if it does."""
    if reminder.status is ReminderStatus.FAILED:
        return "delivery_failed"
    if reminder.status is ReminderStatus.AWAITING_ACKNOWLEDGEMENT or any(
        item.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
        for item in reminder.occurrence_history
    ):
        return "awaiting_acknowledgement"
    if (reminder.allow_manual_completion or reminder.external_actions) and (
        reminder.status is ReminderStatus.DELIVERED
        or any(
            item.status is OccurrenceStatus.DELIVERED
            for item in reminder.occurrence_history
        )
    ):
        return "action_available"
    if reminder.last_occurrence_status is ReminderStatus.FAILED:
        return "recent_delivery_failed"
    return None


def _serialize_summary(reminder: Reminder, names: dict[str, str]) -> dict[str, Any]:
    """Serialize a list row without embedding unrelated retained history."""
    result = reminder.updated(occurrence_history=()).to_dict()
    result["occurrence_history"] = [
        item.to_dict()
        for item in reminder.occurrence_history
        if item.status is OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT
        or item.quiet_hold
        or (
            item.status is OccurrenceStatus.WAITING_FOR_CONTEXT
            and item.id == reminder.current_occurrence_id
            and reminder.status is ReminderStatus.WAITING_FOR_CONTEXT
        )
        or (
            item.status is OccurrenceStatus.DELIVERED
            and (
                reminder.allow_manual_completion
                or reminder.external_actions
                or (
                    reminder.activation_type is ActivationType.TRIGGER
                    and reminder.current_occurrence_id == item.id
                )
            )
        )
        or (
            item.status is OccurrenceStatus.SCHEDULED
            and item.id == reminder.current_occurrence_id
            and (reminder.allow_manual_completion or item.snoozed)
            and reminder.activation_type is ActivationType.TIME
            and reminder.status is ReminderStatus.PENDING
            and not reminder.paused
        )
    ]
    attention_reason = _attention_reason(reminder)
    if attention_reason is not None:
        result["attention_reason"] = attention_reason
    if reminder.user_id in names:
        result["owner_name"] = names[reminder.user_id]
    return result


async def _filtered_page(
    hass: HomeAssistant,
    *,
    user_id: str | None,
    query: str | None,
    due_after: Any,
    due_before: Any,
    source: str | None,
    source_id: str | None,
    limit: int,
    offset: int,
    predicate: Callable[[Reminder], bool],
    recurring: bool | None = None,
    activation_type: ActivationType | None = None,
    statuses: set[ReminderStatus] | None = None,
) -> tuple[list[Reminder], int]:
    """Apply a derived predicate before paging and report its exact total."""
    manager = _manager(hass)
    # Filter, sort and count under the manager's existing list lock once.
    # Repeated 1000-item scans re-sorted the same population on every page.
    return await manager.async_list_page(
        user_id=user_id,
        due_after=due_after,
        due_before=due_before,
        query=query,
        recurring=recurring,
        activation_type=activation_type,
        statuses=statuses,
        source=source,
        source_id=source_id,
        limit=limit,
        offset=offset,
        predicate=predicate,
    )


async def _failed_page(
    hass: HomeAssistant,
    *,
    user_id: str | None,
    query: str | None,
    due_after: Any,
    due_before: Any,
    source: str | None,
    source_id: str | None,
    limit: int,
    offset: int,
) -> tuple[list[Reminder], int]:
    """Filter failed reminders before applying the caller's page bounds."""
    return await _filtered_page(
        hass,
        user_id=user_id,
        query=query,
        due_after=due_after,
        due_before=due_before,
        source=source,
        source_id=source_id,
        limit=limit,
        offset=offset,
        predicate=lambda item: (
            item.status is ReminderStatus.FAILED
            or item.last_occurrence_status is ReminderStatus.FAILED
        ),
    )


async def _attention_page(
    hass: HomeAssistant,
    *,
    user_id: str | None,
    query: str | None,
    due_after: Any,
    due_before: Any,
    source: str | None,
    source_id: str | None,
    limit: int,
    offset: int,
) -> tuple[list[Reminder], int]:
    """Filter actionable/problem reminders before applying page bounds."""
    return await _filtered_page(
        hass,
        user_id=user_id,
        query=query,
        due_after=due_after,
        due_before=due_before,
        source=source,
        source_id=source_id,
        limit=limit,
        offset=offset,
        predicate=lambda item: (
            _attention_reason(item) is not None
            or bool(
                getattr(_manager(hass), "native_failure_roles", lambda _id: ())(item.id)
            )
        ),
    )


async def _upcoming_page(
    hass: HomeAssistant,
    *,
    user_id: str | None,
    query: str | None,
    due_after: Any,
    due_before: Any,
    source: str | None,
    source_id: str | None,
    limit: int,
    offset: int,
) -> tuple[list[Reminder], int]:
    """Filter the visible Upcoming set before applying page bounds."""
    return await _filtered_page(
        hass,
        user_id=user_id,
        query=query,
        due_after=due_after,
        due_before=due_before,
        source=source,
        source_id=source_id,
        limit=limit,
        offset=offset,
        activation_type=ActivationType.TIME,
        statuses={
            ReminderStatus.PENDING,
            ReminderStatus.WAITING_FOR_CONTEXT,
            ReminderStatus.AWAITING_ACKNOWLEDGEMENT,
            ReminderStatus.DELIVERED,
        },
        predicate=lambda item: (
            item.status is not ReminderStatus.DELIVERED
            or item.allow_manual_completion
            or bool(item.external_actions)
        ),
    )


@websocket_command(
    {
        vol.Required("type"): f"{COMMAND_PREFIX}list",
        vol.Optional("scope", default="mine"): vol.In(("mine", "all", "user")),
        vol.Optional("user_id"): cv.string,
        vol.Optional("view", default="upcoming"): vol.In(
            (
                "attention",
                "upcoming",
                "recurring",
                "triggered",
                "waiting_for_trigger",
                "expired",
                "failed",
                "all",
            )
        ),
        vol.Optional("due_after"): cv.string,
        vol.Optional("due_before"): cv.string,
        vol.Optional("query"): cv.string,
        vol.Optional("source"): vol.All(cv.string, vol.Length(min=1, max=128)),
        vol.Optional("source_id"): vol.All(cv.string, vol.Length(min=1, max=255)),
        vol.Optional("limit", default=500): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=1000)
        ),
        vol.Optional("offset", default=0): vol.All(vol.Coerce(int), vol.Range(min=0)),
    }
)
@async_response
@_api_errors
async def websocket_list(
    hass: HomeAssistant, connection: ActiveConnection, msg: dict[str, Any]
) -> None:
    """List authorized reminders with filtering applied before pagination."""
    scope = msg["scope"]
    if scope == "user" and "user_id" not in msg:
        raise HomeAssistantError("user_id is required for user scope")
    user_id = await async_resolve_list_user(
        hass,
        connection.user,
        msg.get("user_id") if scope == "user" else None,
        all_users=scope == "all",
    )
    due_after = _parse_datetime(hass, msg["due_after"]) if "due_after" in msg else None
    due_before = (
        _parse_datetime(hass, msg["due_before"]) if "due_before" in msg else None
    )
    manager = _manager(hass)
    view = msg["view"]
    if view == "failed":
        reminders, total = await _failed_page(
            hass,
            user_id=user_id,
            query=msg.get("query"),
            due_after=due_after,
            due_before=due_before,
            source=msg.get("source"),
            source_id=msg.get("source_id"),
            limit=msg["limit"],
            offset=msg["offset"],
        )
    elif view == "attention":
        reminders, total = await _attention_page(
            hass,
            user_id=user_id,
            query=msg.get("query"),
            due_after=due_after,
            due_before=due_before,
            source=msg.get("source"),
            source_id=msg.get("source_id"),
            limit=msg["limit"],
            offset=msg["offset"],
        )
    elif view == "upcoming":
        reminders, total = await _upcoming_page(
            hass,
            user_id=user_id,
            query=msg.get("query"),
            due_after=due_after,
            due_before=due_before,
            source=msg.get("source"),
            source_id=msg.get("source_id"),
            limit=msg["limit"],
            offset=msg["offset"],
        )
    else:
        statuses: set[ReminderStatus] | None = None
        activation_type = None
        recurring = None
        if view == "recurring":
            recurring = True
        elif view == "triggered":
            activation_type = ActivationType.TRIGGER
        elif view == "waiting_for_trigger":
            statuses = {ReminderStatus.WAITING_FOR_TRIGGER}
        elif view == "expired":
            statuses = {ReminderStatus.EXPIRED}
        reminders, total = await manager.async_list_page(
            user_id=user_id,
            due_after=due_after,
            due_before=due_before,
            query=msg.get("query"),
            recurring=recurring,
            activation_type=activation_type,
            statuses=statuses,
            source=msg.get("source"),
            source_id=msg.get("source_id"),
            limit=msg["limit"],
            offset=msg["offset"],
        )
    names = (
        await _user_names(hass) if connection.user.is_admin and scope != "mine" else {}
    )
    health = getattr(manager, "native_failure_roles", None)
    summaries = []
    for item in reminders:
        summary = _serialize_summary(item, names)
        if callable(health):
            roles = health(item.id)
            if roles:
                summary["native_trigger_failure_roles"] = list(roles)
                summary.setdefault("attention_reason", "automation_unavailable")
        summaries.append(summary)
    connection.send_result(
        msg["id"],
        {"reminders": summaries, "total": total},
    )


@callback
def async_register_websocket_api(hass: HomeAssistant) -> None:
    """Register integration-global command handlers exactly once."""
    for handler in (
        websocket_list,
        websocket_get,
        websocket_create,
        websocket_create_recurring,
        websocket_create_triggered,
        websocket_fire_trigger,
        websocket_update,
        websocket_delete,
        websocket_pause,
        websocket_resume,
        websocket_skip_next,
        websocket_snooze,
        websocket_acknowledge,
        websocket_complete,
        websocket_external_action,
        websocket_history,
        websocket_preview_recurrence,
        websocket_get_preferences,
        websocket_set_preferences,
        websocket_test_delivery,
        websocket_users,
        websocket_subscribe,
        *NATIVE_WEBSOCKET_HANDLERS,
    ):
        async_register_command(hass, handler)

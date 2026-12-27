"""Track only tagged Companion App deliveries accepted by Home Assistant."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from homeassistant.core import Context, HomeAssistant

from .models import OccurrenceStatus, Reminder
from .permissions import async_user_is_admin

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MobileReceipt:
    """A specific accepted send. Never infer recipients from current preferences."""

    reminder_id: str
    occurrence_id: str
    generation: int
    owner: str
    service: str

    @property
    def tag(self) -> str:
        # A snoozed historical occurrence keeps its ID. Give the new alert a
        # different tag so a delayed clear cannot remove its replacement.
        suffix = f"_{self.generation}" if self.generation else ""
        return f"reminders_{self.reminder_id}_{self.occurrence_id}{suffix}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Any) -> MobileReceipt | None:
        if (
            not isinstance(raw, dict)
            or not all(
                isinstance(raw.get(key), str) and raw[key]
                for key in ("reminder_id", "occurrence_id", "owner", "service")
            )
            or not isinstance(raw.get("generation"), int)
            or raw["generation"] < 0
        ):
            return None
        if not re.fullmatch("mobile_app_[a-z0-9_]+", raw["service"]):
            return None
        return cls(
            raw["reminder_id"],
            raw["occurrence_id"],
            raw["generation"],
            raw["owner"],
            raw["service"],
        )

    def resolved(self, reminders: Mapping[str, Reminder]) -> bool:
        reminder = reminders.get(self.reminder_id)
        if reminder is None or reminder.user_id != self.owner:
            return True
        item = next(
            (
                o
                for o in reversed(reminder.occurrence_history)
                if o.id == self.occurrence_id
            ),
            None,
        )
        return (
            item is None
            or item.redelivery_count != self.generation
            or (
                item.status
                not in {
                    OccurrenceStatus.DELIVERED,
                    OccurrenceStatus.DELIVERING,
                    OccurrenceStatus.AWAITING_ACKNOWLEDGEMENT,
                }
                and not item.retry_delivery
            )
        )

    async def async_clear(self, hass: HomeAssistant) -> bool:
        """A missing service or temporary error can be retried on reconciliation."""
        try:
            async with asyncio.timeout(10):
                if not await async_user_is_admin(hass, self.owner):
                    # An account that lost permission can no longer target devices.
                    return True
                if not hass.services.has_service("notify", self.service):
                    return False
                await hass.services.async_call(
                    "notify",
                    self.service,
                    {"message": "clear_notification", "data": {"tag": self.tag}},
                    blocking=True,
                    context=Context(user_id=self.owner),
                )
        except Exception as err:
            _LOGGER.warning(
                "Unable to clear a Reminders mobile notification (%s)",
                type(err).__name__,
            )
            return False
        return True

"""Owner-scoped fallback for Assist conversations without a user."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm

from .const import DOMAIN, SATELLITE_OWNERS


@dataclass(frozen=True, slots=True)
class SatelliteActor:
    """A device never inherits cross-user administrative access."""

    id: str
    is_admin: bool = False


@callback
def satellite_devices(hass: HomeAssistant) -> dict[str, str]:
    """Accept only devices with an enabled Assist satellite registry entry."""
    return {
        item.device_id: item.name or item.original_name or item.entity_id
        for item in er.async_get(hass).entities.values()
        if item.domain == "assist_satellite"
        and item.device_id
        and item.disabled_by is None
    }


async def async_satellite_actor(
    hass: HomeAssistant, context: llm.LLMContext
) -> SatelliteActor | None:
    device_id = context.device_id
    if (
        not device_id
        or context.assistant != "conversation"
        or context.context is None
        or context.context.user_id is not None
    ):
        return None
    entries = hass.config_entries.async_entries(
        DOMAIN, include_disabled=False, include_ignore=False
    )
    if len(entries) != 1:
        return None
    owner = entries[0].options.get(SATELLITE_OWNERS, {}).get(device_id)
    if not owner or device_id not in satellite_devices(hass):
        return None
    user = await hass.auth.async_get_user(owner)
    if user is None or not user.is_active or user.system_generated:
        return None
    return SatelliteActor(owner)

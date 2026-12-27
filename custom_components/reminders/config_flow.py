"""Config flow for Reminders."""

from __future__ import annotations

from typing import Any

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import callback

from .const import DOMAIN, SATELLITE_OWNERS
from .validation import Schema, vol
from .voice_access import satellite_devices


class RemindersConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Create the singleton Reminders config entry."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Administrator-only device assignments, effective without a reload."""
        return SatelliteOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle setup from the UI."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(title="Reminders", data={})
        return self.async_show_form(step_id="user")


class SatelliteOptionsFlow(config_entries.OptionsFlow):
    """Assign one satellite at a time without replacing other mappings."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        devices = satellite_devices(self.hass)
        owners = {
            u.id: u.name or u.id
            for u in await self.hass.auth.async_get_users()
            if u.is_active and not u.system_generated
        }
        options = self.config_entry.options
        assigned = dict(options.get(SATELLITE_OWNERS, {}))
        choices = {key: f"{name} ({key[:8]})" for key, name in devices.items()}
        for key, owner in assigned.items():
            name = choices.get(key, f"Unavailable ({key[:8]})")
            choices[key] = f"{name} — {owners.get(owner, 'Unavailable user')}"
        if not choices:
            return self.async_abort(reason="no_satellites")
        errors: dict[str, str] = {}
        if user_input is not None:
            device = user_input["device_id"]
            user = user_input["user_id"]
            if user == "remove" and device in choices:
                assigned.pop(device, None)
            elif device not in devices or user not in owners:
                errors["base"] = "unavailable_assignment"
            else:
                assigned[device] = user
            if not errors:
                return self.async_create_entry(
                    title="", data={**options, SATELLITE_OWNERS: assigned}
                )
        return self.async_show_form(
            step_id="init",
            data_schema=Schema(
                {
                    vol.Required("device_id"): vol.In(choices),
                    vol.Required("user_id"): vol.In(
                        {"remove": "Remove assignment", **owners}
                    ),
                }
            ),
            errors=errors,
        )

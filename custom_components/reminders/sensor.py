"""An opt-in, content-free household summary for dashboards and automations."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import RemindersConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RemindersConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Offer exactly one entity, independent of the number of reminders."""
    async_add_entities([RemindersSummarySensor(entry)])


class RemindersSummarySensor(SensorEntity):
    """Expose the next scheduled send and the household attention count."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_registry_enabled_default = False
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "summary"

    def __init__(self, entry: RemindersConfigEntry) -> None:
        self._attr_unique_id = f"{entry.entry_id}_summary"
        self._manager = entry.runtime_data

    async def async_added_to_hass(self) -> None:
        """Subscribe only while the user has enabled the entity."""
        await super().async_added_to_hass()
        self.async_on_remove(self._manager.async_subscribe(self._changed))
        self._refresh()

    @callback
    def _refresh(self) -> None:
        due, count = self._manager.summary()
        self._attr_native_value = due
        self._attr_extra_state_attributes = {"attention_count": count}

    @callback
    def _changed(self, _owners: frozenset[str]) -> None:
        self._refresh()
        self.async_write_ha_state()

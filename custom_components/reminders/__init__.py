"""Reminders integration."""

from __future__ import annotations

from contextlib import suppress

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.util.file import WriteError

from .const import DOMAIN
from .conversation import async_register_conversation_api
from .delivery import (
    DeliveryDispatcher,
    NotifyProvider,
    PersistentNotificationProvider,
    VoiceProvider,
)
from .frontend import async_register_frontend, async_unregister_panel
from .interop_manager import InteropReminderManager
from .interop_services import async_register_interop_services
from .persistent_cleanup import (
    PERSISTENT_CLEANUP_COORDINATOR_DATA,
    PersistentCleanupCoordinator,
    async_register_persistent_cleanup,
)
from .services import async_register_services
from .storage import ReminderStore
from .websocket_api import async_bind_panel_subscriptions
from .websocket_registration import async_register_websocket_api

RemindersConfigEntry = ConfigEntry[InteropReminderManager]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = (Platform.SENSOR,)
PERSISTENT_CLEANUP_DATA = f"{DOMAIN}_persistent_cleanup_unsub"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up integration-wide resources."""
    async_register_services(hass)
    async_register_interop_services(hass)
    async_register_websocket_api(hass)
    async_register_conversation_api(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: RemindersConfigEntry) -> bool:
    """Set up Reminders from a config entry."""
    cleanup = PersistentCleanupCoordinator(hass)
    try:
        await cleanup.async_load()
    except (OSError, WriteError) as err:
        raise ConfigEntryNotReady("Reminders cleanup storage is unavailable") from err
    hass.data[PERSISTENT_CLEANUP_COORDINATOR_DATA] = cleanup
    cleanup_unsub = async_register_persistent_cleanup(hass)
    hass.data[PERSISTENT_CLEANUP_DATA] = cleanup_unsub
    dispatcher = DeliveryDispatcher(
        [
            PersistentNotificationProvider(hass),
            NotifyProvider(hass),
            VoiceProvider(hass),
        ]
    )
    manager = InteropReminderManager(hass, ReminderStore(hass), dispatcher)
    forwarding = False
    try:
        await manager.async_load()
        await cleanup.async_reconcile(manager._reminders)
        entry.runtime_data = manager
        forwarding = True
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        await async_register_frontend(hass)
    except BaseException as err:
        # async_load can install listeners and timers before later recovery work
        # fails. Always tear down that partial runtime and preserve the original
        # setup exception.
        if forwarding:
            with suppress(BaseException):
                await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
        cleanup_unsub()
        await cleanup.async_stop()
        hass.data.pop(PERSISTENT_CLEANUP_DATA, None)
        hass.data.pop(PERSISTENT_CLEANUP_COORDINATOR_DATA, None)
        with suppress(BaseException):
            await manager.async_unload()
        if isinstance(err, (OSError, WriteError)):
            raise ConfigEntryNotReady("Reminders storage is unavailable") from err
        raise
    hass.data[DOMAIN] = manager
    async_bind_panel_subscriptions(hass, manager)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RemindersConfigEntry) -> bool:
    """Unload a Reminders config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    unsubscribe = hass.data.pop(PERSISTENT_CLEANUP_DATA, None)
    if unsubscribe is not None:
        unsubscribe()
    await entry.runtime_data.async_unload()
    coordinator = hass.data.pop(PERSISTENT_CLEANUP_COORDINATOR_DATA, None)
    if coordinator is not None:
        await coordinator.async_stop()
    hass.data.pop(DOMAIN, None)
    # HA holds this lock across both phases of a reload. Removing the panel in
    # between redirects anyone using it to Overview and drops their open form.
    if entry.disabled_by or not entry.setup_lock.locked() or hass.is_stopping:
        async_unregister_panel(hass)
    else:

        async def remove_if_unloaded() -> None:
            async with entry.setup_lock:
                if DOMAIN not in hass.data:
                    async_unregister_panel(hass)

        hass.async_create_background_task(
            remove_if_unloaded(), "Reminders panel teardown", eager_start=False
        )
    return True

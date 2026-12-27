"""Delivery providers for Reminders."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Protocol

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from .const import (
    CHANNEL_PERSISTENT_NOTIFICATION,
    CHANNEL_PHONE,
    CHANNEL_VOICE,
    MOBILE_ACTION_PREFIX,
)
from .mobile_cleanup import MobileReceipt
from .models import DeliveryPolicy, OccurrenceStatus, Reminder
from .persistent_cleanup import (
    async_abandon_failed_persistent_create,
    async_track_mobile_delivery,
    async_track_persistent_notification,
    persistent_notification_id,
)

_LOGGER = logging.getLogger(__name__)

PERSISTENT_NOTIFICATION_TITLE = "Reminder due"
PERSISTENT_NOTIFICATION_MESSAGE = "Open Reminders to view the reminder details."
DELIVERY_TIMEOUT_SECONDS = 30.0
# Announce blocks through speech playback, including TTS preparation.
VOICE_TIMEOUT_SECONDS = 180.0
_MAX_TARGET_CALLS = 4
# AssistSatelliteEntityFeature.ANNOUNCE, without importing optional voice dependencies.
_ANNOUNCE_FEATURE = 1


def _entity_issue(
    hass: HomeAssistant, target: str, *, voice: bool = False
) -> str | None:
    """HA entity services may return success after skipping a missing target."""
    states = getattr(hass, "states", None)
    if states is None:
        return None
    state = states.get(target)
    if state is None:
        return f"{target}: missing"
    if state.state == "unavailable" or state.attributes.get("restored"):
        return f"{target}: unavailable"
    # Notify entities can be 'unknown' until their first successful message.
    if (
        voice
        and not int(state.attributes.get("supported_features", 0)) & _ANNOUNCE_FEATURE
    ):
        return f"{target}: announcements unsupported"
    return None


class DestinationError(RuntimeError):
    """No destination accepted the request. Keep only safe per-target reasons."""

    def __init__(self, errors: tuple[str, ...]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def _summarize_targets(outcomes: list[str | None]) -> PartialDeliveryOutcome | None:
    errors = tuple(error for error in outcomes if error is not None)
    if not errors:
        return None
    if len(errors) == len(outcomes):
        raise DestinationError(errors)
    return PartialDeliveryOutcome(errors)


class DeliveryProvider(Protocol):
    """Protocol implemented by a logical delivery channel."""

    channel: str

    async def async_deliver(
        self, reminder: Reminder, policy: DeliveryPolicy
    ) -> PartialDeliveryOutcome | None:
        """Deliver a reminder."""


async def _async_service_call(
    hass: HomeAssistant,
    domain: str,
    service: str,
    data: dict[str, Any],
    **kwargs: Any,
) -> None:
    """Call one delivery service without allowing it to stall indefinitely."""
    timeout = (
        VOICE_TIMEOUT_SECONDS
        if domain == "assist_satellite"
        else DELIVERY_TIMEOUT_SECONDS
    )
    async with asyncio.timeout(timeout):
        await hass.services.async_call(domain, service, data, **kwargs)


def _delivery_occurrence_id(reminder: Reminder) -> str | None:
    """Resolve the occurrence represented by this delivery payload."""
    # Escalations and actionable retries carry the occurrence's opaque action
    # token even when the recurring series has already advanced its current ID.
    tokens: set[str] = set()
    for item in reminder.notification_actions:
        action = item.get("action")
        if not isinstance(action, str) or not action.startswith(MOBILE_ACTION_PREFIX):
            continue
        token, separator, _operation = action.removeprefix(
            MOBILE_ACTION_PREFIX
        ).partition(":")
        if separator and token:
            tokens.add(token)
    if tokens:
        for occurrence in reminder.occurrence_history:
            if occurrence.notification_action_token in tokens:
                return occurrence.id

    # Non-actionable snoozed retries are still explicitly claimed as DELIVERING.
    delivering = [
        occurrence.id
        for occurrence in reminder.occurrence_history
        if occurrence.status is OccurrenceStatus.DELIVERING
    ]
    if len(delivering) == 1:
        return delivering[0]
    return reminder.current_occurrence_id


class PersistentNotificationProvider:
    """Deliver a privacy-safe signal through HA persistent notifications.

    Home Assistant exposes persistent notifications as one shared collection
    rather than filtering them by user. Never put reminder-owned content in
    this provider payload; the owner can read the details inside Reminders.
    """

    channel = CHANNEL_PERSISTENT_NOTIFICATION

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def async_deliver(self, reminder: Reminder, policy: DeliveryPolicy) -> None:
        occurrence_id = _delivery_occurrence_id(reminder)
        notification_id = persistent_notification_id(reminder.id, occurrence_id)
        await async_track_persistent_notification(
            self._hass, reminder.id, occurrence_id, notification_id
        )
        try:
            await _async_service_call(
                self._hass,
                "persistent_notification",
                "create",
                {
                    "title": PERSISTENT_NOTIFICATION_TITLE,
                    "message": PERSISTENT_NOTIFICATION_MESSAGE,
                    "notification_id": notification_id,
                },
                blocking=True,
            )
        except BaseException:
            await async_abandon_failed_persistent_create(
                self._hass, reminder.id, notification_id
            )
            raise


def _mobile_actions(actions: tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    """Keep the three most useful actions on Companion App notifications.

    Android limits notification action buttons to three. Preserve explicit
    completion/dismissal first, then one snooze; any remaining actions are
    available through the reminder panel rather than invisible notification
    buttons.
    """
    priority = {"DONE": 0, "DISMISS": 2, "SNOOZE_10": 3, "SNOOZE_60": 4}

    def rank(action: dict[str, Any]) -> int:
        name = str(action.get("action", "")).rsplit(":", 1)[-1]
        if name.startswith("EXTERNAL_"):
            return 1
        return priority.get(name, 5)

    return sorted(actions, key=rank)[:3]


@dataclass(frozen=True, slots=True)
class PartialDeliveryOutcome:
    """A channel reached at least one destination but not all of them."""

    errors: tuple[str, ...]


class NotifyProvider:
    """Deliver through generic entities and explicit Companion App services."""

    channel = CHANNEL_PHONE

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def async_deliver(
        self, reminder: Reminder, policy: DeliveryPolicy
    ) -> PartialDeliveryOutcome | None:
        if not policy.notify_targets and not policy.mobile_app_services:
            raise ValueError("Phone delivery has no configured notify targets")
        ordinary_data: dict[str, Any] = {
            "title": reminder.title,
            "message": reminder.message or reminder.title,
        }
        # A stalled phone destination must not block unrelated recipients.
        # Cap active service calls and preserve configured order in diagnostics.
        limiter = asyncio.Semaphore(_MAX_TARGET_CALLS)

        async def send_regular(target: str) -> str | None:
            async with limiter:
                try:
                    if issue := _entity_issue(self._hass, target):
                        return issue
                    await _async_service_call(
                        self._hass,
                        "notify",
                        "send_message",
                        dict(ordinary_data),
                        target={"entity_id": [target]},
                        blocking=True,
                        context=Context(user_id=reminder.user_id),
                    )
                except Exception as err:
                    return f"{target}: {type(err).__name__}"
            return None

        async def send_mobile(action_name: str) -> str | None:
            _domain, service = action_name.split(".", 1)
            actionable_data = dict(ordinary_data)
            occurrence_id = _delivery_occurrence_id(reminder)
            occurrence = next(
                (o for o in reminder.occurrence_history if o.id == occurrence_id), None
            )
            receipt = MobileReceipt(
                reminder.id,
                occurrence_id or "current",
                occurrence.redelivery_count if occurrence else 0,
                reminder.user_id,
                service,
            )
            actionable_data["data"] = {
                "tag": receipt.tag,
                "url": f"/reminders?reminder_id={reminder.id}",
                "clickAction": f"/reminders?reminder_id={reminder.id}",
            }
            if reminder.notification_actions:
                actionable_data["data"]["actions"] = _mobile_actions(
                    reminder.notification_actions
                )
            async with limiter:
                try:
                    exists = getattr(self._hass.services, "has_service", None)
                    if exists is not None and not exists("notify", service):
                        return f"{action_name}: missing"
                    await _async_service_call(
                        self._hass,
                        "notify",
                        service,
                        actionable_data,
                        blocking=True,
                        context=Context(user_id=reminder.user_id),
                    )
                except ServiceValidationError as action_err:
                    try:
                        await _async_service_call(
                            self._hass,
                            "notify",
                            service,
                            dict(ordinary_data),
                            blocking=True,
                            context=Context(user_id=reminder.user_id),
                        )
                    except Exception as fallback_err:
                        return (
                            f"{action_name}: {type(action_err).__name__}/"
                            f"{type(fallback_err).__name__}"
                        )
                except Exception as err:
                    return f"{action_name}: {type(err).__name__}"
                else:
                    if occurrence is not None:
                        await async_track_mobile_delivery(self._hass, receipt)
            return None

        outcomes = await asyncio.gather(
            *(send_regular(target) for target in dict.fromkeys(policy.notify_targets)),
            *(
                send_mobile(target)
                for target in dict.fromkeys(policy.mobile_app_services)
            ),
        )
        return _summarize_targets(outcomes)


class VoiceProvider:
    """Deliver through selected Assist satellites that support announcements."""

    channel = CHANNEL_VOICE

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def async_deliver(
        self, reminder: Reminder, policy: DeliveryPolicy
    ) -> PartialDeliveryOutcome | None:
        if not policy.voice_targets:
            raise ValueError(
                "Voice delivery has no configured Assist satellite targets"
            )
        limiter = asyncio.Semaphore(_MAX_TARGET_CALLS)
        message = (
            f"{reminder.title}. {reminder.message}"
            if reminder.message and reminder.message != reminder.title
            else reminder.title
        )

        async def announce(target: str) -> str | None:
            async with limiter:
                try:
                    if issue := _entity_issue(self._hass, target, voice=True):
                        return issue
                    await _async_service_call(
                        self._hass,
                        "assist_satellite",
                        "announce",
                        {"message": message},
                        target={"entity_id": [target]},
                        blocking=True,
                        context=Context(user_id=reminder.user_id),
                    )
                except Exception as err:
                    return f"{target}: {type(err).__name__}"
                return None

        return _summarize_targets(
            await asyncio.gather(
                *(announce(t) for t in dict.fromkeys(policy.voice_targets))
            )
        )


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    """Aggregate delivery result."""

    succeeded: tuple[str, ...]
    errors: tuple[str, ...]
    failed: tuple[str, ...] = ()

    @property
    def failed_channels(self) -> tuple[str, ...]:
        """Return stable failed channel names, including legacy test doubles."""
        if self.failed:
            return self.failed
        return tuple(error.partition(":")[0] for error in self.errors)


class DeliveryDispatcher:
    """Resolve logical channels and isolate provider failures."""

    def __init__(self, providers: list[DeliveryProvider]) -> None:
        self._providers = {provider.channel: provider for provider in providers}

    async def async_deliver(
        self, reminder: Reminder, policy: DeliveryPolicy
    ) -> DeliveryResult:
        """Deliver through every configured channel."""
        channels = tuple(dict.fromkeys(policy.channels))

        async def deliver_channel(
            channel: str,
        ) -> tuple[str, bool, tuple[str, ...]]:
            provider = self._providers.get(channel)
            if provider is None:
                return channel, False, (f"{channel}: provider unavailable",)
            try:
                timeout = DELIVERY_TIMEOUT_SECONDS
                if channel == CHANNEL_PHONE:
                    count = len(policy.notify_targets) + len(policy.mobile_app_services)
                    timeout = min(180.0, timeout * max(1, count * 2))
                elif channel == CHANNEL_VOICE:
                    waves = max(
                        1,
                        (len(policy.voice_targets) + _MAX_TARGET_CALLS - 1)
                        // _MAX_TARGET_CALLS,
                    )
                    timeout = VOICE_TIMEOUT_SECONDS * waves + 1
                async with asyncio.timeout(timeout):
                    outcome = await provider.async_deliver(reminder, policy)
            except DestinationError as err:
                return (
                    channel,
                    False,
                    tuple(f"{channel}: {issue}" for issue in err.errors),
                )
            except Exception as err:
                _LOGGER.warning(
                    "Reminder %s delivery through %s failed: %s",
                    reminder.id,
                    channel,
                    type(err).__name__,
                )
                return channel, False, (f"{channel}: {type(err).__name__}",)
            if isinstance(outcome, PartialDeliveryOutcome):
                return (
                    channel,
                    True,
                    tuple(f"{channel}: {error}" for error in outcome.errors),
                )
            return channel, True, ()

        # Independent channels must not be delayed by a hung phone/voice provider.
        # Results are aggregated in configured channel order for stable history.
        outcomes = await asyncio.gather(
            *(deliver_channel(channel) for channel in channels)
        )
        succeeded = tuple(channel for channel, ok, _ in outcomes if ok)
        errors = tuple(error for _channel, _ok, issues in outcomes for error in issues)
        failed = tuple(channel for channel, ok, issues in outcomes if not ok or issues)
        return DeliveryResult(succeeded, errors, failed)

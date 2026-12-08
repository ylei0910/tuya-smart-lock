"""Tuya Smart Lock integration."""

import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import CONF_ACCESS_ID, CONF_ACCESS_SECRET, CONF_API_REGION, CONF_DEVICE_ID, DOMAIN
from .tuya_api import TuyaCloudApi
from .tuya_pulsar import TuyaPulsarClient

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.LOCK, Platform.SENSOR, Platform.EVENT]

# The coordinator is the only source of lock state. Polling is what notices a
# lock/unlock done outside HA (keypad, fingerprint, the Tuya app).
# Push events give the speed; polling is the fallback. Every read counts against
# the Tuya API quota (the trial allows about 26,000 calls a month).
STATUS_POLL_INTERVAL_SECONDS = 300
# A pushed report older than this is a redelivery or backlog and must not be
# announced: automations may disarm an alarm on it.
EVENT_MAX_AGE_SECONDS = 30
# After this many failed reads in a row the last known state is too old to show.
MAX_FAILED_POLLS = 3


class TuyaSmartLockStatusCoordinator(DataUpdateCoordinator[dict]):
    """Polls the device status endpoint and fans it out to all entities.

    Deliberately does NOT use DataUpdateCoordinator's own update_interval
    scheduling (passing update_interval=... to super().__init__) - in
    practice that stopped firing after the first cycle. Instead this
    self-reschedules via async_call_later, the same mechanism lock.py's
    _schedule_verification uses, which has been reliable in testing.
    """

    def __init__(self, hass: HomeAssistant, api: TuyaCloudApi, device_id: str) -> None:
        super().__init__(hass, _LOGGER, name=f"{DOMAIN}_status")
        self._api = api
        self._device_id = device_id
        self._cancel_next_poll = None
        self.failed_polls = 0
        self._report_listeners: dict[str, list] = {}
        self._last_report_ms: dict[str, int] = {}

    async def _async_update_data(self) -> dict:
        try:
            dps = await self._api.async_get_status(self._device_id)
            if dps is None:
                raise UpdateFailed("Failed to fetch device status")
        except Exception:
            self.failed_polls += 1
            # DataUpdateCoordinator only notifies on the first failure, so tell
            # listeners when the state crosses into "too old".
            if self.failed_polls == MAX_FAILED_POLLS:
                self.hass.loop.call_soon(self.async_update_listeners)
            raise
        self.failed_polls = 0
        return dps

    @property
    def state_is_current(self) -> bool:
        """Whether the last known status is recent enough to show."""
        return self.data is not None and self.failed_polls < MAX_FAILED_POLLS

    def handle_push_event(self, event: dict) -> None:
        """Re-read the status when Tuya pushes an event for this lock.

        Runs on the Pulsar client's thread, so it only hands off to the event
        loop. The payload is not interpreted: the status read stays the one
        source of state.
        """
        data = event.get("bizData") or {}
        device_id = event.get("devId") or data.get("devId")
        if device_id is not None and device_id != self._device_id:
            return
        _LOGGER.debug("Pulsar event for %s: %s", self._device_id, event)
        # Announcing something that happened needs a positive match on this lock.
        if device_id == self._device_id:
            for item in data.get("properties") or event.get("status") or []:
                self.hass.loop.call_soon_threadsafe(
                    self._async_dispatch_report,
                    item.get("code"),
                    item.get("value"),
                    item.get("time") or item.get("t"),
                )
        self.hass.loop.call_soon_threadsafe(self._async_refresh_for_event)

    @callback
    def async_add_report_listener(self, code: str, listener):
        """Call listener(value) each time the lock freshly reports this code."""
        listeners = self._report_listeners.setdefault(code, [])
        listeners.append(listener)
        return lambda: listeners.remove(listener)

    @callback
    def _async_dispatch_report(self, code, value, reported_ms) -> None:
        listeners = self._report_listeners.get(code)
        if not listeners:
            return
        if not isinstance(reported_ms, int) or reported_ms <= self._last_report_ms.get(code, 0):
            return
        if abs(time.time() - reported_ms / 1000) > EVENT_MAX_AGE_SECONDS:
            _LOGGER.debug("Ignoring old %s report for %s", code, self._device_id)
            return
        self._last_report_ms[code] = reported_ms
        for listener in list(listeners):
            listener(value)

    @callback
    def _async_refresh_for_event(self) -> None:
        # async_request_refresh is debounced, so a burst of events costs at most
        # one read now and one after the cooldown.
        self.hass.async_create_task(self.async_request_refresh())

    def start_polling(self) -> None:
        """Begin the self-rescheduling poll loop."""
        self._schedule_next_poll()

    def stop_polling(self) -> None:
        """Cancel any pending scheduled poll."""
        if self._cancel_next_poll is not None:
            self._cancel_next_poll()
            self._cancel_next_poll = None

    def _schedule_next_poll(self) -> None:
        self._cancel_next_poll = async_call_later(
            self.hass, STATUS_POLL_INTERVAL_SECONDS, self._async_poll_once
        )

    async def _async_poll_once(self, _now) -> None:
        """Refresh once, then always reschedule - even if the refresh failed.

        Confirmed by testing: an earlier version called _schedule_next_poll()
        only after an unguarded await self.async_refresh(), so any exception
        there (even a rare, transient one) would propagate out of this
        callback and permanently end the poll loop with no visible error.
        Wrapping both steps independently means one bad cycle can no longer
        kill polling for good.
        """
        self._cancel_next_poll = None
        try:
            await self.async_refresh()
        except Exception:
            _LOGGER.exception("Unexpected error refreshing status")
        try:
            self._schedule_next_poll()
        except Exception:
            _LOGGER.exception("Unexpected error scheduling next poll")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Tuya Smart Lock from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    api = TuyaCloudApi(
        access_id=entry.data[CONF_ACCESS_ID],
        access_secret=entry.data[CONF_ACCESS_SECRET],
        region=entry.data[CONF_API_REGION],
    )
    device_id = entry.data[CONF_DEVICE_ID]

    coordinator = TuyaSmartLockStatusCoordinator(hass, api, device_id)
    # async_refresh() (not async_config_entry_first_refresh()) deliberately:
    # a failed status fetch should only leave the diagnostic entities
    # unavailable, not block the whole config entry - especially not the
    # lock entity, which has its own independent, more important recovery
    # path and shouldn't be coupled to this coordinator's health.
    await coordinator.async_refresh()
    coordinator.start_polling()

    pulsar_client = TuyaPulsarClient(
        access_id=entry.data[CONF_ACCESS_ID],
        access_secret=entry.data[CONF_ACCESS_SECRET],
        region=entry.data[CONF_API_REGION],
        on_message=coordinator.handle_push_event,
    )
    pulsar_client.start()

    hass.data[DOMAIN][entry.entry_id] = {
        "api": api,
        "entry_data": entry.data,
        "coordinator": coordinator,
        "pulsar_client": pulsar_client,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id, None)
        if data is not None:
            data["pulsar_client"].stop()
            data["coordinator"].stop_polling()
            await data["coordinator"].async_shutdown()
    return unload_ok

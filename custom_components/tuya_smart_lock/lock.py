"""Lock entity for Tuya Smart Lock."""

import asyncio

from homeassistant.components.lock import LockEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_DEVICE_ID, CONF_DEVICE_NAME, DOMAIN
from .tuya_api import TuyaCommandError, derive_unlocked_state

# How long to wait for the lock to report the new state after Tuya accepts a
# command: one status read after each delay, about 20 seconds in total.
CONFIRM_DELAYS = (1, 1, 2, 2, 3, 3, 4, 4)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up lock entity from config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    entry_data = data["entry_data"]
    async_add_entities(
        [
            TuyaSmartLock(
                data["api"],
                data["coordinator"],
                entry_data[CONF_DEVICE_ID],
                entry_data[CONF_DEVICE_NAME],
            )
        ]
    )


class TuyaSmartLock(CoordinatorEntity, LockEntity):
    """Tuya smart lock controlled through the Cloud API.

    The state shown is only ever what the lock itself last reported. Sending a
    command shows locking/unlocking until the lock reports the result.
    """

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, api, coordinator, device_id: str, device_name: str) -> None:
        super().__init__(coordinator)
        self._api = api
        self._device_id = device_id
        self._device_name = device_name
        self._attr_unique_id = f"tuya_smart_lock_{device_id}"
        self._command_lock = asyncio.Lock()

    @property
    def device_info(self):
        """Link to the existing Tuya device if present, otherwise create our own."""
        return {
            "identifiers": {("tuya", self._device_id)},
            "name": self._device_name,
            "manufacturer": "Tuya",
        }

    @property
    def available(self) -> bool:
        return self.coordinator.state_is_current

    @property
    def is_locked(self) -> bool | None:
        unlocked = derive_unlocked_state(self.coordinator.data or {})
        return None if unlocked is None else not unlocked

    async def async_lock(self, **kwargs) -> None:
        """Lock the door."""
        await self._async_command(locked=True)

    async def async_unlock(self, **kwargs) -> None:
        """Unlock the door."""
        await self._async_command(locked=False)

    async def _async_command(self, locked: bool) -> None:
        """Send a command and wait for the lock to confirm it."""
        verb = "lock" if locked else "unlock"
        async with self._command_lock:
            self._attr_is_locking = locked
            self._attr_is_unlocking = not locked
            self.async_write_ha_state()
            try:
                send = self._api.async_lock if locked else self._api.async_unlock
                try:
                    await send(self._device_id)
                except TuyaCommandError as err:
                    raise HomeAssistantError(f"Could not {verb} the door: {err}") from err

                if not await self._async_confirm(locked):
                    raise HomeAssistantError(
                        f"Tuya accepted the {verb} command, but the lock did not "
                        "confirm it. Check the door."
                    )
            finally:
                self._attr_is_locking = False
                self._attr_is_unlocking = False
                self.async_write_ha_state()

    async def _async_confirm(self, locked: bool) -> bool:
        for delay in CONFIRM_DELAYS:
            await asyncio.sleep(delay)
            await self.coordinator.async_refresh()
            if self.coordinator.last_update_success and self.is_locked is locked:
                return True
        return False

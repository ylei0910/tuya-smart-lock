"""Fingerprint unlock events, delivered by the Tuya Message Service."""

from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_DEVICE_ID, CONF_DEVICE_NAME, DOMAIN

EVENT_FINGERPRINT = "fingerprint"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the unlock event entity."""
    data = hass.data[DOMAIN][entry.entry_id]
    entry_data = data["entry_data"]
    async_add_entities(
        [
            TuyaSmartLockUnlockEvent(
                data["coordinator"], entry_data[CONF_DEVICE_ID], entry_data[CONF_DEVICE_NAME]
            )
        ]
    )


class TuyaSmartLockUnlockEvent(EventEntity):
    """Fires on every fingerprint unlock, whatever the lock state showed before.

    Only push messages feed this, so it is silent while the Message Service or
    the internet connection is down.
    """

    _attr_has_entity_name = True
    _attr_name = "Fingerprint Unlock"
    _attr_event_types = [EVENT_FINGERPRINT]

    def __init__(self, coordinator, device_id: str, device_name: str) -> None:
        self._coordinator = coordinator
        self._device_id = device_id
        self._device_name = device_name
        self._attr_unique_id = f"tuya_smart_lock_{device_id}_fingerprint_unlock"

    @property
    def device_info(self):
        """Link to the same device as the lock entity."""
        return {
            "identifiers": {("tuya", self._device_id)},
            "name": self._device_name,
            "manufacturer": "Tuya",
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._coordinator.async_add_fingerprint_listener(self._handle_unlock))

    @callback
    def _handle_unlock(self, finger_id) -> None:
        self._trigger_event(EVENT_FINGERPRINT, {"finger_id": finger_id})
        self.async_write_ha_state()

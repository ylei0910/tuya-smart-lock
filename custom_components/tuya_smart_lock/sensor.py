"""Diagnostic sensors for Tuya Smart Lock.

Datapoints and their types/enum ranges below are taken from the device's
own Tuya specification (/v1.0/iot-03/devices/{id}/specification), not
guessed from field names - see lock.py for why that distinction matters
for this device.
"""

import logging

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_FINGERPRINT_USERS,
    CONF_PASSWORD_USERS,
    DOMAIN,
)
from .users import UNKNOWN_USER, parse_users

_LOGGER = logging.getLogger(__name__)

DESCRIPTIONS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="residual_electricity",
        translation_key="battery",
        name="Battery",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="link_mode",
        translation_key="connection_mode",
        name="Connection Mode",
        device_class=SensorDeviceClass.ENUM,
        options=["keep", "sleep"],
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    SensorEntityDescription(
        key="closed_opened",
        translation_key="closed_opened_raw",
        name="Closed/Open Raw Value",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up diagnostic sensors from a config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    entry_data = data["entry_data"]
    device_id = entry_data[CONF_DEVICE_ID]
    device_name = entry_data[CONF_DEVICE_NAME]

    async_add_entities(
        TuyaSmartLockSensor(coordinator, device_id, device_name, description)
        for description in DESCRIPTIONS
    )
    async_add_entities([TuyaSmartLockLastUnlock(coordinator, device_id, device_name, entry)])


class TuyaSmartLockSensor(CoordinatorEntity, SensorEntity):
    """Reads a single datapoint from the shared status coordinator."""

    _attr_has_entity_name = True

    def __init__(self, coordinator, device_id: str, device_name: str, description) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._device_id = device_id
        self._device_name = device_name
        self._attr_unique_id = f"tuya_smart_lock_{device_id}_{description.key}"

    @property
    def device_info(self):
        """Link to the same device as the lock entity."""
        return {
            "identifiers": {("tuya", self._device_id)},
            "name": self._device_name,
            "manufacturer": "Tuya",
        }

    @property
    def available(self) -> bool:
        return (
            self.coordinator.last_update_success
            and self.coordinator.data is not None
            and self.entity_description.key in self.coordinator.data
        )

    @property
    def native_value(self):
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(self.entity_description.key)


# Unlock datapoint -> (method shown, option naming its ID numbers).
UNLOCK_METHODS = {
    "unlock_fingerprint": ("fingerprint", CONF_FINGERPRINT_USERS),
    "unlock_password": ("password", CONF_PASSWORD_USERS),
    "unlock_temporary": ("temporary password", None),
}


class TuyaSmartLockLastUnlock(RestoreSensor):
    """Who unlocked last, readable at a glance and in the Activity list.

    The time is part of the text because Activity skips a state that did not
    change, which would hide the same person unlocking twice. For automations
    use the unlock events instead.
    """

    _attr_has_entity_name = True
    _attr_name = "Last Unlock"

    def __init__(self, coordinator, device_id: str, device_name: str, entry) -> None:
        self._coordinator = coordinator
        self._device_id = device_id
        self._device_name = device_name
        self._entry = entry
        self._attr_unique_id = f"tuya_smart_lock_{device_id}_last_unlock"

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
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._attr_native_value = last.native_value
        for code in UNLOCK_METHODS:
            self.async_on_remove(
                self._coordinator.async_add_report_listener(
                    code, lambda value, code=code: self._handle_unlock(code, value)
                )
            )

    @callback
    def _handle_unlock(self, code: str, value) -> None:
        method, users_option = UNLOCK_METHODS[code]
        when = dt_util.now().strftime("%H:%M:%S")
        if users_option is None:
            text = f"{method} {when}"
        else:
            users = parse_users(self._entry.options.get(users_option))
            text = f"{users.get(value, UNKNOWN_USER)} ({method} {value}) {when}"
        self._attr_native_value = text[:255]
        self.async_write_ha_state()

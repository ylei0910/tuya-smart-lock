"""Things the lock reports as they happen, delivered by the Tuya Message Service.

These datapoints are momentary: the lock reports them when something happens
and never reports them back to rest, so as sensors they would stick.
"""

from dataclasses import dataclass

from homeassistant.components.event import (
    EventDeviceClass,
    EventEntity,
    EventEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_FINGERPRINT_USERS,
    CONF_PASSWORD_USERS,
    DOMAIN,
)
from .users import UNKNOWN_USER, parse_users


@dataclass(frozen=True, kw_only=True)
class LockEventDescription(EventEntityDescription):
    """An event entity fed by one datapoint code."""

    code: str
    # None when the reported value itself names the event (the alarm datapoint).
    event_type: str | None = None
    # Attribute that carries the reported value; None for plain true/false codes,
    # which only fire when true.
    value_attribute: str | None = None
    # Option holding the names for the reported ID numbers.
    users_option: str | None = None


ALARM_TYPES = [
    "wrong_finger",
    "wrong_password",
    "wrong_card",
    "wrong_face",
    "tongue_bad",
    "tongue_not_out",
    "unclosed_time",
    "key_in",
    "too_hot",
    "low_battery",
]
OTHER_ALARM = "other"

DESCRIPTIONS: tuple[LockEventDescription, ...] = (
    LockEventDescription(
        key="lock_alarm",
        name="Lock Alarm",
        code="alarm_lock",
    ),
    LockEventDescription(
        key="fingerprint_unlock",
        name="Fingerprint Unlock",
        code="unlock_fingerprint",
        event_type="fingerprint",
        value_attribute="finger_id",
        users_option=CONF_FINGERPRINT_USERS,
    ),
    LockEventDescription(
        key="password_unlock",
        name="Password Unlock",
        code="unlock_password",
        event_type="password",
        value_attribute="password_id",
        users_option=CONF_PASSWORD_USERS,
    ),
    # The tested lock reports 0 here whichever temporary password was used, as
    # far as observed, so the value is not offered as an identifier.
    LockEventDescription(
        key="temporary_password_unlock",
        name="Temporary Password Unlock",
        code="unlock_temporary",
        event_type="temporary_password",
        value_attribute="reported_value",
    ),
    LockEventDescription(
        key="doorbell_press",
        name="Doorbell",
        code="doorbell",
        event_type="ring",
        device_class=EventDeviceClass.DOORBELL,
    ),
    LockEventDescription(
        key="opened_inside",
        name="Opened From Inside",
        code="open_inside",
        event_type="opened",
    ),
    LockEventDescription(
        key="hijack_alarm",
        name="Hijack Alarm",
        code="hijack",
        event_type="alarm",
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the event entities."""
    data = hass.data[DOMAIN][entry.entry_id]
    entry_data = data["entry_data"]
    async_add_entities(
        TuyaSmartLockEvent(
            data["coordinator"],
            entry_data[CONF_DEVICE_ID],
            entry_data[CONF_DEVICE_NAME],
            description,
            entry,
        )
        for description in DESCRIPTIONS
    )


class TuyaSmartLockEvent(EventEntity):
    """Fires on every fresh report of its datapoint.

    Only push messages feed this, so it is silent while the Message Service or
    the internet connection is down.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator, device_id: str, device_name: str, description, entry) -> None:
        self.entity_description = description
        self._entry = entry
        self._coordinator = coordinator
        self._device_id = device_id
        self._device_name = device_name
        self._attr_event_types = (
            [description.event_type] if description.event_type else [*ALARM_TYPES, OTHER_ALARM]
        )
        self._attr_unique_id = f"tuya_smart_lock_{device_id}_{description.key}"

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
        self.async_on_remove(
            self._coordinator.async_add_report_listener(
                self.entity_description.code, self._handle_report
            )
        )

    @callback
    def _handle_report(self, value) -> None:
        description = self.entity_description
        if description.event_type is None:
            if value in ALARM_TYPES:
                self._trigger_event(value)
            else:
                self._trigger_event(OTHER_ALARM, {"reported_value": value})
        elif description.value_attribute is None:
            if value is not True:
                return
            self._trigger_event(description.event_type)
        else:
            attributes = {description.value_attribute: value}
            if description.users_option is not None:
                users = parse_users(self._entry.options.get(description.users_option))
                attributes["user"] = users.get(value, UNKNOWN_USER)
            self._trigger_event(description.event_type, attributes)
        self.async_write_ha_state()

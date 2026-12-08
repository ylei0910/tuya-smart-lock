"""Tests for lock state and command handling.

Requires: pip install homeassistant websocket-client pytest
"""

import asyncio
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).parents[1]))

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402

from custom_components import tuya_smart_lock as integration  # noqa: E402
from custom_components.tuya_smart_lock import lock as lock_module  # noqa: E402
from custom_components.tuya_smart_lock import event as event_module  # noqa: E402
from custom_components.tuya_smart_lock import config_flow  # noqa: E402
from custom_components.tuya_smart_lock import sensor as sensor_module  # noqa: E402
from custom_components.tuya_smart_lock import tuya_pulsar  # noqa: E402
from custom_components.tuya_smart_lock.tuya_api import (  # noqa: E402
    TuyaCloudApi,
    TuyaCommandError,
    derive_unlocked_state,
)

OPENED = {"closed_opened": "opened"}
CLOSED = {"closed_opened": "closed"}


class DeriveStateTests(unittest.TestCase):
    def test_only_definite_values_are_trusted(self):
        self.assertIs(derive_unlocked_state(OPENED), True)
        self.assertIs(derive_unlocked_state(CLOSED), False)
        self.assertIsNone(derive_unlocked_state({"closed_opened": "unknown"}))
        self.assertIsNone(derive_unlocked_state({}))

    def test_motor_state_wins_when_boolean(self):
        self.assertIs(derive_unlocked_state({"lock_motor_state": True, **CLOSED}), True)
        self.assertIs(derive_unlocked_state({"lock_motor_state": None, **CLOSED}), False)


class ApiCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_refusal_carries_tuya_message(self):
        api = TuyaCloudApi("id", "secret")
        api._request = AsyncMock(
            side_effect=[
                {"success": True, "result": {"ticket_id": "t"}},
                {"success": False, "msg": "Door lock equipment is not online!"},
            ]
        )
        with self.assertRaisesRegex(TuyaCommandError, "not online"):
            await api.async_lock("device")

    async def test_transport_error_is_a_command_error(self):
        api = TuyaCloudApi("id", "secret")
        api._request = AsyncMock(side_effect=TimeoutError())
        with self.assertRaises(TuyaCommandError):
            await api.async_unlock("device")


class LockEntityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config_dir = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.config_dir.name)
        self.api = MagicMock()
        self.api.async_get_status = AsyncMock(return_value=OPENED)
        self.api.async_lock = AsyncMock()
        self.api.async_unlock = AsyncMock()
        self.options = {}
        self.coordinator = integration.TuyaSmartLockStatusCoordinator(self.hass, self.api, "device")
        await self.coordinator.async_refresh()
        self.lock = lock_module.TuyaSmartLock(self.api, self.coordinator, "device", "Door")
        self.lock.hass = self.hass
        self.seen = []
        self.lock.async_write_ha_state = lambda: self.seen.append(
            (self.lock.is_locking, self.lock.is_unlocking, self.lock.is_locked)
        )
        patcher = patch.object(lock_module, "CONFIRM_DELAYS", (0, 0, 0))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await self.hass.async_stop(force=True)
        self.config_dir.cleanup()

    async def test_stays_locking_until_lock_reports_closed(self):
        self.api.async_get_status.side_effect = [OPENED, CLOSED]
        await self.lock.async_lock()
        self.assertEqual(self.seen[0], (True, False, False))
        self.assertEqual(self.seen[-1], (False, False, True))

    async def test_unlock_confirmed(self):
        self.coordinator.data = CLOSED
        await self.lock.async_unlock()
        self.assertIs(self.lock.is_locked, False)

    async def test_refused_command_raises_and_keeps_state(self):
        self.api.async_lock.side_effect = TuyaCommandError("Door lock equipment is not online!")
        with self.assertRaisesRegex(HomeAssistantError, "not online"):
            await self.lock.async_lock()
        self.assertEqual(self.seen[-1], (False, False, False))

    async def test_unconfirmed_command_raises(self):
        with self.assertRaisesRegex(HomeAssistantError, "did not confirm"):
            await self.lock.async_lock()
        self.assertEqual(self.seen[-1], (False, False, False))

    async def test_unavailable_after_three_failed_polls_then_recovers(self):
        notified = []
        remove = self.coordinator.async_add_listener(lambda: notified.append(self.lock.available))
        self.api.async_get_status.return_value = None
        for expected in (True, True, False):
            await self.coordinator.async_refresh()
            self.assertIs(self.lock.available, expected)
        await asyncio.sleep(0)
        self.assertIs(notified[-1], False)
        self.api.async_get_status.return_value = CLOSED
        await self.coordinator.async_refresh()
        self.assertTrue(self.lock.available)
        remove()

    async def test_push_event_from_another_thread_refreshes_status(self):
        self.api.async_get_status.return_value = CLOSED
        await asyncio.to_thread(self.coordinator.handle_push_event, {"devId": "device"})
        await asyncio.sleep(0)
        await self.hass.async_block_till_done()
        self.assertIs(self.lock.is_locked, True)
        await self.coordinator.async_shutdown()

    async def test_push_event_for_another_device_is_ignored(self):
        reads = self.api.async_get_status.await_count
        await asyncio.to_thread(self.coordinator.handle_push_event, {"bizData": {"devId": "other"}})
        await asyncio.sleep(0)
        await self.hass.async_block_till_done()
        self.assertEqual(self.api.async_get_status.await_count, reads)

    def _fingerprint(self, age=0, device="device", reported_ms=None):
        reported_ms = reported_ms or int((time.time() - age) * 1000)
        return {
            "bizCode": "devicePropertyMessage",
            "bizData": {
                "devId": device,
                "properties": [{"code": "unlock_fingerprint", "time": reported_ms, "value": 1}],
            },
        }

    async def _push(self, *events):
        for event in events:
            await asyncio.to_thread(self.coordinator.handle_push_event, event)
        await asyncio.sleep(0)
        await self.hass.async_block_till_done()
        await self.coordinator.async_shutdown()

    async def test_fingerprint_event_fires_once_per_fresh_report(self):
        fired = []
        self.coordinator.async_add_report_listener("unlock_fingerprint", fired.append)
        event = self._fingerprint()
        await self._push(event, event)
        self.assertEqual(fired, [1])

    async def _event_entity(self, key):
        [description] = [d for d in event_module.DESCRIPTIONS if d.key == key]
        entry = types.SimpleNamespace(options=self.options)
        entity = event_module.TuyaSmartLockEvent(
            self.coordinator, "device", "Door", description, entry
        )
        entity.async_write_ha_state = lambda: None
        entity.hass = self.hass
        await entity.async_added_to_hass()
        return entity

    def _report(self, code, value, offset_ms=0):
        reported_ms = int(time.time() * 1000) + offset_ms
        item = {"code": code, "time": reported_ms, "value": value}
        return {"bizData": {"devId": "device", "properties": [item]}}

    async def test_momentary_reports_fire_their_own_event_only(self):
        entities = {
            key: await self._event_entity(key)
            for key in ("doorbell_press", "opened_inside", "hijack_alarm")
        }
        await self._push(self._report("doorbell", True), self._report("hijack", False))
        self.assertEqual(entities["doorbell_press"].state_attributes["event_type"], "ring")
        self.assertIsNone(entities["opened_inside"].state_attributes["event_type"])
        self.assertIsNone(entities["hijack_alarm"].state_attributes["event_type"])

    async def test_password_and_temporary_unlocks_are_separate_events(self):
        password = await self._event_entity("password_unlock")
        temporary = await self._event_entity("temporary_password_unlock")
        await self._push(self._report("unlock_temporary", 0))
        self.assertIsNone(password.state_attributes["event_type"])
        self.assertEqual(temporary.state_attributes["event_type"], "temporary_password")
        await self._push(self._report("unlock_password", 2))
        self.assertEqual(password.state_attributes["password_id"], 2)

    async def test_unlock_events_name_the_user_from_the_options(self):
        finger = await self._event_entity("fingerprint_unlock")
        self.options["fingerprint_users"] = "1 = Alex\n12\uff1d\u80c1\u8feb"
        await self._push(self._report("unlock_fingerprint", 1, -3000))
        self.assertEqual(finger.state_attributes["user"], "Alex")
        await self._push(self._report("unlock_fingerprint", 12, -2000))
        self.assertEqual(finger.state_attributes["user"], "\u80c1\u8feb")
        await self._push(self._report("unlock_fingerprint", 7))
        self.assertEqual(finger.state_attributes["user"], "unknown")

    async def test_options_form_rejects_bad_lines_and_saves_good_ones(self):
        entry = types.SimpleNamespace(options={})
        flow = config_flow.TuyaSmartLockConfigFlow.async_get_options_flow(entry)
        flow.hass = MagicMock()
        flow.hass.config_entries.async_get_known_entry.return_value = entry
        flow.handler = "entry"
        result = await flow.async_step_init({"fingerprint_users": "Alex", "password_users": ""})
        self.assertEqual(result["errors"], {"fingerprint_users": "invalid_users"})
        result = await flow.async_step_init({"password_users": "2 = Alex"})
        self.assertEqual(result["data"], {"fingerprint_users": "", "password_users": "2 = Alex"})

    async def test_rejected_finger_fires_the_alarm_every_time(self):
        alarm = await self._event_entity("lock_alarm")
        fired = []
        self.coordinator.async_add_report_listener("alarm_lock", fired.append)
        await self._push(self._report("alarm_lock", "wrong_finger", -4000))
        self.assertEqual(alarm.state_attributes["event_type"], "wrong_finger")
        await self._push(self._report("alarm_lock", "something_new"))
        self.assertEqual(alarm.state_attributes["event_type"], "other")
        self.assertEqual(len(fired), 2)

    async def test_last_unlock_names_the_user_and_method(self):
        self.options["fingerprint_users"] = "10 = Sam"
        entry = types.SimpleNamespace(options=self.options)
        sensor = sensor_module.TuyaSmartLockLastUnlock(self.coordinator, "device", "Door", entry)
        sensor.async_write_ha_state = lambda: None
        sensor.hass = self.hass
        sensor.async_get_last_sensor_data = AsyncMock(return_value=None)
        await sensor.async_added_to_hass()
        await self._push(self._report("unlock_fingerprint", 10, -3000))
        self.assertRegex(sensor.native_value, r"^Sam \(fingerprint 10\) \d\d:\d\d:\d\d$")
        await self._push(self._report("unlock_password", 2, -2000))
        self.assertRegex(sensor.native_value, r"^unknown \(password 2\) ")
        await self._push(self._report("unlock_temporary", 0))
        self.assertRegex(sensor.native_value, r"^temporary password \d")

    async def test_every_doorbell_press_fires_again(self):
        fired = []
        self.coordinator.async_add_report_listener("doorbell", fired.append)
        await self._push(self._report("doorbell", True, -5000), self._report("doorbell", True))
        self.assertEqual(len(fired), 2)

    async def test_event_entity_reports_the_finger(self):
        entity = await self._event_entity("fingerprint_unlock")
        await self._push(self._fingerprint())
        self.assertEqual(entity.state_attributes["event_type"], "fingerprint")
        self.assertEqual(entity.state_attributes["finger_id"], 1)

    async def test_old_or_foreign_fingerprint_reports_never_fire(self):
        fired = []
        self.coordinator.async_add_report_listener("unlock_fingerprint", fired.append)
        no_device = self._fingerprint()
        del no_device["bizData"]["devId"]
        await self._push(self._fingerprint(age=120), self._fingerprint(device="other"), no_device)
        self.assertEqual(fired, [])


class PulsarReconnectTests(unittest.TestCase):
    def test_backs_off_and_warns_once_per_outage(self):
        client = tuya_pulsar.TuyaPulsarClient("id", "s" * 32, "eu", lambda event: None)
        waits = []

        def wait(delay):
            waits.append(delay)
            if len(waits) == 9:
                client._stop_event.set()

        client._stop_event.wait = wait
        client._run_once = lambda header: None
        with self.assertLogs(tuya_pulsar._LOGGER, "WARNING") as logs:
            client._run_loop()
        self.assertEqual(waits, [5, 10, 20, 40, 80, 160, 300, 300, 300])
        self.assertEqual(len(logs.records), 1)


if __name__ == "__main__":
    unittest.main()

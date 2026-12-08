"""Tuya Cloud API client for Smart Lock operations."""

import asyncio
import hashlib
import hmac
import json
import logging
import time

import aiohttp

from .const import (
    API_REGIONS,
    DOOR_OPERATE_ENDPOINT,
    LOCK_CATEGORIES,
    REMOTE_UNLOCKS_ENDPOINT,
    STATUS_ENDPOINT,
    TICKET_ENDPOINT,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)


class TuyaCommandError(Exception):
    """A lock/unlock command did not reach the lock."""


class TuyaCloudApi:
    """Tuya Cloud API client for lock operations."""

    def __init__(self, access_id: str, access_secret: str, region: str = "eu") -> None:
        self._access_id = access_id
        self._access_secret = access_secret
        self._base_url = f"https://{API_REGIONS[region]}"
        self._token: str | None = None
        self._token_expiry: float = 0
        self._uid: str | None = None

    async def _ensure_token(self) -> None:
        """Get or refresh the access token."""
        if self._token and time.time() < self._token_expiry:
            return

        url = f"{self._base_url}/v1.0/token?grant_type=1"
        t = str(int(time.time() * 1000))

        string_to_sign = (
            "GET\n"
            + hashlib.sha256(b"").hexdigest()
            + "\n\n"
            + "/v1.0/token?grant_type=1"
        )
        sign_str = self._access_id + t + string_to_sign
        sign = hmac.new(
            self._access_secret.encode(),
            sign_str.encode(),
            hashlib.sha256,
        ).hexdigest().upper()

        headers = {
            "client_id": self._access_id,
            "sign": sign,
            "t": t,
            "sign_method": "HMAC-SHA256",
        }

        async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
            async with session.get(url, headers=headers) as resp:
                data = await resp.json()

        if not data.get("success"):
            _LOGGER.error("Failed to get Tuya token: %s", data.get("msg"))
            raise ConnectionError(f"Tuya token error: {data.get('msg')}")

        result = data["result"]
        self._token = result["access_token"]
        self._token_expiry = time.time() + result["expire_time"] - 60
        self._uid = result.get("uid")

    def _sign_request(self, method: str, path: str, body: str = "") -> dict:
        """Build signed headers for a Tuya API request."""
        t = str(int(time.time() * 1000))
        content_hash = hashlib.sha256(body.encode()).hexdigest()
        string_to_sign = f"{method}\n{content_hash}\n\n{path}"
        sign_str = self._access_id + self._token + t + string_to_sign
        sign = hmac.new(
            self._access_secret.encode(),
            sign_str.encode(),
            hashlib.sha256,
        ).hexdigest().upper()

        return {
            "client_id": self._access_id,
            "access_token": self._token,
            "sign": sign,
            "t": t,
            "sign_method": "HMAC-SHA256",
            "Content-Type": "application/json",
        }

    async def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        """Make a signed request to the Tuya API."""
        await self._ensure_token()
        url = f"{self._base_url}{path}"
        body_str = json.dumps(body) if body else ""
        headers = self._sign_request(method, path, body_str)

        async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
            if method == "GET":
                async with session.get(url, headers=headers) as resp:
                    return await resp.json()
            else:
                async with session.post(url, headers=headers, data=body_str) as resp:
                    return await resp.json()

    async def async_test_credentials(self) -> bool:
        """Test if the credentials are valid."""
        try:
            self._token = None
            self._token_expiry = 0
            await self._ensure_token()
            return True
        except ConnectionError:
            return False

    async def async_discover_devices(self) -> list[dict]:
        """Discover lock devices linked to this account."""
        await self._ensure_token()

        # Use the associated-users endpoint which lists all devices linked via the app.
        # It returns 20 devices per page by default, so on accounts with more devices
        # the locks can fall outside the first page and never be discovered. Ask for
        # the largest page and follow last_row_key until the account is exhausted.
        # Query params have to stay alphabetically sorted or the signature is rejected.
        all_devices = []
        last_row_key = None

        while True:
            path = "/v1.0/iot-01/associated-users/devices?"
            if last_row_key:
                path += f"last_row_key={last_row_key}&"
            path += "size=100"

            resp = await self._request("GET", path)

            if not resp.get("success"):
                _LOGGER.error("Failed to list devices: %s", resp.get("msg"))
                return []

            # Response structure: result.devices (list)
            result = resp.get("result", {})
            if not isinstance(result, dict):
                all_devices.extend(result)
                break

            page = result.get("devices") or []
            all_devices.extend(page)
            last_row_key = result.get("last_row_key")

            if not result.get("has_more") or not page or not last_row_key:
                break

        devices = []
        for device in all_devices:
            category = device.get("category", "")
            if category in LOCK_CATEGORIES:
                devices.append({
                    "id": device["id"],
                    "name": device.get("name", device["id"]),
                    "category": category,
                    "model": device.get("model", ""),
                    "product_name": device.get("product_name", ""),
                })

        return devices

    async def async_check_remote_unlock(self, device_id: str) -> bool:
        """Check if remote unlock without password is enabled."""
        path = REMOTE_UNLOCKS_ENDPOINT.format(device_id=device_id)
        resp = await self._request("GET", path)

        if not resp.get("success"):
            _LOGGER.warning("Could not check remote unlock status: %s", resp.get("msg"))
            return True  # Assume enabled if we can't check

        for unlock_type in resp.get("result", []):
            if unlock_type.get("remote_unlock_type") == "remoteUnlockWithoutPwd":
                return unlock_type.get("open", False)

        return False

    async def async_unlock(self, device_id: str) -> None:
        """Unlock the door. Raises TuyaCommandError if Tuya refuses."""
        await self._async_operate(device_id, True)

    async def async_lock(self, device_id: str) -> None:
        """Lock the door. Raises TuyaCommandError if Tuya refuses."""
        await self._async_operate(device_id, False)

    async def _async_operate(self, device_id: str, open_door: bool) -> None:
        """Run the ticket flow. Success only means Tuya accepted the command."""
        try:
            ticket = await self._request("POST", TICKET_ENDPOINT.format(device_id=device_id))
            if not ticket.get("success"):
                raise TuyaCommandError(ticket.get("msg") or "Tuya refused to issue a ticket")

            result = await self._request(
                "POST",
                DOOR_OPERATE_ENDPOINT.format(device_id=device_id),
                {"ticket_id": ticket["result"]["ticket_id"], "open": open_door},
            )
            if not result.get("success"):
                raise TuyaCommandError(result.get("msg") or "Tuya refused the command")
        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, KeyError, ValueError) as err:
            raise TuyaCommandError(f"Could not reach Tuya ({type(err).__name__})") from err

    async def async_get_status(self, device_id: str) -> dict[str, object] | None:
        """Fetch all current datapoints for a device as a {code: value} dict.

        Returns None on error. Shared by the lock entity and the
        coordinator-backed diagnostic entities so there's a single place
        that knows how to read the status endpoint.
        """
        path = STATUS_ENDPOINT.format(device_id=device_id)
        resp = await self._request("GET", path)

        if not resp.get("success"):
            _LOGGER.error("Failed to get status: %s", resp.get("msg"))
            return None

        return {dp["code"]: dp["value"] for dp in resp.get("result", [])}


def derive_unlocked_state(dps: dict[str, object]) -> bool | None:
    """Return True if unlocked, False if locked, None if the lock doesn't say.

    For the tested lock, Tuya's specification documents closed_opened as
    ["closed", "unknown"] while the device also reports "opened". Only the
    two definite values are trusted: anything else must never read as locked.
    """
    motor = dps.get("lock_motor_state")
    if isinstance(motor, bool):
        return motor

    return {"opened": True, "closed": False}.get(dps.get("closed_opened"))

"""Data update coordinator for a single Tilt roller shade.

Each shade is polled over BLE by opening a brief, on-demand session through the
vendored ``smartblinds_ble.tilt`` library. The BLE client is built from a live
Home Assistant ``BLEDevice`` each session, so connections route transparently
through whichever ESPHome Bluetooth Proxy is in range. Sessions are short and
serialized (never persistent) to spare the solar battery and avoid locking the
shade away from the Tilt app.
"""

from __future__ import annotations

import logging

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from smartblinds_ble.tilt import (
    PositionVerificationPending,
    ShadeStatus,
    TiltProtocolError,
    TiltShadeClient,
)

from .const import (
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    FULL_SPEED,
    IDLE_POLL_INTERVALS,
    IDLE_POLLS_BEFORE_BACKOFF,
    MANUFACTURER,
    MODEL,
    POSITION_TRAVEL_TIME,
    SLOW_SETTLE_SECONDS,
)

_LOGGER = logging.getLogger(__name__)

type SmartBlindsConfigEntry = ConfigEntry[SmartBlindsCoordinator]


class SmartBlindsCoordinator(DataUpdateCoordinator[ShadeStatus]):
    """Poll one Tilt shade and issue position writes on demand."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        address: str,
        name: str,
        pairing_key: bytes,
    ) -> None:
        super().__init__(hass, _LOGGER, name=name, update_interval=DEFAULT_POLL_INTERVAL)
        self.address = address
        self.device_name = name
        self._pairing_key = pairing_key
        self._arrival_unsub: CALLBACK_TYPE | None = None
        self._identical_reads = 0
        # Single shared device identity so cover + sensor name the device consistently
        # regardless of which platform registers it first.
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, address)},
            connections={(CONNECTION_BLUETOOTH, address)},
            name=name,
            manufacturer=MANUFACTURER,
            model=MODEL,
        )

    def _make_client(self, *, allow_position_writes: bool) -> TiltShadeClient:
        """Build a client that resolves a fresh proxy-routed BLEDevice per session."""
        address = self.address
        hass = self.hass
        name = self.device_name

        async def factory(_address: str, *, timeout: float, **_kwargs: object) -> BleakClient:
            device = bluetooth.async_ble_device_from_address(hass, address, connectable=True)
            if device is None:
                raise BleakError(f"{address} is not currently reachable over BLE")
            # establish_connection() rather than BleakClient.connect(): it retries
            # through whichever ESPHome proxy is in range and, crucially, releases
            # the proxy's connection slot when an attempt fails. A raw connect()
            # leaks slots on failure, which is how a marginal-RSSI shade can wedge a
            # proxy and take every shade behind it offline.
            return await establish_connection(BleakClient, device, name, timeout=timeout)

        return TiltShadeClient(
            address,
            self._pairing_key,
            shade_id=address,
            allow_position_writes=allow_position_writes,
            client_factory=factory,
        )

    async def _async_update_data(self) -> ShadeStatus:
        try:
            status = await self._make_client(allow_position_writes=False).read_status()
        except (BleakError, TiltProtocolError, TimeoutError) as err:
            # A failure is news: poll at full rate until the shade is answering again.
            self._set_poll_interval(0)
            raise UpdateFailed(f"Could not read shade {self.address}: {err}") from err

        if status == self.data:
            self._identical_reads += 1
        else:
            self._identical_reads = 0
        self._set_poll_interval(self._identical_reads // IDLE_POLLS_BEFORE_BACKOFF)
        return status

    def _set_poll_interval(self, step: int) -> None:
        """Move to a rung of the idle-backoff ladder, clamped to its ends."""
        interval = IDLE_POLL_INTERVALS[min(max(step, 0), len(IDLE_POLL_INTERVALS) - 1)]
        if interval != self.update_interval:
            _LOGGER.debug(
                "%s: polling every %s after %d identical reads",
                self.device_name,
                interval,
                self._identical_reads,
            )
            self.update_interval = interval

    async def async_set_position(
        self, position_percent: int, *, speed: int = FULL_SPEED
    ) -> None:
        """Move the shade to a target percent and converge state on the read-back."""
        settle = {"settle_seconds": SLOW_SETTLE_SECONDS} if speed < FULL_SPEED else {}
        try:
            status, _moved = await self._make_client(
                allow_position_writes=True
            ).set_position_and_read_status(position_percent, speed=speed, **settle)
        except PositionVerificationPending as err:
            # The shade answered but never moved toward the target: a stuck
            # motor, an obstruction, or a rejected command. Keep the position it
            # reported and fail the action with a readable message rather than
            # letting the exception surface as a traceback in an automation.
            self.async_set_updated_data(err.status)
            # It may only have been slow to start, so look again later.
            self._schedule_arrival_refresh(position_percent)
            raise HomeAssistantError(
                f"{self.device_name} did not move toward {position_percent}%"
                f" (still reporting {err.status.position_percent}%)"
            ) from err
        except (BleakError, TiltProtocolError, TimeoutError) as err:
            raise HomeAssistantError(f"Could not move {self.device_name}: {err}") from err

        # Somebody is using this shade, so stop coasting on the idle ladder.
        self._identical_reads = 0
        self._set_poll_interval(0)
        self.async_set_updated_data(status)
        if status.position_percent != position_percent:
            # Accepted and still travelling — the write returns long before the
            # motor arrives, so re-read once it should have finished.
            self._schedule_arrival_refresh(position_percent)

    def _schedule_arrival_refresh(self, target_percent: int) -> None:
        """Re-read the shade until it reaches the target or stops moving."""
        self._cancel_arrival_refresh()

        async def _refresh(_now) -> None:
            self._arrival_unsub = None
            before = self.data.raw_position
            await self.async_refresh()
            if (
                self.last_update_success
                and self.data.raw_position != before
                and self.data.position_percent != target_percent
                # A newer move, or an unload, may have landed during the read.
                and self._arrival_unsub is None
                and not self._shutdown_requested
            ):
                self._schedule_arrival_refresh(target_percent)

        self._arrival_unsub = async_call_later(self.hass, POSITION_TRAVEL_TIME, _refresh)

    @callback
    def _cancel_arrival_refresh(self) -> None:
        if self._arrival_unsub is not None:
            self._arrival_unsub()
            self._arrival_unsub = None

    async def async_shutdown(self) -> None:
        """Drop any pending arrival re-read when the entry unloads."""
        self._cancel_arrival_refresh()
        await super().async_shutdown()

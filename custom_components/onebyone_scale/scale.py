"""Protocol + BLE connection handling for the 1byone Health Scale."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from bleak.backends.device import BLEDevice
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    ADVERTISEMENT_FRESH_SECONDS,
    CONNECT_TIMEOUT_SECONDS,
    DEDUP_SECONDS,
    DEDUP_WEIGHT_DELTA,
    EVENT_MEASUREMENT,
    FINAL_DISCONNECT_SECONDS,
    FINAL_STATUSES,
    HISTORY_CLEAR,
    HISTORY_MAX_AGE_SECONDS,
    HISTORY_REQUEST,
    IDLE_DISCONNECT_SECONDS,
    RECONNECT_INTERVAL_SECONDS,
    UUID_FFF1,
    UUID_FFF4,
    WEIGHT_UNIT_KG,
)

_LOGGER = logging.getLogger(__name__)


def _xor(data: bytes) -> int:
    x = 0
    for b in data:
        x ^= b
    return x & 0xFF


def build_mode_unit_cmd(unit: int = WEIGHT_UNIT_KG, group: int = 0x01) -> bytes:
    """Build the `FD 37 <unit> <group> ... XOR` mode/unit command."""
    payload = bytearray([0xFD, 0x37, unit, group, 0, 0, 0, 0, 0, 0, 0])
    payload[-1] = _xor(payload[:-1])
    return bytes(payload)


def build_clock_cmd() -> bytes:
    """Build the `F1 <YYYY be> MM dd HH mm ss` clock-sync command."""
    now = datetime.now(tz=dt_util.DEFAULT_TIME_ZONE)
    return bytes(
        [
            0xF1,
            (now.year >> 8) & 0xFF,
            now.year & 0xFF,
            now.month,
            now.day,
            now.hour,
            now.minute,
            now.second,
        ]
    )


def parse_cf_frame(data: bytes) -> dict:
    """Parse a CF measurement frame received on 0xFFF4."""
    # Weight: uint16 LE at bytes[3:5], units of 0.01 kg.
    weight_kg = (data[3] | (data[4] << 8)) / 100.0
    # Impedance: ((b2 << 8) + b1) * 0.1 ohm.
    impedance = ((data[2] << 8) + data[1]) * 0.1
    # Impedance 0 on a settled frame: not measured (e.g. socks), weight still valid.
    stabilized = data[9] in FINAL_STATUSES

    result: dict = {
        "weight_kg": round(weight_kg, 2),
        "stabilized": stabilized,
    }
    if stabilized and impedance:
        result["impedance_ohm"] = round(impedance, 1)

    # History frames (>= 18 bytes) embed a timestamp: year BE at [11:13], then
    # month, day, hour, minute, second. Naive local time (the scale's clock).
    if len(data) >= 18:
        year = (data[11] << 8) | data[12]
        try:
            result["device_time"] = datetime(
                year,
                data[13],
                data[14],
                data[15],
                data[16],
                data[17],
                tzinfo=dt_util.DEFAULT_TIME_ZONE,
            )
        except ValueError:
            pass

    return result


class OneByoneScale:
    """Manage the on-demand BLE connection and decoded state for one scale."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, address: str, name: str
    ) -> None:
        """Initialize the scale."""
        self.hass = hass
        self.entry = entry
        self.address = address
        self.name = name

        self._ble_device: BLEDevice | None = None
        self._client: BleakClientWithServiceCache | None = None
        self._lock = asyncio.Lock()
        self._connecting = False
        self._disconnect_handle: asyncio.TimerHandle | None = None
        self._reconnect_unsub: Callable[[], None] | None = None
        self._update_callbacks: list[Callable[[], None]] = []
        # Monotonic time of the last advertisement, to gate periodic reconnects.
        self._last_adv_mono = 0.0
        # History-read state for the current connection.
        self._history_mode = False
        self._history_seen = 0
        # De-duplication of the last event we fired (across connections).
        self._last_fired_at: datetime | None = None
        self._last_fired_weight: float | None = None

        # Settled live weigh-in without impedance, held back until we know that no
        # impedance follows: (weight, time).
        self._pending_weight_only: tuple[float, datetime] | None = None

        # Latest decoded measurement (retained between connections).
        self.weight: float | None = None
        self.impedance: float | None = None
        self.last_measured: datetime | None = None

    @callback
    def register_callback(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Register a listener to be notified when new data arrives."""
        self._update_callbacks.append(cb)

        def _unregister() -> None:
            self._update_callbacks.remove(cb)

        return _unregister

    @callback
    def _notify_listeners(self) -> None:
        for cb in self._update_callbacks:
            cb()

    @callback
    def set_ble_device(self, ble_device: BLEDevice) -> None:
        """Store the most recent BLEDevice for connections."""
        self._ble_device = ble_device

    @callback
    def async_start(self) -> None:
        """Start the periodic reconnect safety net."""
        self._reconnect_unsub = async_track_time_interval(
            self.hass,
            self._async_periodic_connect,
            timedelta(seconds=RECONNECT_INTERVAL_SECONDS),
        )

    @callback
    def _async_periodic_connect(self, _now: datetime) -> None:
        """Retry connecting, but only while the scale is advertising."""
        if self.hass.loop.time() - self._last_adv_mono > ADVERTISEMENT_FRESH_SECONDS:
            return
        self.async_request_connect()

    @callback
    def async_on_advertisement(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        """Handle a new advertisement: refresh device and connect if idle."""
        self._ble_device = service_info.device
        self._last_adv_mono = self.hass.loop.time()
        self.async_request_connect()

    @callback
    def async_request_connect(self) -> None:
        """Schedule a connection attempt if not already connected/connecting."""
        if self._connecting or (self._client and self._client.is_connected):
            return
        self.entry.async_create_background_task(
            self.hass, self._async_connect(), f"{self.address} connect"
        )

    async def _async_connect(self) -> None:
        async with self._lock:
            if self._client and self._client.is_connected:
                return
            self._connecting = True
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
                    await self._async_connect_locked()
            except Exception as err:  # noqa: BLE001 - transient BLE errors are common
                _LOGGER.debug("%s: connection attempt failed: %s", self.address, err)
                client = self._client
                self._client = None
                if client is not None and client.is_connected:
                    with contextlib.suppress(Exception):
                        await client.disconnect()
            finally:
                self._connecting = False

    async def _async_connect_locked(self) -> None:
        ble_device = self._ble_device or bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if ble_device is None:
            _LOGGER.debug("%s: no connectable BLE device yet", self.address)
            return

        client = await establish_connection(
            BleakClientWithServiceCache,
            ble_device,
            self.name,
            self._on_disconnected,
            ble_device_callback=lambda: self._ble_device,
        )
        self._client = client
        self._history_mode = False
        self._history_seen = 0

        await client.start_notify(UUID_FFF4, self._on_notify)
        await client.write_gatt_char(UUID_FFF1, build_mode_unit_cmd(), response=True)
        await client.write_gatt_char(UUID_FFF1, build_clock_cmd(), response=True)
        # Read any measurement taken while we were disconnected (this catches
        # weigh-ins we connect too late to see live).
        self._history_mode = True
        await client.write_gatt_char(UUID_FFF1, HISTORY_REQUEST, response=True)
        self._schedule_disconnect(IDLE_DISCONNECT_SECONDS)
        _LOGGER.debug("%s: connected and handshake sent", self.address)

    @callback
    def _on_disconnected(self, _client: BleakClientWithServiceCache) -> None:
        _LOGGER.debug("%s: disconnected", self.address)
        self._flush_weight_only()
        self._client = None
        if self._disconnect_handle is not None:
            self._disconnect_handle.cancel()
            self._disconnect_handle = None

    @callback
    def _on_notify(self, _sender, data: bytearray) -> None:
        payload = bytes(data)

        # 2-byte frames are setup ACKs/markers.
        if len(payload) == 2:
            # End-of-history marker: clear the scale's history and go live.
            if self._history_mode and payload == HISTORY_REQUEST:
                self._history_mode = False
                if self._history_seen:
                    self._async_write(HISTORY_CLEAR)
                self._schedule_disconnect(IDLE_DISCONNECT_SECONDS)
            return

        if not (payload and payload[0] == 0xCF and len(payload) >= 11):
            return

        parsed = parse_cf_frame(payload)
        device_time = parsed.get("device_time")
        _LOGGER.debug(
            "%s: CF frame (history_mode=%s): %s",
            self.address,
            self._history_mode,
            parsed,
        )

        # A frame with an embedded timestamp is a stored history entry.
        if device_time is not None:
            if self._history_mode:
                self._history_seen += 1
            age = (
                datetime.now(tz=dt_util.DEFAULT_TIME_ZONE) - device_time
            ).total_seconds()
            if not 0 <= age <= HISTORY_MAX_AGE_SECONDS:
                return  # stale stored history (or clock skew) -> ignore
            ts = device_time
            self._report_final(
                parsed["weight_kg"], parsed.get("impedance_ohm"), ts, "history"
            )
            return

        # No timestamp -> a real-time frame from someone on the scale. These can
        # arrive even while we are still in the history-read phase, so report
        # them regardless of history mode.
        weight = parsed["weight_kg"]
        pending = self._pending_weight_only
        if pending is not None and abs(weight - pending[0]) >= DEDUP_WEIGHT_DELTA:
            self._flush_weight_only()  # that person stepped off
        self.weight = weight

        if "impedance_ohm" in parsed:
            self._pending_weight_only = None
            self._report_final(
                weight, parsed["impedance_ohm"], dt_util.utcnow(), "live"
            )
            self._schedule_disconnect(FINAL_DISCONNECT_SECONDS)
            return

        # The scale may settle without impedance and send it seconds later. Firing
        # now would make de-duplication drop the complete measurement.
        if parsed["stabilized"] and weight > 0 and self._pending_weight_only is None:
            self._pending_weight_only = (weight, dt_util.utcnow())
        self._notify_listeners()
        self._schedule_disconnect(IDLE_DISCONNECT_SECONDS)

    @callback
    def _flush_weight_only(self) -> None:
        """Report the held-back weigh-in, now that no impedance will follow."""
        if self._pending_weight_only is None:
            return
        weight, ts = self._pending_weight_only
        self._pending_weight_only = None
        self._report_final(weight, None, ts, "live")

    @callback
    def _report_final(
        self,
        weight: float,
        impedance: float | None,
        ts: datetime,
        source: str,
    ) -> None:
        """Store a finalized measurement and fire an event (de-duplicated)."""
        self.weight = weight
        if impedance is not None:
            self.impedance = impedance
        self.last_measured = ts
        self._notify_listeners()

        now = dt_util.utcnow()
        if (
            self._last_fired_at is not None
            and (now - self._last_fired_at).total_seconds() < DEDUP_SECONDS
            and self._last_fired_weight is not None
            and abs(weight - self._last_fired_weight) < DEDUP_WEIGHT_DELTA
        ):
            _LOGGER.debug(
                "%s: %s measurement %.2f kg suppressed (duplicate)",
                self.address,
                source,
                weight,
            )
            return

        self._last_fired_at = now
        self._last_fired_weight = weight
        _LOGGER.debug(
            "%s: firing %s event (%s): %.2f kg, %s ohm",
            self.address,
            EVENT_MEASUREMENT,
            source,
            weight,
            impedance,
        )
        # The event carries the impedance of THIS measurement (None if the scale
        # did not measure it), not the retained sensor value: a reading without
        # impedance must not inherit the previous person's.
        self.hass.bus.async_fire(
            EVENT_MEASUREMENT,
            {
                "address": self.address,
                "name": self.name,
                "weight": weight,
                "impedance": impedance,
                "timestamp": ts.isoformat(),
            },
        )

    @callback
    def _async_write(self, data: bytes) -> None:
        """Fire-and-forget write to the command characteristic."""
        client = self._client
        if client is None or not client.is_connected:
            return

        async def _write() -> None:
            try:
                await client.write_gatt_char(UUID_FFF1, data, response=True)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("%s: write failed: %s", self.address, err)

        self.entry.async_create_background_task(
            self.hass, _write(), f"{self.address} write"
        )

    @callback
    def _schedule_disconnect(self, delay: float) -> None:
        if self._disconnect_handle is not None:
            self._disconnect_handle.cancel()
        self._disconnect_handle = self.hass.loop.call_later(
            delay,
            lambda: self.entry.async_create_background_task(
                self.hass, self._async_disconnect(), f"{self.address} disconnect"
            ),
        )

    async def _async_disconnect(self) -> None:
        if self._disconnect_handle is not None:
            self._disconnect_handle.cancel()
            self._disconnect_handle = None
        client = self._client
        self._client = None
        if client and client.is_connected:
            try:
                await client.disconnect()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("%s: disconnect error: %s", self.address, err)

    async def async_stop(self) -> None:
        """Tear down the connection (called on unload)."""
        if self._reconnect_unsub is not None:
            self._reconnect_unsub()
            self._reconnect_unsub = None
        await self._async_disconnect()

"""The Chandler Water System integration."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_ADDRESS,
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)

from .client import (
    ChandlerAuthError,
    ChandlerClient,
    ChandlerConnectionError,
    ChandlerWriteError,
    DeviceData,
)
from .const import (
    CONF_ACTIVE_FLOW_POLL_INTERVAL,
    CONF_AUTH_TOKEN,
    CONF_AUTO_SYNC_CLOCK,
    CONF_CLOCK_SYNC_THRESHOLD,
    CONF_DEVICE_NAME,
    CONF_POLL_INTERVAL,
    DEFAULT_ACTIVE_FLOW_POLL_INTERVAL,
    DEFAULT_AUTO_SYNC_CLOCK,
    DEFAULT_CLOCK_SYNC_THRESHOLD,
    DEFAULT_NAME,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    _clock_drift_seconds,
    clock_payload,
)
from .protocol import PacketError
from .services import async_setup_services, async_unload_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]

# Retain last good data across brief transient BLE misses (e.g. phone app in use)
# before marking entities unavailable.
MAX_CONSECUTIVE_FAILURES = 3
# Upper bound for exponential backoff after repeated poll failures.
MAX_BACKOFF_INTERVAL = 900  # 15 minutes
# Minimum interval between automatic clock-sync writes so a valve that ignores
# clock writes cannot cause repeated writes on every poll.
AUTO_CLOCK_SYNC_COOLDOWN = 3600.0  # 1 hour
# Minimum drift threshold when the valve omits seconds ("ds") from its dump.
NO_SECONDS_MIN_DRIFT = 90
# Clock jumps at or above this threshold suggest a full valve board reboot and
# are logged at WARNING so they remain visible under default HA log settings.
CLOCK_REBOOT_WARNING_DRIFT = 600  # 10 minutes
# Settle delay after EVENT_HOMEASSISTANT_STARTED before the first BLE poll so
# we avoid connecting while Home Assistant and ESPHome proxies are still booting.
STARTUP_POLL_DELAY = 15.0  # seconds


def _lookup_device(
    dev_reg: dr.DeviceRegistry,
    identifier: tuple[str, str],
    config_entry_id: str | None,
) -> dr.DeviceEntry | None:
    """Look up the main device using the scoped HA 2026+ API when available."""
    by_identifier = getattr(dev_reg, "async_get_device_by_identifier", None)
    if by_identifier is not None and config_entry_id is not None:
        return by_identifier(identifier, config_entry_id)
    return dev_reg.async_get_device(identifiers={identifier})


class ChandlerDataUpdateCoordinator(DataUpdateCoordinator[DeviceData | None]):
    """Coordinator managing short-lived BLE polls and writes for a Chandler valve."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        auth_token: str,
        device_name: str,
        *,
        poll_interval: int = DEFAULT_POLL_INTERVAL,
        active_flow_poll_interval: int = DEFAULT_ACTIVE_FLOW_POLL_INTERVAL,
        auto_sync_clock: bool = DEFAULT_AUTO_SYNC_CLOCK,
        clock_sync_threshold: int = DEFAULT_CLOCK_SYNC_THRESHOLD,
        config_entry_id: str | None = None,
        defer_until_started: bool = False,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"Chandler {device_name}",
            update_interval=timedelta(seconds=poll_interval),
        )
        self._address = address
        self._auth_token = auth_token
        self._device_name = device_name
        self._poll_interval = poll_interval
        self._active_flow_poll_interval = active_flow_poll_interval
        self._auto_sync_clock = auto_sync_clock
        self._clock_sync_threshold = clock_sync_threshold
        self._config_entry_id = config_entry_id
        self._startup_ready = not defer_until_started

        self._client: ChandlerClient | None = None
        self._closing = False
        self._consecutive_failures = 0
        self._last_clock_sync_monotonic: float = 0.0
        self._last_device_meta: tuple[str | None, ...] | None = None

    @property
    def client(self) -> ChandlerClient | None:
        """Return the Bluetooth client."""
        return self._client

    @property
    def address(self) -> str:
        """Return the device address."""
        return self._address

    @property
    def consecutive_failures(self) -> int:
        """Number of consecutive failed polls since the last good reading."""
        return self._consecutive_failures

    def _get_ble_device(self) -> Any:
        """Look up a fresh connectable BLEDevice from Home Assistant."""
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self._address, connectable=True
        )
        if ble_device is None:
            raise UpdateFailed(
                f"Device {self._address} not found. "
                "Is it powered on and in range?"
            )
        return ble_device

    def _ensure_client(self, ble_device: Any) -> ChandlerClient:
        """Return the ChandlerClient, creating or refreshing its BLEDevice."""
        if self._client is None:
            self._client = ChandlerClient(
                ble_device=ble_device,
                auth_token=self._auth_token,
            )
        else:
            self._client.set_ble_device(ble_device)
        return self._client

    def _apply_next_poll_interval(self, data: DeviceData) -> None:
        """Choose normal vs active-flow poll cadence based on live flow."""
        if (
            self._active_flow_poll_interval > 0
            and not data.regen_active
            and data.present_flow is not None
            and data.present_flow > 0
        ):
            target = min(self._poll_interval, self._active_flow_poll_interval)
        else:
            target = self._poll_interval

        new_interval = timedelta(seconds=target)
        if self.update_interval != new_interval:
            _LOGGER.debug("Adjusting poll interval to %ss", target)
            self.update_interval = new_interval

    def _apply_failure_backoff(self) -> int:
        """Back off poll cadence after failures so we never hammer the valve."""
        exponent = min(max(self._consecutive_failures - 1, 0), 4)
        backoff = min(MAX_BACKOFF_INTERVAL, self._poll_interval * (2**exponent))
        self.update_interval = timedelta(seconds=backoff)
        return backoff

    def _maybe_clock_sync_payload(self, data: DeviceData) -> dict[str, int] | None:
        """Return a clock-sync payload if auto-sync is enabled and clock drifted."""
        if not self._auto_sync_clock:
            return None
        if data.regen_active:
            return None

        drift = _clock_drift_seconds(data)
        if drift is None:
            return None

        effective_threshold = (
            max(self._clock_sync_threshold, NO_SECONDS_MIN_DRIFT)
            if data.time_seconds is None
            else self._clock_sync_threshold
        )
        if abs(drift) < effective_threshold:
            return None

        now_mono = asyncio.get_running_loop().time()
        if (
            self._last_clock_sync_monotonic > 0
            and (now_mono - self._last_clock_sync_monotonic)
            < AUTO_CLOCK_SYNC_COOLDOWN
        ):
            return None

        self._last_clock_sync_monotonic = now_mono
        payload = clock_payload()
        if abs(drift) >= CLOCK_REBOOT_WARNING_DRIFT:
            _LOGGER.warning(
                "Valve clock jumped by %+ds (possible valve board reboot); "
                "syncing to %02d:%02d:%02d",
                drift,
                payload["dh"],
                payload["dm"],
                payload["ds"],
            )
        else:
            _LOGGER.info(
                "Valve clock drifted by %+ds (threshold %ds); "
                "syncing to %02d:%02d:%02d",
                drift,
                effective_threshold,
                payload["dh"],
                payload["dm"],
                payload["ds"],
            )
        return payload

    def _warn_on_counter_rollback(self, data: DeviceData) -> None:
        """Log a warning if lifetime total gallons steps backward (board reboot)."""
        prev = self.data
        if prev is None:
            return
        prev_total = prev.total_gallons_value
        new_total = data.total_gallons_value
        if prev_total is not None and new_total is not None and new_total < prev_total:
            _LOGGER.warning(
                "Total gallons rolled back from %.2f to %.2f (-%.2f gal) — "
                "valve board likely rebooted to its last EEPROM checkpoint",
                prev_total,
                new_total,
                prev_total - new_total,
            )

    def _update_device_registry(self, data: DeviceData) -> None:
        """Populate HA device metadata (firmware, serial, model, series)."""
        meta = (
            data.firmware_version_text,
            data.valve_series_text,
            data.valve_type_text,
            data.serial_number,
        )
        if meta == self._last_device_meta or not any(meta):
            return

        dev_reg = dr.async_get(self.hass)
        device = _lookup_device(
            dev_reg, (DOMAIN, self._address), self._config_entry_id
        )
        if device is None:
            return

        updates: dict[str, Any] = {}
        if data.firmware_version_text:
            updates["sw_version"] = data.firmware_version_text
        if data.valve_series_text:
            updates["hw_version"] = data.valve_series_text
        if data.valve_type_text:
            updates["model"] = data.valve_type_text
        if data.serial_number:
            updates["serial_number"] = data.serial_number

        if updates:
            dev_reg.async_update_device(device.id, **updates)
        self._last_device_meta = meta

    async def _async_update_data(self) -> DeviceData | None:
        """Perform one bounded short-lived BLE poll and return fresh data."""
        if self._closing:
            if self.data is not None:
                return self.data
            raise UpdateFailed("Integration is shutting down")
        if not self._startup_ready:
            _LOGGER.debug(
                "Deferring BLE poll for %s until Home Assistant finishes starting",
                self._address,
            )
            return self.data
        try:
            ble_device = self._get_ble_device()
            client = self._ensure_client(ble_device)
            data = await client.async_poll(
                ble_device=ble_device,
                post_poll_write=self._maybe_clock_sync_payload,
            )
        except ChandlerAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (UpdateFailed, ChandlerConnectionError, ChandlerWriteError) as err:
            self._consecutive_failures += 1
            backoff = self._apply_failure_backoff()
            if (
                self.data is not None
                and self._consecutive_failures < MAX_CONSECUTIVE_FAILURES
            ):
                _LOGGER.warning(
                    "Poll failed (%d/%d), keeping previous data "
                    "and retrying in %ds: %s",
                    self._consecutive_failures,
                    MAX_CONSECUTIVE_FAILURES,
                    backoff,
                    err,
                )
                return self.data
            raise UpdateFailed(f"Poll failed: {err}") from err
        except Exception as err:
            self._consecutive_failures += 1
            backoff = self._apply_failure_backoff()
            if (
                self.data is not None
                and self._consecutive_failures < MAX_CONSECUTIVE_FAILURES
            ):
                _LOGGER.warning(
                    "Unexpected poll error (%d/%d), retrying in %ds: %s",
                    self._consecutive_failures,
                    MAX_CONSECUTIVE_FAILURES,
                    backoff,
                    err,
                )
                return self.data
            raise UpdateFailed(f"Unexpected error polling device: {err}") from err

        self._warn_on_counter_rollback(data)
        self._consecutive_failures = 0
        self._apply_next_poll_interval(data)
        self._update_device_registry(data)
        return data

    async def async_write_keys(self, payload: dict[str, Any]) -> None:
        """Open a short BLE session, write keys, refresh entities, and close.

        The valve ignores writes that match its current value, so a successful
        call means the command was delivered, not necessarily that anything
        changed.
        """
        if self._closing:
            raise HomeAssistantError("Integration is shutting down")
        try:
            ble_device = self._get_ble_device()
            client = self._ensure_client(ble_device)
            data = await client.async_write_keys(payload, ble_device=ble_device)
        except ChandlerAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (
            UpdateFailed,
            ChandlerConnectionError,
            ChandlerWriteError,
            PacketError,
        ) as err:
            raise HomeAssistantError(
                f"Failed to send {payload} to the water system: {err}"
            ) from err

        self._consecutive_failures = 0
        self._apply_next_poll_interval(data)
        self._update_device_registry(data)
        self.async_set_updated_data(data)

    def mark_startup_ready(self) -> None:
        """Allow scheduled BLE polling once Home Assistant startup settles."""
        self._startup_ready = True

    async def async_force_refresh(self) -> None:
        """Reset backoff and trigger an immediate poll."""
        self._startup_ready = True
        self.update_interval = timedelta(seconds=self._poll_interval)
        await self.async_request_refresh()

    async def async_disconnect(self) -> None:
        """Stop future polls and release any active BLE session cleanly."""
        self._closing = True
        client = self._client
        if client is not None:
            try:
                await client.disconnect()
            finally:
                if self._client is client:
                    self._client = None


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Chandler Water System from a config entry."""
    _LOGGER.info("Setting up Chandler Water System integration")

    address = entry.data[CONF_ADDRESS]
    device_name = entry.data.get(CONF_DEVICE_NAME, DEFAULT_NAME)
    auth_token = entry.data[CONF_AUTH_TOKEN]
    defer_startup = hass.state is not CoreState.running

    if not defer_startup:
        ble_device = bluetooth.async_ble_device_from_address(
            hass, address, connectable=True
        )
        if ble_device is None:
            raise ConfigEntryNotReady(
                f"Device {address} not found. Is it powered on and in range?"
            )

    options = entry.options
    coordinator = ChandlerDataUpdateCoordinator(
        hass=hass,
        address=address,
        auth_token=auth_token,
        device_name=device_name,
        poll_interval=int(options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)),
        active_flow_poll_interval=int(
            options.get(
                CONF_ACTIVE_FLOW_POLL_INTERVAL, DEFAULT_ACTIVE_FLOW_POLL_INTERVAL
            )
        ),
        auto_sync_clock=bool(
            options.get(CONF_AUTO_SYNC_CLOCK, DEFAULT_AUTO_SYNC_CLOCK)
        ),
        clock_sync_threshold=int(
            options.get(CONF_CLOCK_SYNC_THRESHOLD, DEFAULT_CLOCK_SYNC_THRESHOLD)
        ),
        config_entry_id=entry.entry_id,
        defer_until_started=defer_startup,
    )

    cancel_startup_timer: CALLBACK_TYPE | None = None

    def _cancel_startup_timer() -> None:
        nonlocal cancel_startup_timer
        if cancel_startup_timer is not None:
            cancel_startup_timer()
            cancel_startup_timer = None

    async def _async_handle_stop(_event: Event) -> None:
        """Release any active BLE session with 'R' before HA tears down proxies."""
        _cancel_startup_timer()
        await coordinator.async_disconnect()

    entry.async_on_unload(_cancel_startup_timer)
    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_handle_stop)
    )

    if not defer_startup:
        await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "device_name": device_name,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Populate device registry metadata once entities have created the device.
    if coordinator.data is not None:
        coordinator._update_device_registry(coordinator.data)

    async_setup_services(hass)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    if defer_startup:

        async def _async_run_initial_poll(_now: Any) -> None:
            nonlocal cancel_startup_timer
            cancel_startup_timer = None
            coordinator.mark_startup_ready()
            await coordinator.async_refresh()

        @callback
        def _async_schedule_initial_poll(_event: Event) -> None:
            nonlocal cancel_startup_timer
            if STARTUP_POLL_DELAY <= 0:
                coordinator.mark_startup_ready()
                hass.async_create_task(coordinator.async_refresh())
                return
            cancel_startup_timer = async_call_later(
                hass, STARTUP_POLL_DELAY, _async_run_initial_poll
            )

        _LOGGER.info(
            "Deferring initial BLE poll for %s until %.0fs after HA startup completes",
            address,
            STARTUP_POLL_DELAY,
        )
        entry.async_on_unload(
            hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, _async_schedule_initial_poll
            )
        )

    _LOGGER.info("Chandler Water System integration setup complete")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.info("Unloading Chandler Water System integration")

    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, PLATFORMS
    )

    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id)
        coordinator: ChandlerDataUpdateCoordinator = data["coordinator"]
        await coordinator.async_disconnect()

        if not hass.data[DOMAIN]:
            async_unload_services(hass)

    return unload_ok

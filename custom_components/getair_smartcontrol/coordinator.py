"""DataUpdateCoordinator für getAir SmartControl."""
import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api_client import GetAirAPIClient

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(seconds=60)

# Number of consecutive failed updates that are bridged with the last known data.
# After that, entities become unavailable so a real outage is visible in HA.
MAX_CACHED_FAILURES = 3

# A running zone whose runtime counter (whole hours) does not change for this long
# is reported as "data frozen": the cloud no longer receives values from that zone
# (seen on 2026-12-03/04: zone 2 frozen for days, writes failed with "Service not
# connected"). The counter of a running fan normally ticks once per hour.
STALE_AFTER_SECONDS = 6 * 3600


class _FetchFailed(Exception):
    """Internal: device.fetch() could not read any data."""


class GetAirCoordinator(DataUpdateCoordinator):
    """Coordinator für getAir SmartControl API-Updates."""

    def __init__(
        self,
        hass: HomeAssistant,
        api_client: GetAirAPIClient,
        device_id: str,
        polling_interval: int = 60,
    ):
        """
        Initialize the coordinator.

        :param hass: Home Assistant instance
        :param api_client: API Client
        :param device_id: Device ID (MAC address)
        :param polling_interval: Polling interval in seconds
        """
        super().__init__(
            hass,
            _LOGGER,
            name="GetAir SmartControl",
            update_interval=timedelta(seconds=polling_interval),
        )
        self.api_client = api_client
        self.device_id = device_id
        # Zones that exist on the controller (filled by the first successful fetch)
        self.available_zones: list[int] = []
        self._consecutive_failures = 0
        # Frozen-zone detection: zone -> (last runtime value, monotonic time it was
        # first seen with that value while running, fan running at that poll)
        self._runtime_tracker: dict[int, tuple[Any, float, bool]] = {}
        self._stale_zones: set[int] = set()
        # DeviceInfo kwargs linking zone devices to the controller device.
        # Replaced in async_setup_entry by via_device_id on HA versions that support it.
        self.zone_via: dict[str, Any] = {"via_device": ("getair_smartcontrol", device_id)}
        _LOGGER.info(
            "Coordinator initialized for device %s with polling interval %ds",
            device_id,
            polling_interval,
        )

    async def _async_update_data(self) -> Dict[str, Any]:
        """
        Fetch data from the API.

        :return: Dictionary with device data
        :raises UpdateFailed: If API call fails
        """
        _LOGGER.debug("Starting data update for device %s", self.device_id)

        try:
            # (Expired tokens are refreshed by the API before each request;
            # a failed login is reported as UpdateFailed and retried on the next
            # interval instead of putting the entry into a permanent error state.)
            if self.api_client._api is None:
                connected = await self.hass.async_add_executor_job(self.api_client.connect)
                if not connected:
                    raise UpdateFailed("Could not authenticate with the getAir API")

            device_data = await self.hass.async_add_executor_job(self._fetch_device_data)
            self._update_stale_issues(device_data)

            _LOGGER.debug("Data update successful for device %s", self.device_id)
            return device_data

        except UpdateFailed:
            raise
        except Exception as err:
            _LOGGER.exception(
                "Unexpected error fetching data for device %s: %s",
                self.device_id,
                err,
            )
            raise UpdateFailed(f"Error communicating with getAir API: {err}")

    def _fetch_device_data(self) -> Dict[str, Any]:
        """
        Fetch device data from the API (runs in executor).

        :return: Dictionary with system and zone data
        """
        _LOGGER.debug("_fetch_device_data: Starting for device %s", self.device_id)

        try:
            # Get device object
            _LOGGER.debug("_fetch_device_data: Getting device object...")
            device = self.api_client.get_device(self.device_id, skip_fetch=True)

            if not device:
                _LOGGER.error("_fetch_device_data: get_device returned None for device %s", self.device_id)
                raise UpdateFailed("Could not get device from API - device object is None")

            _LOGGER.debug("_fetch_device_data: Device object obtained: %s", type(device).__name__)

            # Log available device methods for debugging
            self._log_device_methods(device)

            # Fetch latest data from API
            _LOGGER.debug("_fetch_device_data: Calling device.fetch()...")

            # Log device state before fetch
            try:
                _LOGGER.debug(
                    "_fetch_device_data: Device state before fetch - "
                    "device_id: %s, has _api: %s, has _system: %s",
                    getattr(device, 'device_id', 'N/A'),
                    hasattr(device, '_api'),
                    hasattr(device, '_system')
                )
            except Exception as debug_err:
                _LOGGER.debug("_fetch_device_data: Could not read device state: %s", debug_err)

            try:
                fetch_result = device.fetch()
                api = self.api_client._api

                # Re-authenticate only if the token was the problem (401 or expired).
                # Other failures (network, 5xx, 204) are not fixed by a new login and
                # would only burn the auth provider's rate limit (~5 logins/min).
                if not fetch_result and api is not None and (
                    api.last_status == 401 or not api.token_valid()
                ):
                    _LOGGER.warning(
                        "_fetch_device_data: Fetch failed with an invalid token (HTTP %s), re-authenticating",
                        api.last_status,
                    )
                    if self.api_client.connect():
                        # A brand-new token is sometimes rejected for a moment
                        time.sleep(1.0)
                        device = self.api_client.get_device(self.device_id, skip_fetch=True)
                        fetch_result = bool(device) and device.fetch()
                    else:
                        _LOGGER.error("_fetch_device_data: Re-authentication failed")

                if not fetch_result:
                    raise _FetchFailed(
                        f"last HTTP status {getattr(api, 'last_status', None)}, "
                        f"token valid: {api.token_valid() if api else False}"
                    )

            except _FetchFailed as fail:
                return self._handle_fetch_failure(str(fail))
            except Exception as fetch_exception:  # noqa: BLE001
                _LOGGER.warning(
                    "_fetch_device_data: Exception during device.fetch(): %s",
                    fetch_exception,
                    exc_info=True,
                )
                return self._handle_fetch_failure(f"{type(fetch_exception).__name__}: {fetch_exception}")

            self._consecutive_failures = 0

            _LOGGER.debug("_fetch_device_data: Successfully fetched data, compiling system info...")

            # Compile system data
            try:
                # Convert boot_time Unix timestamp to ISO format datetime with local timezone
                boot_time_unix = getattr(device, 'boot_time', None)
                boot_time_str = None
                if boot_time_unix:
                    try:
                        import homeassistant.util.dt as dt_util
                        boot_datetime = datetime.fromtimestamp(
                            boot_time_unix, tz=dt_util.DEFAULT_TIME_ZONE
                        )
                        boot_time_str = boot_datetime.isoformat()
                    except (ValueError, OSError, OverflowError) as e:
                        _LOGGER.warning("Could not convert boot_time: %s", e)
                        boot_time_str = str(boot_time_unix)

                # Convert notify_time Unix timestamp to ISO format datetime with local timezone
                notify_time_unix = getattr(device._system, 'notify_time', None)
                notify_time_str = None
                if notify_time_unix:
                    try:
                        import homeassistant.util.dt as dt_util
                        notify_datetime = datetime.fromtimestamp(
                            notify_time_unix, tz=dt_util.DEFAULT_TIME_ZONE
                        )
                        notify_time_str = notify_datetime.isoformat()
                    except (ValueError, OSError, OverflowError, TypeError) as e:
                        _LOGGER.warning("Could not convert notify_time: %s", e)
                        notify_time_str = str(notify_time_unix) if notify_time_unix else None

                # Compile all system information
                import homeassistant.util.dt as dt_util
                system_data = {
                    "system_id": device.device_id,
                    "system_type": device.system_type,
                    "system_type_name": getattr(device, 'system_type_name', device.system_type),
                    "system_version": getattr(device, 'system_version', ""),
                    "fw_version": device.fw_app_version_str,
                    "fw_app_version": getattr(device, 'fw_app_version', 0),
                    "air_quality": device.air_quality,
                    "air_pressure": device.air_pressure,
                    "humidity": device.indoor_humidity,
                    "temperature": device.indoor_temperature,
                    "runtime": device._system.runtime,
                    "boot_time": boot_time_str,
                    "iaq_accuracy": getattr(device._system, 'iaq_accuracy', None),
                    "num_zones": getattr(device._system, 'num_zones', 3),
                    "modelock": getattr(device._system, 'modelock', False),
                    "notification": getattr(device._system, 'notification', ""),
                    "notify_time": notify_time_str,
                    "supports_auto_update": getattr(device._system, 'supports_auto_update', False),
                    "auto_update_enabled": getattr(device._system, 'auto_update_enabled', False),
                    "last_update": datetime.now(tz=dt_util.DEFAULT_TIME_ZONE).isoformat(),
                    "connection_status": "online",
                }

                # Add time profiles info using the correct API methods
                _LOGGER.debug("_fetch_device_data: Fetching time profile names...")
                for i in range(1, 11):
                    profile_name_key = f"time_profile_{i}_name"
                    profile_data_key = f"time_profile_{i}_data"

                    try:
                        # Use the get_time_profile_name method instead of getattr
                        if hasattr(device, 'get_time_profile_name'):
                            profile_name = device.get_time_profile_name(i)
                            _LOGGER.debug("_fetch_device_data: Profile %d name: '%s'", i, profile_name)
                        else:
                            # Fallback to getattr if method doesn't exist
                            profile_name = getattr(device, profile_name_key, "")
                        
                        # Use the get_time_profile_data method if available
                        if hasattr(device, 'get_time_profile_data'):
                            profile_data = device.get_time_profile_data(i)
                        else:
                            profile_data = getattr(device, profile_data_key, None)

                        system_data[profile_name_key] = profile_name if profile_name else ""
                        system_data[profile_data_key] = profile_data

                    except Exception as profile_err:
                        _LOGGER.debug("_fetch_device_data: Could not get profile %d: %s", i, profile_err)
                        system_data[profile_name_key] = ""
                        system_data[profile_data_key] = None

                data = {
                    "system": system_data,
                    "zones": {},
                }
                _LOGGER.debug("_fetch_device_data: System data compiled successfully")
            except AttributeError as attr_err:
                _LOGGER.warning(
                    "_fetch_device_data: Missing attribute while accessing system data: %s. "
                    "This may indicate API changes. Returning cached data. "
                    "Available attributes: %s",
                    attr_err,
                    dir(device),
                )
                return self._handle_fetch_failure(f"missing attribute: {attr_err}")


            # Fetch data for each zone that exists on this controller
            # Keep the known zones if a fresh device object could not discover them
            # (entities exist for them and expect their keys in data["zones"])
            zone_indices = list(getattr(device, "zone_indices", None) or self.available_zones)
            if zone_indices != self.available_zones:
                _LOGGER.info("Available zones for %s: %s", self.device_id, zone_indices)
                self.available_zones = zone_indices
            data["system"]["has_system_service"] = getattr(device, "has_system", None)
            _LOGGER.debug("_fetch_device_data: Fetching data for zones %s...", zone_indices)
            for zone_idx in zone_indices:
                try:
                    _LOGGER.debug("_fetch_device_data: Selecting zone %d...", zone_idx)
                    device.select_zone(zone_idx)

                    zone_data = {
                        "name": device.name or f"Zone {zone_idx}",
                        "speed": device.speed,
                        "mode": device.mode,
                        "temperature": device.temperature,
                        "humidity": device.humidity,
                        "outdoor_temp": device.outdoor_temperature,
                        "outdoor_humidity": device.outdoor_humidity,
                        "runtime": device.runtime,
                        "last_filter_change": device.last_filter_change,
                        "target_temp": getattr(device, 'target_temp', None),
                        "target_hmdty_level": getattr(device, 'target_hmdty_level', None),
                        "auto_mode_voc": getattr(device, 'auto_mode_voc', False),
                        "auto_mode_silent": getattr(device, 'auto_mode_silent', False),
                        "mode_deadline": getattr(device, 'mode_deadline', 0),
                        "time_profile": getattr(device, 'active_time_profile', 0),
                        "zone_index": zone_idx,
                    }
                    data["zones"][zone_idx] = zone_data
                    _LOGGER.debug(
                        "_fetch_device_data: Zone %d data: name=%s, speed=%s, mode=%s, time_profile=%s",
                        zone_idx,
                        zone_data["name"],
                        zone_data["speed"],
                        zone_data["mode"],
                        zone_data["time_profile"],
                    )
                except Exception as zone_err:
                    _LOGGER.warning(
                        "_fetch_device_data: Error fetching zone %d data: %s. Skipping zone.",
                        zone_idx,
                        zone_err,
                    )
                    # Still add the zone with minimal data
                    data["zones"][zone_idx] = {
                        "name": f"Zone {zone_idx}",
                        "zone_index": zone_idx,
                    }

            self._check_stale_zones(data, time.monotonic())
            _LOGGER.debug("_fetch_device_data: Completed successfully")
            return data

        except UpdateFailed:
            raise
        except Exception as err:
            _LOGGER.warning(
                "_fetch_device_data: Unexpected error: %s (type: %s). "
                "",
                err,
                type(err).__name__,
                exc_info=True
            )
            return self._handle_fetch_failure(f"unexpected error: {err}")


    async def async_set_zone_speed(self, zone_idx: int, speed: float) -> bool:
        """
        Set the speed for a zone.

        :param zone_idx: Zone index (1-3)
        :param speed: Speed value (0.0-4.0)
        :return: True if successful
        """
        _LOGGER.debug("async_set_zone_speed: Setting zone %d to speed %s", zone_idx, speed)

        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None, self._set_zone_speed_sync, zone_idx, speed
            )

            if result:
                _LOGGER.info("Successfully set zone %d speed to %s", zone_idx, speed)
                # CRITICAL: Update coordinator data immediately after successful change
                # The _sync method already did fetch() internally, now update our cache
                await self._async_update_data_after_change()
            else:
                _LOGGER.error("Failed to set zone %d speed to %s", zone_idx, speed)
                self._raise_command_failed(f"Lüfterstufe Zone {zone_idx} auf {speed}")

            return result

        except HomeAssistantError:
            raise
        except Exception as err:
            _LOGGER.exception("Error setting zone %d speed: %s", zone_idx, err)
            return False

    def _set_zone_speed_sync(self, zone_idx: int, speed: float) -> bool:
        """Set zone speed (synchronous, runs in executor)."""
        _LOGGER.debug("_set_zone_speed_sync: Starting for zone %d, speed %s", zone_idx, speed)

        try:
            device = self.api_client.get_device(self.device_id, skip_fetch=True)

            if not device:
                _LOGGER.error("_set_zone_speed_sync: get_device returned None")
                return False

            # CRITICAL: Fetch current state BEFORE modifying
            _LOGGER.debug("_set_zone_speed_sync: Fetching current state first...")
            fetch_before = device.fetch()
            if not fetch_before:
                _LOGGER.warning("_set_zone_speed_sync: fetch() before returned False, continuing anyway...")

            _LOGGER.debug("_set_zone_speed_sync: Setting AUTOSET=False")
            device.AUTOSET = False

            _LOGGER.debug("_set_zone_speed_sync: Selecting zone %d", zone_idx)
            device.select_zone(zone_idx)

            _LOGGER.debug("_set_zone_speed_sync: Setting speed to %s", speed)
            device.speed = speed

            _LOGGER.debug("_set_zone_speed_sync: Pushing changes...")
            push_result = device.push()
            _LOGGER.debug("_set_zone_speed_sync: Push result: %s", push_result)

            if not push_result:
                _LOGGER.error("_set_zone_speed_sync: Push failed!")
                return False

            # CRITICAL: Fetch IMMEDIATELY after push to get updated state
            _LOGGER.debug("_set_zone_speed_sync: Fetching new state after push...")
            fetch_after = device.fetch()
            if fetch_after:
                _LOGGER.debug("_set_zone_speed_sync: Successfully fetched new state")
            else:
                _LOGGER.warning("_set_zone_speed_sync: fetch() after push returned False")

            return True

        except Exception as err:
            _LOGGER.exception("_set_zone_speed_sync: Error: %s", err)
            return False

    async def async_set_zone_mode(self, zone_idx: int, mode: str) -> bool:
        """
        Set the mode for a zone.

        :param zone_idx: Zone index (1-3)
        :param mode: Mode name
        :return: True if successful
        """
        _LOGGER.debug("async_set_zone_mode: Setting zone %d to mode %s", zone_idx, mode)

        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None, self._set_zone_mode_sync, zone_idx, mode
            )

            if result:
                _LOGGER.info("Successfully set zone %d mode to %s", zone_idx, mode)
                await self._async_update_data_after_change()
            else:
                _LOGGER.error("Failed to set zone %d mode to %s", zone_idx, mode)
                self._raise_command_failed(f"Modus Zone {zone_idx} auf {mode}")

            return result

        except HomeAssistantError:
            raise
        except Exception as err:
            _LOGGER.exception("Error setting zone %d mode: %s", zone_idx, err)
            return False

    def _set_zone_mode_sync(self, zone_idx: int, mode: str) -> bool:
        """Set zone mode (synchronous, runs in executor)."""
        _LOGGER.debug("_set_zone_mode_sync: Starting for zone %d, mode %s", zone_idx, mode)

        try:
            device = self.api_client.get_device(self.device_id, skip_fetch=True)

            if not device:
                _LOGGER.error("_set_zone_mode_sync: get_device returned None")
                return False

            # CRITICAL: Fetch current state BEFORE modifying
            _LOGGER.debug("_set_zone_mode_sync: Fetching current state first...")
            fetch_before = device.fetch()
            if not fetch_before:
                _LOGGER.warning("_set_zone_mode_sync: fetch() before returned False, continuing anyway...")

            _LOGGER.debug("_set_zone_mode_sync: Setting AUTOSET=False")
            device.AUTOSET = False

            _LOGGER.debug("_set_zone_mode_sync: Selecting zone %d", zone_idx)
            device.select_zone(zone_idx)

            _LOGGER.debug("_set_zone_mode_sync: Setting mode to %s", mode)
            device.mode = mode

            _LOGGER.debug("_set_zone_mode_sync: Pushing changes...")
            push_result = device.push()
            _LOGGER.debug("_set_zone_mode_sync: Push result: %s", push_result)

            if not push_result:
                _LOGGER.error("_set_zone_mode_sync: Push failed!")
                return False

            # CRITICAL: Fetch IMMEDIATELY after push to get updated state
            _LOGGER.debug("_set_zone_mode_sync: Fetching new state after push...")
            fetch_after = device.fetch()
            if fetch_after:
                _LOGGER.debug("_set_zone_mode_sync: Successfully fetched new state")
            else:
                _LOGGER.warning("_set_zone_mode_sync: fetch() after push returned False")

            return True

        except Exception as err:
            _LOGGER.exception("_set_zone_mode_sync: Error: %s", err)
            return False

    async def async_set_zone_property(self, zone_idx: int, property_name: str, value: Any) -> bool:
        """
        Set a generic zone property (e.g., time_profile, target_hmdty_level).

        :param zone_idx: Zone index (1-3)
        :param property_name: Property name to set on device
        :param value: Value to set
        :return: True if successful
        """
        _LOGGER.debug(
            "async_set_zone_property: Setting zone %d property %s to %s",
            zone_idx,
            property_name,
            value,
        )

        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None, self._set_zone_property_sync, zone_idx, property_name, value
            )

            if result:
                _LOGGER.info("Successfully set zone %d %s to %s", zone_idx, property_name, value)
                await self._async_update_data_after_change()
            else:
                _LOGGER.error("Failed to set zone %d %s to %s", zone_idx, property_name, value)
                self._raise_command_failed(f"{property_name} Zone {zone_idx} auf {value}")

            return result

        except HomeAssistantError:
            raise
        except Exception as err:
            _LOGGER.exception("Error setting zone %d property %s: %s", zone_idx, property_name, err)
            return False

    def _set_zone_property_sync(self, zone_idx: int, property_name: str, value: Any) -> bool:
        """Set a generic zone property synchronously (runs in executor)."""
        _LOGGER.debug(
            "_set_zone_property_sync: Starting for zone %d, property %s = %s",
            zone_idx,
            property_name,
            value,
        )

        try:
            device = self.api_client.get_device(self.device_id, skip_fetch=True)

            if not device:
                _LOGGER.error("_set_zone_property_sync: get_device returned None")
                return False

            # CRITICAL: Fetch current state BEFORE modifying
            _LOGGER.debug("_set_zone_property_sync: Fetching current state first...")
            fetch_before = device.fetch()
            if not fetch_before:
                _LOGGER.warning("_set_zone_property_sync: fetch() before returned False, continuing anyway...")

            _LOGGER.debug("_set_zone_property_sync: Setting AUTOSET=False")
            device.AUTOSET = False

            _LOGGER.debug("_set_zone_property_sync: Selecting zone %d", zone_idx)
            device.select_zone(zone_idx)

            # Try setting common attribute names
            try:
                setattr(device, property_name, value)
            except Exception:
                # fallback: some attributes use active_ prefix
                try:
                    setattr(device, f"active_{property_name}", value)
                except Exception as err:
                    _LOGGER.error("_set_zone_property_sync: Could not set property %s: %s", property_name, err)
                    return False

            _LOGGER.debug("_set_zone_property_sync: Pushing changes...")
            push_result = device.push()
            _LOGGER.debug("_set_zone_property_sync: Push result: %s", push_result)

            if not push_result:
                _LOGGER.error("_set_zone_property_sync: Push failed!")
                return False

            # CRITICAL: Fetch IMMEDIATELY after push to get updated state
            _LOGGER.debug("_set_zone_property_sync: Fetching new state after push...")
            fetch_after = device.fetch()
            if fetch_after:
                _LOGGER.debug("_set_zone_property_sync: Successfully fetched new state")
            else:
                _LOGGER.warning("_set_zone_property_sync: fetch() after push returned False")

            return True

        except Exception as err:
            _LOGGER.exception("_set_zone_property_sync: Error: %s", err)
            return False

    async def async_set_system_property(self, property_name: str, value: Any) -> bool:
        """
        Set a system-level property on the device.

        :param property_name: Property name to set
        :param value: Value to set
        :return: True if successful
        """
        _LOGGER.debug("async_set_system_property: Setting system %s to %s", property_name, value)
        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                None, self._set_system_property_sync, property_name, value
            )

            if result:
                _LOGGER.info("Successfully set system %s to %s", property_name, value)
                await self._async_update_data_after_change()
            else:
                _LOGGER.error("Failed to set system %s to %s", property_name, value)
                self._raise_command_failed(f"System {property_name} auf {value}")

            return result
        except HomeAssistantError:
            raise
        except Exception as err:
            _LOGGER.exception("Error setting system property %s: %s", property_name, err)
            return False

    def _set_system_property_sync(self, property_name: str, value: Any) -> bool:
        """Set a system-level property synchronously (runs in executor)."""
        _LOGGER.debug("_set_system_property_sync: Setting %s = %s", property_name, value)
        try:
            device = self.api_client.get_device(self.device_id, skip_fetch=True)
            if not device:
                _LOGGER.error("_set_system_property_sync: get_device returned None")
                return False

            # CRITICAL: Fetch current state BEFORE modifying
            _LOGGER.debug("_set_system_property_sync: Fetching current state first...")
            fetch_before = device.fetch()
            if not fetch_before:
                _LOGGER.warning("_set_system_property_sync: fetch() before returned False, continuing anyway...")

            try:
                setattr(device, property_name, value)
            except Exception as err:
                _LOGGER.error("_set_system_property_sync: Could not set %s: %s", property_name, err)
                return False

            push_result = device.push()
            _LOGGER.debug("_set_system_property_sync: Push result: %s", push_result)
            
            if not push_result:
                _LOGGER.error("_set_system_property_sync: Push failed!")
                return False

            # CRITICAL: Fetch IMMEDIATELY after push to get updated state
            _LOGGER.debug("_set_system_property_sync: Fetching new state after push...")
            fetch_after = device.fetch()
            if fetch_after:
                _LOGGER.debug("_set_system_property_sync: Successfully fetched new state")
            else:
                _LOGGER.warning("_set_system_property_sync: fetch() after push returned False")

            return True
        except Exception as err:
            _LOGGER.exception("_set_system_property_sync: Error: %s", err)
            return False

    def _raise_command_failed(self, what: str) -> None:
        """Raise an error that HA shows to the user, incl. the backend's reason."""
        api = self.api_client._api
        log = list(api.request_log) if api else []
        last_put = next((e for e in reversed(log) if e.get("method") == "PUT"), None)
        if last_put and last_put.get("status") not in (200, 204):
            reason = last_put.get("response") or last_put.get("error") or ""
            raise HomeAssistantError(
                f"getAir hat den Befehl ({what}) abgelehnt: HTTP {last_put.get('status')} {reason}".strip()
            )
        raise HomeAssistantError(f"getAir-Befehl ({what}) fehlgeschlagen - Details im Log")

    def _check_stale_zones(self, data: Dict[str, Any], now: float) -> None:
        """Flag running zones whose runtime counter stopped changing.

        Sets per zone: ``data_stale`` (bool), ``runtime_unchanged_hours`` (float)
        and ``runtime_changed`` (True only if a change was actually observed).
        Time while the fan is stopped (speed 0) does not count, because the
        counter does not tick then. After an HA restart detection starts over.
        """
        for zone_idx, zone in data.get("zones", {}).items():
            runtime = zone.get("runtime")
            if runtime is None:
                continue  # zone could not be read this time; keep its tracker
            speed = zone.get("speed")
            running = isinstance(speed, (int, float)) and speed > 0

            previous = self._runtime_tracker.get(zone_idx)
            changed = previous is not None and previous[0] != runtime
            # Start counting anew on a change, while stopped and when it starts again
            if previous is None or changed or not running or not previous[2]:
                self._runtime_tracker[zone_idx] = (runtime, now, running)
                unchanged = 0.0
            else:
                unchanged = now - previous[1]

            stale = running and unchanged >= STALE_AFTER_SECONDS
            zone["data_stale"] = stale
            zone["runtime_unchanged_hours"] = round(unchanged / 3600, 1)
            zone["runtime_changed"] = changed

            if stale and zone_idx not in self._stale_zones:
                self._stale_zones.add(zone_idx)
                _LOGGER.warning(
                    "Zone %s of %s (%s) is running at speed %s, but its runtime counter has "
                    "stayed at %s h for %.1f h - the getAir cloud is probably no longer "
                    "receiving data from this zone. Try restarting the hub.",
                    zone_idx, self.device_id, zone.get("name"), speed, runtime, unchanged / 3600,
                )
            elif changed and zone_idx in self._stale_zones:
                self._stale_zones.discard(zone_idx)
                _LOGGER.info(
                    "Zone %s of %s delivers data again (runtime %s h)",
                    zone_idx, self.device_id, runtime,
                )

    def _update_stale_issues(self, data: Dict[str, Any] | None) -> None:
        """Show a repair issue in HA for frozen zones; remove it once data moves again."""
        if not data:
            return
        from homeassistant.helpers import issue_registry as ir

        from .const import DOMAIN

        for zone_idx, zone in data.get("zones", {}).items():
            issue_id = f"zone_data_stale_{self.device_id}_{zone_idx}"
            if zone.get("data_stale"):
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="zone_data_stale",
                    translation_placeholders={
                        "zone": str(zone.get("name") or f"Zone {zone_idx}"),
                        "device": self.device_id,
                        "hours": str(zone.get("runtime_unchanged_hours")),
                        "runtime": str(zone.get("runtime")),
                    },
                )
            elif zone.get("runtime_changed"):
                # Also clears an issue left over from before an HA restart
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _handle_fetch_failure(self, reason: str) -> Dict[str, Any]:
        """Bridge short outages with the last data, then report the failure.

        :return: cached data while within MAX_CACHED_FAILURES
        :raises UpdateFailed: without cached data or once the limit is reached
        """
        self._consecutive_failures += 1
        if self.data and self._consecutive_failures <= MAX_CACHED_FAILURES:
            _LOGGER.warning(
                "Update of %s failed (%d/%d, %s) - keeping last known values",
                self.device_id, self._consecutive_failures, MAX_CACHED_FAILURES, reason,
            )
            return self.data
        _LOGGER.error(
            "Update of %s failed %d time(s) in a row (%s) - marking entities unavailable",
            self.device_id, self._consecutive_failures, reason,
        )
        raise UpdateFailed(f"Could not read data of {self.device_id}: {reason}")

    def _log_device_methods(self, device) -> None:
        """Log device methods and attributes for debugging."""
        try:
            # Only log once per coordinator instance to avoid spam
            if not hasattr(self, '_methods_logged'):
                device_methods = [m for m in dir(device) if not m.startswith('_')]
                _LOGGER.debug(
                    "_log_device_methods: Available public methods/attributes: %s",
                    ", ".join(sorted(device_methods)[:20])  # Log first 20 to avoid huge logs
                )
                self._methods_logged = True
        except Exception as err:
            _LOGGER.debug("_log_device_methods: Could not log methods: %s", err)

    async def _async_update_data_after_change(self) -> None:
        """
        Update coordinator data immediately after a successful change.
        
        This method is called after push() + fetch() in the sync methods,
        so the device object has fresh data. We just need to extract it
        and update self.data.
        """
        try:
            _LOGGER.debug("_async_update_data_after_change: Updating coordinator data...")
            
            # Call _async_update_data which fetches from the device
            new_data = await self._async_update_data()
            
            if new_data:
                # Update self.data directly (async_set_updated_data would trigger listeners)
                self.data = new_data
                # Trigger a state update for all entities
                self.async_set_updated_data(new_data)
                _LOGGER.debug("_async_update_data_after_change: Successfully updated data")
            else:
                _LOGGER.warning("_async_update_data_after_change: Update returned no data")
                
        except Exception as err:
            _LOGGER.warning("_async_update_data_after_change: Error updating data: %s", err)


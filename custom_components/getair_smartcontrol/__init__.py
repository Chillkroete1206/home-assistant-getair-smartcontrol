"""getAir SmartControl integration for Home Assistant."""
import inspect
import logging
from typing import Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr

from .api_client import GetAirAPIClient, remove_legacy_credential_files
from .coordinator import GetAirCoordinator
from .const import (
    DOMAIN,
    CONF_AUTH_URL,
    CONF_API_URL,
    CLIENT_ID,
    CONF_DEVICE_ID,
    CONF_DEBUG_LOGGING,
    DIAG_CLIENTS,
)

_LOGGER = logging.getLogger(__name__)

# Logger of the whole package (covers api_cc1, coordinator, platforms, ...)
_PACKAGE_LOGGER = logging.getLogger(__package__)
_LOGGING_STATE = f"{DOMAIN}_logging"


def _apply_debug_logging(hass: HomeAssistant, exclude_entry_id: str | None = None) -> None:
    """Switch the package logger to DEBUG while any entry has the option enabled.

    The previous level is remembered and restored once no entry needs debug
    logging anymore, so a level configured via configuration.yaml survives.
    """
    state = hass.data.setdefault(_LOGGING_STATE, {})
    wanted = any(
        e.options.get(CONF_DEBUG_LOGGING, False)
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != exclude_entry_id and not e.disabled_by
    )
    active = "previous_level" in state

    if wanted and not active:
        state["previous_level"] = _PACKAGE_LOGGER.level
        _PACKAGE_LOGGER.setLevel(logging.DEBUG)
        _LOGGER.info(
            "Extended debug logging enabled via integration options (logger '%s')",
            __package__,
        )
    elif not wanted and active:
        _LOGGER.info("Extended debug logging disabled via integration options")
        _PACKAGE_LOGGER.setLevel(state.pop("previous_level"))


def _log_recent_requests(api_client: GetAirAPIClient, reason: str, count: int = 15) -> None:
    """Write the last API requests to the log (also without debug logging).

    Makes setup failures reported by users diagnosable from a plain log excerpt.
    """
    api = getattr(api_client, "_api", None)
    entries = list(getattr(api, "request_log", []))[-count:]
    if not entries:
        _LOGGER.warning("%s - no API requests recorded", reason)
        return
    lines = [
        f"  {e['time']} {e['method']} {e['path']} -> {e.get('status') or e.get('error')} "
        f"({e.get('duration_ms')} ms){' ' + e['response'] if e.get('response') else ''}"
        for e in entries
    ]
    _LOGGER.warning(
        "%s - last %d API requests:\n%s", reason, len(entries), "\n".join(lines)
    )

PLATFORMS: Final = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.FAN, Platform.SENSOR, Platform.SELECT, Platform.SWITCH, Platform.NUMBER, Platform.DATETIME]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up getAir SmartControl from a config entry."""

    _apply_debug_logging(hass)

    _LOGGER.info("=" * 80)
    _LOGGER.info("Setting up getAir SmartControl integration")
    _LOGGER.info("Entry ID: %s", entry.entry_id)
    _LOGGER.info("Entry Title: %s", entry.title)
    _LOGGER.info("=" * 80)

    # Log configuration (without sensitive data)
    _LOGGER.debug(
        "Configuration: auth_url=%s, api_url=%s, device_id=%s",
        entry.data.get(CONF_AUTH_URL),
        entry.data.get(CONF_API_URL),
        entry.data.get(CONF_DEVICE_ID),
    )

    # Initialize API client
    credentials_data = {
        CONF_AUTH_URL: entry.data[CONF_AUTH_URL],
        CONF_API_URL: entry.data[CONF_API_URL],
        "client_id": CLIENT_ID,
        CONF_USERNAME: entry.data[CONF_USERNAME],
        CONF_PASSWORD: entry.data[CONF_PASSWORD],
    }

    # Credentials stay in memory now; delete plain-text files of older versions
    await hass.async_add_executor_job(remove_legacy_credential_files, hass.config.path())

    try:
        _LOGGER.info("Step 1/4: Creating API client")
        api_client = GetAirAPIClient(credentials_data)
        hass.data.setdefault(DIAG_CLIENTS, {})[entry.entry_id] = api_client
        _LOGGER.info("API client created successfully")

        # Connect to API
        _LOGGER.info("Step 2/4: Connecting to API")
        connect_result = await hass.async_add_executor_job(api_client.connect)

        if not connect_result:
            _LOGGER.error("API connection failed")
            _log_recent_requests(api_client, "API connection failed")
            raise ConfigEntryNotReady("Could not connect to getAir API")

        _LOGGER.info("Successfully connected to getAir API")

    except ConfigEntryNotReady:
        raise
    except Exception as err:
        _LOGGER.exception("Error setting up API client: %s", str(err))
        raise ConfigEntryNotReady(f"Error connecting to API: {err}")

    # Get device ID
    device_id = entry.data[CONF_DEVICE_ID].upper().replace(":", "")
    _LOGGER.info("Device ID (normalized): %s", device_id)

    # Get options with defaults
    polling_interval = entry.options.get("polling_interval", 60)
    enable_zone_1 = entry.options.get("enable_zone_1", True)
    enable_zone_2 = entry.options.get("enable_zone_2", True)
    enable_zone_3 = entry.options.get("enable_zone_3", True)

    _LOGGER.debug(
        "Options: polling_interval=%d, zones enabled: 1=%s, 2=%s, 3=%s",
        polling_interval,
        enable_zone_1,
        enable_zone_2,
        enable_zone_3,
    )

    # Create coordinator
    _LOGGER.info("Step 3/4: Creating coordinator")
    coordinator = GetAirCoordinator(
        hass,
        api_client,
        device_id,
        polling_interval=polling_interval,
    )
    _LOGGER.info("Coordinator created successfully")

    # Fetch initial data
    _LOGGER.info("Step 4/4: Fetching initial data")
    try:
        await coordinator.async_config_entry_first_refresh()
        _LOGGER.info("Initial data fetch completed successfully")

        # Log fetched data summary
        if coordinator.data:
            _LOGGER.debug("Initial data summary:")
            if "system" in coordinator.data:
                _LOGGER.debug("  System ID: %s", coordinator.data["system"].get("system_id"))
                _LOGGER.debug("  System Type: %s", coordinator.data["system"].get("system_type"))
                _LOGGER.debug("  FW Version: %s", coordinator.data["system"].get("fw_version"))
            if "zones" in coordinator.data:
                _LOGGER.debug("  Zones found: %d", len(coordinator.data["zones"]))
                for zone_idx, zone_data in coordinator.data["zones"].items():
                    _LOGGER.debug("    Zone %d: %s", zone_idx, zone_data.get("name"))
        else:
            _LOGGER.warning("Initial data is empty or None")

    except Exception as refresh_err:
        _LOGGER.exception("Failed to fetch initial data: %s", str(refresh_err))
        _log_recent_requests(api_client, "Initial data fetch failed")
        raise ConfigEntryNotReady(f"Failed to fetch initial data: {refresh_err}")

    # Link zone devices to the controller device. HA >= 2026.x expects the
    # registry id (via_device_id); older versions only know via_device.
    dev_reg = dr.async_get(hass)
    if "via_device_id" in inspect.signature(dev_reg.async_get_or_create).parameters:
        system_device = dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, device_id)},
        )
        coordinator.zone_via = {"via_device_id": system_device.id}

    # Only create entities for zones that exist on the controller
    # (SmartControl Hub: up to 3, ComfortControl Pro / Pro BT: 1)
    available = set(coordinator.data.get("zones", {})) if coordinator.data else set()
    _LOGGER.info("Zones on controller: %s", sorted(available) or "none")

    # Store coordinator and device info
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "api_client": api_client,  # Store for cleanup
        "device_id": device_id,
        "enabled_zones": {
            "zone_1": enable_zone_1 and 1 in available,
            "zone_2": enable_zone_2 and 2 in available,
            "zone_3": enable_zone_3 and 3 in available,
        },
    }

    _LOGGER.debug("Stored coordinator and device info in hass.data")

    # Forward entry setup
    _LOGGER.info("Setting up platforms: %s", PLATFORMS)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _LOGGER.info("Platforms setup completed")

    # Listen for option updates
    entry.async_on_unload(entry.add_update_listener(async_update_options))

    _LOGGER.info("=" * 80)
    _LOGGER.info("getAir SmartControl setup completed successfully")
    _LOGGER.info("=" * 80)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""

    _LOGGER.info("Unloading getAir SmartControl entry: %s", entry.entry_id)

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        _LOGGER.info("Successfully unloaded platforms")

        hass.data[DOMAIN].pop(entry.entry_id)
        hass.data.get(DIAG_CLIENTS, {}).pop(entry.entry_id, None)
        _apply_debug_logging(hass, exclude_entry_id=entry.entry_id)

        _LOGGER.debug("Removed entry data from hass.data")
    else:
        _LOGGER.error("Failed to unload platforms")

    return unload_ok


async def async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Update options when changed."""

    _LOGGER.info("Options updated for entry %s, reloading...", entry.entry_id)
    _LOGGER.debug("New options: %s", entry.options)

    await hass.config_entries.async_reload(entry.entry_id)

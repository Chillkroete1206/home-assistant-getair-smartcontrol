"""Diagnostics support for getAir SmartControl.

Provides the "Download diagnostics" file in the integration's menu. It contains
the integration options, connection state, coordinator state, the latest data
and the last API requests (method, path, HTTP status, duration). Credentials,
tokens and the full device ID are removed.
"""
from __future__ import annotations

import re
import time
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import CONF_DEVICE_ID, DIAG_CLIENTS, DOMAIN

TO_REDACT = {CONF_PASSWORD, CONF_USERNAME, "client_id", "system_id"}


def _mask_device_id(value: str, device_id: str) -> str:
    """Replace the device MAC with a masked form (keeps the last 4 chars)."""
    if not device_id:
        return value
    masked = "X" * (len(device_id) - 4) + device_id[-4:]
    return re.sub(re.escape(device_id), masked, value, flags=re.IGNORECASE)


def _mask(obj: Any, device_id: str) -> Any:
    """Recursively mask the device ID and make everything JSON-serializable."""
    if isinstance(obj, str):
        return _mask_device_id(obj, device_id)
    if isinstance(obj, dict):
        return {str(_mask(k, device_id)): _mask(v, device_id) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_mask(v, device_id) for v in obj]
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, (bytes, bytearray)):
        return obj.hex()
    return _mask_device_id(str(obj), device_id)


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    device_id = entry.data.get(CONF_DEVICE_ID, "").upper().replace(":", "")

    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    coordinator = entry_data.get("coordinator")
    api_client = entry_data.get("api_client") or hass.data.get(DIAG_CLIENTS, {}).get(
        entry.entry_id
    )
    api = getattr(api_client, "_api", None)

    api_info: dict[str, Any] = {"api_object": api is not None}
    if api is not None:
        expires_at = getattr(api, "_token_expires_at", None)
        api_info.update(
            {
                "has_token": getattr(api, "_api_token", None) is not None,
                "has_refresh_token": getattr(api, "_refresh_token", None) is not None,
                # _token_expires_at is based on time.time()
                "token_expires_in_s": int(expires_at - time.time()) if expires_at else None,
                "api_url": getattr(api, "_api_url", None),
                "stats": getattr(api, "stats", None),
                "request_log": list(getattr(api, "request_log", [])),
            }
        )

    coordinator_info: dict[str, Any] | None = None
    if coordinator is not None:
        coordinator_info = {
            "last_update_success": coordinator.last_update_success,
            "last_exception": repr(coordinator.last_exception)
            if coordinator.last_exception
            else None,
            "update_interval_s": coordinator.update_interval.total_seconds()
            if coordinator.update_interval
            else None,
            "data": coordinator.data,
        }

    diag = {
        "entry": {
            "title": entry.title,
            "state": str(entry.state),
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "setup_complete": coordinator is not None,
        "api": api_info,
        "coordinator": coordinator_info,
    }
    return _mask(async_redact_data(diag, TO_REDACT), device_id)

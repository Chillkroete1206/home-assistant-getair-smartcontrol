"""API client wrapper for the getAir SmartControl integration."""
from __future__ import annotations

import logging
from pathlib import Path

from .api_cc1 import API

_LOGGER = logging.getLogger(__name__)

# Files older versions wrote the credentials (incl. password) to in plain text
_LEGACY_STORAGE_FILE = Path(".storage") / "getair_credentials.json"
_LEGACY_TMP_GLOB = ".getair_credentials_*"


def remove_legacy_credential_files(config_path: str | None) -> None:
    """Delete plain-text credential files written by older versions (blocking)."""
    candidates: list[Path] = []
    if config_path:
        candidates.append(Path(config_path) / _LEGACY_STORAGE_FILE)
    candidates.extend(Path("/tmp").glob(_LEGACY_TMP_GLOB))
    for path in candidates:
        try:
            if path.exists():
                path.unlink()
                _LOGGER.info("Removed legacy credentials file %s", path)
        except OSError as err:
            _LOGGER.warning("Could not remove legacy credentials file %s: %s", path, err)


class GetAirAPIClient:
    """Wrapper around the getAir API for Home Assistant.

    Credentials are kept in memory only and handed to the API object directly.
    """

    def __init__(self, credentials_data: dict, config_path: str | None = None):
        """
        Initialize the API client.

        :param credentials_data: dict with auth_url, api_url, client_id, username, password
        :param config_path: unused, kept for compatibility
        """
        self.credentials_data = dict(credentials_data)
        self._api: API | None = None

    def connect(self) -> bool:
        """
        Authenticate (token refresh if possible, otherwise login).

        :return: True if a valid token is available afterwards
        """
        if self._api is None:
            self._api = API(self.credentials_data)
            # Reconnects are handled by the coordinator, not inside single requests
            self._api.AUTO_RECONNECT = False
        else:
            self._api._reconnect_in_progress = False

        if self._api.connect() is None:
            _LOGGER.error("connect: Authentication with the getAir API failed")
            return False

        # Fresh token -> fresh device objects (zone discovery is repeated)
        self._api._devices.clear()
        _LOGGER.info("connect: Connected to getAir API")
        return True

    def get_device(self, device_id: str, skip_fetch: bool = True):
        """
        Get a (cached) device object.

        :param device_id: Device ID (MAC address)
        :param skip_fetch: Skip initial fetch
        :return: Device object or None
        """
        if not self._api:
            _LOGGER.error("get_device: API not connected - cannot get device")
            return None
        try:
            return self._api.get_device(device_id, skip_fetch=skip_fetch)
        except Exception as err:  # noqa: BLE001 - log and report as missing device
            _LOGGER.error("get_device: Error getting device %s: %s", device_id, err, exc_info=True)
            return None

    def is_connected(self) -> bool:
        """Return True if a token exists that has not expired yet."""
        return self._api is not None and self._api.token_valid()

    def ensure_credentials_file(self) -> bool:
        """No longer needed (credentials stay in memory). Kept for compatibility."""
        return True

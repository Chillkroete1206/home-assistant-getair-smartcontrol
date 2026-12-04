from __future__ import annotations
from enum import IntEnum
from typing import Any

import requests
import json
import logging
import time
from collections import deque
from datetime import datetime, timezone

# Timeout (seconds) for every HTTP request. Without it a hanging cloud
# connection blocks the executor thread forever and is never logged.
REQUEST_TIMEOUT = 20

# Number of HTTP requests kept in memory for the diagnostics download.
REQUEST_LOG_SIZE = 200

# Auth provider limit (according to getAir): bucket of 10, refilled by 5/min.
AUTH_RATE_WINDOW = 60
AUTH_RATE_WARN = 4
# connect() refuses further auth calls once this many happened within the window
AUTH_RATE_GUARD = 5

# Maximum number of response characters written to the debug log.
LOG_BODY_MAX = 500

class ResponseCode(IntEnum):
    """
    Enum representing common HTTP status codes and their meanings.
    """
    OK = 200  # The request was successfully processed.
    NO_CONTENT = 204  # The request was successful, but there is no content to return.
    BAD_REQUEST = 400  # The request contains errors or invalid parameters.
    UNAUTHORIZED = 401  # Authentication is required or has failed.
    NOT_FOUND = 404  # The requested resource could not be found.
    TOO_MANY_REQUESTS = 429  # The client has sent too many requests (rate limiting).
    INTERNAL_SERVER_ERROR = 500  # The server encountered an unexpected condition.
    SERVICE_UNAVAILABLE = 503  # The server is temporarily unable to process the request.

    @classmethod
    def description(cls, code: int) -> str:
        """
        Returns a description for the given HTTP status code.

        :param code: The HTTP status code.
        :return: A description of the code as a string.
        """
        descriptions = {
            cls.OK: "The request was successfully processed.",
            cls.NO_CONTENT: "The request was successful, but there is no content to return.",
            cls.BAD_REQUEST: "The request contains errors or invalid parameters.",
            cls.UNAUTHORIZED: "Authentication is required or has failed.",
            cls.NOT_FOUND: "The requested resource could not be found.",
            cls.TOO_MANY_REQUESTS: "The client has sent too many requests (rate limiting).",
            cls.INTERNAL_SERVER_ERROR: "The server encountered an unexpected condition.",
            cls.SERVICE_UNAVAILABLE: "The server is temporarily unable to process the request.",
        }
        try:
            status_code = cls(code)
            return descriptions.get(status_code, "Unknown status code.")
        except ValueError:
            return "Unknown status code."

class API:
    """
    API class to handle authentication and communication with the backend.

    Disclaimer: getAir does NOT provide any service or warranty for the content provided!
    We assume no liability for any damage caused by the provided content!
    Furthermore, we make no claim to update this API in case of system updates - and thereby arising incompatibilities - or security holes.
    """
    def __init__(self:API, credentials_path: str | dict = '.credentials'):
        """
        Initializes the API class.

        :param credentials_path: Credentials as dict (kept in memory only) or path
                                 to a JSON credentials file (standalone scripts)
        """
        self.AUTO_RECONNECT = True
        self._credentials_path = credentials_path
        self._refresh_token = None
        self._api_token = None
        self._token_expires_at = None
        self._auth_url = None
        self._api_url = None
        self._client_id = None
        self._devices = []
        self._reconnect_in_progress = False

        # Logger lives below the integration's namespace so that the
        # "debug logging" option and HA's logger settings also cover it.
        self._logger = logging.getLogger(__name__).getChild("API")

        # Diagnostics: ring buffer of recent HTTP requests and counters
        self.request_log: deque[dict] = deque(maxlen=REQUEST_LOG_SIZE)
        self.stats: dict[str, Any] = {
            "requests": 0,
            "failed_requests": 0,
            "status_counts": {},
            "logins": 0,
            "token_refreshes": 0,
            "last_success": None,
            "last_failure": None,
        }
        self.last_status: int | None = None
        self._auth_times: deque[float] = deque(maxlen=20)

    def set_logging_level(self:API, level:int=logging.INFO) -> None:
        """
        Sets the logging level of the API logger.

        :param level: logging level
        """
        self._logger.setLevel(level)

    def _http(self:API, method:str, url:str, path:str, *, auth:bool=False, **kwargs) -> requests.Response:
        """
        Send an HTTP request, log it and record it for diagnostics.

        :param method: HTTP method
        :param url: full URL
        :param path: short label for logs (API path or "auth")
        :param auth: True for requests against the auth provider (bodies are never logged)
        :return: the response; raises requests.RequestException on network errors
        """
        start = time.monotonic()
        entry: dict[str, Any] = {
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "method": method,
            "path": path,
            "status": None,
            "duration_ms": None,
        }
        self.stats["requests"] += 1
        try:
            response = requests.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
        except requests.RequestException as e:
            entry["duration_ms"] = int((time.monotonic() - start) * 1000)
            entry["error"] = f"{type(e).__name__}: {e}"
            self.last_status = None
            self._record(entry, ok=False)
            self._logger.warning("%s %s failed after %d ms: %s", method, path, entry["duration_ms"], entry["error"])
            raise

        entry["duration_ms"] = int((time.monotonic() - start) * 1000)
        entry["status"] = response.status_code
        entry["bytes"] = len(response.content or b"")
        self.last_status = response.status_code
        # 204 is fine for PUT, but for GET it means "no data" -> counts as failure
        ok = response.status_code == ResponseCode.OK or (
            response.status_code == ResponseCode.NO_CONTENT and method != "GET")
        if not ok and not auth:
            entry["response"] = (response.text or "")[:LOG_BODY_MAX]
        self._record(entry, ok=ok)

        if self._logger.isEnabledFor(logging.DEBUG):
            body = "<auth response hidden>" if auth else (response.text or "")[:LOG_BODY_MAX]
            sent = ""
            if not auth and kwargs.get("data") is not None:
                sent = f" payload={str(kwargs['data'])[:LOG_BODY_MAX]}"
            self._logger.debug(
                "%s %s -> %s (%d ms)%s response=%s",
                method, path, response.status_code, entry["duration_ms"], sent, body,
            )
        return response

    def _record(self:API, entry:dict, ok:bool) -> None:
        """Store a request entry and update counters."""
        self.request_log.append(entry)
        key = str(entry["status"]) if entry["status"] is not None else "network_error"
        self.stats["status_counts"][key] = self.stats["status_counts"].get(key, 0) + 1
        if ok:
            self.stats["last_success"] = entry["time"]
        else:
            self.stats["failed_requests"] += 1
            self.stats["last_failure"] = entry

    def _note_auth_call(self:API, kind:str) -> None:
        """Count auth calls and warn when the auth provider's rate limit gets close."""
        now = time.monotonic()
        self._auth_times.append(now)
        self.stats["logins" if kind == "login" else "token_refreshes"] += 1
        recent = sum(1 for t in self._auth_times if now - t <= AUTH_RATE_WINDOW)
        if recent >= AUTH_RATE_WARN:
            self._logger.warning(
                "%d auth calls within %ds (latest: %s). The getAir auth provider allows only "
                "~5 per minute; further logins may be rejected.",
                recent, AUTH_RATE_WINDOW, kind,
            )

    def _load_credentials(self:API) -> dict:
        """
        Load credentials from memory (dict) or from a JSON file.

        :return: A dictionary with username and password.
        """
        if isinstance(self._credentials_path, dict):
            credentials = dict(self._credentials_path)
        else:
            try:
                with open(self._credentials_path, "r") as file:
                    credentials = json.load(file)
            except (FileNotFoundError, json.JSONDecodeError) as e:
                self._logger.error(f"Can't load credentials: {e}")
                return {}

        for key in ['auth_url','api_url','client_id','username','password']:
            if key not in credentials:
                self._logger.error(f"Key {key} not found in credentials")
                return {}
        self._auth_url = credentials['auth_url']
        self._api_url = credentials['api_url']
        self._client_id = credentials['client_id']
        return credentials

    def _get_api_token(self:API) -> str | None:
        """
        Retrieve a api token by sending authentication credentials to the server.

        :return: api token if successful, otherwise None.
        """

        credentials = self._load_credentials()
        if not credentials:
            return None

        headers = {'Content-Type': 'application/json'}
        payload = {
            "grant_type": "password",
            "username": credentials['username'],
            "password": credentials['password'],
            "client_id": self._client_id,
            "scope": 'openid profile offline_access',
            }

        try:
            self._note_auth_call("login")
            response = self._http("POST", f"{self._auth_url}", "auth (password login)", auth=True,
                                  data=json.dumps(payload), headers=headers)
            if response.status_code == ResponseCode.OK:
                response_data = response.json()
                if response_data.get("refresh_token"):
                    self._refresh_token = response_data["refresh_token"]
                if response_data.get('access_token'):
                    self._api_token = response_data['access_token']
                    # Speichere Token-Ablaufzeit (Standard: expires_in in Sekunden)
                    expires_in = response_data.get('expires_in', 3600)
                    self._token_expires_at = time.time() + expires_in - 60  # 60s Buffer
                    self._logger.debug(f"Token acquired, expires at {self._token_expires_at}")
                    return self._api_token
                else:
                    self._logger.error("Authentication failed: %s", response_data.get('status'))
            else:
                self._logger.error(f"Error: {ResponseCode.description(response.status_code)} | {response.text}")
        except requests.RequestException as e:
            self._logger.error(f"Request error: {e}")
        return None

    def _refresh_api_token(self:API) -> str | None:
        """
        Refresh an api token by sending authentication credentials to the server.

        :return: api token if successful, otherwise None.
        """
        if not self._refresh_token:
            self._logger.debug("No refresh token available, skipping refresh")
            return None

        headers = {'Content-Type': 'application/json'}
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": self._refresh_token,
            "client_id": self._client_id,
            "scope": 'openid profile offline_access',
        }

        try:
            self._note_auth_call("refresh")
            response = self._http("POST", f"{self._auth_url}", "auth (token refresh)", auth=True,
                                  data=json.dumps(payload), headers=headers)
            if response.status_code == ResponseCode.OK:
                response_data = response.json()
                if response_data.get('access_token'):
                    self._api_token = response_data['access_token']
                    # IMPORTANT: Also update refresh token if provided by server
                    if response_data.get('refresh_token'):
                        self._refresh_token = response_data['refresh_token']
                        self._logger.debug("Refresh token updated by server")
                    # Speichere Token-Ablaufzeit
                    expires_in = response_data.get('expires_in', 3600)
                    self._token_expires_at = time.time() + expires_in - 60
                    self._logger.info(f"Token successfully refreshed, expires in {expires_in}s")
                    return self._api_token
                else:
                    self._logger.error(f"Refresh failed, no access_token in response: {response_data}")
            else:
                self._logger.error(f"Refresh failed: {ResponseCode.description(response.status_code)} | {response.text}")
        except requests.RequestException as e:
            self._logger.error(f"Request error during refresh: {e}")
        return None

    def token_valid(self:API) -> bool:
        """True if an access token exists and has not (nearly) expired."""
        return bool(self._api_token) and bool(self._token_expires_at) and time.time() < self._token_expires_at

    def _ensure_token(self:API) -> None:
        """Refresh an expired token before a request instead of waiting for a 401."""
        if self._api_token and not self.token_valid() and not self._reconnect_in_progress:
            self._logger.debug("Access token expired, refreshing before request")
            self._reconnect_in_progress = True
            try:
                self.connect()
            finally:
                self._reconnect_in_progress = False

    def _token_rejected(self:API, path:str) -> None:
        """Mark the token as invalid after a 401 so the next request refreshes it."""
        self._logger.warning("%s: token rejected (401) - will refresh it", path)
        self._token_expires_at = 0

    def _request_get(self:API,path:str="", retry_count:int=0) -> Any | None:
        """
        Sending a get request to the given path including authorization header.

        :param path: URL path of the get request
        :param retry_count: Internal counter to avoid infinite recursion
        :return: JSON decoded object or None on failure
        """
        self._ensure_token()
        try:
            headers = {'Authorization': f'Bearer {self._api_token}','Content-Type': 'application/json'}
            response = self._http("GET", f'{self._api_url}{path}', path, headers=headers)
            if response.status_code == ResponseCode.OK:
                return response.json()
            elif response.status_code == ResponseCode.NO_CONTENT:
                self._logger.warning(
                    "GET %s returned 204 No Content - the backend has no data for this "
                    "service/device ID (wrong device ID scheme or zone not present?)", path)
            elif response.status_code == ResponseCode.UNAUTHORIZED:
                self._token_rejected(f"GET {path}")

                # Only retry ONCE per request - first API call after auth often fails
                # The server may need a brief delay before newly obtained tokens are valid
                if self.AUTO_RECONNECT and not self._reconnect_in_progress and retry_count == 0:
                    self._reconnect_in_progress = True
                    if self.connect():
                        # Longer delay to let server activate new token
                        import time
                        time.sleep(1.5)
                        self._reconnect_in_progress = False
                        self._logger.warning("Reconnect successful, retrying request for path: %s with retry_count=1", path)
                        return self._request_get(path=path, retry_count=1)
                    self._reconnect_in_progress = False
            else:
                self._logger.error("GET %s failed: HTTP %s (%s) %s", path, response.status_code,
                                   ResponseCode.description(response.status_code),
                                   (response.text or "")[:LOG_BODY_MAX])
        except requests.RequestException as e:
            self._logger.error("Request error (GET %s): %s", path, e)

        return None

    def _request_put(self:API,path:str="",data:dict | None = None, retry_count:int=0) -> Any | None:
        """
        Sending a put request to the given path including authorization header.

        :param path: URL path of the put request
        :param data: payload of the put request
        :param retry_count: Internal counter to avoid infinite recursion
        :return: JSON decoded object or None on failure
        """
        self._ensure_token()
        try:
            headers = {'Authorization': f'Bearer {self._api_token}','Content-Type': 'application/json'}
            payload = json.dumps(data)
            response = self._http("PUT", f'{self._api_url}{path}', path, data=payload, headers=headers)
            if response.status_code == ResponseCode.OK:
                return response.json()
            elif response.status_code == ResponseCode.NO_CONTENT:
                return
            elif response.status_code == ResponseCode.UNAUTHORIZED:
                self._token_rejected(f"PUT {path}")
                # Only retry ONCE per request - first API call after auth often fails
                # The server may need a brief delay before newly obtained tokens are valid
                if self.AUTO_RECONNECT and not self._reconnect_in_progress and retry_count == 0:
                    self._logger.warning("Got 401, attempting to reconnect once")
                    self._reconnect_in_progress = True
                    if self.connect():
                        # Longer delay to let server activate new token
                        import time
                        time.sleep(1.5)
                        self._reconnect_in_progress = False
                        return self._request_put(path=path,data=data, retry_count=1)
                    self._reconnect_in_progress = False
                else:
                    self._logger.error("PUT %s got 401, but reconnect disabled or already attempted", path)
            else:
                self._logger.error("PUT %s failed: HTTP %s (%s) payload=%s response=%s", path,
                                   response.status_code, ResponseCode.description(response.status_code),
                                   payload[:LOG_BODY_MAX], (response.text or "")[:LOG_BODY_MAX])

        except requests.RequestException as e:
            self._logger.error("Request error (PUT %s): %s", path, e)
        return None

    def connect(self:API = None) -> API | None:
        """
        (Re-) Connect the API with the configured credentials

        :return: API if the connection was successfull, else None
        """
        if not self:
            return API().connect()

        # Protect the auth provider's rate limit (bucket of 10, refilled 5/min):
        # rather skip this attempt than lock the account out for minutes.
        now = time.monotonic()
        recent = sum(1 for t in self._auth_times if now - t <= AUTH_RATE_WINDOW)
        if recent >= AUTH_RATE_GUARD:
            self._logger.error(
                "Skipping (re)authentication: already %d auth calls within %ds "
                "(getAir allows ~5/min). Will retry on the next update.",
                recent, AUTH_RATE_WINDOW)
            return None

        self._logger.info("Attempting to connect/reconnect...")

        # Versuche zuerst Token zu refreshen (wenn vorhanden)
        if self._refresh_token:
            self._logger.debug("Trying to refresh token...")
            if self._refresh_api_token():
                self._logger.info("Successfully refreshed token")
                return self

        # Ansonsten: neuer Login
        self._logger.debug("Trying to get new token via login...")
        if self._get_api_token():
            self._logger.info("Successfully authenticated")
            return self

        self._logger.error("Unable to connect.")
        return None


    def get_devices(self:API) -> list[Device]:
        """
        List all connected devices to the account.

        :return: List of device objects, connected to the account
        """
        zone_map = self.get_zone_map()
        if zone_map is None:
            return []

        self._devices = []
        for mac, zones in zone_map.items():
            device = Device(device_id=mac, api=self, skip_fetch=True)
            device.zone_indices = zones or None  # None -> probe on first fetch
            self._devices.append(device)

        if not self._devices:
            self._logger.debug("Could not find any device")
        return self._devices.copy()

    def get_zone_map(self:API) -> dict[str, list[int]] | None:
        """
        Read the device list of the account and group it by device.

        The backend lists every controller by its MAC ("AABBCCDDEEFF") and each of
        its zones as "<n>.AABBCCDDEEFF". This holds for the SmartControl Hub
        (zones 1-3) as well as for ComfortControl Pro / Pro BT (zone 1).

        :return: {MAC: [zone indices]} or None if the list could not be read
        """
        response = self._request_get("devices/")
        if response is None:
            return None

        zone_map: dict[str, list[int]] = {}
        zone_ids: list[tuple[int, str]] = []
        for entry in response:
            ident = str(entry.get("deviceIdentifier", "")).upper()
            prefix, _, mac = ident.rpartition(".")
            if len(mac) != 12:
                self._logger.debug("Ignoring unknown device identifier %s", ident)
                continue
            if not prefix:
                zone_map.setdefault(mac, [])
            elif prefix.isdigit():
                zone_ids.append((int(prefix), mac))
            else:
                self._logger.debug("Ignoring unknown device identifier %s", ident)

        for idx, mac in zone_ids:
            if mac in zone_map and 1 <= idx <= 3:
                zone_map[mac].append(idx)
        for mac in zone_map:
            zone_map[mac].sort()

        self._logger.debug("Device list: %s", zone_map)
        return zone_map

    def get_device(self:API,deviceID:str, skip_fetch:bool = True) -> Device | None:
        """
        Try to get an connected devices with given deviceID.

        :param deviceID: Unique ID of the device (MAC address)
        :param skip_fetch: Skip initial fetch (set to True for testing control without data fetch)
        :return: Device object
        """
        deviceID = deviceID.replace(":","").upper()
        for device in self._devices:
            if device.device_id == deviceID:
                return device

        device = Device(device_id=deviceID, api=self, skip_fetch=skip_fetch)

        self._devices.append(device)

        return device


class Device:
    """
    Represents a physical device managing system and zone services.

    Provides access to system-wide attributes such as
    speed, temperature, humidity, modes and runtime.
    Supports efficient state updates by tracking attribute changes internally.

    Attributes are exposed via Pythonic properties and methods to get or set
    configurations, including time profiles, fan speeds, and environmental settings.

    Typical usage includes fetching latest data from the backend, pushing updates,
    and serializing state as JSON for communication or logging purposes.

    Use the update() method to send data, or enable the AUTOSET function for automatic real-time updates.

    Disclaimer: getAir does NOT provide any service or warranty for the content provided!
    We assume no liability for any damage caused by the provided content!
    Furthermore, we make no claim to update this API in case of system updates - and thereby arising incompatibilities - or security holes.
    """

    class _System:
        def __init__(self):
            self.system_type:str = None
            self.system_version = None
            self.system_id:str = None
            self.num_zones = None
            self.runtime = None
            self.modelock = None
            self.notification = None
            self.notify_time = None
            self.humidity = None
            self.air_pressure = None
            self.temperature = None
            self.indoor_air_quality = None
            self.iaq_accuracy = None
            self.fw_app_version = None
            self.fw_app_version_str = None
            self.boot_time = None
            # Time Profiles
            for i in range(1,11):
                setattr(self,f"time_profile_{i}_name", None)
                setattr(self,f"time_profile_{i}_data", None)

    class _Zone:
        def __init__(self):
            self.name = None
            self.runtime = None
            self.last_filter_change = None
            self.speed = None
            self.zone_index = None
            self.mode = None
            self.mode_deadline = None
            self.target_temp = None
            self.target_hmdty_level = None
            self.auto_mode_voc = None
            self.auto_mode_silent = None
            self.humidity = None
            self.temperature = None
            self.hmdty_outdoors = None
            self.temp_outdoors = None
            self.time_profile = None

    def __init__(self:Device, device_id: str, api: API = None, skip_fetch: bool = False):
        """
        Initializes the Device class with a unique device ID.

        :param device_id: Unique identifier for the device.
        :param api: API for communication with the backend
        :param skip_fetch: Set to True to skip initial fetch (useful for testing)
        """

        self.AUTOSET = False

        self._system = Device._System()
        self._zones = {0:Device._Zone(),1:Device._Zone(),2:Device._Zone(),3:Device._Zone()}
        self._system_changed = {}
        self._zones_changed = {0:{},1:{},2:{},3:{}}

        self._system.system_id = {'type':'Buffer','data':[int(device_id[i:i+2],16) for i in range(0,len(device_id),2)]}
        self._api = api if api else API()

        self._logger = self._api._logger.getChild("Device")

        # Zone indices (1-3) that exist on this controller. None = not yet known,
        # discovered on the first fetch (device list, then probing).
        self.zone_indices: list[int] | None = None
        # False if the backend has no System service for this ID (HTTP 204)
        self.has_system: bool | None = None

        if not skip_fetch:
            self.fetch()

        self.select_zone(0)

    def discover_zones(self:Device) -> list[int]:
        """
        Determine which zones exist on this controller.

        1. Device list of the account ("<n>.<MAC>" entries)
        2. Fallback: probe zones 1-3 and keep those that return data

        :return: sorted list of zone indices (may be empty)
        """
        zones: list[int] = []
        zone_map = self._api.get_zone_map()
        if zone_map and zone_map.get(self.device_id):
            zones = zone_map[self.device_id]
            self._logger.info("Zones of %s from device list: %s", self.device_id, zones)
        else:
            for i in range(1, 4):
                if self._api._request_get(f"devices/{i}.{self.device_id}/services/Zone"):
                    zones.append(i)
            self._logger.info("Zones of %s from probing: %s", self.device_id, zones)
        # Also store an empty result so discovery is not repeated on every poll
        # (a reconnect creates a fresh Device object and discovers again).
        self.zone_indices = zones
        return zones

    def fetch(self:Device) -> bool:
        """
        Attempts to retrieve the latest data from the backend.

        The System service and every known zone are read. Missing parts are
        logged and skipped; the fetch only fails if nothing could be read.

        :return: True if the fetch was successful, False otherwise.
        """
        try:
            if self.zone_indices is None:
                self.discover_zones()

            fetched_any = False

            system_data = self._api._request_get(f"devices/{self.device_id}/services/System")
            if system_data:
                self.has_system = True
                fetched_any = True
            else:
                if self._api.last_status == ResponseCode.NO_CONTENT:
                    # Backend has no System service for this ID (seen on some models)
                    if self.has_system is not False:
                        self._logger.warning("No System data for %s (HTTP 204) - continuing with zone data only",
                                             self.device_id)
                    self.has_system = False
                else:
                    self._logger.warning("Reading System data of %s failed (HTTP %s)",
                                         self.device_id, self._api.last_status)
                system_data = {}

            for attr in self._system.__dict__:
                key = attr.replace("_","-")
                try:
                    if key in system_data:
                        self._system.__setattr__(attr,system_data[key])
                except Exception as e:
                    self._logger.warning(f"Can't update value {key}. {e}")
                    return False

            for i in self.zone_indices or []:

                zone_data = self._api._request_get(f"devices/{i}.{self.device_id}/services/Zone")
                if not zone_data:
                    self._logger.warning("No data for zone %d of %s (HTTP %s) - keeping previous values",
                                         i, self.device_id, self._api.last_status)
                    continue
                fetched_any = True

                if not self._zones[i]:
                    self._zones[i] = Device._Zone()

                for attr in self._zones[i].__dict__:
                    key = attr.replace("_","-")
                    try:
                        if key in zone_data:
                            self._zones[i].__setattr__(attr,zone_data[key])
                    except Exception as e:
                        self._logger.warning(f"Can't update value {key}. {e}")
                        return False

        except Exception as e:
            self._logger.error(f"Error on updating values. {e}")
            return False

        if not fetched_any:
            self._logger.error(
                "Neither System nor zone data could be read for %s (zones: %s). "
                "Check the device ID and the request log.", self.device_id, self.zone_indices)
        return fetched_any

    def push(self:Device) -> bool:
        """
        Sends the current data to the backend.

        :return: True if the push was successful, False otherwise.
        """
        success = True
        try:
            if len(self._system_changed):
                self._api._request_put(f"devices/{self.device_id}/services/System",self._system_changed)
                if self._api.last_status not in (ResponseCode.OK, ResponseCode.NO_CONTENT):
                    self._logger.error("Push of System values %s failed (HTTP %s)",
                                       self._system_changed, self._api.last_status)
                    success = False
                self._system_changed.clear()
            for i in range(4):
                if len(self._zones_changed[i]):
                    self._api._request_put(f"devices/{i}.{self.device_id}/services/Zone",self._zones_changed[i])
                    if self._api.last_status not in (ResponseCode.OK, ResponseCode.NO_CONTENT):
                        self._logger.error("Push of zone %d values %s failed (HTTP %s)",
                                           i, self._zones_changed[i], self._api.last_status)
                        success = False
                    self._zones_changed[i].clear()
        except Exception as e:
            self._logger.error(f"Error on pushing values. {e}")
            return False
        return success

    def update(self:Device) -> bool:
        """
        Synchronizes data by pushing the current state to the backend
        and then fetching the latest updates.

        :return: True if the update was successful, False otherwise.
        """

        if not (self.push() and self.fetch()):
            self._logger.info("Updating of device values was not successful.")
            return False
        return True

    def select_zone(self:Device, index:int):
        """
        Selects a specific zone when multiple zones are available. This affects which zone
        will be used for getting or setting attributes. The `update` and `json` methods
        are not affected by this selection.

        :param index: The 1-based index of the zone to select.
        :return: True if the zone was successfully selected, False if the index is out of bounds.
        """
        if index > 3 or index < 0:
            self._logger.error(f"Could not select zone {index}, because index is out of bounds [0-3]")
            return False
        self._zone_select = index
        return True

    def json(self:Device) -> dict[str,dict]:
        """
        Serializes the current device state into a nested dictionary.

        :return: A dictionary with 'System' and 'Zone' keys containing
                the respective attributes and their values.
        """
        res = {"System":{}}
        for attr in self._system.__dict__:
            res["System"][attr] = getattr(self._system,attr)
        for i in range(4):
            if not self._zones[i]:
                continue
            res[f"Zone {i}"] = {}
            for attr in self._zones[i].__dict__:
                res[f"Zone {i}"][attr] = getattr(self._zones[i],attr)
        return res

    def _key_changed(self:Device, service: _System | _Zone, key: str,value) -> bool:
        """
        Internal method to mark a changed attribute for efficient update tracking.

        :param service: The service type (either _System or _Zone) where the change occurred.
        :param key: The name of the changed attribute.
        :param value: The new value of the attribute.
        :return: True if the change was recorded successfully, otherwise False.
        """
        if service == Device._System:
            self._system_changed[key] = value
        elif service == Device._Zone:
            self._zones_changed[self._zone_select][key] = value
        else:
            return False
        if self.AUTOSET:
            return self.push()
        return True

    @property
    def device_id(self: Device) -> str:
        """
        Returns the unique device ID (typically the MAC address).

        :return: Device ID as a string (e.g., '001A2B3C4D5E').
        """
        system_id = self._system.system_id
        if isinstance(system_id, str):
            return system_id
        elif isinstance(system_id, dict) and "data" in system_id:
            return ''.join(f'{b:02x}' for b in system_id['data']).upper()
        return None

    @property
    def system_type(self: Device) -> str:
        """
        Returns the system type.

        :return: Either 'ComfortControlProBT' or 'ComfortControlPro'.
        """
        return self._system.system_type

    @property
    def fw_app_version_str(self: Device) -> str:
        """
        Returns the firmware version of the device.

        :return: Firmware version string.
        """
        return self._system.fw_app_version_str

    @property
    def boot_time(self: Device) -> int:
        """
        Returns the system boot time.

        :return: Unix timestamp in seconds.
        """
        return self._system.boot_time

    @property
    def runtime(self: Device) -> int:
        """
        Retrieves the total runtime of the zone in hours.

        :return: Runtime in hours.
        """
        return self._zones[self._zone_select].runtime

    @property
    def name(self: Device) -> str:
        """
        Retrieves the zone name.

        :return: Zone name as a string.
        """
        return self._zones[self._zone_select].name

    @name.setter
    def name(self: Device, value: str):
        """
        Sets the name of the zone.

        :param value: Zone name (max 64 characters).
        """
        self._zones[self._zone_select].name = value
        self._key_changed(Device._Zone, "name", value)

    @property
    def air_pressure(self: Device) -> int:
        """
        Returns the current air pressure.

        :return: Air pressure in hPa.
        """
        return self._system.air_pressure

    @property
    def air_quality(self: Device) -> int:
        """
        Returns the measured indoor air quality level.

        :return: Value from 0 to 200 (0 = excellent air quality, fewer VOCs).
        """
        return self._system.indoor_air_quality

    @property
    def humidity(self: Device) -> float:
        """
        Retrieves the current indoor humidity.

        :return: Humidity percentage.
        """
        return self._zones[self._zone_select].humidity

    @property
    def temperature(self: Device) -> float:
        """
        Retrieves the current indoor temperature.

        :return: Temperature in °C.
        """
        return self._zones[self._zone_select].temperature

    @property
    def outdoor_humidity(self: Device) -> float:
        """
        Retrieves the current outdoor humidity.

        :return: Humidity percentage.
        """
        return self._zones[self._zone_select].hmdty_outdoors

    @property
    def outdoor_temperature(self: Device) -> float:
        """
        Retrieves the current outdoor temperature.

        :return: Temperature in °C.
        """
        return self._zones[self._zone_select].temp_outdoors

    @property
    def indoor_humidity(self: Device) -> int:
        """
        Retrieves the current outdoor humidity.

        :return: Humidity percentage.
        """
        return self._system.humidity

    @property
    def indoor_temperature(self: Device) -> int:
        """
        Retrieves the current outdoor temperature.

        :return: Temperature in °C.
        """
        return self._system.temperature

    @property
    def speed(self: Device) -> float:
        """
        Retrieves the current fan speed level.

        :return: Speed level as a float (e.g., 0.0 to 4.0).
        """
        return self._zones[self._zone_select].speed

    @speed.setter
    def speed(self: Device, value):
        """
        Sets the fan speed level.

        :param value: Speed level (0 to 4).
        """
        self._zones[self._zone_select].speed = value
        self._key_changed(Device._Zone, "speed", value)

    @property
    def mode(self: Device) -> str:
        """
        Retrieves the currently active ventilation mode.

        :return: Mode as a string.
        """
        return self._zones[self._zone_select].mode

    @mode.setter
    def mode(self: Device, value: str):
        """
        Sets the ventilation mode.

        :param value: One of 'ventilate', 'ventilate_hr', 'ventilate_inv', 'night', 'auto', or 'rush'.
        """
        self._zones[self._zone_select].mode = value
        self._key_changed(Device._Zone, "mode", value)

    @property
    def mode_deadline(self: Device) -> int:
        """
        Retrieves the end time for the current mode.

        :return: Unix timestamp (in seconds).
        """
        return self._zones[self._zone_select].mode_deadline

    @mode_deadline.setter
    def mode_deadline(self: Device, value: int):
        """
        Defines when the current mode should end.

        :param value: Unix timestamp (in seconds).
        """
        self._zones[self._zone_select].mode_deadline = value
        self._key_changed(Device._Zone, "mode-deadline", value)

    @property
    def target_temp(self: Device) -> float:
        """
        Retrieves the target indoor temperature.

        :return: Target temperature in °C.
        """
        return self._zones[self._zone_select].target_temp

    @target_temp.setter
    def target_temp(self: Device, value: float):
        """
        Sets the target indoor temperature for climate control.

        :param value: Desired temperature in °C.
        """
        self._zones[self._zone_select].target_temp = value
        self._key_changed(Device._Zone, "target-temp", value)

    @property
    def target_hmdty_level(self: Device) -> str:
        """
        Retrieves the selected target humidity range.

        :return: Humidity level setting as a string.
        """
        return self._zones[self._zone_select].target_hmdty_level

    @target_hmdty_level.setter
    def target_hmdty_level(self: Device, value: str):
        """
        Sets the preferred humidity range for automated fan control.
        Recommended indoor range: 40%–60%.

        :param value: One of 'thirty-fifty', 'fourty-sixty', or 'fifty-seventy'.
        """
        self._zones[self._zone_select].target_hmdty_level = value
        self._key_changed(Device._Zone, "target-hmdty-level", value)

    @property
    def auto_mode_voc(self: Device) -> bool:
        """
        Retrieves the status of VOC-based auto mode.

        :return: True if enabled, False otherwise.
        """
        return self._zones[self._zone_select].auto_mode_voc

    @auto_mode_voc.setter
    def auto_mode_voc(self: Device, value: bool):
        """
        Enables or disables VOC-based auto mode for air quality optimization.

        :param value: True to enable, False to disable.
        """
        self._zones[self._zone_select].auto_mode_voc = value
        self._key_changed(Device._Zone, "auto-mode-voc", value)

    @property
    def auto_mode_silent(self: Device) -> bool:
        """
        Retrieves the status of silent mode.

        :return: True if silent mode is enabled, False otherwise.
        """
        return self._zones[self._zone_select].auto_mode_silent

    @auto_mode_silent.setter
    def auto_mode_silent(self: Device, value: bool):
        """
        Enables or disables silent mode to reduce fan noise.

        :param value: True to enable silent mode, False to disable.
        """
        self._zones[self._zone_select].auto_mode_silent = value
        self._key_changed(Device._Zone, "auto-mode-silent", value)

    @property
    def active_time_profile(self: Device) -> int:
        """
        Retrieves the ID of the active time profile.

        :return: Profile ID (0 = inactive, 1–10 = active profile).
        """
        return self._zones[self._zone_select].time_profile

    @active_time_profile.setter
    def active_time_profile(self: Device, value: int):
        """
        Sets the active time profile ID.

        :param value: 0 to deactivate, or 1–10 to select a profile.
        """
        self._zones[self._zone_select].time_profile = value
        self._key_changed(Device._Zone, "time-profile", value)

    @property
    def last_filter_change(self: Device) -> int:
        """
        Returns the current runtime of the last filter change.

        :return: runtime in hour
        """
        return self._zones[self._zone_select].last_filter_change

    @last_filter_change.setter
    def last_filter_change(self: Device, value: int):
        """
        Updates the timestamp of the last filter change.

        :param value: Unix timestamp (in seconds).
        """
        self._zones[self._zone_select].last_filter_change = value
        self._key_changed(Device._Zone, "last-filter-change", value)

    def get_time_profile_name(self:Device,number: int) -> str:
        """
        Get the name of the specified time profile (1–10).

        :param number: Time profile index.
        :return: Profile name or empty string if out of range.
        """
        if number < 1 or number > 10:
            self._logger.error("Index of time-profile is out of range")
            return ""
        return self._system.__getattribute__(f"time_profile_{number}_name")

    def set_time_profile_name(self:Device,number: int, value: str):
        """
        Set the name for the specified time profile (1–10). The name must not exceed 15 characters.

        :param number: Time profile index.
        :param value: New profile name.
        """
        if number < 1 or number > 10:
            self._logger.error("Index of time-profile is out of range")
            return
        self._system.__setattr__(f"time_profile_{number}_name",value)
        self._key_changed(Device._System,f"time_profile_{number}_name",value)

    def get_time_profile_data(self:Device,number: int) -> list[bytes]:
        """
        Get the raw data of the specified time profile (1–10).

        :param number: Time profile index.
        :return: Profile data or empty list if out of range.
        """
        if number < 1 or number > 10:
            self._logger.error("Index of time-profile is out of range")
            return []
        return self._system.__getattribute__(f"time_profile_{number}_data")

    def set_time_profile_data(self:Device,number: int, value: list[bytes]):
        """
        Updates the raw byte data of the specified time profile.

        Use with caution, as incorrect values may lead to unintended system behavior.

        :param number: Index of the time profile (1–10).
        :param value: List of bytes representing the time profile configuration.
        """

        if number < 1 or number > 10:
            self._logger.error("Index of time-profile is out of range")
            return
        if len(list) % 4 != 0:
            self._logger.warning("The length of the list must be a multiple of four")
        self._system.__setattr__(f"time_profile_{number}_data",{"type":"Buffer","data":value})
        self._key_changed(Device._System,f"time_profile_{number}_data",{"type":"Buffer","data":value})


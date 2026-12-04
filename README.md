# getAir SmartControl

Custom Home Assistant integration to control and monitor getAir ventilation systems.

> [!IMPORTANT]
> **Unofficial community project.** This integration is not developed, maintained or supported by
> getAir GmbH. Please report problems with the integration here on GitHub, not to getAir support.
> getAir® and the getAir logo are trademarks of getAir GmbH; the logo is used with their permission.
>
> **Inoffizielles Community-Projekt.** Diese Integration ist keine offizielle Integration der
> getAir GmbH und wird von ihr weder entwickelt noch betreut. Fehler bitte hier auf GitHub melden,
> nicht beim getAir-Support. getAir® und das getAir-Logo sind Marken der getAir GmbH; das Logo wird
> mit deren Erlaubnis verwendet.

## Features
- Supported controllers: getAir SmartControl hub (tested), ComfortControl Pro / Pro BT (experimental)
- Multi-zone support
- Sensors for temperature, humidity and speed
- Binary sensors for system state
- UI-based configuration (Config Flow)

## Installation
Install via HACS as a custom repository.

## Configuration
Configuration is done via the Home Assistant UI.

## Troubleshooting
If setup fails or the ventilation does not react, please attach both of the following to your issue:

1. **Debug log** – *Settings → Devices & services → getAir SmartControl → Configure* and enable
   **Extended logging (debug)**. Every API request is then logged with path, HTTP status, duration
   and response (credentials and tokens are never logged). The option survives restarts, so it can
   stay on to catch rare problems.
2. **Diagnostics** – in the integration's ⋮ menu choose **Download diagnostics**. The file contains
   the last 200 API requests, error counters and the current device data. Credentials are removed
   and the device ID is masked.

Even without debug logging, a failed setup writes the last API requests (path and HTTP status)
to the log as a warning.

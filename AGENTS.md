# Agent instructions

This file provides guidance to coding agents working with code in this repository.

## Project Overview

**yalexs2mqtt** is a BLE-to-MQTT bridge for Yale/August smart locks. It uses [yalexs-ble](https://github.com/bdraco/yalexs-ble) to connect to locks via Bluetooth and bridges commands/state to MQTT, making locks controllable from home automation systems like Home Assistant.

## Development Setup

```sh
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
pip install pytest pytest-asyncio flake8
```

## Commands

```sh
# Run tests
pytest

# Run a single test
pytest tests/unit/test_foo.py::test_specific_function

# Lint (only these error classes are enforced in CI)
flake8 . --count --select=E9,F63,F7,F82 --show-source --statistics

# Build Docker image locally
docker build -t yalexs2mqtt .
docker run -it --net=host --cap-add=NET_ADMIN -v ${PWD}/config:/app/config yalexs2mqtt
```

## Architecture

The entire application lives in a single file: `yalexs2mqtt.py` (~254 lines).

**Main flow:**
1. `Yalexs2MqttBridge` loads `config/config.json` into `LockConfig` and `MqttConfig` dataclasses
2. Connects to MQTT broker, subscribes to `yalexs/{SERIAL}/set` for commands (`LOCK`, `UNLOCK`, `UPDATE`)
3. Creates a `PushLock` (yalexs-ble) and `BleakScanner`, then starts BLE scanning. With `SCAN_MODE=passive` (the default) it also registers a `LockMonitor`: BlueZ announces unchanged broadcasts only to a monitor's `DeviceFound`, which bleak ignores, and without them a quiet lock looks offline. With `READ_ACTIVITY_LOG=true` an `ActivityLogReader` has `PushLock` read the lock's activity log, which removes the entries from the lock. Until the log is empty, the lock's broadcast flag stays at 1 and changes made by hand go unnoticed
4. Registers `_new_state_callback` — fires on any lock state change, publishes JSON to `yalexs/{SERIAL}/currentValue` (retained)
5. Main loop polls for MQTT commands using `asyncio.Event` with 1s timeout
6. Health check HTTP server runs on `:8080/health` in a daemon thread: 200 while the lock has been heard (advertisement or state update) within `LOCK_SILENCE_LIMIT_SECONDS`, else 503. Past that limit the bridge exits so the container restarts and resets the adapter

**MQTT topics:**
- Subscribe: `yalexs/{SERIAL}/set`
- Publish state: `yalexs/{SERIAL}/currentValue` (retained)
- Bridge availability: `yalexs/bridge/availability` (`online`/`offline`, retained). `online` means the lock was heard over Bluetooth in the last 5 minutes; `offline` is also the MQTT last will.

**State JSON shape** (published on every lock state change):
```json
{
  "state": { "lock": "LOCKED", "door": "CLOSED", "battery": {...}, "auth": {...} },
  "connection_info": { "rssi": -72 },
  "last_updated": "2025-01-19T22:24:03.835916"
}
```
Enum values from yalexs-ble are serialized to their `.name` string via `_custom_asdict_factory`.

## Releasing

Every merge to `main` is tested, tagged and published by CI as
`kwv4/yalexs2mqtt:{version}` and `:latest` (amd64 + arm64). The PR title sets the version:

| PR title | Release |
|---|---|
| `docs:`, `ci:`, `test:` | None |
| `feat:` | Minor |
| `!` before the colon, such as `feat!:` | Major |
| Anything else | Patch |

Don't push version tags by hand. Dependabot pip and docker PRs merge and release themselves once the tests pass. `latest` is also rebuilt weekly.

Required GitHub secrets: `DOCKERHUB_USER`, `DOCKERHUB_TOKEN`.

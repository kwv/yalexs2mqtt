import asyncio
import json
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, Optional

import paho.mqtt.client as mqtt
from bleak import BleakScanner
from bleak.args.bluez import OrPattern
from bleak.assigned_numbers import AdvertisementDataType
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from yalexs_ble import LockState, PushLock
from yalexs_ble.const import YALE_MFR_ID, ConnectionInfo, LockInfo
from yalexs_ble.session import (
    DisconnectedError,
    OperationFailedError,
    OperationIncompleteError,
)

# Constants for configuration keys
CONFIG_LOCK = "lock"
CONFIG_MQTT = "mqtt"
LOCK_SERIAL_KEY = "serial"
LOCK_ADDRESS_KEY = "bluetoothAddress"
LOCK_KEY_KEY = "handshakeKey"
LOCK_KEY_INDEX_KEY = "handshakeKeyIndex"
MQTT_USER_KEY = "mqtt_user"
MQTT_PASSWORD_KEY = "mqtt_password"
MQTT_BROKER_ADDRESS_KEY = "broker_address"

AVAILABILITY_TOPIC = "yalexs/bridge/availability"
# The lock advertises every few seconds. Nothing from it for this long means the
# Bluetooth adapter has hung, or the lock is out of range or out of power.
LOCK_SILENCE_LIMIT_SECONDS = 300

# "active" asks every device in range for more details and restarts the scan about
# every 10 seconds. "passive" only listens, for broadcasts from Yale/August locks.
# entrypoint.sh reads the same variable to start bluetoothd with what passive needs.
SCAN_MODE_ENV = "SCAN_MODE"
SCAN_MODES = ("active", "passive")

VERSION = os.environ.get("APP_VERSION", "unknown")

# Set up logging
_LOGGER = logging.getLogger(__name__)
logging.basicConfig(
    format="%(asctime)s %(levelname)-8s %(message)s",
    level=logging.INFO,
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("yalexs_ble").setLevel(logging.INFO)
logging.getLogger("bleak_retry_connector").setLevel(logging.INFO)


@dataclass
class LockConfig:
    serial: str
    address: str
    key: str
    key_index: int


@dataclass
class MqttConfig:
    user: str
    password: str
    broker_address: str


def create_scanner(detection_callback) -> BleakScanner:
    """Build the scanner for SCAN_MODE ("active" if unset or empty).

    Passive scans don't receive the lock's name, so the lock is then recognized
    only by its bluetoothAddress.
    """
    mode = os.environ.get(SCAN_MODE_ENV) or "active"
    if mode not in SCAN_MODES:
        _LOGGER.fatal(f"{SCAN_MODE_ENV} must be one of {SCAN_MODES}, not {mode!r}")
        sys.exit(1)
    _LOGGER.info("Scan mode: %s", mode)
    if mode == "active":
        return BleakScanner(detection_callback)
    lock_broadcast = OrPattern(
        0,
        AdvertisementDataType.MANUFACTURER_SPECIFIC_DATA,
        YALE_MFR_ID.to_bytes(2, "little"),
    )
    return BleakScanner(
        detection_callback,
        scanning_mode="passive",
        bluez={"or_patterns": [lock_broadcast]},
    )


class Yalexs2MqttBridge:
    def __init__(self, config_path: str = "config/config.json"):
        self.config = self._load_config(config_path)
        self.lock_config = self._parse_lock_config(self.config)
        self.mqtt_config = self._parse_mqtt_config(self.config)

        self.mqtt_client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.mqtt_command_event = asyncio.Event()
        self.mqtt_message: Optional[str] = None
        self.push_lock: Optional[PushLock] = None
        self.scanner: Optional[BleakScanner] = None
        self._last_heard: Optional[float] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _load_config(self, path: str) -> Dict[str, Any]:
        try:
            with open(path, "r") as config_file:
                return json.load(config_file)
        except FileNotFoundError:
            _LOGGER.fatal(f"Configuration file not found at {path}")
            sys.exit(1)
        except json.JSONDecodeError:
            _LOGGER.fatal(f"Invalid JSON in configuration file at {path}")
            sys.exit(1)

    def _parse_lock_config(self, config: Dict[str, Any]) -> LockConfig:
        try:
            lock_data = config[CONFIG_LOCK]
            return LockConfig(
                serial=lock_data[LOCK_SERIAL_KEY],
                address=lock_data[LOCK_ADDRESS_KEY],
                key=lock_data[LOCK_KEY_KEY],
                key_index=lock_data[LOCK_KEY_INDEX_KEY],
            )
        except KeyError as e:
            _LOGGER.fatal(f"Missing lock configuration key: {e}")
            sys.exit(1)

    def _parse_mqtt_config(self, config: Dict[str, Any]) -> MqttConfig:
        try:
            mqtt_data = config[CONFIG_MQTT]
            return MqttConfig(
                user=mqtt_data[MQTT_USER_KEY],
                password=mqtt_data[MQTT_PASSWORD_KEY],
                broker_address=mqtt_data[MQTT_BROKER_ADDRESS_KEY],
            )
        except KeyError as e:
            _LOGGER.fatal(f"Missing MQTT configuration key: {e}")
            sys.exit(1)

    def _custom_asdict_factory(self, data: Any) -> Dict[str, Any]:
        def convert_value(obj: Any) -> Any:
            if isinstance(obj, Enum):
                return obj.name
            return obj

        return {k: convert_value(v) for k, v in data.__dict__.items()}

    def on_status_update(self, status: str) -> None:
        self.mqtt_client.publish(
            f"yalexs/{self.lock_config.serial}/currentValue", status, retain=True
        )
        _LOGGER.info(status)

    def on_mqtt_message(
        self, client: mqtt.Client, userdata: Any, message: mqtt.MQTTMessage
    ) -> None:
        try:
            _LOGGER.info(f"New MQTT message received: {message.payload.decode()}")
            self.mqtt_message = message.payload.decode("utf-8")
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self.mqtt_command_event.set)
            else:
                self.mqtt_command_event.set()
        except Exception as e:
            _LOGGER.error(f"Error processing MQTT message: {e}")

    def on_mqtt_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: Dict[str, Any],
        reason_code: int,
        properties: Any,
    ) -> None:
        if reason_code == 0:
            client.subscribe(f"yalexs/{self.lock_config.serial}/set")
            self._publish_availability()
        else:
            _LOGGER.fatal(f"MQTT connection error: {reason_code}")
            sys.exit(1)

    async def setup_mqtt(self) -> None:
        self.mqtt_client.username_pw_set(
            self.mqtt_config.user, self.mqtt_config.password
        )
        self.mqtt_client.on_message = self.on_mqtt_message
        self.mqtt_client.on_connect = self.on_mqtt_connect
        # The broker publishes this if the bridge exits or loses its connection.
        self.mqtt_client.will_set(AVAILABILITY_TOPIC, "offline", qos=1, retain=True)
        self.mqtt_client.connect_async(self.mqtt_config.broker_address)
        self.mqtt_client.loop_start()

    def is_healthy(self) -> bool:
        """Whether the lock has been heard over Bluetooth recently."""
        return (
            self._last_heard is not None
            and time.monotonic() - self._last_heard < LOCK_SILENCE_LIMIT_SECONDS
        )

    def _publish_availability(self) -> None:
        self.mqtt_client.publish(
            AVAILABILITY_TOPIC,
            "online" if self.is_healthy() else "offline",
            qos=1,
            retain=True,
        )

    def _mark_heard(self) -> None:
        was_healthy = self.is_healthy()
        self._last_heard = time.monotonic()
        if not was_healthy:
            self._publish_availability()

    def _on_advertisement(self, device: BLEDevice, ad: AdvertisementData) -> None:
        if (
            device.address.upper() == self.lock_config.address.upper()
            or ad.local_name == self.lock_config.serial
        ):
            self._mark_heard()
        self.push_lock.update_advertisement(device, ad)

    def _new_state_callback(
        self, new_state: LockState, lock_info: LockInfo, connection_info: ConnectionInfo
    ) -> None:
        self._mark_heard()
        state_json = json.dumps(new_state, default=self._custom_asdict_factory)
        connection_json = json.dumps(
            connection_info, default=self._custom_asdict_factory
        )
        merged_json = json.dumps(
            {
                "state": json.loads(state_json),
                "connection_info": json.loads(connection_json),
                "last_updated": datetime.today().isoformat(),
            }
        )
        self.on_status_update(merged_json)

    async def _run_command(self, command: Optional[str]) -> None:
        """Send one MQTT command (LOCK, UNLOCK, UPDATE) to the lock.

        A failed or unconfirmed operation (e.g. a jam) is logged and the
        bridge keeps running; the lock's resulting state is still published
        through the state callback.
        """
        try:
            if command == "LOCK":
                await self.push_lock.lock()
            elif command == "UNLOCK":
                await self.push_lock.unlock()
            elif command == "UPDATE":
                await self.push_lock.update()
            else:
                _LOGGER.error(f"Unknown command: {command}")
        except (OperationFailedError, OperationIncompleteError) as e:
            _LOGGER.error(f"{command} command failed: {e}")

    async def run(self) -> None:
        _LOGGER.info("yalexs2mqtt version %s starting", VERSION)
        self._loop = asyncio.get_running_loop()
        await self.setup_mqtt()

        http_thread = threading.Thread(
            target=run_http_server,
            args=(self.is_healthy,),
            daemon=True,
        )
        http_thread.start()

        self.push_lock = PushLock(
            local_name=self.lock_config.serial,
            address=self.lock_config.address,
            key=self.lock_config.key,
            key_index=self.lock_config.key_index,
        )
        self.scanner = create_scanner(self._on_advertisement)

        cancel_callback = self.push_lock.register_callback(self._new_state_callback)
        cancel_connect = None

        try:
            await self.scanner.start()
            cancel_connect = await self.push_lock.start()
            _LOGGER.info(
                "Started, waiting for lock to be discovered with local_name: %s",
                self.push_lock.local_name,
            )
            await self.push_lock.wait_for_first_update(10000)
            _LOGGER.info(
                "Connected - Keys are good: %s",
                self.push_lock.is_connected,
            )
            while True:
                # Exit so the container restarts, which resets the adapter.
                if self._last_heard is not None and not self.is_healthy():
                    raise RuntimeError(
                        f"nothing heard from the lock for {LOCK_SILENCE_LIMIT_SECONDS}s"
                    )
                done, pending = await asyncio.wait(
                    [asyncio.create_task(self.mqtt_command_event.wait())],
                    timeout=1.0,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if self.mqtt_command_event.is_set():
                    try:
                        await self._run_command(self.mqtt_message)
                    finally:
                        self.mqtt_message = None
                        self.mqtt_command_event.clear()

        except DisconnectedError as e:
            _LOGGER.critical(
                f"Disconnected Error: {e}. "
                "Check your handshakeKey and handshakeKeyIndex in config.json."
            )
            sys.exit(1)
        except Exception as e:
            _LOGGER.fatal(f"An error occurred: {e}")
            sys.exit(1)
        finally:
            cancel_callback()
            if cancel_connect:
                cancel_connect()
            if self.scanner:
                await self.scanner.stop()
            _LOGGER.info("Cleanly exited.")


def run_http_server(is_healthy):
    class HealthCheckHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                healthy = is_healthy()
                self.send_response(200 if healthy else 503)
                self.send_header("Content-type", "application/json")
                self.end_headers()
                body = "healthy" if healthy else "unhealthy"
                self.wfile.write(json.dumps({"status": body}).encode())
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            pass

    class ReusableHTTPServer(HTTPServer):
        allow_reuse_address = True

    try:
        ReusableHTTPServer(("", 8080), HealthCheckHandler).serve_forever()
    except Exception as e:
        _LOGGER.error(f"Health check server failed: {e}", exc_info=True)


if __name__ == "__main__":
    bridge = Yalexs2MqttBridge()
    asyncio.run(bridge.run())

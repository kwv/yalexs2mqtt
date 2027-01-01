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
from typing import Annotated, Any, Callable, Dict, Optional

import paho.mqtt.client as mqtt
from bleak import BleakScanner
from bleak.args.bluez import OrPattern
from bleak.assigned_numbers import AdvertisementDataType
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from dbus_fast import BusType, Message, MessageType, PropertyAccess
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import DBusObjectPath, DBusSignature, DBusStr
from dbus_fast.service import ServiceInterface, dbus_method, dbus_property
from yalexs_ble import LockState, PushLock
from yalexs_ble.activity_log import LogRecord
from yalexs_ble.const import (
    LOG_TYPE_GET_LOG_ERROR,
    YALE_MFR_IDS,
    ConnectionInfo,
    LockInfo,
)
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

# "passive" only listens, for broadcasts from Yale/August locks. "active" asks every
# device in range for more details and restarts the scan about every 10 seconds.
# entrypoint.sh reads the same variable, with the same default, to start bluetoothd
# with what passive needs.
SCAN_MODE_ENV = "SCAN_MODE"
SCAN_MODES = ("passive", "active")
DEFAULT_SCAN_MODE = "passive"
# Manufacturer data starts with the manufacturer ID.
LOCK_BROADCASTS = [
    OrPattern(
        0,
        AdvertisementDataType.MANUFACTURER_SPECIFIC_DATA,
        mfr_id.to_bytes(2, "little"),
    )
    for mfr_id in YALE_MFR_IDS
]
# The adapter entrypoint.sh resets.
ADAPTER_PATH = "/org/bluez/hci0"

# "true" reads the lock's activity log, which removes the entries from the lock.
READ_ACTIVITY_LOG_ENV = "READ_ACTIVITY_LOG"
# Waits before reading the log again while the lock still reports unread entries.
# The wait doubles each time, because every read costs the lock a connection.
LOG_RETRY_MIN_SECONDS = 30
LOG_RETRY_MAX_SECONDS = 3600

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


def get_scan_mode() -> str:
    """SCAN_MODE from the environment, "passive" if unset or empty."""
    mode = os.environ.get(SCAN_MODE_ENV) or DEFAULT_SCAN_MODE
    if mode not in SCAN_MODES:
        _LOGGER.fatal(f"{SCAN_MODE_ENV} must be one of {SCAN_MODES}, not {mode!r}")
        sys.exit(1)
    return mode


def get_read_activity_log() -> bool:
    """READ_ACTIVITY_LOG from the environment, False if unset or empty."""
    value = (os.environ.get(READ_ACTIVITY_LOG_ENV) or "false").lower()
    if value not in ("true", "false"):
        _LOGGER.fatal(f"{READ_ACTIVITY_LOG_ENV} must be true or false, not {value!r}")
        sys.exit(1)
    return value == "true"


def create_scanner(mode: str, detection_callback) -> BleakScanner:
    """Build the scanner for a scan mode.

    Passive scans don't receive the lock's name, so the lock is then recognized
    only by its bluetoothAddress.
    """
    if mode == "active":
        return BleakScanner(detection_callback)
    return BleakScanner(
        detection_callback,
        scanning_mode="passive",
        bluez={"or_patterns": LOCK_BROADCASTS},
    )


class LockMonitor(ServiceInterface):
    """Calls on_heard for every broadcast from the lock during a passive scan.

    BlueZ announces a repeated, unchanged broadcast only by calling DeviceFound
    here. BleakScanner ignores that call, so it reports only changes.
    """

    PATH = "/yalexs2mqtt/monitor"

    def __init__(self, address: str, on_heard: Callable[[], None]):
        super().__init__("org.bluez.AdvertisementMonitor1")
        self._device = "/dev_" + address.upper().replace(":", "_")
        self._on_heard = on_heard

    async def start(self) -> Callable[[], None]:
        """Register with BlueZ. Returns a function that stops the monitor."""
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        reply = await bus.call(
            Message(
                destination="org.bluez",
                path=ADAPTER_PATH,
                interface="org.bluez.AdvertisementMonitorManager1",
                member="RegisterMonitor",
                signature="o",
                body=[self.PATH],
            )
        )
        if reply.message_type == MessageType.ERROR:
            bus.disconnect()
            raise RuntimeError(f"BlueZ refused the lock monitor: {reply.error_name}")
        # BlueZ only picks up monitors exported after registering.
        bus.export(self.PATH, self)
        return bus.disconnect

    @dbus_method()
    def Release(self) -> None:
        pass

    @dbus_method()
    def Activate(self) -> None:
        pass

    @dbus_method()
    def DeviceFound(self, device: DBusObjectPath) -> None:
        if device.endswith(self._device):
            self._on_heard()

    @dbus_method()
    def DeviceLost(self, device: DBusObjectPath) -> None:
        pass

    @dbus_property(PropertyAccess.READ)
    def Type(self) -> DBusStr:
        return "or_patterns"

    @dbus_property(PropertyAccess.READ)
    def Patterns(self) -> Annotated[list[OrPattern], DBusSignature("a(yyay)")]:
        return LOCK_BROADCASTS


class ActivityLogReader:
    """Keeps the lock's activity log empty, so its broadcasts announce new activity.

    The lock broadcasts a one-byte flag: 1 while its log has unread entries, else 0.
    PushLock connects when the flag changes, so a log left unread hides every later
    change made at the lock. Reading an entry removes it from the lock.
    """

    def __init__(self, push_lock: PushLock):
        self._push_lock = push_lock
        self._unregister: Optional[Callable[[], None]] = None
        # None until the lock's first broadcast.
        self._unread: Optional[bool] = None
        self._retry_wait = LOG_RETRY_MIN_SECONDS
        self._retry_at = 0.0

    def start(self) -> None:
        """Ask PushLock to read the log on its next connection."""
        self.stop()
        self._unregister = self._push_lock.register_log_record_callback(self._on_record)
        self._retry_at = time.monotonic() + self._retry_wait

    def stop(self) -> None:
        if self._unregister:
            self._unregister()
            self._unregister = None

    def on_broadcast(self, ad: AdvertisementData) -> None:
        """Note the flag in one of the lock's broadcasts.

        Call before PushLock.update_advertisement, so that the connection it makes
        for the same change also reads the log.
        """
        values = (ad.manufacturer_data.get(mfr_id) for mfr_id in YALE_MFR_IDS)
        # Longer data is the lock's ID, not the flag.
        data = next((value for value in values if value and len(value) == 1), None)
        if data is None:
            return
        unread = data[0] == 1
        if not unread:
            self._retry_wait = LOG_RETRY_MIN_SECONDS
        elif self._unread is False:
            self.start()
        self._unread = unread

    def retry_if_unread(self) -> None:
        """Read again if the flag is still set after the last read. Call regularly.

        Covers a failed read, and activity logged between a read and the next
        broadcast, when the flag never shows as 0.
        """
        if (
            self._unread
            and not self._push_lock.is_connected
            and time.monotonic() >= self._retry_at
        ):
            self._retry_wait = min(self._retry_wait * 2, LOG_RETRY_MAX_SECONDS)
            self.start()

    async def _on_record(self, record: LogRecord, backlog: bool) -> None:
        if record.log_type == LOG_TYPE_GET_LOG_ERROR:
            return  # end of the log
        # Only these fields: other record types can hold keypad codes.
        details = []
        for name in ("op_code", "current_lock_state", "current_door_state"):
            value = getattr(record, name, None)
            if value is not None:
                details.append(getattr(value, "name", str(value)))
        if (stamp := getattr(record, "time_stamp", None)) is not None:
            details.append(datetime.fromtimestamp(stamp).isoformat())
        _LOGGER.info("Lock activity: %s %s", type(record).__name__, " ".join(details))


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
        self.log_reader: Optional[ActivityLogReader] = None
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
            if self.log_reader:
                self.log_reader.on_broadcast(ad)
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
        scan_mode = get_scan_mode()
        read_activity_log = get_read_activity_log()
        _LOGGER.info("Scan mode: %s", scan_mode)
        _LOGGER.info("Read activity log: %s", read_activity_log)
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
        self.scanner = create_scanner(scan_mode, self._on_advertisement)

        if read_activity_log:
            self.log_reader = ActivityLogReader(self.push_lock)
            self.log_reader.start()

        cancel_callback = self.push_lock.register_callback(self._new_state_callback)
        cancel_connect = None
        stop_monitor = None

        try:
            await self.scanner.start()
            if scan_mode == "passive":
                monitor = LockMonitor(self.lock_config.address, self._mark_heard)
                stop_monitor = await monitor.start()
            cancel_connect = await self.push_lock.start()
            _LOGGER.info(
                "Started, waiting for lock %s at %s",
                self.lock_config.serial,
                self.lock_config.address,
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
                if self.log_reader:
                    self.log_reader.retry_if_unread()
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
            if self.log_reader:
                self.log_reader.stop()
            if cancel_connect:
                cancel_connect()
            if stop_monitor:
                stop_monitor()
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

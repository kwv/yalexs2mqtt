import asyncio
import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest
from dbus_fast import MessageType
from yalexs_ble import PushLock
from yalexs_ble.activity_log import parse_log_event_packet
from yalexs_ble.const import OperationError
from yalexs_ble.session import OperationFailedError, OperationIncompleteError

# Add current directory to sys.path
sys.path.append(os.getcwd())

# Mock config loading
with (
    patch("builtins.open", create=True) as mock_open,
    patch("json.load") as mock_json_load,
):
    mock_json_load.return_value = {
        "lock": {
            "serial": "ASDFGH1234",
            "bluetoothAddress": "0A:1B:2C:3D:4E:5F",
            "handshakeKey": "1798AF9EA2E0B3E86D94809A3483E716",
            "handshakeKeyIndex": 1,
        },
        "mqtt": {
            "broker_address": "127.0.0.1",
            "mqtt_user": "test",
            "mqtt_password": "test",
        },
    }
    from yalexs2mqtt import (
        LOG_RETRY_MAX_SECONDS,
        LOG_RETRY_MIN_SECONDS,
        ActivityLogReader,
        DisconnectedError,
        LockMonitor,
        Yalexs2MqttBridge,
        create_scanner,
        get_read_activity_log,
        get_scan_mode,
    )


# These stand-ins use autospec=True so they are built from the *installed*
# library rather than accepting anything. Because requirements.txt is unpinned,
# CI installs the newest yalexs-ble/paho-mqtt on every run, so a rename or
# signature change upstream fails these tests instead of shipping a broken
# image to `latest`. Async methods are detected automatically, so there is no
# need to hand-assign AsyncMock.
@pytest.fixture
def mock_client():
    with patch("yalexs2mqtt.mqtt.Client", autospec=True) as mock:
        yield mock.return_value


@pytest.fixture
def mock_push_lock():
    with patch("yalexs2mqtt.PushLock", autospec=True) as mock:
        instance = mock.return_value
        # start() returns a plain sync cancel callable -- Callable[[], None] --
        # which autospec cannot infer from the return annotation.
        instance.start.return_value = MagicMock()
        yield instance


@pytest.fixture
def mock_scanner():
    with patch("yalexs2mqtt.BleakScanner", autospec=True) as mock:
        yield mock.return_value


@pytest.fixture(autouse=True)
def mock_monitor():
    """Keeps the default, passive mode off the system D-Bus."""
    with patch("yalexs2mqtt.LockMonitor", autospec=True) as mock:
        mock.return_value.start.return_value = MagicMock()
        yield mock


@pytest.fixture
def bridge(mock_client):
    # We need to mock open/json.load again for the class instantiation
    # if it loads config in init
    with patch("builtins.open", create=True), patch("json.load") as mock_json_load:
        mock_json_load.return_value = {
            "lock": {
                "serial": "ASDFGH1234",
                "bluetoothAddress": "0A:1B:2C:3D:4E:5F",
                "handshakeKey": "1798AF9EA2E0B3E86D94809A3483E716",
                "handshakeKeyIndex": 1,
            },
            "mqtt": {
                "broker_address": "127.0.0.1",
                "mqtt_user": "test",
                "mqtt_password": "test",
            },
        }
        return Yalexs2MqttBridge()


def test_on_mqtt_message_lock(bridge):
    message = MagicMock()
    message.payload.decode.return_value = "LOCK"
    bridge.on_mqtt_message(bridge.mqtt_client, None, message)
    assert bridge.mqtt_message == "LOCK"
    assert bridge.mqtt_command_event.is_set()


def test_on_mqtt_message_unlock(bridge):
    message = MagicMock()
    message.payload.decode.return_value = "UNLOCK"
    bridge.on_mqtt_message(bridge.mqtt_client, None, message)
    assert bridge.mqtt_message == "UNLOCK"
    assert bridge.mqtt_command_event.is_set()


def test_on_mqtt_connect(bridge):
    bridge.on_mqtt_connect(bridge.mqtt_client, None, {}, 0, None)
    bridge.mqtt_client.subscribe.assert_called_with("yalexs/ASDFGH1234/set")


def test_new_state_publishing(bridge):
    status_json = json.dumps(
        {
            "state": {"lock": "LOCKED"},
            "connection_info": {"rssi": -70},
            "last_updated": "2025-01-01T12:00:00",
        }
    )

    bridge.on_status_update(status_json)
    bridge.mqtt_client.publish.assert_called_with(
        "yalexs/ASDFGH1234/currentValue", status_json, retain=True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command, expected, not_expected",
    [
        ("LOCK", "lock", "unlock"),
        ("UNLOCK", "unlock", "lock"),
    ],
)
async def test_run_loop_command(
    bridge, mock_push_lock, mock_scanner, command, expected, not_expected
):
    # Simulate a LOCK/UNLOCK command coming from MQTT
    original_wait = asyncio.wait

    call_count = 0

    async def side_effect_wait(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First wait, let's set the event
            bridge.mqtt_message = command
            bridge.mqtt_command_event.set()
            return await original_wait(*args, **kwargs)
        else:
            # Break the loop
            raise Exception("Break Loop")

    with (
        patch("asyncio.wait", side_effect=side_effect_wait),
        patch("sys.exit"),
        patch("yalexs2mqtt.run_http_server"),
    ):
        try:
            await bridge.run()
        except Exception as e:
            if str(e) != "Break Loop":
                raise e

    getattr(mock_push_lock, expected).assert_awaited_once()
    # A command must never trigger the opposite action on the lock.
    getattr(mock_push_lock, not_expected).assert_not_awaited()


@pytest.mark.asyncio
async def test_disconnected_error_handling(bridge, mock_push_lock, mock_scanner):
    # Simulate DisconnectedError
    mock_push_lock.start.side_effect = DisconnectedError("Disconnected")

    with (
        patch("sys.exit") as mock_exit,
        patch("yalexs2mqtt._LOGGER.critical") as mock_log,
        patch("yalexs2mqtt.run_http_server"),
    ):
        await bridge.run()

        mock_log.assert_called_with(
            "Disconnected Error: "
            "Disconnected. Check your handshakeKey and handshakeKeyIndex in config.json."
        )
        mock_exit.assert_called_with(1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        OperationFailedError("lock", OperationError.MECH_TIMEOUT),
        OperationIncompleteError("lock"),
    ],
)
async def test_failed_operation_keeps_bridge_running(
    bridge, mock_push_lock, mock_scanner, error
):
    # A lock that reports a failure (e.g. jammed) must not take the bridge
    # down; the next command is still handled.
    mock_push_lock.lock.side_effect = error
    commands = iter(["LOCK", "UNLOCK"])
    original_wait = asyncio.wait

    async def side_effect_wait(*args, **kwargs):
        try:
            bridge.mqtt_message = next(commands)
        except StopIteration:
            raise Exception("Break Loop")
        bridge.mqtt_command_event.set()
        return await original_wait(*args, **kwargs)

    with (
        patch("asyncio.wait", side_effect=side_effect_wait),
        patch("sys.exit") as mock_exit,
        patch("yalexs2mqtt.run_http_server"),
        patch("yalexs2mqtt._LOGGER.error") as mock_log,
    ):
        await bridge.run()

    mock_push_lock.lock.assert_awaited_once()
    mock_push_lock.unlock.assert_awaited_once()
    mock_log.assert_any_call(f"LOCK command failed: {error}")
    # Only the loop-breaking exception reaches the fatal handler.
    assert mock_exit.call_count == 1


AVAILABILITY = "yalexs/bridge/availability"
LOCK_ADDRESS = "0A:1B:2C:3D:4E:5F"


@pytest.fixture
def clock():
    with patch("yalexs2mqtt.time.monotonic", return_value=1000.0) as mock:
        yield mock


def advertise(bridge, address=LOCK_ADDRESS, local_name=None):
    bridge.push_lock = MagicMock()
    device, ad = MagicMock(address=address), MagicMock(local_name=local_name)
    bridge._on_advertisement(device, ad)
    bridge.push_lock.update_advertisement.assert_called_once_with(device, ad)


def availability(client):
    return [
        c.args[1] for c in client.publish.call_args_list if c.args[0] == AVAILABILITY
    ]


def test_health_follows_how_recently_the_lock_was_heard(bridge, clock):
    assert not bridge.is_healthy()
    advertise(bridge)
    assert bridge.is_healthy()
    clock.return_value += 299
    assert bridge.is_healthy()
    clock.return_value += 1
    assert not bridge.is_healthy()
    advertise(bridge, address="other", local_name="ASDFGH1234")
    assert bridge.is_healthy()


def test_other_devices_do_not_count_as_the_lock(bridge, clock):
    advertise(bridge, address="FF:FF:FF:FF:FF:FF", local_name="someone-else")
    assert not bridge.is_healthy()
    assert availability(bridge.mqtt_client) == []


def test_online_is_published_once_when_the_lock_is_heard(bridge, clock):
    advertise(bridge)
    advertise(bridge)
    bridge.mqtt_client.publish.assert_called_once_with(
        AVAILABILITY, "online", qos=1, retain=True
    )


def test_connect_publishes_current_availability(bridge, clock):
    bridge.on_mqtt_connect(bridge.mqtt_client, None, {}, 0, None)
    advertise(bridge)
    # A reconnect, e.g. after a broker restart that lost the retained copy.
    bridge.on_mqtt_connect(bridge.mqtt_client, None, {}, 0, None)
    assert availability(bridge.mqtt_client) == ["offline", "online", "online"]


@pytest.mark.asyncio
async def test_last_will_is_set_before_connecting(bridge):
    await bridge.setup_mqtt()
    names = [c[0] for c in bridge.mqtt_client.method_calls]
    assert names.index("will_set") < names.index("connect_async")
    bridge.mqtt_client.will_set.assert_called_once_with(
        AVAILABILITY, "offline", qos=1, retain=True
    )
    assert availability(bridge.mqtt_client) == []


@pytest.mark.asyncio
async def test_a_silent_lock_ends_the_bridge(
    bridge, mock_push_lock, mock_scanner, clock
):
    async def first_update(timeout):
        bridge._mark_heard()
        clock.return_value += 300

    mock_push_lock.wait_for_first_update.side_effect = first_update
    with (
        patch("sys.exit") as mock_exit,
        patch("yalexs2mqtt.run_http_server"),
    ):
        await asyncio.wait_for(bridge.run(), timeout=5)
    mock_exit.assert_called_once_with(1)
    mock_scanner.stop.assert_awaited_once()


@pytest.mark.parametrize(
    "value, expected",
    [(None, "passive"), ("", "passive"), ("active", "active"), ("passive", "passive")],
)
def test_scan_mode_is_passive_unless_set(monkeypatch, value, expected):
    monkeypatch.delenv("SCAN_MODE", raising=False)
    if value is not None:
        monkeypatch.setenv("SCAN_MODE", value)
    assert get_scan_mode() == expected


def test_unknown_scan_mode_stops_the_bridge(monkeypatch):
    monkeypatch.setenv("SCAN_MODE", "pasive")
    with pytest.raises(SystemExit):
        get_scan_mode()


def test_active_scanner_uses_the_defaults():
    callback = MagicMock()
    with patch("yalexs2mqtt.BleakScanner", autospec=True) as scanner:
        create_scanner("active", callback)
    scanner.assert_called_once_with(callback)


def test_passive_scanner_matches_both_lock_manufacturers():
    callback = MagicMock()
    with patch("yalexs2mqtt.BleakScanner", autospec=True) as scanner:
        create_scanner("passive", callback)
    scanner.assert_called_once_with(
        callback,
        scanning_mode="passive",
        # 0xFF is manufacturer data, which starts with the ID in little endian.
        bluez={"or_patterns": [(0, 0xFF, b"\xd1\x01"), (0, 0xFF, b"\x2e\x01")]},
    )


def test_installed_bleak_accepts_the_passive_settings():
    create_scanner("passive", MagicMock())


@pytest.fixture
def mock_bus():
    with patch("yalexs2mqtt.MessageBus", autospec=True) as mock:
        bus = mock.return_value
        bus.connect.return_value = bus
        yield bus


def test_monitor_hears_only_the_lock():
    heard = MagicMock()
    monitor = LockMonitor("0a:1b:2c:3d:4e:5f", heard)
    monitor.DeviceFound("/org/bluez/hci0/dev_FF_FF_FF_FF_FF_FF")
    heard.assert_not_called()
    monitor.DeviceFound("/org/bluez/hci0/dev_0A_1B_2C_3D_4E_5F")
    heard.assert_called_once_with()


@pytest.mark.asyncio
async def test_monitor_registers_before_exporting(mock_bus):
    mock_bus.call.return_value = MagicMock(message_type=MessageType.METHOD_RETURN)
    monitor = LockMonitor(LOCK_ADDRESS, MagicMock())
    stop = await monitor.start()

    names = [c[0] for c in mock_bus.method_calls]
    assert names.index("call") < names.index("export")
    message = mock_bus.call.call_args.args[0]
    assert (message.member, message.body) == ("RegisterMonitor", [LockMonitor.PATH])
    mock_bus.export.assert_called_once_with(LockMonitor.PATH, monitor)
    mock_bus.disconnect.assert_not_called()
    stop()
    mock_bus.disconnect.assert_called_once_with()


@pytest.mark.asyncio
async def test_refused_monitor_is_an_error(mock_bus):
    mock_bus.call.return_value = MagicMock(
        message_type=MessageType.ERROR, error_name="org.bluez.Error.Failed"
    )
    with pytest.raises(RuntimeError, match="org.bluez.Error.Failed"):
        await LockMonitor(LOCK_ADDRESS, MagicMock()).start()
    mock_bus.disconnect.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, monitored", [("active", False), ("passive", True)])
async def test_only_passive_mode_uses_the_monitor(
    bridge, mock_push_lock, mock_scanner, mock_monitor, monkeypatch, mode, monitored
):
    monkeypatch.setenv("SCAN_MODE", mode)
    mock_push_lock.start.side_effect = DisconnectedError("stop here")
    with patch("sys.exit"), patch("yalexs2mqtt.run_http_server"):
        await bridge.run()
    if monitored:
        mock_monitor.assert_called_once_with(LOCK_ADDRESS, bridge._mark_heard)
        mock_monitor.return_value.start.return_value.assert_called_once_with()
    else:
        mock_monitor.assert_not_called()
    mock_scanner.start.assert_awaited_once()


def flag(value):
    return MagicMock(manufacturer_data={465: value})


@pytest.fixture
def reader(clock):
    push_lock = MagicMock(spec=PushLock, is_connected=False)
    reader = ActivityLogReader(push_lock)
    reader.start()
    push_lock.register_log_record_callback.reset_mock()
    return reader


def reads(reader):
    """How many times the log was asked for since the last call."""
    register = reader._push_lock.register_log_record_callback
    count = register.call_count
    register.reset_mock()
    return count


@pytest.mark.parametrize(
    "value, expected", [(None, False), ("", False), ("true", True), ("False", False)]
)
def test_activity_log_is_left_alone_unless_enabled(monkeypatch, value, expected):
    monkeypatch.delenv("READ_ACTIVITY_LOG", raising=False)
    if value is not None:
        monkeypatch.setenv("READ_ACTIVITY_LOG", value)
    assert get_read_activity_log() is expected


def test_unknown_activity_log_setting_stops_the_bridge(monkeypatch):
    monkeypatch.setenv("READ_ACTIVITY_LOG", "yes")
    with pytest.raises(SystemExit):
        get_read_activity_log()


def test_log_is_read_when_the_flag_turns_on(reader):
    reader.on_broadcast(flag(b"\x01"))
    assert reads(reader) == 0  # start() already asked
    reader.on_broadcast(flag(b"\x00"))
    assert reads(reader) == 0
    reader.on_broadcast(flag(b"\x01"))
    reader.on_broadcast(flag(b"\x01"))
    assert reads(reader) == 1


@pytest.mark.parametrize("other", [{}, {465: bytes(18)}])
def test_the_flag_is_also_read_under_the_assa_abloy_id(reader, other):
    for value in (b"\x00", b"\x01"):
        reader.on_broadcast(MagicMock(manufacturer_data={**other, 302: value}))
    assert reads(reader) == 1


def test_only_the_one_byte_value_is_the_flag(reader):
    reader.on_broadcast(flag(b"\x00"))
    reader.on_broadcast(flag(b"\x01\x00" + bytes(16)))
    reader.on_broadcast(MagicMock(manufacturer_data={}))
    assert reads(reader) == 0


def test_a_flag_that_stays_on_is_retried_less_and_less_often(reader, clock):
    reader.on_broadcast(flag(b"\x01"))
    wait = LOG_RETRY_MIN_SECONDS
    for _ in range(10):
        clock.return_value += wait - 1
        reader.retry_if_unread()
        assert reads(reader) == 0
        clock.return_value += 1
        reader.retry_if_unread()
        assert reads(reader) == 1
        wait = min(wait * 2, LOG_RETRY_MAX_SECONDS)
    assert wait == LOG_RETRY_MAX_SECONDS

    reader.on_broadcast(flag(b"\x00"))
    reader.on_broadcast(flag(b"\x01"))
    assert reads(reader) == 1
    clock.return_value += LOG_RETRY_MIN_SECONDS
    reader.retry_if_unread()
    assert reads(reader) == 1


@pytest.mark.parametrize("value", [None, b"\x00"])
def test_no_retry_without_unread_activity(reader, clock, value):
    if value is not None:
        reader.on_broadcast(flag(value))
    clock.return_value += LOG_RETRY_MAX_SECONDS
    reader.retry_if_unread()
    assert reads(reader) == 0


def test_no_retry_while_connected(reader, clock):
    reader.on_broadcast(flag(b"\x01"))
    reader._push_lock.is_connected = True
    clock.return_value += LOG_RETRY_MAX_SECONDS
    reader.retry_if_unread()
    assert reads(reader) == 0


@pytest.mark.asyncio
async def test_installed_library_owes_a_read_each_time_it_is_asked():
    push_lock = PushLock(address=LOCK_ADDRESS, key="00" * 16, key_index=1)
    reader = ActivityLogReader(push_lock)
    for _ in range(2):
        push_lock._activity_drain_pending = False
        reader.start()
        assert push_lock._activity_drain_due()
        assert len(push_lock._activity_callbacks) == 1
    reader.stop()
    assert not push_lock._activity_drain_due()


@pytest.mark.asyncio
async def test_entries_are_logged_without_the_end_marker(reader, caplog):
    caplog.set_level("INFO")
    for raw in (
        "bb2d000d20f453346b030000000000000200",
        "bb2d00828002000071742e6ba74b376b0200",
    ):
        await reader._on_record(parse_log_event_packet(bytes.fromhex(raw)), False)
    (line,) = [r.getMessage() for r in caplog.records]
    assert line.startswith("Lock activity: DoorStateChanged OPENED 2026-12-")


@pytest.mark.asyncio
@pytest.mark.parametrize("setting, used", [("false", False), ("true", True)])
async def test_bridge_reads_the_log_only_when_enabled(
    bridge, mock_push_lock, mock_scanner, monkeypatch, setting, used
):
    monkeypatch.setenv("READ_ACTIVITY_LOG", setting)
    mock_push_lock.start.side_effect = DisconnectedError("stop here")
    with patch("sys.exit"), patch("yalexs2mqtt.run_http_server"):
        await bridge.run()
    register = mock_push_lock.register_log_record_callback
    assert register.call_count == used
    if used:
        register.return_value.assert_called_once_with()


def test_the_read_is_requested_before_the_library_sees_the_flag(bridge, clock):
    order = MagicMock()
    bridge.push_lock = order.push_lock
    bridge.log_reader = order.log_reader
    for address in (LOCK_ADDRESS, "FF:FF:FF:FF:FF:FF"):
        bridge._on_advertisement(MagicMock(address=address), MagicMock())
    assert [c[0] for c in order.method_calls] == [
        "log_reader.on_broadcast",
        "push_lock.update_advertisement",
        "push_lock.update_advertisement",
    ]

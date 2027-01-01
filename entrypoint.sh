#!/bin/sh
set -e

# Start dbus
# Start dbus
sudo mkdir -p /var/run/dbus
sudo dbus-daemon --system --fork
echo "Started dbus"

# Passive scanning needs bluetoothd's experimental interfaces.
BLUETOOTHD_ARGS=""
if [ "${SCAN_MODE:-passive}" = "passive" ]; then
    BLUETOOTHD_ARGS="--experimental --configfile=/app/bluetoothd-passive.conf"
fi

# Start bluetoothd
# Try to find bluetoothd path
if [ -x /usr/libexec/bluetooth/bluetoothd ]; then
    sudo /usr/libexec/bluetooth/bluetoothd $BLUETOOTHD_ARGS &
elif [ -x /usr/lib/bluetooth/bluetoothd ]; then
    sudo /usr/lib/bluetooth/bluetoothd $BLUETOOTHD_ARGS &
else
    echo "Could not find bluetoothd executable"
    exit 1
fi
echo "Started bluetoothd"

# Wait for services to settle
sleep 2

# Reset bluetooth adapter if hciconfig is available
if command -v hciconfig >/dev/null; then
    echo "Resetting hci0..."
    sudo hciconfig hci0 down
    sudo hciconfig hci0 up
    sudo hciconfig
else
    echo "hciconfig not found, skipping adapter reset"
fi

# Start application
echo "Starting yalexs2mqtt..."
exec /venv/bin/python3 /app/yalexs2mqtt.py

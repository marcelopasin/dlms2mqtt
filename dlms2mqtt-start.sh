#!/bin/bash
# Start the dlms2mqtt service on a Synology NAS.
# Run as root from Task Scheduler as a Scheduled Task repeating every 5 minutes:
#   bash /yourpath/dlms2mqtt-start.sh
# The lock makes extra runs exit immediately while an instance is alive.

exec 9>/tmp/dlms2mqtt.lock
flock -n 9 || exit 0

DIR=/yourpath
PY="$DIR/venv/bin/python3"
DEV=/dev/ttyUSB0          # or a stable name from /dev/serial/by-id/, if it exists
LOG="$DIR/dlms2mqtt.log"

# simple log rotation: keep one old file when the log exceeds 4 MB
if [ -f "$LOG" ]; then
    SIZE=$(wc -c < "$LOG")
    FOURMB=$((4 * 1024 * 1024))
    if && [ "$SIZE" -gt "$FOURMB" ]; then
        mv "$LOG" "$LOG.old"
    fi
fi
exec >>"$LOG" 2>&1
echo "$(date '+%F %T') dlms2mqtt-start.sh starting"

# USB serial drivers (order matters: usbserial first)
lsmod | grep -q '^usbserial' || insmod /lib/modules/usbserial.ko
lsmod | grep -q '^ftdi_sio'  || insmod /lib/modules/ftdi_sio.ko

# wait for the device to appear (up to 60 s)
for i in $(seq 1 60); do
    [ -e "$DEV" ] && break
    sleep 1
done
if [ ! -e "$DEV" ]; then
    echo "$(date '+%F %T') $DEV did not appear, giving up"
    exit 1
fi

# run the reader, restart it if it ever exits
while true; do
    "$PY" "$DIR/dlms2mqtt.py" -c "$DIR/dlms2mqtt-config.yaml"
    echo "$(date '+%F %T') dlms2mqtt.py exited with code $?, restarting in 10 s"
    sleep 10
done

#!/bin/bash
# Start dlms2mqtt on a Synology NAS (or any Linux box with USB serial drivers to load).
#
# Run as root from Task Scheduler, as a Scheduled Task repeating every 5 minutes:
#   bash /path/to/dlms2mqtt/dlms2mqtt-start.sh
# The lock makes extra runs exit immediately while an instance is alive.
#
# The serial port is defined once, as serial.url in dlms2mqtt-config.yaml.

exec 9>/tmp/dlms2mqtt.lock
flock -n 9 || exit 0

DIR="$(dirname "$(readlink -f "$0")")"
CONFIG="$DIR/dlms2mqtt-config.yaml"
PY="$DIR/venv/bin/python3"
[ -x "$PY" ] || PY=python3
LOG="$DIR/dlms2mqtt.log"

# simple log rotation: keep one old file when the log exceeds 5 MB
if [ -f "$LOG" ]; then
    SIZE=$(wc -c < "$LOG")
    if [ "$SIZE" -gt 5242880 ]; then
        mv "$LOG" "$LOG.old"
    fi
fi
exec >>"$LOG" 2>&1
echo "$(date '+%F %T') dlms2mqtt-start.sh starting"

# the serial port comes from the config
PORT=$("$PY" -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["serial"]["url"])' "$CONFIG")
if [ -z "$PORT" ]; then
    echo "$(date '+%F %T') cannot read serial.url from $CONFIG, giving up"
    exit 1
fi

case "$PORT" in
/dev/*)
    # USB serial drivers (order matters: usbserial first). Adapt to your adapter and NAS model.
    lsmod | grep -q '^usbserial' || insmod /lib/modules/usbserial.ko
    lsmod | grep -q '^ftdi_sio'  || insmod /lib/modules/ftdi_sio.ko

    # wait for the device to appear (up to 60 s)
    for i in $(seq 1 60); do
        [ -e "$PORT" ] && break
        sleep 1
    done
    if [ ! -e "$PORT" ]; then
        echo "$(date '+%F %T') $PORT did not appear, giving up"
        exit 1
    fi

    # only needed if the reader runs as a non-root user
    if grep -qE '^serial:' /etc/group 2>/dev/null; then
        chgrp serial "$PORT"
    fi
    chmod 660 "$PORT"
    ;;
*)
    echo "$(date '+%F %T') $PORT is not a local device, skipping the driver setup"
    ;;
esac

# run the reader, restart it if it ever exits (max 10 times)
SHORTLIFE=300 # >300 seconds is a long life, reset counter
fail_count=0
while true; do
    start=$(date +%s)
    "$PY" "$DIR/dlms2mqtt.py" -c "$CONFIG"
    rc=$?
    runtime=$(( $(date +%s) - start ))
    if (( runtime > "$SHORTLIFE" )); then
        fail_count=0
    fi
    ((fail_count++))
    if (( fail_count >= 10 )); then
        echo "$(date '+%F %T') ERROR: 10 consecutive short-lived crashes, stopping."
        exit 1
    fi
    echo "$(date '+%F %T') dlms2mqtt.py exited with code $rc, restarting in 10 s"
    sleep 10
done

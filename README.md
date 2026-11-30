# dlms2mqtt

Read DLMS/COSEM push data from a smart electricity meter (HDLC over a serial port) and publish it to MQTT, with automatic Home Assistant discovery.

```
meter ──(optical reader, USB)──> serial ──> HDLC framing ──> DLMS decoding ──> MQTT ──> Home Assistant
```

Tested with a **Landis+Gyr E360** that pushes unencrypted frames about every 5 seconds. Other meters that push unencrypted DLMS/COSEM over HDLC may work with only a config change (see [Adapting to another meter](#adapting-to-another-meter) and [Limitations](#limitations)).

## Features

- Reads from a local serial port or from a serial-over-network URL (`socket://host:port`, for example from ser2net).
- Cuts the byte stream into HDLC frames and validates both the header and frame checksums, so corrupted frames are dropped.
- Decodes the push notification generically. The meter's own object list maps each OBIS code to its value, so the script does not depend on fixed byte positions.
- Scalers and field names are defined in a YAML file, not in the code.
- Publishes one JSON message per reading, and registers the sensors in Home Assistant through MQTT discovery (power, voltage, current, energy per tariff and totals).
- Recovers by itself: reconnects to MQTT, reopens the serial port after errors, and has a watchdog that reopens it if no valid frame arrives for a configurable time.
- Runs on a Raspberry Pi, a Linux box or a Synology NAS (see [Synology](#running-it-permanently-on-a-synology-nas)).

## Requirements

- Python 3.9 or newer.
- A serial connection to the meter's push port, for example an optical reader with a USB serial adapter.
- An MQTT broker such as Mosquitto. For Home Assistant, the MQTT integration must be set up.
- Python packages: `pyserial`, `paho-mqtt` (2.x) and `pyyaml`.

```bash
pip install pyserial paho-mqtt pyyaml
```

## Quick start

1. **Copy the config** and edit it:

   ```bash
   cp dlms2mqtt-config.example.yaml dlms2mqtt-config.yaml
   ```

   At least set `serial.url`, the serial parameters (`baudrate`, `bytesize`, `parity`, `stopbits`), `mqtt.broker` and `device.serial`.

2. **Create the credentials file** in the same directory as the config (replace `username` and `password`):

   ```bash
   umask 077
   printf '%s\n%s' 'username' 'password' | base64 > .dlms2mqtt-mqtt.cred
   ```

   The file holds the base64 of the user name, a newline and the password. Base64 is only obfuscation, not encryption. The protection is the file permission (`chmod 600`), which the script warns about if it is too open. If your broker allows anonymous access, you still need the file in the current version.

3. **Run it** with debug output to see the raw frames and the decoded readings:

   ```bash
   python3 dlms2mqtt-mqtt.py -c dlms2mqtt-config.yaml -v
   ```

   Without `-v` the script logs only start-up messages, the first valid reading and warnings.

4. **Check MQTT** from any machine (`e360` is the device used in the configuration):

   ```bash
   mosquitto_sub -h BROKER -u USER -P PASSWORD -t 'e360/#' -t 'homeassistant/sensor/e360/#' -v
   ```

   You should see the discovery configs once, then a JSON message every few seconds.

5. **Check Home Assistant.** A device with 12 sensors appears under Settings → Devices & Services → MQTT.

## Home Assistant

Each reading is published as one JSON document on the state topic (default `e360/state`):

```json
{
  "serial": "00000000",
  "power_import_w": 1882,
  "power_export_w": 0,
  "voltage_l1_v": 231.3,
  "current_l1_a": 3.24,
  "energy_import_t1_kwh": 123.147,
  "energy_import_t2_kwh": 524.026,
  "energy_import_total_kwh": 647.173,
  "meter_time": "2026-11-29T15:39:00+01:00",
  "timestamp": 1795963139
}
```

Every sensor reads one field of this JSON through a `value_template`. The `expire_after` setting makes sensors show "unavailable" if no data arrives, so a stuck reader is visible in Home Assistant.

For the **Energy dashboard**, use **Energy import total** as grid consumption. If you have solar, **Energy export total** is the return-to-grid source. Both are `total_increasing` sensors in kWh. The script calculates the totals as T1 + T2.

## Configuration

All settings live in the YAML file.

| Section | Purpose |
|---|---|
| `serial` | Port or `socket://` URL, serial parameters, read timeout, `idle_timeout` (drop a half-received frame), `no_data_timeout` (reopen the port if no valid frame arrives, 0 turns it off), `reconnect_delay`. |
| `mqtt` | Broker, port, `credentials_file` (a relative path is resolved against the config's directory), keepalive and reconnect delays. |
| `topics` | State topic, Home Assistant discovery prefix and node id. |
| `device` | Serial number, name, manufacturer and model shown in Home Assistant. |
| `publishing` | `expire_after`, `publish_every_n_frames` (the meter sends a frame every ~5 s), `retain_discovery`. |
| `registers` | Which OBIS code becomes which JSON field, and its scaler. |
| `sensors` | The Home Assistant sensors: key, name, field, unit, device class, state class, display precision. |

## Adapting to another meter

Everything meter-specific is in the `registers` section:

```yaml
registers:
  - {obis: "1.0.1.7.0.255",  field: power_import_w,  scale: 1}
  - {obis: "1.0.31.7.0.255", field: current_l1_a,    scale: 0.01}
```

1. Run with `-v` and look at the raw frame. The first part of the notification is the meter's own list of the objects it sends, so you can see which OBIS codes are present.
2. Add or remove entries in `registers`, then add matching entries in `sensors`.
3. **Check the scalers.** A push frame carries raw integers only. The scaler and unit are attributes of the register object, and the meter does not send them in a push. Wrong scalers produce plausible but wrong numbers. Compare power, current and energy with a second meter or a clamp meter, and sanity-check that apparent power (V × A) is not below the real power.
4. Octet-string values, such as the meter serial number, are stored as text and are not scaled.

For the E360 the verified scalers are 0.1 for voltages, 0.01 for currents and Wh for energy (hence 0.001 to get kWh). Do not assume the same for another model or utility configuration.

## Serial over the network

If the meter is far from the machine that runs the script, expose the serial port with ser2net or socat on the machine next to it, and use a URL in the config:

```yaml
serial:
  url: socket://192.168.1.20:2001
```

Only one client can use the port at a time. The connection is unauthenticated, so keep it on your LAN.

## Running it permanently on a Synology NAS

The repository includes `dlms2mqtt-start.sh`, which loads the USB serial kernel modules (`usbserial` and `ftdi_sio`, assuming an FTDI adapter), waits for the device, and runs the reader in a restart loop. Edit `DIR` at the top of the script to point to where you put the files.

1. Copy the files to a folder on a volume, for example your home directory.
2. Install Python 3 from Package Center and create a virtual environment:

   ```bash
   sudo -i
   python3 -m venv /path/to/dlms2mqtt/venv
   /path/to/dlms2mqtt/venv/bin/pip install pyserial paho-mqtt pyyaml
   ```

3. Test by hand as root: `bash /path/to/dlms2mqtt/dlms2mqtt-start.sh`, then look at `dlms2mqtt.log`.
4. In Control Panel → Task Scheduler, create a **Scheduled Task** (user-defined script, user `root`) that repeats every 5 minutes and runs `bash /path/to/dlms2mqtt/dlms2mqtt-start.sh`. The script takes a lock, so extra runs exit immediately while an instance is running, and the task restarts everything after a reboot or if the wrapper ever dies.

Notes:

- Kernel modules are specific to the NAS model and DSM version. A DSM update can change them, so check the log if the device disappears after an update.
- Running as root avoids permission problems on `/dev/ttyUSB0`. If you use another user, put it in a group that owns the device.
- If `/dev/serial/by-id/` exists, a path from there is more stable than `/dev/ttyUSB0`.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `FCS mismatch` or `HCS mismatch` for every frame | Wrong baud rate, parity or stop bits. |
| No frames at all, and the log shows `no valid frame` | Wrong port, the adapter is not seen, or the meter does not push on this port. |
| `not a data-notification` | The meter sends something else, possibly encrypted frames. |
| `unsupported DLMS data type` | The meter uses a data type the decoder does not handle yet. Open an issue with a (sanitized) frame. |
| `field ... missing in the frame` | A sensor refers to a field that your `registers` do not produce. |
| Sensors show "unavailable" in Home Assistant | The reader is not publishing. Check the log and `mosquitto_sub`. |
| Home Assistant shows wrong numbers | Check the scalers and the units of the sensors. |

## Limitations

- **Unencrypted frames only.** Meters that use ciphering (for example glo-ciphering with a key from the utility) are not supported.
- **HDLC framing only.** Meters that send DLMS over a TCP/IP wrapper are not supported.
- **Push only.** The script does not open an association or poll registers with requests.
- Tested with one meter model. Reports and sanitized sample frames from other meters are welcome.

## Disclaimer

This project is unofficial and not affiliated with Landis+Gyr or any meter manufacturer. It only reads the data that the meter pushes, but you use it at your own risk. Check with your utility if you are unsure whether you may connect to the meter's port.

## License

MIT. See `LICENSE`.

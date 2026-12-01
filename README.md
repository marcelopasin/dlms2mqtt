# dlms2mqtt

Read DLMS/COSEM push data from a smart electricity meter (HDLC over a serial port) and publish it to MQTT, with automatic Home Assistant discovery.

```
meter ──(optical reader, USB)──> serial ──> HDLC framing ──> DLMS decoding ──> MQTT ──> Home Assistant
```

Tested with a **Landis+Gyr E360** that pushes unencrypted frames about every 5 seconds. Other meters that push unencrypted DLMS/COSEM over HDLC may work with only a config change (see [Adapting to another meter](#adapting-to-another-meter) and [Limitations](#limitations)).

## Features

- Reads from a local serial port or from a serial-over-network URL (`socket://host:port`, for example from ser2net). The default speed is 115200 baud.
- Cuts the byte stream into HDLC frames and validates both the header and frame checksums, so corrupted frames are dropped.
- Decodes the push notification generically. The meter's own object list maps each OBIS code to its value, so the script does not depend on fixed byte positions.
- One list in the config (`measurements`) defines what is read, how it is scaled and which Home Assistant sensor it becomes.
- Takes the meter serial number from the data stream and uses it for the Home Assistant device, the entity ids and the MQTT topics.
- Registers the sensors through MQTT discovery and publishes every reading as one JSON message. Filter what you don't need in Home Assistant.
- Recovers by itself: reconnects to MQTT, reopens the serial port after errors, and has a watchdog that reopens it if no valid frame arrives for a configurable time.
- Runs on a Raspberry Pi, a Linux box or a Synology NAS (see [Synology](#running-it-permanently-on-a-synology-nas)).

## Requirements

- Python 3.9 or newer.
- A serial connection to the meter's push port, for example an optical reader with a USB serial adapter.
- An MQTT broker such as Mosquitto. For Home Assistant, the MQTT integration must be set up.
- Python packages from `requirements.txt`: `pyserial`, `paho-mqtt` (2.x) and `pyyaml`.

```bash
pip install -r requirements.txt
```

## Quick start

1. **Copy the config** and edit it:

   ```bash
   cp dlms2mqtt-config-example.yaml dlms2mqtt-config.yaml
   ```

   Only `serial.url` and `mqtt.broker` are required. Set `homeassistant.device` to the name, manufacturer and model you want to see in Home Assistant. If your meter does not run at 115200 baud, set `serial.baudrate` (and `parity`, `bytesize` and `stopbits` if they differ from 8N1).

2. **Optional: create the credentials file**, if your broker needs a login. Put it in the same directory as the config (replace `username` and `password`):

   ```bash
   umask 077
   printf '%s\n%s' 'username' 'password' | base64 > .dlms2mqtt.cred
   ```

   The file holds the base64 of the user name, a newline and the password. Base64 is only obfuscation, not encryption. The protection is the file permission (`chmod 600`), and the script warns if it is too open. Remove the `credentials_file` line from the config to connect without a login.

3. **Run it** with debug output to see the raw frames and the decoded readings:

   ```bash
   python3 dlms2mqtt.py -c dlms2mqtt-config.yaml -v
   ```

   Without `-v` the script logs only start-up messages, the first valid reading and warnings.

4. **Check MQTT** from any machine:

   ```bash
   mosquitto_sub -h BROKER -u USER -P PASSWORD -t 'dlms2mqtt/#' -v
   ```

   You should see a JSON message every few seconds.

5. **Check Home Assistant.** A device with the sensors appears under Settings → Devices & Services → MQTT. It is created when the first valid frame arrives, because the serial number comes from the meter.

## MQTT and Home Assistant

Each reading is published as one JSON document on `<topic_prefix>/<meter serial>/state`, for example `dlms2mqtt/12345678/state`:

```json
{
  "serial": "12345678",
  "power_import": 1882,
  "power_export": 0,
  "voltage_l1": 231.3,
  "current_l1": 3.24,
  "energy_import_t1": 123.147,
  "energy_import_t2": 524.026,
  "energy_import_total": 647.173,
  "meter_time": "2026-11-29T15:39:00+01:00",
  "timestamp": 1795963139
}
```

The JSON contains every entry of `measurements`, including those without a sensor, plus `serial`, `meter_time` (the meter's own clock) and `timestamp` (when the script read the frame).

The discovery messages go to `homeassistant/sensor/<meter serial>/<key>/config` as retained messages and are sent again after every MQTT reconnect. Each sensor reads one field of the JSON through a `value_template`. The `expire_after` setting makes sensors show "unavailable" if no data arrives, so a stuck reader is visible in Home Assistant.

For the **Energy dashboard**, use **Energy import total** as grid consumption. If you have solar, **Energy export total** is the return-to-grid source. Both are `total_increasing` sensors in kWh and are calculated as T1 + T2.

## Configuration

See `dlms2mqtt-config-example.yaml`, which documents every option and its default.

| Section | Purpose |
|---|---|
| `serial` | Port or `socket://` URL, speed and framing, read timeout, `idle_timeout` (drop a half-received frame), `no_data_timeout` (reopen the port if no valid frame arrives, 0 turns it off), `reconnect_delay`. |
| `mqtt` | Broker, port, optional `credentials_file` (a relative path is resolved against the config's directory), `topic_prefix`, `publish_every_n_frames` (the meter sends a frame every ~5 s), keepalive and reconnect delays. |
| `homeassistant` | `discovery_prefix`, `expire_after`, and the `device` block with the name, manufacturer and model shown in Home Assistant. |
| `measurements` | What is read from the meter and how it becomes a value and a sensor. |

### Device name, manufacturer and model

DLMS/COSEM has no standard object for the model of a meter. The first three characters of the optional logical device name (`0.0.42.0.0.255`) identify the manufacturer, but the rest is manufacturer-specific, and a push frame only contains the objects the utility configured. The device description is therefore taken from the `homeassistant.device` block of the config, not from the data. Only the serial number is read from the stream (OBIS `0.0.96.1.0.255` by default, see `device.serial_obis`). If your meter pushes no serial number, set a fixed `device.id`.

## Adapting to another meter

Everything meter-specific is in the `measurements` list:

```yaml
measurements:
  - {obis: "1.0.31.7.0.255", key: current_l1, name: Current L1, unit: A, scale: 0.01}
  - {obis: "1.1.1.8.1.255",  key: energy_import_t1, name: Energy import T1, unit: kWh, scale: 0.001}
  - {key: energy_import_total, name: Energy import total, unit: kWh, sum: [energy_import_t1, energy_import_t2]}
```

- `obis` and `scale` say what to read and how to convert the raw integer. `sum` adds earlier entries, for example two tariffs.
- `key` is the name in the JSON and in the Home Assistant ids.
- An entry with `name` and `unit` becomes a sensor. Without `name` it only appears in the JSON.
- The device class is guessed from the unit, the state class is `total_increasing` for energy and `measurement` otherwise, and the display precision is the number of decimals of `scale`. Override with `device_class`, `state_class` and `precision`.

To find out what your meter sends, run with `-v` and look at the raw frame. The first part of each notification is the meter's own list of the objects it pushes.

**Check the scalers.** A push frame carries raw integers only. The scaler and unit are attributes of the register object, and the meter does not send them in a push. Wrong scalers produce plausible but wrong numbers. Compare power, current and energy with a second meter or a clamp meter, and check that the apparent power (V × A) is not below the real power. For the E360 the verified scalers are 0.1 for voltages, 0.01 for currents and Wh for energy (hence 0.001 to get kWh). Do not assume the same for another model or utility configuration.

The config is validated at start-up, so typos in keys, OBIS codes or `sum` references are reported before anything runs.

## Serial over the network

If the meter is far from the machine that runs the script, expose the serial port with ser2net or socat on the machine next to it, and use a URL in the config:

```yaml
serial:
  url: socket://192.168.1.20:2001
```

Only one client can use the port at a time. The connection is unauthenticated, so keep it on your LAN.

## Running it permanently on a Synology NAS

The repository includes `dlms2mqtt-start.sh`, which loads the USB serial kernel modules (`usbserial` and `ftdi_sio`, assuming an FTDI adapter), waits for the device, and runs the reader in a restart loop. It finds its own directory, so it works wherever you put the files, and it reads the serial port from `serial.url` in the config, so the port is defined in one place only. For a `socket://` URL it skips the driver setup. Adapt the `insmod` lines to your adapter.

1. Copy the files to a folder on a volume, for example in your home directory.

2. Install Python 3 from Package Center and create a virtual environment in that folder:

   ```bash
   sudo -i
   cd /path/to/dlms2mqtt
   python3 -m venv venv
   venv/bin/pip install -r requirements.txt
   ```

3. Create `dlms2mqtt-config.yaml` (and the credentials file if needed) in the same folder.

4. Test by hand as root: `bash /path/to/dlms2mqtt/dlms2mqtt-start.sh`, then look at `dlms2mqtt.log`.

5. In Control Panel → Task Scheduler, create a **Scheduled Task** (user-defined script, user `root`) that repeats every 5 minutes and runs `bash /path/to/dlms2mqtt/dlms2mqtt-start.sh`. The script takes a lock, so extra runs exit immediately while an instance is running, and the task restarts everything after a reboot or if the wrapper ever dies.

Notes:

- Kernel modules are specific to the NAS model and DSM version. A DSM update can change them, so check the log if the device disappears after an update.
- Running as root avoids permission problems on `/dev/ttyUSB0`. If you use another user, put it in a group that owns the device.
- If `/dev/serial/by-id/` exists on your system, a path from there is more stable than `/dev/ttyUSB0`. Put it in `serial.url`. DSM usually does not create it.

## Tests

The tests use a synthetic frame with a fake serial number and valid checksums, so they need no meter:

```bash
python3 -m unittest discover -s tests -v
```

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `FCS mismatch` or `HCS mismatch` for every frame | Wrong baud rate, parity or stop bits. |
| No frames at all, and the log shows `no valid frame` | Wrong port, the adapter is not seen, or the meter does not push on this port. |
| `not a data-notification` | The meter sends something else, possibly encrypted frames. |
| `segmented HDLC frames are not supported` | The meter splits its push over several HDLC frames. |
| `unsupported DLMS data type` | The meter uses a data type the decoder does not handle yet. Open an issue with a (sanitized) frame. |
| `meter serial number not found` | The meter does not push OBIS `0.0.96.1.0.255`. Set `device.serial_obis` or a fixed `device.id`. |
| `measurement ... is missing in the frame` | An entry of `measurements` has an OBIS code that the meter does not push. |
| No device in Home Assistant | The sensors are announced after the first valid frame. Check the log and `mosquitto_sub`. |
| Sensors show "unavailable" | The reader is not publishing, or `expire_after` is shorter than the publishing interval. |
| Home Assistant shows wrong numbers | Check the scalers and the units. |

## Limitations

- **Unencrypted frames only.** Meters that use ciphering (for example glo-ciphering with a key from the utility) are not supported.
- **HDLC framing only**, without segmentation. Meters that send DLMS over a TCP/IP wrapper are not supported.
- **Push only.** The script does not open an association or poll registers with requests.
- **One meter per instance.**
- Tested with one meter model. Reports and sanitized sample frames from other meters are welcome.

## Disclaimer

This project is unofficial and not affiliated with Landis+Gyr or any meter manufacturer. It only reads the data that the meter pushes, but you use it at your own risk. Check with your utility if you are unsure whether you may connect to the meter's port.

## License

MIT. See `LICENSE`.

#!/usr/bin/env python3
"""dlms2mqtt: DLMS/COSEM push frames (HDLC) -> MQTT -> Home Assistant.

Reads the push frames of a smart meter from a serial port or a serial-over-network
URL, decodes them, and publishes the values to MQTT with Home Assistant discovery.
The meter serial number is taken from the data stream.

Tested with a Landis+Gyr E360.

Requires: pip install pyserial paho-mqtt pyyaml   (paho-mqtt 2.x)
Usage:    python3 dlms2mqtt.py [-c dlms2mqtt-config.yaml] [-v]
"""
import argparse
import base64
import json
import logging
import re
import struct
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import paho.mqtt.client as mqtt
import serial
import yaml

log = logging.getLogger("dlms2mqtt")

SERIAL_DEFAULTS = {
    "baudrate": 115200, "bytesize": 8, "parity": "N", "stopbits": 1,
    "timeout": 1, "idle_timeout": 2, "no_data_timeout": 120, "reconnect_delay": 5,
}
MQTT_DEFAULTS = {
    "port": 1883, "keepalive": 30, "reconnect_min_delay": 1, "reconnect_max_delay": 30,
    "topic_prefix": "dlms2mqtt", "publish_every_n_frames": 1,
}
HA_DEFAULTS = {"discovery_prefix": "homeassistant", "expire_after": 60}
DEFAULT_SERIAL_OBIS = "0.0.96.1.0.255"       # device ID 1 (manufacturing number)

# Home Assistant device class guessed from the unit (override with device_class)
DEVICE_CLASSES = {
    "W": "power", "kW": "power", "V": "voltage", "A": "current",
    "Wh": "energy", "kWh": "energy", "Hz": "frequency",
    "VA": "apparent_power", "var": "reactive_power",
}


# --------------------------------------------------------------------------- config

def decimals(scale):
    """Number of decimals of a scaler: 0.01 -> 2, 1 -> 0."""
    exp = Decimal(str(scale)).as_tuple().exponent
    return max(0, -exp) if isinstance(exp, int) else 0


def prepare_measurements(measurements):
    """Validate the measurement list and fill in defaults. Returns a new list."""
    out, seen = [], {}
    for i, m in enumerate(measurements, 1):
        where = f"measurements[{i}]"
        key = m.get("key")
        if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(key)):
            raise ValueError(f"{where}: 'key' is missing or not a valid identifier")
        if key in seen:
            raise ValueError(f"{where}: duplicate key '{key}'")
        if ("obis" in m) == ("sum" in m):
            raise ValueError(f"{where} ({key}): exactly one of 'obis' or 'sum' is required")
        m = dict(m)
        if "obis" in m:
            m["obis"] = str(m["obis"])
            if not re.fullmatch(r"\d+(\.\d+){5}", m["obis"]):
                raise ValueError(f"{where} ({key}): obis must look like 1.0.1.7.0.255")
            m.setdefault("scale", 1)
            m["_decimals"] = decimals(m["scale"])
        else:
            missing = [k for k in m["sum"] if k not in seen]
            if missing:
                raise ValueError(f"{where} ({key}): sum refers to unknown or later keys {missing}")
            m["_decimals"] = max(seen[k]["_decimals"] for k in m["sum"])
        if m.get("name") and not m.get("unit"):
            raise ValueError(f"{where} ({key}): a sensor with a name needs a unit")
        seen[key] = m
        out.append(m)
    return out


def load_config(path):
    path = Path(path)
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    cfg = {
        "serial": {**SERIAL_DEFAULTS, **(raw.get("serial") or {})},
        "mqtt": {**MQTT_DEFAULTS, **(raw.get("mqtt") or {})},
        "homeassistant": {**HA_DEFAULTS, **(raw.get("homeassistant") or {})},
        "measurements": prepare_measurements(raw.get("measurements") or []),
        "base_dir": path.resolve().parent,
    }
    if not cfg["serial"].get("url"):
        raise ValueError("serial.url is required")
    if not cfg["mqtt"].get("broker"):
        raise ValueError("mqtt.broker is required")
    if not cfg["measurements"]:
        raise ValueError("measurements is empty")
    return cfg


def load_credentials(path, base_dir=Path(".")):
    """File content: base64 of "user\\npassword" (obfuscation only; protect with chmod 600).

    A relative path is resolved against base_dir (the directory of the config file)."""
    path = Path(path).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    try:
        if path.stat().st_mode & 0o077:
            log.warning("%s is readable by others, run: chmod 600 %s", path, path)
        text = base64.b64decode(path.read_bytes()).decode("utf-8")
        user, password = text.rstrip("\r\n").split("\n", 1)
        return user, password
    except FileNotFoundError:
        sys.exit(f"Credentials file {path} not found (see the comment in the config file)")
    except Exception as e:
        sys.exit(f"Cannot read credentials file {path}: {e}")


# ---------------------------------------------------------------------------- HDLC

def crc16_x25(data):
    """HDLC FCS-16 (CRC-16/X-25)."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc ^ 0xFFFF


class HdlcReader:
    """Cuts a byte stream into HDLC frames (without the 0x7E flags).

    frames() yields each frame, and None whenever a read times out without data."""

    def __init__(self, ser, idle_timeout=2.0):
        self.ser = ser
        self.idle_timeout = idle_timeout
        self.buf = bytearray()

    def frames(self):
        last_rx = time.monotonic()
        while True:
            chunk = self.ser.read(max(1, self.ser.in_waiting))
            now = time.monotonic()
            if chunk:
                self.buf += chunk
                last_rx = now
            else:
                if self.buf and now - last_rx > self.idle_timeout:
                    log.debug("discarding %d stale bytes", len(self.buf))
                    self.buf.clear()
                yield None          # idle tick: lets the caller run its watchdog
            while True:
                frame = self._extract()
                if frame is None:
                    break
                yield frame

    def _extract(self):
        buf = self.buf
        while True:
            i = buf.find(0x7E)
            if i < 0:
                buf.clear()
                return None
            del buf[:i]
            while len(buf) > 1 and buf[1] == 0x7E:   # repeated flags
                del buf[0]
            if len(buf) < 3:
                return None
            length = ((buf[1] & 0x07) << 8) | buf[2]  # format field to FCS, no flags
            end = 1 + length                          # index of the closing flag
            if len(buf) <= end:
                return None                           # wait for more data
            if buf[end] != 0x7E:
                log.debug("closing flag not at expected position, resyncing")
                del buf[0]
                continue
            frame = bytes(buf[1:end])
            del buf[:end]       # keep the closing flag, it may open the next frame
            return frame


def hdlc_information(frame):
    """Validate HCS and FCS, return the information field of a frame."""
    if len(frame) < 9:
        raise ValueError("frame too short")
    if crc16_x25(frame[:-2]) != int.from_bytes(frame[-2:], "little"):
        raise ValueError("FCS mismatch")
    if frame[0] & 0x08:
        raise ValueError("segmented HDLC frames are not supported")
    pos = 2
    for _ in range(2):                      # destination and source address
        while not frame[pos] & 1:           # LSB = 1 marks the last address byte
            pos += 1
        pos += 1
    pos += 1                                # control field
    if crc16_x25(frame[:pos]) != int.from_bytes(frame[pos:pos + 2], "little"):
        raise ValueError("HCS mismatch")
    return frame[pos + 2:-2]


# ---------------------------------------------------------------------------- DLMS

_FIXED = {  # tag: (size, signed)
    0x05: (4, True), 0x06: (4, False), 0x0F: (1, True), 0x10: (2, True),
    0x11: (1, False), 0x12: (2, False), 0x14: (8, True), 0x15: (8, False),
    0x16: (1, False),
}


def _length(data, pos):
    n = data[pos]
    pos += 1
    if n < 0x80:
        return n, pos
    k = n & 0x7F
    return int.from_bytes(data[pos:pos + k], "big"), pos + k


def axdr_decode(data, pos=0):
    """Decode one A-XDR data item, return (value, next_pos)."""
    tag = data[pos]
    pos += 1
    if tag == 0x00:
        return None, pos
    if tag in (0x01, 0x02):                 # array, structure
        n, pos = _length(data, pos)
        items = []
        for _ in range(n):
            v, pos = axdr_decode(data, pos)
            items.append(v)
        return items, pos
    if tag == 0x03:
        return bool(data[pos]), pos + 1
    if tag in _FIXED:
        size, signed = _FIXED[tag]
        return int.from_bytes(data[pos:pos + size], "big", signed=signed), pos + size
    if tag == 0x17:
        return struct.unpack(">f", data[pos:pos + 4])[0], pos + 4
    if tag == 0x18:
        return struct.unpack(">d", data[pos:pos + 8])[0], pos + 8
    if tag in (0x09, 0x0A):                 # octet string, visible string
        n, pos = _length(data, pos)
        return bytes(data[pos:pos + n]), pos + n
    if tag in (0x19, 0x1A, 0x1B):           # date-time, date, time (fixed size)
        size = {0x19: 12, 0x1A: 5, 0x1B: 4}[tag]
        return bytes(data[pos:pos + size]), pos + size
    raise ValueError(f"unsupported DLMS data type 0x{tag:02X}")


# COSEM date-time fields can hold special values (0xFF = unspecified month, day, ...).
# Python rejects such dates, so the function returns None and the timestamp is lost.
def parse_datetime(b):
    """COSEM date-time (12 bytes) -> ISO string, or None."""
    try:
        if len(b) != 12:
            return None
        year = int.from_bytes(b[0:2], "big")
        month, day, _dow, hh, mm, ss = b[2:8]
        deviation = int.from_bytes(b[9:11], "big", signed=True)   # UTC = local + deviation
        tz = timezone(timedelta(minutes=-deviation))
        return datetime(year, month, day, hh, mm, ss, tzinfo=tz).isoformat()
    except (ValueError, OverflowError):
        return None


def decode_push(info):
    """Decode a data-notification into ({obis: raw value}, meter_time)."""
    if info[:3] == b"\xe6\xe7\x00":         # LLC header
        info = info[3:]
    if not info or info[0] != 0x0F:
        raise ValueError("not a data-notification")
    pos = 5                                  # tag + long-invoke-id
    dt_len = info[pos]
    pos += 1
    meter_time = None
    if dt_len:
        meter_time = parse_datetime(info[pos:pos + dt_len])
        pos += dt_len
    body, _ = axdr_decode(info, pos)
    if not (isinstance(body, list) and body and isinstance(body[0], list)):
        raise ValueError("unexpected notification body")
    definitions, values = body[0], body      # first value = push object list itself
    if len(definitions) != len(values):
        raise ValueError("object list and values differ in length")

    by_obis = {}
    for d, v in zip(definitions, values):
        if not (isinstance(d, list) and len(d) >= 3 and isinstance(d[1], bytes)):
            continue
        class_id, obis, attr = d[0], d[1], d[2]
        if class_id == 40 or attr != 2:      # skip the push setup object
            continue
        by_obis[".".join(str(x) for x in obis)] = v
    return by_obis, meter_time


def _text(value):
    """Raw value -> stripped text, or None."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, bytes):
        return value.decode("ascii", "replace").strip() or None
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def build_reading(by_obis, measurements):
    """Apply the scalers and sums of the measurement list, return {key: value}."""
    reading = {}
    for m in measurements:                   # values read from the meter
        if "obis" not in m:
            continue
        raw = by_obis.get(m["obis"])
        if isinstance(raw, bytes):
            reading[m["key"]] = raw.decode("ascii", "replace").strip()
        elif isinstance(raw, (int, float)) and not isinstance(raw, bool):
            reading[m["key"]] = round(raw * m["scale"], 6)
    for m in measurements:                   # sums of other measurements
        if "sum" in m:
            parts = [reading.get(k) for k in m["sum"]]
            if all(isinstance(p, (int, float)) for p in parts):
                reading[m["key"]] = round(sum(parts), 6)
    return reading


def process_frame(frame, cfg):
    """Validate and decode one HDLC frame -> (meter_serial, reading, meter_time)."""
    info = hdlc_information(frame)
    by_obis, meter_time = decode_push(info)
    dev = cfg["homeassistant"].get("device") or {}
    serial_obis = dev.get("serial_obis", DEFAULT_SERIAL_OBIS)
    serial_no = _text(dev.get("id")) or _text(by_obis.get(serial_obis))
    if not serial_no:
        raise ValueError(f"meter serial number not found (OBIS {serial_obis}); "
                         "set homeassistant.device.serial_obis or .id")
    reading = {"serial": serial_no}
    reading.update(build_reading(by_obis, cfg["measurements"]))
    return serial_no, reading, meter_time


# ---------------------------------------------------------------------------- MQTT

def safe_id(text):
    """Make a serial number usable in MQTT topics and Home Assistant ids."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", text.strip())


def sensor_attrs(m):
    """(device_class or None, state_class, display precision) of a sensor entry."""
    dc = m.get("device_class", DEVICE_CLASSES.get(m["unit"]))
    sc = m.get("state_class", "total_increasing" if dc == "energy" else "measurement")
    return dc, sc, m.get("precision", m["_decimals"])


def discovery_messages(cfg, meter_id, state_topic):
    """Home Assistant discovery messages: list of (topic, payload dict)."""
    ha = cfg["homeassistant"]
    dev = ha.get("device") or {}
    device = {"identifiers": [meter_id], "name": dev.get("name", "Smart meter")}
    for k in ("manufacturer", "model"):
        if dev.get(k):
            device[k] = dev[k]
    messages = []
    for m in cfg["measurements"]:
        if not m.get("name"):
            continue                         # published in the JSON only
        dc, sc, prec = sensor_attrs(m)
        payload = {
            "name": m["name"],
            "unique_id": f"{meter_id}_{m['key']}",
            "state_topic": state_topic,
            "value_template": "{{ value_json." + m["key"] + " }}",
            "unit_of_measurement": m["unit"],
            "state_class": sc,
            "suggested_display_precision": prec,
            "expire_after": ha["expire_after"],
            "device": device,
        }
        if dc:
            payload["device_class"] = dc
        topic = f"{ha['discovery_prefix']}/sensor/{meter_id}/{m['key']}/config"
        messages.append((topic, payload))
    return messages


class Publisher:
    def __init__(self, cfg):
        self.cfg = cfg
        m = cfg["mqtt"]
        self.prefix = m["topic_prefix"].strip("/")
        self.meter_id = None
        self.state_topic = None
        self.connected = False
        self.announced = False
        self.lock = threading.Lock()
        self.warned = set()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        if m.get("credentials_file"):
            user, password = load_credentials(m["credentials_file"], cfg["base_dir"])
            self.client.username_pw_set(user, password)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.reconnect_delay_set(m["reconnect_min_delay"], m["reconnect_max_delay"])
        self.broker, self.port, self.keepalive = m["broker"], m["port"], m["keepalive"]

    def start(self):
        log.info("connecting MQTT to %s:%d", self.broker, self.port)
        self.client.enable_logger(log)   
        try:
            self.client.connect(self.broker, self.port, self.keepalive)
            log.info("connect() succeeded")
        except Exception:
            log.exception("connect() failed")
            raise
        self.client.loop_start()

    def stop(self):
        self.client.loop_stop()
        self.client.disconnect()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("MQTT connection refused: %s", reason_code)
            return
        log.info("MQTT connected to %s:%s", self.broker, self.port)
        with self.lock:
            self.connected = True
            self.announced = False
            self._announce()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        log.warning("MQTT disconnected: %s", reason_code)
        with self.lock:
            self.connected = False

    def _announce(self):
        """Publish the discovery messages (needs the meter serial and a connection)."""
        if not (self.meter_id and self.connected):
            return
        messages = discovery_messages(self.cfg, self.meter_id, self.state_topic)
        for topic, payload in messages:
            self.client.publish(topic, json.dumps(payload), retain=True)
        self.announced = True
        log.info("published discovery for %d sensors of meter %s", len(messages), self.meter_id)

    def publish(self, serial_no, reading):
        meter_id = safe_id(serial_no)
        with self.lock:
            if meter_id != self.meter_id:
                if self.meter_id:
                    log.warning("meter serial changed from %s to %s", self.meter_id, meter_id)
                self.meter_id = meter_id
                self.state_topic = f"{self.prefix}/{meter_id}/state"
                self.announced = False
            if not self.announced:
                self._announce()
            topic = self.state_topic
        for m in self.cfg["measurements"]:
            if m["key"] not in reading and m["key"] not in self.warned:
                self.warned.add(m["key"])
                log.warning("measurement %s is missing in the frame", m["key"])
        self.client.publish(topic, json.dumps(reading))


# ---------------------------------------------------------------------------- main

def open_serial(sc):
    return serial.serial_for_url(
        sc["url"], baudrate=sc["baudrate"], bytesize=sc["bytesize"],
        parity=sc["parity"], stopbits=sc["stopbits"], timeout=sc["timeout"],
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("-c", "--config", default=Path(__file__).with_name("dlms2mqtt-config.yaml"))
    ap.add_argument("-v", "--verbose", action="store_true", help="debug output incl. raw frames")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError, yaml.YAMLError) as e:
        sys.exit(f"Configuration error in {args.config}: {e}")

    sc = cfg["serial"]
    every = max(1, cfg["mqtt"]["publish_every_n_frames"])
    expire_after = cfg["homeassistant"]["expire_after"]
    no_data_timeout = sc["no_data_timeout"]
    pub = Publisher(cfg)
    pub.start()
    log.info("started")

    frames = 0
    first = True
    prev_frame_t = None
    interval_checked = False
    try:
        while True:
            try:
                with open_serial(sc) as ser:
                    log.info("reading from %s at %s baud", sc["url"], sc["baudrate"])
                    last_valid = time.monotonic()
                    for frame in HdlcReader(ser, sc["idle_timeout"]).frames():
                        if frame is None:   # idle tick: watchdog
                            if no_data_timeout and time.monotonic() - last_valid > no_data_timeout:
                                raise serial.SerialException(
                                    f"no valid frame for {no_data_timeout}s, reopening the port")
                            continue
                        log.debug("frame: %s", frame.hex(" ").upper())
                        try:
                            serial_no, reading, meter_time = process_frame(frame, cfg)
                        except (ValueError, IndexError, TypeError, struct.error) as e:
                            log.warning("dropping frame: %s", e)
                            continue
                        now = time.monotonic()
                        last_valid = now
                        if prev_frame_t is not None and not interval_checked:
                            interval_checked = True
                            if expire_after < (now - prev_frame_t) * every * 1.5:
                                log.warning("expire_after (%ss) is short for a frame every %.0fs "
                                            "published every %d frame(s): sensors will flap",
                                            expire_after, now - prev_frame_t, every)
                        prev_frame_t = now
                        if meter_time:
                            reading["meter_time"] = meter_time
                        reading["timestamp"] = int(time.time())
                        if first:
                            log.info("first valid frame from meter %s: %s",
                                     serial_no, json.dumps(reading))
                            first = False
                        else:
                            log.debug("reading: %s", json.dumps(reading))
                        frames += 1
                        if (frames - 1) % every == 0:
                            pub.publish(serial_no, reading)
            except serial.SerialException as e:
                log.error("serial error: %s; retrying in %ss", e, sc["reconnect_delay"])
                time.sleep(sc["reconnect_delay"])
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        pub.stop()


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
#
"""DLMS/COSEM -> MQTT -> Home Assistant.

Tested with Landis+Gyr E360.

Reads the DLMS/COSEM push frames (HDLC) from a serial port or a serial-over-network
URL, decodes them, and publishes the values to MQTT with Home Assistant discovery.

Requires: pip install pyserial paho-mqtt pyyaml   (paho-mqtt 2.x)
Usage:    python3 dlms2mqtt.py [-c dlms2mqtt-config.yaml] [-v]
"""
import argparse
import base64
import json
import logging
import struct
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import paho.mqtt.client as mqtt
import serial
import yaml

log = logging.getLogger("dlms2mqtt")


# --------------------------------------------------------------------------- config

def load_config(path):
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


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


# COSEM date-time fields can contain special values like: 0xFF,
# unspecified month, unspecified day, depending on device and
# context. The code below returns None when Python rejects the
# date. Some meters may silently lose timestamps.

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


def decode_push(info, registers):
    """Decode a data-notification into ({field: value}, meter_time)."""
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
        class_id, obis, attr = d[0], d[1], d[2]
        if class_id == 40 or attr != 2:      # skip the push setup object
            continue
        by_obis[".".join(str(x) for x in obis)] = v

    reading = {}
    for reg in registers:
        raw = by_obis.get(reg["obis"])
        if raw is None:
            continue
        if isinstance(raw, bytes):
            reading[reg["field"]] = raw.decode("ascii", "replace")
        else:
            reading[reg["field"]] = round(raw * reg.get("scale", 1), 6)

    for kind in ("import", "export"):        # totals over both tariffs
        t1 = reading.get(f"energy_{kind}_t1_kwh")
        t2 = reading.get(f"energy_{kind}_t2_kwh")
        if t1 is not None and t2 is not None:
            reading[f"energy_{kind}_total_kwh"] = round(t1 + t2, 6)
    return reading, meter_time


# ---------------------------------------------------------------------------- MQTT

class Publisher:
    def __init__(self, cfg):
        self.cfg = cfg
        self.topic = cfg["topics"]["state"]
        self.warned = set()
        m = cfg["mqtt"]
        user, password = load_credentials(m["credentials_file"], cfg["_dir"])
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.username_pw_set(user, password)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.reconnect_delay_set(m["reconnect_min_delay"], m["reconnect_max_delay"])
        self.broker, self.port, self.keepalive = m["broker"], m["port"], m["keepalive"]

    def start(self):
        self.client.connect_async(self.broker, self.port, self.keepalive)
        self.client.loop_start()

    def stop(self):
        self.client.loop_stop()
        self.client.disconnect()

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("MQTT connection refused: %s", reason_code)
            return
        log.info("MQTT connected to %s:%s", self.broker, self.port)
        self._announce()

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        log.warning("MQTT disconnected: %s", reason_code)

    def _announce(self):
        t, d, p = self.cfg["topics"], self.cfg["device"], self.cfg["publishing"]
        device = {
            "identifiers": [f"{d['serial']}"],
            "name": d["name"],
            "manufacturer": d["manufacturer"],
            "model": d["model"],
        }
        for s in self.cfg["sensors"]:
            payload = {
                "name": s["name"],
                "unique_id": f"{d['serial']}_{s['key']}",
                "state_topic": self.topic,
                "value_template": "{{ value_json." + s["field"] + " }}",
                "unit_of_measurement": s["unit"],
                "device_class": s["device_class"],
                "state_class": s["state_class"],
                "suggested_display_precision": s["precision"],
                "expire_after": p["expire_after"],
                "device": device,
            }
            topic = f"{t['discovery_prefix']}/sensor/{t['discovery_node_id']}/{s['key']}/config"
            self.client.publish(topic, json.dumps(payload), retain=p["retain_discovery"])
        log.info("published discovery for %d sensors", len(self.cfg["sensors"]))

    def publish(self, reading):
        for s in self.cfg["sensors"]:
            if s["field"] not in reading and s["field"] not in self.warned:
                self.warned.add(s["field"])
                log.warning("field %s (sensor %s) missing in the frame", s["field"], s["key"])
        self.client.publish(self.topic, json.dumps(reading))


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

    cfg = load_config(args.config)
    cfg["_dir"] = Path(args.config).resolve().parent
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    sc = cfg["serial"]
    every = max(1, cfg["publishing"]["publish_every_n_frames"])
    no_data_timeout = sc.get("no_data_timeout", 0)
    pub = Publisher(cfg)
    pub.start()
    log.info("started")

    frames = 0
    first = True
    try:
        while True:
            try:
                with open_serial(sc) as ser:
                    log.info("reading from %s", sc["url"])
                    last_valid = time.monotonic()
                    for frame in HdlcReader(ser, sc["idle_timeout"]).frames():
                        if frame is None:   # idle tick: watchdog
                            if no_data_timeout and time.monotonic() - last_valid > no_data_timeout:
                                raise serial.SerialException(
                                    f"no valid frame for {no_data_timeout}s, reopening the port")
                            continue
                        log.debug("frame: %s", frame.hex(" ").upper())
                        try:
                            info = hdlc_information(frame)
                            reading, meter_time = decode_push(info, cfg["registers"])
                        except (ValueError, IndexError) as e:
                            log.warning("dropping frame: %s", e)
                            continue
                        last_valid = time.monotonic()
                        if meter_time:
                            reading["meter_time"] = meter_time
                        reading["timestamp"] = int(time.time())
                        if first:
                            log.info("first valid frame: %s", json.dumps(reading))
                            first = False
                        else:
                            log.debug("reading: %s", json.dumps(reading))
                        frames += 1
                        if (frames - 1) % every == 0:
                            pub.publish(reading)
            except serial.SerialException as e:
                log.error("serial error: %s; retrying in %ss", e, sc["reconnect_delay"])
                time.sleep(sc["reconnect_delay"])
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        pub.stop()


if __name__ == "__main__":
    main()

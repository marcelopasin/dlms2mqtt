"""Tests for dlms2mqtt, using a synthetic push frame (fake serial number, valid checksums).

Run from the repository root:  python3 -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import dlms2mqtt as d  # noqa: E402

SERIAL = "TEST0001"

# (class id, OBIS, attribute, encoded value); the push setup entries come first,
# like in a real E360 push
def u16(v): return b"\x12" + v.to_bytes(2, "big")
def u32(v): return b"\x06" + v.to_bytes(4, "big")
def octets(b): return b"\x09" + bytes([len(b)]) + b
def obis(s): return bytes(int(x) for x in s.split("."))

OBJECTS = [
    (40, "0.6.25.9.0.255", 2, None),                       # value = the object list itself
    (40, "0.6.25.9.0.255", 1, octets(obis("0.6.25.9.0.255"))),
    (1, "0.0.96.1.0.255", 2, octets(SERIAL.encode())),
    (3, "1.0.1.7.0.255", 2, u32(1882)),
    (3, "1.0.2.7.0.255", 2, u32(0)),
    (3, "1.0.32.7.0.255", 2, u16(2313)),
    (3, "1.0.52.7.0.255", 2, u16(2310)),
    (3, "1.0.72.7.0.255", 2, u16(2334)),
    (3, "1.0.31.7.0.255", 2, u16(324)),
    (3, "1.0.51.7.0.255", 2, u16(223)),
    (3, "1.0.71.7.0.255", 2, u16(379)),
    (3, "1.1.1.8.1.255", 2, u32(123147)),
    (3, "1.1.1.8.2.255", 2, u32(524026)),
    (3, "1.1.2.8.1.255", 2, u32(0)),
    (3, "1.1.2.8.2.255", 2, u32(5)),
]


def make_info(objects=OBJECTS):
    defs = b"".join(
        b"\x02\x04" + u16(c) + octets(obis(o)) + b"\x0f" + bytes([a]) + u16(0)
        for c, o, a, _ in objects)
    array = b"\x01" + bytes([len(objects)]) + defs
    values = b"".join(v for _, _, _, v in objects[1:])
    body = b"\x02" + bytes([len(objects)]) + array + values
    when = bytes.fromhex("07EA0B1D070F270009FFC400")        # 2026-11-29 15:39:00 UTC+1
    return b"\xe6\xe7\x00" + b"\x0f\x00\x00\x00\x01" + b"\x0c" + when + body


def make_frame(info, segmented=False):
    length = 2 + 1 + 1 + 1 + 2 + len(info) + 2
    fmt = 0xA0 | (0x08 if segmented else 0) | (length >> 8)
    head = bytes([fmt, length & 0xFF, 0xCF, 0x03, 0x13])
    body = head + d.crc16_x25(head).to_bytes(2, "little") + info
    return body + d.crc16_x25(body).to_bytes(2, "little")


class FakeSerial:
    def __init__(self, data, step=7):
        self.data, self.step = bytearray(data), step

    @property
    def in_waiting(self):
        return min(self.step, len(self.data))

    def read(self, n):
        if not self.data:
            raise EOFError
        out = bytes(self.data[:n])
        del self.data[:n]
        return out


def read_frames(data, step=7):
    frames = []
    try:
        for f in d.HdlcReader(FakeSerial(data, step), 2).frames():
            if f is not None:
                frames.append(f)
    except EOFError:
        pass
    return frames


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = d.load_config(ROOT / "dlms2mqtt-config-example.yaml")
        cls.frame = make_frame(make_info())

    def test_crc_check_value(self):
        self.assertEqual(d.crc16_x25(b"123456789"), 0x906E)

    def test_framing_in_small_chunks_and_with_double_flag(self):
        wire = b"\x7e\x7e" + self.frame + b"\x7e" + b"\x7e" + self.frame + b"\x7e"
        for step in (1, 7, 100000):
            self.assertEqual(read_frames(wire, step), [self.frame, self.frame], step)

    def test_decode_values_and_scalers(self):
        serial_no, r, meter_time = d.process_frame(self.frame, self.cfg)
        self.assertEqual(serial_no, SERIAL)
        self.assertEqual(r["serial"], SERIAL)
        self.assertEqual(r["power_import"], 1882)
        self.assertEqual(r["voltage_l1"], 231.3)
        self.assertEqual(r["current_l1"], 3.24)
        self.assertEqual(r["energy_import_t1"], 123.147)
        self.assertEqual(r["energy_import_total"], 647.173)
        self.assertEqual(r["energy_export_t2"], 0.005)
        self.assertEqual(r["energy_export_total"], 0.005)
        self.assertEqual(meter_time, "2026-11-29T15:39:00+01:00")

    def test_corrupted_frame_is_rejected(self):
        bad = bytearray(self.frame)
        bad[60] ^= 1
        with self.assertRaisesRegex(ValueError, "FCS"):
            d.process_frame(bytes(bad), self.cfg)

    def test_segmented_frame_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "segmented"):
            d.process_frame(make_frame(make_info(), segmented=True), self.cfg)

    def test_not_a_notification(self):
        with self.assertRaisesRegex(ValueError, "not a data-notification"):
            d.process_frame(make_frame(b"\xe6\xe7\x00\xdb\x00"), self.cfg)

    def test_missing_serial_number(self):
        objects = [o for o in OBJECTS if o[1] != "0.0.96.1.0.255"]
        with self.assertRaisesRegex(ValueError, "serial number not found"):
            d.process_frame(make_frame(make_info(objects)), self.cfg)

    def test_fixed_id_overrides_the_stream(self):
        cfg = dict(self.cfg)
        cfg["homeassistant"] = {**cfg["homeassistant"],
                                "device": {"id": "my-meter"}}
        serial_no, _, _ = d.process_frame(self.frame, cfg)
        self.assertEqual(serial_no, "my-meter")

    def test_discovery_messages(self):
        msgs = d.discovery_messages(self.cfg, SERIAL, f"dlms2mqtt/{SERIAL}/state")
        by_key = {t.split("/")[-2]: p for t, p in msgs}
        self.assertEqual(len(msgs), 12)                      # the 12 sensors, no export T1/T2
        self.assertNotIn("energy_export_t1", by_key)
        p = by_key["energy_import_total"]
        self.assertEqual(p["unique_id"], f"{SERIAL}_energy_import_total")
        self.assertEqual(p["device_class"], "energy")
        self.assertEqual(p["state_class"], "total_increasing")
        self.assertEqual(p["suggested_display_precision"], 3)
        self.assertEqual(p["value_template"], "{{ value_json.energy_import_total }}")
        self.assertEqual(p["device"]["identifiers"], [SERIAL])
        self.assertEqual(p["device"]["model"], "E360")
        self.assertEqual(by_key["current_l2"]["suggested_display_precision"], 2)
        self.assertEqual(by_key["power_import"]["device_class"], "power")
        self.assertEqual(by_key["voltage_l1"]["state_class"], "measurement")
        topics = [t for t, _ in msgs]
        self.assertIn(f"homeassistant/sensor/{SERIAL}/power_import/config", topics)

    def test_config_validation(self):
        bad = [
            [{"key": "a"}],                                              # neither obis nor sum
            [{"key": "a", "obis": "1.0.1.7.0.255", "sum": ["b"]}],       # both
            [{"key": "a", "obis": "1.0.1.7"}],                           # bad obis
            [{"key": "a b", "obis": "1.0.1.7.0.255"}],                   # bad key
            [{"key": "a", "obis": "1.0.1.7.0.255", "name": "A"}],        # sensor without unit
            [{"key": "t", "sum": ["x"]}],                                # unknown reference
            [{"key": "a", "obis": "1.0.1.7.0.255"},
             {"key": "a", "obis": "1.0.2.7.0.255"}],                     # duplicate key
        ]
        for measurements in bad:
            with self.assertRaises(ValueError, msg=measurements):
                d.prepare_measurements(measurements)

    def test_decimals(self):
        self.assertEqual([d.decimals(s) for s in (1, 0.1, 0.01, 0.001)], [0, 1, 2, 3])

    def test_safe_id(self):
        self.assertEqual(d.safe_id(" AB/12#+ "), "AB_12__")


if __name__ == "__main__":
    unittest.main()

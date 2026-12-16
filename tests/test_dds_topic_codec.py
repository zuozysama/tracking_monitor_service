import struct
import unittest

from adapters.dds.topic_codec import TARGET_TRACK_ALL_FIELDS, decode_topic_payload, encode_topic_payload
from domain.dds_contract import (
    ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC,
    MANUAL_SELECTION_REQUEST_TOPIC,
    MANUAL_SWITCH_REQUEST_TOPIC,
    OWNSHIP_NAVIGATION_TOPIC,
    STREAM_MEDIA_PARAM_TOPIC,
    TARGET_PERCEPTION_TOPIC,
    TASK_UPDATE_TOPIC,
)

GEO_LSB_DEG = 180.0 / (2 ** 31)


def _common_header(ts_sec: int = 1700000000, ts_sub_ms_x1e6: int = 500000000) -> bytes:
    return struct.pack(
        ">IBHBIBII",
        0,  # protocol_type
        1,  # version
        0,  # length (0 means ignore strict check)
        1,  # msg_type
        1,  # seq
        0,  # reserve
        ts_sec,
        ts_sub_ms_x1e6,
    )


class TopicCodecDecodeTestCase(unittest.TestCase):
    def test_encode_ownship_doc35_layout(self):
        body = encode_topic_payload(
            OWNSHIP_NAVIGATION_TOPIC,
            {
                "platform_id": 2001,
                "speed_mps": 12.34,
                "heading_deg": 271.0,
                "longitude": 121.5123456,
                "latitude": 31.2234567,
                "protocol_type": 0,
                "protocol_version": 1,
                "msg_type": 1,
                "msg_seq": 9,
                "reserve": 0,
                "timestamp_0p1ms": 123456789,
            },
        )
        self.assertEqual(len(body), 35)
        protocol_type, version, packet_len, msg_type, seq, reserve, ts_0p1ms = struct.unpack(">IBHBIBQ", body[:21])
        self.assertEqual(protocol_type, 0)
        self.assertEqual(version, 1)
        self.assertEqual(packet_len, 35)
        self.assertEqual(msg_type, 1)
        self.assertEqual(seq, 9)
        self.assertEqual(reserve, 0)
        self.assertEqual(ts_0p1ms, 123456789)

        uid, speed_raw, heading_raw, lon_raw, lat_raw = struct.unpack(">HHHii", body[21:35])
        self.assertEqual(uid, 2001)
        self.assertEqual(speed_raw, 1234)
        self.assertEqual(heading_raw, 271)
        self.assertAlmostEqual(lon_raw * GEO_LSB_DEG, 121.5123456, places=5)
        self.assertAlmostEqual(lat_raw * GEO_LSB_DEG, 31.2234567, places=5)

    def test_decode_ownship_doc35_layout(self):
        lon_raw = int(round(121.5123456 * (2 ** 31) / 180.0))
        lat_raw = int(round(31.2234567 * (2 ** 31) / 180.0))

        doc35 = bytearray(35)
        doc35[0:21] = bytes(range(1, 22))          # inner 21-byte protocol head
        struct.pack_into(">H", doc35, 21, 2001)    # uid
        struct.pack_into(">H", doc35, 23, 1234)    # speed_raw -> 12.34 m/s
        struct.pack_into(">H", doc35, 25, 271)     # heading_raw -> 271 deg
        struct.pack_into(">i", doc35, 27, lon_raw)
        struct.pack_into(">i", doc35, 31, lat_raw)

        decoded = decode_topic_payload(OWNSHIP_NAVIGATION_TOPIC, bytes(doc35))
        self.assertEqual(decoded["platform_id"], 2001)
        self.assertAlmostEqual(decoded["speed_mps"], 12.34, places=2)
        self.assertAlmostEqual(decoded["heading_deg"], 271.0, places=2)
        self.assertAlmostEqual(decoded["longitude"], lon_raw * GEO_LSB_DEG, places=7)
        self.assertAlmostEqual(decoded["latitude"], lat_raw * GEO_LSB_DEG, places=7)
        self.assertEqual(decoded.get("decode_format"), "doc35_21_plus_14_fields")
        self.assertEqual(decoded["offsets"]["uid"], [21, 22])
        self.assertEqual(decoded.get("input_layout"), "doc35")
        self.assertEqual(decoded.get("raw_len"), 35)
        self.assertEqual(len(bytes.fromhex(decoded.get("raw_hex", ""))), 35)
        self.assertTrue(str(decoded["timestamp"]).endswith("Z"))

    def test_encode_ownship_timestamp_millisecond_accepts_ms_value(self):
        body = encode_topic_payload(
            OWNSHIP_NAVIGATION_TOPIC,
            {
                "timestamp_sec": 1700000000,
                "timestamp_millisecond": 123.456789,
            },
        )
        _pt, _ver, _len, _mt, _seq, _reserve, ts_sec, ts_sub = struct.unpack(">IBHBIBII", body[:21])
        self.assertEqual(ts_sec, 1700000000)
        self.assertEqual(ts_sub, 123456789)

    def test_encode_ownship_timestamp_millisecond_raw_clamped_to_spec(self):
        body = encode_topic_payload(
            OWNSHIP_NAVIGATION_TOPIC,
            {
                "timestamp_sec": 1700000000,
                "timestamp_millisecond_raw": 2_000_000_000,
            },
        )
        _pt, _ver, _len, _mt, _seq, _reserve, ts_sec, ts_sub = struct.unpack(">IBHBIBII", body[:21])
        self.assertEqual(ts_sec, 1700000000)
        self.assertEqual(ts_sub, 999_999_999)

    def test_decode_ownship_doc90_clamps_timestamp_millisecond_raw_to_spec(self):
        header = struct.pack(
            ">IBHBIBII",
            0,           # protocol_type
            1,           # version
            90,          # packet_len
            1,           # msg_type
            1,           # msg_seq
            0,           # reserve
            1700000000,  # timestamp_sec
            2_000_000_000,
        )
        body = header + bytes(69)
        decoded = decode_topic_payload(OWNSHIP_NAVIGATION_TOPIC, body)
        self.assertEqual(decoded["timestamp_millisecond_raw"], 999_999_999)
        self.assertAlmostEqual(decoded["timestamp_millisecond"], 999.999999, places=6)

    def test_encode_target_perception_21_plus_2_plus_nx90(self):
        body = encode_topic_payload(
            TARGET_PERCEPTION_TOPIC,
            {
                "protocol_type": 0,
                "protocol_version": 1,
                "msg_type": 1,
                "msg_seq": 7,
                "reserve": 0,
                "timestamp_0p1ms": 123456,
                "targets": [
                    {
                        "source_platform_id": 2001,
                        "target_batch_no": 101,
                        "target_bearing_deg": 12.3,
                        "target_distance_m": 1500,
                        "target_name": "TARGET-1",
                    },
                    {
                        "source_platform_id": 2002,
                        "target_batch_no": 102,
                        "target_bearing_deg": 23.4,
                        "target_distance_m": 1800,
                        "target_name": "TARGET-2",
                    },
                ],
            },
        )

        self.assertEqual(len(body), 21 + 2 + 2 * 90)
        protocol_type, version, packet_len, msg_type, seq, reserve, ts_0p1ms = struct.unpack(">IBHBIBQ", body[:21])
        self.assertEqual(protocol_type, 0)
        self.assertEqual(version, 1)
        self.assertEqual(packet_len, len(body))
        self.assertEqual(msg_type, 1)
        self.assertEqual(seq, 7)
        self.assertEqual(reserve, 0)
        self.assertEqual(ts_0p1ms, 123456)
        self.assertEqual(struct.unpack(">H", body[21:23])[0], 2)

        decoded = decode_topic_payload(TARGET_PERCEPTION_TOPIC, body)
        self.assertEqual(decoded["target_count"], 2)
        self.assertEqual(decoded["entry_size"], 90)
        self.assertEqual(decoded["targets"][0]["source_platform_id"], 2001)
        self.assertEqual(decoded["targets"][1]["source_platform_id"], 2002)

    def test_decode_ownship_doc35_with_outer_v3_header_compatible(self):
        lon_raw = int(round(121.5123456 * (2 ** 31) / 180.0))
        lat_raw = int(round(31.2234567 * (2 ** 31) / 180.0))

        v3_head = b"\x00" * 16
        doc35 = bytearray(35)
        doc35[0:21] = bytes(range(1, 22))
        struct.pack_into(">H", doc35, 21, 2001)
        struct.pack_into(">H", doc35, 23, 1234)
        struct.pack_into(">H", doc35, 25, 271)
        struct.pack_into(">i", doc35, 27, lon_raw)
        struct.pack_into(">i", doc35, 31, lat_raw)

        decoded = decode_topic_payload(OWNSHIP_NAVIGATION_TOPIC, v3_head + bytes(doc35))
        self.assertEqual(decoded["platform_id"], 2001)
        self.assertEqual(decoded.get("input_layout"), "v3_16_plus_35")
        self.assertEqual(len(bytes.fromhex(decoded.get("raw_hex", ""))), 35)

    def test_decode_ownship_doc35_too_short(self):
        decoded = decode_topic_payload(OWNSHIP_NAVIGATION_TOPIC, b"\x00" * 34)
        self.assertIn("decode_error", decoded)
        self.assertIn("need at least 35", decoded["decode_error"])

    def test_decode_target_perception_legacy_doc_format_byte_compatible(self):
        name = "TARGET-A".encode("gb2312")
        name = name + b"\x00" * (40 - len(name))
        entry = struct.pack(
            ">HHIHHHHHiiHBBIbbb40sHHHbHH",
            35,                      # batch_no
            123,                     # bearing 12.3 deg
            1500,                    # distance
            0,                       # height
            45,                      # abs speed 4.5 m/s
            900,                     # abs heading 90.0 deg
            10,                      # rel speed
            20,                      # rel heading
            int(121.5 * 1e7),
            int(31.2 * 1e7),
            12,                      # qt
            0,                       # coord sys
            1,                       # simulated
            123456,                  # target ts
            3,                       # position attr
            106,                     # target type
            1,                       # military_civil_attr
            name,
            10, 20, 30,              # length/width/height
            3,                       # threat
            11,                      # rcs
            0,                       # custom2
        )
        body = _common_header() + struct.pack(">HH", 1, 2001) + entry

        decoded = decode_topic_payload(TARGET_PERCEPTION_TOPIC, body)
        self.assertEqual(decoded["source_platform_id"], 2001)
        self.assertEqual(decoded["target_count"], 1)
        self.assertEqual(len(decoded["targets"]), 1)
        t0 = decoded["targets"][0]
        self.assertEqual(t0["target_batch_no"], 35)
        self.assertEqual(t0["target_id"], "target-35")
        self.assertAlmostEqual(t0["target_bearing_deg"], 12.3, places=1)
        self.assertAlmostEqual(t0["target_distance_m"], 1500.0, places=1)
        self.assertEqual(t0["target_type_code"], 106)
        self.assertEqual(t0["military_civil_attr"], 1)
        self.assertEqual(t0["threat_level"], 3)
        self.assertEqual(t0["target_name"], "TARGET-A")
        self.assertEqual(t0["target_generated_timestamp_raw"], 123456)
        self.assertTrue((t0.get("target_generated_timestamp") or "").endswith("Z"))

    def test_decode_target_perception_legacy_u16_target_type_rejected(self):
        name = "TARGET-B".encode("gb2312")
        name = name + b"\x00" * (40 - len(name))
        # target_type_code encoded as uint16 (compat mode)
        entry = struct.pack(
            ">HHIHHHHHiiHBBIbHb40sHHHbHH",
            36,                      # batch_no
            220,                     # bearing 22.0 deg
            1800,                    # distance
            0,                       # height
            55,                      # abs speed 5.5 m/s
            1000,                    # abs heading 100.0 deg
            10,                      # rel speed
            20,                      # rel heading
            int(121.6 * 1e7),
            int(31.3 * 1e7),
            10,                      # qt
            0,                       # coord sys
            1,                       # simulated
            223344,                  # target ts
            3,                       # position attr
            400,                     # target type (u16)
            2,                       # military_civil_attr
            name,
            10, 20, 30,              # length/width/height
            2,                       # threat
            11,                      # rcs
            0,                       # custom2
        )
        body = _common_header() + struct.pack(">HH", 1, 2001) + entry

        decoded = decode_topic_payload(TARGET_PERCEPTION_TOPIC, body)
        self.assertIn("decode_error", decoded)
        self.assertIn("need exactly", decoded["decode_error"])
        self.assertIn("2 + N*90", decoded["decode_error"])

    def test_decode_target_perception_legacy_u16_target_type_case2_rejected(self):
        name = "TARGET-U16".encode("gb2312")
        name = name + b"\x00" * (40 - len(name))
        entry = struct.pack(
            ">HHIHHHHHiiHBBIbHb40sHHHbHH",
            88,                      # batch_no
            200,                     # bearing 20.0 deg
            2200,                    # distance
            0,                       # height
            60,                      # abs speed 6.0 m/s
            1800,                    # abs heading 180.0 deg
            0,                       # rel speed
            0,                       # rel heading
            int(121.7 * 1e7),
            int(31.25 * 1e7),
            12,                      # qt
            0,                       # coord sys
            1,                       # simulated
            1234500,                 # target ts raw
            3,                       # position attr
            400,                     # target type (u16)
            1,                       # military_civil_attr
            name,
            10, 20, 30,              # length/width/height
            2,                       # threat
            11,                      # rcs
            0,                       # custom2
        )
        body = _common_header() + struct.pack(">HH", 1, 2001) + entry
        decoded = decode_topic_payload(TARGET_PERCEPTION_TOPIC, body)
        self.assertIn("decode_error", decoded)
        self.assertIn("need exactly", decoded["decode_error"])
        self.assertIn("2 + N*90", decoded["decode_error"])

    def test_decode_target_perception_with_outer_v3_header_rejected(self):
        body = encode_topic_payload(
            TARGET_PERCEPTION_TOPIC,
            {
                "protocol_type": 0,
                "protocol_version": 1,
                "msg_type": 1,
                "msg_seq": 7,
                "reserve": 0,
                "timestamp_0p1ms": 123456,
                "targets": [
                    {
                        "source_platform_id": 2001,
                        "target_batch_no": 101,
                        "target_bearing_deg": 12.3,
                        "target_distance_m": 1500,
                        "target_name": "TARGET-1",
                    }
                ],
            },
        )
        decoded = decode_topic_payload(TARGET_PERCEPTION_TOPIC, (b"\xAA" * 16) + body)
        self.assertIn("decode_error", decoded)
        self.assertIn("2 + N*90", decoded["decode_error"])

    def test_decode_target_track_all_uses_bd_batch_as_target_batch_no(self):
        payload = bytearray(369)
        struct.pack_into(">I", payload, 0, 0)
        struct.pack_into(">B", payload, 4, 1)
        struct.pack_into(">H", payload, 5, 369)
        struct.pack_into(">B", payload, 7, 1)
        struct.pack_into(">I", payload, 8, 7)
        struct.pack_into(">B", payload, 12, 0)
        struct.pack_into(">I", payload, 13, 1700000000)
        struct.pack_into(">I", payload, 17, 123)
        payload[21:25] = bytes.fromhex("00001001")

        offset = 0
        field_offsets = {}
        for name, byte_size, _field_type, _scale in TARGET_TRACK_ALL_FIELDS:
            field_offsets[name] = offset
            offset += byte_size

        data_source_offset = field_offsets["data_source"]
        struct.pack_into(">I", payload, data_source_offset, 2001)
        bd_batch_offset = field_offsets["bd_target_batch_no"]
        payload[bd_batch_offset : bd_batch_offset + 4] = bytes.fromhex("00002002")

        decoded = decode_topic_payload(TARGET_PERCEPTION_TOPIC, bytes(payload))

        self.assertEqual(decoded["format"], "target_track_all_369_to_target_perception")
        self.assertEqual(decoded["message_sequence"], 7)
        self.assertNotIn("revision", decoded)
        target = decoded["targets"][0]
        self.assertEqual(target["target_batch_no"], 2002)
        self.assertEqual(target["target_id"], "target-2002")
        self.assertEqual(target["composite_track_batch_no"], 1001)
        self.assertEqual(target["bd_target_batch_no"], 2002)
        self.assertEqual(decoded["target_track_all_fields"]["composite_track_batch_no"], 1001)
        self.assertEqual(decoded["target_track_all_fields"]["bd_target_batch_no"], 2002)

    def test_decode_target_track_all_drops_all_ff_bd_batch(self):
        payload = bytearray(369)
        struct.pack_into(">B", payload, 4, 1)
        struct.pack_into(">H", payload, 5, 369)
        struct.pack_into(">B", payload, 7, 1)
        struct.pack_into(">I", payload, 8, 1)

        offset = 0
        field_offsets = {}
        for name, byte_size, _field_type, _scale in TARGET_TRACK_ALL_FIELDS:
            field_offsets[name] = offset
            offset += byte_size

        bd_batch_offset = field_offsets["bd_target_batch_no"]
        payload[bd_batch_offset : bd_batch_offset + 4] = b"\xFF" * 4

        decoded = decode_topic_payload(TARGET_PERCEPTION_TOPIC, bytes(payload))

        self.assertTrue(decoded["drop_message"])
        self.assertEqual(decoded["drop_reason"], "bd_target_batch_no_all_ff")
        self.assertEqual(decoded["target_count"], 0)
        self.assertEqual(decoded["targets"], [])
        self.assertIsNone(decoded["target_track_all_fields"]["bd_target_batch_no"])

        payload[bd_batch_offset : bd_batch_offset + 4] = b"\x00" * 4
        zero_batch_decoded = decode_topic_payload(TARGET_PERCEPTION_TOPIC, bytes(payload))

        self.assertNotIn("drop_message", zero_batch_decoded)
        self.assertEqual(zero_batch_decoded["targets"][0]["target_batch_no"], 0)

    def test_encode_task_update_21_plus_100(self):
        body = encode_topic_payload(
            TASK_UPDATE_TOPIC,
            {
                "protocol_type": 0,
                "protocol_version": 1,
                "msg_type": 9,
                "msg_seq": 123,
                "reserve": 0,
                "timestamp_0p1ms": 456789,
                "task_id": "task-001",
                "task_type": 2,
                "task_status": 3,
                "execution_phase": 5,
                "update_type": 2,
                "result_type": 2,
                "current_target_batch_no": 101,
                "rel_range_m": 2300,
                "relative_bearing_deg_x10": 1234,
                "expected_speed_x10": 88,
                "waypoint_count": 6,
                "finish_reason": 4,
            },
        )

        self.assertEqual(len(body), 121)
        protocol_type, version, packet_len, msg_type, seq, reserve, ts_0p1ms = struct.unpack(">IBHBIBQ", body[:21])
        self.assertEqual(protocol_type, 0)
        self.assertEqual(version, 1)
        self.assertEqual(packet_len, 121)
        self.assertEqual(msg_type, 9)
        self.assertEqual(seq, 123)
        self.assertEqual(reserve, 0)
        self.assertEqual(ts_0p1ms, 456789)

        decoded = decode_topic_payload(TASK_UPDATE_TOPIC, body)
        self.assertEqual(decoded["task_id"], "task-001")
        self.assertEqual(decoded["task_type"], 2)
        self.assertEqual(decoded["task_status"], 3)
        self.assertEqual(decoded["execution_phase"], 5)
        self.assertEqual(decoded["update_type"], 2)
        self.assertEqual(decoded["result_type"], 2)
        self.assertEqual(decoded["current_target_batch_no"], 101)
        self.assertEqual(decoded["rel_range_m"], 2300)
        self.assertEqual(decoded["relative_bearing_deg_x10"], 1234)
        self.assertEqual(decoded["expected_speed_x10"], 88)
        self.assertEqual(decoded["waypoint_count"], 6)
        self.assertEqual(decoded["finish_reason"], 4)
        self.assertEqual(decoded["decode_format"], "task_update_21_plus_100_fields")

    def test_encode_photoelectric_require_21_plus_63(self):
        body = encode_topic_payload(
            ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC,
            {
                "protocol_type": 0,
                "protocol_version": 1,
                "msg_type": 1,
                "msg_seq": 77,
                "reserve": 0,
                "timestamp_sec": 1700000000,
                "timestamp_millisecond_raw": 123000000,
                "task_status": 1,
                "target_batch_no": 301,
            },
        )

        self.assertEqual(ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC, "cc_lm_base_load_manager.v1.photoelectric_require")
        self.assertEqual(len(body), 84)
        protocol_type, version, packet_len, msg_type, seq, reserve, timestamp_sec, timestamp_ms_raw = struct.unpack(
            ">IBHBIBII",
            body[:21],
        )
        self.assertEqual(protocol_type, 0)
        self.assertEqual(version, 1)
        self.assertEqual(packet_len, 84)
        self.assertEqual(msg_type, 1)
        self.assertEqual(seq, 77)
        self.assertEqual(reserve, 0)
        self.assertEqual(timestamp_sec, 1700000000)
        self.assertEqual(timestamp_ms_raw, 123000000)

        decoded = decode_topic_payload(ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC, body)
        self.assertEqual(decoded["decode_format"], "photoelectric_require_21_plus_63_fields")
        self.assertEqual(decoded["raw_len"], 84)
        self.assertEqual(decoded["business_raw_len"], 63)
        self.assertEqual(decoded["dispatch_request_source"], 0)
        self.assertEqual(decoded["task_status"], 1)
        self.assertEqual(decoded["dispatch_task_type"], 1)
        self.assertEqual(decoded["target_batch_no"], 301)
        self.assertEqual(decoded["task_type"], 0)
        self.assertEqual(decoded["task_no"], 0)
        self.assertEqual(decoded["guidance_region_type"], 0)
        self.assertEqual(decoded["rectangle_point1_longitude_raw"], 0)
        self.assertEqual(decoded["reserved30_hex"], "00 00 00 00 00 00 00 00")

    def test_only_photoelectric_request_uses_last_four_batch_digits_as_uint32(self):
        cases = (
            (10010014, 14, "00 00 00 0E"),
            (10010150, 150, "00 00 00 96"),
            (301, 301, "00 00 01 2D"),
            (10010000, 0, "00 00 00 00"),
            (12349999, 9999, "00 00 27 0F"),
            (10014, 14, "00 00 00 0E"),
        )
        for batch_no, expected, expected_hex in cases:
            for status in (1, 2):
                with self.subTest(batch_no=batch_no, status=status):
                    payload = {"target_batch_no": batch_no, "task_status": status}
                    body = encode_topic_payload(ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC, payload)
                    self.assertEqual(len(body), 84)
                    self.assertEqual(body[72:76], bytes.fromhex(expected_hex))
                    decoded = decode_topic_payload(ELECTRO_OPTICAL_LINKAGE_CMD_TOPIC, body)
                    self.assertEqual(decoded["target_batch_no"], expected)
                    self.assertEqual(decoded["task_status"], status)
                    self.assertEqual(payload["target_batch_no"], batch_no)

        media = encode_topic_payload(STREAM_MEDIA_PARAM_TOPIC, {"target_batch_no": 10010014})
        self.assertEqual(decode_topic_payload(STREAM_MEDIA_PARAM_TOPIC, media)["target_batch_no"], 10010014)

    def test_encode_stream_media_21_plus_869(self):
        body = encode_topic_payload(
            STREAM_MEDIA_PARAM_TOPIC,
            {
                "protocol_type": 0,
                "protocol_version": 1,
                "msg_type": 4,
                "msg_seq": 66,
                "reserve": 0,
                "timestamp_0p1ms": 999,
                "task_id": "task-media-001",
                "task_type": 2,
                "media_event_type": 1,
                "media_type": 1,
                "media_status": 3,
                "channel_id": "optical-main",
                "stream_type": 1,
                "evidence_id": "ev-001",
                "file_name": "shot_001.jpg",
                "file_format": "jpg",
                "file_size_kb": 321,
                "capture_time_sec": 1700000000,
                "capture_time_msec": 123,
                "target_batch_no": 888,
                "photo_interval_sec": 5,
                "video_interval_sec": 0,
                "video_duration_sec": 0,
                "enable_evidence": 1,
                "reserved0": 0,
                "media_access_path": "/media/task-media-001/shot_001.jpg",
                "snapshot_url": "/media/task-media-001/shot_001_thumb.jpg",
            },
        )

        self.assertEqual(len(body), 890)
        protocol_type, version, packet_len, msg_type, seq, reserve, ts_0p1ms = struct.unpack(">IBHBIBQ", body[:21])
        self.assertEqual(protocol_type, 0)
        self.assertEqual(version, 1)
        self.assertEqual(packet_len, 890)
        self.assertEqual(msg_type, 4)
        self.assertEqual(seq, 66)
        self.assertEqual(reserve, 0)
        self.assertEqual(ts_0p1ms, 999)

        decoded = decode_topic_payload(STREAM_MEDIA_PARAM_TOPIC, body)
        self.assertEqual(decoded["decode_format"], "stream_media_param_21_plus_869_fields")
        self.assertEqual(decoded["task_id"], "task-media-001")
        self.assertEqual(decoded["task_type"], 2)
        self.assertEqual(decoded["media_event_type"], 1)
        self.assertEqual(decoded["media_type"], 1)
        self.assertEqual(decoded["media_status"], 3)
        self.assertEqual(decoded["channel_id"], "optical-main")
        self.assertEqual(decoded["stream_type"], 1)
        self.assertEqual(decoded["evidence_id"], "ev-001")
        self.assertEqual(decoded["file_name"], "shot_001.jpg")
        self.assertEqual(decoded["file_format"], "jpg")
        self.assertEqual(decoded["file_size_kb"], 321)
        self.assertEqual(decoded["capture_time_sec"], 1700000000)
        self.assertEqual(decoded["capture_time_msec"], 123)
        self.assertEqual(decoded["target_batch_no"], 888)
        self.assertEqual(decoded["photo_interval_sec"], 5)
        self.assertEqual(decoded["video_interval_sec"], 0)
        self.assertEqual(decoded["video_duration_sec"], 0)
        self.assertEqual(decoded["enable_evidence"], 1)
        self.assertEqual(decoded["media_access_path"], "/media/task-media-001/shot_001.jpg")
        self.assertEqual(decoded["snapshot_url"], "/media/task-media-001/shot_001_thumb.jpg")

    def test_decode_stream_media_869_without_common_header_compatible(self):
        body = encode_topic_payload(
            STREAM_MEDIA_PARAM_TOPIC,
            {
                "task_id": "task-media-002",
                "task_type": 3,
                "media_event_type": 2,
                "media_type": 2,
                "media_status": 4,
                "channel_id": "optical-sub",
                "stream_type": 1,
                "evidence_id": "ev-002",
                "file_name": "clip_001.mp4",
                "file_format": "mp4",
                "file_size_kb": 2048,
                "capture_time_sec": 1700000010,
                "capture_time_msec": 456,
                "target_batch_no": 999,
                "photo_interval_sec": 0,
                "video_interval_sec": 15,
                "video_duration_sec": 10,
                "enable_evidence": 0,
                "reserved0": 0,
                "media_access_path": "/media/task-media-002/clip_001.mp4",
                "snapshot_url": "",
            },
        )
        decoded = decode_topic_payload(STREAM_MEDIA_PARAM_TOPIC, body[21:])
        self.assertEqual(decoded["decode_format"], "stream_media_param_869_fields")
        self.assertEqual(decoded["task_id"], "task-media-002")
        self.assertEqual(decoded["task_type"], 3)
        self.assertEqual(decoded["media_type"], 2)
        self.assertEqual(decoded["video_interval_sec"], 15)
        self.assertEqual(decoded["video_duration_sec"], 10)

    def test_encode_manual_selection_21_plus_fields(self):
        body = encode_topic_payload(
            MANUAL_SELECTION_REQUEST_TOPIC,
            {
                "protocol_type": 0,
                "protocol_version": 1,
                "msg_type": 2,
                "msg_seq": 11,
                "reserve": 0,
                "timestamp_0p1ms": 222,
                "task_id": "task-001",
                "timeout_sec": 20,
                "candidate_targets": [
                    {
                        "target_id": "target-001",
                        "target_batch_no": 101,
                        "target_type_code": 106,
                        "threat_level": 3,
                        "military_civil_attr": 1,
                    },
                    {
                        "target_id": "target-002",
                        "target_batch_no": 102,
                        "target_type_code": 107,
                        "threat_level": 2,
                        "military_civil_attr": 2,
                    },
                ],
            },
        )

        self.assertEqual(len(body), 21 + 72 + 2 * 88)
        protocol_type, version, packet_len, msg_type, seq, reserve, ts_0p1ms = struct.unpack(">IBHBIBQ", body[:21])
        self.assertEqual(protocol_type, 0)
        self.assertEqual(version, 1)
        self.assertEqual(packet_len, len(body))
        self.assertEqual(msg_type, 2)
        self.assertEqual(seq, 11)
        self.assertEqual(reserve, 0)
        self.assertEqual(ts_0p1ms, 222)

        request_type = struct.unpack(">B", body[21 + 64 : 21 + 65])[0]
        timeout_sec = struct.unpack(">H", body[21 + 65 : 21 + 67])[0]
        candidate_count = struct.unpack(">H", body[21 + 67 : 21 + 69])[0]
        reserved0 = body[21 + 69 : 21 + 72]
        first_target_type = struct.unpack(">H", body[21 + 72 + 68 : 21 + 72 + 70])[0]
        first_threat_level = struct.unpack(">B", body[21 + 72 + 70 : 21 + 72 + 71])[0]
        first_military_civil = struct.unpack(">B", body[21 + 72 + 71 : 21 + 72 + 72])[0]
        first_reserved = body[21 + 72 + 72 : 21 + 72 + 88]
        self.assertEqual(request_type, 1)
        self.assertEqual(timeout_sec, 20)
        self.assertEqual(candidate_count, 2)
        self.assertEqual(reserved0, b"\x00" * 3)
        self.assertEqual(first_target_type, 106)
        self.assertEqual(first_threat_level, 3)
        self.assertEqual(first_military_civil, 1)
        self.assertEqual(first_reserved, b"\x00" * 16)

    def test_encode_manual_switch_21_plus_fields(self):
        body = encode_topic_payload(
            MANUAL_SWITCH_REQUEST_TOPIC,
            {
                "protocol_type": 0,
                "protocol_version": 1,
                "msg_type": 3,
                "msg_seq": 12,
                "reserve": 0,
                "timestamp_0p1ms": 333,
                "task_id": "task-002",
                "current_target_id": "target-000",
                "current_target_batch_no": 999,
                "timeout_sec": 15,
                "new_candidate_targets": [
                    {
                        "target_id": "target-003",
                        "target_batch_no": 103,
                        "target_type_code": 108,
                        "threat_level": 1,
                        "military_civil_attr": 1,
                    }
                ],
            },
        )

        self.assertEqual(len(body), 21 + 140 + 1 * 88)
        protocol_type, version, packet_len, msg_type, seq, reserve, ts_0p1ms = struct.unpack(">IBHBIBQ", body[:21])
        self.assertEqual(protocol_type, 0)
        self.assertEqual(version, 1)
        self.assertEqual(packet_len, len(body))
        self.assertEqual(msg_type, 3)
        self.assertEqual(seq, 12)
        self.assertEqual(reserve, 0)
        self.assertEqual(ts_0p1ms, 333)

        request_type = struct.unpack(">B", body[21 + 64 : 21 + 65])[0]
        timeout_sec = struct.unpack(">H", body[21 + 65 : 21 + 67])[0]
        candidate_count = struct.unpack(">H", body[21 + 67 : 21 + 69])[0]
        reserved0 = body[21 + 69 : 21 + 72]
        current_target_batch_no = struct.unpack(">I", body[21 + 136 : 21 + 140])[0]
        first_target_type = struct.unpack(">H", body[21 + 140 + 68 : 21 + 140 + 70])[0]
        first_threat_level = struct.unpack(">B", body[21 + 140 + 70 : 21 + 140 + 71])[0]
        first_military_civil = struct.unpack(">B", body[21 + 140 + 71 : 21 + 140 + 72])[0]
        first_reserved = body[21 + 140 + 72 : 21 + 140 + 88]
        self.assertEqual(request_type, 2)
        self.assertEqual(timeout_sec, 15)
        self.assertEqual(candidate_count, 1)
        self.assertEqual(reserved0, b"\x00" * 3)
        self.assertEqual(current_target_batch_no, 999)
        self.assertEqual(first_target_type, 108)
        self.assertEqual(first_threat_level, 1)
        self.assertEqual(first_military_civil, 1)
        self.assertEqual(first_reserved, b"\x00" * 16)


if __name__ == "__main__":
    unittest.main()

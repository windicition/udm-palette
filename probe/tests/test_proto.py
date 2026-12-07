"""协议层离线测试：加解密、帧、缩放。"""
from __future__ import annotations

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE = os.path.dirname(HERE)
sys.path.insert(0, PROBE)

import proto  # noqa: E402


class Crypto(unittest.TestCase):
    def test_xor_roundtrip(self):
        data = b"hello world"
        key = bytes([1, 2, 3])
        self.assertEqual(proto.xor_cycle(proto.xor_cycle(data, key), key), data)

    def test_xor_cycles_key(self):
        # 第 8 个字节必须重新从 key[0] 开始，否则长度一过 7 就全错
        out = proto.xor_cycle(bytes(range(14)), proto.REMOTE_KEY)
        self.assertEqual(out[0], 0 ^ proto.REMOTE_KEY[0])
        self.assertEqual(out[7], 7 ^ proto.REMOTE_KEY[0])
        self.assertEqual(out[13], 13 ^ proto.REMOTE_KEY[6])

    def test_decode_matches_reference_vector(self):
        """crypto.rs 里那条测试的等价物：合成 payload 再解回来。"""
        p = proto.Payload(ips=("192.168.1.10", "10.0.0.5"), port=5678,
                          password="p4ssw0rd", generation="G#1:2022.12")
        url = proto.encode_qr_url(p)
        self.assertTrue(url.startswith("https://companion.clip-studio.com/rc/zh-tw?s="))
        got = proto.decode_qr_url(url)
        self.assertEqual(got.ips, p.ips)
        self.assertEqual(got.port, 5678)
        self.assertEqual(got.password, "p4ssw0rd")
        self.assertEqual(got.generation, "G#1:2022.12")

    def test_decode_rejects_missing_s(self):
        with self.assertRaises(proto.ProtocolError):
            proto.decode_qr_url("https://companion.clip-studio.com/rc/zh-tw")

    def test_decode_rejects_bad_hex(self):
        with self.assertRaises(proto.ProtocolError):
            proto.decode_qr_url("https://x/rc/zh-tw?s=zzzz")

    def test_decode_rejects_wrong_key(self):
        """用错密钥时要失败得干脆，不能解出一堆乱码还继续往下走。"""
        bad = bytes([0] * 7)
        plain = "1.2.3.4\t1\tpw\tG#1"
        enc = proto.xor_cycle(plain.encode(), bad)
        url = "https://x/rc/zh-tw?s=" + enc.hex()
        with self.assertRaises(proto.ProtocolError):
            proto.decode_qr_url(url)

    def test_obfuscate_reversible(self):
        pw = "test123"
        token = proto.obfuscate_auth(pw)
        back = proto.xor_cycle(bytes.fromhex(token), proto.AUTH_KEY)
        self.assertEqual(back.decode(), pw)

    def test_new_password_shape(self):
        a = proto.make_new_password()
        b = proto.make_new_password()
        self.assertNotEqual(a, b)
        self.assertEqual(len(a), 8)
        self.assertNotIn("=", a)


class Framing(unittest.TestCase):
    def test_build_shape(self):
        msg = proto.build_message("TellHeartbeat", 7,
                                  {"IdleTimerResetRequested": True})
        self.assertEqual(msg[0], proto.TYPE_CLIENT)
        self.assertEqual(msg[-1], proto.TERM)
        body = msg[1:-1]
        self.assertIn(b"$command=TellHeartbeat", body)
        self.assertIn(b"$serial=7", body)
        self.assertIn(b'$detail={"IdleTimerResetRequested":true}', body)

    def test_empty_detail(self):
        msg = proto.build_message("X", 1, None)
        self.assertIn(b"$detail=", msg)

    def test_parse_success(self):
        raw = proto.build_message("SyncColorCircleUIState", 3, {"HSVColorMainH": 100})
        raw = bytes([proto.TYPE_SUCCESS]) + raw[1:]      # 服务端回的是 0x06
        msgs, rest = proto.drain_messages(raw)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].type, proto.TYPE_SUCCESS)
        self.assertEqual(msgs[0].command, "SyncColorCircleUIState")
        self.assertEqual(msgs[0].serial, 3)
        self.assertEqual(msgs[0].detail["HSVColorMainH"], 100)
        self.assertEqual(rest, b"")

    def test_drain_coalesced(self):
        a = bytes([proto.TYPE_SUCCESS]) + proto.build_message("A", 1, {})[1:]
        b = bytes([proto.TYPE_SUCCESS]) + proto.build_message("B", 2, {})[1:]
        msgs, rest = proto.drain_messages(a + b)
        self.assertEqual([m.command for m in msgs], ["A", "B"])
        self.assertEqual(rest, b"")

    def test_drain_leaves_partial(self):
        a = proto.build_message("A", 1, {})
        msgs, rest = proto.drain_messages(a + a[:10])
        self.assertEqual(len(msgs), 1)
        self.assertTrue(rest)

    def test_survives_trailing_rs_gotcha(self):
        """detail 后面粘着一个 RS 再才是 TERM —— 直接 json.loads 会炸。"""
        body = (b"$tcp_remote_command_protocol_version=1.0\x1e$command=X\x1e"
                b"$serial=9\x1e$detail={\"a\":1}\x1e")
        raw = bytes([proto.TYPE_SUCCESS]) + body + bytes([proto.TERM])
        msgs, _ = proto.drain_messages(raw)
        self.assertEqual(msgs[0].detail["a"], 1)

    def test_bad_json_does_not_kill_stream(self):
        body = (b"$tcp_remote_command_protocol_version=1.0\x1e$command=X\x1e"
                b"$serial=1\x1e$detail={not json\x1e")
        raw = bytes([proto.TYPE_SUCCESS]) + body + bytes([proto.TERM])
        msgs, _ = proto.drain_messages(raw)
        self.assertEqual(len(msgs), 1)
        self.assertIn("_raw", msgs[0].detail)


class Scaling(unittest.TestCase):
    def test_hsv_roundtrip(self):
        for h, s, v in ((0, 0, 0), (360, 100, 100), (210, 40, 85), (17.5, 3.2, 99.1)):
            u = proto.hsv_to_u32(h, s, v)
            back = proto.hsv_from_u32(*u)
            self.assertAlmostEqual(back[0], h, delta=0.01)
            self.assertAlmostEqual(back[1], s, delta=0.01)
            self.assertAlmostEqual(back[2], v, delta=0.01)

    def test_clamps(self):
        self.assertEqual(proto.hsv_to_u32(-10, 200, 999)[1], int(proto.MAX_U32))
        self.assertEqual(proto.hsv_to_u32(-10, 0, 0)[0], 0)

    def test_max_u32_is_full_scale(self):
        self.assertEqual(proto.hsv_to_u32(360, 100, 100), (4294967295,) * 3)

    def test_rgb(self):
        self.assertEqual(proto.rgb_from_u32(0, 0, 0), (0, 0, 0))
        self.assertEqual(proto.rgb_from_u32(*([int(proto.MAX_U32)] * 3)), (255, 255, 255))


if __name__ == "__main__":
    unittest.main()

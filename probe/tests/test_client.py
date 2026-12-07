"""客户端 × 假服务器：把握手、idle gate、读色、写色跑到端到端。

不需要开优动漫。真机验证只是把 ``FakeCsp`` 换成真端口。
"""
from __future__ import annotations

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PROBE = os.path.dirname(HERE)
sys.path.insert(0, PROBE)

import client as C  # noqa: E402
import fake_csp  # noqa: E402
import proto  # noqa: E402


class Session(unittest.TestCase):
    def setUp(self):
        self.srv = fake_csp.FakeCsp()
        self.cli = C.CspClient(timeout=2.0)

    def tearDown(self):
        try:
            self.cli.close()
        finally:
            self.srv.close()

    def connect(self, **kw):
        return self.cli.connect(self.srv.payload(), **kw)

    def test_handshake(self):
        info = self.connect()
        self.assertEqual(info.get("AuthErrorReason"), "Unknown")
        self.assertEqual(len(self.srv.auth_calls), 1)
        spec, current, new = self.srv.auth_calls[0]
        self.assertEqual(spec, self.srv.generation)
        self.assertEqual(current, proto.obfuscate_auth("p4ssw0rd"))

    def test_password_rotates(self):
        self.connect()
        self.assertEqual(self.srv.password, self.cli.new_password)
        self.assertNotEqual(self.srv.password, "p4ssw0rd")

    def test_wrong_password_rejected(self):
        bad = proto.Payload(ips=("127.0.0.1",), port=self.srv.port,
                            password="nope", generation=self.srv.generation)
        with self.assertRaises(C.AuthError) as cm:
            self.cli.connect(bad)
        self.assertEqual(cm.exception.reason, "PasswordMismatch")

    def test_reads_current_color(self):
        self.srv.set_color(210.0, 40.0, 85.0)
        self.connect()
        st = self.cli.read_color()
        self.assertAlmostEqual(st.hsv[0], 210.0, delta=0.05)
        self.assertAlmostEqual(st.hsv[1], 40.0, delta=0.05)
        self.assertAlmostEqual(st.hsv[2], 85.0, delta=0.05)
        self.assertEqual(st.index, 0)

    def test_writes_color_and_reads_back(self):
        self.connect()
        self.cli.set_color(12.0, 66.0, 72.0)
        st = self.cli.read_color()
        self.assertAlmostEqual(st.hsv[0], 12.0, delta=0.05)
        self.assertAlmostEqual(st.hsv[1], 66.0, delta=0.05)
        self.assertAlmostEqual(st.hsv[2], 72.0, delta=0.05)

    def test_writes_sub_slot(self):
        self.connect()
        self.cli.set_color(300.0, 50.0, 50.0, index=1)
        st = self.cli.read_color()
        self.assertAlmostEqual(st.hsv_sub[0], 300.0, delta=0.05)

    def test_idle_gate_is_real(self):
        """不发活跃心跳，服务端就回空 detail —— 这是真机最常见的"读不到色"。"""
        self.connect(active_heartbeat=False)
        with self.assertRaises(C.ClientError):
            self.cli.read_color()
        self.cli.heartbeat(active=True)
        st = self.cli.read_color()
        self.assertIsNotNone(st)

    def test_heartbeat_carries_idle_flag(self):
        self.connect()
        heartbeats = [d for c, d in self.srv.commands if c == "TellHeartbeat"]
        self.assertTrue(heartbeats)
        self.assertTrue(all(isinstance(d, dict) and d.get("IdleTimerResetRequested")
                            for d in heartbeats))

    def test_latency_recorded(self):
        self.connect()
        for _ in range(3):
            self.cli.read_color()
        self.assertGreaterEqual(len(self.cli.latency.samples), 3)
        self.assertIn("p90", self.cli.latency.summary())

    def test_hex_roundtrip(self):
        self.srv.set_color(0.0, 100.0, 100.0)   # 纯红
        self.connect()
        self.assertEqual(self.cli.read_color().hex(), "#FF0000")


class Bench(unittest.TestCase):
    """把 bench 逻辑本身也跑一遍，别等到真机上才发现统计写错。"""

    def test_bench_runs(self):
        srv = fake_csp.FakeCsp()
        cli = C.CspClient(timeout=2.0)
        try:
            cli.connect(srv.payload())
            for i in range(20):
                cli.set_color(float(i * 5 % 360), 50.0, 60.0)
                cli.read_color()
            self.assertEqual(len(cli.latency.samples), 20 * 2 + 2)  # +auth +heartbeat
            self.assertGreater(cli.latency.percentile(0.9), 0.0)
        finally:
            cli.close()
            srv.close()


if __name__ == "__main__":
    unittest.main()

"""假 CSP：按同一份协议规范说话的本地服务器。

存在的理由：真机验证要人配合（开优动漫、点「连接智能手机」），而握手、帧、
心跳、读色、写色这些逻辑的 bug 不该等到那时候才发现。有了它，
``tests/test_client.py`` 可以离线把客户端跑到端到端。

它同时也是一个**对照物**：真机行为和这里不一致时，要么是 CSP 变了，要么是我
们对协议的理解错了 —— 差别能立刻定位。
"""
from __future__ import annotations

import socket
import threading
import time

import proto


class FakeCsp:
    """最小可用的 Companion 服务端。"""

    def __init__(self, password: str = "p4ssw0rd", generation: str = "G#1:2022.12",
                 hsv: tuple[float, float, float] = (210.0, 40.0, 85.0),
                 lag: float = 0.0, drop_idle: bool = True):
        self.password = password
        self.generation = generation
        self.hsv = hsv
        self.hsv_sub = (0.0, 0.0, 100.0)
        self.index = 0
        self.lag = lag                    # 每条命令的模拟延迟
        self.drop_idle = drop_idle        # 为空心跳时回空 detail（复刻 idle gate）
        self.idle_ok = False

        self.commands: list[tuple[str, object]] = []
        self.auth_calls: list[list[str]] = []
        self.bad_auth = 0

        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(1)
        self.port = self._srv.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    # ---------------------------------------------------------------- 内部

    def _serve(self) -> None:
        try:
            conn, _ = self._srv.accept()
        except OSError:
            return
        conn.settimeout(0.2)
        buf = b""
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                msgs, buf = proto.drain_messages(buf)
                for msg in msgs:
                    reply = self._handle(msg)
                    if reply is not None:
                        conn.sendall(reply)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _handle(self, msg: proto.Msg) -> bytes | None:
        if self.lag:
            time.sleep(self.lag)
        self.commands.append((msg.command, msg.detail))

        if msg.command == "Authenticate":
            return self._auth(msg)
        if msg.command == "TellHeartbeat":
            requested = isinstance(msg.detail, dict) and \
                msg.detail.get("IdleTimerResetRequested") is True
            self.idle_ok = requested
            return self._ok(msg, {"IdleTimerResetRequested": requested})
        if msg.command == "SyncColorCircleUIState":
            return self._ok(msg, self._color_state())
        if msg.command == "SetCurrentColor":
            self._apply_color(msg.detail)
            return self._ok(msg, {})
        if msg.command == "SyncSubViewUIState":
            return self._ok(msg, {
                "CurrentColorRed": int(0.2 * proto.MAX_U32),
                "CurrentColorGreen": int(0.4 * proto.MAX_U32),
                "CurrentColorBlue": int(0.8 * proto.MAX_U32),
                "IsCurrentColorTransparent": False,
                "CanExecuteSetterCommand": True,
                "IsManipulating": False,
            })
        if msg.command == "GetServerSelectedTabKind":
            return self._ok(msg, {"ServerSelectedTabKind": "Invalid"})
        return self._ok(msg, {})

    def _auth(self, msg: proto.Msg) -> bytes:
        detail = msg.detail
        if not isinstance(detail, list) or len(detail) < 3:
            self.bad_auth += 1
            return self._err(msg, "BadRequest")
        self.auth_calls.append([str(x) for x in detail])
        spec, current, new = [str(x) for x in detail]
        want = proto.obfuscate_auth(self.password)
        if current != want:
            self.bad_auth += 1
            return self._ok(msg, {"AuthErrorReason": "PasswordMismatch",
                                  "RemoteCommandSpecVersionOfServer": self.generation,
                                  "IsQuickAccessAvailable": True})
        self.password = proto.xor_cycle(
            bytes.fromhex(new), proto.AUTH_KEY).decode("utf-8", "replace")
        return self._ok(msg, {"AuthErrorReason": "Unknown",
                              "RemoteCommandSpecVersionOfServer": self.generation,
                              "IsQuickAccessAvailable": True})

    def _color_state(self) -> dict:
        if self.drop_idle and not self.idle_ok:
            return {}
        h, s, v = proto.hsv_to_u32(*self.hsv)
        hs, ss, vs = proto.hsv_to_u32(*self.hsv_sub)
        return {
            "ColorSelectionModel": "HSV",
            "CurrentColorIndex": self.index,
            "PrevColorIndex": self.index,
            "HSVColorMainH": h, "HSVColorMainS": s, "HSVColorMainV": v,
            "HSVColorSubH": hs, "HSVColorSubS": ss, "HSVColorSubV": vs,
            "IsCurrentColorTransparent": False,
            "CanExecuteSetterCommand": True,
            "IsManipulating": False,
            "LengthUnitKind": "px",
            "CurrentToolBrushSize": 120.0,
            "IsToolBrushSizeAvailable": True,
            "CurrentToolAlphaPercent": 100,
            "IsToolAlphaAvailable": True,
        }

    def _apply_color(self, detail: object) -> None:
        if not isinstance(detail, dict):
            return
        h = detail.get("HSVColorH")
        s = detail.get("HSVColorS")
        v = detail.get("HSVColorV")
        if h is None or s is None or v is None:
            return
        idx = detail.get("ColorIndex", 0)
        color = proto.hsv_from_u32(h, s, v)
        if idx == 0:
            self.hsv = color
        else:
            self.hsv_sub = color
        self.index = idx

    def _ok(self, msg: proto.Msg, detail: object) -> bytes:
        return proto.build_message(
            msg.command, msg.serial, detail if detail is not None else "")

    def _err(self, msg: proto.Msg, reason: str) -> bytes:
        body = (proto.HEADER + b"\x1e$command=" + msg.command.encode("ascii")
                + b"\x1e$serial=" + str(msg.serial).encode("ascii")
                + b"\x1e$detail=" + ('{"Error":"%s"}' % reason).encode() + b"\x1e")
        return bytes([proto.TYPE_ERROR]) + body + bytes([proto.TERM])

    # ---------------------------------------------------------------- 对外

    def payload(self, ip: str = "127.0.0.1") -> proto.Payload:
        return proto.Payload(ips=(ip,), port=self.port,
                             password=self.password, generation=self.generation)

    def url(self, ip: str = "127.0.0.1") -> str:
        return proto.encode_qr_url(self.payload(ip))

    def set_color(self, h: float, s: float, v: float, index: int = 0) -> None:
        if index == 0:
            self.hsv = (h, s, v)
        else:
            self.hsv_sub = (h, s, v)
        self.index = index

    def names(self) -> list[str]:
        return [c for c, _d in self.commands]

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass

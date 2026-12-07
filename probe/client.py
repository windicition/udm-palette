"""Companion 客户端：握手、心跳、读色、写色。

线程模型：一个读线程 + 一个心跳线程，调用方按 serial 等应答。这样"心跳和一次
读取同时在飞"也不会串包 —— 而串包的表现是**颜色偶尔是上一次的**，极难查。

三个协议坑已经埋在代码里：
  1. 心跳必须带 ``IdleTimerResetRequested:true``，否则服务端回空 detail（idle gate）。
  2. ``SyncColorCircleUIState`` 有时只回变化过的字段，拿不到主色时要发一次
     "故意过期的状态"骗它回全量。
  3. 一次 recv 可能有多条记录，也可能只有半条 —— 用缓冲区累积，别假设一问一答。
"""
from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import proto

__all__ = ["CspClient", "ColorState", "AuthError", "ClientError", "Latency"]

HEARTBEAT_SECONDS = 2.5      # PROTOCOL.md: ≤3s，否则推送不会从 socket 缓冲里排出来


class ClientError(RuntimeError):
    pass


class AuthError(ClientError):
    def __init__(self, reason: str):
        super().__init__("认证失败：%s" % reason)
        self.reason = reason


@dataclass(frozen=True)
class ColorState:
    index: int
    hsv: tuple[float, float, float]
    hsv_sub: tuple[float, float, float]
    is_manipulating: bool
    brush_size: float | None
    alpha: int | None
    raw: dict = field(default_factory=dict, compare=False)

    def hex(self) -> str:
        r, g, b = _hsv_to_rgb(*self.hsv)
        return "#%02X%02X%02X" % (r, g, b)


@dataclass
class Latency:
    samples: list[float] = field(default_factory=list)

    def add(self, ms: float) -> None:
        self.samples.append(ms)
        if len(self.samples) > 5000:
            del self.samples[:1000]

    def percentile(self, q: float) -> float:
        if not self.samples:
            return 0.0
        ordered = sorted(self.samples)
        k = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
        return ordered[k]

    def summary(self) -> str:
        if not self.samples:
            return "无样本"
        return "n=%d  p50=%.1fms  p90=%.1fms  p99=%.1fms  max=%.1fms" % (
            len(self.samples), self.percentile(0.5), self.percentile(0.9),
            self.percentile(0.99), max(self.samples))


def _hsv_to_rgb(h: float, s: float, v: float) -> tuple[int, int, int]:
    s /= 100.0
    v /= 100.0
    c = v * s
    hp = (h % 360.0) / 60.0
    x = c * (1 - abs(hp % 2 - 1))
    m = v - c
    i = int(hp) % 6
    r, g, b = [(c, x, 0), (x, c, 0), (0, c, x), (0, x, c), (x, 0, c), (c, 0, x)][i]
    return (int(round((r + m) * 255)), int(round((g + m) * 255)), int(round((b + m) * 255)))


class CspClient:
    def __init__(self, timeout: float = 3.0):
        self.timeout = timeout
        self.latency = Latency()
        self.sent = 0
        self.received = 0
        self.stray = 0                  # 没有对应等待者的响应（推送）

        self._sock: socket.socket | None = None
        self._buf = b""
        self._serial = 0
        self._lock = threading.Lock()
        self._cv = threading.Condition()
        self._pending: dict[int, proto.Msg] = {}
        self._expected: set[int] = set()
        self._alive = False
        self._reader: threading.Thread | None = None
        self._beat: threading.Thread | None = None
        self._password: str = ""
        self._payload: proto.Payload | None = None
        self.on_push: Callable[[proto.Msg], None] | None = None

    # ---------------------------------------------------------------- 连接

    def connect(self, payload: proto.Payload, *, host: str | None = None,
                active_heartbeat: bool = True) -> dict:
        self._payload = payload
        target = host or payload.first_ip
        try:
            self._sock = socket.create_connection((target, payload.port), timeout=self.timeout)
        except OSError as exc:
            raise ClientError("连不上 %s:%d（%s）" % (target, payload.port, exc)) from None
        self._sock.settimeout(0.2)
        self._alive = True
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

        new_password = proto.make_new_password()
        detail = [payload.generation,
                  proto.obfuscate_auth(payload.password),
                  proto.obfuscate_auth(new_password)]
        msg = self.call("Authenticate", detail, timeout=self.timeout)
        info = msg.detail if isinstance(msg.detail, dict) else {}
        reason = info.get("AuthErrorReason", "Unknown")
        if reason not in ("Unknown", None, ""):
            self.close()
            raise AuthError(reason)

        self._password = new_password     # 重连要用同一个，不能重新随机
        # 先打一次"活跃"心跳，把 idle gate 打开，否则第一次读色会拿到空 detail。
        self.heartbeat(active=active_heartbeat)
        if active_heartbeat:
            self._beat = threading.Thread(target=self._beat_loop, daemon=True)
            self._beat.start()
        return info

    @property
    def new_password(self) -> str:
        """这次握手换来的会话密码。重连必须原样重发。"""
        return self._password

    def close(self) -> None:
        self._alive = False
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        with self._cv:
            self._cv.notify_all()

    # ---------------------------------------------------------------- 收发

    def _next_serial(self) -> int:
        with self._lock:
            self._serial += 1
            return self._serial

    def call(self, command: str, detail=None, timeout: float | None = None) -> proto.Msg:
        if self._sock is None:
            raise ClientError("还没连上")
        with self._lock:
            self._serial += 1
            serial = self._serial
            self._expected.add(serial)      # 先登记再发，避免应答比登记还快
        frame = proto.build_message(command, serial, detail)
        started = time.perf_counter()
        try:
            self._sock.sendall(frame)
        except OSError as exc:
            with self._lock:
                self._expected.discard(serial)
            raise ClientError("发送 %s 失败：%s" % (command, exc)) from None
        self.sent += 1

        deadline = time.monotonic() + (timeout or self.timeout)
        with self._cv:
            while serial not in self._pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    with self._lock:
                        self._expected.discard(serial)
                    raise ClientError("%s 超时（serial=%d）" % (command, serial))
                self._cv.wait(remaining)
            msg = self._pending.pop(serial)
        self.latency.add((time.perf_counter() - started) * 1000.0)
        if msg.type == proto.TYPE_ERROR:
            raise ClientError("%s 返回错误：%s" % (command, msg.detail))
        return msg

    def _read_loop(self) -> None:
        while self._alive and self._sock is not None:
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            self._buf += chunk
            msgs, self._buf = proto.drain_messages(self._buf)
            for msg in msgs:
                self.received += 1
                with self._cv:
                    expected = msg.serial in self._expected
                    if expected:
                        self._expected.discard(msg.serial)
                        self._pending[msg.serial] = msg
                        self._cv.notify_all()
                if not expected:
                    # 服务端主动推的（心跳带出来的状态更新），不是任何一次调用
                    # 的应答 —— 交给上层，绝不混进 _pending。
                    self.stray += 1
                    if self.on_push:
                        try:
                            self.on_push(msg)
                        except Exception:
                            pass
        self._alive = False
        with self._cv:
            self._cv.notify_all()

    def _beat_loop(self) -> None:
        while self._alive:
            time.sleep(HEARTBEAT_SECONDS)
            if not self._alive:
                break
            try:
                self.heartbeat(active=True)
            except ClientError:
                break

    def heartbeat(self, active: bool = True, timeout: float | None = None) -> proto.Msg:
        detail = {"IdleTimerResetRequested": True} if active else {}
        return self.call("TellHeartbeat", detail, timeout=timeout)

    # ---------------------------------------------------------------- 颜色

    def read_color(self, *, force: bool = True, timeout: float | None = None) -> ColorState:
        """读当前颜色。

        ``force=True`` 时先发一个故意过期的状态。CSP 会拿它和现实做 diff，发现
        不一致就把**全量**颜色发回来；不带这个的话，什么都没变时它可能只回一个
        空对象（PROTOCOL.md 的 stale-state request trick）。
        """
        detail = None
        if force:
            detail = {"IsManipulating": False, "HSVColorMainH": 0, "HSVColorMainS": 0,
                      "HSVColorMainV": 0, "CurrentColorIndex": 0,
                      "ColorSelectionModel": "HSV"}
        msg = self.call("SyncColorCircleUIState", detail, timeout=timeout)
        state = self._to_state(msg.detail if isinstance(msg.detail, dict) else {})
        if state is None and force:
            msg = self.call("SyncColorCircleUIState", None, timeout=timeout)
            state = self._to_state(msg.detail if isinstance(msg.detail, dict) else {})
        if state is None:
            raise ClientError("SyncColorCircleUIState 没有回颜色字段（idle gate 没打开？）")
        return state

    @staticmethod
    def _to_state(d: dict) -> ColorState | None:
        if "HSVColorMainH" not in d or "HSVColorMainS" not in d:
            return None
        main = proto.hsv_from_u32(d["HSVColorMainH"], d["HSVColorMainS"], d["HSVColorMainV"])
        sub = proto.hsv_from_u32(d.get("HSVColorSubH", 0), d.get("HSVColorSubS", 0),
                                 d.get("HSVColorSubV", 0))
        return ColorState(index=int(d.get("CurrentColorIndex", 0)), hsv=main, hsv_sub=sub,
                          is_manipulating=bool(d.get("IsManipulating", False)),
                          brush_size=d.get("CurrentToolBrushSize"),
                          alpha=d.get("CurrentToolAlphaPercent"),
                          raw=d)

    def set_color(self, h: float, s: float, v: float, *, index: int = 0,
                  manipulating: bool = False, timeout: float | None = None) -> proto.Msg:
        u32 = proto.hsv_to_u32(h, s, v)
        detail = {
            "ColorSpaceKind": "HSV",
            "IsColorTransparent": False,
            "HSVColorH": u32[0], "HSVColorS": u32[1], "HSVColorV": u32[2],
            "ColorIndex": index,
        }
        if manipulating:
            detail["IsManipulating"] = True
        return self.call("SetCurrentColor", detail, timeout=timeout)

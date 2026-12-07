"""CSP / 优动漫 Companion Mode 协议。

依据 https://github.com/andyubird/LumaPaletteCSP 的 PROTOCOL.md（实测记录）和
crypto.rs / framing.rs 里的协议常量。这是一个**观察到的**协议，不是官方规范，
所以每个魔数都注明出处，方便以后对不上时判断是 CSP 改了还是我们写错了。

纯函数，不碰网络也不碰进程 —— tests/test_proto.py 全部离线跑。
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import struct
from dataclasses import dataclass

__all__ = [
    "REMOTE_KEY", "AUTH_KEY", "RECONNECT_MARKER",
    "TYPE_CLIENT", "TYPE_SUCCESS", "TYPE_ERROR", "RS", "TERM", "MAX_U32",
    "Payload", "Msg", "ProtocolError",
    "xor_cycle", "decode_qr_url", "encode_qr_url", "obfuscate_auth",
    "make_new_password", "build_message", "drain_messages",
    "hsv_from_u32", "hsv_to_u32", "rgb_from_u32",
]

# ------------------------------------------------------------------ 常量

# QR 载荷的循环 XOR 密钥（7 字节）。PROTOCOL.md 与 crypto.rs 一致。
REMOTE_KEY = bytes([0x74, 0xB2, 0x92, 0x5B, 0x4A, 0x21, 0xDA])

# Authenticate 里两个 token 用的密钥，和上面**不是**同一个。
# PROTOCOL.md 只说了"另一个密钥"，值来自 crypto.rs。
AUTH_KEY = bytes([0xB6, 0xD5, 0x92, 0xC4, 0xA7, 0x83, 0xE1])

# 重连时把 currentAuthToken 换成这个字符串（含尾部 CRLF，41 字节）再 XOR。
RECONNECT_MARKER = b"{{(([[reconnection request marker]]))}}\r\n"

TYPE_CLIENT = 0x01
TYPE_SUCCESS = 0x06
TYPE_ERROR = 0x15
RS = 0x1E      # 字段分隔
TERM = 0x00    # 记录终止

# 颜色分量在线上是 uint32，按 MAX_U32 归一化。
MAX_U32 = 4294967295.0

HEADER = b"$tcp_remote_command_protocol_version=1.0"


class ProtocolError(RuntimeError):
    pass


# ------------------------------------------------------------------ 加解密

def xor_cycle(data: bytes, key: bytes) -> bytes:
    if not key:
        raise ValueError("key 不能为空")
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))


@dataclass(frozen=True)
class Payload:
    ips: tuple[str, ...]
    port: int
    password: str
    generation: str

    @property
    def first_ip(self) -> str:
        return self.ips[0] if self.ips else "127.0.0.1"


def decode_qr_url(url: str) -> Payload:
    """从 `https://companion.clip-studio.com/rc/xx?s=<hex>` 解出四个字段。"""
    from urllib.parse import parse_qs, urlparse
    parsed = urlparse(url.strip())
    qs = parse_qs(parsed.query)
    if "s" not in qs or not qs["s"]:
        raise ProtocolError("URL 里没有 s= 参数：%s" % url[:80])
    s_hex = qs["s"][0]
    try:
        raw = binascii.unhexlify(s_hex)
    except (binascii.Error, ValueError) as exc:
        raise ProtocolError("s 不是合法十六进制：%s" % exc) from None
    plain = xor_cycle(raw, REMOTE_KEY)
    try:
        text = plain.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("解出来不是 UTF-8（密钥或版本不对）：%s" % exc) from None
    parts = text.split("\t")
    if len(parts) < 4:
        raise ProtocolError("应该是 4 个 tab 分隔字段，实际 %d 个：%r" % (len(parts), text))
    try:
        port = int(parts[1])
    except ValueError:
        raise ProtocolError("port 不是数字：%r" % parts[1]) from None
    return Payload(ips=tuple(x for x in parts[0].split(",") if x),
                   port=port, password=parts[2], generation=parts[3])


def encode_qr_url(payload: Payload, host: str = "companion.clip-studio.com",
                  path: str = "/rc/zh-tw") -> str:
    """反向构造，给测试和假服务器用。"""
    plain = "%s\t%d\t%s\t%s" % (",".join(payload.ips), payload.port,
                                payload.password, payload.generation)
    s_hex = binascii.hexlify(xor_cycle(plain.encode("utf-8"), REMOTE_KEY)).decode("ascii")
    return "https://%s%s?s=%s" % (host, path, s_hex)


def obfuscate_auth(password: str) -> str:
    """密码 → Authenticate 用的 token：XOR 后十六进制。"""
    return binascii.hexlify(xor_cycle(password.encode("utf-8"), AUTH_KEY)).decode("ascii")


def make_new_password() -> str:
    """新会话密码：6 字节随机数的 base64（无填充），8 个字符。

    重连时必须原样重发这个值（CSP 会拿它跟自己存的比），所以调用方要持久化。
    """
    return base64.b64encode(os.urandom(6)).decode("ascii").rstrip("=")


# ------------------------------------------------------------------ 帧

@dataclass(frozen=True)
class Msg:
    type: int
    command: str
    serial: int
    detail: object

    @property
    def ok(self) -> bool:
        return self.type == TYPE_SUCCESS


def build_message(command: str, serial: int, detail: str | dict | list | None = None) -> bytes:
    if detail is None or detail == "":
        body = ""
    elif isinstance(detail, str):
        body = detail
    else:
        body = json.dumps(detail, separators=(",", ":"), ensure_ascii=False)
    text = (HEADER + b"\x1e$command=" + command.encode("ascii")
            + b"\x1e$serial=" + str(serial).encode("ascii")
            + b"\x1e$detail=" + body.encode("utf-8") + b"\x1e")
    return bytes([TYPE_CLIENT]) + text + bytes([TERM])


def _parse_record(raw: bytes) -> Msg | None:
    if len(raw) < 10:
        return None
    ptype = raw[0]
    body = raw[1:]
    if body.startswith(b"$tcp_remote_command_protocol_version=1.0"):
        body = body[body.index(RS):]      # 去掉头部字段
    command = ""
    serial = -1
    detail_text = ""
    for part in body.split(bytes([RS])):
        part = part.lstrip(b"$")
        if not part:
            continue
        if b"=" not in part:
            continue
        key, _sep, val = part.partition(b"=")
        try:
            kname = key.decode("ascii")
        except UnicodeDecodeError:
            continue
        if kname == "command":
            command = val.decode("ascii", "replace")
        elif kname == "serial":
            try:
                serial = int(val)
            except ValueError:
                serial = -1
        elif kname == "detail":
            detail_text = val.decode("utf-8", "replace")
    # PROTOCOL.md 的坑：detail 后面还粘着一个 RS 再才是 TERM。
    detail_text = detail_text.rstrip("\x1e\x00")
    detail: object = {}
    if detail_text.strip():
        try:
            detail = json.loads(detail_text)
        except json.JSONDecodeError:
            detail = {"_raw": detail_text}
    return Msg(type=ptype, command=command, serial=serial, detail=detail)


def drain_messages(buf: bytes) -> tuple[list[Msg], bytes]:
    """从缓冲区里取走所有完整记录，返回 (消息, 剩余字节)。

    一次 recv 可能拿到多条拼在一起的记录，也可能只有半条 —— 两种情况都要能处理。
    """
    out: list[Msg] = []
    while True:
        idx = buf.find(bytes([TERM]))
        if idx < 0:
            break
        start = 0
        for j in range(idx - 1, -1, -1):
            if buf[j] in (TYPE_CLIENT, TYPE_SUCCESS, TYPE_ERROR):
                start = j
                break
        candidate = buf[start:idx + 1]
        buf = buf[idx + 1:]
        msg = _parse_record(candidate)
        if msg is not None and msg.command:
            out.append(msg)
    return out, buf


# ------------------------------------------------------------------ 缩放

def hsv_from_u32(h: int, s: int, v: int) -> tuple[float, float, float]:
    """线上是 uint32 归一化到 MAX_U32：H→0..360°，S/V→0..100%。"""
    return (h / MAX_U32 * 360.0, s / MAX_U32 * 100.0, v / MAX_U32 * 100.0)


def hsv_to_u32(h: float, s: float, v: float) -> tuple[int, int, int]:
    h = min(max(h, 0.0), 360.0)
    s = min(max(s, 0.0), 100.0)
    v = min(max(v, 0.0), 100.0)
    return (int(round(h / 360.0 * MAX_U32)),
            int(round(s / 100.0 * MAX_U32)),
            int(round(v / 100.0 * MAX_U32)))


def rgb_from_u32(r: int, g: int, b: int) -> tuple[int, int, int]:
    return (int(round(r / MAX_U32 * 255.0)),
            int(round(g / MAX_U32 * 255.0)),
            int(round(b / MAX_U32 * 255.0)))

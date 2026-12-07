"""不解二维码，直接从进程内存里捞出 Companion payload。

为什么不扫屏 + 解 QR：
  * 这机器上没有可用的 QR 库（无外网、无 pip），自己实现一个 QR 解码器要上千行；
  * 屏幕截图还要处理 DPI 缩放、多显示器、窗口被别的窗口挡住；
  * 而 payload 本来就在 CSP 进程里 —— 它得先有字符串才能生成二维码。

CSP 的 Companion 用的是内嵌浏览器，二维码页面很可能跑在同进程的 CEF/WebView2
渲染进程里，所以扫描范围是**目标进程及其全部子进程**。

找不到时的退路是手动：把手机扫码得到的 URL 直接传给 ``--url``。
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

# 复用加速器仓库（udm-accel）里的 Win32 层：同一套 OpenProcess/ReadProcessMemory/
# VirtualQueryEx，不在这里抄第二份。按顺序找配套仓库（找到含 cspaccel/__init__.py 的那层）：
#   1. 环境变量 CSPACCEL_PATH
#   2. 同级目录 <parent>/udm-accel          —— GitHub 上两个仓库并列 clone 时就是它
#   3. 同级目录 <parent>/udm-accel/refactor —— 本机开发时的旧布局
_ROOT = Path(__file__).resolve().parents[2]
for _cand in (os.environ.get("CSPACCEL_PATH", ""),
              str(_ROOT / "udm-accel"),
              str(_ROOT / "udm-accel" / "refactor")):
    if _cand and (Path(_cand) / "cspaccel" / "__init__.py").is_file():
        if _cand not in sys.path:
            sys.path.insert(0, _cand)
        break

from cspaccel import win32  # noqa: E402

import proto  # noqa: E402

__all__ = ["find_target", "scan_process", "find_payload", "ScanResult"]

CHUNK = 1 << 20                       # 一次读 1 MiB
HOST_NEEDLES = (b"companion.clip-studio.com",
                "companion.clip-studio.com".encode("utf-16-le"))
URL_HEX = re.compile(r"[?&]s=([0-9a-fA-F]{40,})")
# 明文 payload 的退路：ips\tport\tpassword\tG#1:...
PLAIN_TEXT = re.compile(r"([0-9][0-9.,]{6,})\t(\d{1,5})\t([^\t\x00]{1,64})\t(G#[^\t\x00]{1,40})")
GEN_NEEDLES = (b"G#1:", "G#1:".encode("utf-16-le"))

TARGET_NAMES = ("udmpaint", "udpaint", "clipstudiopaint", "cspaint")


class ScanResult:
    def __init__(self):
        self.payload = None
        self.payload_url = None
        self.plaintext = None
        self.scanned_bytes = 0
        self.scanned_pids = []
        self.hits = []
        self.elapsed = 0.0

    def __bool__(self) -> bool:
        return self.payload is not None


def _pid_from_window_title() -> int:
    """进程表被截断时的兜底：按窗口标题反查 pid。

    为什么要排除浏览器：Edge 的标签页标题里出现过 "CLIP STUDIO 官方支持"，
    按标题匹配会把它当成 CSP。所以先排浏览器，再要求完整产品名。
    """
    browser = ("edge", "chrome", "firefox", "opera", "brave", "vivaldi", "iexplore")
    for _h, pid, title in win32.visible_windows():
        t = title.lower()
        if any(b in t for b in browser):
            continue
        if ("优动漫paint" in t or "clip studio paint" in t
                or "クリスタ" in t or "クリップスタジオ" in t):
            return pid
    return 0


def find_target(explicit_pid: int | None = None) -> tuple[int, str]:
    if explicit_pid:
        return explicit_pid, "pid=%d" % explicit_pid
    pid = win32.find_pid()
    if pid:
        return pid, "进程名 + 产品信息"
    pid = _pid_from_window_title()
    if pid:
        return pid, "窗口标题（进程表被截断时的兜底）"
    raise LookupError("没找到运行中的优动漫 / CLIP STUDIO PAINT"
                      "（进程名、产品信息、窗口标题三种都试过了）")


def _window_read(h, addr: int, size: int = 0x800) -> bytes:
    try:
        return win32.read(h, addr, size)
    except win32.Win32Error:
        return b""


def _try_url(blob: bytes) -> str | None:
    """在一段内存窗口里找 ?s=<hex>，ASCII 和 UTF-16 两种形态都试。"""
    text = blob.decode("latin-1", "ignore")
    m = URL_HEX.search(text)
    if m:
        return m.group(1)
    try:
        text16 = blob.decode("utf-16-le", "ignore")
    except Exception:
        text16 = ""
    m = URL_HEX.search(text16)
    if m:
        return m.group(1)
    return None


def _try_plain(blob: bytes) -> str | None:
    for enc in ("utf-8", "utf-16-le"):
        try:
            text = blob.decode(enc, "ignore")
        except Exception:
            continue
        m = PLAIN_TEXT.search(text)
        if m:
            return "%s\t%s\t%s\t%s" % (m.group(1), m.group(2), m.group(3), m.group(4))
    return None


def scan_process(pid: int, result: ScanResult, *, max_bytes: int,
                 deadline: float, verbose: bool = False) -> bool:
    """扫一个进程。命中就填进 result 并返回 True。"""
    try:
        handle = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error:
        return False
    result.scanned_pids.append(pid)
    spent = 0
    with handle as h:
        for base, size in win32.regions(h):
            if spent >= max_bytes or time.monotonic() > deadline or result:
                break
            off = 0
            while off < size:
                n = min(CHUNK, size - off)
                try:
                    chunk = win32.read(h, base + off, n)
                except win32.Win32Error:
                    break
                spent += n
                result.scanned_bytes += n

                for needle in HOST_NEEDLES:
                    idx = chunk.find(needle)
                    if idx < 0:
                        continue
                    abs_addr = base + off + idx
                    window = _window_read(h, max(base, abs_addr - 0x100))
                    hexblob = _try_url(window)
                    if not hexblob:
                        continue
                    try:
                        p = proto.decode_qr_url("https://x/rc/?s=" + hexblob)
                    except proto.ProtocolError:
                        continue
                    result.payload = p
                    result.payload_url = "https://companion.clip-studio.com/rc/?s=" + hexblob
                    result.hits.append(("url", pid, abs_addr))
                    return True

                if result.payload is None:
                    for needle in GEN_NEEDLES:
                        idx = chunk.find(needle)
                        if idx < 0:
                            continue
                        abs_addr = base + off + idx
                        window = _window_read(h, max(base, abs_addr - 0x200))
                        plain = _try_plain(window)
                        if not plain:
                            continue
                        parts = plain.split("\t")
                        try:
                            p = proto.Payload(ips=tuple(parts[0].split(",")),
                                              port=int(parts[1]),
                                              password=parts[2],
                                              generation=parts[3])
                        except (ValueError, IndexError):
                            continue
                        result.payload = p
                        result.plaintext = plain
                        result.hits.append(("plain", pid, abs_addr))
                        return True
                off += n
                if verbose and spent // (64 << 20) != (spent - n) // (64 << 20):
                    print("    已扫 %d MiB" % (spent // (1 << 20)), end="\r")
    return False


def find_payload(*, pid: int | None = None, max_mb: int = 2048,
                 seconds: float = 20.0, verbose: bool = True) -> ScanResult:
    result = ScanResult()
    started = time.monotonic()
    deadline = started + seconds
    root, how = find_target(pid)
    try:
        procs = win32.descendants(root)
    except win32.Win32Error:
        procs = [(root, "")]
    if verbose:
        print("目标 %s（%s），连同子进程共 %d 个" % (root, how, len(procs)))
    budget = max_mb * 1024 * 1024
    for p, name in procs:
        if result or time.monotonic() > deadline:
            break
        if verbose:
            print("  扫 pid %-6d %s" % (p, name or ""))
        scan_process(p, result, max_bytes=budget, deadline=deadline, verbose=verbose)
    result.elapsed = time.monotonic() - started
    return result

"""在进程内存里定位"当前颜色"。

做法：给一个特征明显的颜色，把它可能的几种存储形态都算出来，在目标进程里
找**连续三个分量**。命中越少，后面越好办；命中为零说明我们猜的编码不对，
要换形态再来。

为什么不是暴力扫 float：2~4 GB 的进程逐字节按 float 解释在 Python 里跑不动。
这里只做精确字节匹配 —— 整数编码本来就没有误差，浮点只用能精确表示的整数
形态（123.0 这种）。

用法：
    python findcolor.py --h 123 --s 45 --v 67 [--pid N]
"""
from __future__ import annotations

import argparse
import struct
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import memscan  # noqa: E402
from cspaccel import win32  # noqa: E402

CHUNK = 1 << 20


def hsv_to_rgb_bytes(h: float, s: float, v: float) -> tuple[int, int, int]:
    s /= 100.0
    v /= 100.0
    c = v * s
    hp = (h % 360.0) / 60.0
    x = c * (1 - abs(hp % 2 - 1))
    m = v - c
    i = int(hp) % 6
    r, g, b = [(c, x, 0), (x, c, 0), (0, c, x), (0, x, c), (x, 0, c), (c, 0, x)][i]
    return (int(round((r + m) * 255)), int(round((g + m) * 255)), int(round((b + m) * 255)))


def candidates(h: float, s: float, v: float) -> list[tuple[str, bytes]]:
    """同一颜色的各种可能存储形态。每项 = (名字, 连续三分的字节)。"""
    out: list[tuple[str, bytes]] = []
    maxu32 = 4294967295.0
    r, g, b = hsv_to_rgb_bytes(h, s, v)

    # 字节三元组（0..255）
    hb = int(round(h / 360.0 * 255)); sb = int(round(s / 100.0 * 255)); vb = int(round(v / 100.0 * 255))
    out.append(("hsv_u8", bytes([hb, sb, vb])))
    out.append(("rgb_u8", bytes([r, g, b])))
    out.append(("bgr_u8", bytes([b, g, r])))
    # 字节三元组，向下取整的另一套
    hb2 = int(h / 360.0 * 255); sb2 = int(s / 100.0 * 255); vb2 = int(v / 100.0 * 255)
    if (hb2, sb2, vb2) != (hb, sb, vb):
        out.append(("hsv_u8_floor", bytes([hb2, sb2, vb2])))

    # 32 位整数（0..360 / 0..100）
    out.append(("hsv_i32_deg", struct.pack("<3i", int(h), int(s), int(v))))
    # 32 位浮点（0..360 / 0..100）
    out.append(("hsv_f32_deg", struct.pack("<3f", float(int(h)), float(int(s)), float(int(v)))))
    # 32 位浮点（0..1）
    out.append(("hsv_f32_unit", struct.pack("<3f", h / 360.0, s / 100.0, v / 100.0)))
    # 协议用的 uint32 归一化：CSP 内部很可能也是这套
    out.append(("hsv_u32_scaled", struct.pack("<3I",
               int(round(h / 360.0 * maxu32)),
               int(round(s / 100.0 * maxu32)),
               int(round(v / 100.0 * maxu32)))))
    # 16 位
    out.append(("hsv_u16", struct.pack("<3H",
               int(round(h / 360.0 * 65535)),
               int(round(s / 100.0 * 65535)),
               int(round(v / 100.0 * 65535)))))
    return out


def scan(pid: int, pats: list[tuple[str, bytes]], max_mb: int = 4096) -> dict[str, list[int]]:
    hits: dict[str, list[int]] = {name: [] for name, _p in pats}
    budget = max_mb * 1024 * 1024
    spent = 0
    started = time.monotonic()
    try:
        handle = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit(
            "打开进程失败：%s\n"
            "\n"
            "两种可能：\n"
            "  1. 优动漫以管理员身份运行 —— 这个脚本也要右键「以管理员身份运行」\n"
            "  2. 当前是低权限/沙箱环境（Low Integrity）—— Windows 不允许低完整性\n"
            "     进程读取中完整性进程的内存，这是强制策略，没有绕法\n"
            % exc)
    with handle as h:
        for base, size in win32.regions(h):
            if spent >= budget:
                break
            off = 0
            while off < size:
                n = min(CHUNK, size - off)
                try:
                    chunk = win32.read(h, base + off, n)
                except win32.Win32Error:
                    break
                spent += n
                for name, pat in pats:
                    start = 0
                    while True:
                        i = chunk.find(pat, start)
                        if i < 0:
                            break
                        hits[name].append(base + off + i)
                        start = i + 1
                        if len(hits[name]) > 400:
                            break
                off += n
    print("扫了 %.0f MiB，用时 %.1f 秒" % (spent / 1048576.0, time.monotonic() - started))
    return hits


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=float, required=True)
    ap.add_argument("--s", type=float, required=True)
    ap.add_argument("--v", type=float, required=True)
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
    args = ap.parse_args(argv)

    try:
        pid, how = memscan.find_target(args.pid)
    except LookupError as exc:
        print(exc)
        return 2
    try:
        mod = win32.module_of(pid)
        exe = mod.path
    except win32.Win32Error:
        exe = "（读不到模块路径 —— 权限不够，下面会说明）"
    print("目标 pid=%d  %s  [来源：%s]" % (pid, exe, how))
    print("颜色 H=%.0f S=%.0f V=%.0f  →  RGB %s" % (args.h, args.s, args.v,
                                                  hsv_to_rgb_bytes(args.h, args.s, args.v)))
    pats = candidates(args.h, args.s, args.v)
    print()
    print("候选编码 %d 种：" % len(pats))
    for name, p in pats:
        print("  %-14s %s" % (name, p.hex()))
    print()
    hits = scan(pid, pats, args.max_mb)
    print()
    total = 0
    for name, addrs in hits.items():
        total += len(addrs)
        if not addrs:
            continue
        print("%-14s %d 处" % (name, len(addrs)))
        for a in addrs[:12]:
            print("    %#x" % a)
        if len(addrs) > 12:
            print("    … 还有 %d 处" % (len(addrs) - 12))
    print()
    print("合计 %d 处命中" % total)
    if total == 0:
        print("一处都没有 —— 说明存储编码不在这 %d 种里，要换形态再试。" % len(pats))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

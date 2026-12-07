"""HSV 全标度扫描：把同一个颜色的各种 HSV 标度一次性找全。

之前只测过 (H/360, S/100, V/100) 这一种 float32。漏掉的至少还有：
  · 角度制浮点      (H, S, V)          H 0~360, S/V 0~100
  · 归一化 0~255    (H/360*255, ...)
  · 归一化 0~65535
  · float64 版本
  · 整数版本        int32 / int16 / 0~255 字节

浮点不能直接精确 find（软件存的值和算出来的差最后几位），所以用"高 2 字节前缀
粗筛 + 数值校验"：float32 的高 2 字节决定它落在很窄的数值区间里。
"""
from __future__ import annotations

import math
import struct
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import multienc as M  # noqa: E402
from cspaccel import win32  # noqa: E402

# (名字, 三个期望值的换算器, 三个容差, 单元素字节宽度)
SCALINGS = [
    ("hsv_unit_f32", lambda h, s, v: (h / 360.0, s / 100.0, v / 100.0),
     (0.010, 0.012, 0.012), 4),
    ("hsv_deg_f32", lambda h, s, v: (h, s, v),
     (2.0, 1.2, 1.2), 4),
    ("hsv_b255_f32", lambda h, s, v: (h / 360.0 * 255.0, s / 100.0 * 255.0, v / 100.0 * 255.0),
     (2.5, 3.0, 3.0), 4),
    ("hsv_b65535_f32", lambda h, s, v: (h / 360.0 * 65535.0, s / 100.0 * 65535.0,
                                        v / 100.0 * 65535.0),
     (640.0, 780.0, 780.0), 4),
    ("hsv_unit_f64", lambda h, s, v: (h / 360.0, s / 100.0, v / 100.0),
     (0.010, 0.012, 0.012), 8),
    ("hsv_deg_f64", lambda h, s, v: (h, s, v), (2.0, 1.2, 1.2), 8),
]


RED = {
    "hsv_unit_f32": struct.pack("<3f", 0.0, 1.0, 1.0),
    "hsv_deg_f32": struct.pack("<3f", 0.0, 100.0, 100.0),
    "hsv_b255_f32": struct.pack("<3f", 0.0, 255.0, 255.0),
    "hsv_b65535_f32": struct.pack("<3f", 0.0, 65535.0, 65535.0),
    "hsv_unit_f64": struct.pack("<3d", 0.0, 1.0, 1.0),
    "hsv_deg_f64": struct.pack("<3d", 0.0, 100.0, 100.0),
}


def _prefixes(center: float, tol: float, width: int) -> list[bytes]:
    """把数值区间映射成几个 f32/f64 的高 2 字节前缀。"""
    fmt = "<f" if width == 4 else "<d"
    out = []
    for k in range(65):
        val = center - tol + (2 * tol) * k / 64
        if width == 4:
            if abs(val) > 1e30:
                continue
            pat = struct.pack(fmt, val)[2:4]
        else:
            pat = struct.pack(fmt, val)[6:8]
        if pat not in out:
            out.append(pat)
    return out


def find_triple(pid: int, expect, tol, width: int, max_mb: int, label: str,
                limit: int = 400):
    """返回 (hits, spent, overflow)。

    搜索锚点选**绝对值最大**的那个分量，而不是固定用第一个 —— 否则颜色是纯白
    (0,0,1) 这类退化值时，锚点是 0.0，而这个值在内存里到处都是（所有零填充、
    所有小整数），会把整次扫描拖死。
    """
    fmt = "<3f" if width == 4 else "<3d"
    anchor = max(range(3), key=lambda i: abs(expect[i]))
    pats = _prefixes(expect[anchor], tol[anchor], width)
    tri = 3 * width
    leading = width - 2                 # 前缀在单个元素里的偏移
    out = []
    overflow = False
    spent = 0
    try:
        h = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)
    with h:
        for buf_base, chunk in M.iter_buffers(h, max_mb * 1024 * 1024):
            spent += len(chunk)
            n = len(chunk)
            for pat in pats:
                start = 0
                while True:
                    i = chunk.find(pat, start)
                    if i < 0:
                        break
                    start = i + 1
                    j = i - leading - anchor * width     # 三元组起点
                    if j < 0 or j + tri > n:
                        continue
                    if (buf_base + j) & (width - 1):
                        continue
                    try:
                        vals = struct.unpack_from(fmt, chunk, j)
                    except struct.error:
                        continue
                    ok = True
                    for t in range(3):
                        if not math.isfinite(vals[t]) or abs(vals[t] - expect[t]) > tol[t]:
                            ok = False
                            break
                    if not ok:
                        continue
                    if len(out) >= limit:
                        overflow = True
                        return out, spent, overflow
                    out.append((buf_base + j, vals, label))
    return out, spent, overflow


def sweep(pid: int, hh: float, ss: float, vv: float, max_mb: int):
    print("当前色 H=%.2f S=%.2f V=%.2f，扫 %d 种 HSV 标度"
          % (hh, ss, vv, len(SCALINGS)))
    if ss < 3.0 or vv < 3.0 or ss > 97.0 or vv > 97.0:
        print("  !! 这个颜色接近纯白/纯黑/纯灰，HSV 会退化（分量是 0 或 1），")
        print("     搜索会在整片零填充内存里爆炸。建议先设一个中等饱和/亮度的颜色。")
    allhits = []
    total = 0
    t0 = time.monotonic()
    bad = []
    for name, conv, tol, width in SCALINGS:
        exp = conv(hh, ss, vv)
        hits, spent, overflow = find_triple(pid, exp, tol, width, max_mb, name)
        total = max(total, spent)
        if overflow:
            print("  %-16s >400 处（太多，跳过，不写入）" % name)
            bad.append(name)
            continue
        if hits:
            print("  %-16s %d 处" % (name, len(hits)))
            for addr, vals, lab in hits[:8]:
                print("      %#014x  %.5f, %.5f, %.5f" % (addr, vals[0], vals[1], vals[2]))
            if len(hits) > 8:
                print("      … 另有 %d 处" % (len(hits) - 8))
        else:
            print("  %-16s 0" % name)
        allhits += hits
    print("  （扫了 %.0f MiB，%.1f 秒）" % (total / 1048576.0, time.monotonic() - t0))
    if bad:
        print("  跳过的标度：%s" % ", ".join(bad))
    return allhits

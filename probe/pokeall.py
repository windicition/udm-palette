"""把当前颜色的**所有结构化编码**一次性全部改掉。

背景：前面每次只写一种编码，界面都不动。但"写了没反应"也可能是别处还有一份
我们没写到的副本在生效。所以这次把同一个颜色的所有可能存储形态一起改写：

  HSV   : unit/角度制/0-255/0-65535 × float32/float64，外加 int32、uint16
  HSL   : unit（含 S/L 交换顺序）、角度制
  RGB   : 三整数(int32)、BGR 三整数、RGBA 四整数、float 0~1、float 0~255
  打包   : 0x00RRGGBB、0xAARRGGBB
  Lab   : 三个 float

不写"字节三元组"（RGB/BGR/RGBA 的 8 位形态）—— 那种表示在图像缓冲区里有一万多
处，写进去只会把画布画花，没有诊断价值。

每种编码最多写 200 处，超过就跳过并报告（说明该编码到处都是，不可能是状态字段）。
写完强制窗口重绘，然后你看界面变不变。
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as w
import math
import struct
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import hsvsweep as HS  # noqa: E402
import multienc as M  # noqa: E402
import memscan  # noqa: E402
from cspaccel import win32  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(w.RECT)]
user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(w.DWORD)]
user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
WNDENUMPROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, w.LPARAM]

CAP = 200


def geo(h, s, v):
    """把一个颜色换算成各种表示需要的分量。"""
    rf, gf, bf = M.hsv_to_rgb_f(h, s, v)
    hl, sl, ll = M.rgb_f_to_hsl(rf, gf, bf)
    L, A, B = M.rgb_f_to_lab(rf, gf, bf)
    ri, gi, bi = (max(0, min(255, int(round(x * 255)))) for x in (rf, gf, bf))
    return dict(rf=rf, gf=gf, bf=bf, hl=hl, sl=sl, ll=ll,
                L=L, A=A, B=B, ri=ri, gi=gi, bi=bi)


# (标签, 结构格式, 取三个分量的函数, 浮点容差)
TRIPLES = [
    ("hsv_unit_f32", "<3f", lambda g, h, s, v: (h / 360.0, s / 100.0, v / 100.0),
     (0.010, 0.012, 0.012)),
    ("hsv_deg_f32", "<3f", lambda g, h, s, v: (h, s, v), (2.0, 1.2, 1.2)),
    ("hsv_b255_f32", "<3f",
     lambda g, h, s, v: (h / 360 * 255, s / 100 * 255, v / 100 * 255), (2.5, 3.0, 3.0)),
    ("hsv_b65535_f32", "<3f",
     lambda g, h, s, v: (h / 360 * 65535, s / 100 * 65535, v / 100 * 65535),
     (640.0, 780.0, 780.0)),
    ("hsv_unit_f64", "<3d", lambda g, h, s, v: (h / 360.0, s / 100.0, v / 100.0),
     (0.010, 0.012, 0.012)),
    ("hsv_deg_f64", "<3d", lambda g, h, s, v: (h, s, v), (2.0, 1.2, 1.2)),
    ("hsl_unit_f32", "<3f", lambda g, h, s, v: (g["hl"] / 360.0, g["sl"], g["ll"]),
     (0.010, 0.012, 0.012)),
    ("hls_unit_f32", "<3f", lambda g, h, s, v: (g["hl"] / 360.0, g["ll"], g["sl"]),
     (0.010, 0.012, 0.012)),
    ("hsl_deg_f32", "<3f",
     lambda g, h, s, v: (g["hl"], g["sl"] * 100, g["ll"] * 100), (2.0, 1.2, 1.2)),
    ("rgb_unit_f32", "<3f", lambda g, h, s, v: (g["rf"], g["gf"], g["bf"]),
     (3.0 / 255, 3.0 / 255, 3.0 / 255)),
    ("rgb_255_f32", "<3f",
     lambda g, h, s, v: (g["rf"] * 255, g["gf"] * 255, g["bf"] * 255), (3.0, 3.0, 3.0)),
    ("lab_f32", "<3f", lambda g, h, s, v: (g["L"], g["A"], g["B"]), (1.5, 1.5, 1.5)),
    ("rgb_i32", "<3i", lambda g, h, s, v: (g["ri"], g["gi"], g["bi"]), (0, 0, 0)),
    ("bgr_i32", "<3i", lambda g, h, s, v: (g["bi"], g["gi"], g["ri"]), (0, 0, 0)),
    ("hsv_i32_deg", "<3i", lambda g, h, s, v: (int(h), int(s), int(v)), (0, 0, 0)),
    ("hsv_u16", "<3H",
     lambda g, h, s, v: (int(h / 360 * 65535), int(s / 100 * 65535), int(v / 100 * 65535)),
     (0, 0, 0)),
]

PACKED = [
    ("packed_00rgb", lambda g: (g["ri"] << 16) | (g["gi"] << 8) | g["bi"]),
    ("packed_argb", lambda g: (255 << 24) | (g["ri"] << 16) | (g["gi"] << 8) | g["bi"]),
    ("packed_bgr", lambda g: (g["bi"] << 16) | (g["gi"] << 8) | g["ri"]),
]

STRUCTURED = {"<3f", "<3d"}


def find_window(pid: int):
    best = [0, 0]

    def cb(hwnd, _lp):
        p = w.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and user32.IsWindowVisible(hwnd):
            r = w.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            a = (r.right - r.left) * (r.bottom - r.top)
            if a > best[1]:
                best[0] = hwnd
                best[1] = a
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return best[0]


def search(pid: int, triple_specs, packed_specs, max_mb: int):
    """返回 {label: [(addr, fmt)]}，以及跳过记录。"""
    found: dict[str, list[int]] = {}
    skipped: list[str] = []

    # 先算好所有目标模式
    g_cur = geo(*CUR)
    exact: list[tuple[str, str, bytes]] = []      # (label, fmt, pattern)
    for label, fmt, conv, tol in triple_specs:
        if fmt in STRUCTURED:
            continue
        pat = struct.pack(fmt, *conv(g_cur, *CUR))
        exact.append((label, fmt, pat))
    for label, fn in packed_specs:
        exact.append((label, "<I", struct.pack("<I", fn(g_cur))))

    float_specs = []
    for label, fmt, conv, tol in triple_specs:
        if fmt not in STRUCTURED:
            continue
        exp = conv(geo(*CUR), *CUR)
        width = 4 if fmt == "<3f" else 8
        anchor = max(range(3), key=lambda i: abs(exp[i]))
        pats = HS._prefixes(exp[anchor], tol[anchor], width)
        float_specs.append((label, fmt, exp, tol, width, anchor, pats))

    spent = 0
    t0 = time.monotonic()
    try:
        h = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)

    over = set()
    with h:
        for buf_base, chunk in M.iter_buffers(h, max_mb * 1024 * 1024):
            spent += len(chunk)
            n = len(chunk)
            for label, fmt, pat in exact:
                start = 0
                while True:
                    i = chunk.find(pat, start)
                    if i < 0:
                        break
                    start = i + 1
                    lst = found.setdefault(label, [])
                    if len(lst) < CAP:
                        lst.append((buf_base + i, fmt))
                    elif label not in over:
                        over.add(label)
                        skipped.append(label)
            for label, fmt, exp, tol, width, anchor, pats in float_specs:
                if label in over:
                    continue
                tri = 3 * width
                lead = width - 2
                for pat in pats:
                    start = 0
                    while True:
                        i = chunk.find(pat, start)
                        if i < 0:
                            break
                        start = i + 1
                        j = i - lead - anchor * width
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
                            if not math.isfinite(vals[t]) or abs(vals[t] - exp[t]) > tol[t]:
                                ok = False
                                break
                        if not ok:
                            continue
                        lst = found.setdefault(label, [])
                        if len(lst) < CAP:
                            lst.append((buf_base + j, fmt))
                        elif label not in over:
                            over.add(label)
                            skipped.append(label)
                        if label in over:
                            break
                    if label in over:
                        break
    print("扫了 %.0f MiB，%.1f 秒" % (spent / 1048576.0, time.monotonic() - t0))
    for lbl in over:
        found.pop(lbl, None)
    return found, skipped


CUR = (0.0, 0.0, 0.0)


def main(argv=None) -> int:
    global CUR
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=float, required=True)
    ap.add_argument("--s", type=float, required=True)
    ap.add_argument("--v", type=float, required=True)
    ap.add_argument("--target", nargs=3, type=float, metavar=("H", "S", "V"),
                    default=[0.0, 100.0, 100.0], help="目标色，默认纯红")
    ap.add_argument("--rainbow", action="store_true",
                    help="给每个可写地址分配一种不同颜色，一次重绘就能定位是哪一处")
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
    ap.add_argument("--resize", action="store_true")
    ap.add_argument("--log", default="")
    args = ap.parse_args(argv)

    if args.log:
        class _Tee:
            def __init__(self, *sct):
                self.s = sct

            def write(self, x):
                for st in self.s:
                    try:
                        st.write(x)
                        st.flush()
                    except Exception:
                        pass
                return len(x)

            def flush(self):
                for st in self.s:
                    try:
                        st.flush()
                    except Exception:
                        pass

        sys.stdout = _Tee(sys.stdout, open(args.log, "w", encoding="utf-8"))

    CUR = (args.h, args.s, args.v)
    TGT = tuple(args.target)

    try:
        pid, how = memscan.find_target(args.pid)
    except LookupError as exc:
        print(exc)
        return 2
    print("目标 pid=%d（%s）" % (pid, how))
    hwnd = find_window(pid)
    r0 = w.RECT()
    if hwnd:
        user32.GetWindowRect(hwnd, ctypes.byref(r0))
        if r0.left <= -10000 or (r0.right - r0.left) < 200:
            print("窗口最小化，还原……")
            user32.ShowWindow(hwnd, 9)
            time.sleep(0.9)
    print()

    if args.s < 3 or args.v < 3 or args.s > 97 or args.v > 97:
        print("!! 颜色接近纯白/纯黑/纯灰，H/S 会退化，搜索可能爆。建议换中等饱和度颜色。")
        print()

    print("当前色 H=%.2f S=%.2f V=%.2f   目标色 H=%.0f S=%.0f V=%.0f"
          % (CUR + TGT))
    print()
    g = geo(*CUR)
    print("当前色换算：RGB8 (%d,%d,%d)  HSL(%.1f,%.3f,%.3f)  Lab(%.2f,%.2f,%.2f)"
          % (g["ri"], g["gi"], g["bi"], g["hl"], g["sl"], g["ll"], g["L"], g["A"], g["B"]))
    print()

    found, skipped = search(pid, TRIPLES, PACKED, args.max_mb)
    print()
    total = 0
    for label, _fmt, _conv, _tol in TRIPLES:
        addrs = found.get(label, [])
        total += len(addrs)
        print("  %-18s %4d 处" % (label, len(addrs)))
    for label, _fn in PACKED:
        addrs = found.get(label, [])
        total += len(addrs)
        print("  %-18s %4d 处" % (label, len(addrs)))
    print("  合计 %d 处" % total)
    if skipped:
        print("  跳过（超过 %d 处，不可能是状态字段）：%s" % (CAP, ", ".join(sorted(set(skipped)))))
    print()
    if not total:
        print("一处都没找到。")
        return 1

    tg = geo(*TGT)
    if args.rainbow:
        PALETTE = [("红", (0, 100, 100)), ("绿", (120, 100, 100)),
                   ("蓝", (240, 100, 100)), ("黄", (60, 100, 100)),
                   ("品红", (300, 100, 100)), ("青", (180, 100, 100)),
                   ("橙", (30, 100, 100)), ("紫", (270, 100, 100))]
        print("彩虹模式：每个可写地址分配一种颜色")
        print()
        try:
            wh = win32.open_process(pid, win32.PROCESS_READ | win32.PROCESS_WRITE)
        except win32.Win32Error as exc:
            raise SystemExit("打开进程（写）失败：%s" % exc)
        used = 0
        table = []
        with wh as hh:
            for label, fmt, conv, _tol in TRIPLES:
                for addr, _f in found.get(label, []):
                    if used >= len(PALETTE):
                        break
                    cn, col = PALETTE[used]
                    g2 = geo(*col)
                    payload = struct.pack(fmt, *conv(g2, *col))
                    try:
                        win32.write(hh, addr, payload)
                        table.append((cn, addr, label))
                        used += 1
                    except win32.Win32Error:
                        pass
            for label, fn in PACKED:
                for addr, _f in found.get(label, []):
                    if used >= len(PALETTE):
                        break
                    cn, col = PALETTE[used]
                    g2 = geo(*col)
                    try:
                        win32.write(hh, addr, struct.pack("<I", fn(g2)))
                        table.append((cn, addr, label))
                        used += 1
                    except win32.Win32Error:
                        pass
        print("按顺序分配（只列出写入成功的）：")
        for cn, addr, label in table:
            print("   %s  %#014x  %s" % (cn, addr, label))
        print()
        if args.resize and hwnd:
            user32.GetWindowRect(hwnd, ctypes.byref(r0))
            width = r0.right - r0.left
            height = r0.bottom - r0.top
            user32.SetWindowPos(hwnd, None, r0.left, r0.top, width + 2, height, 0x0004)
            time.sleep(0.4)
            user32.SetWindowPos(hwnd, None, r0.left, r0.top, width, height, 0x0004)
            time.sleep(1.0)
            print("已强制重绘。")
        print()
        print("== 看优动漫：颜色变成上面哪一种？==")
        return 0

    print("写入目标色……")
    ok = 0
    fail = 0
    try:
        wh = win32.open_process(pid, win32.PROCESS_READ | win32.PROCESS_WRITE)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程（写）失败：%s" % exc)
    with wh as hh:
        for label, fmt, conv, _tol in TRIPLES:
            if fmt in STRUCTURED:
                payload = struct.pack(fmt, *conv(tg, *TGT))
            else:
                payload = struct.pack(fmt, *conv(tg, *TGT))
            for addr, _f in found.get(label, []):
                try:
                    win32.write(hh, addr, payload)
                    ok += 1
                except win32.Win32Error:
                    fail += 1
        for label, fn in PACKED:
            payload = struct.pack("<I", fn(tg))
            for addr, _f in found.get(label, []):
                try:
                    win32.write(hh, addr, payload)
                    ok += 1
                except win32.Win32Error:
                    fail += 1
    print("写入 %d 处成功，%d 处失败" % (ok, fail))
    print()

    if args.resize and hwnd:
        user32.GetWindowRect(hwnd, ctypes.byref(r0))
        width = r0.right - r0.left
        height = r0.bottom - r0.top
        print("强制重绘：宽度 %d -> %d -> %d" % (width, width + 2, width))
        user32.SetWindowPos(hwnd, None, r0.left, r0.top, width + 2, height, 0x0004)
        time.sleep(0.4)
        user32.SetWindowPos(hwnd, None, r0.left, r0.top, width, height, 0x0004)
        time.sleep(1.0)

    print()
    print("== 现在看优动漫：颜色变红了吗？==")
    return 0


if __name__ == "__main__":
    sys.exit(main())

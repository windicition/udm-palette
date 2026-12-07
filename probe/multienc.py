"""多编码扫描 v2：找"同一个颜色在内存里存成什么样"。

v1 的两个坑，这版都修了
-----------------------
1. **覆盖不全**：v1 读一块 64 MiB 失败就直接放弃整个内存区，实测只扫到 1171 MiB
   （实际可读约 1969 MiB），等于丢掉了 40% 的进程空间 —— 颜色很可能就在被丢掉的那段里。
   这版按 8 MiB 读，失败就退到 64 KiB 再读，只丢掉真正读不到的那 64 KiB。
2. **证据重复计数**：同一串 `30 5f 1e 00` 会同时满足 `bgr_u8` 和 `packed_u32_00rgb`
   （同一段字节的两种解释），v1 把它当成两条独立证据。这版要求"两条证据来自
   **互不相交**的编码类别"。

输出分两段
----------
A. 同一块里有 ≥2 处互不重叠、类别不相交的证据 —— 强候选。
B. 只有一处证据，但那个编码本身很"结构化"（HSV/Lab/浮点/打包/ASCII 十六进制）——
   三字节图案在随机数据里满地都是，浮点三元组和 `#1e5e31` 这种字符串不会。
   B 段是给"只存一种形态"的情况兜底的：这类命中数量很少，可以直接进写测试。

用法：
    python -m probe.multienc --h 138 --s 68 --v 37
"""
from __future__ import annotations

import argparse
import math
import struct
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import memscan  # noqa: E402
from cspaccel import win32  # noqa: E402

BIG = 1 << 23            # 8 MiB
SMALL = 1 << 16          # 64 KiB
BLOCK = 64
MAXU32 = 4294967295.0


# ---------------------------------------------------------------- 颜色换算

def hsv_to_rgb_f(h: float, s: float, v: float) -> tuple[float, float, float]:
    s /= 100.0
    v /= 100.0
    c = v * s
    hp = (h % 360.0) / 60.0
    x = c * (1 - abs(hp % 2 - 1))
    m = v - c
    i = int(hp) % 6
    r, g, b = [(c, x, 0), (x, c, 0), (0, c, x), (0, x, c), (x, 0, c), (c, 0, x)][i]
    return (r + m, g + m, b + m)


def rgb_f_to_hsl(r: float, g: float, b: float):
    mx, mn = max(r, g, b), min(r, g, b)
    l = (mx + mn) / 2
    if mx == mn:
        return 0.0, 0.0, l
    d = mx - mn
    s = d / (2 - mx - mn) if l > 0.5 else d / (mx + mn)
    if mx == r:
        hh = ((g - b) / d) % 6
    elif mx == g:
        hh = (b - r) / d + 2
    else:
        hh = (r - g) / d + 4
    return hh * 60.0, s, l


def rgb_f_to_lab(r: float, g: float, b: float) -> tuple[float, float, float]:
    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    rl, gl, bl = lin(r), lin(g), lin(b)
    x = rl * 0.4124564 + gl * 0.3575761 + bl * 0.1804375
    y = rl * 0.2126729 + gl * 0.7151522 + bl * 0.0721750
    z = rl * 0.0193339 + gl * 0.1191920 + bl * 0.9503041
    x /= 0.95047
    z /= 1.08883

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 0.008856 else (7.787 * t + 16 / 116)

    fx, fy, fz = f(x), f(y), f(z)
    return (116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz))


def f32(x: float) -> bytes:
    return struct.pack("<f", x)


CATEGORY = {
    "rgb_u8": "rgb8", "bgr_u8": "rgb8", "rgba_u8": "rgb8",
    "bgra_u8": "rgb8", "argb_u8": "rgb8", "abgr_u8": "rgb8",
    "rgb_i32": "rgbint", "bgr_i32": "rgbint", "rgba_i32": "rgbint",
    "rgb_u16": "rgbint", "rgb_u16_257": "rgbint", "rgb_i32_1000": "rgbint",
    "packed_u32_00rgb": "packed", "packed_u32_argb": "packed",
    "packed_u32_bgr": "packed",
    "hsv_f32_unit": "hsv_f", "hsv_f32_deg": "hsv_f",
    "hsl_f32_unit": "hsl_f", "hsl_f32_deg": "hsl_f",
    "hsv_i32_deg": "hsv_i", "hsv_u32_scaled": "hsv_i",
    "rgb_f32_unit": "rgb_f", "rgb_f32_255": "rgb_f",
    "lab_f32": "lab", "hex_ascii": "text",
}

STRUCTURED = {"hsv_f", "hsl_f", "lab", "rgb_f", "packed", "text", "hsv_i"}


# ---------------------------------------------------------------- 模式构造

def int_variants(x: float, width: int) -> list[int]:
    base = int(round(x))
    vals = [base - 1, base, base + 1] if width >= 3 else [base]
    out: list[int] = []
    for v in vals:
        v = max(0, min(255, v))
        if v not in out:
            out.append(v)
    return out


def build_patterns(h: float, s: float, v: float):
    rf, gf, bf = hsv_to_rgb_f(h, s, v)
    ri, gi, bi = int(round(rf * 255)), int(round(gf * 255)), int(round(bf * 255))
    L, A, B = rgb_f_to_lab(rf, gf, bf)
    HL, SL, LL = rgb_f_to_hsl(rf, gf, bf)

    exact: list[tuple[str, str, bytes]] = []

    def add_int_family(fam: str, width: int, fmt: str, order: str, scale: int = 1,
                       byte_fmt: bool = False):
        seen = set()
        for r in int_variants(rf * 255, width):
            for g in int_variants(gf * 255, width):
                for b_ in int_variants(bf * 255, width):
                    m = {"r": r * scale, "g": g * scale, "b": b_ * scale, "a": 255}
                    vals = [m[c] for c in order]
                    if byte_fmt:
                        vals = [min(255, x) for x in vals]
                    pat = struct.pack(fmt, *vals)
                    if pat in seen:
                        continue
                    seen.add(pat)
                    exact.append((fam, "%s(%d,%d,%d)" % (fam, r, g, b_), pat))

    add_int_family("rgb_u8", 3, "<3B", "rgb", byte_fmt=True)
    add_int_family("bgr_u8", 3, "<3B", "bgr", byte_fmt=True)
    add_int_family("rgba_u8", 3, "<4B", "rgba", byte_fmt=True)
    add_int_family("bgra_u8", 3, "<4B", "bgra", byte_fmt=True)
    add_int_family("argb_u8", 3, "<4B", "argb", byte_fmt=True)
    add_int_family("abgr_u8", 3, "<4B", "abgr", byte_fmt=True)
    add_int_family("rgb_i32", 3, "<3i", "rgb")
    add_int_family("rgba_i32", 3, "<4i", "rgba")
    add_int_family("bgr_i32", 1, "<3i", "bgr")
    add_int_family("rgb_u16", 1, "<3H", "rgb")
    add_int_family("rgb_u16_257", 1, "<3H", "rgb", scale=257)

    # 打包 32 位
    for fam, build in (
        ("packed_u32_00rgb", lambda r, g, b_: (r << 16) | (g << 8) | b_),
        ("packed_u32_argb", lambda r, g, b_: (255 << 24) | (r << 16) | (g << 8) | b_),
        ("packed_u32_bgr", lambda r, g, b_: (b_ << 16) | (g << 8) | r),
    ):
        seen = set()
        for r in int_variants(rf * 255, 3):
            for g in int_variants(gf * 255, 3):
                for b_ in int_variants(bf * 255, 3):
                    pat = struct.pack("<I", build(r, g, b_))
                    if pat in seen:
                        continue
                    seen.add(pat)
                    exact.append((fam, "%s(%d,%d,%d)" % (fam, r, g, b_), pat))

    # HSV 整数
    hs = sorted({int(h) + d for d in (-1, 0, 1) if 0 <= int(h) + d <= 360})
    ss = sorted({int(s) + d for d in (-1, 0, 1) if 0 <= int(s) + d <= 100})
    vs = sorted({int(v) + d for d in (-1, 0, 1) if 0 <= int(v) + d <= 100})
    for hh in hs:
        for ssv in ss:
            for vv in vs:
                exact.append(("hsv_i32_deg", "hsv_i32(%d,%d,%d)" % (hh, ssv, vv),
                              struct.pack("<3i", hh, ssv, vv)))

    # ASCII 十六进制（界面来回走字符串的软件会这样存）
    for txt in {("#%02x%02x%02x" % (ri, gi, bi)), ("#%02X%02X%02X" % (ri, gi, bi)),
                ("%02x%02x%02x" % (ri, gi, bi)), ("%02X%02X%02X" % (ri, gi, bi))}:
        exact.append(("hex_ascii", "hex(%s)" % txt, txt.encode("ascii")))

    # 浮点族
    floats: list[tuple[str, str, bytes, tuple[float, ...], tuple[float, ...]]] = []

    def add_float_family(fam: str, first_vals: list[float],
                         expect: tuple[float, float], tol: tuple[float, float]):
        for fv in first_vals:
            floats.append((fam, "%s@%.6g" % (fam, fv), f32(fv),
                           (fv,) + expect, (0.0,) + tol))

    hs_grid = [h + d * 0.5 for d in range(-5, 6)]
    add_float_family("hsv_f32_unit", [x / 360.0 for x in hs_grid],
                     (s / 100.0, v / 100.0), (0.012, 0.012))
    add_float_family("hsv_f32_deg", hs_grid, (float(s), float(v)), (1.2, 1.2))
    add_float_family("rgb_f32_unit", [rf + d * 0.4 / 255 for d in range(-5, 6)],
                     (gf, bf), (3.0 / 255, 3.0 / 255))
    add_float_family("rgb_f32_255", [rf * 255 + d for d in range(-3, 4)],
                     (gf * 255, bf * 255), (3.0, 3.0))
    add_float_family("lab_f32", [L + d for d in (-1.0, -0.5, 0.0, 0.5, 1.0)],
                     (A, B), (1.5, 1.5))
    add_float_family("hsl_f32_unit", [HL / 360.0 + d * 0.5 / 360 for d in range(-3, 4)],
                     (SL, LL), (0.012, 0.012))

    seen_pat: dict[bytes, tuple[str, str, bytes]] = {}
    for fam, name, pat in exact:
        seen_pat.setdefault(pat, (fam, name, pat))

    return (list(seen_pat.values()), floats, (rf, gf, bf), (ri, gi, bi),
            (HL, SL, LL), (L, A, B))


# ---------------------------------------------------------------- 扫描

def iter_buffers(h, budget: int):
    """产出 (起始地址, bytes)。读不到的 64 KiB 跳过，不影响同一区域后面的内容。"""
    spent = 0
    for base, size in win32.regions(h):
        if spent >= budget:
            return
        off = 0
        while off < size and spent < budget:
            n = min(BIG, size - off, budget - spent)
            try:
                buf = win32.read(h, base + off, n)
                spent += n
                yield base + off, buf
                off += n
                continue
            except win32.Win32Error:
                pass
            # 大块读不到：退到 64 KiB，只丢掉真的读不到的那一小段
            sub_off = 0
            while sub_off < n and spent < budget:
                m = min(SMALL, n - sub_off)
                try:
                    buf = win32.read(h, base + off + sub_off, m)
                    spent += m
                    yield base + off + sub_off, buf
                except win32.Win32Error:
                    pass
                sub_off += m
            off += n


def scan(pid: int, exact, floats, max_mb: int):
    exact_list = [(pat, len(pat), fam, name) for fam, name, pat in exact]
    float_list = [(p, 12, fam, name, expect, tol)
                  for fam, name, p, expect, tol in floats]

    hits: dict[int, list[tuple[int, int, str, str]]] = {}
    fam_count: dict[str, int] = {}
    spent = 0
    started = time.monotonic()

    try:
        handle = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)

    def record(addr: int, length: int, fam: str, name: str) -> None:
        blk = addr & ~(BLOCK - 1)
        lst = hits.get(blk)
        if lst is None:
            lst = hits[blk] = []
        if len(lst) < 32:
            lst.append((addr, length, fam, name))

    with handle as h:
        for buf_base, chunk in iter_buffers(h, max_mb * 1024 * 1024):
            spent += len(chunk)
            n = len(chunk)

            for pat, length, fam, name in exact_list:
                start = 0
                cnt = 0
                while True:
                    i = chunk.find(pat, start)
                    if i < 0:
                        break
                    start = i + 1
                    record(buf_base + i, length, fam, name)
                    fam_count[fam] = fam_count.get(fam, 0) + 1
                    cnt += 1
                    if cnt > 40000:
                        break

            for pat, length, fam, name, expect, tol in float_list:
                start = 0
                cnt = 0
                while True:
                    i = chunk.find(pat, start)
                    if i < 0:
                        break
                    start = i + 1
                    addr = buf_base + i
                    if addr & 3:
                        continue
                    ok = True
                    for k in (1, 2):
                        j = i + 4 * k
                        if j + 4 > n:
                            ok = False
                            break
                        got = struct.unpack_from("<f", chunk, j)[0]
                        if not math.isfinite(got) or abs(got - expect[k]) > tol[k]:
                            ok = False
                            break
                    if not ok:
                        continue
                    record(addr, length, fam, name)
                    fam_count[fam] = fam_count.get(fam, 0) + 1
                    cnt += 1
                    if cnt > 5000:
                        break

    print("扫了 %.0f MiB，用时 %.1f 秒" % (spent / 1048576.0, time.monotonic() - started))
    print()
    print("== 各编码命中数（用覆盖是否正常来核对）==")
    for fam in sorted(fam_count, key=lambda f: -fam_count[f]):
        print("   %-20s %6d" % (fam, fam_count[fam]))
    if not fam_count:
        print("   （一个都没命中）")
    return hits


def evidence(items: list[tuple[int, int, str, str]]):
    spans = sorted(items)
    out: list[list] = []
    for addr, length, fam, name in spans:
        if out and addr < out[-1][0] + out[-1][1]:
            g = out[-1]
            g[1] = max(g[1], addr + length - g[0])
            g[2].append((fam, name))
        else:
            out.append([addr, length, [(fam, name)]])
    return [(a, l, fams) for a, l, fams in out]


def cats_of(fams) -> set[str]:
    return {CATEGORY.get(f, f) for f, _n in fams}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=float, required=True)
    ap.add_argument("--s", type=float, required=True)
    ap.add_argument("--v", type=float, required=True)
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
    ap.add_argument("--top", type=int, default=40)
    ap.add_argument("--log", default="")
    args = ap.parse_args(argv)

    if args.log:
        class _Tee:
            def __init__(self, *s):
                self.s = s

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

    try:
        pid, how = memscan.find_target(args.pid)
    except LookupError as exc:
        print(exc)
        return 2

    exact, floats, rgb_f, rgb_i, hsl, lab = build_patterns(args.h, args.s, args.v)
    print("目标 pid=%d（%s）" % (pid, how))
    print("颜色 H=%.0f S=%.0f V=%.0f" % (args.h, args.s, args.v))
    print("     RGB8 (%d,%d,%d) = #%02X%02X%02X" % (rgb_i + rgb_i))
    print("     HSL(%.1f, %.3f, %.3f)  Lab(%.2f, %.2f, %.2f)" % (hsl + lab))
    print("精确模式 %d 个，浮点族 %d 个" % (len(exact), len(floats)))
    print()

    hits = scan(pid, exact, floats, args.max_mb)
    if not hits:
        print("一处命中都没有。")
        return 1

    total = sum(len(v) for v in hits.values())
    print()
    print("原始命中 %d 处，落在 %d 个块里" % (total, len(hits)))

    strong = []
    weak = []
    for blk, items in hits.items():
        ev = evidence(items)
        disjoint = False
        for i in range(len(ev)):
            for j in range(i + 1, len(ev)):
                ci, cj = cats_of(ev[i][2]), cats_of(ev[j][2])
                if ci and cj and not (ci & cj):
                    disjoint = True
                    break
            if disjoint:
                break
        if len(ev) >= 2 and disjoint:
            strong.append((blk, ev))
        elif len(ev) == 1 and (cats_of(ev[0][2]) & STRUCTURED):
            weak.append((blk, ev))
    strong.sort(key=lambda x: -len(x[1]))
    print("A 段（≥2 处互不重叠且类别不相交的证据）：%d 块" % len(strong))
    print("B 段（单处证据，但编码是结构化的）：%d 块" % len(weak))
    print()

    def dump(blk: int, ev, tag: str) -> None:
        allcats = set()
        for _a, _l, fams in ev:
            allcats |= cats_of(fams)
        print("  %s %#014x  证据 %d 处，类别 %s"
              % (tag, blk, len(ev), "/".join(sorted(allcats))))
        for a, length, fams in ev:
            names = ", ".join(sorted({f for f, _n in fams}))
            print("       +%3d  %2d 字节  %s" % (a - blk, length, names))
            print("            CAND %#x %d %s" % (a, length, names))
        try:
            h2 = win32.open_process(pid, win32.PROCESS_READ)
            with h2 as hh:
                blob = win32.read(hh, blk, BLOCK)
        except win32.Win32Error:
            blob = b""
        if blob:
            for r in range(0, BLOCK, 16):
                print("        %s  %s"
                      % (" ".join("%02x" % x for x in blob[r:r + 16]),
                         "".join(chr(x) if 32 <= x < 127 else "." for x in blob[r:r + 16])))
        print()

    print("== A 段 ==")
    print()
    if not strong:
        print("  （无）")
        print()
    for blk, ev in strong[:args.top]:
        dump(blk, ev, "A")
    if len(strong) > args.top:
        print("  … 还有 %d 块" % (len(strong) - args.top))
        print()

    print("== B 段 ==")
    print()
    if not weak:
        print("  （无）")
        print()
    for blk, ev in weak[:min(args.top, 40)]:
        dump(blk, ev, "B")
    if len(weak) > 40:
        print("  … 还有 %d 块" % (len(weak) - 40))
        print()

    print("共 A=%d / B=%d。把上面整段发我。" % (len(strong), len(weak)))
    return 0 if (strong or weak) else 1


if __name__ == "__main__":
    sys.exit(main())

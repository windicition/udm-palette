"""批量写测试：把"当前颜色"的所有结构化候选**一次性**改成测试色，看画面变不变。

为什么必须一次性全写
--------------------
前面几轮已经证明：同一份颜色在进程里有很多份。单写一处没反应，不能证明"这处不是
权威"，只能证明"这处不是权威，或者还有别的副本没跟上"。一次性全写才能把这一整类
可能性一起排除掉 —— 要么画面变绿（说明权威在这批里），要么不变（说明这批全是副本，
或者根本不是浮点/整数 RGB 存的）。

只挑"结构化编码"，不碰图像像素
------------------------------
字节三元组 RGB/BGR 在图像缓冲区里满地都是（上一轮 bgr_u8 命中 17517 处），写进去
只会把画面搞花，没有诊断价值。所以这里只写这些形态：
  hsv_f32_unit / hsv_f32_deg / hsl_f32_unit
  rgb_f32_unit / rgb_f32_255 / lab_f32
  rgb_i32 / rgba_i32 / bgr_i32 / hsv_i32_deg
上一轮统计这几类合计只有 113 处，全写也没关系。

用法：
    python -m probe.sweep --h 0 --s 62 --v 53            # 只扫描，列出候选
    python -m probe.sweep --h 0 --s 62 --v 53 --write    # 扫描并全部写成纯绿
    python -m probe.sweep --addr 0x23c6a7ea2d0 --write --family hsv_f32_unit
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

import multienc as M  # noqa: E402
import memscan  # noqa: E402
from cspaccel import win32  # noqa: E402

WANT_CATS = {"hsv_f", "hsl_f", "lab", "rgb_f", "rgbint", "hsv_i"}

# 测试色：纯绿。和任何"正常"主色都离得远，眼睛一眼能看出来。
TEST = (120.0, 100.0, 100.0)


def encode_test(family: str) -> bytes | None:
    """把测试色编码成指定族的样子。"""
    h, s, v = TEST
    rf, gf, bf = M.hsv_to_rgb_f(h, s, v)
    hl, sl, ll = M.rgb_f_to_hsl(rf, gf, bf)
    l_, a_, b_ = M.rgb_f_to_lab(rf, gf, bf)
    if family == "hsv_f32_unit":
        return struct.pack("<3f", h / 360.0, s / 100.0, v / 100.0)
    if family == "hsv_f32_deg":
        return struct.pack("<3f", h, s, v)
    if family == "hsl_f32_unit":
        return struct.pack("<3f", hl / 360.0, sl, ll)
    if family == "hsl_f32_deg":
        return struct.pack("<3f", hl, sl * 100.0, ll * 100.0)
    if family == "rgb_f32_unit":
        return struct.pack("<3f", rf, gf, bf)
    if family == "rgb_f32_255":
        return struct.pack("<3f", rf * 255, gf * 255, bf * 255)
    if family == "lab_f32":
        return struct.pack("<3f", l_, a_, b_)
    if family == "rgb_i32":
        return struct.pack("<3i", 0, 255, 0)
    if family == "rgba_i32":
        return struct.pack("<4i", 0, 255, 0, 255)
    if family == "bgr_i32":
        return struct.pack("<3i", 0, 255, 0)
    if family == "hsv_i32_deg":
        return struct.pack("<3i", 120, 100, 100)
    return None


def collect(pid: int, h: float, s: float, v: float, max_mb: int):
    exact, floats, *_rest = M.build_patterns(h, s, v)
    keep_exact = [(fam, name, pat) for fam, name, pat in exact
                  if M.CATEGORY.get(fam) in WANT_CATS]
    keep_floats = [f for f in floats if M.CATEGORY.get(f[0]) in WANT_CATS]
    print("只看结构化编码：精确模式 %d 个，浮点族 %d 个"
          % (len(keep_exact), len(keep_floats)))

    exact_list = [(pat, len(pat), fam, name) for fam, name, pat in keep_exact]
    float_list = [(p, 12, fam, name, expect, tol)
                  for fam, name, p, expect, tol in keep_floats]

    found: list[tuple[int, str, str]] = []
    spent = 0
    started = time.monotonic()
    try:
        handle = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)

    with handle as hh:
        for buf_base, chunk in M.iter_buffers(hh, max_mb * 1024 * 1024):
            spent += len(chunk)
            n = len(chunk)
            for pat, length, fam, name in exact_list:
                start = 0
                while True:
                    i = chunk.find(pat, start)
                    if i < 0:
                        break
                    start = i + 1
                    found.append((buf_base + i, fam, name))
            for pat, length, fam, name, expect, tol in float_list:
                start = 0
                while True:
                    i = chunk.find(pat, start)
                    if i < 0:
                        break
                    start = i + 1
                    if (buf_base + i) & 3:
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
                    if ok:
                        found.append((buf_base + i, fam, name))

    print("扫了 %.0f MiB，用时 %.1f 秒" % (spent / 1048576.0, time.monotonic() - started))
    # 按地址去重（同一处可能被多个族命中）
    uniq: dict[int, list[tuple[str, str]]] = {}
    for addr, fam, name in found:
        uniq.setdefault(addr, []).append((fam, name))
    return uniq


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=float)
    ap.add_argument("--s", type=float)
    ap.add_argument("--v", type=float)
    ap.add_argument("--addr", type=lambda x: int(x, 0), action="append", default=[])
    ap.add_argument("--family", default="")
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
    ap.add_argument("--write", action="store_true")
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

    try:
        pid, how = memscan.find_target(args.pid)
    except LookupError as exc:
        print(exc)
        return 2
    print("目标 pid=%d（%s）" % (pid, how))
    print()

    if args.addr:
        targets: dict[int, list[tuple[str, str]]] = {
            a: [(args.family or "hsv_f32_unit", "manual")] for a in args.addr
        }
    else:
        if args.h is None or args.s is None or args.v is None:
            print("要么给 --h --s --v，要么给 --addr")
            return 2
        print("当前颜色 H=%.0f S=%.0f V=%.0f" % (args.h, args.s, args.v))
        print()
        targets = collect(pid, args.h, args.s, args.v, args.max_mb)

    if not targets:
        print("没有候选。")
        return 1

    by_fam: dict[str, int] = {}
    for fams in targets.values():
        for fam, _n in fams:
            by_fam[fam] = by_fam.get(fam, 0) + 1
    print()
    print("== 候选 %d 处 ==" % len(targets))
    for fam in sorted(by_fam, key=lambda f: -by_fam[f]):
        print("   %-16s %4d 处" % (fam, by_fam[fam]))
    print()
    for addr in sorted(targets):
        fams = sorted({f for f, _n in targets[addr]})
        print("   %#014x  %s" % (addr, ", ".join(fams)))
    print()

    if not args.write:
        print("（只扫描。加 --write 才会写入。）")
        return 0

    print("测试色 = 纯绿 #00FF00。开始写入……")
    print()
    ok = 0
    fail = 0
    cache: dict[str, bytes] = {}
    try:
        wh = win32.open_process(pid, win32.PROCESS_READ | win32.PROCESS_WRITE)
    except win32.Win32Error as exc:
        print("打开进程（写）失败：%s" % exc)
        return 3
    with wh as hh:
        for addr in sorted(targets):
            fam = targets[addr][0][0]
            blob = cache.get(fam)
            if blob is None:
                blob = encode_test(fam)
                if blob is None:
                    print("   %#014x  跳过（不认识 %s）" % (addr, fam))
                    continue
                cache[fam] = blob
            try:
                win32.write(hh, addr, blob)
                back = win32.read(hh, addr, len(blob))
                if back == blob:
                    ok += 1
                else:
                    fail += 1
                    print("   %#014x  写入后读回不一致" % addr)
            except win32.Win32Error as exc:
                fail += 1
                print("   %#014x  失败 %s" % (addr, exc))
    print()
    print("写入成功 %d 处，失败 %d 处。" % (ok, fail))
    print()
    print("== 现在去看优动漫 ==")
    print("   1. 工具调色盘里的那个颜色块，变绿了吗？")
    print("   2. 新建一层，随便画一笔，笔迹是绿的吗？")
    print()
    print("   变绿  -> 权威就在这批里，下一步二分法定位到具体一处。")
    print("   没变  -> 这批全是副本，改用硬件断点抓写入者。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

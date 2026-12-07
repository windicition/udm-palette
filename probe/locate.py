"""定位 + 写入，一步完成。不要再用硬编码地址。

教训：直接把地址写进 .cmd 撑不住 —— 软件换个文档、开个面板就可能重新分配这块内存，
再读就是一片 0。

所以这版每次都重新找：
  1. 按你给的当前 H S V，扫 float32 三元组 (H/360, S/100, V/100)
     - H 用网格（±2°，步长 0.25°）去精确匹配 4 字节，避免 3 维枚举爆炸
     - 命中后把后两个分量按数值校验（容差 2%）
  2. 打印每一处的实测 H S V
  3. --set 时把所有命中处都写成目标色，并读回验证

为什么判据够严：只在"色相准到 ±2°、饱和度和明度都准到 2%"时才算命中。
色轮/调色盘的渐变缓存色相是连续的，不会正好压在你要的这个值上。

用法：
    python -m probe.locate --h 126 --s 72 --v 37                  # 只找
    python -m probe.locate --h 126 --s 72 --v 37 --set 120 100 100 # 找到并写绿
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


def prefixes(center: float, tol: float) -> list[bytes]:
    """把一个数值范围映射成若干 2 字节前缀（float32 的高 2 字节）。

    浮点没法直接精确 find —— 网格点不可能正好压中软件存的那个值。但 float32 的
    高 2 字节（指数 + 尾数高位）决定了它落在很窄的数值区间里，可以先按前缀粗筛，
    再在 Python 里按数值校验。区间窄的时候去重下来通常只有 1~3 个前缀。
    """
    out = []
    steps = 64
    for k in range(steps + 1):
        val = center - tol + (2 * tol) * k / steps
        if val <= 0:
            continue
        pat = struct.pack("<f", val)[2:4]
        if pat not in out:
            out.append(pat)
    return out


def find(h: float, s: float, v: float, max_mb: int):
    """返回 [(地址, (H,S,V) 实测值)]。"""
    hu = h / 360.0
    su = s / 100.0
    vu = v / 100.0
    tol_h = 0.012                      # ±0.012 单位 = ±4.3°
    pats = prefixes(hu, tol_h)

    out = []
    spent = 0
    started = time.monotonic()
    try:
        hh = win32.open_process(_pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)
    with hh:
        for buf_base, chunk in M.iter_buffers(hh, max_mb * 1024 * 1024):
            spent += len(chunk)
            n = len(chunk)
            for pat in pats:
                start = 0
                while True:
                    i = chunk.find(pat, start)
                    if i < 0:
                        break
                    start = i + 1
                    j = i - 2                  # float 从这个位置开始
                    if j < 0 or j + 12 > n:
                        continue
                    if (buf_base + j) & 3:
                        continue
                    a, b, c = struct.unpack_from("<3f", chunk, j)
                    if not (math.isfinite(a) and math.isfinite(b) and math.isfinite(c)):
                        continue
                    if abs(a - hu) > tol_h:
                        continue
                    if abs(b - su) > 0.02 or abs(c - vu) > 0.02:
                        continue
                    if not (0.0 <= a <= 1.0 and 0.0 <= b <= 1.0 and 0.0 <= c <= 1.0):
                        continue
                    out.append((buf_base + j, (a * 360.0, b * 100.0, c * 100.0)))
    print("扫了 %.0f MiB，用时 %.1f 秒" % (spent / 1048576.0, time.monotonic() - started))
    return out


_pid = 0


def main(argv=None) -> int:
    global _pid
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=float, required=True)
    ap.add_argument("--s", type=float, required=True)
    ap.add_argument("--v", type=float, required=True)
    ap.add_argument("--set", nargs=3, type=float, metavar=("H", "S", "V"))
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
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
    _pid = pid
    print("目标 pid=%d（%s）" % (pid, how))
    print("要找的颜色 H=%.0f S=%.0f V=%.0f" % (args.h, args.s, args.v))
    print()

    hits = find(args.h, args.s, args.v, args.max_mb)
    print()
    if not hits:
        print("没找到。可能：")
        print("  1. 你填的 H S V 和软件里现在的不一致（差超过 2° / 2%）")
        print("  2. 软件里这份内存这次没被分到可读区域")
        return 1

    # 同一地址去重
    uniq: dict[int, tuple[float, float, float]] = {}
    for addr, hsv in hits:
        uniq.setdefault(addr, hsv)
    print("命中 %d 处：" % len(uniq))
    for addr in sorted(uniq):
        hh, ss, vv = uniq[addr]
        print("   %#014x   H=%.2f S=%.2f V=%.2f   (ΔH=%+.2f)"
              % (addr, hh, ss, vv, hh - args.h))
    print()

    if args.set is None:
        print("（只找。加 --set H S V 才会写入。）")
        return 0

    H, S, V = args.set
    payload = struct.pack("<3f", H / 360.0, S / 100.0, V / 100.0)
    print("写入 H%.0f S%.0f V%.0f  (%s) 到以上全部 %d 处"
          % (H, S, V, payload.hex(), len(uniq)))
    ok = 0
    try:
        wh = win32.open_process(pid, win32.PROCESS_READ | win32.PROCESS_WRITE)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程（写）失败：%s" % exc)
    with wh:
        for addr in sorted(uniq):
            try:
                win32.write(wh, addr, payload)
                back = win32.read(wh, addr, 12)
                if back == payload:
                    ok += 1
                else:
                    print("   %#014x 读回不一致" % addr)
            except win32.Win32Error as exc:
                print("   %#014x 失败 %s" % (addr, exc))
    print("写入并验证成功 %d / %d 处" % (ok, len(uniq)))
    print()
    print("== 现在马上去软件里画一笔（别先点颜色面板）==")
    print("   笔迹是纯绿 #00FF00 吗？")
    return 0


if __name__ == "__main__":
    sys.exit(main())

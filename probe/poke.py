"""精确写入指定地址，带读回校验。

背景：全进程扫描已经确认，改一次主色时**只有一处**颜色状态发生变化 ——
一个 float 三元组 (H/360, S/100, V/100)，实际存的是 (0.35056, 0.71955, 0.36901)。
其余全是 BGRA 像素缓冲（渲染结果）和释放后的垃圾。

所以这里只做一件事：把那个三元组改成指定颜色，并且
  1. 写之前先读一遍，确认它确实还是"旧颜色"（地址失效就拒绝写）
  2. 写之后读回来，确认字节真的进去了
这样能把"写了但没生效"和"根本没写进去"区分开。

用法：
    python -m probe.poke --addr 0x23c6a7ea2c0 --expect 126 72 37 --set 120 100 100
    python -m probe.poke --addr 0x23c6a7ea2c0 --set 120 100 100 --force
    python -m probe.poke --addr 0x23c6a7ea2c0 --loop 8 --set 120 100 100 --force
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


def show(h, addr: int, n: int = 16):
    blob = win32.read(h, addr, n)
    print("   原始 %s" % " ".join("%02x" % x for x in blob))
    if n % 4 == 0:
        fs = struct.unpack("<%df" % (n // 4), blob)
        print("   f32  %s" % " ".join("%.5f" % x for x in fs))
        print("   按 HSV 读：H=%.2f S=%.2f%% V=%.2f%%"
              % (fs[0] * 360, fs[1] * 100, fs[2] * 100))
    return blob


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--addr", type=lambda x: int(x, 0), required=True)
    ap.add_argument("--set", nargs=3, type=float, metavar=("H", "S", "V"))
    ap.add_argument("--expect", nargs=3, type=float, metavar=("H", "S", "V"))
    ap.add_argument("--tol", type=float, default=4.0, help="--expect 的容差（度/百分比）")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--loop", type=float, default=0.0, help="持续重写多少秒")
    ap.add_argument("--pid", type=int)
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
    print("地址 %#x" % args.addr)
    print()

    try:
        h = win32.open_process(pid, win32.PROCESS_READ | win32.PROCESS_WRITE)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)

    with h:
        print("== 写之前 ==")
        try:
            blob = show(h, args.addr, 16)
        except win32.Win32Error as exc:
            print("   读不到这个地址：%s" % exc)
            print("   地址可能已经失效（软件重启/内存搬过），需要重新找我。")
            return 3

        if args.expect:
            fs = struct.unpack("<5f", blob + b"\0\0\0\0")[:3]
            eh, es, ev = args.expect
            got_h, got_s, got_v = fs[0] * 360, fs[1] * 100, fs[2] * 100
            bad = (abs(got_h - eh) > args.tol or abs(got_s - es) > args.tol
                   or abs(got_v - ev) > args.tol)
            if bad:
                print()
                print("   !! 内容和预期不符：这里是 H%.1f S%.1f V%.1f，"
                      "预期 H%.0f S%.0f V%.0f" % (got_h, got_s, got_v, eh, es, ev))
                if not args.force:
                    print("   拒绝写入。确认地址没变的话加 --force。")
                    return 4
                print("   --force 指定写入，继续。")

        if args.set is None:
            return 0

        H, S, V = args.set
        payload = struct.pack("<3f", H / 360.0, S / 100.0, V / 100.0)
        print()
        print("== 写入 H%.0f S%.0f V%.0f  (%s) ==" % (H, S, V, payload.hex()))
        if args.loop > 0:
            print("   持续重写 %.0f 秒，这期间请去软件里画一笔……" % args.loop)
            deadline = time.monotonic() + args.loop
            n = 0
            while time.monotonic() < deadline:
                try:
                    win32.write(h, args.addr, payload)
                    n += 1
                except win32.Win32Error as exc:
                    print("   写入失败：%s" % exc)
                    break
                time.sleep(0.02)
            print("   写入 %d 次" % n)
        else:
            try:
                win32.write(h, args.addr, payload)
                print("   写入完成")
            except win32.Win32Error as exc:
                print("   写入失败：%s" % exc)
                return 5

        print()
        print("== 写之后（读回校验）==")
        try:
            back = show(h, args.addr, 16)
        except win32.Win32Error as exc:
            print("   读不回来：%s" % exc)
            return 6
        if back[:12] == payload:
            print("   [OK] 字节确实进去了")
        else:
            print("   [FAIL] 读回来和写进去的不一样 —— 写入没生效，或被立刻覆盖了")

    print()
    print("== 现在马上去优动漫 ==")
    print("   直接画一笔（不要先点颜色面板，也不要先改颜色）。")
    print("   笔迹是纯绿 #00FF00 吗？")
    return 0


if __name__ == "__main__":
    sys.exit(main())

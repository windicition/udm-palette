"""盯着一个地址，看它会不会跟着你的操作变。

定位到一个候选地址之后，必须回答两个问题，不然不能碰它：

    1. 它是**活状态**还是提交时写一次的副本？
       -> 改色时它会实时变，就是活的。
    2. 改它，软件会跟着变吗？
       -> 这就是 --set，写进去看主色色块会不会变。

两个都过了，才谈"调色盘怎么用它"。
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

SPAN = 32


def floats_at(buf: bytes, n: int = 6) -> list[float]:
    return [struct.unpack_from("<f", buf, i * 4)[0] for i in range(min(n, len(buf) // 4))]


def show(tag: str, fs: list[float]) -> None:
    h, s, v = fs[0] * 360.0, fs[1] * 100.0, fs[2] * 100.0
    rest = " ".join("%.3f" % x for x in fs[3:6])
    print("%s  H=%7.2f  S=%6.2f  V=%6.2f   | 后面: %s" % (tag, h, s, v, rest))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--addr", required=True, help="候选地址，例如 0x251c7d13d80")
    ap.add_argument("--pid", type=int)
    ap.add_argument("--seconds", type=float, default=25.0)
    ap.add_argument("--set", nargs=3, type=float, metavar=("H", "S", "V"),
                    help="写测试（浮点 HSV）：把 H(0-360) S(0-100) V(0-100) 写进去")
    ap.add_argument("--set-rgb", nargs=3, type=int, metavar=("R", "G", "B"),
                    help="写测试（三个 int32 RGB）")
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

    addr = int(args.addr, 0)
    try:
        pid, how = memscan.find_target(args.pid)
    except LookupError as exc:
        print(exc)
        return 2
    try:
        handle = win32.open_process(pid, win32.PROCESS_READ | 0x20 | 0x8)  # + VM_WRITE | VM_OPERATION
    except win32.Win32Error as exc:
        print("打开进程失败（要管理员）：%s" % exc)
        return 3

    with handle as h:
        try:
            buf = win32.read(h, addr, SPAN)
        except win32.Win32Error as exc:
            print("读不到 %#x：%s" % (addr, exc))
            return 4

        print("目标 pid=%d（%s）  地址 %#x" % (pid, how, addr))
        print("现在读到的：")
        cur = floats_at(buf)
        show("  ", cur)
        print()

        if args.set_rgb:
            rr, gg, bb = args.set_rgb
            payload = struct.pack("<3i", rr, gg, bb)
            print("== 写测试（int32 RGB）：往 %#x 写 R=%d G=%d B=%d ==" % (addr, rr, gg, bb))
            print("   字节: %s" % payload.hex())
            print("   写前: %s" % " ".join("%02x" % b for b in win32.read(h, addr, 12)))
            try:
                with win32.protect(h, addr, len(payload)):
                    win32.write(h, addr, payload)
                time.sleep(0.3)
                print("   写后: %s" % " ".join("%02x" % b for b in win32.read(h, addr, 12)))
                print("   现在去优动漫里画一笔，看颜色变没变。")
            except win32.Win32Error as exc:
                print("   写入失败：%s" % exc)
                return 5
            return 0

        if args.set:
            hh, ss, vv = args.set
            payload = struct.pack("<3f", hh / 360.0, ss / 100.0, vv / 100.0)
            print("== 写测试：往 %#x 写 H=%.0f S=%.0f V=%.0f ==" % (addr, hh, ss, vv))
            print("   字节: %s" % payload.hex())
            try:
                with win32.protect(h, addr, len(payload)):
                    win32.write(h, addr, payload)
                print("   写进去了。看优动漫的色块变没变。")
                time.sleep(0.3)
                show("   写后", floats_at(win32.read(h, addr, SPAN)))
            except win32.Win32Error as exc:
                print("   写入失败：%s" % exc)
                return 5
            return 0

        print("== 盯 %.0f 秒：现在去优动漫里改几次颜色，看这里跟不跟 ==" % args.seconds)
        print("   （跟 = 它是活状态；不变 = 只是副本）")
        deadline = time.time() + args.seconds
        last = cur
        changed = 0
        while time.time() < deadline:
            time.sleep(0.05)
            try:
                now = floats_at(win32.read(h, addr, SPAN))
            except win32.Win32Error:
                print("   读不到了（内存被释放/移动）")
                break
            if any(abs(a - b) > 1e-6 for a, b in zip(now, last)):
                changed += 1
                show("  %s" % time.strftime("%H:%M:%S"), now)
                last = now
        print()
        if changed == 0:
            print("一次都没变 —— 它不是你改色的那个字段，或者要提交后才写。")
            return 1
        print("变了 %d 次 —— 是活状态。" % changed)
    return 0


if __name__ == "__main__":
    sys.exit(main())

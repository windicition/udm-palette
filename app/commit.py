"""Set the app's current colour along the app's *own* path.

exe+0x159DD30(model, idx, PWColor, r9, a5, a6, a7) opens with

    call 0x159BE30(src, &saver[idx])      ; are the two colours equal?
    test eax, eax
    je   copy_path                        ; different -> do the work
    ret                                   ; same -> nothing at all

so handing it the saver itself, after writing the new colour into the saver
first, can never do anything: both sides are the same memory.  That is why the
old commit was a no-op for months and why only hand-poked widgets followed.

Passing an *independent* PWColor copy -- a byte-for-byte copy of the saver with
the +0x10 RGB / +0x2C HSV / +0x38 triples patched -- gets the whole chain:

    0x159BE30   -> "different"
    0x159BA40   -> copy into saver[idx]
    model+0xD4 = a6 ; model+0x70 = idx
    lock model+0x90
    a7=1  ->  0x16807A0(&saver[idx])       manager entry + wheel sync
    unlock
    build event -> 0x18D0170(model, &evt)  every panel view updates itself

Measured 2026-11-04: 12.6-13.6 ms, app stays alive, and the wheel widget's own
float copy lands on the target hue written *by the app*, which proves the event
chain really fires.  So this script no longer writes widget+0x80, never touches
widget+0x8C (a pointer lives there; zeroing it crashes on the next repaint),
and never calls 0x176C1D0.  The only extra write is manager+0x20, the RGB the
paint engine reads for the brush.

Usage:
    commit.py RRGGBB [--retries N] [--gap MS]
"""
from __future__ import annotations

import colorsys
import ctypes
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import icall as I      # noqa: E402
import uicall as U     # noqa: E402
import probe3 as P3    # noqa: E402

MAX_U32 = 4294967295.0
ENTRY_SIZE = 0x58
SETTER_RVA = 0x159DD30
T0 = time.time()

k32 = P3.k32
k32.VirtualAllocEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                               ctypes.c_ulong, ctypes.c_ulong]
k32.VirtualAllocEx.restype = ctypes.c_void_p
k32.VirtualFreeEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                              ctypes.c_ulong]
k32.VirtualFreeEx.restype = ctypes.c_bool


def main(argv) -> int:
    a = (argv[0] if argv else "").lstrip("#")
    if len(a) != 6:
        print(__doc__)
        return 2
    r, g, b = int(a[0:2], 16), int(a[2:4], 16), int(a[4:6], 16)
    hh, ss, vv = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
    hsv = struct.pack("<III", *[int(round(x * MAX_U32)) & 0xFFFFFFFF for x in (hh, ss, vv)])
    rgb = struct.pack("<III", *((c & 0xFF) * 0x01010101 for c in (r, g, b)))
    retries = int(argv[argv.index("--retries") + 1]) if "--retries" in argv else 4
    gap = (float(argv[argv.index("--gap") + 1]) / 1000.0) if "--gap" in argv else 0.06
    print("target #%s RGB(%d,%d,%d) H=%.2f S=%.2f V=%.2f"
          % (a, r, g, b, hh * 360, ss * 100, vv * 100))

    p = P3.P(writable=True)
    try:
        base, manager, _col = p.resolve()

        # EX / 其它发行包是单独编译的，偏移不一定一样。核对不过就什么都不写。
        try:
            import layout
            lay = layout.verify(p)
        except Exception as exc:
            lay = {"ok": False, "why": "layout check failed: %s" % exc}
        if not lay.get("ok"):
            print("这份构建的布局没核对通过，拒绝写入。")
            print("  构建: %s %s  ts=%s soi=%s size=%s"
                  % (lay.get("product", ""), lay.get("version", ""),
                     lay.get("timestamp", ""), lay.get("sizeofimage", ""),
                     lay.get("filesize", "")))
            print("  原因: %s" % lay.get("why", ""))
            print("  处理: 先把这份 exe 登记进 builds.json（跑 icall.cmd warm 会自动登记）")
            return 3
        print("layout OK (%s)" % lay.get("why", ""))
        rvas = lay.get("rvas") or {}

        model = I.cached_model(p, base)
        if not model:
            print("no colour model")
            return 1
        idx = struct.unpack("<I", p.rd(model + 0x70, 4))[0]
        saver = p.q(model + 0x58) + idx * ENTRY_SIZE
        hwnd, tid, _t = U.find_hwnd(p.pid)
        if not tid:
            print("no UI thread")
            return 1
        widget = U.locate_widget(p, base)
        print("model=0x%X idx=%d saver=0x%X tid=%d widget=0x%X"
              % (model, idx, saver, tid, widget))

        proto = p.rd(saver, ENTRY_SIZE)
        if not proto:
            print("cannot read saver")
            return 1
        buf = bytearray(proto)
        buf[0x10:0x1C] = rgb          # RGB triple
        buf[0x2C:0x38] = hsv          # HSV triple
        buf[0x38:0x44] = rgb          # third triple

        # the manager's own index must not be "no colour" (-1), or 0x16807A0
        # takes its empty branch and the brush entry is never written
        midx = struct.unpack("<i", p.rd(manager + 8, 4))[0]
        if midx < 0:
            print("manager index -1 -> forcing %d" % idx)
            p.wr(manager + 8, struct.pack("<i", idx))

        h = k32.OpenProcess(0x0020 | 0x0008 | 0x0400 | 0x0010, False, p.pid)
        cave = k32.VirtualAllocEx(h, None, 0x1000, 0x3000, 0x40)
        if not cave:
            print("VirtualAllocEx failed err=%d" % ctypes.get_last_error())
            return 1
        p.wr(cave, bytes(buf))

        t1 = time.time()
        I.hijack(p, tid, [(base + rvas.get("setter", SETTER_RVA), [model, idx, cave, 1, 1, 0, 1])],
                 label="setter")
        dt = (time.time() - t1) * 1000

        # the brush reads manager+0x20; write it last so nothing can undo it
        ok = p.wr(manager + 0x20, rgb)
        print("brush manager+0x20 %s" % ("OK" if ok else "FAIL"))
        k32.VirtualFreeEx(h, cave, 0, 0x8000)
        k32.CloseHandle(h)

        t2 = time.time()
        for _i in range(retries):
            U.user32.InvalidateRect(hwnd, None, True)
            time.sleep(gap)
        print("hijack %.0f ms   invalidates %d x %.0f ms"
              % (dt, retries, (time.time() - t2) * 1000))

        s = p.rd(saver + 0x2C, 12)
        if s:
            print("saver  HSV %s  (target %s)" % (s.hex(" "), hsv.hex(" ")))
        m = p.rd(manager + 0x20, 12)
        if m:
            print("brush  RGB %s  (target %s)" % (m.hex(" "), rgb.hex(" ")))
        c = p.rd(manager + 0x3C, 12)
        if c:
            x1, x2, x3 = struct.unpack("<III", c)
            print("manager+0x3C H=%.2f S=%.2f V=%.2f"
                  % (x1 / MAX_U32 * 360, x2 / MAX_U32 * 100, x3 / MAX_U32 * 100))
        f = p.rd(widget + 0x80, 12) if widget else b""
        if f:
            print("wheel floats %.3f / %.3f / %.3f  (app wrote these)"
                  % struct.unpack("<fff", f))
        print("total %.0f ms" % ((time.time() - T0) * 1000))
        return 0
    finally:
        p.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

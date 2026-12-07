"""Set the foreground colour for real: one 12-byte write, no mouse, no notify.

The field is PWCurrentColorManager + 0x20: three u32, one per channel, each byte
of the channel repeated four times (255 -> 0xFFFFFFFF, 20 -> 0x14141414).

Why this and not +0x3C: +0x3C holds HSV and nothing reads it (writing it changes
nothing at all). +0x20 is what the paint engine picks up -- confirmed by writing
one store at a time and checking the colour of an actual stroke.

Usage:
    fastset.py 3366FF              set by hex
    fastset.py 200 102 255         set by r g b
    fastset.py --loop              stay resident, read work/setcolor.txt each poll

--loop is for the palette panel: the caller drops "RRGGBB" in a file and this
process (already holding the process handle) applies it, so the per-change cost
is just the write.
"""
from __future__ import annotations

import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import probe3 as P3  # noqa: E402

RGB_OFF = 0x20
HSV_OFF = 0x3C
MAX_U32 = 4294967295.0
CMDFILE = Path(__file__).resolve().parent / "work" / "setcolor.txt"


def pack_rgb(r: int, g: int, b: int) -> bytes:
    return struct.pack("<III", *((c & 0xFF) * 0x01010101 for c in (r, g, b)))


def pack_hsv(h360: float, s100: float, v100: float) -> bytes:
    return struct.pack("<III", *(int(round(x * MAX_U32)) & 0xFFFFFFFF
                                 for x in (h360 / 360.0, s100 / 100.0, v100 / 100.0)))


def parse(argv) -> bytes:
    a = argv[0].lstrip("#")
    if len(a) == 6:
        r, g, b = int(a[0:2], 16), int(a[2:4], 16), int(a[4:6], 16)
    elif len(argv) >= 3:
        r, g, b = int(argv[0]), int(argv[1]), int(argv[2])
    else:
        raise SystemExit("usage: fastset.py RRGGBB | R G B | --loop")
    return pack_rgb(r, g, b)


class Setter:
    def __init__(self):
        self.p = P3.P(writable=True)
        _base, self.manager, _col = self.p.resolve()
        self.addr = self.manager + RGB_OFF
        self.hsv = self.manager + HSV_OFF

    def apply(self, rgb_bytes: bytes) -> float:
        t0 = time.perf_counter()
        ok = self.p.wr(self.addr, rgb_bytes)
        dt = (time.perf_counter() - t0) * 1000.0
        if not ok:
            raise RuntimeError("write failed err=%d" % self.p.last_err)
        return dt

    def apply_hsv_too(self, h360, s100, v100) -> None:
        # keep the mirrored HSV field truthful so color.py still reads reality
        self.p.wr(self.hsv, pack_hsv(h360, s100, v100))


def main(argv) -> int:
    if argv and argv[0] == "--loop":
        s = Setter()
        print("resident: manager=0x%X  rgb=0x%X" % (s.manager, s.addr), flush=True)
        last = None
        CMDFILE.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                txt = CMDFILE.read_text(encoding="ascii", errors="ignore").strip()
            except OSError:
                txt = ""
            if txt and txt != last:
                last = txt
                try:
                    data = parse([txt])
                    dt = s.apply(data)
                    print("set %s in %.3f ms" % (txt, dt), flush=True)
                except Exception as exc:      # keep the resident loop alive
                    print("skip %r: %s" % (txt, exc), flush=True)
            time.sleep(0.008)
        return 0

    if not argv:
        print(__doc__)
        return 2
    data = parse(argv)
    s = Setter()
    dt = s.apply(data)
    back = s.p.rd(s.addr, 12)
    print("manager = 0x%X  rgb @ +0x%X" % (s.manager, RGB_OFF))
    print("wrote   %s  (%.3f ms)" % (data.hex(" "), dt))
    print("readback %s  %s" % ((back or b"").hex(" "),
                               "OK" if back == data else "MISMATCH"))
    a, b, c = struct.unpack("<III", back)
    print("=> RGB(%d, %d, %d)" % (a >> 24, b >> 24, c >> 24))
    s.p.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

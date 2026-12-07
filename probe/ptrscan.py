"""指针反查：谁持有那块颜色内存。

思路转换
--------
前面一直在"按颜色值找内存"。结果是写不动的显示副本。既然这些是副本，那它们一定
被某个对象持有 —— 找到持有者，它旁边的字段才是真正的模型。

做法：
  1. 按当前 HSV 定位颜色三元组
  2. 查它所在的分配区（VirtualQueryEx 拿 AllocationBase / RegionSize）
  3. 在**全进程**里搜 8 字节值落在这个分配区内的位置 —— 那就是指向它的指针
  4. 把指针所在块的内容打出来（指针旁边通常就是同族字段）

同时排掉分配区自己内部的指针（链表/树结构会有大量自指针），只看外部持有者。
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as w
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

_k = ctypes.WinDLL("kernel32", use_last_error=True)


class MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", w.DWORD), ("__a", w.DWORD),
                ("RegionSize", ctypes.c_size_t), ("State", w.DWORD),
                ("Protect", w.DWORD), ("Type", w.DWORD), ("__b", w.DWORD)]


_k.VirtualQueryEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                              ctypes.POINTER(MBI), ctypes.c_size_t]

TYPE = {0x10000: "PRIVATE", 0x20000: "MAPPED", 0x40000: "IMAGE"}


def query(h, addr: int):
    hv = getattr(h, "value", h)
    mbi = MBI()
    if not _k.VirtualQueryEx(ctypes.c_void_p(hv), ctypes.c_void_p(addr),
                             ctypes.byref(mbi), ctypes.sizeof(mbi)):
        return None
    return mbi


def fmt_block(blob: bytes, base_addr: int, hits: dict[int, int]):
    lines = []
    for r in range(0, len(blob), 16):
        chunk = blob[r:r + 16]
        if len(chunk) < 16:
            break
        mark = ""
        for off in hits:
            if r <= off < r + 16:
                mark = "  <== 指针 %#x" % hits[off]
                break
        lines.append("    +%04x  %s  %s%s"
                     % (r, " ".join("%02x" % x for x in chunk),
                        "".join(chr(x) if 32 <= x < 127 else "." for x in chunk), mark))
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=float, required=True)
    ap.add_argument("--s", type=float, required=True)
    ap.add_argument("--v", type=float, required=True)
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
    ap.add_argument("--window", type=lambda x: int(x, 0), default=0x2000,
                    help="只在目标 ±这个范围内找指针，默认 8KB")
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
    print("当前色 H=%.2f S=%.2f V=%.2f" % (args.h, args.s, args.v))
    print()

    exp = (args.h / 360.0, args.s / 100.0, args.v / 100.0)
    tol = (0.010, 0.012, 0.012)
    hits, _spent, over = HS.find_triple(pid, exp, tol, 4, args.max_mb, "hsv_unit_f32")
    if over or not hits:
        print("没定位到唯一的 HSV 三元组（命中 0 或过多）。")
        return 1
    print("定位到 %d 处 HSV 三元组：" % len(hits))
    for addr, vals, lab in hits:
        print("   %#014x  %.5f %.5f %.5f" % (addr, vals[0], vals[1], vals[2]))
    print()

    try:
        h = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)

    for addr, _vals, _lab in hits:
        with h:
            mbi = query(h, addr)
            if mbi is None:
                print("%#x 查不到分配区" % addr)
                continue
            rbase = int(mbi.BaseAddress or 0)
            rsize = int(mbi.RegionSize or 0)
            alloc = int(mbi.AllocationBase or rbase)
            # 分配区不一定只有一段，从 AllocationBase 往后走，直到 AllocationBase 变了
            alloc_hi = alloc
            cur = alloc
            for _i in range(4096):
                m2 = query(h, cur)
                if m2 is None or int(m2.AllocationBase or 0) != alloc:
                    break
                alloc_hi = cur + int(m2.RegionSize or 0)
                cur = alloc_hi
            # 只关心颜色字段附近的指针：持有它的对象一定离它不远
            win = args.window
            lo, hi = addr - win, addr + win
            print("=" * 70)
            print("目标 %#x" % addr)
            print("   所在分段 %#x..%#x (prot=%#x)" % (rbase, rbase + rsize, mbi.Protect))
            print("   整个分配区 %#x..%#x  (%.0f KB)"
                  % (alloc, alloc_hi, (alloc_hi - alloc) / 1024.0))
            print("   只在目标 ±%d 字节内找指针" % win)

            parents: list[tuple[int, int]] = []
            far = 0
            spent = 0
            t0 = time.monotonic()
            for rb, rs in win32.regions(h):
                if spent >= args.max_mb * 1024 * 1024:
                    break
                off = 0
                while off < rs:
                    n = min(1 << 22, rs - off)
                    try:
                        chunk = win32.read(h, rb + off, n)
                    except win32.Win32Error:
                        off += n
                        continue
                    spent += n
                    m = len(chunk) - 8
                    i = 0
                    while i <= m:
                        val = struct.unpack_from("<Q", chunk, i)[0]
                        if lo <= val < hi:
                            pa = rb + off + i
                            if not (lo <= pa < hi):
                                parents.append((pa, val))
                        elif alloc <= val < alloc_hi:
                            far += 1
                        i += 8
                    off += n
            print("   扫描 %.0f MiB / %.1f 秒" % (spent / 1048576.0, time.monotonic() - t0))
            print("   附近指针 %d 个；指向该分配区其他位置 %d 个" % (len(parents), far))

            # 颜色字段周围的结构才是最要紧的：它前后是什么字段
            print()
            print("   ---- 颜色字段前后 0x200 字节 ----")
            try:
                near = win32.read(h, addr - 0x200, 0x240 + 12)
            except win32.Win32Error:
                near = None
            if near:
                rel = 0x200
                for r in range(0, len(near) - 16, 16):
                    if abs((r + 8) - rel) > 0x180:
                        continue
                    chunk = near[r:r + 16]
                    fs = struct.unpack("<4f", chunk)
                    is_ = struct.unpack("<4i", chunk)
                    mark = " <== 颜色" if r <= rel < r + 16 else ""
                    print("     %+#06x  %s | f32 %s | i32 %s%s"
                          % (r - rel, " ".join("%02x" % x for x in chunk),
                             " ".join("%9.4f" % x for x in fs),
                             " ".join("%11d" % x for x in is_), mark))

            seen_blocks = set()
            shown = 0
            for pa, val in sorted(parents):
                blk = pa & ~0x3F
                if blk in seen_blocks:
                    continue
                seen_blocks.add(blk)
                if shown >= 12:
                    continue
                shown += 1
                try:
                    blob = win32.read(h, blk, 64)
                except win32.Win32Error:
                    continue
                hitset = {pa - blk: val}
                print()
                print("   持有者块 %#014x（指针在 +%#x）" % (blk, pa - blk))
                for line in fmt_block(blob, blk, hitset):
                    print(line)
            if len(seen_blocks) > 12:
                print()
                print("   … 另有 %d 个持有者块" % (len(seen_blocks) - 12))
            print()

    print("完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

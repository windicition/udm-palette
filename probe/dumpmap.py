"""把颜色字段所在的整块映射内存 dump 下来，供离线解剖。

为什么这样做
------------
已经确认：进程里唯一随改色变化的就是一个 (H/360, S/100, V/100) 的 float 三元组，
而它住在**一块 MAPPED 映射内存**里（不是普通堆）。把它写成纯绿、读回验证成功，
软件却完全不理会 —— 说明它是只写不读的镜像。

那就把这块内存整个捞下来。它只有几百 KB，离线可以随便翻：
  · 字段周围是不是一个完整的颜色结构体（HSV 旁边有没有 RGB / Lab / CMYK）
  · 那些 RGB 成员是不是同步的（不同步就说明它们才是被读的那份，或者是缓存）
  · 有没有指向别处的指针（真正的模型可能在另一块内存里）

产物：
  outputs\\mapped.bin   —— 原始字节，起始地址写进日志
  outputs\\dump.txt     —— 字段附近 ±768 字节的 hex + f32 + i32 视图
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as w
import struct
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import locate as L  # noqa: E402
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
    ok = _k.VirtualQueryEx(ctypes.c_void_p(hv), ctypes.c_void_p(addr),
                           ctypes.byref(mbi), ctypes.sizeof(mbi))
    if not ok:
        return None
    return mbi


def dump_mapped(h, out_dir: Path, pid: int) -> None:
    """把进程里所有"读写型映射区"整块 dump 下来。

    为什么按区域而不是按值找：被测的那个颜色字段是**只写不读**的镜像 —— 我们写进去
    的值会一直留在那里，软件既不改它也不读它。所以"按当前颜色去找"会在我们写过之后
    失效（字段里是上次写的值，界面显示的是另一个值）。按区域 dump 就不受影响。
    """
    addr = 0
    limit = 1 << 47
    total = 0
    idx = 0
    print("== 枚举读写型 MAPPED 区域 ==")
    while addr < limit:
        mbi = query(h, addr)
        if mbi is None:
            break
        base = int(mbi.BaseAddress or 0)
        size = int(mbi.RegionSize or 0)
        if size <= 0:
            break
        mapped = (mbi.State == 0x1000 and mbi.Type == 0x20000
                  and (mbi.Protect & 0xFF) in (0x04, 0x08, 0x40))
        if mapped and 0x1000 <= size <= (4 << 20) and total < (48 << 20):
            try:
                blob = win32.read(h, base, size)
            except win32.Win32Error:
                blob = None
            if blob is not None:
                name = out_dir / ("map_%03d_%x.bin" % (idx, base))
                name.write_bytes(blob)
                print("  [%02d] %#014x  %7d 字节  prot=%#x  -> %s"
                      % (idx, base, size, mbi.Protect, name.name))
                total += size
                idx += 1
        addr = base + size
    print()
    print("共导出 %d 块，%.1f MB" % (idx, total / 1048576.0))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=float)
    ap.add_argument("--s", type=float)
    ap.add_argument("--v", type=float)
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
    ap.add_argument("--window", type=int, default=768, help="字段附近打印多少字节")
    ap.add_argument("--mapped", action="store_true",
                    help="不按值找，直接把所有读写型映射区 dump 下来")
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

    out_dir = Path(__file__).resolve().parent.parent / "outputs"
    out_dir.mkdir(exist_ok=True)

    if args.mapped:
        try:
            hh = win32.open_process(pid, win32.PROCESS_READ)
        except win32.Win32Error as exc:
            raise SystemExit("打开进程失败（需要管理员）：%s" % exc)
        with hh:
            dump_mapped(hh, out_dir, pid)
        print("完成。")
        return 0

    if args.h is None or args.s is None or args.v is None:
        print("非 --mapped 模式需要 --h --s --v")
        return 2
    print("当前颜色 H=%.0f S=%.0f V=%.0f" % (args.h, args.s, args.v))
    print()
    L._pid = pid
    hits = L.find(args.h, args.s, args.v, args.max_mb)
    if not hits:
        print("没定位到颜色字段。")
        return 1

    try:
        hh = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)

    out_dir = Path(__file__).resolve().parent.parent / "outputs"
    out_dir.mkdir(exist_ok=True)

    with hh:
        for addr, hsv in hits:
            mbi = query(hh.value, addr)
            if mbi is None:
                print("%#x  查不到区域信息" % addr)
                continue
            base = int(mbi.AllocationBase or mbi.BaseAddress or 0)
            size = int(mbi.RegionSize or 0)
            print("%#014x  H=%.2f S=%.2f V=%.2f  type=%s prot=%#x"
                  % (addr, hsv[0], hsv[1], hsv[2],
                     TYPE.get(mbi.Type, hex(mbi.Type)), mbi.Protect))
            print("            区域 base=%#x size=%#x (%.0f KB)" % (base, size, size / 1024.0))

            if size <= 0 or size > (16 << 20):
                print("            区域太大或异常，只 dump ±64KB")
                base = max(0, addr - 0x10000)
                size = 0x20000
            try:
                blob = win32.read(hh, base, size)
            except win32.Win32Error as exc:
                print("            读取失败：%s" % exc)
                continue

            name = "mapped_%x.bin" % addr
            (out_dir / name).write_bytes(blob)
            print("            已存 outputs\\%s  (%d 字节)" % (name, len(blob)))
            print("            BASE %#x" % base)

            rel = addr - base
            lo = max(0, rel - args.window)
            hi = min(len(blob), rel + 64 + args.window)
            print()
            print("---- 字段附近  %#x .. %#x (相对 BASE) ----" % (lo, hi))
            for r in range(lo, hi, 16):
                chunk = blob[r:r + 16]
                if len(chunk) < 16:
                    break
                fs = struct.unpack("<4f", chunk)
                is_ = struct.unpack("<4i", chunk)
                mark = " <== 颜色" if r <= rel < r + 16 else ""
                print("  +%06x  %s  | f32 %s | i32 %s%s"
                      % (r, " ".join("%02x" % x for x in chunk),
                         " ".join("%9.4f" % x for x in fs),
                         " ".join("%11d" % x for x in is_),
                         mark))
            print()

    print("完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

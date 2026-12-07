"""逐块差分：把"变了哪里"缩小到 64 字节粒度。

前面几轮的教训：
  · 页面级（4 KB）太粗，一页里既有颜色字段也有图像重绘，分不开；
  · 按颜色编码去搜，等于先假定答案的形状，假定错了就永远找不到。

这里只做一件事：把内存按 64 字节分块存校验，改一次色，找出**变了的块**，
再筛出**前后邻居都没变的孤立块**。图像重绘会连着改一大片，孤立的小改动才是
状态字段——颜色几乎一定在里面。

只存校验（每块 4 字节），1.8 GB 内存对应约 113 MB 文件，不用把整块内存落盘。
"""
from __future__ import annotations

import argparse
import struct
import sys
import time
import zlib
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import memscan  # noqa: E402
from cspaccel import win32  # noqa: E402

BLOCK = 64
READ = 1 << 20
MAGIC = b"BPG1"


def _tee(path: str):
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

    sys.stdout = _Tee(sys.stdout, open(path, "w", encoding="utf-8"))


def block_crcs(buf: bytes) -> bytes:
    """每 64 字节一个 crc32，返回 4*n 字节。"""
    out = bytearray()
    for i in range(0, len(buf) - BLOCK + 1, BLOCK):
        out += struct.pack("<I", zlib.crc32(buf[i:i + BLOCK]) & 0xFFFFFFFF)
    return bytes(out)


def snapshot(pid: int, path: Path, max_mb: int) -> int:
    total = 0
    try:
        h = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)
    started = time.monotonic()
    with h, open(path, "wb") as f:
        f.write(MAGIC)
        regions = [(b, s) for b, s in win32.regions(h)]
        f.write(struct.pack("<I", len(regions)))
        budget = max_mb * 1024 * 1024
        spent = 0
        for base, size in regions:
            nblocks = size // BLOCK
            f.write(struct.pack("<QQ", base, nblocks))
            off = 0
            written = 0
            while off < nblocks * BLOCK and spent < budget:
                n = min(READ, nblocks * BLOCK - off)
                n -= n % BLOCK
                if n <= 0:
                    break
                try:
                    buf = win32.read(h, base + off, n)
                except win32.Win32Error:
                    buf = bytes(n)
                f.write(block_crcs(buf))
                written += len(buf) // BLOCK
                off += n
                spent += n
            # 读不到的部分补零校验，保证文件结构与区块数一致
            while written < nblocks:
                take = min(nblocks - written, 16384)
                f.write(bytes(take * 4))
                written += take
            total += nblocks
    print("  快照 %.0f MiB / %d 块，%.1f 秒，文件 %.0f MB"
          % (total * BLOCK / 1048576.0, total, time.monotonic() - started,
             path.stat().st_size / 1048576.0))
    return total


def compare(pid: int, path: Path, max_mb: int):
    """返回 [(base, block_index, new_bytes)]，只含变化块。"""
    changed = []
    total = 0
    started = time.monotonic()
    with open(path, "rb") as f:
        if f.read(4) != MAGIC:
            raise SystemExit("快照文件格式不对")
        nregions = struct.unpack("<I", f.read(4))[0]
        try:
            h = win32.open_process(pid, win32.PROCESS_READ)
        except win32.Win32Error as exc:
            raise SystemExit("打开进程失败（需要管理员）：%s" % exc)
        with h:
            budget = max_mb * 1024 * 1024
            spent = 0
            for _r in range(nregions):
                base, nblocks = struct.unpack("<QQ", f.read(16))
                held = f.read(nblocks * 4)
                if len(held) < nblocks * 4:
                    break
                old = memoryview(held)
                off = 0
                while off < nblocks * BLOCK and spent < budget:
                    n = min(READ, nblocks * BLOCK - off)
                    n -= n % BLOCK
                    if n <= 0:
                        break
                    try:
                        buf = win32.read(h, base + off, n)
                        ok = True
                    except win32.Win32Error:
                        buf = bytes(n)
                        ok = False
                    if ok:
                        new = block_crcs(buf)
                        nb = len(buf) // BLOCK
                        for i in range(nb):
                            idx = off // BLOCK + i
                            if old[idx * 4:idx * 4 + 4] != new[i * 4:i * 4 + 4]:
                                changed.append((base, idx, buf[i * BLOCK:(i + 1) * BLOCK]))
                    off += n
                    spent += n
                    total += n // BLOCK
    print("  比了 %d 块，变 %d 块，%.1f 秒"
          % (total, len(changed), time.monotonic() - started))
    return changed


def isolated(changed, span=2):
    """只留邻居都没变的块：图像重绘会连成片，状态字段是孤立的。"""
    idx = {(b, i) for b, i, _x in changed}
    out = []
    for base, i, blob in changed:
        noisy = False
        for d in range(-span, span + 1):
            if d and (base, i + d) in idx:
                noisy = True
                break
        if not noisy:
            out.append((base, i, blob))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
    ap.add_argument("--file", default="")
    ap.add_argument("--log", default="")
    ap.add_argument("--limit", type=int, default=80)
    ap.add_argument("--baseline", type=float, default=3.0,
                    help="空闲基线秒数，用来扣掉软件自身的定时改动")
    args = ap.parse_args(argv)

    if args.log:
        _tee(args.log)

    try:
        pid, how = memscan.find_target(args.pid)
    except LookupError as exc:
        print(exc)
        return 2
    print("目标 pid=%d（%s）" % (pid, how))
    path = Path(args.file) if args.file else (
        Path(__file__).resolve().parent.parent / "outputs" / "blocks.bin")

    print()
    print("== 第一遍：给内存打块校验 ==")
    snapshot(pid, path, args.max_mb)

    print()
    print("== 基线：什么都不做，等 %.0f 秒再比一次 ==" % args.baseline)
    print("   （软件自己也在改内存：计时器、撤销栈、自动保存 —— 先量一下噪音）")
    time.sleep(args.baseline)
    noise_raw = compare(pid, path, args.max_mb)
    noise = {(b, i) for b, i, _x in noise_raw}
    print("   空闲期间就变了 %d 块，这些不算数" % len(noise))

    snapshot(pid, path, args.max_mb)

    print()
    print("== 现在去优动漫里改一次主色（改成和现在明显不同的颜色） ==")
    try:
        input("改好了按回车 ...")
    except EOFError:
        return 4

    print()
    print("== 第二遍：找出变了的块 ==")
    changed = compare(pid, path, args.max_mb)
    signal = [(b, i, blob) for b, i, blob in changed if (b, i) not in noise]
    print("  扣掉噪音后剩 %d 块" % len(signal))

    iso = isolated(signal)
    print("  其中孤立改动（前后邻居都没变）：%d 块" % len(iso))
    print()
    if not iso:
        print("  一块孤立的都没有。说明这次改色只动了大片缓冲区，没有小状态位。")
        return 1

    print("== 孤立改动清单（地址 / 64 字节内容）==")
    for base, i, blob in iso[:args.limit]:
        addr = base + i * BLOCK
        print()
        print("  %#014x" % addr)
        for r in range(0, BLOCK, 16):
            print("      %s  %s" % (" ".join("%02x" % b for b in blob[r:r + 16]),
                                    "".join(chr(b) if 32 <= b < 127 else "." for b in blob[r:r + 16])))
    if len(iso) > args.limit:
        print()
        print("  … 还有 %d 块" % (len(iso) - args.limit))
    print()
    print("共 %d 块孤立改动。把上面整段发我。" % len(iso))
    return 0


if __name__ == "__main__":
    sys.exit(main())

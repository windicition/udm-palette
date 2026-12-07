"""直接看原始字节差异：不再假设颜色编码。

上一轮（blockdiff2）用 334 种编码去套"旧颜色 → 新颜色"的跳变，0 命中。
这说明问题不在"哪份是权威"，而在**我们假设的编码根本不对**。

所以这一版不猜了：把上次存盘的旧内存（含内容）和当前内存逐块比，只留下
**局部改动**（整块 64 字节里变化的字节数 ≤ 32，且不连续成片）——图像重绘会连着
改一大片，状态字段只改几个字节。

然后把这些改动原样打出来：哪个偏移、旧几个字节、新几个字节。
有了旧值和新值（H126 S72 V37 → H300 S25 V82），编码可以肉眼反推。

不需要改颜色，直接跑。前提：软件没重启过（地址要和上次一样）。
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

BLOCK = 64
CHUNK = 1 << 22
MAGIC = b"BD2!"


def runs_of(old: bytes, new: bytes):
    out = []
    i = 0
    n = len(old)
    while i < n:
        if old[i] != new[i]:
            j = i
            while j < n and old[j] != new[j]:
                j += 1
            out.append((i, old[i:j], new[i:j]))
            i = j
        else:
            i += 1
    return out


def hexs(b: bytes) -> str:
    return " ".join("%02x" % x for x in b)


def asc(b: bytes) -> str:
    return "".join(chr(x) if 32 <= x < 127 else "." for x in b)


def decode(a: bytes, b: bytes) -> list[str]:
    """把一段旧->新的变化按几种常见类型解码，省得肉眼算。"""
    out = ["u8  " + " ".join("%d->%d" % (x, y) for x, y in zip(a, b))]
    n = len(a)
    if n % 4 == 0 and n <= 24:
        fa = struct.unpack("<%df" % (n // 4), a)
        fb = struct.unpack("<%df" % (n // 4), b)
        out.append("f32 " + " ".join("%.5g->%.5g" % (x, y) for x, y in zip(fa, fb)))
        ia = struct.unpack("<%di" % (n // 4), a)
        ib = struct.unpack("<%di" % (n // 4), b)
        out.append("i32 " + " ".join("%d->%d" % (x, y) for x, y in zip(ia, ib)))
    if n % 2 == 0 and n <= 16:
        ha = struct.unpack("<%dH" % (n // 2), a)
        hb = struct.unpack("<%dH" % (n // 2), b)
        out.append("u16 " + " ".join("%d->%d" % (x, y) for x, y in zip(ha, hb)))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int)
    ap.add_argument("--file", default="")
    ap.add_argument("--max-diff", type=int, default=32,
                    help="整块里最多允许变化的字节数")
    ap.add_argument("--max-mb", type=int, default=4096)
    ap.add_argument("--show", type=int, default=60, help="打印多少个块的完整 hex")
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

    path = Path(args.file) if args.file else (
        Path(__file__).resolve().parent.parent / "outputs" / "mem_old.bin")
    if not path.exists():
        print("找不到快照文件 %s" % path)
        return 2

    try:
        pid, how = memscan.find_target(args.pid)
    except LookupError as exc:
        print(exc)
        return 2
    print("目标 pid=%d（%s）" % (pid, how))
    print("快照 %s（%.0f MB）" % (path.name, path.stat().st_size / 1048576.0))
    print()

    try:
        h = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)

    localized: list[tuple[int, bytes, bytes]] = []
    changed = 0
    checked = 0
    unread = 0
    batch = max(1, CHUNK // BLOCK)
    started = time.monotonic()
    budget = args.max_mb * 1024 * 1024
    spent = 0

    with h, open(path, "rb") as f:
        if f.read(4) != MAGIC:
            raise SystemExit("快照文件不是 blockdiff2 生成的")
        nregions = struct.unpack("<I", f.read(4))[0]
        for _r in range(nregions):
            head = f.read(16)
            if len(head) < 16:
                break
            base, nblocks = struct.unpack("<QQ", head)
            done = 0
            while done < nblocks and spent < budget:
                cnt = min(batch, nblocks - done)
                oldbuf = f.read(cnt * (BLOCK + 1))
                if len(oldbuf) < cnt * (BLOCK + 1):
                    break
                addr = base + done * BLOCK
                size = cnt * BLOCK
                try:
                    cur = win32.read(h, addr, size)
                    if len(cur) != size:
                        cur = None
                except win32.Win32Error:
                    cur = None
                if cur is None:
                    unread += cnt
                    done += cnt
                    continue
                spent += size
                for k in range(cnt):
                    s = k * (BLOCK + 1)
                    o = oldbuf[s:s + BLOCK]
                    flag = oldbuf[s + BLOCK]
                    nw = cur[k * BLOCK:(k + 1) * BLOCK]
                    checked += 1
                    if flag == 0 or o == nw:
                        continue
                    changed += 1
                    rs = runs_of(o, nw)
                    total = sum(len(a) for _i, a, _b in rs)
                    if total <= args.max_diff and len(rs) <= 6:
                        localized.append((addr + k * BLOCK, o, nw))
                done += cnt

    print("比了 %d 块，其中 %d 块有变化，局部改动 %d 块，读不到 %d 块，%.1f 秒"
          % (checked, changed, len(localized), unread, time.monotonic() - started))
    print()

    if not localized:
        print("没有局部改动。可能软件重启过（地址全变了），或者颜色根本没写进内存。")
        return 1

    # 按"改动签名"归组：同样形状的改动很可能是同一类字段
    sig: dict[tuple, list[int]] = {}
    for addr, o, nw in localized:
        rs = runs_of(o, nw)
        key = tuple((i, len(a)) for i, a, _b in rs)
        sig.setdefault(key, []).append(addr)
    print("== 改动形状分布（偏移/长度 → 出现次数）==")
    for key, addrs in sorted(sig.items(), key=lambda kv: -len(kv[1]))[:20]:
        print("   %-40s %5d 处   例 %#x"
              % (",".join("%d/%d" % kv for kv in key), len(addrs), addrs[0]))
    print()

    order = sorted(localized)
    print("== 全部局部改动（每处给出旧→新，并顺带按几种类型解码）==")
    print()
    shown = 0
    for addr, o, nw in order:
        rs = runs_of(o, nw)
        print("  %#014x" % addr)
        for i, a, b in rs:
            print("      +%-3d  %-24s -> %s" % (i, hexs(a), hexs(b)))
            for line in decode(a, b):
                print("            %s" % line)
        if shown < args.show:
            shown += 1
            for r in range(0, BLOCK, 16):
                print("      旧 %s  %s" % (hexs(o[r:r + 16]), asc(o[r:r + 16])))
            for r in range(0, BLOCK, 16):
                print("      新 %s  %s" % (hexs(nw[r:r + 16]), asc(nw[r:r + 16])))
        print()

    print("共 %d 块局部改动。把上面整段发我。" % len(order))
    return 0


if __name__ == "__main__":
    sys.exit(main())

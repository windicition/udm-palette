"""页面级差分：不猜编码，先找出"你的操作改动了哪几页"。

前面两轮的教训：
  · 猜编码（hsv_u8 / f32 / u32 scaled）第一遍就零命中 —— 内部存的不是这些形状；
  · 逐字节找三连值会被**图像缓冲**淹掉（当前颜色刷满画布/缩略图，bgr 命中 99 万处）。

所以换成先定位"变化"，再在变化里找形状：

    1. 把进程所有可读内存按 4 KB 页打哈希，存下来
    2. 你在软件里改一次颜色
    3. 重新打哈希，**只在变了的页里**搜颜色

颜色字段不可能在没变的页里 —— 它的值变了。这一下就能把 1.2 GB 缩到几 MB，
图像缓冲那种"整块被重画"的页单独标出来，不参与判断。
"""
from __future__ import annotations

import argparse
import hashlib
import struct
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import findcolor as fc  # noqa: E402
import memscan  # noqa: E402
from cspaccel import win32  # noqa: E402

PAGE = 4096
BLOCK = 1 << 20
HASH_LEN = 8          # 取 blake2b 前 8 字节，够区分页面


def _log_tee(path: str):
    class _Tee:
        def __init__(self, *streams):
            self.streams = streams

        def write(self, s):
            for st in self.streams:
                try:
                    st.write(s)
                    st.flush()
                except Exception:
                    pass
            return len(s)

        def flush(self):
            for st in self.streams:
                try:
                    st.flush()
                except Exception:
                    pass

    sys.stdout = _Tee(sys.stdout, open(path, "w", encoding="utf-8"))


def hash_pages(pid: int, max_mb: int, progress=True) -> dict[int, bytes]:
    """addr -> 8 字节摘要，只覆盖 4 KB 对齐的整页。"""
    out: dict[int, bytes] = {}
    budget = max_mb * 1024 * 1024
    spent = 0
    started = time.monotonic()
    try:
        handle = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit(
            "打开进程失败：%s\n"
            "→ 优动漫多半是以管理员身份运行的，这个脚本也要「以管理员身份运行」。\n"
            "→ 如果已经是管理员还不行，说明是低权限环境读不了中/高完整性进程（Windows 强制策略）。"
            % exc)
    with handle as h:
        for base, size in win32.regions(h):
            if spent >= budget:
                break
            # 对齐到页边界
            start = (base + PAGE - 1) // PAGE * PAGE
            end = (base + size) // PAGE * PAGE
            off = start
            while off < end:
                n = min(BLOCK, end - off)
                try:
                    chunk = win32.read(h, off, n)
                except win32.Win32Error:
                    off += n
                    continue
                spent += n
                for i in range(0, len(chunk) - PAGE + 1, PAGE):
                    out[off + i] = hashlib.blake2b(
                        chunk[i:i + PAGE], digest_size=HASH_LEN).digest()
                off += n
    if progress:
        print("    打了 %.0f MiB / %d 页，%.1f 秒"
              % (spent / 1048576.0, len(out), time.monotonic() - started))
    return out


def save_pages(path: Path, pages: dict[int, bytes]) -> None:
    with open(path, "wb") as f:
        f.write(struct.pack("<Q", len(pages)))
        for addr, dig in pages.items():
            f.write(struct.pack("<Q", addr))
            f.write(dig)


def load_pages(path: Path) -> dict[int, bytes]:
    out: dict[int, bytes] = {}
    with open(path, "rb") as f:
        n = struct.unpack("<Q", f.read(8))[0]
        for _ in range(n):
            addr = struct.unpack("<Q", f.read(8))[0]
            out[addr] = f.read(HASH_LEN)
    return out


def tolerant_triplets(h: float, s: float, v: float) -> list[tuple[str, list[tuple[float, float, float]], float]]:
    """(名字, 三个分量, 容差)——浮点存储不可能逐位相等，必须给容差。"""
    h01, s01, v01 = h / 360.0, s / 100.0, v / 100.0
    h255, s255, v255 = h / 360.0 * 255.0, s / 100.0 * 255.0, v / 100.0 * 255.0
    return [
        ("f32 Hdeg,S01,V01", [h, s01, v01], 0.01),
        ("f32 Hdeg,S100,V100", [h, s, v], 0.6),
        ("f32 H01,S01,V01", [h01, s01, v01], 0.004),
        ("f32 H255,S255,V255", [h255, s255, v255], 0.5),
    ]


def extra_candidates(h: float, s: float, v: float) -> list[tuple[str, bytes]]:
    """上一轮漏掉的形态。"""
    import struct as _s
    r, g, b = fc.hsv_to_rgb_bytes(h, s, v)
    return [
        ("rgb_f32_unit", _s.pack("<3f", r / 255.0, g / 255.0, b / 255.0)),
        ("rgba_u8", bytes([r, g, b, 255])),
        ("bgra_u8", bytes([b, g, r, 255])),
        ("rgb_i32", _s.pack("<3i", r, g, b)),
    ]


def looks_like_image(buf: bytes, off: int) -> bool:
    """命中点是不是落在一段"重复像素"里。

    图像缓冲里同一个颜色会连续出现，这是判断"这不是字段、是被刷出来的图"最省
    事的办法：看它前后 4 字节是不是和它一样。
    """
    px = buf[off:off + 4]
    if len(px) < 4:
        return False
    prev = buf[off - 4:off] if off >= 4 else b""
    nxt = buf[off + 4:off + 8] if off + 8 <= len(buf) else b""
    return px == prev or px == nxt


def search_page(buf: bytes, triple: tuple[float, float, float], eps: float) -> list[int]:
    """在一页里找连续三个 float32 落在容差内的位置（4 字节对齐）。"""
    out = []
    a, b, c = triple
    n = len(buf) - 12
    for i in range(0, n, 4):
        x = struct.unpack_from("<f", buf, i)[0]
        if x != x or abs(x - a) > eps:
            continue
        y = struct.unpack_from("<f", buf, i + 4)[0]
        if abs(y - b) > eps:
            continue
        z = struct.unpack_from("<f", buf, i + 8)[0]
        if abs(z - c) > eps:
            continue
        out.append(i)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=float, default=200)
    ap.add_argument("--s", type=float, default=80)
    ap.add_argument("--v", type=float, default=30)
    ap.add_argument("--h2", type=float, default=300)
    ap.add_argument("--s2", type=float, default=20)
    ap.add_argument("--v2", type=float, default=90)
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
    ap.add_argument("--page-file", default="")
    ap.add_argument("--log", default="")
    args = ap.parse_args(argv)

    if args.log:
        _log_tee(args.log)

    try:
        pid, how = memscan.find_target(args.pid)
    except LookupError as exc:
        print(exc)
        return 2
    print("目标 pid=%d（%s）" % (pid, how))
    page_file = Path(args.page_file) if args.page_file else Path(
        __file__).resolve().parent.parent / "outputs" / "pages.bin"

    print()
    print("== 第零步：先把颜色设成一个已知值 ==")
    print("请在优动漫里把主色设成： H=%.0f  S=%.0f  V=%.0f" % (args.h, args.s, args.v))
    try:
        input("设好了按回车开始打哈希 ...")
    except EOFError:
        return 4

    print()
    print("== 第一遍：给整个进程打页面哈希 ==")
    before = hash_pages(pid, args.max_mb)
    page_file.parent.mkdir(parents=True, exist_ok=True)
    save_pages(page_file, before)
    print("    已存 %s" % page_file)

    print()
    print("请在优动漫里把主色改成： H=%.0f  S=%.0f  V=%.0f" % (args.h2, args.s2, args.v2))
    try:
        input("改好了按回车 ...")
    except EOFError:
        return 4

    print()
    print("== 第二遍：重新打哈希，找变了的页 ==")
    after = hash_pages(pid, args.max_mb)
    changed = [a for a in after if a not in before or before[a] != after[a]]
    print("    变了 %d 页（%.1f MiB）" % (len(changed), len(changed) * PAGE / 1048576.0))
    if not changed:
        print("    一页都没变 —— 颜色多半没提交（还在拖？没落到主色槽？）")
        return 1

    # 把相邻页合并成区间，便于阅读
    changed.sort()
    runs = []
    run_start = prev = changed[0]
    for a in changed[1:]:
        if a == prev + PAGE:
            prev = a
            continue
        runs.append((run_start, prev + PAGE))
        run_start = prev = a
    runs.append((run_start, prev + PAGE))
    print("    合并成 %d 段" % len(runs))

    print()
    print("== 在变了的页里搜新颜色 ==")
    exact = list(fc.candidates(args.h2, args.s2, args.v2)) + extra_candidates(args.h2, args.s2, args.v2)
    tolerant = tolerant_triplets(args.h2, args.s2, args.v2)
    found = 0
    image_hits = 0
    with win32.open_process(pid, win32.PROCESS_READ) as h:
        for start, end in runs:
            size = end - start
            try:
                buf = win32.read(h, start, size)
            except win32.Win32Error:
                continue
            hits: list[tuple[str, int]] = []
            for name, pat in exact:
                srch = 0
                while True:
                    i = buf.find(pat, srch)
                    if i < 0:
                        break
                    if looks_like_image(buf, i):
                        image_hits += 1
                    else:
                        hits.append((name, i))
                    srch = i + 1
            for name, triple, eps in tolerant:
                for i in search_page(buf, triple, eps):
                    if looks_like_image(buf, i):
                        image_hits += 1
                    else:
                        hits.append((name, i))
            if not hits:
                continue
            found += 1
            print()
            print("  段 %#x..%#x（%d 字节）" % (start, end, size))
            for name, off in hits[:6]:
                print("      %-20s 偏移 %#06x" % (name, off))
                lo = max(0, off - 32)
                blob = buf[lo:off + 48]
                for r in range(0, len(blob), 16):
                    mark = "<" if lo + r <= off < lo + r + 16 else " "
                    print("        %s %#014x  %s" % (
                        mark, start + lo + r,
                        " ".join("%02x" % b for b in blob[r:r + 16])))
            if len(hits) > 6:
                print("      … 还有 %d 处" % (len(hits) - 6))
    print()
    print("非图像候选段：%d 个；被判为图像像素而跳过的命中：%d 个" % (found, image_hits))
    return 0


if __name__ == "__main__":
    sys.exit(main())

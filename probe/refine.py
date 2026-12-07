"""两遍差分：定位"当前颜色"到底存在哪个地址。

思路很朴素，但比任何静态分析都可靠：

    颜色 A 扫一遍 -> 把所有可能的编码形态的命中地址记下来
    你改色 -> 颜色 B 再扫一遍
    A 和 B **同一编码、同一地址** 都命中的，才是那个被真正写入的字段

静态扫描会命中一堆"碰巧等于这个值的字节"（代码常量、别的图层、历史记录、
字体缓存……），差分能把它们全滤掉，因为这些字节不会跟着你的滑块动。

留下了还会把命中点前后的内存打出来 —— 看结构体形状能确认是不是颜色模型。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import findcolor as fc  # noqa: E402
import memscan  # noqa: E402
from cspaccel import win32  # noqa: E402

CHUNK = 1 << 20
CONTEXT = 48


def scan(h, pats, max_mb: int) -> dict[str, list[int]]:
    hits: dict[str, list[int]] = {name: [] for name, _p in pats}
    budget = max_mb * 1024 * 1024
    spent = 0
    started = time.monotonic()
    for base, size in win32.regions(h):
        if spent >= budget:
            break
        off = 0
        while off < size:
            n = min(CHUNK, size - off)
            try:
                chunk = win32.read(h, base + off, n)
            except win32.Win32Error:
                break
            spent += n
            for name, pat in pats:
                start = 0
                while True:
                    i = chunk.find(pat, start)
                    if i < 0:
                        break
                    hits[name].append(base + off + i)
                    start = i + 1
            off += n
    print("    扫 %.0f MiB，%.1f 秒" % (spent / 1048576.0, time.monotonic() - started))
    return hits


def dump(h, addr: int, span: int = CONTEXT) -> str:
    """把命中点附近的内存打成 hex，旁边标注命中位置。"""
    start = max(0, addr - span)
    try:
        blob = win32.read(h, start, span * 2)
    except win32.Win32Error:
        return "        （读不到上下文）"
    lines = []
    for row in range(0, len(blob), 16):
        abs_addr = start + row
        mark = "<" if abs_addr <= addr < abs_addr + 16 else " "
        hexs = " ".join("%02x" % b for b in blob[row:row + 16])
        lines.append("        %s %#014x  %-47s" % (mark, abs_addr, hexs))
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--h1", type=float, default=123)
    ap.add_argument("--s1", type=float, default=45)
    ap.add_argument("--v1", type=float, default=67)
    ap.add_argument("--h2", type=float, default=200)
    ap.add_argument("--s2", type=float, default=80)
    ap.add_argument("--v2", type=float, default=30)
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
    ap.add_argument("--log", help="同时把输出写进这个文件")
    args = ap.parse_args(argv)

    if args.log:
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

        log = open(args.log, "w", encoding="utf-8")
        sys.stdout = _Tee(sys.stdout, log)

    try:
        pid, how = memscan.find_target(args.pid)
    except LookupError as exc:
        print(exc)
        return 2
    print("目标 pid=%d（%s）" % (pid, how))

    try:
        handle = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        print("打开进程失败：%s" % exc)
        print("→ 优动漫若以管理员身份运行，这个脚本也要以管理员身份运行。")
        return 3

    with handle as h:
        print()
        print("== 第一遍：当前颜色 H=%.0f S=%.0f V=%.0f ==" % (args.h1, args.s1, args.v1))
        p1 = fc.candidates(args.h1, args.s1, args.v1)
        first = scan(h, p1, args.max_mb)
        n1 = sum(len(v) for v in first.values())
        for name, addrs in first.items():
            if addrs:
                print("    %-14s %d" % (name, len(addrs)))
        if n1 == 0:
            print("    一处都没命中 —— 编码形态不对，先别改色，告诉我。")
            return 1

        print()
        print("请在优动漫里把主色改成： H=%.0f  S=%.0f  V=%.0f" % (args.h2, args.s2, args.v2))
        print("（三个框直接输数字，改完别关窗口）")
        try:
            input("改好了按回车继续 ...")
        except EOFError:
            return 4

        print()
        print("== 第二遍：新颜色 H=%.0f S=%.0f V=%.0f ==" % (args.h2, args.s2, args.v2))
        p2 = fc.candidates(args.h2, args.s2, args.v2)
        second = scan(h, p2, args.max_mb)

        print()
        print("== 交集：两次都命中同一地址 ==")
        survivors = 0
        for name in first:
            common = sorted(set(first[name]) & set(second[name]))
            if not common:
                continue
            survivors += len(common)
            print()
            print("  %s  剩 %d 处" % (name, len(common)))
            for addr in common[:8]:
                print("    %#x" % addr)
                print(dump(h, addr))
            if len(common) > 8:
                print("    … 还有 %d 处" % (len(common) - 8))

        print()
        if survivors == 0:
            print("交集为空。可能原因：")
            print("  · 颜色改完没生效（还在拖动中/没落到主色槽）")
            print("  · 内部存的不是这个颜色，而是派生值（Lab、线性 RGB、预乘 alpha）")
            print("  · 两次扫描之间进程重新分配过那块内存")
            return 1
        print("合计 %d 处还活着 —— 这就是候选，把上面整段发我。" % survivors)
    return 0


if __name__ == "__main__":
    sys.exit(main())

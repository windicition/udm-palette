"""按"颜色跳变"找颜色字段：存全量旧内存，改色，再逐块比对。

为什么换这个方法
----------------
前几轮都是"按当前颜色的编码去搜"。结果是搜出一堆副本，而且分不清哪份是权威。
你指出关键：拾色器/色彩空间那份颜色和笔刷用的颜色是两份，软件自己改色时会在它
自己的代码里同步，从外部写只改到副本，同步不会发生。

所以换判据：不看"某个地方等于这个颜色"，而看 **"某个偏移从旧颜色编码变成了新颜色
编码"**。随机数据里出现一对精确对应的颜色跳变，概率基本为零。这个判据不依赖
"哪份是权威"，它会把**所有**颜色字段一次列出来 —— 包括笔刷那份。

做法
----
1. 把目标进程内存**完整存盘**（每块 64 字节内容 + 1 字节可读标记）。
2. 你去软件里把主色改成另一个明显的颜色。
3. 逐块比对：旧内容里有旧颜色的编码，且同一偏移的新内容是新颜色的编码 → 命中。

对每个命中，同时尝试 19 种编码和 ±1 的整数邻域，所以就算 RGB 取整差 1 也能命中。

用法：
    python -m probe.blockdiff2 --oh 0 --os 62 --ov 53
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

import multienc as M  # noqa: E402
import memscan  # noqa: E402
from cspaccel import win32  # noqa: E402

BLOCK = 64
CHUNK = 1 << 22          # 4 MiB
MAGIC = b"BD2!"


# ---------------------------------------------------------------- 编码对

def encodings_rgb(r: int, g: int, b: int):
    """给定精确 RGB 整数，返回 {编码名: bytes}。

    RGB 是整数，字节能精确对上 —— 比 HSV 浮点可靠得多。之前 HSV 那条路之所以
    全灭，很大一部分原因是软件存的是 0.35056，而我们算的是 0.35，最后几个字节就
    对不上，精确 find 永远命中不了。
    """
    r = max(0, min(255, r))
    g = max(0, min(255, g))
    b = max(0, min(255, b))
    hl, sl, ll = M.rgb_f_to_hsl(r / 255.0, g / 255.0, b / 255.0)
    L, A, B = M.rgb_f_to_lab(r / 255.0, g / 255.0, b / 255.0)
    return {
        "rgb_u8": bytes([r, g, b]),
        "bgr_u8": bytes([b, g, r]),
        "rgba_u8": bytes([r, g, b, 255]),
        "bgra_u8": bytes([b, g, r, 255]),
        "argb_u8": bytes([255, r, g, b]),
        "abgr_u8": bytes([255, b, g, r]),
        "rgb_i32": struct.pack("<3i", r, g, b),
        "bgr_i32": struct.pack("<3i", b, g, r),
        "rgba_i32": struct.pack("<4i", r, g, b, 255),
        "packed_00rgb": struct.pack("<I", (r << 16) | (g << 8) | b),
        "packed_argb": struct.pack("<I", (255 << 24) | (r << 16) | (g << 8) | b),
        "packed_bgr": struct.pack("<I", (b << 16) | (g << 8) | r),
        "rgb_u16": struct.pack("<3H", r * 257, g * 257, b * 257),
        "rgb_u16_256": struct.pack("<3H", r * 256, g * 256, b * 256),
        "rgb_f32_unit": struct.pack("<3f", r / 255.0, g / 255.0, b / 255.0),
        "rgb_f32_255": struct.pack("<3f", float(r), float(g), float(b)),
        "hsl_f32_unit": struct.pack("<3f", hl / 360.0, sl, ll),
        "lab_f32": struct.pack("<3f", L, A, B),
        "hex_lower": ("#%02x%02x%02x" % (r, g, b)).encode(),
        "hex_upper": ("#%02X%02X%02X" % (r, g, b)).encode(),
    }


def encoding_pairs_rgb(old_rgb, new_rgb):
    pairs = []
    seen = set()
    for dr in (-1, 0, 1):
        for dg in (-1, 0, 1):
            for db in (-1, 0, 1):
                eo = encodings_rgb(old_rgb[0] + dr, old_rgb[1] + dg, old_rgb[2] + db)
                en = encodings_rgb(new_rgb[0] + dr, new_rgb[1] + dg, new_rgb[2] + db)
                for name in eo:
                    if name.startswith(("rgb_f32", "hsl_f32", "lab_", "hex_")):
                        if (dr, dg, db) != (0, 0, 0):
                            continue
                    key = (eo[name], en[name])
                    if key in seen or eo[name] == en[name]:
                        continue
                    seen.add(key)
                    pairs.append((name, eo[name], en[name]))
    return pairs


def encodings(h: float, s: float, v: float, dr: int, dg: int, db: int):
    """返回 {编码名: bytes}。整数编码会套用 (dr,dg,db) 的 ±1 偏移。"""
    rf, gf, bf = M.hsv_to_rgb_f(h, s, v)
    r = max(0, min(255, int(round(rf * 255)) + dr))
    g = max(0, min(255, int(round(gf * 255)) + dg))
    b = max(0, min(255, int(round(bf * 255)) + db))
    hl, sl, ll = M.rgb_f_to_hsl(r / 255.0, g / 255.0, b / 255.0)
    L, A, B = M.rgb_f_to_lab(r / 255.0, g / 255.0, b / 255.0)

    out: dict[str, bytes] = {
        "rgb_u8": bytes([r, g, b]),
        "bgr_u8": bytes([b, g, r]),
        "rgba_u8": bytes([r, g, b, 255]),
        "bgra_u8": bytes([b, g, r, 255]),
        "argb_u8": bytes([255, r, g, b]),
        "abgr_u8": bytes([255, b, g, r]),
        "rgb_i32": struct.pack("<3i", r, g, b),
        "bgr_i32": struct.pack("<3i", b, g, r),
        "rgba_i32": struct.pack("<4i", r, g, b, 255),
        "packed_00rgb": struct.pack("<I", (r << 16) | (g << 8) | b),
        "packed_argb": struct.pack("<I", (255 << 24) | (r << 16) | (g << 8) | b),
        "packed_bgr": struct.pack("<I", (b << 16) | (g << 8) | r),
        "rgb_u16": struct.pack("<3H", r * 257, g * 257, b * 257),
        "rgb_f32_unit": struct.pack("<3f", r / 255.0, g / 255.0, b / 255.0),
        "rgb_f32_255": struct.pack("<3f", float(r), float(g), float(b)),
        "hsv_f32_unit": struct.pack("<3f", h / 360.0, s / 100.0, v / 100.0),
        "hsv_f32_deg": struct.pack("<3f", float(h), float(s), float(v)),
        "hsl_f32_unit": struct.pack("<3f", hl / 360.0, sl, ll),
        "lab_f32": struct.pack("<3f", L, A, B),
        "hsv_i32_deg": struct.pack("<3i", int(h), int(s), int(v)),
        "hsv_u32_scaled": struct.pack(
            "<3I", int(round(h / 360 * M.MAXU32)),
            int(round(s / 100 * M.MAXU32)), int(round(v / 100 * M.MAXU32))),
        "hex_lower": ("#%02x%02x%02x" % (r, g, b)).encode(),
        "hex_upper": ("#%02X%02X%02X" % (r, g, b)).encode(),
    }
    return out


def encoding_pairs(old, new):
    """所有 (名字, 旧字节, 新字节) 组合。整数编码展开 ±1，浮点只取精确值。"""
    pairs = []
    for dr in (-1, 0, 1):
        for dg in (-1, 0, 1):
            for db in (-1, 0, 1):
                eo = encodings(*old, dr, dg, db)
                en = encodings(*new, dr, dg, db)
                for name in eo:
                    if name.startswith(("rgb_f32", "hsv_f32", "hsl_f32", "lab_",
                                        "hsv_u32", "hex_")):
                        if (dr, dg, db) != (0, 0, 0):
                            continue
                    pairs.append((name, eo[name], en[name]))
    # 去重
    seen = set()
    uniq = []
    for name, ob, nb in pairs:
        key = (ob, nb)
        if key in seen:
            continue
        seen.add(key)
        uniq.append((name, ob, nb))
    return uniq


# ---------------------------------------------------------------- 快照

def snapshot(pid: int, path: Path, max_mb: int) -> int:
    budget = max_mb * 1024 * 1024
    total = 0
    started = time.monotonic()
    try:
        h = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)
    with h, open(path, "wb") as f:
        f.write(MAGIC)
        regions = list(win32.regions(h))
        f.write(struct.pack("<I", len(regions)))
        spent = 0
        for base, size in regions:
            if spent >= budget:
                break
            n = (size // BLOCK) * BLOCK
            n = min(n, budget - spent)
            n = (n // BLOCK) * BLOCK
            if n <= 0:
                continue
            f.write(struct.pack("<QQ", base, n // BLOCK))
            got = 0
            off = 0
            while off < n:
                m = min(CHUNK, n - off)
                try:
                    buf = win32.read(h, base + off, m)
                    flag = 1
                except win32.Win32Error:
                    buf = bytes(m)
                    flag = 0
                for i in range(0, m, BLOCK):
                    f.write(buf[i:i + BLOCK])
                    f.write(bytes([flag]))
                got += m
                off += m
            spent += n
            total += n
    print("  存盘 %.0f MiB，%.1f 秒，文件 %.0f MB"
          % (total / 1048576.0, time.monotonic() - started,
             path.stat().st_size / 1048576.0))
    return total


def compare(pid: int, path: Path, pairs, max_mb: int):
    budget = max_mb * 1024 * 1024
    found: list[tuple[int, int, str, bytes, bytes]] = []
    checked = 0
    started = time.monotonic()
    try:
        h = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)
    batch = max(1, CHUNK // BLOCK)
    with h, open(path, "rb") as f:
        if f.read(4) != MAGIC:
            raise SystemExit("快照文件格式不对")
        nregions = struct.unpack("<I", f.read(4))[0]
        spent = 0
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
                    return found
                addr = base + done * BLOCK
                size = cnt * BLOCK
                try:
                    cur = win32.read(h, addr, size)
                    if len(cur) != size:
                        cur = None
                except win32.Win32Error:
                    cur = None
                if cur is not None:
                    spent += size
                    for k in range(cnt):
                        s = k * (BLOCK + 1)
                        o = oldbuf[s:s + BLOCK]
                        flag = oldbuf[s + BLOCK]
                        nw = cur[k * BLOCK:(k + 1) * BLOCK]
                        checked += 1
                        if flag == 0 or o == nw:
                            continue
                        hit = False
                        for name, ob, nb in pairs:
                            if len(ob) != len(nb):
                                continue
                            pos = o.find(ob)
                            while pos >= 0:
                                if nw[pos:pos + len(nb)] == nb:
                                    found.append((addr + k * BLOCK, pos, name, o, nw))
                                    hit = True
                                    break
                                pos = o.find(ob, pos + 1)
                            if hit:
                                break
                done += cnt
    print("  比了 %d 块，%.1f 秒" % (checked, time.monotonic() - started))
    return found


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--oh", type=float)
    ap.add_argument("--os", type=float)
    ap.add_argument("--ov", type=float)
    ap.add_argument("--orgb", nargs=3, type=int, metavar=("R", "G", "B"))
    ap.add_argument("--nh", type=float)
    ap.add_argument("--ns", type=float)
    ap.add_argument("--nv", type=float)
    ap.add_argument("--nrgb", nargs=3, type=int, metavar=("R", "G", "B"))
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
    ap.add_argument("--log", default="")
    args = ap.parse_args(argv)

    rgb_mode = args.orgb is not None
    if not rgb_mode and (args.oh is None or args.os is None or args.ov is None):
        print("要么给 --oh --os --ov（HSV），要么给 --orgb R G B")
        return 2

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
    if rgb_mode:
        print("旧颜色 RGB = %d, %d, %d" % tuple(args.orgb))
    else:
        print("旧颜色 H=%.0f S=%.0f V=%.0f" % (args.oh, args.os, args.ov))
    print()

    path = Path(__file__).resolve().parent.parent / "outputs" / "mem_old.bin"
    try:
        import shutil
        free = shutil.disk_usage(str(path.parent)).free
    except Exception:
        free = 4 << 30
    cap = int((free - (256 << 20)) * 64 // 65)
    if cap < (48 << 20):
        print("磁盘空间不够（只剩 %.0f MB）。先清空 outputs 目录再跑。" % (free / 1048576))
        return 5
    if args.max_mb * (1 << 20) > cap:
        mb = max(32, cap >> 20)
        print("磁盘只剩 %.0f MB，扫描上限自动降到 %d MB（够用，颜色字段都在前面）"
              % (free / 1048576, mb))
        args.max_mb = mb
    print()
    print("== 第一遍：把内存完整存盘（这次的快照含内容，不只校验值）==")
    snapshot(pid, path, args.max_mb)

    print()
    print("== 现在去软件里把主色改成另一个明显的颜色 ==")
    if rgb_mode:
        print("   把调色面板切到 RGB，直接把三个数改成差别很大的值")
    else:
        print("   要求：色相、明度都和现在差得远（比如现在偏红，就改成一个亮的蓝色）")

    if rgb_mode:
        if args.nrgb is not None:
            new_rgb = tuple(args.nrgb)
        else:
            try:
                txt = input("改好之后输入新的 R G B，用空格分开：").strip()
            except EOFError:
                return 4
            parts = txt.replace(",", " ").split()
            if len(parts) != 3:
                print("需要三个数")
                return 2
            new_rgb = tuple(int(x) for x in parts)
        old_rgb = tuple(args.orgb)
        pairs = encoding_pairs_rgb(old_rgb, new_rgb)
        print()
        print("旧 RGB %s  →  新 RGB %s" % (old_rgb, new_rgb))
    else:
        if args.nh is not None:
            nh, ns, nv = args.nh, args.ns, args.nv
        else:
            try:
                txt = input("改好之后输入新的 H S V，用空格分开：").strip()
            except EOFError:
                return 4
            parts = txt.replace(",", " ").split()
            if len(parts) != 3:
                print("需要三个数")
                return 2
            nh, ns, nv = (float(x) for x in parts)
        old = (args.oh, args.os, args.ov)
        new = (nh, ns, nv)
        pairs = encoding_pairs(old, new)
        print()
        print("旧 H%.0f S%.0f V%.0f  →  新 H%.0f S%.0f V%.0f"
              % (old + new))
    print("编码组合 %d 组" % len(pairs))
    print()
    print("== 第二遍：找「旧编码 → 新编码」的同一偏移跳变 ==")
    found = compare(pid, path, pairs, args.max_mb)

    if not found:
        print()
        print("一块都没有。说明颜色不是以这些编码中的任何一种存放的。")
        return 1

    print()
    print("命中 %d 处" % len(found))
    print()
    seen_addr = set()
    for addr, pos, name, o, nw in found:
        print("  %#014x  +%-3d  %-16s" % (addr, pos, name))
        if addr in seen_addr:
            continue
        seen_addr.add(addr)
        for r in range(0, BLOCK, 16):
            print("      旧 %s  %s"
                  % (" ".join("%02x" % x for x in o[r:r + 16]),
                     "".join(chr(x) if 32 <= x < 127 else "." for x in o[r:r + 16])))
        for r in range(0, BLOCK, 16):
            print("      新 %s  %s"
                  % (" ".join("%02x" % x for x in nw[r:r + 16]),
                     "".join(chr(x) if 32 <= x < 127 else "." for x in nw[r:r + 16])))
        print()
    print("共 %d 处跳变。把上面整段发我。" % len(found))
    return 0


if __name__ == "__main__":
    sys.exit(main())

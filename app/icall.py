"""Call an arbitrary function inside the app, on the app's UI thread.

The earlier chain (write saver + broadcast, then hijack the wheel widget's notify,
then retry invalidates for ~0.5 s) takes about 1.5 s end to end, so 优动漫's own
panel always trails the brush by a change or two.

Reading exe+0x159DD30 showed what the app itself does:

    if (r9d != 0) {
        model->0x70 = index;                 // current colour index
        lock(model->0x90);
        if (arg6 != 0) ...
        update(&saver[index]);               // 0x16807A0 -- the real panel update
    } else {
        if (arg6 != 0) model->notifyFull();  // 0x159E490
        else           model->notifyRing();  // 0x159E430
    }

So the panel update is `exe+0x16807A0(rcx = &saver[index])`, one pointer, no PWColor
object needed -- PWColor is a refcounted class that cannot be faked with a plain HSV
triple (that is why calling 0x159DD30 with one silently did nothing).

Commands:
    icall.py panel RRGGBB   write saver[index] HSV, then 0x16807A0(saver) on the UI
                            thread, and report how long the app took
    icall.py raw RVA --rcx A [--rdx B] [--r8 C] [--r9 D] [--a5 E] [--a6 F] [--a7 G]
                            call any function with these arguments
"""
from __future__ import annotations

import colorsys
import ctypes
import ctypes.wintypes as wt
import json
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import probe3 as P3      # noqa: E402
import uicall as U       # noqa: E402

# 本仓库不自带 pylibs：在脚本目录及其上一级找 pylibs，存在才加进 sys.path。
for _base in (Path(__file__).resolve().parent, Path(__file__).resolve().parent.parent):
    _lib = _base / "pylibs"
    if _lib.is_dir():
        sys.path.insert(0, str(_lib))

try:
    import keystone  # noqa: E402
except ImportError as _exc:  # 公开仓库不打包依赖
    raise SystemExit(
        "缺少 keystone 模块：请先 pip install keystone-engine，"
        "或把 pylibs\\ 目录放到本文件同级/上一级（见 README）。"
    ) from _exc

k32 = P3.k32
CAVE_SIZE = 0x8000
STACK_TOP = 0x7F00
SENT_OFF = 0x1100
BUF_OFF = 0x1200
SENTINEL = 0xDEADBEEF
MEM_COMMIT_RESERVE = 0x3000
PAGE_EXECUTE_READWRITE = 0x40
CTX_FLAGS = 0x30
CTX_RSP = 0x98
CTX_RIP = 0xF8
CONTEXT_FULL = 0x0010000B

PANEL_UPDATE_RVA = 0x16807A0
NOTIFY_RVA = 0x159E490        # dispatches the model HSV-changed signal
SAVER_STRIDE = 0x58
SAVER_HSV_OFF = 0x2C
MAX_U32 = 4294967295.0
SG_CACHE = Path(__file__).resolve().parent / "work" / "sg.json"
# 4.0.5 个人版的偏移，仅在登记表读不到时兜底
FALLBACK_RVAS = {"global_obj": 0x4AE73B0, "model_vt": 0x3BFE068,
                 "manager_vt": 0x3C02DF8, "setter": 0x159DD30,
                 "panel_update": 0x16807A0, "notify": 0x159E490,
                 "wheel_ctrl_vt": 0x3C0E6E0}


def layout_rvas(p):
    """当前构建的偏移表（个人版 / EX 各一套）。"""
    try:
        import layout
        return layout.entry(p)[0]
    except Exception:
        return FALLBACK_RVAS
T_START = time.time()


def build_stub(cave: int, calls: list) -> bytes:
    """Save volatiles, run each (fn, args) on the *thread's own stack*, restore.

    Two constraints paid for with crashes (2026-11-03/04):

    * The colour-change event dispatch lands in exe+0x2E16A0, whose prologue is
      `sub rsp, 0x2ed98` -- a 191 KB frame.  Switching rsp onto a small private
      cave stack ran straight off the end of it and killed the app the moment the
      signal actually fired (0xC0000005 at exe+0x2E16CB).  Use the app's own 1 MB
      thread stack instead.
    * The call site must have rsp == 0 (mod 16).  `sub rsp, 0x38` left 8 (mod 16)
      and the first aligned SSE store downstream (`movaps [rsp+0x40], xmm0` at
      exe+0x18A4813) faulted.  0x40 keeps alignment and still leaves the 32-byte
      shadow space plus the three stack args.
    """
    s = 0x1000
    asm = f"""
        push r11
        mov r11, 0x{cave:X}
        pop qword ptr [r11 + 0x{s + 0x00:X}]
        mov qword ptr [r11 + 0x{s + 0x08:X}], rax
        mov qword ptr [r11 + 0x{s + 0x10:X}], rcx
        mov qword ptr [r11 + 0x{s + 0x18:X}], rdx
        mov qword ptr [r11 + 0x{s + 0x20:X}], r8
        mov qword ptr [r11 + 0x{s + 0x28:X}], r9
        mov qword ptr [r11 + 0x{s + 0x30:X}], r10
        mov qword ptr [r11 + 0x{s + 0x40:X}], rsp
        pushfq
        pop rax
        mov qword ptr [r11 + 0x{s + 0x38:X}], rax
{{body}}
        mov r11, 0x{cave:X}
        mov dword ptr [r11 + 0x{SENT_OFF:X}], 0x{SENTINEL:X}
        push qword ptr [r11 + 0x{s + 0x38:X}]
        popfq
        mov rax, qword ptr [r11 + 0x{s + 0x08:X}]
        mov rcx, qword ptr [r11 + 0x{s + 0x10:X}]
        mov rdx, qword ptr [r11 + 0x{s + 0x18:X}]
        mov r8, qword ptr [r11 + 0x{s + 0x20:X}]
        mov r9, qword ptr [r11 + 0x{s + 0x28:X}]
        mov r10, qword ptr [r11 + 0x{s + 0x30:X}]
        mov rsp, qword ptr [r11 + 0x{s + 0x40:X}]
        mov r11, qword ptr [r11 + 0x{s + 0x00:X}]
        ret
    """
    body = []
    for fn, args in calls:
        a = list(args) + [0] * (7 - len(args))
        body.append("        mov r11, rsp")
        body.append("        and rsp, -16")
        body.append("        sub rsp, 0x40")
        body.append("        mov rcx, 0x%X" % (a[0] & 0xFFFFFFFFFFFFFFFF))
        body.append("        mov rdx, 0x%X" % (a[1] & 0xFFFFFFFFFFFFFFFF))
        body.append("        mov r8, 0x%X" % (a[2] & 0xFFFFFFFFFFFFFFFF))
        body.append("        mov r9, 0x%X" % (a[3] & 0xFFFFFFFFFFFFFFFF))
        body.append("        mov qword ptr [rsp + 0x20], 0x%X" % (a[4] & 0xFFFFFFFFFFFFFFFF))
        body.append("        mov qword ptr [rsp + 0x28], 0x%X" % (a[5] & 0xFFFFFFFFFFFFFFFF))
        body.append("        mov qword ptr [rsp + 0x30], 0x%X" % (a[6] & 0xFFFFFFFFFFFFFFFF))
        body.append("        mov rax, 0x%X" % fn)
        body.append("        call rax")
        body.append("        mov rsp, r11")
    asm = asm.replace("{body}", "\n".join(body))
    ks = keystone.Ks(keystone.KS_ARCH_X86, keystone.KS_MODE_64)
    code, _n = ks.asm(asm)
    return bytes(code)


def cached_model(p, base):
    """Model object, cached in work/sg.json so only the first call after an app
    restart pays the 2.3 s pointer scan. Not writing the cache back here was the
    last 3 s of latency: commit.cmd no longer runs setglobal.py, so nothing else
    refreshed that file."""
    want = base + layout_rvas(p)["model_vt"]
    data = {}
    try:
        data = json.loads(SG_CACHE.read_text())
    except Exception:
        data = {}
    if data.get("pid") == p.pid:
        got = [int(x) for x in data.get("models", [])]
        if got and all(p.q(a) == want for a in got):
            print("model from cache  [no scan]")
            return got[0]
    t0 = time.time()
    blocks = p.scan({"vt": struct.pack("<Q", want)})["vt"]
    print("model scan: %.1f s  (%d found)" % (time.time() - t0, len(blocks)))
    if blocks:
        data = {} if data.get("pid") != p.pid else data
        data["pid"] = p.pid
        data["models"] = blocks
        try:
            SG_CACHE.parent.mkdir(parents=True, exist_ok=True)
            SG_CACHE.write_text(json.dumps(data))
        except Exception as exc:
            print("cannot cache model: %s" % exc)
    return blocks[0] if blocks else 0


def hijack(p, tid, calls, wait_ms=3000, label="call"):
    """Suspend the UI thread, run `fn(args)` in a stub, resume, wait for return."""
    hwnd, _tid, _t = U.find_hwnd(p.pid)
    h = k32.OpenProcess(0x0020 | 0x0008 | 0x0400 | 0x0010, False, p.pid)
    cave = k32.VirtualAllocEx(h, None, CAVE_SIZE, MEM_COMMIT_RESERVE, PAGE_EXECUTE_READWRITE)
    if not cave:
        print("VirtualAllocEx failed err=%d" % ctypes.get_last_error())
        return None
    stub = build_stub(cave, calls)
    if not (p.wr(cave, stub) and p.wr(cave + SENT_OFF, b"\x00" * 4)) \
            or p.rd(cave, len(stub)) != stub:
        print("cannot prepare cave err=%d" % p.last_err)
        return None
    th = k32.OpenThread(0x0002 | 0x0008 | 0x0010 | 0x0040, False, tid)
    if not th:
        print("OpenThread failed err=%d" % ctypes.get_last_error())
        return None
    raw = ctypes.create_string_buffer(0x500 + 16)
    addr = ctypes.addressof(raw)
    aligned = (addr + 15) & ~15
    off = aligned - addr
    ctx = ctypes.cast(aligned, ctypes.c_void_p)
    struct.pack_into("<I", raw, off + CTX_FLAGS, CONTEXT_FULL)
    prev = k32.SuspendThread(th)
    if prev == 0xFFFFFFFF or not k32.GetThreadContext(th, ctx):
        print("suspend/context failed err=%d" % ctypes.get_last_error())
        if prev != 0xFFFFFFFF:
            k32.ResumeThread(th)
        return None
    rsp = struct.unpack_from("<Q", raw, off + CTX_RSP)[0]
    rip = struct.unpack_from("<Q", raw, off + CTX_RIP)[0]
    if not p.wr(rsp - 8, struct.pack("<Q", rip)):
        print("cannot write return address")
        k32.ResumeThread(th)
        return None
    struct.pack_into("<Q", raw, off + CTX_RSP, rsp - 8)
    struct.pack_into("<Q", raw, off + CTX_RIP, cave)
    if not k32.SetThreadContext(th, ctx):
        print("SetThreadContext failed err=%d" % ctypes.get_last_error())
        k32.ResumeThread(th)
        return None
    t0 = time.time()
    k32.ResumeThread(th)
    got, dead = 0, None
    while (time.time() - t0) * 1000 < wait_ms:
        s = p.rd(cave + SENT_OFF, 4)
        if len(s) != 4:
            dead = (time.time() - t0) * 1000
            break
        got = struct.unpack("<I", s)[0]
        if got == SENTINEL:
            break
        time.sleep(0.005)
    dt = (time.time() - t0) * 1000
    if got == SENTINEL:
        print("%s RETURNED  (%.1f ms)" % (label, dt))
    elif dead:
        print("%s PROCESS DIED after %.1f ms" % (label, dead))
    else:
        print("%s STILL INSIDE after %d ms" % (label, wait_ms))
    k32.CloseHandle(th)
    k32.CloseHandle(h)
    return dt if got == SENTINEL else None


def main(argv) -> int:
    if not argv or argv[0] not in ("panel", "raw", "warm"):
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]

    def opt(name, default=None):
        if name in rest:
            i = rest.index(name)
            if i + 1 < len(rest):
                return rest[i + 1]
        return default

    want = None
    if cmd == "panel":
        a = (rest[0] if rest else "").lstrip("#")
        if len(a) != 6:
            print("need RRGGBB")
            return 2
        r, g, b = int(a[0:2], 16), int(a[2:4], 16), int(a[4:6], 16)
        want = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
        print("target RGB(%d,%d,%d) H=%.2f S=%.2f V=%.2f"
              % (r, g, b, want[0] * 360, want[1] * 100, want[2] * 100))

    p = P3.P(writable=True)
    try:
        base, manager, _col = p.resolve()
        hwnd, tid, title = U.find_hwnd(p.pid)
        if not tid:
            print("no UI thread")
            return 1

        if cmd == "warm":
            # 先核对这份 exe 的布局。EX 版是单独编译的，偏移不一定一样；
            # 核对不过就写进 sg.json，让面板显示"未登记的构建"而不是乱读。
            try:
                import layout
                lay = layout.verify(p)
            except Exception as exc:
                lay = {"ok": False, "why": "layout check failed: %s" % exc}
            print("build   : %s %s  ts=%s soi=%s size=%s"
                  % (lay.get("product", ""), lay.get("version", ""),
                     lay.get("timestamp", ""), lay.get("sizeofimage", ""),
                     lay.get("filesize", "")))
            print("layout  : %s  (%s)" % ("OK" if lay.get("ok") else "MISMATCH",
                                          lay.get("why", "")))

            model = cached_model(p, base)
            # 色轮控件的地址也一并缓存：panel2 要靠它读"面板显示的那份颜色"。
            widget = U.locate_widget(p, base)
            try:
                data = json.loads(SG_CACHE.read_text()) if SG_CACHE.exists() else {}
            except Exception:
                data = {}
            data["pid"] = p.pid
            data.setdefault("models", [model] if model else [])
            data["widget"] = widget
            data["layout"] = lay
            data["rvas"] = lay.get("rvas")
            # 写成纯 ASCII：PowerShell 5.1 的 Get-Content 会把无 BOM 的 UTF-8 当 GBK 读
            SG_CACHE.write_text(json.dumps(data))
            print("warm: model=0x%X  widget=0x%X" % (model, widget))
            if widget:
                fl = p.rd(widget + 0x80, 12)
                if fl:
                    h, s, v = struct.unpack("<fff", fl)
                    print("widget floats  H=%.1f  S=%.1f  V=%.1f" % (h * 360, s * 100, v * 100))
            print("total %.0f ms" % ((time.time() - T_START) * 1000))
            return 0

        if cmd == "panel":
            model = cached_model(p, base)
            if not model:
                print("colour model not found")
                return 1
            idx = struct.unpack("<I", p.rd(model + 0x70, 4))[0]
            saver = p.q(model + 0x58) + idx * SAVER_STRIDE
            print("model   = 0x%X  idx=%d  saver=0x%X" % (model, idx, saver))
            fl = struct.pack("<III", *[int(round(x * MAX_U32)) & 0xFFFFFFFF for x in want])
            print("saver +0x%02X = %s  %s"
                  % (SAVER_HSV_OFF, fl.hex(" "),
                     "OK" if p.wr(saver + SAVER_HSV_OFF, fl) else "FAIL"))
            rgb = struct.pack("<III", *((c & 0xFF) * 0x01010101 for c in (r, g, b)))
            print("brush +0x20 = %s  %s"
                  % (rgb.hex(" "), "OK" if p.wr(manager + 0x20, rgb) else "FAIL"))
            midx = struct.unpack("<i", p.rd(manager + 8, 4))[0]
            print("manager+0x08 index = %d" % midx)
            if midx != 0:
                print("  -> forcing 0: %s" % ("OK" if p.wr(manager + 8, struct.pack("<i", 0)) else "FAIL"))
            # manager+0x3C is entry0+0x2C: the HSV of the manager current entry
            print("  entry0 HSV -> %s" % ("OK" if p.wr(manager + 0x3C, fl) else "FAIL"))
            rv = layout_rvas(p)
            fn = base + rv["panel_update"]
            print("calling exe+0x%X(saver) on UI thread %d" % (rv["panel_update"], tid))
            print("syncing manager, then dispatching the HSV-changed signal")
            hijack(p, tid, [(fn, [saver]), (base + rv["notify"], [model])], label="panel-update")
            time.sleep(0.15)
        else:
            fn_rva = int(opt("--fn", rest[0] if rest else "0"), 16)
            args = [int(opt("--rcx", "0"), 0), int(opt("--rdx", "0"), 0),
                    int(opt("--r8", "0"), 0), int(opt("--r9", "0"), 0),
                    int(opt("--a5", "0"), 0), int(opt("--a6", "0"), 0),
                    int(opt("--a7", "0"), 0)]
            print("calling exe+0x%X  rcx=0x%X rdx=0x%X r8=0x%X r9=0x%X"
                  % (fn_rva, args[0], args[1], args[2], args[3]))
            hijack(p, tid, [(base + fn_rva, args)], label="raw")

        col = p.rd(manager + 0x3C, 12)
        if col:
            a1, a2, a3 = struct.unpack("<III", col)
            print("manager+0x3C now H=%.2f S=%.2f V=%.2f"
                  % (a1 / MAX_U32 * 360, a2 / MAX_U32 * 100, a3 / MAX_U32 * 100))
        print("total %.0f ms" % ((time.time() - T_START) * 1000))
        return 0
    finally:
        p.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

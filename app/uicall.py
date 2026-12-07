"""Run the colour wheel's own repaint code on the app's UI thread.

Why this exists
---------------
Writing widget+0x80 (H/S/V floats) moves the ring marker, but the SV square keeps
painting its old gradient bitmap. The widget's own setter tail-calls vtable+0xB0,
which is a 23-byte dispatcher:

    0x176C1D0:  edx = [rcx+0x10]
                if edx == 0 -> jmp 0x176F190     (recompute ring / hue)
                if edx == 1 -> jmp 0x176E9E0     (recompute square / SV)
                else ret

Both targets are heavy UI code. Calling them from a raw CreateRemoteThread kills
the app (thread affinity) -- confirmed the hard way.

QueueUserAPC was tried first: the APC queues fine but never runs, because the
message loop is not an alertable wait. So we hijack the UI thread instead:

    SuspendThread -> GetThreadContext -> push our return address on its stack,
    point RIP at a stub, RSP at the pushed slot -> SetThreadContext -> ResumeThread

The stub saves the volatile registers, switches RSP to a private stack inside our
code cave (so the thread's own stack is untouched), calls the virtual slot, then
restores everything and returns to the interrupted instruction. Non-volatile
registers need no saving: the callee must preserve them by ABI.

A sentinel word in the cave is written after the call returns, so we can prove
from outside that the call completed instead of hanging.

Usage:
    uicall.py probe                     report widget / UI thread, change nothing
    uicall.py windows                   list the process's top-level windows
    uicall.py hijack RRGGBB [--slot 0xB0] [--mode N] [--wait MS] [--no-fields]
"""
from __future__ import annotations

import colorsys
import ctypes
import json
import ctypes.wintypes as wt
import struct
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import probe3 as P3  # noqa: E402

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

CTRL_VT_RVA = 0x3C0E6E0
WIDGET_FROM_CTRL = 0x20
HSV_OFF = 0x80
CACHE_OFF = 0x8C
MODE_OFF = 0x10
CHANGED_SLOT = 0xB0

SENTINEL = 0xDEADBEEF
SENTINEL_OFF = 0x1100
CAVE_SIZE = 0x4000
STACK_TOP = 0x3F00

k32 = P3.k32
user32 = P3.user32

k32.VirtualAllocEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_size_t,
                               wt.DWORD, wt.DWORD]
k32.VirtualAllocEx.restype = ctypes.c_void_p
k32.OpenThread.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.OpenThread.restype = wt.HANDLE
k32.SuspendThread.argtypes = [wt.HANDLE]
k32.SuspendThread.restype = wt.DWORD
k32.ResumeThread.argtypes = [wt.HANDLE]
k32.ResumeThread.restype = wt.DWORD
k32.GetThreadContext.argtypes = [wt.HANDLE, ctypes.c_void_p]
k32.GetThreadContext.restype = wt.BOOL
k32.SetThreadContext.argtypes = [wt.HANDLE, ctypes.c_void_p]
k32.SetThreadContext.restype = wt.BOOL
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.InvalidateRect.argtypes = [wt.HWND, ctypes.c_void_p, wt.BOOL]
user32.InvalidateRect.restype = wt.BOOL
user32.UpdateWindow.argtypes = [wt.HWND]
user32.UpdateWindow.restype = wt.BOOL

MEM_COMMIT_RESERVE = 0x3000
MEM_RELEASE = 0x8000
PAGE_EXECUTE_READWRITE = 0x40

# CONTEXT flags / offsets for x64. Layout taken from winnt.h; we only touch Rsp
# and Rip, so a raw 0x500-byte buffer avoids having to model every union.
CONTEXT_AMD64 = 0x00100000
CONTEXT_CONTROL = CONTEXT_AMD64 | 0x1
CONTEXT_INTEGER = CONTEXT_AMD64 | 0x2
CONTEXT_FLOATING_POINT = CONTEXT_AMD64 | 0x8
CONTEXT_FULL = CONTEXT_CONTROL | CONTEXT_INTEGER | CONTEXT_FLOATING_POINT
CTX_FLAGS = 0x30
CTX_RSP = 0x98
CTX_RIP = 0xF8


def windows_of(pid: int):
    """Every top-level visible window that really belongs to `pid`.

    GetWindowThreadProcessId returns the *owning thread* id and fills the
    process id through the out pointer -- reading the out pointer as a thread id
    is what made OpenThread fail with ERROR_INVALID_PARAMETER.
    """
    out = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _lp):
        owner = wt.DWORD(0)
        tid = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 2) if n else ctypes.create_unicode_buffer(2)
            user32.GetWindowTextW(hwnd, buf, max(n + 2, 2))
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            out.append((hwnd, tid, buf.value, cls.value))
        return True

    user32.EnumWindows(cb, 0)
    return out


def find_hwnd(pid: int):
    wins = windows_of(pid)
    main = [w for w in wins if "优动漫" in w[2] or "PAINT" in w[2].upper()]
    pick = (main or wins or [None])[0]
    if pick is None:
        return None, None, None
    return pick[0], pick[1], pick[2]


CACHE = Path(__file__).resolve().parent / "work" / "addrs.json"
WHEEL_CLASS = "PWColorPickerCircular1dAndRectangular2d"


def locate_widget(p, base: int) -> int:
    """Find the wheel widget, reusing the cached address when it still checks out.

    The pointer scan costs 2.2 s over 1.2 GB; the widget address is stable for
    the lifetime of the process, so cache it keyed by pid and verify by reading
    back the object's RTTI class name before trusting it.
    """
    try:
        c = json.loads(CACHE.read_text())
    except Exception:
        c = None
    if c and c.get("pid") == p.pid:
        w = int(c.get("widget", 0))
        if w and WHEEL_CLASS in (p.classname_of_vtable(p.q(w)) or ""):
            print("widget from cache")
            return w
    ctrl_vt = CTRL_VT_RVA
    try:
        import layout
        ctrl_vt = layout.entry(p)[0]["wheel_ctrl_vt"]
    except Exception:
        pass
    blocks = p.scan({"wb": struct.pack("<Q", base + ctrl_vt)})["wb"]
    if not blocks:
        return 0
    w = blocks[0] + WIDGET_FROM_CTRL
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps({"pid": p.pid, "widget": w}))
    except Exception as e:
        print("cannot cache: %s" % e)
    return w


def build_stub(cave: int, widget: int, slot: int) -> bytes:
    """Assemble the thread-hijack stub for an absolute cave address."""
    scratch = 0x1000
    asm = f"""
        push r11
        mov r11, 0x{cave:X}
        pop qword ptr [r11 + 0x{scratch + 0x00:X}]
        mov qword ptr [r11 + 0x{scratch + 0x08:X}], rax
        mov qword ptr [r11 + 0x{scratch + 0x10:X}], rcx
        mov qword ptr [r11 + 0x{scratch + 0x18:X}], rdx
        mov qword ptr [r11 + 0x{scratch + 0x20:X}], r8
        mov qword ptr [r11 + 0x{scratch + 0x28:X}], r9
        mov qword ptr [r11 + 0x{scratch + 0x30:X}], r10
        mov qword ptr [r11 + 0x{scratch + 0x40:X}], rsp
        pushfq
        pop rax
        mov qword ptr [r11 + 0x{scratch + 0x38:X}], rax
        mov rcx, 0x{widget:X}
        mov rax, qword ptr [rcx]
        mov rsp, r11
        add rsp, 0x{STACK_TOP:X}
        call qword ptr [rax + 0x{slot:X}]
        mov r11, 0x{cave:X}
        mov dword ptr [r11 + 0x{SENTINEL_OFF:X}], 0x{SENTINEL:X}
        push qword ptr [r11 + 0x{scratch + 0x38:X}]
        popfq
        mov rax, qword ptr [r11 + 0x{scratch + 0x08:X}]
        mov rcx, qword ptr [r11 + 0x{scratch + 0x10:X}]
        mov rdx, qword ptr [r11 + 0x{scratch + 0x18:X}]
        mov r8,  qword ptr [r11 + 0x{scratch + 0x20:X}]
        mov r9,  qword ptr [r11 + 0x{scratch + 0x28:X}]
        mov r10, qword ptr [r11 + 0x{scratch + 0x30:X}]
        mov rsp, qword ptr [r11 + 0x{scratch + 0x40:X}]
        mov r11, qword ptr [r11 + 0x{scratch + 0x00:X}]
        ret
    """
    ks = keystone.Ks(keystone.KS_ARCH_X86, keystone.KS_MODE_64)
    code, _n = ks.asm(asm)
    return bytes(code)


def main(argv) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd = argv[0]
    rest = argv[1:]

    def opt(name, default=None):
        if name in rest:
            i = rest.index(name)
            if i + 1 < len(rest):
                return rest[i + 1]
        return default

    slot = int(opt("--slot", "0x%X" % CHANGED_SLOT), 16)
    wait_ms = int(opt("--wait", "2500"))
    mode = opt("--mode")

    p = P3.P(writable=True)
    try:
        base, _mgr, _col = p.resolve()
        widget = locate_widget(p, base)
        if not widget:
            print("wheel not found (is the colour panel on the wheel tab?)")
            return 1
        vt = p.q(widget)
        mode_now = struct.unpack("<I", p.rd(widget + MODE_OFF, 4))[0]
        floats = struct.unpack("<fff", p.rd(widget + HSV_OFF, 12))
        print("widget  = 0x%X" % widget)
        print("vtable  = 0x%X  (%s)" % (vt, p.classname_of_vtable(vt) or "?"))
        print("+0x10   = %d      (0=ring update, 1=square update)" % mode_now)
        print("H/S/V   = %.2f / %.2f / %.2f" % floats)

        hwnd, tid, title = find_hwnd(p.pid)
        if not tid:
            print("no visible main window -> cannot find UI thread")
            return 1
        print("UI hwnd   = 0x%X  title %r" % (hwnd, title))
        print("UI thread = %d" % tid)
        if cmd == "windows":
            for w in windows_of(p.pid):
                print("   0x%X tid=%-6d %-28s %r" % (w[0], w[1], w[3], w[2]))
            return 0
        if cmd == "probe":
            return 0
        if cmd != "hijack" and cmd != "fields" and cmd != "apply" and cmd != "set":
            print("unknown command %r" % cmd)
            return 2

        repaint = cmd == "apply" or "--repaint" in rest

        # 1. fields -------------------------------------------------------
        if "--no-fields" not in rest:
            a = (rest[0] if rest else "").lstrip("#")
            if len(a) != 6:
                print("need RRGGBB")
                return 2
            r, g, b = int(a[0:2], 16), int(a[2:4], 16), int(a[4:6], 16)
            hh, ss, vv = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
            print("target RGB(%d,%d,%d) H=%.2f S=%.2f V=%.2f"
                  % (r, g, b, hh * 360, ss * 100, vv * 100))
            if cmd == "set":
                # the colour the brush actually reads: manager+0x20, 3 x u32,
                # each byte replicated into all four lanes
                packed = struct.pack("<III", *((c & 0xFF) * 0x01010101 for c in (r, g, b)))
                got = p.wr(_mgr + 0x20, packed)
                print("  paint  -> %s  (manager+0x20 = %s)"
                      % ("OK" if got else "FAIL", packed.hex(" ")))
            if mode is not None:
                print("  mode   -> %s" % ("OK" if p.wr(widget + MODE_OFF,
                                                      struct.pack("<I", int(mode))) else "FAIL"))
            print("  floats -> %s" % ("OK" if p.wr(widget + HSV_OFF,
                                                  struct.pack("<fff", hh, ss, vv)) else "FAIL"))
            print("  cache  -> %s" % ("OK" if p.wr(widget + CACHE_OFF,
                                                  b"\x00" * 4) else "FAIL"))
        if cmd == "fields":
            print("fields only, no virtual call")
            return 0

        # 2. code cave ----------------------------------------------------
        h = k32.OpenProcess(0x0020 | 0x0008 | 0x0400 | 0x0010, False, p.pid)
        if not h:
            print("OpenProcess failed err=%d" % ctypes.get_last_error())
            return 1
        cave = k32.VirtualAllocEx(h, None, CAVE_SIZE, MEM_COMMIT_RESERVE, PAGE_EXECUTE_READWRITE)
        if not cave:
            print("VirtualAllocEx failed err=%d" % ctypes.get_last_error())
            return 1
        stub = build_stub(cave, widget, slot)
        print("cave    = 0x%X  (%d bytes cave, %d bytes stub)  sentinel @0x%X"
              % (cave, CAVE_SIZE, len(stub), cave + SENTINEL_OFF))
        if not p.wr(cave, stub) or not p.wr(cave + SENTINEL_OFF, b"\x00" * 4):
            print("writing cave failed err=%d" % p.last_err)
            return 1
        back = p.rd(cave, len(stub))
        if back != stub:
            print("stub readback mismatch:\n  wanted %s\n  got    %s"
                  % (stub.hex(" "), (back or b"").hex(" ")))
            return 1

        # 3. hijack the UI thread ----------------------------------------
        th = k32.OpenThread(0x0002 | 0x0008 | 0x0010 | 0x0040, False, tid)  # suspend|getctx|setctx|query
        if not th:
            print("OpenThread failed err=%d" % ctypes.get_last_error())
            return 1
        raw = ctypes.create_string_buffer(0x500 + 16)
        addr = ctypes.addressof(raw)
        aligned = (addr + 15) & ~15
        ctx = ctypes.cast(aligned, ctypes.c_void_p)
        struct.pack_into("<I", raw, CTX_FLAGS + (aligned - addr), CONTEXT_FULL)

        prev = k32.SuspendThread(th)
        print("SuspendThread -> %d" % prev)
        if prev == 0xFFFFFFFF:
            print("suspend failed err=%d" % ctypes.get_last_error())
            k32.CloseHandle(th)
            return 1
        if not k32.GetThreadContext(th, ctx):
            print("GetThreadContext failed err=%d" % ctypes.get_last_error())
            k32.ResumeThread(th)
            k32.CloseHandle(th)
            return 1
        off = aligned - addr
        rsp = struct.unpack_from("<Q", raw, off + CTX_RSP)[0]
        rip = struct.unpack_from("<Q", raw, off + CTX_RIP)[0]
        print("UI thread suspended: rsp=0x%X rip=0x%X (%s)" % (rsp, rip, p.who(rip)))
        if rsp < 0x10000 or rip < 0x10000:
            print("bogus context, aborting")
            k32.ResumeThread(th)
            k32.CloseHandle(th)
            return 1

        # put our return address where the stub's final `ret` will find it
        if not p.wr(rsp - 8, struct.pack("<Q", rip)):
            print("cannot write return address to thread stack err=%d" % p.last_err)
            k32.ResumeThread(th)
            k32.CloseHandle(th)
            return 1
        struct.pack_into("<Q", raw, off + CTX_RSP, rsp - 8)
        struct.pack_into("<Q", raw, off + CTX_RIP, cave)
        if not k32.SetThreadContext(th, ctx):
            print("SetThreadContext failed err=%d" % ctypes.get_last_error())
            k32.ResumeThread(th)
            k32.CloseHandle(th)
            return 1
        t0 = time.time()
        k32.ResumeThread(th)
        print("UI thread resumed at stub -> waiting for the call to come back")

        got = 0
        dead_at = None
        while (time.time() - t0) * 1000 < wait_ms:
            s = p.rd(cave + SENTINEL_OFF, 4)
            if len(s) != 4:
                dead_at = (time.time() - t0) * 1000
                break
            got = struct.unpack("<I", s)[0]
            if got == SENTINEL:
                break
            time.sleep(0.02)
        dt = (time.time() - t0) * 1000
        if got == SENTINEL:
            print("RETURNED from the widget slot  (%.0f ms)" % dt)
        elif dead_at:
            print("PROCESS DISAPPEARED after %.0f ms (call crashed the app)" % dead_at)
        else:
            print("STILL INSIDE after %d ms  sentinel=0x%08X" % (wait_ms, got))

        time.sleep(0.3)
        f2 = p.rd(widget + HSV_OFF, 12)
        if f2:
            print("floats now %.2f / %.2f / %.2f" % struct.unpack("<fff", f2))
            _a = (rest[0] if rest else "").lstrip("#")
            if len(_a) == 6:
                _w = struct.pack("<fff", *colorsys.rgb_to_hsv(int(_a[0:2], 16) / 255.0,
                                                              int(_a[2:4], 16) / 255.0,
                                                              int(_a[4:6], 16) / 255.0))
                print("VERDICT: %s" % ("MATCH" if f2 == _w else "MISMATCH (app overwrote our floats)"))
            c = p.rd(widget + CACHE_OFF, 4)
            print("cache  now %s" % (c.hex(" ") if c else "?"))

        if repaint and got == SENTINEL:
            # RedrawWindow(UPDATENOW) is ignored here.  A plain invalidate plus
            # UpdateWindow does work, but only once the UI thread has settled
            # after the rebuild -- issued immediately it gets swallowed, so give
            # it a moment and then send it twice.
            t1 = time.time()
            for _i in range(2):
                time.sleep(0.35 if _i == 0 else 0.2)
                ok1 = user32.InvalidateRect(hwnd, None, True)
                ok2 = user32.UpdateWindow(hwnd)
                print("repaint %d: InvalidateRect=%s UpdateWindow=%s" % (_i + 1, bool(ok1), bool(ok2)))
            print("repaint done in %.1f ms" % ((time.time() - t1) * 1000))
            time.sleep(0.2)
            f3 = p.rd(widget + HSV_OFF, 12)
            if f3:
                print("floats after repaint %.2f / %.2f / %.2f" % struct.unpack("<fff", f3))

        k32.CloseHandle(th)
        k32.CloseHandle(h)
        return 0
    finally:
        p.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

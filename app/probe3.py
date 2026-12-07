"""前景色对象图探查：状态 / 副本 / 多编码 / 批量写。

为什么要多编码：之前只按 u32 归一化 HSV 三元组扫，找到 8 处，全写进去仍然会被
覆盖。大概率是"真正被画笔读的那份"根本不是这个编码（float RGB / u8 BGRA /
u16 之类），所以扫不到、也就没写。

用法:
    probe3.py state
    probe3.py copies
    probe3.py enc [h s v]
    probe3.py writeall <h> <s> <v> [--dry]
    probe3.py vtscan                 # 找所有 PWColorSelectionModel 实例
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import colorsys
import struct
import sys
import time

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)

k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.OpenProcess.restype = wt.HANDLE
k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.ReadProcessMemory.restype = wt.BOOL
k32.WriteProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                   ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.WriteProcessMemory.restype = wt.BOOL
k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
k32.VirtualQueryEx.restype = ctypes.c_size_t
psapi.EnumProcessModulesEx.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD,
                                       ctypes.POINTER(wt.DWORD), wt.DWORD]
psapi.GetModuleInformation.argtypes = [wt.HANDLE, wt.HMODULE, ctypes.c_void_p, wt.DWORD]
psapi.GetModuleBaseNameW.argtypes = [wt.HANDLE, wt.HMODULE, wt.LPWSTR, wt.DWORD]

GLOBAL_OBJ_RVA = 0x4AE73B0
COLOR_OFF = 0x3C
MAX_U32 = 4294967295.0

MEM_COMMIT = 0x1000
PAGE_NOACCESS = 0x01
PAGE_GUARD = 0x100
READABLE = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}
CHUNK = 16 << 20
MAX_REGION = 512 << 20
UPPER = 0x7FFFFFFEFFFF


class MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_ulonglong),
                ("AllocationBase", ctypes.c_ulonglong),
                ("AllocationProtect", wt.DWORD), ("__a1", wt.DWORD),
                ("RegionSize", ctypes.c_ulonglong),
                ("State", wt.DWORD), ("Protect", wt.DWORD),
                ("Type", wt.DWORD), ("__a2", wt.DWORD)]


class MODULEINFO(ctypes.Structure):
    _fields_ = [("lpBaseOfDll", ctypes.c_void_p), ("SizeOfImage", wt.DWORD),
                ("EntryPoint", ctypes.c_void_p)]


def find_pid() -> int:
    """Pid of the running app, whichever edition it is.

    Delegates to game.py so PRO / EX / CLIP STUDIO / renamed copies all resolve
    the same way (family prefix, then window title fallback, then Z-order).
    """
    try:
        import game
        pid, _path, _how = game.find_game()
        return pid
    except Exception:
        pass
    # 兜底：老办法（只认标题里带"优动漫"的窗口，取面积最大的）
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _lp):
        if not user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        if "优动漫" in buf.value:
            r = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            found.append(((r.right - r.left) * (r.bottom - r.top), hwnd))
        return True

    user32.EnumWindows(cb, 0)
    if not found:
        return 0
    found.sort(reverse=True)
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(found[0][1], ctypes.byref(pid))
    return pid.value


class P:
    def __init__(self, writable: bool = False):
        self.pid = find_pid()
        if not self.pid:
            raise RuntimeError("no UDM window")
        access = 0x0400 | 0x0010 | (0x0020 | 0x0008 if writable else 0)
        self.h = k32.OpenProcess(access, False, self.pid)
        if not self.h:
            raise RuntimeError("OpenProcess failed err=%d" % ctypes.get_last_error())
        self.mods = self._modules()
        self.exe_base, self.exe_size = self._exe()
        try:
            import game
            self.exe_path = game.exe_path(self.pid)
        except Exception:
            self.exe_path = ""

    def _modules(self):
        arr = (wt.HMODULE * 2048)()
        needed = wt.DWORD()
        out = []
        if psapi.EnumProcessModulesEx(self.h, ctypes.byref(arr), ctypes.sizeof(arr),
                                      ctypes.byref(needed), 0x03):
            for i in range(needed.value // ctypes.sizeof(wt.HMODULE)):
                mi = MODULEINFO()
                psapi.GetModuleInformation(self.h, arr[i], ctypes.byref(mi), ctypes.sizeof(mi))
                name = ctypes.create_unicode_buffer(260)
                psapi.GetModuleBaseNameW(self.h, arr[i], name, 260)
                out.append((mi.lpBaseOfDll or 0, mi.SizeOfImage, name.value))
        return out

    def _exe(self):
        # 第一个模块永远是进程自己的映像；按名字匹配会在改名版上失败
        if self.mods:
            b, s, _n = self.mods[0]
            return b, s
        return 0, 0

    def rd(self, addr, n):
        if addr <= 0 or addr > UPPER:
            return b""
        buf = ctypes.create_string_buffer(n)
        got = ctypes.c_size_t(0)
        if not k32.ReadProcessMemory(self.h, ctypes.c_void_p(addr), buf, n,
                                     ctypes.byref(got)):
            return b""
        return buf.raw[:got.value]

    def wr(self, addr, data) -> bool:
        buf = ctypes.create_string_buffer(bytes(data), len(data))
        done = ctypes.c_size_t(0)
        self.last_err = 0
        ok = bool(k32.WriteProcessMemory(self.h, ctypes.c_void_p(addr), buf,
                                        len(data), ctypes.byref(done)))
        if not ok:
            self.last_err = ctypes.get_last_error()
        return ok

    def prot(self, addr):
        mbi = MBI()
        n = k32.VirtualQueryEx(self.h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                               ctypes.sizeof(mbi))
        if not n:
            return "VirtualQueryEx failed err=%d" % ctypes.get_last_error()
        names = {0x01: "NOACCESS", 0x02: "R", 0x04: "RW", 0x08: "WCOPY", 0x10: "EXEC",
                 0x20: "REXEC", 0x40: "RWEXEC", 0x80: "WCEXEC"}
        return ("base=0x%X size=0x%X state=0x%X prot=0x%X(%s) type=0x%X"
                % (mbi.BaseAddress, mbi.RegionSize, mbi.State, mbi.Protect,
                   names.get(mbi.Protect & 0xFF, "?"), mbi.Type))

    def q(self, addr) -> int:
        b = self.rd(addr, 8)
        return struct.unpack("<Q", b)[0] if len(b) == 8 else 0

    def who(self, addr) -> str:
        if not addr:
            return "-"
        for b, s, n in self.mods:
            if b <= addr < b + s:
                return "%s+0x%X" % (n, addr - b)
        return "?"

    def in_image(self, addr) -> bool:
        for b, s, _n in self.mods:
            if b <= addr < b + s:
                return True
        return False

    # ------------------------------------------------------------------ RTTI
    def classname_of_vtable(self, vt: int) -> str:
        for b, s, n in self.mods:
            if not (b <= vt < b + s):
                continue
            col = self.q(vt - 8)
            if not (b <= col < b + s):
                continue
            body = self.rd(col, 20)
            if len(body) < 20:
                return ""
            sig, _off, _cd, td_rva, _cr = struct.unpack("<IIIII", body)
            if sig != 1:
                return ""
            raw = self.rd(b + td_rva + 16, 256)
            z = raw.find(b"\x00")
            if z <= 4:
                return ""
            try:
                nm = raw[:z].decode("ascii")
            except UnicodeDecodeError:
                return ""
            return nm
        return ""

    def object_class(self, obj: int) -> str:
        return self.classname_of_vtable(self.q(obj))

    def container_of(self, addr: int, back: int = 0x400) -> str:
        """从 addr 往回找最近一个像虚表的指针，解出类名和偏移。"""
        block = self.rd(addr - back, back)
        if not block:
            return ""
        for off in range(0, back, 8):
            v = struct.unpack_from("<Q", block, off)[0]
            if not self.in_image(v):
                continue
            nm = self.classname_of_vtable(v)
            if nm:
                return "%s  (+0x%X)" % (nm, back - off)
        return ""

    # ------------------------------------------------------------------ 链路
    def resolve(self):
        if not self.exe_base:
            raise RuntimeError("exe module not found")
        rva = GLOBAL_OBJ_RVA
        try:
            import layout
            rva = layout.entry(self)[0]["global_obj"]
        except Exception:
            pass
        obj = self.q(self.exe_base + rva)
        if not obj:
            raise RuntimeError("global pointer is null")
        return self.exe_base, obj, obj + COLOR_OFF

    def read_hsv(self):
        _b, _o, col = self.resolve()
        raw = self.rd(col, 12)
        if len(raw) < 12:
            raise RuntimeError("cannot read colour")
        a, b_, c = struct.unpack("<III", raw)
        return a / MAX_U32 * 360.0, b_ / MAX_U32 * 100.0, c / MAX_U32 * 100.0

    # ------------------------------------------------------------------ 扫描
    def scan(self, patterns: dict) -> dict:
        """patterns: 名字 -> (bytes, 是否需要验证). 返回 名字 -> [addr...]"""
        hits = {k: [] for k in patterns}
        addr = 0
        mbi = MBI()
        scanned = 0
        t0 = time.time()
        while addr < UPPER:
            if not k32.VirtualQueryEx(self.h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                      ctypes.sizeof(mbi)):
                break
            b, rsize, prot = mbi.BaseAddress, mbi.RegionSize, mbi.Protect
            nxt = b + rsize
            if (mbi.State == MEM_COMMIT and (prot & 0xFF) in READABLE
                    and not (prot & (PAGE_NOACCESS | PAGE_GUARD))
                    and rsize <= MAX_REGION):
                off = 0
                while off < rsize:
                    want = min(CHUNK, rsize - off)
                    data = self.rd(b + off, want)
                    if data:
                        scanned += len(data)
                        for name, pat in patterns.items():
                            pos = 0
                            box = hits[name]
                            while len(box) < 4000:
                                i = data.find(pat, pos)
                                if i < 0:
                                    break
                                pos = i + 1
                                box.append(b + off + i)
                    off += want
            addr = nxt
        print("[scan] %.0f MB / %.1fs" % (scanned / 1e6, time.time() - t0))
        return hits

    def close(self):
        k32.CloseHandle(self.h)


# ---------------------------------------------------------------------- 编码
def encodings(hh: float, ss: float, vv: float):
    """hh=0..360, ss/vv=0..100。返回 名字 -> bytes。"""
    h, s, v = hh / 360.0, ss / 100.0, vv / 100.0
    r, g, b = colorsys.hsv_to_rgb(h, s, v)
    R, G, B = round(r * 255), round(g * 255), round(b * 255)

    def n32(x):
        return int(round(max(0.0, min(1.0, x)) * MAX_U32)) & 0xFFFFFFFF

    def u16(x):
        return max(0, min(0xFFFF, int(round(max(0.0, min(1.0, x)) * 0xFFFF))))

    out = {}
    out["hsv_u32"] = struct.pack("<III", n32(h), n32(s), n32(v))
    out["rgb_u32"] = struct.pack("<III", n32(r), n32(g), n32(b))
    out["hsva_u32"] = struct.pack("<IIII", n32(h), n32(s), n32(v), 0xFFFFFFFF)
    out["rgba_u32"] = struct.pack("<IIII", n32(r), n32(g), n32(b), 0xFFFFFFFF)
    out["hsv_f32"] = struct.pack("<fff", h, s, v)
    out["rgb_f32"] = struct.pack("<fff", r, g, b)
    out["rgba_f32"] = struct.pack("<ffff", r, g, b, 1.0)
    out["hsv_u16"] = struct.pack("<HHH", u16(h), u16(s), u16(v))
    out["rgb_u16"] = struct.pack("<HHH", u16(r), u16(g), u16(b))
    out["bgra8"] = bytes((B, G, R, 0xFF))
    out["rgba8"] = bytes((R, G, B, 0xFF))
    out["argb8"] = bytes((0xFF, R, G, B))
    return out, (R, G, B)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd = argv[1]
    p = P(writable=cmd in ("writeall", "stick", "swaphex", "putdhsv", "putrgb32"))
    try:
        base, obj, col = p.resolve()
        if cmd == "pat":
            # pat <hex> [hex ...] : raw byte pattern search, heap only, with owner class
            pats = {}
            for i, h in enumerate(argv[2:]):
                pats["p%d_%s" % (i, h[:8])] = bytes.fromhex(h.replace(" ", ""))
            found = p.scan(pats)

            def heapish(a):
                for b, s, _n in p.mods:
                    if b <= a < b + s:
                        return False
                return True

            for k, box in found.items():
                keep = [a for a in box if heapish(a)]
                print("\n== %s (%d raw, %d heap)" % (k, len(box), len(keep)))
                for a in keep[:14]:
                    print("    0x%012X  %s  ctx=%s"
                          % (a, p.container_of(a) or "", p.rd(a, 24).hex(" ")))
            return 0

        if cmd == "putdhsv" or cmd == "putrgb32":
            # putdhsv <addr> <h360> <s100> <v100>   -> three little-endian doubles in 0..1
            # putrgb32 <addr> <r> <g> <b>          -> three u32, each byte repeated (0xRRRRRRRR)
            addr = int(argv[2], 16)
            a, b, c = float(argv[3]), float(argv[4]), float(argv[5])
            if cmd == "putdhsv":
                data = struct.pack("<ddd", a / 360.0, b / 100.0, c / 100.0)
            else:
                data = struct.pack("<III", *(int(round(x)) * 0x01010101 for x in (a, b, c)))
            ok = p.wr(addr, data)
            print("0x%012X <- %s  %s err=%d" % (addr, data.hex(" "), "OK" if ok else "FAIL", p.last_err))
            print("   readback: %s" % p.rd(addr, len(data)).hex(" "))
            return 0

        if cmd == "rdhex":
            for a in argv[2:]:
                addr = int(a, 16)
                raw = p.rd(addr, 12)
                if len(raw) < 12:
                    print("0x%012X  <unreadable>" % addr)
                    continue
                A, B, C = struct.unpack("<III", raw)
                if A or B or C:
                    txt = "H=%7.2f S=%6.2f V=%6.2f" % (A / MAX_U32 * 360.0,
                                                       B / MAX_U32 * 100.0,
                                                       C / MAX_U32 * 100.0)
                else:
                    txt = "(zero)"
                print("0x%012X  %s   %s" % (addr, raw.hex(" "), txt))
            return 0

        if cmd == "swaphex":
            # swaphex <old 12-byte hex> <newH> <newS> <newV> [--dry]
            # 上一轮我把"要写的颜色"拿去扫，扫到的是根本不存在的新值（只剩 DLL 噪声），
            # 真正的 8 个持有者一个都没写。这里改成：先按"旧值"精确定位，再逐条替换。
            old = bytes.fromhex(argv[2].replace(" ", ""))
            if len(old) != 12:
                print("old pattern must be 12 bytes")
                return 2
            hh, ss, vv = float(argv[3]), float(argv[4]), float(argv[5])
            dry = "--dry" in argv
            A, B, C = struct.unpack("<III", old)
            old_hsv = (A / MAX_U32 * 360.0, B / MAX_U32 * 100.0, C / MAX_U32 * 100.0)
            old_pats, _ = encodings(*old_hsv)
            new_pats, rgb = encodings(hh, ss, vv)
            print("old H=%.2f S=%.2f V=%.2f  ->  new H=%.2f S=%.2f V=%.2f RGB=%s"
                  % (old_hsv + (hh, ss, vv, rgb)))
            find = {"u32": old, "f32": old_pats["hsv_f32"]}
            found = p.scan(find)

            def heapish(a):
                for b, s, _n in p.mods:
                    if b <= a < b + s:
                        return False
                return True

            plan = []
            for a in found["u32"]:
                if heapish(a):
                    plan.append((a, "u32", new_pats["hsv_u32"]))
            for a in found["f32"]:
                if heapish(a):
                    plan.append((a, "f32", new_pats["hsv_f32"]))
            print("candidates: %d u32 / %d f32  (heap only: %d)"
                  % (len(found["u32"]), len(found["f32"]), len(plan)))

            ok = 0
            for a, kind, data in plan:
                who = p.container_of(a) or ""
                if dry:
                    print("  would 0x%012X %-4s %s" % (a, kind, who))
                    ok += 1
                    continue
                if p.wr(a, data):
                    ok += 1
                    print("  0x%012X %-4s OK  %s" % (a, kind, who))
                else:
                    print("  0x%012X %-4s FAIL err=%d  %s" % (a, kind, p.last_err, who))
            print("written %d / %d" % (ok, len(plan)))

            if not dry:
                time.sleep(0.25)
                stale = [a for a, kind, data in plan
                         if kind == "u32" and p.rd(a, 12) == old]
                print("still holding the OLD value: %d" % len(stale))
                for a in stale:
                    print("   0x%012X" % a)
            return 0

        if cmd == "state":
            print("pid      = %d" % p.pid)
            print("exe base = 0x%X" % base)
            print("manager  = 0x%X   class=%s" % (obj, p.object_class(obj) or "?"))
            print("color    = 0x%X   (manager+0x%X)" % (col, COLOR_OFF))
            hh, ss, vv = p.read_hsv()
            r, g, b = colorsys.hsv_to_rgb(hh / 360, ss / 100, vv / 100)
            print("value    : H=%.2f S=%.2f V=%.2f   RGB=(%d,%d,%d)"
                  % (hh, ss, vv, round(r * 255), round(g * 255), round(b * 255)))
            raw = p.rd(col, 12)
            print("raw      : %s" % raw.hex(" "))
            return 0

        if cmd == "obj":
            a = int(argv[2], 16)
            print("obj 0x%X  class=%s" % (a, p.object_class(a) or "?"))
            mem = p.rd(a, 0x100)
            for i in range(0, len(mem), 16):
                lo = struct.unpack_from("<Q", mem, i)[0]
                hi = struct.unpack_from("<Q", mem, i + 8)[0]
                print("  +0x%03X  %016X  %016X   %s" % (i, lo, hi, p.who(lo)))
            return 0

        if cmd == "prot":
            for a in argv[2:]:
                addr = int(a, 16)
                print("0x%X  %s" % (addr, p.prot(addr)))
            return 0

        if cmd == "vt":
            # vt <vtable_rva> [len] : every live instance of that vtable, with the
            # offsets where the current colour triple shows up.
            vt_rva = int(argv[2], 16)
            ln = int(argv[3], 16) if len(argv) > 3 else 0x100
            vt = base + vt_rva
            cur = p.read_hsv()
            cur_pat, _ = encodings(*cur)
            triple = cur_pat["hsv_u32"]
            print("vtable 0x%X  %s" % (vt, p.classname_of_vtable(vt) or "?"))
            print("current colour triple %s" % triple.hex(" "))
            hits = p.scan({"vt": struct.pack("<Q", vt)})["vt"]
            print("instances: %d\n" % len(hits))
            for a in hits[:12]:
                mem = p.rd(a, ln)
                offs = []
                pos = 0
                while True:
                    i = mem.find(triple, pos)
                    if i < 0:
                        break
                    offs.append(i)
                    pos = i + 1
                print("  obj 0x%012X  got %d bytes  colour at %s"
                      % (a, len(mem), " ".join("+0x%X" % o for o in offs) or "none"))
                for i in range(0, len(mem), 16):
                    lo = struct.unpack_from("<Q", mem, i)[0]
                    hi = struct.unpack_from("<Q", mem, i + 8)[0]
                    print("      +0x%03X  %016X  %016X   %s" % (i, lo, hi, p.who(lo)))
            return 0

        if cmd == "models":
            # PWColorSelectionModel 的虚表 RVA 是 exe+0x3BFE068（上一轮 inspect_obj 解出来的）。
            # 把所有活着的实例找出来，再看每个实例里当前颜色三元组落在哪个偏移。
            VT_RVA = 0x3BFE068
            vt = base + VT_RVA
            print("vtable 0x%X  %s" % (vt, p.classname_of_vtable(vt) or "?"))
            cur = p.read_hsv()
            cur_pat, _ = encodings(*cur)
            triple = cur_pat["hsv_u32"]
            hits = p.scan({"vt": struct.pack("<Q", vt)})["vt"]
            print("instances: %d   current colour triple %s\n" % (len(hits), triple.hex(" ")))
            for a in hits:
                mem = p.rd(a, 0x140)
                offs = []
                pos = 0
                while True:
                    i = mem.find(triple, pos)
                    if i < 0:
                        break
                    offs.append(i)
                    pos = i + 1
                print("  obj 0x%012X  len=%d  colour at %s"
                      % (a, len(mem), " ".join("+0x%X" % o for o in offs) or "none"))
                for i in range(0, min(len(mem), 0x90), 16):
                    lo = struct.unpack_from("<Q", mem, i)[0]
                    hi = struct.unpack_from("<Q", mem, i + 8)[0]
                    print("      +0x%03X  %016X  %016X" % (i, lo, hi))
            return 0

        if cmd == "vtscan":
            vt = p.q(obj)
            print("manager vtable = 0x%X  %s" % (vt, p.classname_of_vtable(vt) or "?"))
            hits = p.scan({"vt": struct.pack("<Q", vt)})["vt"]
            print("objects carrying this vtable: %d" % len(hits))
            for a in hits[:40]:
                print("  0x%012X  %s" % (a, p.container_of(a) or ""))
            return 0

        if cmd in ("copies", "enc"):
            if cmd == "copies":
                hh, ss, vv = p.read_hsv()
            else:
                hh, ss, vv = float(argv[2]), float(argv[3]), float(argv[4])
            pats, rgb = encodings(hh, ss, vv)
            print("target H=%.2f S=%.2f V=%.2f  RGB=%s" % (hh, ss, vv, rgb))
            for k, v in pats.items():
                print("  %-9s %s" % (k, v.hex(" ")))
            found = p.scan(pats)
            for k in pats:
                box = found[k]
                print("\n== %s : %d hits" % (k, len(box)))
                for a in box[:24]:
                    ctx = p.rd(a, 16).hex(" ")
                    print("  0x%012X  %-34s %s" % (a, p.container_of(a) or "", ctx))
            return 0

        if cmd == "stick":
            # 关键实验：只写指定作用域，然后在 1.5 秒里连续采样每个"持有者"，
            # 看谁跟着变、谁把值又推回去。作用域只有 manager / all 两种。
            hh, ss, vv = float(argv[2]), float(argv[3]), float(argv[4])
            scope = argv[5] if len(argv) > 5 else "manager"
            cur = p.read_hsv()
            cur_pats, _ = encodings(*cur)
            holders_u32 = p.scan({"u32": cur_pats["hsv_u32"]})["u32"]
            holders_f32 = p.scan({"f32": cur_pats["hsv_f32"]})["f32"]
            print("now   H=%.2f S=%.2f V=%.2f" % cur)
            print("u32 holders (%d):" % len(holders_u32))
            for a in holders_u32:
                print("   0x%012X %s" % (a, p.container_of(a) or ""))
            print("f32 holders (%d):" % len(holders_f32))
            for a in holders_f32:
                print("   0x%012X %s" % (a, p.container_of(a) or ""))

            pats, rgb = encodings(hh, ss, vv)
            print("\nwrite H=%.2f S=%.2f V=%.2f RGB=%s scope=%s" % (hh, ss, vv, rgb, scope))
            todo = [(col, pats["hsv_u32"])]
            if scope == "all":
                todo += [(a, pats["hsv_u32"]) for a in holders_u32]
                todo += [(a, pats["hsv_f32"]) for a in holders_f32]
            for a, data in todo:
                ok = p.wr(a, data)
                print("   -> 0x%012X %s err=%d  %s" % (a, "OK" if ok else "FAIL", p.last_err,
                                                       p.prot(a)))

            def dec_u32(a):
                raw = p.rd(a, 12)
                if len(raw) < 12:
                    return "?"
                A, B, C = struct.unpack("<III", raw)
                return "H=%6.2f S=%6.2f V=%6.2f" % (A / MAX_U32 * 360.0,
                                                   B / MAX_U32 * 100.0, C / MAX_U32 * 100.0)

            def dec_f32(a):
                raw = p.rd(a, 12)
                if len(raw) < 12:
                    return "?"
                A, B, C = struct.unpack("<fff", raw)
                return "H=%6.2f S=%6.2f V=%6.2f" % (A * 360.0, B * 100.0, C * 100.0)

            print("\n t    manager              " + "".join(
                "  u32@%X        " % (a & 0xFFFFF) for a in holders_u32))
            for i in range(9):
                time.sleep(0.15)
                row = "%.2fs %s" % (i * 0.15, dec_u32(col))
                for a in holders_u32:
                    row += "  " + dec_u32(a)
                print(row)
            if holders_f32:
                print("")
                for i in range(3):
                    row = "f32 %.2fs" % (i * 0.15)
                    for a in holders_f32:
                        row += "  %X %s" % (a & 0xFFFFF, dec_f32(a))
                    print(row)
                    time.sleep(0.15)
            return 0

        if cmd == "tolscan":
            # tolscan <12-byte hex> [tol]
            # 精确 12 字节匹配会漏掉"差 1 LSB"的副本（浮点转 u32 的取整差）。
            # 这里只用 H 的最高 3 字节做粗筛（1/16M 命中率），再逐条按容差校验。
            old = bytes.fromhex(argv[2].replace(" ", ""))
            tol = int(argv[3]) if len(argv) > 3 else 4
            H0, S0, V0 = struct.unpack("<III", old)
            needle = old[1:4]
            print("target H=%d S=%d V=%d  tol=±%d  needle=%s"
                  % (H0, S0, V0, tol, needle.hex(" ")))

            def heapish(a):
                for b, s, _n in p.mods:
                    if b <= a < b + s:
                        return False
                return True

            hits = []
            addr = 0
            mbi = MBI()
            scanned = 0
            t0 = time.time()
            while addr < UPPER:
                if not k32.VirtualQueryEx(p.h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                          ctypes.sizeof(mbi)):
                    break
                b, rsize, prot = mbi.BaseAddress, mbi.RegionSize, mbi.Protect
                nxt = b + rsize
                if (mbi.State == MEM_COMMIT and (prot & 0xFF) in READABLE
                        and not (prot & (PAGE_NOACCESS | PAGE_GUARD))
                        and rsize <= MAX_REGION):
                    off = 0
                    while off < rsize:
                        want = min(CHUNK, rsize - off)
                        data = p.rd(b + off, want)
                        if data:
                            scanned += len(data)
                            pos = 0
                            while True:
                                i = data.find(needle, pos)
                                if i < 0:
                                    break
                                pos = i + 1
                                if i < 1 or i + 11 >= len(data):
                                    continue
                                a = b + off + i - 1
                                if not heapish(a):
                                    continue
                                A, B, C = struct.unpack_from("<III", data, i - 1)
                                if (abs(A - H0) <= tol and abs(B - S0) <= tol
                                        and abs(C - V0) <= tol):
                                    hits.append((a, A, B, C))
                        off += want
                addr = nxt
            print("[scan] %.0f MB / %.1fs  hits=%d" % (scanned / 1e6, time.time() - t0, len(hits)))
            for a, A, B, C in hits[:60]:
                print("  0x%012X  H=%10d S=%10d V=%10d  d=(%+d,%+d,%+d)  %s"
                      % (a, A, B, C, A - H0, B - S0, C - V0, p.container_of(a) or ""))
            return 0

        if cmd == "writeall":
            hh, ss, vv = float(argv[2]), float(argv[3]), float(argv[4])
            dry = "--dry" in argv
            pats, rgb = encodings(hh, ss, vv)
            found = p.scan(pats)
            total = 0
            for k, box in found.items():
                if not box:
                    continue
                print("\n== %s : %d hits" % (k, len(box)))
                for a in box:
                    ok = p.wr(a, pats[k]) if not dry else False
                    print("  0x%012X  %s  %s" % (a, "would-write" if dry else ("OK" if ok else "FAIL"),
                                                 p.container_of(a) or ""))
                    total += 1 if ok or dry else 0
            print("\ntotal %d" % total)
            return 0

        print("unknown subcommand %s" % cmd)
        return 2
    finally:
        p.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))

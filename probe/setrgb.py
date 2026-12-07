"""按 RGB=int32 三元组定位并写入，然后切前台让外部截图核对。

为什么现在试这个
----------------
之前所有写测试都打在 **float32 HSV** 三元组上（H/360, S/100, V/100）。用 RGB 做
跳变检测后发现：改一次颜色，全进程只有两处是"三个 int32 从旧 RGB 变成新 RGB"，
另外一千多处全是图像像素。

也就是说这个软件内部**同时**有：
  · float HSV 三元组（我们写过，界面不认）
  · int32 RGB 三元组（从没写过）
后者很可能才是画图/合成真正用的那份。

用法：
    python -m probe.setrgb --r 63 --g 229 --b 82            # 只找
    python -m probe.setrgb --r 63 --g 229 --b 82 --set 0 255 0 --activate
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

import multienc as M  # noqa: E402
import memscan  # noqa: E402
from cspaccel import win32  # noqa: E402

u = ctypes.WinDLL("user32", use_last_error=True)
WNDENUMPROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
u.EnumWindows.argtypes = [WNDENUMPROC, w.LPARAM]
u.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
u.IsWindowVisible.argtypes = [w.HWND]
u.SetForegroundWindow.argtypes = [w.HWND]
u.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
u.BringWindowToTop.argtypes = [w.HWND]
u.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
u.GetWindowRect.argtypes = [w.HWND, ctypes.POINTER(w.RECT)]


def find(pid: int, r: int, g: int, b: int, max_mb: int):
    pats = []
    for dr in (-1, 0, 1):
        for dg in (-1, 0, 1):
            for db in (-1, 0, 1):
                rr = max(0, min(255, r + dr))
                gg = max(0, min(255, g + dg))
                bb = max(0, min(255, b + db))
                pats.append(struct.pack("<3i", rr, gg, bb))
    pats = list(dict.fromkeys(pats))

    out = []
    spent = 0
    started = time.monotonic()
    try:
        h = win32.open_process(pid, win32.PROCESS_READ)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程失败（需要管理员）：%s" % exc)
    with h:
        for buf_base, chunk in M.iter_buffers(h, max_mb * 1024 * 1024):
            spent += len(chunk)
            for pat in pats:
                start = 0
                while True:
                    i = chunk.find(pat, start)
                    if i < 0:
                        break
                    start = i + 1
                    out.append(buf_base + i)
    print("扫了 %.0f MiB，用时 %.1f 秒" % (spent / 1048576.0, time.monotonic() - started))
    return sorted(set(out))


def windows_of(pid: int):
    out = []

    def cb(hwnd, _lp):
        p = w.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and u.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(256)
            u.GetWindowTextW(hwnd, buf, 256)
            r = w.RECT()
            u.GetWindowRect(hwnd, ctypes.byref(r))
            area = (r.right - r.left) * (r.bottom - r.top)
            out.append((area, hwnd, buf.value))
        return True

    u.EnumWindows(WNDENUMPROC(cb), 0)
    out.sort(reverse=True)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--r", type=int, required=True)
    ap.add_argument("--g", type=int, required=True)
    ap.add_argument("--b", type=int, required=True)
    ap.add_argument("--set", nargs=3, type=int, metavar=("R", "G", "B"))
    ap.add_argument("--activate", action="store_true")
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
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
    print("要找的 RGB = %d, %d, %d" % (args.r, args.g, args.b))
    print()

    addrs = find(pid, args.r, args.g, args.b, args.max_mb)
    if not addrs:
        print("没找到 int32 RGB 三元组。")
        return 1
    print()
    print("命中 %d 处：" % len(addrs))
    for a in addrs:
        print("   %#014x" % a)
    print()

    if args.set:
        R, G, B = args.set
        payload = struct.pack("<3i", R, G, B)
        print("写入 RGB %d, %d, %d  (%s)" % (R, G, B, payload.hex()))
        ok = 0
        try:
            q = win32.open_process(pid, win32.PROCESS_READ | win32.PROCESS_WRITE)
        except win32.Win32Error as exc:
            raise SystemExit("打开进程（写）失败：%s" % exc)
        with q as h:
            for a in addrs:
                try:
                    win32.write(h, a, payload)
                    if win32.read(h, a, 12) == payload:
                        ok += 1
                    else:
                        print("   %#014x 读回不一致" % a)
                except win32.Win32Error as exc:
                    print("   %#014x 失败 %s" % (a, exc))
        print("成功 %d / %d" % (ok, len(addrs)))

    if args.activate:
        wins = windows_of(pid)
        print()
        print("窗口 %d 个" % len(wins))
        if wins:
            hwnd = wins[0][1]
            print("   %#x  %r" % (hwnd, wins[0][2]))
            u.ShowWindow(hwnd, 9)
            u.BringWindowToTop(hwnd)
            u.SetForegroundWindow(hwnd)
            time.sleep(0.6)
            print("已切到前台")

    print()
    print("完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

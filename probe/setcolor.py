"""设定主色并**把窗口切到前台**，方便截图核对。

流程：
  1. 按当前 H S V 定位颜色状态（前缀粗筛 + 数值校验，不依赖固定地址）
  2. 写成目标颜色，读回验证
  3. 把目标进程的主窗口 SetForegroundWindow，方便外部截图看结果

为什么要有第 3 步：前几轮一直靠"人看一眼告诉我变没变"，信息量太低而且容易误判
（比如看的是工具图标而不是色块）。切到前台 + 截图以后，"写进去了但没有被读取"
和"写进去了并且生效了"就能一眼分开。

用法：
    python -m probe.setcolor --h 126 --s 72 --v 37 --set 120 100 100 --activate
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

import locate as L  # noqa: E402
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
            out.append((area, hwnd, buf.value, (r.left, r.top, r.right, r.bottom)))
        return True

    u.EnumWindows(WNDENUMPROC(cb), 0)
    out.sort(reverse=True)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=float, required=True)
    ap.add_argument("--s", type=float, required=True)
    ap.add_argument("--v", type=float, required=True)
    ap.add_argument("--set", nargs=3, type=float, metavar=("H", "S", "V"))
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
    print("当前颜色 H=%.0f S=%.0f V=%.0f" % (args.h, args.s, args.v))
    print()

    L._pid = pid
    hits = L.find(args.h, args.s, args.v, args.max_mb)
    writable = []
    if hits:
        try:
            q = win32.open_process(pid, win32.PROCESS_READ | win32.PROCESS_WRITE)
        except win32.Win32Error as exc:
            print("打不开（需要管理员）：%s" % exc)
            return 3
        with q as hh:
            for addr, hsv in hits:
                try:
                    blob = win32.read(hh, addr, 12)
                except win32.Win32Error:
                    continue
                try:
                    win32.write(hh, addr, blob)      # 试写同值，探是否可写
                    writable.append((addr, hsv))
                except win32.Win32Error:
                    pass
    print()
    print("命中 %d 处，其中可写 %d 处：" % (len(hits), len(writable)))
    for addr, hsv in writable:
        print("   %#014x  实测 H=%.2f S=%.2f V=%.2f" % (addr, hsv[0], hsv[1], hsv[2]))
    print()

    if args.set and writable:
        H, S, V = args.set
        payload = struct.pack("<3f", H / 360.0, S / 100.0, V / 100.0)
        print("写入 H%.0f S%.0f V%.0f = 纯绿" % (H, S, V))
        ok = 0
        try:
            q = win32.open_process(pid, win32.PROCESS_READ | win32.PROCESS_WRITE)
        except win32.Win32Error as exc:
            print("打不开：%s" % exc)
            return 3
        with q as hh:
            for addr, _hsv in writable:
                try:
                    win32.write(hh, addr, payload)
                    if win32.read(hh, addr, 12) == payload:
                        ok += 1
                except win32.Win32Error as exc:
                    print("   %#014x 失败 %s" % (addr, exc))
        print("成功 %d / %d" % (ok, len(writable)))

    if args.activate:
        wins = windows_of(pid)
        print()
        print("窗口 %d 个：" % len(wins))
        for area, hwnd, title, rect in wins[:5]:
            print("   %#x  %dx%d  %r" % (hwnd, rect[2] - rect[0], rect[3] - rect[1], title))
        if wins:
            hwnd = wins[0][1]
            u.ShowWindow(hwnd, 9)          # SW_RESTORE
            u.BringWindowToTop(hwnd)
            u.SetForegroundWindow(hwnd)
            time.sleep(0.6)
            print("已切到前台：%#x" % hwnd)

    print()
    print("完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

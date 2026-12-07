"""闭环实验（不用截图）：按当前 HSV 扫全部标度 → 全写红 → 强制重绘 → 读回镜像。

判定方式改为你自己看界面告诉我，不再靠截图采样。

流程：
  1. 你填软件里当前显示的 H S V
  2. 扫六种 HSV 标度（unit/deg/0-255/0-65535 × float32/float64），列出全部命中
  3. 每一处都写成纯红（H0 S100 V100）
  4. SetWindowPos 把窗口宽度 +2 再改回 —— 强制全窗口重绘
     （这一步是关键：之前软件一直最小化，从来没重绘过，所以"写完没反应"其实没被验证）
  5. 读回镜像，看软件有没有把我们的值覆盖回去
  6. 你看一眼软件，告诉我颜色变红没有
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

import hsvsweep as HS  # noqa: E402
import memscan  # noqa: E402
from cspaccel import win32  # noqa: E402

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(w.RECT)]
user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(w.DWORD)]
user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
WNDENUMPROC = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, w.LPARAM]


def find_window(pid: int):
    best = [0, 0]

    def cb(hwnd, _lp):
        p = w.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and user32.IsWindowVisible(hwnd):
            r = w.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            a = (r.right - r.left) * (r.bottom - r.top)
            if a > best[1]:
                best[0] = hwnd
                best[1] = a
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return best[0]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", type=float, required=True)
    ap.add_argument("--s", type=float, required=True)
    ap.add_argument("--v", type=float, required=True)
    ap.add_argument("--pid", type=int)
    ap.add_argument("--max-mb", type=int, default=4096)
    ap.add_argument("--resize", action="store_true")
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
    hwnd = find_window(pid)
    print("主窗口 %#x" % hwnd)
    print()

    r0 = w.RECT()
    if hwnd:
        user32.GetWindowRect(hwnd, ctypes.byref(r0))
        if r0.left <= -10000 or (r0.right - r0.left) < 200:
            print("窗口最小化，还原……")
            user32.ShowWindow(hwnd, 9)
            time.sleep(0.9)
            user32.GetWindowRect(hwnd, ctypes.byref(r0))
        print("窗口 %dx%d @%d,%d"
              % (r0.right - r0.left, r0.bottom - r0.top, r0.left, r0.top))
        print()

    hits = HS.sweep(pid, args.h, args.s, args.v, args.max_mb)
    print()

    if not hits:
        print("六种 HSV 标度全部 0 命中。")
        print("说明当前颜色不是以 HSV 浮点存的（至少不是这六种标度）。")
        return 1

    written = []
    try:
        wh = win32.open_process(pid, win32.PROCESS_READ | win32.PROCESS_WRITE)
    except win32.Win32Error as exc:
        raise SystemExit("打开进程（写）失败：%s" % exc)
    with wh as hh:
        for addr, _vals, lab in hits:
            payload = HS.RED.get(lab)
            if payload is None:
                continue
            try:
                win32.write(hh, addr, payload)
                written.append((addr, lab))
            except win32.Win32Error as exc:
                print("   %#014x 写失败 %s" % (addr, exc))
    print("已把 %d 处写成纯红" % len(written))
    print()

    if args.resize and hwnd:
        user32.GetWindowRect(hwnd, ctypes.byref(r0))
        width = r0.right - r0.left
        height = r0.bottom - r0.top
        print("强制重绘：宽度 %d -> %d -> %d" % (width, width + 2, width))
        user32.SetWindowPos(hwnd, None, r0.left, r0.top, width + 2, height, 0x0004)
        time.sleep(0.4)
        user32.SetWindowPos(hwnd, None, r0.left, r0.top, width, height, 0x0004)
        time.sleep(1.0)
        print()

    if written:
        try:
            rh = win32.open_process(pid, win32.PROCESS_READ)
            with rh as hh:
                for addr, lab in written[:6]:
                    wide = lab.endswith("f64")
                    fmt = "<3d" if wide else "<3f"
                    size = 24 if wide else 12
                    back = struct.unpack(fmt, win32.read(hh, addr, size))
                    exp = struct.unpack(fmt, HS.RED[lab])
                    same = all(abs(x - y) < 0.02 for x, y in zip(back, exp))
                    print("   %#014x %-16s %s" % (addr, lab,
                                                  "仍是红" if same else "被改回 %s" % (["%.4f" % x for x in back],)))
        except win32.Win32Error as exc:
            print("读回失败：%s" % exc)

    print()
    print("== 现在看优动漫 ==")
    print("   颜色面板 / 前色方块 变红了吗？")
    return 0


if __name__ == "__main__":
    sys.exit(main())

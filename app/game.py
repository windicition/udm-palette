"""认出正在运行的 优动漫PAINT / CLIP STUDIO PAINT —— 不管它是哪个版本。

按《优动漫PAINT-EX版-专项笔记》第 2 节实现：

  * 进程名按**前缀**认，不写死 UDMPaintPRO.exe
        udmpaint*        UDMPaintPRO.exe / UDMPaintEX.exe / UDMPaintVer1_5_0.exe
        udpaint*         UDPaintPRO.exe  / UDPaintEX.exe（部分渠道版）
        clipstudiopaint* CLIPStudioPaint.exe / CLIPStudioPaintEX.exe
        cspaint.exe      精确
  * 进程名被改过时，用窗口标题兜底
  * 两版同时开：前台窗口的进程 → Z 序最上层的可见窗口 → 第一个枚举到的
  * 取 base 用该 pid 的**第一个模块**，不按模块名匹配（改名版会失败）
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os

GAME_PREFIXES = ("udmpaint", "udpaint", "clipstudiopaint")
GAME_EXACT = ("cspaint.exe",)
# 标题兜底：中日文两个家族名 + 优动漫自己的写法
GAME_TITLES = ("优动漫paint", "优动漫 paint", "clip studio paint",
               "クリスタ", "クリップスタジオ")

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR,
                                           ctypes.POINTER(wt.DWORD)]
k32.QueryFullProcessImageNameW.restype = wt.BOOL


def is_game_name(name: str) -> bool:
    if not name:
        return False
    n = os.path.basename(name).strip().lower()
    return n in GAME_EXACT or any(n.startswith(p) for p in GAME_PREFIXES)


def is_game_title(title: str) -> bool:
    if not title:
        return False
    t = title.strip().lower()
    return any(g in t for g in GAME_TITLES)


def exe_path(pid: int) -> str:
    """Full image path of a pid (also works for renamed executables)."""
    h = k32.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = wt.DWORD(len(buf))
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return buf.value
        return ""
    finally:
        k32.CloseHandle(h)


def modules(pid: int):
    """[(base, size, name)] in the order the kernel reports them.

    The first entry is the process image itself, which is what we want: matching
    by module name fails the moment somebody renames the exe.
    """
    psapi = ctypes.WinDLL("psapi", use_last_error=True)

    class MODULEINFO(ctypes.Structure):
        _fields_ = [("lpBaseOfDll", ctypes.c_void_p), ("SizeOfImage", wt.DWORD),
                    ("EntryPoint", ctypes.c_void_p)]

    h = k32.OpenProcess(0x0400 | 0x0010, False, pid)
    if not h:
        return []
    try:
        arr = (wt.HMODULE * 2048)()
        needed = wt.DWORD()
        out = []
        if psapi.EnumProcessModulesEx(h, ctypes.byref(arr), ctypes.sizeof(arr),
                                      ctypes.byref(needed), 0x03):
            for i in range(needed.value // ctypes.sizeof(wt.HMODULE)):
                mi = MODULEINFO()
                psapi.GetModuleInformation(h, arr[i], ctypes.byref(mi),
                                           ctypes.sizeof(mi))
                nm = ctypes.create_unicode_buffer(260)
                psapi.GetModuleBaseNameW(h, arr[i], nm, 260)
                out.append((mi.lpBaseOfDll or 0, mi.SizeOfImage, nm.value))
        return out
    finally:
        k32.CloseHandle(h)


def _visible_windows():
    """[(hwnd, pid, title)] in Z order, front-most first (EnumWindows order)."""
    out = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _lp):
        if not user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, buf, 512)
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value:
            out.append((hwnd, pid.value, buf.value))
        return True

    user32.EnumWindows(cb, 0)
    return out


def _toolhelp_pids():
    k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    k32.CreateToolhelp32Snapshot.restype = wt.HANDLE

    class PE32(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                    ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                    ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                    ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", wt.LONG),
                    ("dwFlags", wt.DWORD), ("szExeFile", ctypes.c_char * 260)]

    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    if not snap or snap == wt.HANDLE(-1).value:
        return []
    out = []
    try:
        e = PE32()
        e.dwSize = ctypes.sizeof(e)
        ok = k32.Process32First(snap, ctypes.byref(e))
        while ok:
            name = e.szExeFile.decode("mbcs", "ignore")
            if is_game_name(name):
                out.append(e.th32ProcessID)
            ok = k32.Process32Next(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return out


def find_game():
    """-> (pid, exe_path, how).  pid is 0 when nothing was found."""
    wins = _visible_windows()

    # ① 前台窗口
    fg = user32.GetForegroundWindow()
    for hwnd, pid, _t in wins:
        if hwnd == fg and is_game_name(os.path.basename(exe_path(pid) or "")):
            return pid, exe_path(pid), "foreground"

    # ② Z 序最上层（EnumWindows 本身就是 Z 序），进程名或标题命中即可
    for hwnd, pid, title in wins:
        if is_game_name(os.path.basename(exe_path(pid) or "")) or is_game_title(title):
            return pid, exe_path(pid), "topmost"

    # ③ 第一个枚举到的家族进程
    for pid in _toolhelp_pids():
        return pid, exe_path(pid), "first"

    return 0, "", "none"


if __name__ == "__main__":
    pid, path, how = find_game()
    print("pid=%d  how=%s\npath=%s" % (pid, how, path))
    if pid:
        for b, s, n in modules(pid)[:3]:
            print("  module 0x%X  size 0x%X  %s" % (b, s, n))

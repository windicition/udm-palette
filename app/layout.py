"""这份 exe 是哪一版，我们写死的偏移还对得上吗。

Celsys 每个发行包都是单独编译的（EX 也是），所以**版本号不等于布局**——EX 笔记
第 3 节就是这个结论。这里按 PE 指纹（timestamp + SizeOfImage + 文件大小）登记
一张表，运行时先验证再动手；验证不过就明确报"未登记的构建"，绝不拿旧偏移硬写。

指纹相同的两份才是同一个文件；相同的版本号不算。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import struct
from pathlib import Path

REGISTRY = Path(__file__).resolve().parent / "builds.json"

# 4.0.5.0 / 个人版（本机实测可用）。所有偏移都是 RVA。
RVAS_PRO_405 = {
    "global_obj": 0x4AE73B0,     # 全局指针 -> PWCurrentColorManager
    "model_vt": 0x3BFE068,       # PWColorSelectionModel 虚表
    "manager_vt": 0x3C02DF8,     # PWCurrentColorManager 虚表（用来验证布局）
    "setter": 0x159DD30,         # 设色 + 派发信号
    "panel_update": 0x16807A0,   # 同步管家条目 + 色轮
    "notify": 0x159E490,         # 加锁取当前条目 -> panel_update
    "wheel_ctrl_vt": 0x3C0E6E0,  # 色轮控件控制块虚表
}

DEFAULT_ENTRY = {
    "name": "优动漫PAINT 4.0.5.0 个人版",
    "kind": "PRO",
    "rvas": RVAS_PRO_405,
}

k32 = ctypes.WinDLL("kernel32", use_last_error=True)


# ------------------------------------------------------------------ 指纹
_FP_CACHE = {}


def fingerprint(path: str) -> dict:
    """PE 指纹：timestamp / SizeOfImage / 文件大小 + 版本资源里的产品名与版本号。

    只读 PE 头（几百字节）而不是整份 exe —— 这个函数每次 commit 都会调用一次。
    结果按 (路径, mtime, 大小) 记忆，同一个文件不会重复解析。
    """
    out = {"path": path, "timestamp": 0, "sizeofimage": 0, "filesize": 0,
           "product": "", "version": ""}
    try:
        st = os.stat(path)
    except OSError:
        return out
    memo = (path, st.st_mtime_ns, st.st_size)
    if memo in _FP_CACHE:
        return dict(_FP_CACHE[memo])
    out["filesize"] = st.st_size
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"MZ":
                return out
            f.seek(0x3C)
            pe = struct.unpack("<I", f.read(4))[0]
            f.seek(pe)
            if f.read(4) != b"PE\0\0":
                return out
            f.seek(pe + 8)
            out["timestamp"] = struct.unpack("<I", f.read(4))[0]
            f.seek(pe + 24 + 56)          # OptionalHeader + SizeOfImage
            out["sizeofimage"] = struct.unpack("<I", f.read(4))[0]
    except OSError:
        return out
    try:
        out["product"], out["version"] = _version_info(path)
    except Exception:
        pass
    _FP_CACHE[memo] = dict(out)
    return out


def _version_info(path: str):
    """产品名 + 文件版本，走 GetFileVersionInfoW，失败就留空。"""
    ver = ctypes.WinDLL("version", use_last_error=True)
    size = ver.GetFileVersionInfoSizeW(path, None)
    if not size:
        return "", ""
    buf = ctypes.create_string_buffer(size)
    if not ver.GetFileVersionInfoW(path, 0, size, buf):
        return "", ""
    product = ""
    ptr = ctypes.c_void_p()
    ln = wt.UINT()
    if ver.VerQueryValueW(buf, "\\VarFileInfo\\Translation", ctypes.byref(ptr),
                          ctypes.byref(ln)) and ln.value >= 4:
        lang, cp = struct.unpack("<HH", ctypes.string_at(ptr, 4))
        for key in ("ProductName", "FileDescription"):
            sub = "\\StringFileInfo\\%04x%04x\\%s" % (lang, cp, key)
            if ver.VerQueryValueW(buf, sub, ctypes.byref(ptr), ctypes.byref(ln)) and ln.value:
                product = ctypes.wstring_at(ptr, ln.value).strip("\0").strip()
                if product:
                    break
    verstr = ""
    if ver.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(ln)) and ln.value >= 52:
        raw = ctypes.string_at(ptr, 52)
        ms, ls = struct.unpack_from("<II", raw, 8)
        verstr = "%d.%d.%d.%d" % (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
    return product, verstr


def key_of(fp: dict) -> str:
    return "%d|%d|%d" % (fp["timestamp"], fp["sizeofimage"], fp["filesize"])


# ------------------------------------------------------------------ 登记表
def load() -> dict:
    try:
        return json.loads(REGISTRY.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save(reg: dict) -> None:
    try:
        REGISTRY.write_text(json.dumps(reg, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    except Exception:
        pass


def entry_for(path: str):
    """-> (rvas, source, fp).  source: registered / default / none"""
    fp = fingerprint(path)
    if not fp["timestamp"]:
        return None, "none", fp
    reg = load()
    hit = reg.get(key_of(fp))
    if hit and hit.get("rvas"):
        return hit, "registered", fp
    return None, "default", fp


# ------------------------------------------------------------------ 运行时验证
def entry(p, path: str = ""):
    """当前进程对应构建的偏移表 -> (rvas, source, fp)。不抛异常。"""
    path = path or getattr(p, "exe_path", "")
    e, source, fp = entry_for(path)
    return (e or DEFAULT_ENTRY)["rvas"], source, fp


def verify(p, path: str = "") -> dict:
    """在真进程上核对布局。

    p 是 probe3.P（只用到 rd/q/exe_base/exe_size）。
    先比虚表地址（登记表里有的话就是精确判定）；没有登记表就做结构自检，
    过了就顺手登记，过不了就报"未登记的构建"。
    """
    path = path or getattr(p, "exe_path", "")
    entry, source, fp = entry_for(path)
    res = {"ok": False, "why": "", "source": source, "key": key_of(fp) if fp["timestamp"] else "",
           "name": (entry or DEFAULT_ENTRY)["name"], "kind": (entry or DEFAULT_ENTRY)["kind"],
           "product": fp.get("product", ""), "version": fp.get("version", ""),
           "timestamp": fp["timestamp"], "sizeofimage": fp["sizeofimage"],
           "filesize": fp["filesize"]}
    rvas = (entry or DEFAULT_ENTRY)["rvas"]
    res["rvas"] = rvas
    base = p.exe_base
    obj = p.q(base + rvas["global_obj"])
    if not obj:
        res["why"] = "全局指针为空（偏移不对，或还没设过颜色）"
        return res

    if source == "registered":
        vt = p.q(obj)
        want = base + rvas["manager_vt"]
        if vt == want:
            res["ok"] = True
            res["why"] = "登记表精确匹配"
        else:
            res["why"] = "虚表不符：期望 0x%X 实际 0x%X" % (want, vt)
        return res

    # 未登记：结构自检（不猜名字，只看形状）
    vt = p.q(obj)
    if not (base <= vt < base + p.exe_size):
        res["why"] = "管理器虚表不在模块内（布局不同）"
        return res
    idx = struct.unpack("<i", p.rd(obj + 8, 4))[0]
    if not (-1 <= idx <= 15):
        res["why"] = "索引字段越界（布局不同）"
        return res
    rgb = p.rd(obj + 0x20, 12)
    if not rgb or len(rgb) < 12:
        res["why"] = "读不到第 0 条 RGB"
        return res
    if not all(rgb[i] == rgb[i + 1] == rgb[i + 2] == rgb[i + 3] for i in (0, 4, 8)):
        res["why"] = "第 0 条不是 RGB 三元组（布局不同）"
        return res

    res["ok"] = True
    res["why"] = "结构自检通过（未登记，已自动登记）"
    if res["key"]:
        reg = load()
        reg[res["key"]] = {
            "name": "%s %s" % (fp.get("product") or "优动漫PAINT", fp.get("version") or ""),
            "kind": "unknown",
            "rvas": dict(DEFAULT_ENTRY["rvas"]),
            "note": "结构自检通过、按 4.0.5 偏移登记；EX 专属功能未验证",
        }
        save(reg)
    return res


if __name__ == "__main__":
    import sys
    # 默认路径不再写死：优先命令行参数，其次环境变量 UDM_EXE。
    path = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("UDM_EXE", "")
    if not path:
        sys.exit(
            "没有指定优动漫主程序路径。\n"
            "  用法: python layout.py <UDMPaintPRO.exe 的完整路径>\n"
            "  或者先设置环境变量 UDM_EXE 指向它（永久设置示例，cmd）:\n"
            "      setx UDM_EXE \"C:\\Program Files\\CELSYS\\...\\UDMPaintPRO.exe\"\n"
            "  程序安装目录可以在优动漫「帮助 -> 版本信息」或快捷方式属性里找到。"
        )
    fp = fingerprint(path)
    print("path       ", fp["path"])
    print("product    ", fp["product"], fp["version"])
    print("timestamp  ", fp["timestamp"])
    print("sizeofimage", fp["sizeofimage"])
    print("filesize   ", fp["filesize"])
    print("key        ", key_of(fp))
    entry, source, _ = entry_for(path)
    print("registry   ", source, "->", (entry or DEFAULT_ENTRY)["name"])

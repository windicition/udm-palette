"""无界面探针 CLI。

    python -m probe payload             # 从进程内存里捞 QR payload
    python -m probe check               # 连上、握手、读一次颜色
    python -m probe bench --n 200       # 量往返延迟（加速开/关各跑一次）
    python -m probe watch               # 盯着颜色变化

真机验证靠的是它，不是 UI：先证明协议通了、延迟是多少，再谈画盘子。
"""
from __future__ import annotations

import argparse
import sys
import time

import client as C
import memscan
import proto


def _payload(args) -> proto.Payload:
    if args.url:
        return proto.decode_qr_url(args.url)
    try:
        res = memscan.find_payload(pid=args.pid, max_mb=args.max_mb,
                                   seconds=args.seconds, verbose=not args.quiet)
    except LookupError as exc:
        res = None
        print("%s" % exc)
    if not res:
        print()
        print("没找到。可能的原因和出路：")
        print("  1. Companion Mode 没开 —— 优动漫里 文件 > 连接智能手机，让二维码留在屏幕上")
        print("  2. 二维码在别的进程里 —— 加上 --pid 指定，或调大 --max-mb")
        print("  3. 最稳的退路：用手机扫那个二维码，把拿到的 URL 直接给它：")
        print("       --url \"https://companion.clip-studio.com/rc/zh-tw?s=...\"")
        raise SystemExit(2)
    p = res.payload
    print("扫描 %.1f MiB / %d 个进程 / %.2f 秒"
          % (res.scanned_bytes / 1048576.0, len(res.scanned_pids), res.elapsed))
    print("来源 %s @ pid %d %#x" % (res.hits[0][0], res.hits[0][1], res.hits[0][2]))
    if res.plaintext:
        print("明文 %r" % res.plaintext)
    return p


def _connect(args, payload: proto.Payload) -> C.CspClient:
    cli = C.CspClient(timeout=args.timeout)
    info = cli.connect(payload, host=args.host)
    print("握手成功：spec=%s quick_access=%s"
          % (info.get("RemoteCommandSpecVersionOfServer"), info.get("IsQuickAccessAvailable")))
    return cli


def cmd_payload(args) -> int:
    p = _payload(args)
    print()
    print("ips        %s" % ", ".join(p.ips))
    print("port       %d" % p.port)
    print("generation %s" % p.generation)
    print("password   %s…（%d 字符）" % (p.password[:2], len(p.password)))
    return 0


def cmd_check(args) -> int:
    payload = _payload(args)
    cli = _connect(args, payload)
    try:
        st = cli.read_color()
        print()
        print("颜色槽 %d  HSV %.1f°, %.1f%%, %.1f%%  %s"
              % (st.index, st.hsv[0], st.hsv[1], st.hsv[2], st.hex()))
        print("副色槽    HSV %.1f°, %.1f%%, %.1f%%"
              % (st.hsv_sub[0], st.hsv_sub[1], st.hsv_sub[2]))
        print("笔刷      size=%s alpha=%s" % (st.brush_size, st.alpha))
        print("延迟      %s" % cli.latency.summary())
        return 0
    finally:
        cli.close()


def cmd_bench(args) -> int:
    payload = _payload(args)
    cli = _connect(args, payload)
    try:
        before = cli.read_color()
        print()
        print("起始 %s" % before.hex())
        print("跑 %d 轮 set+read …" % args.n)
        mismatches = 0
        set_lat = C.Latency()
        read_lat = C.Latency()
        t0 = time.perf_counter()
        for i in range(args.n):
            h = (i * 37.0) % 360.0
            s = 40.0 + (i % 5) * 10.0
            v = 50.0 + (i % 4) * 10.0
            cli.set_color(h, s, v)
            set_lat.add(cli.latency.samples[-1])
            cli.read_color()
            read_lat.add(cli.latency.samples[-1])
            back = cli.read_color()
            if abs(back.hsv[0] - h) > 0.5 or abs(back.hsv[1] - s) > 0.5:
                mismatches += 1
        dt = time.perf_counter() - t0
        print()
        print("set_color   %s" % set_lat.summary())
        print("read_color  %s" % read_lat.summary())
        print("往返        %s" % cli.latency.summary())
        print("轮次        %.1f 次/秒" % (args.n / dt))
        print("颜色不符    %d / %d" % (mismatches, args.n))
        return 0 if mismatches == 0 else 1
    finally:
        cli.close()


def cmd_watch(args) -> int:
    payload = _payload(args)
    cli = _connect(args, payload)
    try:
        print()
        print("盯着颜色变化，Ctrl+C 退出")
        last = None
        while True:
            st = cli.read_color()
            key = (st.index, round(st.hsv[0], 1), round(st.hsv[1], 1), round(st.hsv[2], 1))
            if key != last:
                print("%s  槽%d  H%.1f S%.1f V%.1f  %s"
                      % (time.strftime("%H:%M:%S"), st.index, st.hsv[0], st.hsv[1],
                         st.hsv[2], st.hex()))
                last = key
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n停止")
        return 0
    finally:
        cli.close()


def main(argv=None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", help="直接给带 ?s= 的 URL（跳过内存扫描）")
    common.add_argument("--pid", type=int, help="指定目标进程 pid")
    common.add_argument("--host", help="覆盖 payload 里的 IP")
    common.add_argument("--timeout", type=float, default=3.0)
    common.add_argument("--max-mb", type=int, default=2048)
    common.add_argument("--seconds", type=float, default=20.0)
    common.add_argument("--quiet", action="store_true")

    p = argparse.ArgumentParser(prog="probe", description="CSP Companion 协议探针")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("payload", parents=[common]).set_defaults(func=cmd_payload)
    sub.add_parser("check", parents=[common]).set_defaults(func=cmd_check)

    b = sub.add_parser("bench", parents=[common])
    b.add_argument("--n", type=int, default=200)
    b.set_defaults(func=cmd_bench)

    w = sub.add_parser("watch", parents=[common])
    w.add_argument("--interval", type=float, default=0.15)
    w.set_defaults(func=cmd_watch)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except C.AuthError as exc:
        print("认证失败：%s" % exc.reason)
        return 3
    except (C.ClientError, proto.ProtocolError) as exc:
        print("失败：%s" % exc)
        return 4


if __name__ == "__main__":
    sys.exit(main())

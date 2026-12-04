"""命令行入口：start / verify / demo。

  python3 -m swaprun.cli start [--data-dir D] [--port-base P]
      本机前台启动组单中心与三个柜台的 HTTP 服务（Ctrl-C 退出）。
  python3 -m swaprun.cli verify
      实跑组单与柜台业务回归，失败以非零退出。
  python3 -m swaprun.cli demo
      两阶段实跑演示；阶段二以子进程重开持久数据。
"""
import argparse
import json
import os
import subprocess
import sys
import time

from .cluster import Cluster
from . import verify as verify_mod
from . import demo as demo_mod

DEFAULT_DATA = os.path.join(os.getcwd(), "data", "local")


def cmd_start(args):
    cluster = Cluster(args.data_dir, args.port_base).start()
    print("换物场本机服务已启动（Ctrl-C 退出）：")
    print(json.dumps({
        "center": f"http://127.0.0.1:{cluster.center.port}",
        "counters": {cid: f"http://127.0.0.1:{n.port}"
                     for cid, n in cluster.counters.items()},
        "data_dir": os.path.abspath(args.data_dir),
        "health": f"http://127.0.0.1:{cluster.center.port}/health"},
        ensure_ascii=False, indent=2))
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\n正在停止…")
    finally:
        cluster.stop()


def cmd_verify(_args):
    return verify_mod.main()


def cmd_demo(args):
    data_dir = os.path.abspath(args.data_dir)
    port_base = args.port_base
    demo_mod.run_phase1(data_dir, port_base)
    sys.stdout.flush()
    # 阶段二：独立进程重开同一数据目录，验证持久化
    code = subprocess.call(
        [sys.executable, "-u", "-m", "swaprun.cli", "demo-reopen",
         data_dir, str(port_base + 30)])
    if code != 0:
        raise SystemExit(code)


def cmd_demo_reopen(args):
    demo_mod.run_phase2(os.path.abspath(args.data_dir), args.port_base)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="swaprun")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("start")
    p.add_argument("--data-dir", default=DEFAULT_DATA)
    p.add_argument("--port-base", type=int, default=8810)
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("verify")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("demo")
    p.add_argument("--data-dir",
                   default=os.path.join(os.getcwd(), "data", "demo"))
    p.add_argument("--port-base", type=int, default=8820)
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("demo-reopen")
    p.add_argument("data_dir")
    p.add_argument("port_base", type=int)
    p.set_defaults(func=cmd_demo_reopen)

    args = parser.parse_args(argv)
    rc = args.func(args)
    if rc:
        raise SystemExit(rc)


if __name__ == "__main__":
    main()

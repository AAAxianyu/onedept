"""启动：python -m onedept.web [--port N] [--db 路径] [--run-id 编号]。自动找空闲端口（跳过 8766），打印实际端口。

--run-id：调用日志里的运行编号（缺省 adhoc-随机），录演示片段时指定（D-028）。
"""
from __future__ import annotations

import argparse
import socket

import uvicorn

from .app import create_app

AVOID = {8766}


def free_port(start: int = 8780, tries: int = 200) -> int:
    for p in range(start, start + tries):
        if p in AVOID:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("找不到空闲端口")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--db", default=None)
    ap.add_argument("--run-id", default=None, help="调用日志里的运行编号")
    args = ap.parse_args()
    port = args.port or free_port()
    app = create_app(args.db, run_id=args.run_id)
    p = app.state.get_provider()
    print(f"一人设备部 已启动：http://127.0.0.1:{port}/  （实际端口 {port}；provider={p.name}；run_id={p.run_id}）",
          flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()

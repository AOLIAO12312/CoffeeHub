"""CoffeeHub Demo 启动入口。"""
from __future__ import annotations

import argparse

import uvicorn

from coffeehub import config, db


def main() -> None:
    parser = argparse.ArgumentParser(description="CoffeeHub 动态排班智能体 Demo")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reset", action="store_true", help="启动前重置演示数据库")
    args = parser.parse_args()

    db.init_db(reset=args.reset)
    print(f"CoffeeHub 启动：http://{args.host}:{args.port}  (DB: {config.DB_PATH})")
    uvicorn.run("coffeehub.api:app", host=args.host, port=args.port, reload=False)


if __name__ == "__main__":
    main()

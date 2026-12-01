"""启动 HTTP 服务：python3 -m app.server [--port 8000] [--demo]"""

from __future__ import annotations

import argparse

from .api import serve
from .demo import build_demo, run_demo
from .store import Repository


def main() -> None:
    parser = argparse.ArgumentParser(description="建筑设计点评服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--demo", action="store_true",
                        help="载入演示数据并跑一遍完整场景")
    args = parser.parse_args()

    repo = build_demo()
    if args.demo:
        run_demo(repo)
    httpd = serve(repo, args.host, args.port)
    print("listening on http://%s:%d" % (args.host, args.port))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()

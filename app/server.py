"""启动 HTTP 服务：python3 -m app.server [选项]

状态持久化
----------
* 默认把整仓状态（点评数据 + 排考轮次）快照到 ``data/state.json``
  （可用 ``--state`` 或环境变量 ``APP_STATE_FILE`` 改路径）；
* 启动时若快照存在则直接恢复，重启后可接着办理同一轮，不会重复分配或复活过期通知；
* ``--reset`` 忽略并重建快照；``--no-state`` 用纯内存仓储（重启即清空）。

演示数据
--------
* ``--demo``：载入点评服务完整场景（林同学的公式/双评/裁决/复评）；
  同时载入一套多学员实操排考演示轮次（``app.exam_demo``）。
* ``--exam-demo``：只载入实操排考演示轮次（不含点评复评长场景）。
"""

from __future__ import annotations

import argparse
import os

from .api import serve
from .demo import build_demo, run_demo
from .persistence import load_repo
from .store import Repository


def build_server_repo(args) -> Repository:
    state_path = None if args.no_state else args.state
    if state_path and os.path.exists(state_path) and not args.reset:
        repo = load_repo(state_path)
        print("已从快照恢复状态：%s（轮次 %d 个，申请 %d 份）" % (
            state_path, len(repo.exam.rounds), len(repo.exam.applications)),
            flush=True)
        return repo

    repo = build_demo()
    if args.demo:
        run_demo(repo)
    if args.demo or args.exam_demo:
        from .exam_demo import build_exam_demo
        info = build_exam_demo(repo, with_fill=not args.no_fill)
        print("已载入实操排考演示轮次：%s；补位安排 %d 人；报名被拒 %s" % (
            info["round"],
            len(info["fill"]["allocated"]) if info["fill"] else 0,
            [r["student"] + ":" + r["code"] for r in info["rejected"]]),
            flush=True)
    if state_path:
        repo.state_path = state_path
        repo.persist()
        print("状态快照写入：%s" % state_path, flush=True)
    return repo


def main() -> None:
    parser = argparse.ArgumentParser(description="建筑设计点评 + 实操排考服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--demo", action="store_true",
                        help="载入点评完整场景 + 实操排考演示轮次")
    parser.add_argument("--exam-demo", action="store_true",
                        help="只载入实操排考演示轮次")
    parser.add_argument("--no-fill", action="store_true",
                        help="载入演示轮次但不立即跑第一次补位")
    parser.add_argument("--state", default=os.environ.get(
        "APP_STATE_FILE", os.path.join("data", "state.json")),
        help="状态快照路径（默认 data/state.json；环境变量 APP_STATE_FILE）")
    parser.add_argument("--no-state", action="store_true",
                        help="不做持久化，纯内存运行")
    parser.add_argument("--reset", action="store_true",
                        help="删除既有快照语义：忽略旧文件并重新播种")
    args = parser.parse_args()

    repo = build_server_repo(args)
    httpd = serve(repo, args.host, args.port)
    print("listening on http://%s:%d" % (args.host, args.port), flush=True)
    print("演示令牌：tok-course（课程组）/ tok-stu-lin 等；详见 README 与 examples/exam_flow.py",
          flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()

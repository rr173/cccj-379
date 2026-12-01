#!/usr/bin/env python3
"""可跑样例：跑一遍完整场景，并总结每一步结果。

    python3 examples/demo_flow.py           # 内存里跑一遍并打印
    python3 examples/demo_flow.py --serve   # 起 HTTP 服务（另起一路演示用）
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.demo import build_demo, run_demo  # noqa: E402
from app.model import Principal  # noqa: E402
from app import grading  # noqa: E402


def main() -> int:
    repo = build_demo()
    out = run_demo(repo)
    print("提交：", out["submission"])
    print("题页：", out["page"], " 公式：", out["f1"], "/", out["f2"])
    print()
    print("1) 首次发布（无裁决）：", out["first_publish"],
          "→ 冲突题项被拦下，整批不落库")
    print("2) v1 发布支撑：", json.dumps(out["results_v1"], ensure_ascii=False))
    print("3) v2 只改引导句后的评分状态：", json.dumps(out["status_v2"],
                                                       ensure_ascii=False))
    print("4) v3 把题 2 引用改指长得一样的 F2：",
          json.dumps(out["status_v3"], ensure_ascii=False),
          "原因：", json.dumps(out["v3_reasons"], ensure_ascii=False))
    print("5) 定向复评：", json.dumps(out["rechecks"], ensure_ascii=False))
    print("   题 1 复评：", json.dumps(out["recheck_q1"], ensure_ascii=False))
    print("   题 2 复评：", json.dumps(out["recheck_q2"], ensure_ascii=False))
    print("6) 历史成绩是否保留：", out["history_preserved"])

    sub = repo.submissions[out["submission"]]
    public = grading.public_result(sub, sub.id, Principal("mock-audit", "mock"))
    print()
    print("公众视图（无评阅原文）：")
    for row in public["results"]:
        print("   {item} {score}/{max}  v{ver}  {status}".format(
            item=row["item"], score=row["score"], max=row["max"],
            ver=row["published_version"], status=row["status"]))
    text_view = grading.reviewer_view(repo, Principal("mock-audit", "mock"),
                                      sub.id, out["page"])
    print("模拟账号可见的评阅原文：题页 v%d，%d 份评分，%d 条裁决。" % (
        text_view["version"], len(text_view["reviews"]),
        len(text_view["adjudications"])))
    return 0


def serve() -> int:
    from app.api import serve as serve_http
    repo = build_demo()
    run_demo(repo)
    httpd = serve_http(repo, "127.0.0.1", 8000)
    print("已加载演示数据，监听 http://127.0.0.1:8000")
    print("可用令牌：tok-stu-lin / tok-rev-a / tok-rev-b / tok-lead-c / "
          "tok-course / tok-mock-audit")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(serve() if "--serve" in sys.argv else main())

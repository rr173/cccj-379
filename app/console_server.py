"""外部核验台 HTTP 进程（独立于校内服务，可单独重启、使用独立状态文件）。

启动：

    python3 -m app.console_server --port 8010 \
        --state data/console_state.json --ingest-token tok-console-ingest

接口
----
* ``GET  /v1/health``                 健康检查（公开）
* ``GET  /v1/certs/{cert_no}``        公众核验：只返回 有效/失效 + 轮次 + 签发日期（公开）
* ``POST /v1/registrations``          校内服务登记证明（Bearer ingest token，幂等）
* ``POST /v1/invalidations``          校内服务登记失效（Bearer ingest token，幂等粘滞）
* ``GET  /v1/ledger``                 联调/运维账本（Bearer ingest token）
* ``POST /v1/_fault``                 演示/测试用故障开关：``{"drop_responses": N}``
  让接下来 N 条写入请求“服务端已落盘但响应被丢弃”，用于验证重试与重启续办。

零第三方依赖：Python 3.11 标准库 ``http.server``。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import urlparse

from .console import ConsoleLedger
from .errors import ApiError, unauthorized

INGEST_PATHS = frozenset({"/v1/registrations", "/v1/invalidations"})


class ConsoleApp:
    def __init__(self, ledger: ConsoleLedger, ingest_token: str) -> None:
        self.ledger = ledger
        self.ingest_token = ingest_token
        self.fault_lock = threading.Lock()
        self.fault_drop_next = 0

    # ------------------------------------------------------------ 故障注入

    def arm_drop(self, n: int) -> int:
        with self.fault_lock:
            self.fault_drop_next = max(0, int(n))
            return self.fault_drop_next

    def clear_fault(self) -> None:
        with self.fault_lock:
            self.fault_drop_next = 0

    def consume_drop(self) -> bool:
        """若有挂起的“丢响应”配额，消费一条并返回 True（调用方应直接断连不回包）。"""
        with self.fault_lock:
            if self.fault_drop_next > 0:
                self.fault_drop_next -= 1
                return True
            return False

    def fault_status(self) -> dict:
        with self.fault_lock:
            return {"drop_responses_remaining": self.fault_drop_next}

    # ------------------------------------------------------------ 分发

    def _auth(self, headers) -> None:
        auth = headers.get("Authorization", "") or ""
        parts = auth.split()
        ok = (len(parts) == 2 and parts[0].lower() == "bearer"
              and _constant_time_eq(parts[1], self.ingest_token))
        if not ok:
            raise unauthorized("核验台接入令牌无效")

    def dispatch(self, method: str, path: str, headers, payload: dict) -> tuple[int, dict]:
        if method == "GET" and path == "/v1/health":
            return 200, {"ok": True, "service": "cert-console",
                         "certs": len(self.ledger.certs)}

        if method == "GET" and path.startswith("/v1/certs/"):
            cert_no = path[len("/v1/certs/"):].strip("/")
            if "/" in cert_no or not cert_no:
                raise ApiError(404, "no_route", "没有这个核验路径")
            return 200, self.ledger.public_view(cert_no)

        if path in INGEST_PATHS and method == "POST":
            self._auth(headers)
            if path == "/v1/registrations":
                return self.ledger.register(payload)
            return self.ledger.invalidate(payload)

        if path == "/v1/ledger" and method == "GET":
            self._auth(headers)
            return 200, self.ledger.ledger_view()

        if path == "/v1/_fault" and method == "POST":
            self._auth(headers)
            if payload.get("clear"):
                self.clear_fault()
                return 200, {"fault": "cleared", **self.fault_status()}
            n = int(payload.get("drop_responses", 0) or 0)
            armed = self.arm_drop(n)
            return 200, {"fault": "drop_responses", "armed": armed}

        raise ApiError(404, "no_route", "核验台没有这个接口")

    def handler_class(self):
        app = self

        class ConsoleRequestHandler(BaseHTTPRequestHandler):
            server_version = "CertConsole/1.0"
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):  # 安静；演示脚本自己打印时间线
                pass

            def _read_json(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                if not raw:
                    return {}
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise ApiError(400, "invalid_json", "请求体必须是 JSON")
                if not isinstance(data, dict):
                    raise ApiError(400, "invalid_json", "请求体必须是 JSON 对象")
                return data

            def _handle(self, method: str) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                payload = self._read_json() if method == "POST" else {}
                try:
                    status, body = app.dispatch(method, path, self.headers, payload)
                except ApiError as err:
                    status, body = err.status, err.as_dict()
                except Exception as exc:  # 不泄露栈
                    status, body = 500, {"error": {
                        "code": "internal", "message": "核验台内部错误",
                        "details": {"type": type(exc).__name__}}}

                # 故障注入：写入与落盘已在 dispatch 内完成；这里丢弃响应并直接断连，
                # 模拟“对端已写入、调用方没收到回应”。
                if (method == "POST" and path in INGEST_PATHS
                        and app.consume_drop()):
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    return

                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        return ConsoleRequestHandler


def _constant_time_eq(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def serve_console(ledger: ConsoleLedger, host: str = "127.0.0.1",
                  port: int = 8010, ingest_token: str = "") -> ThreadingHTTPServer:
    app = ConsoleApp(ledger, ingest_token)
    httpd = ThreadingHTTPServer((host, port), app.handler_class())
    httpd.daemon_threads = True
    return httpd


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="外部实操资格证明核验台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--state", default=os.environ.get(
        "CERT_CONSOLE_STATE", os.path.join("data", "console_state.json")),
        help="核验台私有账本快照路径（默认 data/console_state.json）")
    parser.add_argument("--ingest-token", default=os.environ.get(
        "CERT_CONSOLE_TOKEN", "tok-console-ingest"),
        help="校内服务登记/失效接入令牌")
    parser.add_argument("--reset", action="store_true",
                        help="忽略既有快照，从空账本启动")
    args = parser.parse_args(argv)

    if args.state and os.path.exists(args.state) and not args.reset:
        ledger = ConsoleLedger.load(args.state)
        print("核验台已从私有快照恢复账本：%s（证号 %d 张，消息记录 %d 条）"
              % (args.state, len(ledger.certs), len(ledger.messages)), flush=True)
    else:
        ledger = ConsoleLedger(state_path=args.state or None)
        if args.state:
            ledger.save()
            print("核验台已建立空账本并写入：%s" % args.state, flush=True)

    httpd = serve_console(ledger, args.host, args.port, args.ingest_token)
    print("核验台 listening on http://%s:%d" % (args.host, args.port), flush=True)
    print("公众查询（无需令牌）：GET http://%s:%d/v1/certs/CERT-0001"
          % (args.host, args.port), flush=True)
    print("接入令牌：%s" % args.ingest_token, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

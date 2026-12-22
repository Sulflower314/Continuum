"""为本机非 MCP 客户端提供带身份验证的 JSON 接口。"""

from __future__ import annotations

import hmac
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .service import GatewayError, Identifier, Principal, TaskGateway


LOOPBACK = "127.0.0.1"
MAX_REQUEST_BYTES = 64 * 1024
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}")


class Caller(Principal):
    token_env: Identifier


def load_callers(path: Path) -> dict[str, Principal]:
    try:
        entries = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(entries, list) or not entries:
            raise ValueError
        callers: dict[str, Principal] = {}
        for entry in entries:
            caller = Caller.model_validate(entry)
            token = os.environ.get(caller.token_env, "")
            if not TOKEN.fullmatch(token) or token in callers:
                raise ValueError
            callers[token] = caller
        return callers
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError("调用者配置无效，或环境变量中的令牌缺失、重复、格式错误。") from exc


class TaskHTTPServer(ThreadingHTTPServer):
    def __init__(self, port: int, gateway: TaskGateway, callers: dict[str, Principal]) -> None:
        if not 0 <= port <= 65535:
            raise ValueError("端口必须在 0 到 65535 之间。")
        self.gateway = gateway
        self.callers = callers
        super().__init__((LOOPBACK, port), TaskHandler)


class TaskHandler(BaseHTTPRequestHandler):
    server: TaskHTTPServer
    timeout = 10

    def do_POST(self) -> None:
        try:
            self._check_host()
            principal = self._authenticate()
            prefixes = ("/v1/tasks/", "/v1/memory/")
            prefix = next((candidate for candidate in prefixes if self.path.startswith(candidate)), None)
            if prefix is None:
                raise GatewayError(404, "unknown_operation", "Unknown task endpoint.")
            name = self.path.removeprefix(prefix)
            result = self.server.gateway.call(principal, name, self._read_arguments())
        except GatewayError as error:
            self._reply(error.status, {"error": error.payload})
        except TimeoutError:
            self._reply(408, {"error": {"code": "request_timeout", "message": "Request timed out."}})
        else:
            self._reply(200, {"result": result})

    def _check_host(self) -> None:
        host = f"{LOOPBACK}:{self.server.server_port}"
        if self.headers.get_all("Host") != [host] or "Origin" in self.headers:
            raise GatewayError(403, "forbidden", "Only direct loopback clients are allowed.")

    def _authenticate(self) -> Principal:
        headers = self.headers.get_all("Authorization", [])
        scheme, _, token = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
        if scheme.lower() == "bearer" and TOKEN.fullmatch(token):
            for candidate, principal in self.server.callers.items():
                if hmac.compare_digest(candidate, token):
                    return principal
        raise GatewayError(401, "unauthenticated", "A valid bearer token is required.")

    def _read_arguments(self) -> dict:
        if self.headers.get_content_type() != "application/json":
            raise GatewayError(415, "unsupported_media_type", "Use application/json.")
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
                or "Transfer-Encoding" in self.headers):
            raise GatewayError(400, "invalid_request", "Provide one valid Content-Length.")
        length = int(lengths[0])
        if not 0 < length <= MAX_REQUEST_BYTES:
            raise GatewayError(413, "invalid_length", "Request body must be between 1 byte and 64 KiB.")
        try:
            data = self.rfile.read(length)
            if len(data) != length:
                raise ValueError
            arguments = json.loads(data.decode("utf-8"))
            if not isinstance(arguments, dict):
                raise ValueError
            return arguments
        except (ValueError, RecursionError) as exc:
            raise GatewayError(400, "invalid_arguments", "Send a UTF-8 JSON object.") from exc

    def _reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=True).encode("ascii")
        self.send_response(status)
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        # 默认 HTTP 日志包含请求行，任务 ID 等内容不写入日志。
        pass

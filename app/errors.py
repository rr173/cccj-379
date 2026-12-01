"""统一错误类型：HTTP 层据此映射状态码。"""

from __future__ import annotations


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details if details is not None else {}

    def as_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message,
                          "details": self.details}}


def bad_request(code: str, message: str, **details) -> ApiError:
    return ApiError(400, code, message, details)


def unauthorized(message: str = "需要登录") -> ApiError:
    return ApiError(401, "unauthorized", message)


def forbidden(message: str = "无权访问") -> ApiError:
    return ApiError(403, "forbidden", message)


def not_found(message: str) -> ApiError:
    return ApiError(404, "not_found", message)


def conflict(code: str, message: str, **details) -> ApiError:
    return ApiError(409, code, message, details)

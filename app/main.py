# -*- coding: utf-8 -*-
"""FastAPI 应用装配：挂路由、错误转换、访问日志降噪、后台守护线程（旧 app/server.py 收口）。"""
import logging
import re
import threading
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable

from fastapi import FastAPI, Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, Response

from app import logging_setup
from app.errors import JobError, PayloadTooLarge
from app.routers import health as health_router
from app.routers import jobs as jobs_router
from app.routers import preview as preview_router
from app.routers import print as print_router
from app.routers import state as state_router
from app.routers import stats as stats_router
from app.services import jobs as jobs_service
from app.services import printer as printer_service


def should_suppress(path: str, code: int | None) -> bool:
    """访问日志降噪判定（纯函数）：/api/state、/api/health 且状态码 < 400 才抑制。"""
    return path in ("/api/state", "/api/health") and code is not None and code < 400


# HTTP 状态码 → 错误码（与 app/errors.py 的作业错误码同一套命名；客户端只认 code）。
_HTTP_CODES = {404: "not_found", 503: "busy", 500: "internal_error"}


def _http_code(status: int) -> str:
    """HTTP 状态码 → 机器可读错误码（未登记的状态码归为 http_<status>）。"""
    return _HTTP_CODES.get(status, "http_%d" % status)


# uvicorn 的 access 日志模板固定为：
#   '%s - "%s %s HTTP/%s" %d'
# （客户端地址、方法、路径、HTTP 版本、状态码）。我们用正则匹配**渲染后的消息**，
# 不依赖 record.args 的下标位置：旧实现取 args[2]/args[4]，一旦 uvicorn 调整
# 日志模板或参数顺序，过滤器就会静默失效（不报错、只是日志开始刷屏）。
# 分组：1=方法，2=路径，3=状态码。
_ACCESS_RE = re.compile(r'"(\w+) (\S+) HTTP/[\d.]+" (\d{3})')


def parse_access_line(message: str) -> tuple[str, int] | None:
    """从 access 日志消息里解析 (path, status)；无法解析返回 None。"""
    m = _ACCESS_RE.search(message)
    if not m:
        return None
    return m.group(2).split("?")[0], int(m.group(3))


class PollNoiseFilter(logging.Filter):
    """uvicorn.access 过滤器：丢弃轮询端点（state/health）成功的访问日志。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            parsed = parse_access_line(record.getMessage())
            if parsed is None:
                return True
            return not should_suppress(*parsed)
        except Exception:
            # 任何意外都放行日志：宁可多打日志，也不要吞掉真正的访问记录
            return True


def _install_log_filter() -> None:
    """给 uvicorn.access 挂上降噪过滤器（幂等，可重复调用 create_app）。"""
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, PollNoiseFilter) for f in access_logger.filters):
        access_logger.addFilter(PollNoiseFilter())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """启动：初始化存储（建目录/建库/恢复作业）+ 起三条后台守护线程。

    存储初始化以前藏在 jobs.py 的模块导入期，导致任何 import app.services.jobs
    都要求 DATA_DIR 可写；放回这里即可，与后台线程一起作为“服务启动”的一部分。
    """
    jobs_service.init_storage()
    for target in (jobs_service._worker, printer_service._status_loop, jobs_service._cleanup_loop):
        threading.Thread(target=target, daemon=True, name=target.__name__).start()
    # LibreOffice 预热放后台线程：冷启动首次 Office 转换慢 3 秒以上（见 conversion.prewarm_libreoffice），
    # 不能让它阻塞服务就绪，也不能让第一个上传 Office 文档的用户买单。
    from app.services import conversion as conversion_service
    threading.Thread(target=conversion_service.prewarm_libreoffice, daemon=True,
                     name="lo-prewarm").start()
    yield


def create_app() -> FastAPI:
    """装配 FastAPI 应用：挂路由、装错误转换与日志降噪，返回 app。"""
    # 先配日志：后面 lifespan 里的存储恢复/预热都要用 INFO 级别的日志留痕
    logging_setup.configure()
    app = FastAPI(lifespan=lifespan)
    app.include_router(health_router.router)
    app.include_router(state_router.router)
    app.include_router(stats_router.router)
    app.include_router(jobs_router.router)
    app.include_router(print_router.router)
    app.include_router(preview_router.router)

    @app.middleware("http")
    async def _wire_headers(request: Request, call_next: Callable[..., Any]) -> Response:
        response = await call_next(request)
        response.headers["cache-control"] = "no-store"
        if response.headers.get("content-type", "").startswith("application/json"):
            response.headers["content-type"] = "application/json; charset=utf-8"
        return response

    @app.exception_handler(JobError)
    async def _job_error(request: Request, exc: JobError) -> Response:
        status = 413 if isinstance(exc, PayloadTooLarge) else 400
        # code 是给客户端的机器可读分支键（见 app/errors.py），error 仍是中文文案
        return JSONResponse({"error": str(exc), "code": exc.code}, status_code=status)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if exc.status_code == 405:   # 用户拍板：错误方法保留 FastAPI 原生 405
            return JSONResponse(
                {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
            )
        if exc.status_code == 404:
            return JSONResponse({"error": "未找到该接口", "code": "not_found"},
                                status_code=404)
        return JSONResponse({"error": str(exc.detail), "code": _http_code(exc.status_code)},
                            status_code=exc.status_code)

    _install_log_filter()
    return app


app = create_app()

# -*- coding: utf-8 -*-
"""FastAPI 应用装配：挂路由、错误转换、访问日志降噪、后台守护线程（旧 app/server.py 收口）。"""
import logging
import threading
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable

from fastapi import FastAPI, Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, Response

from app.errors import JobError, PayloadTooLarge
from app.routers import health as health_router
from app.routers import jobs as jobs_router
from app.routers import preview as preview_router
from app.routers import print as print_router
from app.routers import state as state_router
from app.services import jobs as jobs_service
from app.services import printer as printer_service


def should_suppress(path: str, code: int | None) -> bool:
    """访问日志降噪判定（纯函数）：/api/state、/api/health 且状态码 < 400 才抑制。"""
    return path in ("/api/state", "/api/health") and code is not None and code < 400


class PollNoiseFilter(logging.Filter):
    """uvicorn.access 过滤器：丢弃轮询端点（state/health）成功的访问日志。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            args = record.args
            if args and len(args) >= 5:
                path = str(args[2]).split("?")[0]
                return not should_suppress(path, int(args[4]))
        except Exception:
            pass
        return True


def _install_log_filter() -> None:
    """给 uvicorn.access 挂上降噪过滤器（幂等，可重复调用 create_app）。"""
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, PollNoiseFilter) for f in access_logger.filters):
        access_logger.addFilter(PollNoiseFilter())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """启动三条后台守护线程（旧 main() 的 worker/status/cleanup 循环）。"""
    for target in (jobs_service._worker, printer_service._status_loop, jobs_service._cleanup_loop):
        threading.Thread(target=target, daemon=True, name=target.__name__).start()
    yield


def create_app() -> FastAPI:
    """装配 FastAPI 应用：挂路由、装错误转换与日志降噪，返回 app。"""
    app = FastAPI(lifespan=lifespan)
    app.include_router(health_router.router)
    app.include_router(state_router.router)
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
        code = 413 if isinstance(exc, PayloadTooLarge) else 400
        return JSONResponse({"error": str(exc)}, status_code=code)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if exc.status_code == 405:   # 用户拍板：错误方法保留 FastAPI 原生 405
            return JSONResponse(
                {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
            )
        if exc.status_code == 404:
            return JSONResponse({"error": "未找到该接口"}, status_code=404)
        return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code)

    _install_log_filter()
    return app


app = create_app()

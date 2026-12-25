# -*- coding: utf-8 -*-
"""/api/print 与 /api/test 打印提交路由（表单解析 + 错误转换 + 调 services）。"""
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from app import deps
from app.errors import JobError
from app.schemas import job_wire
from app.services import jobs

log = logging.getLogger(__name__)

router = APIRouter()

_INTERNAL_ERROR = "服务处理失败，请稍后重试"


@router.post("/api/print", dependencies=[Depends(deps.post_slot)])
async def submit_print(request: Request) -> dict[str, Any]:
    """提交打印作业（上传分片或预览 token），返回排队中的作业视图。"""
    try:
        fields, files = await deps.read_upload(request)
        job = await run_in_threadpool(
            jobs.submit_print, fields, files, deps.client_ip(request)
        )
    except JobError:
        raise                      # → 400 / 413 全局处理器（错误体 {"error": ...}）
    except Exception:
        log.exception("提交打印作业异常")
        raise HTTPException(500, _INTERNAL_ERROR)
    return {"ok": True, "job": job_wire(jobs.job_view(job))}


@router.post("/api/test", dependencies=[Depends(deps.post_slot)])
async def submit_test(request: Request) -> dict[str, Any]:
    """提交测试页作业，返回排队中的作业视图。"""
    try:
        fields, _files = await deps.read_upload(request)   # 复用 body 长度校验（旧 do_POST 对所有 POST 先校验）
        job = await run_in_threadpool(jobs.submit_test, deps.client_ip(request))
    except JobError:
        raise
    except Exception:
        log.exception("生成测试页异常")
        raise HTTPException(500, _INTERNAL_ERROR)
    return {"ok": True, "job": job_wire(jobs.job_view(job))}

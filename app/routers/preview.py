# -*- coding: utf-8 -*-
"""/api/preview 预览生成（POST）与页面 PNG 读取（GET）路由。"""
import asyncio
import json
import logging
import os
import re
from typing import Any

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, JSONResponse, Response

from app import deps
from app.config import PAPERS
from app.errors import JobError
from app.services import conversion, jobs, preview

router = APIRouter()

_PREVIEW_INTERNAL = "预览生成失败，请稍后重试"
_NOT_FOUND = {"error": "预览不存在"}


def _parse_per_page(raw: str | None) -> dict[str, dict[str, Any]]:
    """解析 JSON 逐页设置；页码/rotate/scale 非法则丢弃该项，不报错。

    只接受对象形式，键为 1-based 页码字符串，值为 {rotate, scale, fit_to_page}
    的子集；每个字段单独校验，整项无有效字段时忽略。
    """
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in data.items():
        if not isinstance(key, str) or not key.strip().isdigit():
            continue
        page = int(key.strip())
        if page < 1 or not isinstance(value, dict):
            continue
        entry: dict[str, Any] = {}
        if "rotate" in value and conversion.valid_rotate(value["rotate"]):
            entry["rotate"] = conversion.coerce_rotate(value["rotate"])
        if "scale" in value and conversion.valid_scale(value["scale"]):
            entry["scale"] = conversion.coerce_scale(value["scale"])
        if "fit_to_page" in value:
            entry["fit_to_page"] = bool(value["fit_to_page"])
        if entry:
            out[str(page)] = entry
    return out


@router.get("/api/preview/{token}/{name}")
def preview_page(token: str, name: str) -> Response:
    """返回某页预览 PNG；token 或文件不合法 / 缺失返回 404 预览不存在。

    用 FileResponse 直接逗流发送，不把整张 PNG 读进内存：预览图单页可达几百 KB，
    并发轮询轮播时逐个 read() 会白白揩一份拷贝（且开的是同步 def，跑在线程池）。
    """
    if not re.match(r"^[0-9a-f]{8,32}$", token):
        return JSONResponse(_NOT_FOUND, status_code=404)
    # basename 后仍要拒绝路径分隔与隐藏文件，防止 token 拼接穿过目录
    safe_name = os.path.basename(name)
    if not safe_name.endswith(".png") or safe_name.startswith("."):
        return JSONResponse(_NOT_FOUND, status_code=404)
    fp = os.path.join(preview.PREVIEW_DIR, token, safe_name)
    if not os.path.isfile(fp):
        return JSONResponse(_NOT_FOUND, status_code=404)
    return FileResponse(fp, media_type="image/png")


@router.post("/api/preview", dependencies=[Depends(deps.post_slot)])
async def submit_preview(request: Request) -> dict[str, Any]:
    """生成上传文件的预览（PDF → 前若干页 PNG），返回预览信息。"""
    try:
        fields, files = await deps.read_upload(request)
        if not files:
            raise JobError("没有收到文件")
        # fit_to_page 是新字段名，fit 为旧字段名，两者兼容
        fit_on = fields.get("fit_to_page", fields.get("fit")) in ("1", "true", "on")
        per_page = _parse_per_page(fields.get("per_page"))
        scale = conversion.coerce_scale(fields.get("scale"))
        meta = {
            "paper": fields.get("paper") if fields.get("paper") in PAPERS else "A4",
            "fit": fit_on,
            "scale": scale,
            "pages": conversion.parse_pages(fields.get("pages")),
        }
        record_fields = dict(
            fields,
            fit="1" if fit_on else "0",
            job_id=(fields.get("job_id") or "").strip(),
            scale=(fields.get("scale") or "").strip(),
            fit_to_page="1" if fit_on else "0",
            per_page=(fields.get("per_page") or "").strip(),
        )
        # rotate: 仅接受 0/90/180/270，非法值归零
        try:
            rotate = int(fields.get("rotate", 0))
        except (ValueError, TypeError):
            rotate = 0
        if rotate not in (0, 90, 180, 270):
            rotate = 0
        # 预览渲染与建档并行：两者目录/数据互不相干（一个写 PREVIEW_DIR 转 PDF 渲染，
        # 一个写 JOBS_DIR 存原始上传），串行白白多等一次大文件落盘。
        # return_exceptions=True：渲染失败时建档线程不会因 gather 提前返回而被丢下
        # （CPython 语义：其余 awaitable 继续跑完），必须等它落地后回滚幽灵记录，
        # 否则历史里永久留一条用户看不见的「未打印」。
        info, view = await asyncio.gather(
            run_in_threadpool(preview.build_preview, files, meta, rotate, per_page),
            run_in_threadpool(jobs.submit_preview_job, record_fields, files,
                              deps.reported_ip(record_fields, request)),
            return_exceptions=True,
        )
        if isinstance(info, BaseException):
            if isinstance(view, dict):
                jobs.discard_preview_record(view["job_id"])
            raise info
        if isinstance(view, BaseException):
            raise view
    except JobError:
        raise                      # → 400 / 413 全局处理器（错误体 {"error": ...}）
    except Exception:
        logging.exception("生成预览异常")
        raise HTTPException(500, _PREVIEW_INTERNAL)
    return {**info, "job_id": view["job_id"]}

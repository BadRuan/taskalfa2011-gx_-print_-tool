# -*- coding: utf-8 -*-
"""/api/preview 预览生成（POST）与页面 PNG 读取（GET）路由。"""
import logging
import os
import re
from typing import Any

from fastapi import APIRouter, Depends, Request
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from app import deps
from app.config import PAPERS
from app.errors import JobError
from app.services import conversion, preview

router = APIRouter()

_PREVIEW_INTERNAL = "预览生成失败，请稍后重试"
_NOT_FOUND = {"error": "预览不存在"}


@router.get("/api/preview/{token}/{name}")
def preview_page(token: str, name: str) -> Response:
    """返回某页预览 PNG；token 或文件不合法 / 缺失返回 404 预览不存在。"""
    if not re.match(r"^[0-9a-f]{8,32}$", token):
        return JSONResponse(_NOT_FOUND, status_code=404)
    safe_name = os.path.basename(name)
    if not safe_name.endswith(".png"):
        return JSONResponse(_NOT_FOUND, status_code=404)
    fp = os.path.join(preview.PREVIEW_DIR, token, safe_name)
    if not os.path.isfile(fp):
        return JSONResponse(_NOT_FOUND, status_code=404)
    with open(fp, "rb") as f:
        data = f.read()
    return Response(data, media_type="image/png")


@router.post("/api/preview", dependencies=[Depends(deps.post_slot)])
async def submit_preview(request: Request) -> dict[str, Any]:
    """生成上传文件的预览（PDF → 前若干页 PNG），返回预览信息。"""
    try:
        fields, files = await deps.read_upload(request)
        if not files:
            raise JobError("没有收到文件")
        meta = {
            "paper": fields.get("paper") if fields.get("paper") in PAPERS else "A4",
            "fit": fields.get("fit") in ("1", "true", "on"),
            "pages": conversion.parse_pages(fields.get("pages")),
        }
        # rotate: 仅接受 0/90/180/270，非法值归零
        try:
            rotate = int(fields.get("rotate", 0))
        except (ValueError, TypeError):
            rotate = 0
        if rotate not in (0, 90, 180, 270):
            rotate = 0
        info = await run_in_threadpool(preview.build_preview, files, meta, rotate)
    except JobError:
        raise                      # → 400 / 413 全局处理器（错误体 {"error": ...}）
    except Exception:
        logging.exception("生成预览异常")
        raise HTTPException(500, _PREVIEW_INTERNAL)
    return info

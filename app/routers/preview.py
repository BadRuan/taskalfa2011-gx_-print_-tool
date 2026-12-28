# -*- coding: utf-8 -*-
"""/api/preview 预览生成（POST）、就地重渲染（POST .../settings）与页面 PNG 读取（GET）路由。"""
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
from app.errors import JobError, PayloadTooLarge, PreviewExpired, PreviewInvalid
from app.services import conversion, jobs, preview

log = logging.getLogger(__name__)

router = APIRouter()

_PREVIEW_INTERNAL = "预览生成失败，请稍后重试"
_NOT_FOUND = {"error": "预览不存在"}
# 设置请求只有几十个字段的 JSON，不该出现大体积请求体（防护性与上传同源：
# 直连后端时 Content-Length 仍要挡一道）。
_SETTINGS_BODY_LIMIT = 64 * 1024


def _parse_per_page(raw: str | None) -> dict[str, dict[str, Any]]:
    """解析 JSON 逐页设置（表单字段是字符串）；归一逻辑在 services.preview。"""
    return preview.normalize_per_page(raw) if raw else {}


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
        # 旋转后是否缩到纸张内：False（默认）= 转 90°/270° 时软件盒换向、内容仍 100%。
        rotate_shrink = fields.get("rotate_shrink") in ("1", "true", "on")
        per_page = _parse_per_page(fields.get("per_page"))
        scale = conversion.coerce_scale(fields.get("scale"))
        meta = {
            "paper": fields.get("paper") if fields.get("paper") in PAPERS else "A4",
            "fit": fit_on,
            "scale": scale,
            "rotate_shrink": rotate_shrink,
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
                              deps.client_ip(request)),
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
        log.exception("生成预览异常")
        raise HTTPException(500, _PREVIEW_INTERNAL)
    return {**info, "job_id": view["job_id"]}


@router.post("/api/preview/{token}/settings", dependencies=[Depends(deps.post_slot)])
async def update_preview_settings(token: str, request: Request) -> dict[str, Any]:
    """就地重渲染预览（不重传文件）：旋转/缩放/纸张/页码就改后重画受影响的页。

    旧路径下改一个旋转就要把整个文件重传一遍，用户看到「空白→重新出图」；
    这里用 token 指向服务端已有的 job.pdf，只跑受影响页的 gs，响应与
    POST /api/preview 同形，前端可以原地替换图片。
    """
    if not re.match(r"^[0-9a-f]{8,32}$", token):
        raise PreviewInvalid("预览标识不合法")
    payload = await _read_settings_body(request)
    try:
        info = await run_in_threadpool(preview.apply_settings, token, payload)
    except PreviewExpired:
        # 与 GET /api/preview/{token}/{name} 对齐：资源不存在就是 404，
        # 客户端据 code=preview_expired 回退到「重传文件」路径。
        return JSONResponse({"error": "预览已过期，请重新选择文件",
                             "code": "preview_expired"}, status_code=404)
    except JobError:
        raise
    except Exception:
        log.exception("就地重渲染预览异常")
        raise HTTPException(500, _PREVIEW_INTERNAL)
    # 记录同步是一次 SQLite 写：放线程池，别在事件循环里做
    await run_in_threadpool(_sync_preview_record, payload, info.get("range"))
    job_id = str(payload.get("job_id") or "").strip()
    return {**info, **({"job_id": job_id} if job_id else {})}


async def _read_settings_body(request: Request) -> dict[str, Any]:
    """读取并校验设置请求体：累计字节上限 + JSON 对象。

    只靠 Content-Length 不够（chunked 请求没有这个头），所以按流累计计数——
    与上传路径 `deps.read_upload` 的双层校验同一思路。设置体积上限 64KB：
    正常的逐页设置（几百页）也远小于它。
    """
    length = (request.headers.get("content-length") or "").strip()
    if length.isdigit() and int(length) > _SETTINGS_BODY_LIMIT:
        raise PayloadTooLarge("设置请求体过大")
    total = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        total += len(chunk)
        if total > _SETTINGS_BODY_LIMIT:
            raise PayloadTooLarge("设置请求体过大")
        chunks.append(chunk)
    try:
        payload = json.loads(b"".join(chunks))
    except (ValueError, UnicodeDecodeError):
        raise JobError("请求内容不是合法的 JSON") from None
    if not isinstance(payload, dict):
        raise JobError("请求内容格式不正确")
    return payload


def _sync_preview_record(payload: dict[str, Any],
                         rendered_range: list[int] | None = None) -> None:
    """把就地重渲染后的几何参数同步到那条「未打印」记录（历史页不显示旧设置）。

    记录同步失败不能影响预览本身：历史里最多显示旧参数，打印仍以 meta.json
    为权威，所以这整段包在 try 里，只记 warning。
    """
    job_id = str(payload.get("job_id") or "").strip()
    if not job_id:
        return
    try:
        patch: dict[str, Any] = {}
        if isinstance(payload.get("paper"), str) and payload["paper"] in PAPERS:
            patch["paper"] = payload["paper"]
        if "fit_to_page" in payload:
            patch["fit"] = bool(payload["fit_to_page"])
        elif "fit" in payload:
            patch["fit"] = bool(payload["fit"])
        if "rotate" in payload and conversion.valid_rotate(payload["rotate"]):
            patch["rotate"] = conversion.coerce_rotate(payload["rotate"])
        if "rotate_shrink" in payload:
            patch["rotate_shrink"] = bool(payload["rotate_shrink"])
        if "pages" in payload:
            # 用渲染时归一/夹取过的范围（如 1-999 → 1-5），而不是用户原始输入；
            # 全量预览（空 pages）与建档路径一致存 None。
            rng = preview.coerce_range(payload["pages"])
            patch["pages"] = list(rendered_range) if rng and rendered_range else None
        if "per_page" in payload:
            patch["per_page"] = preview.normalize_per_page(payload["per_page"])
        jobs.update_preview_record(job_id, patch)
    except Exception:
        # 记录同步失败不影响预览：历史里最多显示旧参数，打印仍以 meta.json 为权威。
        log.warning("同步预览记录失败 job_id=%s", job_id, exc_info=True)

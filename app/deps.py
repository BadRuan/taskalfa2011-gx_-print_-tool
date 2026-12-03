# -*- coding: utf-8 -*-
"""跨路由共享的 HTTP 依赖（FastAPI 依赖注入风格）：来源 IP、POST 并发信号量、multipart 提取。"""
import ipaddress
import threading
from typing import Iterator

from starlette.exceptions import HTTPException
from starlette.requests import Request

from app.config import MAX_POST_CONCURRENCY, MAX_UPLOAD
from app.errors import JobError, PayloadTooLarge

# POST 并发上限：单个上传最多吃 300MB 内存 + 一次转换，ThreadingHTTPServer
# 默认无界接客，几个大文件同时传就可能把宿主内存打爆 → 超限直接 503。
# 信号量语义保留：非阻塞 acquire 失败 → 503，finally 里 release（占用逻辑在路由层）。
post_slots: threading.BoundedSemaphore = threading.BoundedSemaphore(MAX_POST_CONCURRENCY)


def post_slot() -> Iterator[None]:
    """POST 并发闸门（三端点共享）：非阻塞 acquire，超限抛 503，用完 finally 释放。"""
    if not post_slots.acquire(blocking=False):
        raise HTTPException(503, "服务繁忙，请稍后重试")
    try:
        yield
    finally:
        post_slots.release()


def client_ip(request: Request) -> str:
    """取请求来源 IP：X-Forwarded-For 首跳优先，无则直连地址，拿不到返回 "-"。"""
    fwd = request.headers.get("X-Forwarded-For")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "-"


def reported_ip(fields: dict[str, str], request: Request) -> str:
    """取作业来源 IP：优先接受前端上报的 client_ip，非法值回退服务端来源 IP。

    client_ip 是信任边界输入（随表单提交、存库展示），必须做形状校验：
    仅接受 ipaddress 能解析的 IPv4/IPv6 字面量，超长（>45 字符）直接视为非法；
    非法/缺失时回退 client_ip(request) 的 XFF 首跳 / 直连逻辑。
    """
    value = fields.get("client_ip", "").strip()
    if value and len(value) <= 45:
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            pass
    return client_ip(request)


async def read_upload(request: Request) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
    """解析 multipart 上传：字段值 .strip()，任意带 filename 的 part 算文件（文件名原文）。"""
    try:
        length = int(request.headers.get("content-length") or "")
    except ValueError:
        length = -1          # Content-Length 缺失/为空/不是数字（如 "abc"）
    if length < 0:
        raise JobError("请求头 Content-Length 不合法")
    if length > MAX_UPLOAD:
        raise PayloadTooLarge("文件超过 300 MB 上限")
    form = await request.form()
    fields: dict[str, str] = {}
    files: list[tuple[str, bytes]] = []
    for name, value in form.multi_items():
        filename = getattr(value, "filename", None)
        if filename:
            files.append((filename, await value.read()))
            await value.close()          # UploadFile 自带 SpooledTemporaryFile，读完即关
        elif name:
            if isinstance(value, str):
                fields[name] = value.strip()
            else:
                fields[name] = (await value.read()).decode("utf-8", "replace").strip()
                await value.close()
    return fields, files

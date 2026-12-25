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
    """取作业来源 IP（历史记录里展示的那个地址）。

    **取 X-Forwarded-For 的最后一跳，不取首跳**：本服务是局域网内网部署，首跳完全由
    客户端控制（随手带一个 `X-Forwarded-For: 1.2.3.4` 就能伪造来源，历史里就会出现
    一条不属于任何人的记录）。入口只有 nginx（print-web），它在 nginx.conf 里用
    `$remote_addr` **覆盖** XFF，所以最后一跳就是真实客户端的内网地址；就算部署的是
    旧版 nginx（`$proxy_add_x_forwarded_for` 追加式），最后一跳仍是 nginx 看到的
    `$remote_addr`，同样可信。

    没有 XFF（开发态直连 / vite 代理）时用直连地址；拿不到或不是合法 IP
    返回 "-"（不要往库里塞 "testclient" 这类非地址字符串）。
    """
    forwarded = request.headers.get("X-Forwarded-For") or ""
    for raw in reversed(forwarded.split(",")):
        normalized = _as_ip(raw.strip())
        if normalized:
            return normalized
    host = request.client.host if request.client else ""
    return _as_ip(host) or "-"


def _as_ip(value: str) -> str | None:
    """把字符串归一成 IPv4/IPv6 字面量；非法/过长返回 None（不做任何宽松解析）。"""
    if not value or len(value) > 45:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


async def read_upload(request: Request) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
    """解析 multipart 上传：字段值 .strip()，任意带 filename 的 part 算文件（文件名原文）。

    体积检查分两层：
      1. 请求头层的 Content-Length（快速拒绝，避免开始读巨型请求体）；
      2. 读流时的累计字节数（防 chunked 编码或无/伪 Content-Length 绕过第一层）。
    以前只做第 1 层，chunked 请求可以直接绕过 300MB 上限。
    """
    # chunked 编码没有可信的总长度，无法预先做体积判断。生产路径上 nginx
    # （client_max_body_size 300m）已拦一层，但直连后端时就是一个缺口，
    # 所以这里直接拒绝——本项目所有上传都来自浏览器表单，不会用 chunked。
    transfer_encoding = (request.headers.get("transfer-encoding") or "").lower()
    if "chunked" in transfer_encoding:
        raise JobError(
            "不支持分块上传（Transfer-Encoding: chunked），请带上 Content-Length 重试"
        )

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
    # 第二层：实际读出的字节数。Content-Length 与实际 body 不符时（伪造头），
    # 累计值一旦越限立刻中断，不等到整个请求体读完。
    total = 0

    def _charge(n: int) -> None:
        nonlocal total
        total += n
        if total > MAX_UPLOAD:
            raise PayloadTooLarge("文件超过 300 MB 上限")

    for name, value in form.multi_items():
        filename = getattr(value, "filename", None)
        if filename:
            payload = await value.read()
            await value.close()          # UploadFile 自带 SpooledTemporaryFile，读完即关
            _charge(len(payload))
            files.append((filename, payload))
        elif name:
            if isinstance(value, str):
                fields[name] = value.strip()
            else:
                payload = await value.read()
                await value.close()
                _charge(len(payload))
                fields[name] = payload.decode("utf-8", "replace").strip()
    return fields, files

# -*- coding: utf-8 -*-
"""/api/jobs 作业列表查询路由（筛选 + 服务端分页 + 筛选面数据）。"""
import datetime
import re
from typing import Any

from fastapi import APIRouter, Query
from starlette.exceptions import HTTPException

from app.schemas import job_wire
from app.services import jobs

router = APIRouter()

# 允许的枚举值：非法值直接 400，不静默返回“空结果”。
# 静默忽略拼错的条件最坑：用户以为筛过了，实际看到的是全部。
_STATUSES = ("unprinted", "pending", "printing", "done", "error")
_DUPLEXES = ("off", "long", "short")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _check_date(name: str, value: str | None) -> None:
    """日期参数必须是 YYYY-MM-DD（前端 <input type=date> 就是这个形状）。"""
    if not value:
        return
    if not _DATE_RE.match(value):
        raise HTTPException(400, "%s 应为 YYYY-MM-DD 格式" % name)
    # 月份/日期造假（2026-13-45）也在这里挡掉：只做正则会把它们当成合法字符串比大小
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        raise HTTPException(400, "%s 不是有效日期" % name) from None


@router.get("/api/jobs")
def get_jobs(
    limit: int | None = Query(
        default=None, ge=1, le=1000,
        description="最多返回条数；不传则返回全部（兼容旧前端）",
    ),
    offset: int = Query(default=0, ge=0, description="跳过条数（分页用）"),
    status: str | None = Query(default=None, description="作业状态精确匹配"),
    client_ip: str | None = Query(default=None, description="来源 IP 包含匹配（忽略大小写）"),
    paper: str | None = Query(default=None, description="纸张精确匹配（A4/A3…）"),
    duplex: str | None = Query(default=None, description="单双面精确匹配（off/long/short）"),
    q: str | None = Query(default=None, description="文件名包含匹配（忽略大小写）"),
    date_from: str | None = Query(default=None, description="起始日期 YYYY-MM-DD（本地时区，含当天）"),
    date_to: str | None = Query(default=None, description="结束日期 YYYY-MM-DD（本地时区，含当天）"),
) -> dict[str, Any]:
    """作业按创建时间倒序返回，支持筛选与服务端分页。

    历史记录永久保留，全量返回会随时间线性变慢，因此：
    - 不传任何参数：与旧行为一致（全量、按创建时间倒序）；
    - 传 `limit`/`offset`：返回该页，并附 `total`（**命中筛选条件**的总条数）供前端算页数。

    `papers` 永远是全库去重纸张（不含筛选），供「纸张」下拉——筛窄之后下拉不能只剩
    一个选项，否则用户退不回来。
    """
    if status and status not in _STATUSES:
        raise HTTPException(400, "status 取值应为 %s" % " / ".join(_STATUSES))
    if duplex and duplex not in _DUPLEXES:
        raise HTTPException(400, "duplex 取值应为 %s" % " / ".join(_DUPLEXES))
    _check_date("date_from", date_from)
    _check_date("date_to", date_to)

    filters = {
        "status": status or "",
        "client_ip": client_ip or "",
        "paper": paper or "",
        "duplex": duplex or "",
        "q": q or "",
        "date_from": date_from or "",
        "date_to": date_to or "",
    }
    active = {k: v for k, v in filters.items() if v}

    items = jobs.list_jobs(limit, offset, active or None)
    payload: dict[str, Any] = {
        "jobs": [job_wire(jobs.job_view(j)) for j in items],
        "papers": jobs.distinct_papers(),
        "offset": offset,
        # total 永远是「命中筛选条件」的条数：前端算页数、显示“共 N 条”都用它。
        # 以前只在传 limit 时返回（为兼容更早的全量接口），现在总是返回——
        # 只加键不删键，旧调用方忽略即可。
        "total": jobs.count_jobs(active or None),
    }
    if limit is not None:
        payload["limit"] = limit
    return payload

# -*- coding: utf-8 -*-
"""/api/jobs 作业列表查询路由。"""
from typing import Any

from fastapi import APIRouter, Query

from app.schemas import job_wire
from app.services import jobs

router = APIRouter()


@router.get("/api/jobs")
def get_jobs(
    limit: int | None = Query(
        default=None, ge=1, le=1000,
        description="最多返回条数；不传则返回全部（兼容旧前端）",
    ),
    offset: int = Query(default=0, ge=0, description="跳过条数（分页用）"),
) -> dict[str, Any]:
    """作业按创建时间倒序返回。

    历史记录永久保留，全量返回会随时间线性变慢，因此支持可选分页：
    - 不传 limit：与旧行为一致，返回全部（前端「打印历史」当前用法）；
    - 传 limit/offset：返回该页，并附 ``total`` 供前端显示总条数。
    """
    items = jobs.list_jobs(limit, offset)
    payload: dict[str, Any] = {"jobs": [job_wire(jobs.job_view(j)) for j in items]}
    if limit is not None:
        payload["total"] = jobs.count_jobs()
        payload["limit"] = limit
        payload["offset"] = offset
    return payload

# -*- coding: utf-8 -*-
"""/api/jobs 作业列表查询路由。"""
from typing import Any

from fastapi import APIRouter

from app.schemas import job_wire
from app.services import jobs

router = APIRouter()


@router.get("/api/jobs")
def get_jobs() -> dict[str, Any]:
    """全部作业按创建时间倒序（旧 do_GET 的 /api/jobs 分支）。"""
    return {"jobs": [job_wire(jobs.job_view(j)) for j in jobs.list_jobs()]}

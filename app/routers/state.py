# -*- coding: utf-8 -*-
"""/api/state 打印机状态与最近作业路由。"""
from typing import Any

from fastapi import APIRouter

from app.schemas import job_wire
from app.services import jobs, printer

router = APIRouter()


@router.get("/api/state")
def get_state() -> dict[str, Any]:
    """打印机状态 + 最近 30 条作业（旧 do_GET 的 /api/state 分支）。"""
    return {
        "printer": printer.printer_status(),
        "jobs": [job_wire(jobs.job_view(j)) for j in jobs.list_jobs(30)],
    }

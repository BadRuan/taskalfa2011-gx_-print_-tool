# -*- coding: utf-8 -*-
"""/api/stats 数据总览统计路由（已打印次数 / 实体纸张数 / 设备台数）。"""
from fastapi import APIRouter

from app.services import jobs

router = APIRouter()


@router.get("/api/stats")
def get_stats() -> dict[str, int]:
    """返回数据总览的三项累计值（口径见 ``jobs.stats`` 的 docstring）。

    无 query 参数、无分页：总览是**全库累计**，只算已打印（status=done）的作业，
    与「打印历史」的分页/筛选互不影响。
    """
    return jobs.stats()

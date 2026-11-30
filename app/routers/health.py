# -*- coding: utf-8 -*-
"""/api/health 健康检查路由。"""
from fastapi import APIRouter

router = APIRouter()


@router.get("/api/health")
def health() -> dict[str, bool]:
    """返回固定健康状态（旧 do_GET 的 /api/health 分支）。"""
    return {"ok": True}

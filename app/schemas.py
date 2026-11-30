# -*- coding: utf-8 -*-
"""wire 层序列化：开放模型，逐字节透传作业 dict，不归一化。

旧 app/server.py 的 job_view() 直接 dict(job) + 补展示字段，wire 上
「pending 作业不输出 finished_ts 键（不是 null）」。这里用 pydantic 开放模型
（extra="allow"）+ model_dump(exclude_unset=True) 复现：字段一律 Optional[Any]
以杜绝任何类型归一化（如 float→int、tuple→list），absent 键（finished_ts）经
exclude_unset 保持缺席，present 键（含 None）原样输出。
"""
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict


class JobView(BaseModel):
    """作业 wire 形状（开放模型：保留未知键，绝不归一化取值）。"""

    model_config = ConfigDict(extra="allow")

    id: Any = None
    name: Any = None
    size: Any = None
    copies: Any = None
    duplex: Any = None
    paper: Any = None
    dpi: Any = None
    fit: Any = None
    pages: Any = None
    status: Any = None
    message: Any = None
    client_ip: Any = None
    created_ts: Any = None
    finished_ts: Any = None
    files: Any = None
    file: Any = None
    status_text: Any = None
    duplex_text: Any = None
    created_text: Any = None
    finished_text: Any = None
    print_text: Any = None
    paper_text: Any = None
    size_text: Any = None


def job_wire(job: Mapping[str, Any]) -> dict[str, Any]:
    """把作业 dict 序列化为 wire dict：键集合与取值逐项透传。

    pending 作业（无 finished_ts 键）经 exclude_unset 亦不输出 finished_ts。
    """
    return JobView(**job).model_dump(exclude_unset=True)

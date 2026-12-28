# -*- coding: utf-8 -*-
"""wire 层序列化：开放模型，逐字节透传作业 dict，不归一化。

旧 app/server.py 的 job_view() 直接 dict(job) + 补展示字段，wire 上
「pending 作业不输出 finished_ts 键（不是 null）」。这里用 pydantic 开放模型
（extra="allow"）+ model_dump(exclude_unset=True) 复现：字段一律 Optional[Any]
以杜绝任何类型归一化（如 float→int、tuple→list），absent 键（finished_ts）经
exclude_unset 保持缺席，present 键（含 None）原样输出。

为什么所有字段必须是 ``Any``、不能写具体类型（如 ``id: str``、``size: int``）：
1. pydantic 会按注解做校验与 coerce：注解成 ``int`` 时 ``True`` 会变 ``1``、
   ``"1.5"`` 会被转换或拒绝；注解成 ``float`` 时 ``1`` 会变 ``1.0``。wire 层的
   契约是**字节级透传**作业记录，一旦归一化，前端收到的就不再是作业本身的值。
2. ``pages`` 在作业记录里是 tuple、``per_page`` 是嵌套 dict、老库缺列时值是
   ``None``——具体类型要么写不完整，要么只能靠 cast 说谎。
3. 这是**开放字典**：派生展示键与作业记录里 DB 未来新增的列都在同一层，
   闭集字段声明必然滞后于真实键集。
"""
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict

from app.models import JobWire


class JobView(BaseModel):
    """作业 wire 形状（开放模型：保留未知键，绝不归一化取值）。

    字段逐个保持 ``Any``：换成具体类型就等于让 pydantic 参与校验/转换，
    wire 字节会与作业记录脱钩（理由见模块 docstring）。
    """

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


def job_wire(job: Mapping[str, Any]) -> JobWire:
    """把作业 dict 序列化为 wire dict：键集合与取值逐项透传。

    pending 作业（无 finished_ts 键）经 exclude_unset 亦不输出 finished_ts。
    """
    return JobView(**job).model_dump(exclude_unset=True)

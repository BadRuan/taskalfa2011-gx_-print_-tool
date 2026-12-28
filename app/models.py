# -*- coding: utf-8 -*-
"""作业记录的类型形状（TypedDict）与 wire 层字典别名。

为什么 wire 层的值类型一律 `Any`（``JobWire = dict[str, Any]``）：
wire 是**字节级透传层**，不是校验层。``job_view()`` 把作业记录原键全量带出后
只补展示键，``schemas.JobView`` 的字段也全是 ``Any``——任何具体的 wire 值类型
都会立刻变成谎话，并且诱使实现去"顺手归一化"：

1. pydantic 不归一化是刻意设计：``fit`` 是 bool、``created_ts`` 是 float、
   ``pages`` 是 tuple，前端按 JSON 原样消费；若给 ``JobView`` 写
   ``float``/``list`` 之类注解，pydantic 会按注解做 coerce（`1` → `1.0`、
   tuple → list），wire 字节就与作业记录不再一致。
2. wire 是**开放字典**：派生展示键（status_text/size_text/…）与作业记录里
   DB 未来新增的列都出现在同一层，闭集 TypedDict 必然会漏键或多键。
3. 现存记录来自 DB row（``_row_to_dict``），老库缺列时值为 None，写具体类型
   只能靠 cast 骗过检查器，等于把类型谎话写进调用方。

存储侧（``StoredJob``）恰恰相反：键集合由 ``db._FIELDS`` 固定，可以且应该
写实——读的时候 ``.get()``/``NotRequired`` 对应"这一路径可能没有这个键"。
"""
from typing import Any, NotRequired, TypedDict


class PerPageEntry(TypedDict, total=False):
    """逐页覆盖参数（预览 meta 的 ``per_page`` 值形状）。"""

    rotate: int
    scale: int
    fit_to_page: bool
    rotate_shrink: bool


class JobRecord(TypedDict):
    """每条作业必然存在的核心键（submit_* 构造时就写满）。"""

    id: str
    name: str
    status: str
    created_ts: float
    size: int
    copies: int
    duplex: str
    paper: str
    dpi: int
    fit: bool


class StoredJob(JobRecord):
    """内存缓存与 SQLite 中的完整作业记录：核心键 + 按创建路径出现的扩展键。"""

    rotate: NotRequired[int]
    scale: NotRequired[int]
    rotate_shrink: NotRequired[bool]
    pages: NotRequired[tuple[int, int] | None]
    per_page: NotRequired[dict[str, PerPageEntry]]
    message: NotRequired[str]
    client_ip: NotRequired[str]
    finished_ts: NotRequired[float | None]
    kpsl_size: NotRequired[int]
    # 实体纸张数（双面已折算、乘过份数）：打印成功时落库，仅用于「数据总览」统计
    sheets: NotRequired[int]
    files: NotRequired[list[str]]
    file: NotRequired[str]


# wire 层作业视图：开放字典，值一律 Any（理由见模块 docstring）。
JobWire = dict[str, Any]

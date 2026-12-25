# -*- coding: utf-8 -*-
"""应用日志初始化：让 `app.*` 的 INFO 日志真的能看见。

## 为什么需要这一步

uvicorn 只给自己的 logger（`uvicorn` / `uvicorn.error` / `uvicorn.access`）挂 handler，
**root logger 仍然是 WARNING 且没有 handler**。于是本项目的 `logging.info(...)`
（如「转换缓存命中」「已摘掉 mso-fit-shape-to-text」「从 SQLite 恢复 N 条」）在容器里
`podman logs` 一条都看不到——排障时只能靠 `logging.warning/exception`，而这些恰好都是
“出事了”的分支，正常路径完全静默。

这里给 `app` 这一个父 logger 挂一个 StreamHandler 并把 propagate 关掉：
- 只影响 `app.*`，不动 root，也不影响 uvicorn 自己的访问日志；
- 幂等（重复调用不会叠加 handler，更不会出现每行日志打两遍）；
- 级别可用 `LOG_LEVEL` 环境变量覆盖（默认 INFO，设 WARNING 即恢复旧行为）。
"""
import logging
import sys

from app import config

# 一个 logger 名下的 handler 用属性做标记，避免重复挂载（幂等）
_HANDLER_TAG = "_app_log_handler"


def level_from_env(default: str = "INFO") -> int:
    """把 `config.LOG_LEVEL` 解析成 logging 级别；非法值退回 default。"""
    raw = (getattr(config, "LOG_LEVEL", default) or default).strip().upper()
    value = logging.getLevelName(raw)
    return value if isinstance(value, int) else logging.getLevelName(default)


def configure(level: int | None = None) -> logging.Logger:
    """给 `app` logger 设级别并挂 handler（幂等），返回该 logger。"""
    logger = logging.getLogger("app")
    logger.setLevel(level_from_env() if level is None else level)
    # 自己处理，不往 root 传：root 没有 handler，传上去只会被 lastResort 丢掉
    logger.propagate = False
    if not any(getattr(h, _HANDLER_TAG, False) for h in logger.handlers):
        handler = logging.StreamHandler(sys.stderr)
        # 与 uvicorn 默认格式对齐（`INFO:     ...`），额外带上 logger 名便于定位模块
        handler.setFormatter(logging.Formatter("%(levelname)s:     [%(name)s] %(message)s"))
        setattr(handler, _HANDLER_TAG, True)
        logger.addHandler(handler)
    return logger

# -*- coding: utf-8 -*-
"""测试引导：在 import app.* 之前把环境隔离到临时目录。

- DATA_DIR 强制指向临时目录，宿主和容器里跑都不会污染真实服务数据；
- PRINTER_IP/PRINTER_PORT 指向本机闭合端口，打印机相关路径秒失败；
- 定位仓库根（宿主 <root>，容器 /app）并置 sys.path，使 `import app.*` 可用。

注意：存储初始化（建目录 / 建表 / 恢复作业）自 v2.0.3 起**不再**发生在
`app.services.jobs` 的模块导入期，而由这里显式调用 `jobs.init_storage()`。
在此之前，任何 `import app.services.jobs` 都会顺带建库，测试才能直接用
`db._conn()` 查询；显式初始化让依赖关系可见，也允许纯函数模块被无副作用导入。
"""
import os
import sys
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="taskalfa-test-")
os.environ["PRINTER_IP"] = "127.0.0.1"
os.environ["PRINTER_PORT"] = "1"

_here = os.path.dirname(os.path.abspath(__file__))
_root = os.path.dirname(_here)
for _cand in (_root, os.path.join(_root, "app")):
    if _cand not in sys.path:
        sys.path.insert(0, _cand)

# 显式初始化测试库（等价于服务启动时 lifespan 做的那一步）。
from app.services import jobs as _jobs  # noqa: E402  (必须在 DATA_DIR 设定之后)

_jobs.init_storage()

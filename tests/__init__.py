# -*- coding: utf-8 -*-
"""测试引导：在 import app.* / server 之前把环境隔离到临时目录。

- DATA_DIR 强制指向临时目录，宿主和容器里跑都不会污染真实服务数据；
- PRINTER_IP/PRINTER_PORT 指向本机闭合端口，打印机相关路径秒失败；
- 定位仓库根（宿主 <root>，容器 /app）并置 sys.path，使 `import app.*` 可用；
  <root>/app 同时上行，兼容旧 `import server`（Task 4 前的混合期）。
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

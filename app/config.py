# -*- coding: utf-8 -*-
"""集中配置：环境变量与打印常量（与 app/server.py 顶部 1:1 一致）。"""
import os
import re

# ---------------------------------------------------------------- config
PRINTER_IP: str = os.environ.get("PRINTER_IP", "192.168.0.199")
PRINTER_PORT: int = int(os.environ.get("PRINTER_PORT", "9100"))
# 语义以 app/server.py 现状为准（服务监听端口，int）
WEB_PORT: int = int(os.environ.get("WEB_PORT", "8080"))
DATA_DIR: str = os.environ.get("DATA_DIR", "/data")
FILTER: str = os.environ.get("KPSL_FILTER", "/app/rastertokpsl_A3")
SNMP_COMMUNITY: str = os.environ.get("SNMP_COMMUNITY", "public")
KEEP_DAYS: int = int(os.environ.get("KEEP_DAYS", "30"))
MAX_UPLOAD: int = 300 * 1024 * 1024
# POST 并发上限：单个上传最多吃 300MB 内存 + 一次转换，ThreadingHTTPServer
# 默认无界接客，几个大文件同时传就可能把宿主内存打爆 → 超限直接 503。
MAX_POST_CONCURRENCY: int = 4

PAPERS: dict[str, tuple[int, int]] = {
    "A4": (595, 842),
    "A3": (842, 1191),
    "A5": (420, 595),
    "Letter": (612, 792),
    "Legal": (612, 1008),
}

# 可打印区（pt，取自官方 PPD 的 ImageableArea：<纸> llx lly urx ury）。
# A4 = 12 10 583 832 → 571x822pt = 201.4x290.0mm，与 Windows 驱动发出的 4760x6814 点一致。
IMAGEABLE: dict[str, tuple[int, int]] = {
    "A4": (571, 822),
    "A3": (818, 1171),     # 12 10 830 1181
    "A5": (397, 575),      # 12 10 409 585
    "Letter": (588, 768),  # 12 08 600 776
    "Legal": (588, 992),   # 12 08 600 1000
}
# 不可打印边距（仅用于非缩放时的 PageOffset 居中裁边）
PAGE_MARGIN: tuple[int, int] = (12, 10)

# 打印机物理分辨率 600x600；不要用 300/1200——滤镜会按 PPD 默认值解释，
# 光栅分辨率与它声明的分辨率不一致时几何会整体错位。
RASTER_DPI: int = 600

# CUPS 光栅文件头长度（字节）：patch_raster_header 改 duplex/翻转位的定位基准。
CUPS_HDR_LEN: int = 1796

# 页码范围「起-止」解析用（如 "1-4"）。
PAGES_RE: re.Pattern[str] = re.compile(r"^\s*(\d+)\s*-\s*(\d+)\s*$")

# -*- coding: utf-8 -*-
"""集中配置：环境变量与打印常量（与 app/server.py 顶部 1:1 一致）。"""
import os
import re

# ---------------------------------------------------------------- config
PRINTER_IP: str = os.environ.get("PRINTER_IP", "192.168.0.199")
PRINTER_PORT: int = int(os.environ.get("PRINTER_PORT", "9100"))
# 容器内 uvicorn 监听端口。与 compose 的 WEB_PORT（**宿主**发布端口）是两个不同的
# 概念：这里固定 8080，不读环境变量——否则宿主传 WEB_PORT=9090 时会把它一起带进
# 容器，Dockerfile 的 HEALTHCHECK 去连 9090 而 uvicorn 仍在 8080，容器永久 unhealthy。
APP_PORT: int = 8080
DATA_DIR: str = os.environ.get("DATA_DIR", "/data")
FILTER: str = os.environ.get("KPSL_FILTER", "/app/rastertokpsl_A3")
SNMP_COMMUNITY: str = os.environ.get("SNMP_COMMUNITY", "public")
KEEP_DAYS: int = int(os.environ.get("KEEP_DAYS", "30"))
MAX_UPLOAD: int = 300 * 1024 * 1024
# POST 并发上限：单个上传最多吃 300MB 内存 + 一次转换，ThreadingHTTPServer
# 默认无界接客，几个大文件同时传就可能把宿主内存打爆 → 超限直接 503。
MAX_POST_CONCURRENCY: int = 4

# 可接受的上传扩展名白名单（小写，含点）。
# 目的是把「用户输入 → 复杂解析器」的裸露面收窄：非白名单扩展名在进 gs/
# libreoffice 之前就拒掉，而不是先跑一遍转换器再从产物里猜结果。
# 与前端 UploadZone.vue 的 ACCEPT 保持一致。
PDF_EXTENSIONS: frozenset[str] = frozenset({".pdf"})
PS_EXTENSIONS: frozenset[str] = frozenset({".ps", ".eps"})
IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp"}
)
# LibreOffice 能转的办公文档；纯文本（.txt/.csv）也走 LO。
OFFICE_EXTENSIONS: frozenset[str] = frozenset({
    ".doc", ".docx", ".odt", ".rtf", ".txt",
    ".xls", ".xlsx", ".ods", ".csv",
    ".ppt", ".pptx", ".odp",
})
SUPPORTED_EXTENSIONS: frozenset[str] = (
    PDF_EXTENSIONS | PS_EXTENSIONS | IMAGE_EXTENSIONS | OFFICE_EXTENSIONS
)

# Pillow 解压炸弹护栏：默认值（约 1.79 亿像素）对 A3@600dpi 完全够用，
# 显式写出来是为了让上限可见、可调，而不是藏在 Pillow 默认值里。
MAX_IMAGE_PIXELS: int = 200_000_000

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

# 单次打印的硬上限：打印链路会把整份文档先写成 CUPS 光栅（再转 KPSL），
# A4@600dpi 8bpc 灰度约 32.6 MB/页、A3 约 66 MB/页——几百页就能把 /data 写满。
# 上限做成环境变量是因为「多大算大」取决于部署机器的磁盘，而不是代码。
MAX_PRINT_PAGES: int = int(os.environ.get("MAX_PRINT_PAGES", "200"))
MAX_RASTER_BYTES: int = int(os.environ.get("MAX_RASTER_BYTES", str(2 * 1024 ** 3)))

# 画面上限：多帧图片（多页 TIFF/GIF）以前只按**单帧**像素控总量，
# 帧数不限 → 300 MB 上传额度内就能把内存吃干。现在同时限制帧数与累计像素。
# 日志级别：uvicorn 把 root logger 留在 WARNING，本项目大量 logging.info
# （缓存命中、OOXML 预处理、启动恢复…）默认看不见。这里给 `app` logger 单独设级别，
# 设成 WARNING 即回到「只打异常」的旧观感（见 app/logging_setup.py）。
LOG_LEVEL: str = os.environ.get("LOG_LEVEL", "INFO")

MAX_IMAGE_FRAMES: int = int(os.environ.get("MAX_IMAGE_FRAMES", "50"))
MAX_IMAGE_TOTAL_PIXELS: int = int(
    os.environ.get("MAX_IMAGE_TOTAL_PIXELS", str(200_000_000)))

# 打印机物理分辨率 600x600；不要用 300/1200——滤镜会按 PPD 默认值解释，
# 光栅分辨率与它声明的分辨率不一致时几何会整体错位。
RASTER_DPI: int = 600

# CUPS 光栅文件头长度（字节）：patch_raster_header 改 duplex/翻转位的定位基准。
CUPS_HDR_LEN: int = 1796

# 页码范围「起-止」解析用（如 "1-4"）。
PAGES_RE: re.Pattern[str] = re.compile(r"^\s*(\d+)\s*-\s*(\d+)\s*$")

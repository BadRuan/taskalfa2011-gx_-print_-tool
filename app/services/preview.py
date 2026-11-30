# -*- coding: utf-8 -*-
"""预览生成与清理（从 app/server.py 平移）：上传文件 → PDF → 前若干页 PNG。"""
import json
import os
import shutil
import struct
import time
import uuid
from typing import Any

from app.config import DATA_DIR, PAGE_MARGIN, PAPERS
from app.errors import JobError
from app.services import conversion

PREVIEW_DIR = os.path.join(DATA_DIR, "preview")
PREVIEW_MAX_PAGES = 12      # 预览最多渲染多少页
PREVIEW_DPI = 120
PREVIEW_KEEP_HOURS = 24

os.makedirs(PREVIEW_DIR, exist_ok=True)


def render_preview_page(pdf: str, png: str, page: int, paper: str, fit: bool,
                        rotate: int = 0) -> None:
    """用和正式打印完全相同的几何参数渲染单页 PNG（缩放/裁边一致）。

    rotate: 顺时针旋转角度（0/90/180/270），90/270 时交换宽高并注入旋转指令。
    """
    w, h = conversion.page_box(paper)
    if rotate in (90, 270):
        w, h = h, w
    cmd = ["gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=pnggray",
           "-r%d" % PREVIEW_DPI,
           "-dDEVICEWIDTHPOINTS=%d" % w, "-dDEVICEHEIGHTPOINTS=%d" % h,
           "-dFIXEDMEDIA",
           "-dFirstPage=%d" % page, "-dLastPage=%d" % page,
           "-sOutputFile=" + png]
    if rotate:
        # PostScript 旋转：translate 到中心 → rotate → translate 回来
        ps_rotate = "%d rotate" % (-rotate)
        cmd += ["-c", "<< /BeginPage { %s } >> setpagedevice" % ps_rotate, "-f"]
    if fit:
        cmd += ["-dPDFFitPage", pdf]
    else:
        mx, my = PAGE_MARGIN
        cmd += ["-c", "<</PageOffset [%d %d]>> setpagedevice" % (-mx, -my), "-f", pdf]
    conversion._run(cmd)


def build_preview(upload_parts: list[tuple[str, bytes]],
                  meta: dict[str, Any], rotate: int = 0) -> dict[str, Any]:
    """上传文件 → 转 PDF → 渲染前若干页 PNG，返回前端渲染预览所需的元信息。

    rotate: 顺时针旋转角度（0/90/180/270），写入 meta.json 供打印时复用。
    """
    token = uuid.uuid4().hex[:16]
    workdir = os.path.join(PREVIEW_DIR, token)
    os.makedirs(workdir, exist_ok=True)
    names = []
    for i, (filename, payload) in enumerate(upload_parts):
        safe = os.path.basename(filename) or ("file%d" % i)
        while os.path.exists(os.path.join(workdir, safe)):
            safe = "%d_%s" % (i, safe)
        with open(os.path.join(workdir, safe), "wb") as f:
            f.write(payload)
        names.append(safe)
    total = sum(len(payload) for _, payload in upload_parts)
    pdf = conversion.job_pdf({"files": names}, workdir)
    target = os.path.join(workdir, "job.pdf")
    if os.path.abspath(pdf) != os.path.abspath(target):
        shutil.copyfile(pdf, target)
    for name in names:                       # 原文件留着没用，省空间
        try:
            os.unlink(os.path.join(workdir, name))
        except Exception:
            pass
    try:
        count = conversion.pdf_page_count(target)
    except Exception:
        raise JobError("文件已损坏或不是有效的 PDF") from None
    if count <= 0:
        raise JobError("文件里没有可打印的页面")
    paper = meta.get("paper", "A4")
    fit = bool(meta.get("fit"))
    rng = conversion.resolve_pages(target, meta.get("pages"), count)
    first, last = rng if rng else (1, count)
    span = last - first + 1
    # meta.json 是 token 打印的几何权威（WYSIWYG：预览什么样就打什么样）
    with open(os.path.join(workdir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({"name": "、".join(names)[:80], "size": total,
                   "created": time.time(), "paper": paper, "fit": fit,
                   "rotate": rotate,
                   "pages": list(rng) if rng else None}, f, ensure_ascii=False)
    rendered = min(span, PREVIEW_MAX_PAGES)
    images = []
    for page in range(first, first + rendered):
        png = os.path.join(workdir, "p%d.png" % page)
        render_preview_page(target, png, page, paper, fit, rotate)
        pw = ph = 0
        with open(png, "rb") as f:
            head = f.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            pw, ph = struct.unpack(">II", head[16:24])
        images.append({"page": page, "w": pw, "h": ph,
                       "url": "/api/preview/%s/p%d.png" % (token, page)})
    pw_pt, ph_pt = PAPERS.get(paper, PAPERS["A4"])
    cw_pt, ch_pt = conversion.page_box(paper)
    return {"ok": True, "token": token, "pages": count, "rendered": rendered,
            "truncated": rendered < span, "range": [first, last],
            "paper": paper, "fit": fit,
            "paper_pt": [pw_pt, ph_pt], "content_pt": [cw_pt, ch_pt],
            "margin_pt": list(PAGE_MARGIN), "images": images}


def purge_previews() -> None:
    """删除超过 PREVIEW_KEEP_HOURS 的预览目录（纯文件系统操作）。"""
    now = time.time()
    try:
        names = os.listdir(PREVIEW_DIR)
    except Exception:
        return
    for name in names:
        fp = os.path.join(PREVIEW_DIR, name)
        try:
            if os.path.isdir(fp) and now - os.path.getmtime(fp) > PREVIEW_KEEP_HOURS * 3600:
                shutil.rmtree(fp, ignore_errors=True)
        except Exception:
            pass

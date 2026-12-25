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


def ensure_dirs() -> None:
    """确保预览目录存在（幂等）。

    以前这里在模块导入时就 makedirs，导入一个纯函数也要求 DATA_DIR 可写。
    现在由写入点（build_preview）与启动流程各自按需调用。
    """
    os.makedirs(PREVIEW_DIR, exist_ok=True)


def meta_for_page(meta: dict[str, Any], page: int) -> dict[str, Any]:
    """取某页 effective 参数（per_page 优先，越界/非法回退全局，不抛错）。

    返回 {'rotate': int, 'scale': number, 'fit_to_page': bool}；
    meta['per_page'] 的键为 1-based 页码字符串。与正式渲染共用同一套归一逻辑。
    """
    return conversion.effective_page(meta, page)


def _preview_gs_cmd(pdf: str, out_pattern: str, first: int, last: int,
                    paper: str, fit: bool, rotate: int,
                    scale: int | float) -> list[str]:
    """组装一段 gs 预览命令：渲染 [first, last] 页到 out_pattern。

    几何遵循预览口径（裁定13）：纸张盒恒定，rotate/scale 走 BeginPage 变换，
    90/270 按 min/max 缩小居中；与打印链路 per_page 非空时的 _render_page 同源。
    已知分歧：打印链路全局 rotate/scale 的老分支（交换设备盒）与本变换不同几何，
    单独工作项跟踪，见 CHANGELOG。
    out_pattern 含 %d 时 gs 按**输出序**从 1 编号（-dFirstPage=5 时第一张是
    %d=1，实测与逐页渲染字节一致），调用方负责改名。
    """
    w, h, ps = conversion.page_transform(paper, rotate, scale)
    cmd = ["gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=pnggray",
           "-r%d" % PREVIEW_DPI,
           "-dDEVICEWIDTHPOINTS=%d" % w, "-dDEVICEHEIGHTPOINTS=%d" % h,
           "-dFIXEDMEDIA",
           "-dFirstPage=%d" % first, "-dLastPage=%d" % last,
           "-sOutputFile=" + out_pattern]
    if ps:
        cmd += ["-c", "<< /BeginPage { %s } >> setpagedevice" % ps, "-f"]
    if fit:
        cmd += ["-dPDFFitPage", pdf]
    else:
        mx, my = PAGE_MARGIN
        cmd += ["-c", "<</PageOffset [%d %d]>> setpagedevice" % (-mx, -my), "-f", pdf]
    return cmd


def render_preview_page(pdf: str, png: str, page: int, paper: str, fit: bool,
                        rotate: int = 0, scale: int | float = 100) -> None:
    """用和正式打印完全相同的几何参数渲染单页 PNG（缩放/旋转/裁边一致）。"""
    conversion._run(_preview_gs_cmd(pdf, png, page, page, paper, fit, rotate, scale))


def group_runs(meta_data: dict[str, Any], first: int, end: int
               ) -> list[tuple[int, int, dict[str, Any]]]:
    """把 [first, end] 按 effective 参数相同与否切成连续段（纯函数，可单测）。

    返回 [(run_start, run_end, eff), ...]。无 per_page 覆盖时整段合一（常见路径，
    一次 gs 进程渲染全部预览页）；有逐页差异时按差异边界分段，段内仍批量。
    """
    runs: list[tuple[int, int, dict[str, Any]]] = []
    page = first
    while page <= end:
        eff = meta_for_page(meta_data, page)
        run_end = page
        while run_end + 1 <= end and meta_for_page(meta_data, run_end + 1) == eff:
            run_end += 1
        runs.append((page, run_end, eff))
        page = run_end + 1
    return runs


def render_preview_pages(pdf: str, workdir: str, first: int, end: int, paper: str,
                         meta_data: dict[str, Any]) -> None:
    """批量渲染 [first, end] 的预览 PNG 到 workdir/p<绝对页码>.png。

    旧实现每页起一个 gs 进程并用 -dFirstPage=N -dLastPage=N 单页渲染：
    每个进程都要重新解析整份 PDF，并解释完第 N 页之前的所有页面才到目标页，
    12 页文档等于把 PDF 从头解析 12 遍（实测 12 页合成文档 1.50s，复杂文档更差）。
    现在相同参数的连续页合并为一次 gs 调用（同文档实测 0.57s，输出字节一致）。
    """
    for run_start, run_end, eff in group_runs(meta_data, first, end):
        fit, rotate, scale = eff["fit_to_page"], eff["rotate"], eff["scale"]
        if run_start == run_end:
            render_preview_page(pdf, os.path.join(workdir, "p%d.png" % run_start),
                                run_start, paper, fit, rotate, scale)
            continue
        pattern = os.path.join(workdir, "b%d_%%d.png" % run_start)
        conversion._run(_preview_gs_cmd(pdf, pattern, run_start, run_end,
                                        paper, fit, rotate, scale))
        for offset, abs_page in enumerate(range(run_start, run_end + 1), start=1):
            tmp = pattern % offset
            if not os.path.isfile(tmp):
                # gs 版本若改 %d 编号语义（按文档页而非输出序），这里会缺文件；
                # 宁可中文 400 也不要裸 FileNotFoundError → 500
                raise JobError("预览生成失败，请稍后重试")
            os.replace(tmp, os.path.join(workdir, "p%d.png" % abs_page))


def build_preview(upload_parts: list[tuple[str, bytes]],
                  meta: dict[str, Any], rotate: int = 0,
                  per_page: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """上传文件 → 转 PDF → 渲染前若干页 PNG，返回预览元信息。

    rotate/per_page 写入 meta.json 供打印时复用；per_page 以 1-based 页码为键，
    渲染每页时用 meta_for_page 取 effective 参数，保证 WYSIWYG。
    """
    token = uuid.uuid4().hex[:16]
    ensure_dirs()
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
    scale = conversion.coerce_scale(meta.get("scale", 100))
    rng = conversion.resolve_pages(target, meta.get("pages"), count)
    first, last = rng if rng else (1, count)
    span = last - first + 1
    # meta.json 是 token 打印的几何权威（WYSIWYG：预览什么样就打什么样）
    meta_data: dict[str, Any] = {
        "name": "、".join(names)[:80], "size": total,
        "created": time.time(), "paper": paper, "fit": fit,
        "fit_to_page": fit, "rotate": rotate, "scale": scale,
        "pages": list(rng) if rng else None,
        "per_page": per_page or {},
    }
    with open(os.path.join(workdir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta_data, f, ensure_ascii=False)
    rendered = min(span, PREVIEW_MAX_PAGES)
    end = first + rendered - 1
    render_preview_pages(target, workdir, first, end, paper, meta_data)
    images = []
    for page in range(first, end + 1):
        png = os.path.join(workdir, "p%d.png" % page)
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

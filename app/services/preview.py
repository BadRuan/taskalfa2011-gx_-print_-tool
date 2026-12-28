# -*- coding: utf-8 -*-
"""预览生成、就地重渲染与清理：上传文件 → PDF → 前若干页 PNG。

两条入口：
  - ``build_preview``：首次预览，接收上传分片（转换一次，写 meta.json）；
  - ``apply_settings``：改旋转/缩放/纸张/页码时就地重画，**不重传文件**，
    只重渲染 effective 参数真正变化的页（见模块内注释）。
"""
import json
import logging
import math
import os
import shutil
import struct
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

from app.config import DATA_DIR, PAGE_MARGIN, PAPERS
from app.errors import JobError, PreviewExpired
from app.services import conversion

PREVIEW_DIR = os.path.join(DATA_DIR, "preview")

log = logging.getLogger(__name__)

PREVIEW_MAX_PAGES = 12      # 预览最多渲染多少页
PREVIEW_DPI = 120
PREVIEW_KEEP_HOURS = 24

# ---------------------------------------------------------------- 并行渲染
#
# 扫描件预览的耗时几乎全在「解码 + 缩放图片」上，是纯 CPU 且逐页独立；
# 一个 gs 进程只能吃一个核。把连续页切成几段并行渲染后实测（12 页 300dpi
# 彩色扫描件）：单进程 2.83s → 3 进程 1.02s。
# 上界取 min(4, cpu//2)：给上传线程、SNMP 轮询、uvicorn 留出余量，不能为了
# 预览把整台机器（含打印机轮询）一起饿住。

def _render_workers() -> int:
    """单次预览最多开几个 gs 进程（按核数的一半，上限 4）。"""
    return max(1, min(4, (os.cpu_count() or 2) // 2))


# 全局 gs 并发槽：4 个上传同时预览时，各自再开 4 段就等于 16 个 gs 进程，
# 内存与 CPU 会一起打爆。所有 gs 调用先过这道闸，超出的线程排队而不是失败。
_GS_SLOTS = threading.BoundedSemaphore(max(2, min(4, os.cpu_count() or 2)))

# 每个预览 token 一把锁：同一份 meta.json 的读-改-写不能交错（并发点旋转
# 会把 rev 写回旧值、或让两段渲染互相覆盖同一批 PNG）。
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _run_gs(cmd: list[str]) -> None:
    """在全局并发槽内跑一次 ghostscript（排队而非直接失败）。"""
    with _GS_SLOTS:
        conversion._run(cmd)


@contextmanager
def _token_lock(token: str) -> Iterator[None]:
    """按 token 串行化 meta.json 的读改写（不同 token 之间互不阻塞）。"""
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(token, threading.Lock())
    with lock:
        yield


def ensure_dirs() -> None:
    """确保预览目录存在（幂等）。

    以前这里在模块导入时就 makedirs，导入一个纯函数也要求 DATA_DIR 可写。
    现在由写入点（build_preview）与启动流程各自按需调用。
    """
    os.makedirs(PREVIEW_DIR, exist_ok=True)


def meta_for_page(meta: dict[str, Any], page: int) -> dict[str, Any]:
    """取某页 effective 参数（per_page 优先，越界/非法回退全局，不抛错）。

    返回 {'rotate': int, 'scale': number, 'fit_to_page': bool, 'rotate_shrink': bool}；
    meta['per_page'] 的键为 1-based 页码字符串。与正式渲染共用同一套归一逻辑。
    """
    return conversion.effective_page(meta, page)


def _geom_key(eff: dict[str, Any]) -> tuple:
    """eff 里真正影响画面的部分（判断某一页要不要重画的唯一依据）。

    `rotate_shrink` 只在 90°/270° 改变设备盒；rotate 为 0°/180° 时切「撑满/缩小」
    画面完全相同。若按整个 eff 字典比较，12 页预览就会被白白重画一遍。
    """
    rot = conversion.coerce_rotate(eff.get("rotate"))
    shrink = bool(eff.get("rotate_shrink")) if rot in (90, 270) else False
    return (rot, conversion.coerce_scale(eff.get("scale")),
            bool(eff.get("fit_to_page")), shrink)


def _preview_gs_cmd(pdf: str, out_pattern: str, first: int, last: int,
                    paper: str, fit: bool, rotate: int,
                    scale: int | float, rotate_shrink: bool = False) -> list[str]:
    """组装一段 gs 预览命令：渲染 [first, last] 页到 out_pattern。

    几何完全由 `conversion.page_transform` 决定（与打印链路同一个函数）：
    默认（`rotate_shrink=False`）转 90°/270° 时设备盒**换向**，内容仍为 100%；
    `rotate_shrink=True` 时设备盒不变，内容按 min/max 缩小后居中。

    out_pattern 含 %d 时 gs 按**输出序**从 1 编号（-dFirstPage=5 时第一张是
    %d=1，实测与逐页渲染字节一致），调用方负责改名。
    """
    w, h, ps = conversion.page_transform(paper, rotate, scale, rotate_shrink, fit)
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
                        rotate: int = 0, scale: int | float = 100,
                        rotate_shrink: bool = False) -> None:
    """用和正式打印完全相同的几何参数渲染单页 PNG（缩放/旋转/裁边一致）。"""
    _run_gs(_preview_gs_cmd(pdf, png, page, page, paper, fit, rotate, scale,
                            rotate_shrink))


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


def _render_run(pdf: str, workdir: str, run_start: int, run_end: int,
                paper: str, eff: dict[str, Any]) -> None:
    """渲染一段连续页（参数相同）到 workdir/p<绝对页码>.png。

    gs 的 %d 按**输出序**编号（-dFirstPage=5 时第一张是 %d=1），所以批量输出
    先落到临时名 b<起始页>_<输出序号>.png，再改名成绝对页号。临时名带起始页，
    并行分段之间不会互相覆盖。
    """
    fit, rotate, scale = eff["fit_to_page"], eff["rotate"], eff["scale"]
    shrink = bool(eff.get("rotate_shrink"))
    if run_start == run_end:
        # 单页也走「临时名 + os.replace」：gs 中途失败会留下 0 字节/半截 PNG，
        # 而该文件的 isfile 为真、mtime 也已变，apply_settings 的缺图补画逻辑
        # 永远修不了它 → 之后一直显示破图且 URL 还是新的。
        target = os.path.join(workdir, "p%d.png" % run_start)
        tmp = os.path.join(workdir, "b%d_1.png" % run_start)
        try:
            _run_gs(_preview_gs_cmd(pdf, tmp, run_start, run_start,
                                    paper, fit, rotate, scale, shrink))
            if not os.path.isfile(tmp):
                raise JobError("预览生成失败，请稍后重试")
            os.replace(tmp, target)
        finally:
            if os.path.isfile(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return
    pattern = os.path.join(workdir, "b%d_%%d.png" % run_start)
    try:
        _run_gs(_preview_gs_cmd(pdf, pattern, run_start, run_end,
                                paper, fit, rotate, scale, shrink))
        for offset, abs_page in enumerate(range(run_start, run_end + 1), start=1):
            tmp = pattern % offset
            if not os.path.isfile(tmp):
                # gs 版本若改 %d 编号语义（按输出页而非文档页），这里会缺文件；
                # 宁可中文 400 也不要裸 FileNotFoundError → 500
                raise JobError("预览生成失败，请稍后重试")
            os.replace(tmp, os.path.join(workdir, "p%d.png" % abs_page))
    finally:
        # 失败时临时文件不能留：下次可能用同样的起始页再渲染一遍（陈旧图会
        # 被误当成本次产物），测试也会断言目录里只剩 p<页码>.png。
        for offset in range(1, run_end - run_start + 2):
            tmp = pattern % offset
            if os.path.isfile(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


def _split_for_parallel(runs: list[tuple[int, int, dict[str, Any]]]
                        ) -> list[tuple[int, int, dict[str, Any]]]:
    """把连续页段切成约等于并行度的若干段（纯函数，可单测）。

    少于 4 页不切：两个 gs 进程各自要重新解析一遍 PDF，短文档反而更慢
    （实测 12 页矢量文档单进程 259ms、切成 2 段 140ms、切成 3 段 119ms；
      2 页文档切成 2 段要多吃一次解析）。
    """
    total = sum(end - start + 1 for start, end, _ in runs)
    workers = min(_render_workers(), max(1, total // 3))
    if workers <= 1:
        return list(runs)
    size = math.ceil(total / workers)
    chunks: list[tuple[int, int, dict[str, Any]]] = []
    for start, end, eff in runs:
        page = start
        while page <= end:
            stop = min(end, page + size - 1)
            chunks.append((page, stop, eff))
            page = stop + 1
    return chunks


def _render_runs(pdf: str, workdir: str,
                 runs: list[tuple[int, int, dict[str, Any]]], paper: str) -> None:
    """并行渲染多段页；任一段失败就把该异常抛给调用方（其余段先等完）。"""
    chunks = _split_for_parallel(runs)
    if len(chunks) <= 1:
        for start, end, eff in chunks:
            _render_run(pdf, workdir, start, end, paper, eff)
        return
    failures: list[BaseException] = []
    with ThreadPoolExecutor(max_workers=len(chunks), thread_name_prefix="preview-gs") as pool:
        futures = [pool.submit(_render_run, pdf, workdir, start, end, paper, eff)
                   for start, end, eff in chunks]
        for future in futures:
            try:
                future.result()
            except BaseException as exc:          # noqa: BLE001 - 原样上抛任意异常
                failures.append(exc)
    if failures:
        raise failures[0]


def render_preview_pages(pdf: str, workdir: str, first: int, end: int, paper: str,
                         meta_data: dict[str, Any]) -> None:
    """批量渲染 [first, end] 的预览 PNG 到 workdir/p<绝对页码>.png。

    旧实现每页起一个 gs 进程并用 -dFirstPage=N -dLastPage=N 单页渲染：
    每个进程都要重新解析整份 PDF，并解释完第 N 页之前的所有页面才到目标页，
    12 页文档等于把 PDF 从头解析 12 遍（实测 12 页合成文档 1.50s，复杂文档更差）。
    现由 group_runs 合并相同参数的连续页（同文档实测 0.57s，输出字节一致），
    再按 CPU 并行切段（12 页扫描件 2.83s → 1.02s）。
    """
    _render_runs(pdf, workdir, group_runs(meta_data, first, end), paper)


def group_pages(meta_data: dict[str, Any], pages: Iterable[int]
                ) -> list[tuple[int, int, dict[str, Any]]]:
    """把任意页号集合按「连续且 effective 参数相同」聚成段（纯函数，可单测）。

    就地重渲染只重画真正变化的页，这些页往往不连续（只转了第 3 页），不能直接
    套用 group_runs 的区间语义，所以单独做一次聚合。
    """
    runs: list[tuple[int, int, dict[str, Any]]] = []
    for page in sorted(set(pages)):
        eff = meta_for_page(meta_data, page)
        if runs and runs[-1][1] == page - 1 and runs[-1][2] == eff:
            runs[-1] = (runs[-1][0], page, eff)
        else:
            runs.append((page, page, eff))
    return runs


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
    # 先拷贝再删原文件：用户上传的文件恰好就叫 job.pdf 时（PDF 直接透传，
    # pdf 与 target 是同一个路径），旧顺序会把唯一副本删掉 → pdfinfo 失败 →
    # 用户看到「文件已损坏或不是有效的 PDF」。
    if os.path.abspath(pdf) != os.path.abspath(target):
        shutil.copyfile(pdf, target)
    for name in names:                       # 原文件留着没用，省空间
        if os.path.abspath(os.path.join(workdir, name)) == os.path.abspath(target):
            continue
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
    # meta.json 是 token 打印的几何权威（WYSIWYG：预览什么样就打什么样）
    # count 供就地重渲染重算页码范围（不再重跑 pdfinfo）；rev 是修订号（诊断用；
    # 图片真正用的版本号是逐页文件的 mtime_ns，见 preview_payload）。
    meta_data: dict[str, Any] = {
        "name": "、".join(names)[:80], "size": total,
        "created": time.time(), "paper": paper, "fit": fit,
        "fit_to_page": fit, "rotate": rotate, "scale": scale,
        "rotate_shrink": bool(meta.get("rotate_shrink")),
        "pages": list(rng) if rng else None,
        "per_page": normalize_per_page(per_page or {}),
        "count": count, "rev": 1,
    }
    rendered = min(last - first + 1, PREVIEW_MAX_PAGES)
    if rendered <= 0:
        raise JobError("文件里没有可打印的页面")
    render_preview_pages(target, workdir, first, first + rendered - 1, paper, meta_data)
    _write_meta(os.path.join(workdir, "meta.json"), meta_data)
    return preview_payload(token, meta_data, target)


def _png_size(path: str) -> tuple[int, int]:
    """读 PNG 头里的像素宽高（不是 PNG 时返回 0,0，不让预览因读尺寸失败整个 500）。"""
    try:
        with open(path, "rb") as f:
            head = f.read(24)
    except OSError:
        return 0, 0
    if head[:8] != b"\x89PNG\r\n\x1a\n" or len(head) < 24:
        return 0, 0
    pw, ph = struct.unpack(">II", head[16:24])
    return pw, ph


def _write_meta(path: str, meta_data: dict[str, Any]) -> None:
    """原子写 meta.json：先写临时文件再 replace，避免进程被杀时留下半份 JSON。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta_data, f, ensure_ascii=False)
    os.replace(tmp, path)


def preview_payload(token: str, meta_data: dict[str, Any],
                    pdf: str | None = None) -> dict[str, Any]:
    """把一份 meta 渲染成 /api/preview 与就地重渲染共用的响应体。

    images 的 url 带 `?v=<mtime_ns>`：同一 token 下重画后文件名不变（p3.png），
    不带版本号的话浏览器/中间代理可能把旧图当成同一资源；用逐页 mtime 而不是
    全局 rev，未变的页 URL 不变，浏览器不会为它们重新发请求。
    """
    first, last, count = _bounds(meta_data, pdf)
    rendered = min(last - first + 1, PREVIEW_MAX_PAGES) if last >= first else 0
    end = first + rendered - 1
    rev = int(meta_data.get("rev") or 1)
    images = []
    for page in range(first, end + 1):
        path = os.path.join(PREVIEW_DIR, token, "p%d.png" % page)
        pw, ph = _png_size(path)
        # 逐页版本号用文件的 mtime_ns：就地重渲染只重写变化的页，没动的页
        # URL 保持不变 → 浏览器根本不发请求（全站 no-store，URL 一变就要重新下载
        # 整张图；用全局 rev 会让 12 页每次都全部重拉，旋转一页就要 380KB 流量）。
        try:
            version = os.stat(path).st_mtime_ns
        except OSError:
            version = rev
        images.append({"page": page, "w": pw, "h": ph,
                       "url": "/api/preview/%s/p%d.png?v=%d" % (token, page, version)})
    paper = meta_data.get("paper") if meta_data.get("paper") in PAPERS else "A4"
    fit = bool(meta_data.get("fit_to_page", meta_data.get("fit")))
    rotate = conversion.coerce_rotate(meta_data.get("rotate"))
    # 三个几何字段一起换向（纸张/可打印区/边距）：缩略图在转 90° 后就是横向的，
    # 界面文案若还写竖版尺寸，用户会看到「图和文字各说一套」。
    paper_pt, content_pt, margin_pt = conversion.sheet_geometry(
        paper, rotate, bool(meta_data.get("rotate_shrink")))
    return {"ok": True, "token": token, "pages": count, "rendered": rendered,
            "truncated": rendered < (last - first + 1), "range": [first, last],
            "paper": paper, "fit": fit, "rotate": rotate,
            "rotate_shrink": bool(meta_data.get("rotate_shrink")),
            "per_page": normalize_per_page(meta_data.get("per_page") or {}),
            "paper_pt": list(paper_pt), "content_pt": list(content_pt),
            "margin_pt": list(margin_pt), "images": images, "rev": rev}


def _bounds(meta_data: dict[str, Any], pdf: str | None = None
            ) -> tuple[int, int, int]:
    """返回 (起始页, 结束页, 总页数)。

    老 meta（本次升级前建的）没有 count 字段，只有 pages 区间；调用方传入 pdf
    时用 pdfinfo 补一次，不传时（纯函数测试）就按区间上限当总数。
    """
    count = meta_data.get("count")
    if not isinstance(count, int) or count <= 0:
        count = 0
        if pdf:
            try:
                count = conversion.pdf_page_count(pdf)
            except Exception:
                count = 0
    pages = meta_data.get("pages")
    if isinstance(pages, (list, tuple)) and len(pages) == 2:
        try:
            first, last = int(pages[0]), int(pages[1])
        except (TypeError, ValueError):
            first, last = 1, count
        first = max(1, first)
        if count:
            last = min(last, count)
        if last >= first:
            return first, last, count or last
    return 1, count, count


def normalize_per_page(raw: object) -> dict[str, dict[str, Any]]:
    """校验并归一逐页设置；非法项整项丢弃，任何输入都不抛错。

    只接受对象形式（JSON 字符串也认，兼容表单路径），键为 1-based 页码字符串，
    值为 {rotate, scale, fit_to_page, rotate_shrink} 的子集；每个字段单独校验。
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip().isdigit():
            continue
        page = int(key.strip())
        if page < 1 or not isinstance(value, dict):
            continue
        entry: dict[str, Any] = {}
        if "rotate" in value and conversion.valid_rotate(value["rotate"]):
            entry["rotate"] = conversion.coerce_rotate(value["rotate"])
        if "scale" in value and conversion.valid_scale(value["scale"]):
            entry["scale"] = conversion.coerce_scale(value["scale"])
        if "fit_to_page" in value:
            entry["fit_to_page"] = bool(value["fit_to_page"])
        if "rotate_shrink" in value:
            entry["rotate_shrink"] = bool(value["rotate_shrink"])
        if entry:
            out[str(page)] = entry
    return out


def merge_settings(meta_data: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    """把一次设置变更合入 meta（纯函数，可单测）：非法值忽略，不覆盖原值。

    `pages` 接受 `"1-4"` 这类字符串（与表单同式）或 `[1, 4]`；空串/null 表示
    恢复全部页。fit/fit_to_page 是同一件事的两个字段名，写入时必须同步，
    否则 effective_page 会按字段名在不同路径上读到不同值。
    """
    out = dict(meta_data)
    paper = settings.get("paper")
    if isinstance(paper, str) and paper in PAPERS:
        out["paper"] = paper
    if "fit_to_page" in settings:
        fit = bool(settings["fit_to_page"])
        out["fit"] = out["fit_to_page"] = fit
    elif "fit" in settings:
        fit = bool(settings["fit"])
        out["fit"] = out["fit_to_page"] = fit
    if "rotate" in settings and conversion.valid_rotate(settings["rotate"]):
        out["rotate"] = conversion.coerce_rotate(settings["rotate"])
    if "scale" in settings and conversion.valid_scale(settings["scale"]):
        out["scale"] = conversion.coerce_scale(settings["scale"])
    if "rotate_shrink" in settings:
        out["rotate_shrink"] = bool(settings["rotate_shrink"])
    if "per_page" in settings:
        out["per_page"] = normalize_per_page(settings["per_page"])
    if "pages" in settings:
        out["pages"] = coerce_range(settings["pages"])
    return out


def coerce_range(value: object) -> list[int] | None:
    """把页码范围归一为 [起, 止] 或 None（全部页）。

    与 `conversion.parse_pages` / `resolve_pages` 同义：空值 = 全部页；其它非法输入
    （字符串格式错、数组反向、数字/布尔等非预期类型）一律抛中文 `JobError` → 400。
    不能静默归一成 None：那等于用户拼错页码却被静默当成「全部页」重画，
    预览会突然变成本份文件完整内容。
    """
    if value is None or value == "":
        return None
    if isinstance(value, str):
        rng = conversion.parse_pages(value)          # 非法格式自行抛 JobError
        return [rng[0], rng[1]] if rng else None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            first, last = int(value[0]), int(value[1])
        except (TypeError, ValueError):
            raise JobError("页码范围格式应如 1-4（起止均为正整数）") from None
        if first < 1 or last < first:
            raise JobError("页码范围不合法：起始页至少为 1，且结束页不小于起始页")
        return [first, last]
    raise JobError("页码范围格式应如 1-4（起止均为正整数）")


def apply_settings(token: str, settings: dict[str, Any]) -> dict[str, Any]:
    """就地重渲染预览（不重传文件），返回与 build_preview 同形的响应。

    只重画 effective 参数真正变化的页：旋转单独一页就只跑一次单页 gs（实测
    0.28s，而旧路径要把整个文件重传 + 重转 + 重画 12 页，约 3s 起）。纸张变化
    或页码范围变化时全部重画——纸张决定设备盒几何，范围决定该画哪些页。
    """
    pdir = os.path.join(PREVIEW_DIR, token)
    meta_path = os.path.join(pdir, "meta.json")
    pdf = os.path.join(pdir, "job.pdf")
    if not os.path.isfile(pdf):
        raise PreviewExpired("预览已过期，请重新选择文件")
    with _token_lock(token):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta_data = json.load(f)
        except (OSError, ValueError):
            raise PreviewExpired("预览已过期，请重新选择文件") from None
        if not isinstance(meta_data, dict):
            raise PreviewExpired("预览已过期，请重新选择文件")
        new_meta = merge_settings(meta_data, settings)
        old_first, old_last, count = _bounds(meta_data, pdf)
        # 页码范围校验与打印路径同义（resolve_pages）：起始页超界 → 400，
        # 结束页超界 → 夹到末页。不能默默退回「全部页」，否则用户看到的是
        # 一本完全不同的预览。
        new_pages = new_meta.get("pages")
        if isinstance(new_pages, list) and new_pages and count:
            if new_pages[0] > count:
                raise JobError("起始页 %d 超出文档页数（共 %d 页）" % (new_pages[0], count))
            new_meta["pages"] = [new_pages[0], min(new_pages[1], count)]
        first, last, _count = _bounds(new_meta, pdf)
        paper_changed = new_meta.get("paper") != meta_data.get("paper")
        range_changed = (first, last) != (old_first, old_last)
        end = min(last, first + PREVIEW_MAX_PAGES - 1)
        # 老 meta（本次升级前建的）没有 rotate_shrink 键：库里那批 PNG 是按旧的
        # 「旋转即缩小」渲的，而新代码按缺省 False（撑满）算几何。不强制重画就会出现
        # 「屏幕上是 71% 竖版、响应说 100% 横版」，点打印却真的按横版出纸。
        stale_geometry = "rotate_shrink" not in meta_data
        if stale_geometry:
            new_meta.setdefault("rotate_shrink", False)
        if range_changed or paper_changed or stale_geometry:
            pages = list(range(first, end + 1))
        else:
            pages = [page for page in range(first, end + 1)
                     if _geom_key(meta_for_page(meta_data, page))
                     != _geom_key(meta_for_page(new_meta, page))]
        # 缺图的页无论如何要补画（老预览/中途失败的残留）
        missing = [page for page in range(first, end + 1)
                   if not os.path.isfile(os.path.join(pdir, "p%d.png" % page))]
        pages = sorted(set(pages) | set(missing))
        if pages:
            _render_runs(pdf, pdir, group_pages(new_meta, pages),
                         new_meta.get("paper") or "A4")
        new_meta["rev"] = int(meta_data.get("rev") or 1) + 1
        _write_meta(meta_path, new_meta)
    return preview_payload(token, new_meta, pdf)


def purge_previews() -> None:
    """删除超过 PREVIEW_KEEP_HOURS 的预览目录（纯文件系统操作）。

    单个目录回收失败只记 warning、不中断整体回收：之前是裸 ``except: pass``，
    磁盘写满/权限错误导致的「预览永远清不掉」在日志里完全看不到。
    """
    now = time.time()
    try:
        names = os.listdir(PREVIEW_DIR)
    except FileNotFoundError:
        return                       # 首次启动尚无预览目录，属正常
    except OSError:
        log.warning("purge_previews: 无法列出预览目录 %s", PREVIEW_DIR, exc_info=True)
        return
    for name in names:
        fp = os.path.join(PREVIEW_DIR, name)
        try:
            if os.path.isdir(fp) and now - os.path.getmtime(fp) > PREVIEW_KEEP_HOURS * 3600:
                shutil.rmtree(fp, ignore_errors=True)
                # 顺手回收该 token 的渲染锁，避免长期运行后锁表只增不减。
                # **只回收没人在用的锁**：正在 apply_settings 里跑 gs 的请求持有它，
                # 弹掉会让下一个请求拿到一把新锁，两条线程就能同时读改写 meta.json。
                with _LOCKS_GUARD:
                    lock = _LOCKS.get(name)
                    if lock is not None and not lock.locked():
                        _LOCKS.pop(name, None)
        except OSError:
            log.warning("purge_previews: 回收预览 %s 失败", name, exc_info=True)

# -*- coding: utf-8 -*-
"""作业持久化/队列/生命周期与线级视图（从 app/server.py 平移）。

存储层已迁移到 SQLite（app.services.db），内存 _jobs dict 仅作运行时缓存。
"""
import heapq
import json
import logging
import math
import os
import re
import shutil
import threading
import time
import uuid
from typing import Any, cast

from app.config import DATA_DIR, KEEP_DAYS, PAPERS, RASTER_DPI
from app.errors import (
    JobError,
    PreviewExpired,
    PreviewInvalid,
    RecordConflict,
    RecordNotFound,
)
from app.models import JobWire, StoredJob
from app.services import conversion, db, sending

log = logging.getLogger(__name__)

JOBS_DIR = os.path.join(DATA_DIR, "jobs")

_lock = threading.RLock()
_jobs: dict[str, StoredJob] = {}
_queue: list[str] = []
_storage_ready = False
# 测试页生成串行化（内容固定，生成一次后复用）
_testpage_lock = threading.Lock()


def ensure_dirs() -> None:
    """确保作业目录存在（幂等）。每次写入前调一次，不依赖模块导入时机。"""
    os.makedirs(JOBS_DIR, exist_ok=True)


def init_storage() -> None:
    """初始化存储并从 SQLite 恢复作业记录（幂等，可重复调用）。

    旧实现在**模块导入时**就跑建目录 + init_db + load_all_jobs。后果是任何
    “只想 import 一个纯函数”的使用方（单测、代码索引工具、一次性脚本）都
    要求 DATA_DIR 可写，否则 import 就 PermissionError。现在改为由应用启动
    流程（app.main.lifespan）显式调用；未调用时写入路径自己 ensure_dirs，
    行为不变。
    """
    global _storage_ready
    # 锁内只改内存、收集待落库记录；SQLite 提交放到锁外——与本模块其它写入
    # 路径（_update/_push_job）同一约定，不持全局锁做磁盘 I/O。
    interrupted: list[StoredJob] = []
    with _lock:
        if _storage_ready:
            return
        ensure_dirs()
        db.init_db()
        for job in db.load_all_jobs():
            if job.get("status") in ("pending", "printing"):
                job["status"] = "error"
                job["message"] = "服务重启，任务已中断"
                interrupted.append(job)
            _jobs[job["id"]] = job
        _storage_ready = True
    for job in interrupted:
        db.update_job(job["id"], status="error", message=job["message"])
    log.info("jobs: 从 SQLite 恢复 %d 条作业记录", len(_jobs))


def fmt_ts(ts: float | None) -> str:
    """时间戳转本地时区展示串；空/0 返回空串。"""
    if not ts:
        return ""
    # 按本机时区显示（容器在 Dockerfile/compose 里设 TZ=Asia/Shanghai）。
    # 旧实现 gmtime(ts+8h) 写死东八区：TZ 改成别的时区时显示就不对，
    # 且与 README 里「TZ 决定时区」的描述矛盾。
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))


# ---------------------------------------------------------------- jobs
def _save(job: StoredJob) -> None:
    """写入单条作业到 SQLite（替代原 _persist 全量 JSON dump）。"""
    try:
        db.save_job(job)
    except Exception as e:
        log.error("_save: SQLite 写入失败 (id=%s): %s", job.get("id"), e, exc_info=True)


def _cleanup() -> None:
    """回收过期记录的原始文件；DB 行和内存索引永久保留（历史不删）。"""
    with _lock:
        expired_ids = db.expired_job_ids(KEEP_DAYS)
        for jid in expired_ids:
            shutil.rmtree(os.path.join(JOBS_DIR, jid), ignore_errors=True)
    # lazy import（裁定①）：preview 顶层依赖 jobs，顶层互 import 会成环，函数级破环。
    from app.services.preview import purge_previews
    purge_previews()                  # 纯文件系统操作，放锁外
    # 转换缓存按「最后命中时间」回收（命中会刷新 mtime，常用的不该过期）。
    conversion.purge_conv_cache(KEEP_DAYS)


def _cleanup_loop() -> None:
    """过期作业/预览定期清理：原来只在启动时跑一次，服务长跑会无限堆积。"""
    while True:
        time.sleep(30 * 60)
        try:
            _cleanup()
        except Exception:
            # 后台线程不能因为一次清理失败就退出，但失败必须留痕（原来只打 traceback）
            log.exception("定期清理过期作业/预览失败")


def _update(job_id: str, **kw: Any) -> None:
    """更新内存中的作业并持久化。

    **SQLite 提交放在锁外**：每次状态变更（一个作业 4~5 次）都要建连接 + fsync，
    旧实现持着全局 RLock 做磁盘 I/O，4 秒一次的 /api/state 轮询会在它后面排队，
    反过来又拖慢打印状态推进。锁内只做内存 dict 更新与快照。
    """
    with _lock:
        job = _jobs.get(job_id)
        if not job:
            return
        job.update(kw)
        snapshot = cast(StoredJob, dict(job))
    _save(snapshot)


# 转换/打包/发送一条龙的单个作业处理（从 _worker 拆出来，便于直接单测）。
def _process_job(job_id: str) -> None:
    job = _jobs.get(job_id)
    if not job:
        return
    _update(job_id, status="printing", message="正在生成打印数据…")
    workdir = os.path.join(JOBS_DIR, job_id)
    try:
        try:
            pdf = conversion.job_pdf(job, workdir)
        except JobError:
            raise                       # 中文说明直接给用户（如格式不支持）
        except Exception:
            log.exception("文件转换失败 (job=%s)", job_id)
            raise JobError("文件转换失败，请确认文件格式是否受支持")

        paper = job["paper"]
        pages = conversion.resolve_pages(pdf, job.get("pages"))
        # 页数/体积/磁盘闸门：必须在开始写光栅**之前**拦，否则 200 页的请求
        # 会把 /data 写到满（光栅 A4 约 32.6 MB/页、A3 约 66 MB/页）。
        count = pages[1] - pages[0] + 1 if pages else 1
        conversion.check_print_budget(count, paper)
        # 实体张数（**仅用于统计**，不进 opts、不进 wire）：双面时两页共用一张纸，
        # 所以先按「每张几页」向上取整，再乘份数。copies 本来就由滤镜在设备侧出纸，
        # 这里只是把「实际用了几张纸」记下来，不要再乘进渲染参数。
        per_sheet = 2 if job["duplex"] in ("long", "short") else 1
        sheets = math.ceil(count / per_sheet) * int(job.get("copies") or 1)

        opts = {
            "paper": paper,
            "dpi": job["dpi"],
            "copies": job["copies"],
            "duplex": job["duplex"],
            "fit": job["fit"],
            "rotate": job.get("rotate", 0),
            # 旋转后撑满（False，默认）/ 缩到纸张内（True）：决定设备盒是否换向，
            # 必须随作业传下去，否则预览是横向 100%、出纸却是竖版 71%。
            "rotate_shrink": bool(job.get("rotate_shrink")),
            # 全局缩放也是预览的几何权威（meta.scale），旧实现没随任务传下去，
            # 导致「预览缩到 80%」打印时却按 100% 出纸。
            "scale": job.get("scale") or 100,
            "pages": pages,
            "title": job["name"],
            # 逐页设置随预览 meta 落到 job，打印时透传给渲染层，保证所见即所打。
            # 旧记录无此键时为空 dict，pdf_to_raster 自动回退全局几何路径。
            "per_page": job.get("per_page") or {},
        }
        raster = os.path.join(workdir, "page.raster")
        kpsl = os.path.join(workdir, "job.kpsl")

        _update(job_id, message="正在渲染页面…")
        try:
            conversion.pdf_to_raster(pdf, raster, opts)
        except JobError:
            raise
        except Exception:
            log.exception("页面渲染失败 (job=%s)", job_id)
            raise JobError("页面渲染失败，请稍后重试")

        try:
            patched = conversion.patch_raster_header(
                raster, opts.get("duplex") in ("long", "short"),
                opts.get("duplex") == "short")
            # 页头修正失败不会报错，只会静默产出单面/错位的纸；用“改了几页”
            # 与预期页数对账，几何/双面出问题时至少能在日志里看到信号。
            if patched == 0:
                log.warning("patch_raster_header 未定位到任何页头 (job=%s)", job_id)
        except Exception:
            # 不中断打印，但页头修正失败的后果是单面/错位出纸，必须留痕
            log.exception("页头修正失败 (job=%s)", job_id)

        _update(job_id, message="正在生成打印指令…")
        try:
            size = conversion.raster_to_kpsl(raster, kpsl, opts, job_id)
        except Exception:
            log.exception("打印指令生成失败 (job=%s)", job_id)
            raise JobError("打印指令生成失败，请稍后重试")

        _update(job_id, kpsl_size=size, message="正在发送到打印机…")
        try:
            # 流式发送：KPSL 可能到 GB 级，不再 f.read() 整份进内存
            sending.send_file(kpsl)
        except sending.SendError as exc:
            # 已发出部分数据：消息里带有字节数与「未自动重试」，原样给用户看
            log.error("发送到打印机中断 (job=%s, 已发 %d 字节): %s",
                      job_id, exc.sent, exc)
            raise JobError(str(exc))
        except Exception:
            log.exception("发送失败 (job=%s)", job_id)
            raise JobError("发送失败：打印机未响应或未就绪，请检查打印机状态")

        _update(job_id, status="done", message="已发送到打印机",
                finished_ts=time.time(), sheets=sheets)
        for name in ("page.raster", "job.kpsl", "conv.pdf"):
            p = os.path.join(workdir, name)
            if os.path.exists(p):
                try:
                    os.unlink(p)
                except OSError:
                    # 中间产物删不掉只是磁盘占用，但要能被清理线程/人工看到
                    log.warning("清理作业中间产物失败: %s", p, exc_info=True)
    except JobError as exc:
        _update(job_id, status="error", message=str(exc),
                finished_ts=time.time())
        _cleanup_partials(workdir)
    except Exception:
        log.exception("作业处理异常 (job=%s)", job_id)
        _update(job_id, status="error", message="处理失败，请稍后重试",
                finished_ts=time.time())
        _cleanup_partials(workdir)


def _cleanup_partials(workdir: str) -> None:
    """失败后清掉转换/光栅中间产物：失败率最高的大文件不该占着盘到 KEEP_DAYS。"""
    for name in ("page.raster", "job.kpsl", "conv.pdf", "merged.pdf"):
        p = os.path.join(workdir, name)
        if os.path.exists(p):
            try:
                os.unlink(p)
            except OSError:
                # 失败作业的中间产物要占盘到 KEEP_DAYS，删不掉必须留痕
                log.warning("清理失败作业的中间产物失败: %s", p, exc_info=True)
    for name in os.listdir(workdir) if os.path.isdir(workdir) else []:
        if name.startswith("src") and os.path.isdir(os.path.join(workdir, name)):
            shutil.rmtree(os.path.join(workdir, name), ignore_errors=True)


def _worker() -> None:
    while True:
        job_id = None
        with _lock:
            if _queue:
                job_id = _queue.pop(0)
        if job_id is None:
            time.sleep(0.5)
            continue
        try:
            _process_job(job_id)
        except Exception:
            # _process_job 自己已兜住所有异常；这里再兜一层只为不让后台线程退出
            log.exception("worker 兜底：作业处理线程异常 (job=%s)", job_id)


def _push_job(job: StoredJob) -> StoredJob:
    """登记作业并排队（**校验 + 置 pending + 入队在同一临界区**）。

    旧实现把「status 校验」放在 submit_print 里、把入队放在这里，两者跨锁：
    双击「开始打印」时两个请求都过了 RecordConflict 守卫，同一 id 两次入队、
    同一份文件打两遍（浪费纸，且历史只剩一条记录）。现在第二次推送会看到
    status 已变成 pending，直接抛 RecordConflict。
    """
    with _lock:
        existing = _jobs.get(job["id"])
        if existing is not None and job.get("id") in _queue:
            raise RecordConflict("该任务已提交或已完成，请勿重复打印")
        if existing is not None and existing.get("status") not in ("unprinted", "error"):
            raise RecordConflict("该任务已提交或已完成，请勿重复打印")
        _jobs[job["id"]] = job
        _queue.append(job["id"])
        snapshot = cast(StoredJob, dict(job))
    _save(snapshot)
    return job


def enqueue(job: StoredJob,
            upload_parts: list[tuple[str, bytes]]) -> StoredJob:
    """上传分片落盘到作业目录，登记文件名并推入队列。"""
    workdir = os.path.join(JOBS_DIR, job["id"])
    os.makedirs(workdir, exist_ok=True)
    names = []
    for i, (filename, payload) in enumerate(upload_parts):
        safe = os.path.basename(filename) or ("upload%d.bin" % i)
        while os.path.exists(os.path.join(workdir, safe)):
            safe = "%d_%s" % (i, safe)
        with open(os.path.join(workdir, safe), "wb") as f:
            f.write(payload)
        names.append(safe)
    job["files"] = names
    if names:
        job["file"] = names[0]
    return _push_job(job)


def make_test_pdf() -> str:
    """生成双面测试页 PDF，返回路径（已存在则直接复用）。

    测试页内容是写死的，没必要每次 /api/test 都重跑一次 gs；更关键的是旧实现
    固用同一个 ``JOBS_DIR/testpage`` 目录，两个并发请求会同时重写 test.pdf，
    后一个作业可能读到半成品。现在生成加锁、内容缓存，作业各自拷一份到自己的目录。
    """
    workdir = os.path.join(JOBS_DIR, "testpage")
    with _testpage_lock:
        out = os.path.join(workdir, "test.pdf")
        if os.path.isfile(out) and os.path.getsize(out) > 0:
            return out
        os.makedirs(workdir, exist_ok=True)
        ps = os.path.join(workdir, "test.ps")
        with open(ps, "w") as f:
            f.write("""%!PS
/Helvetica-Bold findfont 30 scalefont setfont
72 740 moveto (TASKalfa 2011 PRINT TEST) show
/Helvetica findfont 14 scalefont setfont
72 700 moveto (via fedora + podman + KPSL filter) show
0 setlinewidth 72 660 moveto 523 660 lineto stroke
/Times-Roman findfont 16 scalefont setfont
72 620 moveto (Page 1 - front side) show
showpage
%!PS
/Helvetica-Bold findfont 30 scalefont setfont
72 740 moveto (PAGE 2 - BACK SIDE) show
/Helvetica findfont 14 scalefont setfont
72 700 moveto (Duplex test page) show
showpage
""")
        conversion._run(["gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=pdfwrite",
                         "-sOutputFile=" + out, ps])
        return out


STATUS_TEXT = {
    "unprinted": "未打印",
    "pending": "排队中",
    "printing": "处理中",
    "done": "已打印",
    "error": "失败",
}

DUPLEX_TEXT = {"off": "单面", "long": "双面·长边", "short": "双面·短边"}


def sanitize_msg(status: str | None, message: str | None) -> str:
    """保证页面上的“说明”只出现简体中文，并归一化旧「已发送」文案。

    只替换「整条不含中文」的英文消息（OS/过滤器噪声）；旧规则是「含 3+
    连续英文字母就整条换掉」，会把我们自己的中文错误（如「…不是有效的 PDF」）
    也误伤成毫不相关的「打印机未响应」。旧文案只在读取层归一化，DB 不动。
    """
    text = str(message or "").strip()
    if not text:
        return {"done": "已打印到打印机"}.get(status, "处理中…")
    if not re.search(r"[一-鿿]", text) and re.search(r"[A-Za-z]{3,}", text):
        return {
            "done": "已打印到打印机",
            "error": "发送失败：打印机未响应或未就绪",
            "pending": "排队中",
        }.get(status, "处理中…")
    return text.replace("已发送", "已打印")


def job_view(job: StoredJob) -> JobWire:
    """作业记录 → 线级视图：原键全透传 + 9 个派生键（message/client_ip 覆盖）。"""
    out = dict(job)
    out["status_text"] = STATUS_TEXT.get(job.get("status"), "未知")
    out["message"] = sanitize_msg(job.get("status"), job.get("message"))
    out["duplex_text"] = DUPLEX_TEXT.get(job.get("duplex"), "单面")
    out["created_text"] = fmt_ts(job.get("created_ts"))
    out["finished_text"] = fmt_ts(job.get("finished_ts"))
    out["print_text"] = out["finished_text"] or out["created_text"]
    out["paper_text"] = str(job.get("paper", "A4"))
    out["client_ip"] = job.get("client_ip") or "-"
    size = job.get("size") or 0
    out["size_text"] = ("%.1f KB" % (size / 1024.0)) if size < 1024 * 1024 else ("%.1f MB" % (size / 1048576.0))
    return out


def _local_day(ts: Any) -> str:
    """epoch 秒 → 本地日期 YYYY-MM-DD（日期筛选的比对键）。

    与前端 `HistoryView.localDate` 同一套语义：按**本机时区**（容器 TZ=Asia/Shanghai）
    取日历日，不能让 UTC 截断把晚上 8 点以后的记录归到第二天。
    """
    try:
        return time.strftime("%Y-%m-%d", time.localtime(float(ts or 0)))
    except (ValueError, TypeError, OSError):
        return ""


def match_filters(job: StoredJob, filters: dict[str, str] | None) -> bool:
    """作业是否命中筛选条件（服务端筛选的唯一实现，与前端旧逻辑逐项对齐）。

    空值/未传一律视为「不限」。字符串模糊匹配统一 `in` + lower（与前端一致），
    不用 SQL LIKE，也就不需要处理 `%`/`_` 转义。
    """
    if not filters:
        return True
    status = filters.get("status")
    if status and job.get("status") != status:
        return False
    day = _local_day(job.get("created_ts"))
    date_from = filters.get("date_from")
    if date_from and day < date_from:
        return False
    date_to = filters.get("date_to")
    if date_to and day > date_to:
        return False
    ip = (filters.get("client_ip") or "").strip().lower()
    if ip and ip not in str(job.get("client_ip") or "").lower():
        return False
    paper = filters.get("paper")
    if paper and job.get("paper") != paper:
        return False
    duplex = filters.get("duplex")
    if duplex and job.get("duplex") != duplex:
        return False
    keyword = (filters.get("q") or "").strip().lower()
    if keyword and keyword not in str(job.get("name") or "").lower():
        return False
    return True


def list_jobs(limit: int | None = None, offset: int = 0,
              filters: dict[str, str] | None = None) -> list[StoredJob]:
    """按创建时间倒序返回作业列表（可筛选/截断/分页）。

    三个性能点（历史记录永久保留，_jobs 会随年份线性增长）：
    1. **排序/筛选在锁外**：只在锁内拷一份 list（快照），持锁时间与记录数无关；
    2. **小 limit 用 heapq.nlargest**（O(n log k)：/api/state 每 4 秒轮询只要 30 条，
       不必把几千条全排一遍）；
    3. 筛选是 O(n) 的纯内存比对，比走 SQLite 稳（`_update` 写库失败时内存仍是最新）。
       n 到十万量级再考虑下沉到 SQL——现在每次请求只有几百微妙。
    """
    with _lock:
        snapshot = list(_jobs.values())
    if filters:
        snapshot = [j for j in snapshot if match_filters(j, filters)]
    start = max(0, offset)
    if limit is None:
        return sorted(snapshot, key=lambda j: j.get("created_ts", 0), reverse=True)[start:]
    want = start + max(0, limit)
    ordered = heapq.nlargest(want, snapshot, key=lambda j: j.get("created_ts", 0))
    return ordered[start:start + max(0, limit)]


def count_jobs(filters: dict[str, str] | None = None) -> int:
    """作业总条数（分页时给前端算“共 N 条”）；带 filters 时为命中条数。"""
    with _lock:
        if not filters:
            return len(_jobs)
        return sum(1 for j in _jobs.values() if match_filters(j, filters))


def _sheets_of(job: StoredJob) -> int:
    """单条作业的实体张数：优先用落库的 ``sheets``，老记录（无该键/None）现算。

    老记录（升级前打印完的，或 `_migrate_json` 从 jobs.json 导入的）没有
    ``sheets`` 列值，若直接当 0 累加，升级后总览的「用纸」会从零重算——所以
    按与 `_process_job` 同一口径回推：页数 = pages 区间长度（无 pages 按 1 页），
    双面向上取整到张，再乘份数。
    """
    stored = job.get("sheets")
    if isinstance(stored, int):
        return stored
    pages = job.get("pages")
    try:
        count = int(pages[1]) - int(pages[0]) + 1 if pages else 1
    except (TypeError, ValueError, IndexError):
        count = 1                    # 脏 pages 不能把整个总览拖下水
    count = max(1, count)
    per_sheet = 2 if job.get("duplex") in ("long", "short") else 1
    try:
        copies = int(job.get("copies") or 1)
    except (TypeError, ValueError):
        copies = 1
    return math.ceil(count / per_sheet) * max(1, copies)


def stats() -> dict[str, int]:
    """「数据总览」卡的三项累计值（O(n)，n = 内存里的作业条数）。

    口径：
    - ``print_count``：**已打印**（``status == "done"``）的作业条数。用户看的是
      「实际打出去几次」，排队中/打印中/失败/未打印都不算。
    - ``sheets``：done 作业的实体纸张总数。双面（long/short）两页算一张，再乘份数；
      老记录没有 ``sheets`` 时由 ``_sheets_of`` 按 pages/copies/duplex 现算，
      升级后总览不断崖。
    - ``devices``：**全部记录**（不限状态）里出现过的来源 IP 台数，排除空值、
      ``"-"``（wire 层给缺失 IP 的占位）与非字符串。预览/失败也算「有人用过」。

    **为什么不用 SQL 的 COUNT/SUM 聚合**：内存 ``_jobs`` 才是最新权威。
    ``_update`` 写库失败只留日志、不回滚内存（见 ``_save``），此时 DB 行会比内存旧，
    走 SQL 会让「总览」与「打印历史」对不上号。而且这里只是一次线性遍历，几百微秒，
    记录量到十万量级才值得下沉到 SQL（与 ``list_jobs`` 同一取舍）。

    与 ``list_jobs`` 同一约定：**锁内只拷快照，统计在锁外做**，持锁时间与记录数无关。
    """
    with _lock:
        snapshot = list(_jobs.values())
    print_count = 0
    sheets = 0
    devices: set[str] = set()
    for job in snapshot:
        ip = job.get("client_ip")
        if isinstance(ip, str):
            ip = ip.strip()
            if ip and ip != "-":
                devices.add(ip)
        if job.get("status") != "done":
            continue
        print_count += 1
        sheets += _sheets_of(job)
    return {"print_count": print_count, "sheets": sheets, "devices": len(devices)}


def distinct_papers() -> list[str]:
    """全库去重纸张名（供「打印历史」的纸张筛选下拉）。

    必须是**全库**而不是当前页：否则筛选后下拉会只剩一个选项，用户再也退不回来看
    其它纸张。
    """
    with _lock:
        papers = {str(j.get("paper") or "A4") for j in _jobs.values()}
    return sorted(papers)


def _drop_superseded_uploads(workdir: str, record: StoredJob | None) -> None:
    """Token 打印后的清理：记录只引用 job.pdf，预览阶段落的原始上传已无人引用。

    不做这一步的话，每个「预览→打印」的文件都会在作业目录里留下一份原始上传
    （最大 300 MB），要等到 KEEP_DAYS（默认 30 天）回收时才消失。

    只删**旧记录自己声明的**文件名（``files``），不用“删掉除 job.pdf 以外的一切”
    那种写法：后者会连带清掉转换中间产物以外的意外文件，范围不可控。
    """
    if not record:
        return
    for name in record.get("files") or []:
        safe = os.path.basename(str(name))
        if not safe or safe == "job.pdf":
            continue
        path = os.path.join(workdir, safe)
        if not os.path.isfile(path):
            continue
        try:
            os.unlink(path)
        except OSError:
            # 删不掉不影响打印：留下的是磁盘占用，清理线程以后还会再试
            log.warning("清理预览阶段的原始上传失败: %s", path, exc_info=True)


def submit_print(
    fields: dict[str, str], files: list[tuple[str, bytes]], ip: str
) -> StoredJob:
    """把一次打印请求（表单字段 + 上传分片）解析、校验并排入队列，返回作业。

    几何参数（paper/fit/pages）在带预览 token 时以预览 meta 为权威：预览渲染成
    什么样就打什么样（旧 ``_handle_print`` 语义平移）。校验不通过抛 ``JobError``。
    """
    from app.services.preview import PREVIEW_DIR  # 避免与 preview 的顶层导入环

    token = (fields.get("token") or "").strip()
    if not files and not token:
        raise JobError("没有收到文件")
    job_id = (fields.get("job_id") or "").strip()
    existing: StoredJob | None = None
    if job_id:
        with _lock:
            existing = _jobs.get(job_id)
        if existing is None:
            raise RecordNotFound("记录不存在，请重新选择文件")
        # 只让未打印记录进入打印流程；done/pending/printing 均为终态或已排队
        if existing.get("status") not in ("unprinted", "error"):
            raise RecordConflict("该任务已提交或已完成，请勿重复打印")
    paper = fields.get("paper") if fields.get("paper") in PAPERS else "A4"
    fit = fields.get("fit") in ("1", "true", "on")
    scale = conversion.coerce_scale(fields.get("scale", 100))
    # 旋转后是否缩到纸张内（False = 撑满 100%，默认）。带 token 时以预览 meta 为准。
    rotate_shrink = fields.get("rotate_shrink") in ("1", "true", "on")
    pages = conversion.parse_pages(fields.get("pages"))
    copies = conversion.parse_copies(fields.get("copies"))
    # rotate: 仅接受 0/90/180/270，非法值归零
    try:
        rotate = int(fields.get("rotate", 0))
    except (ValueError, TypeError):
        rotate = 0
    if rotate not in (0, 90, 180, 270):
        rotate = 0
    name = os.path.basename(files[0][0])[:80] if files else ""
    size = sum(len(p) for _, p in files)
    per_page: dict[str, Any] = {}  # 逐页覆盖参数（预览 token 路径从 meta 读取）
    if token:
        if not re.match(r"^[0-9a-f]{8,32}$", token):
            raise PreviewInvalid("预览标识不合法")
        pdir = os.path.join(PREVIEW_DIR, token)
        if not os.path.isfile(os.path.join(pdir, "job.pdf")):
            raise PreviewExpired("预览已过期，请重新选择文件")
        try:
            with open(os.path.join(pdir, "meta.json"), "r", encoding="utf-8") as f:
                meta = json.load(f)
            name = meta.get("name") or name
            size = meta.get("size") or size
            if meta.get("paper") in PAPERS:
                paper = meta["paper"]
            if "fit" in meta:
                fit = bool(meta["fit"])
            # 全局缩放同属几何权威（预览按 meta.scale 渲染），旧实现没带下来，
            # 导致「预览缩到 80%」打印时按 100% 出纸。
            if "scale" in meta:
                scale = conversion.coerce_scale(meta["scale"], scale)
            if "rotate" in meta:
                mr = meta["rotate"]
                if mr in (0, 90, 180, 270):
                    rotate = mr
            # 同属几何权威：撑满 / 缩到纸张内决定设备盒是否换向，
            # 搞错就会「预览横向 100%，出纸却缩成 71% 竖版」。
            if "rotate_shrink" in meta:
                rotate_shrink = bool(meta["rotate_shrink"])
            if "pages" in meta:
                mp = meta.get("pages")
                pages = (
                    (int(mp[0]), int(mp[1]))
                    if isinstance(mp, list) and len(mp) == 2
                    else None
                )
            # 逐页覆盖参数是预览时写入 meta 的权威设置，随打印任务透传给渲染层，
            # 保证「预览看到的每页旋转/缩放」与「实际打印」一致。
            pp = meta.get("per_page")
            if isinstance(pp, dict):
                per_page = pp
        except Exception:
            # 不中断打印（回退全局几何参数），但必须留痕：meta 损坏会让用户看到
            # 「打印结果与预览不一致」却无从排查，静默吞掉等于丢证据。
            log.warning("预览 meta 解析失败 token=%s，几何参数回退默认值",
                        token, exc_info=True)
        name = name or "打印预览.pdf"
        # token 路径的 PDF 已存在，这里廉价地先卡一道页数/体积：失败就不入队，
        # 比等到 worker 里再报错快，也免得库里多一条 error 记录。
        # 必须放在 meta 解析的 try **之外**：那段 except 会把任何异常当成
        # “meta 损坏”吞成 warning，预算报错被吞掉就白卡了。
        # 页数未知（没缓存页数且 pdfinfo 不可用）时不在这里卡——worker 里一定会再卡一次。
        if pages:
            conversion.check_print_budget(max(1, pages[1] - pages[0] + 1), paper)
        else:
            try:
                count = conversion.pdf_page_count(os.path.join(pdir, "job.pdf"))
            except Exception:
                count = 0
            if count > 0:
                conversion.check_print_budget(count, paper)
    job: StoredJob = {
        "id": job_id or uuid.uuid4().hex[:8],
        "name": name or "未命名文件",
        "size": size,
        "copies": copies,
        "duplex": fields.get("duplex")
        if fields.get("duplex") in ("long", "short")
        else "off",
        "paper": paper,
        "dpi": RASTER_DPI,
        "fit": fit,
        "scale": scale,
        "rotate": rotate,
        "rotate_shrink": rotate_shrink,
        "pages": pages,
        "per_page": per_page,
        "status": "pending",
        "message": "排队中",
        "client_ip": ip,
        # 复打已有记录时沿用原创建时间。existing 非空 ⇔ job_id 非空（见上面的
        # RecordNotFound 守卫），这里用局部变量显式取值，不依赖隐式非空。
        "created_ts": existing["created_ts"] if existing else time.time(),
    }
    if job_id:
        job["finished_ts"] = None
    if token:
        src = os.path.join(PREVIEW_DIR, token, "job.pdf")
        workdir = os.path.join(JOBS_DIR, job["id"])
        os.makedirs(workdir, exist_ok=True)
        shutil.copyfile(src, os.path.join(workdir, "job.pdf"))
        _drop_superseded_uploads(workdir, existing)
        job["files"] = ["job.pdf"]
        job["file"] = "job.pdf"
        _push_job(job)
    else:
        enqueue(job, files)
    return job


def submit_preview_job(
    fields: dict[str, str], files: list[tuple[str, bytes]], ip: str
) -> JobWire:
    """预览阶段即登记 unprinted 记录，返回记录视图（含 ``job_id``）。

    带 ``fields['job_id']`` 且指向仍为 unprinted、文件签名（首文件名 + 总字节）
    未变的记录时只更新几何参数并复用同一 id；否则新建记录。记录不进打印队列。
    """
    if not files:
        raise JobError("没有收到文件")
    name = os.path.basename(files[0][0])[:80]
    size = sum(len(payload) for _, payload in files)
    paper = fields.get("paper") if fields.get("paper") in PAPERS else "A4"
    fit = fields.get("fit") in ("1", "true", "on")
    pages = conversion.parse_pages(fields.get("pages"))
    copies = conversion.parse_copies(fields.get("copies"))
    try:
        rotate = int(fields.get("rotate", 0))
    except (ValueError, TypeError):
        rotate = 0
    if rotate not in (0, 90, 180, 270):
        rotate = 0
    duplex = (fields.get("duplex") if fields.get("duplex") in ("long", "short")
              else "off")
    rotate_shrink = fields.get("rotate_shrink") in ("1", "true", "on")

    job_id = (fields.get("job_id") or "").strip()
    job: StoredJob | None = None
    # 复用判断与字段更新在同一把锁内完成：_jobs 里是共享 dict 引用，
    # 锁外 update 会让并发预览产生半更新（reviewer minor #1）。
    with _lock:
        existing = _jobs.get(job_id) if job_id else None
        reusable = (existing is not None and existing.get("status") == "unprinted"
                    and existing.get("name") == name and existing.get("size") == size)
        if reusable:
            existing.update({"paper": paper, "fit": fit, "pages": pages, "copies": copies,
                             "rotate": rotate, "duplex": duplex,
                             "rotate_shrink": rotate_shrink})
            _save(existing)
            job = existing
    if job is None:
        job = {
            "id": uuid.uuid4().hex[:8],
            "name": name or "未命名文件",
            "size": size,
            "copies": copies,
            "duplex": duplex,
            "paper": paper,
            "dpi": RASTER_DPI,
            "fit": fit,
            "rotate": rotate,
            "rotate_shrink": rotate_shrink,
            "pages": pages,
            "status": "unprinted",
            "message": "待打印",
            "client_ip": ip,
            "created_ts": time.time(),
        }
        workdir = os.path.join(JOBS_DIR, job["id"])
        os.makedirs(workdir, exist_ok=True)
        names = []
        for i, (filename, payload) in enumerate(files):
            safe = os.path.basename(filename) or ("upload%d.bin" % i)
            while os.path.exists(os.path.join(workdir, safe)):
                safe = "%d_%s" % (i, safe)
            with open(os.path.join(workdir, safe), "wb") as f:
                f.write(payload)
            names.append(safe)
        job["files"] = names
        job["file"] = names[0] if names else ""
        with _lock:
            _jobs[job["id"]] = job
            _save(job)
    view = job_view(job)
    view["job_id"] = job["id"]
    return view


def discard_preview_record(job_id: str) -> None:
    """回滚预览建档留下的 unprinted 记录（行 + 作业目录 + 内存索引）。

    POST /api/preview 把渲染与建档并行后，渲染失败时建档线程可能已落盘：
    用户拿到 400 且不知道 job_id，不回滚就会在历史里永久留一条幽灵
    「未打印」，重试还会再建一条。只删 status 仍为 unprinted 的行——
    已流转 pending/printing/done 的记录绝不碰。
    """
    with _lock:
        job = _jobs.get(job_id)
        if job is None or job.get("status") != "unprinted":
            return
        del _jobs[job_id]
    db.delete_job(job_id)
    shutil.rmtree(os.path.join(JOBS_DIR, job_id), ignore_errors=True)


def update_preview_record(job_id: str, patch: dict[str, Any]) -> None:
    """同步就地重渲染后的几何参数到「未打印/出错」记录（不动状态、不建新记录）。

    预览阶段就会建档，用户在预览里转页/改纸张后如果不同步，历史页会一直显示
    最早的参数（看着像没生效）。已流转的记录绝不修改：它们已进队列/已出纸，
    此时改参数会与「实际打出去的东西」不一致。
    """
    if not job_id or not patch:
        return
    allowed = ("paper", "fit", "rotate", "rotate_shrink", "pages", "per_page")
    fields = {key: value for key, value in patch.items() if key in allowed}
    if not fields:
        return
    with _lock:
        job = _jobs.get(job_id)
        if job is None or job.get("status") not in ("unprinted", "error"):
            return
        job.update(fields)
        _save(job)


def submit_test(ip: str) -> StoredJob:
    """生成测试页作业并排入队列，返回作业（旧 ``_handle_test`` 语义平移）。

    生成失败（如 ghostscript 缺失）不捕获，交由调用方转 500。
    测试页 PDF 拷进作业自己的目录：不再让多个作业共用 testpage/test.pdf
    （并发时一个在重写、另一个正在读）。
    """
    src = make_test_pdf()
    job: StoredJob = {
        "id": "test-" + uuid.uuid4().hex[:6],
        "name": "测试页.pdf",
        "size": os.path.getsize(src),
        "copies": 1,
        "duplex": "long",
        "paper": "A4",
        "dpi": 600,
        "fit": False,
        "pages": None,
        "status": "pending",
        "message": "排队中",
        "client_ip": ip,
        "created_ts": time.time(),
    }
    workdir = os.path.join(JOBS_DIR, job["id"])
    os.makedirs(workdir, exist_ok=True)
    shutil.copyfile(src, os.path.join(workdir, "job.pdf"))
    job["files"] = ["job.pdf"]
    job["file"] = "job.pdf"
    return _push_job(job)

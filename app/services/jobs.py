# -*- coding: utf-8 -*-
"""作业持久化/队列/生命周期与线级视图（从 app/server.py 平移）。"""
import json
import os
import re
import shutil
import threading
import time
import traceback
from typing import Any

from app.config import DATA_DIR, KEEP_DAYS
from app.errors import JobError
from app.services import conversion, sending

# 混合期桥接：purge_previews 归 Task 3 的 app/services/preview.py，而
# preview 反过来依赖本模块，此处不能 import preview（会循环）；
# Task 3/4 收敛为 from app.services.preview import purge_previews。
from app.server import purge_previews

JOBS_DIR = os.path.join(DATA_DIR, "jobs")
os.makedirs(JOBS_DIR, exist_ok=True)

_lock: threading.RLock = threading.RLock()
_jobs: dict[str, dict[str, Any]] = {}
_queue: list[str] = []


def fmt_ts(ts: float | None) -> str:
    """时间戳转本地时区展示串；空/0 返回空串。"""
    if not ts:
        return ""
    # 按本机时区显示（容器在 Dockerfile/compose 里设 TZ=Asia/Shanghai）。
    # 旧实现 gmtime(ts+8h) 写死东八区：TZ 改成别的时区时显示就不对，
    # 且与 README 里「TZ 决定时区」的描述矛盾。
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))


# ---------------------------------------------------------------- jobs
def _persist() -> None:
    try:
        tmp = os.path.join(DATA_DIR, "jobs.json.tmp")
        with open(tmp, "w") as f:
            json.dump(list(_jobs.values()), f, ensure_ascii=False)
        os.replace(tmp, os.path.join(DATA_DIR, "jobs.json"))
    except Exception:
        pass


def _load() -> None:
    path = os.path.join(DATA_DIR, "jobs.json")
    if not os.path.exists(path):
        return
    try:
        with open(path) as f:
            for job in json.load(f):
                if job.get("status") in ("pending", "printing"):
                    job["status"] = "error"
                    job["message"] = "服务重启，任务已中断"
                _jobs[job["id"]] = job
    except Exception:
        pass


def _cleanup() -> None:
    with _lock:                       # _jobs 有并发读写（worker/HTTP 线程）
        now = time.time()
        for job in list(_jobs.values()):
            if job.get("status") in ("done", "error") and now - job.get("created_ts", now) > KEEP_DAYS * 86400:
                _jobs.pop(job["id"], None)
                shutil.rmtree(os.path.join(JOBS_DIR, job["id"]), ignore_errors=True)
        _persist()
    purge_previews()                  # 纯文件系统操作，放锁外


def _cleanup_loop() -> None:
    """过期作业/预览定期清理：原来只在启动时跑一次，服务长跑会无限堆积。"""
    while True:
        time.sleep(30 * 60)
        try:
            _cleanup()
        except Exception:
            traceback.print_exc()


def _update(job_id: str, **kw: Any) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job:
            job.update(kw)
            _persist()


def _worker() -> None:
    while True:
        job_id = None
        with _lock:
            if _queue:
                job_id = _queue.pop(0)
        if job_id is None:
            time.sleep(0.5)
            continue
        job = _jobs.get(job_id)
        if not job:
            continue
        _update(job_id, status="printing", message="正在生成打印数据…")
        workdir = os.path.join(JOBS_DIR, job_id)
        try:
            try:
                pdf = conversion.job_pdf(job, workdir)
            except JobError:
                raise                       # 中文说明直接给用户（如格式不支持）
            except Exception:
                traceback.print_exc()
                raise JobError("文件转换失败，请确认文件格式是否受支持")

            opts = {
                "paper": job["paper"],
                "dpi": job["dpi"],
                "copies": job["copies"],
                "duplex": job["duplex"],
                "fit": job["fit"],
                "pages": conversion.resolve_pages(pdf, job.get("pages")),
                "title": job["name"],
            }
            raster = os.path.join(workdir, "page.raster")
            kpsl = os.path.join(workdir, "job.kpsl")

            _update(job_id, message="正在渲染页面…")
            try:
                conversion.pdf_to_raster(pdf, raster, opts)
            except Exception:
                traceback.print_exc()
                raise JobError("页面渲染失败，请稍后重试")

            try:
                conversion.patch_raster_header(
                    raster, opts.get("duplex") in ("long", "short"),
                    opts.get("duplex") == "short")
            except Exception:
                traceback.print_exc()

            _update(job_id, message="正在生成打印指令…")
            try:
                size = conversion.raster_to_kpsl(raster, kpsl, opts, job_id)
            except Exception:
                traceback.print_exc()
                raise JobError("打印指令生成失败，请稍后重试")

            _update(job_id, kpsl_size=size, message="正在发送到打印机…")
            try:
                with open(kpsl, "rb") as f:
                    sending.send_to_printer(f.read())
            except Exception:
                traceback.print_exc()
                raise JobError("发送失败：打印机未响应或未就绪，请检查打印机状态")

            _update(job_id, status="done", message="已发送到打印机",
                    finished_ts=time.time())
            for name in ("page.raster", "job.kpsl", "conv.pdf"):
                p = os.path.join(workdir, name)
                if os.path.exists(p):
                    try:
                        os.unlink(p)
                    except Exception:
                        pass
        except JobError as exc:
            _update(job_id, status="error", message=str(exc),
                    finished_ts=time.time())
        except Exception:
            traceback.print_exc()
            _update(job_id, status="error", message="处理失败，请稍后重试",
                    finished_ts=time.time())


def _push_job(job: dict) -> dict:
    with _lock:
        _jobs[job["id"]] = job
        _queue.append(job["id"])
        _persist()
    return job


def enqueue(job: dict,
            upload_parts: list[tuple[str, bytes]]) -> dict:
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
    """生成双面测试页 PDF，返回固定路径 test.pdf。"""
    workdir = os.path.join(JOBS_DIR, "testpage")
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
    out = os.path.join(workdir, "test.pdf")
    conversion._run(["gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=pdfwrite",
                     "-sOutputFile=" + out, ps])
    return out


STATUS_TEXT = {
    "pending": "排队中",
    "printing": "处理中",
    "done": "已发送",
    "error": "失败",
}

DUPLEX_TEXT = {"off": "单面", "long": "双面·长边", "short": "双面·短边"}


def sanitize_msg(status: str | None, message: str | None) -> str:
    """保证页面上的“说明”只出现简体中文。

    只替换「整条不含中文」的英文消息（OS/过滤器噪声）；旧规则是「含 3+
    连续英文字母就整条换掉」，会把我们自己的中文错误（如「…不是有效的 PDF」）
    也误伤成毫不相关的「打印机未响应」。
    """
    text = str(message or "").strip()
    if not text:
        return {"done": "已发送到打印机"}.get(status, "处理中…")
    if not re.search(r"[一-鿿]", text) and re.search(r"[A-Za-z]{3,}", text):
        return {
            "done": "已发送到打印机",
            "error": "发送失败：打印机未响应或未就绪",
            "pending": "排队中",
        }.get(status, "处理中…")
    return text


def job_view(job: dict) -> dict:
    """作业记录 → 线级视图：原键全透传 + 9 个派生键（message/client_ip 覆盖）。"""
    out = dict(job)
    out["status_text"] = STATUS_TEXT.get(job.get("status"), "未知")
    out["message"] = sanitize_msg(job.get("status"), job.get("message"))
    out["duplex_text"] = DUPLEX_TEXT.get(job.get("duplex"), "单面")
    out["created_text"] = fmt_ts(job.get("created_ts"))
    out["finished_text"] = fmt_ts(job.get("finished_ts"))
    out["print_text"] = out["finished_text"] or out["created_text"]
    out["paper_text"] = "%s / %d dpi" % (job.get("paper", "A4"), job.get("dpi", 600))
    out["client_ip"] = job.get("client_ip") or "-"
    size = job.get("size") or 0
    out["size_text"] = ("%.1f KB" % (size / 1024.0)) if size < 1024 * 1024 else ("%.1f MB" % (size / 1048576.0))
    return out

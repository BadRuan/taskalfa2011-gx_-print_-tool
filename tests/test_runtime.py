# -*- coding: utf-8 -*-
"""运行时路径测试：迁移、后台守护线程、lifespan、预览回收、真实探测分支。

这些路径以前没有任何用例覆盖——它们只在「服务启动 / 服务长跑 / 真实打印机在线」
时才被执行，因此回归会以「重启后任务还在 pending」「后台线程静默死掉」「状态面板
永远离线」的形式出现在线上，而不是在测试里。

约束：
- 绝不连真实打印机（tests/__init__.py 已把 PRINTER_IP/PORT 指到 127.0.0.1:1，
  本模块的探测用例还会把收发包整段 patch 掉）；
- 所有循环类用例都用「sleep 抛 _Stop」让线程在下一轮退出，不真睡；
- 数据目录是 tests/__init__.py 建的临时目录，用例自己清理新增行与临时文件。
"""
import asyncio
import contextlib
import json
import os
import shutil
import socket
import threading
import time
import unittest
import uuid
from unittest import mock

from app import config
from app.services import db, jobs, preview, printer

try:                       # 宿主 python3 没装 web 栈时，lifespan 用例整类跳过
    from app import main
    _HAS_WEB = True
except Exception:          # noqa: BLE001  （缺 fastapi/starlette 的具体异常类型不关心）
    main = None
    _HAS_WEB = False


@contextlib.contextmanager
def _patched(target, **attrs):
    """临时替换对象属性（测试桩用）：退出时精确还原。"""
    old = {name: getattr(target, name) for name in attrs}
    for name, value in attrs.items():
        setattr(target, name, value)
    try:
        yield
    finally:
        for name, value in old.items():
            setattr(target, name, value)


class _Stop(Exception):
    """让 `while True` 的守护线程在下一轮 sleep 处退出（用例不真睡）。"""


class _SilentLog:
    """静音 logger 替身：后台线程的异常留痕由被测代码负责，不污染测试输出。"""

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def _run_until_stop(target, timeout: float = 2.0) -> threading.Thread:
    """在子线程跑 target，遇到 _Stop 正常结束；返回线程供 join/timeout 断言。"""
    def run() -> None:
        try:
            target()
        except _Stop:
            pass

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    return thread


class MigrateJsonTests(unittest.TestCase):
    """jobs.json 一次性迁移：防「升级到 SQLite 后老历史全丢 / 中断任务永远卡 pending」。"""

    def setUp(self):
        self.json_path = os.path.join(config.DATA_DIR, "jobs.json")
        suffix = uuid.uuid4().hex[:8]
        self.pending_id = "mig-pending-" + suffix
        self.printing_id = "mig-printing-" + suffix
        self.done_id = "mig-done-" + suffix
        self.ids = [self.pending_id, self.printing_id, self.done_id]
        records = [
            {
                "id": self.pending_id, "name": "排队中.pdf", "status": "pending",
                "size": 1234, "copies": 2, "fit": True, "created_ts": 1000.0,
                "pages": [1, 4], "files": ["a.pdf", "b.pdf"],
                "per_page": {"2": {"rotate": 90}},
            },
            {
                "id": self.printing_id, "name": "打印中.pdf", "status": "printing",
                "created_ts": 1001.0, "files": ["c.pdf"],
            },
            {
                "id": self.done_id, "name": "已完成.pdf", "status": "done",
                "message": "已发送到打印机", "created_ts": 1002.0,
                "finished_ts": 1003.0, "pages": None,
            },
        ]
        with open(self.json_path, "w", encoding="utf-8") as f:
            json.dump(records, f)

    def tearDown(self):
        for jid in self.ids:
            db.delete_job(jid)
        if os.path.exists(self.json_path):
            os.unlink(self.json_path)

    def _rows_by_id(self) -> dict:
        return {job["id"]: job for job in db.load_all_jobs() if job["id"] in self.ids}

    def test_migrates_all_records_and_normalizes_interrupted_jobs(self):
        conn = db._conn()
        try:
            db._migrate_json(conn)
            # 序列化落地检查：DB 里必须是 JSON 文本，否则前端读到的是 'a.pdf' 这类碎串
            raw = conn.execute(
                "SELECT pages, files, per_page FROM jobs WHERE id = ?",
                (self.pending_id,),
            ).fetchone()
        finally:
            conn.close()

        self.assertEqual(json.loads(raw["pages"]), [1, 4])
        self.assertEqual(json.loads(raw["files"]), ["a.pdf", "b.pdf"])
        self.assertEqual(json.loads(raw["per_page"]), {"2": {"rotate": 90}})

        rows = self._rows_by_id()
        self.assertEqual(sorted(rows), sorted(self.ids), "三条历史记录都应入库")

        interrupted = rows[self.pending_id]
        self.assertEqual(interrupted["status"], "error")
        self.assertEqual(interrupted["message"], "服务重启，任务已中断")
        self.assertEqual(interrupted["pages"], [1, 4])
        self.assertEqual(interrupted["files"], ["a.pdf", "b.pdf"])
        self.assertEqual(interrupted["per_page"], {"2": {"rotate": 90}})
        self.assertIs(interrupted["fit"], True)
        self.assertEqual(interrupted["size"], 1234)
        self.assertEqual(interrupted["copies"], 2)

        self.assertEqual(rows[self.printing_id]["status"], "error")
        self.assertEqual(rows[self.printing_id]["message"], "服务重启，任务已中断")
        self.assertEqual(rows[self.printing_id]["files"], ["c.pdf"])

        # 终态记录不得被改写：否则历史里已完成的作业会被打上「已中断」
        done = rows[self.done_id]
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["message"], "已发送到打印机")
        self.assertIsNone(done["pages"])
        self.assertEqual(done["files"], [])

    def test_migration_is_repeatable(self):
        """防回归：迁移不是幂等的会撞主键（或重复入库）。"""
        conn = db._conn()
        try:
            db._migrate_json(conn)
            first = self._rows_by_id()
            db._migrate_json(conn)        # 第二次（模拟启动时表已非空/重跑）不得抛异常
            second = self._rows_by_id()
        finally:
            conn.close()

        self.assertEqual(sorted(first), sorted(self.ids))
        self.assertEqual(sorted(second), sorted(self.ids), "重复迁移后条数必须不变")
        self.assertEqual(second[self.pending_id]["status"], "error")


class WorkerLoopTests(unittest.TestCase):
    """作业消费线程：防「处理一个作业抛异常后整个队列线程静默死亡 / 空转烧 CPU」。"""

    def test_worker_processes_all_queued_ids_and_survives_exceptions(self):
        processed = []
        sleeps = []

        def boom(job_id):
            processed.append(job_id)
            raise RuntimeError("模拟 _process_job 内部异常（未兜住的路径）")

        def fake_sleep(secs):
            sleeps.append(secs)
            raise _Stop()

        jid1 = "worker-" + uuid.uuid4().hex[:8]
        jid2 = "worker-" + uuid.uuid4().hex[:8]
        with jobs._lock:
            saved_queue = list(jobs._queue)
            jobs._queue[:] = [jid1, jid2]
        try:
            with _patched(jobs, _process_job=boom), \
                    _patched(jobs.time, sleep=fake_sleep), \
                    _patched(jobs, log=_SilentLog()):
                thread = _run_until_stop(jobs._worker)
        finally:
            with jobs._lock:
                jobs._queue[:] = saved_queue

        self.assertFalse(thread.is_alive(), "sleep 抛 _Stop 后消费线程应退出（未真睡）")
        self.assertEqual(processed, [jid1, jid2],
                         "第一个作业抛异常后线程就退出了 → 队列后面的作业永远不发"
                         "（或取到的 id 与入队顺序不一致）")
        self.assertTrue(sleeps, "队列空时应调用 sleep 让出 CPU")
        self.assertEqual(set(sleeps), {0.5},
                         "空队列轮询间隔变了：为 0 会空转烧满一个核")


class CleanupLoopTests(unittest.TestCase):
    """定期清理线程：防「首次清理抛异常后线程退出 → 长跑后磁盘无限堆积」。"""

    def test_cleanup_loop_survives_cleanup_error(self):
        calls = []
        sleeps = []

        def flaky_cleanup():
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                raise OSError("模拟清理失败（磁盘/权限）")

        def fake_sleep(secs):
            sleeps.append(secs)
            if len(sleeps) >= 3:
                raise _Stop()

        with _patched(jobs, _cleanup=flaky_cleanup), \
                _patched(jobs.time, sleep=fake_sleep), \
                _patched(jobs, log=_SilentLog()):
            thread = _run_until_stop(jobs._cleanup_loop)

        self.assertFalse(thread.is_alive())
        self.assertEqual(len(calls), 2,
                         "第一次清理抛异常后循环没继续 → 过期文件再也不会被回收")
        self.assertEqual(sleeps, [1800, 1800, 1800],
                         "清理周期变了（30 分钟）：太短会反复扫盘，太长会堆积")


@unittest.skipUnless(_HAS_WEB, "需要 fastapi/starlette（仅 .venv 提供）")
class LifespanTests(unittest.TestCase):
    """启动钩子：防「存储没初始化就开线程 / 少起后台线程 / 非守护线程拖住退出」。"""

    def test_lifespan_initializes_storage_then_starts_four_daemon_threads(self):
        created = []
        events = []

        def fake_thread(target=None, daemon=None, name=None, **kwargs):
            created.append({"target": target, "daemon": daemon, "name": name})

            class _FakeThread:
                def start(self):
                    events.append("start:" + str(name))

            return _FakeThread()

        def fake_init_storage():
            events.append("init_storage")

        def fake_prewarm():
            raise AssertionError("预热只能在 daemon 线程里跑，不能阻塞启动")

        with mock.patch("app.main.threading.Thread", fake_thread), \
                mock.patch("app.services.jobs.init_storage", fake_init_storage), \
                mock.patch("app.services.conversion.prewarm_libreoffice", fake_prewarm):
            async def drive():
                async with main.lifespan(main.app):
                    pass          # 只关心启动阶段；yield 期间的请求处理不在此用例范围

            asyncio.run(drive())

        self.assertEqual(
            events,
            ["init_storage", "start:_worker", "start:_status_loop",
             "start:_cleanup_loop", "start:lo-prewarm"],
            "启动顺序错了：线程先起会读到未恢复的 _jobs（重启后状态面板一片空白），"
            "或少了某个后台线程（打印不推进 / 状态不刷新 / 清理不执行 / Office 冷启动慢）",
        )
        self.assertEqual(
            [t["target"] for t in created],
            [jobs._worker, printer._status_loop, jobs._cleanup_loop, fake_prewarm],
            "后台线程的 target 绑定错了（起错线程 → 队列不推进 / 状态不刷新）",
        )
        self.assertEqual([t["name"] for t in created],
                         ["_worker", "_status_loop", "_cleanup_loop", "lo-prewarm"])
        self.assertEqual([t["daemon"] for t in created], [True, True, True, True],
                         "非 daemon 线程会让进程无法退出（容器停不下来）")


class PurgePreviewsTests(unittest.TestCase):
    """预览目录回收：防「只删过期」退化成「删光」或「一个都不删（磁盘涨满）」。"""

    def test_only_expired_token_dirs_are_removed(self):
        suffix = uuid.uuid4().hex[:8]
        old_dir = os.path.join(preview.PREVIEW_DIR, "old" + suffix)
        fresh_dir = os.path.join(preview.PREVIEW_DIR, "new" + suffix)
        os.makedirs(old_dir, exist_ok=True)
        os.makedirs(fresh_dir, exist_ok=True)
        # 目录里放个文件：删除必须连内容一起走（rmtree），不能只留个空壳
        for path in (old_dir, fresh_dir):
            with open(os.path.join(path, "meta.json"), "w", encoding="utf-8") as f:
                f.write("{}")
        expired_ts = time.time() - (preview.PREVIEW_KEEP_HOURS + 1) * 3600
        os.utime(old_dir, (expired_ts, expired_ts))
        try:
            preview.purge_previews()
            self.assertFalse(os.path.exists(old_dir), "超过保留期的预览目录应被回收")
            self.assertTrue(os.path.exists(os.path.join(fresh_dir, "meta.json")),
                            "新鲜预览被删了 → 用户刚上传的预览页面直接 404")
        finally:
            shutil.rmtree(old_dir, ignore_errors=True)
            shutil.rmtree(fresh_dir, ignore_errors=True)


class _FakeProbeSocket:
    """create_connection 返回值的替身：只被 close()，不代表真实连接。"""

    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FetchStatusTests(unittest.TestCase):
    """真实探测分支：防「状态面板把离线打印机报成在线 / 端口通就当成在线」。

    只 patch 收发包（create_connection 与一次 SNMP 往返 _snmp_get_one），
    snmp_get 的汇总与 _fetch_status 的字段拼装仍是真代码。
    """

    def setUp(self):
        self._saved_cache = dict(printer._status_cache)
        printer._status_cache.update(ts=0, value=None)

    def tearDown(self):
        printer._status_cache.update(**self._saved_cache)

    @staticmethod
    def _snmp_timeout(oid, timeout=1.5):
        raise socket.timeout("timed out")

    def test_port_unreachable_and_snmp_timeout(self):
        def refused(*args, **kwargs):
            raise ConnectionRefusedError("端口不通")

        with _patched(printer.socket, create_connection=refused), \
                _patched(printer, _snmp_get_one=self._snmp_timeout), \
                _patched(printer, log=_SilentLog()):   # 只断言字段，不产生探测告警噪声
            result = printer._fetch_status()

        self.assertFalse(result["reachable"], "打印机连不上却报在线 → 前端放行打印")
        self.assertFalse(result["port_open"])
        self.assertFalse(result["snmp_ok"])
        self.assertIsNone(result["page_count"])
        self.assertEqual(result["panel"], "")
        self.assertEqual(result["state"], "")
        self.assertEqual(result["model"], "TASKalfa 2011")
        self.assertIs(printer._status_cache["value"], result,
                      "探测结果没写回缓存 → 每个请求都会重新探测")

    def test_port_open_but_snmp_timeout_is_not_reported_online(self):
        probes = []
        sock = _FakeProbeSocket()

        def connect(*args, **kwargs):
            probes.append(args)
            return sock

        with _patched(printer.socket, create_connection=connect), \
                _patched(printer, _snmp_get_one=self._snmp_timeout), \
                _patched(printer, log=_SilentLog()):
            result = printer._fetch_status()

        self.assertEqual(probes, [((config.PRINTER_IP, config.PRINTER_PORT), 3)],
                         "TCP 探测目标/超时变了（探错端口会把别的服务当成打印机）")
        self.assertTrue(sock.closed, "TCP 探测完必须关连接，否则句柄泄漏")
        self.assertTrue(result["port_open"])
        self.assertTrue(result["reachable"], "JetDirect 端口通 → 至少算可达")
        self.assertFalse(result["snmp_ok"], "没拿到 SNMP 数据却报 snmp_ok → 面板显示空白型号/页数")

    def test_port_open_and_snmp_ok_fills_all_fields(self):
        queried = []
        values = {
            printer.SNMP_OIDS["page_count"]: 4321,
            printer.SNMP_OIDS["panel"]: "请补充纸张",
            printer.SNMP_OIDS["device_status"]: 4,
            printer.SNMP_OIDS["model"]: "TASKalfa 2021",
        }

        def one_oid(oid, timeout=1.5):
            queried.append(oid)
            return {oid: values[oid]}

        with _patched(printer.socket, create_connection=lambda *a, **k: _FakeProbeSocket()), \
                _patched(printer, _snmp_get_one=one_oid):
            result = printer._fetch_status()

        self.assertEqual(queried, list(printer.SNMP_OIDS.values()),
                         "查询的 OID 集合变了（少查一项 → 对应字段永远为空）")
        self.assertTrue(result["reachable"])
        self.assertTrue(result["port_open"])
        self.assertTrue(result["snmp_ok"])
        self.assertEqual(result["page_count"], 4321)
        self.assertEqual(result["panel"], "请补充纸张")
        self.assertEqual(result["state"], "打印中",
                         "设备状态码没翻译（4 → 打印中），前端状态文字会变成裸数字")
        self.assertEqual(result["model"], "TASKalfa 2021")


class InitStorageRestoreTests(unittest.TestCase):
    """启动恢复：防「重启后中断任务仍停在 pending，永远不会被处理也看不到失败」。"""

    def test_pending_row_is_marked_interrupted_and_loaded_into_memory(self):
        job_id = "restore-" + uuid.uuid4().hex[:8]
        db.save_job({"id": job_id, "name": "中断任务.pdf", "status": "pending",
                     "created_ts": time.time()})
        saved_ready = jobs._storage_ready
        saved_jobs = dict(jobs._jobs)
        try:
            jobs._storage_ready = False        # 模拟进程刚启动
            with jobs._lock:
                jobs._jobs.clear()            # 内存里不能预先有这条
            jobs.init_storage()

            self.assertIn(job_id, jobs._jobs, "恢复的作业没进内存索引 → /api/jobs 看不到")
            self.assertEqual(jobs._jobs[job_id]["status"], "error")
            self.assertEqual(jobs._jobs[job_id]["message"], "服务重启，任务已中断")

            rows = {job["id"]: job for job in db.load_all_jobs()}
            self.assertEqual(rows[job_id]["status"], "error",
                             "只改了内存没落库 → 下次重启又变回 pending")
            self.assertEqual(rows[job_id]["message"], "服务重启，任务已中断")
        finally:
            jobs._storage_ready = saved_ready
            with jobs._lock:
                jobs._jobs.clear()
                jobs._jobs.update(saved_jobs)
            db.delete_job(job_id)

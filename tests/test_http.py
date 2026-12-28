# -*- coding: utf-8 -*-
"""HTTP 层测试：TestClient 承载 7 端点断言；坏 Content-Length 走真实 uvicorn + raw socket。

宿主 python3 缺 fastapi/starlette/httpx → 整类跳过；.venv 或装了 requirements-dev.txt
的环境提供 web 栈时全跑（httpx 是 TestClient 的测试依赖，不进运行时镜像）。
"""
import json
import logging
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest

try:
    import uvicorn
    from fastapi.testclient import TestClient

    import tests.test_functions as tf          # 复用 MultipartTests._body；不把 TestCase 绑进本模块
    from app import deps
    from app.config import MAX_POST_CONCURRENCY
    from app.main import PollNoiseFilter, create_app, parse_access_line, should_suppress
    from app.schemas import job_wire
    from app.services import jobs, printer
    from app.services import preview as preview_service

    _HAS_WEB = True
except Exception:
    uvicorn = None
    TestClient = None
    _HAS_WEB = False


def _raise_timeout(*_args, **_kwargs):
    raise RuntimeError("snmp timeout")


@unittest.skipUnless(_HAS_WEB, "需要 fastapi/starlette/httpx（pip install -r requirements-dev.txt）")
class HttpSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_snmp = printer.snmp_get
        printer.snmp_get = _raise_timeout          # 全程禁止真实探测
        cls.client = TestClient(create_app())      # 不进 with → 不启动 lifespan 线程

    @classmethod
    def tearDownClass(cls):
        printer.snmp_get = cls._orig_snmp

    def setUp(self):
        with jobs._lock:
            jobs._jobs.clear()
        deadline = time.time() + 3
        while printer._refreshing and time.time() < deadline:
            time.sleep(0.01)
        printer._status_cache.update(ts=0, value=None)

    def _post(self, path, fields, files):
        raw, ctype = tf.MultipartTests._body(fields, files)
        return self.client.post(path, content=raw, headers={"Content-Type": ctype})

    def test_health(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"ok": True})

    def test_index_removed(self):
        self.assertEqual(self.client.get("/").status_code, 404)

    def test_state_offline_fast(self):
        r = self.client.get("/api/state")
        self.assertEqual(r.status_code, 200)
        state = r.json()
        self.assertFalse(state["printer"]["reachable"])
        self.assertFalse(state["printer"]["snmp_ok"])
        self.assertEqual(state["jobs"], [])

    def test_stats_reports_counts_and_no_store(self):
        r = self.client.get("/api/stats")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(set(body), {"print_count", "sheets", "devices"})
        for key, value in body.items():
            self.assertIsInstance(value, int, "%s 必须是 int（前端直接当数字用）" % key)
            self.assertNotIsInstance(value, bool)
        self.assertEqual(body, {"print_count": 0, "sheets": 0, "devices": 0},
                         "setUp 已清空内存里的作业，空库三项都必须是 0")
        self.assertEqual(r.headers.get("cache-control"), "no-store")

    def test_unknown_get_404(self):
        r = self.client.get("/api/nope")
        self.assertEqual(r.status_code, 404)
        self.assertIn("未找到该接口", r.text)

    def test_status_fresh_cache_never_probes(self):
        sentinel = {"reachable": True, "snmp_ok": True, "model": "缓存",
                    "page_count": 1, "panel": "", "state": "", "port_open": True}
        printer._status_cache.update(ts=time.time(), value=sentinel)

        def boom(*_a, **_k):
            raise AssertionError("缓存新鲜时不应发起真实探测")

        orig = printer.snmp_get
        printer.snmp_get = boom
        try:
            self.assertIs(printer.printer_status(), sentinel)
        finally:
            printer.snmp_get = orig
            printer._status_cache.update(ts=0, value=None)

    def test_status_stale_returns_old_value_without_blocking(self):
        old = {"reachable": False, "snmp_ok": False, "model": "旧值",
               "page_count": None, "panel": "", "state": "", "port_open": False}
        printer._status_cache.update(ts=time.time() - 999, value=old)
        calls = []

        def slow_fail(*_a, **_k):
            calls.append(1)
            time.sleep(0.8)
            raise RuntimeError("timeout")

        orig = printer.snmp_get
        printer.snmp_get = slow_fail
        try:
            t0 = time.time()
            got = printer.printer_status()
            self.assertLess(time.time() - t0, 0.3, "state 接口被真实探测阻塞了")
            self.assertIs(got, old)
            deadline = time.time() + 3
            while not calls and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(calls, "应踢起后台探测线程")
            while printer._refreshing:
                time.sleep(0.02)
        finally:
            printer.snmp_get = orig
            printer._status_cache.update(ts=0, value=None)

    def test_state_endpoint_never_blocks_on_offline_printer(self):
        printer._status_cache.update(ts=0, value=None)
        t0 = time.time()
        r = self.client.get("/api/state")
        self.assertLess(time.time() - t0, 1.0, "state 接口被真实探测阻塞了")
        self.assertEqual(r.status_code, 200)
        state = r.json()
        self.assertIn("printer", state)
        self.assertIn("reachable", state["printer"])
        while printer._refreshing:
            time.sleep(0.02)
        printer._status_cache.update(ts=0, value=None)

    def test_post_concurrency_bounded_503(self):
        held = 0
        try:
            for _ in range(MAX_POST_CONCURRENCY):
                self.assertTrue(deps.post_slots.acquire(blocking=False))
                held += 1
            r = self._post("/api/print", {}, {})
            self.assertEqual(r.status_code, 503)
            self.assertIn("繁忙", r.text)
        finally:
            for _ in range(held):
                deps.post_slots.release()
        r = self._post("/api/print", {}, {})
        self.assertEqual(r.status_code, 400)
        self.assertIn("没有收到文件", r.text)

    def test_preview_without_file_400(self):
        r = self._post("/api/preview", {}, {})
        self.assertEqual(r.status_code, 400)
        self.assertIn("没有收到文件", r.text)

    def test_preview_failure_rolls_back_unprinted_record(self):
        """回归：渲染失败（坏 PDF）时并行建档的记录必须回滚。

        gather 并行后建档线程会先落盘一条 unprinted；不回滚则用户拿到 400
        而历史里永久多一条幽灵记录，重试还会再建一条。
        """
        before = [j["id"] for j in jobs.db.load_all_jobs()]
        r = self._post("/api/preview", {}, {"file": ("t.pdf", b"%PDF-1.4 garbage, not a pdf")})
        self.assertEqual(r.status_code, 400)
        self.assertIn("文件已损坏", r.text)
        with jobs._lock:
            self.assertEqual(jobs._jobs, {})
        # 库行不增不减（其他用例的残留行与本断言无关）
        self.assertEqual([j["id"] for j in jobs.db.load_all_jobs()], before)

    def test_print_without_file_400(self):
        r = self._post("/api/print", {}, {})
        self.assertEqual(r.status_code, 400)
        self.assertIn("没有收到文件", r.text)

    def test_unknown_post_404(self):
        self.assertEqual(self._post("/api/nope", {}, {}).status_code, 404)

    def test_preview_bad_pages_400(self):
        r = self._post("/api/preview", {"paper": "A4", "pages": "abc"},
                       {"a.pdf": ("a.pdf", b"%PDF-1.4")})
        self.assertEqual(r.status_code, 400)
        self.assertIn("页码范围", r.text)

    def test_print_bad_pages_400(self):
        r = self._post("/api/print", {"pages": "4-2", "copies": "1"},
                       {"a.pdf": ("a.pdf", b"%PDF-1.4")})
        self.assertEqual(r.status_code, 400)
        self.assertIn("页码范围不合法", r.text)

    def test_job_source_ip_is_lan_address_from_xff(self):
        """历史记录里的来源 IP = nginx 写入的局域网地址；伪造首跳/表单字段都不采信。"""
        tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        tmp.write(b"%PDF-1.4\n%%EOF")
        tmp.close()
        orig = jobs.make_test_pdf
        jobs.make_test_pdf = lambda: tmp.name
        try:
            raw, ctype = tf.MultipartTests._body(
                {"client_ip": "8.8.8.8", "pad": "1"}, {})
            r = self.client.post(
                "/api/test", content=raw,
                headers={"Content-Type": ctype,
                         "X-Forwarded-For": "8.8.8.8, 192.168.1.9",
                         "X-Real-IP": "9.9.9.9"},
            )
        finally:
            jobs.make_test_pdf = orig
            os.unlink(tmp.name)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["job"]["client_ip"], "192.168.1.9")

    def test_print_bad_copies_400(self):
        for bad in ("abc", "0", "150"):
            with self.subTest(copies=bad):
                r = self._post("/api/print", {"copies": bad},
                               {"a.pdf": ("a.pdf", b"%PDF-1.4")})
                self.assertEqual(r.status_code, 400)
                self.assertIn("份数", r.text)

    def test_bad_content_length_400(self):
        # 真实 uvicorn + raw socket：坏 Content-Length 应得 400（不 assert JSON 错误体）
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        config = uvicorn.Config(create_app(), host="127.0.0.1", port=port,
                                log_level="warning", lifespan="off")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 5
            while not getattr(server, "started", False) and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(getattr(server, "started", False), "uvicorn 未能启动")
            with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                s.sendall(b"POST /api/print HTTP/1.0\r\n"
                          b"Content-Type: application/json\r\n"
                          b"Content-Length: abc\r\n\r\n")
                resp = b""
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    resp += chunk
            self.assertIn(b" 400 ", resp.split(b"\r\n")[0] + b" ")
        finally:
            server.should_exit = True
            thread.join(timeout=5)

    @staticmethod
    def _fake_preview(token, meta):
        d = os.path.join(str(preview_service.PREVIEW_DIR), token)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "job.pdf"), "wb") as f:
            f.write(b"%PDF-fake")
        with open(os.path.join(d, "meta.json"), "w") as f:
            f.write(json.dumps(meta, ensure_ascii=False))

    def test_preview_page_served_as_png(self):
        """P2-a 回归：预览图用 FileResponse 逗流返回，仍是 image/png 且内容完整。"""
        token = "cafebabe12345678"
        d = os.path.join(str(preview_service.PREVIEW_DIR), token)
        os.makedirs(d, exist_ok=True)
        payload = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        with open(os.path.join(d, "p1.png"), "wb") as f:
            f.write(payload)

        r = self.client.get("/api/preview/%s/p1.png" % token)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers["content-type"], "image/png")
        self.assertEqual(r.content, payload)
        # 全站中间件仍然强制 no-store（不被 FileResponse 的缓存头覆盖成矛盾状态）
        self.assertEqual(r.headers.get("cache-control"), "no-store")

    def test_preview_settings_updates_unprinted_record(self):
        """就地重渲染后，未打印记录的几何参数跟着改（历史页不能显示旧设置）。"""
        token = "feedface12345678"
        view = jobs.submit_preview_job(
            {"paper": "A4", "fit": "1"}, [("a.pdf", b"%PDF-1.4 x")], "127.0.0.1")
        self.addCleanup(tf._delete_db_jobs, view["job_id"])
        self.addCleanup(lambda: jobs._jobs.pop(view["job_id"], None))
        payload = {"ok": True, "token": token, "pages": 1, "rendered": 1,
                   "truncated": False, "range": [1, 1], "paper": "A4",
                   "fit": True, "paper_pt": [595, 842], "content_pt": [571, 822],
                   "margin_pt": [12, 10], "images": [], "rev": 2}
        original = preview_service.apply_settings
        preview_service.apply_settings = lambda _token, _settings: dict(payload)
        try:
            r = self.client.post("/api/preview/%s/settings" % token, json={
                "rotate": 90, "per_page": {"1": {"rotate": 90}},
                "job_id": view["job_id"]})
        finally:
            preview_service.apply_settings = original
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["rev"], 2)
        self.assertEqual(body["job_id"], view["job_id"])
        with jobs._lock:
            record = jobs._jobs[view["job_id"]]
            self.assertEqual(record["rotate"], 90)
            self.assertEqual(record["per_page"], {"1": {"rotate": 90}})

    def test_preview_settings_expired_returns_404_code(self):
        r = self.client.post("/api/preview/deadbeefdeadbeef/settings",
                             json={"rotate": 90})
        self.assertEqual(r.status_code, 404, r.text)
        self.assertEqual(r.json()["code"], "preview_expired")

    def test_preview_settings_rejects_bad_pages_type(self):
        """pages 类型/形状非法必须 400：否则渲染完再抛 500，或用静默「全部页」骗用户。"""
        token = "feedface1234567a"
        tf._fake_preview(token, count=3)
        self.addCleanup(shutil.rmtree,
                        os.path.join(str(preview_service.PREVIEW_DIR), token),
                        True)
        for bad in ([2, 1], 5, True):
            r = self.client.post("/api/preview/%s/settings" % token,
                                 json={"pages": bad})
            self.assertEqual(r.status_code, 400, (bad, r.text))
            self.assertEqual(r.json()["code"], "bad_request", bad)

    def test_preview_settings_body_too_large(self):
        r = self.client.post("/api/preview/feedface1234567b/settings",
                             content=b"{" + b" " * 70000,
                             headers={"Content-Type": "application/json"})
        self.assertEqual(r.status_code, 413, r.text)
        self.assertEqual(r.json()["code"], "payload_too_large")

    def test_preview_settings_bad_token_and_body(self):
        r = self.client.post("/api/preview/not-a-token/settings", json={"rotate": 90})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["code"], "preview_invalid")
        r = self.client.post("/api/preview/feedface12345679/settings",
                             content=b"{oops", headers={"Content-Type": "application/json"})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["code"], "bad_request")

    def test_preview_page_rejects_hidden_and_non_png(self):
        token = "cafebabe87654321"
        d = os.path.join(str(preview_service.PREVIEW_DIR), token)
        os.makedirs(d, exist_ok=True)
        for name in (".hidden.png", "evil.txt"):
            with open(os.path.join(d, name), "wb") as f:
                f.write(b"x")
        for name in (".hidden.png", "evil.txt"):
            self.assertEqual(
                self.client.get("/api/preview/%s/%s" % (token, name)).status_code,
                404, name)

    def test_print_token_meta_is_geometry_authority(self):
        token = "abcdef1234567890"
        self._fake_preview(token, {"name": "预览文件.pdf", "size": 9,
                                   "paper": "A3", "fit": False, "pages": [2, 3]})
        r = self._post("/api/print", {
            "token": token, "paper": "A4", "fit": "1",
            "pages": "1-9", "copies": "2", "duplex": "off"}, {})
        self.assertEqual(r.status_code, 200, r.text)
        job = r.json()["job"]
        self.assertEqual(job["paper"], "A3")
        self.assertFalse(job["fit"])
        self.assertEqual(job["pages"], [2, 3])
        self.assertEqual(job["name"], "预览文件.pdf")
        self.assertEqual(job["copies"], 2)

    def test_api_jobs_full_list_desc(self):
        tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        tmp.write(b"%PDF-1.4\n%%EOF")
        tmp.close()
        orig = jobs.make_test_pdf
        jobs.make_test_pdf = lambda: tmp.name
        try:
            r = self._post("/api/test", {}, {})
            self.assertEqual(r.status_code, 200, r.text)
            older = r.json()["job"]
            time.sleep(0.05)
            r = self._post("/api/test", {}, {})
            self.assertEqual(r.status_code, 200, r.text)
            newer = r.json()["job"]
        finally:
            jobs.make_test_pdf = orig
            os.unlink(tmp.name)

        r = self.client.get("/api/jobs")
        self.assertEqual(r.status_code, 200, r.text)
        jobs_list = r.json()["jobs"]
        self.assertTrue(jobs_list)
        self.assertEqual(jobs_list[0]["id"], newer["id"])
        self.assertIn(older["id"], [j["id"] for j in jobs_list])
        ts = [j["created_ts"] for j in jobs_list]
        self.assertEqual(ts, sorted(ts, reverse=True))
        head = jobs_list[0]
        self.assertIn("client_ip", head)
        for field in ("status_text", "duplex_text", "created_text",
                      "finished_text", "paper_text", "size_text"):
            self.assertIn(field, head)

    def test_api_jobs_pagination(self):
        """P1-5 回归：limit/offset 分页，且不传 limit 时保持全量旧行为。"""
        base = len(jobs.list_jobs())
        r = self.client.get("/api/jobs?limit=1")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(len(body["jobs"]), min(1, base))
        self.assertEqual(body["total"], base)
        self.assertEqual(body["limit"], 1)
        self.assertEqual(body["offset"], 0)

        # 第一页与第二页不能重叠
        r1 = self.client.get("/api/jobs?limit=2&offset=0").json()["jobs"]
        r2 = self.client.get("/api/jobs?limit=2&offset=2").json()["jobs"]
        ids1 = {j["id"] for j in r1}
        ids2 = {j["id"] for j in r2}
        self.assertFalse(ids1 & ids2)

        # 不传 limit：仍是全量（向后兼容）；total 现在总是返回（只加键不删键），
        # 让「打印历史」不传 limit 时也能算页数/显示总数
        full = self.client.get("/api/jobs").json()
        self.assertEqual(full["total"], base)
        self.assertEqual(len(full["jobs"]), base)
        self.assertNotIn("limit", full, "不传 limit 时不应回显 limit")
        # 纸张筛选面来自全库（不是当前页）
        self.assertIsInstance(full["papers"], list)

    def test_api_jobs_server_side_filters(self):
        """筛选在服务端完成：total 必须是「命中条数」，papers 是全库筛选面。"""
        def seed(jid, **kw):
            row = {"id": jid, "name": "a.pdf", "size": 1, "copies": 1,
                   "duplex": "off", "paper": "A4", "dpi": 600, "fit": False,
                   "rotate": 0, "scale": 100, "pages": None, "per_page": {},
                   "status": "done", "message": "", "client_ip": "10.0.0.1",
                   "created_ts": 1763000000 + len(jobs._jobs)}
            row.update(kw)
            with jobs._lock:
                jobs._jobs[jid] = row

        seed("f-a4", paper="A4", name="交接表.pdf")
        seed("f-a3", paper="A3", name="合同.pdf", client_ip="192.168.0.7")
        seed("f-err", paper="A4", status="error", name="坏文件.PDF")

        r = self.client.get("/api/jobs?paper=A4&limit=25")
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["total"], 2, "total 应为命中条数，不是全库")
        self.assertEqual({j["id"] for j in body["jobs"]}, {"f-a4", "f-err"})
        self.assertIn("A3", body["papers"], "papers 是全库筛选面，不随筛选收缩")

        self.assertEqual(self.client.get("/api/jobs?status=error").json()["total"], 1)
        # .pdf 忽略大小写后命中 3 条（含 坏文件.PDF）
        self.assertEqual(self.client.get("/api/jobs?q=.pdf").json()["total"], 3)
        self.assertEqual(self.client.get("/api/jobs?client_ip=192.168").json()["total"], 1)
        self.assertEqual(self.client.get("/api/jobs?duplex=long").json()["total"], 0)

        # 分页与筛选组合：第二页不能重复第一页
        p1 = self.client.get("/api/jobs?paper=A4&limit=1&offset=0").json()
        p2 = self.client.get("/api/jobs?paper=A4&limit=1&offset=1").json()
        self.assertEqual(p1["total"], 2)
        self.assertNotEqual(p1["jobs"][0]["id"], p2["jobs"][0]["id"])
        self.assertEqual(self.client.get("/api/jobs?paper=A4&limit=1&offset=9").json()["jobs"], [])

    def test_api_jobs_rejects_bad_filter_values(self):
        """非法枚举/日期直接 400，不静默返回“空结果”（静默会让用户以为筛过了）。"""
        self.assertEqual(self.client.get("/api/jobs?status=bogus").status_code, 400)
        self.assertEqual(self.client.get("/api/jobs?duplex=sideways").status_code, 400)
        self.assertEqual(self.client.get("/api/jobs?date_from=2026/12/25").status_code, 400)
        self.assertEqual(self.client.get("/api/jobs?date_to=2026-13-45").status_code, 400)
        # 合法值不报错
        self.assertEqual(self.client.get("/api/jobs?date_from=2026-12-01").status_code, 200)

    def test_api_jobs_rejects_bad_pagination(self):
        self.assertEqual(self.client.get("/api/jobs?limit=0").status_code, 422)
        self.assertEqual(self.client.get("/api/jobs?limit=5000").status_code, 422)
        self.assertEqual(self.client.get("/api/jobs?offset=-1").status_code, 422)

    def test_error_body_carries_machine_readable_code(self):
        """错误体 = {"error": 中文文案, "code": 机器可读码}，客户端不再靠文案分支。"""
        r = self.client.get("/api/nope")
        self.assertEqual(r.json()["code"], "not_found")

        # 参数校验 → 默认码
        r = self._post("/api/print", {"pages": "9-1"}, {"a.pdf": ("a.pdf", b"%PDF")})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["code"], "bad_request")

        # 预览 token 形状不合法 / 已过期
        r = self._post("/api/print", {"token": "not-a-token"}, {})
        self.assertEqual(r.json()["code"], "preview_invalid")
        r = self._post("/api/print", {"token": "ffffffffffffffff"}, {})
        self.assertEqual(r.json()["code"], "preview_expired")

        # job_id 不存在 / 已终结
        r = self._post("/api/print", {"job_id": "gone-1"},
                       {"a.pdf": ("a.pdf", b"%PDF")})
        self.assertEqual(r.json()["code"], "record_not_found")
        done = {"id": "done-code", "name": "d.pdf", "status": "done",
                "created_ts": time.time(), "finished_ts": time.time()}
        with jobs._lock:
            jobs._jobs[done["id"]] = done
        try:
            r = self._post("/api/print", {"job_id": "done-code"},
                           {"a.pdf": ("a.pdf", b"%PDF")})
            self.assertEqual(r.json()["code"], "record_conflict")
        finally:
            with jobs._lock:
                jobs._jobs.pop("done-code", None)

        # 并发满 → 503 busy
        held = 0
        try:
            for _ in range(MAX_POST_CONCURRENCY):
                self.assertTrue(deps.post_slots.acquire(blocking=False))
                held += 1
            r = self._post("/api/print", {"pages": "1"}, {"a.pdf": ("a.pdf", b"%PDF")})
            self.assertEqual(r.status_code, 503, r.text)
            self.assertEqual(r.json()["code"], "busy")
        finally:
            for _ in range(held):
                deps.post_slots.release()

    def test_print_with_preview_job_id_keeps_single_history_row(self):
        """回归：带上预览建档的 job_id 后，历史里这个文件只有一条记录。

        前端曾经只发 token 不发 job_id，于是预览建的「未打印」记录留在历史里，
        打印又新建一条「已打印」——同一个文件两条，与「上传即建档、就地流转」矛盾。
        """
        token = "deadbeef00112233"
        self._fake_preview(token, {"name": "单条记录.pdf", "size": 11,
                                   "paper": "A4", "fit": True})
        view = jobs.submit_preview_job(
            {"paper": "A4", "fit": "1"}, [("单条记录.pdf", b"%PDF-1.4 x")],
            "10.0.0.9")
        jid = view["job_id"]
        self.assertEqual(view["status"], "unprinted")

        r = self._post("/api/print", {"token": token, "job_id": jid,
                                       "paper": "A4", "fit": "1",
                                       "copies": "1", "duplex": "off"}, {})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["job"]["id"], jid)

        r = self.client.get("/api/jobs")
        self.assertEqual(r.status_code, 200, r.text)
        rows = r.json()["jobs"]
        self.assertEqual(len(rows), 1, [j["id"] for j in rows])
        self.assertEqual(rows[0]["id"], jid)
        self.assertEqual(rows[0]["status"], "pending")
        self.assertEqual(rows[0]["created_ts"], view["created_ts"])

    def test_print_token_legacy_meta_falls_back_to_fields(self):
        token = "fedcba0987654321"
        self._fake_preview(token, {"name": "旧预览.pdf", "size": 5})
        r = self._post("/api/print", {
            "token": token, "paper": "A5", "fit": "1",
            "pages": "1-2", "copies": "1", "duplex": "long"}, {})
        self.assertEqual(r.status_code, 200, r.text)
        job = r.json()["job"]
        self.assertEqual(job["paper"], "A5")
        self.assertTrue(job["fit"])
        self.assertEqual(job["pages"], [1, 2])
        self.assertEqual(job["duplex"], "long")

    def test_pending_job_view_shape(self):
        job = {"id": "abc123", "name": "x.pdf", "size": 10, "copies": 1,
               "duplex": "off", "paper": "A4", "dpi": 600, "fit": False,
               "pages": None, "status": "pending", "message": "排队中",
               "client_ip": "1.2.3.4", "created_ts": 100.0}
        wire = job_wire(jobs.job_view(job))
        self.assertNotIn("finished_ts", wire)   # pending 不输出 finished_ts 键
        self.assertIn("finished_text", wire)     # 派生展示键仍在
        done = dict(job, status="done", finished_ts=200.0)
        self.assertIn("finished_ts", job_wire(jobs.job_view(done)))  # 完成态保留真实键


@unittest.skipUnless(_HAS_WEB, "需要 fastapi/starlette/httpx（pip install -r requirements-dev.txt）")
class LogMessageTests(unittest.TestCase):
    def test_polling_ok_suppressed(self):
        self.assertTrue(should_suppress("/api/state", 200))
        self.assertTrue(should_suppress("/api/health", 200))

    def test_polling_error_and_normal_requests_logged(self):
        self.assertFalse(should_suppress("/api/state", 500))
        self.assertFalse(should_suppress("/api/print", 200))

    def test_filter_uses_helper(self):
        """P1-2 回归：过滤器基于**渲染后的消息**判定，不依赖 args 下标。"""
        filt = PollNoiseFilter("uvicorn.access")

        def rec(method: str, path: str, code: int) -> logging.LogRecord:
            r = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 0,
                                  '%s - "%s %s HTTP/%s" %d',
                                  ("127.0.0.1:5000", method, path, "1.1", code), None)
            return r

        self.assertFalse(filt.filter(rec("GET", "/api/state?x=1", 200)))
        self.assertFalse(filt.filter(rec("GET", "/api/health", 200)))
        self.assertTrue(filt.filter(rec("GET", "/api/health", 500)))
        self.assertTrue(filt.filter(rec("POST", "/api/print", 200)))
        self.assertTrue(filt.filter(rec("GET", "/api/jobs", 200)))

    def test_parse_access_line(self):
        self.assertEqual(
            parse_access_line('1.2.3.4:5 - "GET /api/state?t=1 HTTP/1.1" 200'),
            ("/api/state", 200),
        )
        self.assertIsNone(parse_access_line("Application startup complete."))

    def test_filter_passes_through_unparseable(self):
        """无法解析的消息一律放行，不能吞掉真实日志。"""
        filt = PollNoiseFilter("uvicorn.access")
        rec = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 0,
                                "Started server process [%d]", (123,), None)
        self.assertTrue(filt.filter(rec))

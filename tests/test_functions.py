# -*- coding: utf-8 -*-
"""纯函数特征测试（宿主可跑；gs/pdfinfo/libreoffice 相关用例在无工具环境自动 skip，
CI 与后端镜像内全量真跑）。"""
import asyncio
import contextlib
import io
import json
import os
import shutil
import sqlite3
import struct
import tempfile
import time
import unittest
import uuid
import zipfile

from app import config
from app.errors import JobError
from app.services import conversion, db, jobs, ooxml, preview, printer
from app.services.preview import PREVIEW_DIR, build_preview, group_runs, render_preview_page

try:
    from starlette.requests import Request
except ImportError:   # 环境豁免：宿主装不上 starlette 时 deps 测试整类跳过
    Request = None

if Request is not None:
    from app.deps import client_ip, read_upload


def _delete_db_jobs(*ids: str) -> None:
    """测试清理：按 id 删除 SQLite 记录（测试库位于临时目录）。"""
    conn = db._conn()
    try:
        for jid in ids:
            conn.execute("DELETE FROM jobs WHERE id = ?", (jid,))
        conn.commit()
    finally:
        conn.close()


def _block(tag, body_dwords):
    """构造一个 KPSL 块：12 字节头（第 4 字节是 tag，4..8 是 dword 长度）+ body。"""
    hdr = bytearray(12)
    hdr[3:4] = tag
    struct.pack_into("<I", hdr, 4, body_dwords)
    return bytes(hdr) + b"\x00" * (body_dwords * 4)


class BerTests(unittest.TestCase):
    def test_ber_len(self):
        self.assertEqual(printer._ber_len(5), b"\x05")
        self.assertEqual(printer._ber_len(0x7F), b"\x7f")
        self.assertEqual(printer._ber_len(0x80), b"\x81\x80")
        self.assertEqual(printer._ber_len(300), b"\x82\x01\x2c")

    def test_ber_int_roundtrip(self):
        for n in (0, 1, 127, 128, 300, 65535, -1):
            enc = printer._ber_int(n)
            tag, pos, ln = printer._ber_parse(enc, 0)
            self.assertEqual(tag, 0x02)
            val = int.from_bytes(enc[pos:pos + ln], "big", signed=True)
            self.assertEqual(val, n)

    def test_ber_oid_roundtrip(self):
        for oid in ("1.3.6.1.2.1.43.10.2.1.4.1.1",
                    "1.3.6.1.2.1.25.3.2.1.3.1",
                    "1.3.6.1.999.200.128.7",
                    "2.999.1"):
            enc = printer._ber_oid(oid)
            self.assertEqual(enc[0], 0x06)
            tag, pos, ln = printer._ber_parse(enc, 0)
            self.assertEqual(tag, 0x06)
            self.assertEqual(printer._oid_to_str(enc[pos:pos + ln]), oid)


class KpslPatchTests(unittest.TestCase):
    def test_patch_s_field_sets_0x10000(self):
        data = b"LSPK" + _block(b"S", 3) + _block(b"C", 1)
        out = conversion.patch_s_field(data)
        # S 块 body 起点 = 4 + 12 = 16，第 3 个双字 = 24..28
        self.assertEqual(struct.unpack("<I", out[24:28])[0], 0x10000)
        # 后面的 C 块不能被动到
        self.assertEqual(out[4 + 12 + 12 + 2], 0)

    def test_patch_s_field_skips_other_blocks(self):
        data = b"LSPK" + _block(b"C", 1) + _block(b"S", 4)
        out = conversion.patch_s_field(data, val=0x20000)
        s_body = 4 + 12 + 4 + 12          # C 块 12+4 dword 之后才是 S 块
        self.assertEqual(struct.unpack("<I", out[s_body + 8:s_body + 12])[0], 0x20000)

    def test_patch_s_field_no_s_block_unchanged(self):
        data = b"LSPK" + _block(b"C", 1)
        self.assertEqual(conversion.patch_s_field(data), data)

    def test_patch_duplex_sets_flag(self):
        data = b"LSPK" + _block(b"S", 3) + _block(b"C", 1)
        out = conversion.patch_duplex(data, 1)
        # S 块占 4+12+12=28，C 头 28..40，C body 从 40 起，标志位 = body+2
        c_body = 4 + 12 + 12 + 12
        self.assertEqual(out[c_body + 2], 1)
        out = conversion.patch_duplex(data, 0)
        self.assertEqual(out[c_body + 2], 0)


class RasterHeaderTests(unittest.TestCase):
    @staticmethod
    def _raster(pages, width=600, height=800, bpl=600):
        hdr = bytearray(conversion.CUPS_HDR_LEN)
        struct.pack_into("<I", hdr, 372, width)
        struct.pack_into("<I", hdr, 376, height)
        struct.pack_into("<I", hdr, 392, bpl)
        unit = bytes(hdr) + b"\x00" * (bpl * height)
        return b"RAST" + unit * pages

    def _tmp(self, data):
        fd, path = tempfile.mkstemp(suffix=".raster")
        os.write(fd, data)
        os.close(fd)
        self.addCleanup(os.unlink, path)
        return path

    def test_patch_two_pages_duplex_tumble(self):
        path = self._tmp(self._raster(2))
        n = conversion.patch_raster_header(path, duplex=True, tumble=True)
        self.assertEqual(n, 2)
        with open(path, "rb") as f:
            data = f.read()
        # 第 1 页头从偏移 4 开始
        for pos in (4, 4 + conversion.CUPS_HDR_LEN + 600 * 800):
            self.assertEqual(struct.unpack("<I", data[pos + 272:pos + 276])[0], 1)
            self.assertEqual(struct.unpack("<I", data[pos + 368:pos + 372])[0], 1)

    def test_patch_single_page_simplex(self):
        path = self._tmp(self._raster(1))
        n = conversion.patch_raster_header(path, duplex=False, tumble=False)
        self.assertEqual(n, 1)
        with open(path, "rb") as f:
            data = f.read()
        self.assertEqual(struct.unpack("<I", data[4 + 272:4 + 276])[0], 0)
        self.assertEqual(struct.unpack("<I", data[4 + 368:4 + 372])[0], 0)

    def test_patch_stops_on_invalid_header(self):
        # 第二页 bpl=0 → 只应处理第 1 页
        bad = bytearray(self._raster(2))
        second = 4 + conversion.CUPS_HDR_LEN + 600 * 800
        struct.pack_into("<I", bad, second + 392, 0)
        path = self._tmp(bytes(bad))
        self.assertEqual(conversion.patch_raster_header(path, True, True), 1)


class HelperTests(unittest.TestCase):
    def test_safe_title(self):
        # 中文被剥掉，只留 ASCII 安全字符
        self.assertEqual(conversion._safe_title("季度报表 v2.1_final.pdf"), "v2.1_final.pdf")
        self.assertEqual(conversion._safe_title(None), "document")
        self.assertEqual(conversion._safe_title("   "), "document")
        self.assertEqual(len(conversion._safe_title("x" * 50)), 20)

    def test_page_box_known_and_fallback(self):
        self.assertEqual(conversion.page_box("A4"), (571, 822))
        self.assertEqual(conversion.page_box("A3"), (818, 1171))
        # 未知纸张走 PAPERS 兜底（PAPERS 里没有 B5 → 按 A4 尺寸减边距）
        w, h = config.PAPERS["A4"]
        self.assertEqual(conversion.page_box("B5"), (w - 24, h - 20))

    def test_to_pdf_passthrough(self):
        fd, path = tempfile.mkstemp(suffix=".pdf")
        os.write(fd, b"%PDF-1.4 test")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        self.assertEqual(conversion.to_pdf(path, tempfile.gettempdir()), path)

    def test_merge_pdfs_single_copy(self):
        fd, src = tempfile.mkstemp(suffix=".pdf")
        os.write(fd, b"%PDF-1.4 src")
        os.close(fd)
        self.addCleanup(os.unlink, src)
        out = os.path.join(tempfile.mkdtemp(), "merged.pdf")
        conversion.merge_pdfs([src], out)
        with open(out, "rb") as f:
            self.assertEqual(f.read(), b"%PDF-1.4 src")


@unittest.skipUnless(Request is not None, "starlette 不在宿主环境（只读文件系统装不上，容器里会跑）")
class MultipartTests(unittest.TestCase):
    """multipart 提取语义：任意带 filename 的 part 算文件、中文文件名不损坏、表单值 .strip()。"""

    @staticmethod
    def _body(fields, files, boundary="b0undary42"):
        chunks = []
        for k, v in fields.items():
            chunks.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                           % (boundary, k, v)).encode())
        for name, (filename, payload) in files.items():
            chunks.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                           "Content-Type: application/octet-stream\r\n\r\n"
                           % (boundary, name, filename)).encode())
            chunks.append(payload)
            chunks.append(b"\r\n")
        chunks.append(("--%s--\r\n" % boundary).encode())
        return b"".join(chunks), "multipart/form-data; boundary=%s" % boundary

    @staticmethod
    def _request(raw, ctype):
        """构造 starlette Request：scope + receive 喂 raw multipart bytes。"""
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/print",
            "headers": [(b"content-type", ctype.encode()),
                        (b"content-length", str(len(raw)).encode())],
            "client": ("127.0.0.1", 12345),
        }

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        return Request(scope, receive)

    def _read(self, fields, files):
        raw, ctype = self._body(fields, files)
        return asyncio.run(read_upload(self._request(raw, ctype)))

    def test_parse_fields_and_files(self):
        fields, files = self._read({"field": "  v  "},
                                  {"a.pdf": ("first.pdf", b"%PDF-1"),
                                   "files": ("second.pdf", b"%PDF-2")})
        self.assertEqual(fields["field"], "v")
        self.assertEqual(files, [("first.pdf", b"%PDF-1"),
                                 ("second.pdf", b"%PDF-2")])

    def test_parse_chinese_filename(self):
        fields, files = self._read({}, {"报表.pdf": ("中文 名称.pdf", b"xyz")})
        self.assertEqual(files[0][0], "中文 名称.pdf")
        self.assertEqual(fields, {})


@unittest.skipUnless(Request is not None, "starlette 不在宿主环境（只读文件系统装不上，容器里会跑）")
class DepsTests(unittest.TestCase):
    """deps 共享 HTTP 依赖：来源 IP 解析与上传预检。"""

    @staticmethod
    def _request(headers=(), client=("10.0.0.9", 5000), body=None):
        scope = {"type": "http", "headers": [(k.encode(), v.encode()) for k, v in headers]}
        if client is not None:
            scope["client"] = client

        async def receive():
            if body is None:
                return {"type": "http.disconnect"}
            return {"type": "http.request", "body": body, "more_body": False}

        return Request(scope, receive)

    def test_client_ip_uses_last_xff_hop(self):
        """取最后一跳（nginx 追加/写入的真实客户端地址），不是客户端可控的首跳。"""
        req = self._request([("x-forwarded-for", "1.2.3.4, 192.168.0.42")])
        self.assertEqual(client_ip(req), "192.168.0.42")

    def test_client_ip_ignores_spoofed_first_hop(self):
        """伪造的 XFF 首跳不能进历史记录；取 nginx 写入的最后一跳内网地址。"""
        req = self._request([("x-forwarded-for", "8.8.8.8, 10.0.0.7")])
        self.assertEqual(client_ip(req), "10.0.0.7")

    def test_client_ip_skips_invalid_entries(self):
        req = self._request([("x-forwarded-for", "unknown, 192.168.1.5")])
        self.assertEqual(client_ip(req), "192.168.1.5")

    def test_client_ip_direct_host(self):
        self.assertEqual(client_ip(self._request()), "10.0.0.9")

    def test_client_ip_unknown_client(self):
        self.assertEqual(client_ip(self._request(client=None)), "-")

    def test_client_ip_non_ip_host_is_dash(self):
        """TestClient / unix socket 这类非地址 host 不能原样写进库（历史里会显示乱码样）。"""
        self.assertEqual(client_ip(self._request(client=("testclient", 50000))), "-")

    def test_read_upload_rejects_oversize(self):
        req = self._request(
            [("content-type", "multipart/form-data; boundary=x"),
             ("content-length", str(config.MAX_UPLOAD + 1))])
        with self.assertRaises(JobError):
            asyncio.run(read_upload(req))

    def test_read_upload_rejects_bad_content_length(self):
        req = self._request(
            [("content-type", "multipart/form-data; boundary=x"),
             ("content-length", "abc")])
        with self.assertRaises(JobError):
            asyncio.run(read_upload(req))

    def test_read_upload_rejects_missing_content_length(self):
        # 缺 Content-Length 必须直接拒绝（否则 chunked 无界体绕过 300MB 上限）
        raw = (b"--x\r\nContent-Disposition: form-data; name=\"k\"\r\n\r\nv\r\n"
               b"--x--\r\n")
        req = self._request(
            [("content-type", "multipart/form-data; boundary=x")], body=raw)
        with self.assertRaises(JobError) as cm:
            asyncio.run(read_upload(req))
        self.assertIn("Content-Length", str(cm.exception))

    def test_read_upload_rejects_chunked_encoding(self):
        """P1-b 回归：chunked 请求无可信总长度，直接拒绝而不是放过体积检查。"""
        req = self._request(
            [("content-type", "multipart/form-data; boundary=x"),
             ("transfer-encoding", "chunked")],
            body=b"--x--\r\n")
        with self.assertRaises(JobError) as cm:
            asyncio.run(read_upload(req))
        self.assertIn("分块上传", str(cm.exception))

    def test_read_upload_rejects_chunked_with_content_length(self):
        # 两个头同时存在时 chunked 优先（RFC 7230），仍必须拒绝
        req = self._request(
            [("content-type", "multipart/form-data; boundary=x"),
             ("transfer-encoding", "Chunked"),
             ("content-length", "10")],
            body=b"--x--\r\n")
        with self.assertRaises(JobError):
            asyncio.run(read_upload(req))

    def test_read_upload_drops_empty_name_field(self):
        # 空 name 的 field part 对齐旧 _parse_multipart 的 elif name: 语义 → 丢弃
        raw = (b"--x\r\nContent-Disposition: form-data; name=\"\"\r\n\r\nv\r\n"
               b"--x\r\nContent-Disposition: form-data; name=\"ok\"\r\n\r\nval\r\n"
               b"--x--\r\n")
        req = self._request(
            [("content-type", "multipart/form-data; boundary=x"),
             ("content-length", str(len(raw)))], body=raw)
        fields, _files = asyncio.run(read_upload(req))
        self.assertNotIn("", fields)
        self.assertEqual(fields["ok"], "val")


class SanitizeMsgTests(unittest.TestCase):
    """规则：整条不含中文、且含 3+ 连续英文字母 → 换成状态默认文案；其余保留。"""

    def test_chinese_kept(self):
        self.assertEqual(jobs.sanitize_msg("error", "发送失败：打印机未响应"), "发送失败：打印机未响应")

    def test_mixed_chinese_english_kept(self):
        # 旧规则（含 3+ 字母就整条换）会把中文错误误伤成「打印机未响应」
        self.assertEqual(jobs.sanitize_msg("error", "文件已损坏或不是有效的 PDF"),
                         "文件已损坏或不是有效的 PDF")
        self.assertEqual(jobs.sanitize_msg("error", "文档转换失败：该文件格式暂不支持或文件已损坏"),
                         "文档转换失败：该文件格式暂不支持或文件已损坏")

    def test_english_replaced_by_status_default(self):
        self.assertEqual(jobs.sanitize_msg("error", "convert failed: source file"),
                         "发送失败：打印机未响应或未就绪")
        self.assertEqual(jobs.sanitize_msg("done", "filter exit 3"), "已打印到打印机")

    def test_empty_uses_default(self):
        # 现状：空消息只映射 done，其余状态落到「处理中…」
        self.assertEqual(jobs.sanitize_msg("done", ""), "已打印到打印机")
        self.assertEqual(jobs.sanitize_msg("pending", ""), "处理中…")
        self.assertEqual(jobs.sanitize_msg("unknown", None), "处理中…")


class RecordStatusTests(unittest.TestCase):
    """记录状态语义：unprinted/done 新文案 + 旧「已发送」读取归一化。"""

    def test_status_text_new_labels(self):
        self.assertEqual(jobs.STATUS_TEXT["unprinted"], "未打印")
        self.assertEqual(jobs.STATUS_TEXT["done"], "已打印")

    def test_sanitize_done_default_uses_new_text(self):
        self.assertIn("已打印", jobs.sanitize_msg("done", None))

    def test_job_view_unprinted_status_text(self):
        view = jobs.job_view({"status": "unprinted", "paper": "A4"})
        self.assertEqual(view["status_text"], "未打印")

    def test_job_view_normalizes_legacy_sent_message(self):
        view = jobs.job_view({"status": "done", "message": "已发送"})
        self.assertEqual(view["message"], "已打印")

    def test_job_view_paper_text_is_paper_only(self):
        view = jobs.job_view({"status": "done", "paper": "A3", "dpi": 300})
        self.assertEqual(view["paper_text"], "A3")


class FmtTsTests(unittest.TestCase):
    def test_uses_local_time(self):
        ts = 1700000000
        self.assertEqual(jobs.fmt_ts(ts),
                         time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)))

    def test_empty(self):
        self.assertEqual(jobs.fmt_ts(0), "")
        self.assertEqual(jobs.fmt_ts(None), "")


class ToPdfTests(unittest.TestCase):
    def test_unconvertible_format_raises_joberror(self):
        # 要让容器里的 LibreOffice 真正失败，输入必须打中「专用过滤器加载失败」：
        # - 纯文本内容的 .docx（含 "garbage"、未知扩展名）→ LO 走纯文本兜底照样转出 PDF
        #   （2026-11-23 实测 `printf garbage > a.docx` 产出 11852 字节 PDF）→ 断言必挂
        # - 0 字节文件 → LO 当空文档转出 PDF → 同样不可用
        # - PK 魔数的伪 .docx：docx(zip) 过滤器激活但解压失败 → "source file could not be loaded"，
        #   无输出产物 → to_pdf 抛中文 JobError ✓；宿主没装 libreoffice → FileNotFoundError 同样 JobError
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "a.docx")
            with open(src, "wb") as f:
                f.write(b"PK\x03\x04not-a-real-zip-at-all")
            with contextlib.redirect_stderr(io.StringIO()):   # 静音预期内的 traceback
                with self.assertRaises(JobError) as cm:
                    conversion.to_pdf(src, td)
            self.assertIn("转换失败", str(cm.exception))

    def test_pdf_passthrough_no_conversion(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "a.pdf")
            with open(src, "wb") as f:
                f.write(b"%PDF-1.4")
            self.assertEqual(conversion.to_pdf(src, td), src)


class ExtensionWhitelistTests(unittest.TestCase):
    """P0-3 回归：非白名单扩展名必须在进转换器之前被拦下（400 中文）。"""

    def test_rejects_non_whitelisted(self):
        for name in ("evil.exe", "archive.zip", "shell.sh", "payload.js"):
            with self.assertRaises(JobError) as cm:
                conversion.check_extension(name)
            self.assertIn("不支持的文件格式", str(cm.exception))

    def test_rejects_missing_extension(self):
        with self.assertRaises(JobError) as cm:
            conversion.check_extension("README")
        self.assertIn("无法识别文件类型", str(cm.exception))

    def test_accepts_whitelisted_and_normalizes_case(self):
        for name in ("a.pdf", "b.PDF", "c.docx", "d.jpg", "e.png", "f.ps"):
            self.assertEqual(conversion.check_extension(name),
                             os.path.splitext(name)[1].lower())

    def test_to_pdf_rejects_before_invoking_converter(self):
        # 关键断言：文件根本不应该被交给 libreoffice/gs。tempdir 里无产物即可。
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "a.zip")
            with open(src, "wb") as f:
                f.write(b"PK\x03\x04")
            with self.assertRaises(JobError) as cm:
                conversion.to_pdf(src, td)
            self.assertIn("不支持的文件格式", str(cm.exception))
            self.assertEqual(os.listdir(td), ["a.zip"])   # 未生成任何 PDF


class BrokenImageTests(unittest.TestCase):
    """P0-2 回归：损坏图片 → 中文 JobError（400），不是未捕获异常 → 500。"""

    @unittest.skipUnless(conversion.HAVE_PIL, "未安装 Pillow")
    def test_corrupt_image_raises_joberror(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "broken.jpg")
            with open(src, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0 not really a jpeg")
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(JobError) as cm:
                    conversion.to_pdf(src, td)
            self.assertIn("图片文件已损坏", str(cm.exception))

    @unittest.skipUnless(conversion.HAVE_PIL, "未安装 Pillow")
    def test_image_pixel_cap_is_installed(self):
        from PIL import Image as _Image
        from app.config import MAX_IMAGE_PIXELS
        self.assertEqual(_Image.MAX_IMAGE_PIXELS, MAX_IMAGE_PIXELS)


class PagesTests(unittest.TestCase):
    def test_parse_valid(self):
        self.assertEqual(conversion.parse_pages("1-4"), (1, 4))
        self.assertEqual(conversion.parse_pages(" 2 - 3 "), (2, 3))
        self.assertIsNone(conversion.parse_pages(""))
        self.assertIsNone(conversion.parse_pages(None))

    def test_parse_invalid(self):
        for bad in ("abc", "5", "4-2", "0-3", "1-4-9", "-1-3", "1.5-2"):
            with self.assertRaises(JobError, msg=bad):
                conversion.parse_pages(bad)

    def test_resolve_without_pages(self):
        self.assertIsNone(conversion.resolve_pages("x.pdf", None, count=10))

    def test_resolve_clamps_last(self):
        self.assertEqual(conversion.resolve_pages("x.pdf", (2, 99), count=5), (2, 5))
        self.assertEqual(conversion.resolve_pages("x.pdf", (3, 5), count=5), (3, 5))

    def test_resolve_rejects_out_of_range(self):
        with self.assertRaises(JobError):
            conversion.resolve_pages("x.pdf", (6, 8), count=5)
        with self.assertRaises(JobError):
            conversion.resolve_pages("x.pdf", (0, 2), count=5)

    def test_build_preview_page_range(self):
        if not (shutil.which("gs") and shutil.which("pdfinfo")):
            self.skipTest("gs/pdfinfo 不在宿主 PATH（容器里会跑）")
        with open(jobs.make_test_pdf(), "rb") as f:      # 2 页文档
            payload = f.read()
        info = build_preview([("t.pdf", payload)],
                             {"paper": "A4", "fit": True, "pages": (2, 5)})
        self.assertEqual(info["pages"], 2)
        self.assertEqual(info["range"], [2, 2])            # 结束页 5 被夹到 2
        self.assertEqual(len(info["images"]), 1)
        self.assertEqual(info["images"][0]["page"], 2)      # 文档页号，不是序号
        mpath = os.path.join(PREVIEW_DIR, info["token"], "meta.json")
        with open(mpath, encoding="utf-8") as f:
            meta = json.load(f)
        self.assertEqual(meta["pages"], [2, 2])
        self.assertEqual(meta["paper"], "A4")
        # 起始页超界 → 中文 JobError
        with self.assertRaises(JobError):
            build_preview([("t.pdf", payload)],
                          {"paper": "A4", "fit": True, "pages": (3, 4)})


class CopiesTests(unittest.TestCase):
    def test_parse_valid(self):
        self.assertEqual(conversion.parse_copies(None), 1)
        self.assertEqual(conversion.parse_copies(""), 1)
        self.assertEqual(conversion.parse_copies(" 5 "), 5)
        self.assertEqual(conversion.parse_copies("99"), 99)

    def test_parse_invalid(self):
        for bad in ("abc", "0", "100", "-2", "1.5", "两份"):
            with self.assertRaises(JobError, msg=bad):
                conversion.parse_copies(bad)


class CleanupTests(unittest.TestCase):
    def test_cleanup_removes_expired_done_jobs(self):
        old_id, keep_id = "deadbeef", "cafebabe"
        old = {"id": old_id, "status": "done",
               "created_ts": time.time() - (config.KEEP_DAYS + 1) * 86400}
        keep = {"id": keep_id, "status": "done", "created_ts": time.time()}
        for job in (old, keep):
            db.save_job(job)                    # 清理器读 SQLite，必须落库
            with jobs._lock:
                jobs._jobs[job["id"]] = job
        os.makedirs(os.path.join(jobs.JOBS_DIR, old_id), exist_ok=True)
        try:
            jobs._cleanup()                     # 加锁执行，不与 worker 抢 _jobs
            with jobs._lock:
                self.assertIn(old_id, jobs._jobs)    # 记录永久保留，只回收文件
                self.assertIn(keep_id, jobs._jobs)
        finally:
            with jobs._lock:
                jobs._jobs.pop(keep_id, None)
                jobs._jobs.pop(old_id, None)
            _delete_db_jobs(old_id, keep_id)

    def test_cleanup_keeps_active_jobs(self):
        jid = "abcdef01"
        with jobs._lock:
            jobs._jobs[jid] = {"id": jid, "status": "printing",
                               "created_ts": time.time() - 8 * 86400}
        try:
            jobs._cleanup()
            with jobs._lock:
                self.assertIn(jid, jobs._jobs)
        finally:
            with jobs._lock:
                jobs._jobs.pop(jid, None)


class DbPaginationTests(unittest.TestCase):
    """存储层分页能力（db.load_all_jobs 的 limit/offset）。"""

    def _seed(self, jid: str, ts: float) -> None:
        db.save_job({"id": jid, "name": jid + ".pdf", "status": "done",
                     "created_ts": ts, "size": 1})
        self.addCleanup(_delete_db_jobs, jid)

    def test_limit_and_offset(self):
        base = time.time()
        ids = ["pg-%d" % i for i in range(4)]
        for i, jid in enumerate(ids):
            self._seed(jid, base + i)
        # 倒序：最新的排最前
        page1 = db.load_all_jobs(limit=2, offset=0)
        page2 = db.load_all_jobs(limit=2, offset=2)
        self.assertEqual([r["id"] for r in page1], ["pg-3", "pg-2"])
        self.assertEqual([r["id"] for r in page2], ["pg-1", "pg-0"])
        # 两页不重叠
        self.assertFalse({r["id"] for r in page1} & {r["id"] for r in page2})

    def test_no_limit_returns_all(self):
        self._seed("pg-all", time.time())
        ids = [r["id"] for r in db.load_all_jobs()]
        self.assertIn("pg-all", ids)


class DbSchemaTests(unittest.TestCase):
    """per_page 落库与老库补列（v2.0.2 时期建的 jobs.db 没有该列）。"""

    def test_per_page_round_trip(self):
        jid = "pp-roundtrip"
        per_page = {"2": {"rotate": 90, "scale": 80, "fit_to_page": False}}
        db.save_job({"id": jid, "name": "pp.pdf", "status": "pending",
                     "created_ts": time.time(), "per_page": per_page})
        self.addCleanup(_delete_db_jobs, jid)
        row = next(r for r in db.load_all_jobs() if r["id"] == jid)
        self.assertEqual(row["per_page"], per_page)

        db.update_job(jid, per_page={"1": {"rotate": 180}})
        row = next(r for r in db.load_all_jobs() if r["id"] == jid)
        self.assertEqual(row["per_page"], {"1": {"rotate": 180}})

        # 清空写成 NULL，读出是空 dict：调用方（渲染层）不需要判 None
        db.update_job(jid, per_page={})
        row = next(r for r in db.load_all_jobs() if r["id"] == jid)
        self.assertEqual(row["per_page"], {})

    def test_missing_per_page_reads_as_empty_dict(self):
        jid = "pp-absent"
        db.save_job({"id": jid, "name": "pp2.pdf", "status": "done",
                     "created_ts": time.time()})
        self.addCleanup(_delete_db_jobs, jid)
        row = next(r for r in db.load_all_jobs() if r["id"] == jid)
        self.assertEqual(row["per_page"], {})

    def test_init_db_adds_missing_columns_to_legacy_db(self):
        """升级路径：老库缺 per_page 时 init_db 补列，且原有数据不丢。"""
        tmp = tempfile.mkdtemp(prefix="taskalfa-legacy-")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "jobs.db")
        legacy = sqlite3.connect(path)
        legacy.execute("""CREATE TABLE jobs (
            id TEXT PRIMARY KEY, name TEXT, size INTEGER DEFAULT 0,
            copies INTEGER DEFAULT 1, duplex TEXT, paper TEXT, dpi INTEGER,
            fit INTEGER, rotate INTEGER, pages TEXT, status TEXT, message TEXT,
            client_ip TEXT, created_ts REAL, finished_ts REAL,
            kpsl_size INTEGER, file TEXT, files TEXT)""")
        legacy.execute("INSERT INTO jobs (id, name, status, created_ts) "
                       "VALUES ('legacy-1', 'old.pdf', 'done', 1.0)")
        legacy.commit()
        legacy.close()

        orig = db.DB_PATH
        db.DB_PATH = path
        try:
            db.init_db()
            conn = db._conn()
            try:
                added = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
            finally:
                conn.close()
            self.assertIn("per_page", added)
            rows = db.load_all_jobs()
            self.assertEqual([r["id"] for r in rows], ["legacy-1"])
            self.assertEqual(rows[0]["per_page"], {})
            # 补列后写入带 per_page 的记录不再报 "no column named per_page"
            db.save_job({"id": "legacy-2", "name": "new.pdf", "status": "pending",
                         "created_ts": 2.0, "per_page": {"1": {"scale": 50}}})
            got = next(r for r in db.load_all_jobs() if r["id"] == "legacy-2")
            self.assertEqual(got["per_page"], {"1": {"scale": 50}})
        finally:
            db.DB_PATH = orig


class ExpiredIdsTests(unittest.TestCase):
    """留存语义：expired_job_ids 只挑过期 id，DB 行永不删除。"""

    def _seed(self, jid: str, status: str, *, created_ts: float | None = None,
              finished_ts: float | None = None) -> None:
        now = time.time()
        job = {
            "id": jid,
            "status": status,
            "created_ts": now if created_ts is None else created_ts,
            "finished_ts": finished_ts,
        }
        db.save_job(job)
        with jobs._lock:
            jobs._jobs[jid] = job
        self.addCleanup(self._remove, jid)

    @staticmethod
    def _remove(jid: str) -> None:
        with jobs._lock:
            jobs._jobs.pop(jid, None)
        _delete_db_jobs(jid)
        shutil.rmtree(os.path.join(jobs.JOBS_DIR, jid), ignore_errors=True)

    def test_expired_job_ids_uses_per_status_timestamp(self):
        old = time.time() - (config.KEEP_DAYS + 1) * 86400
        now = time.time()
        self._seed("exp-done", "done", created_ts=old, finished_ts=old)
        self._seed("exp-error", "error", created_ts=old, finished_ts=old)
        self._seed("exp-unprinted", "unprinted", created_ts=old)
        self._seed("fresh-done", "done", created_ts=old, finished_ts=now)
        self._seed("fresh-unprinted", "unprinted", created_ts=now)
        self._seed("active-pending", "pending", created_ts=old)
        self._seed("active-printing", "printing", created_ts=old)

        ids = db.expired_job_ids()
        self.assertEqual(set(ids), {"exp-done", "exp-error", "exp-unprinted"})

    def test_expired_job_ids_falls_back_to_created_when_finished_missing(self):
        # 终态记录缺 finished_ts 时 COALESCE 回退 created_ts 计龄（历史数据兼容）
        old = time.time() - (config.KEEP_DAYS + 1) * 86400
        self._seed("no-finish", "done", created_ts=old, finished_ts=None)
        self.assertIn("no-finish", db.expired_job_ids())

    def test_expired_job_ids_does_not_delete_rows(self):
        old = time.time() - (config.KEEP_DAYS + 1) * 86400
        self._seed("keep-row", "done", created_ts=old, finished_ts=old)

        self.assertIn("keep-row", db.expired_job_ids())
        self.assertIn("keep-row", [j["id"] for j in db.load_all_jobs()])

    def test_cleanup_recycles_files_but_keeps_record(self):
        old = time.time() - (config.KEEP_DAYS + 1) * 86400
        self._seed("cleanup-row", "done", created_ts=old, finished_ts=old)
        folder = os.path.join(jobs.JOBS_DIR, "cleanup-row")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "job.pdf"), "wb") as f:
            f.write(b"%PDF-1.4\n")

        jobs._cleanup()
        self.assertFalse(os.path.exists(folder))
        self.assertIn("cleanup-row", [j["id"] for j in db.load_all_jobs()])
        with jobs._lock:
            self.assertIn("cleanup-row", jobs._jobs)


class RecordLifecycleTests(unittest.TestCase):
    """预览即建 unprinted 记录、job_id 幂等复用、二次打印守卫。"""

    def setUp(self) -> None:
        self.files = [("batch.pdf", b"%PDF-1.4\npreview job\n")]

    @staticmethod
    def _fields(**overrides: object) -> dict[str, str]:
        fields = {"paper": "A3", "fit": "1", "rotate": "90",
                  "pages": "1-2", "copies": "2", "duplex": "long"}
        fields.update(overrides)
        return fields

    @staticmethod
    def _remove(jid: str) -> None:
        with jobs._lock:
            jobs._jobs.pop(jid, None)
            while jid in jobs._queue:
                jobs._queue.remove(jid)
        _delete_db_jobs(jid)
        shutil.rmtree(os.path.join(jobs.JOBS_DIR, jid), ignore_errors=True)

    def _submit(self, **overrides: object) -> dict:
        view = jobs.submit_preview_job(self._fields(**overrides), self.files,
                                       "10.0.0.1")
        self.addCleanup(self._remove, view["job_id"])
        return view

    def test_submit_preview_job_creates_unprinted_record_and_copies_files(self):
        view = self._submit()
        self.assertEqual(view["status"], "unprinted")
        self.assertEqual(view["status_text"], "未打印")
        self.assertEqual(view["paper"], "A3")
        self.assertEqual(view["name"], "batch.pdf")
        jid = view["job_id"]
        self.assertTrue(os.path.isfile(os.path.join(jobs.JOBS_DIR, jid, "batch.pdf")))
        self.assertIn(jid, [j["id"] for j in db.load_all_jobs()])

    def test_submit_preview_job_reuses_record_on_parameter_change(self):
        v1 = self._submit()
        v2 = self._submit(job_id=v1["job_id"], paper="A4", rotate="0")
        self.assertEqual(v2["job_id"], v1["job_id"])
        self.assertEqual(v2["paper"], "A4")
        self.assertEqual(v2["rotate"], 0)
        ids = [j["id"] for j in jobs.list_jobs() if j["name"] == "batch.pdf"]
        self.assertEqual(ids.count(v1["job_id"]), 1)

    def test_submit_preview_job_creates_new_record_on_signature_change(self):
        v1 = self._submit()
        other = [("other.pdf", b"%PDF-1.4\nanother file entirely")]
        view = jobs.submit_preview_job(self._fields(job_id=v1["job_id"]), other,
                                       "10.0.0.1")
        self.addCleanup(self._remove, view["job_id"])
        self.assertNotEqual(view["job_id"], v1["job_id"])

    def test_submit_print_rejects_finished_or_active_records(self):
        for status in ("done", "pending", "printing"):
            jid = "guard-" + status
            record = {"id": jid, "status": status, "created_ts": time.time()}
            db.save_job(record)
            with jobs._lock:
                jobs._jobs[jid] = record
            self.addCleanup(self._remove, jid)
            with self.assertRaises(JobError, msg=status):
                jobs.submit_print({"job_id": jid}, [("x.pdf", b"%PDF")], "10.0.0.1")

    def test_submit_print_allows_retry_of_error_record(self):
        jid = "guard-error-retry"
        record = {"id": jid, "status": "error", "message": "发送失败",
                  "created_ts": time.time(), "finished_ts": time.time()}
        db.save_job(record)
        with jobs._lock:
            jobs._jobs[jid] = record
        self.addCleanup(self._remove, jid)
        job = jobs.submit_print({"job_id": jid}, [("x.pdf", b"%PDF")], "10.0.0.1")
        self.assertEqual(job["id"], jid)
        self.assertEqual(job["status"], "pending")
        self.assertIsNone(job["finished_ts"])

    def test_submit_print_rejects_unknown_job_id(self):
        with self.assertRaises(JobError):
            jobs.submit_print({"job_id": "not-exist"}, [("x.pdf", b"%PDF")],
                              "10.0.0.1")

    def test_token_print_drops_superseded_preview_upload(self):
        """token 打印后，预览阶段落的原始上传被清理（记录只引用 job.pdf）。"""
        from app.services.preview import PREVIEW_DIR
        v = self._submit()
        workdir = os.path.join(jobs.JOBS_DIR, v["job_id"])
        self.assertTrue(os.path.isfile(os.path.join(workdir, "batch.pdf")))

        token = "cafe1234"
        pdir = os.path.join(PREVIEW_DIR, token)
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "job.pdf"), "wb") as f:
            f.write(b"%PDF-1.4\n")
        with open(os.path.join(pdir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "batch.pdf", "size": len(self.files[0][1])}, f)
        self.addCleanup(shutil.rmtree, pdir, True)

        jobs.submit_print({"job_id": v["job_id"], "token": token}, [], "10.0.0.1")
        self.assertFalse(os.path.exists(os.path.join(workdir, "batch.pdf")))
        self.assertTrue(os.path.isfile(os.path.join(workdir, "job.pdf")))

    def test_submit_print_reuses_unprinted_record(self):
        from app.services.preview import PREVIEW_DIR
        v = self._submit()
        token = "abcd1234"
        pdir = os.path.join(PREVIEW_DIR, token)
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "job.pdf"), "wb") as f:
            f.write(b"%PDF-1.4\n")
        per_page = {"2": {"rotate": 90, "scale": 80, "fit_to_page": False}}
        with open(os.path.join(pdir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"name": "batch.pdf", "size": len(self.files[0][1]),
                       "paper": "A3", "per_page": per_page}, f)
        self.addCleanup(shutil.rmtree, pdir, True)

        job = jobs.submit_print({"job_id": v["job_id"], "token": token}, [],
                                "10.0.0.1")
        self.assertEqual(job["id"], v["job_id"])
        self.assertEqual(job["status"], "pending")
        # 逐页预览设置随打印任务透传，保证所见即所打
        self.assertEqual(job["per_page"], per_page)
        # 一个文件一条记录：预览登记的 unprinted 记录就地流转，打印不另建新记录
        self.assertEqual(
            [j["id"] for j in jobs.list_jobs() if j["name"] == "batch.pdf"],
            [v["job_id"]],
        )
        # 创建时间沿用建档时刻（历史排序不会被“打印时刻”打乱）
        self.assertEqual(job["created_ts"], v["created_ts"])
        # 流转结果已落库：重启后仍是同一条，且不再停留在“未打印”
        row = next(j for j in db.load_all_jobs() if j["id"] == v["job_id"])
        self.assertEqual(row["status"], "pending")
        with jobs._lock:
            self.assertIn(v["job_id"], jobs._queue)


class SkipUnlessTools(unittest.TestCase):
    def test_make_test_pdf(self):
        if not shutil.which("gs"):
            self.skipTest("gs 不在宿主 PATH（容器里会跑）")
        out = jobs.make_test_pdf()
        self.assertTrue(os.path.isfile(out))
        self.assertGreater(os.path.getsize(out), 1000)

    def test_pdf_page_count_two_pages(self):
        if not (shutil.which("gs") and shutil.which("pdfinfo")):
            self.skipTest("gs/pdfinfo 不在宿主 PATH（容器里会跑）")
        self.assertEqual(conversion.pdf_page_count(jobs.make_test_pdf()), 2)

    def test_pdf_page_count_rejects_garbage(self):
        if not shutil.which("pdfinfo"):
            self.skipTest("pdfinfo 不在宿主 PATH（容器里会跑）")
        fd, path = tempfile.mkstemp(suffix=".pdf")
        os.write(fd, b"this is not a pdf at all")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        with self.assertRaises(RuntimeError):
            conversion.pdf_page_count(path)


class MetaForPageTests(unittest.TestCase):
    """per_page 优先级与回退：逐页参数覆盖全局，越界/非法值静默回退全局。"""

    @staticmethod
    def _meta(**overrides: object) -> dict:
        meta: dict = {"rotate": 0, "scale": 100,
                      "per_page": {"2": {"rotate": 90, "scale": 80}}}
        meta.update(overrides)
        return meta

    def test_per_page_overrides_global(self):
        eff = preview.meta_for_page(self._meta(), 2)
        self.assertEqual(eff["rotate"], 90)
        self.assertEqual(eff["scale"], 80)
        self.assertFalse(eff["fit_to_page"])

    def test_missing_page_falls_back_to_global(self):
        eff = preview.meta_for_page(self._meta(fit=True), 1)
        self.assertEqual(eff["rotate"], 0)
        self.assertEqual(eff["scale"], 100)
        self.assertTrue(eff["fit_to_page"])

    def test_out_of_range_page_falls_back_without_error(self):
        eff = preview.meta_for_page(self._meta(), 13)
        self.assertEqual(eff["rotate"], 0)
        self.assertEqual(eff["scale"], 100)

    def test_invalid_per_page_values_fall_back(self):
        meta = self._meta(rotate=180, scale=120,
                          per_page={"1": {"rotate": 45, "scale": -5,
                                          "fit_to_page": True}})
        eff = preview.meta_for_page(meta, 1)
        self.assertEqual(eff["rotate"], 180)
        self.assertEqual(eff["scale"], 120)
        self.assertTrue(eff["fit_to_page"])

    def test_malformed_per_page_ignored(self):
        eff = preview.meta_for_page(self._meta(per_page="bad"), 1)
        self.assertEqual(eff, {"rotate": 0, "scale": 100, "fit_to_page": False})


class ConcatRastersTests(unittest.TestCase):
    """concat_rasters：仅首片保留 4 字节魔数，其余去魔数追加，页数不变。"""

    @staticmethod
    def _unit(page: int) -> bytes:
        """构造一个 1 页 raster 片段（魔数 + 头 + 极小的体，体首字节编码页码）。"""
        hdr = bytearray(conversion.CUPS_HDR_LEN)
        struct.pack_into("<I", hdr, 372, 8)   # width
        struct.pack_into("<I", hdr, 376, 2)   # height
        struct.pack_into("<I", hdr, 392, 4)   # bpl
        return b"RAST" + bytes(hdr) + bytes([page]) * (4 * 2)

    @staticmethod
    def _count_pages(data: bytes) -> int:
        pos, pages = 4, 0
        while pos + conversion.CUPS_HDR_LEN <= len(data):
            bpl = struct.unpack("<I", data[pos + 392:pos + 396])[0]
            height = struct.unpack("<I", data[pos + 376:pos + 380])[0]
            if bpl <= 0 or height <= 0:
                break
            pages += 1
            pos += conversion.CUPS_HDR_LEN + bpl * height
        return pages

    def test_strips_magic_from_all_but_first(self):
        parts = [self._unit(1), self._unit(2), self._unit(3)]
        out = conversion.concat_rasters(parts)
        self.assertEqual(out.count(b"RAST"), 1)
        self.assertEqual(self._count_pages(out), 3)
        # 体里的页码顺序必须与输入一致
        bodies = []
        pos = 4
        while pos + conversion.CUPS_HDR_LEN <= len(out):
            body = pos + conversion.CUPS_HDR_LEN
            bodies.append(out[body])
            pos = body + 4 * 2
        self.assertEqual(bodies, [1, 2, 3])

    def test_empty_and_single(self):
        self.assertEqual(conversion.concat_rasters([]), b"")
        one = self._unit(1)
        self.assertEqual(conversion.concat_rasters([one]), one)


class PerPageRasterTests(unittest.TestCase):
    """per_page 非空时 pdf_to_raster 逐页渲染并按页参数施加变换，再拼成一份栅格。"""

    def test_renders_each_page_with_its_own_transform(self):
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], timeout: float = 600) -> bytes:
            calls.append(list(cmd))
            fp = next(a for a in cmd if a.startswith("-dFirstPage="))
            page = int(fp.split("=", 1)[1])
            unit = ConcatRastersTests._unit(page)
            return unit

        original = conversion._run
        conversion._run = fake_run
        try:
            fd, pdf = tempfile.mkstemp(suffix=".pdf")
            os.close(fd)
            self.addCleanup(os.unlink, pdf)
            fd, raster = tempfile.mkstemp(suffix=".raster")
            os.close(fd)
            self.addCleanup(os.unlink, raster)

            opts = {
                "paper": "A4", "fit": True, "rotate": 0, "scale": 100,
                "pages": (1, 2),
                "per_page": {"1": {"rotate": 0, "scale": 100},
                             "2": {"rotate": 90, "scale": 80}},
            }
            conversion.pdf_to_raster(pdf, raster, opts)

            def first_of(cmd):
                return next(int(a.split("=", 1)[1]) for a in cmd
                            if a.startswith("-dFirstPage="))

            def last_of(cmd):
                return next(int(a.split("=", 1)[1]) for a in cmd
                            if a.startswith("-dLastPage="))

            self.assertEqual(len(calls), 2, "每页各调用一次 gs")
            self.assertEqual([first_of(c) for c in calls], [1, 2])
            self.assertEqual([last_of(c) for c in calls], [1, 2])
            # 第 1 页是单位变换：不应注入 BeginPage 旋转
            self.assertFalse(any("setpagedevice" in a for a in calls[0]))
            # 第 2 页 rotate=90：BeginPage 里应含 90 rotate
            self.assertTrue(any("90 rotate" in a for a in calls[1]))

            with open(raster, "rb") as f:
                out = f.read()
            self.assertEqual(out.count(b"RAST"), 1)
            self.assertEqual(ConcatRastersTests._count_pages(out), 2)
        finally:
            conversion._run = original


class PreviewBatchTests(unittest.TestCase):
    """预览批量渲染：相同参数的连续页合并为一次 gs 调用，输出与逐页渲染一致。"""

    def test_group_runs_uniform(self):
        meta = {"rotate": 0, "scale": 100, "fit_to_page": False, "per_page": {}}
        runs = group_runs(meta, 1, 12)
        self.assertEqual(len(runs), 1)
        self.assertEqual((runs[0][0], runs[0][1]), (1, 12))

    def test_group_runs_splits_overrides(self):
        meta = {"rotate": 0, "scale": 100, "fit_to_page": False,
                "per_page": {"2": {"rotate": 90}, "3": {"rotate": 90},
                             "5": {"scale": 80}}}
        runs = group_runs(meta, 1, 6)
        self.assertEqual([(s, e) for s, e, _ in runs],
                         [(1, 1), (2, 3), (4, 4), (5, 5), (6, 6)])
        self.assertEqual(runs[1][2]["rotate"], 90)
        self.assertEqual(runs[3][2]["scale"], 80)

    def _pdf_payload(self) -> bytes:
        with open(jobs.make_test_pdf(), "rb") as f:      # 2 页文档
            return f.read()

    def test_build_preview_batch_matches_per_page(self):
        """批量路径产物必须与旧逐页路径字节一致（WYSIWYG 不回退）。"""
        if not (shutil.which("gs") and shutil.which("pdfinfo")):
            self.skipTest("gs/pdfinfo 不在宿主 PATH（容器里会跑）")
        payload = self._pdf_payload()
        info = build_preview([("t.pdf", payload)], {"paper": "A4", "fit": True})
        pdir = os.path.join(PREVIEW_DIR, info["token"])
        with tempfile.TemporaryDirectory() as td:
            for page in (1, 2):
                ref = os.path.join(td, "ref%d.png" % page)
                render_preview_page(os.path.join(pdir, "job.pdf"), ref, page,
                                    "A4", True, 0, 100)
                with open(ref, "rb") as f1, \
                        open(os.path.join(pdir, "p%d.png" % page), "rb") as f2:
                    self.assertEqual(f1.read(), f2.read(), "第 %d 页批量与逐页不一致" % page)

    def test_build_preview_batch_run_start_gt_1(self):
        """pages=(2,3) 时批量段 run_start=2：%d 按输出序编号，改名必须对齐绝对页号。

        gs 若改成按文档页编号，这里会缺文件报中文 400（而不是裸 500）；
        旧测试全部从第 1 页起批，盖不住这个分支。
        """
        payload = self._three_page_pdf()
        info = build_preview([("t.pdf", payload)],
                             {"paper": "A4", "fit": True, "pages": (2, 3)})
        self.assertEqual(info["range"], [2, 3])
        pdir = os.path.join(PREVIEW_DIR, info["token"])
        self.assertEqual(sorted(n for n in os.listdir(pdir) if n.endswith(".png")),
                         ["p2.png", "p3.png"])
        with tempfile.TemporaryDirectory() as td:
            for page in (2, 3):
                ref = os.path.join(td, "ref%d.png" % page)
                render_preview_page(os.path.join(pdir, "job.pdf"), ref, page,
                                    "A4", True, 0, 100)
                with open(ref, "rb") as f1, \
                        open(os.path.join(pdir, "p%d.png" % page), "rb") as f2:
                    self.assertEqual(f1.read(), f2.read(),
                                     "第 %d 页批量与逐页不一致" % page)

    def _three_page_pdf(self) -> bytes:
        if not shutil.which("gs"):
            self.skipTest("gs 不在宿主 PATH（容器里会跑）")
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            ps = os.path.join(td, "t.ps")
            with open(ps, "w") as f:
                for i in (1, 2, 3):
                    f.write("/Helvetica 20 selectfont 72 700 moveto (Page %d) show showpage\n" % i)
            out = os.path.join(td, "t.pdf")
            subprocess.run(["gs", "-q", "-sDEVICE=pdfwrite", "-o", out, ps],
                           check=True)
            with open(out, "rb") as f:
                return f.read()

    def test_build_preview_per_page_override_batches(self):
        """第 2 页单独旋转：分段渲染后两页都存在，且旋转页与不旋转时不同。"""
        if not (shutil.which("gs") and shutil.which("pdfinfo")):
            self.skipTest("gs/pdfinfo 不在宿主 PATH（容器里会跑）")
        payload = self._pdf_payload()
        plain = build_preview([("t.pdf", payload)], {"paper": "A4", "fit": True})
        rot = build_preview([("t.pdf", payload)], {"paper": "A4", "fit": True},
                            per_page={"2": {"rotate": 90}})
        rdir = os.path.join(PREVIEW_DIR, rot["token"])
        for name in ("p1.png", "p2.png"):
            self.assertTrue(os.path.isfile(os.path.join(rdir, name)))
        # 临时批量产物必须已改名清干净（只剩 p<页码>.png）
        self.assertEqual(sorted(n for n in os.listdir(rdir) if n.endswith(".png")),
                         ["p1.png", "p2.png"])
        def digest(path):
            import hashlib
            with open(path, "rb") as f:
                return hashlib.md5(f.read()).hexdigest()
        pdir = os.path.join(PREVIEW_DIR, plain["token"])
        self.assertEqual(digest(os.path.join(pdir, "p1.png")),
                         digest(os.path.join(rdir, "p1.png")), "未覆盖页应不受影响")
        self.assertNotEqual(digest(os.path.join(pdir, "p2.png")),
                            digest(os.path.join(rdir, "p2.png")), "旋转页应与原页不同")


def _png_stub(page: int, width: int = 90, height: int = 128) -> bytes:
    """伪造一份带合法 PNG 头的字节：足以让 _png_size 读出宽高，体积很小。"""
    return (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\r" + b"IHDR"
            + struct.pack(">II", width, height) + ("p%d" % page).encode())


class _FakeGs:
    """把 ghostscript 换成「按 -dFirstPage/-dLastPage 写出假 PNG」的假进程。

    预览渲染是「起进程 → 读输出文件」，真 gs 在宿主上未必存在；这里只关心
    「哪几页被重画、产物落在哪儿、meta 怎么变」，不关心像素内容。
    """

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self._original = conversion._run

    def __enter__(self) -> "_FakeGs":
        conversion._run = self._run
        return self

    def __exit__(self, *_exc: object) -> None:
        conversion._run = self._original

    @staticmethod
    def pages_of(cmd: list[str]) -> tuple[int, int]:
        def value(flag: str) -> int:
            return int(next(a for a in cmd if a.startswith(flag)).split("=", 1)[1])
        return value("-dFirstPage="), value("-dLastPage=")

    def _run(self, cmd: list[str], timeout: float = 600) -> bytes:
        self.calls.append(list(cmd))
        out = next(a for a in cmd if a.startswith("-sOutputFile=")).split("=", 1)[1]
        first, last = self.pages_of(cmd)
        for offset, page in enumerate(range(first, last + 1), start=1):
            path = out % offset if "%d" in out else out
            with open(path, "wb") as f:
                f.write(_png_stub(page))
        return b""


def _page_span(cmd: list[str]) -> tuple[int, int]:
    """从 gs 命令里取 (首, 末+1)，方便把调用展开成页号序列。"""
    def value(flag: str) -> int:
        return int(next(a for a in cmd if a.startswith(flag)).split("=", 1)[1])
    return value("-dFirstPage="), value("-dLastPage=") + 1


def _fake_preview(token: str, count: int = 3, **meta_extra: object) -> str:
    """建一个「已渲染完成」的预览目录（job.pdf + meta.json + p1..pN.png）。"""
    directory = os.path.join(preview.PREVIEW_DIR, token)
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, "job.pdf"), "wb") as f:
        f.write(b"%PDF-1.4 fake")
    for page in range(1, count + 1):
        with open(os.path.join(directory, "p%d.png" % page), "wb") as f:
            f.write(_png_stub(page))
    meta = {"name": "假预览.pdf", "size": 12, "created": time.time(),
            "paper": "A4", "fit": True, "fit_to_page": True,
            "rotate": 0, "scale": 100, "pages": None, "per_page": {},
            "count": count, "rev": 1}
    meta.update(meta_extra)
    with open(os.path.join(directory, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    return directory


class PreviewSettingsTests(unittest.TestCase):
    """就地重渲染（不重传文件）：只重画 effective 参数变了的页。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_dir = preview.PREVIEW_DIR
        preview.PREVIEW_DIR = self.tmp.name
        self.addCleanup(setattr, preview, "PREVIEW_DIR", self._orig_dir)

    def test_merge_settings_normalizes_and_ignores_invalid(self):
        meta = {"paper": "A4", "fit": True, "fit_to_page": True,
                "rotate": 0, "scale": 100, "pages": None, "per_page": {}}
        merged = preview.merge_settings(meta, {
            "paper": "B5",            # 未知纸张：忽略
            "fit_to_page": False,
            "rotate": 45,             # 非法角度：忽略
            "scale": -5,              # 非法缩放：忽略
            "pages": "2-3",
            "per_page": {"1": {"rotate": 90}, "x": {"rotate": 90},
                         "2": {"rotate": 33}},
        })
        self.assertEqual(merged["paper"], "A4")
        self.assertFalse(merged["fit"])
        self.assertFalse(merged["fit_to_page"])
        self.assertEqual(merged["rotate"], 0)
        self.assertEqual(merged["scale"], 100)
        self.assertEqual(merged["pages"], [2, 3])
        self.assertEqual(merged["per_page"], {"1": {"rotate": 90}})

    def test_coerce_range_forms(self):
        self.assertIsNone(preview.coerce_range(""))
        self.assertIsNone(preview.coerce_range(None))
        self.assertEqual(preview.coerce_range("1-4"), [1, 4])
        self.assertEqual(preview.coerce_range([2, 3]), [2, 3])
        # 非法范围一律 400：静默归一成「全部页」会让用户拼错页码时预览突然变全文
        for bad in ("1-2-3", [3, 2], [0, 2], 5, True, {"a": 1}):
            with self.assertRaises(JobError, msg=repr(bad)):
                preview.coerce_range(bad)

    def test_group_pages_merges_only_adjacent_equal(self):
        meta = {"rotate": 0, "scale": 100, "fit_to_page": False,
                "per_page": {"2": {"rotate": 90}, "3": {"rotate": 90}}}
        runs = preview.group_pages(meta, [5, 1, 2, 3, 9])
        self.assertEqual([(s, e) for s, e, _ in runs], [(1, 1), (2, 3), (5, 5), (9, 9)])
        self.assertEqual(runs[1][2]["rotate"], 90)

    def test_split_for_parallel_short_doc_is_single_run(self):
        """3 页以内不切：多起一个 gs 进程的解析开销比并行收益更大。"""
        runs = [(1, 3, {"rotate": 0, "scale": 100, "fit_to_page": False})]
        self.assertEqual(preview._split_for_parallel(runs), runs)

    def test_split_for_parallel_covers_every_page_once(self):
        runs = [(1, 12, {"rotate": 0, "scale": 100, "fit_to_page": False})]
        chunks = preview._split_for_parallel(runs)
        self.assertGreater(len(chunks), 1)
        self.assertEqual([p for s, e, _ in chunks for p in range(s, e + 1)],
                         list(range(1, 13)))

    def test_apply_settings_rerenders_only_changed_page(self):
        token = "a1b2c3d4e5f60718"
        directory = _fake_preview(token, count=3)
        with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
            before = preview.preview_payload(token, json.load(f))
        urls_before = {i["page"]: i["url"] for i in before["images"]}
        with _FakeGs() as gs:
            info = preview.apply_settings(token, {
                "rotate": 0, "scale": 100, "fit_to_page": True,
                "per_page": {"2": {"rotate": 90}},
            })
        self.assertEqual(len(gs.calls), 1, "只有第 2 页需要重画")
        self.assertEqual(_FakeGs.pages_of(gs.calls[0]), (2, 2))
        self.assertEqual(info["rev"], 2)
        self.assertEqual([i["page"] for i in info["images"]], [1, 2, 3])
        urls_after = {i["page"]: i["url"] for i in info["images"]}
        # 逐页版本号：没重画的页 URL 不变（浏览器不会为它们重新发请求），
        # 重画的页 URL 必须变（否则 no-store 下浏览器会一直显示旧图）。
        self.assertEqual(urls_after[1], urls_before[1])
        self.assertEqual(urls_after[3], urls_before[3])
        self.assertNotEqual(urls_after[2], urls_before[2])
        with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
            stored = json.load(f)
        self.assertEqual(stored["rev"], 2)
        self.assertEqual(stored["per_page"], {"2": {"rotate": 90}})
        # 未改动的页不应被重写（内容仍是假 PNG 的 p1 标记）
        with open(os.path.join(directory, "p1.png"), "rb") as f:
            self.assertTrue(f.read().endswith(b"p1"))

    def test_apply_settings_noop_still_bumps_rev_without_rendering(self):
        token = "a1b2c3d4e5f60719"
        _fake_preview(token, count=2)
        with _FakeGs() as gs:
            info = preview.apply_settings(token, {"rotate": 0, "scale": 100})
        self.assertEqual(gs.calls, [], "设置未变化时不该起 gs")
        self.assertEqual(info["rev"], 2)

    def test_apply_settings_renders_missing_image(self):
        """缺图（历史预览/中途失败）必须补画，不能把 404 图当正常返回。"""
        token = "a1b2c3d4e5f6071a"
        directory = _fake_preview(token, count=2)
        os.unlink(os.path.join(directory, "p2.png"))
        with _FakeGs() as gs:
            preview.apply_settings(token, {"scale": 100})
        self.assertEqual(_FakeGs.pages_of(gs.calls[0]), (2, 2))
        self.assertTrue(os.path.isfile(os.path.join(directory, "p2.png")))

    def test_apply_settings_range_change_rerenders_range(self):
        token = "a1b2c3d4e5f6071b"
        _fake_preview(token, count=4)
        with _FakeGs() as gs:
            info = preview.apply_settings(token, {"pages": "2-3"})
        self.assertEqual([i["page"] for i in info["images"]], [2, 3])
        self.assertEqual(info["range"], [2, 3])
        self.assertEqual(sorted(_FakeGs.pages_of(c) for c in gs.calls), [(2, 3)])

    def test_apply_settings_rejects_start_page_beyond_document(self):
        token = "a1b2c3d4e5f6071f"
        _fake_preview(token, count=3)
        with self.assertRaises(JobError):
            preview.apply_settings(token, {"pages": "9-10"})

    def test_render_parallel_path_produces_all_pages(self):
        """并行切段（>=4 页）必须把每一页都落到 p<页>.png，且不留临时文件。

        纯函数用例只验证「切了」，这里跑真实的多线程分支。
        """
        token = "a1b2c3d4e5f60720"
        directory = _fake_preview(token, count=12)
        with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f)
        with _FakeGs() as gs:
            preview.render_preview_pages(os.path.join(directory, "job.pdf"), directory,
                                         1, 12, "A4", meta)
        self.assertGreater(len(gs.calls), 1, "12 页应切成多段并行")
        files = sorted(n for n in os.listdir(directory) if n.endswith(".png"))
        self.assertEqual(files, sorted("p%d.png" % n for n in range(1, 13)))
        self.assertEqual([n for n in os.listdir(directory) if n.startswith("b")], [],
                         "临时文件必须清理干净")
        # 每页只被渲染一次（分段之间不重叠、不遗漏）
        rendered = [p for cmd in gs.calls for p in range(*_page_span(cmd))]
        self.assertEqual(sorted(rendered), list(range(1, 13)))

    def test_render_failure_propagates_and_cleans_temp_files(self):
        """某一段渲染失败：异常原样上抛，且不留 b*.png 半成品。"""
        token = "a1b2c3d4e5f60721"
        directory = _fake_preview(token, count=12)
        with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f)

        class _Boom(_FakeGs):
            def _run(self, cmd: list[str], timeout: float = 600) -> bytes:
                first, _last = self.pages_of(cmd)
                if first == 10:            # 让最后一段失败
                    self.calls.append(list(cmd))
                    with open(next(a for a in cmd
                                   if a.startswith("-sOutputFile=")).split("=", 1)[1]
                              .replace("%d", "1"), "wb") as f:
                        f.write(b"partial")
                    raise RuntimeError("gs 崩了")
                return super()._run(cmd, timeout)

        with _Boom():
            with self.assertRaises(RuntimeError):
                preview.render_preview_pages(os.path.join(directory, "job.pdf"),
                                             directory, 1, 12, "A4", meta)
        self.assertEqual([n for n in os.listdir(directory) if n.startswith("b")], [],
                         "失败段的临时文件必须清理")

    def test_apply_settings_rejects_non_string_pages(self):
        """非字符串/数组的 pages 必须 400，而不是渲染完再 500 或静默当全部页。"""
        token = "a1b2c3d4e5f60722"
        _fake_preview(token, count=3)
        for bad in ([2, 1], 5, True):
            with self.assertRaises(JobError, msg=repr(bad)):
                preview.apply_settings(token, {"pages": bad})

    def test_apply_settings_expired_preview(self):
        from app.errors import PreviewExpired
        with self.assertRaises(PreviewExpired):
            preview.apply_settings("deadbeefdeadbeef", {"rotate": 90})

    def test_apply_settings_rejects_corrupt_meta(self):
        from app.errors import PreviewExpired
        token = "a1b2c3d4e5f6071c"
        directory = _fake_preview(token, count=1)
        with open(os.path.join(directory, "meta.json"), "w") as f:
            f.write("not json")
        with self.assertRaises(PreviewExpired):
            preview.apply_settings(token, {"rotate": 90})

    def test_apply_settings_keeps_fit_fields_in_sync(self):
        token = "a1b2c3d4e5f6071d"
        directory = _fake_preview(token, count=1)
        with _FakeGs():
            preview.apply_settings(token, {"fit_to_page": False})
        with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
            stored = json.load(f)
        self.assertFalse(stored["fit"])
        self.assertFalse(stored["fit_to_page"])

    def test_preview_payload_marks_truncation(self):
        token = "a1b2c3d4e5f6071e"
        directory = _fake_preview(token, count=20, pages=[1, 20])
        with open(os.path.join(directory, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f)
        payload = preview.preview_payload(token, meta)
        self.assertEqual(payload["rendered"], 12)
        self.assertTrue(payload["truncated"])
        self.assertEqual([i["page"] for i in payload["images"]], list(range(1, 13)))


class PreviewSettingsRecordTests(unittest.TestCase):
    """就地重渲染后同步记录：只改未打印/出错的记录，已流转的不碰。"""

    def test_update_preview_record_only_touches_unprinted(self):
        jid = "prev" + uuid.uuid4().hex[:6]
        self.addCleanup(_delete_db_jobs, jid)
        with jobs._lock:
            jobs._jobs[jid] = {"id": jid, "name": "a.pdf", "size": 1,
                               "status": "unprinted", "paper": "A4",
                               "fit": True, "rotate": 0, "pages": None,
                               "per_page": None, "copies": 1, "duplex": "off"}
        jobs.update_preview_record(jid, {"paper": "A3", "rotate": 90,
                                         "per_page": {"1": {"rotate": 90}},
                                         "status": "done"})
        with jobs._lock:
            job = jobs._jobs[jid]
            self.assertEqual(job["paper"], "A3")
            self.assertEqual(job["rotate"], 90)
            self.assertEqual(job["per_page"], {"1": {"rotate": 90}})
            self.assertEqual(job["status"], "unprinted", "状态不可被设置接口改写")
            job["status"] = "done"
        jobs.update_preview_record(jid, {"paper": "A5"})
        with jobs._lock:
            self.assertEqual(jobs._jobs[jid]["paper"], "A3", "已完成的记录不参与同步")


class PrewarmTests(unittest.TestCase):
    """LibreOffice 预热：幂等、无 LO 环境直接返回、失败不抛异常。"""

    def test_prewarm_is_idempotent_and_safe(self):
        """预热只真转一次：第二次调用必须不再发起 LO 转换（计数断言，非同义反复）。"""
        calls = []
        original_run = conversion._run
        original_flag = conversion._prewarmed

        def fake_run(cmd, timeout=600):
            calls.append(cmd)
            return b""

        conversion._run = fake_run
        conversion._prewarmed = False
        try:
            conversion.prewarm_libreoffice()
            conversion.prewarm_libreoffice()
        finally:
            conversion._run = original_run
            conversion._prewarmed = original_flag
        if shutil.which("libreoffice"):
            self.assertEqual(len(calls), 1, "预热应且仅应转换一次")
            self.assertIn("libreoffice", calls[0][0])
        else:
            self.assertEqual(calls, [], "无 LO 环境不应发起任何转换")


class FontsConfTests(unittest.TestCase):
    """公文字体目录与 fontconfig 别名文件的静态检查（不依赖容器环境）。"""

    FONTS_DIR = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "fonts")

    def test_conf_is_wellformed_and_has_key_aliases(self):
        import xml.etree.ElementTree as ET
        root = ET.parse(os.path.join(self.FONTS_DIR, "69-ziti.conf")).getroot()
        # 按 <alias> 元素断言「源名 → prefer 目标」配对，而不是全文子串
        # （子串断言会被注释/无关 alias 骗过）
        pairs = set()
        for alias in root.findall("alias"):
            src = alias.findtext("family")
            for pref in alias.findall("prefer/family"):
                pairs.add((src, pref.text))
        for pair in (("SimSun", "Noto Serif CJK SC"), ("宋体", "Noto Serif CJK SC"),
                     ("SimHei", "FZHei-B01"), ("KaiTi", "KaiTi_GB2312"),
                     ("FangSong", "FangSong_GB2312"),
                     ("Microsoft YaHei", "Noto Sans CJK SC")):
            self.assertIn(pair, pairs)

    def test_font_files_are_trueType(self):
        names = sorted(os.listdir(self.FONTS_DIR))
        ttf = [n for n in names if n.endswith(".ttf")]
        self.assertGreaterEqual(len(ttf), 11, "公文字体数量不应减少")
        # 目录里只允许 .ttf / 69-ziti.conf / README.md：Dockerfile 是整目录 COPY，
        # 混进 .otf/.TTF 以外的东西会被静默装进镜像
        self.assertEqual(sorted(set(names) - set(ttf)),
                         ["69-ziti.conf", "README.md"])
        for name in ttf:
            with open(os.path.join(self.FONTS_DIR, name), "rb") as f:
                magic = f.read(4)
            self.assertIn(magic, (b"\x00\x01\x00\x00", b"true", b"OTTO", b"ttcf"),
                          "%s 不是合法的 TrueType/OpenType 文件" % name)

    def test_dockerfile_installs_fonts(self):
        """防止后续改动丢了字体安装步骤（镜像里没字体 = 静默回退替换字体）。"""
        root = os.path.dirname(self.FONTS_DIR)
        with open(os.path.join(root, "Dockerfile"), encoding="utf-8") as f:
            dockerfile = f.read()
        self.assertIn("COPY fonts/ /usr/share/fonts/ziti/", dockerfile)
        self.assertIn("/etc/fonts/conf.d/69-ziti.conf", dockerfile)
        self.assertIn("fc-cache", dockerfile)
        self.assertIn("google-noto-serif-cjk-fonts", dockerfile)


class OoxmlPrepareTests(unittest.TestCase):
    """页眉/页脚 mso-fit-shape-to-text 预处理（LibreOffice 布局死循环的规避）。

    背景：Word 用 VML 文本框做页脚页码时会带这条私有属性，LibreOffice 把文本框
    自动增高算进页脚高度，形成「排版→页脚变高→重排→页数变」的循环。实测一份
    26 页交接表：原文件 58.2s 且**只输出 10 页**（内容被丢），摘掉后可 1.2s 输完
    26 页。这里护住「只摘该属性、只动页眉页脚、其它字节不动」三条不变量。
    """

    FOOTER = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
              b'<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
              b' xmlns:v="urn:schemas-microsoft-com:vml">'
              b'<w:p><w:r><w:pict><v:shape id="s1"'
              b' style="position:absolute;height:144pt;width:144pt;'
              b'mso-position-horizontal:center;mso-fit-shape-to-text:t;z-index:1;">'
              b'<v:textbox><w:txbxContent><w:p><w:r><w:t>PAGE</w:t></w:r></w:p>'
              b'</w:txbxContent></v:textbox></v:shape></w:pict></w:r></w:p></w:ftr>')

    HEADER = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
              b'<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
              b'<w:p><w:r><w:t>HEAD</w:t></w:r></w:p></w:hdr>')

    DOCUMENT = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                b'<w:body><w:p><w:r><w:rPr><w:rFonts w:ascii="\xe5\xae\x8b\xe4\xbd\x93"/></w:rPr>'
                b'<w:t>BODY</w:t></w:r></w:p></w:body></w:document>')

    # 不含目标属性的页脚：用于断言「正文里的同名属性不触发预处理」
    PLAIN_FOOTER = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                    b'<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                    b'<w:p><w:r><w:t>PLAIN</w:t></w:r></w:p></w:ftr>')

    def _docx(self, path, footer=FOOTER, document=DOCUMENT):
        """造一个最小 docx（只有 document/header/footer 三个部件）。"""
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("word/document.xml", document)
            z.writestr("word/header1.xml", self.HEADER)
            z.writestr("word/footer1.xml", footer)
        return path

    def test_strip_fit_shape_removes_only_target_attr(self):
        css = "position:absolute;mso-fit-shape-to-text:t;height:144pt;width:144pt;"
        new, hit = ooxml.strip_fit_shape(css)
        self.assertTrue(hit)
        self.assertNotIn("mso-fit-shape-to-text", new)
        # 其余属性与顺序必须原样保留（不能重排/加空白）
        self.assertEqual(new, "position:absolute;height:144pt;width:144pt;")

    def test_strip_fit_shape_without_semicolon_and_noop(self):
        # 属性落在样式末尾、没有结尾分号时也要摘干净
        new, hit = ooxml.strip_fit_shape("height:144pt;mso-fit-shape-to-text:t")
        self.assertTrue(hit)
        self.assertEqual(new, "height:144pt;")
        same, hit2 = ooxml.strip_fit_shape("height:144pt;width:144pt;")
        self.assertFalse(hit2)
        self.assertEqual(same, "height:144pt;width:144pt;")

    def test_prepare_returns_original_when_no_attr(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = self._docx(os.path.join(tmp, "plain.docx"), footer=self.PLAIN_FOOTER)
            use, tmpdir = ooxml.prepare(plain)
            self.assertEqual(use, plain, "无需预处理时必须原样返回，不复制文件")
            self.assertIsNone(tmpdir)

    def test_prepare_strips_footer_and_keeps_other_parts_bytewise(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = self._docx(os.path.join(tmp, "in.docx"))
            use, tmpdir = ooxml.prepare(src)
            self.assertIsNotNone(tmpdir, "含该属性时必须产出预处理副本")
            try:
                self.assertEqual(os.path.basename(use), "conv.docx",
                                 "基名必须是 conv*：LibreOffice 用它生成 conv.pdf")
                with zipfile.ZipFile(use) as zout, zipfile.ZipFile(src) as zin:
                    self.assertNotIn("mso-fit-shape-to-text",
                                     zout.read("word/footer1.xml").decode())
                    self.assertIn("mso-position-horizontal:center",
                                  zout.read("word/footer1.xml").decode(),
                                  "只摘目标属性，其余样式不能一起丢")
                    for name in ("word/document.xml", "word/header1.xml",
                                 "[Content_Types].xml"):
                        self.assertEqual(zout.read(name), zin.read(name),
                                         "%s 必须逐字节不变" % name)
            finally:
                shutil.rmtree(tmpdir, ignore_errors=True)

    def test_prepare_never_touches_document_body(self):
        """正文里的同名属性会真改版式（文字溢出/裁切），绝不能动。"""
        body = self.DOCUMENT.replace(
            b'<w:rPr>', b'<w:rPr><w:sz w:val="21"/>', 1)
        with tempfile.TemporaryDirectory() as tmp:
            src = self._docx(os.path.join(tmp, "body.docx"), document=body)
            # 正文里塞一条同属性，页脚里没有 → 不得产出副本
            body2 = body.replace(b"BODY", b'BODY<a style="mso-fit-shape-to-text:t;"/>')
            src2 = self._docx(os.path.join(tmp, "body2.docx"), document=body2,
                              footer=self.PLAIN_FOOTER)
            use, tmpdir = ooxml.prepare(src2)
            self.assertEqual(use, src2, "正文中的该属性不触发预处理")
            self.assertIsNone(tmpdir)

    def test_prepare_survives_broken_or_foreign_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 扩展名是 .docx 但内容不是 zip：按原文件走，不能抛
            broken = os.path.join(tmp, "broken.docx")
            with open(broken, "wb") as f:
                f.write(b"not a zip at all")
            self.assertEqual(ooxml.prepare(broken), (broken, None))
            # 二进制 .doc 不在预处理范围
            legacy = os.path.join(tmp, "old.doc")
            with open(legacy, "wb") as f:
                f.write(b"\xd0\xcf\x11\xe0binary")
            self.assertEqual(ooxml.prepare(legacy), (legacy, None))

    def test_prepare_truncated_zip_degrades(self):
        """半个 zip（上传中断/损坏）也要降级成原文件直转，而不是 500。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = self._docx(os.path.join(tmp, "full.docx"))
            cut = os.path.join(tmp, "cut.docx")
            with open(src, "rb") as f:
                data = f.read()
            with open(cut, "wb") as f:
                f.write(data[:len(data) // 3])
            use, tmpdir = ooxml.prepare(cut)
            self.assertIsNone(tmpdir)
            self.assertEqual(use, cut)

    def test_to_pdf_uses_preprocessed_copy(self):
        """to_pdf 必须把预处理副本交给 LibreOffice（回归：别绕开 ooxml.prepare）。"""
        seen = []
        original_run = conversion._run
        original_fetch = conversion.cache_fetch
        original_store = conversion.cache_store

        def fake_run(cmd, timeout=600):
            seen.append(cmd)
            # 模拟 LibreOffice 产出 conv.pdf
            outdir = cmd[cmd.index("--outdir") + 1]
            src = cmd[-1]
            with open(os.path.join(outdir, "conv.pdf"), "wb") as f:
                f.write(b"%PDF-1.4 fake " + src.encode())
            return b""

        conversion._run = fake_run
        conversion.cache_fetch = lambda key, dest: False   # 走真实转换分支
        conversion.cache_store = lambda key, pdf: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                src = self._docx(os.path.join(tmp, "in.docx"))
                pdf = conversion.to_pdf(src, tmp)
                self.assertTrue(os.path.isfile(pdf))
        finally:
            conversion._run = original_run
            conversion.cache_fetch = original_fetch
            conversion.cache_store = original_store
        self.assertEqual(len(seen), 1)
        given = seen[0][-1]
        self.assertNotEqual(given, src, "交给了 LO 原始文件说明预处理没生效")
        self.assertEqual(os.path.basename(given), "conv.docx")


class ConvCacheTests(unittest.TestCase):
    """转换缓存：同一份文件重复转换不再进 LibreOffice。"""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="convcache-")
        self._old_dir = conversion.CONV_CACHE_DIR
        conversion.CONV_CACHE_DIR = os.path.join(self._tmp, "cache")

    def tearDown(self):
        conversion.CONV_CACHE_DIR = self._old_dir
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _file(self, name, payload):
        path = os.path.join(self._tmp, name)
        with open(path, "wb") as f:
            f.write(payload)
        return path

    def test_key_depends_on_content_and_schema(self):
        a = self._file("a.docx", b"same")
        b = self._file("b.docx", b"same")
        c = self._file("c.docx", b"other")
        self.assertEqual(conversion.conv_cache_key(a), conversion.conv_cache_key(b),
                         "键只看内容，不看文件名")
        self.assertNotEqual(conversion.conv_cache_key(a), conversion.conv_cache_key(c))
        before = conversion.conv_cache_key(a)
        old = conversion.CONV_CACHE_SCHEMA
        conversion.CONV_CACHE_SCHEMA = old + 1
        try:
            self.assertNotEqual(conversion.conv_cache_key(a), before,
                                "schema 升级必须让旧产物失效")
        finally:
            conversion.CONV_CACHE_SCHEMA = old

    def test_fetch_miss_then_hit_roundtrip(self):
        key = "abc123-%d-test" % conversion.CONV_CACHE_SCHEMA
        dest = os.path.join(self._tmp, "conv.pdf")
        self.assertFalse(conversion.cache_fetch(key, dest), "空缓存必须未命中")
        src = self._file("out.pdf", b"%PDF-1.4 payload")
        conversion.cache_store(key, src)
        self.assertTrue(conversion.cache_fetch(key, dest))
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"%PDF-1.4 payload")

    def test_oversized_product_is_not_cached(self):
        old = conversion.CONV_CACHE_MAX_BYTES
        conversion.CONV_CACHE_MAX_BYTES = 8
        try:
            src = self._file("big.pdf", b"%PDF-1.4 way too big")
            conversion.cache_store("big-1-x", src)
            self.assertFalse(os.path.exists(conversion._cache_path("big-1-x")),
                             "超限产物不入缓存（占盘无收益）")
        finally:
            conversion.CONV_CACHE_MAX_BYTES = old

    def test_purge_drops_stale_entries_only(self):
        fresh = self._file("f.pdf", b"%PDF-1.4 fresh")
        stale = self._file("s.pdf", b"%PDF-1.4 stale")
        conversion.cache_store("fresh-1-x", fresh)
        conversion.cache_store("stale-1-x", stale)
        old_time = time.time() - 40 * 86400
        os.utime(conversion._cache_path("stale-1-x"), (old_time, old_time))
        conversion.purge_conv_cache(30)
        self.assertTrue(os.path.isfile(conversion._cache_path("fresh-1-x")))
        self.assertFalse(os.path.isfile(conversion._cache_path("stale-1-x")))

    def test_purge_tolerates_missing_dir(self):
        conversion.CONV_CACHE_DIR = os.path.join(self._tmp, "nope")
        conversion.purge_conv_cache(30)   # 不得抛错


if __name__ == "__main__":
    unittest.main()

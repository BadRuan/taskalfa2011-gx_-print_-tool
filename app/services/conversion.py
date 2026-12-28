# -*- coding: utf-8 -*-
"""文档转换服务（从 app/server.py 平移）：转 PDF、光栅化、KPSL 打包、页码/份数解析。"""
import hashlib
import logging
import math
import mmap
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zipfile
from typing import Any

try:
    from PIL import Image, ImageOps, ImageSequence
    HAVE_PIL = True
except Exception:
    HAVE_PIL = False

from app.config import (
    CUPS_HDR_LEN,
    DATA_DIR,
    FILTER,
    IMAGEABLE,
    IMAGE_EXTENSIONS,
    MAX_IMAGE_FRAMES,
    MAX_IMAGE_PIXELS,
    MAX_IMAGE_TOTAL_PIXELS,
    MAX_PRINT_PAGES,
    MAX_RASTER_BYTES,
    OFFICE_EXTENSIONS,
    PAGES_RE,
    PAGE_MARGIN,
    PAPERS,
    PDF_EXTENSIONS,
    PS_EXTENSIONS,
    RASTER_DPI,
    SUPPORTED_EXTENSIONS,
)
from app.errors import JobError
from app.services import ooxml

log = logging.getLogger(__name__)

# Pillow 解压炸弹护栏：必须在 Image.open 之前设，Pillow 在 open() 时就会检查。
# 上限见 config.MAX_IMAGE_PIXELS（A3@600dpi 约 3400 万像素，留了近 6 倍余量）。
if HAVE_PIL:
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

# LibreOffice 同一个 UserInstallation 目录不允许多个 soffice 进程并发（第二个
# 静默不产出 PDF，to_pdf 会误报「文档转换失败」）。预热线程与用户转换、
# 并发上传之间必须串行；锁粒度只包 LO 调用，gs/Pillow 不受影响。
_lo_lock = threading.Lock()


# ---------------------------------------------------------------- conversion
def check_extension(src: str) -> str:
    """校验扩展名是否在白名单内，返回小写扩展名；不支持则抛 JobError（中文，走 400）。

    以前没有任何白名单：非 PDF/PS/图片的任意扩展名都会交给 LibreOffice 解析，
    既是「用户输入直达复杂解析器」的攻击面，也给不出准确的提示。
    """
    ext = os.path.splitext(src)[1].lower()
    if not ext:
        raise JobError("无法识别文件类型：请给文件名加上正确的扩展名（如 .pdf）")
    if ext not in SUPPORTED_EXTENSIONS:
        raise JobError("不支持的文件格式：%s" % ext)
    return ext


def _run(cmd: list[str], timeout: float = 600) -> bytes:
    p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace")[-800:]
        raise RuntimeError("%s: %s" % (cmd[0], err))
    return p.stdout


def _image_to_pdf(src: str, outdir: str) -> str:
    """图片 → 多页 PDF（保留 EXIF 方向与多帧 GIF/TIFF）。

    用户上传的是任意二进制，“扩展名是 .jpg”并不保证内容真是图。
    以前 Image.open 没有任何异常包围，损坏文件会以未捕获异常上浮到路由层
    的裸 except Exception，用户只看到「服务处理失败」；解压炸弹则会先把
    内存吃干。这里把两类都转成中文 JobError（400），并给 PIL 设像素上限。
    """
    out = os.path.join(outdir, "conv.pdf")
    try:
        img = Image.open(src)
        # 逐帧累加像素预算，而不再把所有帧一次解码进内存：
        # 多页 TIFF/GIF 每帧都要 ``copy()+convert("RGB")``（600 dpi A3 单帧约 100 MB），
        # 旧实现只靠 Pillow 的**单帧**像素上限，300 MB 上传额度内就能把内存吃干。
        frames = []
        total_pixels = 0
        for frame in ImageSequence.Iterator(img):
            total_pixels += frame.width * frame.height
            if len(frames) >= MAX_IMAGE_FRAMES:
                raise JobError("图片页数过多（超过 %d 页），请拆分后再上传" % MAX_IMAGE_FRAMES)
            if total_pixels > MAX_IMAGE_TOTAL_PIXELS:
                raise JobError("图片像素总量过大，请缩小分辨率或拆分后再上传")
            frames.append(ImageOps.exif_transpose(frame.copy()).convert("RGB"))
        if not frames:
            frames = [img.convert("RGB")]
        frames[0].save(out, save_all=True, append_images=frames[1:], resolution=300)
    except Image.DecompressionBombError:
        raise JobError("图片像素尺寸过大，请缩小后再上传") from None
    except JobError:
        raise
    except Exception:
        log.exception("图片转 PDF 失败: %s", src)
        raise JobError("图片文件已损坏或格式不受支持") from None
    return out


def to_pdf(src: str, outdir: str) -> str:
    """把任意输入文件转成 PDF（已是 PDF 直接透传）。"""
    ext = check_extension(src)
    if ext in PDF_EXTENSIONS:
        return src
    if ext in PS_EXTENSIONS:
        out = os.path.join(outdir, "conv.pdf")
        _run(["gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=pdfwrite",
              "-sOutputFile=" + out, src])
        return out
    if ext in IMAGE_EXTENSIONS:
        if not HAVE_PIL:
            raise JobError("图片转换组件缺失，暂不支持打印图片")
        return _image_to_pdf(src, outdir)
    if ext not in OFFICE_EXTENSIONS:
        # 白名单已拦，这里是纵向防御（将来新增常量忘了归类也不会掉进 LO 分支）
        raise JobError("不支持的文件格式：%s" % ext)
    out = os.path.join(outdir, "conv.pdf")
    prof = "file://" + os.path.join(DATA_DIR, ".lo")
    # 缓存：同一份文件重复转换（预览 token 过期后重传、多人打同一份表、重印）
    # 不必再让 LibreOffice 重排一次。
    key = conv_cache_key(src)
    if cache_fetch(key, out):
        log.info("转换缓存命中：%s", os.path.basename(src))
        return out
    # 预处理：摘掉页眉/页脚里的 mso-fit-shape-to-text。Word 用它做页脚页码文本框，
    # LibreOffice 会因此反复重排（实测 58s → 2.2s，且旧实现会丢掉大半页数），
    # 详见 app/services/ooxml.py。
    use, tmpdir = ooxml.prepare(src)
    try:
        with _lo_lock:
            _run(["libreoffice", "--headless", "--norestore",
                  "-env:UserInstallation=" + prof,
                  "--convert-to", "pdf", "--outdir", outdir, use], timeout=600)
    except Exception:
        log.exception("libreoffice 转换异常")  # 真实原因进容器日志
        # 容错：libreoffice 偶发非零退出但仍可能已产出 PDF，先看产物再定
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
    if os.path.exists(out):
        cache_store(key, out)
        return out
    for name in os.listdir(outdir):
        if name.lower().endswith(".pdf"):
            found = os.path.join(outdir, name)
            cache_store(key, found)
            return found
    # 旧实现这里吞掉 libreoffice 的错误只抛 "convert failed"，日志里看不到根因
    raise JobError("文档转换失败：该文件格式暂不支持或文件已损坏")


_prewarmed = False


# ---------------------------------------------------------------- 转换缓存
#
# 同一个文件重复出现时（预览 token 过期后重新上传、同一份表多人打印、重印），
# 没必要再让 LibreOffice 重排一次：转换结果只取决于文件字节与转换器版本，是
# 不可变的。缓存命中直接拷成品，实测 1.24s → 0.01s。
#
# 键 = 文件 sha256 + schema + LibreOffice 版本：镜像重建换了 LO、或改了本文件的
# 转换逻辑（预清洗/参数）时必须让旧产物失效，否则会把旧渲染当成新结果。
CONV_CACHE_DIR = os.path.join(DATA_DIR, "conv-cache")
CONV_CACHE_SCHEMA = 1
# 超过该体积的产物不入缓存：一次 300MB 上传的 PDF 可能上百 MB，缓存收益小、占盘大。
CONV_CACHE_MAX_BYTES = 32 * 1024 * 1024

_lo_version: str | None = None


def libreoffice_version() -> str:
    """LibreOffice 版本串（进缓存键）；拿不到时退化成 "unknown"（不阻断转换）。"""
    global _lo_version
    if _lo_version is None:
        try:
            out = subprocess.run(["libreoffice", "--version"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 timeout=30).stdout
            _lo_version = out.decode("utf-8", "replace").strip().split()[-1] or "unknown"
        except Exception:
            _lo_version = "unknown"
    return _lo_version


def _file_digest(path: str) -> str:
    """文件内容的 SHA-256（流式，不整文件进内存）。"""
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def conv_cache_key(src: str) -> str:
    """转换缓存键：内容哈希 + schema + LO 版本。"""
    try:
        return "%s-%d-%s" % (_file_digest(src), CONV_CACHE_SCHEMA, libreoffice_version())
    except OSError:
        return ""


def _cache_path(key: str) -> str:
    """缓存文件路径（按前两位分桶，避免单目录堆几十万个文件）。"""
    safe = re.sub(r"[^0-9a-zA-Z._-]", "_", key)
    return os.path.join(CONV_CACHE_DIR, safe[:2], safe + ".pdf")


def cache_fetch(key: str, dest: str) -> bool:
    """命中则把缓存产物拷到 dest，返回是否命中；任何异常都当未命中。"""
    if not key:
        return False
    src = _cache_path(key)
    try:
        if not os.path.isfile(src):
            return False
        # 刷新 mtime：清理按「最后使用时间」回收，常用的转换不该过期
        os.utime(src, None)
        shutil.copyfile(src, dest)
        return True
    except Exception:
        log.warning("转换缓存读取失败（降级为直接转换）：%s", key, exc_info=True)
        return False


def cache_store(key: str, pdf: str) -> None:
    """把转换产物写入缓存（临时名 + os.replace 原子落盘）。失败只记日志。"""
    if not key:
        return
    try:
        if os.path.getsize(pdf) > CONV_CACHE_MAX_BYTES:
            return
        target = _cache_path(key)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = target + ".tmp.%d" % os.getpid()
        shutil.copyfile(pdf, tmp)
        os.replace(tmp, target)
    except Exception:
        log.warning("转换缓存写入失败（不影响本次转换）：%s", key, exc_info=True)


def purge_conv_cache(keep_days: int) -> None:
    """回收长期未命中的转换产物（按 mtime，命中会刷新）。"""
    if not os.path.isdir(CONV_CACHE_DIR):
        return
    deadline = time.time() - keep_days * 86400
    for bucket in os.listdir(CONV_CACHE_DIR):
        bpath = os.path.join(CONV_CACHE_DIR, bucket)
        if not os.path.isdir(bpath):
            continue
        for name in os.listdir(bpath):
            path = os.path.join(bpath, name)
            try:
                if os.path.getmtime(path) < deadline:
                    os.remove(path)
            except OSError:
                pass
        try:
            if not os.listdir(bpath):
                os.rmdir(bpath)
        except OSError:
            pass


def prewarm_libreoffice() -> None:
    """启动后台预热 LibreOffice：冷启动首次转换比热路径慢 3 秒以上（实测 4.3s vs 1.0s）。

    用一个内存里现造的最小 docx 跑一次真实转换，把进程依赖、字体缓存、用户配置
    目录（file://DATA_DIR/.lo）全部踩热；幂等（只生效一次），失败只记日志不重试——
    预热是纯优化，不能反过来影响服务可用性。在 lifespan 的守护线程里调用，
    不阻塞启动；没有 libreoffice 的环境（宿主机跑单测）直接返回。
    """
    global _prewarmed
    if _prewarmed or not shutil.which("libreoffice"):
        return
    _prewarmed = True
    # 缓存键含 LO 版本；在这里（后台线程）先探一次，首次转换不再付这次子进程开销。
    libreoffice_version()
    # 非阻塞：用户转换在跑就不预热（预热是纯优化，绝不让请求排队等它）
    if not _lo_lock.acquire(blocking=False):
        log.info("已有 LibreOffice 转换在跑，跳过预热")
        return
    tmpdir = tempfile.mkdtemp(prefix="lo-prewarm-")
    try:
        docx = os.path.join(tmpdir, "warm.docx")
        with zipfile.ZipFile(docx, "w") as z:
            z.writestr("[Content_Types].xml",
                       '<?xml version="1.0"?>'
                       '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                       '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                       '<Default Extension="xml" ContentType="application/xml"/>'
                       '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                       '</Types>')
            z.writestr("_rels/.rels",
                       '<?xml version="1.0"?>'
                       '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                       '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
                       '</Relationships>')
            z.writestr("word/document.xml",
                       '<?xml version="1.0"?>'
                       '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                       '<w:body><w:p><w:r><w:t>warmup</w:t></w:r></w:p></w:body></w:document>')
        prof = "file://" + os.path.join(DATA_DIR, ".lo")
        _run(["libreoffice", "--headless", "--norestore",
              "-env:UserInstallation=" + prof,
              "--convert-to", "pdf", "--outdir", tmpdir, docx], timeout=180)
        log.info("LibreOffice 预热完成")
    except Exception:
        log.info("LibreOffice 预热失败（不影响服务，首次转换会慢几秒）",
                     exc_info=True)
    finally:
        _lo_lock.release()
        shutil.rmtree(tmpdir, ignore_errors=True)


def page_box(paper: str) -> tuple[int, int]:
    """返回该纸张的可打印区（pt），恒为**纵向**（纸张装进纸盒的方向）。"""
    box = IMAGEABLE.get(paper)
    if box:
        return box
    w, h = PAPERS.get(paper, PAPERS["A4"])
    mx, my = PAGE_MARGIN
    return w - 2 * mx, h - 2 * my


def sheet_box(paper: str, rotate: int = 0,
              rotate_shrink: bool = False) -> tuple[int, int]:
    """返回设备盒（= 出纸画面）尺寸 pt，是光栅/预览的**唯一**画布尺寸。

    `rotate_shrink=False`（默认，即「旋转后撑满纸张」）时，90°/270° 会把
    可打印区**宽高互换**：内容原地转 90° 后仍是 100%，画面自然变成横向，
    一张 A4 竖版文档右转 90° 就是 822×571pt 的横向画面——不是把内容缩到
    71% 塞回竖版纸盒里。

    `rotate_shrink=True` 保留旧行为：画面仍是纵向纸盒，由 `page_transform`
    把内容按 min/max 缩小（A4 ≈ 0.707）后居中，纸张方向不变。

    180° 两种模式都不换盒（转了 180° 方向还是纵向）。
    """
    w, h = page_box(paper)
    if coerce_rotate(rotate) in (90, 270) and not rotate_shrink:
        return h, w
    return w, h


def sheet_geometry(paper: str, rotate: int = 0, rotate_shrink: bool = False
                   ) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
    """返回 (纸张物理尺寸, 可打印区, 边距) pt —— 预览响应里的三个几何字段。

    三者必须与 `sheet_box` 同步换向，否则界面上的「A4 · 可打印区 201×290mm」
    会和缩略图（已经是横向）对不上，用户无法判断到底是哪边出了问题。
    """
    pw, ph = PAPERS.get(paper, PAPERS["A4"])
    cw, ch = page_box(paper)
    mx, my = PAGE_MARGIN
    if coerce_rotate(rotate) in (90, 270) and not rotate_shrink:
        return (ph, pw), (ch, cw), (my, mx)
    return (pw, ph), (cw, ch), (mx, my)


def valid_rotate(value: object) -> bool:
    """值是否为渲染器接受的顺时针旋转角（0/90/180/270）。"""
    try:
        return int(value) in (0, 90, 180, 270)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return False


def coerce_rotate(value: object, default: int = 0) -> int:
    """把值归一为合法旋转角；非法/异常返回 default，不抛错。"""
    try:
        rot = int(value)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return default
    return rot if rot in (0, 90, 180, 270) else default


def valid_scale(value: object) -> bool:
    """值是否为正数缩放比例（百分数）；布尔与非数值非法。"""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return value > 0
    try:
        return float(value) > 0  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return False


def coerce_scale(value: object, default: int | float = 100) -> int | float:
    """把值归一为正数缩放（保留 int/float 原类型）；非法返回 default。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)) and value > 0:
        return value
    try:
        num = float(value)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return default
    return num if num > 0 else default


def effective_page(meta: dict[str, Any], page: int) -> dict[str, Any]:
    """取 1-based 页码的 effective 参数 {rotate, scale, fit_to_page, rotate_shrink}。

    meta['per_page'] 以 1-based 页码字符串为键，逐页覆盖全局；页不存在、
    条目非法或单项值非法时该项静默回退全局，任何输入都不抛错。
    """
    result: dict[str, Any] = {
        "rotate": coerce_rotate(meta.get("rotate")),
        "scale": coerce_scale(meta.get("scale")),
        "fit_to_page": bool(meta.get("fit_to_page", meta.get("fit", False))),
        # 缺省 False = 「旋转后撑满纸张」（新默认）；老 meta 没这个键也走新默认
        "rotate_shrink": bool(meta.get("rotate_shrink", False)),
    }
    per = meta.get("per_page")
    if not isinstance(per, dict):
        return result
    entry = per.get(str(page))
    if not isinstance(entry, dict):
        return result
    if "rotate" in entry:
        result["rotate"] = coerce_rotate(entry["rotate"], result["rotate"])
    if "scale" in entry:
        result["scale"] = coerce_scale(entry["scale"], result["scale"])
    if "fit_to_page" in entry:
        result["fit_to_page"] = bool(entry["fit_to_page"])
    if "rotate_shrink" in entry:
        result["rotate_shrink"] = bool(entry["rotate_shrink"])
    return result


def page_transform(paper: str, rotate: int = 0, scale: int | float = 100,
                   rotate_shrink: bool = False) -> tuple[int, int, str]:
    """返回 (设备盒宽pt, 设备盒高pt, BeginPage 变换 PS)。

    纸张盒由 `sheet_box` 决定：默认（`rotate_shrink=False`）90°/270° **交换宽高**
    ——内容原地转 90° 后仍按 100% 撑满横向画面；`rotate_shrink=True` 时不换盒，
    改为把内容按 min/max（A4 ≈ 0.707）缩小后居中，即旧行为。

    变换矩阵绕**可打印区的中心**旋转缩放、再摆到**设备盒的中心**：

        设备盒中心 translate → 缩放 → 旋转 → 可打印区中心 translate

    两个中心在「不换盒」时是同一个点（旧公式），换盒后必须分开——否则转 90°
    的画布会把内容顶到右下角（差 (W-w)/2 个点），真机出纸就偏出纸边。
    与 PageOffset 无关：偏移量负责「把 PDF 页的可打印区对齐到设备原点」，
    恒为 PAGE_MARGIN，不随旋转变化。

    变换为单位矩阵时返回空 PS 串。
    """
    bw, bh = page_box(paper)
    w, h = sheet_box(paper, rotate, rotate_shrink)
    rot = coerce_rotate(rotate)
    # 只有「旋转后缩小以适应纸张」才需要 min/max 因子；撑满模式下转 90° 的
    # 横向画布本来就装得下 100% 的内容，再乘一次就成了 71%。
    factor = (min(bw, bh) / max(bw, bh)
              if rot in (90, 270) and rotate_shrink and bw and bh else 1.0)
    total = (coerce_scale(scale) / 100.0) * factor
    if rot == 0 and abs(total - 1.0) < 1e-9:
        return w, h, ""
    ps = ("%.6g %.6g translate %.6g %.6g scale %d rotate %.6g %.6g translate"
          % (w / 2.0, h / 2.0, total, total, -rot, -bw / 2.0, -bh / 2.0))
    return w, h, ps


def concat_rasters(parts: list[bytes]) -> bytes:
    """把多份单页 CUPS 栅格拼成一份：仅首片保留 4 字节魔数，其余去魔数追加。

    每片都是完整的一页（魔数 + 页头 + 页体），拼接后总页数等于片数。
    """
    if not parts:
        return b""
    out = bytearray(parts[0])
    for part in parts[1:]:
        out.extend(part[4:])
    return bytes(out)


def raster_page_bytes(paper: str, dpi: int = RASTER_DPI) -> int:
    """一页 CUPS 光栅的大致字节数（8bpc 灰度：bytesPerLine = 像素宽）。"""
    w, h = page_box(paper)
    px = lambda pt: int(math.ceil(pt * dpi / 72.0))  # noqa: E731 - 局部小函数
    return CUPS_HDR_LEN + px(w) * px(h)


def check_print_budget(pages: int, paper: str) -> None:
    """打印前的页数/体积/磁盘闸门；超限抛中文 JobError（400）。

    为什么需要：打印链路把整份文档写成光栅再转 KPSL，A4@600dpi 约 32.6 MB/页
    （A3 约 66 MB/页）。没有上限时，一次 200 页的请求就能产出 6.5 GB 光栅，
    把 /data 写满；磁盘写满后 SQLite 写失败只会进日志，历史会静默丢失。
    """
    if pages <= 0:
        return
    pages = int(pages)
    if pages > MAX_PRINT_PAGES:
        raise JobError(
            "本次要打印 %d 页，超过单次上限 %d 页，请拆分后分次打印"
            % (pages, MAX_PRINT_PAGES))
    need = pages * raster_page_bytes(paper)
    if need > MAX_RASTER_BYTES:
        raise JobError(
            "本次要打印 %d 页（约 %.1f GB 中间数据），超过单次上限 %.1f GB，请拆分后分次打印"
            % (pages, need / 1073741824.0, MAX_RASTER_BYTES / 1073741824.0))
    # 光栅与 KPSL 会同时存在（尺寸同一量级），再留 256 MB 余量。
    try:
        free = shutil.disk_usage(DATA_DIR).free
    except OSError:
        return
    if free < need * 2 + 256 * 1024 * 1024:
        raise JobError("服务器磁盘空间不足，本次打印需要约 %.1f GB 中转空间"
                       % (need * 2 / 1073741824.0))


def _raster_cmd(pdf: str, out: str, paper: str, fit: bool, ps: str,
                first: int | None = None,
                last: int | None = None,
                box: tuple[int, int] | None = None) -> list[str]:
    """组装一条 CUPS 光栅渲染命令（**打印链路唯一的几何口径**）。

    ``ps`` 与 ``box`` 都由调用方用 ``page_transform`` 算好，两者必须成对传入：
    ``ps`` 把内容绕可打印区中心旋转/缩放、摆到设备盒中心，``box`` 就是那个
    设备盒（旋转后撑满模式下会换向，822×571）。只改其中一个，内容就会偏离
    纸边——这是几何链路上最容易出错的地方。

    不传 ``box`` 时退回纵向可打印区（单页渲染/旧调用方），与预览的
    ``preview._preview_gs_cmd`` 同源。
    """
    w, h = box or page_box(paper)
    cmd = ["gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=cups",
           "-r%d" % RASTER_DPI,
           "-dDEVICEWIDTHPOINTS=%d" % w, "-dDEVICEHEIGHTPOINTS=%d" % h,
           "-dFIXEDMEDIA",
           # 必须输出 8bpc 灰度（PPD 里 ColorModel Gray 的定义就是 cupsBitsPerColor 8）。
           # 若输出 1bpp，rastertokpsl 会走另一条条带编码路径，打印机把该条带
           # 按「1 字节 = 1 点」渲染，横向只有正确宽度的 1/8（实测 25mm vs 201mm）。
           "-dcupsBitsPerColor=8", "-dcupsColorSpace=3",
           "-sOutputFile=" + out]
    if first is not None and last is not None:
        cmd += ["-dFirstPage=%d" % first, "-dLastPage=%d" % last]
    if fit:
        cmd += ["-dPDFFitPage"]
    if ps:
        cmd += ["-c", "<< /BeginPage { %s } >> setpagedevice" % ps, "-f"]
    if not fit:
        # 非缩放：把整页按不可打印边距整体下移左移，居中裁掉边距外的部分
        mx, my = PAGE_MARGIN
        cmd += ["-c", "<</PageOffset [%d %d]>> setpagedevice" % (-mx, -my), "-f"]
    cmd += [pdf]
    return cmd


def _render_page(pdf: str, page: int, paper: str, fit: bool,
                 transform_ps: str, box: tuple[int, int] | None = None) -> bytes:
    """把单页渲染成内存 CUPS 栅格（%-stdout 捕获），返回带魔数的单页片段。"""
    return _run(_raster_cmd(pdf, "%stdout", paper, fit, transform_ps,
                            first=page, last=page, box=box))


def pdf_to_raster(pdf: str, raster: str, opts: dict[str, Any]) -> None:
    """把 PDF 转成 CUPS 光栅（8bpc 灰度、固定可打印区几何）。

    opts["per_page"] 非空时逐页渲染：每页按 effective_page 取
    rotate/scale/fit/rotate_shrink，经 page_transform 施加变换，最后边渲边写。
    否则走单流路径（opts 里的全局 rotate/scale/rotate_shrink）。

    逐页画布尺寸可以不同（第 1 页转 90° 撑满 = 横向盒、第 2 页不转 = 纵向盒）：
    CUPS 栅格的页头逐页携带 cupsWidth/cupsHeight，拼接后仍是一份合法流，
    rastertokpsl 按每页自己的页头打包。
    """
    per = opts.get("per_page")
    if isinstance(per, dict) and per:
        paper = opts["paper"]
        first, last = opts.get("pages") or (1, pdf_page_count(pdf))
        # 逐页参数不同 → 只能一页一次 gs。**边渲边写文件**（首片写入魔数，
        # 后续片去掉 4 字节魔数追加）：旧实现先把所有页收进 parts 列表再
        # concat_rasters 复制一遍，峰值内存是成品的 2~3 倍（200 页 A4 ≈ 6.5 GB）。
        with open(raster, "wb") as f:
            for page in range(first, last + 1):
                eff = effective_page(opts, page)
                w, h, ps = page_transform(paper, eff["rotate"], eff["scale"],
                                          eff["rotate_shrink"])
                piece = _render_page(pdf, page, paper, eff["fit_to_page"], ps,
                                     box=(w, h))
                f.write(piece if page == first else piece[4:])
        return

    # 无逐页差异：合并成一次 gs 调用（N 页一批，比逐页起进程快），
    # 几何与预览、per_page 分支共用 page_transform（含旋转后是否撑满）。
    paper = opts["paper"]
    w, h, ps = page_transform(paper, opts.get("rotate", 0), opts.get("scale", 100),
                              bool(opts.get("rotate_shrink")))
    first, last = (opts.get("pages") or (None, None))
    _run(_raster_cmd(pdf, raster, paper, bool(opts.get("fit")), ps,
                     first=first, last=last, box=(w, h)))


def patch_raster_header(raster: str, duplex: bool, tumble: bool) -> int:
    """把单/双面写进 CUPS raster 每页的页头（Duplex/Tumble 字段），返回改了几页。

    用 mmap **就地改**：旧实现 `bytearray(f.read())` 把整份光栅读进内存再全量写回
    （200 页 A4 ≈ 6.5 GB），是打印链路的主内存杀手。页头修正只踩每页固定的
    4 个字节，没有理由动整文件。

    `pos` 指向 cups_page_header2_t 结构体起点（文件第 4 字节，前 4 字节是 v3 魔数），
    所以下表都是**结构体偏移**（文件绝对偏移 = 这些值 + 4）：
    Duplex=272, Tumble=368, cupsWidth=372, cupsHeight=376, cupsBytesPerLine=392。
    """
    size = os.path.getsize(raster)
    if size <= 4:
        return 0
    pages = 0
    with open(raster, "r+b") as f, mmap.mmap(f.fileno(), 0) as mm:
        pos = 4
        while pos + CUPS_HDR_LEN <= size:
            width = struct.unpack_from("<I", mm, pos + 372)[0]
            height = struct.unpack_from("<I", mm, pos + 376)[0]
            bpl = struct.unpack_from("<I", mm, pos + 392)[0]
            # 合理性校验：不匹配就 break，避免把无关字节当页头改写。
            # 上限取自实际链路：A3@600dpi 8bpc 灰度 ≈ cupsWidth 9638、bytesPerLine 9638，
            # 原先 200000/400000 给了 20~40 倍余量，形同虚设；收紧到 4 倍仍留足冗余，
            # 又能让真正错位的数据（如把位图当页头）尽早停下。
            if bpl <= 0 or height <= 0 or width > 40000 or bpl > 40000:
                break
            nxt = pos + CUPS_HDR_LEN + bpl * height
            if nxt > size:
                break
            struct.pack_into("<I", mm, pos + 272, 1 if duplex else 0)
            struct.pack_into("<I", mm, pos + 368, 1 if (duplex and tumble) else 0)
            pages += 1
            pos = nxt
        mm.flush()
    return pages


def _safe_title(title: str | None) -> str:
    title = re.sub(r"[^A-Za-z0-9 _.-]", "", str(title or "document"))
    title = title.strip() or "document"
    return title[:20]


def _patch_duplex_buf(out: bytearray | mmap.mmap, flag: int) -> bool:
    """在可变字节缓冲上改 KPSL 的 C 块第 3 字节（单双面标志）；返回是否命中。

    抽成缓冲级函数是为了让它同时能用在 bytes（测试）与 mmap（生产）上：
    生产链路不能把整份 KPSL（与光栅同量级）复制一遍。
    """
    i = 4
    while i + 12 <= len(out):
        tag = bytes(out[i + 3:i + 4])
        ln = struct.unpack("<I", bytes(out[i + 4:i + 8]))[0]
        body = i + 12
        if tag == b"C" and ln == 1:
            out[body + 2] = flag
            return True
        i = body + ln * 4
    return False


def _patch_s_buf(out: bytearray | mmap.mmap, val: int = 0x10000) -> bool:
    """在可变字节缓冲上把 KPSL 的 S 块第 3 个双字改成 ``val``；返回是否命中。"""
    i = 4
    while i + 12 <= len(out):
        tag = bytes(out[i + 3:i + 4])
        ln = struct.unpack("<I", bytes(out[i + 4:i + 8]))[0]
        body = i + 12
        if tag == b"S" and ln >= 3:
            out[body + 8:body + 12] = struct.pack("<I", val)
            return True
        i = body + ln * 4
    return False


def patch_duplex(data: bytes, flag: int) -> bytes:
    """KPSL 的 C 块第 3 字节为单双面标志（bytes 版，供测试与一次性场景）。"""
    out = bytearray(data)
    _patch_duplex_buf(out, flag)
    return bytes(out)


def patch_s_field(data: bytes, val: int = 0x10000) -> bytes:
    """KPSL 的 S 块第 3 个双字必须为 0x10000（Windows 驱动恒定如此）。

    官方滤镜在默认 PPD 下写出 0，改与 Windows 一致后 A/B 对照已无差异。
    """
    out = bytearray(data)
    _patch_s_buf(out, val)
    return bytes(out)


def raster_to_kpsl(
    raster: str, kpsl: str, opts: dict[str, Any], job_id: str
) -> int:
    """光栅经 rastertokpsl 滤镜打包成 KPSL 流并做 S/C 块修正，返回字节数。

    滤镜直接写到文件，再用 mmap 就地修正两个字段：KPSL 与光栅同量级，
    旧实现把 stdout 收进 PIPE、再经 ``patch_s_field``/``patch_duplex`` 各复制一份，
    峰值内存是成品的 3 倍。
    """
    # 只传 PageSize。传 Resolution= 会让滤镜把 G 块分辨率写成 (1,1)、条带高度
    # 变成 608/640，整页几何随之错位。
    options = ["PageSize=%s" % opts["paper"]]
    if opts.get("duplex") in ("long", "short"):
        options.append("Duplex=" + ("DuplexTumble" if opts["duplex"] == "short"
                                    else "DuplexNoTumble"))
    if not os.path.exists(FILTER):
        raise RuntimeError("filter missing")
    cmd = [FILTER, str(job_id), "print", _safe_title(opts.get("title", "document")),
           str(opts.get("copies", 1)), " ".join(options), raster]
    with open(kpsl, "wb") as out:
        p = subprocess.run(cmd, stdout=out, stderr=subprocess.PIPE, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("filter exit %d" % p.returncode)
    size = os.path.getsize(kpsl)
    if size < 4:
        raise RuntimeError("bad magic")
    with open(kpsl, "r+b") as f, mmap.mmap(f.fileno(), 0) as mm:
        if mm[:4] != b"LSPK":
            raise RuntimeError("bad magic")
        _patch_s_buf(mm)
        if opts.get("duplex") in ("long", "short"):
            _patch_duplex_buf(mm, 1)
        mm.flush()
    return size


def raster_to_kpsl(
    raster: str, kpsl: str, opts: dict[str, Any], job_id: str
) -> int:
    """光栅经 rastertokpsl 滤镜打包成 KPSL 流并做 S/C 块修正，返回字节数。"""
    # 只传 PageSize。传 Resolution= 会让滤镜把 G 块分辨率写成 (1,1)、条带高度
    # 变成 608/640，整页几何随之错位。
    options = ["PageSize=%s" % opts["paper"]]
    if opts.get("duplex") in ("long", "short"):
        options.append("Duplex=" + ("DuplexTumble" if opts["duplex"] == "short"
                                    else "DuplexNoTumble"))
    if not os.path.exists(FILTER):
        raise RuntimeError("filter missing")
    cmd = [FILTER, str(job_id), "print", _safe_title(opts.get("title", "document")),
           str(opts.get("copies", 1)), " ".join(options), raster]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
    if p.returncode != 0:
        raise RuntimeError("filter exit %d" % p.returncode)
    data = p.stdout
    if not data.startswith(b"LSPK"):
        raise RuntimeError("bad magic")
    data = patch_s_field(data)
    if opts.get("duplex") in ("long", "short"):
        data = patch_duplex(data, 1)
    with open(kpsl, "wb") as f:
        f.write(data)
    return len(data)


# ---------------------------------------------------------------- preview
def pdf_page_count(pdf: str) -> int:
    """用 poppler 的 pdfinfo 数页数（镜像里 poppler-utils 已带，argv 传参对任意
    文件名安全）。

    旧实现是 `gs -c "(路径) (r) file runpdfbegin ..."` 拼 PostScript：路径含
    `)` / `\\` 会截断出错，`-dNOSAFER` 下还是一整条 PS 执行面——虽然当前唯一
    调用方传的是固定名 job.pdf，但这是留给未来调用者的地雷，直接换掉。
    """
    out = _run(["pdfinfo", pdf], timeout=60)
    m = re.search(r"(?m)^Pages:\s+(\d+)", out.decode("utf-8", "replace"))
    if not m:
        raise RuntimeError("pdfinfo: no Pages field")
    return int(m.group(1))


def parse_pages(text: str | None) -> tuple[int, int] | None:
    """解析「起-止」页码范围：空 → None；格式/次序错 → JobError（中文，走 400）。"""
    text = (text or "").strip()
    if not text:
        return None
    m = PAGES_RE.match(text)
    if not m:
        raise JobError("页码范围格式应如 1-4（起止均为正整数）")
    first, last = int(m.group(1)), int(m.group(2))
    if first < 1 or last < first:
        raise JobError("页码范围不合法：起始页至少为 1，且结束页不小于起始页")
    return first, last


def resolve_pages(pdf: str, pages: tuple[int, int] | None,
                  count: int | None = None) -> tuple[int, int] | None:
    """把页码范围对到实际页数：起始页超界 → JobError；结束页超界 → 夹取。

    旧链路直接把范围塞给 gs：FirstPage 超界时 gs 只打一行英文错误、不产出
    光栅，最后报「打印指令生成失败」，用户完全看不懂。
    """
    if not pages:
        return None
    if count is None:
        count = pdf_page_count(pdf)
    first, last = pages
    if first < 1 or last < first:
        raise JobError("页码范围不合法：起始页至少为 1，且结束页不小于起始页")
    if first > count:
        raise JobError("起始页 %d 超出文档页数（共 %d 页）" % (first, count))
    return first, min(last, count)


def parse_copies(text: str | None) -> int:
    """份数 1-99 的整数：空 → 1；非法/越界 → JobError（中文，走 400）。

    旧实现 `int(fields.get("copies") or 1)` 对 "abc" 直接抛 ValueError → 500。
    """
    text = (text or "").strip()
    if not text:
        return 1
    try:
        val = int(text)
    except ValueError:
        raise JobError("份数应为 1-99 的整数") from None
    if not 1 <= val <= 99:
        raise JobError("份数应为 1-99 的整数")
    return val


def merge_pdfs(pdfs: list[str], out: str) -> str:
    """把多个 PDF 合并成一个（单文件时直接复制）。"""
    if len(pdfs) == 1:
        if os.path.abspath(pdfs[0]) != os.path.abspath(out):
            shutil.copyfile(pdfs[0], out)
        return out
    _run(["gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=pdfwrite",
          "-dCompatibilityLevel=1.4", "-sOutputFile=" + out] + list(pdfs))
    return out


def job_pdf(job: dict[str, Any], workdir: str) -> str:
    """把作业里的原始文件转成（多文件时先合并成）一个 PDF。"""
    names = job.get("files") or ([job["file"]] if job.get("file") else [])
    if not names:
        raise RuntimeError("no input file")
    if len(names) == 1:
        return to_pdf(os.path.join(workdir, names[0]), workdir)
    pdfs = []
    for i, name in enumerate(names):
        sub = os.path.join(workdir, "src%d" % i)
        os.makedirs(sub, exist_ok=True)
        pdfs.append(to_pdf(os.path.join(workdir, name), sub))
    return merge_pdfs(pdfs, os.path.join(workdir, "merged.pdf"))

# -*- coding: utf-8 -*-
"""文档转换服务（从 app/server.py 平移）：转 PDF、光栅化、KPSL 打包、页码/份数解析。"""
import logging
import os
import re
import shutil
import struct
import subprocess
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
    PAGES_RE,
    PAGE_MARGIN,
    PAPERS,
    RASTER_DPI,
)
from app.errors import JobError


# ---------------------------------------------------------------- conversion
def _run(cmd: list[str], timeout: float = 600) -> bytes:
    p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout)
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace")[-800:]
        raise RuntimeError("%s: %s" % (cmd[0], err))
    return p.stdout


def to_pdf(src: str, outdir: str) -> str:
    """把任意输入文件转成 PDF（已是 PDF 直接透传）。"""
    ext = os.path.splitext(src)[1].lower()
    if ext == ".pdf":
        return src
    if ext in (".ps", ".eps"):
        out = os.path.join(outdir, "conv.pdf")
        _run(["gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=pdfwrite",
              "-sOutputFile=" + out, src])
        return out
    if ext in (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp"):
        if not HAVE_PIL:
            raise RuntimeError("no pillow")
        out = os.path.join(outdir, "conv.pdf")
        img = Image.open(src)
        frames = [ImageOps.exif_transpose(f.copy()).convert("RGB")
                  for f in ImageSequence.Iterator(img)]
        if not frames:
            frames = [img.convert("RGB")]
        frames[0].save(out, save_all=True, append_images=frames[1:], resolution=300)
        return out
    out = os.path.join(outdir, "conv.pdf")
    prof = "file://" + os.path.join(DATA_DIR, ".lo")
    try:
        _run(["libreoffice", "--headless", "--norestore",
              "-env:UserInstallation=" + prof,
              "--convert-to", "pdf", "--outdir", outdir, src], timeout=600)
    except Exception:
        logging.exception("libreoffice 转换异常")  # 真实原因进容器日志
        # 容错：libreoffice 偶发非零退出但仍可能已产出 PDF，先看产物再定
    if os.path.exists(out):
        return out
    for name in os.listdir(outdir):
        if name.lower().endswith(".pdf"):
            return os.path.join(outdir, name)
    # 旧实现这里吞掉 libreoffice 的错误只抛 "convert failed"，日志里看不到根因
    raise JobError("文档转换失败：该文件格式暂不支持或文件已损坏")


def page_box(paper: str) -> tuple[int, int]:
    """返回该纸张的可打印区（pt）。"""
    box = IMAGEABLE.get(paper)
    if box:
        return box
    w, h = PAPERS.get(paper, PAPERS["A4"])
    mx, my = PAGE_MARGIN
    return w - 2 * mx, h - 2 * my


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
    """取 1-based 页码的 effective 参数 {rotate, scale, fit_to_page}。

    meta['per_page'] 以 1-based 页码字符串为键，逐页覆盖全局；页不存在、
    条目非法或单项值非法时该项静默回退全局，任何输入都不抛错。
    """
    result: dict[str, Any] = {
        "rotate": coerce_rotate(meta.get("rotate")),
        "scale": coerce_scale(meta.get("scale")),
        "fit_to_page": bool(meta.get("fit_to_page", meta.get("fit", False))),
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
    return result


def page_transform(paper: str, rotate: int = 0,
                   scale: int | float = 100) -> tuple[int, int, str]:
    """返回 (宽pt, 高pt, BeginPage 变换 PS)，纸张几何恒定（裁定13）。

    DEVICEWIDTHPOINTS/DEVICEHEIGHTPOINTS 永远取 page_box(paper)，不随旋转交换；
    旋转/缩放通过 BeginPage 变换矩阵绕可打印区中心施加。90/270 时内容先按
    min/max 缩小再居中，保证旋转后的横向内容仍落在固定纸张盒内。
    变换为单位矩阵时返回空 PS 串。
    """
    w, h = page_box(paper)
    rot = coerce_rotate(rotate)
    factor = min(w, h) / max(w, h) if rot in (90, 270) and w and h else 1.0
    total = (coerce_scale(scale) / 100.0) * factor
    if rot == 0 and abs(total - 1.0) < 1e-9:
        return w, h, ""
    ps = ("%.6g %.6g translate %.6g %.6g scale %d rotate %.6g %.6g translate"
          % (w / 2.0, h / 2.0, total, total, -rot, -w / 2.0, -h / 2.0))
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


def _render_page(pdf: str, page: int, paper: str, fit: bool,
                 transform_ps: str) -> bytes:
    """把单页渲染成内存 CUPS 栅格（%-stdout 捕获），返回带魔数的单页片段。"""
    w, h = page_box(paper)
    cmd = ["gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=cups",
           "-r%d" % RASTER_DPI,
           "-dDEVICEWIDTHPOINTS=%d" % w, "-dDEVICEHEIGHTPOINTS=%d" % h,
           "-dFIXEDMEDIA",
           "-dcupsBitsPerColor=8", "-dcupsColorSpace=3",
           "-dFirstPage=%d" % page, "-dLastPage=%d" % page,
           "-sOutputFile=%stdout"]
    if fit:
        cmd += ["-dPDFFitPage"]
    if transform_ps:
        cmd += ["-c", "<< /BeginPage { %s } >> setpagedevice" % transform_ps, "-f"]
    if not fit:
        mx, my = PAGE_MARGIN
        cmd += ["-c", "<</PageOffset [%d %d]>> setpagedevice" % (-mx, -my), "-f"]
    cmd += [pdf]
    return _run(cmd)


def pdf_to_raster(pdf: str, raster: str, opts: dict[str, Any]) -> None:
    """把 PDF 转成 CUPS 光栅（8bpc 灰度、固定可打印区几何）。

    opts["per_page"] 非空时逐页渲染：每页按 effective_page 取 rotate/scale/fit，
    经 page_transform 施加变换（纸张几何恒定），最后 concat_rasters 拼成一份。
    否则走原来的单流路径（opts["rotate"] 全局旋转）。
    """
    per = opts.get("per_page")
    if isinstance(per, dict) and per:
        paper = opts["paper"]
        first, last = opts.get("pages") or (1, pdf_page_count(pdf))
        parts: list[bytes] = []
        for page in range(first, last + 1):
            eff = effective_page(opts, page)
            _, _, ps = page_transform(paper, eff["rotate"], eff["scale"])
            parts.append(_render_page(pdf, page, paper, eff["fit_to_page"], ps))
        with open(raster, "wb") as f:
            f.write(concat_rasters(parts))
        return

    w, h = page_box(opts["paper"])
    rotate = opts.get("rotate", 0)
    if rotate in (90, 270):
        w, h = h, w
    cmd = ["gs", "-q", "-dNOPAUSE", "-dBATCH", "-sDEVICE=cups",
           "-r%d" % RASTER_DPI,
           "-dDEVICEWIDTHPOINTS=%d" % w, "-dDEVICEHEIGHTPOINTS=%d" % h,
           "-dFIXEDMEDIA",
           # 必须输出 8bpc 灰度（PPD 里 ColorModel Gray 的定义就是 cupsBitsPerColor 8）。
           # 若输出 1bpp，rastertokpsl 会走另一条条带编码路径，打印机把该条带
           # 按「1 字节 = 1 点」渲染，横向只有正确宽度的 1/8（实测 25mm vs 201mm）。
           "-dcupsBitsPerColor=8", "-dcupsColorSpace=3"]
    if opts.get("pages"):
        first, last = opts["pages"]
        cmd += ["-dFirstPage=%d" % first, "-dLastPage=%d" % last]
    if opts.get("fit"):
        cmd += ["-dPDFFitPage"]
    cmd += ["-sOutputFile=" + raster]
    if rotate:
        ps_rotate = "%d rotate" % (-rotate)
        cmd += ["-c", "<< /BeginPage { %s } >> setpagedevice" % ps_rotate, "-f"]
    if not opts.get("fit"):
        # 非缩放：把整页按不可打印边距整体下移左移，居中裁掉边距外的部分
        mx, my = PAGE_MARGIN
        cmd += ["-c", "<</PageOffset [%d %d]>> setpagedevice" % (-mx, -my), "-f", pdf]
    else:
        cmd += [pdf]
    _run(cmd)


def patch_raster_header(raster: str, duplex: bool, tumble: bool) -> int:
    """把单/双面写进 CUPS raster 每页的页头（Duplex/Tumble 字段）。

    `pos` 指向 cups_page_header2_t 结构体起点（文件第 4 字节，前 4 字节是 v3 魔数），
    所以下表都是**结构体偏移**（文件绝对偏移 = 这些值 + 4）：
    Duplex=272, Tumble=368, cupsWidth=372, cupsHeight=376, cupsBytesPerLine=392。
    """
    with open(raster, "r+b") as f:
        data = bytearray(f.read())
        pos = 4
        pages = 0
        while pos + CUPS_HDR_LEN <= len(data):
            width = struct.unpack("<I", bytes(data[pos + 372:pos + 376]))[0]
            height = struct.unpack("<I", bytes(data[pos + 376:pos + 380]))[0]
            bpl = struct.unpack("<I", bytes(data[pos + 392:pos + 396]))[0]
            if bpl <= 0 or height <= 0 or width > 200000 or bpl > 400000:
                break
            data[pos + 272:pos + 276] = struct.pack("<I", 1 if duplex else 0)
            data[pos + 368:pos + 372] = struct.pack("<I", 1 if (duplex and tumble) else 0)
            pages += 1
            pos += CUPS_HDR_LEN + bpl * height
        f.seek(0)
        f.write(data)
    return pages


def _safe_title(title: str | None) -> str:
    title = re.sub(r"[^A-Za-z0-9 _.-]", "", str(title or "document"))
    title = title.strip() or "document"
    return title[:20]


def patch_duplex(data: bytes, flag: int) -> bytes:
    """KPSL 的 C 块第 3 字节为单双面标志。"""
    out = bytearray(data)
    i = 4
    while i + 12 <= len(out):
        tag = bytes(out[i + 3:i + 4])
        ln = struct.unpack("<I", bytes(out[i + 4:i + 8]))[0]
        body = i + 12
        if tag == b"C" and ln == 1:
            out[body + 2] = flag
            break
        i = body + ln * 4
    return bytes(out)


def patch_s_field(data: bytes, val: int = 0x10000) -> bytes:
    """KPSL 的 S 块第 3 个双字必须为 0x10000（Windows 驱动恒定如此）。

    官方滤镜在默认 PPD 下写出 0，改与 Windows 一致后 A/B 对照已无差异。
    """
    out = bytearray(data)
    i = 4
    while i + 12 <= len(out):
        tag = bytes(out[i + 3:i + 4])
        ln = struct.unpack("<I", bytes(out[i + 4:i + 8]))[0]
        body = i + 12
        if tag == b"S" and ln >= 3:
            out[body + 8:body + 12] = struct.pack("<I", val)
            break
        i = body + ln * 4
    return bytes(out)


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

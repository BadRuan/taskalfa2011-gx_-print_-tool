# -*- coding: utf-8 -*-
"""LibreOffice 输入预处理：摘掉会让它陷入布局死循环的 Word 私有属性。

## 为什么需要这一层（2026-12-25 定位）

Word 做「页脚页码」的常见做法是插一个 VML 文本框，样式里带
``mso-fit-shape-to-text:t``（「调整形状以适应文字」）。LibreOffice 把它映射成
TextFrame 的自动增高，而文本框在**页眉/页脚**里时，形状高度参与页面可用高度：
排一页 → 文本框自动增高 → 页脚变高 → 正文可用高度变小 → 重排 → 页数变化 →
NUMPAGES 失效 → 再重排……形成布局死循环。

实测（10 页 / 66KB 的交接表 docx，见 tests 与 CHANGELOG）：

| 输入 | LibreOffice 转 PDF | 页脚页码 |
|---|---|---|
| 原文件 | 58.2s | 未渲染出来（循环中被放弃） |
| 摘掉该属性 | 2.2s | 正常显示 |

即 26 倍提速，同时修掉「页脚页码消失」这个正确性问题。

## 边界（为什么只改页眉/页脚）

- **只改** ``word/header*.xml`` / ``word/footer*.xml``。正文
  （``word/document.xml``）里的同名属性会真的改变版式（文本框按文字收缩/放大），
  摘掉会让文字溢出或裁切，所以绝不碰正文。
- 只处理 OOXML（.docx/.docm 等 zip 容器）。老式二进制 .doc/.xls/.ppt 不是 zip，
  原样交给 LibreOffice。
- 其它部件逐字节原样复制、压缩方式不变：LibreOffice 解析结果只差这一条属性。
"""
import logging
import os
import re
import shutil
import tempfile
import zipfile

log = logging.getLogger(__name__)

# Word 给 VML 文本框写的私有 CSS 属性名（「调整形状以适应文字」）。
FIT_SHAPE_ATTR = "mso-fit-shape-to-text"

# 属性整条（含值）从内联 style 里摘掉：`mso-fit-shape-to-text:t;`
_FIT_SHAPE_RE = re.compile(r"mso-fit-shape-to-text\s*:\s*[^;\"']*;?")

# 只匹配页眉/页脚部件（word/header1.xml、word/footer2.xml…），不含正文 document.xml
_HEADER_FOOTER_RE = re.compile(r"(?:^|/)(?:header|footer)\d*\.xml$")

# 需要预处理的扩展名：只有 Word 家族的 OOXML 用 VML 文本框做页脚。
_WORD_EXTENSIONS = frozenset({".docx", ".docm", ".dotx", ".dotm"})


def strip_fit_shape(css: str) -> tuple[str, bool]:
    """摘掉一段内联样式里的 ``mso-fit-shape-to-text``；返回 (新样式, 是否改动)。

    保留其余属性与顺序：只删该属性本身及其值，不重排、不加空白。
    """
    if FIT_SHAPE_ATTR not in css:
        return css, False
    new = _FIT_SHAPE_RE.sub("", css)
    return new, new != css


def _needs_strip(zin: zipfile.ZipFile) -> bool:
    """扫描页眉/页脚部件，判断是否含有该属性（只读这几部分，不整包进内存）。"""
    for name in zin.namelist():
        if not _HEADER_FOOTER_RE.search(name):
            continue
        try:
            text = zin.read(name).decode("utf-8")
        except (UnicodeDecodeError, zipfile.BadZipFile, KeyError):
            continue
        if FIT_SHAPE_ATTR in text:
            return True
    return False


def _rewrite(zin: zipfile.ZipFile, target: str) -> None:
    """把 zin 逐条复制到 target，顺带清洗页眉/页脚部件（流式，一次只持有一个部件）。"""
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if _HEADER_FOOTER_RE.search(info.filename):
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                if text is not None:
                    stripped, hit = strip_fit_shape(text)
                    if hit:
                        data = stripped.encode("utf-8")
            # 传 ZipInfo 而非文件名：保留原条目的名称/时间戳/压缩方式
            zout.writestr(info, data)


def prepare(src: str) -> tuple[str, str | None]:
    """把 ``src`` 预处理成 LibreOffice 友好的副本。

    返回 ``(转换该用的路径, 需要清理的临时目录)``：无需预处理时返回 ``(src, None)``。
    任何异常都退化成「原文件直转」——预处理是纯优化，不能反过来让转换失败。
    """
    ext = os.path.splitext(src)[1].lower()
    if ext not in _WORD_EXTENSIONS:
        return src, None
    try:
        if not zipfile.is_zipfile(src):
            return src, None
        with zipfile.ZipFile(src) as zin:
            if not _needs_strip(zin):
                return src, None
            tmpdir = tempfile.mkdtemp(prefix="lo-src-")
            # 文件基名必须是 conv*：LibreOffice 用输入基名生成输出名，调用方等的
            # 是 outdir/conv.pdf。
            target = os.path.join(tmpdir, "conv" + ext)
            try:
                _rewrite(zin, target)
            except Exception:
                shutil.rmtree(tmpdir, ignore_errors=True)
                raise
    except Exception:
        log.warning("OOXML 预处理失败，按原文件转换：%s", src, exc_info=True)
        return src, None
    log.info("已摘掉 %s（规避 LibreOffice 布局死循环）：%s",
                 FIT_SHAPE_ATTR, os.path.basename(src))
    return target, tmpdir

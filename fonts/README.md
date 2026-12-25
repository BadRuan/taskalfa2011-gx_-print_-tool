# fonts/ — 公文常用字体（打进后端镜像）

docx 等 Office 文档在容器里转 PDF 时，LibreOffice 按 fontconfig 解析文档引用的字体名。
镜像里原本只有 Noto Sans CJK，公文文档引用的 仿宋_GB2312 / 楷体_GB2312 / 方正小标宋 等
全部被替换成黑体风格的 Noto Sans，导致「上传文件字体显示不准确」。

本目录字体随镜像 COPY 到 `/usr/share/fonts/ziti/`（见 Dockerfile），构建时 `fc-cache` 建缓存。

## 字体清单（文件名 = fontconfig family 英文名）

| 文件 | family（英/中） | 公文用途 |
|---|---|---|
| FZXiaoBiaoSong-B05S.ttf | FZXiaoBiaoSong-B05S / 方正小标宋简体 | 红头、大标题 |
| FZXiaoBiaoSong-B05.ttf | FZXiaoBiaoSong-B05 / 方正小标宋_GBK | 同上（GBK 全字符集） |
| FZDaBiaoSong-B06S.ttf | FZDaBiaoSong-B06S / 方正大标宋简体 | 标题 |
| FangSong_GB2312.ttf | FangSong_GB2312 / 仿宋_GB2312 | 正文（公文标准） |
| FZFangSong-Z02.ttf | FZFangSong-Z02 / 方正仿宋_GBK | 正文（GBK 兜底缺字） |
| KaiTi_GB2312.ttf | KaiTi_GB2312 / 楷体_GB2312 | 批注、引文 |
| FZKai-Z03.ttf | FZKai-Z03 / 方正楷体_GBK | 楷体 GBK 兜底 |
| FZHei-B01.ttf | FZHei-B01 / 方正黑体_GBK | 一级小标题 |
| STZhongsong.ttf | STZhongsong / 华文中宋 | 标题/正文变体 |
| FZLiShu-II-S06S.ttf | FZLiShu II-S06S / 方正隶二简体 | 装饰性标题 |
| FZQiTi-S14S.ttf | FZQiTi-S14S / 方正启体简体 | 装饰性标题 |

## 69-ziti.conf — Windows 字体名别名

docx 常引用 Windows 字体名（宋体/SimSun、黑体/SimHei、楷体、仿宋、微软雅黑…），
镜像装到 `/etc/fonts/conf.d/69-ziti.conf`，把这些名字 prefer 到最接近的已装字体
（宋体→Noto Serif CJK SC、黑体→方正黑体、楷体→楷体_GB2312、仿宋→仿宋_GB2312…）。

## 维护说明

- 来源：工作区根目录 `ziti/`（2026-12-25 拷入，重命名为 ASCII 族名，内容未改动）。
- 体积约 87MB，直接进 git（无 LFS）；更换/新增字体后需重建镜像并重跑 `fc-cache`。
- 授权：方正系列字体为商业授权字体，本项目仅限内部局域网部署使用，不随服务对外分发。

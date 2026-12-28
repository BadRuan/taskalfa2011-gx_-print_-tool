# 更新日志

本文件记录 **后端（taskalfa-print）** 的变更，格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。
面向使用者的网页端更新日志见前端 `print_vue/src/data/changelog.ts`（内容同源）。

## [Unreleased]

### Added

- `GET /api/stats`（`app/routers/stats.py` → `jobs.stats()`）：给前端「数据总览」卡的累计值 `{print_count, sheets, devices}`。口径：`print_count` 只算**实际打出去**的作业（`status=done`，排队中/失败/未打印不算）；`sheets` 是这些作业的**实体纸张数**——双面（`long`/`short`）两页算一张、再乘份数；`devices` 是**全部记录**（不限状态）里按来源 IP 去重的台数，排除 `-`/空/非字符串。作业成功时把 `sheets` 随 `done` 一起落库（`jobs.db` 新增 `sheets` 列，老库由 `_ensure_columns` 自动补），老记录无该列值时由 `pages`/`duplex`/`copies` 现场推导，升级后总览不断崖。聚合走内存 `_jobs` 而不是 SQL `SUM`/`COUNT`（内存才是最新权威：`_update` 写库失败时内存仍对，走库会让总览与打印历史对不上），锁内只拷快照、锁外一次 O(n) 遍历。测试：`StatsTests` 7 条（空库/只算 done/双面按张/老记录推导/设备去重/成功写 `sheets`/失败不写）+ HTTP 层 1 条（三键为 int 且 `cache-control: no-store`），后端用例 265 → **273**。
- `tests/test_runtime.py`：补上此前**完全没有覆盖**的运行时路径（10 条用例）——`db._migrate_json` 的 jobs.json→SQLite 迁移与幂等性、`jobs._worker` / `_cleanup_loop` 在异常后不退出循环、`main.lifespan` 的启动顺序（先初始化存储再起 4 条 daemon 线程）、`preview.purge_previews` 只删过期目录、`printer._fetch_status` 的三条真实分支（端口不通 / 端口通但 SNMP 超时 / 全通）、`jobs.init_storage` 把中断作业归一为 error。每条用例都做过定向变异验证（把被测逻辑改坏后必须转红），不是「断言 True」的空壳。
- `app/models.py`：`PerPageEntry` / `JobRecord` / `StoredJob`（TypedDict + NotRequired）与 `JobWire` 别名，把作业记录的形状写成类型，而不是散落在函数签名里的裸 `dict`。

### Changed

- **作业记录全链路补类型**：`jobs._jobs`、`_save`、`_push_job`、`enqueue`、`job_view`、`match_filters`、`list_jobs`、`submit_*`、`db.save_job` / `load_all_jobs` / `_row_to_dict` / `_dict_to_values` 一律标注 `StoredJob` / `JobWire`。`submit_print` 里对 `existing` 的空值处理改为显式局部变量，不再依赖「`job_id` 非空 ⇒ `existing` 非空」的隐式推理。
- **wire 层仍是 `Any`，且写清了原因**：`schemas.JobView` 全部字段保持 `Any` 不是偷懒——pydantic 会按注解 coerce（`True`→`1`、`1`→`1.0`、tuple→list），一旦给 wire 写具体类型，前端收到的字节就不再等于作业记录本身。`app/schemas.py` 与 `app/models.py` 的模块注释里写明了这三条理由。
- **异常不再被吞**：`jobs.py` 的 8 处 `traceback.print_exc()` 改为 `log.exception(...)`（带 job_id/阶段，走 `app` logger，`podman logs` 可见）；`preview.purge_previews`、`jobs._cleanup_partials`、`_process_job` 清理中间产物的裸 `except: pass` 改为 `except OSError` + warning（带 exc_info）；`printer._status_loop` 的 `except: pass` 改为 warning。
- `printer._fetch_status` 的逐轮探测失败用 **debug** + traceback 记录，而不是 warning：打印机离线是常态、状态轮询 5 秒一轮，用 warning 会把日志刷满；真正的意外由 `_status_loop` 的 warning 兜底。这是「不静默」与「不刷屏」之间的显式取舍。
- `jobs.init_storage` 恢复中断作业时不再**持锁写库**：锁内只改内存并收集待更新列表，SQLite 提交移到锁外，与 `_update` / `_push_job` 的既有约定一致。

### Removed

- 死代码（生产链路早已不再调用，只有测试还引用，等于一边无人使用一边要维护）：
  - `conversion.patch_duplex` / `patch_s_field`（bytes 包装版；生产用的是 `_patch_duplex_buf` / `_patch_s_buf` 的 mmap 就地版本）；
  - `conversion.concat_rasters`（逐页渲染改成边渲边写文件 + 拼接后就没用了）；
  - `sending.send_to_printer`（打印链路只走 `send_file` 流式发送）；
  - `db.delete_expired`（纯别名，历史记录不再按行删除）。
- 对应测试改为直接打生产路径：KPSL 块修正测 `_patch_*_buf`（含「未命中返回 False」），9100 发送测 `send_file`（临时文件 + `FakeSock`）。

### Fixed

- `tests/test_functions.py` 的「分块发送一字节不差」用例此前载荷是 `b"KPSL" + b"\x01" * …`，可读性差且容易被误读成空串；现改为显式转义并保留 2 MiB+123 字节，确保真的跨过 `READ_CHUNK`（1 MiB）分块边界。同时删掉测试文件里重复的一行 `from app import config`。

### 测试

- 后端用例 257 → **265**（删掉 2 条已无对应实现的 concat 用例、新增 10 条运行时用例）；宿主 `.venv` 下 `Ran 265 tests ... OK (skipped=18)`，容器内（gs/pdfinfo/libreoffice 齐备）全量真跑。

- **旋转后是否撑满纸张**（`rotate_shrink`，逐页参数，缺省 `0` = 撑满）：转 90°/270° 时**设备盒跟着换向**（A4 可打印区 571×822 → 822×571），内容仍按 100% 渲染。旧实现不管旋多少度都把设备盒钉在竖版，靠 `min/max`（A4 ≈ 0.707）把内容缩小后居中，于是「点一下右转，出纸内容缩成 71%」。想要旧行为传 `rotate_shrink=1`（纸不变，内容缩到纸内）；180° 不换向，两种模式等价。
- 接口：`POST /api/preview`（表单 `1/0`）、`POST /api/preview/<token>/settings`（JSON 布尔）、`POST /api/print`（直传文件路径 + token 路径以预览 `meta.json` 为权威）均接受 `rotate_shrink`；`preview_payload` 回显它。
- `jobs.db` 新增 `rotate_shrink` 列（`INTEGER DEFAULT 0`，老库由 `_ensure_columns` 自动 `ALTER TABLE` 补；老记录读出来是 `False` = 撑满，与新默认一致）。`update_preview_record` 的白名单同步加上它，否则就地重渲染后历史里那条未打印记录会一直显示旧值。
- 测试：新增 14 条——`sheet_box`/`sheet_geometry` 换向（含 A3、180°、shrink 模式）、设备盒参数、变换矩阵的首尾 translate、撑满不乘 min/max、逐页 `rotate_shrink` 归一/合并/覆盖、响应几何字段、db 往返与老库默认、`meta.rotate_shrink` 透传并落库、`update_preview_record` 同步；另有**真 gs 断言**：整页涂黑的 A4 转 90° 后墨色覆盖 > 99%（缩小适应 < 90%）、内容中心落在纸面中心（四种旋转逐个量，锁定 `translate` 量）、预览 PNG 与出纸同向、全局/逐页两条路径在 `rotate_shrink` 下仍逐字节一致。另加混合横竖页的页头步进用例（`patch_raster_header` 按每页自己的 `bpl×height` 走）、老 meta 强制重画、无旋转时切 `rotate_shrink` 不重画。

- `/api/jobs` 支持**服务端筛选**：`status`（枚举）/ `paper` / `duplex`（枚举）/ `client_ip`（子串，忽略大小写）/ `q`（文件名子串，忽略大小写）/ `date_from` / `date_to`（`YYYY-MM-DD`，**本地时区日历日**，含当天）。多个条件 AND；非法枚举或日期直接 **400**（不静默返回空结果——静默最坑，用户以为筛过了）。筛选实现为纯内存比对（`jobs.match_filters`），与前端旧逻辑逐项对齐（含“晚上 23:30 仍属当天，不被 UTC 截断”）。
- `/api/jobs` 响应新增两个字段：`total`（**命中筛选条件**的总条数，以前只在传 `limit` 时给，现在总是返回）与 `papers`（**全库**去重纸张名，供筛选下拉——必须不随筛选收缩，否则筛窄后用户退不回来）。`limit` 仍未仅传时才回显，旧调用方不受影响。
- 测试：筛选语义 8 条 + 筛选与分页组合 5 条 + HTTP 层筛选/非法值 2 条，共 15 条新用例。

- `app/logging_setup.py` + `config.LOG_LEVEL`（默认 `INFO`）：给 `app` 这一个父 logger 挂 handler 并关掉 `propagate`，让 `logging.info` 真的出现在 `podman logs` 里。uvicorn 只给自己的 logger 挂 handler，root 仍是 WARNING 且无 handler，此前「转换缓存命中」「已摘掉 mso-fit-shape-to-text」「从 SQLite 恢复 N 条」这类 INFO 日志**一条都看不到**（只能看到 warning/exception，恰好都是出事了的分支）。幂等、不动 root、不影响 uvicorn 访问日志；`LOG_LEVEL=WARNING` 即回到旧观感。
- 测试：发送安全 6 条（部分发送不重试、零字节重试、空数据不重试、文件缺失快速失败、部分写入不丢字节）+ 日志 4 条，共 10 条新用例。

- **单次打印的资源闸门**（`config.MAX_PRINT_PAGES` 默认 200 页、`MAX_RASTER_BYTES` 默认 2 GiB，均可用环境变量覆盖）：打印链路会先把整份文档写成 CUPS 光栅（A4@600dpi 8bpc ≈ 32.6 MB/页、A3 ≈ 66.5 MB/页）再转 KPSL，此前**没有任何上限**——200 页 A4 就是 6.5 GB，能把 `/data` 写满（写满后 SQLite 写失败只在日志里嚽掉，历史会静默丢失）。现由 `conversion.check_print_budget` 在写入任何中间文件前卡页数、体积与磁盘余量（光栅+KPSL 双份 + 256 MB 余量），超限返回 400 中文提示（「请拆分后分次打印」）。token 路径在提交时先卡一次（不入队、不落 error 记录），worker 里再卡一次（盖住直接传文件上传的路径）。
- **多帧图片的帧数/累计像素双闸门**（`MAX_IMAGE_FRAMES` 默认 50、`MAX_IMAGE_TOTAL_PIXELS` 默认 2 亿）：旧实现只靠 Pillow 的**单帧**像素上限，而多页 TIFF/GIF 会先把所有帧 `copy()+convert("RGB")` 驻留内存（单帧 600 dpi A3 约 100 MB），300 MB 上传额度内就能把内存吃干。现在边迭代边累加预算，超限抛中文 `JobError`。
- `jobs.db` 新增 `scale` 列（老库由 `_ensure_columns` 自动 `ALTER TABLE` 补上）：全局缩放是预览的几何权威，必须随作业持久化。
- 测试：打印主链路（此前**零覆盖**）新增 46 条回归用例，后端共 208 条——页面预算闸门 7、几何等价 5、光栅流式写入 2、滤镜调用+S/C 块就地修正 5、9100 分块发送/重试/失败 5、`_process_job` 状态机 6、并发入队 3、分页排序 4、锁外持久化 1、多帧图片 3、`job.pdf` 上传、预览锁回收、meta scale 透传等。其中一条用**真 ghostscript** 断言「全局路径与逐页路径产出逐字节相同的栅格」。

- **文档转换缓存**（`conversion.conv_cache_key` / `cache_fetch` / `cache_store` / `purge_conv_cache`）：以「文件内容 SHA-256 + 缓存 schema + LibreOffice 版本」为键，把 Office 文档转出的 PDF 落到 `DATA_DIR/conv-cache/<前两位>/<键>.pdf`。同一份文件重复出现（预览 token 过期后重传同一文件、多人打印同一份表、重印）不再进 LibreOffice：实测该文档 1.24s → **0.000s**（拷贝 864KB 成品）。产物超过 32MB 不入缓存；命中即刷新 mtime，`jobs._cleanup` 按 `KEEP_DAYS` 回收长期未命中的条目。键里带 LibreOffice 版本与 schema，镜像重建换了 LO 或改了转换逻辑都不会复用旧产物。
- `app/services/ooxml.py`：LibreOffice 输入预清洗，摘掉页眉/页脚部件里 Word 私有属性 `mso-fit-shape-to-text`（详意见 Changed）；预处理副本以 `conv*` 命名放在临时目录（LibreOffice 用输入基名生成输出名，调用方等的是 `conv.pdf`），用完即删，任何异常都降级为「原文件直转」。
- 测试：预处理 7 项（只摘目标属性、其余样式与其它部件逐字节不变、正文同名属性不触发、坏/截断 zip 与二进制 .doc 降级、`to_pdf` 确实把副本交给 LO）+ 缓存 5 项（键只看内容、schema 失效、读写往返、超限不入库、按 mtime 回收、目录缺失不抛），共 12 条新回归用例。

- 上传扩展名白名单：`config.SUPPORTED_EXTENSIONS` 收拢 PDF / PS / Office / 图片四类，非白名单文件在进 ghostscript 或 LibreOffice 之前即返回 400 中文提示（`conversion.check_extension`）；不再把任意扩展名交给复杂解析器。
- Pillow 解压炸弹护栏：`config.MAX_IMAGE_PIXELS`（2 亿像素）在 `Image.open` 前生效，超大图片返回 400 而非把内存吃完。
- `/api/jobs` 支持可选分页：`?limit=&offset=`（`limit` 上限 1000），分页时额外返回 `total`/`limit`/`offset`；**不传 `limit` 时行为与旧版完全一致**（全量、无 `total` 键）。
- `requirements.txt`：Python 依赖从 Dockerfile 单行 `pip install` 抽出来并加上版本区间（`>=` 当前实测版、`<` 下一主版本），镜像重建不再无约束拉新版本。
- 测试：扩展名白名单 5 项、损坏图片 2 项、日志解析 3 项、分页 2 项，共 12 条新回归用例。
- 回归测试：预览建档 → 带 `job_id` 打印「一个文件一条记录」（`submit_print` 函数级 + `POST /api/print` 接口级各一条），防止「预览留的未打印记录 + 打印新建记录」双记录回归。
- `per_page` 落库（`jobs.per_page`，JSON 文本）：此前逐页旋转/缩放只存在于内存与预览 `meta.json`，重启后从 SQLite 恢复的记录没有这项设置。
- **来源 IP 改为客户端在局域网里的真实地址**：`deps.client_ip` 从「XFF 首跳」改为取**最后一跳**（nginx 用 `$remote_addr` 覆盖写入，旧版 nginx 的追加式也成立），客户端自带的首跳一律不采信（此前随手带一个 `X-Forwarded-For: 1.2.3.4` 就能伪造历史记录里的来源）；不再接收前端上报的 `client_ip` 表单字段（字段仍被忽略，旧前端兼容）。非 IP 的直连 host（TestClient/unix socket）记为 `-`，不再把 `"testclient"` 这类字符串写进库。
- 错误响应体新增机器可读 `code` 字段：`{"error": "中文说明", "code": "preview_expired"}`。客户端不再靠中文文案分支（文案一改就静默失效）。已登记：`bad_request` / `payload_too_large` / `preview_invalid` / `preview_expired` / `record_not_found` / `record_conflict` / `not_found` / `busy` / `internal_error`，清单见 `app/errors.py` 表头。
- 测试：老库补列迁移、`per_page` 往返读写、错误码 6 种、token 打印后的上传清理，共 5 条新回归用例。
- 公文常用字体随镜像安装：`fonts/` 目录 11 款（方正小标宋/大标宋/仿宋_GBK/黑体_GBK/楷体_GBK/隶二/启体、仿宋_GB2312、楷体_GB2312、华文中宋）COPY 进 `/usr/share/fonts/ziti`，构建期 `fc-cache`；docx 引用的真名（含中文名）直接命中，转换出的 PDF 按真名嵌入字体（pdffonts 验证）。
- `fonts/69-ziti.conf` fontconfig 别名：宋体/SimSun/新宋体 → Noto Serif CJK SC（新增安装 `google-noto-serif-cjk-fonts`），黑体/SimHei → 方正黑体，楷体/KaiTi/华文楷体 → 楷体_GB2312，仿宋/FangSong/华文仿宋 → 仿宋_GB2312，微软雅黑/等线 → Noto Sans CJK SC，隶书 → 方正隶二；此前这些名字全部被 LibreOffice 静默替换成 Noto Sans，公文版式失真。
- LibreOffice 启动预热 `conversion.prewarm_libreoffice()`：lifespan 后台线程用最小 docx 跑一次真实转换，把冷启动踩热（实测冷 4.3s vs 热 1.0s）；幂等、无 LO 环境秒回、失败只记日志。
- 测试：预览批量分组/批量与逐页字节一致/per_page 分段、LO 预热幂等、字体 conf 静态检查与 Dockerfile 字体安装防回归，共 8 条新用例。
- 预览 PNG 并行切段渲染：同一段内 effective 参数相同的连续页先合并为一次 gs 调用，再把总页数按 CPU 均分成 2–4 段并行渲染（`preview._split_for_parallel` / `_render_runs`，配全局 gs 并发槽，防止多个上传叠加成十几个 gs 进程）。实测 12 页 300dpi 彩色扫描件 **2.83s → 1.02s**，12 页矢量文档 259ms → 119ms；端到端 `POST /api/preview`（11.5MB、13 页扫描件，含上传）1.2s。3 页以内的短文档不切段（多起一个 gs 进程的解析开销大于并行收益）。
- 新增 `POST /api/preview/<token>/settings`：**就地重渲染**，不重传文件。JSON 载荷 `paper` / `fit_to_page`(或 `fit`) / `pages` / `rotate` / `scale` / `per_page` / `job_id`；服务端读 token 目录下已转换好的 `job.pdf` + `meta.json`，只重画 effective 参数真正变化的页。实测扫描件单独转一页 **0.28s**（端到端含网络 0.30–0.35s；旧路径要把整份 11.5MB 文件重传 + 重转 + 重画 12 页，约 3s 起）。token 过期 → 404 `preview_expired`；起始页超界 → 400（与打印链路 `resolve_pages` 同义）。
- `meta.json` 新增 `count`（总页数，就地重渲染算范围时不再重跑 pdfinfo）与 `rev`（修订号，诊断用）；老 meta 缺 `count` 时回退读一次 PDF 页数，向后兼容。
- 预览图片 URL 带**逐页**版本号 `?v=<该页文件 mtime_ns>`：重画过的页换 URL（全站 `cache-control: no-store`，URL 不变的话浏览器会一直显示旧图），没重画的页 URL 保持不变，浏览器不会为它们重新发请求。
- `preview_payload()` 统一两条路径的响应构造，响应体补齐 `rotate` / `per_page` 回显字段。
- `jobs.update_preview_record()`：就地重渲染后把 `paper`/`fit`/`rotate`/`pages`/`per_page` 同步到那条「未打印/出错」记录（历史页不会一直显示最早的参数），已流转的记录绝不修改。
- 测试：就地重渲染（只重画变化页 / 缺图补画 / 范围变化 / 参数未变不起 gs / 过期 / meta 损坏 / 起始页超界）、逐页聚合、并行切段覆盖、`merge_settings` 归一、记录同步与状态不可改写，以及新端点的 200/404/400，共 23 条新用例（含并行分支、渲染失败清理、非法 pages 类型、来源 IP 取最后一跳）。

### Changed

- 文档：故障排查表补一行「页面能打开但 `/api/*` 全 502」——后端容器重启/重建换 IP 后，旧版 nginx 只在启动时解析上游名就永久失联（实测 2026-12-28）→ 重启 `print-web` 恢复；前端 `v2.11.1` 起改为变量式上游 + 启动时生成 resolver，后端换 IP 最多 5 秒自愈。细节见 `print_vue/README.md`「nginx 反代要点」。

- **旋转的默认几何变了（行为变更）**：以前「转 90°」= 纸张方向不变、内容缩到 71%；现在是纸张跟着换向、内容仍 100%。
- **旋转后的平移补偿修正（影响 90°/180°/270° 的既有用户）**：`/PageOffset` 是在 `BeginPage` 变换**之后**施到整页上的（不随内容旋转），而 A4 的可打印边距 (12,10) 左右不等，旧公式不补这一项 → 实测 90° 偏 2pt、**270° 偏 22pt、180° 偏 24pt**（一边被裁、一边留白，左右转结果还不一样）。现在 `page_transform` 用「设备盒中心 − PageOffset 实际效果」作首 translate、用「可打印区中心」作尾 translate，四种旋转都把内容摆到纸面中心（真 gs 像素断言锁住）；`fit=True`（`-dPDFFitPage`，不下发 PageOffset）不做补偿。
- 预览响应里的 `paper_pt`/`content_pt`/`margin_pt` 一并换向，否则界面文案会和缩略图各说一套。
- `apply_settings` 用「影响画面的部分」判断要不要重画（`_geom_key`）：`rotate_shrink` 只在 90°/270° 生效，rotate 为 0°/180° 时切换它不再把最多 12 页白白重画一遍。

- 文档：把「`podman-compose up` 会在你没传 `--build` 时也重建镜像」的完整因果写进 README——判断依据是**源码 mtime vs 镜像时间**，而 `git checkout`/合并分支会刷新 mtime；两条重建路径都走 OCI 构建、静默丢失 HEALTHCHECK。补上「每次 checkout/合并后重新 `--format docker` 构建」与「用 `podman image inspect … Created` + `podman inspect … Healthcheck` 双重核对」的可复制命令，以及日常运维表里的 HEALTHCHECK 自检行。

- **打印链路全流式化，内存不再随页数增长**：① `pdf_to_raster` 逐页分支改成边渲边写文件（旧实现先收进 `parts` 列表再 `concat_rasters` 复制一遍，峰值是成品的 2~3 倍）；② `patch_raster_header` 改用 `mmap` 就地改每页 4 个字节（旧实现 `bytearray(f.read())` 整份读入再全量回写）；③ `raster_to_kpsl` 让滤镜直接写目标文件，再用 `mmap` 就地修正 S/C 块（旧实现收 PIPE + 两次整份复制）；④ 新增 `sending.send_file` 按 1 MB 分块发送（旧实现 `f.read()` 再发）。结果：峰值内存从「成品 3 倍」降到「一页 + 1 MB」，200 页作业不再依赖机器内存。
- **打印几何与预览统一**：`pdf_to_raster` 新增唯一命令构造函数 `_raster_cmd`，全局路径不再交换设备盒、不再发裸 `rotate`，改为与预览/逐页路径共用 `page_transform`（纸张盒恒定 + 绕中心变换）。实测（真 gs）同一参数下两条路径产出的光栅**逐字节相同**。
- **全局缩放不再丢**：`submit_print` 从预览 meta 读 `scale` 并落库，`_process_job` 透传给渲染层。此前「预览缩到 80%」打印时按 100% 出纸。
- `_update` / `_push_job` 的 **SQLite 提交移到锁外**（锁内只做内存更新 + 快照）：每个作业 4~5 次状态变更都要建连接 + fsync，此前持着全局 RLock 做磁盘 I/O，4 秒一次的 `/api/state` 轮询会在它后面排队。
- `list_jobs` 排序移出锁，且小 `limit` 走 `heapq.nlargest`（O(n log k)）：`/api/state` 每 4 秒轮询只要 30 条，不再把几千条全排一遍。
- `/api/test` 不再每次都重跑 gs 生成测试页（内容写死，加锁生成一次后复用），且每个作业拷一份到自己的目录（不再共用 `JOBS_DIR/testpage/test.pdf`）。
- 作业失败后用 `_cleanup_partials` 回收 `page.raster`/`job.kpsl`/`conv.pdf`/`merged.pdf`/`src*`：失败率最高的大文件不该占着盘到 `KEEP_DAYS`。
- **docx 文档转换提速 30 倍以上（58.2s → 1.24s），预览端到端 60.1s → 1.95s**。根因是 Word 用 VML 文本框做页脚页码时带 `mso-fit-shape-to-text:t`（「调整形状以适应文字」），LibreOffice 把它映射成 TextFrame 自动增高，而文本框在页眉/页脚里时形状高度参与页面可用高度，于是形成「排版 → 页脚变高 → 重排 → 页数变化 → NUMPAGES 失效 → 再重排」的布局死循环。现在转换前由 `ooxml.prepare` 把这一个属性摘掉，版式、字号、位置都不变（页脚文本按文本框原尺寸渲染）。实测（10 页/66KB 交接表，实际 26 页）：

  | 路径 | 转换耗时 | 预览端到端 |
  |---|---|---|
  | 修复前 | 58.2s | 60.1s |
  | 修复后首次 | 1.24s | 1.95s |
  | 修复后命中缓存 | 0.00s | 0.35s |

  只摘页眉/页脚里的该属性：正文（`word/document.xml`）里的「适应文字」是会真改版式的属性（摘掉会让文字溢出/裁切），一律不动。老式二进制 .doc/.xls/.ppt 不是 zip，原样交给 LibreOffice。
- **预览渲染改为批量**：旧实现每页起一个 gs 进程并用 `-dFirstPage=N -dLastPage=N` 单页渲染，每个进程重新解析整份 PDF（12 页文档解析 12 遍）；现由 `preview.group_runs` 把 effective 参数相同的连续页合并为一次 gs 调用（`%d` 输出再改名为绝对页号），12 页合成文档 1.50s → 0.57s 且输出字节一致，端到端 `POST /api/preview` 12 页 PDF 0.89s；有 per_page 逐页差异时按差异边界分段、段内仍批量，WYSIWYG 语义不变。
- `POST /api/preview` 的预览生成与记录建档并行：`build_preview` 与 `submit_preview_job` 目录/数据互不相干，改 `asyncio.gather(return_exceptions=True)` 并发跑线程池，大文件省一次串行落盘；渲染失败时等建档落地后回滚（见 Fixed）。
- LibreOffice 转换全局串行（`conversion._lo_lock`）：同一 UserInstallation 不允许多个 soffice 进程，预热线程/并发上传/用户转换不再互踩；预热用非阻塞获取，用户请求绝不排队等预热。
- `PRAGMA journal_mode=WAL` 只在 `init_db()` 设一次，不再每条连接都执行：WAL 是库文件级持久设置，原来等于每次连接都发起一次写事务。
- `init_db()` 增加老库补列（`ALTER TABLE ... ADD COLUMN`）：`CREATE TABLE IF NOT EXISTS` 不会给已存在的表加列，v2.0.2 时期建的 `jobs.db` 若缺 `per_page`，升级后写记录会直接 `no column named per_page` 而整条存不进去。
- token 打印完成后清理预览阶段落的原始上传（记录只引用 `job.pdf`）：此前每个「预览→打印」的文件都会在作业目录里留一份原始上传，最长压 30 天。
- **容器内监听端口改为固定常量**：`config.WEB_PORT` 移除，改为 `config.APP_PORT = 8080`（不读环境变量）。`WEB_PORT` 今后**仅**表示 compose 的宿主发布端口。此前两者同名，若把它补进 compose 的 `environment:` 会让 HEALTHCHECK 探错端口，容器永久 `unhealthy`。
- Dockerfile 的 HEALTHCHECK 直接探 `127.0.0.1:8080`，不再读环境变量。
- 存储初始化从模块导入期移到应用启动期：新增 `jobs.init_storage()`，由 `app.main.lifespan` 显式调用；`preview.ensure_dirs()` 同理按需建目录。导入 `app.services.*` 不再要求 `DATA_DIR` 可写。
- 访问日志降噪改为匹配渲染后的日志文本（`parse_access_line`）、不再依赖 `record.args` 下标，uvicorn 升级不会让它静默失效；无法解析的消息一律放行。
- `patch_raster_header` 的页头合理性上限从 200000/400000 收紧到 40000（实际链路 A3@600dpi 约 9638），并让 `jobs` 侧检查“改到几页”以在页头错位时留下日志。
- `docker-compose.yml` 的 `build` 由写死绝对路径改为相对 `context`（`..` / `../print_vue`），换机器/换用户名不再失效；`PRINTER_IP`/`PRINTER_PORT`/`DATA_HOST_DIR` 支持环境变量覆盖。

### Fixed

- **`raster_to_kpsl` 同名函数被定义了两次，流式版被旧的内存版静默覆盖**：`conversion.py` 里先是流式实现（滤镜直写目标文件 + `mmap` 就地改 S/C 块），紧接着又定义了一遍旧的 PIPE 版（`subprocess.run(stdout=PIPE)` → `patch_s_field` 复制 → `patch_duplex` 再复制）；Python 后者覆盖前者，于是「峰值内存 = 一页 + 1 MB」的承诺实际变成「成品 3 倍」，而按 `MAX_RASTER_BYTES` 闸门放行的作业在 KPSL 阶段可能 OOM。现删掉旧实现，并加两条防回归用例：源码里该符号只能出现一份、滤镜的 `stdout` 不得是 `PIPE`（旧用例只断言返回字节数，两种实现都能过 → 假通过）。

- **`_send_chunks` 不处理 `send()` 的部分写入**（静默丢字节）：`socket.send` 允许只写一部分（对端接收缓冲满/窗口限制），旧实现把返回值当成“这一片写完了”直接进下一片，中间那段字节就丢了——打印机收到缺字节的 KPSL（错页/花屏），而服务端报成功。现在把返回的 n 减到 0 为止。新增“每次只写 7 字节”的套接字回归用例。
- 待发送文件不存在/不可读时不再耗掉 10 秒重试：先查文件再连打印机。
- **重复打印（双击「开始打印」出两张纸）**：`job_id` 的「校验 status → 置 pending → 入队」原本跳锁（校验在 `submit_print`、入队在 `_push_job`），两个并发请求都能通过 `RecordConflict` 守卫 → 同一 id 两次入队、同一份文件打两遍，而历史只剩一条记录。现三步收进同一个临界区，并额外判重队列。
- **上传文件恰好叫 `job.pdf` 时预览必败**：`build_preview` 先拷贝后无条件删原文件，而当上传的就是 `job.pdf`（PDF 直接透传）时，`pdf` 与 `target` 是同一路径 → 唯一副本被删 → pdfinfo 失败 → 用户看到「文件已损坏或不是有效的 PDF」。现跳过同路径删除。
- **`purge_previews` 弹掉正在使用的 token 锁**：目录超 24h 被回收时，若某请求正在 `apply_settings` 里跑 gs（持锁中），弹掉后新请求会拿到一把**新锁**，两条线程就能同时读改写 `meta.json`。现只回收未持有的锁。
- **修复长文档被静默截断**（比慢更严重）：布局死循环里 LibreOffice 会放弃并只导出已排好的前几页——同一份文档修复前输出 **10 页**（`/api/preview` 也报 `pages: 10`），修复后输出 **26 页**，正文文本量 14KB vs 37KB。也就是说此前打印这份交接表会**丢掉 16 页**（含「本表一式肆份…」结尾页），用户拿到的纸是残缺的。
- **修复页脚页码不渲染**：同一路径下 LibreOffice 最终没能画出页脚文本框，出纸没有「第 X 页 共 Y 页」；摘掉该属性后页脚正常，页码（`PAGE` 字段）与总页数（`NUMPAGES`）都正确。
- 就地重渲染的 `meta.json` 改为**原子写**（临时文件 + `os.replace`）：进程中断时不会留下半份 JSON，否则该预览会直接变成「已过期」。
- 批量渲染的临时文件（`b<起始页>_<序号>.png`）改为 `finally` 清理：gs 失败或改名缺文件时不再残留，避免下次同名起始页渲染把陈旧图当成新产物。
- 预览目录清理时顺带回收该 token 的渲染锁，长期运行不再让锁表只增不减。
- 设置接口的 `pages` 非法类型（数组/数字/布尔）改为 400：此前 `coerce_range` 对非字符串静默返回 None（等于把用户拼错的页码当成「全部页」重画），而记录同步又用原始值调 `parse_pages` 直接 `AttributeError` → 渲染已落盘却给客户端一个裸 500。
- 设置接口的记录同步改用渲染时**归一/夹取后**的范围（`1-999` 在 5 页文档上记 `1-5`，不再是原始输入），且整段构造 + 写入都包进 try（与注释承诺一致，失败只记 warning）。
- 设置接口补齐 POST 闸门与体积双层校验：挂 `deps.post_slot`（与其它三个 POST 端点一致），请求体按流累计 64KB 上限（chunked 也能挡住，不再只信 `Content-Length`）。
- 单页预览渲染也走「临时名 + `os.replace`」：此前 gs 中途失败会留下半截 PNG，而它 `isfile` 为真、mtime 已变，缺图补画逻辑永远修不了 → 之后一直显示破图。

- **预览失败不再残留幽灵「未打印」记录**：并行化后渲染失败时建档线程已落盘（用户拿到 400 且不知道 job_id，历史里永久多一条、重试再建一条）；现 `jobs.discard_preview_record` 在渲染失败后回滚仍为 unprinted 的行 + 作业目录 + 内存索引，已流转 pending/printing/done 的记录不碰。
- 批量渲染改名缺文件时抛中文 `JobError`（400）而非裸 `FileNotFoundError`（500）：gs 若改变 `%d` 编号语义，`pages=3-6` 类请求不会变成无提示的服务端错误。

- **修复 `podman-compose` 通过根目录软链起栈时的构建失败**：`OSError: Dockerfile not found in .../taskalfa-print/Dockerfile`。根因是 `podman-compose` 对软链的处理会把「软链所在目录的上一级」当基准，`context: ..` 因此多退一层。现改为 `${WORKSPACE_DIR}` 变量（默认值即当前部署路径），两种调用方式（根目录软链 / 仓库内直接）解析结果完全一致。
- 同时修正 `build.context` 指向：上一版把 context 改成工作区根，会让 Dockerfile 的 `COPY app/`、`COPY requirements.txt` 找不到源文件（它们相对于仓库根）。现 context 分别为 `${WORKSPACE_DIR}/taskalfa-print` 与 `${WORKSPACE_DIR}/print_vue`。
- 损坏图片不再以未捕获异常上浮成 500：`to_pdf` 的图片分支包 `JobError`，用户看到「图片文件已损坏或格式不受支持」而非「服务处理失败」。
- 预览 `meta.json` 解析失败时只回退几何参数、不再静默 `pass`：现在记 `warning` 并带堆栈，避免「打印与预览不一致」却无从排查。
- `experiments/offline_e2e.py` 修正端口语义：原先传 `-e WEB_PORT=18099` 但镜像 entrypoint 写死 8080，探测端口与实际不符；现统一用 `APP_PORT`。
- `read_upload` 拒绝 `Transfer-Encoding: chunked` 请求，并增加读取时的累计字节校验：原先只认 `Content-Length`，chunked 或伪造该头的请求可绕过 300 MB 上限。
- 预览图改用 `FileResponse` 流式返回（不再整文件 `read()` 进内存），并额外拒绝隐藏文件名（`.` 开头）。

### Security

- 上传体积检查双层化：请求头 `Content-Length` 快速拒绝 + 读流时累计字节数。
- **发送重试只允许「一个字节都没发出去」的失败**（`sending.SendError.sent`）：KPSL 是无事务裸字节流，已发出部分数据后重连重发等于给打印机“残稿 + 完整稿”，可能重复出纸/错页。已发出数据时立即报错并在消息里带上「已发 N 字节、未自动重试」，不再默默重试。
- 单次打印的页数/体积/磁盘闸门（见 Added）：没有上限时，一个请求就能把宿主机磁盘写满或把内存吃掉。
- 多帧图片的帧数与累计像素闸门（见 Added）：Pillow 的单帧像素上限拦不住「多帧 × 单帧上限」。

### CI

- 新增 `.github/workflows/backend-ci.yml`：push/PR 自动跑依赖安装、单元与接口测试、`compileall` 语法检查。此前 109 项测试只能靠人工执行。

### 历史待发布（v2.0.2 之后累积，本次一并纳入）

#### Added

- 接受前端上报的终端公网 IP：`reported_ip` 校验表单 `client_ip` 字段（仅接受合法 IPv4/IPv6，超长直接视为非法），非法或缺失时回退服务端来源 IP（XFF 首跳 / 直连）；打印、预览、测试三个端点均已接入。
- 上传即建档：预览提交时登记一条「未打印」记录，后续打印就地流转（不重复建档），文件签名一致时复用同一条，历史中一个文件一条。
- 逐页渲染设置：`per_page` 随预览 token 透传至打印渲染，单页旋转/缩放/适应纸张与屏幕预览几何一致（所见即所打）。
- `KEEP_DAYS` 支持环境变量配置（默认 30 天）。

#### Changed

- 历史记录长期保留；仅按文件年龄回收作业目录中的原始上传文件，不再删除数据库记录。
- 状态展示归一化：「已发送」改为「已打印」，新增「未打印」；历史记录读取时兼容旧文案。
- 纸张展示列只输出纸张（不再拼接精度）。

#### Fixed

- 作业过期只返回待回收 ID，不在查询阶段删除记录；`finished_ts` 缺失时回退 `created_ts` 计龄。
- 记录复用判断与字段更新置于同一把锁内，避免并发预览的半更新。

## [v2.0.2] - 2026-11-30

### Changed

- 作业存储从 JSON 文件（`jobs.json`）迁移到 SQLite（`jobs.db`），使用 stdlib `sqlite3`，零新依赖。
- 首次启动自动从 `jobs.json` 导入历史数据（一次性迁移），之后仅读写 SQLite。
- WAL 模式保障并发安全；内存 `_jobs` dict 仅作运行时缓存。

## [v2.0.1] - 2026-11-30

### Fixed

- Dockerfile 适配 FastAPI 重构：安装 `fastapi`/`uvicorn[standard]`/`pydantic`，ENTRYPOINT 改为 `uvicorn app.main:app`（原 `server.py` 已在 v2.0.0 删除但 Dockerfile 未同步）。
- pip 安装走清华 TUNA 镜像源（`pypi.tuna.tsinghua.edu.cn`），避免直连 PyPI 超时。

## [v2.0.0] - 2026-11-30

### Removed（破坏性变更）

- 网页界面从后端服务中移除（`app/ui.html`、`run.sh` 已删除），改由独立前端仓库 `print_vue` 提供。
  - **迁移指引**：8088 入口不变，旧书签无需修改；直接调用后端 8080 根路径 `/` 的脚本需改用 `/api/*`。

### Added

- `GET /api/jobs`：一次取回全量打印记录（前端「打印历史」页使用）。
- `docker-compose.yml` 双服务编排（print-backend + print-web），软链到工作区根目录，`podman-compose up -d` 一键起栈。
- 国内构建链路：dnf 走中科大 USTC 源，前端基础镜像走 `docker.1ms.run`，npm 走 `registry.npmmirror.com`。

### Changed

- 后端纯 API 化：只保留 `/api/*`，不再托管页面。
- 部署入口从 `run.sh` 改为 podman-compose（端口 8080 → **8088**，由 print-web 的 nginx 反代 `/api/` 并透传 X-Forwarded-For，打印来源 IP 记录真实局域网地址）。

## [v1.2.0] - 2026-11-23

### Changed

- 打印机状态秒开：后台自动刷新缓存，打开页面不再干等探测。
- 传错参数收到中文明确提示（如「份数超上限」），不再返回含糊报错。

### Fixed

- 含中文的文件名不再被错误拦下。
- 时间显示改用本机时区，不再差 8 小时。
- 页码范围所见即所得：填 1-3 就只打 1-3。

### Security

- 页码识别改用 pdfinfo 解析，堵上伪造 PDF 元数据的注入面。

### Added

- 离线端到端测试：假打印机 + 金标准比对，58 个用例全绿（v2.0.0 起 59 个）。

## [v1.1.0] - 2026-11-18

### Added

- README 补全部署指南：端口、目录映射、四种部署方式。
- 表格和演示文稿（LibreOffice 转换链）正确转换、正常打印；容器时区修正。

### Changed

- 打印数据迁移到独立目录 `/home/ruanfumin/Documents/Docker/tasklafa_print`，升级不再互相覆盖，旧记录不丢。

## [v1.0.0] - 2026-11-16

### Added

- TASKalfa 2011 局域网打印服务上线：打印指令直达打印机（LPD 9100）。
- 网页上传即打：预览、份数、单双面、纸张、页码范围等常用参数全支持。

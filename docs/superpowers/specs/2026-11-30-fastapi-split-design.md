# 后端 FastAPI 分层重构设计（方案 1）

日期：2026-11-30　状态：已批准（用户选定「分层 FastAPI 重写」方案）

## 背景与目标

- 用户需求（m00880）：「后端项目直接基于 python 的镜像，后端改成 fastapi 项目，直接从 fedora 构建太麻烦了。」
- 现状：`app/server.py` 1244 行单文件，stdlib `http.server`，打印管线（gs→CUPS raster→京瓷滤镜）、SNMP、作业存储全耦合在一起；镜像基于 `quay.io/fedora/fedora:latest` + dnf（USTC 源），构建链路脆弱。
- 目标：
  1. 后端改为 FastAPI 分层项目（router → service，pydantic 模型，全量类型注解）；
  2. 基础镜像换成 `python` 官方 slim 镜像（走 1ms 国内加速），apt 走 USTC 源；
  3. **API 契约完全不变**（7 端点），前端 `print_vue` 零改动；
  4. 打印管线逻辑（gs/LibreOffice/SNMP/京瓷滤镜）**原样平移**，不重写、不「优化」。

## 方案选型

| | 方案 1：分层 FastAPI（选定） | 方案 2：最小换壳 |
|---|---|---|
| 结构 | app/ 包 + routers/ + services/ + models | 单文件加 FastAPI 路由 |
| 工作量 | 中 | 小 |
| 与开发规范 | 符合「分层：api/router → service」 | 不满足分层要求 |

## API 契约（不变，7 端点）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查（也被容器 HEALTHCHECK 使用） |
| GET | `/api/state` | 打印机状态 + 最近作业（前端状态卡 4s 轮询） |
| GET | `/api/jobs` | 全量作业记录（打印历史页） |
| GET | `/api/preview/{token}/p{n}.png` | 预览页图 |
| POST | `/api/print` | 提交打印（multipart，可带 preview_token） |
| POST | `/api/preview` | 生成预览（multipart，返回 token + 页图 URL 列表） |
| POST | `/api/test` | 测试页打印（XFF 来源 IP 记录验证用） |

错误响应格式保持 `{"error": "..."}`，HTTP 状态码语义不变（400/404/413 等；错误方法返回 FastAPI 原生 405——经用户确认（开放模型保线级兼容），仅此项框架语义替代原 404/501）。
来源 IP 解析 `_client_ip` 语义不变：`X-Forwarded-For` 首跳优先（nginx 反代链）。

**线级兼容约束（用户拍板：开放模型保线级兼容）**：`job_view` 等响应体逐字节保持现状——`dict(job)` + `*_text` **全键透传**，未知字段不丢、不重命名；`pending` 作业**不输出** `finished_ts` 键（不是 `null`）。pydantic 模型一律 `model_config = ConfigDict(extra="allow")`（已知字段带类型校验，额外键原样透传），禁止封闭模型归一化 wire。理由：`print_vue` 只钉固定字段集，但 `GET /api/jobs` 另有「对接脚本」消费方，封闭模型会静默丢键破坏其契约。

## 目标目录结构

```
taskalfa-print/
  app/
    __init__.py
    main.py            # FastAPI 实例装配、生命周期（启动/停止后台线程）、异常→错误响应统一转换
    config.py          # DATA_DIR/PRINTER_IP/PRINTER_PORT/WEB_PORT/KEEP_DAYS/MAX_UPLOAD/RASTER_DPI 等常量与环境变量
    errors.py          # JobError 及业务异常定义
    models.py          # pydantic 响应模型（HealthResponse、StateResponse、JobView、PreviewResponse…），一律 extra="allow" 开放模型（见「线级兼容约束」）
    routers/
      health.py        # GET /api/health
      state.py         # GET /api/state
      jobs.py          # GET /api/jobs
      print.py         # POST /api/print、/api/test
      preview.py       # POST /api/preview、GET /api/preview/{token}/p{n}.png
    services/
      printer.py       # SNMP BER 编解码、snmp_get、_fetch_status/_status_loop/printer_status（原样平移）
      conversion.py    # _run/to_pdf/page_box/pdf_to_raster/patch_*/raster_to_kpsl/merge_pdfs/pdf_page_count/parse_pages/resolve_pages/parse_copies（原样平移）
      jobs.py          # _persist/_load/_cleanup/_cleanup_loop/_update/_worker/_push_job/enqueue/make_test_pdf/sanitize_msg/ job_view（原样平移）
      preview.py       # build_preview/render_preview_page/purge_previews
      sending.py       # send_to_printer/_send_once
  tests/               # 59 用例迁移：纯函数测试改 import 落点；HTTP 测试换 fastapi.testclient
  requirements.txt     # fastapi、uvicorn、python-multipart、pillow（均注明用途）
  Dockerfile           # python:3-slim + apt(USTC) + pip(USTC)
  docker-compose.yml   # 不变（build 目录即本目录）
```

## 测试策略

- 纯函数测试（BER、parse_pages、resolve_pages、parse_copies、fmt_ts 等）：仅改 import 路径（`import server` → 对应 service 模块），断言不变。
- HTTP 层测试：起真实 `ThreadingHTTPServer` 改为 `fastapi.testclient.TestClient`（httpx），同样打 7 端点；`snmp_get` 打桩方式不变。
- 5 个钉住旧 HTTP 层内部实现的用例，在新层复测同等语义（builder check 结论，我的决定）：
  - `MultipartTests`×2：手写 `email.parser` 解析被 FastAPI multipart 替代后，改为直接测多文件提取逻辑，保留语义——**任意带 filename 的 part 都算文件（字段名不限，前端用 "files"、测试用 "a.pdf" 都收）**、中文文件名不损坏、表单值 `.strip()`；
  - `LogMessageTests`×2：`/api/state`、`/api/health` 成功响应不进访问日志的降噪行为保留，落到 uvicorn 的 logging filter（可测的纯函数缝），断言平移；
  - `test_bad_content_length_400`：畸形 `Content-Length`（如 `abc`）由 uvicorn/h11 在协议层拒绝（400）；改为对真实 uvicorn 发原始 socket 断言「返回 400」这一行为存在，不再断言 JSON 错误体（那是 stdlib 手写响应的产物）。
- 测试态打桩与状态缝（`snmp_get`、`make_test_pdf`、`_jobs`/`_status_cache`/`_refreshing` 等）随模块落点同步改 import，语义不变。
- 完成标准 = 59 用例全绿**两级**：宿主 `python3 -m unittest discover`（gs/pdfinfo/LibreOffice 4 例自动 skip）**且**镜像内全真跑（README 现有 `podman run ... --entrypoint bash ... 'python3 -m unittest discover -s /app/tests -t /app -v'` 命令随新包布局更新）。镜像构建排在测试门之前，保证转换管线（本次平移风险最大的部分）被真实执行。

## Dockerfile 设计

- 基础镜像：`docker.1ms.run/library/python:3.12-slim`（国内加速；1ms 不可用时退 `quay.io`/USTC 文档注明）。
- apt：deb822 源换 USTC（`sed` 或直接写 sources），安装：`ghostscript poppler-utils psutils libreoffice-writer libreoffice-calc libreoffice-impress libcups2 fontconfig fonts-noto-cjk`。
- pip：`--index-url https://pypi.ustc.edu.cn/simple` 安装 requirements.txt。
- Pillow 从 dnf 包改为 pip 依赖（原 dnf `python3-pillow` 仅是预览渲染可选项，HAVE_PIL 降级逻辑不变）。
- rastertokpsl_A3 二进制：构建后 `ldd` 核验动态库可解析；若缺 libcups 系（libimage / libcupsimage）则补装并在 README 注明。
- ENTRYPOINT：`uvicorn app.main:app --host 0.0.0.0 --port 8080`（HEALTHCHECK 仍打 `/api/health`）。
- `--format docker` / `--http-proxy=false` 构建约束沿用现有注释。

## 兼容与迁移约束

1. jobs.json 数据格式不变，旧数据直接可读（`_load` 平移）。
2. 预览 token 机制不变：`POST /api/preview` 返回 token，`POST /api/print` 带 preview_token 复用已转 PDF。
3. 环境变量名不变（PRINTER_IP/PRINTER_PORT/TZ/DATA_DIR/WEB_PORT）。
4. 多文件按序合并成一个作业、页码范围 `1-4`/`3`/`2-`、600dpi 语义均不变。

## 风险

| 风险 | 缓解 |
|---|---|
| rastertokpsl_A3 在 Debian 系动态库不匹配 | 构建期 `ldd` 核验 + 缺库补装；实测打一页验证 |
| FastAPI multipart 与原手写 email.parser 行为差异（文件名、300MB 上限） | MAX_UPLOAD 校验保留；用例覆盖超限 413 |
| python:3-slim 镜像拉取（1ms 站点可用性） | Dockerfile 注释备选源；构建命令文档注明 |

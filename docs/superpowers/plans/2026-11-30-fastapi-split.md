# 后端 FastAPI 分层重写 + python 镜像 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把纯 stdlib 的 `app/server.py`（1246 行单文件）改写为分层 FastAPI 项目，镜像从 Fedora 换 `python:3.12-slim`，API 契约与前端零感知。

**Architecture:** `routers/` 只做请求/响应编排，业务逻辑原样平移进 `services/`（printer/conversion/jobs/preview/sending），`deps.py` 承载跨路由共享的 HTTP 依赖（来源 IP 解析、POST 并发信号量、multipart 提取）。pydantic 一律开放模型（`extra="allow"`）保证线级字节兼容。旧 `app/server.py` 在 Task 4 末删除。

**Tech Stack:** Python 3.12、FastAPI、uvicorn、python-multipart、pillow（可选预览）、pytest 不引入（沿用 unittest）；镜像 `docker.1ms.run/library/python:3.12-slim` + USTC apt/pypi。

**Spec:** [2026-11-30-fastapi-split-design.md](../specs/2026-11-30-fastapi-split-design.md)（已获用户批准，含线级兼容约束与测试策略裁定）

## Global Constraints

- API 契约 7 端点不变；错误体一律 `{"error": "..."}`；未知路由 404 体保持 `{"error": "未找到该接口"}` 字节级。
- 线级兼容（用户拍板）：`job_view()` 输出全键透传；pending 作业**不输出** `finished_ts` 键；pydantic 模型 `model_config = ConfigDict(extra="allow")`，序列化用 `model_dump(exclude_unset=True)`。
- `jobs.json` 数据格式不变；环境变量名不变（`DATA_DIR`/`PRINTER_IP`/`PRINTER_PORT`/`WEB_PORT`/`TZ`）；常量 `KEEP_DAYS=7`、`MAX_UPLOAD=300MB`、`RASTER_DPI=600`、`MAX_POST_CONCURRENCY=4`。
- `_client_ip` 语义不变：`X-Forwarded-For` 首跳优先。容器内监听端口沿用现状（`WEB_PORT`，默认 8080），nginx upstream 零改动。
- 分层：api/router → service，路由层不写业务逻辑；全量类型注解；异常统一在 `app/main.py` 转换；日志用 `logging`，禁止 `print`。
- 测试打桩约定：跨模块调用一律 `module.fn(...)` 形式（`from app.services import printer` + `printer.snmp_get(...)`），打桩目标 = 函数定义模块的全局名。
- 后台线程（状态轮询/清理）只在 FastAPI lifespan 启动；测试用 `TestClient(app)` **不进入 `with`**（不触发 lifespan），与现状"测试不起后台线程"一致。
- 镜像与构建源国内可达：基础镜像 `docker.1ms.run`，apt/pip 走 `mirrors.ustc.edu.cn`；`podman build --format docker --http-proxy=false`。
- 提交：taskalfa-print 仓库 `feat/frontend-split` 分支，中文 conventional commit；每个任务一次提交。
- 59 用例两级全绿：宿主（4 个 gs/pdfinfo/LibreOffice 用例 skip）+ 镜像内全真跑（0 skip）。

## Review Focus

1. **multipart 语义漂移**：任意字段名的文件 part 都必须被收（前端发 `"files"`、测试发 `"a.pdf"`），中文文件名不损坏、字段值 `.strip()` —— starlette multipart 默认只认 `file`/`files` 一类字段名，漏了就是前端直接挂。→ Task 3 `MultipartTests` 改写断言钉住。
2. **`job_view` 键形状漂移**：pending 作业响应体不得多出 `finished_ts: null`，未知键不丢（对接脚本消费 `/api/jobs`），`message` 被 `sanitize_msg` 覆盖、`client_ip` 缺省为 `"-"` —— 封闭模型/`model_dump()` 默认会悄悄改变这三处。→ Task 4 新增形状断言。
3. **XFF 首跳 `client_ip`**：经 nginx 反代后 `jobs.json` 里记的是真实来源 IP 而非 `127.0.0.1`/容器 IP —— `X-Forwarded-For` 取首跳的语义一改，打印溯源就废了。→ Task 4 单测 + Task 6 实证。
4. **HTTP 边缘行为**：畸形 `Content-Length: abc` 仍返回 400（uvicorn/h11 协议层）；`/api/state`、`/api/health` 成功响应仍不进访问日志 —— 两者都随 stdlib Handler 消失，不钉就会无声改变。→ Task 4 改写用例。
5. **`rastertokpsl_A3` 动态库**：Debian slim 上该二进制的 `.so` 依赖可能缺包（`ldd` 出现 `not found` 就是打印管线全断）—— Fedora 上能跑不代表 Debian 上能跑。→ Task 5 `ldd` 核验步骤 + 镜像内全真跑。

---

### Task 1: 包骨架 + config/errors + printer/conversion 服务平移

**Files:**
- Create: `app/__init__.py`（空）、`app/config.py`、`app/errors.py`、`app/services/__init__.py`（空）、`app/services/printer.py`、`app/services/conversion.py`
- Modify: `tests/__init__.py`（bootstrap 改为定位仓库根/容器 `/app` 并置 `sys.path`，保留 DATA_DIR 隔离）、`tests/test_functions.py`（BerTests/KpslPatchTests/RasterHeaderTests/HelperTests/PagesTests(除 build_preview)/CopiesTests/ToPdfTests 改 import）
- 其余测试类暂留 `import server`（旧 `app/server.py` 存活到 Task 4 末）

**Interfaces:**
- Consumes: 无（首个任务）
- Produces:
  - `app/errors.py: class JobError(Exception)`（原样平移）
  - `app/config.py`: `DATA_DIR: Path`、`PRINTER_IP: str`、`PRINTER_PORT: int`、`WEB_PORT: str`、`KEEP_DAYS: int = 7`、`MAX_UPLOAD: int = 300 * 1024 * 1024`、`RASTER_DPI: int = 600`、`PAPERS: dict[str, dict]`、`MAX_POST_CONCURRENCY: int = 4`（值 1:1 取自 server.py 顶部，`WEB_PORT` 语义以 server.py 现状为准）
  - `app/services/printer.py`: `_ber_len/_ber_int/_ber_oid/_ber_subid/_ber_parse/_snmp_get_one/snmp_get/_oid_to_str/_fetch_status/_kick_refresh/_status_loop/printer_status`，模块级状态 `_status_cache/_refreshing/_lock`（签名 1:1 原样平移，补全类型注解）
  - `app/services/conversion.py`: `_run/to_pdf/page_box/pdf_to_raster/patch_raster_header/_safe_title/patch_duplex/patch_s_field/raster_to_kpsl/pdf_page_count/parse_pages/resolve_pages/parse_copies/merge_pdfs/job_pdf`（同上）

- [ ] **Step 1: 迁移测试 import（RED）** — 把上列 7 个测试类的 `import server` 换为 `from app.services import printer, conversion`（或 `from app.errors import JobError`、`from app.config import ...`），函数引用按落点改（如 `server.parse_pages` → `conversion.parse_pages`）。
- [ ] **Step 2: 跑测试确认失败**

Run: `cd /home/ruanfumin/Documents/dev_project/print_server/taskalfa-print && python3 -m unittest tests.test_functions -v`
Expected: FAIL/ERROR，`ModuleNotFoundError: No module named 'app.services.printer'`（或 config/errors 未定义）

- [ ] **Step 3: 实现 config/errors/printer/conversion** — 函数体从 `app/server.py` 原样平移（含 docstring），只改模块归属与 import；跨模块调用按打桩约定写 `module.fn(...)`。
- [ ] **Step 4: 跑测试确认通过**

Run: 同 Step 2
Expected: 全绿（`test_build_preview_page_range`、`test_make_test_pdf`、`test_pdf_page_count_*` 仍 skip —— 属 PagesTests/SkipUnlessTools 未迁部分，宿主无工具正常）

- [ ] **Step 5: Commit**

```bash
git add app/__init__.py app/config.py app/errors.py app/services/ tests/__init__.py tests/test_functions.py
git commit -m "refactor: 后端骨架建立，printer/conversion 服务层平移"
```

### Task 2: jobs/sending 服务平移（持久化 + 作业生命周期 + job_view）

**Files:**
- Create: `app/services/jobs.py`、`app/services/sending.py`
- Modify: `tests/test_functions.py`（FmtTsTests/SanitizeMsgTests/CleanupTests 改 import；`test_build_preview_page_range` 的 `build_preview` 引用暂留 server，Task 3 再迁）

**Interfaces:**
- Consumes: Task 1 的 `app/errors.JobError`、`app/config.*`、`app.services.conversion.*`
- Produces:
  - `app/services/jobs.py`: `fmt_ts(ts: float | None) -> str`、`sanitize_msg(status: str | None, message: str | None) -> str`、`job_view(job: dict) -> dict`（含 `status_text/message/duplex_text/created_text/finished_text/print_text/paper_text/client_ip/size_text` 九个派生键，`message` 与 `client_ip` 是**覆盖**键）、`_persist/_load/_cleanup/_cleanup_loop/_update/_worker/_push_job/enqueue/make_test_pdf`，模块级状态 `_jobs: list[dict]`、`_lock: threading.RLock`（签名 1:1，补类型注解）
  - `app/services/sending.py`: `send_to_printer/_send_once`（1:1）
  - job 字典原始键含 `file/files/kpsl_size/dpi/fit/pages/copies/duplex/paper/size/status/message/client_ip/created_ts/finished_ts`（以源为准，pending 无 `finished_ts` 键）

- [ ] **Step 1: 迁移测试 import（RED）** — FmtTsTests/SanitizeMsgTests/CleanupTests 三类改 `from app.services import jobs`；CleanupTests 的打桩点改 `jobs._jobs`、`jobs._cleanup` 等。
- [ ] **Step 2: 跑测试确认失败** Run: `python3 -m unittest tests.test_functions -v` → `ModuleNotFoundError: app.services.jobs`
- [ ] **Step 3: 实现 jobs/sending** — 原样平移；`_worker` 里对 `sending.send_to_printer`、`conversion.*` 用 `module.fn(...)` 形式。
- [ ] **Step 4: 跑测试确认通过** Run: 同 Step 2 → 全绿（skip 不变）
- [ ] **Step 5: Commit** `git commit -m "refactor: jobs/sending 服务层平移，作业持久化与生命周期入服务"`

### Task 3: preview 服务 + deps（multipart 提取 / client_ip / 并发信号量）+ MultipartTests 改写

**Files:**
- Create: `app/services/preview.py`、`app/deps.py`
- Modify: `tests/test_functions.py`（MultipartTests 两用例改写、`test_build_preview_page_range` 迁到 preview）

**Interfaces:**
- Consumes: Task 1/2 的 conversion（`render_preview_page` 相关）、jobs（`make_test_pdf`）
- Produces:
  - `app/services/preview.py`: `build_preview/render_preview_page/purge_previews`（1:1）
  - `app/deps.py`:
    - `post_slots: threading.BoundedSemaphore = threading.BoundedSemaphore(MAX_POST_CONCURRENCY)`
    - `def client_ip(request: Request) -> str` —— 原 `_client_ip` 语义：`X-Forwarded-For` 首跳优先，缺省 `request.client.host`
    - `async def read_upload(request: Request) -> tuple[dict[str, str], list[tuple[str, bytes]]]` —— 返回（表单字段值 `.strip()` 后的字典、`(文件名原文, 内容)` 列表）；**任意带 filename 的 part 都算文件（字段名不限）**；超过 `MAX_UPLOAD`（按 `Content-Length` 预检）抛 `JobError`（由路由转 413）

- [ ] **Step 1: 改写 MultipartTests（RED）** — 两用例改为构造 starlette `Request`（scope + receive 喂 raw multipart bytes）调用 `deps.read_upload`：
  - `test_parse_fields_and_files`：两个文件 part（字段名 `"a.pdf"`/`"files"` 各一）+ 一个字段 `field="  v  "` → 断言字段值 `"v"`（strip）、两个文件都被收、文件名原文保留；
  - `test_parse_chinese_filename`：文件名 `"中文 名称.pdf"` → 断言原样返回。
  同时 `test_build_preview_page_range` 改 `from app.services.preview import build_preview`。
- [ ] **Step 2: 跑测试确认失败** Run: `python3 -m unittest tests.test_functions -v` → `ModuleNotFoundError: app.deps`/`app.services.preview`
- [ ] **Step 3: 实现 preview/deps** — preview 原样平移；`read_upload` 用 `await request.form()`（starlette），遍历 `form.multi_items()`，`filename` 非空即文件（对应语义 1）。
- [ ] **Step 4: 跑测试确认通过** Run: 同 Step 2 → 全绿
- [ ] **Step 5: Commit** `git commit -m "refactor: preview 服务与共享 HTTP 依赖平移，multipart 语义测试改写"`

### Task 4: HTTP 层（models + 6 路由 + main 装配）+ test_http TestClient 化 + 删 server.py

**Files:**
- Create: `app/models.py`、`app/routers/__init__.py`、`app/routers/health.py`、`app/routers/state.py`、`app/routers/jobs.py`、`app/routers/print.py`、`app/routers/preview.py`、`app/main.py`
- Modify: `tests/test_http.py`（整体 TestClient 化）、`tests/test_functions.py`（LogMessageTests 改写）；**Delete: `app/server.py`**、`tests/__init__.py` 里 server 定位逻辑收尾

**Interfaces:**
- Consumes: Task 1–3 全部 services + deps
- Produces:
  - `app/models.py`（全部 `model_config = ConfigDict(extra="allow")`，序列化点用 `model_dump(exclude_unset=True)`）：
    - `class JobView(BaseModel)` —— 字段 = `job_view()` 输出键全集（job 原始键 + 9 派生键），逐键 `Optional` 且 `= None`（不 set 不输出）；`extras="allow"` 透传未知键
    - `class HealthResponse(BaseModel)`：`{"ok": true}` 形状
    - `class StateResponse(BaseModel)`、`class PreviewResponse(BaseModel)`（形状以源为准，宽松可选字段）
  - `app/deps.py` 补充产出（Task 3 已建）无
  - `app/routers/*`：每文件一个 `router = APIRouter(prefix="/api")`，仅编排：
    - `health.py: def health() -> HealthResponse`
    - `state.py: def state() -> StateResponse`（`printer.printer_status()` + `jobs` 最近作业）
    - `jobs.py: def jobs_list() -> list[JobView]`（倒序全量）
    - `print.py: async def print_file(request: Request) -> dict`（`/api/print`，multipart，`preview_token` 可选）、`async def test_page(request: Request) -> dict`（`/api/test`）—— 两者 `post_slots` 非阻塞占用失败即 503 `{"error": "服务繁忙，请稍后再试"}`（文案以源为准），`Content-Length > MAX_UPLOAD` → 413 `{"error": ...}`，`JobError` → 400 `{"error": str(e)}`；`client_ip(request)` 记入作业
    - `preview.py: async def make_preview(request: Request) -> PreviewResponse`（`POST /api/preview`，`post_slots`/413/JobError 同上）、`def preview_page(token: str, page: int) -> FileResponse`（`GET /api/preview/{token}/p{page}.png`，404 `{"error": ...}`）
  - `app/main.py`：
    - `def create_app() -> FastAPI` + 模块级 `app = create_app()`
    - lifespan：启动 `printer._status_loop`、`jobs._cleanup_loop` 守护线程（停机事件退出）
    - 全局异常转换：`JobError → 400 {"error": str(e)}`；`StarletteHTTPException` → `{"error": detail}`，其中 **404 固定 `{"error": "未找到该接口"}`**（字节级保旧）；500 → `{"error": ...}`（日志记 traceback）
    - `class PollNoiseFilter(logging.Filter)`：`record.status_code < 400` 且 request path ∈ {`/api/state`, `/api/health`} → 过滤（挂到 uvicorn 的 `access` logger）

- [ ] **Step 1: 改写 test_http（RED）** — `HttpSmokeTests` 全部 `_get/_post` 改 `fastapi.testclient.TestClient`（`client.get/post`，4xx/5xx 断言同现状）；打桩点改 `app.services.printer.snmp_get`、`app.services.jobs.make_test_pdf` 等（打桩约定）；状态缝清理改 `jobs._jobs`/`printer._status_cache`/`printer._refreshing`。改写/新增：
  - `test_bad_content_length_400`：改起真实 uvicorn（`uvicorn.Server` + 线程，port 0），raw socket 发 `Content-Length: abc`，断言响应首行 `HTTP/1.1 400`（不断言 body JSON）；
  - `test_unknown_get_404`/`test_unknown_post_404`：断言 body == `{"error": "未找到该接口"}`；
  - 新增 `test_pending_job_view_shape`：构造 pending 作业 → `job_view` 序列化断言键集不含 `finished_ts`、含 9 派生键、`message` 已 sanitize、`client_ip` 缺省 `"-"`（Review Focus 2）；
  - 新增 `test_client_ip_xff_first_hop`：`X-Forwarded-For: 10.0.0.9, 10.0.0.1` → `deps.client_ip` == `"10.0.0.9"`（Review Focus 3）；
  - `LogMessageTests` 改写为直接测 `main.PollNoiseFilter`（构造 LogRecord，断言 `/api/state` 200 被滤、500 放行、`/api/print` 200 放行）。
- [ ] **Step 2: 跑测试确认失败** Run: `python3 -m unittest tests.test_functions tests.test_http -v` → `ModuleNotFoundError: app.main`
- [ ] **Step 3: 实现 models/routers/main** — 路由体只有编排 + 参数解析（调 `deps.read_upload`），业务全部 `service.fn(...)`；序列化统一 `model_dump(exclude_unset=True)`（JobView）。
- [ ] **Step 4: 删 `app/server.py`**，`tests/__init__.py` 移除 server 定位逻辑（保留 DATA_DIR 隔离 + sys.path 设置）。
- [ ] **Step 5: 跑测试确认通过**

Run: `cd /home/ruanfumin/Documents/dev_project/print_server/taskalfa-print && python3 -m unittest discover -s tests -t . -v`
Expected: `Ran 59 tests ... OK (skipped=4)`（skip = `test_build_preview_page_range` 已在此任务前迁移，宿主 skip 项以实际为准：gs/pdfinfo/LibreOffice 依赖 4 个）

- [ ] **Step 6: Commit** `git commit -m "refactor: HTTP 层改 FastAPI 分层，线级契约测试钉住，移除 stdlib server"`

### Task 5: python 镜像 + requirements.txt + 镜像内全真跑

**Files:**
- Create: `requirements.txt`（fastapi、uvicorn[standard]、python-multipart、pillow，每项一行用途注释）
- Modify: `Dockerfile`

**Interfaces:**
- Consumes: Task 1–4 的 `app/` 包 + `tests/`
- Produces: 可构建镜像 `tasklafa-print-backend:latest`，容器内布局 `/app/app/`（包）、`/app/tests/`，`ENTRYPOINT uvicorn app.main:app` 监听 `WEB_PORT`（默认 8080）

- [ ] **Step 1: 改写 Dockerfile** —
  - `FROM docker.1ms.run/library/python:3.12-slim`
  - apt 源换 USTC（bookworm deb822：`sed -i 's|deb.debian.org|mirrors.ustc.edu.cn|g; s|security.debian.org|mirrors.ustc.edu.cn|g' /etc/apt/sources.list.d/debian.sources`）+ `--no-install-recommends` 装：`ghostscript poppler-utils psutils libreoffice-writer libreoffice-calc libreoffice-impress libcups2 fontconfig fonts-noto-cjk` + `rastertokpsl_A3` 所需（`ldd` 决定，见 Step 2）
  - `pip install -i https://mirrors.ustc.edu.cn/pypi/web/simple -r requirements.txt`
  - `COPY app/ /app/app/`、`COPY tests/ /app/tests/`、`COPY app/rastertokpsl_A3 /usr/lib/cups/filter/`（路径以现状为准）
  - `WORKDIR /app`；`ENTRYPOINT` 起 uvicorn（port 取 `WEB_PORT` 环境变量，默认 8080）；保留 HEALTHCHECK（`/api/health`）；保留 `--format docker`/`--http-proxy=false` 注释
- [ ] **Step 2: 构建并核验 rastertokpsl_A3**

Run: `cd /home/ruanfumin/Documents/dev_project/print_server/taskalfa-print && podman build --format docker --http-proxy=false -t tasklafa-print-backend:latest . && podman run --rm --entrypoint bash tasklafa-print-backend:latest -c 'ldd /usr/lib/cups/filter/rastertokpsl_A3 | grep -c "not found"'`
Expected: 构建成功；`grep -c` 输出 `0`（若非 0：按缺的 `.so` 找对应 Debian 包补装进 Dockerfile，再重建——这是 Review Focus 5 的门）

- [ ] **Step 3: 镜像内 59 全真跑**

Run: `podman run --rm --entrypoint bash -v "$PWD/tests:/app/tests:Z" tasklafa-print-backend:latest -c 'cd /app && python3 -m unittest discover -s tests -t . -v'`
Expected: `Ran 59 tests ... OK`（**skipped=0**，gs/pdfinfo/LibreOffice 真跑）

- [ ] **Step 4: Commit** `git commit -m "build: 后端镜像迁移到 python:3.12-slim，构建源全面国产化"`

### Task 6: 集成验证 + 文档同步

**Files:**
- Modify: `docker-compose.yml`（如后端服务需 command/healthcheck 对齐 uvicorn；`image:` 名已定 `tasklafa-print-backend:latest`）、`README.md`、`CHANGELOG.md`、`docs/superpowers/specs/2026-11-30-fastapi-split-design.md`（如有实施偏差回填）；条件修改 `print_vue/nginx.conf`（仅当缺 `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` —— 唯一允许的 print_vue 改动，单独提交）
- 只读核查: `experiments/offline_e2e.py`（引用旧 `server.py` 入口则同步改为 `uvicorn app.main:app` 或注明弃用）

**Interfaces:**
- Consumes: Task 5 镜像
- Produces: 跑通的 `podman-compose up` 栈 + XFF 实证记录

- [ ] **Step 1: 根目录起栈**

Run: `cd /home/ruanfumin/Documents/dev_project/print_server && podman-compose up -d && curl -s http://127.0.0.1:8088/api/health`
Expected: `{"ok": true}`（经前端 nginx 反代）

- [ ] **Step 2: XFF 实证（Review Focus 3）**

Run: `curl -s -X POST http://127.0.0.1:8088/api/test && grep -o '"client_ip": "[^"]*"' /home/ruanfumin/Documents/Docker/tasklafa_print/data/jobs.json | tail -1`
Expected: 新条目 `client_ip` == 发起端真实来源 IP（本机经 nginx 应为 `127.0.0.1` 或本机局域网 IP；若为容器 IP/`-` 则查 `print_vue/nginx.conf` 的 XFF 头并修正后重测）

- [ ] **Step 3: 在线打印页面手工冒烟** — 浏览器开 `http://127.0.0.1:8088/`：预览 → 打印一页测试页 → 状态卡出现 → 打印历史列表新记录可见（前端零改动的最终验收）。
- [ ] **Step 4: 文档同步** — `README.md`：部署命令（`podman-compose up -d`）、测试命令（宿主 `python3 -m unittest discover -s tests -t .` + 镜像内全真跑命令）、后端结构（app 包分层说明）、`rastertokpsl_A3` 排查；`CHANGELOG.md` 增 v2.1.0 条目（说人话：「后端启动更快、镜像更小，功能与操作方式不变」）。
- [ ] **Step 5: Commit**（含条件 nginx 修改则拆两次提交）`git commit -m "docs: 部署与测试文档随 FastAPI 化同步更新"`；`git commit -m "fix: nginx 反代补 X-Forwarded-For，打印来源 IP 可溯源"`（print_vue 仓库，若触发）

---

## 自审记录

1. **Spec 覆盖**：设计文档目录结构 → Task 1–4 全落位（`app/deps.py` 为对批准结构的补充：跨路由共享的 `client_ip`/`post_slots`/`read_upload`，FastAPI 惯例 deps 模块，避免 routers↔main 循环 import）；契约约束 → Task 4 测试；Dockerfile/镜像 → Task 5；两级全绿 → Task 4/5；XFF → Task 4+6。无缺口。
2. **步骤断言**：每任务 5–6 步，测试步骤带类名/断言点，代码步骤带签名与落点，验证步骤带命令与期望输出。无 TBD。
3. **类型一致性**：`fmt_ts/sanitize_msg/job_view` 统一在 `app/services/jobs.py`；`client_ip` 统一 `app/deps.py`；`post_slots` 统一 `app/deps.py`（值 `MAX_POST_CONCURRENCY=4`，grep 已核实为 `BoundedSemaphore`）。
4. **Review Focus ↔ 测试**：5 行各绑定任务与用例（MultipartTests、test_pending_job_view_shape、test_client_ip_xff_first_hop、test_bad_content_length_400/LogMessageTests、ldd+全真跑）。
5. **比例**：计划 ≈ 设计文档的 1.5 倍，代码块均为签名/测试名/命令，无函数体转录。

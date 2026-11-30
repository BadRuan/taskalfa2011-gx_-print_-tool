# TASKalfa 打印服务 · 前后端分离实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把单容器全栈打印服务拆成"纯 API 后端 + Vue3 前端 + nginx 反代"的前后端分离架构，根目录 `podman-compose up` 一键起栈，入口 8088，客户端真实 IP 正确透传。

**Architecture:** 后端 `taskalfa-print` 只提供 /api/*（打印链路零改动）；前端 `print_vue`（Vue3+TS+Tailwind4+daisyUI5+MiSans VF）三页；`docker-compose.yml` 实体在后端仓库、软链到工作区根，双服务 print-backend（不发布端口）+ print-web（nginx 静态托管 + /api 反代，发布 8088）。所有 build context/volumes 用绝对路径绕开 podman-compose 软链解析坑。

**Tech Stack:** Python stdlib http.server（后端，不动）；Vue 3.5 + vue-router 5 + TypeScript 6 + Vite 8 + Tailwind CSS 4（@tailwindcss/vite）+ daisyUI 5；podman + podman-compose；nginx stable-alpine（经 docker.1ms.run 加速）。

**Spec:** `/home/ruanfumin/Documents/dev_project/print_server/taskalfa-print/docs/superpowers/specs/2026-11-30-frontend-split-design.md`

## Global Constraints

- 镜像引用：`docker.1ms.run/library/node:24-alpine`、`docker.1ms.run/library/nginx:stable-alpine`；后端基础镜像保持 `quay.io/fedora` 直连；容器内 npm 用 `--registry=https://registry.npmmirror.com`。
- compose 的 build context 与 volumes **全部绝对路径**（podman-compose 软链相对路径解析坑，issue #268）；数据挂载 `/home/ruanfumin/Documents/Docker/tasklafa_print/data:/data:Z`。
- 前端视觉：daisyUI 组件优先，Tailwind 手写仅作补充；字体 MiSans VF 自托管（public/fonts/），页脚署名"使用小米 MiSans 字体"（许可证要求）。
- 类型注解完善（TS 全量、公共函数 TSDoc）；提交信息中文、说明 why；两仓库各自 feat/frontend-split 分支，完成后合并 main。
- 后端打印链路（gs→rastertokpsl→KPSL→9100）与 jobs.json 持久化逻辑**零改动**；pytest 全量必须全绿。
- 打印机：192.168.0.199，端口 9100；本机 podman 运行时命令在会话沙箱内需单独申请放宽权限。

## Review Focus

1. **nginx `proxy_pass` 结尾斜杠**会把 `/api/state` 重写成 `/state` → 全部 API 404——Task 9 的 nginx.conf 严禁带斜杠，Task 10 集成 curl /api/health 验证。
2. **XFF 断链**导致 jobs.json 的 client_ip 全成 127.0.0.1——Task 10 必须 POST /api/test 后检查 jobs.json 里 client_ip 是本机真实 IP。
3. **上传被 nginx 拒**（默认 client_max_body_size 1m）——300m 必须写在 /api location 内，Task 10 用 >1MB 文件经 8088 上传验证。
4. **SPA 深链刷新 404**（/history 直接刷新）——try_files 回退，Task 10 用 curl /history 返回 200+HTML 验证。
5. **软链 compose 相对路径解析歧义**——全绝对路径已规避，Task 2 用 `podman-compose config`（或 python yaml 解析）验证。

---

### Task 1: 后端新增 GET /api/jobs（TDD）

**Files:**
- Modify: `/home/ruanfumin/Documents/dev_project/print_server/taskalfa-print/app/server.py`（do_GET 路由分发段，约 1031–1048 行附近，与 /api/state 同层）
- Test: `/home/ruanfumin/Documents/dev_project/print_server/taskalfa-print/tests/test_http.py`

**Interfaces:**
- Produces: `GET /api/jobs` → 200，JSON `{"jobs": [job_view 字典, ...]}`，按 `created_ts` 倒序、全量（不受 30 条截断）。job_view 字段含 id/name/size/copies/duplex/paper/dpi/fit/pages/status/message/client_ip/created_ts/finished_ts/files 及 *_text 中文展示字段（复用现有 `job_view()`）。

- [ ] **Step 1: 建分支**
  Run: `git -C /home/ruanfumin/Documents/dev_project/print_server/taskalfa-print checkout -b feat/frontend-split`
- [ ] **Step 2: 写失败测试**（在 tests/test_http.py 追加，沿用该文件既有的起服务/请求模式）：测试 POST /api/test 造一条作业后，GET /api/jobs 返回 200、jobs 数组非空、首条含 client_ip 与 *_text 字段、按 created_ts 倒序。
- [ ] **Step 3: 跑测试确认失败**
  Run: `cd /home/ruanfumin/Documents/dev_project/print_server/taskalfa-print && python3 -m pytest tests/test_http.py -v -k jobs`
  Expected: FAIL（404/KeyError）
- [ ] **Step 4: 实现**：do_GET 路由表加 `/api/jobs` 分支，返回 `{"jobs":[job_view(j) for j in sorted(all, key=created_ts, reverse=True)]}`，UTF-8 JSON。
- [ ] **Step 5: 跑测试通过**（同 Step 3 命令，Expected: PASS）
- [ ] **Step 6: 全量回归**
  Run: `python3 -m pytest tests/ -v` Expected: 全绿
- [ ] **Step 7: Commit** `git add app/server.py tests/test_http.py && git commit -m "feat: 新增 /api/jobs 全量作业查询，供前端历史页使用"`

### Task 2: compose 编排文件 + 根目录软链

**Files:**
- Create: `/home/ruanfumin/Documents/dev_project/print_server/taskalfa-print/docker-compose.yml`
- Create: `/home/ruanfumin/Documents/dev_project/print_server/docker-compose.yml`（软链）

**Interfaces:**
- Consumes: Task 1 的后端容器（build 成功即可）；前端 build 路径预留 `/home/ruanfumin/Documents/dev_project/print_server/print_vue`（Task 9 才有 Dockerfile，本任务 compose 先写好，`podman-compose up` 到 Task 10 才执行）。
- Produces: 根目录 `podman-compose up` 可用的编排文件。

- [ ] **Step 1: 写 docker-compose.yml**（内容钉死）：

```yaml
services:
  print-backend:
    build: /home/ruanfumin/Documents/dev_project/print_server/taskalfa-print
    container_name: print-backend
    restart: unless-stopped
    environment:
      TZ: Asia/Shanghai
    volumes:
      - /home/ruanfumin/Documents/Docker/tasklafa_print/data:/data:Z
  print-web:
    build: /home/ruanfumin/Documents/dev_project/print_server/print_vue
    ports:
      - "${WEB_PORT:-8088}:80"
    depends_on:
      - print-backend
    restart: unless-stopped
```

  实施前先 `grep -n "environ\|getenv" /home/ruanfumin/Documents/dev_project/print_server/taskalfa-print/app/server.py | head` 核实环境变量名（PRINTER_IP/PRINTER_PORT/DATA_DIR 等），按代码实际名补进 environment（值：PRINTER_IP=192.168.0.199、PRINTER_PORT=9100）。
- [ ] **Step 2: 软链** `ln -s /home/ruanfumin/Documents/dev_project/print_server/taskalfa-print/docker-compose.yml /home/ruanfumin/Documents/dev_project/print_server/docker-compose.yml`
- [ ] **Step 3: 验证解析**
  Run: `cd /home/ruanfumin/Documents/dev_project/print_server && podman-compose config 2>&1 | head -30`（若命令不存在则 `python3 -c "import yaml,sys; yaml.safe_load(open('docker-compose.yml'))"`；WEB_PORT 变量替换不生效就改用固定 8088 并在 Task 10 用编辑临时端口替代）
  Expected: 服务两台、路径绝对、无解析错误。
- [ ] **Step 4: Commit**（后端仓库）`git add docker-compose.yml && git commit -m "feat: compose 双服务编排，绝对路径规避软链解析坑"`

### Task 3: 前端仓库初始化 + Tailwind4/daisyUI5 工具链 + MiSans 字体

**Files:**
- Modify: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/package.json`（加依赖）
- Modify: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/vite.config.ts`（tailwindcss 插件 + /api 代理）
- Modify: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/src/assets/main.css`（整体重写）
- Create: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/public/fonts/MiSansVF.ttf`

**Interfaces:**
- Produces: 可构建的 Vue3+TW4+daisyUI5+MiSans 工程脚手架（供 Task 4–7 使用）；CSS 入口约定 `src/assets/main.css`。

- [ ] **Step 1: git init + 基线提交**
  Run: `cd /home/ruanfumin/Documents/dev_project/print_server/print_vue && git init && git add -A && git commit -m "chore: create-vue 脚手架基线"`
- [ ] **Step 2: 建分支** `git checkout -b feat/frontend-split`
- [ ] **Step 3: 装依赖** `npm install -D tailwindcss @tailwindcss/vite daisyui`
- [ ] **Step 4: vite.config.ts**：plugins 加 `tailwindcss()`；`server.proxy`：`'/api': { target: 'http://127.0.0.1:8088', changeOrigin: true }`
- [ ] **Step 5: 重写 src/assets/main.css**：`@import "tailwindcss";` + `@plugin "daisyui" { themes: light --default, corporate --prefersdark; }` + `@font-face { font-family: 'MiSans'; src: url('/fonts/MiSansVF.ttf') format('truetype-variations'); font-weight: 150 700; font-display: swap; }` + `@theme { --font-sans: 'MiSans', ui-sans-serif, system-ui, sans-serif; }`，并删除对 base.css 的引用（base.css 可删）。
- [ ] **Step 6: 下载字体**：`curl -L -o /tmp/misans.zip https://hyperos.mi.com/font-download/MiSans_Global_ALL.zip && unzip -l /tmp/misans.zip`，从列表中选 **MiSans（简中）VF 单文件**（名字含 VF/可变），拷到 `public/fonts/MiSansVF.ttf`；zip 内无 VF 则退而取 Regular/Medium/Semibold/Bold 四个静态 TTF，@font-face 改四条对应 400/500/650/700。
- [ ] **Step 7: 构建验证**
  Run: `npm run build`（含 vue-tsc 类型检查）
  Expected: 零错误；`ls dist/fonts/` 见 MiSansVF.ttf。
- [ ] **Step 8: Commit** `git add -A && git commit -m "feat: 接入 Tailwind4+daisyUI5 与 MiSans VF 自托管字体"`

### Task 4: API 层 + 路由 + 应用骨架

**Files:**
- Create: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/src/api/print.ts`
- Modify: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/src/router/index.ts`、`src/App.vue`、`src/main.ts`
- Delete: 脚手架演示件（`src/components/HelloWorld.vue、TheWelcome.vue、WelcomeItem.vue、src/components/icons/、src/views/HomeView.vue、AboutView.vue、src/assets/logo.svg、src/assets/base.css`）

**Interfaces:**
- Produces（后续任务全部消费，签名钉死）:

```ts
export type JobStatus = 'pending' | 'printing' | 'done' | 'error'
export type Duplex = 'off' | 'long' | 'short'
export interface Job {
  id: string; name: string; size: number; copies: number; duplex: Duplex
  paper: string; dpi: number; fit: boolean; pages: string
  status: JobStatus; message: string; client_ip: string
  created_ts: number; finished_ts: number | null; files: string[]
  status_text?: string; duplex_text?: string; created_text?: string
  size_text?: string; paper_text?: string
}
export interface PrinterStatus { reachable: boolean; model: string; page_count: number; panel: string; state: string; snmp_ok: boolean; port_open: boolean }
export interface StateResp { printer: PrinterStatus; jobs: Job[] }
export interface PreviewImage { page: number; url: string }
export interface PreviewResp { token: string; images: PreviewImage[]; pages: number; rendered: number; truncated: boolean; paper: string; paper_pt: { w: number; h: number }; content_pt: { w: number; h: number }; margin_pt: number; range: string }
export interface PrintResp { ok: boolean; job: Job }
export async function getState(): Promise<StateResp>
export async function getJobs(): Promise<{ jobs: Job[] }>
export async function requestPreview(files: File[], paper: string, fit: boolean, pages: string): Promise<PreviewResp>
export async function printJob(files: File[], params: { copies: number; duplex: Duplex; paper: string; fit: boolean; pages: string }): Promise<PrintResp>
export async function printByToken(token: string, params: 同上): Promise<PrintResp>
export async function printTest(): Promise<PrintResp>
```

  （字段若有出入以 `curl http://127.0.0.1:8088/api/state` 实测为准修正类型；请求错误统一 `Error('…中文消息')`。）
- 路由三条：`/`→PrintView、`/history`→HistoryView、`/changelog`→ChangelogView（本任务先建占位 views，Task 5–7 填充）。

- [ ] **Step 1: 写 src/api/print.ts**（fetch + FormData 封装、全量类型注解、公共函数 TSDoc）
- [ ] **Step 2: 重写 router/index.ts 三路由 + 占位 views + App.vue**（daisyUI navbar 三链接 + footer "使用小米 MiSans 字体" 署名 + `<router-view>`）
- [ ] **Step 3: 删除演示件**，`main.ts` 引 `./assets/main.css`
- [ ] **Step 4: 构建验证** `npm run build` Expected: 零错误
- [ ] **Step 5: Commit** `git add -A && git commit -m "feat: API 客户端层与三页路由骨架"`

### Task 5: 在线打印页（PrintView）

**Files:**
- Create: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/src/views/PrintView.vue`
- Create: `src/components/PrinterStatusCard.vue`、`UploadZone.vue`、`PrintParamForm.vue`、`PreviewPane.vue`、`RecentJobs.vue`

**Interfaces:**
- Consumes: Task 4 的 api/print.ts 全部签名；参考几何算法：旧界面 `git -C ../taskalfa-print show <删除前sha>:app/ui.html`（Task 8 才删，此刻工作区仍在：直接读 `/home/ruanfumin/Documents/dev_project/print_server/taskalfa-print/app/ui.html`）。
- Produces: 完整打印交互页（上传→参数→预览→提交）。

- [ ] **Step 1: PrinterStatusCard**：daisyUI card/stat 展示打印机（reachable 徽章、model、page_count、panel/state 文本）；父组件 4s 轮询 `getState()` 刷新。
- [ ] **Step 2: UploadZone**：拖拽+点击多文件选择（PDF/Office/图片/PS，多文件累积列表、可移除），daisyUI file-input/alert 风格。
- [ ] **Step 3: PrintParamForm**：duplex 单选三选（off/long/short，daisyUI radio）、copies number、paper select（A4/A3/A5/Letter/Legal）、页码范围 input（如 1-3,5）、fit 复选；参数对象 `reactive` 导出。
- [ ] **Step 4: PreviewPane**：选文件即调 `requestPreview`；纸张框按 `paper_pt` 宽高比、内容区按 `margin_pt` 百分比内缩（几何照抄 ui.html 对应 CSS/JS 逻辑）；缩略图列表分页（页码徽章）、truncated 提示；token 缓存，提交时走 `printByToken` 免重传。
- [ ] **Step 5: RecentJobs**：`getJobs()` 过滤 `status==='done'` 取前 5 条（daisyUI table 紧凑行：文件名/份数/纸张/时间）。
- [ ] **Step 6: 提交/测试页**：打印按钮（含确认 loading 态）+ "打印测试页" 按钮（`printTest()`），结果用 daisyUI toast/alert 反馈。
- [ ] **Step 7: 构建验证** `npm run build` Expected: 零错误
- [ ] **Step 8: Commit** `git add -A && git commit -m "feat: 在线打印页——上传/参数/预览/提交与最近成功记录"`

### Task 6: 打印历史页（HistoryView）

**Files:**
- Create: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/src/views/HistoryView.vue`
- Create: `src/components/HistoryFilterBar.vue`

**Interfaces:**
- Consumes: `getJobs()`（Task 4 签名）。
- Produces: 全量历史 + 客户端多维筛选。

- [ ] **Step 1: HistoryFilterBar**：状态（pending/printing/done/error）、日期起止（`<input type="date">` 原生）、来源 IP（文本含匹配）、纸张（select 全部出现值）、单双面（select）、文件名关键字——全为客户端过滤条件对象。
- [ ] **Step 2: 表格**：daisyUI table 全量展示（id/name/size_text/copies/duplex_text/paper_text/status 徽章色（done=success、error=error、printing=info、pending=warning）/message/created_text/client_ip），空态与"无匹配"提示。
- [ ] **Step 3: 构建验证** `npm run build` Expected: 零错误
- [ ] **Step 4: Commit** `git add -A && git commit -m "feat: 打印历史页——全量记录与多维筛选"`

### Task 7: 更新日志页（ChangelogView）

**Files:**
- Create: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/src/data/changelog.ts`
- Create: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/src/views/ChangelogView.vue`

**Interfaces:**
- Produces:

```ts
export type ChangeType = 'added' | 'changed' | 'fixed' | 'removed' | 'deprecated' | 'security'
export interface ChangelogEntry { type: ChangeType; text: string }
export interface ChangelogVersion { version: string; date: string; title: string; entries: ChangelogEntry[] }
export const changelog: ChangelogVersion[]  // 最新在前
```

- [ ] **Step 1: changelog.ts**：跑 `git -C /home/ruanfumin/Documents/dev_project/print_server/taskalfa-print log --oneline --date=short --pretty='%h %ad %s'` 提炼历史里程碑（版本号按语义自拟，日期用提交日期）；**首个条目 v2.0.0 = 本次前后端分离重构**：标题+类型标签+条目全部"说人话"（如"你现在可以…""…速度提升了…"），**破坏性变更置顶**：`removed`——"网页界面从后端服务中移除，改由独立前端提供；8088 入口不变，旧书签无需修改；直接调用后端 8080 根路径的脚本需改用 /api/*"。
- [ ] **Step 2: ChangelogView**：daisyUI `timeline timeline-vertical`，左 `timeline-start`（版本号 badge + 日期 + 类型 badge 组），右 `timeline-end timeline-box` 卡片（按类型分组条目，类型→badge 色：added=success、changed=info、fixed=warning、removed=error 等）。
- [ ] **Step 3: 构建验证** `npm run build` Expected: 零错误
- [ ] **Step 4: Commit** `git add -A && git commit -m "feat: 更新日志页——时间线渲染与说人话条目"`

### Task 8: 后端移除旧 UI 与 run.sh（TDD）

**Files:**
- Modify: `/home/ruanfumin/Documents/dev_project/print_server/taskalfa-print/app/server.py`（移除 GET / 的 ui.html 路由）
- Delete: `app/ui.html`、`run.sh`
- Modify: `tests/test_http.py`、`.dockerignore`

**Interfaces:**
- Consumes: Task 5 已完成（前端页面已复刻 ui.html 全部交互）。
- Produces: 纯 API 后端。

- [ ] **Step 1: 改测试**：`test_index_served`（tests/test_http.py:65）改为断言 `GET /` 返回 404，改名 `test_index_removed`。
- [ ] **Step 2: 跑测试确认失败**
  Run: `python3 -m pytest tests/test_http.py -v -k index`
  Expected: FAIL（当前仍返回 200）
- [ ] **Step 3: 移除路由与文件**：删 do_GET 中 "/" 分支与 ui.html、run.sh；.dockerignore 删 run.sh 行；Dockerfile 头注释里 run.sh/--network=host 的说明同步删改。
- [ ] **Step 4: 全量回归**
  Run: `python3 -m pytest tests/ -v` Expected: 全绿
- [ ] **Step 5: Commit** `git add -A && git commit -m "refactor: 移除内置网页与 run.sh，后端纯 API 化（前端由 print_vue 接管）"`

### Task 9: 前端 Dockerfile + nginx.conf + .dockerignore

**Files:**
- Create: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/Dockerfile`、`nginx.conf`、`.dockerignore`

**Interfaces:**
- Consumes: Task 3–7 的构建产物；Task 2 compose 的 build 路径。
- Produces: 可 `podman build` 的前端镜像（nginx 静态托管 + /api 反代 print-backend）。

- [ ] **Step 1: Dockerfile（多阶段，钉死）**：
  构建态 `FROM docker.1ms.run/library/node:24-alpine` → WORKDIR /app → 只 COPY package.json package-lock.json → `RUN npm ci --registry=https://registry.npmmirror.com` → COPY . . → `RUN npm run build-only`（跳过 type-check，构建态无 vue-tsc 需求重复）；
  运行态 `FROM docker.1ms.run/library/nginx:stable-alpine` → COPY dist/ /usr/share/nginx/html/ → COPY nginx.conf /etc/nginx/conf.d/default.conf → EXPOSE 80。
- [ ] **Step 2: .dockerignore**：`node_modules`、`dist`、`.git`、`.vscode`。
- [ ] **Step 3: nginx.conf（钉死，blocker 修正在内）**：

```nginx
server {
    listen 80;
    root /usr/share/nginx/html;
    index index.html;
    gzip on; gzip_types text/css application/javascript image/svg+xml;

    location /api/ {
        proxy_pass http://print-backend:8080;          # 无结尾斜杠：原样透传 /api/*
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        client_max_body_size 300m;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }

    location / {
        try_files $uri $uri/ /index.html;
    }
}
```

- [ ] **Step 4: 镜像构建验证**（podman 在会话沙箱内需申请放宽权限）
  Run: `cd /home/ruanfumin/Documents/dev_project/print_server/print_vue && podman build -t print-web .`
  Expected: 两阶段成功，无 npm 网络错误。
- [ ] **Step 5: Commit** `git add -A && git commit -m "feat: 多阶段镜像与 nginx 反代配置（XFF 透传/SPA 回退/300m 上传）"`

### Task 10: 集成验证 + 停旧服务 + 正式接管 8088

**Files:** 无新文件（只运行与验证；podman 命令需放宽沙箱权限执行）

**Interfaces:**
- Consumes: Task 1–9 全部产物。

- [ ] **Step 1: 临时端口起栈**
  Run: `cd /home/ruanfumin/Documents/dev_project/print_server && WEB_PORT=8089 podman-compose up -d --build`
  Expected: 两容器 Running。
- [ ] **Step 2: 基础连通**：`curl -s http://127.0.0.1:8089/api/health` 返回 JSON；`curl -s http://127.0.0.1:8089/` 返回 index.html；`curl -s http://127.0.0.1:8089/history` 返回 index.html（SPA 回退，Review Focus #4）。
- [ ] **Step 3: XFF 链路验证（Review Focus #2）**：`curl -s -X POST http://127.0.0.1:8089/api/test`，然后查 `/home/ruanfumin/Documents/Docker/tasklafa_print/data/jobs.json` 最新一条 `client_ip` == 本机 LAN 真实 IP（不是 127.0.0.1）。
- [ ] **Step 4: 大文件上传验证（Review Focus #3）**：造 >1MB PDF 经 `curl -F` POST /api/print 成功。
- [ ] **Step 5: 停旧服务**：`podman ps --format '{{.Names}} {{.Ports}}'` 找 8088 旧容器 → `podman stop <名> && podman rm <名>`。
- [ ] **Step 6: 正式接管**：`podman-compose down && podman-compose up -d`（默认 8088）→ 复跑 Step 2/3 的 curl 于 8088。
- [ ] **Step 7: 无失败则两仓库各自 Commit 收尾状态说明进 CHANGELOG（见 Task 11）**

### Task 11: 文档 + CHANGELOG + 合并分支

**Files:**
- Modify: `/home/ruanfumin/Documents/dev_project/print_server/taskalfa-print/README.md`、`CHANGELOG.md`
- Create: `/home/ruanfumin/Documents/dev_project/print_server/print_vue/README.md`、`CHANGELOG.md`

- [ ] **Step 1: 后端 README**：部署章节改为"根目录 podman-compose up"（软链说明、1ms 加速镜像、8088 入口、数据目录、WEB_PORT 覆盖法）；删 run.sh/手动 podman run 引用。
- [ ] **Step 2: 前端 README**：目录结构、dev（vite proxy→8088）、build、镜像构建说明；MiSans 署名条款说明。
- [ ] **Step 3: 两仓库 CHANGELOG.md**：Keep a Changelog 格式，与前端 changelog.ts 数据一致。
- [ ] **Step 4: Commit + 合并**：两仓库各 `git add -A && git commit` 后 `git checkout main && git merge feat/frontend-split`（print_vue 若无 main 则 `git branch -m feat/frontend-split main` 后再开发分支合并或直接以 feat 为工作分支）。
- [ ] **Step 5: 按改动文件分组向用户汇报（简体中文）**

## 任务依赖

Task 1、2（后端）∥ Task 3→4→5→6→7（前端链）→ Task 8 依赖 5（复刻完成）→ Task 9 依赖 7 → Task 10 依赖全部 → Task 11 收尾。并行建议：一个子代理跑后端线（1→2→8），另一个跑前端线（3→4→5→6→7→9），10/11 由 Lead 统一执行。

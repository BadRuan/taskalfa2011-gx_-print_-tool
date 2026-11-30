# TASKalfa 打印服务 · 前后端分离重构设计

日期：2026-11-30 · 状态：已批准（用户口头批准方案概要）· 实施分支：两仓库各自 feat 分支

## 意图与背景

现状是"单容器全栈"：`taskalpha-print`（Python 标准库 HTTP 服务，自带 `app/ui.html` 中文界面）直连打印机 192.168.0.199:9100 发送 KPSL 流，以 `--network=host` 跑在宿主 8088 端口，数据持久化在 `~/Documents/Docker/tasklafa_print/data`。

本次拆分为**前后端分离**：
- 后端 `taskalpha-print`：纯 API（打印作业/预览/状态），打印链路代码零改动；
- 前端 `print_vue`：Vue3 + TS + TailwindCSS4 + daisyUI5 + MiSans 全字重自托管，三页（在线打印 / 打印历史 / 更新日志）；
- 编排：`docker-compose.yml` 起 nginx（前端静态托管 + 反代 `/api`）与后端两容器，统一入口 **8088**（做完停掉旧容器后接管）。

## 目标

1. 根目录 `podman-compose up` 一键起全栈（compose 实体文件在后端目录，软链到根目录）。
2. 前端三页齐备，`/api` 经 nginx 反代且**客户端真实 IP 正确透传**（X-Forwarded-For → 后端 `_client_ip()`）。
3. 需要拉镜像的一律走国内加速站（`docker.1ms.run`，node/nginx）；后端基础镜像保持 quay.io 直连（实测可达）。
4. 持久化挂载 `/home/ruanfumin/Documents/Docker/tasklafa_print/data:/data:Z`，沿用旧 `jobs.json` 数据。
5. 两仓库独立 git 管理，feat 分支 → 合并 main，文档同步更新。

## 非目标

- 不加用户认证（LAN 内信任环境，现状即无鉴权，README 已有警告）。
- 不重构后端打印链路（KPSL/gs/滤镜字节级逻辑一字不动，58 项 pytest 全绿是底线）。
- 不做服务端分页/筛选（KEEP_DAYS=7 天内的全量数据很小，前端本地过滤足够）。
- 不引入状态管理库（无跨页共享状态需求，页面各自 fetch）。

## 反目标（失败即返工）

- 打印链路或历史数据损坏/丢失。
- 前端拿不到真实来源 IP（打印记录全部变成 127.0.0.1）。
- 页面依赖外网 CDN（字体/组件库必须随镜像自托管，LAN 离线可用）。

## 约束（用户给定）

- 镜像统一国内加速站（1ms 类）；`podman-compose` 在根目录可跑；端口 8088 入口。
- 视觉规范：daisyUI 组件优先，覆盖不了才手写 Tailwind；MiSans 全量加载；SaaS 审美、克制配色。
- 更新日志页：时间轴 + 卡片、版本/日期/标题/类型标签/明细层次分明；条目文案"说人话"（收益优先、破坏性变更置顶带迁移说明）。
- 文档中文、git 及时提交合并。

## 备选方案与取舍

**A. 入口架构**
- A1（选定）：nginx 一体 —— 同一容器既托管前端构建产物又反代 `/api` 到后端容器。两职责都是 nginx 原生能力，不多起容器。
- A2（弃）：nginx + 独立静态服务 + 后端（3 容器）—— 静态托管没有独立成服务的收益，纯增复杂度。
- A3（弃）：后端直接托管 SPA —— 违背"反代重构 + IP 透传"要求，且 stdlib `http.server` 托管静态产物不如 nginx（缓存/gzip/优雅降级）。

**B. 前端交付物**
- B1（选定）：多阶段 Dockerfile（node 构建态 → nginx 运行态），`podman-compose up` 从源码到服务一步到位，符合"分别管理"。
- B2（弃）：宿主构建 dist 挂载进 nginx —— 部署依赖宿主 Node 环境与手工同步，只保留为开发态（`npm run dev` + vite proxy 指向 8088）。

**C. 历史筛选位置**
- C1（选定）：前端本地多维过滤全量 `/api/jobs`（状态/日期/来源IP/纸张/单双面/文件名关键字）。后端零筛选逻辑，diff 最小。
- C2（弃）：服务端查询参数筛选 —— 为小数据量引入一整套解析/测试，不值。

## 设计细节

### 1. 仓库与目录

```
print_server/                        # 工作区根（无 git）
├── docker-compose.yml -> taskalfa-print/docker-compose.yml   # 软链，根目录 podman-compose up
├── taskalfa-print/                  # 后端仓库（已有 main，新建 feat/frontend-split）
│   ├── docker-compose.yml           # 编排实体（按用户要求建在后端目录）
│   └── app/server.py                # 纯 API（改动见 §3）
└── print_vue/                       # 前端仓库（git init，脚手架初始提交 + feat 分支）
    ├── Dockerfile                   # 多阶段：node 构建 → nginx 运行
    └── nginx.conf                   # SPA 回退 + /api 反代 + XFF
```

### 2. compose 拓扑（已吸收构建审查结论）

```yaml
services:
  print-backend:
    build: /home/ruanfumin/Documents/dev_project/print_server/taskalfa-print（quay.io/fedora 基础镜像不动）
    container_name: print-backend          # 保证 nginx 上游名可解析（老版 podman-compose 只注册容器名）
    restart: unless-stopped
    environment: PRINTER_IP/PRINTER_PORT/TZ/DATA_DIR
    volumes: /home/ruanfumin/Documents/Docker/tasklafa_print/data:/data:Z
    # 不发布宿主端口，仅 compose 内部网络可达
  print-web:
    build: /home/ruanfumin/Documents/dev_project/print_server/print_vue
    ports: "8088:80"
    depends_on: print-backend
    restart: unless-stopped
```

- **build context 与 volumes 一律绝对路径**：podman-compose 对软链 compose 文件的相对路径解析与 docker-compose 不一致（官方 issue #268），绝对路径彻底绕开该坑（本机专用部署的捷径，注明即可）。
- 镜像引用统一加 `docker.1ms.run/` 前缀直拉（`docker.1ms.run/library/node` 与 `/library/nginx`）；quay.io 可直连不换；备选站 docker.m.daocloud.io。
- 后端 HEALTHCHECK 在 podman-compose 默认 OCI 格式下会被忽略（无害，勿依赖 compose 层健康检查做 depends_on condition）。

### 3. 后端改动（最小 diff）

1. **新增 `GET /api/jobs`**：返回全部作业（`created_ts` 倒序、`job_view` 包装），供历史页/在线打印页"最近 5 条成功"使用。`/api/state` 原样保留（在线打印页的打印机状态与轮询复用）。
2. **移除 `GET /` 的 ui.html 路由与 `app/ui.html` 文件**：前后端分离后后端是纯 API，旧界面职责由 print_vue 全量接替（上传/参数/预览几何/提交/测试页全功能对齐）。
3. **删除 `run.sh`**：部署方式由 compose 统一接管，双路径并存只会漂移（`.dockerignore` 同步移除该项）。
4. **测试修正**：`tests/test_http.py:65` 的 `test_index_served` 现断言 `GET /` 返回 200+doctype——删 ui.html 后必红，改为断言 404；新增 `/api/jobs` 用例（含倒序与 job_view 字段断言）；全量 pytest 必须全绿。

打印链路（gs → rastertokpsl_A3 → KPSL → 9100）、`jobs.json` 持久化、KEEP_DAYS=7 过期清理、`_client_ip()` 读 XFF 等逻辑**零改动**。

### 4. nginx 配置要点（print_vue/nginx.conf，已吸收构建审查 blocker 修正）

- `location /api/` → `proxy_pass http://print-backend:8080;`（**结尾不带斜杠**——带斜杠的 URI 部分会把 `/api/state` 重写为 `/state` 导致全量 404；无 URI 则原样透传）。
- 该 location 内**整组声明** `proxy_set_header`：`X-Forwarded-For $proxy_add_x_forwarded_for; X-Real-IP $remote_addr; Host $host;`（nginx 继承规则：location 内定义任一条则上层全部失效，必须成组写全）。
- `client_max_body_size 300m` 写在 `/api/` location 内（location 级覆盖 server 级；对齐后端 MAX_UPLOAD=300MB）；
- `proxy_read_timeout 300s`（大文件预览转换耗时长，防 504）；
- SPA：`try_files $uri $uri/ /index.html;`，静态资源 gzip + 缓存头。

### 5. 前端架构

- **依赖**：`vue@3`、`vue-router`、`tailwindcss@4` + `@tailwindcss/vite`、`daisyui@5`（CSS-first：`@import "tailwindcss";` + `@plugin "daisyui";`，官方 Vue3 安装路径；daisyUI 主题用 `@plugin "daisyui" { themes: light --default, ... }` 指定）。
- **前端 Dockerfile（多阶段）**：构建态 `docker.1ms.run/library/node:22-alpine`（≥22.18，满足 engines）→ 先 `COPY package.json package-lock.json` 再 `RUN npm ci --registry=https://registry.npmmirror.com`（容器内默认源拉不动）→ COPY 源码构建 → 运行态 `docker.1ms.run/library/nginx:stable-alpine`；**新增 print_vue/.dockerignore**（node_modules/dist/.git），防宿主 node_modules 进上下文。
- **目录**：`src/api/print.ts`（fetch 封装 + 全量类型注解：Job/PrinterStatus/PreviewInfo）、`src/views/{PrintView,HistoryView,ChangelogView}.vue`、`src/components/`（打印机状态卡、上传区、预览框、筛选栏、时间线）、`src/router/index.ts`。
- **在线打印页**：打印机状态卡（在线/型号/面板/页数）+ 拖拽上传（PDF/Office/图片/PS）+ 参数（单双面三选、份数、纸张 A4/A3/A5/Letter/Legal、页码范围、适应纸张）+ 预览（纸张框内按 `paper_pt/content_pt/margin_pt` 百分比定位内容区 + 缩略图分页，复刻旧 ui.html 几何算法）+ 打印/测试页按钮 + **最近 5 条成功作业**（`status==='done'` 取前 5）。4s 轮询沿用。
- **打印历史页**：全量 `/api/jobs` 表格（序号/文件名/大小/份数/单双面/纸张精度/状态/说明/打印时间/来源IP），多维筛选全在客户端：状态、日期起止、来源IP、纸张、单双面、文件名关键字；`KEEP_DAYS=7` 天数据量直接全渲染。
- **更新日志页**：`src/data/changelog.ts` 常量（版本/日期/标题/类型标签 added|changed|fixed|removed/条目[]），daisyUI timeline 左轴右卡渲染；初始条目 = 本次重构（含迁移说明：8088 入口不变、数据沿用）+ 从后端 git log 提炼的历史里程碑，文案按"说人话"规范。
- **字体**：MiSans 官方全量 zip `https://hyperos.mi.com/font-download/MiSans_Global_ALL.zip` 下载后取 **VF 可变字体单文件**（wght 150–700 覆盖全部 10 字重、全字符集，约 20MB）落 `public/fonts/`，`@font-face { src: url("/fonts/MiSansVF.ttf"); font-weight: 150 700; font-display: swap; }`，全局 `font-family: 'MiSans', ...`——单文件即"全量加载"，LAN 带宽无忧、无 unicode-range 切片；许可证免费商用但须署名，页脚与 README 注明"使用小米 MiSans 字体"。
- **开发态**：`vite.config.ts` proxy `/api` → `http://127.0.0.1:8088`。

### 6. 验证策略

1. 后端：`python -m pytest tests/` 全绿（含新增用例）。
2. 前端：`npm run build`（内含 vue-tsc 类型检查）零错误。
3. 集成（需放宽会话沙箱权限执行 podman）：compose 起栈 → `curl /api/health` 经 nginx 200 → 页面 200 → POST `/api/test` 经 nginx 后检查 `jobs.json` 中 `client_ip` 为本机真实 IP（XFF 链路有效性）。
4. 上线切换：验证全通过 → 停掉旧 8088 容器 → compose 正式绑定 8088 → 复测。

### 7. git 工作流

- `taskalfa-print`：`feat/frontend-split` → 完成后合并 `main`。
- `print_vue`：`git init` + 脚手架基线提交 → `feat/frontend-split` 开发 → 合并 `main`。
- 提交粒度：后端 API 改动 / compose+nginx / 前端各页 / 字体与文档各自独立提交，提交信息中文、说明 why。

### 8. 文档

- `taskalpha-print/README.md`：部署章节改为 compose 用法（加速镜像、软链、8088 入口、数据目录），删除 run.sh 引用。
- `print_vue/README.md`：结构、开发/构建命令、镜像构建说明。
- 更新日志数据（前端常量）+ 两仓库 `CHANGELOG.md` 同步。

## 风险与对策

| 风险 | 对策 |
|---|---|
| 会话沙箱拦 podman 运行时目录（实测已拦） | 构建/部署命令单独申请放宽权限执行 |
| 软链 compose 相对路径解析歧义（官方 issue #268） | 已决策：build context 与 volumes 全写绝对路径，坑不存在 |
| daisyUI5+Tailwind4 较新组合 | 已按官方 Vue3 安装路径固定写法，构建验证兜底 |
| MiSans 全字重下载源不稳 | 官方全量 zip 直链已核实；备选 npm 包 misans / GitHub 仓库 |
| 容器网 → 打印机 9100/SNMP 161 出站 | 已核实 pasta 下访问局域网另一设备协议层无障碍；SNMP 慢不影响打印发送（有 stale 缓存） |
| 老版 podman-compose 服务名 DNS 别名缺失 | 已决策：后端加 container_name: print-backend + restart 兜底 |
| 旧服务仍在 8088 冲突 | 验证期用临时端口，切换日"停旧 → 起 8088"一次完成 |

## 留给实施的决定

- daisyUI 主题（浅色系、克制配色，倾向 `corporate` 或 `light` 基调）。
- 更新日志初始条目的具体文案（从后端 git log 提炼，遵循"收益优先/说人话"规范）。
- nginx 静态资源缓存时长细节。

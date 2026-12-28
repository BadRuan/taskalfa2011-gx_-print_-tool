# TASKalfa 2011 局域网打印服务

在 Linux（fedora + rootless podman）上把 PDF / Office / 图片直接打印到 **京瓷 TASKalfa 2011**，
不依赖 CUPS 队列、不依赖 Windows 驱动，直接生成打印机原生的 **KPSL 光栅流** 走 9100 端口发过去。

中文 Web 前端在同级 `print_vue` 仓库（Vue 3 + TS + TailwindCSS + daisyUI）：拖文件 → **上传即出打印预览** → 确认无误再下单打印，
另有「打印历史」「更新日志」两页。本仓库只管后端 API 与打印管线，前后端分离、分别管理（2026-11-30 起）。

> 完整的技术调研、协议逆向过程、踩坑记录都在 [技术档案.md](技术档案.md)，本文件只讲「怎么用、怎么部署、目录里都是啥」。

---

## 它解决的核心问题

京瓷这台机器只认自家驱动，Linux 下没有可用驱动（官方 Linux 驱动包只提供 32/64 位滤镜 + PPD，且依赖 CUPS）。
本项目把整条链路自己实现了一遍：

```
PDF/Office/图片
   │  gs -sDEVICE=cups               ← 600dpi、可打印区尺寸、FIXEDMEDIA、8bpc 灰度
   ▼
CUPS raster（页头 1796B + 位图）
   │  rastertokpsl_A3（京瓷官方滤镜）
   ▼
KPSL 流（LSPK + J/D/C/S/G/P/B…/F/E/T 若干 chunk）
   │  补 3 个字节级修正（S.dw2 / 双面 / 页头 Duplex）
   ▼
TCP 192.168.0.199:9100
```

三个**必须**满足的条件（当初折腾最久的部分）：

1. **raster 必须 8bpc 灰度**（`-dcupsBitsPerColor=8 -dcupsColorSpace=3`）。
   1bpp 时打印机把每行字节数当成 600dpi 的点数来解释，横向被压成 1/8 幅——这就是最初「打印内容尺寸变形」的根因。
2. **页面尺寸用可打印区**（A4 = 571×822pt，取自 PPD 的 `ImageableArea`），并加 `-dFIXEDMEDIA`。
3. **滤镜参数只传 `PageSize=`**，不要传 `Resolution=`；调完滤镜再把 S 块第 3 个双字补成 `0x10000`
   （Windows 驱动恒定如此，官方滤镜默认写 0）。

## 目录结构

```
Dockerfile                    # 后端镜像：fedora + python3/Pillow/ghostscript/libreoffice + 官方滤镜
                              #   （原名 Containerfile，2026-11 更名，docker/podman 通用）
docker-compose.yml            # 双服务编排（print-backend + print-web），实现在本仓库，
                              #   软链到工作区根目录供 `podman-compose up` 使用
.dockerignore                 # 构建上下文只留 app/ 与 rastertokpsl_A3
.gitignore                    # 兜底：data/、日志、__pycache__ 不入库
app/main.py                   # FastAPI 应用装配：路由挂载、错误转换、启动后台线程（纯 API，无内置页面）
app/routers/                  # HTTP 层：health / state / jobs / print / preview（旧 server.py 的 do_GET/do_POST 分支）
app/services/                 # 业务层：conversion(转换+栅格+KPSL) / jobs(作业与队列) / db(SQLite) / preview / printer(SNMP) / sending(9100)
app/deps.py, schemas.py, config.py, errors.py   # 依赖注入、wire 序列化、常量配置、错误类型
fonts/                        # 公文常用字体（11 款）+ 69-ziti.conf Windows 字体名别名，
                              #   随镜像 COPY 到 /usr/share/fonts/ziti（见 fonts/README.md）
rastertokpsl_A3               # 京瓷官方滤镜（ELF x86-64，217KB）
kyocera_linuxdrv_..._v8.1305.zip  # 官方驱动包（PPD + 滤镜 + 安装脚本，逆向依据）
技术档案.md                    # ★ 全部技术结论、公式、踩坑清单
captures/                     # Windows 驱动正常打印的 9100 抓包（KPSL 金标准样本）
experiments/                  # 调试期的对照流（C/D/E.kpsl、标定页 cal.pdf、t1~t7.kpsl）
tools/                        # 解析 / 打补丁 / 发送 的一次性脚本
capture_proxy.py              # 抓包代理：8080 → 打印机 9100，落盘原始字节
tests/                        # 单元与接口测试（stdlib unittest，零依赖），见「测试与验证」
```

**持久化数据不在仓库里**（2026-11 起的目录约定）：

```
~/Documents/taskalfa-print/                    # 本仓库（后端）：设计文件（代码/文档/实验），入 git
~/Documents/taskalfa-print/print_vue/          # 前端仓库（Vue 3 + TS + TailwindCSS + daisyUI），独立管理
~/Documents/Docker/tasklafa_print/data/        # 容器 /data 卷：jobs/、preview/、conv-cache/、jobs.db、testkit/
                                               #   不入 git，docker-compose.yml 以 -v .../data:/data:Z 挂载
```

> ⚠️ 挂载源路径在**创建容器时写死**。以后再移动数据目录，必须改 `docker-compose.yml` 的挂载路径后
> `podman-compose up -d` 重建容器，否则 `podman start` 报 `getxattr ...: no such file or directory`（2026-11-18 踩过）。

## 部署指南（Podman / Docker）

### 端口与目录约定（部署前先看这个）

| 项 | 值 | 说明 |
|---|---|---|
| **Web 服务端口** | **8088/tcp** | 唯一需要对外开放的端口（print-web 容器 `${WEB_PORT:-8088}:8080`，容器内以非 root 的 nginx 用户监听 8080，绑不了 80）。后端 print-backend **不发布宿主端口**，只在 compose 内网供 nginx 反代 `/api/` |
| 打印机数据口（出向） | `192.168.0.199:9100/tcp` | 服务主动连打印机发 KPSL 流，**不需要映射、不需要开防火墙** |
| 打印机 SNMP（出向） | `192.168.0.199:161/udp` | 查在线状态 / 面板文本 / 累计页数 |
| **目录映射** | `<宿主>…/data` → 容器 **`/data`** | 作业、预览、`jobs.db`（v2.0.2 起从 `jobs.json` 迁移）、测试素材全在这里；**容器删了重建数据也不丢**，镜像里没有任何业务数据 |
| 其它入站端口 | 无 | 容器不需要其它任何入站端口 |

- 默认访问地址：`http://<主机IP>:8088/`（前端三页；API 在 `/api/`，由 nginx 反代到后端）
- 防火墙只需放行 8088（firewalld）：
  ```bash
  sudo firewall-cmd --add-port=8088/tcp --permanent && sudo firewall-cmd --reload
  ```

> ⚠️ **本服务没有任何访问控制**（2026-11 决定不做鉴权）：任何能连到 8088 的人都能上传文件、
> 发起打印、查看作业历史。防火墙放行时**只对可信局域网开放**，不要映射到公网。

### 一键部署（podman-compose，推荐）

前提：podman ≥ 4 + podman-compose；`taskalfa-print`（本仓库）与 `print_vue` 两个仓库**同级**。

```bash
# 1. 数据目录（挂载源必须先存在）
mkdir -p /home/ruanfumin/Documents/Docker/tasklafa_print/data

# 2. 构建两个镜像（--format docker：让 Dockerfile 的 HEALTHCHECK 生效；
#    --http-proxy=false：构建容器不继承宿主代理，基础镜像与依赖走国内镜像源/加速站）
podman build --format docker --http-proxy=false -t tasklafa-print-backend:latest taskalfa-print
podman build --format docker --http-proxy=false -t tasklafa-print-web:latest print_vue

# 3. 根目录起栈（compose 实体在 taskalfa-print/docker-compose.yml，
#    工作区根目录的 docker-compose.yml 是指向它的软链）
cd ~/Documents/print_server   # 两个仓库的共同上级目录
podman-compose up -d
```

访问 `http://<主机IP>:8088/`。改端口：`WEB_PORT=9090 podman-compose up -d`（改的是宿主发布端口）。

**为什么要先 `podman build` 再 `up`**：podman-compose 的 `build` 不带 `--format docker`，
OCI 格式构建会**静默忽略 Dockerfile 的 HEALTHCHECK**（项目自述限制）。先用 `podman build --format docker`
预构建、`up` 直接引用镜像，健康检查才生效。

> ⚠️ **`podman-compose up` 会在你以为不会构建的时候重建镜像**（实测 2026-12-25，podman-compose 1.6）。
> 它判断「要不要重建」看的是**源码 mtime 与镜像时间**，而不是你有没有传 `--build`：
>
> - `up -d --force-recreate` 会重建镜像（`--force-recreate` 也管镜像）；
> - 就算加了 `--no-build`，**只要工作区文件比镜像新它仍然重建**——而 `git checkout` /
>   合并分支 / 换分支都会重写文件、刷新 mtime。
>
> 这两条路径都走 podman-compose 自己的 **OCI build**，HEALTHCHECK 会被**静默丢弃**：
> `podman inspect <容器> --format '{{json .Config.Healthcheck}}'` 变成 `null`，无任何报错。
> 所以**每次 `git checkout`/合并之后都要重新用 `--format docker` 构建一次**，并且核对镜像
> 没被换掉（镜像 ID 与 Created 时间都不能变）：
>
> ```bash
> podman build --format docker --http-proxy=false -t tasklafa-print-backend:latest taskalfa-print
> podman image inspect localhost/tasklafa-print-backend:latest --format '{{.ID}} {{.Created}}'   # 记下
> podman-compose up -d --no-build --force-recreate print-backend
> podman image inspect localhost/tasklafa-print-backend:latest --format '{{.ID}} {{.Created}}'   # 必须没变
> podman inspect print-backend --format '{{json .Config.Healthcheck}}'                          # 必须非 null
> ```
> ```bash
> podman build --format docker --http-proxy=false -t tasklafa-print-web:latest print_vue
> podman inspect print-web --format '{{json .Config.Healthcheck}}'                          # 必须非 null
> ```
>
> 前后端**都已定义 HEALTHCHECK**（前端探容器内 `http://127.0.0.1:8080/`，用镜像自带 busybox
> `wget -Y off`——带 `-Y off` 是因为宿主 `http_proxy` 会被透传进容器，busybox wget 连 127.0.0.1
> 也会走代理，导致无端 unhealthy）。

### ⚠️ compose 的 build.context 为什么用 `${WORKSPACE_DIR}` 而不是 `..`

实测坑（2026-12-25）：**podman-compose 通过根目录软链调用时，会把`软链所在目录的上一级`当成
基准目录**——软链在 `print_server/`，它却把 `dev_project/` 当基准，导致 `context: ..` 多退一层，构建报：

```
OSError: Dockerfile not found in .../dev_project/taskalfa-print/Dockerfile
```

而在 `taskalfa-print/` 内直接调用时 `..` 又是对的——两种调用方式冲突。因此 `docker-compose.yml` 改用
显式变量，默认值即当前部署的绝对路径（变量插值的结果**不会**再被拼接基准目录，两种调用方式行为一致）：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `WORKSPACE_DIR` | `/home/ruanfumin/Documents/dev_project/print_server` | 工作区根（两个仓库的共同上级）。换机器/换用户名时覆盖它，或直接改 compose 里的默认值 |

> 注意 `context` 必须指向**各自仓库目录**（`${WORKSPACE_DIR}/taskalfa-print`、`${WORKSPACE_DIR}/print_vue`），
> 不是工作区根：两个 Dockerfile 的 `COPY` 路径（`app/`、`requirements.txt`、`rastertokpsl_A3`）都是相对于仓库根的。

**国内网络说明**（2026-11-30 实装）：
- 后端镜像：基础镜像 `quay.io/fedora/fedora`（quay 国内可达）；Dockerfile 内已把 dnf 源替换为中科大 USTC（`mirrors.ustc.edu.cn/fedora/…`，注意 USTC 布局**没有** `/linux` 段）并禁用 metalink / cisco-openh264。
- 前端镜像：基础镜像走 `docker.1ms.run` 加速站（`docker.1ms.run/library/node:24-alpine`、`docker.1ms.run/library/nginx:stable-alpine`）；npm 依赖走 `registry.npmmirror.com`（Dockerfile 内已写）。
- 换加速站只需改两个 Dockerfile 的 `FROM` 前缀（备选 `docker.m.daocloud.io`）。

### compose 服务拓扑（docker-compose.yml）

| 服务 | 镜像 | 端口 | 说明 |
|---|---|---|---|
| `print-backend` | `tasklafa-print-backend:latest` | 不发布宿主端口 | 打印管线 API（8080 在 compose 内网）；挂载 `/home/ruanfumin/Documents/Docker/tasklafa_print/data:/data:Z` |
| `print-web` | `tasklafa-print-web:latest` | `${WEB_PORT:-8088}:8080` | nginx（**非 root**，容器内听 8080，自带 HEALTHCHECK）托管前端静态文件 + 反代 `/api/` 到 `print-backend:8080` |

**打印来源 IP 由服务端自己判定，记录的是**客户端在局域网里的真实地址**：nginx
（`print_vue/nginx.conf`）用 `proxy_set_header X-Forwarded-For $remote_addr` **覆盖**该头，
后端 `app/deps.py::client_ip` 取 XFF 的**最后一跳**（客户端自带的首跳一律不采信，防伪造），
无 XFF 时用直连地址，非法/缺失记为 `-`。

前端**不再**上报 `client_ip`：内网部署下浏览器探到的公网 IP 是整栋楼共享的出口地址，
对「谁打的」没有意义；旧版前端仍带这个字段也无妨，后端只把它当普通表单字段忽略。

只重建后端镜像并滚动更新：

```bash
podman build --format docker --http-proxy=false -t tasklafa-print-backend:latest taskalfa-print
podman-compose up -d   # 有新镜像会自动重建对应容器；作业数据不受影响
# 需要强制重建容器时加 --no-build，否则 podman-compose 会自己重建 OCI 镜像（丢 HEALTHCHECK）
# podman-compose up -d --no-build --force-recreate print-backend
```

### 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `PRINTER_IP` | `192.168.0.199` | 打印机 IP（compose 里 print-backend 的 environment） |
| `PRINTER_PORT` | `9100` | 打印机数据端口 |
| `WEB_PORT` | `8088` | **宿主**发布端口（print-web 的 `${WEB_PORT:-8088}:8080`），起栈时以环境变量传入。与容器内监听端口 `8080` 是两回事，后者固定不改 |
| `TZ` | `Asia/Shanghai` | 时区（任务列表的打印时间按它显示） |
| `DATA_DIR` | `/data` | 容器内数据目录，必须与挂载点一致，**不要改** |
| `KEEP_DAYS` | `30` | 原始上传文件保留天数；超期只回收作业目录中的文件，历史记录长期保存在数据库 |
| `MAX_PRINT_PAGES` | `200` | **单次**打印页数上限；超限 400 并提示拆分。光栅 A4@600dpi 约 32.6 MB/页、A3 约 66.5 MB/页，按宿主机磁盘调 |
| `MAX_RASTER_BYTES` | `2147483648`（2 GiB） | 单次打印的中间数据（光栅）体积上限；同时校验磁盘余量（光栅+KPSL 双份 + 256 MB） |
| `MAX_IMAGE_FRAMES` | `50` | 多帧图片（多页 TIFF/GIF）帧数上限 |
| `MAX_IMAGE_TOTAL_PIXELS` | `200000000` | 多帧图片**累计**像素上限（不是单帧），防多帧把内存吃干 |
| `LOG_LEVEL` | `INFO` | `app.*` 日志器级别（uvicorn 把 root 留在 WARNING，不设这个就看不到「缓存命中」「OOXML 预处理」这类 INFO 日志）；设 `WARNING` 即回到只打异常 |
| `DATA_HOST_DIR` | `/home/ruanfumin/Documents/Docker/tasklafa_print/data` | **宿主**数据目录（compose 变量），换机器/换用户时用它覆盖挂载源 |
| `WORKSPACE_DIR` | `/home/ruanfumin/Documents/dev_project/print_server` | **工作区根**（两个仓库的共同上级），决定 compose 的 `build.context`；换机器时覆盖实现可移植 |

换打印机/换网络改 `docker-compose.yml` 里 print-backend 的 `PRINTER_IP`/`PRINTER_PORT`（现支持环境变量覆盖：`PRINTER_IP=10.0.0.5 podman-compose up -d`），或者直接改文件，然后 `podman-compose up -d`。

换机器/换用户名：`docker-compose.yml` 的 `build.context` 已改为相对路径（`..` / `../print_vue`），不再写死绝对路径；只有数据目录挂载源需要 `DATA_HOST_DIR=<你的路径>` 覆盖。

上传文件后即生成一条「未打印」记录，打印时就地流转为「已打印 / 失败」，历史长期保留；超过 `KEEP_DAYS` 的原始文件会被回收，记录本身不删除。

### 日常运维

| 操作 | 命令 |
|---|---|
| 构建 + 起栈 | `podman build --format docker --http-proxy=false -t tasklafa-print-backend:latest taskalfa-print`（前端同理）+ `podman-compose up -d` |
| 看日志 | `podman-compose logs -f --tail 100`（单服务：`podman logs -f --tail 100 print-backend`；`app.*` 的 INFO 日志由 `LOG_LEVEL` 控制，默认开） |
| 停止并删除容器 | `podman-compose down`（**数据不受影响**） |
| 看容器状态 | `podman-compose ps` |
| 健康检查 | `curl http://127.0.0.1:8088/api/health` → `{"ok": true}` |
| 健康状态 | `podman inspect print-backend --format '{{.State.Health.Status}}'` → `healthy`（前端同理：`podman inspect print-web`） |
| 查 HEALTHCHECK 是否还在 | `podman inspect print-backend --format '{{json .Config.Healthcheck}}'`（`null` = 被 podman-compose 重建丢掉了，见上文重新构建） |

### 数据备份与迁移

```bash
# 备份（整个数据目录，含作业记录与历史预览）
tar czf taskalfa-data-$(date +%F).tgz -C /home/<你>/Documents/Docker/tasklafa_print data

# 恢复 / 换机器：解包回原路径，再重建容器
tar xzf taskalfa-data-2026-11-18.tgz -C /home/<你>/Documents/Docker/tasklafa_print/
cd ~/Documents/print_server && podman-compose up -d
```

> ⚠️ **挂载源路径在创建容器时写死**。以后再移动数据目录，必须改 `docker-compose.yml` 的挂载路径后
> `podman-compose up -d` 重建容器，否则 `podman start` 报 `getxattr /旧路径/data: no such file or directory`（2026-11-18 踩过）。

### 故障排查

| 现象 | 原因与解法 |
|---|---|
| `podman start` 报 `getxattr …/data: no such file or directory` | 挂载源目录被移动/删除 → 把数据放回原路径，或改 `docker-compose.yml` 的挂载路径，然后 `podman-compose up -d` 重建容器 |
| `PermissionError: '/data/jobs'` | SELinux 拦截 → 挂载少了 `:Z`，重建容器 |
| 上传 docx 字体仍不对（升级到老镜像之前的部署后） | `/data/.lo` 是加字体前创建的 LibreOffice 用户配置，缓存了旧字体列表 → `rm -rf /data/.lo` 后 `podman-compose up -d` 重启容器 |
| 页面打不开 8088 | 容器没起来（`podman-compose ps`）/ 防火墙没放行 8088 / `WEB_PORT` 与映射端口不一致 |
| 状态卡显示打印机离线 | `PRINTER_IP` 是否正确、9100/161 出向是否通、打印机是否休眠或无纸 |
| 页面能打开但什么都不能做（F12 里 `/api/*` 全是 **502**） | 后端容器重启/重建后换了 IP（实测 `10.89.1.2` → `10.89.1.4`），而 nginx 对字面上游名只在**启动时**解析一次 → 重启 `print-web` 即恢复；前端 **v2.11.1** 起已改为变量式上游 + 启动时从 `/etc/resolv.conf` 生成 resolver（`valid=5s`），后端换 IP 最多 5 秒自愈，无需再重启前端 |
| 构建时拉不到基础镜像 / dnf 源 404 | 本环境 `docker.io` 不可达，基础镜像走 `quay.io` 与 `docker.1ms.run`（Dockerfile 已写）；dnf 源是 USTC，若再 404 先 `curl` 验证 repomd.xml 真实路径再改 sed |

## Web 前端（print_vue 仓库，三页）

界面在同级 `print_vue` 仓库（Vue 3 + TS + TailwindCSS + daisyUI，MiSans 全字重自托管）：

- **在线打印**：打印机状态卡（4 秒轮询）+ 拖拽上传 + 打印预览 + **最近 5 条成功打印记录**。
- **打印历史**：完整打印记录表格，支持多维筛选（状态 / 日期 / 来源 IP / 纸张 / 单双面 / 文件名）。
- **更新日志**：时间线 + 版本卡片（`print_vue/src/data/changelog.ts` 维护，keep-a-changelog 六类型）。

前端沿用的打印交互语义（API 契约不变）：

- 上传：拖拽或点击，多文件会**按顺序合并成一个作业**。
- 参数：单面 / 双面长边 / 双面短边（**默认双面长边**，办公文档最常见的装订方式）、份数、纸张（A4/A3/A5/Letter/Legal）、页码范围、是否「适应纸张大小」。
  分辨率固定 600dpi（打印机原生），不再暴露 300dpi 选项。
- **页码范围（所见即所得）**：格式 `1-4`、`3`、`2-`（起始必填，结束可省）。预览只渲染这个范围，
  缩略图页码显示的是**文档真实页号**（如「第 5 页 · 打印范围 4-6 · 共 9 页」），改范围会立刻重渲预览；
  打印时以预览时的范围为准。起始页超出文档页数直接返回 400（不静默打全部），
  结束页超出自动夹到末页；留空 = 全部页。
- **打印预览**：选完文件（或改纸张/适应纸张/页码范围）自动渲染。预览和正式打印共用同一套几何参数
  （可打印区尺寸 + `-dFIXEDMEDIA` + `-dPDFFitPage` 或 `PageOffset` 裁边），
  所以白边、裁切、缩放与真实出纸一致。缩略图网格切页；每页缩略图上可直接左/右转 90°（点两次即 180°，不再有 0/90/180/270 四档按钮），选中后可在工具栏调整该页缩放/适应纸张。
- **旋转后是否撑满纸张（`rotate_shrink`，默认「撑满」）**：转 90°/270° 时默认让**纸张跟着换向**
  （A4 竖版 → 横向画面 822×571pt），内容仍是 100%——旧行为是把内容按 `min/max`（A4 ≈ 0.707）
  缩小后塞回竖版纸盒，转一下就出纸变成 71%。需要「纸不变、内容缩到纸内」时，在工具栏把
  「旋转后」切到「缩小以适应」（`rotate_shrink=1`），即旧行为。想更小仍用缩放控件（50–100%）。
  该参数逐页生效（`per_page` 里同名字段），180° 不换向、两种模式等价。
  **旋转后的平移补偿**：`/PageOffset` 是在 `BeginPage` 变换之后施加的（不随内容旋转），
  而可打印边距左右不等，所以 `page_transform` 用「设备盒中心 − PageOffset 实际效果」
  作首 translate、用「可打印区中心」作尾 translate——四种旋转都把内容摆到纸面中心；
  不补的话左转/右转结果不一样（实测 90° 偏 2pt、270° 偏 22pt、180° 偏 24pt）。
  真 gs 像素断言（内容中心落在纸面中心、撑满时墨色覆盖 > 99%）在
  `tests/test_functions.py::RotateFillGeometryTests`。
- **改设置就地重画**：旋转/缩放/纸张/页码范围改动不再重传文件，而是带着预览 token 调
  `POST /api/preview/<token>/settings`，服务端只重画 effective 参数真正变化的那几页
  （单独转一页约 0.28s）。
- 打印：点「开始打印」时提交预览 token + 预览阶段登记的记录 `job_id`，服务端直接复用已转换好的 PDF
  （不再重传文件），并让那条「未打印」记录就地流转为「已打印」——历史里一个文件只有一条记录。

### HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 已移除（2026-11-30 前后端分离，内置页面删除，恒 404；页面改由 print_vue 提供） |
| GET | `/api/health` | `{"ok": true}` |
| GET | `/api/state` | 打印机状态 + 最近作业列表 |
| GET | `/api/jobs` | 打印记录，按创建时间倒序。查询参数（均可选，多个条件 AND）：`limit`(1–1000)/`offset`（分页）、`status`(unprinted/pending/printing/done/error)、`paper`、`duplex`(off/long/short)、`client_ip`（子串，忽略大小写）、`q`（文件名子串，忽略大小写）、`date_from`/`date_to`（`YYYY-MM-DD`，**本地时区日历日**，含当天）。响应 `{jobs, total, papers, offset, limit?}`——`total` 是**命中筛选**的条数、`papers` 是**全库**纸张（供下拉）。非法枚举/日期 → 400；不传任何参数 → 全量（旧行为） |
| POST | `/api/preview` | multipart：`files`(可多个) / `paper` / `fit`或`fit_to_page` / `pages`（如 `1-4`）/ `rotate`(0/90/180/270) / `rotate_shrink`(1=旋转后缩小以适应纸张，缺省 0=撑满，纸随内容转) / `scale`(百分数) / `per_page`(逐页 JSON) / `job_id`(复用预览建档记录) → 预览 token + 每页 PNG 地址；页码范围格式错 → 400（来源 IP 由服务端从 XFF 最后一跳判定，不接受前端上报） |
| GET | `/api/preview/<token>/p<N>.png` | 预览图（灰度 PNG，120dpi，页号=文档真实页号；URL 带 `?v=<rev>` 做缓存失效） |
| POST | `/api/preview/<token>/settings` | JSON：`paper`/`fit_to_page`(或`fit`)/`pages`/`rotate`/`rotate_shrink`/`scale`/`per_page`/`job_id`，就地重渲染（不重传文件），响应与 `POST /api/preview` 同形；token 过期 → 404 `preview_expired` |
| POST | `/api/print` | multipart：`token`（+ 可选 `job_id` 复用预览记录）或 `file` + `copies`/`duplex`/`paper`/`pages`/`fit` → 400 字段不合法（份数、页码范围、`job_id` 不存在/已打印）；413 超限；503 并发满 |
| GET | `/api/stats` | 数据总览累计值 `{print_count, sheets, devices}`：`print_count` 只算**已打印**（`status=done`）的作业条数，`sheets` 是这些作业实际用的实体纸张数（双面两页算一张，再乘份数；老记录无该列时按 pages/duplex/copies 现算），`devices` 是**全部记录**里去重的来源 IP 台数（排除 `-`/空）。无查询参数 |
| POST | `/api/test` | 打印内置测试页 |

错误响应统一为 `{"error": "中文说明", "code": "机器可读码"}`（4xx/5xx 同形）。`code` 用于客户端分支，
目前有 `bad_request` / `payload_too_large` / `preview_invalid` / `preview_expired` / `record_not_found` /
`record_conflict` / `not_found` / `busy` / `internal_error`，完整语义表见 `app/errors.py` 文件头。

## 测试与验证

```bash
# 宿主（只要 python3；gs / pdfinfo / libreoffice 相关用例自动 skip）
python3 -m unittest discover

# 宿主 .venv：完整本地验证（带 httpx，接口用例也真跑；gs/LO 相关仍 skip）
DATA_DIR=$(mktemp -d) .venv/bin/python -m unittest discover -s tests -t .

# 容器内：gs / pdfinfo / libreoffice 齐备，含 39 条 HTTP 接口用例在内**全部真跑**
# （只有读仓库源码树的 FontsConfTests 会 skip：镜像里没有 fonts/ 与 Dockerfile）。
#
# httpx 是 TestClient 的测试依赖，**不进运行时镜像**，这里临时装一次；因此容器需要
# 能访问 pip 源。宿主走代理时才出网的环境下加 --network=host + 代理变量（本项目
# 部署机就是这种，实测不加会 `No matching distribution found for httpx`）：
podman run --rm --network=host \
  -e http_proxy="$http_proxy" -e https_proxy="$https_proxy" \
  --entrypoint bash -v "$PWD/tests:/app/tests:Z" tasklafa-print-backend:latest \
  -c 'python3 -m pip install -q -r /app/requirements-dev.txt \
        -i https://pypi.tuna.tsinghua.edu.cn/simple \
      && cd /app && DATA_DIR=$(mktemp -d) python3 -m unittest discover -s tests -t .'

# 离线端到端：容器内单测 + xlsx/pptx/pdf 上传打印全链路，
# 用假打印机收流并与 captures/ 金标准逐字节比对（不打真纸）
python3 experiments/offline_e2e.py    # 需要 podman
```

## 工具脚本（`tools/`）

| 脚本 | 用途 |
|---|---|
| `kpsl_dump.py` / `kpsl_compact.py` | 按 chunk 解析 KPSL 流，打印各字段（compact 版只打印头部若干双字） |
| `lspk_parse.py` | 早期版本 LSPK 解析器 |
| `patch_chunk.py <file> <tag> <idx> <value>` | 通用补丁：把某个 chunk 的第 idx 个双字改成 value |
| `patch_s.py <file> <value>` | 专改 S 块第 3 个双字（正常应恒为 `0x10000`） |
| `patch_b_dw12.py <file> <value>` | 批量改所有 B 块的第 12 个双字 |
| `patch_raster_w.py <raster> <width>` | 改 CUPS raster 页头的 `cupsWidth` |
| `send_kpsl.py <file>` | 把 KPSL 文件直接发到打印机 9100（在 fedora 上执行） |
| `make_cal_ps.py` / `make_scale_ps.py` | 生成毫米标定页 PostScript，用于验证尺寸/缩放/边距 |

## 已知限制

- **单次打印有资源上限**：默认 200 页 / 2 GiB 中间数据（`MAX_PRINT_PAGES`、`MAX_RASTER_BYTES`），并校验磁盘余量。超限直接 400 提示拆分成多次打印——光栅 A4@600dpi 约 32.6 MB/页，没有上限时一次 200 页请求就能产出 6.5 GB。

- **转换缓存**：`/data/conv-cache/` 按「文件内容哈希 + LibreOffice 版本」缓存 Office 文档转出的 PDF（同一份文件重复预览/打印直接复用），`KEEP_DAYS` 内未命中即回收；想强制重新转换（例如怀疑产物过时）删掉该目录即可——缓存键已包含 LibreOffice 版本，换镜像不会误用旧产物。
- **docx 页脚文本框预清洗**：转换前会摘掉页眉/页脚里的 Word 私有属性 `mso-fit-shape-to-text`（见 `app/services/ooxml.py`）。该属性会让 LibreOffice 陷入布局死循环（58s 且只导出前 10 页/26 页）；摘掉后页脚按文本框原尺寸渲染，版式不变。正文里的同名属性不碰。
- 只针对 TASKalfa 2011（驱动包是 TASKalfa 1800/2200 系列的 GDI 滤镜，同源）。
- **旋转后撑满（横向出纸）只做了离线几何核对，未做真机出纸验证**：设备盒换成横向后，
  rastertokpsl 按每页自己的页头打包（A4 横版 822×571pt → 600dpi 6850×4758 像素），
  打印机是否按横向走纸、会不会自行再旋转一次需现场确认。若实机不符（出纸方向不对/内容被裁），
  把工具栏「旋转后」切到「缩小以适应」（`rotate_shrink=1`）即回到早已用真机验证过的纵向路径。
- 预览最多渲染 12 页，预览产物保留 24 小时后自动清理；「未打印」草稿的免重传 token 超过 24 小时后失效，此时需重新上传同一文件（文件签名一致仍复用同一条记录）。
- 打印机忙时会拒绝连接，服务端重试 3 次、间隔 5 秒；仍失败则作业报错。
- 打印机**无纸/卡纸**时作业会被静默丢弃（页面计数不涨），服务端无法感知，只能看面板。
- A3 / A5 / Letter / Legal 的可打印区按 PPD 表计算，几何已离线核对，但未全部真机出纸验证。

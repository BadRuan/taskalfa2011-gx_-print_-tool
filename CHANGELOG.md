# 更新日志

本文件记录 **后端（taskalfa-print）** 的变更，格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。
面向使用者的网页端更新日志见前端 `print_vue/src/data/changelog.ts`（内容同源）。

## [Unreleased]

### Added

- 接受前端上报的终端公网 IP：`reported_ip` 校验表单 `client_ip` 字段（仅接受合法 IPv4/IPv6，超长直接视为非法），非法或缺失时回退服务端来源 IP（XFF 首跳 / 直连）；打印、预览、测试三个端点均已接入。
- 上传即建档：预览提交时登记一条「未打印」记录，后续打印就地流转（不重复建档），文件签名一致时复用同一条，历史中一个文件一条。
- 逐页渲染设置：`per_page` 随预览 token 透传至打印渲染，单页旋转/缩放/适应纸张与屏幕预览几何一致（所见即所打）。
- `KEEP_DAYS` 支持环境变量配置（默认 30 天）。

### Changed

- 历史记录长期保留；仅按文件年龄回收作业目录中的原始上传文件，不再删除数据库记录。
- 状态展示归一化：「已发送」改为「已打印」，新增「未打印」；历史记录读取时兼容旧文案。
- 纸张展示列只输出纸张（不再拼接精度）。

### Fixed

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

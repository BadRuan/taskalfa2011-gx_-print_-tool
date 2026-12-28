# ============================================================
# TASKalfa 2011 局域网打印服务 · 镜像定义
#
# 构建/运行：仓库根目录 podman-compose up（见 docker-compose.yml）
#
# 目录约定（重要）：
#   项目设计文件（代码/文档/实验）→ ~/Documents/taskalfa-print（本仓库，纳入 git）
#   持久化数据（作业/预览/jobs.json）→ ~/Documents/Docker/tasklafa_print/data
#   数据目录不进镜像、不进 git，由 docker-compose.yml 以 -v .../data:/data:Z 挂载；
#   挂载源路径在创建容器时写死，移动数据后必须重建容器。
#
# 已验证环境：Fedora 45 + rootless podman 6.1.3 + quay.io（docker.io 不可达）
# ============================================================
FROM quay.io/fedora/fedora:latest

# PYTHONUNBUFFERED：python 日志实时可见；DATA_DIR 必须与 compose 挂载点一致
# TZ：fmt_ts 用 localtime 显示作业时间，容器不设会回退 UTC（差 8 小时）
ENV LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    TZ=Asia/Shanghai \
    http_proxy="" \
    https_proxy="" \
    no_proxy="" \
    HTTP_PROXY="" \
    HTTPS_PROXY="" \
    NO_PROXY=""

# 打印链路依赖：
#   python3 + Pillow      服务与图像/PDF 处理
#   ghostscript           cups 设备生成 CUPS raster（必须 8bpc 灰度，见技术档案 6 节）
#   poppler-utils/psutils PDF 工具（pdfinfo 取页数）
#   libreoffice-writer    docx → PDF
#   libreoffice-calc      xlsx → PDF（缺了会报 source file could not be loaded，实测）
#   libreoffice-impress   pptx → PDF（同上）
#   cups-libs             滤镜运行时依赖
#   fontconfig + Noto CJK 中文字体（否则中文变方框）；Noto Serif CJK 供「宋体」别名落地
#   fonts/ → /usr/share/fonts/ziti：公文常用字体（仿宋_GB2312、楷体_GB2312、方正小标宋等），
#     docx 引用的字体名直接命中；69-ziti.conf 把宋体/黑体/微软雅黑等 Windows 名别名到已装字体，
#     否则 LibreOffice 全部替换成 Noto Sans，公文版式失真（见 fonts/README.md）
# 国内网络 mirrors.fedoraproject.org 不可达（dnf 源同镜像一样走国内加速站）：
#   dnf5 的 repo 定义在 /usr/share/dnf5/repos.d/，metalink 换中科大 USTC baseurl（USTC 布局无 /linux 段）；
#   fedora-cisco-openh264 无国内镜像，直接禁用。
# 构建时请加 --http-proxy=false，避免宿主 127.0.0.1 代理被透传进容器导致联网失败。
RUN sed -i 's|^#baseurl=http://download.example/pub/fedora/linux|baseurl=https://mirrors.ustc.edu.cn/fedora|; s|^metalink=|#metalink=|' /usr/share/dnf5/repos.d/fedora*.repo \
    && sed -i 's|^enabled=1|enabled=0|' /usr/share/dnf5/repos.d/fedora-cisco-openh264.repo \
    && dnf -y install --setopt=install_weak_deps=False \
        python3 \
        python3-pillow \
        python3-pip \
        ghostscript \
        poppler-utils \
        psutils \
        libreoffice-writer \
        libreoffice-calc \
        libreoffice-impress \
        cups-libs \
        fontconfig \
        google-noto-sans-cjk-fonts \
        google-noto-serif-cjk-fonts \
    && dnf clean all \
    && rm -rf /var/cache/dnf

# FastAPI + uvicorn（Fedora 仓库无此包，pip 走清华 TUNA 镜像加速）
# 依赖清单与版本区间集中到 requirements.txt，避免镜像重建时无约束拉到不兼容新版本。
# 测试依赖清单只作为**文件**带进镜像（不安装）：容器内跑完整测试时需要
# `pip install -r /app/requirements-dev.txt` 才能把 HTTP 接口用例真跑起来。
COPY requirements.txt /tmp/requirements.txt
COPY requirements-dev.txt /app/requirements-dev.txt
RUN pip install --no-cache-dir --break-system-packages \
    -i https://pypi.tuna.tsinghua.edu.cn/simple \
    --trusted-host pypi.tuna.tsinghua.edu.cn \
    -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

WORKDIR /app

# 服务代码 + 京瓷官方滤镜（--chmod 直接在 COPY 层设执行位，省一层）
# 注意：COPY app /app/app 保留目录结构，使 `import app.main` 能找到 /app/app/main.py
COPY --chmod=755 app /app/app
COPY --chmod=755 rastertokpsl_A3 /app/rastertokpsl_A3

# 公文字体 + Windows 字体名别名：fc-cache 在构建期生成缓存，运行期零开销。
# COPY 整个 fonts/（.ttf + 69-ziti.conf；README 被 .dockerignore 的 *.md 排除），
# 避免 *.ttf 通配静默漏掉未来的 .otf/.ttc/.TTF。
COPY fonts/ /usr/share/fonts/ziti/
COPY fonts/69-ziti.conf /etc/fonts/conf.d/69-ziti.conf
# 构建期硬断言：别名目标族名不存在就让 build 失败（Fedora 改包名/字体漏装时
# 不静默上线，否则公文又会回退成 Noto Sans 而测试全绿）。fc-match 的字符串
# 参数会按 Name-Style 解析（连字符被当 style 分隔），必须用 :family= 显式语法。
RUN fc-cache -f >/dev/null \
    && for fam in 'Noto Serif CJK SC' 'Noto Sans CJK SC' 'KaiTi_GB2312' \
                  'FangSong_GB2312' 'FZHei-B01' 'FZXiaoBiaoSong-B05S'; do \
         fc-match -f '%{family[0]}\n' ":family=$fam" | grep -qx "$fam" \
           || { echo "缺失字体族: $fam"; exit 1; }; \
       done

# 兜底目录；真实数据来自挂载卷，镜像内不存放任何业务数据
RUN mkdir -p /data/jobs

EXPOSE 8080

# 健康检查探容器内固定的 8080（与 ENTRYPOINT 一致）。
# 不要改成读 WEB_PORT：那是 compose 的**宿主**发布端口，与容器内监听端口无关，
# 一旦宿主传了别的值就会让容器永久 unhealthy。
# 注意：podman build 默认 OCI 格式会忽略 HEALTHCHECK，构建时需 --format docker。
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/api/health', timeout=4)"

# 容器内以 root 运行：rootless podman 会把它映射回宿主 uid 1000，
# 才能写入宿主持久化目录 /data（改非 root 会 PermissionError，勿动）
# FastAPI 通过 uvicorn 启动；--host 0.0.0.0 允许容器外访问
ENTRYPOINT ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]

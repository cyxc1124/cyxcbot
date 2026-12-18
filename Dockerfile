# 构建期代理（可选）。GitHub 不传则为空；只 ARG 不 ENV，避免运行时走 CI 代理。
ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY
ARG ALL_PROXY
ARG http_proxy
ARG https_proxy
ARG no_proxy
ARG all_proxy

# Web Admin 前端构建阶段
FROM node:26-slim AS web-builder

ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY
ARG ALL_PROXY
ARG http_proxy
ARG https_proxy
ARG no_proxy
ARG all_proxy
WORKDIR /app/web
COPY web/package.json web/package-lock.json ./
COPY scripts/secure_npm.cjs /app/scripts/secure_npm.cjs
COPY shared/security/*.cjs shared/security/*.json /app/shared/security/
RUN node ../scripts/secure_npm.cjs ci
COPY web/ ./
ARG GIT_TAG=""
ARG GIT_COMMIT=""
ARG GIT_BRANCH=""
ARG BUILD_TIME=""
ENV GIT_TAG=${GIT_TAG} \
    GIT_COMMIT=${GIT_COMMIT} \
    GIT_BRANCH=${GIT_BRANCH} \
    BUILD_TIME=${BUILD_TIME}
RUN node ../scripts/secure_npm.cjs run build

# Python 依赖构建阶段：material-color-utilities 没有 cp315 的 Linux wheel，需要编译器；
# 编译工具只留在本阶段，运行时镜像只复制安装结果
FROM python:3.15-slim AS py-builder

ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY
ARG ALL_PROXY
ARG http_proxy
ARG https_proxy
ARG no_proxy
ARG all_proxy

WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
COPY scripts/secure_pip.py scripts/secure_pip.py
COPY shared/__init__.py shared/__init__.py
COPY shared/security/__init__.py shared/security/__init__.py
COPY shared/security/ca.py shared/security/ca.py
COPY shared/security/distrusted_roots.json shared/security/distrusted_roots.json
COPY shared/security/distrusted_keys.json shared/security/distrusted_keys.json
RUN python scripts/secure_pip.py install --no-cache-dir --prefix=/install -r requirements.txt

# Python 运行时镜像
FROM python:3.15-slim

ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY
ARG ALL_PROXY
ARG http_proxy
ARG https_proxy
ARG no_proxy
ARG all_proxy

# 添加静态 OCI 标签以连接到 GitHub 仓库
LABEL org.opencontainers.image.source=https://github.com/cyxc1124/cyxcbot
LABEL org.opencontainers.image.description="NoneBot2机器人 - B站直播通知插件"
LABEL org.opencontainers.image.title="CyxcBot - Bilibili Live Notification Bot"
LABEL org.opencontainers.image.vendor="cyxc1124"
LABEL org.opencontainers.image.authors="cyxc1124"

# 设置工作目录
WORKDIR /app

# 仅声明不随构建变化的运行时环境变量；动态构建元数据置于末尾以免破坏层缓存
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

# 安装系统依赖
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        # PostgreSQL 客户端运行库（自建镜像安装纯 Python 的 psycopg 时使用）
        libpq5 \
        vim \
        curl \
        procps \
        net-tools \
        iputils-ping \
        telnet \
        # Playwright 所需的系统依赖
        libnss3 \
        libatk-bridge2.0-0 \
        libdrm2 \
        libxkbcommon0 \
        libxcomposite1 \
        libxdamage1 \
        libxrandr2 \
        libgbm1 \
        libxss1 \
        libasound2 \
        libcups2 \
        libxfixes3 \
        libpango-1.0-0 \
        libcairo2 \
        libgtk-3-0 \
        libfontconfig1 \
        # 拉丁字体支持（确保数字和英文正确显示，对应Windows的Segoe UI）
        fonts-dejavu-core \
        # 中日韩字体支持（对应Windows的Microsoft YaHei/Meiryo/Malgun Gothic）
        fonts-noto-cjk \
        # Emoji字体支持（对应Windows的Segoe UI Emoji）
        fonts-noto-color-emoji \
        # B 站链接解析发送视频：DASH 音视频混流
        ffmpeg \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Python 依赖（在 py-builder 阶段安装）
COPY --from=py-builder /install /usr/local

# 复制启动脚本
COPY docker-entrypoint.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# 安装 Playwright Chromium 浏览器（运行时固定用完整 Chromium，不装未使用的 headless shell）
COPY scripts/playwright_install.py scripts/playwright_install.py
COPY shared/__init__.py shared/__init__.py
COPY shared/security/__init__.py shared/security/__init__.py
COPY shared/security/playwright.py shared/security/playwright.py
COPY shared/security/node_ca.cjs shared/security/node_ca.cjs
COPY shared/security/node_ca_policy.cjs shared/security/node_ca_policy.cjs
COPY shared/security/distrusted_roots.json shared/security/distrusted_roots.json
COPY shared/security/distrusted_keys.json shared/security/distrusted_keys.json
RUN python scripts/playwright_install.py install --no-shell chromium

# 先复制 shared 与 TLS 校验脚本并完成校验，修改业务代码时可命中此层缓存
COPY shared/ ./shared/
COPY scripts/check_tls_artifacts.py ./scripts/check_tls_artifacts.py
RUN python scripts/check_tls_artifacts.py

# 复制其余运行时源码（按需复制，避免将前端源码、文档、部署清单等无关文件打入镜像）
COPY bot.py ./
COPY admin/ ./admin/
COPY plugins/ ./plugins/
COPY utils/ ./utils/

# 复制 Web Admin 前端构建产物（web/dist 不入库，须在镜像构建时生成）
COPY --from=web-builder /app/web/dist ./web/dist
# 保留前端 lockfile 作为未传入 REACT_VERSION / TAILWIND_VERSION 构建参数时的回退来源
COPY web/package-lock.json ./web/package-lock.json

# 动态构建元数据放在末尾，避免 GIT_COMMIT / BUILD_TIME / BUILD_NUMBER 使前置缓存层失效
ARG GIT_TAG=""
ARG GIT_COMMIT=""
ARG GIT_BRANCH=""
ARG BUILD_TIME=""
ARG BUILD_NUMBER=""
ARG REACT_VERSION=""
ARG TAILWIND_VERSION=""

LABEL org.opencontainers.image.version=${GIT_TAG}
LABEL org.opencontainers.image.revision=${GIT_COMMIT}

ENV GIT_TAG=${GIT_TAG} \
    GIT_COMMIT=${GIT_COMMIT} \
    GIT_BRANCH=${GIT_BRANCH} \
    BUILD_TIME=${BUILD_TIME} \
    BUILD_NUMBER=${BUILD_NUMBER} \
    REACT_VERSION=${REACT_VERSION} \
    TAILWIND_VERSION=${TAILWIND_VERSION}

# 暴露端口（OneBot + Web Admin）
EXPOSE 8080 8081

# 设置默认 shell 为 bash
SHELL ["/bin/bash", "-c"]
ENTRYPOINT ["docker-entrypoint.sh"]

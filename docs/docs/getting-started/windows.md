---
sidebar_position: 4
---

# Windows 部署

自 **2.0.0** 起提供 Windows 可执行包，无需安装 Python。

## 使用 Release 包

1. 在 [GitHub Releases](https://github.com/cyxc1124/cyxcbot/releases) 下载 `cyxcbot-windows-<version>.zip`
2. 解压后复制 `env.example` 为 `.env`，设置 `WEB_SECRET_KEY`（≥32 字符随机串，可用下方 PowerShell 命令生成）
3. 运行 `cyxcbot.exe`
4. 浏览器打开 `http://localhost:8081` 完成 `/setup` 初始化

无需安装 Python，即可在 PowerShell 生成密钥：

```powershell
$keyBytes = New-Object byte[] 48
$rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
$rng.GetBytes($keyBytes)
[Convert]::ToBase64String($keyBytes)
$rng.Dispose()
```

将输出填入 `.env` 的 `WEB_SECRET_KEY=`。此密钥用于登录令牌签名和凭证加密，升级时连同 `data/` 一起保留。OneBot 或官方 QQ Bot 的接入步骤见 [Web Admin 初始化](../configuration/web-admin-setup)。

## 本地自行打包

需 Python **3.15**、Node.js **26 LTS（26.13.0+，26.x）**。先按 [本地开发](./local-dev) 创建并激活虚拟环境，再在仓库根目录运行：

```powershell
.\scripts\build-windows.ps1 -Version "dev"
```

打包脚本负责构建并校验制品，TLS、浏览器和打包流程的回归在开发测试机单独执行，见 [测试说明](../development/testing)。

CI 在涉及代码、依赖或打包配置的 PR 上构建校验（纯文档及容器/部署配置改动跳过），并在 `v*` tag 推送或手动触发（`workflow_dispatch`）时构建正式包。构建产物会暂存在 Actions（PR 构建保留 1 天，其余 3 天）；`v*` tag 构建后还会由独立发布任务上传到 GitHub Release 长期保存。流程见仓库 [`.github/workflows/build-windows.yml`](https://github.com/cyxc1124/cyxcbot/blob/main/.github/workflows/build-windows.yml)。

## 注意事项

- Windows 包从解压目录下的 `_internal/plugins/` 发现业务模块。遇到“插件加载不完整”或“未发现业务插件”，请对照[插件启动日志](./local-dev#启动时检查插件)，核对版本并完整解压对应的 Release 包。
- 当前源码构建的 Windows 包使用 Playwright 1.66.1，内置配套的完整 Chromium 161，用于动态截图和抖音扫码。升级时请用新包中的 `ms-playwright` 目录替换旧目录。该目录不含 headless shell 与 ffmpeg。
- 数据文件默认保存在程序目录下的 `data/` 文件夹
- 跨主机接入时按需放行 8080（OneBot / 官方 QQ Webhook）与 8081（Web Admin）端口；官方回调还需公网 HTTPS 转发

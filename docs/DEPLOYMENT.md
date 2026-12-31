# 部署总览

## 本机端口与统一网关路径

公网 hostname **不要**写进 Git；生产由统一网关反向代理（Nginx / Cloudflare Tunnel，示例占位符 `https://<your-hostname>`）按路径前缀转发到本机各服务。

| 服务 | 本地地址 | 统一网关路径前缀（示例） | 所属仓库 |
|------|----------|--------------------------|----------|
| Casdoor 身份底座 | `127.0.0.1:8000` | 内部调用（不直接暴露） | `casdoor` |
| 控制台黄页（统一认证 / 权限中心 / 公告） | `127.0.0.1:9004` | `/`、`/_auth/*`、`/account*`、`/admin/*` | `m-hero-hub` |
| 事故车提醒 | `127.0.0.1:9000` | `/accident/` | `accident-vehicle-reminder` |
| VIP 保养提醒 | `127.0.0.1:9002` | `/vip/` | `m-hero-vip-custom-alert` |
| DMS 数据同步控制台 | `127.0.0.1:9003` | `/dms/` | `mhero_district_form` |
| 区域报表（`reportdb`） | `127.0.0.1:9013` | `/report/` | `mhero_district_form` |
| 企业微信管理 | `127.0.0.1:5001` | `/timeout/` | `store-timeout-cleaner` |
| NSS 问卷提醒 | `127.0.0.1:9005` | `/nss/` | `NSS_Questionnaire_Reminder` |
| 猛士售后MCP | `127.0.0.1:9014` | `/mcp`、`/.well-known/oauth-*` | `m-hero-mcp` |
| 猛士联络人 | `127.0.0.1:9015` | `/contacts/` | `m-hero-contacts` |
| 门店与用户分群 | `127.0.0.1:9016` | `/segments/` | `m-hero-groups` |
| HeroClaw通知控制台 | `127.0.0.1:9017` | `/heroclaw/` | `m-hero-heroclaw` |
| HeroClaw 飞书长连接守护 | 后台进程（无监听端口） | 主动连飞书 WS | `m-hero-heroclaw` |

仓库内 `deploy/*.yml.example` 与 `nginx-*.conf.example` 的 `hostname` 一律使用占位符 `<your-hostname>`。

黄页本地/公网跳转映射放在未入库文件：`m-hero-hub/config/services.local.json`（参见同目录 `*.example`）。

## 生产守护进程（supervisord / launchd）

生产环境（Linux 服务器）通过 `supervisord` 统一管理 Web 控制台、定时任务、隧道、Casdoor 与飞书长连接进程（本地 Mac 开发环境保留各仓 `deploy/*.plist`）：

| 进程组 | 典型进程 | 作用 |
|--------|----------|------|
| 认证与门户 | `casdoor`、`casdoor-backup`、`hub-web` | Casdoor 身份存储与备份、控制台黄页及统一认证入口 |
| 核心中台 | `district-web`、`contacts-web`、`groups-web`、`heroclaw-web`、`heroclaw-ws`、`mcp-web` | DMS 数据同步、猛士联络人、门店与用户分群、HeroClaw 通知与飞书长连接、猛士售后MCP |
| 业务应用 | `reportdb-web`、`accident-web`、`vip-web`、`cleaner-web`、`nss-web` | 五大业务控制台及定时任务 |
| DMS 保活与监控 | `keepalive_browser.py`、`vip-watchdog` | 单一 DMS 浏览器会话保活（严禁非必要重启）与健康监控 |
| 定时同步任务 | `district-pipeline`、`cleaner-sync`、`contacts-sync` 等 | 每日/周度定时数据同步 |

### 已下线服务（勿再启动）

- 门店超时审计（2026-08-13 下线，原 `:3001` / pm2 `store-audit`）
- 助手 APP 安装看板（2026-09-30 下线，原 `:9006`）
- 旧门店管理（原 `:9014`，现端口已复用于 `m-hero-mcp`）与旧一客一档（原 `:9011`）
- `scrm-api` 为文档仓，无后台进程与本地端口

## 共享 DMS 会话

DMS 数据同步控制台（`:9003`）相关守护进程 / `.env` 应设置：

```text
DFMC_DMS_SESSION_HOME=/Users/i/dms-shared-session
DFMC_DMS_BROWSER_EXECUTABLE=…/ms-playwright/chromium-…/Google Chrome for Testing
TZ=Asia/Shanghai
```

详见 [SHARED_DMS_BROWSER.md](SHARED_DMS_BROWSER.md)。

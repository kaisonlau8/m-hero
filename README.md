# 猛士售后智能管理（m-hero）工具集

本目录汇总猛士科技服务运营侧的内部工具：DMS 爬虫、飞书通知、区域报表、超时机器人统计、NSS 问卷提醒、企微 SCRM OpenAPI 文档，以及统一黄页入口。

> 各业务仍是**独立 Git 仓库**；本仓库（`m-hero`）提供文档地图、依赖关系与部署总览。代码以子目录方式并列检出。

## 文档地图

| 文档 | 说明 |
|------|------|
| [AGENTS.md](AGENTS.md) | **AI Agent 开工说明**（约束、速查、时刻表摘要） |
| [本页](README.md) | 总览、入口表、依赖关系 |
| [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md) | 项目依赖与数据流（详细） |
| [docs/SHARED_DMS_BROWSER.md](docs/SHARED_DMS_BROWSER.md) | 共享 Chromium、**爬取时刻表**、强刷保护（权威说明） |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | 本机端口、launchd / tunnel（不含公网域名） |
| [docs/DMS_DATA_ACCESS_REQUEST.md](docs/DMS_DATA_ACCESS_REQUEST.md) | 向数字化申请 DMS **只读结构化数据**（替代爬虫） |

### 各项目文档入口

| 项目 | README | 补充文档 |
|------|--------|----------|
| [accident-vehicle-reminder](https://github.com/kaisonlau8/accident-vehicle-reminder) | [README](accident-vehicle-reminder/README.md) | [运维](accident-vehicle-reminder/docs/operations.md) · [共享浏览器](accident-vehicle-reminder/docs/shared-browser-session.md) |
| [m-hero-vip-custom-alert](https://github.com/kaisonlau8/m-hero-vip-custom-alert) | [README](m-hero-vip-custom-alert/README.md) | [部署](m-hero-vip-custom-alert/docs/deploy-mac-studio.md) · [共享浏览器](m-hero-vip-custom-alert/docs/shared-browser-session.md) |
| [mhero_district_form](https://github.com/kaisonlau8/mhero_district_form) | [README](mhero_district_form/README.md) | [使用](mhero_district_form/docs/usage.md) · [开发](mhero_district_form/docs/development.md) |
| [m-hero-store-timeout-audit](https://github.com/kaisonlau8/m-hero-store-timeout-audit) | [README](m-hero-store-timeout-audit/README.md) | **已下线** |
| [store-timeout-cleaner](https://github.com/kaisonlau8/store-timeout-cleaner) | [README](store-timeout-cleaner/README.md) | — |
| [m-hero-hub](https://github.com/kaisonlau8/m-hero-hub) | [README](m-hero-hub/README.md) | — |
| [NSS_Questionnaire_Reminder](https://github.com/kaisonlau8/NSS_Questionnaire_Reminder) | [README](NSS_Questionnaire_Reminder/README.md) | — |
| [m-hero-contacts](https://github.com/kaisonlau8/m-hero-contacts) | [README](m-hero-contacts/README.md) | 猛士联络人（取代原飞书多维表格联系人主数据） |
| [m-hero-groups](https://github.com/kaisonlau8/m-hero-groups) | [README](m-hero-groups/README.md) | 门店与用户分群 |
| [m-hero-heroclaw](https://github.com/kaisonlau8/m-hero-heroclaw) | [README](m-hero-heroclaw/README.md) | HeroClaw通知控制台（全系统统一飞书通知与待办网关、日志与统计） |
| [m-hero-assistant-app](https://github.com/kaisonlau8/m-hero-assistant-app) | [README](assistant_APP_Analysis/README.md) | **已下线** |
| [scrm-api](https://github.com/kaisonlau8/scrm-api) | [README](scrm-api/README.md) | [定开](scrm-api/docs/custom-openapi.md) · [基线](scrm-api/docs/baseline-openapi.md) |
| feishu-bitable-middleware（软链） | 见原仓库 | 原门店审计依赖的本地中间件包 |

## 控制台入口（仅本地）

公网域名经 Cloudflare Tunnel 配置，**不写入本仓库**。本地默认：

| 系统 | 本地 | 仓库 |
|------|------|------|
| 事故车提醒 | `http://127.0.0.1:9000` | accident-vehicle-reminder |
| VIP 保养提醒 | `http://127.0.0.1:9002` | m-hero-vip-custom-alert |
| DMS 数据同步控制台 | `http://127.0.0.1:9003` | mhero_district_form |
| 区域报表 | `http://127.0.0.1:9013` | mhero_district_form |
| 超时机器人统计 | `http://127.0.0.1:5001` | store-timeout-cleaner |
| 控制台黄页 | `http://127.0.0.1:9004` | m-hero-hub |
| NSS 问卷提醒 | `http://127.0.0.1:9005` | NSS_Questionnaire_Reminder |
| 猛士联络人 | `http://127.0.0.1:9015` | m-hero-contacts |
| 门店与用户分群 | `http://127.0.0.1:9016` | m-hero-groups |
| HeroClaw通知控制台 | `http://127.0.0.1:9017` | m-hero-heroclaw |

## 项目依赖关系（简图）

```mermaid
flowchart TB
  subgraph users [使用者]
    OA[控制台黄页 :9004]
  end

  subgraph dms_shared [共享 DMS 会话]
    SES["/Users/i/dms-shared-session\nChromium + CDP + keepalive\ncrawl_schedule / crawl_registry"]
  end

  subgraph crawlers [DMS 爬虫族]
    ACC[accident-vehicle-reminder\n:9000 · 10:00 / 17:00]
    VIP[m-hero-vip-custom-alert\n:9002 · 09:00]
    DIST[mhero_district_form\n:9003 · 08:30]
  end

  subgraph timeout [门店超时族]
    AUDIT[m-hero-store-timeout-audit\n已下线]
    CLEAN[store-timeout-cleaner\n:5001]
    MID[feishu-bitable-middleware]
  end

  subgraph nss [NSS]
    NSS[NSS_Questionnaire_Reminder\n:9005 · 09:00]
  end

  subgraph appinstall [助手 APP]
    APP[assistant_APP_Analysis\n已下线]
  end

  subgraph external [外部系统]
    DMS[猛士 DMS]
    FS[飞书 / 多维表格]
    SCRM[企微 SCRM]
  end

  OA --> ACC & VIP & DIST & CLEAN & NSS
  ACC & VIP & DIST --> SES
  SES --> DMS
  ACC & VIP --> FS
  DIST -->|Webhook 群机器人| FS
  AUDIT --> MID --> FS
  CLEAN --> SCRM
  NSS --> FS
```

要点：

1. **DMS 数据同步控制台（`mhero_district_form` `:9003`）** 作为统一 DMS 数据中台，唯一托管 DMS 浏览器会话、保活强刷、自动补登录与全部 DMS 数据同步任务（08:30 区域报表 7 表及保养提醒、09:50/16:50 事故维修工单）；**事故车提醒（`:9000`）**、**VIP 保养提醒（`:9002`）**、**区域报表（`:9013`）**、**NSS 问卷提醒（`:9005`）** 均直接从该数据中台取数，不再各自启动 DMS 爬虫。详见 [SHARED_DMS_BROWSER.md](docs/SHARED_DMS_BROWSER.md)。
2. **门店超时审计** 已于 2026-08-13 下线（原 `:3001` / pm2 `store-audit`）；代码仓保留，不再跑服务。
3. **超时机器人统计** 调企微 SCRM OpenAPI 拉客户群，不爬 DMS。
4. **黄页** 只做入口聚合与本地探活，无业务数据依赖。
5. **scrm-api** 是企微 SCRM 生产 OpenAPI 文档仓，无本地 HTTP 服务；凭证只放该仓 `.env`。
6. **NSS 问卷提醒** 用控制台上传车辆档案，同步「参与考核特约店清单」，交付日 +90 天 09:00 由 HeroClaw 私聊督导、售后负责人和本系统全国收件人；不爬 DMS。
7. **助手 APP 安装看板** 已于 2026-09-30 下线（原 `:9006` / `com.m-hero-assistant-app.web`）；代码仓保留，不再跑服务、不再发日报。

更细的依赖说明见 [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md)。

## 本机目录约定

```text
/Users/i/myCode/m-hero/
  README.md                 # 本文件
  docs/                     # 总文档
  accident-vehicle-reminder/
  m-hero-vip-custom-alert/
  mhero_district_form/
  m-hero-store-timeout-audit/
  store-timeout-cleaner/
  m-hero-hub/
  NSS_Questionnaire_Reminder/
  assistant_APP_Analysis/          # git clone …/m-hero-assistant-app.git assistant_APP_Analysis
  scrm-api/
  feishu-bitable-middleware -> ../feishu-bitable-middleware

/Users/i/dms-shared-session/   # 共享浏览器会话（不进 Git）
```

## 检出各仓库

```bash
mkdir -p ~/myCode/m-hero && cd ~/myCode/m-hero
git clone https://github.com/kaisonlau8/m-hero.git .
# 或仅拉文档后，再并列 clone 各业务仓：
git clone https://github.com/kaisonlau8/accident-vehicle-reminder.git
git clone https://github.com/kaisonlau8/m-hero-vip-custom-alert.git
git clone https://github.com/kaisonlau8/mhero_district_form.git
git clone https://github.com/kaisonlau8/m-hero-store-timeout-audit.git
git clone https://github.com/kaisonlau8/store-timeout-cleaner.git
git clone https://github.com/kaisonlau8/m-hero-hub.git
git clone https://github.com/kaisonlau8/NSS_Questionnaire_Reminder.git
git clone https://github.com/kaisonlau8/m-hero-assistant-app.git assistant_APP_Analysis
git clone https://github.com/kaisonlau8/scrm-api.git
```

# 猛士售后智能管理（m-hero）工具集

本目录汇总猛士科技售后业务数字化与运营支撑工具：统一控制台黄页与认证中心、四大核心中台（DMS 数据同步控制台、猛士联络人、门店与用户分群、HeroClaw通知控制台）、猛士售后MCP 以及五大业务应用（区域报表、事故车提醒、VIP 保养提醒、企业微信管理、NSS 问卷提醒）。

> 各业务仍是**独立 Git 仓库**；本仓库（`m-hero`）提供文档地图、共享认证库（`m-hero-auth`）、统一设计系统（`design-system`）、依赖关系与部署总览。代码以子目录方式并列检出。

## 文档地图

| 文档 | 说明 |
|------|------|
| [AGENTS.md](AGENTS.md) | **AI Agent 开工说明**（约束、速查、时刻表摘要、对外界面硬约束） |
| [本页](README.md) | 总览、入口表、架构依赖关系 |
| [m-hero-auth/README.md](m-hero-auth/README.md) | 共享统一认证（`feishu_otp` 三合一登录）、五级角色权限与通知底座 |
| [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md) | 项目依赖与数据流（详细） |
| [docs/SHARED_DMS_BROWSER.md](docs/SHARED_DMS_BROWSER.md) | DMS 数据同步控制台共享 Chromium、**爬取时刻表**、强刷保护（权威说明） |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | 本机端口、服务守护与反向代理总览（不含公网域名） |
| [docs/SSO_CASDOOR.md](docs/SSO_CASDOOR.md) | 统一登录架构演进与 Casdoor 底座部署备忘 |
| [docs/DMS_DATA_ACCESS_REQUEST.md](docs/DMS_DATA_ACCESS_REQUEST.md) | 向数字化申请 DMS **只读结构化数据**（替代爬虫） |

### 各项目文档入口

| 项目 | README | 补充说明 |
|------|--------|----------|
| [m-hero-hub](https://github.com/kaisonlau8/m-hero-hub) | [README](m-hero-hub/README.md) | 控制台黄页、统一三合一登录、五级权限与账号中心、权限申请、公告系统 |
| [mhero_district_form](https://github.com/kaisonlau8/mhero_district_form) | [README](mhero_district_form/README.md) | DMS 数据同步控制台（`:9003`）与区域报表（`reportdb :9013`） · [使用](mhero_district_form/docs/usage.md) · [开发](mhero_district_form/docs/development.md) |
| [m-hero-contacts](https://github.com/kaisonlau8/m-hero-contacts) | [README](m-hero-contacts/README.md) | 猛士联络人（110 家特约店、6 大区域、督导与门店负责人权威主数据） |
| [m-hero-groups](https://github.com/kaisonlau8/m-hero-groups) | [README](m-hero-groups/README.md) | 门店与用户分群（人/车/店三大实体主档案、门店关联映射与多维分群） |
| [m-hero-heroclaw](https://github.com/kaisonlau8/m-hero-heroclaw) | [README](m-hero-heroclaw/README.md) | HeroClaw通知控制台（全平台统一飞书通知/待办、长连接预览、认证发码） |
| [m-hero-mcp](https://github.com/kaisonlau8/m-hero-mcp) | [README](m-hero-mcp/README.md) | 猛士售后MCP（内置 OAuth 2.0 授权服务器、五级实时同权、39 工具） |
| [accident-vehicle-reminder](https://github.com/kaisonlau8/accident-vehicle-reminder) | [README](accident-vehicle-reminder/README.md) | 事故车提醒 · [运维](accident-vehicle-reminder/docs/operations.md) |
| [m-hero-vip-custom-alert](https://github.com/kaisonlau8/m-hero-vip-custom-alert) | [README](m-hero-vip-custom-alert/README.md) | VIP 保养提醒 · [部署](m-hero-vip-custom-alert/docs/deploy-mac-studio.md) |
| [store-timeout-cleaner](https://github.com/kaisonlau8/store-timeout-cleaner) | [README](store-timeout-cleaner/README.md) | 企业微信管理（客户群全景、客户群归属、超时回复统计与评分） |
| [NSS_Questionnaire_Reminder](https://github.com/kaisonlau8/NSS_Questionnaire_Reminder) | [README](NSS_Questionnaire_Reminder/README.md) | NSS 问卷提醒（交车 90 天满意度问卷回访提醒） |
| [scrm-api](https://github.com/kaisonlau8/scrm-api) | [README](scrm-api/README.md) | 企微 SCRM OpenAPI 文档 · [定开](scrm-api/docs/custom-openapi.md) · [基线](scrm-api/docs/baseline-openapi.md) |
| [m-hero-store-timeout-audit](https://github.com/kaisonlau8/m-hero-store-timeout-audit) | [README](m-hero-store-timeout-audit/README.md) | **已下线** |
| [m-hero-assistant-app](https://github.com/kaisonlau8/m-hero-assistant-app) | [README](assistant_APP_Analysis/README.md) | **已下线** |

## 控制台入口（仅本地）

公网统一网关通过反向代理与隧道发布（`https://<your-hostname>/...`），**不写入本仓库**。本地默认端口全表（共 11 个服务）：

| 分类 | 系统 | 本地地址 | 仓库 |
|------|------|----------|------|
| 门户与认证 | 控制台黄页（统一认证 / 权限中心 / 公告） | `http://127.0.0.1:9004` | `m-hero-hub` |
| 核心中台 | DMS 数据同步控制台 | `http://127.0.0.1:9003` | `mhero_district_form` |
| 核心中台 | 猛士联络人 | `http://127.0.0.1:9015` | `m-hero-contacts` |
| 核心中台 | 门店与用户分群 | `http://127.0.0.1:9016` | `m-hero-groups` |
| 核心中台 | HeroClaw通知控制台 | `http://127.0.0.1:9017` | `m-hero-heroclaw` |
| 核心中台 | 猛士售后MCP | `http://127.0.0.1:9014` | `m-hero-mcp` |
| 业务应用 | 区域报表（`reportdb`） | `http://127.0.0.1:9013` | `mhero_district_form` |
| 业务应用 | 事故车提醒 | `http://127.0.0.1:9000` | `accident-vehicle-reminder` |
| 业务应用 | VIP 保养提醒 | `http://127.0.0.1:9002` | `m-hero-vip-custom-alert` |
| 业务应用 | 企业微信管理 | `http://127.0.0.1:5001` | `store-timeout-cleaner` |
| 业务应用 | NSS 问卷提醒 | `http://127.0.0.1:9005` | `NSS_Questionnaire_Reminder` |

## 系统架构与依赖关系

```mermaid
flowchart TB
  subgraph portal [统一门户与身份认证]
    HUB["控制台黄页 :9004\n三合一登录 / 五级权限中心 / 公告 / 权限申请"]
    AUTH["m-hero-auth + Casdoor :8000\n共享 mh_sso / permissions-policy.json"]
  end

  subgraph mid [核心中台与智能接入]
    DMSHUB["DMS 数据同步控制台 :9003\n唯一 DMS 浏览器会话与保活"]
    CONTACTS["猛士联络人 :9015\n110 店 / 6 大区主数据"]
    GROUPS["门店与用户分群 :9016\n人 / 车 / 店档案与分群"]
    HC["HeroClaw通知控制台 :9017\n飞书卡片 / 待办 / 长连接预览 / OTP"]
    MCP["猛士售后MCP :9014\nOAuth 2.0 AS / 五级同权 39 工具"]
  end

  subgraph apps [业务应用]
    RPT["区域报表 :9013"]
    ACC["事故车提醒 :9000"]
    VIP["VIP 保养提醒 :9002"]
    CLN["企业微信管理 :5001"]
    NSS["NSS 问卷提醒 :9005"]
  end

  subgraph ext [外部系统]
    DMS["猛士 DMS"]
    FS["飞书 / 多维表格"]
    SCRM["企微 SCRM"]
  end

  HUB <--> AUTH
  HUB --> DMSHUB & CONTACTS & GROUPS & HC & MCP & RPT & ACC & VIP & CLN & NSS
  DMSHUB --> DMS
  DMSHUB --> RPT & ACC & VIP & NSS & GROUPS
  CONTACTS <--> FS
  CONTACTS --> GROUPS & RPT & ACC & VIP & CLN & NSS & HC
  GROUPS --> CLN & RPT & ACC & VIP & NSS
  CLN --> SCRM
  HUB & RPT & ACC & VIP & CLN & NSS & GROUPS & CONTACTS & DMSHUB --> HC
  HC <--> FS
  MCP --> HUB & RPT & ACC & VIP & CLN & NSS & CONTACTS & GROUPS & HC & DMSHUB
```

要点说明：

1. **统一门户与认证（`m-hero-hub :9004` + `m-hero-auth`）**：全平台统一采用 `feishu_otp` 三合一登录（飞书验证码默认推荐 + 飞书一键 OAuth + 账号密码登录）与首次登录强制设密；提供五级角色权限中心（`/admin/accounts`）、`/account` 免原密码飞书验证码改密与手机号换绑全链路迁移、只读权限申请与公告中心。
2. **DMS 数据同步控制台（`mhero_district_form :9003`）**：全平台唯一托管 DMS 浏览器会话、保活强刷与自动补登录，定时同步区域报表 7 表与保养提醒（08:30）、事故维修工单（09:50/16:50）以及周度车主/车辆/客户车辆关系档案；各下游业务应用均直接从中台取数，详见 [SHARED_DMS_BROWSER.md](docs/SHARED_DMS_BROWSER.md)。
3. **猛士联络人（`m-hero-contacts :9015`）**：110 家在网特约店、6 大售后区域、服务督导与门店售后负责人的唯一主数据源，全平台所有非中台系统的联系人页均保持只读并实时同步自本中台；界面一律展示姓名、不展示手机号。
4. **门店与用户分群（`m-hero-groups :9016`）**：汇聚人（车主）、车（车辆）、店（标准门店）三大基础实体主档案及「门店关联」映射，向全平台提供一客/一车/一店专属档案直链与多维用户分群。
5. **HeroClaw通知控制台（`m-hero-heroclaw :9017` + `heroclaw-ws`）**：全平台统一飞书消息卡片、飞书待办发送与日志统计中心，承载飞书长连接链接实时预览（`url.preview.get`）、机器人底部三栏快捷菜单与专用认证验证码通道（`/api/v1/auth/send-otp`）。
6. **猛士售后MCP（`m-hero-mcp :9014`）**：内置标准 OAuth 2.0 授权服务器（复用统一网关 `mh_sso`），与系统五级角色实时同权，提供覆盖全 10 系统的 29 个只读工具与 10 个超级管理员专属写工具。
7. **企业微信管理（`store-timeout-cleaner :5001`）**：对接企微 SCRM OpenAPI 管理全量客户群、客户群归属（已从分群中台迁入）、拉群覆盖率、超时回复统计与评分。
8. **历史下线服务**：门店超时审计（原 `:3001`）、助手 APP 安装看板（原 `:9006`）、旧门店管理（原 `:9014`）与旧一客一档（原 `:9011`）均已下线封存，不再启动。

更细的依赖说明见 [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md)。

## 本机目录约定

```text
/Users/i/myCode/m-hero/
  m-hero-1/                  # 本仓（总览文档 / m-hero-auth / design-system）
  m-hero-hub/                # 控制台黄页 (:9004)
  m-hero-contacts/           # 猛士联络人 (:9015)
  m-hero-groups/             # 门店与用户分群 (:9016)
  m-hero-heroclaw/           # HeroClaw通知控制台 (:9017)
  m-hero-mcp/                # 猛士售后MCP (:9014)
  accident-vehicle-reminder/ # 事故车提醒 (:9000)
  NSS_Questionnaire_Reminder/# NSS 问卷提醒 (:9005)
  m-hero-Mid-platform- digitalization/
    报表项目/                # DMS 数据同步控制台 (:9003) & 区域报表 (:9013)
    m-hero-vip-custom-alert/ # VIP 保养提醒 (:9002)
    store-timeout-cleaner/   # 企业微信管理 (:5001)

/Users/i/dms-shared-session/ # 共享 DMS 浏览器会话（不进 Git）
```

## 检出各仓库

```bash
mkdir -p ~/myCode/m-hero && cd ~/myCode/m-hero
git clone https://github.com/kaisonlau8/m-hero.git m-hero-1
git clone https://github.com/kaisonlau8/m-hero-hub.git
git clone https://github.com/kaisonlau8/m-hero-contacts.git
git clone https://github.com/kaisonlau8/m-hero-groups.git
git clone https://github.com/kaisonlau8/m-hero-heroclaw.git
git clone https://github.com/kaisonlau8/m-hero-mcp.git
git clone https://github.com/kaisonlau8/accident-vehicle-reminder.git
git clone https://github.com/kaisonlau8/m-hero-vip-custom-alert.git
git clone https://github.com/kaisonlau8/mhero_district_form.git
git clone https://github.com/kaisonlau8/store-timeout-cleaner.git
git clone https://github.com/kaisonlau8/NSS_Questionnaire_Reminder.git
git clone https://github.com/kaisonlau8/scrm-api.git
```

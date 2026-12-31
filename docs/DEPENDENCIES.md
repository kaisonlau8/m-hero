# 项目依赖关系

## 依赖矩阵

| 项目 | 运行时 | 依赖其他 m-hero 项目 | 外部依赖 | 共享资源 |
|------|--------|----------------------|----------|----------|
| m-hero-hub (`:9004`) | Python / Flask | `m-hero-auth`、m-hero-heroclaw（OTP / 审批 / 公告推送） | Casdoor (`:8000`)、飞书 OAuth | `hub.sqlite3`、`permissions-policy.json`、`auth-revoke.json`、`auth-otp.json` |
| mhero_district_form (`:9003` / `:9013`) | Python / Flask + FastAPI | `m-hero-auth`、m-hero-contacts、m-hero-groups、m-hero-heroclaw | 猛士 DMS、飞书 | `dms-shared-session`、`MHERO_DMS_DATA_DIR`、`reportdb.sqlite3` |
| m-hero-contacts (`:9015`) | Python / Flask | `m-hero-auth`、m-hero-heroclaw | 飞书多维表格、飞书通讯录 | `contacts.sqlite3`、`store_directory.json` |
| m-hero-groups (`:9016`) | Python / Flask | `m-hero-auth`、mhero_district_form（DMS 数据中台）、m-hero-contacts、m-hero-heroclaw | — | `groups.sqlite3`、`store_groups.json`、`MHERO_DMS_DATA_DIR` |
| m-hero-heroclaw (`:9017` + `heroclaw-ws`) | Python / Flask + WS | `m-hero-auth`、m-hero-contacts、m-hero-groups、m-hero-hub（只读公告预览） | 飞书开放平台（IM / 待办 / 长连接） | `heroclaw.sqlite3` |
| m-hero-mcp (`:9014`) | Python / Starlette | `m-hero-auth`（`permissions-policy.json`、`mh_sso`）、全 10 系统只读数据源与环回写接口 | — | `oauth_state.json`、只读 SQLite / 数据目录 |
| accident-vehicle-reminder (`:9000`) | Python / Flask | `m-hero-auth`、mhero_district_form（DMS 数据中台）、m-hero-contacts、m-hero-groups、m-hero-heroclaw | — | `MHERO_DMS_DATA_DIR` / `:9003` |
| m-hero-vip-custom-alert (`:9002`) | Python / Flask | `m-hero-auth`、mhero_district_form（DMS 数据中台）、m-hero-contacts、m-hero-groups、m-hero-heroclaw | 飞书多维表格 | `MHERO_DMS_DATA_DIR` / `:9003` |
| store-timeout-cleaner (`:5001`) | Python / Flask | `m-hero-auth`、m-hero-contacts、m-hero-groups、m-hero-heroclaw、scrm-api | 企微 SCRM 生产 OpenAPI | `timeout.db` |
| NSS_Questionnaire_Reminder (`:9005`) | Python / Flask | `m-hero-auth`、mhero_district_form（DMS 数据中台）、m-hero-contacts、m-hero-groups、m-hero-heroclaw | — | `MHERO_DMS_DATA_DIR` / `:9003` |
| scrm-api | 文档仓（无服务） | — | 企微 SCRM 生产 OpenAPI | — |
| m-hero-store-timeout-audit | **已下线** | — | — | — |
| m-hero-assistant-app | **已下线** | — | — | — |

## DMS 数据中台（单一采集宿主）

所有 DMS 登录会话、会话保活、自动补登录与页面导出统一收归 **DMS 数据同步控制台（`mhero_district_form :9003`）**，各业务系统仅通过共享中台目录 `MHERO_DMS_DATA_DIR` 或中台 REST API（`MHERO_DMS_URL` `:9003/api/v1/*`）获取结构化数据或工作簿：

| 能力 | DMS 数据同步控制台 (`:9003`) | 事故车 (`:9000`) | VIP (`:9002`) | 区域报表 (`:9013`) | 门店与用户分群 (`:9016`) |
|------|------------------------------|------------------|---------------|--------------------|--------------------------|
| 启动 / 断开 DMS 浏览器 | ✅ | ❌ | ❌ | ❌ | ❌ |
| 保活强刷与自动补登录 | ✅（唯一） | ❌ | ❌ | ❌ | ❌ |
| DMS 数据采集 | 08:30 / 09:50 / 16:50 + 周度车主车辆同步 | ❌（从中台取数） | ❌（从中台取数） | ❌（读 reportdb） | ❌（从中台取数） |
| 导出互斥锁 | ✅ | — | — | — | — |

权威说明：[SHARED_DMS_BROWSER.md](SHARED_DMS_BROWSER.md)。

## 数据流

### 统一门户与认证（`m-hero-hub :9004` + `m-hero-auth`）

```text
用户浏览器 / 飞书客户端
  → 控制台黄页 (:9004) /_auth/*（飞书 OTP / 飞书 OAuth / 密码三合一）
  → Casdoor (:8000) + HeroClaw (/api/v1/auth/send-otp)
  → 签发共享 mh_sso Cookie + 实时读取 permissions-policy.json
  → 统一鉴权覆盖全部业务与中台系统
```

### 猛士联络人（`m-hero-contacts :9015`）与门店与用户分群（`m-hero-groups :9016`）

```text
飞书多维表格（高频自动同步 + 变更触发）
  → m-hero-contacts (:9015) 维护 110 家标准门店、6 大区、督导与门店负责人
  → 导出 store_directory.json + /api/v1/directory 供全平台只读消费
DMS 周度车主/车辆/客户车辆关系同步 + store_directory.json
  → m-hero-groups (:9016) 维护人/车/店实体主档案、门店关联映射与多维分群
  → 提供 /owners/<id>、/vehicles/<vin>、/stores/<code> 直链穿透
```

### HeroClaw通知控制台（`m-hero-heroclaw :9017` + `heroclaw-ws`）

```text
全 10 系统通知 / 待办 / 快审卡片 / 认证 OTP 请求
  → POST :9017/api/v1/notify/* 或 /api/v1/auth/send-otp
  → 飞书私聊卡片 / 飞书待办 / 群通知（认证 OTP 不入 notify_logs）
飞书开放平台长连接 (heroclaw-ws) / HTTP 回调 (/feishu/callback)
  → url.preview.get（实时链接预览卡片） / application.bot.menu_v6（底部三栏菜单）
```

### 猛士售后MCP（`m-hero-mcp :9014`）

```text
AI 客户端（OAuth 2.0 DCR + PKCE S256）
  → 复用网关 mh_sso 授权确认 → 签发 12h HS256 JWT（同时兼容 Casdoor RS256）
  → 实时同步 permissions-policy.json 五级角色（非超管全只读，唯独超管 10 项环回写工具）
  → 只读读取全 10 系统 SQLite / 数据快照，提供 39 个工具与 2 个资源
```

### 区域报表（`reportdb :9013`）

```text
DMS × 7 份源表（08:30）
  → download/*.xlsx → reportdb.sqlite3 + app.processor.build_report
  → 经 HeroClaw 推送日报卡片与豁免审批交互卡片（支持卡片内快审）
```

### 事故车提醒（`:9000`）

```text
DMS 数据同步控制台（09:50 / 16:50 定时同步 accident_repair_orders）
  → MHERO_DMS_DATA_DIR/accident_repair_orders.json
  → rule_engine → 经 HeroClaw 推送门店/区域/全国飞书卡片与报表
联系人：只读同步自猛士联络人 (:9015)；本系统全国收件人在 /notifications 维护
```

### VIP 保养提醒（`:9002`）

```text
飞书多维表格（00:00 自动同步 VIP 客户）+ 猛士联络人 (:9015)
DMS 数据同步控制台（08:30 同步 maintenance_reminders）
  → VIN 匹配 → 经 HeroClaw 推送飞书卡片与待办（任务编码去重）
```

### 企业微信管理（`store-timeout-cleaner :5001`）

```text
企微 SCRM OpenAPI（每天 00:00 / 12:00 自动同步全量客户群）
  → 结合猛士联络人 (:9015) 与门店与用户分群 (:9016) 维护客户群归属与 6 大区口径
  → 管家「回复超时记录」入库 timeout.db → 超时趋势图、评分与 HeroClaw 通知
（不访问 DMS，不依赖共享浏览器）
```

### NSS 问卷提醒（`:9005`）

```text
DMS 车辆客户关系档案 + 猛士联络人 (:9015) + 门店与用户分群 (:9016)
  → 交付日期 +90 天 = 提醒日 → 09:00 经 HeroClaw 推送服务经理与对应督导
（同一 VIN + 提醒日只发一次）
```

### 历史已下线服务

- **门店超时审计**（原 `:3001`）：2026-08-13 下线。
- **助手 APP 安装看板**（原 `:9006`）：2026-09-30 下线。

## 错峰与互斥（时刻表）

权威说明与 JSON 示例：[SHARED_DMS_BROWSER.md](SHARED_DMS_BROWSER.md)

| 计划 | 禁刷约起 | 任务 | schedule id |
|------|----------|------|-------------|
| 每日 08:30 | 08:27 | 区域报表 7 表 + 保养提醒 | `district-form` |
| 每日 09:50 | 09:47 | 事故维修工单上午同步 | `accident-morning` |
| 每日 16:50 | 16:47 | 事故维修工单下午同步 | `accident-evening` |
| 每周定时 | 提前 3 分钟 | DMS 车主/车辆/客户车辆关系同步 | `customer-vehicles` |

规则摘要：`pre_minutes=3` 提前禁刷 → 爬取登记期间持续禁刷 → `unregister` 后恢复；到点未开跑则最多再等 `await_start_minutes=45`。并行爬取由 `exporting.lock` 互斥保护。

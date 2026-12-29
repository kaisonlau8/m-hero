# 项目依赖关系

## 依赖矩阵

| 项目 | 运行时 | 依赖其他 m-hero 项目 | 外部依赖 | 共享资源 |
|------|--------|----------------------|----------|----------|
| accident-vehicle-reminder | Python / Flask | mhero_district_form（DMS 数据中台）、m-hero-contacts | 飞书应用 | `MHERO_DMS_DATA_DIR` / `:9003` |
| m-hero-vip-custom-alert | Python / Flask | mhero_district_form（DMS 数据中台）、m-hero-contacts | 飞书多维表 / HeroClaw | `MHERO_DMS_DATA_DIR` / `:9003` |
| mhero_district_form | Python / Flask + FastAPI | m-hero-contacts | DMS、飞书群 Webhook | `dms-shared-session`、`MHERO_DMS_DATA_DIR` |
| m-hero-store-timeout-audit | **已下线** | 原依赖 feishu-bitable-middleware | — | — |
| store-timeout-cleaner | Python / Flask | scrm-api（接口文档 / 可回读其 `.env`） | 企微 SCRM 生产 OpenAPI | — |
| m-hero-hub | Python / Flask | 无代码依赖，仅链接各控制台 URL | Cloudflare Tunnel | — |
| NSS_Questionnaire_Reminder | Python / Flask | mhero_district_form（DMS 数据中台）、m-hero-contacts | 飞书 HeroClaw | `MHERO_DMS_DATA_DIR` / `:9003` |
| m-hero-groups | Python / Flask | mhero_district_form（DMS 数据中台）、m-hero-contacts、store-timeout-cleaner | — | `MHERO_DMS_DATA_DIR`、`store_groups.json` / `:9016` |
| m-hero-contacts | Python / Flask | — | 飞书 HeroClaw（手机号解析 open_id） | `store_directory.json` / `:9015` |
| m-hero-assistant-app | **已下线** | — | 原飞书 HeroClaw 应用消息 | — |
| scrm-api | 文档仓（无服务） | — | 企微 SCRM 生产 OpenAPI | — |

## DMS 数据中台（单一采集宿主）

所有 DMS 登录会话、会话保活、自动补登录与页面导出统一收归 **DMS 数据同步控制台（`mhero_district_form` `:9003`）**，各业务系统仅通过共享中台目录 `MHERO_DMS_DATA_DIR` 或中台 REST API（`MHERO_DMS_URL` `:9003/api/v1/*`）获取结构化数据或工作簿：

| 能力 | DMS 数据同步控制台 (`:9003`) | 事故车 (`:9000`) | VIP (`:9002`) | 区域报表 (`:9013`) |
|------|------------------------------|------------------|---------------|--------------------|
| 启动 / 断开 DMS 浏览器 | ✅ | ❌ | ❌ | ❌ |
| 保活强刷与自动补登录 | ✅（唯一） | ❌ | ❌ | ❌ |
| DMS 数据采集 | 08:30 / 09:50 / 16:50 + 按需 | ❌（从中台取数） | ❌（从中台取数） | ❌（读 reportdb） |
| 导出互斥锁 | ✅ | — | — | — |

权威说明：[SHARED_DMS_BROWSER.md](SHARED_DMS_BROWSER.md)。

## 数据流

### 事故车提醒

```text
DMS 数据同步控制台（09:50 / 16:50 定时同步 accident_repair_orders）
  → MHERO_DMS_DATA_DIR/accident_repair_orders.json（或 :9003/api/v1/*）
  → dms_client → data/repair_orders/repair_orders_YYYY-MM-DD.json → rule_engine
  → 飞书卡片 / Excel 报表
联系人：猛士联络人（00:00 同步 + 实时热读 store_directory.json）
  → 门店消息只发给售后负责人
  → 区域报表：该区督导 + 本系统全国收件人
  → 全国报表：全部督导 + 本系统全国收件人
```

### VIP 保养提醒

```text
飞书多维表（00:00 同步 VIP 客户）+ 猛士联络人（store_directory.json）
DMS 数据同步控制台（08:30 同步 maintenance_reminders）
  → MHERO_DMS_DATA_DIR/maintenance_reminders.json（或 :9003/api/v1/*）
  → VIN 匹配 → 飞书卡片（任务编码去重）
  → 已发出的卡片再抄送本系统全国收件人（无按钮，不写跟踪表）
```

### 区域报表

```text
DMS × 7 份源表（08:30）
  → download/*.xlsx
  → app.processor.build_report
  → output/区域各指标情况一览*.xlsx
  → 飞书群 Webhook（下载链接）
  → 本系统全国收件人私聊（同一张卡片，有 Excel 时附文件）
```

### 门店超时审计（已下线）

2026-08-13 起不再运行。原数据流：xlsx ↔ 飞书多维表 → 未登记比对 → 督导私聊 + 仪表板；依赖 `feishu-bitable-middleware`。

### 超时机器人统计

```text
企微 SCRM OpenAPI
  → /openapi/chat/group/list（全量客户群）
  → 群成员含刘明轩（已拉超时提醒机器人）
  → 群主部门路径归店 / 战区
  → data.json + 控制台拉群覆盖 / CSV
管家「回复超时记录」Excel（文件名带时间范围）
  → input_file/ 或控制台上传
  → timeout.db 登记区间 + 曲线图
  拉群定时：每天 00:00 / 12:00（launchd `com.store-timeout-cleaner.sync`）
（不访问 DMS，不依赖共享浏览器）
```

### NSS 问卷提醒

```text
车辆档案 Excel（控制台上传）
飞书「参与考核特约店清单」（00:00 同步）
  → 交付日期 +90 天 = 提醒日
  → 09:00 HeroClaw 私聊（督导 + 售后负责人 + 本系统全国收件人）
```

不访问 DMS，不依赖共享浏览器。同一 VIN + 提醒日只发一次。

### 助手 APP 安装看板（已下线）

2026-09-30 起不再运行。原数据流：登录清单解析安装率 → 有更新才发飞书日报；18:00 由 `com.m-hero-assistant-app.web` 触发。黄页已摘除，勿再启动 `:9006`。

### 黄页

```text
探活各控制台本地端口
  → 展示在线状态 + 跳转链接（公网 URL 来自未入库 local 配置）
```

### 企微 SCRM OpenAPI（scrm-api）

文档仓，无本地端口、不爬 DMS。定开 `/v3/m-hero/open/...` 与基线 `/openapi/...` 均只对接生产；凭证在 `scrm-api/.env`（不入库）。

## 错峰与互斥（时刻表）

权威说明与 JSON 示例：[SHARED_DMS_BROWSER.md](SHARED_DMS_BROWSER.md)

| 计划 | 禁刷约起 | 任务 | schedule id |
|------|----------|------|-------------|
| 08:30 | 08:27 | 区域报表 | `district-form` |
| 09:00 | 08:57 | VIP 保养提醒 | `vip-alert` |
| 10:00 | 09:57 | 事故车上午 | `accident-morning` |
| 17:00 | 16:57 | 事故车下午 | `accident-evening` |

规则摘要：`pre_minutes=3` 提前禁刷 → 爬取登记期间持续禁刷 → `unregister` 后恢复；到点未开跑则最多再等 `await_start_minutes=45`。

手动并行爬取仍会因 `exporting.lock` 互斥失败（刻意为之）。

## 不构成依赖的关系

- 黄页 ↔ 各业务：仅 HTTP 探活与超链接，业务可独立运行。
- 超时审计（已下线）↔ 超时机器人统计：业务相关但代码/数据不互通。
- 区域报表桌面 App / FastAPI `:8000`：与控制台 `:9003` 流水线并行存在，共享 `app/processor`。
- scrm-api ↔ 超时机器人统计：运行时调 SCRM OpenAPI；`scrm-api` 仓本身仍是文档，统计服务可回读其 `.env`。

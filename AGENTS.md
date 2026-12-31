# AI Agent Init · m-hero

猛士售后智能管理工作区。Agent 开工前先读本文件，再按任务深入子项目。

## 工作区性质

- 路径：`/Users/i/myCode/m-hero`
- **并列多仓**：各业务目录多为独立 Git 仓库；本目录顶层仓 `m-hero` 主要托管总览文档（`README.md` / `docs/` / 本文件）、共享认证与通知基础库（`m-hero-auth/`）及统一设计系统（`design-system/`）
- 用户偏好：**简体中文**回复；直接改代码迭代；勿擅自 commit/push（除非明确要求）

## 必读文档

| 优先级 | 文档 | 用途 |
|--------|------|------|
| 1 | [README.md](README.md) | 文档地图、本地端口、仓库列表、系统架构图 |
| 2 | [m-hero-auth/README.md](m-hero-auth/README.md) | 统一认证（`feishu_otp` 三合一）、五级权限与 HeroClaw 通知底座 |
| 3 | [docs/SHARED_DMS_BROWSER.md](docs/SHARED_DMS_BROWSER.md) | 共享 Chromium、**爬取时刻表**、强刷保护 |
| 4 | [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md) | 项目依赖与数据流 |
| 5 | [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | 本机端口、守护进程与反向代理总览 |

## 项目速查

| 目录 | 本地 | 职责 | DMS 浏览器 |
|------|------|------|------------|
| `m-hero-hub/` | `:9004` | 控制台黄页、三合一登录、五级权限与账号中心、权限申请、公告中心 | 不用 |
| `mhero_district_form/` | `:9003` / `:9013` | **DMS 数据同步控制台**（`:9003`，数据中台）与区域报表（`:9013`） | 唯一托管会话与保活 |
| `m-hero-contacts/` | `:9015` | 猛士联络人（110 店、6 大区、督导与售后负责人唯一主数据） | 不用 |
| `m-hero-groups/` | `:9016` | 门店与用户分群（人/车/店档案、门店关联、多维分群） | 不用 |
| `m-hero-heroclaw/` | `:9017` | HeroClaw通知控制台（全平台飞书通知/待办、长连接预览、认证发码） | 不用 |
| `m-hero-mcp/` | `:9014` | 猛士售后MCP（内置 OAuth 2.0 AS、五级实时同权、39 工具） | 不用 |
| `accident-vehicle-reminder/` | `:9000` | 事故车提醒 10:00 / 17:00（从 DMS 数据中台取数） | 不用 |
| `m-hero-vip-custom-alert/` | `:9002` | VIP 保养提醒 09:00（从 DMS 数据中台取数） | 不用 |
| `store-timeout-cleaner/` | `:5001` | 企业微信管理（客户群管理、客户群归属、超时统计，SCRM 00:00 / 12:00） | 不用 |
| `NSS_Questionnaire_Reminder/` | `:9005` | NSS 问卷提醒 09:00 | 不用 |
| `scrm-api/` | — | 企微 SCRM OpenAPI 文档（只对接生产） | 不用 |
| `m-hero-store-timeout-audit/` | — | **已下线**（原 `:3001` / pm2 `store-audit`） | 不用 |
| `assistant_APP_Analysis/` | — | **已下线**（原 `:9006`，18:00 日报） | 不用 |

共享会话目录（不进 Git）：`/Users/i/dms-shared-session`
环境变量：`DFMC_DMS_SESSION_HOME`、`DFMC_DMS_BROWSER_EXECUTABLE`、`TZ=Asia/Shanghai`

## 爬取时刻表（摘要）

文件：`$DFMC_DMS_SESSION_HOME/.runtime/crawl_schedule.json`

| 频率 / 时间 | id | 项目 |
|-------------|-----|------|
| 每日 08:30 | `district-form` | DMS 数据同步控制台（区域报表 7 表 + 保养提醒） |
| 每日 09:50 | `accident-morning` | DMS 数据同步控制台（事故维修工单上午同步） |
| 每日 16:50 | `accident-evening` | DMS 数据同步控制台（事故维修工单下午同步） |
| 每周定时 | `customer-vehicles` | DMS 数据同步控制台（车主档案、车辆档案与客户车辆关系同步，供门店与用户分群消费） |

强刷保护：开跑前 **3 分钟**起禁 origin 强刷（`https://m-dms.dfmc.com.cn/`），直至爬取登记结束；到点未开跑最多再等 **45 分钟**。细节见 `docs/SHARED_DMS_BROWSER.md`。

改业务定时时，**必须同步**改时刻表。

## 硬约束（Agent 必须遵守）

1. **禁止把公网域名 / 完整 Tunnel hostname 写入仓库**（README、示例、代码默认值、提交说明皆不可）。文档只写本地端口或 `<your-hostname>`。公网跳转放未入库文件（如 `m-hero-hub/config/services.local.json`）。
2. **禁止提交密钥与真实手机号**：`.env`、`APP_SECRET`、Webhook 真值、飞书 token、`list.xlsx`、真实 `1[3-9]\d{9}` 手机号等均不可入库。
3. **DMS 会话单一宿主**：仅 `mhero_district_form`（`:9003` DMS 数据同步控制台）托管 Chromium、保活与自动补登录；下游系统通过 `MHERO_DMS_DATA_DIR` / `MHERO_DMS_URL` 读取中台数据，不再各自连接 DMS 浏览器。
4. **`dfmc_browser_utils.py` / `keepalive_browser.py` / `dms_auto_login.py`** 统一收归 `mhero_district_form/scripts/`。
5. **Git**：改哪个业务就在哪个子仓提交；顶层 `m-hero` 仓默认只提交文档、`m-hero-auth/`、`design-system/` 文件（业务目录在顶层 `.gitignore` 中）。
6. **时区**：调度与日志按北京时间（`Asia/Shanghai`）。

## 常见任务入口

| 意图 | 先看 |
|------|------|
| 改统一认证 / 五级权限 / HeroClaw SDK | `m-hero-auth/README.md`、`m-hero-auth/mhero_auth/` |
| 改 DMS 爬虫 / 保活 / 时刻表 | `docs/SHARED_DMS_BROWSER.md` → `mhero_district_form/scripts/` |
| 改区域报表模板或流水线 | `mhero_district_form/README.md`、`app/processor.py`、`scripts/run_pipeline.py` |
| 改黄页收录 / 账号中心 / 公告 | `m-hero-hub/README.md`、`m-hero-hub/app.py` |
| 改猛士售后MCP / OAuth 2.0 AS | `m-hero-mcp/README.md`、`m-hero-mcp/mhero_mcp/` |
| 改 NSS 问卷提醒 | `NSS_Questionnaire_Reminder/README.md`、`app.py` |
| 查企微 SCRM 接口 | `scrm-api/README.md`、`docs/custom-openapi.md` / `docs/baseline-openapi.md` |
| 部署 / 守护进程 | `docs/DEPLOYMENT.md`、各仓 `deploy/` |
| 向数字化申请 DMS 结构化数据 | [docs/DMS_DATA_ACCESS_REQUEST.md](docs/DMS_DATA_ACCESS_REQUEST.md)、`DMS报表功能使用表.xlsx` |

## 本地验证速查

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9000/
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9002/
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9003/
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:5001/
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9004/
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9005/
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9013/healthz
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9014/healthz
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9015/healthz
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9016/healthz
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:9017/healthz
```

## 回复风格

- 直接、简洁；长文先给结论
- 少用加粗堆砌；不复述无关限制
- 不主动创建用户未要的 Markdown 文档；本文件与既有 `docs/` 除外

## 对外业务界面文案与控件硬约束（全系统强制遵守）

面向业务人员的 Web 页面、表格、筛选项、弹窗、提示条与导出文案必须遵守以下规范，开发与审查时逐项核验：

### 1. 严禁出现内部审查与工程实现文字（「四不写」）
1. **不写清洗规则、匹配路径与候选诊断**：禁止在前端展示规则来源、匹配方式、归属方式、依据与候选建议、同城唯一店、车辆投票数、片区地标、DMS 交付迁移、CSV 原生、手机号反查、脱敏哈希、LLM 复核/剔除、未缓存消息后台补齐、对不上消息正文等内部核查或算法过程文字；前端只展示最终业务结果与业务状态。
2. **不写内部标识与底层技术词**：禁止在页面暴露 `slug`、`QT_USERID`、`room_id`（`群 ID：wr...`）、`chat_id`、`external_userid`、`open_id`、`full_sync`、`batch:N`、`(oidc)`、`CSRF`、`SQLite`、`JSON`、`Playwright`、`Chromium`、爬虫/爬取等工程术语；一律转为业务名称或自然中文提示。
3. **不写脱敏声明与权限实现自白**：禁止展示“页面均已脱敏”“已脱敏：VIN / 姓名”“已授权完整视图”“导出同样为脱敏版”“暂未启用访问拦截”等提示；脱敏与权限控制应静默生效。
4. **不写系统同步机制与跨系统架构说明**：禁止在标题、副标题、分组说明或卡片文案中写“（系统自动同步）”“（自定义 · 与大区叠加归属）”“人工确认结果优先保留”“融合 XX 表反查 XX”“供 XX 系统统一引用”等后端流水线或架构注释。

### 2. 全局控件与视觉一致性
1. **禁止倒三角**：所有页面、CSS、SVG 与下拉触发器严禁使用实心倒三角（`▼` / `▾`）。
2. **下拉按钮与垂直居中**：所有下拉框统一使用 `22×22` BoardUI 圆角方块线性箭头，确保跨浏览器文字严格垂直居中（`36px` 控件采用 `padding: 7px 38px 7px 12px; line-height: 20px`）。
3. **留白规范**：对话框与下拉面板保持统一内边距（Modal `24px`），确保文字不贴边、不裁切。
4. **禁止自述型副标题与功能导语**：严禁在任何页面展示自述型/解释性副标题与功能导语（如 `.ant-page-header-sub`、页面标题下方或卡片顶部的功能说明段落）。
5. **全系统一律展示用户姓名，不展示手机号**：所有系统界面、通知日志、收件人标签、人员选择器与操作人展示一律直接显示**用户姓名（用户名）**，严禁展示明文或脱敏手机号（手机号仅在新增/编辑外部联系人或换绑手机号弹窗/表单中按需输入）。

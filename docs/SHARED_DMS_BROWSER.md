# DMS 数据同步控制台 · 浏览器会话与强刷保护

**DMS 数据同步控制台（`mhero_district_form :9003`）** 作为统一 DMS 数据中台，唯一托管 Playwright Chromium + CDP 会话、保活强刷、自动补登录与全部 DMS 数据采集任务；事故车提醒（`:9000`）、VIP 保养提醒（`:9002`）、区域报表（`:9013`）、NSS 问卷提醒（`:9005`）、门店与用户分群（`:9016`）均从该中台取数，不再各自连接 DMS 浏览器。

## 环境变量

```bash
export DFMC_DMS_SESSION_HOME=/Users/i/dms-shared-session
export DFMC_DMS_BROWSER_EXECUTABLE="…/ms-playwright/chromium-…/Google Chrome for Testing"
```

未设置 `DFMC_DMS_SESSION_HOME` 时，脚本回落到独立 `.browser-profile`（不推荐在生产混用）。

## 目录布局

```text
$DFMC_DMS_SESSION_HOME/
  .browser-profile/              # Chromium --user-data-dir（单实例）
  .runtime/
    browser-state.json           # CDP port / pid
    keepalive-state.json         # 保活状态 / 下次刷新
    keepalive.log                # 保活轮次日志（约 2MB 轮转）
    exporting.lock               # 爬虫互斥
    crawl_schedule.json          # 爬取时刻表（本文重点）
    crawl_registry.json          # 爬取登记（进行中 / 今日已完成）
    session_monitor.json         # 登录状态快照 / 今日退出次数
    session_events.jsonl         # 退出登录与状态变化（收集用）
```

实现代码（统一收归 `mhero_district_form`）：

- `mhero_district_form/scripts/dfmc_browser_utils.py`
- `mhero_district_form/scripts/keepalive_browser.py`
- `mhero_district_form/scripts/dms_auto_login.py`
- `mhero_district_form/scripts/dms_hub.py`
- `mhero_district_form/scripts/crawl_district_reports.py`
- `mhero_district_form/scripts/crawl_maintenance_reminder.py`
- `mhero_district_form/scripts/crawl_accident_orders.py`
- `mhero_district_form/scripts/crawl_customer_vehicles.py`

---

## 爬取时刻表（`crawl_schedule.json`）

用途：让 keepalive **强刷**在定时爬取前后自动让路，避免强制打开 `https://m-dms.dfmc.com.cn/` 打断导出。

### 默认条目（北京时间）

| id | 名称 | 计划时间 | 所属项目 / owner | 典型任务 |
|----|------|----------|-------------------|----------|
| `district-form` | 区域报表与保养提醒同步 | **每日 08:30** | `mhero_district_form`, `dms_data_hub` | 同步 7 份源表并发布保养提醒、备件与服务明细 + 门店区域归属 |
| `accident-morning` | 事故维修工单上午同步 | **每日 09:50** | `dms_data_hub` | 同步近 30 天事故维修工单至中台（供 10:00 事故车提醒使用） |
| `accident-evening` | 事故维修工单下午同步 | **每日 16:50** | `dms_data_hub` | 同步近 30 天事故维修工单至中台（供 17:00 事故车日报使用） |
| `customer-vehicles` | 车主 / 车辆与客户车辆关系同步 | **每周定时** | `dms_data_hub` | 同步 DMS 车主档案、车辆档案与客户车辆关系（`crawl_customer_vehicles.py`），供「门店与用户分群（`:9016`）」与「NSS 问卷提醒（`:9005`）」消费 |

### 保护窗口参数

| 字段 | 默认 | 含义 |
|------|------|------|
| `pre_minutes` | **3** | 计划时间前 N 分钟开始禁刷 |
| `await_start_minutes` | **45** | 计划时间后若仍未登记，最长再禁刷 N 分钟 |

对某一启用且今日尚未完成的条目，禁刷区间为：

```text
[计划时间 − pre_minutes, 计划时间 + await_start_minutes]
```

示例（区域报表 08:30）：

| 时刻 | 强刷行为 |
|------|----------|
| 08:26 | 可刷新 |
| **08:27–08:30** | 禁刷（pre 窗口） |
| 08:30 后爬虫已 `register` | 继续禁刷，直到 `unregister` |
| 08:30 后一直没开跑 | 最迟到约 **09:15** 解除（await 到期） |
| 爬取结束并登记完成 | 立即恢复可刷新 |

### 登记表（`crawl_registry.json`）

| 字段 | 说明 |
|------|------|
| `active` | 当前爬取：`owner` / `pid` / `scheduleId` / `startedAt`；无则为 `null` |
| `completedToday.date` | 北京时间日期 `YYYY-MM-DD` |
| `completedToday.ids` | 今日已完成的时刻表 `id` 列表 |

生命周期：

1. 爬虫 `acquire_export_lock(...)` → 自动 `register_crawl`（可带 `schedule_id`）
2. keepalive 见 `active` 或时刻表窗口 → **跳过** origin 强刷
3. `release_export_lock(...)` → `unregister_crawl`，并把对应 `scheduleId` 记入今日已完成
4. 爬虫 Playwright 断开后立刻 `hard_refresh_dms`：在当前标签打开 `https://m-dms.dfmc.com.cn/`（整页跳转，等同地址栏重输；不是 `#/dashboard` 哈希路由）
5. 若 `active.pid` 已死，keepalive 会清理陈旧登记

手动或周度任务同样会登记：从拿锁到放锁全程禁刷，防止被保活强刷中断。

### 示例 `crawl_schedule.json`

文件路径：`$DFMC_DMS_SESSION_HOME/.runtime/crawl_schedule.json`
若不存在，代码会按默认值创建。

```json
{
  "pre_minutes": 3,
  "await_start_minutes": 45,
  "entries": [
    {
      "id": "district-form",
      "name": "区域报表与保养提醒同步",
      "time": "08:30",
      "owners": ["mhero_district_form", "dms_data_hub"],
      "enabled": true
    },
    {
      "id": "accident-morning",
      "name": "事故维修工单上午同步",
      "time": "09:50",
      "owners": ["dms_data_hub"],
      "enabled": true
    },
    {
      "id": "accident-evening",
      "name": "事故维修工单下午同步",
      "time": "16:50",
      "owners": ["dms_data_hub"],
      "enabled": true
    }
  ]
}
```

### 如何改时刻表

1. 编辑 `$DFMC_DMS_SESSION_HOME/.runtime/crawl_schedule.json`（立即生效，keepalive 下一轮检查即读）
2. **同时**改对应守护进程 / 控制台 scheduler 的定时触发，否则会出现「禁刷了但任务没跑」或「任务跑了但没进窗口」
3. 若改了 `owners` / `id`，确认爬虫传入的 `schedule_id` 或 `CRAWLER_OWNER` 仍能对上

---

## 强刷（keepalive）判定顺序

进程：`keepalive_browser.py`（由 DMS 数据同步控制台托管运行），默认每 **300s** 短连一次 CDP，在当前标签强制打开 `https://m-dms.dfmc.com.cn/`（整页跳转 + SSO，等同地址栏重输；不用 `#/dashboard` 哈希路由），然后立刻断开。睡眠期间不占 Playwright 连接，避免和定时爬虫抢 CDP。爬虫切页用 `goto_dms_route`：先 origin 整页跳，再用 `location.hash` 进业务路由，只等 `section.mixButton`；没有工具栏则把 hash 写入地址栏后 `reload` 再等一次。每次导出结束后再做一次同样的 origin 强刷。

`refresh_block_reason()` 任一命中则跳过刷新（本轮不连 CDP）：

1. `exporting.lock` 被存活进程持有
2. `crawl_registry.json` 存在有效 `active`
3. 当前时间落在某条未完成时刻表的保护窗口内

会话监控：

1. 按共享 profile 查找 `browser-state` 与 Chromium 状态
2. 页面在登录 / SSO 时触发自动补登录或上报 `need_login`
3. `observe_dms_session` 只读采样标签 URL / 标题 / 过期文案，写入 `session_monitor.json` 与 `session_events.jsonl`（不把导航栏的「退出登录」按钮误判为掉线）

## 启动参数（避免每次输系统密码）

冷启动 Chromium 时统一带：

- `--disable-extensions`：共享 profile 里残留的浏览器扩展不再弹密码
- `--use-mock-keychain` / `--password-store=basic`：不走系统钥匙串弹窗

冷启动不往命令行塞重复 DMS URL（profile 会恢复上次标签）；启动后仅 `ensure_dms_tab` 复用唯一 DMS 页签。

## 操作注意

1. 生产严禁随意杀停或断开 `keepalive_browser.py`——会影响全部依赖 DMS 数据中台的下游任务。
2. 不要并行跑两个导出；`exporting.lock` 会互斥保护。
3. 改业务定时后务必同步 `crawl_schedule.json`。

参考文档：

- 区域报表与 DMS 数据中台见 [mhero_district_form/README.md](../mhero_district_form/README.md)
- 事故车提醒见 [accident-vehicle-reminder/docs/operations.md](../accident-vehicle-reminder/docs/operations.md)

# mhero_auth — 猛士售后智能管理共享认证、权限与通知基础库

全平台 10 个 Web 控制台共用的统一单点登录中间件、五级角色与作用域策略引擎、账号管理服务、飞书 OTP 引擎及 HeroClaw 统一通知/待办 SDK。

## 核心能力

### 1. 统一三合一认证（`feishu_otp` 模式 + 共享 `mh_sso`）
- **飞书验证码登录（默认推荐）**：6 位安全随机码经 HeroClaw 私聊下发；`OtpStore` 仅落盘 HMAC-SHA256 摘要（`0600` + `fcntl.flock` 原子写），支持 5 分钟有效、60 秒冷却、单号每小时 10 次 / 同 IP 每小时 30 次限流、5 次试错作废与一次性消费；首次登录自动注册为「用户（`user`）」。
- **按用途隔离（`purpose`）**：`hash_otp(..., purpose=...)` 与 `OtpStore.{check_can_send, record_challenge, verify_challenge}` 区分登录、修改密码（`pwd:<user>`）与换绑手机号（`bind:<user>`），防止跨场景重放，同时隔离冷却窗口并共享小时防刷总量。
- **飞书一键登录（OAuth 2.0）**：支持浏览器一键登录与飞书客户端内静默免登；经三层验真绑定已有账号或自动注册为 `fs_<hash>` 账号并记录 `feishu_open_id`。
- **账号密码登录与首次设密闭环**：服务端调用 Casdoor `POST /api/check-user-password`（防爆破：连续输错 5 次锁定 15 分钟）；新注册或管理员重置密码后的账号在全局会话带 `npw=True`，全站受保护入口自动拦截跳转 `/_auth/set-password` 完成首次设密后放行。
- **自助改密与手机号换绑全链路迁移**：
  - `AccountService.change_own_password_by_otp`：通过飞书 OTP 免输原密码自助修改登录密码，审计零明文密码/验证码/手机号；
  - `AccountService.check_can_bind_phone` + `change_own_phone` + `CasdoorAdmin.rename_user`：通过飞书 OTP 校验冲突（400/409）后原子重命名 Casdoor 用户（不含 `password` 列，无损保留密码哈希）、迁移全部 Casdoor 角色、`permissions-policy.json`（`rename_account_binding`）与 `auth-role-overrides.json`（`rename_override_user`），并吊销旧账号会话（`force_logout`）。

### 2. 五级角色与实时作用域策略（`roles.py` / `policy.py`）
- **五级角色**：`admin`（超级管理员）、`readonly_admin`（只读管理员）、`supervisor`（督导，本区可写）、`store`（门店，严格锁定绑定门店只读）、`user`（用户，仅看汇总与公共页）。
- **实时策略同步**：从 `MHERO_AUTH_POLICY_FILE`（`permissions-policy.json`）按文件 `mtime/size/ino` 实时读取角色权限模板、账号区域/门店绑定、自定义系统与单系统只读约束，无需重登即时生效；支持 `auth-role-overrides.json` 单系统角色覆写；文件损坏时 fail-closed 降级为安全只读。
- **隐私脱敏口径（`privacy.py`）**：全系统仅对 11 位中国大陆手机号与 18 位身份证号脱敏，员工界面一律展示真实姓名、不展示明文或脱敏手机号。

### 3. HeroClaw 统一通知与待办底座（`heroclaw.py` / `notify_ui.py` / `store_groups.py`）
- `HeroClawClient`：封装 `/api/v1/notify/*` 飞书卡片（含带签名快审按钮 `同意`/`驳回`/`查看详情`）、飞书待办、任务闭环与日志上报。
- `notify_ui.py`：各业务系统 `/notifications` 页面共享的规则管理、全国收件人（姓名展示、零手机号）与发送配置组件。
- `store_groups.py`：只读缓存猛士联络人与门店与用户分群导出的 110 店标准目录、门店分群与跨系统一店/一车/一客直达链接辅助。

## 快速接入

```python
# Flask (hub, vip, district, cleaner, nss, accident, contacts, groups, heroclaw)
from mhero_auth.flask_adapter import init_app
init_app(app, "hub", public_get_paths=["/healthz"], any_role_paths=["/account/*"])

# FastAPI / Starlette (reportdb)
from mhero_auth.asgi import AuthMiddleware
app.add_middleware(AuthMiddleware, app_name="reportdb", public_get_paths=["/healthz"])
```

## 常用环境变量与紧急开关

- `MHERO_AUTH=off|audit|on`、`MHERO_AUTH_LOGIN_MODE=feishu_otp|casdoor`
- `MHERO_AUTH_SSO_SECRET`、`MHERO_AUTH_SESSION_SECRET`、`MHERO_AUTH_POLICY_FILE`、`MHERO_AUTH_REVOKE_FILE`、`MHERO_AUTH_ROLE_OVERRIDES_FILE`、`MHERO_AUTH_OTP_FILE`
- `MHERO_ADMIN_CRED_FILE`（`0600`）、`MHERO_ADMIN_API_BASE`、`MHERO_AUTH_OFF_FILE`（应急创建该文件无需重启立即放行）

## 测试

```bash
cd m-hero-auth
PYTHONPATH=. pytest -q
```

包含 168+ 项单元测试（覆盖三合一登录、OTP `purpose` 隔离、密码锁定与 `npw` 拦截、五级角色与作用域、手机号换绑全链路迁移、HeroClaw 通知与待办、隐私脱敏与跨仓集成；真实 Casdoor 集成用例在本地无 `:18000` Casdoor 实例时自动跳过）。

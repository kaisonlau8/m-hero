"""Framework-agnostic core: config, signed session cookie, OIDC code flow, JWKS verification,
role model, public-path allowlist, service tokens, break-glass switches.

Only stdlib is required, except `cryptography` for RS256 signature verification
(if it is missing the ID token is verified by calling Casdoor's /api/userinfo instead).
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

log = logging.getLogger("mhero_auth")

# Five roles (see roles.py & policy.py): admin(超级管理员) everything; readonly_admin(只读管理员) reads everything,
# never writes; supervisor(督导) reads all & writes own regions on `supervisor_write_paths`;
# store(门店) reads bound stores only, never writes, hidden from admin_paths;
# user(用户) only the summary pages listed in `user_get_paths`, never writes.
from . import policy as _policy  # noqa: E402
from .roles import RANK as ROLE_LEVEL, LEVEL_ROLE_SUFFIX, SUFFIX_LEVEL, effective_role  # noqa: E402
# Per-system access (2026-10-10): Casdoor roles `mhero-app-<id>`. An account may enter system X iff it has
# mhero-app-X, or is a global admin (mhero-admin). Enforced only when MHERO_AUTH_REQUIRE_APP=1 (default OFF).
APP_IDS = ("report", "nss", "accident", "vip", "district", "cleaner", "contacts", "groups", "heroclaw", "hub")
APP_LABEL = {"report": "区域报表", "nss": "NSS 问卷提醒", "accident": "事故车提醒", "vip": "VIP 保养提醒",
             "district": "DMS 数据同步控制台", "cleaner": "企业微信管理", "contacts": "猛士联络人",
             "groups": "门店与用户分群", "heroclaw": "HeroClaw通知控制台", "hub": "控制台黄页"}
APP_ID_OF = {"reportdb": "report"}     # app_name used in init_app -> system id
APP_ROLE_PREFIX = "app-"               # role name = role_prefix + "app-" + id  (mhero-app-report)
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
AUTH_PREFIX = "/_auth"

# Unified after-sales host. Old 41box.com hosts stay valid; see public_base().
GATEWAY_HOST = "sso-after-sales.m-hero.com"
GATEWAY_PREFIX = {
    "hub": "",
    "vip": "/vip",
    "district": "/dms",
    "cleaner": "/timeout",
    "nss": "/nss",
    "reportdb": "/report",
    "contacts": "/contacts",
    "groups": "/segments",
    "accident": "/accident",
    "heroclaw": "/heroclaw",
    "ykyd": "",
}
# Browsers auto-request these without a page navigation. Treating them as protected
# would 302 → /_auth/login and overwrite the single OAuth state cookie (mh_*_st),
# which is the main cause of intermittent "invalid or expired login state".
BROWSER_PROBE_PATHS = frozenset({
    "/favicon.ico",
    "/apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png",
    "/apple-touch-icon-120x120.png",
    "/apple-touch-icon-152x152.png",
    "/apple-touch-icon-167x167.png",
    "/apple-touch-icon-180x180.png",
})


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _csv(v: str | None) -> list[str]:
    return [x.strip() for x in (v or "").replace("\n", ",").split(",") if x.strip()]


# --------------------------------------------------------------------------- shared SSO token / ticket helpers
SSO_COOKIE_DEFAULT = "mh_sso"
_SSO_TOKEN_PREFIX = "mhero_sso_v1"
_SSO_TICKET_PREFIX = "mhero_sso_ticket_v1"
_ACTION_TOKEN_PREFIX = "mhero_action_v1"
_CONSUMED_TICKETS_LOCK = threading.Lock()
_CONSUMED_TICKETS: dict[str, float] = {}


def sign_sso_token(sso_secret: str, payload: dict[str, Any]) -> str:
    """使用共享 MHERO_AUTH_SSO_SECRET 签发跨系统共享 SSO Token（mh_sso）。"""
    if not sso_secret:
        raise ValueError("sso_secret is required")
    body = _b64e(json.dumps(dict(payload), separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    mac = hmac.new(sso_secret.encode("utf-8"), (_SSO_TOKEN_PREFIX + "." + body).encode("utf-8"), hashlib.sha256).digest()
    return body + "." + _b64e(mac)


def verify_sso_token(sso_secret: str, token: str, *, now: float | None = None) -> dict[str, Any] | None:
    """校验跨系统共享 SSO Token（验签 + exp 检查）；无效或过期返回 None。"""
    if not sso_secret or not token or "." not in token:
        return None
    try:
        body, mac = token.rsplit(".", 1)
        exp_mac = hmac.new(sso_secret.encode("utf-8"), (_SSO_TOKEN_PREFIX + "." + body).encode("utf-8"), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64e(exp_mac), mac):
            return None
        d = json.loads(_b64d(body))
        if not isinstance(d, dict):
            return None
        cur = time.time() if now is None else float(now)
        if float(d.get("exp") or 0) <= cur:
            return None
        return d
    except Exception:
        return None


def mint_sso_ticket(sso_secret: str, payload: dict[str, Any], ttl: int = 60, *, now: float | None = None) -> str:
    """签发 60 秒一次性跨子域 SSO 票据（供旧 *.41box.com 独立域回跳 /_auth/callback?ticket=... 换签本地 Cookie）。"""
    if not sso_secret:
        raise ValueError("sso_secret is required")
    cur = time.time() if now is None else float(now)
    envelope = {
        "typ": "sso_ticket",
        "jti": secrets.token_urlsafe(12),
        "exp": cur + max(5, int(ttl)),
        "data": dict(payload),
    }
    body = _b64e(json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    mac = hmac.new(sso_secret.encode("utf-8"), (_SSO_TICKET_PREFIX + "." + body).encode("utf-8"), hashlib.sha256).digest()
    return body + "." + _b64e(mac)


def verify_sso_ticket(sso_secret: str, ticket: str, *, now: float | None = None) -> dict[str, Any] | None:
    """校验并一次性消费跨子域 SSO 票据；过期、篡改或重复使用返回 None。"""
    if not sso_secret or not ticket or "." not in ticket:
        return None
    try:
        body, mac = ticket.rsplit(".", 1)
        exp_mac = hmac.new(sso_secret.encode("utf-8"), (_SSO_TICKET_PREFIX + "." + body).encode("utf-8"), hashlib.sha256).digest()
        if not hmac.compare_digest(_b64e(exp_mac), mac):
            return None
        env = json.loads(_b64d(body))
        if not isinstance(env, dict) or env.get("typ") != "sso_ticket":
            return None
        cur = time.time() if now is None else float(now)
        exp = float(env.get("exp") or 0)
        if exp <= cur:
            return None
        jti = str(env.get("jti") or "")
        data = env.get("data")
        if not jti or not isinstance(data, dict):
            return None
        with _CONSUMED_TICKETS_LOCK:
            if len(_CONSUMED_TICKETS) > 4096:
                for k in [k for k, v in _CONSUMED_TICKETS.items() if v <= cur]:
                    _CONSUMED_TICKETS.pop(k, None)
            if jti in _CONSUMED_TICKETS:
                return None
            _CONSUMED_TICKETS[jti] = exp
        return dict(data)
    except Exception:
        return None


def sign_action_token(
    sso_secret: str,
    action: str,
    target_id: str,
    *,
    ttl: int = 72 * 3600,
    extra: dict[str, Any] | None = None,
    now: float | None = None,
) -> str:
    """使用 MHERO_AUTH_SSO_SECRET 签发防伪造 HMAC-SHA256 卡片操作令牌（需配合超管登录态双重认证）。"""
    if not sso_secret:
        raise ValueError("sso_secret is required")
    act = str(action or "").strip()
    tid = str(target_id or "").strip()
    if not act or not tid:
        raise ValueError("action and target_id are required")
    cur = time.time() if now is None else float(now)
    envelope: dict[str, Any] = {
        "typ": "action_token",
        "act": act,
        "tid": tid,
        "iat": cur,
        "exp": cur + max(1, int(ttl)),
    }
    if extra:
        envelope["extra"] = dict(extra)
    body = _b64e(json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    mac = hmac.new(
        sso_secret.encode("utf-8"),
        (_ACTION_TOKEN_PREFIX + "." + body).encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return body + "." + _b64e(mac)


def verify_action_token(
    sso_secret: str,
    token: str,
    *,
    expected_action: str | None = None,
    expected_target: str | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """校验卡片操作令牌的 HMAC 签名、有效期与预期 action/target_id；失败返回 None。"""
    if not sso_secret or not token or "." not in token:
        return None
    try:
        body, mac = token.rsplit(".", 1)
        exp_mac = hmac.new(
            sso_secret.encode("utf-8"),
            (_ACTION_TOKEN_PREFIX + "." + body).encode("utf-8"),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(_b64e(exp_mac), mac):
            return None
        env = json.loads(_b64d(body))
        if not isinstance(env, dict) or env.get("typ") != "action_token":
            return None
        cur = time.time() if now is None else float(now)
        exp = float(env.get("exp") or 0)
        if exp <= cur:
            return None
        act = str(env.get("act") or "").strip()
        tid = str(env.get("tid") or "").strip()
        if not act or not tid:
            return None
        if expected_action is not None and act != str(expected_action).strip():
            return None
        if expected_target is not None and tid != str(expected_target).strip():
            return None
        extra_raw = env.get("extra")
        return {
            "action": act,
            "target_id": tid,
            "iat": float(env.get("iat") or 0),
            "exp": exp,
            "extra": dict(extra_raw) if isinstance(extra_raw, dict) else {},
        }
    except Exception:
        return None


def build_sso_cookie(
    token: str,
    *,
    secure: bool = True,
    max_age: int = 720 * 3600,
    cookie_name: str = SSO_COOKIE_DEFAULT,
    domain: str = "",
    path: str = "/",
) -> str:
    """构造共享 SSO Cookie 的 Set-Cookie 头值。"""
    parts = [f"{cookie_name}={token}", f"Path={path}", f"Max-Age={int(max_age)}", "HttpOnly", "SameSite=Lax"]
    if secure:
        parts.append("Secure")
    if domain:
        parts.append(f"Domain={domain}")
    return "; ".join(parts)


def clear_sso_cookie(
    *,
    secure: bool = True,
    cookie_name: str = SSO_COOKIE_DEFAULT,
    domain: str = "",
    path: str = "/",
) -> str:
    return build_sso_cookie("", secure=secure, max_age=0, cookie_name=cookie_name, domain=domain, path=path)


def is_allowed_return_url(url: str, *, extra_hosts: Iterable[str] = ()) -> bool:
    """校验跨域名回跳目标是否属于受信任的猛士售后域（sso-after-sales.m-hero.com / *.41box.com / 显式白名单）。"""
    u = str(url or "").strip()
    if not u or "\\" in u or "\r" in u or "\n" in u:
        return False
    p = urllib.parse.urlsplit(u)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    host = p.hostname.lower()
    extras = {str(h or "").strip().lower() for h in extra_hosts if str(h or "").strip()}
    if host == GATEWAY_HOST or host.endswith(".41box.com") or host in extras:
        return p.scheme == "https" or host in extras
    if host in ("127.0.0.1", "localhost"):
        return True
    return False


# --------------------------------------------------------------------------- config
@dataclass
class AuthConfig:
    app_name: str
    mode: str = "on"                      # on | audit (log only, never blocks) | off
    off_file: str = ""                    # touching this file == MHERO_AUTH=off, no restart needed
    issuer: str = ""                      # e.g. https://sso-m-hero.41box.com
    internal_issuer: str = ""             # optional: backchannel URL for token/JWKS calls (e.g. http://127.0.0.1:8000)
    client_id: str = ""
    client_secret: str = ""
    base_url: str = ""                    # public URL of THIS app, e.g. https://oa-m-hero.41box.com
    session_secret: str = ""
    sso_secret: str = ""                  # MHERO_AUTH_SSO_SECRET: shared across all apps for mh_sso & cross-domain tickets
    login_mode: str = "casdoor"           # casdoor | feishu_otp
    sso_cookie_name: str = SSO_COOKIE_DEFAULT
    custom_auth_routes: set[str] = field(default_factory=set)  # routes under /_auth handled by host app (e.g. Hub OTP login)
    session_hours: float = 720.0           # 30 days
    revalidate_hours: float = 12.0        # re-check with Casdoor (silent SSO) this often on page loads: role changes/disables take effect
    cookie_name: str = ""                 # default mh_<app>
    hub_url: str = ""                     # 黄页地址（403 友好页「返回黄页」按钮）；空 = 默认黄页
    cookie_domain: str = ""               # empty = host-only (recommended)
    cookie_secure: bool | None = None     # default: base_url startswith https
    org: str = ""                         # required Casdoor organization ("" = any)
    role_prefix: str = "mhero-"           # role names: mhero-admin / mhero-supervisor (or per app: mhero-<app>-admin)
    read_role: str = "supervisor"         # min role for safe methods
    write_role: str = "admin"             # min role for POST/PUT/PATCH/DELETE ...
    supervisor_write_paths: list[str] = field(default_factory=list)   # ... except these globs (supervisor may submit requests)
    public_paths: list[str] = field(default_factory=list)       # fnmatch globs, any method
    public_get_paths: list[str] = field(default_factory=list)   # fnmatch globs, GET/HEAD only
    admin_paths: list[str] = field(default_factory=list)        # globs that need admin (GET also open to readonly_admin)
    account_paths: list[str] = field(default_factory=list)      # account / permission management: GLOBAL super admin only
    any_role_paths: list[str] = field(default_factory=list)     # any logged-in account, any method (e.g. change own password)
    user_get_paths: list[str] = field(default_factory=list)     # summary pages the 用户(user) role may GET (default: none)
    overrides_file: str = ""              # MHERO_AUTH_ROLE_OVERRIDES_FILE: per-system role overrides written by the hub
    policy_file: str = ""                 # MHERO_AUTH_POLICY_FILE: shared role templates & region/store scope bindings
    app_exempt_paths: list[str] = field(default_factory=list)   # globs any logged-in account may open even without mhero-app-<id> (REQUIRE_APP); role rules still apply
    service_tokens: dict[str, tuple[str, str]] = field(default_factory=dict)  # token -> (name, role)
    trust_loopback: bool = False          # allow direct 127.0.0.1 calls that did NOT come through a proxy
    allowed_return_hosts: list[str] = field(default_factory=list)
    account_url: str = ""                 # Casdoor personal center (change password / profile); default <issuer>/account
    require_app: bool = False             # MHERO_AUTH_REQUIRE_APP: enforce mhero-app-<id> (default OFF = old behaviour)
    revoke_file: str = ""                 # MHERO_AUTH_REVOKE_FILE: hub writes {"<user>": epoch}; sessions issued before are void
    clock: Callable[[], float] = time.time
    http_timeout: float = 8.0

    def __post_init__(self):
        if not self.cookie_name and self.app_name:
            self.cookie_name = "mh_" + self.app_name.replace("-", "_")
        if not self.sso_secret:
            self.sso_secret = self.session_secret
        if self.cookie_secure is None:
            self.cookie_secure = self.base_url.startswith("https://")

    @property
    def app_id(self) -> str:
        return APP_ID_OF.get(self.app_name, self.app_name)

    @property
    def effective_policy_file(self) -> str:
        if self.policy_file:
            return self.policy_file
        if self.overrides_file:
            return _policy.policy_path({}, overrides_file=self.overrides_file)
        return ""

    @classmethod
    def from_env(cls, app_name: str, env: dict | None = None, **overrides) -> "AuthConfig":
        e = os.environ if env is None else env
        default_mode = overrides.pop("default_mode", "on")   # code-level default when no MHERO_AUTH* env is set
        up = "MHERO_AUTH_"
        def g(k, d=""):
            return e.get(f"{up}{app_name.upper().replace('-', '_')}_{k}", e.get(up + k, d))
        tokens: dict[str, tuple[str, str]] = {}
        for item in _csv(g("SERVICE_TOKENS")):         # name:role:token
            parts = item.split(":", 2)
            if len(parts) == 3 and parts[1] in ROLE_LEVEL and len(parts[2]) >= 20:
                tokens[parts[2]] = (parts[0], parts[1])
            else:
                log.error("ignoring malformed service token entry (need name:role:token, token>=20 chars)")
        cfg = cls(
            app_name=app_name,
            mode=e.get(f"MHERO_AUTH_{app_name.upper().replace('-', '_')}") or e.get("MHERO_AUTH") or default_mode,
            off_file=g("OFF_FILE", ""),
            issuer=g("ISSUER").rstrip("/"),
            internal_issuer=g("INTERNAL_ISSUER").rstrip("/"),
            client_id=g("CLIENT_ID"),
            client_secret=g("CLIENT_SECRET"),
            base_url=g("BASE_URL").rstrip("/"),
            session_secret=g("SESSION_SECRET"),
            sso_secret=(g("SSO_SECRET") or g("SESSION_SECRET")),
            login_mode=(g("LOGIN_MODE", "casdoor") or "casdoor").strip().lower(),
            sso_cookie_name=(g("SSO_COOKIE_NAME", SSO_COOKIE_DEFAULT) or SSO_COOKIE_DEFAULT).strip(),
            session_hours=float(g("SESSION_HOURS", "720") or 720),
            revalidate_hours=float(g("REVALIDATE_HOURS", "12") or 12),
            hub_url=g("HUB_URL"),
            cookie_domain=g("COOKIE_DOMAIN"),
            org=g("ORG"),
            role_prefix=g("ROLE_PREFIX", "mhero-"),
            read_role=g("READ_ROLE", "supervisor"),
            write_role=g("WRITE_ROLE", "admin"),
            supervisor_write_paths=_csv(g("SUPERVISOR_WRITE_PATHS")),
            public_paths=_csv(g("PUBLIC_PATHS")),
            public_get_paths=_csv(g("PUBLIC_GET_PATHS")),
            admin_paths=_csv(g("ADMIN_PATHS")),
            account_paths=_csv(g("ACCOUNT_PATHS")),
            any_role_paths=_csv(g("ANY_ROLE_PATHS")),
            user_get_paths=_csv(g("USER_GET_PATHS")),
            overrides_file=g("ROLE_OVERRIDES_FILE", ""),
            policy_file=(g("POLICY_FILE", "") or _policy.policy_path(e, overrides_file=g("ROLE_OVERRIDES_FILE", ""))),
            app_exempt_paths=_csv(g("APP_EXEMPT_PATHS")),
            service_tokens=tokens,
            trust_loopback=g("TRUST_LOOPBACK", "0") in ("1", "true", "yes"),
            require_app=g("REQUIRE_APP", "0").strip().lower() in ("1", "true", "yes", "on"),
            revoke_file=g("REVOKE_FILE", ""),
            account_url=(g("ACCOUNT_URL") or e.get("SSO_ACCOUNT_URL", "")).strip(),
        )
        for k, v in overrides.items():
            if k in ("public_paths", "public_get_paths", "admin_paths", "supervisor_write_paths", "account_paths",
                     "any_role_paths", "user_get_paths"):
                v = list(getattr(cfg, k)) + list(v)       # code defaults extend env
            elif k == "custom_auth_routes":
                v = set(v or ())
            setattr(cfg, k, v)
        if not cfg.sso_secret:
            cfg.sso_secret = cfg.session_secret
        cfg.login_mode = (cfg.login_mode or "casdoor").strip().lower()
        if cfg.login_mode not in ("casdoor", "feishu_otp"):
            raise ValueError(f"MHERO_AUTH_LOGIN_MODE must be casdoor|feishu_otp, got {cfg.login_mode!r}")
        cfg.mode = cfg.mode.lower()
        if cfg.mode not in ("on", "off", "audit"):
            raise ValueError(f"MHERO_AUTH must be on|audit|off, got {cfg.mode!r}")
        if not cfg.account_url:
            if cfg.login_mode == "feishu_otp":
                cfg.account_url = (cfg.hub_url.rstrip("/") if cfg.hub_url else f"https://{GATEWAY_HOST}") + "/account"
            else:
                cfg.account_url = (cfg.issuer or "https://sso-m-hero.41box.com") + "/account"
        if not cfg.cookie_name:
            cfg.cookie_name = "mh_" + app_name.replace("-", "_")
        if cfg.cookie_secure is None:
            cfg.cookie_secure = cfg.base_url.startswith("https://")
        return cfg

    def validate(self):
        if self.mode == "off":
            return
        if self.login_mode == "feishu_otp":
            sec = self.sso_secret or self.session_secret
            if not sec:
                raise RuntimeError(f"mhero_auth[{self.app_name}] login_mode=feishu_otp requires MHERO_AUTH_SSO_SECRET or MHERO_AUTH_SESSION_SECRET")
            if len(sec) < 32:
                raise RuntimeError("MHERO_AUTH_SSO_SECRET / MHERO_AUTH_SESSION_SECRET must be >= 32 chars")
            return
        missing = [n for n in ("issuer", "client_id", "client_secret", "base_url", "session_secret") if not getattr(self, n)]
        if missing:
            raise RuntimeError(f"mhero_auth[{self.app_name}] mode={self.mode} but missing config: {', '.join(missing)} "
                               f"(set MHERO_AUTH=off to run without login)")
        if len(self.session_secret) < 32:
            raise RuntimeError("MHERO_AUTH_SESSION_SECRET must be >= 32 chars")


# --------------------------------------------------------------------------- data
@dataclass
class Request:
    method: str
    path: str
    headers: dict[str, str]          # lower-cased keys
    cookies: dict[str, str]
    query: dict[str, str]
    remote_addr: str = ""

    def h(self, k: str) -> str:
        return self.headers.get(k.lower(), "")


@dataclass
class Session:
    sub: str
    name: str
    display: str
    email: str
    role: str                  # EFFECTIVE role in this app: admin|readonly_admin|supervisor|store|user
    exp: float
    rv: float = 0.0            # revalidate-after (epoch); page loads after this go through Casdoor silently
    via: str = "session"       # session | service-token | loopback | auth-off
    apps: tuple = ()           # systems this account may enter — from policy template / custom_apps or ID token
    ga: bool = False           # global admin (mhero-admin): may enter every system
    iat: float = 0.0           # session issue time (for force-logout via the revoke file)
    has_apps: bool = True      # False for cookies minted before app roles existed -> re-login when REQUIRE_APP is on
    gr: bool = False           # global read-only admin (mhero-readonly-admin): may enter (read) every system
    global_role: str = ""      # role from the ID token (before the per-system override)
    regions: tuple[str, ...] = ()      # 督导所辖售后区域（标准化名称，如 ("华东区",)）
    store_codes: tuple[str, ...] = ()  # 门店角色绑定的标准门店编码（大写）
    store_names: tuple[str, ...] = ()  # 门店角色绑定的标准门店名称
    need_password_setup: bool = False  # 首次注册/重置后强制完成密码设置，未完成前全站拦截至 /_auth/set-password

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def is_readonly_admin(self) -> bool:
        return self.role == "readonly_admin"

    @property
    def is_supervisor(self) -> bool:
        return self.role == "supervisor"

    @property
    def is_store(self) -> bool:
        return self.role == "store"

    @property
    def is_user(self) -> bool:
        return self.role == "user"

    @property
    def can_write(self) -> bool:
        return self.role in ("admin", "supervisor")

    @property
    def can_write_global(self) -> bool:
        return self.role == "admin"

    @property
    def can_view_config(self) -> bool:
        return self.role in ("admin", "readonly_admin")

    @property
    def can_view_details(self) -> bool:
        return self.role in ("admin", "readonly_admin", "supervisor", "store")

    def can_write_region(self, region: str | None) -> bool:
        if self.role == "admin":
            return True
        if self.role == "supervisor":
            norm = _policy.normalize_region(region)
            if not norm:
                return False
            return norm in {_policy.normalize_region(r) for r in self.regions}
        return False

    def can_write_store(self, store_code_or_name: str | None) -> bool:
        if self.role == "admin":
            return True
        if self.role == "supervisor":
            raw = str(store_code_or_name or "").strip()
            if not raw:
                return False
            try:
                from . import store_groups

                hit = store_groups.resolve_store(raw)
                if hit and hit.get("region"):
                    return self.can_write_region(hit["region"])
                detail = store_groups.lookup_store_detail(raw)
                if detail and detail.get("found") and detail.get("region"):
                    return self.can_write_region(detail["region"])
            except Exception:  # noqa: BLE001
                return False
            return False
        return False

    def can_read_store(self, store_code: str | None) -> bool:
        if self.role in ("admin", "readonly_admin", "supervisor"):
            return True
        if self.role == "store":
            raw = str(store_code or "").strip()
            if not raw or not self.store_codes:
                return False
            allowed = {str(c).strip().upper() for c in self.store_codes if str(c).strip()}
            code_u = raw.upper()
            if code_u in allowed:
                return True
            try:
                from . import store_groups

                hit = store_groups.resolve_store(raw)
                if hit and str(hit.get("code") or "").strip().upper() in allowed:
                    return True
            except Exception:  # noqa: BLE001
                pass
            return False
        return False

    can_access_store = can_read_store


@dataclass
class Decision:
    kind: str                  # allow | redirect | deny
    status: int = 200
    location: str = ""
    body: str = ""
    json_body: dict | None = None
    set_cookies: list[str] = field(default_factory=list)   # raw Set-Cookie header values
    session: Session | None = None
    headers: dict[str, str] = field(default_factory=dict)
    audit_would_block: bool = False
    html: str = ""             # optional HTML body for browser (non-JSON) denials; status/body unchanged


# --------------------------------------------------------------------------- authenticator
class Authenticator:
    def __init__(self, cfg: AuthConfig):
        cfg.validate()
        self.cfg = cfg
        self._jwks: dict[str, Any] = {"at": 0.0, "keys": {}}
        self._disc: dict[str, Any] = {}
        if cfg.mode != "off":
            log.warning("mhero_auth[%s] mode=%s issuer=%s", cfg.app_name, cfg.mode, cfg.issuer)

    # -- switches
    def effective_mode(self) -> str:
        if self.cfg.mode == "off":
            return "off"
        if self.cfg.off_file and os.path.exists(self.cfg.off_file):
            return "off"
        return self.cfg.mode

    # -- cookies
    def _sign(self, payload: dict) -> str:
        body = _b64e(json.dumps(payload, separators=(",", ":")).encode())
        mac = hmac.new(self.cfg.session_secret.encode(), (self.cfg.cookie_name + "." + body).encode(), hashlib.sha256).digest()
        return body + "." + _b64e(mac)

    def _unsign(self, token: str) -> dict | None:
        try:
            body, mac = token.rsplit(".", 1)
            exp = hmac.new(self.cfg.session_secret.encode(), (self.cfg.cookie_name + "." + body).encode(), hashlib.sha256).digest()
            if not hmac.compare_digest(_b64e(exp), mac):
                return None
            return json.loads(_b64d(body))
        except Exception:
            return None

    def _cookie(self, name: str, value: str, max_age: int, path: str = "/") -> str:
        parts = [f"{name}={value}", f"Path={path}", f"Max-Age={max_age}", "HttpOnly", "SameSite=Lax"]
        if self.cfg.cookie_secure:
            parts.append("Secure")
        if self.cfg.cookie_domain:
            parts.append(f"Domain={self.cfg.cookie_domain}")
        return "; ".join(parts)

    def _clear(self, name: str, path: str = "/") -> str:
        # Path must match the cookie that was set; mh_*_st uses Path=/_auth.
        return self._cookie(name, "", 0, path)

    def session_from(self, req: Request) -> Session | None:
        now = self.cfg.clock()
        d: dict[str, Any] | None = None
        tok = req.cookies.get(self.cfg.cookie_name)
        if tok:
            cand = self._unsign(tok)
            if cand and cand.get("app") == self.cfg.app_name and float(cand.get("exp") or 0) > now:
                d = cand
        if d is None:
            sso_tok = req.cookies.get(self.cfg.sso_cookie_name)
            sso_sec = self.cfg.sso_secret or self.cfg.session_secret
            if sso_tok and sso_sec:
                d = verify_sso_token(sso_sec, sso_tok, now=now)
        if not d:
            return None
        g_role = d.get("role") if d.get("role") in ROLE_LEVEL else "user"
        ga = bool(d.get("ga")) or g_role == "admin"
        gr = bool(d.get("gr")) or g_role == "readonly_admin"
        s = Session(
            str(d.get("sub") or d.get("name") or ""),
            str(d.get("name") or ""),
            str(d.get("dn") or d.get("name") or ""),
            str(d.get("em") or ""),
            g_role,
            float(d.get("exp") or 0),
            float(d.get("rv") or 0.0),
            apps=tuple(d.get("ap") or ()),
            ga=ga,
            iat=float(d.get("iat") or 0),
            has_apps="ap" in d,
            gr=gr,
            global_role=g_role,
            need_password_setup=bool(d.get("npw")),
        )
        if not s.name or self.is_revoked(s):
            return None
        p_file = self.cfg.effective_policy_file
        has_pol = _policy.policy_file_exists(p_file)
        if has_pol:
            binding = _policy.get_account_binding(s.name, p_file)
            pol_role = binding.get("global_role") or ""
            if pol_role in ROLE_LEVEL:
                g_role = pol_role
                s.global_role = g_role
                s.ga = (g_role == "admin")
                s.gr = (g_role == "readonly_admin")
            s.apps = _policy.resolve_effective_apps(
                s.name,
                g_role,
                global_admin=s.ga,
                global_readonly_admin=s.gr,
                token_apps=s.apps,
                path=p_file,
            )
            s.has_apps = True
        else:
            binding = {"regions": [], "store_codes": [], "use_template_apps": True, "custom_apps": [], "global_role": ""}
        s.role = effective_role(g_role, s.name, self.cfg.app_id, global_admin=s.ga, path=self.cfg.overrides_file)
        ro_apps = set(binding.get("readonly_apps") or ())
        if not s.ga and self.cfg.app_id in ro_apps:
            if s.role in ("admin", "supervisor"):
                s.role = "readonly_admin"
            elif s.role == "user" and self.cfg.app_id == "district":
                s.role = "readonly_admin"
        if s.role == "supervisor" or g_role == "supervisor":
            s.regions = _policy.resolve_supervisor_regions(
                s.name,
                s.display,
                binding.get("regions") or None,
                path=p_file if has_pol else None,
            )
        if s.role == "store" or g_role == "store":
            codes = tuple(_policy.normalize_store_codes(binding.get("store_codes")))
            s.store_codes = codes
            s.store_names = _policy.resolve_store_names(codes) if codes else ()
        return s

    # -- force logout (revoke file written by the hub account page): session issued before the entry is void
    def _revocations(self) -> dict:
        f = self.cfg.revoke_file
        if not f:
            return {}
        try:
            st = os.stat(f)
        except OSError:
            return {}
        c = getattr(self, "_rev_cache", None)
        key = (st.st_mtime_ns, st.st_size, st.st_ino)
        if c and c[0] == key:
            return c[1]
        try:
            data = json.load(open(f, encoding="utf-8"))
            data = {str(k): float(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except Exception:
            log.error("mhero_auth: unreadable revoke file %s", f)
            data = {}
        self._rev_cache = (key, data)
        return data

    def is_revoked(self, s: Session) -> bool:
        rev = self._revocations()
        if not rev:
            return False
        return s.iat < max(rev.get(s.name, 0.0), rev.get("*", 0.0))

    # -- per-system access
    def has_access(self, s: Session) -> bool:
        if s.via != "session":
            return True            # service tokens / loopback are not accounts
        if s.ga:
            return True            # global super admin: every system
        if _policy.policy_file_exists(self.cfg.effective_policy_file):
            if self.cfg.app_id == "hub":
                return True        # 黄页始终允许已登录账号进入查看自己有权限的系统卡片
            return self.cfg.app_id in s.apps
        if s.gr:
            return True            # legacy mode without policy file: global read-only admin enters every system
        if self.cfg.app_id == "hub":
            return bool(s.apps)     # the 黄页 is the entry point: any account with at least one system may open it (it only lists their own cards)
        return self.cfg.app_id in s.apps

    # -- policy helpers
    def _match(self, path: str, pats: list[str]) -> bool:
        return any(fnmatch.fnmatchcase(path, p) for p in pats)

    def is_public(self, req: Request) -> bool:
        if req.path.startswith(AUTH_PREFIX + "/"):
            return True
        if self._match(req.path, self.cfg.public_paths):
            return True
        return req.method in ("GET", "HEAD") and self._match(req.path, self.cfg.public_get_paths)

    def required_role(self, req: Request) -> str:
        """Kept for callers/tests: the minimum role for supervisor/admin style checks (see allowed() for the full rules)."""
        if self._match(req.path, self.cfg.account_paths):
            return "admin"
        if self._match(req.path, self.cfg.admin_paths):
            return "admin"
        if req.method in SAFE_METHODS:
            return self.cfg.read_role
        if self._match(req.path, self.cfg.supervisor_write_paths):
            return "supervisor"
        return self.cfg.write_role

    def allowed(self, req: Request, s: Session) -> tuple[bool, str]:
        """-> (allowed, what is needed). Five roles; readonly_admin/store/user never write; admin_paths only admin & readonly_admin(GET)."""
        role, path, safe = s.role, req.path, req.method in SAFE_METHODS
        if self._match(path, self.cfg.account_paths):
            return (role == "admin" and s.ga), "global_admin"
        if self._match(path, self.cfg.admin_paths):
            return (role == "admin" or (safe and role == "readonly_admin")), "admin"
        if self._match(path, self.cfg.any_role_paths):
            return True, ""
        if safe:
            if role in ("admin", "readonly_admin"):
                return True, ""
            if role == "supervisor" and ROLE_LEVEL.get(self.cfg.read_role, ROLE_LEVEL["supervisor"]) <= ROLE_LEVEL["supervisor"]:
                return True, ""
            if role == "store" and self.cfg.read_role != "admin":
                return True, ""
            if role == "user" and (self.cfg.read_role == "user" or self._match(path, self.cfg.user_get_paths)):
                return True, ""
            return False, ("supervisor" if role == "user" else self.cfg.read_role)
        if role in ("readonly_admin", "store", "user"):
            return False, "admin"
        if self._match(path, self.cfg.supervisor_write_paths):
            return role in ("admin", "supervisor"), "supervisor"
        return (role == "admin" or (self.cfg.write_role == "supervisor" and role == "supervisor")), "admin"

    @staticmethod
    def wants_json(req: Request) -> bool:
        return (req.path.startswith("/api/") or "application/json" in req.h("accept")
                or req.h("x-requested-with").lower() == "xmlhttprequest") and "text/html" not in req.h("accept").split(",")[0]

    def _service_token(self, req: Request) -> Session | None:
        if not self.cfg.service_tokens:
            return None
        auth = req.h("authorization")
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else req.h("x-mhero-token")
        if not tok:
            return None
        found = None
        for known, ident in self.cfg.service_tokens.items():   # constant-time over all entries
            if hmac.compare_digest(known.encode(), tok.encode()):
                found = ident
        if not found:
            return None
        return Session("svc:" + found[0], found[0], found[0], "", found[1], self.cfg.clock() + 60, via="service-token")

    def _loopback_ok(self, req: Request) -> bool:
        if not self.cfg.trust_loopback or req.remote_addr not in ("127.0.0.1", "::1"):
            return False
        # cloudflared also connects from loopback: anything that went through a proxy carries these.
        proxied = any(req.h(k) for k in ("cf-connecting-ip", "cf-ray", "x-forwarded-for", "x-forwarded-host",
                                          "x-real-ip", "forwarded", "cf-visitor", "cf-ipcountry"))
        return not proxied

    # -- main entry
    def authorize(self, req: Request) -> Decision:
        mode = self.effective_mode()
        if mode == "off":
            return Decision("allow", session=Session("anon", "anonymous", "anonymous", "", "admin", 0, via="auth-off"))
        if req.path.startswith(AUTH_PREFIX + "/"):
            route = req.path[len(AUTH_PREFIX):]
            if self.cfg.login_mode == "feishu_otp" and route in self.cfg.custom_auth_routes:
                return Decision("allow", session=self.session_from(req))
            return self.handle_auth_route(req)
        d = self._decide(req)
        if mode == "audit" and d.kind != "allow":
            log.warning("mhero_auth[%s] AUDIT would %s %s %s", self.cfg.app_name, d.kind, req.method, req.path)
            return Decision("allow", audit_would_block=True)
        return d

    def _decide(self, req: Request) -> Decision:
        if self.is_public(req):
            return Decision("allow")
        s = self._service_token(req)
        if s:
            return self._check_role(req, s)
        if self._loopback_ok(req):
            return Decision("allow", session=Session("loopback", "loopback", "loopback", "", "supervisor", 0, via="loopback"))
        s = self.session_from(req)
        has_pol = _policy.policy_file_exists(self.cfg.effective_policy_file)
        if s and self.cfg.require_app and not s.has_apps and not has_pol:
            s = None        # old cookie without app info: send through login once (silent SSO) so it is re-minted
        if not s:
            # Never start OAuth for browser chrome probes — that overwrites mh_*_st mid-login.
            if req.method in ("GET", "HEAD") and req.path in BROWSER_PROBE_PATHS:
                return Decision("deny", 404, body="not found")
            if self.wants_json(req):
                return Decision("deny", 401, json_body={"error": "unauthorized", "login": self.public_base(req) + AUTH_PREFIX + "/login"})
            nxt = req.path + (("?" + urllib.parse.urlencode(req.query)) if req.query else "")
            return Decision("redirect", 302, location=f"{AUTH_PREFIX}/login?next={urllib.parse.quote(nxt, safe='')}")
        # 全站强制拦截首次注册/管理员重置后尚未设置密码的新用户（除 /_auth/*、public_paths、/ds/*、/favicon.ico）
        if s.via == "session" and s.need_password_setup and not (
            req.path.startswith("/ds/") or req.path == "/favicon.ico" or req.path in BROWSER_PROBE_PATHS
        ):
            nxt = req.path + (("?" + urllib.parse.urlencode(req.query)) if req.query else "")
            if self._request_host(req) == GATEWAY_HOST:
                pfx = GATEWAY_PREFIX.get(self.cfg.app_name, "")
                full_next = (pfx + (nxt if nxt.startswith("/") else "/" + nxt)) if (pfx and not nxt.startswith(pfx + "/") and nxt != pfx) else nxt
                target = f"https://{GATEWAY_HOST}{AUTH_PREFIX}/set-password?next={urllib.parse.quote(full_next, safe='')}"
            elif self.cfg.app_id == "hub" and not self.cfg.hub_url:
                target = f"{AUTH_PREFIX}/set-password?next={urllib.parse.quote(nxt, safe='')}"
            else:
                full_url = ((self.public_base(req) or "").rstrip("/") + nxt) if self.cfg.app_id != "hub" else nxt
                target = f"{self._hub_origin(req)}{AUTH_PREFIX}/set-password?next={urllib.parse.quote(full_url, safe='')}"
            if self.wants_json(req):
                return Decision(
                    "deny",
                    403,
                    session=s,
                    json_body={"error": "password_setup_required", "message": "请先完成登录密码设置", "redirect": target},
                    body="403 请先完成登录密码设置",
                )
            return Decision("redirect", 302, location=target, session=s)
        if self.cfg.login_mode != "feishu_otp" and s.rv and s.rv <= self.cfg.clock() and req.method == "GET" and not self.wants_json(req) \
                and "text/html" in req.h("accept"):
            # time to re-check with Casdoor (silent when the SSO session is alive): picks up role changes / disabled users
            nxt = req.path + (("?" + urllib.parse.urlencode(req.query)) if req.query else "")
            return Decision("redirect", 302, location=f"{AUTH_PREFIX}/login?next={urllib.parse.quote(nxt, safe='')}")
        if req.method not in SAFE_METHODS and not self._same_origin(req):
            return Decision("deny", 403, json_body={"error": "cross-site request blocked"}, body="cross-site request blocked")
        if (self.cfg.require_app or has_pol) and not self.has_access(s) and not self._match(req.path, self.cfg.app_exempt_paths):
            return self._no_app(s)
        return self._check_role(req, s)

    def _no_app(self, s: Session | None = None, name: str = "") -> Decision:
        from .forbidden import DEFAULT_HUB_URL, render_no_access
        label = APP_LABEL.get(self.cfg.app_id, self.cfg.app_id)
        hub = self.cfg.hub_url or DEFAULT_HUB_URL
        try:
            page = render_no_access((s.display or s.name) if s else name, label, hub, AUTH_PREFIX + "/logout")
        except Exception:       # never let the friendly page break the 403 itself
            log.exception("render_no_access failed")
            page = ""
        return Decision("deny", 403, session=s, body="403 你的账号没有开通本系统（%s）的访问权限，请联系管理员。" % label, html=page,
                        json_body={"error": "no access to this system", "system": self.cfg.app_id, "hub_url": hub})

    def _check_role(self, req: Request, s: Session) -> Decision:
        if s.role not in ROLE_LEVEL:
            s.role = "user"
        ok, need = self.allowed(req, s)
        if not ok:
            from .roles import ROLE_LABEL
            lab = {"global_admin": "超级管理员（全局）", **ROLE_LABEL}
            msg = ("你的账号是「用户」，只能查看汇总页面" if s.role == "user" else
                   "只读管理员只能查看，不能修改" if s.role == "readonly_admin" and req.method not in SAFE_METHODS else
                   "门店角色只能查看本店数据，不能修改" if s.role == "store" and req.method not in SAFE_METHODS else
                   f"需要 {lab.get(need, need)}，当前角色 {ROLE_LABEL.get(s.role, s.role)}")
            return Decision("deny", 403, json_body={"error": "forbidden", "need": need, "have": s.role},
                            body=f"403 权限不足：{msg}", session=s)
        return Decision("allow", session=s)


    def _request_host(self, req: Request) -> str:
        raw = (req.h("x-forwarded-host") or req.h("host") or "").split(",")[0].strip()
        return raw.split("/")[0].split(":")[0].lower()

    def _request_prefix(self, req: Request) -> str:
        raw = (req.h("x-forwarded-prefix") or "").strip()
        if raw.endswith("/") and raw != "/":
            raw = raw[:-1]
        if not raw or raw == "/":
            return ""
        if not raw.startswith("/") or raw.startswith("//") or "\\" in raw or ".." in raw or ":" in raw:
            return ""
        return raw

    def public_base(self, req: Request) -> str:
        """Public URL of this app for the current request (legacy host or unified gateway)."""
        host = self._request_host(req)
        if host == GATEWAY_HOST:
            expected = GATEWAY_PREFIX.get(self.cfg.app_name, "")
            pfx = self._request_prefix(req)
            if pfx != expected:
                pfx = expected
            return f"https://{GATEWAY_HOST}{pfx}"
        return (self.cfg.base_url or "").rstrip("/")

    def sso_front(self, req: Request) -> str:
        """Browser-facing Casdoor origin. Token issuer remains cfg.issuer."""
        if self._request_host(req) == GATEWAY_HOST:
            return f"https://{GATEWAY_HOST}/sso"
        return self.cfg.issuer

    def _allowed_origins(self) -> set[str]:
        out = {f"https://{GATEWAY_HOST}"}
        for u in (self.cfg.base_url, self.cfg.hub_url, self.cfg.issuer):
            if not u:
                continue
            p = urllib.parse.urlparse(u if "://" in u else "https://" + u)
            if p.scheme and p.netloc:
                out.add(f"{p.scheme}://{p.netloc}")
        return out

    def _same_origin(self, req: Request) -> bool:
        sfs = req.h("sec-fetch-site")
        if sfs and sfs not in ("same-origin", "none"):
            return False
        origin = req.h("origin")
        return not origin or origin.rstrip("/") in self._allowed_origins()

    # -- OIDC plumbing
    def _issuer_back(self) -> str:
        return self.cfg.internal_issuer or self.cfg.issuer

    def _http(self, url: str, data: dict | None = None, headers: dict | None = None) -> dict:
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        r = urllib.request.Request(url, data=body, headers=headers or {})
        with urllib.request.urlopen(r, timeout=self.cfg.http_timeout) as resp:
            return json.loads(resp.read().decode())

    def jwks(self, force: bool = False) -> dict:
        if force or not self._jwks["keys"] or self.cfg.clock() - self._jwks["at"] > 3600:
            doc = self._http(self._issuer_back() + "/.well-known/jwks")
            self._jwks = {"at": self.cfg.clock(), "keys": {k.get("kid"): k for k in doc.get("keys", [])}}
        return self._jwks["keys"]

    def verify_id_token(self, token: str, nonce: str) -> dict:
        h, p, sig = token.split(".")
        header = json.loads(_b64d(h))
        claims = json.loads(_b64d(p))
        if header.get("alg") != "RS256":
            raise ValueError("unexpected alg")
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        keys = self.jwks()
        jwk = keys.get(header.get("kid")) or self.jwks(force=True).get(header.get("kid"))
        if not jwk:
            raise ValueError("unknown signing key")
        pub = rsa.RSAPublicNumbers(int.from_bytes(_b64d(jwk["e"]), "big"), int.from_bytes(_b64d(jwk["n"]), "big")).public_key()
        pub.verify(_b64d(sig), f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())   # raises on bad sig
        now = self.cfg.clock()
        if claims.get("iss") != self.cfg.issuer:
            raise ValueError("bad iss")
        aud = claims.get("aud")
        if self.cfg.client_id not in (aud if isinstance(aud, list) else [aud]):
            raise ValueError("bad aud")
        if claims.get("exp", 0) <= now - 30 or claims.get("nbf", 0) > now + 30:
            raise ValueError("expired / not yet valid")
        if nonce and claims.get("nonce") != nonce:
            raise ValueError("bad nonce")
        return claims

    def role_from_claims(self, claims: dict) -> str | None:
        """Global role from the ID token: admin | readonly_admin | supervisor | user. None = not a usable account."""
        if self.cfg.org and claims.get("owner") != self.cfg.org:
            return None
        if claims.get("isForbidden") or claims.get("isDeleted"):
            return None
        names = []
        for r in claims.get("roles") or []:
            names.append(r.get("name") if isinstance(r, dict) else str(r))
        best = 0
        pfx, app = self.cfg.role_prefix, self.cfg.app_name
        for n in names:
            for scope in (pfx, f"{pfx}{app}-"):          # global (mhero-admin) or legacy per-app Casdoor role (mhero-hub-supervisor)
                lvl = SUFFIX_LEVEL.get(n[len(scope):]) if n.startswith(scope) else None
                if lvl:
                    best = max(best, ROLE_LEVEL[lvl])
        return {v: k for k, v in ROLE_LEVEL.items()}.get(best, "user")

    def apps_from_claims(self, claims: dict) -> tuple[tuple, bool]:
        """-> (systems the account may enter, is_global_admin). Names: mhero-app-<id>; a per-system role of THIS app
        (mhero-<app>-admin|supervisor) also counts as access to this app; global admin enters everything."""
        names = []
        for r in claims.get("roles") or []:
            names.append(r.get("name") if isinstance(r, dict) else str(r))
        pfx = self.cfg.role_prefix
        apps = {n[len(pfx) + len(APP_ROLE_PREFIX):] for n in names if n.startswith(pfx + APP_ROLE_PREFIX)}
        apps = {a for a in apps if a in APP_IDS}
        ga = (pfx + "admin") in names
        for suffix in LEVEL_ROLE_SUFFIX.values():
            if f"{pfx}{self.cfg.app_name}-{suffix}" in names:
                apps.add(self.cfg.app_id)
        return tuple(sorted(apps)), ga

    def _safe_next(self, nxt: str) -> str:
        if (not nxt or not nxt.startswith("/") or nxt.startswith("//") or "\\" in nxt
                or nxt.startswith(AUTH_PREFIX) or nxt.split("?", 1)[0] in BROWSER_PROBE_PATHS):
            return "/"
        return nxt

    # -- /_auth/* routes
    def handle_auth_route(self, req: Request) -> Decision:
        route = req.path[len(AUTH_PREFIX):]
        if route == "/login":
            return self._login(req)
        if route == "/callback":
            return self._callback(req)
        if route == "/logout":
            return self._logout(req)
        if route == "/me":
            s = self.session_from(req)
            if not s:
                return Decision("deny", 401, json_body={"authenticated": False})
            return Decision("allow", status=200, json_body={
                "authenticated": True,
                "name": s.name,
                "display": s.display,
                "email": s.email,
                "role": s.role,
                "global_role": s.global_role,
                "exp": s.exp,
                "apps": list(s.apps),
                "global_admin": s.ga,
                "global_readonly_admin": s.gr,
                "regions": list(s.regions),
                "store_codes": list(s.store_codes),
                "store_names": list(s.store_names),
                "can_write": s.can_write,
                "can_write_global": s.can_write_global,
                "can_view_config": s.can_view_config,
                "can_view_details": s.can_view_details,
                "need_password_setup": s.need_password_setup,
            }, session=s)
        return Decision("deny", 404, body="not found", json_body={"error": "not found"})

    def _hub_origin(self, req: Request) -> str:
        if self._request_host(req) == GATEWAY_HOST:
            return f"https://{GATEWAY_HOST}"
        if self.cfg.hub_url:
            return self.cfg.hub_url.rstrip("/")
        return f"https://{GATEWAY_HOST}"

    def _login(self, req: Request) -> Decision:
        nxt = self._safe_next(req.query.get("next", "/"))
        if self.cfg.login_mode == "feishu_otp":
            if self._request_host(req) == GATEWAY_HOST:
                pfx = GATEWAY_PREFIX.get(self.cfg.app_name, "")
                if pfx and not nxt.startswith(pfx + "/") and nxt != pfx:
                    full_next = pfx + (nxt if nxt.startswith("/") else "/" + nxt)
                else:
                    full_next = nxt
                return Decision("redirect", 302, location=f"https://{GATEWAY_HOST}{AUTH_PREFIX}/login?next={urllib.parse.quote(full_next, safe='')}")
            full_url = (self.public_base(req) or "").rstrip("/") + nxt
            return Decision(
                "redirect",
                302,
                location=f"{self._hub_origin(req)}{AUTH_PREFIX}/login?next={urllib.parse.quote(full_url, safe='')}",
            )
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        ck = self._sign({"app": self.cfg.app_name, "st": state, "n": nonce, "next": nxt, "exp": self.cfg.clock() + 600})
        q = urllib.parse.urlencode({"client_id": self.cfg.client_id, "response_type": "code", "scope": "openid profile email",
                                    "redirect_uri": self.public_base(req) + AUTH_PREFIX + "/callback", "state": state, "nonce": nonce})
        return Decision("redirect", 302, location=f"{self.sso_front(req)}/login/oauth/authorize?{q}",
                        set_cookies=[self._cookie(self.cfg.cookie_name + "_st", ck, 600, AUTH_PREFIX)])

    def _fail(self, status: int, msg: str, *, html: str = "") -> Decision:
        return Decision("deny", status, body=msg, json_body={"error": msg}, html=html,
                        set_cookies=[])

    def _fail_login_state(self) -> Decision:
        """State cookie missing/expired/mismatched. Do not clear mh_*_st (another tab may hold a fresh login)."""
        msg = "invalid or expired login state, please retry"
        login = AUTH_PREFIX + "/login?next=/"
        html = (
            "<!doctype html><meta charset=utf-8><meta name='viewport' content='width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover'><title>登录已失效</title>"
            "<body style='font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;line-height:1.6'>"
            "<h1 style='font-size:1.25rem'>登录状态已失效</h1>"
            "<p>可能是登录页停留时间过长，或同时打开了多个登录页面。"
            "请点击下方链接重新登录，无需刷新当前页面。</p>"
            f"<p><a href='{login}'>重新登录</a></p>"
            "<script>(function(){if(window.__dsZoomGuard)return;window.__dsZoomGuard=1;var l=0;"
            "function p(e){if(e.cancelable)e.preventDefault()}"
            "document.addEventListener('gesturestart',p,{passive:false});"
            "document.addEventListener('gesturechange',p,{passive:false});"
            "document.addEventListener('touchend',function(e){var t=e.target;"
            "if(t&&t.closest&&t.closest('input,select,textarea,label,[contenteditable]'))return;"
            "var n=Date.now();if(l&&n-l<300){if(e.cancelable)e.preventDefault();l=0;return}l=n},{passive:false})})();</script></body>"
        )
        return self._fail(400, msg, html=html)

    def _callback_ticket(self, req: Request, ticket: str) -> Decision:
        """Consume a short-lived cross-domain SSO ticket minted by Hub and issue local app session cookie."""
        sso_sec = self.cfg.sso_secret or self.cfg.session_secret
        data = verify_sso_ticket(sso_sec, ticket, now=self.cfg.clock())
        if not data or not data.get("name"):
            return self._fail(401, "登录凭证已过期或无效，请重新登录")
        name = str(data.get("name") or "")
        dn = str(data.get("dn") or name)
        em = str(data.get("em") or "")
        role = str(data.get("role") or "user")
        if role not in ROLE_LEVEL:
            role = "user"
        ga = bool(data.get("ga")) or role == "admin"
        gr = bool(data.get("gr")) or role == "readonly_admin"
        apps = tuple(data.get("ap") or ())
        nxt = self._safe_next(str(data.get("next") or req.query.get("next") or "/"))
        nxt_path = urllib.parse.urlsplit(nxt).path
        p_file = self.cfg.effective_policy_file
        has_pol = _policy.policy_file_exists(p_file)
        if has_pol:
            binding = _policy.get_account_binding(name, p_file)
            if binding.get("global_role") in ROLE_LEVEL:
                role = binding["global_role"]
                ga = (role == "admin")
                gr = (role == "readonly_admin")
            eff_apps = _policy.resolve_effective_apps(
                name, role, global_admin=ga, global_readonly_admin=gr, token_apps=apps, path=p_file
            )
        else:
            eff_apps = apps
        can_enter = (
            ga
            or (self.cfg.app_id == "hub" and (has_pol or bool(eff_apps)))
            or (not has_pol and gr)
            or (self.cfg.app_id in eff_apps)
            or self._match(nxt_path, self.cfg.app_exempt_paths)
        )
        if (self.cfg.require_app or has_pol) and not can_enter:
            return self._no_app(name=dn)
        now = self.cfg.clock()
        life = int(self.cfg.session_hours * 3600)
        ck = self._sign({
            "app": self.cfg.app_name,
            "sub": str(data.get("sub") or name),
            "name": name,
            "dn": dn,
            "em": em,
            "role": role,
            "exp": now + life,
            "rv": 0.0,
            "ap": list(eff_apps),
            "ga": ga,
            "gr": gr,
            "iat": now,
            "npw": bool(data.get("npw")),
        })
        return Decision("redirect", 302, location=nxt, set_cookies=[self._cookie(self.cfg.cookie_name, ck, life)])

    def _callback(self, req: Request) -> Decision:
        if req.query.get("ticket"):
            return self._callback_ticket(req, req.query["ticket"])
        if not req.query.get("code") and not req.query.get("error") and not req.query.get("state"):
            return Decision("redirect", 302, location="/")      # coming back from the Casdoor logout (post_logout_redirect_uri = this URL)
        st = self._unsign(req.cookies.get(self.cfg.cookie_name + "_st", "") or "")
        if req.query.get("error"):
            return self._fail(403, "login failed: " + req.query.get("error", "")[:80])
        if (not st or st.get("app") != self.cfg.app_name or st["exp"] <= self.cfg.clock()
                or not hmac.compare_digest(st["st"], req.query.get("state", ""))):
            log.warning(
                "mhero_auth[%s] login state rejected: missing=%s app_ok=%s expired=%s state_ok=%s",
                self.cfg.app_name,
                not st,
                bool(st) and st.get("app") == self.cfg.app_name,
                bool(st) and st.get("exp", 0) <= self.cfg.clock(),
                bool(st) and hmac.compare_digest(str(st.get("st", "")), req.query.get("state", "")),
            )
            return self._fail_login_state()
        code = req.query.get("code")
        if not code:
            return self._fail(400, "missing code")
        try:
            tok = self._http(self._issuer_back() + "/api/login/oauth/access_token", {
                "grant_type": "authorization_code", "client_id": self.cfg.client_id, "client_secret": self.cfg.client_secret,
                "code": code, "redirect_uri": self.public_base(req) + AUTH_PREFIX + "/callback"})
            claims = self.verify_id_token(tok["id_token"], st["n"])
        except Exception as exc:                     # network, signature, claims
            log.warning("mhero_auth[%s] login rejected: %s: %s", self.cfg.app_name, type(exc).__name__, exc)
            return self._fail(401, "login verification failed")
        role = self.role_from_claims(claims)
        if not role:
            log.warning("mhero_auth[%s] user %s has no role for this app", self.cfg.app_name, claims.get("name"))
            d = self._no_app(name=claims.get("displayName") or claims.get("name") or "")
            d.body = "403 你的账号没有访问本系统的权限，请联系管理员。"
            d.json_body = {**(d.json_body or {}), "error": "no role for this app"}
            d.set_cookies = [self._clear(self.cfg.cookie_name + "_st", AUTH_PREFIX)]
            return d
        apps, ga = self.apps_from_claims(claims)
        gr = (self.cfg.role_prefix + LEVEL_ROLE_SUFFIX["readonly_admin"]) in {
            (r.get("name") if isinstance(r, dict) else str(r)) for r in claims.get("roles") or []}
        nxt_path = urllib.parse.urlsplit(self._safe_next(st.get("next", "/"))).path
        p_file = self.cfg.effective_policy_file
        has_pol = _policy.policy_file_exists(p_file)
        eff_apps = (
            _policy.resolve_effective_apps(
                claims.get("name", ""),
                role,
                global_admin=ga,
                global_readonly_admin=gr,
                token_apps=apps,
                path=p_file,
            )
            if has_pol
            else apps
        )
        can_enter = (
            ga
            or (self.cfg.app_id == "hub" and (has_pol or bool(eff_apps)))
            or (not has_pol and gr)
            or (self.cfg.app_id in eff_apps)
            or self._match(nxt_path, self.cfg.app_exempt_paths)
        )
        if (self.cfg.require_app or has_pol) and not can_enter:
            log.warning("mhero_auth[%s] %suser %s has no access to %s", self.cfg.app_name,
                        "AUDIT would deny: " if self.effective_mode() == "audit" else "", claims.get("name"), self.cfg.app_id)
            if self.effective_mode() != "audit":
                d = self._no_app(name=claims.get("displayName") or claims.get("name") or "")
                d.set_cookies = [self._clear(self.cfg.cookie_name + "_st", AUTH_PREFIX)]
                return d
        life = min(self.cfg.session_hours * 3600, max(60, claims["exp"] - self.cfg.clock()))
        exp = self.cfg.clock() + life
        ck = self._sign({"app": self.cfg.app_name, "sub": claims.get("sub", ""), "name": claims.get("name", ""),
                         "dn": claims.get("displayName") or claims.get("name", ""), "em": claims.get("email", ""),
                         "role": role, "exp": exp, "rv": self.cfg.clock() + self.cfg.revalidate_hours * 3600,
                         "ap": list(apps), "ga": ga, "gr": gr, "iat": self.cfg.clock()})
        return Decision("redirect", 302, location=self._safe_next(st.get("next", "/")),
                        set_cookies=[self._cookie(self.cfg.cookie_name, ck, int(life)),
                                     self._clear(self.cfg.cookie_name + "_st", AUTH_PREFIX)])

    def _logout(self, req: Request) -> Decision:
        clear = [self._clear(self.cfg.cookie_name)]
        if self.cfg.login_mode == "feishu_otp":
            clear.append(clear_sso_cookie(secure=bool(self.cfg.cookie_secure), cookie_name=self.cfg.sso_cookie_name, domain=self.cfg.cookie_domain))
            if self.cfg.app_name != "hub":
                if self._request_host(req) == GATEWAY_HOST:
                    return Decision("redirect", 302, location=f"https://{GATEWAY_HOST}{AUTH_PREFIX}/logout", set_cookies=clear)
                return Decision("redirect", 302, location=f"{self._hub_origin(req)}{AUTH_PREFIX}/logout", set_cookies=clear)
            return Decision("redirect", 302, location=f"{AUTH_PREFIX}/login", set_cookies=clear)
        # end Casdoor SSO session as well, then come back to this app (which will ask for login again)
        loc = f"{self.sso_front(req)}/api/logout?" + urllib.parse.urlencode(
            {"post_logout_redirect_uri": self.public_base(req) + AUTH_PREFIX + "/callback", "client_id": self.cfg.client_id})
        return Decision("redirect", 302, location="/" if req.query.get("sso") == "0" else loc, set_cookies=clear)

"""Account-management policy on top of CasdoorAdmin: who may do what, last-admin / self-lockout guards, audit log,
force-logout (revoke file) and the two-step confirmation token used by the hub page.

Model: level = at most one of mhero-admin (超级管理员) / mhero-readonly-admin (只读管理员) / mhero-supervisor (督导);
none = 用户 (user). Systems = mhero-app-<id> roles. An account can enter system X iff it has mhero-app-X or is a global
super / read-only admin. Per-system role overrides (hub-managed JSON file, see roles.py) refine the role inside one system. Initial / reset passwords are ALWAYS typed by the
admin (never generated); every created / reset account must change its password at first login (Casdoor needUpdatePassword).
Nothing here ever logs a password.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

from .casdoor_admin import ROLE_ADMIN, ROLE_READONLY_ADMIN, ROLE_STORE, ROLE_SUPERVISOR, CasdoorAdmin
from .core import APP_IDS, APP_LABEL, APP_ROLE_PREFIX
from .otp import normalize_cn_mobile
from . import policy as _policy
from . import roles as _roles

LEVELS = dict(_roles.ROLE_LABEL)        # admin 超级管理员 / readonly_admin 只读管理员 / supervisor 督导 / store 门店 / user 用户
RESERVED = {"admin", "root", "built-in", "svc-accounts", "system", "anonymous"}   # never creatable / editable here
NAME_RE = re.compile(r"^(?:[a-z][a-z0-9._-]{2,31}|1[3-9]\d{9})$")   # lowercase-letter-led name, or an 11-digit mobile number
MIN_PASSWORD = 10


class AccountError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def check_password(name: str, pw: str) -> None:
    if len(pw) < MIN_PASSWORD or not (re.search(r"[a-z]", pw) and re.search(r"[A-Z]", pw) and re.search(r"\d", pw)):
        raise AccountError(f"密码至少 {MIN_PASSWORD} 位，且同时包含大写字母、小写字母和数字")
    if name and name.lower() in pw.lower():
        raise AccountError("密码不能包含用户名")


class AccountService:
    def __init__(self, client: CasdoorAdmin, *, audit_path: str = "", revoke_path: str = "", secret: str = "",
                 prefix: str = "mhero-", clock=time.time, overrides_path: str | None = None):
        self.c, self.audit_path, self.revoke_path, self.prefix, self.clock = client, audit_path, revoke_path, prefix, clock
        self.overrides_path = _roles.overrides_path() if overrides_path is None else overrides_path
        self.secret = (secret or os.urandom(32).hex()).encode()
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ naming
    @property
    def r_admin(self): return self.prefix + ROLE_ADMIN
    @property
    def r_sup(self): return self.prefix + ROLE_SUPERVISOR
    @property
    def r_ro(self): return self.prefix + ROLE_READONLY_ADMIN
    @property
    def r_store(self): return self.prefix + ROLE_STORE
    def r_app(self, a: str): return f"{self.prefix}{APP_ROLE_PREFIX}{a}"

    # ------------------------------------------------------------------ read
    def snapshot(self) -> list[dict]:
        roles = self.c.list_roles()
        members = {n: {u.split("/", 1)[-1] for u in (r.get("users") or [])} for n, r in roles.items()}
        out = []
        try:
            ov = _roles.load_overrides(self.overrides_path)
        except _roles.OverridesUnavailable:
            ov = {}                                   # 文件损坏：页面照常显示；各系统按「用户」处理，写入会被拒绝
        for u in self.c.list_users():
            n = u["name"]
            if n in RESERVED or u.get("isDeleted"):
                continue
            level = ("admin" if n in members.get(self.r_admin, ()) else "readonly_admin" if n in members.get(self.r_ro, ())
                     else "supervisor" if n in members.get(self.r_sup, ())
                     else "store" if n in members.get(self.r_store, ()) else "user")
            out.append({"name": n, "display": u.get("displayName") or n, "email": u.get("email") or "",
                        "phone": str(u.get("phone") or ""),
                        "disabled": bool(u.get("isForbidden")), "level": level, "need_update_password": bool(u.get("needUpdatePassword")),
                        "apps": [a for a in APP_IDS if n in members.get(self.r_app(a), ())], "last_login": u.get("lastSigninTime") or "",
                        "app_roles": dict(ov.get(n.lower(), {}))})
        return sorted(out, key=lambda x: (x["level"] != "admin", x["name"]))

    def find_by_phone(self, mobile: str) -> dict | None:
        """按 11 位中国大陆手机号查找 Casdoor 账号（同时兼容 name==phone 与 phone 字段匹配，优先活跃账号）。"""
        clean = normalize_cn_mobile(mobile)
        if not clean:
            return None
        roles = self.c.list_roles()
        members = {n: {u.split("/", 1)[-1] for u in (r.get("users") or [])} for n, r in roles.items()}
        best_deleted: dict | None = None
        for u in self.c.list_users():
            n = str(u.get("name") or "")
            if n in RESERVED:
                continue
            by_name = normalize_cn_mobile(n) == clean
            by_phone = normalize_cn_mobile(u.get("phone")) == clean
            if not (by_name or by_phone):
                continue
            level = (
                "admin" if n in members.get(self.r_admin, ())
                else "readonly_admin" if n in members.get(self.r_ro, ())
                else "supervisor" if n in members.get(self.r_sup, ())
                else "store" if n in members.get(self.r_store, ())
                else "user"
            )
            rec = {
                "name": n,
                "display": str(u.get("displayName") or n),
                "email": str(u.get("email") or ""),
                "phone": str(u.get("phone") or ""),
                "disabled": bool(u.get("isForbidden")),
                "deleted": bool(u.get("isDeleted")),
                "level": level,
                "need_update_password": bool(u.get("needUpdatePassword")),
                "apps": [a for a in APP_IDS if n in members.get(self.r_app(a), ())],
            }
            if not rec["deleted"]:
                return rec
            best_deleted = rec
        return best_deleted

    def register_or_load_feishu_user(
        self,
        mobile: str,
        feishu_name: str = "",
        *,
        policy_file: str = "",
    ) -> dict:
        """飞书验证码通过后匹配已有账号或首次自动注册为「用户（user）」。绝不重复建号，停用账号直接 403。"""
        clean = normalize_cn_mobile(mobile)
        if not clean:
            raise AccountError("请输入有效的 11 位手机号", 400)
        with self._lock:
            existing = self.find_by_phone(clean)
            if existing is not None:
                if existing.get("disabled") or existing.get("deleted"):
                    raise AccountError("该账号已被停用，请联系管理员", 403)
                # 无损回填已有账号缺失的 Casdoor phone 字段
                if not normalize_cn_mobile(existing.get("phone")) and hasattr(self.c, "update_user_contact"):
                    try:
                        self.c.update_user_contact(existing["name"], phone=clean, country_code="CN")
                        existing["phone"] = clean
                    except Exception:
                        pass
                p_file = policy_file or _policy.policy_path(overrides_file=self.overrides_path or None)
                if _policy.policy_file_exists(p_file):
                    eff_apps = list(
                        _policy.resolve_effective_apps(
                            existing["name"],
                            existing["level"],
                            global_admin=(existing["level"] == "admin"),
                            global_readonly_admin=(existing["level"] == "readonly_admin"),
                            token_apps=existing.get("apps") or (),
                            path=p_file,
                        )
                    )
                else:
                    eff_apps = list(existing.get("apps") or [])
                return {
                    **existing,
                    "apps": eff_apps,
                    "is_new_user": False,
                    "need_password_setup": bool(existing.get("need_update_password")),
                }

            # 首次登录的飞书用户：自动注册为「用户（user）」，强制首次设置登录密码
            raw_dn = str(feishu_name or "").strip()
            clean_dn = raw_dn if (raw_dn and not normalize_cn_mobile(raw_dn)) else "飞书用户"
            placeholder_pw = secrets.token_urlsafe(18) + "Aa1"
            self.c.add_user(
                clean,
                clean_dn,
                placeholder_pw,
                need_update_password=True,
                phone=clean,
                country_code="CN",
            )
            p_file = policy_file or _policy.policy_path(overrides_file=self.overrides_path or None)
            if _policy.policy_file_exists(p_file):
                tpl_apps = list(_policy.get_role_template_apps("user", p_file))
            else:
                tpl_apps = list(_policy.DEFAULT_ROLE_TEMPLATES["user"]["apps"])
            user_apps = sorted({a for a in tpl_apps if a in APP_IDS} | {"hub"})
            try:
                self._set_app_roles(clean, user_apps)
            except Exception:
                pass
            self.audit(clean_dn, "feishu_register", clean_dn, "飞书验证码首次登录自动注册为「用户」")
            return {
                "name": clean,
                "display": clean_dn,
                "email": "",
                "phone": clean,
                "disabled": False,
                "deleted": False,
                "level": "user",
                "need_update_password": True,
                "need_password_setup": True,
                "apps": user_apps,
                "is_new_user": True,
            }

    def _find_by_username(self, username: str) -> dict | None:
        target = str(username or "").strip().lower()
        if not target or target in RESERVED:
            return None
        roles = self.c.list_roles()
        members = {n: {u.split("/", 1)[-1] for u in (r.get("users") or [])} for n, r in roles.items()}
        for u in self.c.list_users():
            n = str(u.get("name") or "")
            if n.lower() != target:
                continue
            level = (
                "admin" if n in members.get(self.r_admin, ())
                else "readonly_admin" if n in members.get(self.r_ro, ())
                else "supervisor" if n in members.get(self.r_sup, ())
                else "store" if n in members.get(self.r_store, ())
                else "user"
            )
            return {
                "name": n,
                "display": str(u.get("displayName") or n),
                "email": str(u.get("email") or ""),
                "phone": str(u.get("phone") or ""),
                "disabled": bool(u.get("isForbidden")),
                "deleted": bool(u.get("isDeleted")),
                "level": level,
                "need_update_password": bool(u.get("needUpdatePassword")),
                "apps": [a for a in APP_IDS if n in members.get(self.r_app(a), ())],
            }
        return None

    def register_or_load_feishu_oauth_user(
        self,
        open_id: str,
        feishu_name: str = "",
        *,
        mobile: str = "",
        candidate_phone: str = "",
        policy_file: str = "",
    ) -> dict:
        """飞书网页应用 OAuth 登录后承接已有账号或自动注册为「用户（user）」并绑定 feishu_open_id。

        解析优先级：
        1. `mobile` / 经 HeroClaw 验真返回的 `candidate_phone` -> `find_by_phone` 匹配已有 Casdoor 账号（拦截停用/删除，保留原角色并持久化 `feishu_open_id`）；
        2. `find_account_by_feishu_open_id(open_id)` 反查已绑定账号并复核 Casdoor 启用状态；
        3. 全新飞书员工：有 `mobile` 时复用 `register_or_load_feishu_user`；无 `mobile` 时以确定性 `fs_<sha256[:16]>` 自动注册为「用户」，写入 `feishu_open_id` 与无 PII 审计记录。
        """
        oid = str(open_id or "").strip()
        if not oid:
            raise AccountError("缺少飞书用户标识，请重试登录", 400)
        p_file = policy_file or _policy.policy_path(overrides_file=self.overrides_path or None)
        clean_mobile = normalize_cn_mobile(mobile)
        clean_cand = normalize_cn_mobile(candidate_phone)

        def _eff_apps_for(rec: dict) -> list[str]:
            if _policy.policy_file_exists(p_file):
                return list(
                    _policy.resolve_effective_apps(
                        rec["name"],
                        rec["level"],
                        global_admin=(rec["level"] == "admin"),
                        global_readonly_admin=(rec["level"] == "readonly_admin"),
                        token_apps=rec.get("apps") or (),
                        path=p_file,
                    )
                )
            return list(rec.get("apps") or [])

        def _bind_oid(uname: str) -> None:
            if p_file:
                try:
                    _policy.save_account_binding(p_file, uname, feishu_open_id=oid)
                except Exception:
                    pass

        with self._lock:
            # 1) 优先按手机号 / 经 HeroClaw 验真的候选手机号匹配已有 Casdoor 账号
            for ph in (clean_mobile, clean_cand):
                if not ph:
                    continue
                existing = self.find_by_phone(ph)
                if existing is not None:
                    if existing.get("disabled") or existing.get("deleted"):
                        raise AccountError("该账号已被停用，请联系管理员", 403)
                    if not normalize_cn_mobile(existing.get("phone")) and hasattr(self.c, "update_user_contact"):
                        try:
                            self.c.update_user_contact(existing["name"], phone=ph, country_code="CN")
                            existing["phone"] = ph
                        except Exception:
                            pass
                    _bind_oid(existing["name"])
                    return {
                        **existing,
                        "apps": _eff_apps_for(existing),
                        "is_new_user": False,
                        "need_password_setup": bool(existing.get("need_update_password")),
                        "feishu_open_id": oid,
                    }

            # 2) 按已绑定的 feishu_open_id 反查账号并复核 Casdoor 状态
            bound_uname = _policy.find_account_by_feishu_open_id(oid, p_file) if p_file else None
            if bound_uname:
                bound_rec = self._find_by_username(bound_uname)
                if bound_rec is not None:
                    if bound_rec.get("disabled") or bound_rec.get("deleted"):
                        raise AccountError("该账号已被停用，请联系管理员", 403)
                    return {
                        **bound_rec,
                        "apps": _eff_apps_for(bound_rec),
                        "is_new_user": False,
                        "need_password_setup": bool(bound_rec.get("need_update_password")),
                        "feishu_open_id": oid,
                    }

            # 3) 全新飞书员工：拿到了 mobile 直接走手机号注册路径并绑定 open_id
            if clean_mobile:
                reg = self.register_or_load_feishu_user(clean_mobile, feishu_name, policy_file=p_file)
                _bind_oid(reg["name"])
                return {**reg, "feishu_open_id": oid}

            # 无 mobile（暂未开 contact:user.phone:readonly）：使用确定性合规账号名 fs_<sha256[:16]>
            det_name = f"fs_{hashlib.sha256(oid.encode('utf-8')).hexdigest()[:16]}"
            existing_det = self._find_by_username(det_name)
            if existing_det is not None:
                if existing_det.get("disabled") or existing_det.get("deleted"):
                    raise AccountError("该账号已被停用，请联系管理员", 403)
                _bind_oid(existing_det["name"])
                return {
                    **existing_det,
                    "apps": _eff_apps_for(existing_det),
                    "is_new_user": False,
                    "need_password_setup": bool(existing_det.get("need_update_password")),
                    "feishu_open_id": oid,
                }

            raw_dn = str(feishu_name or "").strip()
            clean_dn = raw_dn if (raw_dn and not normalize_cn_mobile(raw_dn)) else "飞书用户"
            placeholder_pw = secrets.token_urlsafe(18) + "Aa1"
            self.c.add_user(
                det_name,
                clean_dn,
                placeholder_pw,
                need_update_password=True,
                phone="",
                country_code="",
            )
            if _policy.policy_file_exists(p_file):
                tpl_apps = list(_policy.get_role_template_apps("user", p_file))
            else:
                tpl_apps = list(_policy.DEFAULT_ROLE_TEMPLATES["user"]["apps"])
            user_apps = sorted({a for a in tpl_apps if a in APP_IDS} | {"hub"})
            try:
                self._set_app_roles(det_name, user_apps)
            except Exception:
                pass
            _bind_oid(det_name)
            self.audit(clean_dn, "feishu_register", clean_dn, "飞书登录首次自动注册为「用户」")
            return {
                "name": det_name,
                "display": clean_dn,
                "email": "",
                "phone": "",
                "disabled": False,
                "deleted": False,
                "level": "user",
                "need_update_password": True,
                "need_password_setup": True,
                "apps": user_apps,
                "is_new_user": True,
                "feishu_open_id": oid,
            }

    def verify_password_login(
        self,
        identifier: str,
        password: str,
        *,
        policy_file: str = "",
    ) -> dict:
        """账号（11 位手机号或用户名）+ 密码服务端校验；停用拦截 403，其余失败统一返回 401 防枚举。"""
        ident = str(identifier or "").strip()
        pw = str(password or "")
        if not ident or not pw:
            raise AccountError("请输入账号和密码", 400)
        rec = None
        if normalize_cn_mobile(ident):
            rec = self.find_by_phone(ident)
        if rec is None:
            rec = self._find_by_username(ident)
        if rec is None:
            raise AccountError("账号或密码错误", 401)
        if rec.get("disabled") or rec.get("deleted"):
            raise AccountError("该账号已被停用，请联系管理员", 403)
        if not self.c.check_password(rec["name"], pw):
            raise AccountError("账号或密码错误", 401)
        p_file = policy_file or _policy.policy_path(overrides_file=self.overrides_path or None)
        if _policy.policy_file_exists(p_file):
            eff_apps = list(
                _policy.resolve_effective_apps(
                    rec["name"],
                    rec["level"],
                    global_admin=(rec["level"] == "admin"),
                    global_readonly_admin=(rec["level"] == "readonly_admin"),
                    token_apps=rec.get("apps") or (),
                    path=p_file,
                )
            )
        else:
            eff_apps = list(rec.get("apps") or [])
        return {
            **rec,
            "apps": eff_apps,
            "need_password_setup": bool(rec.get("need_update_password")),
        }

    def _safe_audit_label(self, username: str, display: str = "") -> str:
        d = str(display or "").strip()
        if d and not normalize_cn_mobile(d):
            return d[:60]
        u = str(username or "").strip()
        if u and not normalize_cn_mobile(u) and not u.startswith("fs_"):
            return u[:60]
        return "用户"

    def complete_password_setup(
        self,
        username: str,
        new_password: str,
        *,
        actor_display: str = "",
    ) -> dict:
        """首次注册或管理员重置密码后完成本人密码设置，清除 needUpdatePassword 标志。"""
        rec = self._find_by_username(username)
        if rec is None:
            raise AccountError("账号不存在", 404)
        if rec.get("disabled") or rec.get("deleted"):
            raise AccountError("该账号已被停用，请联系管理员", 403)
        check_password(rec["name"], str(new_password or ""))
        self.c.set_password(rec["name"], str(new_password), need_update_password=False)
        lbl = self._safe_audit_label(rec["name"], actor_display or rec.get("display") or "")
        self.audit(lbl, "password_setup", lbl, "首次登录完成登录密码设置")
        return {**rec, "need_update_password": False, "need_password_setup": False}

    def change_own_password(
        self,
        username: str,
        old_password: str,
        new_password: str,
        *,
        actor_display: str = "",
    ) -> dict:
        """用户自助修改登录密码：验证当前密码、强校验新密码并写零敏感信息审计。"""
        rec = self._find_by_username(username)
        if rec is None:
            raise AccountError("账号不存在", 404)
        if rec.get("disabled") or rec.get("deleted"):
            raise AccountError("该账号已被停用，请联系管理员", 403)
        old_pw = str(old_password or "")
        new_pw = str(new_password or "")
        if not old_pw or not new_pw:
            raise AccountError("请输入当前密码和新密码", 400)
        if new_pw == old_pw:
            raise AccountError("新密码不能与当前密码相同", 400)
        check_password(rec["name"], new_pw)
        lbl = self._safe_audit_label(rec["name"], actor_display or rec.get("display") or "")
        if not self.c.check_password(rec["name"], old_pw):
            self.audit(lbl, "self_password", lbl, "修改密码失败：当前密码不正确", ok=False)
            raise AccountError("当前密码不正确", 400)
        self.c.set_password(rec["name"], new_pw, need_update_password=False)
        self.audit(lbl, "self_password", lbl, "自助修改登录密码")
        return {**rec, "need_update_password": False, "need_password_setup": False}

    def get_account_phone(self, username: str) -> str:
        """获取账号当前绑定的 11 位中国大陆手机号；账号停用/删除 403，不存在 404，未绑定返回空串。"""
        rec = self._find_by_username(username)
        if rec is None:
            raise AccountError("账号不存在", 404)
        if rec.get("disabled") or rec.get("deleted"):
            raise AccountError("该账号已被停用，请联系管理员", 403)
        return normalize_cn_mobile(rec.get("phone")) or normalize_cn_mobile(rec.get("name"))

    def change_own_password_by_otp(
        self,
        username: str,
        new_password: str,
        *,
        actor_display: str = "",
    ) -> dict:
        """通过飞书验证码自助修改登录密码（免输当前密码），强校验复杂度并写零敏感信息审计。"""
        rec = self._find_by_username(username)
        if rec is None:
            raise AccountError("账号不存在", 404)
        if rec.get("disabled") or rec.get("deleted"):
            raise AccountError("该账号已被停用，请联系管理员", 403)
        new_pw = str(new_password or "")
        check_password(rec["name"], new_pw)
        bound_ph = normalize_cn_mobile(rec.get("phone")) or normalize_cn_mobile(rec.get("name"))
        if bound_ph and bound_ph.lower() != rec["name"].lower():
            check_password(bound_ph, new_pw)
        self.c.set_password(rec["name"], new_pw, need_update_password=False)
        lbl = self._safe_audit_label(rec["name"], actor_display or rec.get("display") or "")
        self.audit(lbl, "self_password_otp", lbl, "通过飞书验证码自助修改登录密码")
        return {**rec, "need_update_password": False, "need_password_setup": False}

    def check_can_bind_phone(
        self,
        username: str,
        new_mobile: str,
        *,
        policy_file: str = "",
        verified_open_id: str = "",
    ) -> str:
        """校验目标手机号是否可由当前账号绑定/更换；非法或同号 400，他人占用或飞书 open_id 冲突 409。"""
        rec = self._find_by_username(username)
        if rec is None:
            raise AccountError("账号不存在", 404)
        if rec.get("disabled") or rec.get("deleted"):
            raise AccountError("该账号已被停用，请联系管理员", 403)
        clean = normalize_cn_mobile(new_mobile)
        if not clean:
            raise AccountError("请输入有效的 11 位手机号", 400)
        cur_ph = normalize_cn_mobile(rec.get("phone")) or normalize_cn_mobile(rec.get("name"))
        if cur_ph == clean:
            raise AccountError("新手机号与当前已绑定手机号相同，无需重复更换", 400)

        self_low = rec["name"].lower()
        other_ph = self.find_by_phone(clean)
        if other_ph is not None and other_ph["name"].lower() != self_low:
            raise AccountError("该手机号已被其他账号使用，请核对后重试", 409)
        other_u = self._find_by_username(clean)
        if other_u is not None and other_u["name"].lower() != self_low:
            raise AccountError("该手机号已被其他账号使用，请核对后重试", 409)

        oid = str(verified_open_id or "").strip()
        if oid:
            p_file = policy_file or _policy.policy_path(overrides_file=self.overrides_path or None)
            if p_file and _policy.policy_file_exists(p_file):
                oid_owner = _policy.find_account_by_feishu_open_id(oid, p_file)
                if oid_owner and oid_owner.lower() != self_low:
                    owner_rec = self._find_by_username(oid_owner)
                    if owner_rec is not None and not owner_rec.get("deleted"):
                        raise AccountError("该手机号对应的飞书账号已关联其他系统账号，请联系管理员处理", 409)
        return clean

    def change_own_phone(
        self,
        username: str,
        new_mobile: str,
        *,
        verified_open_id: str = "",
        feishu_name: str = "",
        actor_display: str = "",
        policy_file: str = "",
    ) -> dict:
        """通过飞书验证码绑定/更换手机号（登录账号）：原子重命名 Casdoor 用户、迁移全部角色/策略/覆写并吊销旧会话。"""
        with self._lock:
            p_file = policy_file or _policy.policy_path(overrides_file=self.overrides_path or None)
            clean = self.check_can_bind_phone(
                username,
                new_mobile,
                policy_file=p_file,
                verified_open_id=verified_open_id,
            )
            rec = self._find_by_username(username)
            if rec is None:
                raise AccountError("账号不存在", 404)
            old_name = rec["name"]
            self.c.rename_user(old_name, clean, phone=clean, country_code="CN")

            # 若原姓名为占位/内部标识且飞书返回了真实姓名，顺手无损回填
            cur_disp = str(rec.get("display") or "").strip()
            clean_fn = str(feishu_name or "").strip()
            needs_name_fill = (
                not cur_disp
                or cur_disp == old_name
                or cur_disp.startswith("fs_")
                or cur_disp == "飞书用户"
                or bool(normalize_cn_mobile(cur_disp))
            )
            final_disp = cur_disp
            if needs_name_fill and clean_fn and not normalize_cn_mobile(clean_fn):
                try:
                    if hasattr(self.c, "update_user_contact"):
                        self.c.update_user_contact(clean, display_name=clean_fn)
                    elif hasattr(self.c, "set_display"):
                        self.c.set_display(clean, clean_fn)
                    final_disp = clean_fn
                except Exception:
                    pass

            oid = str(verified_open_id or "").strip()
            if p_file and (_policy.policy_file_exists(p_file) or oid):
                _policy.rename_account_binding(
                    p_file,
                    old_name,
                    clean,
                    feishu_open_id=(oid or None),
                )
            if self.overrides_path:
                _roles.rename_override_user(self.overrides_path, old_name, clean)
            if old_name.lower() != clean.lower():
                self.force_logout(old_name)

            fresh = self._find_by_username(clean) or {
                **rec,
                "name": clean,
                "phone": clean,
                "display": final_disp or rec.get("display") or clean,
            }
            if final_disp:
                fresh["display"] = final_disp
            if _policy.policy_file_exists(p_file):
                eff_apps = list(
                    _policy.resolve_effective_apps(
                        fresh["name"],
                        fresh["level"],
                        global_admin=(fresh["level"] == "admin"),
                        global_readonly_admin=(fresh["level"] == "readonly_admin"),
                        token_apps=fresh.get("apps") or (),
                        path=p_file,
                    )
                )
            else:
                eff_apps = list(fresh.get("apps") or [])

            lbl = self._safe_audit_label(clean, actor_display or fresh.get("display") or "")
            self.audit(lbl, "self_bind_phone", lbl, "通过飞书验证码绑定/更换登录手机号")
            return {
                "old_name": old_name,
                "name": fresh["name"],
                "display": fresh.get("display") or lbl,
                "email": fresh.get("email") or "",
                "phone": clean,
                "level": fresh.get("level") or rec.get("level") or "user",
                "apps": eff_apps,
                "need_update_password": bool(fresh.get("need_update_password")),
                "need_password_setup": bool(fresh.get("need_update_password")),
            }

    def active_admins(self, rows: list[dict] | None = None) -> list[str]:
        return [r["name"] for r in (rows if rows is not None else self.snapshot()) if r["level"] == "admin" and not r["disabled"]]

    def _find(self, rows, name):
        for r in rows:
            if r["name"] == name:
                return r
        raise AccountError("账号不存在，或不允许在此处管理", 404)

    # ------------------------------------------------------------------ audit + force logout
    def audit(self, actor: str, action: str, target: str, detail: str = "", ok: bool = True) -> None:
        """One JSON line per action (also denied ones). Never contains passwords."""
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock())), "actor": actor, "action": action,
               "target": target, "detail": detail, "ok": ok}
        if self.audit_path:
            with self._lock:
                with open(self.audit_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                try:
                    os.chmod(self.audit_path, 0o600)
                except OSError:
                    pass

    def recent_audit(self, n: int = 30) -> list[dict]:
        if not self.audit_path or not os.path.exists(self.audit_path):
            return []
        lines = open(self.audit_path, encoding="utf-8").read().splitlines()[-n:]
        out = []
        for ln in reversed(lines):
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
        return out

    def force_logout(self, name: str) -> None:
        """Void every app session of `name` issued before now (apps check MHERO_AUTH_REVOKE_FILE). Role caching: without this,
        a role/app change would only apply at the next 12h re-validation; a disabled account within <=12h. name='*' = everyone."""
        if not self.revoke_path:
            return
        with self._lock:
            try:
                data = json.load(open(self.revoke_path, encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            data[name] = self.clock()
            tmp = self.revoke_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.revoke_path)

    # ------------------------------------------------------------------ guarded writes (actor = hub session name)
    def _deny(self, actor, action, target, msg, status=400):
        self.audit(actor, action, target, "DENIED: " + msg, ok=False)
        raise AccountError(msg, status)

    def create(self, actor: str, name: str, display: str, password: str, level: str, apps: list[str]) -> None:
        name = (name or "").strip().lower()
        if not NAME_RE.match(name) or name in RESERVED:
            self._deny(actor, "create", name, "用户名需为 11 位手机号，或 3~32 位小写字母开头（只含小写字母/数字/._-），且不能是保留名")
        if level not in LEVELS:
            self._deny(actor, "create", name, "身份必须是 超级管理员 / 只读管理员 / 督导 / 门店 / 用户 之一")
        apps = self._apps(apps)
        try:
            check_password(name, password)
        except AccountError as e:
            self._deny(actor, "create", name, str(e))
        rows = self.snapshot()
        if any(r["name"] == name for r in rows) or self.c.get_user(name):
            self._deny(actor, "create", name, "用户名已存在")
        self.c.add_user(name, (display or name).strip(), password, need_update_password=True)
        self._set_level_roles(name, level)
        self._set_app_roles(name, apps)
        self.audit(actor, "create", name, f"level={level} apps={','.join(apps)} (初始密码由管理员设定，首次登录强制改密)")

    def create_bulk(self, actor: str, name: str, display: str, password: str, level: str, apps: list[str]) -> str:
        """Used only by the supervisor bulk import: username = phone number, password chosen by the user (>= 8 chars, shared initial
        password), still forced to change at first login. Idempotent: an existing account is left completely untouched
        (password, level and roles are NOT modified) -> returns 'exists'. Returns 'created'."""
        if not re.fullmatch(r"1[3-9]\d{9}", name or ""):
            raise AccountError("bulk import usernames must be 11-digit mobile numbers")
        if level not in LEVELS or len(password) < 8:
            raise AccountError("bad level / password (>= 8 chars)")
        apps = self._apps(apps)
        if self.c.get_user(name):
            return "exists"
        self.c.add_user(name, (display or name).strip(), password, need_update_password=True)
        self._set_level_roles(name, level)
        self._set_app_roles(name, apps)
        self.audit(actor, "bulk_create", name, f"{display} level={level} apps={','.join(apps)} (bulk import; first login forces password change)")
        return "created"

    def reset_password(self, actor: str, name: str, password: str) -> None:
        self._find(self.snapshot(), name)
        try:
            check_password(name, password)
        except AccountError as e:
            self._deny(actor, "reset_password", name, str(e))
        self.c.set_password(name, password, need_update_password=True)
        self.force_logout(name)
        self.audit(actor, "reset_password", name, "管理员设定新密码，下次登录强制改密；旧会话已作废")

    def set_level(self, actor: str, name: str, level: str, *, force_relogin: bool = True) -> None:
        if level not in LEVELS:
            self._deny(actor, "set_level", name, "身份必须是 超级管理员 / 只读管理员 / 督导 / 门店 / 用户 之一")
        with self._lock:
            rows = self.snapshot()
            t = self._find(rows, name)
            if t["level"] == level:
                return
            if name == actor and level != "admin":
                self._deny(actor, "set_level", name, "不能给自己降权")
            if t["level"] == "admin" and level != "admin" and not [a for a in self.active_admins(rows) if a != name]:
                self._deny(actor, "set_level", name, "不能降级最后一名管理员")
            self._set_level_roles(name, level)
        if force_relogin:
            self.force_logout(name)
        self.audit(actor, "set_level", name, f"{t['level'] or '-'} -> {level}")

    def set_app_role(self, actor: str, name: str, app: str, role: str) -> None:
        """Per-system role override (role '' = follow the global level). Only meaningful for non-super-admins:
        a global super admin is super admin everywhere and cannot be overridden (prevents lock-out)."""
        if app not in APP_IDS:
            self._deny(actor, "set_app_role", name, "未知系统")
        if role and role not in _roles.ROLES:
            self._deny(actor, "set_app_role", name, "角色必须是 超级管理员 / 只读管理员 / 督导 / 门店 / 用户 之一，或留空跟随统一身份")
        if not self.overrides_path:
            self._deny(actor, "set_app_role", name, "未配置系统角色存储路径，暂时无法保存系统角色，请联系管理员")
        t = self._find(self.snapshot(), name)
        if t["level"] == "admin":
            self._deny(actor, "set_app_role", name, "全局超级管理员在所有系统都是超级管理员，不能单独设置")
        before = t["app_roles"].get(app, "")
        if before == (role or ""):
            return
        try:
            _roles.write_override(self.overrides_path, name, app, role or None)
        except (OSError, ValueError) as exc:
            self._deny(actor, "set_app_role", name, f"保存失败：{exc}")
        self.force_logout(name)
        self.audit(actor, "set_app_role", name, f"{app}: {before or '跟随统一身份'} -> {role or '跟随统一身份'}")

    def set_apps(self, actor: str, name: str, apps: list[str]) -> None:
        apps = self._apps(apps)
        t = self._find(self.snapshot(), name)
        self._set_app_roles(name, apps)
        self.force_logout(name)
        self.audit(actor, "set_apps", name, f"{','.join(t['apps']) or '-'} -> {','.join(apps) or '-'}")

    def set_disabled(self, actor: str, name: str, disabled: bool) -> None:
        act = "disable" if disabled else "enable"
        with self._lock:
            rows = self.snapshot()
            t = self._find(rows, name)
            if disabled:
                if name == actor:
                    self._deny(actor, act, name, "不能停用自己")
                if t["level"] == "admin" and not t["disabled"] and not [a for a in self.active_admins(rows) if a != name]:
                    self._deny(actor, act, name, "不能停用最后一名管理员")
            self.c.set_forbidden(name, disabled)
        self.force_logout(name)
        self.audit(actor, act, name, "")

    def _apps(self, apps) -> list[str]:
        bad = [a for a in apps if a not in APP_IDS]
        if bad:
            raise AccountError("未知系统：" + ",".join(bad))
        return [a for a in APP_IDS if a in set(apps)]

    def _set_level_roles(self, name, level):
        # grant the new level BEFORE revoking others so a super admin is never momentarily without any level
        order = sorted(
            [(self.r_admin, "admin"), (self.r_ro, "readonly_admin"), (self.r_sup, "supervisor"), (self.r_store, "store")],
            key=lambda x: x[1] != level,
        )
        existing_roles = self.c.list_roles()
        for role, lvl in order:
            want = (level == lvl)
            if lvl == "store":
                if not want and role not in existing_roles:
                    continue
                if want and role not in existing_roles and hasattr(self.c, "ensure_role"):
                    self.c.ensure_role(role, "门店")
            self.c.set_membership(role, name, want)

    def _set_app_roles(self, name, apps):
        for a in APP_IDS:
            self.c.set_membership(self.r_app(a), name, a in apps)

    # ------------------------------------------------------------------ two-step confirmation
    def make_token(self, actor: str, action: str, params: dict, ttl: int = 300) -> str:
        exp = int(self.clock()) + ttl
        return f"{exp}.{self._mac(actor, action, params, exp)}"

    def check_token(self, token: str, actor: str, action: str, params: dict) -> bool:
        try:
            exp, mac = token.split(".", 1)
            return int(exp) >= self.clock() and hmac.compare_digest(mac, self._mac(actor, action, params, int(exp)))
        except Exception:
            return False

    def _mac(self, actor, action, params, exp) -> str:
        msg = json.dumps([actor, action, params, exp], sort_keys=True, ensure_ascii=False).encode()
        return hmac.new(self.secret, msg, hashlib.sha256).hexdigest()

"""飞书验证码 SSO 共享底座全套单测：OTP 存储/HMAC/冷却/限流/5次锁定/用后即焚、共享 mh_sso、ticket 换签、角色实时升级、自动注册。"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from mhero_auth.accounts import AccountError, AccountService
from mhero_auth.core import (
    AuthConfig,
    Authenticator,
    GATEWAY_HOST,
    Request,
    build_sso_cookie,
    clear_sso_cookie,
    is_allowed_return_url,
    mint_sso_ticket,
    sign_sso_token,
    verify_sso_ticket,
    verify_sso_token,
)
from mhero_auth.otp import OtpError, OtpStore, generate_otp_code, hash_otp, normalize_cn_mobile
from mhero_auth.policy import DEFAULT_ROLE_TEMPLATES, save_account_binding, save_role_template


class _Clock:
    def __init__(self, start: float = 1_750_000_000.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, sec: float) -> None:
        self.t += sec


class _FakeCasdoor:
    def __init__(self):
        self.users: dict[str, dict] = {}
        self.roles: dict[str, dict] = {
            "mhero-admin": {"name": "mhero-admin", "users": []},
            "mhero-readonly-admin": {"name": "mhero-readonly-admin", "users": []},
            "mhero-supervisor": {"name": "mhero-supervisor", "users": []},
            "mhero-store": {"name": "mhero-store", "users": []},
        }
        for aid in ("report", "nss", "accident", "vip", "district", "cleaner", "contacts", "groups", "heroclaw", "hub"):
            self.roles[f"mhero-app-{aid}"] = {"name": f"mhero-app-{aid}", "users": []}
        self.contact_updates: list[tuple[str, dict]] = []

    def list_users(self):
        return [dict(u) for u in self.users.values()]

    def get_user(self, name):
        u = self.users.get(name)
        return dict(u) if u else None

    def list_roles(self):
        return {k: {"name": v["name"], "users": list(v["users"])} for k, v in self.roles.items()}

    def ensure_role(self, role_name, display_name=""):
        if role_name not in self.roles:
            self.roles[role_name] = {"name": role_name, "users": []}
            return True
        return False

    def set_membership(self, role, user, present):
        uid = f"mhero/{user}"
        r = self.roles[role]
        have = uid in r["users"]
        if have == present:
            return False
        if present:
            r["users"].append(uid)
        else:
            r["users"] = [x for x in r["users"] if x != uid]
        return True

    def add_user(self, name, display, password, *, need_update_password=True, email="", phone="", country_code="CN"):
        self.users[name] = {
            "name": name,
            "displayName": display,
            "password": password,
            "email": email,
            "phone": phone,
            "countryCode": country_code if phone else "",
            "isForbidden": False,
            "isDeleted": False,
            "needUpdatePassword": need_update_password,
        }

    def update_user_contact(self, name, *, phone=None, country_code=None, display_name=None):
        u = self.users.get(name)
        if not u:
            return False
        upd = {}
        if phone is not None:
            u["phone"] = phone
            upd["phone"] = phone
        if country_code is not None:
            u["countryCode"] = country_code
            upd["countryCode"] = country_code
        if display_name is not None:
            u["displayName"] = display_name
            upd["displayName"] = display_name
        self.contact_updates.append((name, upd))
        return True

    def set_forbidden(self, name, forbidden):
        self.users[name]["isForbidden"] = bool(forbidden)

    def check_password(self, name, password):
        u = self.users.get(name)
        return bool(u and u.get("password") == password)

    def set_password(self, name, password, *, need_update_password=True):
        u = self.users[name]
        u["password"] = password
        u["needUpdatePassword"] = bool(need_update_password)

    def rename_user(self, old_name, new_name, *, phone=None, country_code="CN"):
        from mhero_auth.casdoor_admin import CasdoorError
        if old_name not in self.users:
            raise CasdoorError("user not found")
        if old_name == new_name:
            if phone is not None:
                self.update_user_contact(old_name, phone=phone, country_code=country_code)
            return
        if new_name in self.users:
            raise CasdoorError("target user already exists")
        u = self.users.pop(old_name)
        u["name"] = new_name
        if phone is not None:
            u["phone"] = phone
            u["countryCode"] = country_code
        self.users[new_name] = u
        old_uid = f"mhero/{old_name}"
        new_uid = f"mhero/{new_name}"
        for role in self.roles.values():
            if old_uid in role["users"]:
                role["users"] = list(dict.fromkeys(new_uid if x == old_uid else x for x in role["users"]))


def test_normalize_cn_mobile_and_otp_store_security_and_limits(tmp_path: Path):
    assert normalize_cn_mobile("13800138000") == "13800138000"
    assert normalize_cn_mobile(" +86 138-0013-8000 ") == "13800138000"
    assert normalize_cn_mobile("8613912345678") == "13912345678"
    assert normalize_cn_mobile("12345678901") == ""
    assert normalize_cn_mobile("1380013800") == ""

    clk = _Clock()
    otp_file = tmp_path / "auth-otp.json"
    store = OtpStore("s" * 40, str(otp_file), clock=clk)

    code = generate_otp_code()
    assert len(code) == 6 and code.isdigit()

    clean = store.check_can_send("+86 138-0013-8000", client_ip="10.0.0.1")
    assert clean == "13800138000"
    store.record_challenge(clean, code, client_ip="10.0.0.1", feishu_name="张三", open_id="ou_zhang")

    # 文件权限 0600 且严禁落盘明文验证码
    mode = stat.S_IMODE(os.stat(otp_file).st_mode)
    assert mode == 0o600
    raw_disk = otp_file.read_text(encoding="utf-8")
    assert code not in raw_disk
    assert hash_otp("s" * 40, clean, code) in raw_disk

    # 60 秒发送冷却
    with pytest.raises(OtpError) as exc_cd:
        store.check_can_send(clean, client_ip="10.0.0.1")
    assert exc_cd.value.status == 429 and exc_cd.value.code == "cooldown" and exc_cd.value.retry_after >= 59

    # 连续输错 5 次自动作废
    wrong_code = "000000" if code != "000000" else "999999"
    for expect_rem in (4, 3, 2, 1, 0):
        with pytest.raises(OtpError) as exc_w:
            store.verify_challenge(clean, wrong_code)
        assert exc_w.value.remaining_attempts == expect_rem
    # 作废后即使输入正确验证码也必须拒绝
    with pytest.raises(OtpError) as exc_gone:
        store.verify_challenge(clean, code)
    assert exc_gone.value.code == "missing"

    # 冷却结束后重发 -> 验证成功 -> 用后即焚（不可二次消费）
    clk.advance(61)
    code2 = "654321"
    store.check_can_send(clean, client_ip="10.0.0.1")
    store.record_challenge(clean, code2, client_ip="10.0.0.1", feishu_name="张三", open_id="ou_zhang")
    ok = store.verify_challenge(clean, code2)
    assert ok == {"ok": True, "phone": clean, "feishu_name": "张三", "open_id": "ou_zhang"}
    with pytest.raises(OtpError):
        store.verify_challenge(clean, code2)

    # 过期作废测试
    clk.advance(61)
    store.record_challenge(clean, "112233", client_ip="10.0.0.1", feishu_name="张三")
    clk.advance(301)
    with pytest.raises(OtpError) as exc_exp:
        store.verify_challenge(clean, "112233")
    assert exc_exp.value.code == "expired"

    # 单手机号每小时上限 10 次
    clk2 = _Clock(2_000_000_000.0)
    store2 = OtpStore("s" * 40, "", max_phone_per_hour=3, max_ip_per_hour=5, cooldown_seconds=1, clock=clk2)
    for i in range(3):
        store2.check_can_send("13900001111", client_ip="1.2.3.4")
        store2.record_challenge("13900001111", f"10000{i}", client_ip="1.2.3.4")
        clk2.advance(2)
    with pytest.raises(OtpError) as exc_hr:
        store2.check_can_send("13900001111", client_ip="1.2.3.4")
    assert exc_hr.value.code == "phone_rate_limit" and exc_hr.value.status == 429

    # 同 IP 限流（跨不同手机号）
    for i in range(2):
        p = f"1390000222{i}"
        store2.check_can_send(p, client_ip="1.2.3.4")
        store2.record_challenge(p, f"20000{i}", client_ip="1.2.3.4")
        clk2.advance(2)
    with pytest.raises(OtpError) as exc_ip:
        store2.check_can_send("13900003333", client_ip="1.2.3.4")
    assert exc_ip.value.code == "ip_rate_limit" and exc_ip.value.status == 429


def test_shared_sso_cookie_cross_app_zero_redirect_real_time_role_upgrade_and_ticket(tmp_path: Path):
    clk = _Clock()
    sso_sec = "X" * 48
    pol_file = tmp_path / "permissions-policy.json"
    rev_file = tmp_path / "auth-revoke.json"
    for r in ("readonly_admin", "supervisor", "store", "user"):
        save_role_template(pol_file, r, DEFAULT_ROLE_TEMPLATES[r]["apps"])

    # 1) 验证 sign_sso_token / verify_sso_token / mint_sso_ticket / verify_sso_ticket（含一次性消费与过期）
    tok = sign_sso_token(sso_sec, {"sub": "13800009999", "name": "13800009999", "dn": "新同事", "role": "user", "exp": clk() + 3600, "iat": clk()})
    assert verify_sso_token(sso_sec, tok, now=clk())["name"] == "13800009999"
    assert verify_sso_token("wrong" * 10, tok, now=clk()) is None
    assert verify_sso_token(sso_sec, tok, now=clk() + 4000) is None

    tkt = mint_sso_ticket(sso_sec, {"name": "13800009999", "dn": "新同事", "role": "user", "next": "/stores"}, ttl=60, now=clk())
    d1 = verify_sso_ticket(sso_sec, tkt, now=clk())
    assert d1 is not None and d1["name"] == "13800009999"
    # 一次性消费，第二次必须拒绝
    assert verify_sso_ticket(sso_sec, tkt, now=clk()) is None

    ck_hdr = build_sso_cookie(tok, secure=True, max_age=3600)
    assert "mh_sso=" in ck_hdr and "Path=/" in ck_hdr and "HttpOnly" in ck_hdr and "Secure" in ck_hdr
    assert "Max-Age=0" in clear_sso_cookie(secure=True)
    assert is_allowed_return_url("https://sso-after-sales.m-hero.com/timeout/groups")
    assert is_allowed_return_url("https://oa-m-hero.41box.com/")
    assert not is_allowed_return_url("https://evil.example.com/phish")

    # 2) 子系统（cleaner，拥有独立 session_secret，仅共享 sso_secret）直接识别 mh_sso，零跳转放行，且超过 12h 不触发 rv 重登
    cleaner_auth = Authenticator(
        AuthConfig(
            app_name="cleaner",
            mode="on",
            login_mode="feishu_otp",
            base_url="https://store-timeout-cleaner.41box.com",
            session_secret="C" * 48,
            sso_secret=sso_sec,
            hub_url="https://sso-after-sales.m-hero.com",
            policy_file=str(pol_file),
            revoke_file=str(rev_file),
            user_get_paths=["/"],
            clock=clk,
        )
    )
    req_sso = Request("GET", "/", {"host": GATEWAY_HOST, "accept": "text/html"}, {"mh_sso": tok}, {})
    dec = cleaner_auth.authorize(req_sso)
    assert dec.kind == "allow" and dec.session is not None
    assert dec.session.name == "13800009999" and dec.session.role == "user"

    # 3) 即使过去 15 小时（> 12h revalidate_hours），feishu_otp 模式下绝不把用户踢回 /_auth/login
    clk.advance(15 * 3600)
    tok_long = sign_sso_token(sso_sec, {"sub": "13800009999", "name": "13800009999", "dn": "新同事", "role": "user", "exp": clk() + 86400, "rv": clk() - 3600, "iat": clk()})
    dec_long = cleaner_auth.authorize(Request("GET", "/", {"host": GATEWAY_HOST, "accept": "text/html"}, {"mh_sso": tok_long}, {}))
    assert dec_long.kind == "allow"

    # 4) 超管在 policy.json 写入 global_role="supervisor" + regions=["华东区"] -> 无需重登立即生效新角色与区域！
    save_account_binding(pol_file, "13800009999", global_role="supervisor", regions=["华东区"])
    dec_up = cleaner_auth.authorize(Request("GET", "/", {"host": GATEWAY_HOST, "accept": "text/html"}, {"mh_sso": tok_long}, {}))
    assert dec_up.kind == "allow" and dec_up.session.role == "supervisor"
    assert dec_up.session.regions == ("华东区",)

    # 5) 写入 revoke_file 后立即强制下线 -> 302 跳统一网关 /_auth/login
    rev_file.write_text(json.dumps({"13800009999": clk() + 1}), encoding="utf-8")
    dec_rev = cleaner_auth.authorize(Request("GET", "/groups", {"host": GATEWAY_HOST, "accept": "text/html"}, {"mh_sso": tok_long}, {}))
    assert dec_rev.kind == "redirect" and dec_rev.location == "/_auth/login?next=%2Fgroups"
    # 子系统 /_auth/login 在网关下使用绝对地址跳统一网关根 /_auth/login（避免 Nginx proxy_redirect 重写形成循环）
    dec_login = cleaner_auth.authorize(Request("GET", "/_auth/login", {"host": GATEWAY_HOST}, {}, {"next": "/groups"}))
    assert dec_login.kind == "redirect" and dec_login.location == f"https://{GATEWAY_HOST}/_auth/login?next=%2Ftimeout%2Fgroups"
    # 旧独立子域 /_auth/login 跳 Hub 全量 URL；ticket 回调签发本地 mh_cleaner Cookie
    dec_old = cleaner_auth.authorize(Request("GET", "/_auth/login", {"host": "store-timeout-cleaner.41box.com"}, {}, {"next": "/groups"}))
    assert dec_old.kind == "redirect" and "https://sso-after-sales.m-hero.com/_auth/login?next=" in dec_old.location
    tkt2 = mint_sso_ticket(sso_sec, {"name": "13800009999", "dn": "新同事", "role": "supervisor", "ap": ["cleaner"], "next": "/groups"}, now=clk())
    dec_cb = cleaner_auth.authorize(Request("GET", "/_auth/callback", {"host": "store-timeout-cleaner.41box.com"}, {}, {"ticket": tkt2}))
    assert dec_cb.kind == "redirect" and dec_cb.location == "/groups"
    assert any(c.startswith("mh_cleaner=") for c in dec_cb.set_cookies)

    # 6) 子系统 /_auth/logout 清理 mh_cleaner + mh_sso 并以绝对地址跳统一网关 /_auth/logout（免疫 proxy_redirect）
    dec_lo = cleaner_auth.authorize(Request("GET", "/_auth/logout", {"host": GATEWAY_HOST}, {"mh_sso": tok_long}, {}))
    assert dec_lo.kind == "redirect" and dec_lo.location == f"https://{GATEWAY_HOST}/_auth/logout"
    assert any(c.startswith("mh_cleaner=;") for c in dec_lo.set_cookies)
    assert any(c.startswith("mh_sso=;") for c in dec_lo.set_cookies)

    # 7) feishu_otp 模式下顶栏 userbar「账号设置」统一指向黄页 /account（绝不跳 Casdoor 旧改密页）
    from mhero_auth.userbar import userbar_html
    bar_gw = userbar_html(dec_up.session, cleaner_auth.cfg, "on", host_header=GATEWAY_HOST)
    assert f'href="https://{GATEWAY_HOST}/account"' in bar_gw
    assert "sso-m-hero.41box.com" not in bar_gw
    old_cfg = AuthConfig(
        app_name="cleaner",
        mode="on",
        login_mode="feishu_otp",
        base_url="https://store-timeout-cleaner.41box.com",
        session_secret="C" * 48,
        sso_secret=sso_sec,
        hub_url="https://oa-m-hero.41box.com",
    )
    bar_old = userbar_html(dec_up.session, old_cfg, "on", host_header="store-timeout-cleaner.41box.com")
    assert 'href="https://oa-m-hero.41box.com/account"' in bar_old


def test_account_service_find_by_phone_and_feishu_auto_register(tmp_path: Path):
    fake = _FakeCasdoor()
    # 模拟生产现状：已有 11 位手机号超管（phone 字段为空）+ 字母用户名督导（phone 字段有值）+ 停用账号
    fake.add_user("13800138001", "刘超管", "OldPass1234", need_update_password=False, phone="")
    fake.set_membership("mhero-admin", "13800138001", True)
    fake.add_user("zhangsan", "张督导", "OldPass1234", need_update_password=False, phone="+8613800138002")
    fake.set_membership("mhero-supervisor", "zhangsan", True)
    fake.add_user("13800138003", "已停用员工", "OldPass1234", need_update_password=False, phone="13800138003")
    fake.set_forbidden("13800138003", True)

    pol_file = tmp_path / "permissions-policy.json"
    for r in ("readonly_admin", "supervisor", "store", "user"):
        save_role_template(pol_file, r, DEFAULT_ROLE_TEMPLATES[r]["apps"])
    audit_file = tmp_path / "accounts-audit.log"
    svc = AccountService(fake, audit_path=str(audit_file), overrides_path="")

    # 1) 已有 11 位号超管：精准匹配保留 admin 身份，静默回填 phone，绝不新建重复账号
    res_adm = svc.register_or_load_feishu_user("13800138001", "刘超管", policy_file=str(pol_file))
    assert res_adm["is_new_user"] is False
    assert res_adm["name"] == "13800138001" and res_adm["level"] == "admin"
    assert fake.users["13800138001"]["phone"] == "13800138001"

    # 2) 已有字母用户名督导：按 phone 字段命中并保留 supervisor 身份
    res_sup = svc.register_or_load_feishu_user("13800138002", "张督导", policy_file=str(pol_file))
    assert res_sup["is_new_user"] is False
    assert res_sup["name"] == "zhangsan" and res_sup["level"] == "supervisor"

    # 3) 停用账号拦截 403
    with pytest.raises(AccountError) as exc_dis:
        svc.register_or_load_feishu_user("13800138003", "已停用员工", policy_file=str(pol_file))
    assert exc_dis.value.status == 403

    # 4) 新飞书用户首次登录：自动注册为「用户（user）」，写入真实姓名与 phone，且强制首次设密，审计日志零手机号
    res_new = svc.register_or_load_feishu_user("13900139999", "王新人", policy_file=str(pol_file))
    assert res_new["is_new_user"] is True
    assert res_new["name"] == "13900139999"
    assert res_new["display"] == "王新人"
    assert res_new["level"] == "user"
    assert res_new["need_password_setup"] is True
    assert res_adm["need_password_setup"] is False
    assert fake.users["13900139999"]["phone"] == "13900139999"
    assert fake.users["13900139999"]["needUpdatePassword"] is True
    assert "report" in res_new["apps"] and "district" not in res_new["apps"]
    audit_txt = audit_file.read_text(encoding="utf-8")
    assert "feishu_register" in audit_txt
    assert "王新人" in audit_txt
    assert "13900139999" not in audit_txt


def test_feishu_oauth_open_id_binding_and_auto_register(tmp_path: Path):
    import hashlib
    from mhero_auth.accounts import NAME_RE
    from mhero_auth.policy import find_account_by_feishu_open_id, get_account_binding

    fake = _FakeCasdoor()
    fake.add_user("13800138001", "刘超管", "OldPass123", need_update_password=False, phone="")
    fake.set_membership("mhero-admin", "13800138001", True)
    fake.add_user("13800138003", "已停用员工", "OldPass123", need_update_password=False, phone="13800138003")
    fake.set_forbidden("13800138003", True)

    pol_file = tmp_path / "permissions-policy.json"
    save_role_template(str(pol_file), "user", ["contacts", "report", "nss", "accident", "vip", "cleaner"])
    audit_file = tmp_path / "audit.log"
    svc = AccountService(fake, audit_path=str(audit_file), overrides_path="")

    # 1) 无 mobile 但通过 HeroClaw 验真得到 candidate_phone -> 匹配已有超管账号，持久化 feishu_open_id
    r1 = svc.register_or_load_feishu_oauth_user(
        "ou_admin_001",
        "刘超管",
        mobile="",
        candidate_phone="13800138001",
        policy_file=str(pol_file),
    )
    assert r1["is_new_user"] is False and r1["name"] == "13800138001" and r1["level"] == "admin"
    assert find_account_by_feishu_open_id("ou_admin_001", str(pol_file)) == "13800138001"
    assert get_account_binding("13800138001", str(pol_file))["feishu_open_id"] == "ou_admin_001"

    # 2) 下次仅凭 open_id（无 mobile / 无 candidate_phone）即可秒级命中同一超管账号
    r2 = svc.register_or_load_feishu_oauth_user("ou_admin_001", "刘超管", policy_file=str(pol_file))
    assert r2["is_new_user"] is False and r2["name"] == "13800138001" and r2["level"] == "admin"

    # 3) 停用账号无论是按手机号还是按 open_id 命中均必须拦截 403
    with pytest.raises(AccountError) as e_dis:
        svc.register_or_load_feishu_oauth_user("ou_dis_003", "已停用员工", candidate_phone="13800138003", policy_file=str(pol_file))
    assert e_dis.value.status == 403

    # 4) 无 mobile 全新飞书员工 -> 确定性合规用户名 fs_<sha256[:16]> 自动注册为「用户」，审计零 PII/零 open_id
    r_new = svc.register_or_load_feishu_oauth_user("ou_fresh_999", "陈新同学", policy_file=str(pol_file))
    exp_uname = f"fs_{hashlib.sha256(b'ou_fresh_999').hexdigest()[:16]}"
    assert r_new["is_new_user"] is True
    assert r_new["name"] == exp_uname and NAME_RE.fullmatch(exp_uname)
    assert r_new["display"] == "陈新同学" and r_new["level"] == "user"
    assert find_account_by_feishu_open_id("ou_fresh_999", str(pol_file)) == exp_uname
    assert "report" in r_new["apps"] and "district" not in r_new["apps"]
    audit_txt = audit_file.read_text(encoding="utf-8")
    assert "陈新同学" in audit_txt and "ou_fresh_999" not in audit_txt

    # 再次登录同一 open_id 幂等复用，不重复建号；未设密仍保持 need_password_setup=True；停用后被拦 403
    assert r_new["need_password_setup"] is True
    assert fake.users[exp_uname]["needUpdatePassword"] is True
    r_again = svc.register_or_load_feishu_oauth_user("ou_fresh_999", "陈新同学", policy_file=str(pol_file))
    assert r_again["is_new_user"] is False and r_again["name"] == exp_uname and r_again["need_password_setup"] is True
    fake.set_forbidden(exp_uname, True)
    with pytest.raises(AccountError) as e_dis2:
        svc.register_or_load_feishu_oauth_user("ou_fresh_999", "陈新同学", policy_file=str(pol_file))
    assert e_dis2.value.status == 403


def test_password_login_lockout_setup_change_and_global_npw_interception(monkeypatch, tmp_path: Path):
    from mhero_auth.casdoor_admin import CasdoorAdmin

    # 1) CasdoorAdmin.check_password 严格发 POST /api/check-user-password 含 {"owner", "name", "password"} + Basic Auth
    captured: list[dict] = []

    def fake_raw(self, method, path, *, query=None, body=None, form=None, token="", basic_auth=None):
        captured.append({"method": method, "path": path, "body": body, "basic_auth": basic_auth})
        if body and body.get("owner") == "mhero" and body.get("name") == "13800138001" and body.get("password") == "ValidPass123":
            return {"status": "ok", "msg": ""}
        return {"status": "error", "msg": "invalid"}

    monkeypatch.setattr(CasdoorAdmin, "_raw", fake_raw)
    cd = CasdoorAdmin("http://127.0.0.1:8000", "mhero", {"client_id": "cid", "client_secret": "csec", "username": "svc", "password": "p"})
    assert cd.check_password("13800138001", "ValidPass123") is True
    assert captured[-1]["path"] == "/api/check-user-password"
    assert captured[-1]["body"]["owner"] == "mhero" and captured[-1]["basic_auth"] == ("cid", "csec")
    assert cd.check_password("13800138001", "WrongPass") is False
    assert cd.check_password("", "ValidPass123") is False

    # 2) OtpStore 密码登录 5 次输错锁定 15 分钟，过期解锁，登录成功清零
    clk = _Clock()
    store = OtpStore("k" * 40, str(tmp_path / "otp-pw.json"), clock=clk)
    for i in range(4):
        store.check_password_rate_limit("13800138001", ip="10.0.0.9")
        r = store.record_password_failure("13800138001", ip="10.0.0.9")
        assert r["locked"] is False and r["remaining_attempts"] == 4 - i
    r5 = store.record_password_failure("13800138001", ip="10.0.0.9")
    assert r5["locked"] is True and r5["retry_after"] == 900
    with pytest.raises(OtpError) as e_lk:
        store.check_password_rate_limit("+86 138-0013-8001", ip="10.0.0.9")
    assert e_lk.value.status == 429 and e_lk.value.code == "password_locked"
    # 15 分钟后自动解锁，登录成功清零
    clk.advance(901)
    store.check_password_rate_limit("13800138001", ip="10.0.0.9")
    store.record_password_failure("13800138001", ip="10.0.0.9")
    store.clear_password_failures("13800138001")
    assert store.record_password_failure("13800138001")["remaining_attempts"] == 4

    # 3) AccountService verify_password_login / complete_password_setup / change_own_password
    fake = _FakeCasdoor()
    fake.add_user("13800138001", "刘超管", "AdminPass123", need_update_password=False, phone="13800138001")
    fake.set_membership("mhero-admin", "13800138001", True)
    fake.add_user("13800138099", "停用员工", "DisPass1234", need_update_password=False, phone="13800138099")
    fake.set_forbidden("13800138099", True)

    pol_file = tmp_path / "pol.json"
    for r in ("readonly_admin", "supervisor", "store", "user"):
        save_role_template(pol_file, r, DEFAULT_ROLE_TEMPLATES[r]["apps"])
    audit_file = tmp_path / "pw-audit.log"
    svc = AccountService(fake, audit_path=str(audit_file), overrides_path="")

    ok_adm = svc.verify_password_login("+86 138-0013-8001", "AdminPass123", policy_file=str(pol_file))
    assert ok_adm["name"] == "13800138001" and ok_adm["level"] == "admin" and ok_adm["need_password_setup"] is False

    # 错误密码 / 不存在用户统一报 401 防枚举；停用报 403
    for bad_id, bad_pw in (("13800138001", "WrongPass999"), ("nonexistent_user", "WrongPass999")):
        with pytest.raises(AccountError) as e_bad:
            svc.verify_password_login(bad_id, bad_pw, policy_file=str(pol_file))
        assert e_bad.value.status == 401 and "账号或密码错误" in str(e_bad.value)
    with pytest.raises(AccountError) as e_dis:
        svc.verify_password_login("13800138099", "DisPass1234", policy_file=str(pol_file))
    assert e_dis.value.status == 403

    # 新注册用户强制设密 -> 设密后可用新密码登录 -> 自助改密
    reg = svc.register_or_load_feishu_user("13900139111", "周新人", policy_file=str(pol_file))
    assert reg["need_password_setup"] is True
    with pytest.raises(AccountError):
        svc.complete_password_setup("13900139111", "weak", actor_display="周新人")
    svc.complete_password_setup("13900139111", "StrongPass2026", actor_display="周新人")
    assert fake.users["13900139111"]["needUpdatePassword"] is False
    ok_new = svc.verify_password_login("13900139111", "StrongPass2026", policy_file=str(pol_file))
    assert ok_new["need_password_setup"] is False
    svc.change_own_password("13900139111", "StrongPass2026", "NewStrong2027", actor_display="周新人")
    assert svc.verify_password_login("13900139111", "NewStrong2027", policy_file=str(pol_file))["name"] == "13900139111"
    audit_txt = audit_file.read_text(encoding="utf-8")
    assert "StrongPass2026" not in audit_txt and "NewStrong2027" not in audit_txt and "13900139111" not in audit_txt

    # 4) Authenticator.authorize 全站 npw=True 强制拦截（浏览器 302 跳 /_auth/set-password，API 返回 403）
    sso_sec = "Z" * 48
    tok_npw = sign_sso_token(
        sso_sec,
        {"sub": "13900139111", "name": "13900139111", "dn": "周新人", "role": "user", "exp": clk() + 3600, "iat": clk(), "npw": True},
    )
    tok_ok = sign_sso_token(
        sso_sec,
        {"sub": "13900139111", "name": "13900139111", "dn": "周新人", "role": "user", "exp": clk() + 3600, "iat": clk(), "npw": False},
    )
    report_auth = Authenticator(
        AuthConfig(
            app_name="reportdb",
            mode="on",
            login_mode="feishu_otp",
            base_url="https://m-hero-after-sales-report.41box.com",
            session_secret="R" * 48,
            sso_secret=sso_sec,
            hub_url="https://sso-after-sales.m-hero.com",
            policy_file=str(pol_file),
            user_get_paths=["/*"],
            public_get_paths=["/healthz"],
            clock=clk,
        )
    )
    d_gw = report_auth.authorize(Request("GET", "/summary", {"host": GATEWAY_HOST, "accept": "text/html"}, {"mh_sso": tok_npw}, {}))
    assert d_gw.kind == "redirect" and d_gw.location == f"https://{GATEWAY_HOST}/_auth/set-password?next=%2Freport%2Fsummary"

    d_api = report_auth.authorize(Request("GET", "/api/summary", {"host": GATEWAY_HOST, "accept": "application/json"}, {"mh_sso": tok_npw}, {}))
    assert d_api.kind == "deny" and d_api.status == 403 and d_api.json_body["error"] == "password_setup_required"

    d_old = report_auth.authorize(Request("GET", "/summary", {"host": "m-hero-after-sales-report.41box.com", "accept": "text/html"}, {"mh_sso": tok_npw}, {}))
    assert d_old.kind == "redirect" and d_old.location.startswith("https://sso-after-sales.m-hero.com/_auth/set-password?next=")

    # /healthz 与 /ds/* 依然放行
    assert report_auth.authorize(Request("GET", "/healthz", {"host": GATEWAY_HOST}, {"mh_sso": tok_npw}, {})).kind == "allow"
    assert report_auth.authorize(Request("GET", "/ds/brand/logo-blue.png", {"host": GATEWAY_HOST}, {"mh_sso": tok_npw}, {})).kind == "allow"

    # 设密后 npw=False 立即放行
    assert report_auth.authorize(Request("GET", "/summary", {"host": GATEWAY_HOST, "accept": "text/html"}, {"mh_sso": tok_ok}, {})).kind == "allow"


def test_otp_purpose_isolation_and_rename_user_full_migration(tmp_path: Path):
    from mhero_auth.casdoor_admin import CasdoorAdmin
    from mhero_auth.policy import get_account_binding, find_account_by_feishu_open_id
    from mhero_auth.roles import load_overrides, write_override

    # 1) OtpStore 按 purpose 隔离：不同用途不互相触发冷却、跨用途严禁重放、小时总量共享
    clk = _Clock()
    store = OtpStore("P" * 40, str(tmp_path / "otp.json"), clock=clk, max_phone_per_hour=10)
    assert hash_otp("P" * 40, "13800138001", "111222") == hash_otp("P" * 40, "13800138001", "111222", purpose="login")
    assert hash_otp("P" * 40, "13800138001", "111222", purpose="pwd:alice") != hash_otp("P" * 40, "13800138001", "111222")

    store.check_can_send("13800138001", client_ip="10.0.0.1")
    store.record_challenge("13800138001", "111222", client_ip="10.0.0.1")
    # 刚用 login 发过码，立即申请 pwd:13800138001 不被登录 60s 冷却拦截
    store.check_can_send("13800138001", client_ip="10.0.0.1", purpose="pwd:13800138001")
    store.record_challenge("13800138001", "333444", client_ip="10.0.0.1", purpose="pwd:13800138001")
    # 登录码不能用于 pwd 用途，pwd 码不能用于 login 或 bind 用途
    with pytest.raises(OtpError):
        store.verify_challenge("13800138001", "111222", purpose="pwd:13800138001")
    with pytest.raises(OtpError):
        store.verify_challenge("13800138001", "333444", purpose="login")
    with pytest.raises(OtpError):
        store.verify_challenge("13800138001", "333444", purpose="bind:13800138001")
    # 对应 purpose 验证通过且一次即焚
    assert store.verify_challenge("13800138001", "333444", purpose="pwd:13800138001")["ok"] is True
    with pytest.raises(OtpError):
        store.verify_challenge("13800138001", "333444", purpose="pwd:13800138001")

    # 2) CasdoorAdmin.rename_user API 契约验证：更新 columns 不含 password，且迁移所有角色
    mem_users = {"fs_abc12345678901": {"owner": "mhero", "name": "fs_abc12345678901", "displayName": "张测试", "phone": ""}}
    mem_roles = {
        "mhero-supervisor": {"owner": "mhero", "name": "mhero-supervisor", "users": ["mhero/fs_abc12345678901", "mhero/other"]},
        "mhero-app-report": {"owner": "mhero", "name": "mhero-app-report", "users": ["mhero/fs_abc12345678901"]},
    }
    adm = CasdoorAdmin("http://127.0.0.1:8000", "mhero", {"client_id": "c", "client_secret": "s", "username": "u", "password": "p"})

    def fake_api(method, path, *, query=None, body=None, form=None):
        if path == "/api/get-user":
            nm = (query or {}).get("id", "").split("/", 1)[-1]
            return dict(mem_users[nm]) if nm in mem_users else None
        if path == "/api/update-user":
            old_n = (query or {}).get("id", "").split("/", 1)[-1]
            assert "password" not in str((query or {}).get("columns") or "")
            rec = mem_users.pop(old_n)
            rec.update({"name": body["name"], "phone": body.get("phone", ""), "countryCode": body.get("countryCode", "")})
            mem_users[rec["name"]] = rec
            return True
        if path == "/api/get-roles":
            return [dict(r, users=list(r["users"])) for r in mem_roles.values()]
        if path == "/api/update-role":
            rname = (query or {}).get("id", "").split("/", 1)[-1]
            mem_roles[rname] = dict(body)
            return True
        return None

    adm._api = fake_api
    adm.rename_user("fs_abc12345678901", "13900139888", phone="13900139888", country_code="CN")
    assert "13900139888" in mem_users and "fs_abc12345678901" not in mem_users
    assert "mhero/13900139888" in mem_roles["mhero-supervisor"]["users"]
    assert "mhero/fs_abc12345678901" not in mem_roles["mhero-supervisor"]["users"]
    assert "mhero/13900139888" in mem_roles["mhero-app-report"]["users"]

    # 3) roles.rename_override_user & policy.rename_account_binding & AccountService 全链路迁移
    ov_path = str(tmp_path / "ov.json")
    pol_path = str(tmp_path / "pol.json")
    rev_path = str(tmp_path / "rev.json")
    aud_path = str(tmp_path / "aud.log")
    for r in ("readonly_admin", "supervisor", "store", "user"):
        save_role_template(pol_path, r, DEFAULT_ROLE_TEMPLATES[r]["apps"])
    write_override(ov_path, "fs_0011223344556677", "nss", "readonly_admin")
    save_account_binding(
        pol_path,
        "fs_0011223344556677",
        regions=["华南区"],
        use_template_apps=False,
        custom_apps=["report", "nss", "hub"],
        global_role="supervisor",
        readonly_apps=["nss"],
        feishu_open_id="ou_fs_user_1",
    )

    fake = _FakeCasdoor()
    fake.add_user("fs_0011223344556677", "飞书用户", "OrigPass1234", need_update_password=False, phone="")
    fake.set_membership("mhero-supervisor", "fs_0011223344556677", True)
    fake.set_membership("mhero-app-report", "fs_0011223344556677", True)
    fake.add_user("13800138002", "他人账号", "OtherPass123", need_update_password=False, phone="13800138002")
    save_account_binding(pol_path, "13800138002", feishu_open_id="ou_other_person")

    svc = AccountService(fake, audit_path=aud_path, revoke_path=rev_path, overrides_path=ov_path, clock=clk)
    assert svc.get_account_phone("fs_0011223344556677") == ""
    assert any(r["name"] == "13800138002" and r["phone"] == "13800138002" for r in svc.snapshot())

    # 冲突拦截 409（已被他人占用手机号 / 飞书 open_id 关联他人）
    with pytest.raises(AccountError) as e_dup:
        svc.check_can_bind_phone("fs_0011223344556677", "13800138002", policy_file=pol_path)
    assert e_dup.value.status == 409
    with pytest.raises(AccountError) as e_oid:
        svc.check_can_bind_phone("fs_0011223344556677", "13900139777", policy_file=pol_path, verified_open_id="ou_other_person")
    assert e_oid.value.status == 409

    # 执行换绑：Casdoor 重命名 + 角色/policy/overrides 迁移 + 旧账号 force_logout + 零手机号审计
    res = svc.change_own_phone(
        "fs_0011223344556677",
        "13900139777",
        verified_open_id="ou_fs_user_1",
        feishu_name="李换绑",
        policy_file=pol_path,
    )
    assert res["old_name"] == "fs_0011223344556677" and res["name"] == "13900139777" and res["display"] == "李换绑"
    assert res["level"] == "supervisor" and "report" in res["apps"] and "nss" in res["apps"]
    assert svc.get_account_phone("13900139777") == "13900139777"
    assert fake.check_password("13900139777", "OrigPass1234") is True
    assert load_overrides(ov_path).get("13900139777") == {"nss": "readonly_admin"}
    assert "fs_0011223344556677" not in load_overrides(ov_path)
    assert stat.S_IMODE(os.stat(ov_path).st_mode) == 0o600
    b_new = get_account_binding("13900139777", pol_path)
    assert b_new["regions"] == ["华南区"] and b_new["readonly_apps"] == ["nss"] and b_new["feishu_open_id"] == "ou_fs_user_1"
    assert find_account_by_feishu_open_id("ou_fs_user_1", pol_path) == "13900139777"
    rev_doc = json.loads(Path(rev_path).read_text(encoding="utf-8"))
    assert "fs_0011223344556677" in rev_doc

    # 免原密码 OTP 改密 + 审计零敏感泄露
    svc.change_own_password_by_otp("13900139777", "OtpReset2027", actor_display="李换绑")
    assert fake.check_password("13900139777", "OtpReset2027") is True
    # 同号再绑被 400 拒绝
    with pytest.raises(AccountError) as e_same:
        svc.check_can_bind_phone("13900139777", "13900139777", policy_file=pol_path)
    assert e_same.value.status == 400
    aud_txt = Path(aud_path).read_text(encoding="utf-8")
    assert "13900139777" not in aud_txt and "OtpReset2027" not in aud_txt and "OrigPass1234" not in aud_txt

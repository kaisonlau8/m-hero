"""Stage 1 五级角色（含 store 门店）、权限模板引擎、作用域助手与用户栏隐私单测。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from fakes import FakeCasdoor
from mhero_auth import (
    APP_ROLE_LABEL,
    CANONICAL_REGIONS,
    DEFAULT_ROLE_TEMPLATES,
    LEVEL_ROLE_SUFFIX,
    RANK,
    ROLE_LABEL,
    ROLES,
    AuthConfig,
    Authenticator,
    Session,
    delete_account_binding,
    get_account_binding,
    get_role_template_apps,
    load_policy,
    normalize_region,
    policy_file_exists,
    policy_path,
    resolve_effective_apps,
    resolve_store_names,
    resolve_supervisor_regions,
    save_account_binding,
    save_role_template,
)
from mhero_auth.accounts import AccountService
from mhero_auth.asgi import AuthMiddleware
from mhero_auth.casdoor_admin import ROLE_STORE, CasdoorAdmin
from mhero_auth.policy import PolicyUnavailable
from mhero_auth.userbar import userbar_html
from test_core import R, login, sess_cookie


def _write_store_fixtures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    sg_path = tmp_path / "store_groups.json"
    sg_path.write_text(json.dumps({
        "stores": [
            {
                "code": "MSCHUB002",
                "name": "猛士汽车武汉光谷用户中心",
                "region": "华中区",
                "status": "active",
                "supervisor_name": "许三林",
                "legacy_code": "OLDHUB02",
            },
            {
                "code": "MSCSHS001",
                "name": "猛士汽车上海浦东用户中心",
                "region": "华东区",
                "status": "active",
                "supervisor_name": "陈督导",
            },
        ],
        "store_mappings": {},
        "segments": [],
    }, ensure_ascii=False), encoding="utf-8")

    contacts_path = tmp_path / "store_directory.json"
    contacts_path.write_text(json.dumps({
        "supervisors": [
            {"name": "许三林", "phone": "18100001111", "managed_regions": ["华中区", "华南区"]},
            {"name": "陈督导", "phone": "18100002222", "managed_regions": ["华东"]},
        ],
        "stores": [
            {
                "code": "MSCHUB002",
                "name": "猛士汽车武汉光谷用户中心",
                "region": "华中区",
                "status": "active",
                "supervisor": {"name": "许三林", "phone": "18100001111"},
                "service_managers": [{"name": "金铃伟", "phone": "13500002222"}],
            }
        ],
    }, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(sg_path))
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(tmp_path / "missing_groups.sqlite3"))
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(contacts_path))
    return sg_path, contacts_path


def test_five_tier_role_constants():
    assert ROLES == ("admin", "readonly_admin", "supervisor", "store", "user")
    assert ROLE_LABEL["store"] == "门店"
    assert APP_ROLE_LABEL["store"] == "门店"
    assert LEVEL_ROLE_SUFFIX["store"] == "store"
    assert ROLE_STORE == "store"
    assert RANK["user"] < RANK["store"] < RANK["supervisor"] < RANK["readonly_admin"] < RANK["admin"]


def test_casdoor_admin_ensure_role_and_store_membership(monkeypatch):
    created: list[str] = []
    roles_db: dict[str, dict] = {
        "mhero-admin": {"name": "mhero-admin", "users": []},
    }

    c = CasdoorAdmin("http://127.0.0.1:8000", "mhero", {
        "client_id": "id", "client_secret": "sec", "username": "svc", "password": "pw",
    })

    def fake_api(method, path, *, query=None, body=None, form=None):
        if path == "/api/get-roles":
            return list(roles_db.values())
        if path == "/api/add-role":
            roles_db[body["name"]] = dict(body)
            created.append(body["name"])
            return True
        if path == "/api/update-role":
            roles_db[body["name"]] = dict(body)
            return True
        return {}

    monkeypatch.setattr(c, "_api", fake_api)

    # Removing from absent mhero-store is a safe no-op
    assert c.set_membership("mhero-store", "store01", False) is False
    # Adding to absent mhero-store auto-creates role idempotently
    assert c.set_membership("mhero-store", "store01", True) is True
    assert "mhero-store" in created
    assert "mhero/store01" in roles_db["mhero-store"]["users"]
    # Second ensure_role is idempotent no-op
    assert c.ensure_role("mhero-store", "门店") is False


def test_account_service_store_level_roundtrip(tmp_path):
    f = FakeCasdoor()
    f.seed("boss", "admin")
    svc = AccountService(
        f,
        audit_path=str(tmp_path / "audit.log"),
        revoke_path=str(tmp_path / "rv.json"),
        overrides_path=str(tmp_path / "ov.json"),
    )
    svc.create("boss", "shop01", "武汉光谷店账号", "StrongPass123", "store", ["report", "contacts"])
    rows = {r["name"]: r for r in svc.snapshot()}
    assert rows["shop01"]["level"] == "store"
    assert "shop01" in f.roles["mhero-store"]

    # Switch store -> supervisor -> user -> store cleanly
    svc.set_level("boss", "shop01", "supervisor")
    assert {r["name"]: r for r in svc.snapshot()}["shop01"]["level"] == "supervisor"
    assert "shop01" not in f.roles["mhero-store"]
    svc.set_level("boss", "shop01", "store")
    assert {r["name"]: r for r in svc.snapshot()}["shop01"]["level"] == "store"


def test_policy_path_derivation_and_atomic_storage(tmp_path):
    assert policy_path({}) == ""
    ov = str(tmp_path / "auth-role-overrides.json")
    derived = policy_path({"MHERO_AUTH_ROLE_OVERRIDES_FILE": ov})
    assert derived == str(tmp_path / "permissions-policy.json")
    explicit = str(tmp_path / "custom-policy.json")
    assert policy_path({"MHERO_AUTH_POLICY_FILE": explicit, "MHERO_AUTH_ROLE_OVERRIDES_FILE": ov}) == explicit
    assert policy_file_exists(derived) is False

    # Default role templates match spec
    assert DEFAULT_ROLE_TEMPLATES["admin"]["apps"] == ["district", "contacts", "groups", "heroclaw", "cleaner", "report", "nss", "accident", "vip"]
    assert DEFAULT_ROLE_TEMPLATES["readonly_admin"]["apps"] == ["district", "contacts", "groups", "heroclaw", "cleaner", "report", "nss", "accident", "vip"]
    assert DEFAULT_ROLE_TEMPLATES["supervisor"]["apps"] == ["contacts", "groups", "cleaner", "report", "nss", "accident", "vip"]
    assert DEFAULT_ROLE_TEMPLATES["store"]["apps"] == ["contacts", "cleaner", "report", "nss", "accident", "vip"]
    assert DEFAULT_ROLE_TEMPLATES["user"]["apps"] == ["contacts", "cleaner", "report", "nss", "accident", "vip"]
    assert CANONICAL_REGIONS == ("华北区", "华东区", "华南区", "华中区", "西南区", "西北区")
    assert normalize_region("华东") == "华东区"
    assert normalize_region("华中1区") == "华中区"

    # Atomic save + 0600 permissions + no leftover tmp files
    save_role_template(derived, "store", ["contacts", "report", "vip"])
    assert policy_file_exists(derived) is True
    assert oct(Path(derived).stat().st_mode & 0o777) == "0o600"
    assert not [x for x in tmp_path.iterdir() if x.name.startswith(".policy-")]
    assert get_role_template_apps("store", derived) == ["contacts", "report", "vip"]

    # Account binding roundtrip
    save_account_binding(
        derived, "Store_One",
        regions=["华东", "华中2区"],
        store_codes=["mschub002", "MSCSHS001"],
        use_template_apps=False,
        custom_apps=["report"],
    )
    b = get_account_binding("store_one", derived)
    assert b == {
        "regions": ["华东区", "华中区"],
        "store_codes": ["MSCHUB002", "MSCSHS001"],
        "use_template_apps": False,
        "custom_apps": ["report"],
    }
    assert resolve_effective_apps("store_one", "store", path=derived) == ("report", "hub")
    assert resolve_effective_apps("store_two", "store", path=derived) == ("contacts", "report", "vip", "hub")

    delete_account_binding(derived, "store_one")
    assert get_account_binding("store_one", derived)["store_codes"] == []

    # Corrupt policy file -> PolicyUnavailable & fail-safe empty apps for non-admin
    Path(derived).write_text("{broken", encoding="utf-8")
    with pytest.raises(PolicyUnavailable):
        load_policy(derived)
    assert resolve_effective_apps("store_two", "store", path=derived) == ()
    assert "report" in resolve_effective_apps("boss", "admin", global_admin=True, path=derived)
    with pytest.raises(ValueError):
        save_role_template(derived, "store", ["report"])


def test_contacts_linkage_and_session_scope_helpers(tmp_path, monkeypatch):
    _write_store_fixtures(tmp_path, monkeypatch)
    pol = str(tmp_path / "permissions-policy.json")

    # Auto-match supervisor regions from store_groups + contacts directory (merges 华中区 + 华南区)
    assert resolve_supervisor_regions("18100001111", "许三林") == ("华南区", "华中区")
    assert resolve_supervisor_regions("18100002222", "陈督导") == ("华东区",)
    # Explicit regions override contacts auto-match
    assert resolve_supervisor_regions("18100001111", "许三林", ["西北"]) == ("西北区",)
    # Store names resolution
    assert resolve_store_names(["mschub002", "UNKNOWN9"]) == ("猛士汽车武汉光谷用户中心", "UNKNOWN9")

    # Session role & scope assertions across all 5 roles
    s_admin = Session("1", "boss", "总管", "", "admin", 9e9, ga=True)
    s_ro = Session("2", "ro", "只读", "", "readonly_admin", 9e9, gr=True)
    s_sup = Session("3", "sup", "许三林", "", "supervisor", 9e9, regions=("华中区",))
    s_store = Session("4", "st", "光谷店", "", "store", 9e9, store_codes=("MSCHUB002",), store_names=("猛士汽车武汉光谷用户中心",))
    s_user = Session("5", "u", "访客", "", "user", 9e9)

    assert s_admin.is_admin and s_admin.can_write and s_admin.can_write_global and s_admin.can_view_config and s_admin.can_view_details
    assert s_admin.can_write_region("华北区") and s_admin.can_write_store("MSCSHS001") and s_admin.can_read_store("MSCSHS001")

    assert s_ro.is_readonly_admin and not s_ro.can_write and not s_ro.can_write_global and s_ro.can_view_config and s_ro.can_view_details
    assert not s_ro.can_write_region("华中区") and not s_ro.can_write_store("MSCHUB002") and s_ro.can_read_store("MSCSHS001")

    assert s_sup.is_supervisor and s_sup.can_write and not s_sup.can_write_global and not s_sup.can_view_config and s_sup.can_view_details
    assert s_sup.can_write_region("华中") and s_sup.can_write_region("华中1区") and not s_sup.can_write_region("华东区")
    assert s_sup.can_write_store("MSCHUB002") and s_sup.can_write_store("OLDHUB02") and not s_sup.can_write_store("MSCSHS001")
    assert s_sup.can_read_store("MSCSHS001")

    assert s_store.is_store and not s_store.can_write and not s_store.can_write_global and not s_store.can_view_config and s_store.can_view_details
    assert not s_store.can_write_region("华中区") and not s_store.can_write_store("MSCHUB002")
    assert s_store.can_read_store("MSCHUB002") and s_store.can_read_store("oldhub02") and not s_store.can_read_store("MSCSHS001")

    assert s_user.is_user and not s_user.can_write and not s_user.can_write_global and not s_user.can_view_config and not s_user.can_view_details
    assert not s_user.can_read_store("MSCHUB002")

    # Verify policy_file_exists stays clean
    assert not policy_file_exists(pol)


def test_realtime_policy_enforcement_five_roles_and_me_endpoint(env, oidc, tmp_path, monkeypatch):
    _write_store_fixtures(tmp_path, monkeypatch)
    ov = str(tmp_path / "auth-role-overrides.json")
    pol = str(tmp_path / "permissions-policy.json")
    # Initialize default policy file on disk
    save_account_binding(pol, "shop01", store_codes=["MSCHUB002"])

    base_env = {**env, "MHERO_AUTH_ROLE_OVERRIDES_FILE": ov}

    # 1) Store user: allowed report/hub GET (even with default read_role="supervisor"), denied admin_paths/POST/groups/district
    a_report = Authenticator(AuthConfig.from_env(
        "reportdb", env=base_env, admin_paths=["/admin/*"], supervisor_write_paths=["/api/exemptions"],
    ))
    a_groups = Authenticator(AuthConfig.from_env("groups", env=base_env))
    a_hub = Authenticator(AuthConfig.from_env("hub", env=base_env, account_paths=["/admin/accounts*"], user_get_paths=["/*"]))

    cb_store = login(a_report, oidc, {"name": "shop01", "displayName": "光谷门店", "roles": [{"name": "mhero-store"}]})
    assert cb_store.kind == "redirect"
    c_store = sess_cookie(a_report, cb_store)

    d_get = a_report.authorize(R("GET", "/stores/MSCHUB002", cookies=c_store))
    assert d_get.kind == "allow"
    assert d_get.session.is_store and d_get.session.store_codes == ("MSCHUB002",)
    assert d_get.session.store_names == ("猛士汽车武汉光谷用户中心",)
    assert d_get.session.can_read_store("MSCHUB002") and not d_get.session.can_read_store("MSCSHS001")
    # admin_paths GET denied for store; POST denied for store (even on supervisor_write_paths)
    assert a_report.authorize(R("GET", "/admin/rules", cookies=c_store)).status == 403
    assert a_report.authorize(R("POST", "/api/exemptions", cookies=c_store, headers={"Origin": a_report.cfg.base_url})).status == 403

    # /_auth/me exposes new RBAC scope fields
    me = a_report.authorize(R("GET", "/_auth/me", cookies=c_store))
    assert me.status == 200
    assert me.json_body["role"] == "store"
    assert me.json_body["store_codes"] == ["MSCHUB002"]
    assert me.json_body["store_names"] == ["猛士汽车武汉光谷用户中心"]
    assert me.json_body["can_write"] is False
    assert me.json_body["can_view_config"] is False
    assert me.json_body["can_view_details"] is True

    # Store user denied groups (default store template hides groups) -> 403 _no_app
    cb_store_grp = login(a_groups, oidc, {"name": "shop01", "displayName": "光谷门店", "roles": [{"name": "mhero-store"}]})
    assert cb_store_grp.status == 403 and cb_store_grp.json_body["error"] == "no access to this system"

    # Real-time template update takes effect WITHOUT re-login!
    save_role_template(pol, "store", ["contacts", "cleaner", "nss", "accident", "vip"])  # remove report
    d_revoked = a_report.authorize(R("GET", "/stores/MSCHUB002", cookies=c_store))
    assert d_revoked.status == 403 and d_revoked.json_body["error"] == "no access to this system"

    # Custom apps override restores report without re-login
    save_account_binding(pol, "shop01", use_template_apps=False, custom_apps=["report"])
    assert a_report.authorize(R("GET", "/stores/MSCHUB002", cookies=c_store)).kind == "allow"

    # Hub always allows logged-in accounts even with custom_apps=[]
    save_account_binding(pol, "u_empty", use_template_apps=False, custom_apps=[])
    cb_hub = login(a_hub, oidc, {"name": "u_empty", "displayName": "普通用户", "roles": []})
    assert cb_hub.kind == "redirect"
    assert a_hub.authorize(R("GET", "/", cookies=sess_cookie(a_hub, cb_hub))).kind == "allow"

    # 2) Supervisor auto-linked to contacts regions & blocked from district by default template
    a_dist = Authenticator(AuthConfig.from_env("district", env=base_env))
    assert login(a_dist, oidc, {"name": "18100001111", "displayName": "许三林", "roles": [{"name": "mhero-supervisor"}]}).status == 403

    cb_sup = login(a_report, oidc, {"name": "18100001111", "displayName": "许三林", "roles": [{"name": "mhero-supervisor"}]})
    c_sup = sess_cookie(a_report, cb_sup)
    d_sup = a_report.authorize(R("GET", "/stores/MSCHUB002", cookies=c_sup))
    assert d_sup.kind == "allow"
    assert d_sup.session.regions == ("华南区", "华中区")
    assert d_sup.session.can_write_region("华中") is True
    assert d_sup.session.can_write_region("华东区") is False
    assert a_report.authorize(R("GET", "/admin/rules", cookies=c_sup)).status == 403
    assert a_report.authorize(R("POST", "/api/exemptions", cookies=c_sup, headers={"Origin": a_report.cfg.base_url})).kind == "allow"


def test_userbar_hides_phones_and_renders_scope_badges(env, tmp_path, monkeypatch):
    _write_store_fixtures(tmp_path, monkeypatch)
    cfg = AuthConfig.from_env("hub", env=env)

    # 1) Display == raw 11-digit phone -> resolves real name from contacts, ZERO phone digits
    s_phone = Session("1", "18100001111", "18100001111", "", "supervisor", 9e9, regions=("华中区", "华南区"))
    html1 = userbar_html(s_phone, cfg, "on")
    assert "许三林" in html1
    assert "18100001111" not in html1 and "181****1111" not in html1
    assert "华中区等2区" in html1
    assert "▼" not in html1 and "▾" not in html1

    # 2) Unresolvable raw or masked phone -> never leaks phone or masked phone
    s_unknown_phone = Session("2", "13900009999", "139****9999", "", "user", 9e9)
    html2 = userbar_html(s_unknown_phone, cfg, "on")
    assert "13900009999" not in html2 and "139****9999" not in html2
    assert "用户" in html2

    # 3) Parenthetical phone stripped cleanly
    s_paren = Session("3", "zhangsan", "张三(13800138000)", "", "supervisor", 9e9, regions=("华东区",))
    html3 = userbar_html(s_paren, cfg, "on")
    assert "张三" in html3 and "13800138000" not in html3 and "华东区" in html3

    # 4) Store role scope badges (single store short name vs multi-store count)
    s_store1 = Session("4", "st1", "王店长", "", "store", 9e9, store_codes=("MSCHUB002",), store_names=("猛士汽车武汉光谷用户中心",))
    html4 = userbar_html(s_store1, cfg, "on")
    assert "王店长" in html4 and "门店" in html4 and "武汉光谷用户中心" in html4

    s_store2 = Session("5", "st2", "集团运营", "", "store", 9e9, store_codes=("MSCHUB002", "MSCSHS001"), store_names=("猛士汽车武汉光谷用户中心", "猛士汽车上海浦东用户中心"))
    html5 = userbar_html(s_store2, cfg, "on")
    assert "2家门店" in html5


def test_asgi_adapter_injects_session_with_scope_methods(env, oidc, tmp_path, monkeypatch):
    _write_store_fixtures(tmp_path, monkeypatch)
    pol = str(tmp_path / "permissions-policy.json")
    save_account_binding(pol, "shop01", store_codes=["MSCHUB002"])

    captured = {}

    async def inner(scope, receive, send):
        captured["session"] = scope["state"]["mhero_session"]
        captured["user"] = scope["state"]["mhero_user"]
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = AuthMiddleware(inner, "reportdb", env={**env, "MHERO_AUTH_POLICY_FILE": pol})
    cb = login(mw.auth, oidc, {"name": "shop01", "displayName": "光谷门店", "roles": [{"name": "mhero-store"}]})
    cookie_hdr = cb.set_cookies[0].split(";", 1)[0].encode()

    sent = []
    async def send(msg):
        sent.append(msg)

    async def receive():
        return {"type": "http.request", "body": b""}

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/stores/MSCHUB002",
        "query_string": b"",
        "headers": [(b"cookie", cookie_hdr)],
        "client": ("203.0.113.5", 12345),
    }
    asyncio.run(mw(scope, receive, send))
    assert sent[0]["status"] == 200
    assert captured["session"] is captured["user"]
    assert captured["session"].is_store is True
    assert captured["session"].can_read_store("MSCHUB002") is True

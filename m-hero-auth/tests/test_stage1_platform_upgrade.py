"""Stage 1 平台底座单测：sign_action_token / grant_readonly_apps / 飞书卡片按钮 / 改名 / feedback.js 契约。"""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

import pytest

from mhero_auth import (
    AuthConfig,
    Authenticator,
    Request,
    grant_readonly_apps,
    mint_sso_ticket,
    sign_action_token,
    sign_sso_token,
    verify_action_token,
    verify_sso_ticket,
    verify_sso_token,
)
from mhero_auth.heroclaw import (
    HeroClawClient,
    build_card_action_blocks,
    build_feishu_card,
    format_buttons_fallback_text,
)
from mhero_auth.policy import save_role_template
from mhero_auth.roles import load_overrides


def test_action_token_sign_verify_expiry_tamper_and_domain_separation():
    sec = "s" * 64
    now = 1_750_000_000.0
    tok = sign_action_token(
        sec,
        "perm_approve",
        "req_101",
        ttl=72 * 3600,
        extra={"applicant": "13800001111", "apps": ["district"]},
        now=now,
    )
    assert "." in tok

    ok = verify_action_token(
        sec,
        tok,
        expected_action="perm_approve",
        expected_target="req_101",
        now=now + 100,
    )
    assert ok is not None
    assert ok["action"] == "perm_approve"
    assert ok["target_id"] == "req_101"
    assert ok["extra"] == {"applicant": "13800001111", "apps": ["district"]}

    # action / target 不匹配立即拒绝
    assert verify_action_token(sec, tok, expected_action="perm_reject", now=now + 100) is None
    assert verify_action_token(sec, tok, expected_target="req_999", now=now + 100) is None

    # 过期拒绝
    assert verify_action_token(sec, tok, now=now + 72 * 3600 + 1) is None

    # 密钥错误或密文篡改拒绝
    assert verify_action_token("x" * 64, tok, now=now + 10) is None
    body, sig = tok.rsplit(".", 1)
    bad_sig = ("A" if sig[0] != "A" else "B") + sig[1:]
    assert verify_action_token(sec, body + "." + bad_sig, now=now + 10) is None

    # 严格域隔离：SSO token / ticket 绝不能混充 action token，反之亦然
    sso_tok = sign_sso_token(sec, {"sub": "u1", "name": "u1", "exp": now + 3600})
    ticket = mint_sso_ticket(sec, {"sub": "u1", "name": "u1"}, ttl=60, now=now)
    assert verify_action_token(sec, sso_tok, now=now + 10) is None
    assert verify_action_token(sec, ticket, now=now + 10) is None
    assert verify_sso_token(sec, tok, now=now + 10) is None
    assert verify_sso_ticket(sec, tok, now=now + 10) is None


def test_grant_readonly_apps_enforces_strict_readonly_without_downgrading_existing(tmp_path: Path):
    pol = tmp_path / "permissions-policy.json"
    ov = tmp_path / "auth-role-overrides.json"
    save_role_template(str(pol), "supervisor", ["contacts", "cleaner", "report", "nss", "accident", "vip"])
    save_role_template(str(pol), "user", ["contacts", "report"])
    save_role_template(str(pol), "store", ["contacts", "report"])

    # 1) 督导叠加申请 district、heroclaw、groups 只读权限：保留既有系统，新系统精确写入只读约束
    res_sup = grant_readonly_apps(
        str(pol),
        "13800001001",
        ["district", "heroclaw", "groups"],
        current_role="supervisor",
        overrides_path=str(ov),
    )
    assert set(["contacts", "cleaner", "report", "nss", "accident", "vip", "district", "heroclaw", "groups", "hub"]).issubset(set(res_sup["apps"]))
    assert res_sup["added_apps"] == ["district", "groups", "heroclaw"]
    assert set(res_sup["readonly_apps"]) == {"district", "groups", "heroclaw"}
    assert res_sup["overrides_written"] == {"district": "readonly_admin", "groups": "readonly_admin", "heroclaw": "readonly_admin"}
    assert load_overrides(str(ov))["13800001001"] == {"district": "readonly_admin", "groups": "readonly_admin", "heroclaw": "readonly_admin"}

    # 端到端通过 Authenticator 校验：督导对新开通的 groups（虽有 supervisor_write_paths=['/*']）与 district 仅可读、严禁写；既有 cleaner 仍可写
    sso_sec = "k" * 48
    now = 1_750_000_000.0
    sup_sso = sign_sso_token(
        sso_sec,
        {"sub": "13800001001", "name": "13800001001", "dn": "张督导", "role": "supervisor", "ga": False, "gr": False, "iat": now, "exp": now + 3600},
    )

    def _mk_auth(app_name: str, **extra):
        return Authenticator(
            AuthConfig(
                app_name=app_name,
                mode="on",
                login_mode="feishu_otp",
                base_url=f"https://sso-after-sales.m-hero.com/{app_name}",
                session_secret="S" * 48,
                sso_secret=sso_sec,
                policy_file=str(pol),
                overrides_file=str(ov),
                clock=lambda: now + 10,
                **extra,
            )
        )

    groups_auth = _mk_auth("groups", read_role="user", write_role="supervisor", user_get_paths=["/*"], supervisor_write_paths=["/*"])
    d_grp_get = groups_auth.authorize(Request("GET", "/entities", {"accept": "text/html"}, {"mh_sso": sup_sso}, {}))
    assert d_grp_get.kind == "allow" and d_grp_get.session.role == "readonly_admin" and not d_grp_get.session.can_write
    d_grp_post = groups_auth.authorize(Request("POST", "/api/entities", {"accept": "application/json"}, {"mh_sso": sup_sso}, {}))
    assert d_grp_post.kind == "deny" and d_grp_post.status == 403

    dms_auth = _mk_auth("district", read_role="supervisor", write_role="admin")
    assert dms_auth.authorize(Request("GET", "/", {"accept": "text/html"}, {"mh_sso": sup_sso}, {})).kind == "allow"
    assert dms_auth.authorize(Request("POST", "/api/crawl", {"accept": "application/json"}, {"mh_sso": sup_sso}, {})).status == 403

    cleaner_auth = _mk_auth("cleaner", read_role="supervisor", write_role="supervisor", supervisor_write_paths=["/*"])
    d_cl_post = cleaner_auth.authorize(Request("POST", "/api/mark", {"accept": "application/json"}, {"mh_sso": sup_sso}, {}))
    assert d_cl_post.kind == "allow" and d_cl_post.session.role == "supervisor" and d_cl_post.session.can_write

    # 2) 普通用户（user）申请 nss 与 district 只读：nss 保持 user（不越权提权看明细），district 可 GET 只读但严禁 POST
    res_usr = grant_readonly_apps(
        str(pol),
        "13800002002",
        ["nss", "district"],
        current_role="user",
        overrides_path=str(ov),
    )
    assert set(["contacts", "report", "nss", "district", "hub"]).issubset(set(res_usr["apps"]))
    assert res_usr["overrides_written"] == {"district": "readonly_admin", "nss": "user"}

    usr_sso = sign_sso_token(
        sso_sec,
        {"sub": "13800002002", "name": "13800002002", "dn": "李用户", "role": "user", "ga": False, "gr": False, "iat": now, "exp": now + 3600},
    )
    nss_auth = _mk_auth("nss", read_role="user", write_role="admin", user_get_paths=["/*"])
    d_nss_get = nss_auth.authorize(Request("GET", "/", {"accept": "text/html"}, {"mh_sso": usr_sso}, {}))
    assert d_nss_get.kind == "allow" and d_nss_get.session.role == "user" and not d_nss_get.session.can_view_details
    assert nss_auth.authorize(Request("POST", "/api/send", {"accept": "application/json"}, {"mh_sso": usr_sso}, {})).status == 403
    assert dms_auth.authorize(Request("GET", "/", {"accept": "text/html"}, {"mh_sso": usr_sso}, {})).kind == "allow"
    assert dms_auth.authorize(Request("POST", "/api/crawl", {"accept": "application/json"}, {"mh_sso": usr_sso}, {})).status == 403

    # 3) 即使没有 overrides_file，仅靠 permissions-policy.json 的 readonly_apps 也必须强制阻断写入
    groups_auth_no_ov = Authenticator(
        AuthConfig(
            app_name="groups",
            mode="on",
            login_mode="feishu_otp",
            base_url="https://sso-after-sales.m-hero.com/segments",
            session_secret="S" * 48,
            sso_secret=sso_sec,
            policy_file=str(pol),
            overrides_file="",
            read_role="user",
            write_role="supervisor",
            user_get_paths=["/*"],
            supervisor_write_paths=["/*"],
            clock=lambda: now + 10,
        )
    )
    assert groups_auth_no_ov.authorize(Request("POST", "/api/entities", {"accept": "application/json"}, {"mh_sso": sup_sso}, {})).status == 403


def test_feishu_card_buttons_multi_row_auto_detail_and_client_passthrough(monkeypatch):
    # 1) 4 个按钮自动按 3+1 分行，且全部携带 multi_url + 正确按钮样式 + 新系统名称页脚
    btns = [
        {"label": "同意", "url": "https://sso-after-sales.m-hero.com/approve?t=1", "type": "primary"},
        {"label": "驳回", "url": "https://sso-after-sales.m-hero.com/reject?t=1", "type": "danger"},
        {"label": "查看详情", "url": "/report/admin/exemptions", "type": "default"},
        {"label": "导出清单", "url": "/report/export", "type": "default"},
    ]
    blocks = build_card_action_blocks(btns, max_per_row=3, base_url="https://sso-after-sales.m-hero.com")
    assert len(blocks) == 2
    assert len(blocks[0]["actions"]) == 3
    assert len(blocks[1]["actions"]) == 1
    assert blocks[0]["actions"][0]["type"] == "primary"
    assert blocks[0]["actions"][1]["type"] == "danger"
    assert blocks[0]["actions"][2]["type"] == "default"
    assert blocks[0]["actions"][0]["multi_url"] == {
        "url": "https://sso-after-sales.m-hero.com/approve?t=1",
        "pc_url": "https://sso-after-sales.m-hero.com/approve?t=1",
        "android_url": "https://sso-after-sales.m-hero.com/approve?t=1",
        "ios_url": "https://sso-after-sales.m-hero.com/approve?t=1",
    }

    card = build_feishu_card("豁免审批提醒", "华东区提交 1 条豁免单，请审批。", buttons=btns)
    action_elems = [e for e in card["elements"] if e.get("tag") == "action"]
    assert len(action_elems) == 2
    note_elem = card["elements"][-1]
    assert note_elem["tag"] == "note"
    assert "猛士售后智能管理" in note_elem["elements"][0]["content"]
    assert "猛士服务运营" not in json.dumps(card, ensure_ascii=False)

    # 2) 未传 buttons 但传 detail_url（或正文末尾含系统链接）时自动渲染 [查看详情] 并剥离裸 URL
    card_auto = build_feishu_card(
        "待处理提醒",
        "华中区有 2 条待关联门店。\nhttps://sso-after-sales.m-hero.com/segments/mappings?status=pending",
    )
    assert "https://sso-after-sales.m-hero.com/segments/mappings" not in card_auto["elements"][0]["text"]["content"]
    btn0 = card_auto["elements"][1]["actions"][0]
    assert btn0["text"]["content"] == "查看详情"
    assert btn0["type"] == "primary"
    assert btn0["multi_url"]["pc_url"] == "https://sso-after-sales.m-hero.com/segments/mappings?status=pending"

    # 3) 卡片回退文本完整保留按钮文案与链接
    fb = format_buttons_fallback_text("权限申请", "张三申请开通区域报表", btns[:2])
    assert "【权限申请】" in fb
    assert "同意：https://sso-after-sales.m-hero.com/approve?t=1" in fb
    assert "驳回：https://sso-after-sales.m-hero.com/reject?t=1" in fb

    # 4) HeroClawClient.send_text / send 透传 buttons 与 detail_url 且不在文本末尾重复裸拼 URL
    captured: list[dict] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": true, "notify_ok": true, "message_id": "om_btn_1"}'

    def fake_urlopen(req, timeout=20):
        captured.append(json.loads(req.data.decode("utf-8")))
        return _Resp()

    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    hc = HeroClawClient("hub")
    hc.send_text(
        "ou_admin_1",
        "员工提交了系统只读权限申请",
        title="权限申请审批",
        buttons=btns[:2],
    )
    assert len(captured) == 1
    assert len(captured[0]["buttons"]) == 2
    assert captured[0]["buttons"][0]["label"] == "同意"
    assert captured[0]["buttons"][1]["type"] == "danger"
    assert "http" not in captured[0]["text"]


def test_design_system_feedback_assets_and_brand_rename():
    root = Path(__file__).resolve().parents[2]
    ds_dir = root / "design-system"
    css = (ds_dir / "antd-lite.css").read_text(encoding="utf-8")
    js = (ds_dir / "feedback.js").read_text(encoding="utf-8")

    # 校验浮层反馈样式与防滚动跳动契约
    assert ".ant-alert-toast-auto" in css
    assert ".ds-fb-modal-backdrop" in css
    assert "--ant-z-modal: 1100;" in css
    assert "padding: 24px;" in css
    assert "window.MheroFeedback =" in js
    assert "modal: modal" in js
    assert "confirm: confirm" in js
    assert "history.replaceState" in js

    # 校验 mhero_auth 与 design-system 已彻底清除旧品牌词「猛士服务运营」
    for sub in (root / "m-hero-auth" / "mhero_auth", ds_dir):
        for p in sub.rglob("*"):
            if p.is_file() and p.suffix in (".py", ".js", ".css", ".html", ".md"):
                txt = p.read_text(encoding="utf-8", errors="ignore")
                assert "猛士服务运营" not in txt, f"old brand name remained in {p}"

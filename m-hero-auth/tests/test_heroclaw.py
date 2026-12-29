"""HeroClaw 统一客户端、通知模板规则存储、FeishuTodo 路由转发与 BoardUI 通知管理组件测试。"""

from __future__ import annotations

import io
import json
import re
import subprocess
import urllib.request
from pathlib import Path

import pytest
from flask import Flask

from mhero_auth.core import APP_IDS, APP_LABEL, GATEWAY_PREFIX
from mhero_auth.feishu_todo import FeishuTodoClient, from_env as todo_from_env
from mhero_auth.heroclaw import (
    SYSTEM_CATALOG,
    HeroClawClient,
    NotifyConfigStore,
    dispatch_rule_to_recipients,
    heroclaw_context,
    normalize_system_id,
    render_template_text,
)
from mhero_auth.notify_ui import (
    _PANEL_JS,
    register_flask_notify_routes,
    render_notify_management_panel,
)


class _FakeResp:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self.status = status
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_heroclaw_registered_in_auth_core():
    assert "heroclaw" in APP_IDS
    assert APP_LABEL["heroclaw"] == "HeroClaw通知控制台"
    assert GATEWAY_PREFIX["heroclaw"] == "/heroclaw"
    assert normalize_system_id("accident-vehicle-reminder") == "accident"
    assert normalize_system_id("m-hero-contacts") == "contacts"
    assert normalize_system_id("reportdb") == "report"
    assert normalize_system_id("", "VIP 保养提醒") == "vip"


def test_panel_javascript_syntax_is_valid(tmp_path: Path):
    js_file = tmp_path / "panel.js"
    js_file.write_text(_PANEL_JS, encoding="utf-8")
    proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("sys_id", tuple(SYSTEM_CATALOG.keys()))
def test_all_8_systems_notify_panel_agents_md_compliance(sys_id: str, tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    store = NotifyConfigStore(sys_id, tmp_path / f"{sys_id}.json")
    html = render_notify_management_panel(store, can_edit=True)
    assert "▼" not in html and "▾" not in html
    assert "padding: 24px;" in html
    assert "padding: 7px 38px 7px 12px; line-height: 20px;" in html

    # 提取可见文字校验 AGENTS.md 四不写
    visible = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", html, flags=re.S | re.I)
    visible = re.sub(r"<[^>]+>", " ", visible)
    for forbidden in (
        "slug",
        "QT_USERID",
        "room_id",
        "chat_id",
        "external_userid",
        "open_id",
        "full_sync",
        "CSRF",
        "SQLite",
        "JSON",
        "Playwright",
        "Chromium",
        "爬虫",
        "爬取",
        "已脱敏",
        "系统自动同步",
    ):
        assert forbidden not in visible, f"{sys_id} leaked forbidden term: {forbidden}"


def test_notify_config_store_crud_and_template_rendering(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    store = NotifyConfigStore("accident", tmp_path / "rules.json")
    initial = store.list_rules()
    assert len(initial) >= 3
    assert initial[0]["delivery_mode"] == "both"

    # 新增自定义规则
    created = store.upsert_rule(
        {
            "name": "14天重点督办仅发待办",
            "enabled": True,
            "trigger_type": "overdue_days",
            "trigger_params": {"threshold": "14"},
            "delivery_mode": "todo",
            "msg_format": "card",
            "recipient_roles": ["supervisor"],
            "custom_recipients": "王总监:13800138000",
            "title_template": "重点超期：{门店名称}",
            "body_template": "车架号 {vin} 已进店 {days_in_shop} 天",
            "todo_summary_template": "督办：{门店名称} {vin_short}",
        },
        actor="admin",
    )
    assert created["delivery_mode"] == "todo"
    assert created["trigger_params"]["threshold"] == 14
    assert created["custom_recipients"] == [{"name": "王总监", "phone": "13800138000"}]

    # 中英文占位符双兼容渲染
    rendered = render_template_text(
        created["body_template"],
        {"车架号": "LDP12345678", "在店天数": 16, "门店名称": "北京中心店"},
        system_id="accident",
    )
    assert rendered == "车架号 LDP12345678 已进店 16 天"

    # 停用与删除自定义规则，内置规则恢复默认
    toggled = store.set_enabled(created["id"], False)
    assert toggled is not None and toggled["enabled"] is False
    ok, act = store.delete_or_reset_rule(created["id"])
    assert ok and act == "deleted"

    store.upsert_rule({**initial[0], "name": "临时改名"}, actor="admin")
    assert store.get_rule(initial[0]["id"])["name"] == "临时改名"
    ok2, act2 = store.delete_or_reset_rule(initial[0]["id"])
    assert ok2 and act2 == "reset"
    assert store.get_rule(initial[0]["id"])["name"] == initial[0]["name"]


def test_feishu_todo_routes_through_heroclaw_when_url_configured(monkeypatch):
    captured: list[dict] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 20.0):
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        captured.append({"url": req.full_url, "auth": req.get_header("Authorization"), "body": body})
        if req.full_url.endswith("/api/v1/notify/todo/complete"):
            return _FakeResp({"ok": True, "todo_ok": True, "todo_result": {"ok": True, "task_guid": body["task_guid"], "action": "completed"}})
        return _FakeResp({"ok": True, "todo_ok": True, "todo_result": {"ok": True, "task_guid": "guid-hc-001", "action": "created"}})

    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "secret-service-token-12345")
    monkeypatch.delenv("APP_ID", raising=False)
    monkeypatch.delenv("APP_SECRET", raising=False)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    client = todo_from_env()
    assert client is not None
    res = client.upsert_todo(
        "",
        summary="跟进超期车辆",
        assignee_open_ids=["ou_user_1"],
        description="详情说明",
        due_at="2026-12-29 18:00:00",
        origin_name="事故车提醒",
        system="accident-vehicle-reminder",
        dedup_key="vin123",
    )
    assert res.ok is True
    assert res.task_guid == "guid-hc-001"
    assert len(captured) == 1
    assert captured[0]["url"] == "http://127.0.0.1:9017/api/v1/notify/send"
    assert captured[0]["auth"] == "Bearer secret-service-token-12345"
    assert captured[0]["body"]["system_id"] == "accident"
    assert captured[0]["body"]["channel"] == "todo"

    comp = client.complete_todo("guid-hc-001")
    assert comp.ok is True
    assert comp.action == "completed"
    assert captured[1]["url"] == "http://127.0.0.1:9017/api/v1/notify/todo/complete"


def test_flask_notify_routes_and_permissions(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    app = Flask(__name__)
    store = NotifyConfigStore("vip", tmp_path / "vip_rules.json")
    editable = {"ok": True}

    register_flask_notify_routes(
        app,
        store,
        render_page=lambda panel: f"<html><body>{panel}</body></html>",
        can_edit_fn=lambda: editable["ok"],
        actor_fn=lambda: "tester",
    )
    c = app.test_client()
    r = c.get("/notifications")
    assert r.status_code == 200
    assert "通知管理" in r.get_data(as_text=True)

    # 只读角色禁止修改
    editable["ok"] = False
    r_deny = c.post("/api/notifications/rules", json={"name": "越权修改"})
    assert r_deny.status_code == 403

    # 管理员允许新建与演练测试
    editable["ok"] = True
    r_save = c.post(
        "/api/notifications/rules",
        json={
            "name": "黑金客户专属待办",
            "delivery_mode": "both",
            "trigger_type": "vip_task_matched",
            "recipient_roles": ["supervisor", "store"],
            "title_template": "黑金保养：{客户姓名}",
            "body_template": "门店：{门店名称}",
            "todo_summary_template": "跟进：{客户姓名}",
        },
    )
    assert r_save.status_code == 200
    saved_rule = r_save.get_json()["rule"]

    r_test = c.post("/api/notifications/test", json={"rule_id": saved_rule["id"], "dry_run": True})
    assert r_test.status_code == 200
    assert "王先生" in r_test.get_json()["rendered"]["title"]

    # 网关跳转不硬编码公网域名
    r_jump = c.get("/notifications/heroclaw", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"})
    assert r_jump.status_code == 302
    assert r_jump.headers["Location"] == "https://sso-after-sales.m-hero.com/heroclaw/logs?system=vip"


def test_dispatch_rule_to_recipients_respects_delivery_mode(tmp_path: Path, monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 20.0):
        body = json.loads(req.data.decode("utf-8"))
        calls.append((req.full_url, body))
        if "/api/v1/notify/send" in req.full_url:
            return _FakeResp({
                "ok": True,
                "notify_ok": body["channel"] in ("notify", "both"),
                "todo_ok": body["channel"] in ("todo", "both"),
            })
        return _FakeResp({"ok": True})

    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    store = NotifyConfigStore("groups", tmp_path / "groups_rules.json")
    rule = store.upsert_rule(
        {
            "name": "仅发待办规则",
            "delivery_mode": "todo",
            "trigger_type": "unassigned_group_detected",
            "recipient_roles": ["supervisor"],
            "custom_recipients": "陈主管:13912345678",
            "title_template": "待归属 {待归属群数} 个",
            "body_template": "示例：{示例群名称}",
            "todo_summary_template": "认领 {待归属群数} 个客户群",
        }
    )
    res = dispatch_rule_to_recipients(
        store,
        rule,
        context={"待归属群数": 3, "示例群名称": "武汉车友1群"},
        recipients=[
            {"name": "张督导", "role": "supervisor", "open_id": "ou_sup_1"},
            {"name": "李店长", "role": "store", "open_id": "ou_store_1"},  # 未勾选 store，应被过滤
        ],
        biz_key="batch-1",
    )
    assert res["ok"] is True
    assert res["targets"] == 2  # 张督导 + 额外指定陈主管
    assert res["notify_sent"] == 0
    assert res["todo_sent"] == 2
    assert calls[0][0].endswith("/api/v1/configs/groups")
    send_calls = [body for url, body in calls if url.endswith("/api/v1/notify/send")]
    assert len(send_calls) == 2
    assert all(c["channel"] == "todo" for c in send_calls)
    assert send_calls[0]["todo"]["summary"] == "认领 3 个客户群"


def test_heroclaw_context_propagates_metadata_to_client_and_todo_complete(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 20.0):
        body = json.loads(req.data.decode("utf-8"))
        calls.append((req.full_url, body))
        if req.full_url.endswith("/api/v1/notify/todo/complete"):
            return _FakeResp({"ok": True, "todo_ok": True, "todo_result": {"ok": True, "task_guid": body["task_guid"], "action": "completed"}})
        return _FakeResp({"ok": True, "notify_ok": True, "message_id": "om_ctx_1"})

    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    hc = HeroClawClient("nss")
    todo_cli = FeishuTodoClient("cli_x", "sec_x", system="contacts")
    with heroclaw_context(
        system_id="nss",
        rule_id="nss_90d_reminder",
        scene="90天调研回访",
        recipient_name="李经理",
        recipient_role="store",
        region="华中区",
        store_code="MSCHUB002",
        store_name="武汉光谷店",
        biz_key="VIN-CTX-01",
    ):
        hc.send_text("ou_mgr_1", "回访提醒正文")
        # 显式构造指定 system="contacts" 的客户端，应归属 contacts 并继承上下文单号
        todo_cli.complete_todo("guid-ctx-99")

    assert calls[0][1]["rule_id"] == "nss_90d_reminder"
    assert calls[0][1]["scene"] == "90天调研回访"
    assert calls[0][1]["recipient_name"] == "李经理"
    assert calls[0][1]["store_name"] == "武汉光谷店"
    assert calls[0][1]["biz_key"] == "VIN-CTX-01"

    assert calls[1][0].endswith("/api/v1/notify/todo/complete")
    assert calls[1][1]["system_id"] == "contacts"
    assert calls[1][1]["biz_key"] == "VIN-CTX-01"


def test_nginx_subfilter_immunity_and_test_rule_due_and_error(tmp_path: Path, monkeypatch):
    def _simulate_nginx_subfilter(raw_body: str, prefix: str = "/vip") -> str:
        out = raw_body
        for pat, rep in (
            ('href="/', f'href="{prefix}/'),
            ('src="/', f'src="{prefix}/'),
            ('"/api/', f'"{prefix}/api/'),
            ("'/api/", f"'{prefix}/api/"),
            ('"/static/', f'"{prefix}/static/'),
        ):
            out = out.replace(pat, rep)
        return out

    app = Flask(__name__)
    store = NotifyConfigStore("vip", tmp_path / "vip_subfilter.json")
    register_flask_notify_routes(
        app,
        store,
        render_page=lambda panel: f"<html><body>{panel}</body></html>",
        can_edit_fn=lambda: True,
        actor_fn=lambda: "admin",
    )
    c = app.test_client()

    tricky_body = '请查阅 href="/orders/1" 或调用 "/api/orders" 与 \'/api/v2\' </script>'
    r_save = c.post(
        "/api/notifications/rules",
        json={
            "name": "网关防篡改测试规则",
            "trigger_type": "vip_task_matched",
            "delivery_mode": "both",
            "todo_due_time": "16:30",
            "recipient_roles": ["store"],
            "title_template": "标题 /api/check",
            "body_template": tricky_body,
            "todo_summary_template": "待办 /api/todo",
        },
    )
    assert r_save.status_code == 200
    raw_save_json = _simulate_nginx_subfilter(r_save.get_data(as_text=True), "/vip")
    parsed_save = json.loads(raw_save_json)
    assert parsed_save["rule"]["body_template"] == tricky_body
    rule_id = parsed_save["rule"]["id"]

    # HTML 内嵌 boot_json 与 GET /api/notifications/config 经 Nginx sub_filter 后模板文字零篡改，且近7日人数不重复累加
    calls: list[dict] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 20.0):
        if "/api/v1/logs" in req.full_url:
            return _FakeResp({"ok": True, "logs": [], "summary": {"people_7d": 1, "notify_people_7d": 1, "todo_people_7d": 1}})
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        calls.append(body)
        if body.get("phone") == "19999999999":
            return _FakeResp({"ok": False, "error": "手机号 199****9999 未匹配到企业飞书账号"})
        return _FakeResp({"ok": True, "notify_ok": True, "todo_ok": True})

    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    html_after_nginx = _simulate_nginx_subfilter(c.get("/notifications").get_data(as_text=True), "/vip")
    m_boot = re.search(r'<script id="hc-boot-data" type="application/json">(.*?)</script>', html_after_nginx, re.S)
    assert m_boot is not None
    boot_obj = json.loads(m_boot.group(1))
    matched_rule = next(r for r in boot_obj["rules"] if r["id"] == rule_id)
    assert matched_rule["body_template"] == tricky_body
    assert boot_obj["kpis"]["recent_people"] == 1
    assert 'id="hc-kpi-7d-total">1<' in html_after_nginx

    # 真实测试发送：传递 todo_due_time 且下游失败时返回 502 与具体错误说明
    r_fail = c.post("/api/notifications/test", json={"rule_id": rule_id, "dry_run": False, "test_phone": "19999999999"})
    assert r_fail.status_code == 502
    fail_json = r_fail.get_json()
    assert fail_json["ok"] is False
    assert "未匹配到企业飞书账号" in fail_json["error"]
    assert calls[-1]["todo"]["due_at"].endswith(" 16:30:00")


def test_notify_ui_validation_safe_test_rbac_confirm_and_audit(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    app = Flask(__name__)
    store = NotifyConfigStore("accident", tmp_path / "accident_rules.json")
    editable = {"ok": True}

    register_flask_notify_routes(
        app,
        store,
        render_page=lambda panel: f"<html><body>{panel}</body></html>",
        can_edit_fn=lambda: editable["ok"],
        actor_fn=lambda: "张超管",
        default_test_phone_fn=lambda: "13800138001",
    )
    c = app.test_client()

    # 1) 模板校验：空模板、未闭合花括号、未知变量、非法时刻、非法自定义手机号全部 400 阻断
    bad_cases = [
        {"name": "空标题", "delivery_mode": "notify", "title_template": "", "body_template": "正文"},
        {"name": "未闭合花括号", "delivery_mode": "notify", "title_template": "标题", "body_template": "门店：{门店名称"},
        {"name": "空占位符", "delivery_mode": "notify", "title_template": "标题", "body_template": "门店：{}"},
        {"name": "未知变量", "delivery_mode": "notify", "title_template": "标题", "body_template": "未知：{不存在变量}"},
        {"name": "非法时刻", "delivery_mode": "todo", "todo_summary_template": "待办：{门店名称}", "todo_due_time": "25:99"},
        {
            "name": "非法手机号",
            "delivery_mode": "notify",
            "title_template": "标题",
            "body_template": "门店：{门店名称}",
            "custom_recipients": "张三:12345",
        },
    ]
    for bad in bad_cases:
        r_bad = c.post("/api/notifications/rules", json=bad)
        assert r_bad.status_code == 400, f"expected 400 for {bad}"
        assert r_bad.get_json()["ok"] is False

    # 2) 合法规则保存成功并记录操作留痕（audit）
    r_ok = c.post(
        "/api/notifications/rules",
        json={
            "name": "15天重点超期督办",
            "delivery_mode": "both",
            "trigger_type": "overdue_days",
            "trigger_params": {"threshold": 15},
            "recipient_roles": ["store", "supervisor"],
            "title_template": "重点超期：{门店名称}",
            "body_template": "车架号 {车架号} 已进店 {在店天数} 天",
            "todo_summary_template": "督办：{门店名称} {车架号后8位}",
            "todo_due_time": "17:30",
        },
    )
    assert r_ok.status_code == 200
    saved = r_ok.get_json()
    assert saved["ok"] is True
    assert len(saved["audit"]) >= 1
    assert saved["audit"][0]["actor"] == "张超管"
    assert "15天重点超期督办" in saved["audit"][0]["summary"]
    rid = saved["rule"]["id"]

    # 3) 安全测试发送：未显式 dry_run=True 且未选接收人（无 open_id 也无有效 11 位手机号）必须 400 阻断，防误群发
    r_no_phone = c.post("/api/notifications/test", json={"rule_id": rid})
    assert r_no_phone.status_code == 400
    assert "接收人" in r_no_phone.get_json()["error"] or "手机号" in r_no_phone.get_json()["error"]
    r_bad_phone = c.post("/api/notifications/test", json={"rule_id": rid, "dry_run": False, "test_phone": "123"})
    assert r_bad_phone.status_code == 400

    # 4) 二次确认弹窗、按姓名选择测试接收人与规则变更操作记录渲染正常，且不暴露原始手机号、不出现副标题或单边色条
    page_admin = c.get("/notifications").get_data(as_text=True)
    assert 'id="hc-confirm-modal"' in page_admin
    assert 'id="hc-audit-logs-box"' in page_admin
    assert 'id="hc-test-modal"' in page_admin
    assert 'id="hc-test-staff-search"' in page_admin
    assert 'id="hc-test-staff-select"' in page_admin
    assert 'id="hc-staff-search"' in page_admin
    assert "测试发送仅投递至下方指定的单个接收人" in page_admin or "仅向单个测试接收人下发" in page_admin or "测试发送" in page_admin
    assert "ant-page-header-sub" not in page_admin
    assert "border-left: 3.5px" not in page_admin
    assert "ds-modal-open" in page_admin
    assert "13800138001" not in page_admin

    # 5) 只读用户：页面显示只读标签且保留预览弹窗，后端全部写接口返回 403
    editable["ok"] = False
    page_ro = c.get("/notifications").get_data(as_text=True)
    assert "只读浏览" in page_ro
    assert 'id="hc-preview-modal"' in page_ro
    assert 'id="hc-btn-new"' not in page_ro
    assert c.post("/api/notifications/rules", json={"name": "越权"}).status_code == 403
    assert c.post(f"/api/notifications/rules/{rid}/toggle", json={"enabled": False}).status_code == 403
    assert c.post(f"/api/notifications/rules/{rid}/delete").status_code == 403
    assert c.post("/api/notifications/test", json={"rule_id": rid, "dry_run": True}).status_code == 403

    # 6) 启停与删除均写入 audit 记录
    editable["ok"] = True
    r_tog = c.post(f"/api/notifications/rules/{rid}/toggle", json={"enabled": False})
    assert r_tog.status_code == 200 and r_tog.get_json()["audit"][0]["action"] == "disable"
    r_del = c.post(f"/api/notifications/rules/{rid}/delete")
    assert r_del.status_code == 200 and r_del.get_json()["audit"][0]["action"] == "delete"


def test_all_eight_systems_trigger_templates_and_legacy_migration(tmp_path: Path, monkeypatch):
    from mhero_auth.heroclaw import SYSTEM_CATALOG, validate_template_placeholders

    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    assert len(SYSTEM_CATALOG) == 8
    for sys_id, spec in SYSTEM_CATALOG.items():
        allowed = {v["key"] for v in spec["variables"]}
        assert spec["triggers"], f"{sys_id} missing triggers"
        for trig in spec["triggers"]:
            for k in ("default_title_template", "default_body_template", "default_todo_template"):
                tpl = str(trig.get(k) or "").strip()
                assert tpl, f"{sys_id}/{trig['key']} missing {k}"
                assert "关注对象：" not in tpl, f"{sys_id}/{trig['key']} still has legacy placeholder"
                errs = validate_template_placeholders(tpl, system_id=sys_id, field_label=k)
                assert errs == [], f"{sys_id}/{trig['key']} {k} invalid: {errs}"
        for rule in spec["default_rules"]:
            for k in ("title_template", "body_template", "todo_summary_template"):
                tpl = str(rule.get(k) or "").strip()
                if tpl:
                    errs = validate_template_placeholders(tpl, system_id=sys_id, field_label=k)
                    assert errs == [], f"{sys_id}/{rule['id']} {k} invalid: {errs}"

    # 验证旧版机械占位模板在 list_rules() 中自动升级，但用户自定义正文不被覆盖
    rules_file = tmp_path / "vip_rules.json"
    rules_file.write_text(
        json.dumps(
            {
                "rules": [
                    {
                        "id": "legacy_1",
                        "name": "老占位规则",
                        "enabled": True,
                        "trigger_type": "vip_task_matched",
                        "delivery_mode": "both",
                        "title_template": "VIP 保养提醒：{门店名称}",
                        "body_template": "关注对象：{门店名称}",
                        "todo_summary_template": "跟进处理 VIP 事项：{门店名称}",
                    },
                    {
                        "id": "custom_1",
                        "name": "用户自定义规则",
                        "enabled": True,
                        "trigger_type": "vip_task_matched",
                        "delivery_mode": "notify",
                        "title_template": "定制提醒：{门店名称}",
                        "body_template": "专属客户 {客户名称} 请于今日联系。",
                        "todo_summary_template": "",
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    store = NotifyConfigStore("vip", rules_file)
    loaded = {r["id"]: r for r in store.list_rules()}
    assert "关注对象：" not in loaded["legacy_1"]["body_template"]
    assert "跟进处理" not in loaded["legacy_1"]["todo_summary_template"]
    assert loaded["custom_1"]["body_template"] == "专属客户 {客户名称} 请于今日联系。"


def test_notify_ui_open_id_recipients_and_name_based_test_dispatch(tmp_path: Path, monkeypatch):
    from mhero_auth.heroclaw import dispatch_rule_to_recipients

    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    sent_payloads: list[dict] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 20.0):
        if "/api/v1/recipients/directory" in req.full_url:
            return _FakeResp({
                "ok": True,
                "items": [
                    {"name": "张超管", "open_id": "ou_admin_001", "role_label": "督导", "region": "华东", "store_name": "上海中心"},
                    {"name": "李服务经理", "open_id": "ou_mgr_002", "role_label": "服务经理", "region": "华中", "store_name": "武汉中心"},
                ],
            })
        if "/api/v1/logs" in req.full_url:
            return _FakeResp({"ok": True, "logs": [], "summary": {}})
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        sent_payloads.append(body)
        return _FakeResp({"ok": True, "notify_ok": True, "todo_ok": True})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    app = Flask(__name__)
    store = NotifyConfigStore("vip", tmp_path / "vip_openid_rules.json")
    register_flask_notify_routes(
        app,
        store,
        render_page=lambda panel: f"<html><body>{panel}</body></html>",
        can_edit_fn=lambda: True,
        actor_fn=lambda: "张超管",
    )
    c = app.test_client()

    # 1) 支持按 open_id + 姓名 保存自定义指定接收人（无需填手机号）
    r_save = c.post(
        "/api/notifications/rules",
        json={
            "name": "高价值客户专项提醒",
            "trigger_type": "vip_task_matched",
            "delivery_mode": "both",
            "recipient_roles": ["store"],
            "custom_recipients": [{"name": "李服务经理", "open_id": "ou_mgr_002", "phone": ""}],
            "title_template": "VIP 到店：{门店名称}",
            "body_template": "客户 {客户姓名} 已触发服务提醒",
            "todo_summary_template": "跟进 {客户姓名}",
        },
    )
    assert r_save.status_code == 200
    saved_rule = r_save.get_json()["rule"]
    assert saved_rule["custom_recipients"] == [{"name": "李服务经理", "open_id": "ou_mgr_002"}]

    # 2) 按姓名/open_id 测试发送成功且透传真实 recipient_name
    r_test = c.post(
        "/api/notifications/test",
        json={"rule_id": saved_rule["id"], "dry_run": False, "test_open_id": "ou_admin_001", "recipient_name": "张超管"},
    )
    assert r_test.status_code == 200
    assert sent_payloads[-1]["open_id"] == "ou_admin_001"
    assert sent_payloads[-1]["recipient_name"] == "张超管"

    # 3) dispatch_rule_to_recipients 支持仅含 open_id 的 custom_recipients
    res = dispatch_rule_to_recipients(
        store,
        saved_rule,
        context={"门店名称": "武汉中心", "客户姓名": "王先生"},
        recipients=[],
    )
    assert res["ok"] is True and res["notify_sent"] == 1
    assert sent_payloads[-1]["open_id"] == "ou_mgr_002"
    assert sent_payloads[-1]["recipient_name"] == "李服务经理"


def test_heroclaw_client_central_config_and_audit_sync(monkeypatch):
    calls: list[tuple[str, str, dict | None]] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 20.0):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        calls.append((req.get_method(), req.full_url, body))
        if req.get_method() == "GET" and "/api/v1/configs/nss" in req.full_url:
            return _FakeResp({"ok": True, "system_id": "nss", "rules": [{"id": "r1", "enabled": True}]})
        if req.get_method() == "GET" and "/api/v1/audit" in req.full_url:
            return _FakeResp({"ok": True, "audit": [{"actor": "admin", "summary": "修改规则"}]})
        return _FakeResp({"ok": True})

    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    hc = HeroClawClient("nss")
    assert hc.sync_config(
        [{"id": "nss_r1", "name": "90天问卷回访", "enabled": True, "delivery_mode": "both"}],
        actor="张超管",
        change_summary="更新 90 天回访模板",
    ) is True
    cfg = hc.fetch_config()
    assert cfg["ok"] is True and cfg["system_id"] == "nss"
    aud = hc.fetch_rule_audit(limit=10)
    assert len(aud) == 1 and aud[0]["actor"] == "admin"
    assert calls[0][0] == "PUT" and calls[0][1].endswith("/api/v1/configs/nss")
    assert calls[0][2]["actor"] == "张超管" and calls[0][2]["change_summary"] == "更新 90 天回访模板"

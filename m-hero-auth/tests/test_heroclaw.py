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
    assert calls[0][0].endswith("/api/v1/systems/groups/rules")
    send_calls = [body for url, body in calls if url.endswith("/api/v1/notify/send")]
    assert len(send_calls) == 2
    assert all(c["channel"] == "todo" for c in send_calls)
    assert send_calls[0]["todo"]["summary"] == "认领 3 个客户群"

"""mhero_auth.feishu_todo 单元测试（全 Mock HTTP，不发任何真实飞书请求）。"""

from __future__ import annotations

import io
import json
import logging
import urllib.error
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from mhero_auth import feishu_todo
from mhero_auth.feishu_todo import (
    BEIJING_TZ,
    FeishuTodoClient,
    FeishuTodoResult,
    from_env,
    make_client_token,
    normalize_todo_config,
    parse_due_ms,
    should_create_todo,
)


@pytest.fixture(autouse=True)
def _clean_caches():
    feishu_todo.clear_token_cache()
    feishu_todo.clear_permission_warning_cache()
    yield
    feishu_todo.clear_token_cache()
    feishu_todo.clear_permission_warning_cache()


class _FakeHTTPResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self.status = status
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _http_error(url: str, status: int, payload: dict) -> urllib.error.HTTPError:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return urllib.error.HTTPError(url, status, "error", {}, io.BytesIO(body))


def _install_mock_urlopen(monkeypatch: pytest.MonkeyPatch, handler):
    calls: list[dict] = []

    def _fake_urlopen(req, timeout=15.0):
        raw_data = req.data.decode("utf-8") if req.data else None
        body = json.loads(raw_data) if raw_data else None
        rec = {
            "method": req.get_method(),
            "url": req.full_url,
            "headers": dict(req.header_items()),
            "body": body,
            "timeout": timeout,
        }
        calls.append(rec)
        return handler(rec, len(calls))

    monkeypatch.setattr(feishu_todo.urllib.request, "urlopen", _fake_urlopen)
    return calls


# ---------------------------------------------------------------------- parse_due_ms & make_client_token
def test_parse_due_ms_formats():
    assert parse_due_ms(None) is None
    assert parse_due_ms("") is None
    assert parse_due_ms("   ") is None
    assert parse_due_ms(False) is None
    assert parse_due_ms(0) is None
    assert parse_due_ms("not-a-date") is None

    # YYYY-MM-DD -> 18:00:00 +08:00
    exp_date = str(int(datetime(2026, 12, 28, 18, 0, 0, tzinfo=BEIJING_TZ).timestamp() * 1000))
    assert parse_due_ms("2026-12-28") == exp_date
    assert parse_due_ms("2026/12/28") == exp_date
    assert parse_due_ms("2026年12月28日") == exp_date
    assert parse_due_ms(date(2026, 12, 28)) == exp_date

    # Naive datetime assumes +08:00
    exp_dt = str(int(datetime(2026, 12, 28, 9, 30, 0, tzinfo=BEIJING_TZ).timestamp() * 1000))
    assert parse_due_ms("2026-12-28 09:30") == exp_dt
    assert parse_due_ms("2026-12-28 09:30:00") == exp_dt
    assert parse_due_ms(datetime(2026, 12, 28, 9, 30, 0)) == exp_dt

    # Aware UTC datetime
    utc_dt = datetime(2026, 12, 28, 1, 30, 0, tzinfo=timezone.utc)
    assert parse_due_ms(utc_dt) == exp_dt
    assert parse_due_ms("2026-12-28T01:30:00Z") == exp_dt

    # Epoch seconds & milliseconds
    assert parse_due_ms(1766916000) == "1766916000000"
    assert parse_due_ms("1766916000") == "1766916000000"
    assert parse_due_ms(1766916000123) == "1766916000123"
    assert parse_due_ms("1766916000123") == "1766916000123"


def test_make_client_token_deterministic_uuid():
    t1 = make_client_token("m-hero-contacts", "incomplete:MSCHUB002", ["ou_b", "ou_a", "ou_a", ""])
    t2 = make_client_token("m-hero-contacts", "incomplete:MSCHUB002", ["ou_a", "ou_b"])
    t3 = make_client_token("m-hero-contacts", "incomplete:MSCHUB003", ["ou_a", "ou_b"])
    assert t1 == t2
    assert t1 != t3
    assert len(t1) == 36
    parsed = uuid.UUID(t1)
    assert parsed.version == 5


# ---------------------------------------------------------------------- create / update / complete / get / upsert
def test_create_todo_payload_and_token_cache(monkeypatch: pytest.MonkeyPatch):
    def handler(rec, _idx):
        if rec["url"].endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse({"code": 0, "tenant_access_token": "tok_1", "expire": 7200})
        if "/task/v2/tasks?user_id_type=open_id" in rec["url"]:
            return _FakeHTTPResponse({
                "code": 0,
                "data": {"task": {"guid": "guid_001", "url": "https://applink.feishu.cn/todo/guid_001"}},
            })
        raise AssertionError(f"Unexpected URL: {rec['url']}")

    calls = _install_mock_urlopen(monkeypatch, handler)
    cli = FeishuTodoClient("cli_test_app_1", "secret_1")
    r1 = cli.create_todo(
        summary="补全门店联系人：MSCHUB002",
        assignee_open_ids=["ou_1", "ou_2", "ou_1", "  "],
        description="缺少售后业务负责人",
        due_at="2026-12-28",
        origin_name="猛士联络人",
        origin_url="https://sso-after-sales.m-hero.com/contacts/stores/MSCHUB002/edit",
        system="m-hero-contacts",
        dedup_key="incomplete:MSCHUB002",
        reminder_minutes=30,
    )
    assert r1 == FeishuTodoResult(
        ok=True,
        task_guid="guid_001",
        url="https://applink.feishu.cn/todo/guid_001",
        action="created",
    )
    assert len(calls) == 2
    task_body = calls[1]["body"]
    assert task_body["summary"] == "补全门店联系人：MSCHUB002"
    assert task_body["mode"] == 2
    assert task_body["members"] == [
        {"id": "ou_1", "type": "user", "role": "assignee"},
        {"id": "ou_2", "type": "user", "role": "assignee"},
    ]
    assert task_body["due"] == {"timestamp": parse_due_ms("2026-12-28"), "is_all_day": False}
    assert task_body["reminders"] == [{"relative_fire_minute": 30}]
    assert task_body["origin"] == {
        "platform_i18n_name": {"zh_cn": "猛士联络人"},
        "href": {
            "title": "前往处理",
            "url": "https://sso-after-sales.m-hero.com/contacts/stores/MSCHUB002/edit",
        },
    }
    assert task_body["client_token"] == make_client_token("m-hero-contacts", "incomplete:MSCHUB002", ["ou_1", "ou_2"])

    # 第二次调用应命中 token 缓存，不再调 auth
    r2 = cli.create_todo(summary="第二条任务", assignee_open_ids=["ou_1"])
    assert r2.ok is True
    assert len(calls) == 3  # 仅增加 1 次 POST /task/v2/tasks


def test_token_expired_auto_refresh_retry(monkeypatch: pytest.MonkeyPatch):
    token_seq = iter(["tok_old", "tok_fresh"])

    def handler(rec, idx):
        if rec["url"].endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse({"code": 0, "tenant_access_token": next(token_seq), "expire": 7200})
        if rec["headers"].get("Authorization") == "Bearer tok_old":
            return _FakeHTTPResponse({"code": 99991663, "msg": "tenant_access_token expired"})
        return _FakeHTTPResponse({"code": 0, "data": {"task": {"guid": "guid_retry", "url": ""}}})

    calls = _install_mock_urlopen(monkeypatch, handler)
    cli = FeishuTodoClient("cli_retry_app", "sec")
    res = cli.create_todo(summary="测试刷新重试", assignee_open_ids=["ou_1"])
    assert res.ok is True
    assert res.task_guid == "guid_retry"
    # auth(tok_old) -> POST(99991663) -> auth(tok_fresh) -> POST(ok)
    assert len(calls) == 4


def test_upsert_update_and_recreate_on_404(monkeypatch: pytest.MonkeyPatch):
    state = {"patch_404": False}

    def handler(rec, _idx):
        if rec["url"].endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse({"code": 0, "tenant_access_token": "tok_u", "expire": 7200})
        if rec["method"] == "PATCH":
            if state["patch_404"]:
                raise _http_error(rec["url"], 404, {"code": 1470404, "msg": "task not found"})
            return _FakeHTTPResponse({"code": 0, "data": {"task": {"guid": "guid_exist", "url": "https://u"}}})
        if rec["method"] == "POST":
            return _FakeHTTPResponse({"code": 0, "data": {"task": {"guid": "guid_recreated", "url": "https://new"}}})
        raise AssertionError(rec)

    calls = _install_mock_urlopen(monkeypatch, handler)
    cli = FeishuTodoClient("cli_upsert", "sec")

    # 1) 已有 guid 正常更新
    r_upd = cli.upsert_todo(
        "guid_exist",
        summary="升级提醒",
        assignee_open_ids=["ou_1"],
        description="第 2 次提醒",
        due_at="2026-12-29",
    )
    assert r_upd.ok is True
    assert r_upd.action == "updated"
    assert r_upd.task_guid == "guid_exist"
    assert calls[-1]["method"] == "PATCH"
    assert set(calls[-1]["body"]["update_fields"]) == {"summary", "description", "due"}

    # 2) 原任务在飞书被删（404 / 1470404）-> 自动换新 client_token 重建
    state["patch_404"] = True
    r_rec = cli.upsert_todo(
        "guid_deleted",
        summary="升级提醒",
        assignee_open_ids=["ou_1"],
        system="accident-vehicle-reminder",
        dedup_key="rule1:VIN123:ou_1",
    )
    assert r_rec.ok is True
    assert r_rec.action == "created"
    assert r_rec.task_guid == "guid_recreated"
    assert calls[-1]["method"] == "POST"
    assert calls[-1]["body"]["client_token"] != make_client_token(
        "accident-vehicle-reminder", "rule1:VIN123:ou_1", ["ou_1"]
    )


def test_complete_and_get_todo(monkeypatch: pytest.MonkeyPatch):
    def handler(rec, _idx):
        if rec["url"].endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse({"code": 0, "tenant_access_token": "tok_c", "expire": 7200})
        if rec["method"] == "GET" and "guid_ok" in rec["url"]:
            return _FakeHTTPResponse({"code": 0, "data": {"task": {"guid": "guid_ok", "summary": "S"}}})
        if rec["method"] == "PATCH" and "guid_ok" in rec["url"]:
            return _FakeHTTPResponse({"code": 0, "data": {"task": {"guid": "guid_ok"}}})
        if rec["method"] == "PATCH" and "guid_gone" in rec["url"]:
            raise _http_error(rec["url"], 404, {"code": 1470404, "msg": "task not found"})
        raise AssertionError(rec)

    _install_mock_urlopen(monkeypatch, handler)
    cli = FeishuTodoClient("cli_comp", "sec")

    got = cli.get_todo("guid_ok")
    assert got == {"guid": "guid_ok", "summary": "S"}

    r_ok = cli.complete_todo("guid_ok")
    assert r_ok.ok is True
    assert r_ok.action == "completed"

    # 已删除任务关闭时静默成功
    r_gone = cli.complete_todo("guid_gone")
    assert r_gone.ok is True
    assert r_gone.action == "completed"


def test_permission_denied_99991672_non_blocking_and_rate_limited_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    def handler(rec, _idx):
        if rec["url"].endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse({"code": 0, "tenant_access_token": "tok_p", "expire": 7200})
        raise _http_error(
            rec["url"],
            400,
            {
                "code": 99991672,
                "msg": "Access denied. One of the following scopes is required: [task:task:read, task:task:write].",
                "error": {"permission_violations": [{"subject": "task:task:write"}]},
            },
        )

    _install_mock_urlopen(monkeypatch, handler)
    cli = FeishuTodoClient("cli_perm_test_9999", "sec")

    with caplog.at_level(logging.WARNING, logger="mhero_auth.feishu_todo"):
        r1 = cli.create_todo(summary="测试无权限", assignee_open_ids=["ou_1"])
        r2 = cli.upsert_todo("guid_1", summary="二次调用不刷屏", assignee_open_ids=["ou_1"])
        r3 = cli.complete_todo("guid_1")
        got = cli.get_todo("guid_1")

    assert r1.ok is False
    assert r1.action == "permission_denied"
    assert r1.permission_missing is True
    assert "task:task:write" in r1.missing_scopes
    assert "task:task:read" in r1.missing_scopes

    assert r2.permission_missing is True and r2.action == "permission_denied"
    assert r3.permission_missing is True and r3.action == "permission_denied"
    assert got is None

    # 告警日志仅打印一次，绝不刷屏
    warn_logs = [rec for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warn_logs) == 1


def test_dry_run_disabled_skipped_and_network_error(monkeypatch: pytest.MonkeyPatch):
    def fail_if_called(rec, _idx):
        raise AssertionError(f"Should NOT make HTTP call: {rec}")

    _install_mock_urlopen(monkeypatch, fail_if_called)

    # dry_run: zero HTTP calls
    cli_dry = FeishuTodoClient("cli_dry", "sec", dry_run=True)
    assert cli_dry.create_todo(summary="演练", assignee_open_ids=["ou_1"]).action == "dry_run"
    assert cli_dry.upsert_todo("g1", summary="演练", assignee_open_ids=["ou_1"]).action == "dry_run"
    assert cli_dry.complete_todo("g1").action == "dry_run"
    assert cli_dry.get_todo("g1") is None

    # disabled via env
    monkeypatch.setenv("FEISHU_TODO_ENABLED", "0")
    cli_off = FeishuTodoClient("cli_off", "sec")
    assert cli_off.enabled is False
    assert cli_off.create_todo(summary="关闭", assignee_open_ids=["ou_1"]).action == "disabled"
    assert cli_off.complete_todo("g1").action == "disabled"

    # skipped on empty assignees / summary
    monkeypatch.delenv("FEISHU_TODO_ENABLED", raising=False)
    cli_on = FeishuTodoClient("cli_on", "sec")
    assert cli_on.create_todo(summary="无收信人", assignee_open_ids=["", "  "]).action == "skipped"
    assert cli_on.create_todo(summary="   ", assignee_open_ids=["ou_1"]).action == "skipped"

    # network exception caught & returned gracefully
    def net_boom(_req, timeout=15.0):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(feishu_todo.urllib.request, "urlopen", net_boom)
    res_err = cli_on.create_todo(summary="网络异常", assignee_open_ids=["ou_1"])
    assert res_err.ok is False
    assert res_err.action == "error"
    assert "connection refused" in res_err.error


def test_from_env_resolution(monkeypatch: pytest.MonkeyPatch):
    for key in (
        "CONTACTS_APP_ID", "CONTACTS_APP_SECRET",
        "CONTACTS_FEISHU_APP_ID", "CONTACTS_FEISHU_APP_SECRET",
        "APP_ID", "APP_SECRET",
        "FEISHU_APP_ID", "FEISHU_APP_SECRET",
    ):
        monkeypatch.delenv(key, raising=False)

    assert from_env() is None

    monkeypatch.setenv("FEISHU_APP_ID", "cli_fb")
    monkeypatch.setenv("FEISHU_APP_SECRET", "sec_fb")
    c1 = from_env()
    assert c1 is not None and c1.app_id == "cli_fb"

    monkeypatch.setenv("APP_ID", "cli_std")
    monkeypatch.setenv("APP_SECRET", "sec_std")
    c2 = from_env()
    assert c2 is not None and c2.app_id == "cli_std"

    monkeypatch.setenv("CONTACTS_FEISHU_APP_ID", "cli_contacts")
    monkeypatch.setenv("CONTACTS_FEISHU_APP_SECRET", "sec_contacts")
    c3 = from_env("CONTACTS_", dry_run=True)
    assert c3 is not None and c3.app_id == "cli_contacts" and c3.dry_run is True


def test_normalize_todo_config_and_should_create_todo():
    # 默认值
    assert normalize_todo_config() == {"todo_for_supervisor": True, "todo_for_store": True}
    assert normalize_todo_config(None, default_supervisor=False, default_store=True) == {
        "todo_for_supervisor": False,
        "todo_for_store": True,
    }
    assert normalize_todo_config("invalid", default_supervisor=True, default_store=False) == {
        "todo_for_supervisor": True,
        "todo_for_store": False,
    }

    # 字符串与布尔解析
    assert normalize_todo_config({"todo_for_supervisor": "0", "todo_for_store": "1"}) == {
        "todo_for_supervisor": False,
        "todo_for_store": True,
    }
    assert normalize_todo_config({"todo_for_supervisor": "false", "todo_for_store": "true"}) == {
        "todo_for_supervisor": False,
        "todo_for_store": True,
    }
    assert normalize_todo_config({"todo_for_supervisor": "off", "todo_for_store": "on"}) == {
        "todo_for_supervisor": False,
        "todo_for_store": True,
    }
    assert normalize_todo_config({"todo_for_supervisor": "YES", "todo_for_store": "no"}) == {
        "todo_for_supervisor": True,
        "todo_for_store": False,
    }
    assert normalize_todo_config({"todo_for_supervisor": False, "todo_for_store": True}) == {
        "todo_for_supervisor": False,
        "todo_for_store": True,
    }

    # 角色判定
    assert should_create_todo("supervisor", None) is True
    assert should_create_todo("store", None) is True

    store_only = {"todo_for_supervisor": False, "todo_for_store": True}
    for r in ("store", "STORE", "service_manager", "manager"):
        assert should_create_todo(r, store_only) is True
    for r in ("supervisor", "SUPERVISOR", "admin", "national"):
        assert should_create_todo(r, store_only) is False
    assert should_create_todo("other_role", store_only) is True

    sup_only = {"todo_for_supervisor": True, "todo_for_store": False}
    for r in ("supervisor", "admin", "national"):
        assert should_create_todo(r, sup_only) is True
    for r in ("store", "service_manager", "manager"):
        assert should_create_todo(r, sup_only) is False
    assert should_create_todo("other_role", sup_only) is True

    both_off = {"todo_for_supervisor": False, "todo_for_store": False}
    for r in ("supervisor", "admin", "national", "store", "service_manager", "manager", "other_role"):
        assert should_create_todo(r, both_off) is False


def test_create_todo_auto_origin_link_and_description_append(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://sso-after-sales.m-hero.com")

    def handler(rec, _idx):
        if rec["url"].endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse({"code": 0, "tenant_access_token": "tok_link", "expire": 7200})
        return _FakeHTTPResponse({"code": 0, "data": {"task": {"guid": "guid_link_1", "url": "https://applink.feishu.cn/todo/guid_link_1"}}})

    calls = _install_mock_urlopen(monkeypatch, handler)
    cli = FeishuTodoClient("cli_link_app", "sec_link", system="report")
    res = cli.create_todo(
        summary="审批指标豁免申请",
        assignee_open_ids=["ou_adm_1"],
        description="门店提交了修正申请",
        event_type="exemption_submitted",
    )
    assert res.ok is True
    body = calls[-1]["body"]
    assert body["origin"] == {
        "platform_i18n_name": {"zh_cn": "区域报表"},
        "href": {
            "title": "处理豁免申请",
            "url": "https://sso-after-sales.m-hero.com/report/admin/exemptions",
        },
    }
    assert "处理豁免申请：https://sso-after-sales.m-hero.com/report/admin/exemptions" in body["description"]


def test_delete_todo_success_and_404_idempotent(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)

    def handler(rec, _idx):
        if rec["url"].endswith("/auth/v3/tenant_access_token/internal"):
            return _FakeHTTPResponse({"code": 0, "tenant_access_token": "tok_del", "expire": 7200})
        if rec["method"] == "DELETE" and "guid_del_ok" in rec["url"]:
            return _FakeHTTPResponse({"code": 0, "data": {}})
        if rec["method"] == "DELETE" and "guid_del_404" in rec["url"]:
            raise _http_error(rec["url"], 404, {"code": 1470404, "msg": "task not found"})
        raise AssertionError(rec)

    calls = _install_mock_urlopen(monkeypatch, handler)
    cli = FeishuTodoClient("cli_del_app", "sec_del")
    r_ok = cli.delete_todo("guid_del_ok")
    assert r_ok.ok is True and r_ok.action == "deleted" and r_ok.task_guid == "guid_del_ok"

    r_404 = cli.delete_todo("guid_del_404")
    assert r_404.ok is True and r_404.action == "already_gone" and r_404.task_guid == "guid_del_404"
    assert calls[-1]["method"] == "DELETE"

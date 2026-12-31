"""全系统统一的 BoardUI「通知管理」界面渲染器与 Flask / FastAPI 路由适配器。

遵循 AGENTS.md 与 Impeccable craft-floor / distill / polish 硬约束：
- 严禁出现实心倒三角（零三角字符）、自述型页面副标题、单边粗色条及内部工程词汇（「四不写」）。
- 所有界面、收件人标签、人员选择器与操作人一律展示用户姓名，不展示手机号（外部人员手机号仅在折叠添加表单中输入）。
- 下拉框统一走设计系统 `.ant-select`（36px 高度，`padding: 7px 38px 7px 12px; line-height: 20px` + 22×22 圆角方块线性箭头）。
- 对话框严格采用 `24px` 内边距、内部 `<form>` flex 滚动链、`overscroll-behavior: contain` 与背景滚动锁。
- 最近通知记录与规则变更记录使用 `.ds-collapse` 折叠承接。
"""

from __future__ import annotations

from datetime import datetime
from html import escape
import re
from typing import Any, Callable

from .core import GATEWAY_HOST
from .privacy import mask_phone, mask_sensitive_text
from .heroclaw import (
    BEIJING_TZ,
    DELIVERY_MODE_LABELS,
    MSG_FORMAT_LABELS,
    ROLE_LABELS,
    HeroClawClient,
    NotifyConfigStore,
    allowed_variables_for_system,
    build_simple_feishu_card,
    load_staff_directory_options,
    normalize_mobile,
    render_template_text,
    resolve_action_link,
    resolve_display_name,
    safe_json_for_subfilter,
    sample_context_for_system,
    validate_notify_rule_payload,
)

_AUDIT_ACTION_LABELS = {
    "create": "新建规则",
    "update": "修改配置",
    "enable": "启用规则",
    "disable": "停用规则",
    "reset": "恢复默认",
    "delete": "删除规则",
}
_MOBILE_RE = re.compile(r"^1[3-9]\d{9}$")


def _clean_test_phone(raw: Any) -> str:
    d = normalize_mobile(raw)
    return d if _MOBILE_RE.match(d) else ""


def resolve_heroclaw_console_url(host_header: str, system_id: str = "") -> str:
    """按当前请求 Host 动态跳转 HeroClaw 通知控制台（不硬编码公网域名进模板）。"""
    host = (host_header or "").split(",")[0].strip().split("/")[0].split(":")[0].lower()
    if host == GATEWAY_HOST:
        base = f"https://{GATEWAY_HOST}/heroclaw"
    else:
        base = "http://127.0.0.1:9017"
    if system_id:
        return f"{base}/logs?system={escape(system_id, quote=True)}"
    return f"{base}/"


def _sanitize_rules_for_ui(
    rules: list[dict[str, Any]],
    staff_directory: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """确保传给前端展示的规则自定义接收人与修改人均解析为用户姓名，且不暴露原始手机号。"""
    oid_by_name = {str(s["name"]): str(s["open_id"]) for s in staff_directory if s.get("name") and s.get("open_id")}
    cleaned_rules: list[dict[str, Any]] = []
    for r in rules:
        rc = dict(r)
        rc["updated_by"] = resolve_display_name(
            rc.get("updated_by") or "系统",
            staff_directory=staff_directory,
        )
        ui_customs: list[dict[str, str]] = []
        for c in rc.get("custom_recipients") or []:
            if not isinstance(c, dict):
                continue
            oid = str(c.get("open_id") or "").strip()
            ph = normalize_mobile(c.get("phone") or "")
            nm = resolve_display_name(c.get("name") or "", open_id=oid, phone=ph, staff_directory=staff_directory)
            if not oid and nm in oid_by_name:
                oid = oid_by_name[nm]
            entry: dict[str, str] = {"name": nm}
            if oid:
                entry["open_id"] = oid
            elif ph:
                entry["phone"] = mask_phone(ph)
            ui_customs.append(entry)
        rc["custom_recipients"] = ui_customs
        cleaned_rules.append(rc)
    return cleaned_rules


def _restore_masked_custom_phones(store: NotifyConfigStore, payload: dict[str, Any]) -> dict[str, Any]:
    """当编辑规则回传已被 UI 脱敏的外部手机号（如 138****5678）时，静默恢复原有明文手机号供后端投递。"""
    raw_customs = payload.get("custom_recipients")
    rid = str(payload.get("id") or "").strip()
    if not rid or not isinstance(raw_customs, list):
        return payload
    existing = store.get_rule(rid)
    if not existing:
        return payload
    existing_customs = [c for c in (existing.get("custom_recipients") or []) if isinstance(c, dict)]
    by_name_masked: dict[tuple[str, str], str] = {}
    by_masked: dict[str, str] = {}
    for ec in existing_customs:
        eph = normalize_mobile(ec.get("phone") or "")
        if len(eph) == 11:
            mp = mask_phone(eph)
            by_name_masked[(str(ec.get("name") or "").strip(), mp)] = eph
            by_masked.setdefault(mp, eph)
    if not by_masked:
        return payload
    restored: list[Any] = []
    changed = False
    for item in raw_customs:
        if isinstance(item, dict):
            ph_s = str(item.get("phone") or item.get("mobile") or "").strip()
            if "*" in ph_s:
                nm = str(item.get("name") or "").strip()
                orig = by_name_masked.get((nm, ph_s)) or by_masked.get(ph_s)
                if orig:
                    cp = dict(item)
                    cp["phone"] = orig
                    restored.append(cp)
                    changed = True
                    continue
        restored.append(item)
    if not changed:
        return payload
    out = dict(payload)
    out["custom_recipients"] = restored
    return out


def _sanitize_audit_for_ui(
    audit: list[dict[str, Any]],
    staff_directory: list[dict[str, str]],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in audit:
        if not isinstance(item, dict):
            continue
        cp = dict(item)
        cp["actor"] = mask_sensitive_text(resolve_display_name(cp.get("actor") or "管理员", staff_directory=staff_directory))
        if cp.get("summary"):
            cp["summary"] = mask_sensitive_text(cp["summary"])
        if cp.get("rule_name"):
            cp["rule_name"] = mask_sensitive_text(cp["rule_name"])
        out.append(cp)
    return out


def _sanitize_logs_for_ui(logs: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in logs:
        if not isinstance(item, dict):
            continue
        cp = dict(item)
        for k in ("scene", "recipient_name", "title", "content_preview", "error_message"):
            if cp.get(k):
                cp[k] = mask_sensitive_text(cp[k])
        out.append(cp)
    return out


def build_config_payload(
    store: NotifyConfigStore,
    *,
    can_edit: bool = True,
    default_test_phone: str = "",
    current_actor_name: str = "",
) -> dict[str, Any]:
    spec = store.spec()
    hc = HeroClawClient(store.system_id)
    staff_directory = load_staff_directory_options(store.system_id, heroclaw_client=hc)
    rules = _sanitize_rules_for_ui(store.list_rules(), staff_directory)
    audit = _sanitize_audit_for_ui(store.list_audit(limit=25), staff_directory)
    allowed_vars, _ = allowed_variables_for_system(store.system_id)
    remote = hc.fetch_recent_logs(limit=12) if hc.enabled else {"logs": [], "summary": {}}
    logs = _sanitize_logs_for_ui(remote.get("logs") if isinstance(remote.get("logs"), list) else [])
    summary = remote.get("summary") if isinstance(remote.get("summary"), dict) else {}

    enabled_cnt = sum(1 for r in rules if r.get("enabled"))
    notify_cnt = sum(1 for r in rules if r.get("enabled") and r.get("delivery_mode") in ("notify", "both"))
    todo_cnt = sum(1 for r in rules if r.get("enabled") and r.get("delivery_mode") in ("todo", "both"))

    notify_7d = int(summary.get("notify_people_7d") or 0)
    todo_7d = int(summary.get("todo_people_7d") or 0)
    people_7d_raw = summary.get("people_7d")
    people_7d = int(people_7d_raw) if people_7d_raw is not None else max(notify_7d, todo_7d)

    actor_nm = resolve_display_name(
        current_actor_name,
        phone=default_test_phone,
        staff_directory=staff_directory,
    ) if (current_actor_name or default_test_phone) else ""
    if actor_nm == "指定人员":
        actor_nm = ""

    return {
        "ok": True,
        "can_edit": bool(can_edit),
        "current_actor_name": actor_nm,
        "has_default_test_phone": bool(_clean_test_phone(default_test_phone)) if can_edit else False,
        "staff_directory": staff_directory,
        "system": {
            "id": spec["id"],
            "name": spec["name"],
            "roles": spec.get("roles", []),
            "triggers": spec.get("triggers", []),
            "variables": spec.get("variables", []),
            "allowed_variables": sorted(allowed_vars),
        },
        "sample_context": sample_context_for_system(store.system_id),
        "rules": rules,
        "audit": audit,
        "kpis": {
            "total_rules": len(rules),
            "enabled_rules": enabled_cnt,
            "notify_rules": notify_cnt,
            "todo_rules": todo_cnt,
            "recent_people": people_7d,
            "recent_notify_people": notify_7d,
            "recent_todo_people": todo_7d,
        },
        "recent_logs": logs,
    }


def handle_save_rule(
    store: NotifyConfigStore,
    payload: dict[str, Any],
    *,
    can_edit: bool,
    actor: str,
) -> tuple[int, dict[str, Any]]:
    if not can_edit:
        return 403, {"ok": False, "error": "当前账号无权修改通知规则"}
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "提交的数据格式无效"}
    payload = _restore_masked_custom_phones(store, payload)
    errors = validate_notify_rule_payload(payload, system_id=store.system_id)
    if errors:
        return 400, {"ok": False, "error": errors[0], "errors": errors}
    clean_actor = resolve_display_name(actor or "管理员")
    saved = store.upsert_rule(payload, actor=clean_actor)
    staff_dir = load_staff_directory_options(store.system_id)
    return 200, {
        "ok": True,
        "rule": saved,
        "rules": _sanitize_rules_for_ui(store.list_rules(), staff_dir),
        "audit": _sanitize_audit_for_ui(store.list_audit(limit=25), staff_dir),
    }


def handle_toggle_rule(
    store: NotifyConfigStore,
    rule_id: str,
    payload: dict[str, Any] | None,
    *,
    can_edit: bool,
    actor: str,
) -> tuple[int, dict[str, Any]]:
    if not can_edit:
        return 403, {"ok": False, "error": "当前账号无权修改通知规则"}
    existing = store.get_rule(rule_id)
    if existing is None:
        return 404, {"ok": False, "error": "未找到对应的通知规则"}
    if isinstance(payload, dict) and "enabled" in payload:
        new_state = bool(payload.get("enabled"))
    else:
        new_state = not bool(existing.get("enabled"))
    clean_actor = resolve_display_name(actor or "管理员")
    updated = store.set_enabled(rule_id, new_state, actor=clean_actor)
    staff_dir = load_staff_directory_options(store.system_id)
    return 200, {
        "ok": True,
        "rule": updated,
        "rules": _sanitize_rules_for_ui(store.list_rules(), staff_dir),
        "audit": _sanitize_audit_for_ui(store.list_audit(limit=25), staff_dir),
    }


def handle_delete_rule(
    store: NotifyConfigStore,
    rule_id: str,
    *,
    can_edit: bool,
    actor: str,
) -> tuple[int, dict[str, Any]]:
    if not can_edit:
        return 403, {"ok": False, "error": "当前账号无权操作通知规则"}
    clean_actor = resolve_display_name(actor or "管理员")
    ok, action = store.delete_or_reset_rule(rule_id, actor=clean_actor)
    if not ok:
        return 404, {"ok": False, "error": "未找到对应的通知规则"}
    msg = "已恢复默认配置" if action == "reset" else "通知规则已删除"
    staff_dir = load_staff_directory_options(store.system_id)
    return 200, {
        "ok": True,
        "action": action,
        "message": msg,
        "rules": _sanitize_rules_for_ui(store.list_rules(), staff_dir),
        "audit": _sanitize_audit_for_ui(store.list_audit(limit=25), staff_dir),
    }


def handle_test_rule(
    store: NotifyConfigStore,
    payload: dict[str, Any],
    *,
    can_edit: bool,
    actor: str,
) -> tuple[int, dict[str, Any]]:
    if not can_edit:
        return 403, {"ok": False, "error": "当前账号无权执行测试发送"}
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "测试请求格式无效"}
    rule_id = str(payload.get("rule_id") or "").strip()
    rule = store.get_rule(rule_id) if rule_id else None
    if rule is None and isinstance(payload.get("rule"), dict):
        from .heroclaw import normalize_notify_rule

        rule = normalize_notify_rule(payload["rule"], system_id=store.system_id)
    if rule is None:
        return 404, {"ok": False, "error": "未找到要测试的通知规则"}

    test_open_id = str(payload.get("test_open_id") or payload.get("open_id") or "").strip()
    phone = normalize_mobile(payload.get("test_phone") or "")
    has_dry_flag = "dry_run" in payload
    dry_run = bool(payload.get("dry_run")) if has_dry_flag else False
    # 严禁未指定单个测试接收人时触发群发；真实发送必须指定通讯录接收人（open_id）或 11 位测试手机号
    if not dry_run and not test_open_id and not _MOBILE_RE.match(phone):
        return 400, {
            "ok": False,
            "error": "真实测试发送请选择一位测试接收人，或输入有效的 11 位测试手机号（仅发测试人，严禁群发）",
        }

    clean_actor = resolve_display_name(actor or "管理员")
    recip_name = resolve_display_name(
        payload.get("recipient_name") or (clean_actor if test_open_id else ""),
        open_id=test_open_id,
        phone=phone,
    )
    if recip_name == "指定人员":
        recip_name = clean_actor if test_open_id else "外部测试账号"

    ctx = sample_context_for_system(store.system_id)
    ctx["操作人"] = clean_actor
    spec = store.spec()
    title = render_template_text(rule.get("title_template", ""), ctx, system_id=store.system_id)
    body = render_template_text(rule.get("body_template", ""), ctx, system_id=store.system_id)
    todo_summary = render_template_text(rule.get("todo_summary_template", ""), ctx, system_id=store.system_id)
    mode = str(rule.get("delivery_mode") or "notify")
    trig_type = str(rule.get("trigger_type") or "").strip()
    eff_url, eff_label = resolve_action_link(
        store.system_id,
        trig_type,
        rule_id=str(rule.get("id") or ""),
        scene=str(rule.get("name") or ""),
    )
    card = (
        build_simple_feishu_card(
            title,
            body,
            footer=f"{spec['name']} · 测试通知",
            action_url=eff_url,
            action_label=eff_label,
        )
        if rule.get("msg_format") == "card"
        else None
    )

    hc = HeroClawClient(store.system_id)
    if hc.enabled:
        try:
            todo_obj = None
            if mode in ("todo", "both"):
                today_str = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")
                due_time = str(rule.get("todo_due_time") or "18:00").strip()
                todo_obj = {
                    "action": "create",
                    "summary": todo_summary,
                    "description": body,
                    "due_at": f"{today_str} {due_time}:00",
                    "origin_name": spec["name"],
                    "origin_url": eff_url,
                    "origin_title": eff_label,
                    "action_url": eff_url,
                    "action_label": eff_label,
                    "event_type": trig_type,
                    "system": store.system_id,
                }
                if test_open_id:
                    todo_obj["assignee_open_ids"] = [test_open_id]
            res = hc.send(
                channel=mode,
                sub_type="interactive" if card else "text",
                scene=f"{rule['name']}（测试）",
                rule_id=rule["id"],
                event_type=trig_type,
                action_url=eff_url,
                action_label=eff_label,
                open_id=test_open_id,
                phone="" if test_open_id else phone,
                recipient_name=recip_name,
                recipient_role="admin",
                title=title,
                text=body,
                card=card,
                todo=todo_obj,
                dry_run=dry_run,
            )
            res_ok = bool(res.get("ok", True))
            if not res_ok:
                err_msg = mask_sensitive_text(str(res.get("error") or "测试发送未成功"))
                return (502 if not dry_run else 200), {
                    "ok": False,
                    "dry_run": dry_run,
                    "error": err_msg,
                    "rendered": {
                        "title": mask_sensitive_text(title),
                        "body": mask_sensitive_text(body),
                        "todo_summary": mask_sensitive_text(todo_summary),
                        "delivery_mode": mode,
                    },
                    "heroclaw": res,
                }
            return 200, {
                "ok": True,
                "dry_run": dry_run,
                "rendered": {
                    "title": mask_sensitive_text(title),
                    "body": mask_sensitive_text(body),
                    "todo_summary": mask_sensitive_text(todo_summary),
                    "delivery_mode": mode,
                },
                "heroclaw": res,
                "message": "演练记录已登记至 HeroClaw 通知控制台" if dry_run else f"已向 {recip_name} 发送测试通知",
            }
        except Exception as exc:  # noqa: BLE001
            if not dry_run:
                return 502, {"ok": False, "error": f"测试发送未成功：{mask_sensitive_text(str(exc))}"}

    return 200, {
        "ok": True,
        "dry_run": True,
        "rendered": {"title": title, "body": body, "todo_summary": todo_summary, "delivery_mode": mode},
        "message": "已完成模板演练渲染预览",
    }


_PANEL_CSS = """
.hc-nm-wrap { display: flex; flex-direction: column; gap: 16px; }
.hc-nm-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; }
@media (max-width: 920px) { .hc-nm-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
@media (max-width: 520px) { .hc-nm-kpis { grid-template-columns: 1fr; } }
.hc-nm-kpi {
  background: var(--ant-color-bg-container, #fff);
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: var(--radius-2xl, 16px);
  padding: 16px 20px;
  display: flex; flex-direction: column; gap: 4px;
}
.hc-nm-kpi-lbl { font-size: 13px; color: var(--color-text-secondary, #737373); }
.hc-nm-kpi-val { font-size: 24px; font-weight: 700; line-height: 1.25; font-variant-numeric: tabular-nums; color: var(--color-text-primary, #0a0a0a); }
.hc-nm-kpi-val.is-blue { color: var(--color-button-ghost-foreground, #1447e6); }
.hc-nm-kpi-sub { font-size: 12px; color: var(--color-text-secondary, #737373); }

.hc-nm-list { display: flex; flex-direction: column; gap: 14px; }
.hc-rule-card {
  background: var(--ant-color-bg-container, #fff);
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: var(--radius-2xl, 16px);
  padding: 18px 20px;
  display: flex; flex-direction: column; gap: 12px;
  transition: box-shadow .16s ease, border-color .16s ease;
}
.hc-rule-card.is-off {
  background: var(--color-background-secondary-default, #fafafa);
  opacity: .86;
}
@media (hover: hover) {
  .hc-rule-card:hover { border-color: var(--color-border-button-hover, #d4d4d4); box-shadow: var(--shadow-sm, 0 2px 8px rgba(0,0,0,.05)); }
}
.hc-rule-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.hc-rule-heading { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; }
.hc-rule-name { margin: 0; font-size: 16px; font-weight: 600; color: var(--color-text-primary, #0a0a0a); line-height: 1.35; }
.hc-rule-actions { display: inline-flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.hc-rule-meta { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 18px; padding: 12px 14px; border-radius: 12px; background: var(--color-background-secondary-default, #f8fafc); border: 1px solid var(--ant-color-split, #ebebeb); }
@media (max-width: 720px) { .hc-rule-meta { grid-template-columns: 1fr; } }
.hc-meta-item { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.hc-meta-lbl { font-size: 12px; font-weight: 600; color: var(--color-text-secondary, #737373); }
.hc-meta-val { font-size: 13.5px; color: var(--color-text-primary, #0a0a0a); display: flex; flex-wrap: wrap; gap: 6px; align-items: center; line-height: 1.45; }
.hc-tpl-preview { display: grid; grid-template-columns: 1fr; gap: 8px; font-size: 13px; color: var(--color-text-secondary, #525252); }
.hc-tpl-box { padding: 10px 12px; border-radius: 10px; border: 1px solid var(--ant-color-split, #ebebeb); background: var(--ant-color-bg-container, #fff); white-space: pre-wrap; word-break: break-word; line-height: 1.55; color: var(--color-text-primary, #171717); }
.hc-tpl-head { font-weight: 600; margin-bottom: 4px; color: var(--color-button-ghost-foreground, #1447e6); }

.hc-tag { display: inline-flex; align-items: center; gap: 4px; height: 24px; padding: 0 9px; border-radius: 999px; font-size: 12px; font-weight: 600; line-height: 1; white-space: nowrap; }
.hc-tag-notify { background: #eff6ff; color: #1d4ed8; }
.hc-tag-todo { background: #fff7ed; color: #b45309; }
.hc-tag-both { background: #ecfdf5; color: #047857; }
.hc-tag-on { background: #dcfce7; color: #15803d; }
.hc-tag-off { background: #f3f4f6; color: #6b7280; }
.hc-tag-role { background: var(--color-background-primary-default, #fff); border: 1px solid var(--color-border-button-default, #e5e5e5); color: var(--color-text-primary, #262626); font-weight: 500; }

/* BoardUI 弹窗规范：内边距严格 24px，内部滚动，锁定背景 */
.hc-modal-mask {
  position: fixed; inset: 0; z-index: 1200;
  background: var(--color-overlay, rgba(15, 23, 42, .45));
  display: none; align-items: center; justify-content: center; padding: 16px;
  overscroll-behavior: contain;
}
.hc-modal-mask.is-open { display: flex; }
.hc-modal-dialog {
  width: min(680px, 100%); max-height: 90vh;
  background: var(--ant-color-bg-container, #fff);
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: 18px;
  box-shadow: 0 24px 60px rgba(15, 23, 42, .18);
  display: flex; flex-direction: column; overflow: hidden;
}
.hc-modal-dialog.is-sm { width: min(500px, 100%); }
.hc-modal-dialog > form {
  display: flex; flex-direction: column; flex: 1 1 auto; min-height: 0; overflow: hidden; margin: 0;
}
.hc-modal-head {
  padding: 18px 24px; border-bottom: 1px solid var(--ant-color-split, #ebebeb);
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-shrink: 0;
}
.hc-modal-head h3 { margin: 0; font-size: 17px; font-weight: 600; color: var(--color-text-primary, #0a0a0a); }
.hc-modal-body {
  padding: 24px;
  flex: 1 1 auto; min-height: 0; overflow-y: auto;
  overscroll-behavior: contain; -webkit-overflow-scrolling: touch;
  display: flex; flex-direction: column; gap: 16px;
}
.hc-modal-foot {
  padding: 16px 24px; border-top: 1px solid var(--ant-color-split, #ebebeb);
  background: var(--color-background-secondary-default, #fafafa);
  display: flex; align-items: center; justify-content: flex-end; gap: 10px; flex-shrink: 0;
}

.hc-form-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
@media (max-width: 640px) { .hc-form-grid { grid-template-columns: 1fr; } }
.hc-field { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
.hc-field > label, .hc-label-row > label { font-size: 13px; font-weight: 600; color: var(--color-text-primary, #171717); line-height: 1.35; }
.hc-label-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.hc-field input.ant-input { height: 36px; padding: 7px 12px; line-height: 20px; width: 100%; box-sizing: border-box; }
.hc-field select.ant-select { height: 36px; padding: 7px 38px 7px 12px; line-height: 20px; width: 100%; box-sizing: border-box; }
.hc-field textarea.ant-input { min-height: 100px; padding: 9px 12px; line-height: 1.55; width: 100%; resize: vertical; box-sizing: border-box; }

/* 单行 3 选 1 分段控件 */
.hc-seg-group {
  display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 4px;
  padding: 4px; border-radius: 11px;
  background: var(--color-background-secondary-default, #f3f4f6);
  border: 1px solid var(--ant-color-split, #e5e5e5);
}
@media (max-width: 560px) { .hc-seg-group { grid-template-columns: 1fr; } }
.hc-seg-opt {
  position: relative; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  height: 32px; padding: 0 10px; border-radius: 8px; cursor: pointer;
  font-size: 13px; font-weight: 500; color: var(--color-text-secondary, #525252);
  transition: background-color .15s ease, color .15s ease, box-shadow .15s ease;
  user-select: none; white-space: nowrap;
}
.hc-seg-opt input[type="radio"] { position: absolute; opacity: 0; width: 1px; height: 1px; margin: 0; pointer-events: none; }
.hc-seg-opt:has(input:checked) {
  background: var(--ant-color-bg-container, #fff);
  color: var(--color-button-ghost-foreground, #1447e6);
  font-weight: 600;
  box-shadow: 0 1px 2px rgba(15, 23, 42, .08);
}

.hc-role-picks { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.hc-role-pick {
  display: inline-flex; align-items: center; gap: 6px; height: 34px; padding: 0 12px;
  border: 1px solid var(--color-border-button-default, #e5e5e5); border-radius: 10px;
  background: var(--color-background-secondary-default, #f8fafc); cursor: pointer; font-size: 13px;
}
.hc-role-pick input[type="checkbox"] { width: 16px; height: 16px; margin: 0; flex: none; accent-color: var(--color-button-ghost-foreground, #1447e6); }
.hc-role-pick:has(input:checked) {
  border-color: var(--color-button-ghost-foreground, #1447e6);
  background: var(--color-pill-tab-blue-selected-background, #eff6ff);
  color: var(--color-button-ghost-foreground, #1447e6); font-weight: 600;
}

/* 按姓名搜索多选人员组件 */
.hc-picker-wrap { position: relative; display: flex; flex-direction: column; gap: 8px; }
.hc-chips { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.hc-chip {
  display: inline-flex; align-items: center; gap: 6px; height: 28px; padding: 0 10px;
  border-radius: 999px; background: #eff6ff; color: #1d4ed8; font-size: 12.5px; font-weight: 600;
}
.hc-chip-x {
  border: 0; background: transparent; color: inherit; cursor: pointer; padding: 0;
  width: 16px; height: 16px; display: inline-flex; align-items: center; justify-content: center;
  border-radius: 50%; font-size: 14px; line-height: 1;
}
.hc-chip-x:hover { background: rgba(29, 78, 216, .14); }
.hc-picker-dd {
  display: none; position: absolute; left: 0; right: 0; top: 100%; margin-top: 4px;
  max-height: 210px; overflow-y: auto; overscroll-behavior: contain; z-index: 20;
  background: var(--ant-color-bg-container, #fff); border: 1px solid var(--ant-color-split, #e5e5e5);
  border-radius: 12px; box-shadow: 0 10px 28px rgba(15, 23, 42, .12); padding: 4px;
}
.hc-picker-dd.is-open { display: block; }
.hc-picker-opt {
  width: 100%; text-align: left; border: 0; background: transparent; cursor: pointer;
  padding: 7px 10px; border-radius: 8px; display: flex; align-items: center; justify-content: space-between; gap: 8px;
  font-size: 13px; color: var(--color-text-primary, #171717);
}
.hc-picker-opt:hover { background: var(--color-dropdown-item-hover-background, #f5f5f5); }
.hc-picker-meta { font-size: 12px; color: var(--color-text-secondary, #737373); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 60%; }

.hc-ext-fold, .hc-preview-fold {
  border: 1px solid var(--ant-color-split, #ebebeb); border-radius: 10px;
  background: var(--color-background-secondary-default, #fafafa); padding: 8px 12px;
}
.hc-ext-fold > summary, .hc-preview-fold > summary {
  cursor: pointer; font-size: 12.5px; font-weight: 600; color: var(--color-button-ghost-foreground, #1447e6);
  list-style: none; display: inline-flex; align-items: center; gap: 6px; user-select: none;
}
.hc-ext-fold > summary::-webkit-details-marker, .hc-preview-fold > summary::-webkit-details-marker { display: none; }
.hc-ext-row { display: grid; grid-template-columns: 1fr 1.2fr auto; gap: 8px; margin-top: 10px; align-items: center; }
@media (max-width: 560px) { .hc-ext-row { grid-template-columns: 1fr; } }

.hc-var-bar { display: flex; flex-wrap: wrap; gap: 4px; align-items: center; }
.hc-var-chip {
  display: inline-flex; align-items: center; height: 24px; padding: 0 8px;
  border: 1px solid var(--color-border-button-default, #e5e5e5); border-radius: 6px;
  background: var(--color-background-secondary-default, #f5f5f5);
  color: var(--color-text-primary, #262626); font-size: 12px; cursor: pointer;
}
@media (hover: hover) {
  .hc-var-chip:hover { border-color: var(--color-button-ghost-foreground, #1447e6); color: var(--color-button-ghost-foreground, #1447e6); }
}

.hc-live-preview { display: flex; flex-direction: column; gap: 10px; margin-top: 10px; }
.hc-live-card {
  background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 11px 14px;
  font-size: 13px; line-height: 1.65; white-space: pre-wrap; word-break: break-word;
}
.hc-live-card-hd { font-weight: 600; color: #0f172a; padding-bottom: 6px; margin-bottom: 6px; border-bottom: 1px solid #f1f5f9; }
.hc-rule-foot { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; font-size: 12px; color: var(--color-text-secondary, #737373); padding-top: 4px; border-top: 1px solid var(--ant-color-split, #f0f0f0); }
.hc-inline-alert { padding: 10px 14px; border-radius: 10px; font-size: 13px; line-height: 1.5; }
.hc-inline-alert.is-err { background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; }
.hc-inline-alert.is-warn { background: #fffbeb; border: 1px solid #fde68a; color: #92400e; }
.hc-confirm-desc { margin: 0; font-size: 14px; line-height: 1.6; color: var(--color-text-primary, #171717); }
.hc-btn-danger { background: #dc2626 !important; border-color: #dc2626 !important; color: #fff !important; }
"""


def _render_audit_table_html(audit: list[dict[str, Any]]) -> str:
    if not audit:
        return (
            '<div class="ant-empty" style="padding:18px 0">'
            '<div class="ant-empty-title">暂无规则变更记录</div>'
            "</div>"
        )
    rows_html = []
    for item in audit:
        act = str(item.get("action") or "update")
        act_lbl = _AUDIT_ACTION_LABELS.get(act, act)
        rows_html.append(
            "<tr>"
            f'<td data-label="操作时间" style="white-space:nowrap">{escape(str(item.get("ts") or "—"))}</td>'
            f'<td data-label="操作人">{escape(str(item.get("actor") or "管理员"))}</td>'
            f'<td data-label="操作类型"><span class="hc-tag hc-tag-role">{escape(act_lbl)}</span></td>'
            f'<td data-label="涉及规则" data-card-title>{escape(str(item.get("rule_name") or item.get("rule_id") or "—"))}</td>'
            f'<td data-label="变更摘要">{escape(str(item.get("summary") or "—"))}</td>'
            "</tr>"
        )
    return (
        '<div class="ant-table-wrap"><table class="ant-table">'
        "<thead><tr><th>操作时间</th><th>操作人</th><th>操作类型</th><th>涉及规则</th><th>变更摘要</th></tr></thead>"
        f'<tbody>{"".join(rows_html)}</tbody></table></div>'
    )


def render_notify_management_panel(
    store: NotifyConfigStore,
    *,
    can_edit: bool = True,
    default_test_phone: str = "",
    current_actor_name: str = "",
    extra_top_html: str = "",
) -> str:
    """渲染可嵌入任意业务系统主体容器内的「通知管理」完整 HTML + 交互脚本。"""
    data = build_config_payload(
        store,
        can_edit=can_edit,
        default_test_phone=default_test_phone,
        current_actor_name=current_actor_name,
    )
    spec = data["system"]
    kpis = data["kpis"]
    logs = data["recent_logs"]
    audit = data["audit"]
    boot_json = safe_json_for_subfilter(data)

    new_btn = (
        '<button type="button" class="ant-btn ant-btn-primary" id="hc-btn-new">'
        '<svg class="ai" aria-hidden="true"><use href="#i-plus"/></svg>新建通知规则</button>'
        if can_edit
        else '<span class="ant-tag">只读浏览</span>'
    )

    log_rows_html = []
    for item in logs:
        ch = "飞书待办" if item.get("channel") == "todo" else "飞书通知"
        ch_cls = "hc-tag-todo" if item.get("channel") == "todo" else "hc-tag-notify"
        st = str(item.get("status") or "")
        st_lbl = {"sent": "已发送", "completed": "已完成闭环", "cancelled": "已取消", "failed": "发送失败", "dry_run": "演练记录"}.get(st, st or "已记录")
        st_cls = "hc-tag-on" if st in ("sent", "completed") else "hc-tag-off"
        log_rows_html.append(
            "<tr>"
            f'<td data-label="发送时间">{escape(str(item.get("created_at") or "—"))}</td>'
            f'<td data-label="触发场景" data-card-title>{escape(str(item.get("scene") or "—"))}</td>'
            f'<td data-label="发送方式"><span class="hc-tag {ch_cls}">{ch}</span></td>'
            f'<td data-label="接收对象">{escape(str(item.get("recipient_name") or "—"))}</td>'
            f'<td data-label="标题摘要">{escape(str(item.get("title") or "—"))}</td>'
            f'<td data-label="状态"><span class="hc-tag {st_cls}">{escape(st_lbl)}</span></td>'
            "</tr>"
        )
    if not log_rows_html:
        logs_table = (
            '<div class="ant-empty" style="padding:18px 0">'
            '<div class="ant-empty-title">暂无最近通知记录</div>'
            "</div>"
        )
    else:
        logs_table = (
            '<div class="ant-table-wrap"><table class="ant-table">'
            "<thead><tr><th>发送时间</th><th>触发场景</th><th>发送方式</th><th>接收对象</th><th>标题摘要</th><th>状态</th></tr></thead>"
            f'<tbody>{"".join(log_rows_html)}</tbody></table></div>'
        )

    audit_table = _render_audit_table_html(audit)
    extra_block = f'\n  <div id="hc-extra-top-slot">{extra_top_html}</div>' if extra_top_html else ""

    return f"""
<style>{_PANEL_CSS}</style>
<div class="hc-nm-wrap" id="hc-notify-manager" data-system-id="{escape(spec['id'], quote=True)}">
  <header class="ant-page-header">
    <div class="ant-page-header-heading">
      <h1>通知管理</h1>
    </div>
    <div class="ant-page-header-actions" style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
      <a class="ant-btn" href="/notifications/heroclaw" target="_blank" rel="noopener">
        <svg class="ai" aria-hidden="true"><use href="#i-bell"/></svg>HeroClaw通知控制台
      </a>
      {new_btn}
    </div>
  </header>

  <div class="hc-nm-kpis">
    <div class="hc-nm-kpi">
      <div class="hc-nm-kpi-lbl">已启用规则</div>
      <div class="hc-nm-kpi-val is-blue" id="hc-kpi-enabled">{kpis['enabled_rules']} / {kpis['total_rules']}</div>
    </div>
    <div class="hc-nm-kpi">
      <div class="hc-nm-kpi-lbl">飞书通知规则</div>
      <div class="hc-nm-kpi-val" id="hc-kpi-notify">{kpis['notify_rules']}</div>
    </div>
    <div class="hc-nm-kpi">
      <div class="hc-nm-kpi-lbl">飞书待办规则</div>
      <div class="hc-nm-kpi-val" id="hc-kpi-todo">{kpis['todo_rules']}</div>
    </div>
    <div class="hc-nm-kpi">
      <div class="hc-nm-kpi-lbl">近 7 日触达人数</div>
      <div class="hc-nm-kpi-val" id="hc-kpi-7d-total">{kpis['recent_people']}</div>
      <div class="hc-nm-kpi-sub" id="hc-kpi-7d-sub">通知 {kpis['recent_notify_people']} 人 · 待办 {kpis['recent_todo_people']} 人</div>
    </div>
  </div>{extra_block}

  <div id="hc-rules-list" class="hc-nm-list"></div>

  <div class="ant-card">
    <div class="ant-card-body">
      <div class="ds-collapse" data-ds-title="规则变更操作记录">
        <div id="hc-audit-logs-box">{audit_table}</div>
      </div>
    </div>
  </div>

  <div class="ant-card">
    <div class="ant-card-body">
      <div class="ds-collapse" data-ds-title="本系统最近发送记录">
        <div id="hc-recent-logs-box">{logs_table}</div>
      </div>
    </div>
  </div>
</div>

<!-- 编辑 / 新建通知规则弹窗（24px 标准留白，内部滚动） -->
<div class="hc-modal-mask" id="hc-rule-modal" role="dialog" aria-modal="true" aria-labelledby="hc-modal-title">
  <div class="hc-modal-dialog">
    <div class="hc-modal-head">
      <h3 id="hc-modal-title">编辑通知规则</h3>
      <button type="button" class="ds-close" id="hc-modal-close" aria-label="关闭"><svg class="ai" aria-hidden="true"><use href="#i-close"/></svg></button>
    </div>
    <form id="hc-rule-form" novalidate>
      <div class="hc-modal-body">
        <input type="hidden" id="hc-f-id" value="">
        <div class="hc-inline-alert is-err" id="hc-form-error" style="display:none" role="alert"></div>
        <div class="hc-form-grid">
          <div class="hc-field">
            <label for="hc-f-name">规则名称</label>
            <input type="text" id="hc-f-name" class="ant-input" maxlength="80" required placeholder="例如：超期跟进提醒">
          </div>
          <div class="hc-field">
            <label for="hc-f-enabled">启用状态</label>
            <select id="hc-f-enabled" class="ant-select">
              <option value="1">启用</option>
              <option value="0">停用</option>
            </select>
          </div>
        </div>

        <div class="hc-form-grid">
          <div class="hc-field">
            <label for="hc-f-trigger">触发条件</label>
            <select id="hc-f-trigger" class="ant-select"></select>
          </div>
          <div class="hc-field" id="hc-param-wrap">
            <label for="hc-f-param" id="hc-param-label">条件参数</label>
            <input type="text" id="hc-f-param" class="ant-input" placeholder="">
          </div>
        </div>

        <div class="hc-field">
          <label>发送方式</label>
          <div class="hc-seg-group" role="radiogroup" aria-label="发送方式">
            <label class="hc-seg-opt"><input type="radio" name="hc_delivery_mode" value="notify">仅发飞书通知</label>
            <label class="hc-seg-opt"><input type="radio" name="hc_delivery_mode" value="todo">仅发飞书待办</label>
            <label class="hc-seg-opt"><input type="radio" name="hc_delivery_mode" value="both" checked>飞书通知 + 待办</label>
          </div>
        </div>

        <div class="hc-field">
          <label>接收对象</label>
          <div class="hc-role-picks" id="hc-role-picks"></div>
        </div>

        <div class="hc-field" id="hc-group-wrap" style="display:none">
          <label for="hc-f-group">目标飞书群组</label>
          <input type="text" id="hc-f-group" class="ant-input" placeholder="填写群机器人地址，留空使用默认群">
        </div>

        <div class="hc-field">
          <label for="hc-staff-search">额外指定接收人</label>
          <div class="hc-picker-wrap">
            <div class="hc-chips" id="hc-custom-chips"></div>
            <input type="text" id="hc-staff-search" class="ant-input" autocomplete="off" placeholder="输入姓名、区域或门店搜索添加">
            <div class="hc-picker-dd" id="hc-staff-dropdown" role="listbox"></div>
          </div>
          <details class="hc-ext-fold" id="hc-ext-add-fold">
            <summary>+ 添加其他人员</summary>
            <div class="hc-ext-row">
              <input type="text" id="hc-ext-name" class="ant-input" maxlength="40" placeholder="姓名">
              <input type="text" id="hc-ext-phone" class="ant-input" maxlength="20" placeholder="11 位手机号">
              <button type="button" class="ant-btn ant-btn-sm" id="hc-ext-add-btn">添加</button>
            </div>
          </details>
        </div>

        <div id="hc-notify-head-row" class="hc-form-grid">
          <div class="hc-field">
            <label for="hc-f-title">通知标题模板</label>
            <input type="text" id="hc-f-title" class="ant-input" maxlength="200" placeholder="输入通知标题">
          </div>
          <div class="hc-field">
            <label for="hc-f-format">消息样式</label>
            <select id="hc-f-format" class="ant-select">
              <option value="card">飞书交互卡片</option>
              <option value="text">飞书文本消息</option>
            </select>
          </div>
        </div>

        <div class="hc-field">
          <div class="hc-label-row">
            <label for="hc-f-body" id="hc-body-label">通知正文模板</label>
            <div class="hc-var-bar" id="hc-var-bar"></div>
          </div>
          <textarea id="hc-f-body" class="ant-input" placeholder="输入消息正文内容"></textarea>
        </div>

        <div id="hc-todo-tpl-section" class="hc-form-grid">
          <div class="hc-field">
            <label for="hc-f-todo-summary">飞书待办标题模板</label>
            <input type="text" id="hc-f-todo-summary" class="ant-input" maxlength="300" placeholder="输入待办标题">
          </div>
          <div class="hc-field">
            <label for="hc-f-todo-due">待办截止时刻</label>
            <input type="text" id="hc-f-todo-due" class="ant-input" value="18:00" placeholder="18:00">
          </div>
        </div>

        <details class="hc-preview-fold" id="hc-preview-fold">
          <summary><svg class="ai" aria-hidden="true"><use href="#i-eye"/></svg>展开预览示例效果</summary>
          <div class="hc-live-preview">
            <div class="hc-live-card" id="hc-preview-notify">
              <div class="hc-live-card-hd" id="hc-preview-title"></div>
              <div id="hc-preview-body"></div>
            </div>
            <div class="hc-live-card" id="hc-preview-todo"></div>
          </div>
        </details>
      </div>
      <div class="hc-modal-foot">
        <button type="button" class="ant-btn" id="hc-modal-cancel">取消</button>
        <button type="submit" class="ant-btn ant-btn-primary" id="hc-modal-save">保存配置</button>
      </div>
    </form>
  </div>
</div>

<!-- 只读预览弹窗（24px 标准留白） -->
<div class="hc-modal-mask" id="hc-preview-modal" role="dialog" aria-modal="true" aria-labelledby="hc-pv-title">
  <div class="hc-modal-dialog is-sm">
    <div class="hc-modal-head">
      <h3 id="hc-pv-title">模板预览</h3>
      <button type="button" class="ds-close" id="hc-pv-close" aria-label="关闭"><svg class="ai" aria-hidden="true"><use href="#i-close"/></svg></button>
    </div>
    <div class="hc-modal-body">
      <div class="hc-live-card" id="hc-pv-notify">
        <div class="hc-live-card-hd" id="hc-pv-notify-title"></div>
        <div id="hc-pv-notify-body"></div>
      </div>
      <div class="hc-live-card" id="hc-pv-todo"></div>
    </div>
    <div class="hc-modal-foot">
      <button type="button" class="ant-btn ant-btn-primary" id="hc-pv-ok">关闭</button>
    </div>
  </div>
</div>

<!-- 二次确认弹窗（停用 / 恢复默认 / 删除，24px 标准留白） -->
<div class="hc-modal-mask" id="hc-confirm-modal" role="dialog" aria-modal="true" aria-labelledby="hc-cf-title">
  <div class="hc-modal-dialog is-sm">
    <div class="hc-modal-head">
      <h3 id="hc-cf-title">请确认操作</h3>
      <button type="button" class="ds-close" id="hc-cf-close" aria-label="关闭"><svg class="ai" aria-hidden="true"><use href="#i-close"/></svg></button>
    </div>
    <div class="hc-modal-body">
      <p class="hc-confirm-desc" id="hc-cf-desc"></p>
    </div>
    <div class="hc-modal-foot">
      <button type="button" class="ant-btn" id="hc-cf-cancel">取消</button>
      <button type="button" class="ant-btn ant-btn-primary hc-btn-danger" id="hc-cf-ok">确认执行</button>
    </div>
  </div>
</div>

<!-- 测试发送弹窗（24px 标准留白，按姓名选择测试接收人，严禁群发） -->
<div class="hc-modal-mask" id="hc-test-modal" role="dialog" aria-modal="true" aria-labelledby="hc-test-title">
  <div class="hc-modal-dialog is-sm">
    <div class="hc-modal-head">
      <h3 id="hc-test-title">测试发送</h3>
      <button type="button" class="ds-close" id="hc-test-close" aria-label="关闭"><svg class="ai" aria-hidden="true"><use href="#i-close"/></svg></button>
    </div>
    <form id="hc-test-form" novalidate>
      <div class="hc-modal-body">
        <input type="hidden" id="hc-test-rule-id" value="">
        <div class="hc-inline-alert is-warn">测试发送仅投递给指定的单人测试账号，不会向门店、督导或群组群发。</div>
        <div class="hc-field">
          <label for="hc-test-mode">测试方式</label>
          <select id="hc-test-mode" class="ant-select">
            <option value="real">真实发送（发送给指定测试接收人）</option>
            <option value="dry">演练验证（仅预览并记入演练日志）</option>
          </select>
        </div>
        <div id="hc-test-target-wrap" style="display:flex;flex-direction:column;gap:12px">
          <div class="hc-field">
            <label for="hc-test-staff-search">测试接收人</label>
            <input type="text" id="hc-test-staff-search" class="ant-input" autocomplete="off" placeholder="输入姓名筛选人员">
            <select id="hc-test-staff-select" class="ant-select"></select>
          </div>
          <details class="hc-ext-fold" id="hc-test-ext-fold">
            <summary>其他外部测试账号（输入手机号）</summary>
            <div style="margin-top:10px" class="hc-field">
              <label for="hc-test-phone">外部测试手机号</label>
              <input type="text" id="hc-test-phone" class="ant-input" maxlength="20" placeholder="输入 11 位飞书绑定手机号">
            </div>
          </details>
        </div>
        <div class="hc-inline-alert is-err" id="hc-test-error" style="display:none" role="alert"></div>
        <div class="hc-live-card" id="hc-test-result" style="display:none"></div>
      </div>
      <div class="hc-modal-foot">
        <button type="button" class="ant-btn" id="hc-test-cancel">关闭</button>
        <button type="submit" class="ant-btn ant-btn-primary" id="hc-test-submit">执行测试</button>
      </div>
    </form>
  </div>
</div>

<script id="hc-boot-data" type="application/json">{boot_json}</script>
<script>{_PANEL_JS}</script>
"""


_PANEL_JS = r"""
(function(){
  var bootEl = document.getElementById('hc-boot-data');
  if (!bootEl) return;
  var state = JSON.parse(bootEl.textContent || '{}');
  var spec = state.system || {};
  var staffDir = Array.isArray(state.staff_directory) ? state.staff_directory : [];
  var triggersByKey = {};
  (spec.triggers || []).forEach(function(t){ triggersByKey[t.key] = t; });
  var rolesByKey = {};
  (spec.roles || []).forEach(function(r){ rolesByKey[r.key] = r.label; });
  var allowedVars = new Set(spec.allowed_variables || []);
  var activeInput = null;
  var selectedCustoms = [];
  var tplManuallyEdited = false;
  var AUDIT_ACTION_LABELS = {
    create: '新建规则',
    update: '修改配置',
    enable: '启用规则',
    disable: '停用规则',
    reset: '恢复默认',
    delete: '删除规则'
  };

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function toast(type, msg) {
    if (window.MheroFeedback && typeof MheroFeedback.toast === 'function') {
      MheroFeedback.toast(msg, type);
    } else if (window.AntFeedback && AntFeedback.message && AntFeedback.message[type]) {
      AntFeedback.message[type](msg);
    } else if (window.antd && antd.message && antd.message[type]) {
      antd.message[type](msg);
    } else {
      alert(msg);
    }
  }

  function syncBodyScrollLock() {
    var anyOpen = document.querySelectorAll('.hc-modal-mask.is-open').length > 0;
    document.documentElement.classList.toggle('ds-modal-open', anyOpen);
    if (document.body) document.body.classList.toggle('ds-modal-open', anyOpen);
    if (window.MheroModalLock && typeof window.MheroModalLock.sync === 'function') {
      window.MheroModalLock.sync();
    }
  }

  function renderTpl(tpl) {
    var ctx = state.sample_context || {};
    return String(tpl || '').replace(/\{([^{}\r\n]+)\}/g, function(m, k){
      var key = k.trim();
      return Object.prototype.hasOwnProperty.call(ctx, key) ? ctx[key] : m;
    });
  }

  function validateTplText(text, label) {
    var s = String(text || '');
    if (!s) return '';
    var depth = 0, buf = '', tokens = [];
    for (var i = 0; i < s.length; i++) {
      var ch = s.charAt(i);
      if (ch === '{') {
        if (depth > 0) return label + '存在嵌套或未闭合的花括号，请检查 {变量名} 格式';
        depth = 1; buf = '';
      } else if (ch === '}') {
        if (depth === 0) return label + '存在多余的右花括号 }，请检查 {变量名} 格式';
        depth = 0;
        var tok = buf.trim();
        if (!tok || tok.indexOf('\n') >= 0 || tok.indexOf('\r') >= 0) {
          return label + '存在空占位符或跨行占位符，请使用完整的 {变量名}';
        }
        tokens.push(tok);
      } else if (depth > 0) {
        buf += ch;
      }
    }
    if (depth > 0) return label + '存在未闭合的左花括号 {，请检查 {变量名} 格式';
    if (allowedVars.size > 0 && tokens.length) {
      var bad = [];
      tokens.forEach(function(tk){
        if (!allowedVars.has(tk) && bad.indexOf(tk) < 0) bad.push('{' + tk + '}');
      });
      if (bad.length) return label + '包含未识别的变量 ' + bad.slice(0, 5).join('、') + '，请点击上方变量标签插入';
    }
    return '';
  }

  function validateRulePayload(payload) {
    if (!payload.name) return '请填写规则名称';
    var mode = payload.delivery_mode || 'notify';
    if (mode === 'notify' || mode === 'both') {
      if (!payload.title_template) return '请填写通知标题模板';
      var e1 = validateTplText(payload.title_template, '通知标题模板');
      if (e1) return e1;
      if (!payload.body_template) return '请填写通知正文模板';
      var e2 = validateTplText(payload.body_template, '通知正文模板');
      if (e2) return e2;
    }
    if (mode === 'todo' || mode === 'both') {
      if (!payload.todo_summary_template) return '请填写飞书待办标题模板';
      var e3 = validateTplText(payload.todo_summary_template, '飞书待办标题模板');
      if (e3) return e3;
      if (payload.body_template) {
        var e4 = validateTplText(payload.body_template, '待办说明模板');
        if (e4) return e4;
      }
      if (payload.todo_due_time && !/^([01]\d|2[0-3]):[0-5]\d$/.test(payload.todo_due_time)) {
        return '待办截止时刻格式须为 HH:MM（例如 18:00）';
      }
    }
    return '';
  }

  function modeBadge(mode) {
    if (mode === 'todo') return '<span class="hc-tag hc-tag-todo">仅发飞书待办</span>';
    if (mode === 'both') return '<span class="hc-tag hc-tag-both">飞书通知 + 待办</span>';
    return '<span class="hc-tag hc-tag-notify">仅发飞书通知</span>';
  }

  function updateKpis() {
    var rules = state.rules || [];
    var en = rules.filter(function(r){ return r.enabled; });
    var nCnt = en.filter(function(r){ return r.delivery_mode === 'notify' || r.delivery_mode === 'both'; }).length;
    var tCnt = en.filter(function(r){ return r.delivery_mode === 'todo' || r.delivery_mode === 'both'; }).length;
    var elEn = document.getElementById('hc-kpi-enabled');
    var elN = document.getElementById('hc-kpi-notify');
    var elT = document.getElementById('hc-kpi-todo');
    if (elEn) elEn.textContent = en.length + ' / ' + rules.length;
    if (elN) elN.textContent = String(nCnt);
    if (elT) elT.textContent = String(tCnt);
  }

  function renderAudit(audit) {
    var box = document.getElementById('hc-audit-logs-box');
    if (!box) return;
    var list = audit || state.audit || [];
    if (!list.length) {
      box.innerHTML = '<div class="ant-empty" style="padding:18px 0"><div class="ant-empty-title">暂无规则变更记录</div></div>';
      return;
    }
    var rows = list.map(function(it){
      var act = String(it.action || 'update');
      var actLbl = AUDIT_ACTION_LABELS[act] || act;
      return '<tr>' +
        '<td data-label="操作时间" style="white-space:nowrap">' + esc(it.ts || '—') + '</td>' +
        '<td data-label="操作人">' + esc(it.actor || '管理员') + '</td>' +
        '<td data-label="操作类型"><span class="hc-tag hc-tag-role">' + esc(actLbl) + '</span></td>' +
        '<td data-label="涉及规则" data-card-title>' + esc(it.rule_name || it.rule_id || '—') + '</td>' +
        '<td data-label="变更摘要">' + esc(it.summary || '—') + '</td>' +
        '</tr>';
    }).join('');
    box.innerHTML = '<div class="ant-table-wrap"><table class="ant-table"><thead><tr><th>操作时间</th><th>操作人</th><th>操作类型</th><th>涉及规则</th><th>变更摘要</th></tr></thead><tbody>' + rows + '</tbody></table></div>';
  }

  function renderRules() {
    var box = document.getElementById('hc-rules-list');
    if (!box) return;
    updateKpis();
    var rules = state.rules || [];
    if (!rules.length) {
      box.innerHTML = '<div class="ant-card"><div class="ant-card-body"><div class="ant-empty"><div class="ant-empty-title">暂未配置通知规则</div></div></div></div>';
      return;
    }
    box.innerHTML = rules.map(function(r){
      var t = triggersByKey[r.trigger_type] || { label: r.trigger_type };
      var paramText = '';
      if (t.param_key && r.trigger_params && r.trigger_params[t.param_key] !== undefined && r.trigger_params[t.param_key] !== '') {
        paramText = ' · ' + esc(t.param_label || '参数') + '：' + esc(r.trigger_params[t.param_key]);
      }
      var roleTags = (r.recipient_roles || []).map(function(rk){
        return '<span class="hc-tag hc-tag-role">' + esc(rolesByKey[rk] || rk) + '</span>';
      }).join('');
      var customTags = (r.custom_recipients || []).map(function(c){
        return '<span class="hc-tag hc-tag-role">' + esc(c.name || '指定人员') + '</span>';
      }).join('');
      var whoHtml = (roleTags + customTags) || '<span style="color:#737373">未选择接收对象</span>';

      var tplBlocks = [];
      if (r.delivery_mode === 'notify' || r.delivery_mode === 'both') {
        var fmtLbl = r.msg_format === 'text' ? '文本消息' : '交互卡片';
        tplBlocks.push('<div class="hc-tpl-box"><div class="hc-tpl-head">飞书通知（' + fmtLbl + '）：' + esc(r.title_template) + '</div>' + esc(r.body_template) + '</div>');
      }
      if (r.delivery_mode === 'todo' || r.delivery_mode === 'both') {
        tplBlocks.push('<div class="hc-tpl-box"><div class="hc-tpl-head">飞书待办（当日 ' + esc(r.todo_due_time || '18:00') + ' 截止）</div>' + esc(r.todo_summary_template) + '</div>');
      }

      var btns = '';
      if (state.can_edit) {
        btns =
          '<button type="button" class="ant-btn ant-btn-sm" data-act="edit" data-id="' + esc(r.id) + '"><svg class="ai" aria-hidden="true"><use href="#i-edit"/></svg>编辑</button>' +
          '<button type="button" class="ant-btn ant-btn-sm" data-act="test" data-id="' + esc(r.id) + '"><svg class="ai" aria-hidden="true"><use href="#i-play-circle"/></svg>测试发送</button>' +
          '<button type="button" class="ant-btn ant-btn-sm" data-act="toggle" data-id="' + esc(r.id) + '">' + (r.enabled ? '停用' : '启用') + '</button>' +
          '<button type="button" class="ant-btn ant-btn-sm" data-act="delete" data-id="' + esc(r.id) + '">' + (r.is_builtin ? '恢复默认' : '删除') + '</button>';
      } else {
        btns =
          '<button type="button" class="ant-btn ant-btn-sm" data-act="preview" data-id="' + esc(r.id) + '"><svg class="ai" aria-hidden="true"><use href="#i-eye"/></svg>预览效果</button>';
      }

      var footInfo = '最近修改：' + esc(r.updated_by || '系统') + ' · ' + esc(r.updated_at || '—');

      return (
        '<article class="hc-rule-card' + (r.enabled ? '' : ' is-off') + '" data-rule-id="' + esc(r.id) + '">' +
          '<div class="hc-rule-top">' +
            '<div class="hc-rule-heading">' +
              '<h2 class="hc-rule-name">' + esc(r.name) + '</h2>' +
              '<span class="hc-tag ' + (r.enabled ? 'hc-tag-on' : 'hc-tag-off') + '">' + (r.enabled ? '启用中' : '已停用') + '</span>' +
              modeBadge(r.delivery_mode) +
            '</div>' +
            '<div class="hc-rule-actions">' + btns + '</div>' +
          '</div>' +
          '<div class="hc-rule-meta">' +
            '<div class="hc-meta-item"><div class="hc-meta-lbl">触发条件</div><div class="hc-meta-val"><span>' + esc(t.label) + paramText + '</span></div></div>' +
            '<div class="hc-meta-item"><div class="hc-meta-lbl">接收对象</div><div class="hc-meta-val">' + whoHtml + '</div></div>' +
          '</div>' +
          '<div class="hc-tpl-preview">' + tplBlocks.join('') + '</div>' +
          '<div class="hc-rule-foot"><span>' + footInfo + '</span><span>' + (r.is_builtin ? '内置规则' : '自定义规则') + '</span></div>' +
        '</article>'
      );
    }).join('');
  }

  /* ---- 人员搜索多选组件（仅展示姓名，不显示手机号） ---- */
  function customKey(item) {
    return item.open_id || item.phone || item.name || '';
  }

  function renderCustomChips() {
    var box = document.getElementById('hc-custom-chips');
    if (!box) return;
    box.innerHTML = selectedCustoms.map(function(c, idx){
      return '<span class="hc-chip"><span>' + esc(c.name || '指定人员') + '</span>' +
        '<button type="button" class="hc-chip-x" data-rm-custom="' + idx + '" aria-label="移除">×</button></span>';
    }).join('');
  }

  var customChipsEl = document.getElementById('hc-custom-chips');
  if (customChipsEl) {
    customChipsEl.addEventListener('click', function(e){
      var btn = e.target.closest('[data-rm-custom]');
      if (!btn) return;
      var idx = parseInt(btn.getAttribute('data-rm-custom'), 10);
      if (!isNaN(idx) && idx >= 0 && idx < selectedCustoms.length) {
        selectedCustoms.splice(idx, 1);
        renderCustomChips();
      }
    });
  }

  var staffSearch = document.getElementById('hc-staff-search');
  var staffDd = document.getElementById('hc-staff-dropdown');
  function renderStaffDropdown(query) {
    if (!staffDd) return;
    var q = String(query || '').trim().toLowerCase();
    var chosen = new Set(selectedCustoms.map(customKey));
    var matches = staffDir.filter(function(p){
      if (chosen.has(p.open_id)) return false;
      if (!q) return true;
      var hay = ((p.name || '') + ' ' + (p.role_label || '') + ' ' + (p.region || '') + ' ' + (p.store_name || '')).toLowerCase();
      return hay.indexOf(q) >= 0;
    }).slice(0, 30);
    if (!matches.length) {
      staffDd.innerHTML = '<div style="padding:8px 10px;font-size:12.5px;color:#737373">未找到匹配人员</div>';
    } else {
      staffDd.innerHTML = matches.map(function(p){
        var meta = [p.role_label, p.region, p.store_name].filter(Boolean).join(' · ');
        return '<button type="button" class="hc-picker-opt" data-pick-oid="' + esc(p.open_id) + '" data-pick-name="' + esc(p.name) + '">' +
          '<span>' + esc(p.name) + '</span><span class="hc-picker-meta">' + esc(meta) + '</span></button>';
      }).join('');
    }
    staffDd.classList.add('is-open');
  }
  if (staffSearch && staffDd) {
    staffSearch.addEventListener('focus', function(){ renderStaffDropdown(staffSearch.value); });
    staffSearch.addEventListener('input', function(){ renderStaffDropdown(staffSearch.value); });
    staffDd.addEventListener('click', function(e){
      var opt = e.target.closest('[data-pick-oid]');
      if (!opt) return;
      var oid = opt.getAttribute('data-pick-oid') || '';
      var nm = opt.getAttribute('data-pick-name') || '';
      if (oid && !selectedCustoms.some(function(x){ return x.open_id === oid; })) {
        selectedCustoms.push({ name: nm, open_id: oid });
        renderCustomChips();
      }
      staffSearch.value = '';
      staffDd.classList.remove('is-open');
    });
    document.addEventListener('click', function(e){
      if (!e.target.closest('.hc-picker-wrap')) staffDd.classList.remove('is-open');
    });
  }

  var extAddBtn = document.getElementById('hc-ext-add-btn');
  if (extAddBtn) {
    extAddBtn.addEventListener('click', function(){
      var nmEl = document.getElementById('hc-ext-name');
      var phEl = document.getElementById('hc-ext-phone');
      var nm = nmEl ? nmEl.value.trim() : '';
      var rawPh = phEl ? phEl.value.trim() : '';
      var digits = rawPh.replace(/\D/g, '');
      if (digits.length === 13 && digits.slice(0, 2) === '86') digits = digits.slice(2);
      if (!nm) { toast('error', '请填写姓名'); return; }
      if (!/^1[3-9]\d{9}$/.test(digits)) { toast('error', '请填写有效的 11 位手机号'); return; }
      if (!selectedCustoms.some(function(x){ return x.phone === digits; })) {
        selectedCustoms.push({ name: nm, phone: digits });
        renderCustomChips();
      }
      if (nmEl) nmEl.value = '';
      if (phEl) phEl.value = '';
      var fold = document.getElementById('hc-ext-add-fold');
      if (fold) fold.open = false;
    });
  }

  /* ---- 触发条件 / 角色 / 变量栏初始化 ---- */
  var trigSel = document.getElementById('hc-f-trigger');
  if (trigSel) {
    trigSel.innerHTML = (spec.triggers || []).map(function(t){
      return '<option value="' + esc(t.key) + '">' + esc(t.label) + '</option>';
    }).join('');
  }
  var roleBox = document.getElementById('hc-role-picks');
  if (roleBox) {
    roleBox.innerHTML = (spec.roles || []).map(function(r){
      return '<label class="hc-role-pick"><input type="checkbox" name="hc_role" value="' + esc(r.key) + '"><span>' + esc(r.label) + '</span></label>';
    }).join('');
    roleBox.addEventListener('change', syncGroupVisibility);
  }
  function syncGroupVisibility() {
    var grpWrap = document.getElementById('hc-group-wrap');
    if (!grpWrap) return;
    var grpChk = document.querySelector('input[name="hc_role"][value="group"]');
    grpWrap.style.display = (grpChk && grpChk.checked) ? '' : 'none';
  }

  var varBar = document.getElementById('hc-var-bar');
  if (varBar) {
    varBar.innerHTML = (spec.variables || []).map(function(v){
      return '<button type="button" class="hc-var-chip" data-var="{' + esc(v.key) + '}">+' + esc(v.key) + '</button>';
    }).join('');
    varBar.addEventListener('click', function(e){
      var btn = e.target.closest('[data-var]');
      if (!btn) return;
      var token = btn.getAttribute('data-var') || '';
      var target = activeInput || document.getElementById('hc-f-body');
      if (!target) return;
      var start = target.selectionStart != null ? target.selectionStart : target.value.length;
      var end = target.selectionEnd != null ? target.selectionEnd : target.value.length;
      target.value = target.value.slice(0, start) + token + target.value.slice(end);
      target.focus();
      target.selectionStart = target.selectionEnd = start + token.length;
      tplManuallyEdited = true;
      syncModalPreview();
    });
  }

  ['hc-f-title', 'hc-f-body', 'hc-f-todo-summary', 'hc-f-todo-due'].forEach(function(id){
    var el = document.getElementById(id);
    if (el) {
      el.addEventListener('focus', function(){ activeInput = el; });
      el.addEventListener('input', function(){ tplManuallyEdited = true; syncModalPreview(); });
    }
  });

  function currentSelectedMode() {
    var checked = document.querySelector('input[name="hc_delivery_mode"]:checked');
    return checked ? checked.value : 'both';
  }

  function showFormError(msg) {
    var box = document.getElementById('hc-form-error');
    if (!box) return;
    if (msg) {
      box.textContent = msg;
      box.style.display = '';
    } else {
      box.textContent = '';
      box.style.display = 'none';
    }
  }

  function applyTriggerDefaultTemplates(tKey) {
    var t = triggersByKey[tKey] || {};
    var firstVar = (spec.variables && spec.variables[0] && spec.variables[0].key) || '门店名称';
    var titleEl = document.getElementById('hc-f-title');
    var bodyEl = document.getElementById('hc-f-body');
    var todoEl = document.getElementById('hc-f-todo-summary');
    if (titleEl) titleEl.value = t.default_title_template || ((spec.name || '业务') + '通知 · {' + firstVar + '}');
    if (bodyEl) bodyEl.value = t.default_body_template || ('涉及对象：{' + firstVar + '}\n请及时查看处理。');
    if (todoEl) todoEl.value = t.default_todo_template || ('处理' + (t.label || '业务事项') + '：{' + firstVar + '}');
  }

  function syncTriggerParamUI(rule) {
    var tKey = trigSel ? trigSel.value : '';
    var t = triggersByKey[tKey] || {};
    var wrap = document.getElementById('hc-param-wrap');
    var lbl = document.getElementById('hc-param-label');
    var inp = document.getElementById('hc-f-param');
    if (!t.param_key) {
      if (wrap) wrap.style.display = 'none';
      return;
    }
    if (wrap) wrap.style.display = '';
    if (lbl) lbl.textContent = t.param_label || '条件参数';
    if (inp) {
      inp.type = t.param_type === 'number' ? 'number' : 'text';
      var val = (rule && rule.trigger_params && rule.trigger_params[t.param_key] !== undefined)
        ? rule.trigger_params[t.param_key]
        : (t.param_default != null ? t.param_default : '');
      inp.value = String(val);
    }
  }

  function syncModalPreview() {
    var mode = currentSelectedMode();
    var notifyHead = document.getElementById('hc-notify-head-row');
    var bodyLbl = document.getElementById('hc-body-label');
    var todoSec = document.getElementById('hc-todo-tpl-section');
    var prevNotify = document.getElementById('hc-preview-notify');
    var prevTodo = document.getElementById('hc-preview-todo');
    var showN = (mode === 'notify' || mode === 'both');
    var showT = (mode === 'todo' || mode === 'both');
    if (notifyHead) notifyHead.style.display = showN ? 'grid' : 'none';
    if (bodyLbl) bodyLbl.textContent = showN ? '通知正文模板' : '待办说明模板';
    if (todoSec) todoSec.style.display = showT ? 'grid' : 'none';
    if (prevNotify) prevNotify.style.display = showN ? '' : 'none';
    if (prevTodo) prevTodo.style.display = showT ? '' : 'none';

    var titleVal = document.getElementById('hc-f-title').value;
    var bodyVal = document.getElementById('hc-f-body').value;
    var todoVal = document.getElementById('hc-f-todo-summary').value;
    var dueVal = document.getElementById('hc-f-todo-due').value || '18:00';
    document.getElementById('hc-preview-title').textContent = '飞书通知：' + renderTpl(titleVal);
    document.getElementById('hc-preview-body').textContent = renderTpl(bodyVal);
    prevTodo.textContent = '飞书待办：' + renderTpl(todoVal) + '（当日 ' + dueVal + ' 截止）';
    showFormError('');
  }

  if (trigSel) {
    trigSel.addEventListener('change', function(){
      syncTriggerParamUI(null);
      if (!tplManuallyEdited) {
        applyTriggerDefaultTemplates(trigSel.value);
        syncModalPreview();
      }
    });
  }
  document.querySelectorAll('input[name="hc_delivery_mode"]').forEach(function(rad){
    rad.addEventListener('change', syncModalPreview);
  });

  var ruleModal = document.getElementById('hc-rule-modal');
  function openRuleModal(rule) {
    if (!state.can_edit) return;
    var isNew = !rule;
    tplManuallyEdited = !isNew;
    var firstKey = (spec.triggers && spec.triggers[0] && spec.triggers[0].key) || '';
    var firstTrig = triggersByKey[firstKey] || {};
    var base = rule || {
      id: '',
      name: '',
      enabled: true,
      trigger_type: firstKey,
      trigger_params: {},
      delivery_mode: 'both',
      msg_format: 'card',
      recipient_roles: (spec.roles || []).slice(0, 2).map(function(r){ return r.key; }),
      custom_recipients: [],
      group_target: '',
      title_template: firstTrig.default_title_template || '',
      body_template: firstTrig.default_body_template || '',
      todo_summary_template: firstTrig.default_todo_template || '',
      todo_due_time: '18:00'
    };
    document.getElementById('hc-modal-title').textContent = isNew ? '新建通知规则' : ('编辑规则：' + base.name);
    document.getElementById('hc-f-id').value = base.id || '';
    document.getElementById('hc-f-name').value = base.name || '';
    document.getElementById('hc-f-enabled').value = base.enabled ? '1' : '0';
    if (trigSel) trigSel.value = base.trigger_type;
    syncTriggerParamUI(base);
    document.querySelectorAll('input[name="hc_delivery_mode"]').forEach(function(rad){
      rad.checked = (rad.value === (base.delivery_mode || 'notify'));
    });
    var rSet = new Set(base.recipient_roles || []);
    document.querySelectorAll('input[name="hc_role"]').forEach(function(chk){
      chk.checked = rSet.has(chk.value);
    });
    syncGroupVisibility();
    selectedCustoms = (base.custom_recipients || []).map(function(c){
      var out = { name: c.name || '指定人员' };
      if (c.open_id) out.open_id = c.open_id;
      if (c.phone) out.phone = c.phone;
      return out;
    });
    renderCustomChips();
    if (staffSearch) staffSearch.value = '';
    if (staffDd) staffDd.classList.remove('is-open');
    var extFold = document.getElementById('hc-ext-add-fold');
    if (extFold) extFold.open = false;
    var pvFold = document.getElementById('hc-preview-fold');
    if (pvFold) pvFold.open = false;

    document.getElementById('hc-f-group').value = base.group_target || '';
    document.getElementById('hc-f-format').value = base.msg_format || 'card';
    if (isNew && !base.body_template) {
      applyTriggerDefaultTemplates(base.trigger_type);
    } else {
      document.getElementById('hc-f-title').value = base.title_template || '';
      document.getElementById('hc-f-body').value = base.body_template || '';
      document.getElementById('hc-f-todo-summary').value = base.todo_summary_template || '';
    }
    document.getElementById('hc-f-todo-due').value = base.todo_due_time || '18:00';
    syncModalPreview();
    ruleModal.classList.add('is-open');
    syncBodyScrollLock();
  }

  function closeRuleModal() { ruleModal.classList.remove('is-open'); syncBodyScrollLock(); }
  document.getElementById('hc-modal-close').addEventListener('click', closeRuleModal);
  document.getElementById('hc-modal-cancel').addEventListener('click', closeRuleModal);
  ruleModal.addEventListener('click', function(e){ if (e.target === ruleModal) closeRuleModal(); });

  var previewModal = document.getElementById('hc-preview-modal');
  function openPreviewModal(rule) {
    document.getElementById('hc-pv-title').textContent = '预览：' + (rule.name || '');
    var mode = rule.delivery_mode || 'notify';
    var showN = (mode === 'notify' || mode === 'both');
    var showT = (mode === 'todo' || mode === 'both');
    var pn = document.getElementById('hc-pv-notify');
    var pt = document.getElementById('hc-pv-todo');
    if (pn) pn.style.display = showN ? '' : 'none';
    if (pt) pt.style.display = showT ? '' : 'none';
    document.getElementById('hc-pv-notify-title').textContent = '飞书通知：' + renderTpl(rule.title_template || '');
    document.getElementById('hc-pv-notify-body').textContent = renderTpl(rule.body_template || '');
    pt.textContent = '飞书待办：' + renderTpl(rule.todo_summary_template || '') + '（当日 ' + (rule.todo_due_time || '18:00') + ' 截止）';
    previewModal.classList.add('is-open');
    syncBodyScrollLock();
  }
  function closePreviewModal() { previewModal.classList.remove('is-open'); syncBodyScrollLock(); }
  document.getElementById('hc-pv-close').addEventListener('click', closePreviewModal);
  document.getElementById('hc-pv-ok').addEventListener('click', closePreviewModal);
  previewModal.addEventListener('click', function(e){ if (e.target === previewModal) closePreviewModal(); });

  var confirmModal = document.getElementById('hc-confirm-modal');
  var pendingConfirmAction = null;
  function openConfirmModal(title, desc, okText, onConfirm) {
    document.getElementById('hc-cf-title').textContent = title || '请确认操作';
    document.getElementById('hc-cf-desc').textContent = desc || '';
    document.getElementById('hc-cf-ok').textContent = okText || '确认执行';
    pendingConfirmAction = onConfirm;
    confirmModal.classList.add('is-open');
    syncBodyScrollLock();
  }
  function closeConfirmModal() {
    confirmModal.classList.remove('is-open');
    pendingConfirmAction = null;
    syncBodyScrollLock();
  }
  document.getElementById('hc-cf-close').addEventListener('click', closeConfirmModal);
  document.getElementById('hc-cf-cancel').addEventListener('click', closeConfirmModal);
  confirmModal.addEventListener('click', function(e){ if (e.target === confirmModal) closeConfirmModal(); });
  document.getElementById('hc-cf-ok').addEventListener('click', async function(){
    var fn = pendingConfirmAction;
    closeConfirmModal();
    if (typeof fn === 'function') await fn();
  });

  var newBtn = document.getElementById('hc-btn-new');
  if (newBtn) newBtn.addEventListener('click', function(){ openRuleModal(null); });

  document.getElementById('hc-rule-form').addEventListener('submit', async function(e){
    e.preventDefault();
    var tKey = trigSel ? trigSel.value : '';
    var t = triggersByKey[tKey] || {};
    var tParams = {};
    if (t.param_key) {
      tParams[t.param_key] = document.getElementById('hc-f-param').value;
    }
    var roles = [];
    document.querySelectorAll('input[name="hc_role"]:checked').forEach(function(chk){ roles.push(chk.value); });
    var payload = {
      id: document.getElementById('hc-f-id').value,
      name: document.getElementById('hc-f-name').value.trim(),
      enabled: document.getElementById('hc-f-enabled').value === '1',
      trigger_type: tKey,
      trigger_params: tParams,
      delivery_mode: currentSelectedMode(),
      msg_format: document.getElementById('hc-f-format').value,
      recipient_roles: roles,
      custom_recipients: selectedCustoms,
      group_target: roles.indexOf('group') >= 0 ? document.getElementById('hc-f-group').value.trim() : '',
      title_template: document.getElementById('hc-f-title').value.trim(),
      body_template: document.getElementById('hc-f-body').value.trim(),
      todo_summary_template: document.getElementById('hc-f-todo-summary').value.trim(),
      todo_due_time: document.getElementById('hc-f-todo-due').value.trim() || '18:00'
    };
    var errText = validateRulePayload(payload);
    if (errText) {
      showFormError(errText);
      toast('error', errText);
      return;
    }
    showFormError('');
    try {
      var resp = await fetch("/api/notifications/rules", {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      var res = await resp.json();
      if (!resp.ok || !res.ok) throw new Error(res.error || '保存失败');
      state.rules = res.rules;
      if (Array.isArray(res.audit)) state.audit = res.audit;
      renderRules();
      renderAudit(state.audit);
      closeRuleModal();
      toast('success', '通知配置已保存');
    } catch (err) {
      showFormError(err.message || '保存失败');
      toast('error', err.message || '保存失败');
    }
  });

  /* ---- 测试发送弹窗：按姓名搜索/选择测试接收人 ---- */
  var testModal = document.getElementById('hc-test-modal');
  var testModeSel = document.getElementById('hc-test-mode');
  var testSearchInp = document.getElementById('hc-test-staff-search');
  var testStaffSel = document.getElementById('hc-test-staff-select');

  function populateTestStaffSelect(filterText, preferName) {
    if (!testStaffSel) return;
    var q = String(filterText || '').trim().toLowerCase();
    var prevVal = testStaffSel.value;
    var items = staffDir.filter(function(p){
      if (!q) return true;
      var hay = ((p.name || '') + ' ' + (p.role_label || '') + ' ' + (p.region || '') + ' ' + (p.store_name || '')).toLowerCase();
      return hay.indexOf(q) >= 0;
    });
    if (!items.length) {
      testStaffSel.innerHTML = '<option value="">通讯录暂无可选人员（请展开下方输入手机号）</option>';
      return;
    }
    testStaffSel.innerHTML = '<option value="">请选择测试接收人</option>' + items.map(function(p){
      var meta = [p.role_label, p.region || p.store_name].filter(Boolean).join(' · ');
      var lbl = meta ? (p.name + '（' + meta + '）') : p.name;
      return '<option value="' + esc(p.open_id) + '" data-name="' + esc(p.name) + '">' + esc(lbl) + '</option>';
    }).join('');
    if (preferName) {
      var hit = items.find(function(p){ return p.name === preferName; });
      if (hit) { testStaffSel.value = hit.open_id; return; }
    }
    if (prevVal && items.some(function(p){ return p.open_id === prevVal; })) {
      testStaffSel.value = prevVal;
    }
  }
  if (testSearchInp) {
    testSearchInp.addEventListener('input', function(){ populateTestStaffSelect(testSearchInp.value, ''); });
  }

  function syncTestModeUI() {
    var isReal = testModeSel.value === 'real';
    var wrap = document.getElementById('hc-test-target-wrap');
    if (wrap) wrap.style.display = isReal ? 'flex' : 'none';
    var errEl = document.getElementById('hc-test-error');
    if (errEl) errEl.style.display = 'none';
  }
  testModeSel.addEventListener('change', syncTestModeUI);
  function closeTestModal() { testModal.classList.remove('is-open'); syncBodyScrollLock(); }
  document.getElementById('hc-test-close').addEventListener('click', closeTestModal);
  document.getElementById('hc-test-cancel').addEventListener('click', closeTestModal);
  testModal.addEventListener('click', function(e){ if (e.target === testModal) closeTestModal(); });

  document.getElementById('hc-test-form').addEventListener('submit', async function(e){
    e.preventDefault();
    var rid = document.getElementById('hc-test-rule-id').value;
    var isDry = testModeSel.value !== 'real';
    var extFold = document.getElementById('hc-test-ext-fold');
    var phoneInput = document.getElementById('hc-test-phone');
    var rawPhone = phoneInput ? phoneInput.value.trim() : '';
    var digits = rawPhone.replace(/\D/g, '');
    if (digits.length === 13 && digits.slice(0, 2) === '86') digits = digits.slice(2);

    var useExtPhone = Boolean(extFold && extFold.open && digits);
    var selOid = (!useExtPhone && testStaffSel) ? testStaffSel.value : '';
    var selOpt = (!useExtPhone && testStaffSel && testStaffSel.selectedOptions && testStaffSel.selectedOptions[0]) ? testStaffSel.selectedOptions[0] : null;
    var selName = selOpt ? (selOpt.getAttribute('data-name') || '') : '';

    var errBox = document.getElementById('hc-test-error');
    var resBox = document.getElementById('hc-test-result');
    if (!isDry && !selOid && !/^1[3-9]\d{9}$/.test(digits)) {
      var msg = '请选择一位测试接收人，或展开填写有效的 11 位外部测试手机号';
      if (errBox) { errBox.textContent = msg; errBox.style.display = ''; }
      toast('error', msg);
      return;
    }
    if (errBox) errBox.style.display = 'none';
    try {
      var resp = await fetch("/api/notifications/test", {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          rule_id: rid,
          dry_run: isDry,
          test_open_id: selOid,
          recipient_name: selName,
          test_phone: selOid ? '' : digits
        })
      });
      var data = await resp.json();
      if (!resp.ok || !data.ok) throw new Error(data.error || '测试未成功');
      var rd = data.rendered || {};
      resBox.style.display = '';
      resBox.textContent = data.message + '\n标题：' + (rd.title || '') + '\n正文：' + (rd.body || '') + (rd.delivery_mode !== 'notify' ? ('\n待办：' + (rd.todo_summary || '')) : '');
      toast('success', data.message || '测试完成');
      refreshLogsAndKpis();
    } catch (err) {
      if (errBox) { errBox.textContent = err.message || '测试失败'; errBox.style.display = ''; }
      toast('error', err.message || '测试失败');
    }
  });

  async function refreshLogsAndKpis() {
    try {
      var r = await fetch("/api/notifications/config", { credentials: 'same-origin' });
      if (!r.ok) return;
      var cfg = await r.json();
      if (!cfg || !cfg.ok) return;
      var kp = cfg.kpis || {};
      var elTot = document.getElementById('hc-kpi-7d-total');
      var elSub = document.getElementById('hc-kpi-7d-sub');
      if (elTot && kp.recent_people != null) elTot.textContent = String(kp.recent_people);
      if (elSub) elSub.textContent = '通知 ' + (kp.recent_notify_people || 0) + ' 人 · 待办 ' + (kp.recent_todo_people || 0) + ' 人';
      if (Array.isArray(cfg.audit)) {
        state.audit = cfg.audit;
        renderAudit(state.audit);
      }
      var box = document.getElementById('hc-recent-logs-box');
      var logs = cfg.recent_logs || [];
      if (box && logs.length) {
        var stMap = { sent: '已发送', completed: '已完成闭环', cancelled: '已取消', failed: '发送失败', dry_run: '演练记录' };
        var rows = logs.map(function(it){
          var isTodo = it.channel === 'todo';
          var ch = isTodo ? '飞书待办' : '飞书通知';
          var chCls = isTodo ? 'hc-tag-todo' : 'hc-tag-notify';
          var st = String(it.status || '');
          var stLbl = stMap[st] || st || '已记录';
          var stCls = (st === 'sent' || st === 'completed') ? 'hc-tag-on' : 'hc-tag-off';
          return '<tr>' +
            '<td data-label="发送时间">' + esc(it.created_at || '—') + '</td>' +
            '<td data-label="触发场景" data-card-title>' + esc(it.scene || '—') + '</td>' +
            '<td data-label="发送方式"><span class="hc-tag ' + chCls + '">' + ch + '</span></td>' +
            '<td data-label="接收对象">' + esc(it.recipient_name || '—') + '</td>' +
            '<td data-label="标题摘要">' + esc(it.title || '—') + '</td>' +
            '<td data-label="状态"><span class="hc-tag ' + stCls + '">' + esc(stLbl) + '</span></td>' +
            '</tr>';
        }).join('');
        box.innerHTML = '<div class="ant-table-wrap"><table class="ant-table"><thead><tr><th>发送时间</th><th>触发场景</th><th>发送方式</th><th>接收对象</th><th>标题摘要</th><th>状态</th></tr></thead><tbody>' + rows + '</tbody></table></div>';
      }
    } catch (_e) {}
  }

  async function execToggle(rule) {
    try {
      var resp = await fetch("/api/notifications/rules/" + encodeURIComponent(rule.id) + "/toggle", {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: !rule.enabled })
      });
      var data = await resp.json();
      if (!resp.ok || !data.ok) throw new Error(data.error || '操作失败');
      state.rules = data.rules;
      if (Array.isArray(data.audit)) state.audit = data.audit;
      renderRules();
      renderAudit(state.audit);
      toast('success', rule.enabled ? '已停用该通知规则' : '已启用该通知规则');
    } catch (err) {
      toast('error', err.message || '操作失败');
    }
  }

  async function execDeleteOrReset(rule) {
    try {
      var resp2 = await fetch("/api/notifications/rules/" + encodeURIComponent(rule.id) + "/delete", {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' }
      });
      var data2 = await resp2.json();
      if (!resp2.ok || !data2.ok) throw new Error(data2.error || '操作失败');
      state.rules = data2.rules;
      if (Array.isArray(data2.audit)) state.audit = data2.audit;
      renderRules();
      renderAudit(state.audit);
      toast('success', data2.message || '操作成功');
    } catch (err) {
      toast('error', err.message || '操作失败');
    }
  }

  document.getElementById('hc-rules-list').addEventListener('click', function(e){
    var btn = e.target.closest('[data-act]');
    if (!btn) return;
    var act = btn.getAttribute('data-act');
    var rid = btn.getAttribute('data-id');
    var rule = (state.rules || []).find(function(x){ return x.id === rid; });
    if (!rule) return;
    if (act === 'preview') {
      openPreviewModal(rule);
    } else if (act === 'edit') {
      openRuleModal(rule);
    } else if (act === 'test') {
      document.getElementById('hc-test-rule-id').value = rule.id;
      document.getElementById('hc-test-title').textContent = '测试发送：' + rule.name;
      document.getElementById('hc-test-result').style.display = 'none';
      document.getElementById('hc-test-error').style.display = 'none';
      if (testSearchInp) testSearchInp.value = '';
      var extFold = document.getElementById('hc-test-ext-fold');
      if (extFold) extFold.open = (staffDir.length === 0);
      var phoneInp = document.getElementById('hc-test-phone');
      if (phoneInp) phoneInp.value = '';
      populateTestStaffSelect('', state.current_actor_name || '');
      syncTestModeUI();
      testModal.classList.add('is-open');
      syncBodyScrollLock();
    } else if (act === 'toggle') {
      if (rule.enabled) {
        openConfirmModal(
          '确认停用通知规则',
          '确认停用「' + rule.name + '」？停用后该场景将暂停发送飞书通知与飞书待办，后续可随时重新启用。',
          '确认停用',
          function(){ return execToggle(rule); }
        );
      } else {
        execToggle(rule);
      }
    } else if (act === 'delete') {
      if (rule.is_builtin) {
        openConfirmModal(
          '确认恢复默认配置',
          '确认将内置规则「' + rule.name + '」恢复为默认模板与参数？当前的自定义修改将被覆盖。',
          '确认恢复默认',
          function(){ return execDeleteOrReset(rule); }
        );
      } else {
        openConfirmModal(
          '确认删除通知规则',
          '确认删除自定义通知规则「' + rule.name + '」？删除后无法撤销。',
          '确认删除',
          function(){ return execDeleteOrReset(rule); }
        );
      }
    }
  });

  document.addEventListener('keydown', function(e){
    if (e.key === 'Escape') { closeRuleModal(); closePreviewModal(); closeConfirmModal(); closeTestModal(); }
  });

  renderRules();
})();
"""


def register_flask_notify_routes(
    app: Any,
    store: NotifyConfigStore,
    *,
    render_page: Callable[[str], Any],
    can_edit_fn: Callable[[], bool],
    actor_fn: Callable[[], str],
    default_test_phone_fn: Callable[[], str] | None = None,
    extra_top_html_fn: Callable[[], str] | None = None,
) -> None:
    """为任意 Flask 子系统一键注册 `/notifications` 与 `/api/notifications/*` 统一路由。"""
    from flask import Response, g, redirect, request

    def _safe_json_resp(body: dict[str, Any], status: int = 200):
        return Response(safe_json_for_subfilter(body), status=status, mimetype="application/json")

    def _resolve_default_phone() -> str:
        if default_test_phone_fn is not None:
            try:
                ph = _clean_test_phone(default_test_phone_fn())
                if ph:
                    return ph
            except Exception:  # noqa: BLE001
                pass
        sess = getattr(g, "mhero_session", None)
        if sess is not None and getattr(sess, "via", "") == "session":
            return _clean_test_phone(getattr(sess, "name", ""))
        return ""

    def _resolve_actor_display() -> str:
        sess = getattr(g, "mhero_session", None)
        if sess is not None and getattr(sess, "via", "") == "session":
            disp = str(getattr(sess, "display", "") or "").strip()
            nm = str(getattr(sess, "name", "") or "").strip()
            cand = disp or nm
            if cand:
                return resolve_display_name(cand, phone=nm if _MOBILE_RE.match(normalize_mobile(nm)) else "")
        raw = str(actor_fn() or "").strip()
        return resolve_display_name(raw) if raw else "管理员"

    @app.get("/notifications")
    def heroclaw_notifications_page():
        extra_html = ""
        if extra_top_html_fn is not None:
            try:
                extra_html = str(extra_top_html_fn() or "")
            except Exception:  # noqa: BLE001
                extra_html = ""
        panel_html = render_notify_management_panel(
            store,
            can_edit=bool(can_edit_fn()),
            default_test_phone=_resolve_default_phone(),
            current_actor_name=_resolve_actor_display(),
            extra_top_html=extra_html,
        )
        return render_page(panel_html)

    @app.get("/notifications/heroclaw")
    def heroclaw_console_jump():
        host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or ""
        return redirect(resolve_heroclaw_console_url(host, store.system_id))

    @app.get("/api/notifications/config")
    def heroclaw_notifications_config_api():
        return _safe_json_resp(
            build_config_payload(
                store,
                can_edit=bool(can_edit_fn()),
                default_test_phone=_resolve_default_phone(),
                current_actor_name=_resolve_actor_display(),
            )
        )

    @app.post("/api/notifications/rules")
    def heroclaw_notifications_save_rule_api():
        payload = request.get_json(silent=True) or {}
        status, body = handle_save_rule(store, payload, can_edit=bool(can_edit_fn()), actor=_resolve_actor_display())
        return _safe_json_resp(body, status)

    @app.post("/api/notifications/rules/<rule_id>/toggle")
    def heroclaw_notifications_toggle_rule_api(rule_id: str):
        payload = request.get_json(silent=True)
        status, body = handle_toggle_rule(store, rule_id, payload, can_edit=bool(can_edit_fn()), actor=_resolve_actor_display())
        return _safe_json_resp(body, status)

    @app.post("/api/notifications/rules/<rule_id>/delete")
    def heroclaw_notifications_delete_rule_api(rule_id: str):
        status, body = handle_delete_rule(store, rule_id, can_edit=bool(can_edit_fn()), actor=_resolve_actor_display())
        return _safe_json_resp(body, status)

    @app.post("/api/notifications/test")
    def heroclaw_notifications_test_api():
        payload = request.get_json(silent=True) or {}
        status, body = handle_test_rule(store, payload, can_edit=bool(can_edit_fn()), actor=_resolve_actor_display())
        return _safe_json_resp(body, status)

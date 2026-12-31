"""HeroClaw 统一通知与待办共享客户端 + 全系统「通知管理」规则与模板引擎（仅依赖 Python 标准库）。

职责：
1. HeroClawClient：为全部猛士业务系统提供统一的飞书通知（文本、交互卡片、文件、群消息、群机器人、卡片更新）、
   飞书待办（创建、幂等更新、完成闭环）及手机号解析 HTTP 接口，统一汇聚至 HeroClaw 通知控制台落库与统计。
2. SYSTEM_CATALOG + NotifyConfigStore：为全部 8 个业务系统提供统一的「通知管理」数据模型（触发条件、接收角色、
   额外指定接收人、发送方式「仅发飞书通知 / 仅发飞书待办 / 同时发通知与待办」、通知与待办模板、动态变量渲染与预览）。
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import copy
import fcntl
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

logger = logging.getLogger("mhero_auth.heroclaw")

BEIJING_TZ = timezone(timedelta(hours=8))
DEFAULT_PUBLIC_BASE_URL = "https://sso-after-sales.m-hero.com"
DELIVERY_MODES = ("notify", "todo", "both")
DELIVERY_MODE_LABELS = {
    "notify": "仅发飞书通知",
    "todo": "仅发飞书待办",
    "both": "飞书通知 + 待办",
}
MSG_FORMATS = ("card", "text")
MSG_FORMAT_LABELS = {
    "card": "飞书交互卡片",
    "text": "飞书文本消息",
}

ROLE_LABELS = {
    "store": "门店售后负责人",
    "supervisor": "区域服务督导",
    "national": "全国收件人",
    "admin": "系统管理员",
    "applicant": "申请提交人",
    "group": "目标飞书群组",
}

_PLACEHOLDER_RE = re.compile(r"\{([^{}\r\n]+)\}")
_STORE_LOCKS: dict[str, threading.Lock] = {}
_STORE_LOCKS_GUARD = threading.Lock()
_HEROCLAW_CTX = threading.local()


@contextmanager
def heroclaw_context(**meta: Any):
    """线程局部上下文：供底层 feishu_client / FeishuTodoClient 自动继承业务系统、规则、门店与单号元数据。"""
    prev = dict(getattr(_HEROCLAW_CTX, "meta", None) or {})
    merged = dict(prev)
    for k, v in meta.items():
        if v is not None and v != "":
            merged[k] = v
    _HEROCLAW_CTX.meta = merged
    try:
        yield merged
    finally:
        _HEROCLAW_CTX.meta = prev


def current_heroclaw_context() -> dict[str, Any]:
    return dict(getattr(_HEROCLAW_CTX, "meta", None) or {})


def safe_json_for_subfilter(data: Any) -> str:
    """序列化为标准 RFC 8259 JSON 并转义正斜杠 `\\/`，彻底避免网关 Nginx `sub_filter` 误改用户通知模板文本。"""
    return json.dumps(data, ensure_ascii=False).replace("/", "\\/")


def beijing_now_str() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def normalize_mobile(phone: Any) -> str:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits


_CARD_BUTTON_TYPES = frozenset({"primary", "danger", "default"})
_TRAILING_URL_LINE_RE = re.compile(
    r"^(?:(?P<label>[^:\n：]{1,24})\s*[:：]\s*)?(?P<url>https?://[^\s<>\"'）】\]]+)\s*$"
)


def normalize_card_buttons(
    buttons: Sequence[dict[str, Any]] | None,
    *,
    base_url: str = "",
) -> list[dict[str, str]]:
    """标准化飞书交互卡片按钮列表：[{\"label\": ..., \"url\": ..., \"type\": \"primary\"|\"danger\"|\"default\"}]。"""
    if not buttons:
        return []
    eff_base = public_base_url(base_url)
    out: list[dict[str, str]] = []
    for item in buttons:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or item.get("text") or "").strip()[:40]
        raw_url = str(item.get("url") or "").strip()
        if raw_url.startswith("/"):
            eff_url = f"{eff_base}{raw_url}"
        elif raw_url.startswith(("http://", "https://")):
            eff_url = raw_url
        else:
            continue
        if not label:
            label = "查看详情"
        raw_type = str(item.get("type") or "default").strip().lower()
        btn_type = "danger" if raw_type in ("danger", "red") else ("primary" if raw_type == "primary" else "default")
        out.append({"label": label, "url": eff_url, "type": btn_type})
    return out


def build_card_action_blocks(
    buttons: Sequence[dict[str, Any]] | None,
    *,
    max_per_row: int = 3,
    base_url: str = "",
) -> list[dict[str, Any]]:
    """将按钮列表按每行最多 3 个自动分行，渲染为带 multi_url 的飞书标准 action 块。"""
    norm = normalize_card_buttons(buttons, base_url=base_url)
    if not norm:
        return []
    step = max(1, int(max_per_row or 3))
    blocks: list[dict[str, Any]] = []
    for i in range(0, len(norm), step):
        row = norm[i : i + step]
        actions = []
        for btn in row:
            u = btn["url"]
            actions.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": btn["label"]},
                    "type": btn["type"],
                    "url": u,
                    "multi_url": {
                        "url": u,
                        "pc_url": u,
                        "android_url": u,
                        "ios_url": u,
                    },
                }
            )
        blocks.append({"tag": "action", "actions": actions})
    return blocks


def extract_trailing_system_url(text: str) -> tuple[str, str, str]:
    """检测并剥离正文末尾裸露的系统链接行，返回 `(cleaned_body, extracted_url, extracted_label)`。"""
    raw = str(text or "")
    lines = raw.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return raw.strip(), "", ""
    m = _TRAILING_URL_LINE_RE.match(lines[-1].strip())
    if not m:
        return raw.strip(), "", ""
    url = str(m.group("url") or "").strip()
    label = str(m.group("label") or "").strip()
    cleaned = "\n".join(lines[:-1]).rstrip()
    return cleaned, url, label


def format_buttons_fallback_text(
    title: str,
    body: str,
    buttons: Sequence[dict[str, Any]] | None = None,
) -> str:
    """卡片发送失败时的纯文本兜底格式，完整保留标题、正文与全部按钮文案及跳转链接。"""
    parts: list[str] = []
    t = str(title or "").strip()
    b = str(body or "").strip()
    if t and not b.startswith(t) and f"【{t}】" not in b:
        parts.append(f"【{t}】")
    if b:
        parts.append(b)
    norm = normalize_card_buttons(buttons)
    joined_so_far = "\n".join(parts)
    for btn in norm:
        u = btn["url"]
        if u not in joined_so_far:
            parts.append(f"{btn['label']}：{u}")
            joined_so_far += "\n" + u
    return "\n".join(parts).strip() or t or "业务提醒"


def build_simple_feishu_card(
    title: str,
    body_md: str,
    *,
    template: str = "blue",
    footer: str = "猛士售后智能管理 · HeroClaw",
    button_text: str = "",
    button_url: str = "",
    action_url: str = "",
    action_label: str = "",
    buttons: Sequence[dict[str, Any]] | None = None,
    link_url: str = "",
    detail_url: str = "",
    link_label: str = "",
    base_url: str = "",
) -> dict[str, Any]:
    """将标题、正文与原生交互按钮列表组装为标准飞书交互卡片。

    按钮解析优先级：
    1. 显式传入 `buttons`（每行最多 3 个，超 3 个自动分行，使用 `multi_url` 兼容桌面/移动端）；
    2. 未传 `buttons` 但传入 `action_url` / `button_url` / `link_url` / `detail_url` 时，自动渲染单个 `primary` 按钮（默认「查看详情」）；
    3. 均未传入但正文末尾包含裸链接时，自动剥离裸链接并转为标准「查看详情」按钮。
    """
    raw_body = str(body_md or "").strip()
    cleaned_body, trailing_url, trailing_label = extract_trailing_system_url(raw_body)
    norm_buttons = normalize_card_buttons(buttons, base_url=base_url)
    eff_url = str(action_url or button_url or link_url or detail_url or "").strip()
    if eff_url.startswith("/"):
        eff_url = f"{public_base_url(base_url)}{eff_url}"

    # 若正文末尾裸链接已被按钮承接（显式或自动提取），剥离正文末尾裸链接避免难看重复
    if trailing_url and (
        norm_buttons
        or eff_url
    ):
        button_urls = {b["url"] for b in norm_buttons}
        if not eff_url or trailing_url == eff_url or trailing_url in button_urls:
            display_body = cleaned_body or raw_body
        else:
            display_body = raw_body
    elif trailing_url:
        display_body = cleaned_body or raw_body
        eff_url = trailing_url
    else:
        display_body = raw_body

    if norm_buttons:
        action_blocks = build_card_action_blocks(norm_buttons, max_per_row=3, base_url=base_url)
    else:
        eff_label = str(action_label or button_text or link_label or trailing_label or "").strip() or (
            "查看详情" if eff_url else ""
        )
        action_blocks = (
            build_card_action_blocks(
                [{"label": eff_label, "url": eff_url, "type": "primary"}],
                max_per_row=3,
                base_url=base_url,
            )
            if (eff_label and eff_url)
            else []
        )

    elements: list[dict[str, Any]] = [
        {"tag": "div", "text": {"tag": "lark_md", "content": display_body or "—"}},
    ]
    elements.extend(action_blocks)
    if footer:
        elements.append(
            {
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": str(footer)}],
            }
        )
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": str(title or "业务提醒")[:120]},
            "template": template or "blue",
        },
        "elements": elements,
    }


build_feishu_card = build_simple_feishu_card


def public_base_url(override: str = "") -> str:
    """获取对外网关公网根地址（支持通过环境变量 MHERO_PUBLIC_BASE_URL 覆盖）。"""
    raw = str(override or os.environ.get("MHERO_PUBLIC_BASE_URL") or DEFAULT_PUBLIC_BASE_URL).strip()
    return (raw or DEFAULT_PUBLIC_BASE_URL).rstrip("/")


# 各业务系统与事件类型的统一默认深链接路由表（所有路径均相对 MHERO_PUBLIC_BASE_URL）
DEFAULT_ACTION_LINKS: dict[str, dict[str, tuple[str, str]]] = {
    "groups": {
        "pending_store_mappings": ("/segments/mappings?status=pending", "前往处理门店关联"),
        "unmapped_store_detected": ("/segments/mappings?status=pending", "前往处理门店关联"),
        "groups_unmapped_store_alert": ("/segments/mappings?status=pending", "前往处理门店关联"),
        "segment_changed": ("/segments/segments", "查看门店分群"),
        "segment_updated": ("/segments/segments", "查看门店分群"),
        "default": ("/segments/mappings", "进入门店与用户分群"),
    },
    "cleaner": {
        "weekly_summary": ("/timeout/weekly-reports", "查看拉群周报"),
        "weekly_coverage_report": ("/timeout/weekly-reports", "查看拉群周报"),
        "cleaner_weekly_report": ("/timeout/weekly-reports", "查看拉群周报"),
        "timeout_threshold": ("/timeout/timeout", "查看超时提醒统计"),
        "store_timeout": ("/timeout/timeout", "查看超时提醒统计"),
        "store_timeout_threshold": ("/timeout/timeout", "查看超时提醒统计"),
        "cleaner_timeout_alert": ("/timeout/timeout", "查看超时提醒统计"),
        "new_group_no_robot": ("/timeout/", "进入企业微信管理"),
        "cleaner_no_robot_alert": ("/timeout/", "进入企业微信管理"),
        "default": ("/timeout/", "进入企业微信管理"),
    },
    "nss": {
        "weekly_report": ("/nss/weekly-reports", "查看 NSS 周报"),
        "weekly_nss_report": ("/nss/weekly-reports", "查看 NSS 周报"),
        "nss_weekly_report": ("/nss/weekly-reports", "查看 NSS 周报"),
        "delivery_offset_due": ("/nss/", "进入 NSS 问卷提醒"),
        "nss_90d_reminder": ("/nss/", "进入 NSS 问卷提醒"),
        "default": ("/nss/", "进入 NSS 问卷提醒"),
    },
    "accident": {
        "report_ready": ("/accident/reports", "下载事故车报表"),
        "daily_summary_report": ("/accident/reports", "下载事故车报表"),
        "region_national_report": ("/accident/reports", "下载事故车报表"),
        "accident_region_daily": ("/accident/reports", "下载事故车报表"),
        "overdue_days": ("/accident/data", "查看事故车工单"),
        "store_daily_summary": ("/accident/data", "查看事故车工单"),
        "default": ("/accident/data", "查看事故车工单"),
    },
    "vip": {
        "default": ("/vip/", "进入 VIP 保养提醒"),
    },
    "report": {
        "exemption_submitted": ("/report/admin/exemptions", "处理豁免申请"),
        "exemption_reviewed": ("/report/admin/exemptions", "处理豁免申请"),
        "report_exemption_submitted": ("/report/admin/exemptions", "处理豁免申请"),
        "report_exemption_reviewed": ("/report/admin/exemptions", "处理豁免申请"),
        "default": ("/report/", "查看区域报表"),
    },
    "district": {
        "default": ("/dms/", "进入 DMS 数据同步控制台"),
    },
    "contacts": {
        "default": ("/contacts/", "查看猛士联络人"),
    },
    "heroclaw": {
        "default": ("/heroclaw/", "打开通知控制台"),
    },
}


def resolve_action_link(
    system_id: str,
    event_type: str = "",
    *,
    action_url: str = "",
    action_label: str = "",
    rule_id: str = "",
    scene: str = "",
    base_url: str = "",
) -> tuple[str, str]:
    """根据业务系统与事件类型解析可点击直达链接 `(action_url, action_label)`。

    若调用方显式传入 `action_url` / `action_label` 则优先保留（相对路径自动拼接 `MHERO_PUBLIC_BASE_URL`）；
    若留空则按 `DEFAULT_ACTION_LINKS` 自动补齐，确保每条通知和待办均可一键直达对应业务页。
    """
    sid = normalize_system_id(system_id)
    table = DEFAULT_ACTION_LINKS.get(sid) or {"default": ("/", "前往系统查看")}
    ev = str(event_type or "").strip().lower()
    rid = str(rule_id or "").strip().lower()
    sc = str(scene or "").strip()

    chosen: tuple[str, str] | None = None
    if ev and ev in table:
        chosen = table[ev]
    elif rid and rid in table:
        chosen = table[rid]
    elif sid == "report" and (
        ev.startswith("exemption")
        or rid.startswith("report_exemption")
        or any(k in sc for k in ("豁免", "修正", "剔除", "审批"))
    ):
        chosen = ("/report/admin/exemptions", "处理豁免申请")
    elif sid == "groups":
        if "pending_store" in ev or "unmapped" in ev or "待关联" in sc or "门店关联" in sc:
            chosen = ("/segments/mappings?status=pending", "前往处理门店关联")
        elif "segment" in ev or "分群" in sc:
            chosen = ("/segments/segments", "查看门店分群")
    elif sid == "cleaner":
        if "weekly" in ev or "周报" in sc:
            chosen = ("/timeout/weekly-reports", "查看拉群周报")
        elif "timeout" in ev or "超时" in sc:
            chosen = ("/timeout/timeout", "查看超时提醒统计")
    elif sid == "nss":
        if "weekly" in ev or "周报" in sc:
            chosen = ("/nss/weekly-reports", "查看 NSS 周报")
    elif sid == "accident":
        if "report" in ev or "daily_summary" in ev or "日报" in sc:
            chosen = ("/accident/reports", "下载事故车报表")

    rel_path, default_label = chosen or table.get("default") or ("/", "前往系统查看")
    eff_base = public_base_url(base_url)

    raw_url = str(action_url or "").strip()
    if raw_url.startswith(("http://", "https://")):
        eff_url = raw_url
    elif raw_url.startswith("/"):
        eff_url = f"{eff_base}{raw_url}"
    elif raw_url:
        eff_url = f"{eff_base}/{raw_url.lstrip('/')}"
    else:
        eff_url = f"{eff_base}{rel_path}"

    eff_label = str(action_label or "").strip() or default_label or "前往处理"
    return eff_url, eff_label


def _elements_have_action_button(node: Any) -> bool:
    if isinstance(node, list):
        return any(_elements_have_action_button(item) for item in node)
    if not isinstance(node, dict):
        return False
    tag = str(node.get("tag") or "").strip().lower()
    if tag == "button":
        return True
    if tag == "action":
        acts = node.get("actions")
        if isinstance(acts, list) and any(
            isinstance(a, dict) and str(a.get("tag") or "").strip().lower() == "button"
            for a in acts
        ):
            return True
    for key in ("elements", "actions", "columns", "body", "card"):
        sub = node.get(key)
        if sub is not None and _elements_have_action_button(sub):
            return True
    return False


def card_has_action_button(card: Any) -> bool:
    """判断飞书交互卡片（兼容 Card JSON 1.0 / 2.0 及 webhook 封装）是否已包含操作按钮。"""
    if not isinstance(card, dict):
        return False
    return _elements_have_action_button(card)


def ensure_card_action_button(
    card: dict[str, Any],
    action_url: str,
    action_label: str = "前往处理",
    *,
    buttons: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """确保飞书交互卡片底部带有可点击跳转按钮（已有按钮时原样保留，不覆写自定义按钮）。"""
    out = copy.deepcopy(card) if isinstance(card, dict) else {}
    norm_buttons = normalize_card_buttons(buttons)
    url = str(action_url or "").strip()
    label = str(action_label or "").strip() or "前往处理"
    if not norm_buttons and not url:
        return out

    # 兼容 webhook 文本载荷 {"msg_type": "text", "content": {"text": "..."}}
    if str(out.get("msg_type") or "").strip().lower() == "text" and isinstance(out.get("content"), dict):
        if norm_buttons:
            out["content"]["text"] = format_buttons_fallback_text("", str(out["content"].get("text") or ""), norm_buttons)
        else:
            out["content"]["text"] = ensure_text_action_link(str(out["content"].get("text") or ""), url, label)
        return out

    if card_has_action_button(out):
        return out

    target = out["card"] if isinstance(out.get("card"), dict) else out
    if str(target.get("schema") or "").strip() == "2.0" and isinstance(target.get("body"), dict):
        elems = target["body"].get("elements")
        if not isinstance(elems, list):
            elems = []
            target["body"]["elements"] = elems
        btn_items = norm_buttons or [{"label": label, "url": url, "type": "primary"}]
        for b in btn_items:
            elems.append(
                {
                    "tag": "button",
                    "type": b["type"],
                    "text": {"tag": "plain_text", "content": b["label"]},
                    "behaviors": [{"type": "open_url", "default_url": b["url"]}],
                }
            )
        return out

    action_blocks = build_card_action_blocks(
        norm_buttons or [{"label": label, "url": url, "type": "primary"}],
        max_per_row=3,
    )
    elems = target.get("elements")
    if not isinstance(elems, list):
        target["elements"] = list(action_blocks)
        return out
    if elems and isinstance(elems[-1], dict) and str(elems[-1].get("tag") or "").strip().lower() == "note":
        idx = len(elems) - 1
        for block in action_blocks:
            elems.insert(idx, block)
            idx += 1
    else:
        elems.extend(action_blocks)
    return out


def ensure_text_action_link(
    text: str,
    action_url: str,
    action_label: str = "前往处理",
) -> str:
    """确保纯文本消息或待办描述末尾附带可点击直达链接（若正文已含该链接则幂等不重复拼接）。"""
    raw = str(text or "")
    url = str(action_url or "").strip()
    if not url or url in raw:
        return raw
    label = str(action_label or "").strip() or "前往处理"
    suffix = f"{label}：{url}"
    base = raw.rstrip()
    return f"{base}\n{suffix}" if base else suffix


def ensure_post_action_link(
    post_obj: dict[str, Any],
    action_url: str,
    action_label: str = "前往处理",
) -> dict[str, Any]:
    """确保飞书富文本（post）消息附带超链接入口（若已包含该链接则幂等跳过）。"""
    out = copy.deepcopy(post_obj) if isinstance(post_obj, dict) else {}
    url = str(action_url or "").strip()
    if not url:
        return out
    label = str(action_label or "").strip() or "前往处理"
    container = out.get("post") if isinstance(out.get("post"), dict) else out
    locale_block = container.get("zh_cn") if isinstance(container.get("zh_cn"), dict) else None
    if locale_block is None:
        for v in container.values():
            if isinstance(v, dict) and isinstance(v.get("content"), list):
                locale_block = v
                break
    if locale_block is None:
        container["zh_cn"] = {
            "title": "",
            "content": [[{"tag": "a", "text": label, "href": url}]],
        }
        return out
    content_rows = locale_block.get("content")
    if not isinstance(content_rows, list):
        content_rows = []
        locale_block["content"] = content_rows
    for row in content_rows:
        if not isinstance(row, list):
            continue
        for seg in row:
            if not isinstance(seg, dict):
                continue
            if url in str(seg.get("href") or "") or url in str(seg.get("text") or ""):
                return out
    content_rows.append([{"tag": "a", "text": label, "href": url}])
    return out


def ensure_todo_action_link(
    todo_spec: dict[str, Any],
    system_id: str,
    *,
    event_type: str = "",
    action_url: str = "",
    action_label: str = "",
    rule_id: str = "",
    scene: str = "",
) -> dict[str, Any]:
    """确保飞书待办载荷同时携带 origin.href 链接与 description 文本直达链接。"""
    out = copy.deepcopy(todo_spec) if isinstance(todo_spec, dict) else {}
    act = str(out.get("action") or "create").strip().lower()
    if act in ("complete", "delete"):
        return out

    raw_url = str(out.get("action_url") or out.get("origin_url") or action_url or "").strip()
    raw_lbl = str(out.get("action_label") or "").strip()
    if not raw_lbl:
        raw_ot = str(out.get("origin_title") or "").strip()
        # 若调用方显式指定了自定义 origin_title，则优先保留；若仅为泛化默认且未指定链接，交由路由表补齐业务文案
        if raw_ot and (raw_ot != "前往处理" or raw_url):
            raw_lbl = raw_ot
        elif action_label:
            raw_lbl = str(action_label).strip()

    eff_url, eff_label = resolve_action_link(
        system_id or str(out.get("system") or out.get("origin_name") or ""),
        event_type=str(out.get("event_type") or event_type or ""),
        action_url=raw_url,
        action_label=raw_lbl,
        rule_id=rule_id,
        scene=scene,
    )
    out["origin_url"] = eff_url
    out["origin_title"] = eff_label
    out["action_url"] = eff_url
    out["action_label"] = eff_label
    if not str(out.get("origin_name") or "").strip():
        out["origin_name"] = get_system_spec(system_id)["name"]
    out["description"] = ensure_text_action_link(str(out.get("description") or ""), eff_url, eff_label)
    return out


_REMOVED_GROUP_RULE_IDS = frozenset({
    "groups_unassigned_alert",
    "unassigned_group_detected",
    "pending_groups",
})
_REMOVED_GROUP_KEYWORDS = (
    "未归属门店客户群",
    "指派未归属门店客户群",
    "待指派归属门店的客户群",
    "待指派客户群",
    "客户群待指派门店",
    "客户群归属指派",
    "认领未归属",
)


def is_removed_group_assign_rule(rule: Any, *, system_id: str = "") -> bool:
    """判断规则是否属于已彻底下线的「未归属客户群归属指派」历史规则（严禁继续触发或展示）。"""
    if not isinstance(rule, dict):
        return False
    sid = normalize_system_id(system_id) if system_id else ""
    if sid and sid != "groups":
        return False
    rid = str(rule.get("id") or "").strip().lower()
    trig = str(rule.get("trigger_type") or "").strip().lower()
    if rid in _REMOVED_GROUP_RULE_IDS or trig in _REMOVED_GROUP_RULE_IDS:
        return True
    if "unassigned_group" in rid or "unassigned_group" in trig or "pending_group" in rid or "pending_group" in trig:
        return True
    joined = " ".join(
        str(rule.get(k) or "")
        for k in ("name", "title_template", "body_template", "todo_summary_template")
    )
    if any(kw in joined for kw in _REMOVED_GROUP_KEYWORDS):
        return True
    if "客户群" in joined and any(kw in joined for kw in ("未归属", "待归属", "待指派", "归属指派", "指派门店")):
        return True
    return False


# --------------------------------------------------------------------------- 8 大业务系统通知规范目录
SYSTEM_CATALOG: dict[str, dict[str, Any]] = {
    "accident": {
        "id": "accident",
        "name": "事故车提醒",
        "local_url": "http://127.0.0.1:9000",
        "gateway_prefix": "/accident",
        "manage_path": "/notifications",
        "description": "事故维修超期跟进提醒、门店在修汇总与区域/全国日报推送",
        "roles": [
            {"key": "store", "label": "门店售后负责人"},
            {"key": "supervisor", "label": "区域服务督导"},
            {"key": "national", "label": "全国收件人"},
            {"key": "admin", "label": "系统管理员"},
        ],
        "triggers": [
            {
                "key": "overdue_days",
                "label": "事故车进店超期达阈值",
                "desc": "未质检完工且在店维修天数达到设定天数时触发",
                "param_key": "threshold",
                "param_label": "超期阈值（天）",
                "param_type": "number",
                "param_default": 7,
                "default_title_template": "{超期级别} · {门店名称}事故车跟进提醒",
                "default_body_template": (
                    "**门店**：{门店名称}（{区域}）\n"
                    "**车型**：{车型}\n"
                    "**车架号**：{车架号}\n"
                    "**进店日期**：{进店日期}（在店 {在店天数} 天）\n"
                    "**当前节点**：{当前节点}\n"
                    "请尽快核实维修卡点并推进完工交付。"
                ),
                "default_todo_template": "{超期级别}跟进：{门店名称} {车架号后8位}（在店{在店天数}天）",
            },
            {
                "key": "store_daily_summary",
                "label": "每日门店在修事故车汇总",
                "desc": "每日定时汇总门店全部未完工事故维修车辆",
                "param_key": "trigger_time",
                "param_label": "推送时刻",
                "param_type": "text",
                "param_default": "10:00",
                "default_title_template": "本店在修事故车日报 · {门店名称}",
                "default_body_template": (
                    "**统计日期**：{快照日期}\n"
                    "**本店在修**：{在修台数} 台\n"
                    "**超期未结案**：{超期台数} 台\n"
                    "请核对在修车辆节点并加快超期工单推进。"
                ),
                "default_todo_template": "核对本店在修事故车进度：{门店名称}（{快照日期}）",
            },
            {
                "key": "region_national_report",
                "label": "区域及全国事故车日报",
                "desc": "每日生成区域与全国事故车汇总报表并推送",
                "param_key": "trigger_time",
                "param_label": "推送时刻",
                "param_type": "text",
                "param_default": "10:00",
                "default_title_template": "事故车日报汇总 · {区域}",
                "default_body_template": (
                    "**统计日期**：{快照日期}\n"
                    "**辖区在修**：{在修台数} 台（超期 {超期台数} 台）\n"
                    "明细清单已随报表同步下发，请重点督办超期车辆。"
                ),
                "default_todo_template": "查阅事故车日报并督办超期项：{区域}（{快照日期}）",
            },
        ],
        "variables": [
            {"key": "门店名称", "sample": "武汉光谷用户中心", "aliases": ["store_name", "store"]},
            {"key": "门店编码", "sample": "MSCHUB002", "aliases": ["store_code"]},
            {"key": "区域", "sample": "华中区", "aliases": ["region"]},
            {"key": "车架号", "sample": "LDP917DEMO0001234", "aliases": ["vin"]},
            {"key": "车架号后8位", "sample": "00001234", "aliases": ["vin_short"]},
            {"key": "车型", "sample": "全新M817", "aliases": ["vehicle_model", "model"]},
            {"key": "进店日期", "sample": "2026-12-18", "aliases": ["entry_date"]},
            {"key": "在店天数", "sample": "11", "aliases": ["days_in_shop"]},
            {"key": "当前节点", "sample": "钣金喷漆中", "aliases": ["current_stage"]},
            {"key": "超期级别", "sample": "10天超期", "aliases": ["level_label"]},
            {"key": "快照日期", "sample": "2026-12-29", "aliases": ["snapshot_date"]},
            {"key": "在修台数", "sample": "6", "aliases": ["total_count"]},
            {"key": "超期台数", "sample": "2", "aliases": ["overdue_count"]},
        ],
        "default_rules": [
            {
                "id": "accident_overdue_alert",
                "name": "事故车进店超期跟进提醒",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "overdue_days",
                "trigger_params": {"threshold": 7},
                "delivery_mode": "both",
                "msg_format": "card",
                "recipient_roles": ["store", "supervisor", "national"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "{超期级别} · {门店名称}事故车跟进提醒",
                "body_template": (
                    "**门店**：{门店名称}（{区域}）\n"
                    "**车型**：{车型}\n"
                    "**车架号**：{车架号}\n"
                    "**进店日期**：{进店日期}（在店 {在店天数} 天）\n"
                    "**当前节点**：{当前节点}\n"
                    "请尽快核实维修卡点并推进完工交付。"
                ),
                "todo_summary_template": "{超期级别}跟进：{门店名称} {车架号后8位}（在店{在店天数}天）",
                "todo_due_time": "18:00",
            },
            {
                "id": "accident_store_daily",
                "name": "门店每日在修事故车汇总",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "store_daily_summary",
                "trigger_params": {"trigger_time": "10:00"},
                "delivery_mode": "notify",
                "msg_format": "card",
                "recipient_roles": ["store"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "本店在修事故车日报 · {门店名称}",
                "body_template": (
                    "**统计日期**：{快照日期}\n"
                    "**本店在修**：{在修台数} 台\n"
                    "**超期未结案**：{超期台数} 台\n"
                    "请核对在修车辆节点并加快超期工单推进。"
                ),
                "todo_summary_template": "核对本店在修事故车进度：{门店名称}（{快照日期}）",
                "todo_due_time": "18:00",
            },
            {
                "id": "accident_region_daily",
                "name": "区域及全国事故车日报推送",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "region_national_report",
                "trigger_params": {"trigger_time": "10:00"},
                "delivery_mode": "notify",
                "msg_format": "card",
                "recipient_roles": ["supervisor", "national"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "事故车日报汇总 · {区域}",
                "body_template": (
                    "**统计日期**：{快照日期}\n"
                    "**辖区在修**：{在修台数} 台（超期 {超期台数} 台）\n"
                    "明细清单已随报表同步下发，请重点督办超期车辆。"
                ),
                "todo_summary_template": "查阅事故车日报并督办超期项：{区域}（{快照日期}）",
                "todo_due_time": "18:00",
            },
        ],
    },
    "vip": {
        "id": "vip",
        "name": "VIP 保养提醒",
        "local_url": "http://127.0.0.1:9002",
        "gateway_prefix": "/vip",
        "manage_path": "/notifications",
        "description": "VIP 客户保养招揽跟进提醒、督导确认闭环与运行状态提醒",
        "roles": [
            {"key": "store", "label": "门店售后负责人"},
            {"key": "supervisor", "label": "区域服务督导"},
            {"key": "national", "label": "全国收件人"},
            {"key": "admin", "label": "系统管理员"},
        ],
        "triggers": [
            {
                "key": "vip_task_matched",
                "label": "命中 VIP 客户保养跟进任务",
                "desc": "每日保养任务匹配到在册 VIP 客户且尚未发送提醒时触发",
                "param_key": "vip_scope",
                "param_label": "适用 VIP 级别",
                "param_type": "text",
                "param_default": "全部级别",
                "default_title_template": "VIP 客户保养跟进提醒 · {门店名称}",
                "default_body_template": (
                    "**门店**：{门店名称}（{区域}）\n"
                    "**客户**：{客户姓名}（{VIP级别}）\n"
                    "**车架号**：{车架号}（{车系}）\n"
                    "**跟进事项**：{任务类型}（截止 {到期日期}）\n"
                    "请尽快安排专属接待并邀约进店保养。"
                ),
                "default_todo_template": "VIP 保养邀约：{门店名称} {客户姓名}（{任务类型}）",
            },
            {
                "key": "service_health_alert",
                "label": "服务运行状态异常",
                "desc": "守护巡检发现接口响应异常或数据超期未就绪时触发",
                "param_key": "cooldown_minutes",
                "param_label": "冷却间隔（分钟）",
                "param_type": "number",
                "param_default": 30,
                "default_title_template": "VIP 保养提醒服务异常告警",
                "default_body_template": "VIP 保养提醒服务巡检发现异常：{异常说明}，请及时排查恢复。",
                "default_todo_template": "排查 VIP 保养提醒服务异常：{异常说明}",
            },
        ],
        "variables": [
            {"key": "门店名称", "sample": "武汉光谷用户中心", "aliases": ["store_name"]},
            {"key": "门店编码", "sample": "MSCHUB002", "aliases": ["store_code"]},
            {"key": "区域", "sample": "华中区", "aliases": ["region"]},
            {"key": "客户姓名", "sample": "王先生", "aliases": ["name", "owner_name"]},
            {"key": "VIP级别", "sample": "黑金VIP", "aliases": ["vip_level"]},
            {"key": "车架号", "sample": "LDP917VIP00008888", "aliases": ["vin"]},
            {"key": "车系", "sample": "全新M817", "aliases": ["series", "aftersales_series"]},
            {"key": "任务类型", "sample": "首保招揽", "aliases": ["task_type"]},
            {"key": "任务编码", "sample": "TK20261229001", "aliases": ["task_code"]},
            {"key": "到期日期", "sample": "2026-12-31", "aliases": ["due_at"]},
            {"key": "异常说明", "sample": "服务探活超时", "aliases": ["error_detail"]},
        ],
        "default_rules": [
            {
                "id": "vip_maintenance_due",
                "name": "VIP 客户保养招揽跟进提醒",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "vip_task_matched",
                "trigger_params": {"vip_scope": "全部级别"},
                "delivery_mode": "both",
                "msg_format": "card",
                "recipient_roles": ["store", "supervisor", "national"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "VIP 客户保养跟进提醒 · {门店名称}",
                "body_template": (
                    "**门店**：{门店名称}（{区域}）\n"
                    "**客户**：{客户姓名}（{VIP级别}）\n"
                    "**车架号**：{车架号}（{车系}）\n"
                    "**跟进事项**：{任务类型}（截止 {到期日期}）\n"
                    "请尽快安排专属接待并邀约进店保养。"
                ),
                "todo_summary_template": "VIP 保养邀约：{门店名称} {客户姓名}（{任务类型}）",
                "todo_due_time": "18:00",
            },
            {
                "id": "vip_service_health",
                "name": "服务运行状态异常告警",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "service_health_alert",
                "trigger_params": {"cooldown_minutes": 30},
                "delivery_mode": "notify",
                "msg_format": "text",
                "recipient_roles": ["admin"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "VIP 保养提醒服务异常告警",
                "body_template": "VIP 保养提醒服务巡检发现异常：{异常说明}，请及时排查恢复。",
                "todo_summary_template": "排查 VIP 保养提醒服务异常：{异常说明}",
                "todo_due_time": "18:00",
            },
        ],
    },
    "district": {
        "id": "district",
        "name": "DMS 数据同步控制台",
        "local_url": "http://127.0.0.1:9003",
        "gateway_prefix": "/dms",
        "manage_path": "/notifications",
        "description": "售后业务数据定时同步结果播报、日报分发与同步异常督办",
        "roles": [
            {"key": "group", "label": "目标飞书群组"},
            {"key": "national", "label": "全国收件人"},
            {"key": "admin", "label": "系统管理员"},
            {"key": "supervisor", "label": "区域服务督导"},
        ],
        "triggers": [
            {
                "key": "sync_completed",
                "label": "业务数据同步与日报生成完成",
                "desc": "每日业务源表同步及区域指标日报文件生成成功时触发",
                "param_key": "trigger_time",
                "param_label": "常规时刻",
                "param_type": "text",
                "param_default": "08:30",
                "default_title_template": "区域售后指标日报已生成 · {周期}",
                "default_body_template": (
                    "**统计周期**：{周期}\n"
                    "**同步状态**：{同步状态}（更新 {文件份数} 份业务表）\n"
                    "**同步耗时**：{开始时间} ~ {完成时间}\n"
                    "**日报文件**：{报表文件名}\n"
                    "最新数据已同步就绪，可前往区域报表查阅。"
                ),
                "default_todo_template": "查阅最新区域指标日报（{周期}）",
            },
            {
                "key": "sync_failed",
                "label": "业务数据同步失败或中断",
                "desc": "登录会话失效或业务源表同步重试后仍未成功时触发",
                "param_key": "retry_limit",
                "param_label": "重试次数后触发",
                "param_type": "number",
                "param_default": 2,
                "default_title_template": "DMS 业务数据同步异常告警 · {周期}",
                "default_body_template": (
                    "**统计周期**：{周期}\n"
                    "**当前状态**：{同步状态}\n"
                    "**执行时段**：{开始时间} ~ {完成时间}\n"
                    "**异常原因**：{异常原因}\n"
                    "请登录 DMS 数据同步控制台核查登录状态并重新触发同步。"
                ),
                "default_todo_template": "处理 DMS 业务数据同步异常（{周期}）",
            },
        ],
        "variables": [
            {"key": "周期", "sample": "2026 Q4", "aliases": ["period"]},
            {"key": "同步状态", "sample": "已完成", "aliases": ["status_label", "status"]},
            {"key": "文件份数", "sample": "7", "aliases": ["file_count"]},
            {"key": "开始时间", "sample": "2026-12-29 08:30:02", "aliases": ["started_at"]},
            {"key": "完成时间", "sample": "2026-12-29 08:34:18", "aliases": ["finished_at"]},
            {"key": "报表文件名", "sample": "区域各指标情况一览1229.xlsx", "aliases": ["report_name"]},
            {"key": "异常原因", "sample": "登录状态已过期，需重新登录", "aliases": ["error"]},
        ],
        "default_rules": [
            {
                "id": "district_sync_completed",
                "name": "业务数据同步与区域日报完成通知",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "sync_completed",
                "trigger_params": {"trigger_time": "08:30"},
                "delivery_mode": "notify",
                "msg_format": "card",
                "recipient_roles": ["group", "national"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "区域售后指标日报已生成 · {周期}",
                "body_template": (
                    "**统计周期**：{周期}\n"
                    "**同步状态**：{同步状态}（更新 {文件份数} 份业务表）\n"
                    "**同步耗时**：{开始时间} ~ {完成时间}\n"
                    "**日报文件**：{报表文件名}\n"
                    "最新数据已同步就绪，可前往区域报表查阅。"
                ),
                "todo_summary_template": "查阅最新区域指标日报（{周期}）",
                "todo_due_time": "18:00",
            },
            {
                "id": "district_sync_failed",
                "name": "业务数据同步异常告警",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "sync_failed",
                "trigger_params": {"retry_limit": 2},
                "delivery_mode": "both",
                "msg_format": "card",
                "recipient_roles": ["group", "national", "admin"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "DMS 业务数据同步异常告警 · {周期}",
                "body_template": (
                    "**统计周期**：{周期}\n"
                    "**当前状态**：{同步状态}\n"
                    "**执行时段**：{开始时间} ~ {完成时间}\n"
                    "**异常原因**：{异常原因}\n"
                    "请登录 DMS 数据同步控制台核查登录状态并重新触发同步。"
                ),
                "todo_summary_template": "处理 DMS 业务数据同步异常（{周期}）",
                "todo_due_time": "12:00",
            },
        ],
    },
    "report": {
        "id": "report",
        "name": "区域报表",
        "local_url": "http://127.0.0.1:9013",
        "gateway_prefix": "/report",
        "manage_path": "/notifications",
        "description": "指标修正/剔除申请提审提醒、审批结果反馈与日报/周报更新通知",
        "roles": [
            {"key": "admin", "label": "系统管理员"},
            {"key": "applicant", "label": "申请提交人"},
            {"key": "supervisor", "label": "区域服务督导"},
            {"key": "national", "label": "全国收件人"},
        ],
        "triggers": [
            {
                "key": "exemption_submitted",
                "label": "督导提交指标修正或剔除申请",
                "desc": "督导新建修正结果申请或剔除申请进入待审批队列时触发",
                "param_key": "scope",
                "param_label": "适用指标范围",
                "param_type": "text",
                "param_default": "全部六项指标",
                "default_title_template": "待审批：{申请类型} · {门店名称}",
                "default_body_template": (
                    "**提交人**：{申请人}（{区域}）\n"
                    "**涉及门店**：{门店名称}\n"
                    "**指标与单号**：{指标名称} · {业务单号}\n"
                    "**申请说明**：{申请原因}\n"
                    "请及时前往区域报表审批页面完成审核。"
                ),
                "default_todo_template": "审批{申请类型}：{门店名称}（{申请人}提交）",
            },
            {
                "key": "exemption_reviewed",
                "label": "管理员完成申请审批（通过或驳回）",
                "desc": "管理员对修正或剔除申请作出通过或驳回决定后触发",
                "param_key": "result_filter",
                "param_label": "触发结果类型",
                "param_type": "text",
                "param_default": "通过及驳回",
                "default_title_template": "审批结果通知：{审批结果} · {门店名称}",
                "default_body_template": (
                    "**申请类型**：{申请类型}\n"
                    "**涉及门店**：{门店名称}（{区域}）\n"
                    "**指标与单号**：{指标名称} · {业务单号}\n"
                    "**审批结论**：{审批结果}\n"
                    "**审批意见**：{审批意见}"
                ),
                "default_todo_template": "查看指标申请审批结果：{门店名称}（{审批结果}）",
            },
            {
                "key": "report_published",
                "label": "区域指标日报或经营周报更新",
                "desc": "新快照日期入库计算完成或经营周报导入发布时触发",
                "param_key": "report_kind",
                "param_label": "报表类型",
                "param_type": "text",
                "param_default": "日报与周报",
                "default_title_template": "区域售后指标报表已更新（{报表周期}）",
                "default_body_template": (
                    "**更新周期**：{报表周期}\n"
                    "全国及各区域售后指标汇总已更新，请前往区域报表查看明细或导出报表。"
                ),
                "default_todo_template": "查阅区域售后指标报表（{报表周期}）",
            },
        ],
        "variables": [
            {"key": "申请类型", "sample": "申请修正结果", "aliases": ["request_kind"]},
            {"key": "申请人", "sample": "张督导", "aliases": ["applicant_name"]},
            {"key": "区域", "sample": "华中区", "aliases": ["region"]},
            {"key": "门店名称", "sample": "武汉光谷用户中心", "aliases": ["store_name"]},
            {"key": "指标名称", "sample": "一次修复率", "aliases": ["metric_name", "dataset_name"]},
            {"key": "业务单号", "sample": "RO2026122901", "aliases": ["biz_no", "record_key"]},
            {"key": "申请原因", "sample": "配件在途跨周期已补齐凭证", "aliases": ["reason"]},
            {"key": "审批结果", "sample": "已通过", "aliases": ["decision_label"]},
            {"key": "审批意见", "sample": "凭证齐全，予以通过", "aliases": ["review_note"]},
            {"key": "报表周期", "sample": "2026-12-29", "aliases": ["snapshot_date"]},
        ],
        "default_rules": [
            {
                "id": "report_exemption_submitted",
                "name": "督导提交指标修正或剔除申请提醒",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "exemption_submitted",
                "trigger_params": {"scope": "全部六项指标"},
                "delivery_mode": "both",
                "msg_format": "card",
                "recipient_roles": ["admin"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "待审批：{申请类型} · {门店名称}",
                "body_template": (
                    "**提交人**：{申请人}（{区域}）\n"
                    "**涉及门店**：{门店名称}\n"
                    "**指标与单号**：{指标名称} · {业务单号}\n"
                    "**申请说明**：{申请原因}\n"
                    "请及时前往区域报表审批页面完成审核。"
                ),
                "todo_summary_template": "审批{申请类型}：{门店名称}（{申请人}提交）",
                "todo_due_time": "18:00",
            },
            {
                "id": "report_exemption_reviewed",
                "name": "指标申请审批结果反馈通知",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "exemption_reviewed",
                "trigger_params": {"result_filter": "通过及驳回"},
                "delivery_mode": "notify",
                "msg_format": "card",
                "recipient_roles": ["applicant", "supervisor"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "审批结果通知：{审批结果} · {门店名称}",
                "body_template": (
                    "**申请类型**：{申请类型}\n"
                    "**涉及门店**：{门店名称}（{区域}）\n"
                    "**指标与单号**：{指标名称} · {业务单号}\n"
                    "**审批结论**：{审批结果}\n"
                    "**审批意见**：{审批意见}"
                ),
                "todo_summary_template": "查看指标申请审批结果：{门店名称}（{审批结果}）",
                "todo_due_time": "18:00",
            },
            {
                "id": "report_periodic_ready",
                "name": "区域日报与经营周报更新通知",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "report_published",
                "trigger_params": {"report_kind": "日报与周报"},
                "delivery_mode": "notify",
                "msg_format": "card",
                "recipient_roles": ["national"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "区域售后指标报表已更新（{报表周期}）",
                "body_template": (
                    "**更新周期**：{报表周期}\n"
                    "全国及各区域售后指标汇总已更新，请前往区域报表查看明细或导出报表。"
                ),
                "todo_summary_template": "查阅区域售后指标报表（{报表周期}）",
                "todo_due_time": "18:00",
            },
        ],
    },
    "cleaner": {
        "id": "cleaner",
        "name": "企业微信管理",
        "local_url": "http://127.0.0.1:5001",
        "gateway_prefix": "/timeout",
        "manage_path": "/notifications",
        "description": "企业微信客户群管理、客户群归属、拉群覆盖周报与超时响应督办",
        "roles": [
            {"key": "group", "label": "目标飞书群组"},
            {"key": "supervisor", "label": "区域服务督导"},
            {"key": "store", "label": "门店售后负责人"},
            {"key": "national", "label": "全国收件人"},
        ],
        "triggers": [
            {
                "key": "weekly_coverage_report",
                "label": "每周客户群覆盖与超时周报生成",
                "desc": "每周定时汇总各区域拉群覆盖率与有效超时次数并推送",
                "param_key": "trigger_time",
                "param_label": "推送时刻",
                "param_type": "text",
                "param_default": "周一 09:40",
                "default_title_template": "客户群覆盖与响应周报（{周期起止}）",
                "default_body_template": (
                    "**统计周期**：{周期起止}\n"
                    "**在管客户群**：{客户群总数} 个（机器人覆盖率 {覆盖率}）\n"
                    "**本周新增群**：{本周新增群数} 个（待配置机器人 {未配机器人群数} 个）\n"
                    "**本周有效超时**：{有效超时次数} 次\n"
                    "请关注未配机器人群补配及高频超时门店改善。"
                ),
                "default_todo_template": "查阅客户群覆盖与响应周报（{周期起止}）",
            },
            {
                "key": "new_group_no_robot",
                "label": "新增客户群未配置提醒机器人",
                "desc": "门店新建客户群但未拉入超时提醒机器人数量达到阈值时触发",
                "param_key": "threshold",
                "param_label": "未配群数阈值",
                "param_type": "number",
                "param_default": 1,
                "default_title_template": "新增客户群待配机器人提醒 · {门店名称}",
                "default_body_template": (
                    "**门店**：{门店名称}（{区域}）\n"
                    "**待配置群数**：{未配机器人群数} 个\n"
                    "**涉及群名**：{群名称}\n"
                    "请尽快为新增客户群拉入超时提醒机器人，确保客户响应及时监测。"
                ),
                "default_todo_template": "补配超时提醒机器人：{门店名称}（{未配机器人群数}个群）",
            },
            {
                "key": "store_timeout_threshold",
                "label": "门店单日有效超时达阈值",
                "desc": "单店当日 30 分钟以上有效超时响应次数达到阈值时触发",
                "param_key": "threshold",
                "param_label": "超时次数阈值",
                "param_type": "number",
                "param_default": 3,
                "default_title_template": "客户群超时响应频发督办 · {门店名称}",
                "default_body_template": (
                    "**门店**：{门店名称}（{区域}）\n"
                    "**有效超时次数**：{有效超时次数} 次\n"
                    "**统计周期**：{周期起止}\n"
                    "请核查客户群值班响应情况并尽快完成服务整改。"
                ),
                "default_todo_template": "督办客户群超时整改：{门店名称}（{有效超时次数}次）",
            },
        ],
        "variables": [
            {"key": "周期起止", "sample": "2026-12-21 ~ 2026-12-27", "aliases": ["week_range"]},
            {"key": "门店名称", "sample": "武汉光谷用户中心", "aliases": ["store_name", "store"]},
            {"key": "区域", "sample": "华中区", "aliases": ["region", "theater"]},
            {"key": "客户群总数", "sample": "1280", "aliases": ["total_groups"]},
            {"key": "覆盖率", "sample": "96.4%", "aliases": ["coverage_rate"]},
            {"key": "本周新增群数", "sample": "42", "aliases": ["new_groups"]},
            {"key": "未配机器人群数", "sample": "2", "aliases": ["no_robot_groups"]},
            {"key": "有效超时次数", "sample": "5", "aliases": ["valid_timeouts"]},
            {"key": "群名称", "sample": "猛士VIP专属服务群", "aliases": ["group_name"]},
        ],
        "default_rules": [
            {
                "id": "cleaner_weekly_report",
                "name": "客户群覆盖与超时统计周报推送",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "weekly_coverage_report",
                "trigger_params": {"trigger_time": "周一 09:40"},
                "delivery_mode": "notify",
                "msg_format": "card",
                "recipient_roles": ["group", "national"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "客户群覆盖与响应周报（{周期起止}）",
                "body_template": (
                    "**统计周期**：{周期起止}\n"
                    "**在管客户群**：{客户群总数} 个（机器人覆盖率 {覆盖率}）\n"
                    "**本周新增群**：{本周新增群数} 个（待配置机器人 {未配机器人群数} 个）\n"
                    "**本周有效超时**：{有效超时次数} 次\n"
                    "请关注未配机器人群补配及高频超时门店改善。"
                ),
                "todo_summary_template": "查阅客户群覆盖与响应周报（{周期起止}）",
                "todo_due_time": "18:00",
            },
            {
                "id": "cleaner_no_robot_alert",
                "name": "新增客户群未配置超时机器人督办",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "new_group_no_robot",
                "trigger_params": {"threshold": 1},
                "delivery_mode": "both",
                "msg_format": "card",
                "recipient_roles": ["supervisor", "store"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "新增客户群待配机器人提醒 · {门店名称}",
                "body_template": (
                    "**门店**：{门店名称}（{区域}）\n"
                    "**待配置群数**：{未配机器人群数} 个\n"
                    "**涉及群名**：{群名称}\n"
                    "请尽快为新增客户群拉入超时提醒机器人，确保客户响应及时监测。"
                ),
                "todo_summary_template": "补配超时提醒机器人：{门店名称}（{未配机器人群数}个群）",
                "todo_due_time": "18:00",
            },
            {
                "id": "cleaner_timeout_alert",
                "name": "门店有效超时频发督办提醒",
                "enabled": False,
                "is_builtin": True,
                "trigger_type": "store_timeout_threshold",
                "trigger_params": {"threshold": 3},
                "delivery_mode": "both",
                "msg_format": "card",
                "recipient_roles": ["supervisor", "store"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "客户群超时响应频发督办 · {门店名称}",
                "body_template": (
                    "**门店**：{门店名称}（{区域}）\n"
                    "**有效超时次数**：{有效超时次数} 次\n"
                    "**统计周期**：{周期起止}\n"
                    "请核查客户群值班响应情况并尽快完成服务整改。"
                ),
                "todo_summary_template": "督办客户群超时整改：{门店名称}（{有效超时次数}次）",
                "todo_due_time": "18:00",
            },
        ],
    },
    "nss": {
        "id": "nss",
        "name": "NSS 问卷提醒",
        "local_url": "http://127.0.0.1:9005",
        "gateway_prefix": "/nss",
        "manage_path": "/notifications",
        "description": "新车交付满指定天数满意度调研前日回访提醒与每周填写率简报",
        "roles": [
            {"key": "store", "label": "门店售后负责人"},
            {"key": "supervisor", "label": "区域服务督导"},
            {"key": "national", "label": "全国收件人"},
            {"key": "group", "label": "目标飞书群组"},
        ],
        "triggers": [
            {
                "key": "delivery_offset_due",
                "label": "车辆交付满指定偏移天数",
                "desc": "车辆交付日加上设定偏移天数等于当日且符合考核条件时触发",
                "param_key": "offset_days",
                "param_label": "交付后天数",
                "param_type": "number",
                "param_default": 89,
                "default_title_template": "NSS 调研前日回访提醒 · {门店名称}",
                "default_body_template": (
                    "车架号：{车架号}\n"
                    "交付日期：{交付日期}\n"
                    "车牌号：{车牌号}\n"
                    "车系：{车系}\n"
                    "车型：{车型}\n"
                    "交付门店：{门店名称}\n"
                    "门店服务经理：{售后负责人}\n"
                    "该客户明日将收到 NSS 满意度调研问卷，请提前做好回访关怀与服务跟进。"
                ),
                "default_todo_template": "NSS 调研前日回访：{门店名称} {车架号后6位}",
            },
            {
                "key": "weekly_nss_report",
                "label": "每周 NSS 问卷填写率周报生成",
                "desc": "每周汇总各区域提醒台数与问卷填写率并推送简报",
                "param_key": "trigger_time",
                "param_label": "推送时刻",
                "param_type": "text",
                "param_default": "周一 09:30",
                "default_title_template": "NSS 问卷填写率周报（{周期起止}）",
                "default_body_template": (
                    "NSS 问卷周报｜{周期起止}\n"
                    "本周累计提醒 {提醒台数} 台，已填写 {已填台数} 台，问卷填写率 {填写率}。"
                ),
                "default_todo_template": "查阅 NSS 问卷填写率周报（{周期起止}）",
            },
        ],
        "variables": [
            {"key": "车架号", "sample": "LDP917NSS00005678", "aliases": ["vin"]},
            {"key": "车架号后6位", "sample": "005678", "aliases": ["vin_tail"]},
            {"key": "交付日期", "sample": "2026-10-01", "aliases": ["delivery_date"]},
            {"key": "车牌号", "sample": "鄂A88888", "aliases": ["plate"]},
            {"key": "车系", "sample": "全新M817", "aliases": ["series_name", "series"]},
            {"key": "车型", "sample": "全新M817 增程版", "aliases": ["model"]},
            {"key": "门店名称", "sample": "武汉光谷用户中心", "aliases": ["store", "store_name"]},
            {"key": "区域", "sample": "华中区", "aliases": ["region"]},
            {"key": "售后负责人", "sample": "李经理", "aliases": ["manager_name"]},
            {"key": "周期起止", "sample": "2026-12-21 ~ 2026-12-27", "aliases": ["week_range"]},
            {"key": "提醒台数", "sample": "68", "aliases": ["reminder_count"]},
            {"key": "已填台数", "sample": "54", "aliases": ["filled_count"]},
            {"key": "填写率", "sample": "79.4%", "aliases": ["fill_rate"]},
        ],
        "default_rules": [
            {
                "id": "nss_90d_reminder",
                "name": "全新M817 · 90天NSS调研前日提醒",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "delivery_offset_due",
                "trigger_params": {"offset_days": 89},
                "delivery_mode": "both",
                "msg_format": "text",
                "recipient_roles": ["store", "supervisor"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "NSS 调研前日回访提醒 · {门店名称}",
                "body_template": (
                    "车架号：{车架号}\n"
                    "交付日期：{交付日期}\n"
                    "车牌号：{车牌号}\n"
                    "车系：{车系}\n"
                    "车型：{车型}\n"
                    "交付门店：{门店名称}\n"
                    "门店服务经理：{售后负责人}\n"
                    "该客户明日将收到 NSS 满意度调研问卷，请提前做好回访关怀与服务跟进。"
                ),
                "todo_summary_template": "NSS 调研前日回访：{门店名称} {车架号后6位}",
                "todo_due_time": "18:00",
            },
            {
                "id": "nss_weekly_report",
                "name": "NSS 问卷填写率周报推送",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "weekly_nss_report",
                "trigger_params": {"trigger_time": "周一 09:30"},
                "delivery_mode": "notify",
                "msg_format": "text",
                "recipient_roles": ["group", "national"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "NSS 问卷填写率周报（{周期起止}）",
                "body_template": (
                    "NSS 问卷周报｜{周期起止}\n"
                    "本周累计提醒 {提醒台数} 台，已填写 {已填台数} 台，问卷填写率 {填写率}。"
                ),
                "todo_summary_template": "查阅 NSS 问卷填写率周报（{周期起止}）",
                "todo_due_time": "18:00",
            },
        ],
    },
    "contacts": {
        "id": "contacts",
        "name": "猛士联络人",
        "local_url": "http://127.0.0.1:9015",
        "gateway_prefix": "/contacts",
        "manage_path": "/notifications",
        "description": "在网门店售后负责人与服务督导通讯录缺漏巡检及门店状态变更通知",
        "roles": [
            {"key": "supervisor", "label": "区域服务督导"},
            {"key": "store", "label": "门店售后负责人"},
            {"key": "admin", "label": "系统管理员"},
        ],
        "triggers": [
            {
                "key": "contact_incomplete_patrol",
                "label": "门店联系人或飞书账号缺漏巡检",
                "desc": "每日巡检发现在网门店缺少督导、售后负责人或飞书未匹配时触发",
                "param_key": "trigger_time",
                "param_label": "巡检时刻",
                "param_type": "text",
                "param_default": "08:10",
                "default_title_template": "门店联系人信息待补全提醒 · {区域}",
                "default_body_template": (
                    "**所属区域**：{区域}\n"
                    "**涉及门店**：{门店编码} {门店名称}\n"
                    "**待补全项**：{缺漏事项}\n"
                    "请前往猛士联络人及时完善联系人及飞书账号信息。"
                ),
                "default_todo_template": "补全门店联系人：{门店编码} {门店名称}",
            },
            {
                "key": "store_status_changed",
                "label": "门店新增入网、退网或恢复在网",
                "desc": "在网门店名录发生新增门店、退网停用或恢复在网变更时触发",
                "param_key": "change_scope",
                "param_label": "监控变更类型",
                "param_type": "text",
                "param_default": "新增 / 退网 / 恢复",
                "default_title_template": "门店状态变更通知 · {门店名称}",
                "default_body_template": (
                    "**涉及门店**：{门店编码} {门店名称}（{区域}）\n"
                    "**变更类型**：{变更类型}\n"
                    "**操作人**：{操作人}\n"
                    "**变更说明**：{变更说明}\n"
                    "请相关负责人做好服务衔接与通知确认。"
                ),
                "default_todo_template": "确认门店状态交接：{门店编码} {门店名称}（{变更类型}）",
            },
        ],
        "variables": [
            {"key": "门店编码", "sample": "MSCHUB002", "aliases": ["store_code", "code"]},
            {"key": "门店名称", "sample": "武汉光谷用户中心", "aliases": ["store_name", "name"]},
            {"key": "区域", "sample": "华中区", "aliases": ["region"]},
            {"key": "服务督导", "sample": "张督导", "aliases": ["supervisor_name"]},
            {"key": "待补全门店数", "sample": "2", "aliases": ["incomplete_count"]},
            {"key": "缺漏事项", "sample": "缺少售后业务负责人飞书账号", "aliases": ["issue_summary"]},
            {"key": "变更类型", "sample": "门店退网", "aliases": ["change_action"]},
            {"key": "操作人", "sample": "管理员", "aliases": ["actor"]},
            {"key": "变更说明", "sample": "业务调整移交同城中心店", "aliases": ["change_note"]},
        ],
        "default_rules": [
            {
                "id": "contacts_incomplete_patrol",
                "name": "门店联络人信息缺漏每日巡检提醒",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "contact_incomplete_patrol",
                "trigger_params": {"trigger_time": "08:10"},
                "delivery_mode": "both",
                "msg_format": "card",
                "recipient_roles": ["supervisor", "store", "admin"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "门店联系人信息待补全提醒 · {区域}",
                "body_template": (
                    "**所属区域**：{区域}\n"
                    "**涉及门店**：{门店编码} {门店名称}\n"
                    "**待补全项**：{缺漏事项}\n"
                    "请前往猛士联络人及时完善联系人及飞书账号信息。"
                ),
                "todo_summary_template": "补全门店联系人：{门店编码} {门店名称}",
                "todo_due_time": "18:00",
            },
            {
                "id": "contacts_store_change",
                "name": "门店入网与退网状态变更通知",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "store_status_changed",
                "trigger_params": {"change_scope": "新增 / 退网 / 恢复"},
                "delivery_mode": "notify",
                "msg_format": "card",
                "recipient_roles": ["supervisor", "admin"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "门店状态变更通知 · {门店名称}",
                "body_template": (
                    "**涉及门店**：{门店编码} {门店名称}（{区域}）\n"
                    "**变更类型**：{变更类型}\n"
                    "**操作人**：{操作人}\n"
                    "**变更说明**：{变更说明}\n"
                    "请相关负责人做好服务衔接与通知确认。"
                ),
                "todo_summary_template": "确认门店状态交接：{门店编码} {门店名称}（{变更类型}）",
                "todo_due_time": "18:00",
            },
        ],
    },
    "groups": {
        "id": "groups",
        "name": "门店与用户分群",
        "local_url": "http://127.0.0.1:9016",
        "gateway_prefix": "/segments",
        "manage_path": "/notifications",
        "description": "在网门店名录、门店关联与门店用户分群变更通知",
        "roles": [
            {"key": "supervisor", "label": "区域服务督导"},
            {"key": "admin", "label": "系统管理员"},
            {"key": "store", "label": "门店售后负责人"},
        ],
        "triggers": [
            {
                "key": "unmapped_store_detected",
                "label": "出现新增待关联原始门店名称",
                "desc": "导入或同步后存在尚未关联至在网标准门店的门店名称时触发",
                "param_key": "threshold",
                "param_label": "待关联条数阈值",
                "param_type": "number",
                "param_default": 1,
                "default_title_template": "待关联门店名称确认提醒（{待归并数} 条）",
                "default_body_template": (
                    "**待关联数量**：{待归并数} 条\n"
                    "**示例名称**：{示例门店名称}\n"
                    "请前往门店与用户分群「门店关联」确认与在网标准门店的对应关系。"
                ),
                "default_todo_template": "确认待关联门店名称（共{待归并数}条）",
            },
            {
                "key": "segment_updated",
                "label": "自定义门店分群或车主数据更新",
                "desc": "新建/调整门店分群或完成新一批车主分群数据导入时触发",
                "param_key": "scope",
                "param_label": "通知范围",
                "param_type": "text",
                "param_default": "分群变更与导入",
                "default_title_template": "门店与用户分群已更新 · {分群名称}",
                "default_body_template": (
                    "**分群名称**：{分群名称}\n"
                    "**操作人**：{操作人}\n"
                    "分群名单已完成更新，可前往门店与用户分群查阅最新范围。"
                ),
                "default_todo_template": "复核更新后的分群名单：{分群名称}",
            },
        ],
        "variables": [
            {"key": "待归并数", "sample": "2", "aliases": ["unmapped_count", "pending_count"]},
            {"key": "示例门店名称", "sample": "武汉猛士体验店", "aliases": ["sample_store_name"]},
            {"key": "分群名称", "sample": "华中重点直营店", "aliases": ["segment_name"]},
            {"key": "操作人", "sample": "张督导", "aliases": ["actor"]},
        ],
        "default_rules": [
            {
                "id": "groups_unmapped_store_alert",
                "name": "新增待关联门店记录提醒",
                "enabled": True,
                "is_builtin": True,
                "trigger_type": "unmapped_store_detected",
                "trigger_params": {"threshold": 1},
                "delivery_mode": "notify",
                "msg_format": "card",
                "recipient_roles": ["admin"],
                "custom_recipients": [],
                "group_target": "",
                "title_template": "待关联门店名称确认提醒（{待归并数} 条）",
                "body_template": (
                    "**待关联数量**：{待归并数} 条\n"
                    "**示例名称**：{示例门店名称}\n"
                    "请前往门店与用户分群「门店关联」确认与在网标准门店的对应关系。"
                ),
                "todo_summary_template": "确认待关联门店名称（共{待归并数}条）",
                "todo_due_time": "18:00",
            },
        ],
    },
}


def normalize_system_id(raw: Any, origin_name: Any = "") -> str:
    """将各仓历史系统名或中文名统一归一到 8 大标准系统 ID。"""
    aliases = {
        "accident": "accident",
        "accident-vehicle-reminder": "accident",
        "事故车提醒": "accident",
        "事故车提醒系统": "accident",
        "vip": "vip",
        "m-hero-vip-custom-alert": "vip",
        "vip-custom-alert": "vip",
        "vip 保养提醒": "vip",
        "vip保养提醒": "vip",
        "district": "district",
        "mhero_district_form": "district",
        "dms": "district",
        "dms 数据同步控制台": "district",
        "report": "report",
        "reportdb": "report",
        "区域报表": "report",
        "cleaner": "cleaner",
        "store-timeout-cleaner": "cleaner",
        "timeout": "cleaner",
        "超时机器人统计": "cleaner",
        "企业微信管理": "cleaner",
        "nss": "nss",
        "nss_questionnaire_reminder": "nss",
        "nss 问卷提醒": "nss",
        "nss问卷提醒": "nss",
        "contacts": "contacts",
        "m-hero-contacts": "contacts",
        "猛士联络人": "contacts",
        "groups": "groups",
        "m-hero-groups": "groups",
        "segments": "groups",
        "门店与用户分群": "groups",
        "heroclaw": "heroclaw",
        "m-hero-heroclaw": "heroclaw",
        "heroclaw通知控制台": "heroclaw",
    }
    for cand in (raw, origin_name, os.environ.get("MHERO_SYSTEM_ID", "")):
        s = str(cand or "").strip()
        if not s:
            continue
        low = s.lower()
        if low in aliases:
            return aliases[low]
    raw_s = str(raw or "").strip().lower()
    return raw_s or "heroclaw"


def get_system_spec(system_id: str) -> dict[str, Any]:
    sid = normalize_system_id(system_id)
    spec = SYSTEM_CATALOG.get(sid)
    if spec is not None:
        return copy.deepcopy(spec)
    fallback_name = "HeroClaw通知控制台" if sid == "heroclaw" else (sid or "业务系统")
    return {
        "id": sid or "unknown",
        "name": fallback_name,
        "local_url": "http://127.0.0.1:9017" if sid == "heroclaw" else "",
        "gateway_prefix": "/heroclaw" if sid == "heroclaw" else "",
        "manage_path": "/notifications",
        "description": "业务通知与飞书待办管理",
        "roles": [
            {"key": "store", "label": "门店售后负责人"},
            {"key": "supervisor", "label": "区域服务督导"},
            {"key": "admin", "label": "系统管理员"},
        ],
        "triggers": [
            {
                "key": "default_trigger",
                "label": "业务事件触发",
                "desc": "满足业务条件时触发发送",
                "param_key": "note",
                "param_label": "触发参数",
                "param_type": "text",
                "param_default": "",
            }
        ],
        "variables": [
            {"key": "门店名称", "sample": "示例门店", "aliases": ["store_name"]},
            {"key": "区域", "sample": "华中区", "aliases": ["region"]},
        ],
        "default_rules": [],
    }


def render_template_text(template: str, context: dict[str, Any] | None = None, *, system_id: str = "") -> str:
    """安全渲染模板中的 `{变量名}` 占位符，同时兼容中文字段名与英文别名，未知占位符原样保留。"""
    text = str(template or "")
    if not text:
        return ""
    raw_ctx = dict(context or {})
    lookup: dict[str, str] = {}
    for k, v in raw_ctx.items():
        if v is not None:
            lookup[str(k).strip()] = str(v)

    if system_id:
        spec = SYSTEM_CATALOG.get("report" if system_id == "reportdb" else system_id) or {}
        for var in spec.get("variables") or []:
            cn_key = str(var.get("key") or "").strip()
            aliases = [str(a).strip() for a in (var.get("aliases") or []) if str(a).strip()]
            found_val: str | None = None
            if cn_key in lookup:
                found_val = lookup[cn_key]
            else:
                for alias in aliases:
                    if alias in lookup:
                        found_val = lookup[alias]
                        break
            if found_val is not None:
                lookup.setdefault(cn_key, found_val)
                for alias in aliases:
                    lookup.setdefault(alias, found_val)

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        if key in lookup:
            return lookup[key]
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_sub, text)


def sample_context_for_system(system_id: str) -> dict[str, str]:
    spec = get_system_spec(system_id)
    ctx: dict[str, str] = {}
    for var in spec.get("variables") or []:
        key = str(var.get("key") or "").strip()
        sample = str(var.get("sample") or "")
        if key:
            ctx[key] = sample
        for alias in var.get("aliases") or []:
            if alias:
                ctx[str(alias)] = sample
    return ctx


def allowed_variables_for_system(system_id: str, extra_variables: Sequence[str] = ()) -> tuple[set[str], list[str]]:
    """返回某业务系统允许使用的模板占位符集合（含英文别名）及中文展示列表。"""
    sid = normalize_system_id(system_id)
    spec = SYSTEM_CATALOG.get(sid)
    allowed: set[str] = {"操作人", "actor"}
    display_keys: list[str] = []
    if spec:
        for var in spec.get("variables") or []:
            key = str(var.get("key") or "").strip()
            if key:
                allowed.add(key)
                if key not in display_keys:
                    display_keys.append(key)
            for alias in var.get("aliases") or []:
                a = str(alias).strip()
                if a:
                    allowed.add(a)
    for ev in extra_variables or ():
        s = str(ev or "").strip()
        if s:
            allowed.add(s)
            if s not in display_keys:
                display_keys.append(s)
    return allowed, display_keys


def validate_template_placeholders(
    text: str,
    *,
    system_id: str = "",
    field_label: str = "模板",
    extra_variables: Sequence[str] = (),
) -> list[str]:
    """校验通知/待办模板中的 `{变量}` 占位符语法与变量名合法性，返回错误列表。"""
    s = str(text or "")
    if not s:
        return []
    errors: list[str] = []
    depth = 0
    buf: list[str] = []
    tokens: list[str] = []
    for ch in s:
        if ch == "{":
            if depth > 0:
                errors.append(f"{field_label}存在嵌套或未闭合的花括号，请检查 {{变量名}} 格式")
                break
            depth = 1
            buf = []
        elif ch == "}":
            if depth == 0:
                errors.append(f"{field_label}存在多余的右花括号 '}}'，请检查 {{变量名}} 格式")
                break
            depth = 0
            tok = "".join(buf).strip()
            if not tok or "\n" in tok or "\r" in tok:
                errors.append(f"{field_label}存在空占位符或跨行占位符，请使用完整的 {{变量名}}")
                break
            tokens.append(tok)
        elif depth > 0:
            buf.append(ch)
    if depth > 0 and not errors:
        errors.append(f"{field_label}存在未闭合的左花括号 '{{'，请检查 {{变量名}} 格式")
    if errors:
        return errors

    sid = normalize_system_id(system_id) if system_id else ""
    if sid and sid in SYSTEM_CATALOG and tokens:
        allowed, display_keys = allowed_variables_for_system(sid, extra_variables=extra_variables)
        unknown: list[str] = []
        for tok in tokens:
            if tok not in allowed and tok not in unknown:
                unknown.append(tok)
        if unknown:
            bad = "、".join(f"{{{u}}}" for u in unknown[:5])
            hint = "、".join(f"{{{k}}}" for k in display_keys[:10])
            errors.append(f"{field_label}包含未识别的变量 {bad}（可用变量：{hint}）")
    return errors


def validate_custom_recipients_input(raw: Any) -> list[str]:
    """校验额外指定接收人（支持按 open_id 选择目录人员，或填 11 位手机号添加外部人员）。"""
    if raw is None or raw == "" or raw == []:
        return []
    entries: list[str] = []
    if isinstance(raw, str):
        for part in re.split(r"[,，;\n]+", raw):
            p = part.strip()
            if not p:
                continue
            if ":" in p or "：" in p:
                sep = ":" if ":" in p else "："
                _, ph = p.split(sep, 1)
                entries.append(ph.strip())
            else:
                entries.append(p)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                entries.append(item.strip())
            elif isinstance(item, dict):
                oid = str(item.get("open_id") or "").strip()
                ph = str(item.get("phone") or item.get("mobile") or "").strip()
                if oid:
                    if ph:
                        entries.append(ph)
                    continue
                if ph:
                    entries.append(ph)
                else:
                    return ["额外指定接收人需选择通讯录人员或填写 11 位手机号"]
    else:
        return ["额外指定接收人格式无效"]

    bad: list[str] = []
    for ph in entries:
        d = normalize_mobile(ph)
        if not re.fullmatch(r"1[3-9]\d{9}", d):
            bad.append(ph[:20])
    if bad:
        return [f"额外指定接收人手机号格式有误（需 11 位手机号）：{'、'.join(bad[:3])}"]
    return []


def validate_notify_rule_payload(
    payload: dict[str, Any],
    *,
    system_id: str,
    extra_variables: Sequence[str] = (),
) -> list[str]:
    """保存通知规则前的完整业务校验（名称、模板非空、占位符语法与变量、待办时刻、自定义手机号）。"""
    if not isinstance(payload, dict):
        return ["提交的数据格式无效"]
    if is_removed_group_assign_rule(payload, system_id=system_id):
        return ["客户群归属指派通知规则已下线，请改用门店关联或门店分群通知规则"]
    errors: list[str] = []
    name = str(payload.get("name") or "").strip()
    if not name:
        errors.append("请填写规则名称")

    mode = str(payload.get("delivery_mode") or "notify").strip().lower()
    if mode not in DELIVERY_MODES:
        errors.append("发送方式无效，请选择仅发飞书通知、仅发飞书待办或同时发送")
        mode = "notify"

    if mode in ("notify", "both"):
        title_tpl = str(payload.get("title_template") or "").strip()
        body_tpl = str(payload.get("body_template") or "").strip()
        if not title_tpl:
            errors.append("请填写通知标题模板")
        else:
            errors.extend(
                validate_template_placeholders(
                    title_tpl,
                    system_id=system_id,
                    field_label="通知标题模板",
                    extra_variables=extra_variables,
                )
            )
        if not body_tpl:
            errors.append("请填写通知正文模板")
        else:
            errors.extend(
                validate_template_placeholders(
                    body_tpl,
                    system_id=system_id,
                    field_label="通知正文模板",
                    extra_variables=extra_variables,
                )
            )

    if mode in ("todo", "both"):
        todo_tpl = str(payload.get("todo_summary_template") or "").strip()
        if not todo_tpl:
            errors.append("请填写飞书待办标题模板")
        else:
            errors.extend(
                validate_template_placeholders(
                    todo_tpl,
                    system_id=system_id,
                    field_label="飞书待办标题模板",
                    extra_variables=extra_variables,
                )
            )
        raw_due = str(payload.get("todo_due_time") or "18:00").strip()
        if raw_due and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", raw_due):
            errors.append("待办截止时刻格式须为 HH:MM（例如 18:00）")

    errors.extend(validate_custom_recipients_input(payload.get("custom_recipients")))
    return errors


def normalize_custom_recipients(raw: Any) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    if isinstance(raw, str):
        # 兼容历史 "张三:13800138000, 13900139000" 简写格式
        parts = [p.strip() for p in re.split(r"[,，;\n]+", raw) if p.strip()]
        parsed_list: list[dict[str, str]] = []
        for part in parts:
            if ":" in part or "：" in part:
                sep = ":" if ":" in part else "："
                nm, ph = part.split(sep, 1)
                parsed_list.append({"name": nm.strip(), "phone": ph.strip()})
            else:
                parsed_list.append({"name": "", "phone": part.strip()})
        raw = parsed_list
    if not isinstance(raw, list):
        return items
    for entry in raw:
        oid = ""
        phone = ""
        name = ""
        if isinstance(entry, str):
            s = entry.strip()
            if s.startswith("ou_"):
                oid = s
            else:
                phone = normalize_mobile(s)
        elif isinstance(entry, dict):
            oid = str(entry.get("open_id") or "").strip()
            phone = normalize_mobile(entry.get("phone") or entry.get("mobile") or "")
            name = str(entry.get("name") or "").strip()[:40]
        else:
            continue
        valid_phone = phone if (len(phone) == 11 and phone.startswith("1")) else ""
        key = oid or valid_phone
        if not key or key in seen:
            continue
        seen.add(key)
        rec: dict[str, str] = {"name": name or (f"尾号{valid_phone[-4:]}" if valid_phone else "指定人员")}
        if valid_phone:
            rec["phone"] = valid_phone
        if oid:
            rec["open_id"] = oid
        items.append(rec)
    return items


def _trigger_default_templates(system_id: str, trigger_type: str) -> tuple[str, str, str]:
    spec = get_system_spec(system_id)
    for t in spec.get("triggers") or []:
        if t.get("key") == trigger_type:
            dt = str(t.get("default_title_template") or "").strip()
            db = str(t.get("default_body_template") or "").strip()
            dd = str(t.get("default_todo_template") or "").strip()
            if dt or db or dd:
                return dt, db, dd
    for r in spec.get("default_rules") or []:
        if r.get("trigger_type") == trigger_type:
            return (
                str(r.get("title_template") or "").strip(),
                str(r.get("body_template") or "").strip(),
                str(r.get("todo_summary_template") or "").strip(),
            )
    return "", "", ""


def _upgrade_legacy_placeholder_rule(rule: dict[str, Any], *, system_id: str) -> dict[str, Any]:
    """安全迁移：将旧版新建规则的机械占位套话升级为对应场景的自然业务模板（不动手工改写模板）。"""
    body = str(rule.get("body_template") or "")
    todo = str(rule.get("todo_summary_template") or "")
    title = str(rule.get("title_template") or "")
    is_legacy_body = ("关注对象：{" in body and (len(body.strip()) <= 80 or "请及时查看并跟进处理" in body))
    is_legacy_todo = ("跟进处理" in todo and "事项：{" in todo)
    if not (is_legacy_body or is_legacy_todo):
        return rule
    dt, db, dd = _trigger_default_templates(system_id, str(rule.get("trigger_type") or ""))
    out = dict(rule)
    if is_legacy_body and db:
        out["body_template"] = db
        if dt and "提醒 · {" in title:
            out["title_template"] = dt
    if is_legacy_todo and dd:
        out["todo_summary_template"] = dd
    return out


def normalize_notify_rule(raw: dict[str, Any], *, system_id: str) -> dict[str, Any]:
    spec = get_system_spec(system_id)
    valid_triggers = {t["key"]: t for t in spec.get("triggers") or []}
    default_trigger = next(iter(valid_triggers.keys()), "default_trigger")
    valid_roles = {r["key"] for r in spec.get("roles") or []}

    rid = re.sub(r"[^a-zA-Z0-9_-]", "", str(raw.get("id") or "").strip())[:64]
    if not rid:
        rid = f"rule_{secrets.token_hex(4)}"

    name = str(raw.get("name") or "").strip()[:80] or "未命名通知规则"
    enabled = bool(raw.get("enabled", True))
    if isinstance(raw.get("enabled"), str):
        enabled = raw["enabled"].strip().lower() not in ("0", "false", "off", "no")

    trigger_type = str(raw.get("trigger_type") or default_trigger).strip()
    if trigger_type not in valid_triggers:
        trigger_type = default_trigger
    t_meta = valid_triggers.get(trigger_type) or {}

    raw_params = raw.get("trigger_params")
    params: dict[str, Any] = dict(raw_params) if isinstance(raw_params, dict) else {}
    pkey = t_meta.get("param_key")
    if pkey:
        pval = params.get(pkey, raw.get("param_value", t_meta.get("param_default")))
        if t_meta.get("param_type") == "number":
            try:
                params[pkey] = int(float(str(pval).strip()))
            except (TypeError, ValueError):
                params[pkey] = int(t_meta.get("param_default") or 1)
        else:
            params[pkey] = str(pval if pval is not None else (t_meta.get("param_default") or "")).strip()[:60]

    delivery_mode = str(raw.get("delivery_mode") or "notify").strip().lower()
    if delivery_mode not in DELIVERY_MODES:
        delivery_mode = "notify"

    msg_format = str(raw.get("msg_format") or "card").strip().lower()
    if msg_format not in MSG_FORMATS:
        msg_format = "card"

    raw_roles = raw.get("recipient_roles")
    if isinstance(raw_roles, str):
        raw_roles = [r.strip() for r in raw_roles.split(",") if r.strip()]
    roles: list[str] = []
    for r in raw_roles if isinstance(raw_roles, list) else []:
        rk = str(r).strip()
        if rk == "manager":
            rk = "store"
        if (not valid_roles or rk in valid_roles) and rk not in roles:
            roles.append(rk)

    custom_recipients = normalize_custom_recipients(raw.get("custom_recipients"))
    group_target = str(raw.get("group_target") or "").strip()[:300]

    title_tpl = str(raw.get("title_template") or "").strip()[:200] or f"{spec['name']}通知"
    body_tpl = str(raw.get("body_template") or "").strip()[:3000] or title_tpl
    todo_tpl = str(raw.get("todo_summary_template") or "").strip()[:300] or title_tpl
    todo_due_time = str(raw.get("todo_due_time") or "18:00").strip()
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", todo_due_time):
        todo_due_time = "18:00"

    return {
        "id": rid,
        "name": name,
        "enabled": enabled,
        "is_builtin": bool(raw.get("is_builtin", False)),
        "trigger_type": trigger_type,
        "trigger_params": params,
        "delivery_mode": delivery_mode,
        "msg_format": msg_format,
        "recipient_roles": roles,
        "custom_recipients": custom_recipients,
        "group_target": group_target,
        "title_template": title_tpl,
        "body_template": body_tpl,
        "todo_summary_template": todo_tpl,
        "todo_due_time": todo_due_time,
        "updated_at": str(raw.get("updated_at") or beijing_now_str()),
        "updated_by": str(raw.get("updated_by") or "系统"),
    }


def _lock_for_path(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _STORE_LOCKS_GUARD:
        lk = _STORE_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _STORE_LOCKS[key] = lk
        return lk


class NotifyConfigStore:
    """单业务系统的通知规则与模板持久化存储（原子写 + 文件锁 + HeroClaw 控制台自动同步）。"""

    def __init__(
        self,
        system_id: str,
        storage_path: str | Path,
        *,
        on_change: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> None:
        self.system_id = normalize_system_id(system_id)
        self.path = Path(storage_path)
        self.on_change = on_change

    def spec(self) -> dict[str, Any]:
        return get_system_spec(self.system_id)

    def _default_rules(self) -> list[dict[str, Any]]:
        spec = self.spec()
        return [
            normalize_notify_rule(r, system_id=self.system_id)
            for r in (spec.get("default_rules") or [])
        ]

    def list_rules(self) -> list[dict[str, Any]]:
        defaults = self._default_rules()
        if not self.path.exists():
            return defaults
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            logger.warning("Failed to read notify rules from %s; falling back to defaults", self.path)
            return defaults
        raw_rules = raw.get("rules") if isinstance(raw, dict) else raw
        if not isinstance(raw_rules, list):
            return defaults
        builtin_ids = {r["id"] for r in defaults}
        saved_by_id: dict[str, dict[str, Any]] = {}
        ordered_custom: list[dict[str, Any]] = []
        for item in raw_rules:
            if not isinstance(item, dict):
                continue
            if is_removed_group_assign_rule(item, system_id=self.system_id):
                continue
            norm = _upgrade_legacy_placeholder_rule(
                normalize_notify_rule(item, system_id=self.system_id),
                system_id=self.system_id,
            )
            if norm["id"] in builtin_ids:
                norm["is_builtin"] = True
                saved_by_id[norm["id"]] = norm
            else:
                norm["is_builtin"] = False
                if norm["id"] not in saved_by_id:
                    saved_by_id[norm["id"]] = norm
                    ordered_custom.append(norm)
        merged: list[dict[str, Any]] = []
        for d in defaults:
            merged.append(saved_by_id.get(d["id"], d))
        merged.extend(ordered_custom)
        return merged

    def get_rule(self, rule_id: str) -> dict[str, Any] | None:
        rid = str(rule_id or "").strip()
        for r in self.list_rules():
            if r["id"] == rid:
                return r
        return None

    def active_rules_for_trigger(self, trigger_type: str) -> list[dict[str, Any]]:
        tt = str(trigger_type or "").strip()
        return [r for r in self.list_rules() if r.get("enabled") and r.get("trigger_type") == tt]

    def primary_rule_for_trigger(self, trigger_type: str) -> dict[str, Any] | None:
        """返回指定触发器下的首选规则（若存在但全部被禁用，返回 None 表示该触发场景已关闭）。"""
        tt = str(trigger_type or "").strip()
        matching = [r for r in self.list_rules() if r.get("trigger_type") == tt]
        if not matching:
            return None
        for r in matching:
            if r.get("enabled"):
                return r
        return None

    def has_trigger_configured(self, trigger_type: str) -> bool:
        tt = str(trigger_type or "").strip()
        return any(r.get("trigger_type") == tt for r in self.list_rules())

    def derive_todo_flags(self, trigger_type: str = "") -> dict[str, bool]:
        """根据当前通知规则派生兼容旧版 todo_for_supervisor / todo_for_store 布尔开关。"""
        rules = [
            r
            for r in self.list_rules()
            if r.get("enabled") and (not trigger_type or r.get("trigger_type") == trigger_type)
        ]
        sup_todo = False
        store_todo = False
        for r in rules:
            if r.get("delivery_mode") in ("todo", "both"):
                roles = set(r.get("recipient_roles") or [])
                if roles & {"supervisor", "admin", "national"}:
                    sup_todo = True
                if "store" in roles:
                    store_todo = True
        return {"todo_for_supervisor": sup_todo, "todo_for_store": store_todo}

    def _read_raw_doc(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {"rules": raw}
        except Exception:  # noqa: BLE001
            logger.warning("Failed to read notify rules from %s; falling back to defaults", self.path)
            return {}

    def list_audit(self, limit: int = 30) -> list[dict[str, Any]]:
        raw = self._read_raw_doc()
        items = raw.get("audit")
        if not isinstance(items, list):
            return []
        clean = [x for x in items if isinstance(x, dict)]
        return clean[: max(1, int(limit))]

    @staticmethod
    def _describe_rule_diff(old: dict[str, Any] | None, new: dict[str, Any]) -> str:
        if old is None:
            mlbl = DELIVERY_MODE_LABELS.get(new.get("delivery_mode", ""), new.get("delivery_mode", ""))
            return f"新建规则「{new['name']}」（{mlbl}）"
        parts: list[str] = []
        if old.get("name") != new.get("name"):
            parts.append(f"更名为「{new['name']}」")
        if bool(old.get("enabled")) != bool(new.get("enabled")):
            parts.append("启用规则" if new.get("enabled") else "停用规则")
        if old.get("delivery_mode") != new.get("delivery_mode"):
            o_m = DELIVERY_MODE_LABELS.get(str(old.get("delivery_mode") or ""), str(old.get("delivery_mode") or ""))
            n_m = DELIVERY_MODE_LABELS.get(str(new.get("delivery_mode") or ""), str(new.get("delivery_mode") or ""))
            parts.append(f"发送方式 {o_m} → {n_m}")
        if old.get("trigger_type") != new.get("trigger_type") or old.get("trigger_params") != new.get("trigger_params"):
            parts.append("调整触发条件")
        if old.get("recipient_roles") != new.get("recipient_roles") or old.get("custom_recipients") != new.get("custom_recipients") or old.get("group_target") != new.get("group_target"):
            parts.append("调整接收对象")
        if (
            old.get("title_template") != new.get("title_template")
            or old.get("body_template") != new.get("body_template")
            or old.get("msg_format") != new.get("msg_format")
        ):
            parts.append("更新通知模板")
        if old.get("todo_summary_template") != new.get("todo_summary_template") or old.get("todo_due_time") != new.get("todo_due_time"):
            parts.append("更新待办模板")
        detail = "；".join(parts) if parts else "保存配置"
        return f"修改规则「{new['name']}」：{detail}"

    def _write_all(
        self,
        rules: list[dict[str, Any]],
        *,
        actor: str = "管理员",
        audit_entry: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = self.path.parent / f".{self.path.name}.lock"
        now_ts = beijing_now_str()
        with _lock_for_path(self.path), open(lock_file, "a", encoding="utf-8") as lkf:
            fcntl.flock(lkf, fcntl.LOCK_EX)
            existing_audit: list[dict[str, Any]] = []
            if self.path.exists():
                try:
                    prev = json.loads(self.path.read_text(encoding="utf-8"))
                    if isinstance(prev, dict) and isinstance(prev.get("audit"), list):
                        existing_audit = [x for x in prev["audit"] if isinstance(x, dict)]
                except Exception:  # noqa: BLE001
                    existing_audit = []
            if audit_entry is not None:
                entry = {
                    "ts": str(audit_entry.get("ts") or now_ts),
                    "actor": str(audit_entry.get("actor") or actor or "管理员"),
                    "action": str(audit_entry.get("action") or "update"),
                    "rule_id": str(audit_entry.get("rule_id") or ""),
                    "rule_name": str(audit_entry.get("rule_name") or ""),
                    "summary": str(audit_entry.get("summary") or "")[:300],
                }
                existing_audit = [entry, *existing_audit][:100]
            else:
                entry = None
            payload = {
                "system_id": self.system_id,
                "updated_at": now_ts,
                "updated_by": actor,
                "rules": rules,
                "audit": existing_audit,
            }
            fd, tmp_name = tempfile.mkstemp(prefix=".hc-rules-", suffix=".tmp", dir=str(self.path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                os.replace(tmp_name, self.path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        if self.on_change is not None:
            try:
                self.on_change(rules)
            except Exception:  # noqa: BLE001
                logger.exception("on_change hook failed for %s", self.system_id)
        try:
            HeroClawClient(self.system_id).sync_config(
                rules,
                manage_path=self.spec().get("manage_path", "/notifications"),
                actor=actor,
                change_summary=(entry or {}).get("summary", ""),
                audit_entry=entry,
            )
        except Exception:  # noqa: BLE001
            pass
        return rules

    def upsert_rule(self, rule_data: dict[str, Any], *, actor: str = "管理员") -> dict[str, Any]:
        current = self.list_rules()
        defaults_by_id = {r["id"]: r for r in self._default_rules()}
        incoming_id = str(rule_data.get("id") or "").strip()
        merged_input = dict(rule_data)
        if incoming_id and incoming_id in defaults_by_id:
            merged_input["is_builtin"] = True
        merged_input["updated_at"] = beijing_now_str()
        merged_input["updated_by"] = actor or "管理员"
        norm = normalize_notify_rule(merged_input, system_id=self.system_id)
        if norm["id"] in defaults_by_id:
            norm["is_builtin"] = True

        replaced = False
        old_item: dict[str, Any] | None = None
        out: list[dict[str, Any]] = []
        for item in current:
            if item["id"] == norm["id"]:
                old_item = item
                out.append(norm)
                replaced = True
            else:
                out.append(item)
        if not replaced:
            out.append(norm)
        audit_entry = {
            "ts": norm["updated_at"],
            "actor": norm["updated_by"],
            "action": "update" if replaced else "create",
            "rule_id": norm["id"],
            "rule_name": norm["name"],
            "summary": self._describe_rule_diff(old_item, norm),
        }
        self._write_all(out, actor=norm["updated_by"], audit_entry=audit_entry)
        return norm

    def set_enabled(self, rule_id: str, enabled: bool, *, actor: str = "管理员") -> dict[str, Any] | None:
        current = self.list_rules()
        target: dict[str, Any] | None = None
        for item in current:
            if item["id"] == str(rule_id or "").strip():
                item["enabled"] = bool(enabled)
                item["updated_at"] = beijing_now_str()
                item["updated_by"] = actor or "管理员"
                target = item
                break
        if target is None:
            return None
        audit_entry = {
            "ts": target["updated_at"],
            "actor": target["updated_by"],
            "action": "enable" if target["enabled"] else "disable",
            "rule_id": target["id"],
            "rule_name": target["name"],
            "summary": f"{'启用' if target['enabled'] else '停用'}规则「{target['name']}」",
        }
        self._write_all(current, actor=target["updated_by"], audit_entry=audit_entry)
        return target

    def delete_or_reset_rule(self, rule_id: str, *, actor: str = "管理员") -> tuple[bool, str]:
        """自定义规则直接删除；内置规则恢复出厂默认模板与配置。"""
        rid = str(rule_id or "").strip()
        defaults_by_id = {r["id"]: r for r in self._default_rules()}
        current = self.list_rules()
        if rid in defaults_by_id:
            reset_item = copy.deepcopy(defaults_by_id[rid])
            reset_item["updated_at"] = beijing_now_str()
            reset_item["updated_by"] = actor or "管理员"
            out = [reset_item if r["id"] == rid else r for r in current]
            audit_entry = {
                "ts": reset_item["updated_at"],
                "actor": reset_item["updated_by"],
                "action": "reset",
                "rule_id": rid,
                "rule_name": reset_item["name"],
                "summary": f"恢复内置规则「{reset_item['name']}」为默认配置",
            }
            self._write_all(out, actor=reset_item["updated_by"], audit_entry=audit_entry)
            return True, "reset"
        removed = next((r for r in current if r["id"] == rid), None)
        filtered = [r for r in current if r["id"] != rid]
        if removed is None or len(filtered) == len(current):
            return False, "not_found"
        audit_entry = {
            "ts": beijing_now_str(),
            "actor": actor or "管理员",
            "action": "delete",
            "rule_id": rid,
            "rule_name": removed.get("name") or rid,
            "summary": f"删除自定义规则「{removed.get('name') or rid}」",
        }
        self._write_all(filtered, actor=actor or "管理员", audit_entry=audit_entry)
        return True, "deleted"

    def sync_from_todo_flags(self, todo_for_supervisor: bool, todo_for_store: bool, *, actor: str = "管理员") -> None:
        """兼容旧待办开关表单：同步更新首条内置规则的发送方式与接收对象角色，避免双入口冲突。"""
        current = self.list_rules()
        if not current:
            return
        first = current[0]
        roles = [r for r in (first.get("recipient_roles") or []) if r not in ("supervisor", "store")]
        if todo_for_supervisor:
            roles.append("supervisor")
        if todo_for_store:
            roles.append("store")
        if todo_for_supervisor or todo_for_store:
            if first["delivery_mode"] == "notify":
                first["delivery_mode"] = "both"
            first["recipient_roles"] = roles
        else:
            if first["delivery_mode"] == "both":
                first["delivery_mode"] = "notify"
            elif first["delivery_mode"] == "todo":
                first["enabled"] = False
            if not first.get("recipient_roles"):
                first["recipient_roles"] = ["supervisor"]
        first["updated_at"] = beijing_now_str()
        first["updated_by"] = actor or "管理员"
        audit_entry = {
            "ts": first["updated_at"],
            "actor": first["updated_by"],
            "action": "update",
            "rule_id": first["id"],
            "rule_name": first["name"],
            "summary": (
                f"同步待办开关（督导：{'开' if todo_for_supervisor else '关'}，"
                f"门店：{'开' if todo_for_store else '关'}）"
            ),
        }
        self._write_all(current, actor=first["updated_by"], audit_entry=audit_entry)


# --------------------------------------------------------------------------- 统一 HeroClaw HTTP 客户端
def heroclaw_base_url(env: dict[str, str] | None = None) -> str:
    e = os.environ if env is None else env
    if str(e.get("_HEROCLAW_SERVER_INTERNAL") or "").strip() == "1":
        return ""
    return str(e.get("MHERO_HEROCLAW_URL") or "").strip().rstrip("/")


def heroclaw_service_token(env: dict[str, str] | None = None) -> str:
    e = os.environ if env is None else env
    return str(e.get("MHERO_HEROCLAW_TOKEN") or "").strip()


def is_heroclaw_enabled(env: dict[str, str] | None = None) -> bool:
    return bool(heroclaw_base_url(env))


class HeroClawClient:
    """所有业务系统调用 HeroClaw 通知控制台统一接口的轻量客户端。"""

    def __init__(
        self,
        system_id: str,
        *,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.system_id = normalize_system_id(system_id)
        spec = SYSTEM_CATALOG.get(self.system_id) or {}
        self.system_name = str(spec.get("name") or self.system_id)
        self.base_url = (heroclaw_base_url() if base_url is None else str(base_url).strip()).rstrip("/")
        self.token = heroclaw_service_token() if token is None else str(token).strip()
        self.timeout = float(timeout)

    @property
    def enabled(self) -> bool:
        if os.environ.get("_HEROCLAW_SERVER_INTERNAL") == "1" and not self.base_url:
            return False
        return bool(self.base_url)

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise RuntimeError("MHERO_HEROCLAW_URL 未配置")
        url = f"{self.base_url}{path}" if path.startswith("/") else f"{self.base_url}/{path}"
        headers = {"Accept": "application/json"}
        body_bytes: bytes | None = None
        if payload is not None:
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            try:
                err_obj = json.loads(detail)
                if isinstance(err_obj, dict):
                    err_msg = str(err_obj.get("error") or err_obj.get("msg") or detail[:240])
                    raise RuntimeError(f"HeroClaw HTTP {exc.code}: {err_msg}") from exc
            except ValueError:
                pass
            raise RuntimeError(f"HeroClaw HTTP {exc.code}: {detail[:240]}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"HeroClaw 连接失败: {exc.reason}") from exc
        return json.loads(raw) if raw.strip() else {}

    def send(
        self,
        *,
        channel: str = "notify",
        sub_type: str = "text",
        scene: str = "",
        rule_id: str = "",
        event_type: str = "",
        action_url: str = "",
        action_label: str = "",
        open_id: str = "",
        phone: str = "",
        chat_id: str = "",
        webhook_url: str = "",
        recipient_name: str = "",
        recipient_role: str = "",
        region: str = "",
        store_code: str = "",
        store_name: str = "",
        biz_key: str = "",
        title: str = "",
        text: str = "",
        card: dict[str, Any] | None = None,
        post: dict[str, Any] | None = None,
        buttons: Sequence[dict[str, Any]] | None = None,
        link_url: str = "",
        detail_url: str = "",
        file_path: str | Path | None = None,
        file_name: str = "",
        file_bytes: bytes | None = None,
        todo: dict[str, Any] | None = None,
        dry_run: bool = False,
        event_uid: str = "",
    ) -> dict[str, Any]:
        """调用 HeroClaw 统一发送接口 `/api/v1/notify/send`（自动补齐全链路可点击跳转按钮/链接）。"""
        ctx = current_heroclaw_context()
        eff_scene = str(scene or ctx.get("scene") or "").strip()
        eff_rule_id = str(rule_id or ctx.get("rule_id") or "").strip()
        eff_event_type = str(event_type or ctx.get("event_type") or "").strip()
        eff_link_url = str(link_url or detail_url or "").strip()
        raw_action_url = str(action_url or eff_link_url or ctx.get("action_url") or "").strip()
        raw_action_label = str(action_label or ctx.get("action_label") or "").strip()
        if not raw_action_url and isinstance(todo, dict):
            raw_action_url = str(todo.get("action_url") or todo.get("origin_url") or "").strip()
        if not raw_action_label and isinstance(todo, dict):
            t_lbl = str(todo.get("action_label") or "").strip()
            t_ot = str(todo.get("origin_title") or "").strip()
            raw_action_label = t_lbl or (t_ot if (t_ot and (t_ot != "前往处理" or raw_action_url)) else "")
        eff_url, eff_label = resolve_action_link(
            self.system_id,
            eff_event_type,
            action_url=raw_action_url,
            action_label=raw_action_label,
            rule_id=eff_rule_id,
            scene=eff_scene,
        )

        eff_recip_name = str(recipient_name or ctx.get("recipient_name") or "").strip()
        eff_recip_role = str(recipient_role or ctx.get("recipient_role") or "").strip()
        eff_region = str(region or ctx.get("region") or "").strip()
        eff_store_code = str(store_code or ctx.get("store_code") or "").strip()
        eff_store_name = str(store_name or ctx.get("store_name") or "").strip()
        eff_biz_key = str(biz_key or ctx.get("biz_key") or "").strip()
        norm_buttons = normalize_card_buttons(buttons)

        eff_text = str(text or "")
        if (
            channel in ("notify", "both")
            and sub_type in ("text", "chat_text")
            and card is None
            and post is None
            and file_path is None
            and file_bytes is None
            and not norm_buttons
            and not eff_link_url
        ):
            eff_text = ensure_text_action_link(eff_text, eff_url, eff_label)

        payload: dict[str, Any] = {
            "system_id": self.system_id,
            "system_name": self.system_name,
            "channel": channel,
            "sub_type": sub_type,
            "scene": eff_scene,
            "rule_id": eff_rule_id,
            "event_type": eff_event_type,
            "action_url": eff_url,
            "action_label": eff_label,
            "open_id": str(open_id or "").strip(),
            "phone": normalize_mobile(phone),
            "chat_id": str(chat_id or "").strip(),
            "webhook_url": str(webhook_url or "").strip(),
            "recipient_name": eff_recip_name,
            "recipient_role": eff_recip_role,
            "region": eff_region,
            "store_code": eff_store_code,
            "store_name": eff_store_name,
            "biz_key": eff_biz_key,
            "title": str(title or "").strip(),
            "text": eff_text,
            "dry_run": bool(dry_run),
            "event_uid": str(event_uid or "").strip(),
        }
        if norm_buttons:
            payload["buttons"] = norm_buttons
        if link_url:
            payload["link_url"] = str(link_url).strip()
        if detail_url:
            payload["detail_url"] = str(detail_url).strip()
        if card is not None:
            payload["card"] = ensure_card_action_button(card, eff_url, eff_label, buttons=norm_buttons or None)
        if post is not None:
            payload["post"] = ensure_post_action_link(post, eff_url, eff_label)
        if file_path is not None:
            p = Path(file_path)
            payload["file_name"] = file_name or p.name
            payload["file_b64"] = base64.b64encode(p.read_bytes()).decode("ascii")
        elif file_bytes is not None:
            payload["file_name"] = file_name or "report.xlsx"
            payload["file_b64"] = base64.b64encode(file_bytes).decode("ascii")
        if todo is not None:
            payload["todo"] = ensure_todo_action_link(
                todo,
                self.system_id,
                event_type=eff_event_type,
                action_url=eff_url,
                action_label=eff_label,
                rule_id=eff_rule_id,
                scene=eff_scene,
            )
        return self._request("POST", "/api/v1/notify/send", payload, timeout=60.0 if "file_b64" in payload else self.timeout)

    def send_text(
        self,
        open_id: str = "",
        text: str = "",
        *,
        phone: str = "",
        scene: str = "",
        rule_id: str = "",
        event_type: str = "",
        action_url: str = "",
        action_label: str = "",
        buttons: Sequence[dict[str, Any]] | None = None,
        link_url: str = "",
        detail_url: str = "",
        title: str = "",
        recipient_name: str = "",
        recipient_role: str = "",
        region: str = "",
        store_code: str = "",
        store_name: str = "",
        biz_key: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.send(
            channel="notify",
            sub_type="text",
            scene=scene,
            rule_id=rule_id,
            event_type=event_type,
            action_url=action_url,
            action_label=action_label,
            buttons=buttons,
            link_url=link_url,
            detail_url=detail_url,
            open_id=open_id,
            phone=phone,
            recipient_name=recipient_name,
            recipient_role=recipient_role,
            region=region,
            store_code=store_code,
            store_name=store_name,
            biz_key=biz_key,
            title=title,
            text=text,
            dry_run=dry_run,
        )

    def send_card(
        self,
        open_id: str = "",
        card: dict[str, Any] | None = None,
        *,
        phone: str = "",
        scene: str = "",
        rule_id: str = "",
        event_type: str = "",
        action_url: str = "",
        action_label: str = "",
        buttons: Sequence[dict[str, Any]] | None = None,
        link_url: str = "",
        detail_url: str = "",
        title: str = "",
        recipient_name: str = "",
        recipient_role: str = "",
        region: str = "",
        store_code: str = "",
        store_name: str = "",
        biz_key: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.send(
            channel="notify",
            sub_type="interactive",
            scene=scene,
            rule_id=rule_id,
            event_type=event_type,
            action_url=action_url,
            action_label=action_label,
            buttons=buttons,
            link_url=link_url,
            detail_url=detail_url,
            open_id=open_id,
            phone=phone,
            recipient_name=recipient_name,
            recipient_role=recipient_role,
            region=region,
            store_code=store_code,
            store_name=store_name,
            biz_key=biz_key,
            title=title,
            card=card or {},
            dry_run=dry_run,
        )

    def send_file(
        self,
        open_id: str,
        file_path: str | Path,
        *,
        scene: str = "",
        rule_id: str = "",
        event_type: str = "",
        action_url: str = "",
        action_label: str = "",
        recipient_name: str = "",
        recipient_role: str = "",
        region: str = "",
        store_code: str = "",
        store_name: str = "",
        biz_key: str = "",
    ) -> dict[str, Any]:
        return self.send(
            channel="notify",
            sub_type="file",
            scene=scene or "报表附件下发",
            rule_id=rule_id,
            event_type=event_type,
            action_url=action_url,
            action_label=action_label,
            open_id=open_id,
            recipient_name=recipient_name,
            recipient_role=recipient_role,
            region=region,
            store_code=store_code,
            store_name=store_name,
            biz_key=biz_key,
            title=Path(file_path).name,
            file_path=file_path,
        )

    def send_chat_text(
        self,
        chat_id: str,
        text: str,
        *,
        scene: str = "",
        rule_id: str = "",
        event_type: str = "",
        action_url: str = "",
        action_label: str = "",
        buttons: Sequence[dict[str, Any]] | None = None,
        link_url: str = "",
        detail_url: str = "",
        title: str = "",
        biz_key: str = "",
    ) -> dict[str, Any]:
        return self.send(
            channel="notify",
            sub_type="chat_text",
            scene=scene,
            rule_id=rule_id,
            event_type=event_type,
            action_url=action_url,
            action_label=action_label,
            buttons=buttons,
            link_url=link_url,
            detail_url=detail_url,
            chat_id=chat_id,
            recipient_name="飞书群组",
            recipient_role="group",
            biz_key=biz_key,
            title=title,
            text=text,
        )

    def send_chat_card(
        self,
        chat_id: str,
        card: dict[str, Any],
        *,
        scene: str = "",
        rule_id: str = "",
        event_type: str = "",
        action_url: str = "",
        action_label: str = "",
        buttons: Sequence[dict[str, Any]] | None = None,
        link_url: str = "",
        detail_url: str = "",
        title: str = "",
        biz_key: str = "",
    ) -> dict[str, Any]:
        return self.send(
            channel="notify",
            sub_type="chat_card",
            scene=scene,
            rule_id=rule_id,
            event_type=event_type,
            action_url=action_url,
            action_label=action_label,
            buttons=buttons,
            link_url=link_url,
            detail_url=detail_url,
            chat_id=chat_id,
            recipient_name="飞书群组",
            recipient_role="group",
            biz_key=biz_key,
            title=title,
            card=card,
        )

    def send_webhook(
        self,
        webhook_url: str,
        payload: dict[str, Any],
        *,
        scene: str = "",
        rule_id: str = "",
        event_type: str = "",
        action_url: str = "",
        action_label: str = "",
        buttons: Sequence[dict[str, Any]] | None = None,
        link_url: str = "",
        detail_url: str = "",
        title: str = "",
        biz_key: str = "",
    ) -> dict[str, Any]:
        card = payload.get("card") if isinstance(payload.get("card"), dict) else payload
        return self.send(
            channel="notify",
            sub_type="webhook",
            scene=scene,
            rule_id=rule_id,
            event_type=event_type,
            action_url=action_url,
            action_label=action_label,
            buttons=buttons,
            link_url=link_url,
            detail_url=detail_url,
            webhook_url=webhook_url,
            recipient_name="飞书群组机器人",
            recipient_role="group",
            biz_key=biz_key,
            title=title,
            card=card,
        )

    def patch_card(self, message_id: str, card: dict[str, Any], *, scene: str = "") -> dict[str, Any]:
        ctx = current_heroclaw_context()
        return self._request(
            "POST",
            "/api/v1/notify/card/patch",
            {
                "system_id": self.system_id,
                "system_name": self.system_name,
                "scene": str(scene or ctx.get("scene") or "更新交互卡片状态"),
                "biz_key": str(ctx.get("biz_key") or "").strip(),
                "message_id": str(message_id or "").strip(),
                "card": card,
            },
        )

    def dispatch_todo(
        self,
        *,
        action: str = "create",
        existing_task_guid: str = "",
        task_guid: str = "",
        summary: str = "",
        description: str = "",
        assignee_open_ids: Sequence[str] = (),
        follower_open_ids: Sequence[str] = (),
        due_at: Any = None,
        is_all_day: bool = False,
        origin_name: str = "",
        origin_url: str = "",
        origin_title: str = "前往处理",
        action_url: str = "",
        action_label: str = "",
        event_type: str = "",
        dedup_key: str = "",
        mode: int = 2,
        reminder_minutes: int | None = None,
        scene: str = "",
        rule_id: str = "",
        recipient_name: str = "",
        recipient_role: str = "",
        region: str = "",
        store_code: str = "",
        store_name: str = "",
        biz_key: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        ctx = current_heroclaw_context()
        if action == "complete":
            return self._request(
                "POST",
                "/api/v1/notify/todo/complete",
                {
                    "system_id": self.system_id,
                    "system_name": self.system_name,
                    "scene": str(scene or ctx.get("scene") or "待办自动闭环"),
                    "task_guid": str(task_guid or existing_task_guid or "").strip(),
                    "biz_key": str(biz_key or dedup_key or ctx.get("biz_key") or "").strip(),
                    "dry_run": bool(dry_run),
                },
            )
        due_val = due_at.isoformat() if hasattr(due_at, "isoformat") else (str(due_at) if due_at is not None else "")
        first_oid = next((str(x).strip() for x in assignee_open_ids if str(x).strip()), "")
        eff_action_url = str(action_url or origin_url or "").strip()
        eff_action_label = str(action_label or "").strip()
        if not eff_action_label and origin_title and (origin_title != "前往处理" or eff_action_url):
            eff_action_label = str(origin_title).strip()
        return self.send(
            channel="todo",
            sub_type=f"todo_{action}",
            scene=scene or origin_name or self.system_name,
            rule_id=rule_id,
            event_type=event_type,
            action_url=eff_action_url,
            action_label=eff_action_label,
            open_id=first_oid,
            recipient_name=recipient_name,
            recipient_role=recipient_role,
            region=region,
            store_code=store_code,
            store_name=store_name,
            biz_key=biz_key or dedup_key,
            title=summary,
            text=description,
            todo={
                "action": action,
                "existing_task_guid": str(existing_task_guid or "").strip(),
                "task_guid": str(task_guid or "").strip(),
                "summary": summary,
                "description": description,
                "assignee_open_ids": [str(x).strip() for x in assignee_open_ids if str(x).strip()],
                "follower_open_ids": [str(x).strip() for x in follower_open_ids if str(x).strip()],
                "due_at": due_val,
                "is_all_day": bool(is_all_day),
                "origin_name": origin_name or self.system_name,
                "origin_url": eff_action_url,
                "origin_title": eff_action_label or origin_title,
                "action_url": eff_action_url,
                "action_label": eff_action_label,
                "event_type": event_type,
                "system": self.system_id,
                "dedup_key": dedup_key,
                "mode": int(mode),
                "reminder_minutes": reminder_minutes,
            },
            dry_run=dry_run,
        )

    def resolve_phones(self, phones: Sequence[str]) -> dict[str, str]:
        clean = []
        seen = set()
        for p in phones:
            d = normalize_mobile(p)
            if len(d) == 11 and d.startswith("1") and d not in seen:
                seen.add(d)
                clean.append(d)
        if not clean:
            return {}
        resp = self._request(
            "POST",
            "/api/v1/notify/resolve-phones",
            {"system_id": self.system_id, "phones": clean},
        )
        mapping = resp.get("resolved")
        return {str(k): str(v) for k, v in mapping.items() if k and v} if isinstance(mapping, dict) else {}

    def sync_config(
        self,
        rules: list[dict[str, Any]],
        *,
        manage_path: str = "/notifications",
        actor: str = "",
        change_summary: str = "",
        audit_entry: dict[str, Any] | None = None,
    ) -> bool:
        """将当前业务系统的通知规则快照与变更记录同步至 HeroClaw 中心化配置接口 `/api/v1/configs/<system_id>`。"""
        if not self.enabled:
            return False
        body: dict[str, Any] = {
            "system_id": self.system_id,
            "system_name": self.system_name,
            "manage_path": manage_path,
            "rules": rules,
        }
        if actor:
            body["actor"] = str(actor).strip()
        if change_summary:
            body["change_summary"] = str(change_summary).strip()
        if isinstance(audit_entry, dict):
            body["audit_entry"] = audit_entry
        try:
            self._request(
                "PUT",
                f"/api/v1/configs/{urllib.parse.quote(self.system_id)}",
                body,
                timeout=6.0,
            )
            return True
        except Exception:  # noqa: BLE001
            return False

    def sync_rules(
        self,
        rules: list[dict[str, Any]],
        *,
        manage_path: str = "/notifications",
        actor: str = "",
        change_summary: str = "",
        audit_entry: dict[str, Any] | None = None,
    ) -> bool:
        return self.sync_config(
            rules,
            manage_path=manage_path,
            actor=actor,
            change_summary=change_summary,
            audit_entry=audit_entry,
        )

    def fetch_config(self) -> dict[str, Any]:
        """从 HeroClaw 控制台拉取本系统中心化登记的通知规则配置。"""
        if not self.enabled:
            return {"ok": False, "rules": []}
        try:
            return self._request("GET", f"/api/v1/configs/{urllib.parse.quote(self.system_id)}", timeout=5.0)
        except Exception:  # noqa: BLE001
            return {"ok": False, "rules": []}

    def fetch_rule_audit(self, *, limit: int = 20) -> list[dict[str, Any]]:
        if not self.enabled:
            return []
        try:
            q = urllib.parse.urlencode({"system": self.system_id, "limit": int(limit)})
            resp = self._request("GET", f"/api/v1/audit?{q}", timeout=5.0)
            items = resp.get("audit")
            return items if isinstance(items, list) else []
        except Exception:  # noqa: BLE001
            return []

    def record_audit(
        self,
        *,
        actor: str,
        action: str,
        rule_id: str = "",
        rule_name: str = "",
        summary: str = "",
    ) -> bool:
        if not self.enabled:
            return False
        try:
            self._request(
                "POST",
                "/api/v1/audit",
                {
                    "system_id": self.system_id,
                    "system_name": self.system_name,
                    "actor": str(actor or "管理员").strip(),
                    "action": str(action or "update").strip(),
                    "rule_id": str(rule_id or "").strip(),
                    "rule_name": str(rule_name or "").strip(),
                    "summary": str(summary or "").strip()[:300],
                },
                timeout=5.0,
            )
            return True
        except Exception:  # noqa: BLE001
            return False

    def fetch_recent_logs(self, *, limit: int = 15) -> dict[str, Any]:
        if not self.enabled:
            return {"logs": [], "summary": {}}
        try:
            q = urllib.parse.urlencode({"system": self.system_id, "limit": int(limit)})
            return self._request("GET", f"/api/v1/logs?{q}", timeout=5.0)
        except Exception:  # noqa: BLE001
            return {"logs": [], "summary": {}}

    def fetch_recipients_directory(self) -> list[dict[str, str]]:
        """从 HeroClaw 控制台拉取全系统去重人员目录（仅姓名/open_id/角色/区域/门店，不含手机号）。"""
        if not self.enabled:
            return []
        try:
            resp = self._request("GET", "/api/v1/recipients/directory", timeout=5.0)
            items = resp.get("directory")
            return items if isinstance(items, list) else []
        except Exception:  # noqa: BLE001
            return []


_PHONE_LIKE_RE = re.compile(r"^(?:\+?86)?1[3-9]\d{9}$")
_MASKED_PHONE_RE = re.compile(r"^1[3-9]\d\*{4}\d{4}$")
_GENERIC_NAMES = frozenset({"", "指定接收人", "原待办接收人", "测试接收人", "控制台测试接收人", "指定人员", "外部测试账号"})


def _read_local_contacts_directory() -> tuple[list[dict[str, str]], dict[str, str], dict[str, str]]:
    """优雅读取本地 MHERO_CONTACTS_EXPORT_PATH（store_directory.json），返回 (选项列表, phone->name, open_id->name)。"""
    candidates: list[Path] = []
    env_p = (os.getenv("MHERO_CONTACTS_EXPORT_PATH") or "").strip()
    if env_p:
        candidates.append(Path(env_p))
    candidates.append(Path("/home/ubuntu/m-hero-run/data/contacts/store_directory.json"))
    target = next((p for p in candidates if p.is_file()), None)
    if target is None:
        return [], {}, {}
    try:
        doc = json.loads(target.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return [], {}, {}
    options: list[dict[str, str]] = []
    phone_to_name: dict[str, str] = {}
    oid_to_name: dict[str, str] = {}
    seen_oid: set[str] = set()

    def _add(name: str, oid: str, phone: str, role_label: str, region: str = "", store_name: str = "") -> None:
        nm = str(name or "").strip()
        o = str(oid or "").strip()
        ph = normalize_mobile(phone)
        if not nm or _PHONE_LIKE_RE.match(nm):
            return
        if ph and len(ph) == 11:
            phone_to_name.setdefault(ph, nm)
        if o:
            oid_to_name.setdefault(o, nm)
            if o not in seen_oid:
                seen_oid.add(o)
                options.append(
                    {
                        "name": nm,
                        "open_id": o,
                        "role_label": role_label,
                        "region": str(region or "").strip(),
                        "store_name": str(store_name or "").strip(),
                    }
                )

    for sp in doc.get("supervisors") or []:
        if not isinstance(sp, dict):
            continue
        regs = sp.get("regions") or []
        reg_str = "、".join(str(r) for r in regs if r) if isinstance(regs, list) else str(regs or "")
        _add(sp.get("name", ""), sp.get("open_id", ""), sp.get("phone", ""), "区域服务督导", region=reg_str)

    for st in doc.get("stores") or []:
        if not isinstance(st, dict) or st.get("status") == "retired":
            continue
        s_name = str(st.get("name") or "").strip()
        s_reg = str(st.get("region") or "").strip()
        sup = st.get("supervisor")
        if isinstance(sup, dict):
            _add(sup.get("name", ""), sup.get("open_id", ""), sup.get("phone", ""), "区域服务督导", region=s_reg)
        for mgr in st.get("service_managers") or []:
            if isinstance(mgr, dict):
                _add(mgr.get("name", ""), mgr.get("open_id", ""), mgr.get("phone", ""), "门店售后负责人", region=s_reg, store_name=s_name)

    return options, phone_to_name, oid_to_name


def load_staff_directory_options(
    system_id: str = "",
    *,
    heroclaw_client: HeroClawClient | None = None,
) -> list[dict[str, str]]:
    """拉取全系统去重人员目录（HeroClaw 优先，本地 store_directory.json 兜底），不含任何明文手机号。"""
    hc = heroclaw_client or (HeroClawClient(system_id or "heroclaw") if is_heroclaw_enabled() else None)
    remote = hc.fetch_recipients_directory() if (hc is not None and hc.enabled) else []
    local_opts, _, _ = _read_local_contacts_directory()
    merged: list[dict[str, str]] = []
    seen: set[str] = set()
    for src in (remote, local_opts):
        for item in src:
            if not isinstance(item, dict):
                continue
            oid = str(item.get("open_id") or "").strip()
            nm = str(item.get("name") or "").strip()
            if not oid or not nm or oid in seen:
                continue
            seen.add(oid)
            merged.append(
                {
                    "name": nm,
                    "open_id": oid,
                    "role_label": str(item.get("role_label") or "").strip(),
                    "region": str(item.get("region") or "").strip(),
                    "store_name": str(item.get("store_name") or "").strip(),
                }
            )
    merged.sort(key=lambda x: (0 if "管理员" in x["role_label"] or "全国" in x["role_label"] else (1 if "督导" in x["role_label"] else 2), x["name"]))
    return merged


def resolve_display_name(
    raw_name: Any,
    *,
    open_id: str = "",
    phone: str = "",
    staff_directory: Sequence[dict[str, Any]] | None = None,
) -> str:
    """将手机号/尾号/占位称呼安全解析为真实用户姓名；若已是姓名则原样返回。"""
    s = str(raw_name or "").strip()
    oid = str(open_id or "").strip()
    ph = normalize_mobile(phone or (s if _PHONE_LIKE_RE.match(s) else ""))

    is_needs_resolve = (
        s in _GENERIC_NAMES
        or bool(_PHONE_LIKE_RE.match(s))
        or bool(_MASKED_PHONE_RE.match(s))
        or s.startswith("尾号")
    )
    if not is_needs_resolve:
        return s

    if staff_directory:
        if oid:
            for item in staff_directory:
                if str(item.get("open_id") or "").strip() == oid and item.get("name"):
                    return str(item["name"]).strip()
    _, phone_map, oid_map = _read_local_contacts_directory()
    if oid and oid in oid_map:
        return oid_map[oid]
    if ph and ph in phone_map:
        return phone_map[ph]
    if s and not _PHONE_LIKE_RE.match(s) and not _MASKED_PHONE_RE.match(s) and not s.startswith("尾号"):
        return s
    return "指定人员"


def dispatch_rule_to_recipients(
    store: NotifyConfigStore,
    rule: dict[str, Any],
    *,
    context: dict[str, Any],
    recipients: Sequence[dict[str, Any]],
    client: HeroClawClient | None = None,
    fallback_send_notify: Callable[[dict[str, Any], str, str, dict[str, Any] | None], Any] | None = None,
    todo_client: Any | None = None,
    origin_url: str = "",
    action_url: str = "",
    action_label: str = "",
    event_type: str = "",
    biz_key: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """按一条已配置的通知规则（模板、接收角色、额外指定人员、发送方式 notify/todo/both）统一执行投递。"""
    if is_removed_group_assign_rule(rule, system_id=store.system_id):
        return {
            "ok": True,
            "rule_id": str(rule.get("id") or ""),
            "delivery_mode": str(rule.get("delivery_mode") or "notify"),
            "targets": 0,
            "notify_sent": 0,
            "todo_sent": 0,
            "errors": [],
        }

    hc = client or HeroClawClient(store.system_id)
    spec = store.spec()
    delivery_mode = str(rule.get("delivery_mode") or "notify")
    do_notify = delivery_mode in ("notify", "both")
    do_todo = delivery_mode in ("todo", "both")
    allowed_roles = set(rule.get("recipient_roles") or [])

    eff_event_type = str(event_type or rule.get("trigger_type") or "").strip()
    eff_url, eff_label = resolve_action_link(
        store.system_id,
        eff_event_type,
        action_url=action_url or origin_url,
        action_label=action_label,
        rule_id=str(rule.get("id") or ""),
        scene=str(rule.get("name") or ""),
    )

    title = render_template_text(rule.get("title_template", ""), context, system_id=store.system_id)
    body = render_template_text(rule.get("body_template", ""), context, system_id=store.system_id)
    body_with_link = ensure_text_action_link(body, eff_url, eff_label)
    todo_summary = render_template_text(rule.get("todo_summary_template", ""), context, system_id=store.system_id)
    card_obj = (
        build_simple_feishu_card(
            title,
            body,
            footer=f"{spec['name']} · HeroClaw",
            action_url=eff_url,
            action_label=eff_label,
        )
        if rule.get("msg_format") == "card"
        else None
    )

    # 汇总目标接收人（按规则勾选角色过滤 + 规则额外指定手机号接收人）
    targets: list[dict[str, str]] = []
    seen_keys: set[str] = set()
    for r in recipients:
        role = str(r.get("role") or "").strip()
        if role == "manager":
            role = "store"
        if allowed_roles and role and role not in allowed_roles:
            continue
        oid = str(r.get("open_id") or "").strip()
        phone = normalize_mobile(r.get("phone") or "")
        chat_id = str(r.get("chat_id") or "").strip()
        webhook_url = str(r.get("webhook_url") or "").strip()
        key = oid or phone or chat_id or webhook_url
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        targets.append(
            {
                "name": str(r.get("name") or "").strip(),
                "role": role or "store",
                "open_id": oid,
                "phone": phone,
                "chat_id": chat_id,
                "webhook_url": webhook_url,
            }
        )

    for custom in rule.get("custom_recipients") or []:
        if not isinstance(custom, dict):
            continue
        oid = str(custom.get("open_id") or "").strip()
        ph = normalize_mobile(custom.get("phone") or "")
        key = oid or ph
        if key and key not in seen_keys:
            seen_keys.add(key)
            nm = resolve_display_name(custom.get("name") or "", open_id=oid, phone=ph)
            targets.append(
                {
                    "name": nm,
                    "role": "national",
                    "open_id": oid,
                    "phone": ph,
                    "chat_id": "",
                    "webhook_url": "",
                }
            )

    grp_target = str(rule.get("group_target") or "").strip()
    if "group" in allowed_roles and grp_target and grp_target not in seen_keys:
        seen_keys.add(grp_target)
        is_hook = grp_target.startswith("http://") or grp_target.startswith("https://")
        targets.append(
            {
                "name": "目标飞书群组",
                "role": "group",
                "open_id": "",
                "phone": "",
                "chat_id": "" if is_hook else grp_target,
                "webhook_url": grp_target if is_hook else "",
            }
        )

    today_str = datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")
    due_at = f"{today_str} {rule.get('todo_due_time') or '18:00'}:00"
    region_val = str(context.get("区域") or context.get("region") or "")
    store_code_val = str(context.get("门店编码") or context.get("store_code") or "")
    store_name_val = str(context.get("门店名称") or context.get("store_name") or context.get("store") or "")

    notify_sent = 0
    todo_sent = 0
    errors: list[str] = []

    for tgt in targets:
        is_group = bool(tgt["chat_id"] or tgt["webhook_url"] or tgt["role"] == "group")
        if hc.enabled:
            try:
                effective_channel = "notify" if is_group else delivery_mode
                sub_t = (
                    "webhook"
                    if tgt["webhook_url"]
                    else ("chat_card" if card_obj else "chat_text")
                    if tgt["chat_id"]
                    else ("interactive" if card_obj else "text")
                )
                todo_payload = None
                if do_todo and not is_group:
                    todo_payload = {
                        "action": "upsert",
                        "summary": todo_summary,
                        "description": body_with_link,
                        "due_at": due_at,
                        "origin_name": spec["name"],
                        "origin_url": eff_url,
                        "origin_title": eff_label,
                        "action_url": eff_url,
                        "action_label": eff_label,
                        "event_type": eff_event_type,
                        "system": store.system_id,
                        "dedup_key": f"{rule['id']}:{biz_key or today_str}:{tgt['open_id'] or tgt['phone']}",
                    }
                res = hc.send(
                    channel=effective_channel,
                    sub_type=sub_t,
                    scene=rule["name"],
                    rule_id=rule["id"],
                    event_type=eff_event_type,
                    action_url=eff_url,
                    action_label=eff_label,
                    open_id=tgt["open_id"],
                    phone=tgt["phone"],
                    chat_id=tgt["chat_id"],
                    webhook_url=tgt["webhook_url"],
                    recipient_name=tgt["name"],
                    recipient_role=tgt["role"],
                    region=region_val,
                    store_code=store_code_val,
                    store_name=store_name_val,
                    biz_key=biz_key,
                    title=title,
                    text=body_with_link if card_obj is None else body,
                    card=card_obj,
                    todo=todo_payload,
                    dry_run=dry_run,
                )
                if res.get("notify_ok"):
                    notify_sent += 1
                if res.get("todo_ok"):
                    todo_sent += 1
                if not res.get("ok") and res.get("error"):
                    errors.append(str(res["error"]))
                continue
            except Exception as exc:  # noqa: BLE001
                if fallback_send_notify is None and todo_client is None:
                    errors.append(str(exc))
                    continue

        # 离线单测或未启用 HeroClaw URL 时的本地回退
        if dry_run:
            if do_notify:
                notify_sent += 1
            if do_todo and not is_group:
                todo_sent += 1
            continue
        if do_notify and fallback_send_notify is not None:
            try:
                fallback_send_notify(tgt, title, body_with_link if card_obj is None else body, card_obj)
                notify_sent += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))
        if do_todo and not is_group and todo_client is not None and tgt["open_id"]:
            try:
                tr = todo_client.upsert_todo(
                    "",
                    summary=todo_summary,
                    assignee_open_ids=[tgt["open_id"]],
                    description=body_with_link,
                    due_at=due_at,
                    origin_name=spec["name"],
                    origin_url=eff_url,
                    origin_title=eff_label,
                    system=store.system_id,
                    dedup_key=f"{rule['id']}:{biz_key or today_str}:{tgt['open_id']}",
                )
                if getattr(tr, "ok", False):
                    todo_sent += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))

    return {
        "ok": not errors,
        "rule_id": rule["id"],
        "delivery_mode": delivery_mode,
        "targets": len(targets),
        "notify_sent": notify_sent,
        "todo_sent": todo_sent,
        "errors": errors,
    }

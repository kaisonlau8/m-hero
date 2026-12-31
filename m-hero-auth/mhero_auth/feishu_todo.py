"""飞书任务（Task v2）轻量共享客户端（仅依赖 Python 标准库）。

面向猛士全系提醒服务（m-hero-contacts / NSS_Questionnaire_Reminder /
m-hero-vip-custom-alert / accident-vehicle-reminder 等）提供统一的飞书 Todo 创建、
幂等更新（upsert）与自动闭环完成（complete）能力。

设计约束：
- 零第三方依赖（仅用 urllib / json / uuid / threading 等标准库），确保 dfms 所有 venv 可直接导入。
- 严格非阻塞降级：任何网络、HTTP 或飞书权限错误（如 99991672 缺少 task:task:write）
  均捕获并封装为 ``FeishuTodoResult(ok=False, ...)``，绝不向上抛出异常影响 IM 提醒主流程。
- 线程安全 token 缓存与过期自动刷新重试；``99991672`` 缺权告警按 ``(base_url, app_id)`` 去重仅打印一次。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Sequence

logger = logging.getLogger(__name__)

BEIJING_TZ = timezone(timedelta(hours=8))
DEFAULT_BASE_URL = "https://open.feishu.cn/open-apis"

_TOKEN_EXPIRED_CODES = frozenset({99991661, 99991663, 99991664})
_PERMISSION_DENIED_CODE = 99991672
_NOT_FOUND_CODES = frozenset({1470404})
_DISABLED_ENV_VALUES = frozenset({"0", "false", "off", "no"})
_TRUE_STR_VALUES = frozenset({"1", "true", "on", "yes", "y", "t"})
_FALSE_STR_VALUES = frozenset({"0", "false", "off", "no", "n", "f", ""})
_STORE_ROLES = frozenset({"store", "service_manager", "manager"})
_SUPERVISOR_ROLES = frozenset({"supervisor", "admin", "national"})

_SCOPE_TOKEN_RE = re.compile(r"\b[a-z][a-z0-9_-]*:[a-z0-9_.-]+(?::[a-z0-9_.-]+)?\b")
_CN_DATE_RE = re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})日(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?$")

_TOKEN_LOCK = threading.Lock()
_TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}

_WARN_LOCK = threading.Lock()
_PERMISSION_WARNED: set[tuple[str, str]] = set()


@dataclass
class FeishuTodoResult:
    """飞书 Todo 操作统一返回对象（调用方无需 try/except）。"""

    ok: bool
    task_guid: str = ""
    url: str = ""
    action: str = ""  # created|updated|completed|dry_run|disabled|skipped|permission_denied|error
    permission_missing: bool = False
    missing_scopes: list[str] = field(default_factory=list)
    error: str = ""


def clear_token_cache() -> None:
    """清空进程内 tenant_access_token 缓存（测试辅助）。"""
    with _TOKEN_LOCK:
        _TOKEN_CACHE.clear()


def clear_permission_warning_cache() -> None:
    """清空 99991672 缺权日志限频记录（测试辅助）。"""
    with _WARN_LOCK:
        _PERMISSION_WARNED.clear()


def _todo_enabled_from_env() -> bool:
    raw = (os.getenv("FEISHU_TODO_ENABLED") or "1").strip().lower()
    return raw not in _DISABLED_ENV_VALUES


def parse_due_ms(value: Any) -> str | None:
    """将日期/时间/时间戳统一解析为飞书 Task v2 所需的 UTC 毫秒时间戳字符串。

    支持：
    - ``None`` / ``""`` -> ``None``
    - ``datetime``（无时区默认按北京时间 +08:00 处理）
    - ``date``（默认当天 18:00:00 +08:00）
    - ``"YYYY-MM-DD"`` / ``"YYYY/MM/DD"``（默认当天 18:00:00 +08:00）
    - ``"YYYY-MM-DD HH:MM[:SS]"`` / ISO-8601 字符串（无时区默认 +08:00）
    - 秒级时间戳（``< 10**11``）或毫秒级时间戳
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if value <= 0:
            return None
        ms = int(value * 1000) if value < 10**11 else int(value)
        return str(ms)
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=BEIJING_TZ)
        return str(int(dt.timestamp() * 1000))
    if isinstance(value, date):
        dt = datetime(value.year, value.month, value.day, 18, 0, 0, tzinfo=BEIJING_TZ)
        return str(int(dt.timestamp() * 1000))

    raw = str(value).strip()
    if not raw:
        return None

    # 纯数字字符串（秒或毫秒）
    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        num = float(raw)
        if num <= 0:
            return None
        ms = int(num * 1000) if num < 10**11 else int(num)
        return str(ms)

    # 中文日期如 2026年12月28日 [18:00]
    m_cn = _CN_DATE_RE.match(raw)
    if m_cn:
        y, mo, d = int(m_cn.group(1)), int(m_cn.group(2)), int(m_cn.group(3))
        hh = int(m_cn.group(4)) if m_cn.group(4) is not None else 18
        mm = int(m_cn.group(5)) if m_cn.group(5) is not None else 0
        ss = int(m_cn.group(6)) if m_cn.group(6) is not None else 0
        try:
            dt = datetime(y, mo, d, hh, mm, ss, tzinfo=BEIJING_TZ)
            return str(int(dt.timestamp() * 1000))
        except ValueError:
            return None

    norm = raw.replace("/", "-")
    # 纯日期 YYYY-MM-DD（或单月/单日 YYYY-M-D）-> 当天 18:00 CST
    m_date = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", norm)
    if m_date:
        try:
            dt = datetime(
                int(m_date.group(1)),
                int(m_date.group(2)),
                int(m_date.group(3)),
                18,
                0,
                0,
                tzinfo=BEIJING_TZ,
            )
            return str(int(dt.timestamp() * 1000))
        except ValueError:
            return None

    # ISO-8601 / 常规日期时间字符串
    iso_try = norm[:-1] + "+00:00" if norm.endswith(("Z", "z")) else norm
    # 兼容 YYYY-M-D HH:MM[:SS]
    m_dt = re.fullmatch(
        r"(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?",
        iso_try,
    )
    if m_dt:
        try:
            dt = datetime(
                int(m_dt.group(1)),
                int(m_dt.group(2)),
                int(m_dt.group(3)),
                int(m_dt.group(4)),
                int(m_dt.group(5)),
                int(m_dt.group(6) or 0),
                tzinfo=BEIJING_TZ,
            )
            return str(int(dt.timestamp() * 1000))
        except ValueError:
            return None

    try:
        dt = datetime.fromisoformat(iso_try)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BEIJING_TZ)
    return str(int(dt.timestamp() * 1000))


def _dedupe_ids(ids: Sequence[str] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in ids or ():
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def make_client_token(
    system: str,
    dedup_key: str,
    assignee_ids: Sequence[str] = (),
) -> str:
    """生成飞书 Task v2 幂等 ``client_token``（确定性 36 位 UUIDv5）。"""
    clean_sys = str(system or "mhero").strip()
    clean_key = str(dedup_key or "").strip()
    clean_ids = sorted(_dedupe_ids(assignee_ids))
    seed = f"https://mhero.internal/feishu-todo/{clean_sys}/{clean_key}?assignees={','.join(clean_ids)}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, seed))


def _extract_missing_scopes(payload: dict[str, Any]) -> list[str]:
    scopes: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        s = val.strip()
        if s and s not in seen:
            seen.add(s)
            scopes.append(s)

    err_obj = payload.get("error")
    if isinstance(err_obj, dict):
        violations = err_obj.get("permission_violations")
        if isinstance(violations, list):
            for v in violations:
                if isinstance(v, dict) and v.get("subject"):
                    _add(str(v["subject"]))
                elif isinstance(v, str):
                    _add(v)

    msg = str(payload.get("msg") or "")
    for bracket in re.findall(r"\[([^\]]+)\]", msg):
        for part in bracket.split(","):
            if ":" in part:
                _add(part.strip().strip("'\""))
    for tok in _SCOPE_TOKEN_RE.findall(msg):
        if tok.startswith(("task:", "im:", "contact:", "bitable:")):
            _add(tok)
    return scopes


def _is_not_found_response(http_status: int, code: int | None, msg: str) -> bool:
    if http_status == 404:
        return True
    if code in _NOT_FOUND_CODES:
        return True
    low = (msg or "").lower()
    return "not found" in low or "task not exist" in low or "has been deleted" in low


def _is_already_completed(msg: str) -> bool:
    low = (msg or "").lower()
    return "already completed" in low or "has been completed" in low


def _truncate_utf8(text: str, max_chars: int = 3000) -> str:
    s = (text or "").strip()
    if len(s) <= max_chars:
        return s
    return s[: max_chars - 1] + "…"


class _ApiCallError(Exception):
    def __init__(
        self,
        *,
        http_status: int,
        code: int | None,
        msg: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(msg)
        self.http_status = http_status
        self.code = code
        self.msg = msg
        self.payload = payload or {}


class FeishuTodoClient:
    """飞书任务 Task v2 线程安全客户端。"""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        enabled: bool | None = None,
        dry_run: bool = False,
        timeout: float = 15.0,
        base_url: str = DEFAULT_BASE_URL,
        system: str = "",
    ) -> None:
        self.app_id = str(app_id or "").strip()
        self.app_secret = str(app_secret or "").strip()
        self.enabled = _todo_enabled_from_env() if enabled is None else bool(enabled)
        self.dry_run = bool(dry_run)
        self.timeout = float(timeout)
        self.base_url = str(base_url or DEFAULT_BASE_URL).rstrip("/")
        self.system = str(system or "").strip()

    def _effective_system_id(self, system: str = "", origin_name: str = "") -> str:
        from .heroclaw import current_heroclaw_context, normalize_system_id

        ctx = current_heroclaw_context()
        return normalize_system_id(
            system or self.system or ctx.get("system_id") or ctx.get("system") or "",
            origin_name,
        )

    def _raw_http_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}" if path.startswith("/") else f"{self.base_url}/{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req_headers = {"Accept": "application/json"}
        if data is not None:
            req_headers["Content-Type"] = "application/json; charset=utf-8"
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 500) or 500)
            try:
                raw = exc.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                raw = str(exc)
        try:
            parsed = json.loads(raw) if raw.strip() else {}
            if not isinstance(parsed, dict):
                parsed = {"raw": parsed}
        except ValueError:
            parsed = {"msg": raw[:500]}
        return status, parsed

    def _get_tenant_token(self, *, force_refresh: bool = False) -> str:
        cache_key = (self.base_url, self.app_id)
        now = time.monotonic()
        if not force_refresh:
            with _TOKEN_LOCK:
                cached = _TOKEN_CACHE.get(cache_key)
                if cached and cached[1] > now:
                    return cached[0]

        status, data = self._raw_http_json(
            "POST",
            "/auth/v3/tenant_access_token/internal",
            body={"app_id": self.app_id, "app_secret": self.app_secret},
        )
        code = data.get("code")
        token = str(data.get("tenant_access_token") or "").strip()
        if status >= 400 or code != 0 or not token:
            raise _ApiCallError(
                http_status=status,
                code=int(code) if isinstance(code, int) else None,
                msg=str(data.get("msg") or f"HTTP {status} 获取 tenant_access_token 失败"),
                payload=data,
            )
        expire = int(data.get("expire") or 7200)
        ttl = max(30, expire - 120)
        with _TOKEN_LOCK:
            _TOKEN_CACHE[cache_key] = (token, time.monotonic() + ttl)
        return token

    def _invalidate_token(self) -> None:
        cache_key = (self.base_url, self.app_id)
        with _TOKEN_LOCK:
            _TOKEN_CACHE.pop(cache_key, None)

    def _request_api(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        for attempt in range(2):
            token = self._get_tenant_token(force_refresh=(attempt == 1))
            status, data = self._raw_http_json(
                method,
                path,
                body=body,
                headers={"Authorization": f"Bearer {token}"},
            )
            raw_code = data.get("code")
            code = int(raw_code) if isinstance(raw_code, int) else None
            if status == 200 and code == 0:
                return data
            if attempt == 0 and (status == 401 or code in _TOKEN_EXPIRED_CODES):
                self._invalidate_token()
                continue
            msg = str(data.get("msg") or f"HTTP {status} Feishu Task API error")
            raise _ApiCallError(http_status=status, code=code, msg=msg, payload=data)
        raise _ApiCallError(http_status=500, code=None, msg="Feishu Task API retry exhausted")

    def _log_permission_denied_once(self, scopes: list[str], msg: str) -> None:
        key = (self.base_url, self.app_id)
        should_log = False
        with _WARN_LOCK:
            if key not in _PERMISSION_WARNED:
                _PERMISSION_WARNED.add(key)
                should_log = True
        if should_log:
            tail = self.app_id[-4:] if len(self.app_id) >= 4 else "***"
            scope_str = ", ".join(scopes) if scopes else "task:task:read, task:task:write"
            logger.warning(
                "Feishu Todo disabled/degraded for app ...%s: missing tenant scopes [%s] (%s)",
                tail,
                scope_str,
                msg[:240],
            )

    def _error_result(self, exc: Exception, *, task_guid: str = "") -> FeishuTodoResult:
        if isinstance(exc, _ApiCallError):
            if exc.code == _PERMISSION_DENIED_CODE:
                scopes = _extract_missing_scopes(exc.payload)
                self._log_permission_denied_once(scopes, exc.msg)
                return FeishuTodoResult(
                    ok=False,
                    task_guid=task_guid,
                    action="permission_denied",
                    permission_missing=True,
                    missing_scopes=scopes,
                    error=exc.msg,
                )
            return FeishuTodoResult(
                ok=False,
                task_guid=task_guid,
                action="error",
                error=f"[{exc.code if exc.code is not None else exc.http_status}] {exc.msg}",
            )
        return FeishuTodoResult(
            ok=False,
            task_guid=task_guid,
            action="error",
            error=str(exc),
        )

    def _use_heroclaw(self) -> bool:
        if self.base_url != DEFAULT_BASE_URL:
            return False
        from .heroclaw import is_heroclaw_enabled

        return is_heroclaw_enabled()

    def _heroclaw_todo_result(self, raw: dict[str, Any], *, fallback_guid: str = "", default_action: str = "created") -> FeishuTodoResult:
        td = raw.get("todo_result") if isinstance(raw.get("todo_result"), dict) else raw
        ok = bool(td.get("ok", raw.get("todo_ok", raw.get("ok", False))))
        return FeishuTodoResult(
            ok=ok,
            task_guid=str(td.get("task_guid") or raw.get("task_guid") or fallback_guid or ""),
            url=str(td.get("url") or raw.get("url") or ""),
            action=str(td.get("action") or (default_action if ok else "error")),
            permission_missing=bool(td.get("permission_missing", False)),
            missing_scopes=list(td.get("missing_scopes") or []),
            error=str(td.get("error") or raw.get("error") or ""),
        )

    def _resolve_todo_link(
        self,
        *,
        origin_name: str = "",
        origin_url: str = "",
        origin_title: str = "前往处理",
        action_url: str = "",
        action_label: str = "",
        system: str = "",
        event_type: str = "",
    ) -> tuple[str, str, str]:
        """解析待办的 (origin_name, origin_url, origin_title)，并在缺失显式链接时按系统自动补齐默认直达链接。"""
        explicit_url = str(action_url or origin_url or "").strip()
        clean_origin_name = str(origin_name or "").strip()
        sys_hint = str(system or self.system or clean_origin_name or "").strip()

        if explicit_url:
            if explicit_url.startswith("/"):
                from .heroclaw import public_base_url

                eff_url = f"{public_base_url()}{explicit_url}"
            else:
                eff_url = explicit_url
            eff_title = str(action_label or origin_title or "前往处理").strip() or "前往处理"
            return clean_origin_name or sys_hint, eff_url, eff_title

        if sys_hint or str(event_type or "").strip():
            from .heroclaw import get_system_spec, resolve_action_link

            eff_url, default_label = resolve_action_link(
                sys_hint or "heroclaw",
                str(event_type or "").strip(),
                action_label=str(action_label or "").strip(),
            )
            custom_ot = str(origin_title or "").strip()
            eff_title = str(action_label or "").strip() or (
                custom_ot if (custom_ot and custom_ot != "前往处理") else default_label
            )
            eff_name = clean_origin_name or get_system_spec(sys_hint or "heroclaw")["name"]
            return eff_name, eff_url, eff_title

        return clean_origin_name, "", str(action_label or origin_title or "前往处理").strip() or "前往处理"

    def create_todo(
        self,
        *,
        summary: str,
        assignee_open_ids: Sequence[str],
        description: str = "",
        due_at: Any = None,
        is_all_day: bool = False,
        origin_name: str = "",
        origin_url: str = "",
        origin_title: str = "前往处理",
        action_url: str = "",
        action_label: str = "",
        event_type: str = "",
        system: str = "",
        dedup_key: str = "",
        mode: int = 2,
        reminder_minutes: int | None = None,
        follower_open_ids: Sequence[str] = (),
    ) -> FeishuTodoResult:
        """创建一条飞书 Todo（Task v2）。绝不抛出未捕获异常。"""
        assignees = _dedupe_ids(assignee_open_ids)
        if not assignees:
            return FeishuTodoResult(ok=False, action="skipped", error="no valid assignee_open_ids")
        clean_summary = _truncate_utf8(summary, 3000)
        if not clean_summary:
            return FeishuTodoResult(ok=False, action="skipped", error="empty summary")
        if not self.enabled:
            return FeishuTodoResult(ok=False, action="disabled")
        if self.dry_run:
            return FeishuTodoResult(ok=True, action="dry_run")

        eff_origin_name, eff_origin_url, eff_origin_title = self._resolve_todo_link(
            origin_name=origin_name,
            origin_url=origin_url,
            origin_title=origin_title,
            action_url=action_url,
            action_label=action_label,
            system=system,
            event_type=event_type,
        )
        eff_desc = str(description or "")
        if eff_origin_url:
            from .heroclaw import ensure_text_action_link

            eff_desc = ensure_text_action_link(eff_desc, eff_origin_url, eff_origin_title)

        if self._use_heroclaw():
            try:
                from .heroclaw import HeroClawClient

                hc = HeroClawClient(self._effective_system_id(system, origin_name))
                resp = hc.dispatch_todo(
                    action="create",
                    summary=clean_summary,
                    description=_truncate_utf8(eff_desc, 3000),
                    assignee_open_ids=assignees,
                    follower_open_ids=follower_open_ids,
                    due_at=due_at,
                    is_all_day=is_all_day,
                    origin_name=eff_origin_name or origin_name,
                    origin_url=eff_origin_url,
                    origin_title=eff_origin_title,
                    action_url=eff_origin_url,
                    action_label=eff_origin_title,
                    event_type=event_type,
                    dedup_key=dedup_key,
                    mode=mode,
                    reminder_minutes=reminder_minutes,
                )
                return self._heroclaw_todo_result(resp, default_action="created")
            except Exception as exc:  # noqa: BLE001
                if not (self.app_id and self.app_secret) or self.app_id == "heroclaw-proxy":
                    return FeishuTodoResult(ok=False, action="error", error=str(exc))
        if not self.app_id or not self.app_secret or self.app_id == "heroclaw-proxy":
            return FeishuTodoResult(ok=False, action="disabled", error="missing app credentials")

        members: list[dict[str, str]] = [
            {"id": oid, "type": "user", "role": "assignee"} for oid in assignees[:50]
        ]
        assignee_set = set(assignees[:50])
        for fid in _dedupe_ids(follower_open_ids):
            if len(members) >= 50:
                break
            if fid not in assignee_set:
                members.append({"id": fid, "type": "user", "role": "follower"})

        payload: dict[str, Any] = {
            "summary": clean_summary,
            "members": members,
            "mode": int(mode),
        }
        clean_desc = _truncate_utf8(eff_desc, 3000)
        if clean_desc:
            payload["description"] = clean_desc

        due_ms = parse_due_ms(due_at)
        if due_ms:
            payload["due"] = {"timestamp": due_ms, "is_all_day": bool(is_all_day)}
            if reminder_minutes is not None:
                payload["reminders"] = [{"relative_fire_minute": int(reminder_minutes)}]

        clean_origin_name = (eff_origin_name or "").strip()
        clean_origin_url = (eff_origin_url or "").strip()
        if clean_origin_name or clean_origin_url:
            origin_obj: dict[str, Any] = {
                "platform_i18n_name": {"zh_cn": clean_origin_name or system or "猛士售后智能管理"},
            }
            if clean_origin_url:
                origin_obj["href"] = {
                    "title": eff_origin_title or "前往处理",
                    "url": clean_origin_url,
                }
            payload["origin"] = origin_obj

        if (dedup_key or "").strip():
            payload["client_token"] = make_client_token(
                system or clean_origin_name or "mhero",
                dedup_key,
                assignees,
            )

        try:
            resp = self._request_api("POST", "/task/v2/tasks?user_id_type=open_id", body=payload)
            task = (resp.get("data") or {}).get("task") or {}
            return FeishuTodoResult(
                ok=True,
                task_guid=str(task.get("guid") or ""),
                url=str(task.get("url") or ""),
                action="created",
            )
        except Exception as exc:  # noqa: BLE001
            return self._error_result(exc)

    def update_todo(
        self,
        task_guid: str,
        *,
        summary: str | None = None,
        description: str | None = None,
        due_at: Any = None,
        is_all_day: bool = False,
        completed_at: str | None = None,
    ) -> FeishuTodoResult:
        """更新飞书 Todo 内容、截止时间或完成状态。绝不抛出未捕获异常。"""
        guid = str(task_guid or "").strip()
        if not guid:
            return FeishuTodoResult(ok=False, action="skipped", error="empty task_guid")
        if not self.enabled:
            return FeishuTodoResult(ok=False, task_guid=guid, action="disabled")
        if self.dry_run:
            return FeishuTodoResult(ok=True, task_guid=guid, action="dry_run")
        if self._use_heroclaw():
            try:
                from .heroclaw import HeroClawClient

                hc = HeroClawClient(self._effective_system_id())
                if completed_at is not None and str(completed_at) != "0":
                    resp = hc.dispatch_todo(action="complete", task_guid=guid)
                    return self._heroclaw_todo_result(resp, fallback_guid=guid, default_action="completed")
                resp = hc.dispatch_todo(
                    action="update",
                    task_guid=guid,
                    existing_task_guid=guid,
                    summary=summary or "",
                    description=description or "",
                    due_at=due_at,
                    is_all_day=is_all_day,
                )
                return self._heroclaw_todo_result(resp, fallback_guid=guid, default_action="updated")
            except Exception as exc:  # noqa: BLE001
                if not (self.app_id and self.app_secret) or self.app_id == "heroclaw-proxy":
                    return FeishuTodoResult(ok=False, task_guid=guid, action="error", error=str(exc))
        if not self.app_id or not self.app_secret or self.app_id == "heroclaw-proxy":
            return FeishuTodoResult(ok=False, task_guid=guid, action="disabled", error="missing app credentials")

        task_patch: dict[str, Any] = {}
        update_fields: list[str] = []
        if summary is not None:
            clean_summary = _truncate_utf8(summary, 3000)
            if clean_summary:
                task_patch["summary"] = clean_summary
                update_fields.append("summary")
        if description is not None:
            task_patch["description"] = _truncate_utf8(description, 3000)
            update_fields.append("description")
        if due_at is not None:
            due_ms = parse_due_ms(due_at)
            if due_ms:
                task_patch["due"] = {"timestamp": due_ms, "is_all_day": bool(is_all_day)}
                update_fields.append("due")
        if completed_at is not None:
            task_patch["completed_at"] = str(completed_at)
            update_fields.append("completed_at")

        if not update_fields:
            return FeishuTodoResult(ok=True, task_guid=guid, action="skipped")

        encoded = urllib.parse.quote(guid, safe="")
        try:
            resp = self._request_api(
                "PATCH",
                f"/task/v2/tasks/{encoded}?user_id_type=open_id",
                body={"task": task_patch, "update_fields": update_fields},
            )
            task = (resp.get("data") or {}).get("task") or {}
            action = "completed" if (completed_at is not None and str(completed_at) != "0") else "updated"
            return FeishuTodoResult(
                ok=True,
                task_guid=str(task.get("guid") or guid),
                url=str(task.get("url") or ""),
                action=action,
            )
        except Exception as exc:  # noqa: BLE001
            return self._error_result(exc, task_guid=guid)

    def complete_todo(self, task_guid: str) -> FeishuTodoResult:
        """将已有飞书 Todo 标记为已完成；若已被删除或已完成则按成功静默处理。"""
        guid = str(task_guid or "").strip()
        if not guid:
            return FeishuTodoResult(ok=False, action="skipped", error="empty task_guid")
        if not self.enabled:
            return FeishuTodoResult(ok=False, task_guid=guid, action="disabled")
        if self.dry_run:
            return FeishuTodoResult(ok=True, task_guid=guid, action="dry_run")
        if self._use_heroclaw():
            try:
                from .heroclaw import HeroClawClient

                hc = HeroClawClient(self._effective_system_id())
                resp = hc.dispatch_todo(action="complete", task_guid=guid)
                return self._heroclaw_todo_result(resp, fallback_guid=guid, default_action="completed")
            except Exception as exc:  # noqa: BLE001
                if not (self.app_id and self.app_secret) or self.app_id == "heroclaw-proxy":
                    return FeishuTodoResult(ok=False, task_guid=guid, action="error", error=str(exc))
        if not self.app_id or not self.app_secret or self.app_id == "heroclaw-proxy":
            return FeishuTodoResult(ok=False, task_guid=guid, action="disabled", error="missing app credentials")

        now_ms = str(int(time.time() * 1000))
        encoded = urllib.parse.quote(guid, safe="")
        try:
            resp = self._request_api(
                "PATCH",
                f"/task/v2/tasks/{encoded}?user_id_type=open_id",
                body={"task": {"completed_at": now_ms}, "update_fields": ["completed_at"]},
            )
            task = (resp.get("data") or {}).get("task") or {}
            return FeishuTodoResult(
                ok=True,
                task_guid=str(task.get("guid") or guid),
                url=str(task.get("url") or ""),
                action="completed",
            )
        except _ApiCallError as exc:
            if exc.code == _PERMISSION_DENIED_CODE:
                return self._error_result(exc, task_guid=guid)
            if _is_not_found_response(exc.http_status, exc.code, exc.msg) or _is_already_completed(exc.msg):
                return FeishuTodoResult(ok=True, task_guid=guid, action="completed")
            return self._error_result(exc, task_guid=guid)
        except Exception as exc:  # noqa: BLE001
            return self._error_result(exc, task_guid=guid)

    def delete_todo(self, task_guid: str) -> FeishuTodoResult:
        """删除飞书 Todo（Task v2 `DELETE /task/v2/tasks/{task_guid}`）；若已不存在按幂等成功处理。"""
        guid = str(task_guid or "").strip()
        if not guid:
            return FeishuTodoResult(ok=False, action="skipped", error="empty task_guid")
        if not self.enabled:
            return FeishuTodoResult(ok=False, task_guid=guid, action="disabled")
        if self.dry_run:
            return FeishuTodoResult(ok=True, task_guid=guid, action="dry_run")
        if not self.app_id or not self.app_secret or self.app_id == "heroclaw-proxy":
            return FeishuTodoResult(ok=False, task_guid=guid, action="disabled", error="missing app credentials")

        encoded = urllib.parse.quote(guid, safe="")
        try:
            self._request_api("DELETE", f"/task/v2/tasks/{encoded}")
            return FeishuTodoResult(ok=True, task_guid=guid, action="deleted")
        except _ApiCallError as exc:
            if exc.code == _PERMISSION_DENIED_CODE:
                return self._error_result(exc, task_guid=guid)
            if _is_not_found_response(exc.http_status, exc.code, exc.msg):
                return FeishuTodoResult(ok=True, task_guid=guid, action="already_gone")
            return self._error_result(exc, task_guid=guid)
        except Exception as exc:  # noqa: BLE001
            return self._error_result(exc, task_guid=guid)

    def get_todo(self, task_guid: str) -> dict[str, Any] | None:
        """查询单条飞书 Todo 详情；失败/无权限/不存在时返回 ``None``。"""
        guid = str(task_guid or "").strip()
        if not guid or not self.enabled or self.dry_run or not self.app_id or not self.app_secret:
            return None
        encoded = urllib.parse.quote(guid, safe="")
        try:
            resp = self._request_api("GET", f"/task/v2/tasks/{encoded}?user_id_type=open_id")
            task = (resp.get("data") or {}).get("task")
            return task if isinstance(task, dict) else None
        except _ApiCallError as exc:
            if exc.code == _PERMISSION_DENIED_CODE:
                self._log_permission_denied_once(_extract_missing_scopes(exc.payload), exc.msg)
            return None
        except Exception:  # noqa: BLE001
            return None

    def upsert_todo(
        self,
        existing_task_guid: str = "",
        *,
        summary: str,
        assignee_open_ids: Sequence[str],
        description: str = "",
        due_at: Any = None,
        is_all_day: bool = False,
        origin_name: str = "",
        origin_url: str = "",
        origin_title: str = "前往处理",
        action_url: str = "",
        action_label: str = "",
        event_type: str = "",
        system: str = "",
        dedup_key: str = "",
        mode: int = 2,
        reminder_minutes: int | None = None,
        follower_open_ids: Sequence[str] = (),
    ) -> FeishuTodoResult:
        """若已有 ``existing_task_guid`` 则尝试更新；若原任务已删除/404 则自动重建，否则直接创建。"""
        assignees = _dedupe_ids(assignee_open_ids)
        if not assignees:
            return FeishuTodoResult(ok=False, action="skipped", error="no valid assignee_open_ids")
        clean_summary = _truncate_utf8(summary, 3000)
        if not clean_summary:
            return FeishuTodoResult(ok=False, action="skipped", error="empty summary")
        if not self.enabled:
            return FeishuTodoResult(ok=False, task_guid=str(existing_task_guid or "").strip(), action="disabled")
        if self.dry_run:
            return FeishuTodoResult(ok=True, task_guid=str(existing_task_guid or "").strip(), action="dry_run")

        eff_origin_name, eff_origin_url, eff_origin_title = self._resolve_todo_link(
            origin_name=origin_name,
            origin_url=origin_url,
            origin_title=origin_title,
            action_url=action_url,
            action_label=action_label,
            system=system,
            event_type=event_type,
        )
        eff_desc = str(description or "")
        if eff_origin_url:
            from .heroclaw import ensure_text_action_link

            eff_desc = ensure_text_action_link(eff_desc, eff_origin_url, eff_origin_title)

        if self._use_heroclaw():
            try:
                from .heroclaw import HeroClawClient

                hc = HeroClawClient(self._effective_system_id(system, origin_name))
                resp = hc.dispatch_todo(
                    action="upsert",
                    existing_task_guid=str(existing_task_guid or "").strip(),
                    summary=clean_summary,
                    description=_truncate_utf8(eff_desc, 3000),
                    assignee_open_ids=assignees,
                    follower_open_ids=follower_open_ids,
                    due_at=due_at,
                    is_all_day=is_all_day,
                    origin_name=eff_origin_name or origin_name,
                    origin_url=eff_origin_url,
                    origin_title=eff_origin_title,
                    action_url=eff_origin_url,
                    action_label=eff_origin_title,
                    event_type=event_type,
                    dedup_key=dedup_key,
                    mode=mode,
                    reminder_minutes=reminder_minutes,
                )
                return self._heroclaw_todo_result(
                    resp,
                    fallback_guid=str(existing_task_guid or "").strip(),
                    default_action="updated" if existing_task_guid else "created",
                )
            except Exception as exc:  # noqa: BLE001
                if not (self.app_id and self.app_secret) or self.app_id == "heroclaw-proxy":
                    return FeishuTodoResult(ok=False, task_guid=str(existing_task_guid or "").strip(), action="error", error=str(exc))
        if not self.app_id or not self.app_secret or self.app_id == "heroclaw-proxy":
            return FeishuTodoResult(ok=False, action="disabled", error="missing app credentials")

        guid = str(existing_task_guid or "").strip()
        if guid:
            encoded = urllib.parse.quote(guid, safe="")
            task_patch: dict[str, Any] = {"summary": clean_summary}
            update_fields: list[str] = ["summary"]
            if description is not None:
                task_patch["description"] = _truncate_utf8(eff_desc, 3000)
                update_fields.append("description")
            if due_at is not None:
                due_ms = parse_due_ms(due_at)
                if due_ms:
                    task_patch["due"] = {"timestamp": due_ms, "is_all_day": bool(is_all_day)}
                    update_fields.append("due")
            try:
                resp = self._request_api(
                    "PATCH",
                    f"/task/v2/tasks/{encoded}?user_id_type=open_id",
                    body={"task": task_patch, "update_fields": update_fields},
                )
                task = (resp.get("data") or {}).get("task") or {}
                return FeishuTodoResult(
                    ok=True,
                    task_guid=str(task.get("guid") or guid),
                    url=str(task.get("url") or ""),
                    action="updated",
                )
            except _ApiCallError as exc:
                if exc.code == _PERMISSION_DENIED_CODE:
                    return self._error_result(exc, task_guid=guid)
                if not _is_not_found_response(exc.http_status, exc.code, exc.msg):
                    return self._error_result(exc, task_guid=guid)
                # 任务在飞书侧被删除或 404，换新 client_token 重建
                recreate_key = f"{dedup_key}:recreate:{uuid.uuid4().hex[:8]}" if dedup_key else ""
                return self.create_todo(
                    summary=summary,
                    assignee_open_ids=assignees,
                    description=description,
                    due_at=due_at,
                    is_all_day=is_all_day,
                    origin_name=eff_origin_name or origin_name,
                    origin_url=eff_origin_url,
                    origin_title=eff_origin_title,
                    action_url=eff_origin_url,
                    action_label=eff_origin_title,
                    event_type=event_type,
                    system=system,
                    dedup_key=recreate_key,
                    mode=mode,
                    reminder_minutes=reminder_minutes,
                    follower_open_ids=follower_open_ids,
                )
            except Exception as exc:  # noqa: BLE001
                return self._error_result(exc, task_guid=guid)

        return self.create_todo(
            summary=summary,
            assignee_open_ids=assignees,
            description=description,
            due_at=due_at,
            is_all_day=is_all_day,
            origin_name=eff_origin_name or origin_name,
            origin_url=eff_origin_url,
            origin_title=eff_origin_title,
            action_url=eff_origin_url,
            action_label=eff_origin_title,
            event_type=event_type,
            system=system,
            dedup_key=dedup_key,
            mode=mode,
            reminder_minutes=reminder_minutes,
            follower_open_ids=follower_open_ids,
        )


def _parse_bool_flag(value: Any, default: bool) -> bool:
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    raw = str(value).strip().lower()
    if raw in _TRUE_STR_VALUES:
        return True
    if raw in _FALSE_STR_VALUES:
        return False
    return bool(default)


def normalize_todo_config(
    raw: Any = None,
    *,
    default_supervisor: bool = True,
    default_store: bool = True,
) -> dict[str, bool]:
    """标准化各系统统一的飞书待办创建对象配置。

    返回 ``{"todo_for_supervisor": bool, "todo_for_store": bool}``。
    """
    src = raw if isinstance(raw, dict) else {}
    return {
        "todo_for_supervisor": _parse_bool_flag(src.get("todo_for_supervisor"), default_supervisor),
        "todo_for_store": _parse_bool_flag(src.get("todo_for_store"), default_store),
    }


def should_create_todo(role: str, config: dict[str, bool] | None) -> bool:
    """按收信人角色与配置判断是否应为其创建/更新飞书待办。"""
    if config is None:
        return True
    cfg = normalize_todo_config(config)
    norm = str(role or "").strip().lower()
    if norm in _STORE_ROLES:
        return cfg["todo_for_store"]
    if norm in _SUPERVISOR_ROLES:
        return cfg["todo_for_supervisor"]
    return bool(cfg["todo_for_supervisor"] or cfg["todo_for_store"])


def from_env(
    prefix: str = "",
    *,
    enabled: bool | None = None,
    dry_run: bool = False,
    timeout: float = 15.0,
    base_url: str = DEFAULT_BASE_URL,
    system: str = "",
) -> FeishuTodoClient | None:
    """从环境变量构造 ``FeishuTodoClient``；若未配置凭据则返回 ``None``。

    查找顺序：
    1. 若传入 ``prefix``：``{prefix}APP_ID`` / ``{prefix}APP_SECRET``，其次 ``{prefix}FEISHU_APP_ID`` / ``{prefix}FEISHU_APP_SECRET``
    2. ``APP_ID`` / ``APP_SECRET``
    3. ``FEISHU_APP_ID`` / ``FEISHU_APP_SECRET``
    """
    inferred_system = system
    if not inferred_system and prefix:
        p_low = prefix.strip("_").lower()
        if p_low in ("contacts", "vip", "nss", "accident", "district", "cleaner", "report", "groups"):
            inferred_system = p_low

    candidates: list[tuple[str, str]] = []
    if prefix:
        candidates.append((f"{prefix}APP_ID", f"{prefix}APP_SECRET"))
        if not prefix.endswith("FEISHU_"):
            candidates.append((f"{prefix}FEISHU_APP_ID", f"{prefix}FEISHU_APP_SECRET"))
    candidates.extend([
        ("APP_ID", "APP_SECRET"),
        ("FEISHU_APP_ID", "FEISHU_APP_SECRET"),
    ])

    for id_key, sec_key in candidates:
        app_id = (os.getenv(id_key) or "").strip()
        app_secret = (os.getenv(sec_key) or "").strip()
        if app_id and app_secret:
            return FeishuTodoClient(
                app_id,
                app_secret,
                enabled=enabled,
                dry_run=dry_run,
                timeout=timeout,
                base_url=base_url,
                system=inferred_system,
            )
    if base_url == DEFAULT_BASE_URL:
        from .heroclaw import is_heroclaw_enabled

        if is_heroclaw_enabled():
            return FeishuTodoClient(
                "heroclaw-proxy",
                "heroclaw-proxy",
                enabled=enabled,
                dry_run=dry_run,
                timeout=timeout,
                base_url=base_url,
                system=inferred_system,
            )
    return None

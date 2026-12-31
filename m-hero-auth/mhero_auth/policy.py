"""共享原子 JSON 权限模板与账号作用域策略引擎（五级角色 RBAC）。

策略文件路径解析（policy_path）：
1. 优先读环境变量 `MHERO_AUTH_POLICY_FILE`；
2. 否则若配置了 `MHERO_AUTH_ROLE_OVERRIDES_FILE`，自动派生同目录下的 `permissions-policy.json`
   （使生产 10 个服务零环境变量改动即可共享同一份实时生效的权限策略文件）；
3. 若两者均未配置，返回 `""`（单测隔离安全，不触发文件读写）。

数据结构（permissions-policy.json，0600 权限，fcntl.flock + mkstemp 原子替换）：
{
  "version": 1,
  "role_templates": {
    "admin": {"apps": [...]},
    "readonly_admin": {"apps": [...]},
    "supervisor": {"apps": [...]},
    "store": {"apps": [...]},
    "user": {"apps": [...]}
  },
  "accounts": {
    "<username_lower>": {
      "regions": ["华东区"],
      "store_codes": ["MSCHUB002"],
      "use_template_apps": true,
      "custom_apps": []
    }
  }
}
"""
from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Iterable

from . import roles as _roles

CANONICAL_REGIONS: tuple[str, ...] = (
    "华北区",
    "华东区",
    "华南区",
    "华中区",
    "西南区",
    "西北区",
)

TEMPLATE_APP_IDS: tuple[str, ...] = (
    "district",
    "contacts",
    "groups",
    "heroclaw",
    "cleaner",
    "report",
    "nss",
    "accident",
    "vip",
)

_ALL_APP_IDS: tuple[str, ...] = TEMPLATE_APP_IDS + ("hub",)

DEFAULT_ROLE_TEMPLATES: dict[str, dict[str, Any]] = {
    "admin": {
        "label": "超级管理员",
        "apps": ["district", "contacts", "groups", "heroclaw", "cleaner", "report", "nss", "accident", "vip"],
        "write_scope": "global",
        "data_scope": "all",
        "description": "全平台全部系统读写与配置权限，唯一可管理账号与权限中心",
    },
    "readonly_admin": {
        "label": "只读管理员",
        "apps": ["district", "contacts", "groups", "heroclaw", "cleaner", "report", "nss", "accident", "vip"],
        "write_scope": "none",
        "data_scope": "all",
        "description": "全平台全部系统全国明细与规则配置只读，禁止任何写操作",
    },
    "supervisor": {
        "label": "督导",
        "apps": ["contacts", "groups", "cleaner", "report", "nss", "accident", "vip"],
        "write_scope": "region",
        "data_scope": "all",
        "description": "全国数据只读对标，仅本人所辖售后区域可业务写入，禁改全局规则",
    },
    "store": {
        "label": "门店",
        "apps": ["contacts", "cleaner", "report", "nss", "accident", "vip"],
        "write_scope": "none",
        "data_scope": "store",
        "description": "严格按绑定门店行级隔离查看本店数据与明细，全只读，隐藏配置菜单",
    },
    "user": {
        "label": "用户",
        "apps": ["contacts", "cleaner", "report", "nss", "accident", "vip"],
        "write_scope": "none",
        "data_scope": "summary",
        "description": "仅查看汇总统计看板与通讯录，禁止下钻单客、单车、单群明细",
    },
}

_REGION_ALIASES: dict[str, str] = {
    "华中1区": "华中区",
    "华中2区": "华中区",
    "华中一区": "华中区",
    "华中二区": "华中区",
    "华中1": "华中区",
    "华中2": "华中区",
    "华中一": "华中区",
    "华中二": "华中区",
    "华中": "华中区",
    "华北": "华北区",
    "华东": "华东区",
    "华南": "华南区",
    "西南": "西南区",
    "西北": "西北区",
    "武汉特区": "华中区",
    "华中战区": "华中区",
    "华北战区": "华北区",
    "华东战区": "华东区",
    "华南战区": "华南区",
    "西南战区": "西南区",
    "西北战区": "西北区",
    "东北战区": "华北区",
    "东北区": "华北区",
    "东北": "华北区",
}

_DEFAULT_CONTACTS_EXPORT = "/home/ubuntu/m-hero-run/data/contacts/store_directory.json"
_PHONE_LIKE_RE = re.compile(r"^(?:\+?86)?1[3-9]\d{9}$")

_lock = threading.Lock()
_cache: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}
_contacts_cache: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}


class PolicyUnavailable(Exception):
    """权限策略文件存在但无法读取或解析。"""


def normalize_region(raw: Any) -> str:
    text = re.sub(r"\s+", "", str(raw or "").strip())
    if not text:
        return ""
    return _REGION_ALIASES.get(text, text)


def normalize_regions(regions: Iterable[Any] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in regions or ():
        r = normalize_region(item)
        if r and r not in seen:
            seen.add(r)
            out.append(r)
    return out


def normalize_store_codes(codes: Iterable[Any] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in codes or ():
        c = re.sub(r"\s+", "", str(item or "").strip()).upper()
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def _normalize_apps(apps: Iterable[Any] | None) -> list[str]:
    seen = {str(a or "").strip() for a in (apps or ())}
    return [a for a in _ALL_APP_IDS if a in seen]


def policy_path(env: dict[str, str] | None = None, *, overrides_file: str | None = None) -> str:
    """解析共享权限策略文件路径；若仅配了 overrides 文件则派生同目录 permissions-policy.json。"""
    e = os.environ if env is None else env
    explicit = (e.get("MHERO_AUTH_POLICY_FILE") or "").strip()
    if explicit:
        return explicit
    ov = (overrides_file if overrides_file is not None else (e.get("MHERO_AUTH_ROLE_OVERRIDES_FILE") or "")).strip()
    if ov:
        return os.path.join(os.path.dirname(os.path.abspath(ov)), "permissions-policy.json")
    return ""


def policy_file_exists(path: str | None = None) -> bool:
    p = policy_path() if path is None else str(path or "").strip()
    return bool(p and os.path.isfile(p))


def default_policy_doc() -> dict[str, Any]:
    return {
        "version": 1,
        "role_templates": {
            role: {
                **meta,
                "apps": list(meta["apps"]),
            }
            for role, meta in DEFAULT_ROLE_TEMPLATES.items()
        },
        "accounts": {},
    }


def _normalize_policy_doc(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PolicyUnavailable("not an object")
    doc = default_policy_doc()

    raw_tpls = raw.get("role_templates")
    if isinstance(raw_tpls, dict):
        for role in _roles.ROLES:
            entry = raw_tpls.get(role)
            if isinstance(entry, dict) and isinstance(entry.get("apps"), list):
                doc["role_templates"][role]["apps"] = _normalize_apps(entry["apps"])
            elif isinstance(entry, list):
                doc["role_templates"][role]["apps"] = _normalize_apps(entry)

    raw_accounts = raw.get("accounts")
    if isinstance(raw_accounts, dict):
        accounts: dict[str, dict[str, Any]] = {}
        for raw_user, cfg in raw_accounts.items():
            if not isinstance(cfg, dict):
                continue
            uname = str(raw_user or "").strip().lower()
            if not uname:
                continue
            use_tpl = cfg.get("use_template_apps")
            g_role = str(cfg.get("global_role") or "").strip()
            entry_out: dict[str, Any] = {
                "regions": normalize_regions(cfg.get("regions")),
                "store_codes": normalize_store_codes(cfg.get("store_codes")),
                "use_template_apps": True if use_tpl is None else bool(use_tpl),
                "custom_apps": _normalize_apps(cfg.get("custom_apps")),
            }
            if g_role in _roles.ROLES:
                entry_out["global_role"] = g_role
            ro_apps = [a for a in _normalize_apps(cfg.get("readonly_apps")) if a != "hub"]
            if ro_apps:
                entry_out["readonly_apps"] = ro_apps
            fs_oid = str(cfg.get("feishu_open_id") or "").strip()
            if fs_oid:
                entry_out["feishu_open_id"] = fs_oid
            accounts[uname] = entry_out
        doc["accounts"] = accounts
    return doc


def load_policy(path: str | None = None) -> dict[str, Any]:
    """加载权限策略（按 mtime_ns/size/ino 缓存）。未配置或文件不存在时返回预置默认策略。"""
    p = policy_path() if path is None else str(path or "").strip()
    if not p:
        return default_policy_doc()
    try:
        st = os.stat(p)
    except FileNotFoundError:
        return default_policy_doc()
    except OSError as exc:
        raise PolicyUnavailable(str(exc)) from exc
    key = (st.st_mtime_ns, st.st_size, st.st_ino)
    with _lock:
        cached = _cache.get(p)
        if cached and cached[0] == key:
            return cached[1]
    try:
        with open(p, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as exc:  # noqa: BLE001
        raise PolicyUnavailable(type(exc).__name__) from exc
    norm = _normalize_policy_doc(raw)
    with _lock:
        _cache[p] = (key, norm)
    return norm


def _atomic_update_policy(path: str, mutator) -> dict[str, Any]:
    p = str(path or "").strip()
    if not p:
        raise ValueError("MHERO_AUTH_POLICY_FILE 未配置")
    abs_p = os.path.abspath(p)
    parent = os.path.dirname(abs_p)
    os.makedirs(parent, exist_ok=True)
    with _lock, open(abs_p + ".lock", "a", encoding="utf-8") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            with open(abs_p, encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("权限策略文件格式损坏，已拒绝写入（避免覆盖）")
            doc = _normalize_policy_doc(raw)
        except FileNotFoundError:
            doc = default_policy_doc()
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"权限策略文件格式损坏，已拒绝写入：{type(exc).__name__}") from exc

        doc = copy.deepcopy(doc)
        mutator(doc)

        payload = {
            "version": 1,
            "role_templates": {
                role: {"apps": _normalize_apps(doc["role_templates"][role]["apps"])}
                for role in _roles.ROLES
            },
            "accounts": doc["accounts"],
        }
        fd, tmp = tempfile.mkstemp(prefix=".policy-", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, abs_p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        _cache.pop(p, None)
        _cache.pop(abs_p, None)
    return load_policy(p)


def save_role_template(path: str, role: str, apps: Iterable[str]) -> dict[str, Any]:
    """原子更新指定角色的默认可访问系统模板。"""
    if role not in _roles.ROLES:
        raise ValueError(f"无效角色：{role}")
    bad = [a for a in apps if a not in _ALL_APP_IDS]
    if bad:
        raise ValueError("未知系统：" + ",".join(bad))
    clean_apps = _normalize_apps(apps)

    def _mutate(doc: dict[str, Any]) -> None:
        doc["role_templates"][role]["apps"] = clean_apps

    updated = _atomic_update_policy(path, _mutate)
    return dict(updated["role_templates"][role])


def save_account_binding(
    path: str,
    username: str,
    *,
    regions: Iterable[str] | None = None,
    store_codes: Iterable[str] | None = None,
    use_template_apps: bool | None = None,
    custom_apps: Iterable[str] | None = None,
    global_role: str | None = None,
    readonly_apps: Iterable[str] | None = None,
    feishu_open_id: str | None = None,
) -> dict[str, Any]:
    """原子更新单个账号的区域/门店作用域绑定、全局角色镜像、系统模板开关、单系统只读约束与飞书 open_id 绑定。"""
    uname = str(username or "").strip().lower()
    if not uname:
        raise ValueError("用户名不能为空")
    if custom_apps is not None:
        bad = [a for a in custom_apps if a not in _ALL_APP_IDS]
        if bad:
            raise ValueError("未知系统：" + ",".join(bad))
    if readonly_apps is not None:
        bad_ro = [a for a in readonly_apps if a not in _ALL_APP_IDS]
        if bad_ro:
            raise ValueError("未知系统：" + ",".join(bad_ro))
    if global_role is not None and global_role != "" and global_role not in _roles.ROLES:
        raise ValueError(f"无效角色：{global_role}")

    def _mutate(doc: dict[str, Any]) -> None:
        cur = dict(
            doc["accounts"].get(uname)
            or {"regions": [], "store_codes": [], "use_template_apps": True, "custom_apps": []}
        )
        if regions is not None:
            cur["regions"] = normalize_regions(regions)
        if store_codes is not None:
            cur["store_codes"] = normalize_store_codes(store_codes)
        if use_template_apps is not None:
            cur["use_template_apps"] = bool(use_template_apps)
        if custom_apps is not None:
            cur["custom_apps"] = _normalize_apps(custom_apps)
        if global_role is not None:
            if global_role:
                cur["global_role"] = global_role
            else:
                cur.pop("global_role", None)
        if readonly_apps is not None:
            clean_ro = [a for a in _normalize_apps(readonly_apps) if a != "hub"]
            if clean_ro:
                cur["readonly_apps"] = clean_ro
            else:
                cur.pop("readonly_apps", None)
        if feishu_open_id is not None:
            clean_oid = str(feishu_open_id or "").strip()
            if clean_oid:
                cur["feishu_open_id"] = clean_oid
            else:
                cur.pop("feishu_open_id", None)
        doc["accounts"][uname] = cur

    updated = _atomic_update_policy(path, _mutate)
    return dict(updated["accounts"][uname])


def rename_account_binding(
    path: str,
    old_username: str,
    new_username: str,
    *,
    feishu_open_id: str | None = None,
) -> dict[str, Any]:
    """原子将 `permissions-policy.json` 中账号绑定（角色/区域/门店/自定义系统/只读约束/open_id）从 old_username 迁移至 new_username。"""
    old_u = str(old_username or "").strip().lower()
    new_u = str(new_username or "").strip().lower()
    if not old_u or not new_u:
        raise ValueError("用户名不能为空")

    def _mutate(doc: dict[str, Any]) -> None:
        accounts = doc["accounts"]
        if old_u == new_u:
            cur = dict(
                accounts.get(new_u)
                or {"regions": [], "store_codes": [], "use_template_apps": True, "custom_apps": []}
            )
            if feishu_open_id is not None and str(feishu_open_id).strip():
                cur["feishu_open_id"] = str(feishu_open_id).strip()
            accounts[new_u] = cur
            return

        old_rec = accounts.pop(old_u, None)
        existing_new = accounts.get(new_u)
        if isinstance(old_rec, dict):
            target = dict(old_rec)
        elif isinstance(existing_new, dict):
            target = dict(existing_new)
        else:
            target = {"regions": [], "store_codes": [], "use_template_apps": True, "custom_apps": []}

        if feishu_open_id is not None and str(feishu_open_id).strip():
            target["feishu_open_id"] = str(feishu_open_id).strip()

        if old_rec is not None or existing_new is not None or target.get("feishu_open_id"):
            accounts[new_u] = target

    updated = _atomic_update_policy(path, _mutate)
    return dict(updated["accounts"].get(new_u) or {})


def find_account_by_feishu_open_id(open_id: str, path: str | None = None) -> str | None:
    """按已绑定的飞书 open_id 反查账号名；未命中或策略文件不可读时返回 None。"""
    oid = str(open_id or "").strip()
    if not oid:
        return None
    p = policy_path() if path is None else str(path or "").strip()
    if not policy_file_exists(p):
        return None
    try:
        doc = load_policy(p)
    except PolicyUnavailable:
        return None
    for uname, rec in (doc.get("accounts") or {}).items():
        if isinstance(rec, dict) and str(rec.get("feishu_open_id") or "").strip() == oid:
            return str(uname)
    return None


_READONLY_SENSITIVE_APPS: frozenset[str] = frozenset({"district", "heroclaw", "groups"})


def grant_readonly_apps(
    path: str,
    username: str,
    new_apps: Iterable[str],
    *,
    current_role: str = "user",
    current_apps: Iterable[str] = (),
    overrides_path: str | None = None,
) -> dict[str, Any]:
    """为单个账号安全叠加开通只读业务系统，绝不误授予任何写权限。

    行为保证：
    1. 保留账号既有可访问系统，并追加 `new_apps`（自动包含 `hub`），写入 `use_template_apps=False` + `custom_apps`；
    2. 对所有新开通系统（以及非超管角色申请 `district`/`heroclaw`/`groups` 等敏感管理类系统时）写入 `readonly_apps` 只读约束；
    3. 当存在 `overrides_path`（显式传入、环境变量 `MHERO_AUTH_ROLE_OVERRIDES_FILE` 或同目录已有 `auth-role-overrides.json`）时，
       同步写入单系统只读角色覆写（`supervisor` 降为 `readonly_admin`、`user` 申请 `district` 设为只读 `readonly_admin`、
       `user`/`store` 其余系统保持只读原角色，绝不越权提权或授予写权限）。
    """
    uname = str(username or "").strip().lower()
    if not uname:
        raise ValueError("用户名不能为空")
    role = current_role if current_role in _roles.ROLES else "user"
    raw_new = [str(a or "").strip() for a in (new_apps or ()) if str(a or "").strip()]
    bad = [a for a in raw_new if a not in _ALL_APP_IDS]
    if bad:
        raise ValueError("未知系统：" + ",".join(bad))
    clean_new = [a for a in _normalize_apps(raw_new) if a != "hub"]
    if not clean_new:
        raise ValueError("请至少指定一个有效系统")

    result_box: dict[str, Any] = {}

    def _mutate(doc: dict[str, Any]) -> None:
        cur = dict(
            doc["accounts"].get(uname)
            or {"regions": [], "store_codes": [], "use_template_apps": True, "custom_apps": []}
        )
        eff_role = str(cur.get("global_role") or role)
        if eff_role not in _roles.ROLES:
            eff_role = "user"
        if cur.get("use_template_apps", True):
            tpl_apps = list(doc["role_templates"][eff_role]["apps"])
            prev_apps = _normalize_apps([*tpl_apps, *(current_apps or ())])
        else:
            prev_apps = _normalize_apps([*(cur.get("custom_apps") or ()), *(current_apps or ())])
        prev_set = set(prev_apps)
        added_apps = [a for a in clean_new if a not in prev_set]
        merged_apps = _normalize_apps([*prev_apps, *clean_new, "hub"])

        cur["use_template_apps"] = False
        cur["custom_apps"] = merged_apps

        existing_ro = [a for a in _normalize_apps(cur.get("readonly_apps")) if a != "hub"]
        new_ro_targets: list[str] = []
        if eff_role != "admin":
            for a in clean_new:
                if a in added_apps or (eff_role == "supervisor" and a in _READONLY_SENSITIVE_APPS):
                    new_ro_targets.append(a)
            merged_ro = [a for a in _normalize_apps([*existing_ro, *new_ro_targets]) if a != "hub"]
            if merged_ro:
                cur["readonly_apps"] = merged_ro
        else:
            merged_ro = existing_ro

        doc["accounts"][uname] = cur
        result_box["eff_role"] = eff_role
        result_box["added_apps"] = added_apps
        result_box["apps"] = merged_apps
        result_box["readonly_apps"] = merged_ro
        result_box["new_ro_targets"] = new_ro_targets

    updated = _atomic_update_policy(path, _mutate)

    eff_ov_path = ""
    if overrides_path is not None:
        eff_ov_path = str(overrides_path).strip()
    else:
        env_ov = _roles.overrides_path()
        if env_ov:
            eff_ov_path = env_ov
        elif path:
            sibling = os.path.join(os.path.dirname(os.path.abspath(path)), "auth-role-overrides.json")
            if os.path.isfile(sibling):
                eff_ov_path = sibling

    overrides_written: dict[str, str] = {}
    eff_role = result_box["eff_role"]
    if eff_ov_path and eff_role != "admin":
        for app_id in result_box["new_ro_targets"]:
            if eff_role == "supervisor":
                target_role = "readonly_admin"
            elif eff_role == "user" and app_id == "district":
                target_role = "readonly_admin"
            elif eff_role == "readonly_admin":
                target_role = "readonly_admin"
            elif eff_role == "store":
                target_role = "store"
            else:
                target_role = "user"
            _roles.write_override(eff_ov_path, uname, app_id, target_role)
            overrides_written[app_id] = target_role

    return {
        "username": uname,
        "role": eff_role,
        "apps": list(result_box["apps"]),
        "added_apps": list(result_box["added_apps"]),
        "readonly_apps": list(result_box["readonly_apps"]),
        "overrides_written": overrides_written,
        "binding": dict(updated["accounts"][uname]),
    }


def delete_account_binding(path: str, username: str) -> None:
    uname = str(username or "").strip().lower()
    if not uname:
        return

    def _mutate(doc: dict[str, Any]) -> None:
        doc["accounts"].pop(uname, None)

    _atomic_update_policy(path, _mutate)


def get_role_template_apps(role: str, path: str | None = None) -> list[str]:
    r = role if role in _roles.ROLES else "user"
    try:
        doc = load_policy(path)
        return list(doc["role_templates"][r]["apps"])
    except PolicyUnavailable:
        return []


def get_account_binding(username: str, path: str | None = None) -> dict[str, Any]:
    empty = {"regions": [], "store_codes": [], "use_template_apps": True, "custom_apps": []}
    uname = str(username or "").strip().lower()
    if not uname:
        return empty
    try:
        doc = load_policy(path)
    except PolicyUnavailable:
        return empty
    rec = doc["accounts"].get(uname)
    if not isinstance(rec, dict):
        return empty
    out: dict[str, Any] = {
        "regions": list(rec.get("regions") or []),
        "store_codes": list(rec.get("store_codes") or []),
        "use_template_apps": bool(rec.get("use_template_apps", True)),
        "custom_apps": list(rec.get("custom_apps") or []),
    }
    g_role = str(rec.get("global_role") or "")
    if g_role in _roles.ROLES:
        out["global_role"] = g_role
    ro_apps = [a for a in _normalize_apps(rec.get("readonly_apps")) if a != "hub"]
    if ro_apps:
        out["readonly_apps"] = ro_apps
    fs_oid = str(rec.get("feishu_open_id") or "").strip()
    if fs_oid:
        out["feishu_open_id"] = fs_oid
    return out


def resolve_effective_apps(
    username: str,
    global_role: str,
    *,
    global_admin: bool = False,
    global_readonly_admin: bool = False,
    token_apps: Iterable[str] = (),
    path: str | None = None,
) -> tuple[str, ...]:
    """实时解析账号可进入的系统列表。

    - 全局超级管理员恒返回全部系统；
    - 当共享策略文件存在时，按 `accounts[user].use_template_apps` 跟随角色模板或使用 `custom_apps`；
    - 当策略文件尚未建立时，沿用登录态 `token_apps`（完全兼容旧部署与单测）；
    - 当策略文件存在但损坏（PolicyUnavailable）时，非全局超管 fail-safe 返回空元组。
    """
    if global_admin:
        return _ALL_APP_IDS
    p = policy_path() if path is None else str(path or "").strip()
    if not policy_file_exists(p):
        if global_readonly_admin:
            return _ALL_APP_IDS
        return tuple(_normalize_apps(token_apps))
    try:
        doc = load_policy(p)
    except PolicyUnavailable:
        return ()
    role = global_role if global_role in _roles.ROLES else "user"
    uname = str(username or "").strip().lower()
    binding = doc["accounts"].get(uname)
    if isinstance(binding, dict) and not binding.get("use_template_apps", True):
        apps = list(binding.get("custom_apps") or [])
    else:
        apps = list(doc["role_templates"][role]["apps"])
    if apps and "hub" not in apps:
        apps.append("hub")
    return tuple(_normalize_apps(apps))


# --------------------------------------------------------------------------- contacts / store_groups 联动
def _load_contacts_export() -> dict[str, Any]:
    raw_path = (os.getenv("MHERO_CONTACTS_EXPORT_PATH") or "").strip() or _DEFAULT_CONTACTS_EXPORT
    p = Path(raw_path).expanduser()
    try:
        st = p.stat()
    except OSError:
        return {}
    key = (st.st_mtime_ns, st.st_size, st.st_ino)
    with _lock:
        cached = _contacts_cache.get(str(p))
        if cached and cached[0] == key:
            return cached[1]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:  # noqa: BLE001
        data = {}
    with _lock:
        _contacts_cache[str(p)] = (key, data)
    return data


def lookup_contacts_supervisor_regions(display_name: str, username: str = "") -> list[str]:
    """按督导姓名从「猛士联络人」与 `store_groups` 快照自动匹配所辖售后区域列表。"""
    candidates = [
        str(x or "").strip()
        for x in (display_name, username)
        if str(x or "").strip() and not _PHONE_LIKE_RE.fullmatch(str(x or "").strip())
    ]
    if not candidates:
        return []
    cand_set = {c.casefold() for c in candidates}
    found: list[str] = []

    # 1) 优先读 mhero_auth.store_groups 快照（在网门店表）
    try:
        from . import store_groups

        for st in store_groups.list_stores():
            if not isinstance(st, dict):
                continue
            status = str(st.get("status") or "active").strip().lower()
            if status == "retired":
                continue
            sup_nm = str(st.get("supervisor_name") or "").strip()
            if not sup_nm and isinstance(st.get("supervisor"), dict):
                sup_nm = str(st["supervisor"].get("name") or "").strip()
            if sup_nm and sup_nm.casefold() in cand_set:
                reg = normalize_region(st.get("region"))
                if reg and reg not in found:
                    found.append(reg)
    except Exception:  # noqa: BLE001
        pass

    # 2) 补充读取「猛士联络人」store_directory.json（含托管督导表及在网门店，合并无在网店但已托管的区域）
    cdata = _load_contacts_export()
    for sp in cdata.get("supervisors") or []:
        if not isinstance(sp, dict):
            continue
        sp_nm = str(sp.get("name") or "").strip()
        if sp_nm and sp_nm.casefold() in cand_set:
            for r in (sp.get("managed_regions") or sp.get("regions") or ()):
                reg = normalize_region(r)
                if reg and reg not in found:
                    found.append(reg)
    for st in cdata.get("stores") or []:
        if not isinstance(st, dict):
            continue
        if str(st.get("status") or "active").strip().lower() == "retired":
            continue
        sup = st.get("supervisor")
        sup_nm = str(sup.get("name") or "").strip() if isinstance(sup, dict) else ""
        if sup_nm and sup_nm.casefold() in cand_set:
            reg = normalize_region(st.get("region"))
            if reg and reg not in found:
                found.append(reg)

    order = {r: idx for idx, r in enumerate(CANONICAL_REGIONS)}
    return sorted(found, key=lambda r: (order.get(r, 999), r))


def resolve_supervisor_regions(
    username: str,
    display_name: str,
    explicit_regions: Iterable[str] | None = None,
    *,
    path: str | None = None,
) -> tuple[str, ...]:
    """解析督导所辖售后区域：显式配置 > 策略文件绑定 > 猛士联络人同名督导自动匹配。"""
    if explicit_regions:
        norm = normalize_regions(explicit_regions)
        if norm:
            return tuple(norm)
    if path:
        binding = get_account_binding(username, path)
        if binding["regions"]:
            return tuple(binding["regions"])
    return tuple(lookup_contacts_supervisor_regions(display_name, username))


def resolve_store_names(store_codes: Iterable[str] | None) -> tuple[str, ...]:
    """将标准门店编码列表解析为对应的标准门店名称元组（未命中时保留大写编码兜底）。"""
    codes = normalize_store_codes(store_codes)
    if not codes:
        return ()
    names: list[str] = []
    try:
        from . import store_groups
    except Exception:  # noqa: BLE001
        store_groups = None

    for code in codes:
        nm = ""
        if store_groups is not None:
            try:
                hit = store_groups.resolve_store(code)
                if hit and hit.get("name"):
                    nm = str(hit["name"]).strip()
            except Exception:  # noqa: BLE001
                nm = ""
            if not nm:
                try:
                    detail = store_groups.lookup_store_detail(code)
                    if detail and detail.get("found") and detail.get("name"):
                        nm = str(detail["name"]).strip()
                except Exception:  # noqa: BLE001
                    nm = ""
        names.append(nm or code)
    return tuple(names)


def resolve_name_by_phone(phone: str) -> str:
    """从「猛士联络人」目录按 11 位手机号反查人员姓名（用于用户栏杜绝手机号展示）。"""
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    if len(digits) != 11 or not digits.startswith("1"):
        return ""
    cdata = _load_contacts_export()
    for sp in cdata.get("supervisors") or []:
        if not isinstance(sp, dict):
            continue
        p = re.sub(r"\D", "", str(sp.get("phone") or ""))
        if len(p) == 13 and p.startswith("86"):
            p = p[2:]
        nm = str(sp.get("name") or "").strip()
        if p == digits and nm and not _PHONE_LIKE_RE.fullmatch(nm):
            return nm
    for st in cdata.get("stores") or []:
        if not isinstance(st, dict):
            continue
        people = []
        if isinstance(st.get("supervisor"), dict):
            people.append(st["supervisor"])
        if isinstance(st.get("service_managers"), list):
            people.extend(m for m in st["service_managers"] if isinstance(m, dict))
        for person in people:
            p = re.sub(r"\D", "", str(person.get("phone") or ""))
            if len(p) == 13 and p.startswith("86"):
                p = p[2:]
            nm = str(person.get("name") or "").strip()
            if p == digits and nm and not _PHONE_LIKE_RE.fullmatch(nm):
                return nm
    return ""

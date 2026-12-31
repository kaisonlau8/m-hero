"""五级角色 + 各系统单独角色。

全局身份（Casdoor 角色）：
  超级管理员 admin            -> mhero-admin            所有系统所有权限；唯一能管账号与权限
  只读管理员 readonly_admin   -> mhero-readonly-admin   所有系统可看全部数据；不能提交/申请/审批/触发/改设置/管账号
  督导       supervisor       -> mhero-supervisor       全国数据与全部明细；仅本所辖售后区域可业务写入
  门店       store            -> mhero-store            仅查看绑定门店数据与明细，全只读，隐藏规则与通知配置
  用户       user             -> 无身份角色              只看汇总（各系统 user_get_paths 白名单），禁看明细

各系统单独角色（覆盖全局身份）：由黄页「账号管理」（仅超级管理员）写入共享文件 MHERO_AUTH_ROLE_OVERRIDES_FILE，
格式 {"<账号>": {"<系统id>": "<角色>"}}。有效角色 = 全局超级管理员 -> admin；否则 单独角色 or 全局身份。
单独角色不开通系统（是否能进入系统仍看权限策略模板 / mhero-app-<id>，全局超级管理员可进入所有系统）。
"""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
import threading

ROLES = ("admin", "readonly_admin", "supervisor", "store", "user")
ROLE_LABEL = {
    "admin": "超级管理员",
    "readonly_admin": "只读管理员",
    "supervisor": "督导",
    "store": "门店",
    "user": "用户",
}
APP_ROLE_LABEL = {
    "admin": "本系统超级管理员",
    "readonly_admin": "只读管理员",
    "supervisor": "督导",
    "store": "门店",
    "user": "用户",
}
# Casdoor role-name suffix for each global level (role name = prefix + suffix, e.g. mhero-readonly-admin / mhero-store)
LEVEL_ROLE_SUFFIX = {
    "admin": "admin",
    "readonly_admin": "readonly-admin",
    "supervisor": "supervisor",
    "store": "store",
}
SUFFIX_LEVEL = {v: k for k, v in LEVEL_ROLE_SUFFIX.items()}
RANK = {"user": 0, "store": 1, "supervisor": 2, "readonly_admin": 3, "admin": 4}

_lock = threading.Lock()
_cache: dict[str, tuple[tuple, dict]] = {}


def overrides_path(env: dict | None = None) -> str:
    e = os.environ if env is None else env
    return (e.get("MHERO_AUTH_ROLE_OVERRIDES_FILE") or "").strip()


class OverridesUnavailable(Exception):
    """The overrides file exists but cannot be read / parsed."""


def load_overrides(path: str | None = None) -> dict[str, dict[str, str]]:
    """{account: {app: role}}; cached by mtime. Not configured / file absent -> {} (global roles apply).
    Present but unreadable or corrupt -> OverridesUnavailable (callers fail safe: treat as 用户)."""
    path = overrides_path() if path is None else path
    if not path:
        return {}
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise OverridesUnavailable(str(exc)) from exc
    key = (st.st_mtime_ns, st.st_size, st.st_ino)
    c = _cache.get(path)
    if c and c[0] == key:
        return c[1]
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as exc:  # noqa: BLE001
        raise OverridesUnavailable(type(exc).__name__) from exc
    if not isinstance(raw, dict):
        raise OverridesUnavailable("not an object")
    data: dict[str, dict[str, str]] = {}
    if isinstance(raw, dict):
        for user, apps in raw.items():
            if isinstance(apps, dict):
                ok = {str(a): r for a, r in apps.items() if r in ROLES}
                if ok:
                    data[str(user).lower()] = ok
    _cache[path] = (key, data)
    return data


def override_for(user: str, app_id: str, path: str | None = None) -> str | None:
    """Per-system role, or None. If the file is broken, returns "user" (fail safe: never grants more than 用户)."""
    try:
        return load_overrides(path).get((user or "").lower(), {}).get(app_id)
    except OverridesUnavailable:
        return "user"


def write_override(path: str, user: str, app_id: str, role: str | None) -> dict:
    """Set (role in ROLES) or clear (role falsy) one override; atomic replace, 0600. Returns the user's overrides after."""
    if not path:
        raise ValueError("MHERO_AUTH_ROLE_OVERRIDES_FILE 未配置")
    if role and role not in ROLES:
        raise ValueError("bad role")
    user = (user or "").lower()
    with _lock, open(path + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)          # serialise read-modify-write across worker processes
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("单独角色文件格式损坏，已拒绝写入（避免覆盖）")
        mine = dict(data.get(user) or {})
        if role:
            mine[app_id] = role
        else:
            mine.pop(app_id, None)
        if mine:
            data[user] = mine
        else:
            data.pop(user, None)
        fd, tmp = tempfile.mkstemp(prefix=".overrides-", dir=os.path.dirname(os.path.abspath(path)))   # 0600, unique
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return mine


def rename_override_user(path: str, old_user: str, new_user: str) -> None:
    """将单系统单独角色覆写记录从 old_user 原子迁移到 new_user（0600 原子替换，支持跨进程 flock）。"""
    p = str(path or "").strip()
    old_k = (old_user or "").strip().lower()
    new_k = (new_user or "").strip().lower()
    if not p or not old_k or not new_k or old_k == new_k:
        return
    abs_p = os.path.abspath(p)
    parent = os.path.dirname(abs_p)
    if not os.path.exists(abs_p):
        return
    os.makedirs(parent, exist_ok=True)
    with _lock, open(abs_p + ".lock", "a", encoding="utf-8") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            with open(abs_p, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        if not isinstance(data, dict):
            raise ValueError("单独角色文件格式损坏，已拒绝写入（避免覆盖）")
        moved: dict[str, str] = {}
        changed = False
        for k in list(data.keys()):
            if str(k).strip().lower() == old_k:
                val = data.pop(k)
                if isinstance(val, dict):
                    moved.update(val)
                changed = True
        if not changed:
            return
        existing_new = data.get(new_k)
        merged = dict(existing_new) if isinstance(existing_new, dict) else {}
        merged.update(moved)
        if merged:
            data[new_k] = merged
        fd, tmp = tempfile.mkstemp(prefix=".overrides-", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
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


def effective_role(global_role: str, user: str, app_id: str, *, global_admin: bool, path: str | None = None) -> str:
    if global_admin:
        return "admin"
    ov = override_for(user, app_id, path)
    if ov:
        return ov
    return global_role if global_role in ROLES else "user"

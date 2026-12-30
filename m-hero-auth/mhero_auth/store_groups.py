"""全平台共享的「门店关联」实时客户端（零第三方依赖，仅使用 Python 标准库）。

加载优先级：
1. 若 `MHERO_GROUPS_DISABLE` 为 `1`/`true`/`yes`/`on`，禁用加载并返回空快照；
2. 本地原子导出文件 `MHERO_GROUPS_EXPORT_PATH`（未设置时默认 `/home/ubuntu/m-hero-run/data/store-groups/store_groups.json`），
   每次调用按 `(st_mtime_ns, st_size)` 自动零延迟热重载；
3. 若本地文件不存在且配置了 `MHERO_GROUPS_URL`，通过 HTTP `GET /api/v1/export`（可选 `MHERO_GROUPS_TOKEN`，15 秒 TTL）回退加载。
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_EXPORT_PATH = "/home/ubuntu/m-hero-run/data/store-groups/store_groups.json"
HTTP_TTL_SECONDS = 15.0

STANDARD_REGIONS = (
    "华北区",
    "华东区",
    "华南区",
    "华中区",
    "西南区",
    "西北区",
)

_REGION_ALIASES = {
    "华中1区": "华中区",
    "华中2区": "华中区",
    "华中一区": "华中区",
    "华中二区": "华中区",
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

_LOCK = threading.RLock()
_CACHE_PAYLOAD: dict[str, Any] = {}
_CACHE_INDEXES: dict[str, Any] = {}
_CACHE_SIG: tuple[str, int, int] | None = None
_CACHE_HTTP_URL: str = ""
_CACHE_HTTP_AT: float = 0.0


def normalize_store_name(name: str | None) -> str:
    """规范化门店名称：去除尾部 `（T）`/`(T)`、`（...预约...）` 及空白字符。"""
    text = str(name or "").strip()
    if not text:
        return ""
    text = re.sub(r"[（(]\s*[Tt]\s*[）)]$", "", text).strip()
    text = re.sub(r"[（(][^）)]*预约[^）)]*[）)]$", "", text).strip()
    return re.sub(r"\s+", "", text)


def normalize_region(raw: str | None) -> str:
    """规范化售后区域名称（兼容战区/特区/简写/子区至 6 大标准售后区域）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text in STANDARD_REGIONS:
        return text
    return _REGION_ALIASES.get(text, text)


def _is_disabled() -> bool:
    return os.getenv("MHERO_GROUPS_DISABLE", "").strip().lower() in ("1", "true", "yes", "on")


def _resolve_local_path() -> tuple[Path | None, bool]:
    """返回 (path, explicit_env)。显式配置环境变量时即使文件暂不存在也不回退默认宿主机路径。"""
    env_raw = os.getenv("MHERO_GROUPS_EXPORT_PATH", "").strip()
    if env_raw:
        return Path(env_raw).expanduser(), True
    return Path(DEFAULT_EXPORT_PATH), False


def _resolve_http_config() -> tuple[str, str]:
    url = os.getenv("MHERO_GROUPS_URL", "").strip().rstrip("/")
    token = os.getenv("MHERO_GROUPS_TOKEN", "").strip()
    if not url:
        return "", ""
    endpoint = url if "/api/v1/export" in url else f"{url}/api/v1/export"
    return endpoint, token


def _clear_cache_locked() -> None:
    global _CACHE_PAYLOAD, _CACHE_INDEXES, _CACHE_SIG, _CACHE_HTTP_URL, _CACHE_HTTP_AT
    _CACHE_PAYLOAD = {}
    _CACHE_INDEXES = {}
    _CACHE_SIG = None
    _CACHE_HTTP_URL = ""
    _CACHE_HTTP_AT = 0.0


def reset_cache() -> None:
    """清空进程内缓存（供单测或显式刷新调用）。"""
    with _LOCK:
        _clear_cache_locked()


def _rebuild_indexes(payload: dict[str, Any]) -> dict[str, Any]:
    stores = payload.get("stores") or []
    by_code: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    by_norm: dict[str, dict[str, Any]] = {}
    by_alias: dict[str, dict[str, Any]] = {}
    by_alias_norm: dict[str, dict[str, Any]] = {}

    for item in stores:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        name = str(item.get("name") or "").strip()
        if not code:
            continue
        st = {
            **item,
            "code": code,
            "name": name,
            "region": normalize_region(item.get("region")),
        }
        by_code[code] = st
        if name:
            by_name[name] = st
            nk = normalize_store_name(name)
            if nk:
                by_norm[nk] = st
        for alias in item.get("aliases") or []:
            al = str(alias or "").strip()
            if not al:
                continue
            by_alias.setdefault(al, st)
            an = normalize_store_name(al)
            if an:
                by_alias_norm.setdefault(an, st)

    raw_mappings_in = payload.get("store_mappings") or {}
    raw_mappings: dict[str, dict[str, Any]] = {}
    norm_mappings: dict[str, dict[str, Any]] = {}
    code_mappings: dict[str, dict[str, Any]] = {}
    if isinstance(raw_mappings_in, dict):
        for raw_name, rec in raw_mappings_in.items():
            if not isinstance(rec, dict):
                continue
            rk = str(raw_name or "").strip()
            if not rk:
                continue
            raw_mappings[rk] = rec
            nk = normalize_store_name(rk)
            if nk and nk not in norm_mappings:
                norm_mappings[nk] = rec
            rc = str(rec.get("raw_code") or "").strip()
            if rc and rc not in code_mappings:
                code_mappings[rc] = rec

    seg_by_slug: dict[str, dict[str, Any]] = {}
    for seg in payload.get("segments") or []:
        if isinstance(seg, dict):
            slug = str(seg.get("slug") or "").strip()
            if slug:
                seg_by_slug[slug] = seg

    return {
        "by_code": by_code,
        "by_name": by_name,
        "by_norm": by_norm,
        "by_alias": by_alias,
        "by_alias_norm": by_alias_norm,
        "raw_mappings": raw_mappings,
        "norm_mappings": norm_mappings,
        "code_mappings": code_mappings,
        "seg_by_slug": seg_by_slug,
    }


def snapshot_signature() -> tuple[str, int, int] | None:
    """返回当前生效快照的轻量签名 `(path_or_url, mtime_ns_or_ver, size_or_ts)`；禁用或无文件时返回 `None`。"""
    if _is_disabled():
        return None
    path, _ = _resolve_local_path()
    if path is not None:
        try:
            st = path.stat()
            if path.is_file():
                return (str(path.resolve()), int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            pass
    with _LOCK:
        if _CACHE_HTTP_URL and _CACHE_SIG is not None:
            return _CACHE_SIG
    return None


def load_snapshot(*, force: bool = False) -> dict[str, Any]:
    """按文件 `(st_mtime_ns, st_size)` 零延迟热重载门店关联快照；无本地文件时支持 HTTP 15s TTL 回退。"""
    global _CACHE_PAYLOAD, _CACHE_INDEXES, _CACHE_SIG, _CACHE_HTTP_URL, _CACHE_HTTP_AT

    with _LOCK:
        if _is_disabled():
            _clear_cache_locked()
            return {}

        path, _ = _resolve_local_path()
        if path is not None:
            try:
                if path.is_file():
                    st = path.stat()
                    sig = (str(path.resolve()), int(st.st_mtime_ns), int(st.st_size))
                    if not force and _CACHE_PAYLOAD and _CACHE_SIG == sig:
                        return _CACHE_PAYLOAD
                    parsed = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        _CACHE_PAYLOAD = parsed
                        _CACHE_INDEXES = _rebuild_indexes(parsed)
                        _CACHE_SIG = sig
                        _CACHE_HTTP_URL = ""
                        _CACHE_HTTP_AT = 0.0
                        return _CACHE_PAYLOAD
            except (OSError, ValueError):
                pass

        endpoint, token = _resolve_http_config()
        if endpoint:
            now = time.monotonic()
            if (
                not force
                and _CACHE_PAYLOAD
                and _CACHE_HTTP_URL == endpoint
                and (now - _CACHE_HTTP_AT) < HTTP_TTL_SECONDS
            ):
                return _CACHE_PAYLOAD
            headers = {"Accept": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(endpoint, headers=headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    raw = resp.read().decode("utf-8")
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    _CACHE_PAYLOAD = parsed
                    _CACHE_INDEXES = _rebuild_indexes(parsed)
                    _CACHE_HTTP_URL = endpoint
                    _CACHE_HTTP_AT = now
                    _CACHE_SIG = (endpoint, int(parsed.get("version") or 0), len(raw))
                    return _CACHE_PAYLOAD
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                if _CACHE_PAYLOAD and _CACHE_HTTP_URL == endpoint:
                    return _CACHE_PAYLOAD

        _clear_cache_locked()
        return {}


def is_available() -> bool:
    """是否存在可用且包含标准门店目录的门店关联快照。"""
    snap = load_snapshot()
    return bool(snap and snap.get("stores"))


def _store_hit(st: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": str(st.get("code") or ""),
        "name": str(st.get("name") or ""),
        "region": normalize_region(st.get("region")),
        "status": "mapped",
    }


def resolve_store(raw_name_or_code: str | None) -> dict[str, Any] | None:
    """将任意原始门店名、别名或店编码实时解析为标准门店或状态。

    匹配顺序：
    1. `stores[].code`
    2. `stores[].name`
    3. `normalize_store_name(stores[].name)`
    4. `stores[].aliases`（原值优先，其次 normalize）
    5. `store_mappings`（原值 `raw_name`，其次 normalize，其次 `raw_code`）

    命中标准店或 `status == 'mapped'` 返回 `{"code", "name", "region", "status": "mapped"}`；
    命中 `pending` / `non_store` 返回 `{"code": "", "name": "", "region": "", "status": status}`；
    未命中返回 `None`。
    """
    key = str(raw_name_or_code or "").strip()
    if not key:
        return None
    with _LOCK:
        snap = load_snapshot()
        idx = _CACHE_INDEXES if snap else {}
        if not idx:
            return None

        by_code = idx["by_code"]
        # 1) stores[].code
        if key in by_code:
            return _store_hit(by_code[key])
        # 2) stores[].name
        if key in idx["by_name"]:
            return _store_hit(idx["by_name"][key])
        # 3) normalize(stores[].name)
        nk = normalize_store_name(key)
        if nk and nk in idx["by_norm"]:
            return _store_hit(idx["by_norm"][nk])
        # 4) stores[].aliases（原值与 normalize）
        if key in idx["by_alias"]:
            return _store_hit(idx["by_alias"][key])
        if nk and nk in idx["by_alias_norm"]:
            return _store_hit(idx["by_alias_norm"][nk])
        # 5) store_mappings[raw_name]（原值、normalize 以及 raw_code）
        mp = (
            idx["raw_mappings"].get(key)
            or (idx["norm_mappings"].get(nk) if nk else None)
            or idx["code_mappings"].get(key)
        )
        if isinstance(mp, dict):
            status = str(mp.get("status") or "pending").strip() or "pending"
            tc = str(mp.get("target_code") or "").strip()
            if status == "mapped":
                if tc and tc in by_code:
                    return _store_hit(by_code[tc])
                tname = str(mp.get("target_name") or "").strip()
                treg = normalize_region(mp.get("region"))
                if tc and tname:
                    return {
                        "code": tc,
                        "name": tname,
                        "region": treg,
                        "status": "mapped",
                    }
                return {"code": "", "name": "", "region": "", "status": "pending"}
            if status in ("pending", "non_store"):
                return {"code": "", "name": "", "region": "", "status": status}
            return {"code": "", "name": "", "region": "", "status": status}
        return None


def canonical_store(raw_name_or_code: str | None) -> tuple[str, str, str] | None:
    """仅当解析结果为已关联标准门店（`status == 'mapped'` 且 code/name 非空）时返回 `(code, name, region)`。"""
    res = resolve_store(raw_name_or_code)
    if res and res.get("status") == "mapped" and res.get("code") and res.get("name"):
        return (str(res["code"]), str(res["name"]), str(res.get("region") or ""))
    return None


def list_stores() -> list[dict[str, Any]]:
    """返回当前快照全部在网标准门店副本列表。"""
    with _LOCK:
        snap = load_snapshot()
        return [copy.deepcopy(s) for s in (snap.get("stores") or []) if isinstance(s, dict)]


def list_segments() -> list[dict[str, Any]]:
    """返回当前快照全部门店分群副本列表。"""
    with _LOCK:
        snap = load_snapshot()
        return [copy.deepcopy(seg) for seg in (snap.get("segments") or []) if isinstance(seg, dict)]


def segment_store_names(slug: str) -> set[str]:
    """返回指定分群 `slug` 包含的标准门店名称集合。"""
    sk = str(slug or "").strip()
    if not sk:
        return set()
    with _LOCK:
        snap = load_snapshot()
        if not snap or not _CACHE_INDEXES:
            return set()
        seg = _CACHE_INDEXES["seg_by_slug"].get(sk)
        if not seg:
            return set()
        by_code = _CACHE_INDEXES["by_code"]
        out: set[str] = set()
        for code in seg.get("store_codes") or []:
            st = by_code.get(str(code or "").strip())
            if st and st.get("name"):
                out.add(str(st["name"]))
        return out


def get_store_mappings() -> dict[str, dict[str, Any]]:
    """返回当前快照全部原始门店关联映射副本字典。"""
    with _LOCK:
        snap = load_snapshot()
        raw = snap.get("store_mappings")
        if not isinstance(raw, dict):
            return {}
        return {str(k): copy.deepcopy(v) for k, v in raw.items() if isinstance(v, dict)}

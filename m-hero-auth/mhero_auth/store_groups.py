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
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

from .privacy import mask_phone

DEFAULT_EXPORT_PATH = "/home/ubuntu/m-hero-run/data/store-groups/store_groups.json"
DEFAULT_GROUPS_DB_PATH = "/home/ubuntu/m-hero-run/data/store-groups/store_groups.sqlite3"
DEFAULT_PUBLIC_BASE_URL = "https://sso-after-sales.m-hero.com"
HTTP_TTL_SECONDS = 15.0
_LOCAL_DEV_HOSTS = frozenset({"127.0.0.1", "localhost", "testserver", "::1"})
_URL_DISABLED_VALUES = frozenset({"0", "false", "off", "no", "none"})
_SQLITE_CHUNK_SIZE = 400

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


def _extract_host_name(host_header: str) -> str:
    raw = str(host_header or "").split(",")[0].strip()
    if not raw:
        return ""
    if "://" in raw:
        raw = urllib.parse.urlparse(raw).netloc or raw
    raw = raw.split("/")[0].strip()
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end].lower() if end > 0 else raw.lower()
    return raw.split(":")[0].strip().lower()


def segments_public_base(host_header: str = "") -> str:
    """解析「门店与用户分群」系统访问根地址（网关感知 + 本地开发回退）。"""
    host = _extract_host_name(host_header)
    if host in _LOCAL_DEV_HOSTS:
        groups_url = os.getenv("MHERO_GROUPS_URL", "").strip()
        if groups_url and groups_url.lower() not in _URL_DISABLED_VALUES:
            clean = groups_url.rstrip("/")
            if clean.endswith("/api/v1/export"):
                clean = clean[: -len("/api/v1/export")].rstrip("/")
            if clean:
                return clean
    pub_base = (os.getenv("MHERO_PUBLIC_BASE_URL") or "").strip().rstrip("/") or DEFAULT_PUBLIC_BASE_URL
    return f"{pub_base}/segments"


def owner_profile_url(owner_id: str | None, *, host_header: str = "") -> str:
    """构造车主专属档案页直达链接；`owner_id` 为空时返回空字符串。"""
    val = str(owner_id or "").strip()
    if not val:
        return ""
    return f"{segments_public_base(host_header)}/owners/{urllib.parse.quote(val, safe='')}"


def vehicle_profile_url(vin: str | None, *, host_header: str = "") -> str:
    """构造车辆专属档案页直达链接（自动大写标准化）；`vin` 为空时返回空字符串。"""
    val = str(vin or "").strip().upper()
    if not val:
        return ""
    return f"{segments_public_base(host_header)}/vehicles/{urllib.parse.quote(val, safe='')}"


def _resolve_groups_db_path() -> Path:
    env_raw = os.getenv("MHERO_GROUPS_DB_PATH", "").strip()
    if env_raw:
        return Path(env_raw).expanduser()
    return Path(DEFAULT_GROUPS_DB_PATH)


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        return {str(r[1]) for r in rows}
    except sqlite3.Error:
        return set()


def _iter_chunks(items: list[str], size: int = _SQLITE_CHUNK_SIZE) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def lookup_vehicles_owners(
    vins: Iterable[str] = (),
    owner_ids: Iterable[str] = (),
    *,
    host_header: str = "",
) -> dict[str, dict[str, Any]]:
    """只读批量反查车辆档案与车主档案，返回 `{"by_vin": {...}, "by_owner": {...}}`。

    严格零副作用：禁用、库文件不存在、表缺失或只读锁超时时静默降级返回已查得或空结果，绝不抛出异常。
    """
    empty: dict[str, dict[str, Any]] = {"by_vin": {}, "by_owner": {}}
    if _is_disabled():
        return empty

    db_path = _resolve_groups_db_path()
    try:
        if not db_path.is_file():
            return empty
    except OSError:
        return empty

    clean_vins: list[str] = []
    seen_vins: set[str] = set()
    for v in vins or ():
        s = str(v or "").strip().upper()
        if s and s not in seen_vins:
            seen_vins.add(s)
            clean_vins.append(s)

    clean_owners: list[str] = []
    seen_owners: set[str] = set()
    for oid in owner_ids or ():
        s = str(oid or "").strip()
        if s and s not in seen_owners:
            seen_owners.add(s)
            clean_owners.append(s)

    if not clean_vins and not clean_owners:
        return empty

    by_vin: dict[str, dict[str, Any]] = {}
    by_owner: dict[str, dict[str, Any]] = {}
    conn: sqlite3.Connection | None = None
    try:
        uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row

        va_cols = _table_columns(conn, "vehicle_attribution")
        op_cols = _table_columns(conn, "owner_profiles")
        cs_cols = _table_columns(conn, "canonical_stores")

        raw_vehicles: list[dict[str, str]] = []
        extra_owner_ids: list[str] = []
        extra_seen: set[str] = set(seen_owners)

        if clean_vins and va_cols and "vin" in va_cols:
            def _va_sel(col: str) -> str:
                return f"va.{col}" if col in va_cols else f"'' AS {col}"

            has_cs = bool(cs_cols and "code" in cs_cols and "name" in cs_cols and "target_code" in va_cols)
            cs_join = "LEFT JOIN canonical_stores cs ON cs.code = va.target_code" if has_cs else ""
            cs_name_expr = "COALESCE(cs.name, '') AS cs_name" if has_cs else "'' AS cs_name"

            select_sql = (
                "SELECT "
                f"{_va_sel('vin')}, {_va_sel('plate')}, {_va_sel('owner_id')}, "
                f"{_va_sel('owner_name')}, {_va_sel('owner_name_masked')}, "
                f"{_va_sel('user_id')}, {_va_sel('user_name')}, {_va_sel('user_name_masked')}, "
                f"{_va_sel('aftersales_series')}, {_va_sel('series')}, {_va_sel('model')}, "
                f"{_va_sel('target_code')}, {_va_sel('own_store_code')}, {_va_sel('own_store_name')}, "
                f"{cs_name_expr} "
                f"FROM vehicle_attribution va {cs_join} "
                "WHERE va.vin IN ({placeholders})"
            )
            for chunk in _iter_chunks(clean_vins):
                ph = ",".join("?" for _ in chunk)
                rows = conn.execute(select_sql.format(placeholders=ph), chunk).fetchall()
                for row in rows:
                    vin_u = str(row["vin"] or "").strip().upper()
                    if not vin_u:
                        continue
                    oid = str(row["owner_id"] or "").strip()
                    uid = str(row["user_id"] or "").strip()
                    oname = str(row["owner_name"] or "").strip()
                    uname = str(row["user_name"] or "").strip()
                    if oid and not oname and oid not in extra_seen:
                        extra_seen.add(oid)
                        extra_owner_ids.append(oid)
                    if uid and not uname and uid not in extra_seen:
                        extra_seen.add(uid)
                        extra_owner_ids.append(uid)
                    raw_vehicles.append(
                        {
                            "vin": vin_u,
                            "plate": str(row["plate"] or "").strip(),
                            "owner_id": oid,
                            "owner_name": oname,
                            "owner_name_masked": str(row["owner_name_masked"] or "").strip(),
                            "user_id": uid,
                            "user_name": uname,
                            "user_name_masked": str(row["user_name_masked"] or "").strip(),
                            "aftersales_series": str(row["aftersales_series"] or "").strip(),
                            "series": str(row["series"] or "").strip(),
                            "model": str(row["model"] or "").strip(),
                            "target_code": str(row["target_code"] or "").strip(),
                            "own_store_code": str(row["own_store_code"] or "").strip(),
                            "own_store_name": str(row["own_store_name"] or "").strip(),
                            "cs_name": str(row["cs_name"] or "").strip(),
                        }
                    )

        all_owner_query_ids = clean_owners + extra_owner_ids
        owner_lookup_map: dict[str, dict[str, Any]] = {}
        if all_owner_query_ids and op_cols and "owner_id" in op_cols:
            def _op_sel(col: str) -> str:
                return col if col in op_cols else f"'' AS {col}"

            op_sql = (
                "SELECT "
                f"{_op_sel('owner_id')}, {_op_sel('customer_name')}, {_op_sel('name_masked')}, "
                f"{_op_sel('phone')}, {_op_sel('primary_store_code')}, "
                f"{_op_sel('primary_store_name')}, {_op_sel('primary_region')} "
                "FROM owner_profiles WHERE owner_id IN ({placeholders})"
            )
            for chunk in _iter_chunks(all_owner_query_ids):
                ph = ",".join("?" for _ in chunk)
                rows = conn.execute(op_sql.format(placeholders=ph), chunk).fetchall()
                for row in rows:
                    oid = str(row["owner_id"] or "").strip()
                    if not oid:
                        continue
                    cname = str(row["customer_name"] or "").strip() or str(row["name_masked"] or "").strip()
                    rec = {
                        "owner_id": oid,
                        "customer_name": cname,
                        "phone": mask_phone(row["phone"]),
                        "store_code": str(row["primary_store_code"] or "").strip(),
                        "store_name": str(row["primary_store_name"] or "").strip(),
                        "region": normalize_region(row["primary_region"]),
                        "owner_url": owner_profile_url(oid, host_header=host_header),
                    }
                    owner_lookup_map[oid] = rec
                    if oid in seen_owners:
                        by_owner[oid] = rec

        for rv in raw_vehicles:
            vin_u = rv["vin"]
            oid = rv["owner_id"]
            uid = rv["user_id"]
            oname = rv["owner_name"] or (owner_lookup_map.get(oid, {}).get("customer_name") or "") or rv["owner_name_masked"]
            uname = rv["user_name"] or (owner_lookup_map.get(uid, {}).get("customer_name") or "") or rv["user_name_masked"]
            primary_pid = oid or uid
            primary_pname = (oname or uname) if oid else (uname or oname)
            store_code = rv["target_code"] or rv["own_store_code"]
            store_name = rv["cs_name"] or rv["own_store_name"]
            series = rv["aftersales_series"] or rv["series"]
            by_vin[vin_u] = {
                "vin": vin_u,
                "plate": rv["plate"],
                "owner_id": oid,
                "owner_name": oname,
                "user_id": uid,
                "user_name": uname,
                "primary_person_id": primary_pid,
                "primary_person_name": primary_pname,
                "series": series,
                "model": rv["model"],
                "store_code": store_code,
                "store_name": store_name,
                "owner_url": owner_profile_url(primary_pid, host_header=host_header),
                "vehicle_url": vehicle_profile_url(vin_u, host_header=host_header),
            }
    except (sqlite3.Error, OSError):
        pass
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    return {"by_vin": by_vin, "by_owner": by_owner}

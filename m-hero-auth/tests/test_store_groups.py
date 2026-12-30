"""mhero_auth.store_groups 实时「门店关联」共享客户端单元测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from mhero_auth import store_groups


def _sample_snapshot(*, target_code: str = "MSCHUB002", target_name: str = "猛士汽车武汉光谷用户中心", region: str = "华中区") -> dict:
    return {
        "schema_version": 1,
        "source": "m-hero-groups",
        "version": 1,
        "stores": [
            {
                "code": "MSCHUB002",
                "name": "猛士汽车武汉光谷用户中心",
                "region": "华中1区",
                "aliases": ["武汉光谷体验中心", "猛士武汉光谷店（T）"],
                "segments": ["region-huazhong", "vip-direct"],
            },
            {
                "code": "MSCBJS001",
                "name": "猛士汽车北京朝阳用户中心",
                "region": "华北战区",
                "aliases": ["北京朝阳老店"],
                "segments": ["region-huabei"],
            },
        ],
        "store_mappings": {
            "武汉江夏旧销售店": {
                "raw_code": "OLD_WH_01",
                "target_code": target_code,
                "target_name": target_name,
                "region": region,
                "status": "mapped",
                "source": "manual",
            },
            "武汉测试临时店（试驾预约）": {
                "raw_code": "TMP_01",
                "target_code": "MSCHUB002",
                "target_name": "猛士汽车武汉光谷用户中心",
                "region": "华中区",
                "status": "mapped",
                "source": "manual",
            },
            "待确认新店": {
                "raw_code": "PEND_01",
                "target_code": "",
                "target_name": "",
                "region": "",
                "status": "pending",
            },
            "总部内部群组": {
                "raw_code": "NON_01",
                "target_code": "",
                "target_name": "",
                "region": "",
                "status": "non_store",
            },
        },
        "segments": [
            {
                "slug": "vip-direct",
                "name": "重点直营店",
                "store_codes": ["MSCHUB002"],
            },
            {
                "slug": "region-huabei",
                "name": "华北区",
                "store_codes": ["MSCBJS001"],
            },
        ],
    }


@pytest.fixture(autouse=True)
def _clean_store_groups_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MHERO_GROUPS_EXPORT_PATH", raising=False)
    monkeypatch.delenv("MHERO_GROUPS_DB_PATH", raising=False)
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.delenv("MHERO_GROUPS_URL", raising=False)
    monkeypatch.delenv("MHERO_GROUPS_TOKEN", raising=False)
    store_groups.reset_cache()
    yield
    store_groups.reset_cache()


def test_normalize_helpers():
    assert store_groups.normalize_store_name(" 猛士武汉光谷店（T） ") == "猛士武汉光谷店"
    assert store_groups.normalize_store_name("猛士北京店(t)") == "猛士北京店"
    assert store_groups.normalize_store_name("猛士上海店（试驾预约）") == "猛士上海店"
    assert store_groups.normalize_store_name(None) == ""

    assert store_groups.normalize_region("华中战区") == "华中区"
    assert store_groups.normalize_region("武汉特区") == "华中区"
    assert store_groups.normalize_region("华中1区") == "华中区"
    assert store_groups.normalize_region("华中") == "华中区"
    assert store_groups.normalize_region("华北战区") == "华北区"
    assert store_groups.normalize_region("东北战区") == "华北区"
    assert store_groups.normalize_region("西南区") == "西南区"
    assert store_groups.normalize_region("") == ""


def test_resolve_store_canonical_aliases_mappings_and_statuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    export_file = tmp_path / "store_groups.json"
    export_file.write_text(json.dumps(_sample_snapshot(), ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(export_file))

    assert store_groups.is_available() is True
    sig = store_groups.snapshot_signature()
    assert sig is not None and sig[0] == str(export_file.resolve())

    # 1) 编码、标准名、normalize 标准名
    assert store_groups.canonical_store("MSCHUB002") == ("MSCHUB002", "猛士汽车武汉光谷用户中心", "华中区")
    assert store_groups.canonical_store("猛士汽车北京朝阳用户中心") == ("MSCBJS001", "猛士汽车北京朝阳用户中心", "华北区")
    assert store_groups.canonical_store("猛士汽车武汉光谷用户中心（T）") == ("MSCHUB002", "猛士汽车武汉光谷用户中心", "华中区")

    # 2) stores[].aliases 原值与 normalize
    assert store_groups.canonical_store("武汉光谷体验中心") == ("MSCHUB002", "猛士汽车武汉光谷用户中心", "华中区")
    assert store_groups.canonical_store("猛士武汉光谷店") == ("MSCHUB002", "猛士汽车武汉光谷用户中心", "华中区")

    # 3) store_mappings：原值、normalize、raw_code
    assert store_groups.canonical_store("武汉江夏旧销售店") == ("MSCHUB002", "猛士汽车武汉光谷用户中心", "华中区")
    assert store_groups.canonical_store("OLD_WH_01") == ("MSCHUB002", "猛士汽车武汉光谷用户中心", "华中区")
    assert store_groups.canonical_store("武汉测试临时店") == ("MSCHUB002", "猛士汽车武汉光谷用户中心", "华中区")

    # 4) pending 与 non_store 状态返回精确结构且 canonical_store 返回 None
    assert store_groups.resolve_store("待确认新店") == {"code": "", "name": "", "region": "", "status": "pending"}
    assert store_groups.canonical_store("待确认新店") is None
    assert store_groups.resolve_store("总部内部群组") == {"code": "", "name": "", "region": "", "status": "non_store"}
    assert store_groups.canonical_store("总部内部群组") is None
    assert store_groups.resolve_store("完全未知店") is None

    # 5) 列表与分群查询
    assert len(store_groups.list_stores()) == 2
    assert len(store_groups.list_segments()) == 2
    assert store_groups.segment_store_names("vip-direct") == {"猛士汽车武汉光谷用户中心"}
    assert "武汉江夏旧销售店" in store_groups.get_store_mappings()


def test_hot_reload_on_mtime_change_and_disable_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    export_file = tmp_path / "store_groups.json"
    export_file.write_text(json.dumps(_sample_snapshot(target_code="MSCHUB002"), ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(export_file))

    assert store_groups.canonical_store("武汉江夏旧销售店") == ("MSCHUB002", "猛士汽车武汉光谷用户中心", "华中区")
    sig1 = store_groups.snapshot_signature()

    # 改写映射目标到北京店并确保 mtime_ns 变化 -> 不调用 reset_cache 立即热生效
    updated = _sample_snapshot(target_code="MSCBJS001", target_name="猛士汽车北京朝阳用户中心", region="华北区")
    updated["version"] = 2
    export_file.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")
    st = export_file.stat()
    os.utime(export_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    sig2 = store_groups.snapshot_signature()
    assert sig2 != sig1
    assert store_groups.canonical_store("武汉江夏旧销售店") == ("MSCBJS001", "猛士汽车北京朝阳用户中心", "华北区")

    # 禁用开关彻底隔离
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    assert store_groups.is_available() is False
    assert store_groups.snapshot_signature() is None
    assert store_groups.resolve_store("MSCHUB002") is None
    assert store_groups.list_stores() == []
    assert store_groups.segment_store_names("vip-direct") == set()


def test_http_fallback_when_local_file_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import urllib.request

    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(tmp_path / "nonexistent.json"))
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")
    monkeypatch.setenv("MHERO_GROUPS_TOKEN", "test-groups-tok")

    calls: list[tuple[str, str]] = []

    class _FakeResp:
        def __init__(self, obj: dict):
            self._raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req: urllib.request.Request, timeout: float = 5.0):
        calls.append((req.full_url, req.get_header("Authorization") or ""))
        return _FakeResp(_sample_snapshot())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert store_groups.is_available() is True
    assert store_groups.canonical_store("OLD_WH_01") == ("MSCHUB002", "猛士汽车武汉光谷用户中心", "华中区")
    assert len(calls) == 1
    assert calls[0] == ("http://127.0.0.1:9016/api/v1/export", "Bearer test-groups-tok")


def test_segments_public_base_and_entity_profile_urls(monkeypatch: pytest.MonkeyPatch):
    # 1) 默认网关与空 host_header
    assert store_groups.segments_public_base() == "https://sso-after-sales.m-hero.com/segments"
    assert store_groups.segments_public_base("sso-after-sales.m-hero.com") == "https://sso-after-sales.m-hero.com/segments"
    assert store_groups.owner_profile_url("CUST-001/A") == "https://sso-after-sales.m-hero.com/segments/owners/CUST-001%2FA"
    assert store_groups.vehicle_profile_url("  ldp917test0000001  ") == "https://sso-after-sales.m-hero.com/segments/vehicles/LDP917TEST0000001"
    assert store_groups.owner_profile_url("") == ""
    assert store_groups.owner_profile_url(None) == ""
    assert store_groups.vehicle_profile_url("   ") == ""

    # 2) 自定义 MHERO_PUBLIC_BASE_URL
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://custom.m-hero.example/")
    assert store_groups.segments_public_base() == "https://custom.m-hero.example/segments"
    assert store_groups.owner_profile_url("C100") == "https://custom.m-hero.example/segments/owners/C100"

    # 3) 本地开发 host_header + MHERO_GROUPS_URL
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016/")
    assert store_groups.segments_public_base("127.0.0.1:9005") == "http://127.0.0.1:9016"
    assert store_groups.segments_public_base("localhost:5001") == "http://127.0.0.1:9016"
    assert store_groups.segments_public_base("testserver") == "http://127.0.0.1:9016"
    assert store_groups.vehicle_profile_url("ldp001", host_header="127.0.0.1:9005") == "http://127.0.0.1:9016/vehicles/LDP001"
    # 公网域名仍优先走 MHERO_PUBLIC_BASE_URL/segments
    assert store_groups.segments_public_base("sso-after-sales.m-hero.com") == "https://custom.m-hero.example/segments"
    # MHERO_GROUPS_URL 为关闭值时回退公网域名
    monkeypatch.setenv("MHERO_GROUPS_URL", "off")
    assert store_groups.segments_public_base("127.0.0.1:9005") == "https://custom.m-hero.example/segments"


def test_lookup_vehicles_owners_batch_readonly_and_graceful_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import sqlite3

    # 1) 数据库不存在时静默返回空字典
    missing_db = tmp_path / "missing_groups.sqlite3"
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(missing_db))
    assert store_groups.lookup_vehicles_owners(vins=["LDP0001"], owner_ids=["C001"]) == {"by_vin": {}, "by_owner": {}}

    # 2) 构建合成 store_groups.sqlite3（覆盖 450+ 批处理分片、canonical_stores 优先、owner_profiles 补名、仅 user_id 场景）
    db_file = tmp_path / "store_groups.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE canonical_stores (code TEXT PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE owner_profiles (
            owner_id TEXT PRIMARY KEY,
            customer_name TEXT NOT NULL DEFAULT '',
            name_masked TEXT NOT NULL DEFAULT '',
            phone TEXT NOT NULL DEFAULT '',
            primary_store_code TEXT DEFAULT '',
            primary_store_name TEXT NOT NULL DEFAULT '',
            primary_region TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE vehicle_attribution (
            vin TEXT PRIMARY KEY,
            plate TEXT NOT NULL DEFAULT '',
            owner_id TEXT NOT NULL DEFAULT '',
            owner_name TEXT NOT NULL DEFAULT '',
            owner_name_masked TEXT NOT NULL DEFAULT '',
            user_id TEXT NOT NULL DEFAULT '',
            user_name TEXT NOT NULL DEFAULT '',
            user_name_masked TEXT NOT NULL DEFAULT '',
            aftersales_series TEXT NOT NULL DEFAULT '',
            series TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            target_code TEXT DEFAULT '',
            own_store_code TEXT NOT NULL DEFAULT '',
            own_store_name TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute("INSERT INTO canonical_stores(code, name) VALUES ('MSCHUB002', '猛士汽车武汉光谷用户中心')")
    conn.execute(
        "INSERT INTO owner_profiles VALUES ('C100', '张三', '张*', '13800001001', 'MSCHUB002', '猛士汽车武汉光谷用户中心', '华中1区')"
    )
    conn.execute(
        "INSERT INTO owner_profiles VALUES ('C200', '李四', '李*', '13800001002', 'MSCHUB002', '猛士汽车武汉光谷用户中心', '华中区')"
    )
    conn.execute(
        "INSERT INTO owner_profiles VALUES ('C300', '', '王*', '13800001003', '', '独立门店', '华北区')"
    )
    # 车辆1：有 owner_id 但 vehicle_attribution.owner_name 为空 -> 自动从 owner_profiles 补齐「张三」
    conn.execute(
        "INSERT INTO vehicle_attribution VALUES ('LDP917TEST0000001', '鄂A10001', 'C100', '', '张*', 'C200', '李四', '李*', 'M817', 'M817系列', 'M817 MAX', 'MSCHUB002', 'OLD_WH', '武汉旧店名')"
    )
    # 车辆2：无 owner_id 仅有 user_id -> primary_person_id 回退 user_id，无 canonical_stores 时回退 own_store_name
    conn.execute(
        "INSERT INTO vehicle_attribution VALUES ('LDP917TEST0000002', '鄂A10002', '', '', '', 'C200', '', '', '', 'M917', 'M917增程版', '', 'OWN_01', '武汉光谷体验店')"
    )
    # 批量插入 450 台合成车以验证 >400 分批查询
    bulk_vins = [f"LDP917BULK{i:07d}" for i in range(450)]
    conn.executemany(
        "INSERT INTO vehicle_attribution(vin, plate, owner_id, owner_name, series, model, own_store_code, own_store_name) VALUES (?, ?, 'C100', '张三', 'M817', 'M817', 'MSCHUB002', '光谷店')",
        [(v, f"鄂A{i:05d}") for i, v in enumerate(bulk_vins)],
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(db_file))
    res = store_groups.lookup_vehicles_owners(
        vins=["ldp917test0000001", "LDP917TEST0000002", *bulk_vins, "NOT_FOUND_VIN"],
        owner_ids=["C100", "C300", "MISSING_OID"],
    )
    assert len(res["by_vin"]) == 452
    v1 = res["by_vin"]["LDP917TEST0000001"]
    assert v1["owner_id"] == "C100"
    assert v1["owner_name"] == "张三"
    assert v1["user_id"] == "C200"
    assert v1["user_name"] == "李四"
    assert v1["primary_person_id"] == "C100"
    assert v1["primary_person_name"] == "张三"
    assert v1["series"] == "M817"
    assert v1["store_code"] == "MSCHUB002"
    assert v1["store_name"] == "猛士汽车武汉光谷用户中心"
    assert v1["owner_url"] == "https://sso-after-sales.m-hero.com/segments/owners/C100"
    assert v1["vehicle_url"] == "https://sso-after-sales.m-hero.com/segments/vehicles/LDP917TEST0000001"

    v2 = res["by_vin"]["LDP917TEST0000002"]
    assert v2["owner_id"] == ""
    assert v2["primary_person_id"] == "C200"
    assert v2["primary_person_name"] == "李四"
    assert v2["store_name"] == "武汉光谷体验店"
    assert v2["owner_url"] == "https://sso-after-sales.m-hero.com/segments/owners/C200"

    assert set(res["by_owner"].keys()) == {"C100", "C300"}
    assert res["by_owner"]["C100"]["customer_name"] == "张三"
    assert res["by_owner"]["C100"]["phone"] == "138****1001"
    assert res["by_owner"]["C100"]["region"] == "华中区"
    assert res["by_owner"]["C100"]["owner_url"] == "https://sso-after-sales.m-hero.com/segments/owners/C100"
    assert res["by_owner"]["C300"]["customer_name"] == "王*"
    assert res["by_owner"]["C300"]["phone"] == "138****1003"

    # 3) MHERO_GROUPS_DISABLE=1 时彻底返回空
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    assert store_groups.lookup_vehicles_owners(vins=["LDP917TEST0000001"], owner_ids=["C100"]) == {"by_vin": {}, "by_owner": {}}
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)

    # 4) 损坏库或缺失表时安全降级不抛异常
    bad_db = tmp_path / "corrupt.sqlite3"
    bad_db.write_text("not a sqlite database", encoding="utf-8")
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(bad_db))
    assert store_groups.lookup_vehicles_owners(vins=["LDP917TEST0000001"], owner_ids=["C100"]) == {"by_vin": {}, "by_owner": {}}

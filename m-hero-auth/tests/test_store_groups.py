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

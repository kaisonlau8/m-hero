"""mhero_auth.privacy 统一脱敏模块单元测试（全部使用合成数据）。"""

from __future__ import annotations

from mhero_auth import mask_id_card, mask_phone, mask_sensitive_obj, mask_sensitive_text
from mhero_auth.heroclaw import NotifyConfigStore
from mhero_auth.notify_ui import build_config_payload, handle_save_rule


def test_mask_phone_formats_idempotency_and_non_interference():
    assert mask_phone(None) == ""
    assert mask_phone("") == ""
    assert mask_phone("   ") == ""

    # 多种中国大陆 11 位手机号格式
    assert mask_phone("13812345678") == "138****5678"
    assert mask_phone("+86 138 1234 5678") == "138****5678"
    assert mask_phone("86-138-1234-5678") == "138****5678"
    assert mask_phone("(+86) 139-8765-4321") == "139****4321"
    assert mask_phone("138-1234-5678") == "138****5678"
    assert mask_phone("138 1234 5678") == "138****5678"
    assert mask_phone("13812345678 / 13987654321") == "138****5678 / 139****4321"

    # 严格幂等
    assert mask_phone("138****5678") == "138****5678"
    assert mask_phone(mask_phone("13812345678")) == "138****5678"

    # 绝不误伤 17 位 VIN、工单号、毫秒时间戳、座机号
    assert mask_phone("LDP917TEST0000001") == "LDP917TEST0000001"
    assert mask_phone("LDP13812345678901") == "LDP13812345678901"
    assert mask_phone("RO202613812345678") == "RO202613812345678"
    assert mask_phone("1766916000123") == "1766916000123"
    assert mask_phone("027-88881234") == "027-88881234"


def test_mask_id_card_formats_idempotency_and_non_interference():
    assert mask_id_card(None) == ""
    assert mask_id_card("") == ""

    assert mask_id_card("42010119900101123X") == "420101********123X"
    assert mask_id_card("42010119900101123x") == "420101********123x"
    assert mask_id_card("110105198512310028") == "110105********0028"
    assert mask_id_card("420101 19900101 123X") == "420101********123X"

    # 严格幂等
    assert mask_id_card("420101********123X") == "420101********123X"
    assert mask_id_card(mask_id_card("42010119900101123X")) == "420101********123X"

    # 绝不误伤 17 位 VIN 或非身份证短号
    assert mask_id_card("LDP917TEST0000001") == "LDP917TEST0000001"
    assert mask_id_card("CUST20260001") == "CUST20260001"


def test_mask_sensitive_text_only_masks_phone_and_18digit_id():
    raw = (
        "客户：张三，客户编号：CUST20260001，车牌：鄂A88888，车架号：LDP917TEST0000001，"
        "地址：湖北省武汉市洪山区光谷大道123号，邮箱：zhangsan@example.invalid，"
        "手机：13812345678，备用+86 139-8765-4321，身份证：42010119900101123X，"
        "工单：RO202612300001，时间戳：1766916000123，座机：027-88881234"
    )
    masked = mask_sensitive_text(raw)
    # 手机号与 18 位身份证号全部脱敏
    assert "13812345678" not in masked
    assert "139-8765-4321" not in masked
    assert "42010119900101123X" not in masked
    assert "138****5678" in masked
    assert "139****4321" in masked
    assert "420101********123X" in masked

    # 其余全部数据 100% 保持原样不脱敏
    for preserved in (
        "张三",
        "CUST20260001",
        "鄂A88888",
        "LDP917TEST0000001",
        "湖北省武汉市洪山区光谷大道123号",
        "zhangsan@example.invalid",
        "RO202612300001",
        "1766916000123",
        "027-88881234",
    ):
        assert preserved in masked
    assert mask_sensitive_text(masked) == masked


def test_mask_sensitive_obj_recursive_and_preserves_types_and_urls():
    src = {
        "customer_name": "张三",
        "vin": "LDP917TEST0000001",
        "plate": "鄂A88888",
        "address": "湖北省武汉市光谷大道123号",
        "phone": "13812345678",
        "mobile": "+86 139 8765 4321",
        "id_card": "42010119900101123X",
        "cert_no": "110105198512310028",
        "hotel": "光谷酒店",
        "phone_hash": "a1b2c3d4e5f61381234567890abcdef0",
        "vehicle_url": "https://sso-after-sales.m-hero.com/segments/vehicles/LDP917TEST0000001",
        "notes": ["联系13812345678", ("身份证42010119900101123X", 42)],
        "raw_secret": "13812345678",
    }
    res = mask_sensitive_obj(src, skip_keys=("raw_secret",))
    assert res["customer_name"] == "张三"
    assert res["vin"] == "LDP917TEST0000001"
    assert res["plate"] == "鄂A88888"
    assert res["address"] == "湖北省武汉市光谷大道123号"
    assert res["phone"] == "138****5678"
    assert res["mobile"] == "139****4321"
    assert res["id_card"] == "420101********123X"
    assert res["cert_no"] == "110105********0028"
    assert res["hotel"] == "光谷酒店"
    assert res["phone_hash"] == src["phone_hash"]
    assert res["vehicle_url"] == src["vehicle_url"]
    assert res["notes"][0] == "联系138****5678"
    assert isinstance(res["notes"][1], tuple)
    assert res["notes"][1] == ("身份证420101********123X", 42)
    assert res["raw_secret"] == "13812345678"


def test_notify_ui_masks_external_phone_and_restores_on_edit(tmp_path, monkeypatch):
    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    store = NotifyConfigStore("vip", tmp_path / "vip_privacy.json")
    rule = store.upsert_rule(
        {
            "name": "外部联系人提醒",
            "trigger_type": "vip_task_matched",
            "delivery_mode": "notify",
            "recipient_roles": ["store"],
            "custom_recipients": [{"name": "王外部", "phone": "13812345678"}],
            "title_template": "VIP 保养提醒：{门店名称}",
            "body_template": "客户 {客户姓名} 待跟进",
        },
        actor="张超管",
    )
    # 1) UI payload 绝不暴露明文 11 位手机号
    cfg = build_config_payload(store, can_edit=True)
    ui_rule = next(r for r in cfg["rules"] if r["id"] == rule["id"])
    assert ui_rule["custom_recipients"] == [{"name": "王外部", "phone": "138****5678"}]

    # 2) 前端带着脱敏手机号重新保存该规则时，自动恢复底层真实手机号不报错也不丢号
    status, body = handle_save_rule(
        store,
        {**ui_rule, "name": "外部联系人提醒-改名"},
        can_edit=True,
        actor="张超管",
    )
    assert status == 200 and body["ok"] is True
    stored = store.get_rule(rule["id"])
    assert stored["custom_recipients"] == [{"name": "王外部", "phone": "13812345678"}]

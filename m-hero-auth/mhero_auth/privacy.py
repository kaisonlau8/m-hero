"""全平台统一敏感信息脱敏模块（零第三方依赖，仅依赖 Python 标准库）。

全平台统一规范：
- 仅对「中国大陆 11 位手机号」与「18 位居民身份证号」执行脱敏：
  - 手机号：`138****5678`（保留前 3 后 4，中间 4 位 `*`）
  - 18 位身份证号：`420101********123X`（保留前 6 后 4，中间 8 位 `*`）
- 所有其他业务数据（姓名、17 位 VIN/车架号、车牌号、客户地址、客户编号、邮箱、门店名、企业名、日期、URL 等）
  保持 100% 原样不做脱敏。
- 所有脱敏函数严格幂等，且绝不误伤 17 位 VIN、工单号、时间戳、座机号或 URL。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

# 自由文本及显式列中的中国大陆 11 位手机号（支持 +86/86-/(+86)、空格/连字符分隔，防误伤长数字串与 17 位 VIN）
_PHONE_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"(?:\(\+?86\)\s*|\+?86[\s-]?)?"
    r"(1[3-9]\d)[\s-]?\d{4}[\s-]?(\d{4})"
    r"(?![0-9A-Za-z])"
)

# 明确身份证列的 18 位身份证号（全串匹配，允许中间少量空格或连字符）
_EXPLICIT_ID_CARD_RE = re.compile(r"^\d{17}[\dXx]$")
_MASKED_ID_CARD_RE = re.compile(r"^\d{6}\*{6,8}\d{3}[\dXx]$")

# 自由文本中的 18 位居民身份证号（含 18/19/20 世纪合法出生年月日校验，防误伤 17 位 VIN 与普通长流水号）
_ID_CARD_TEXT_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"([1-9]\d{5})"
    r"((?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))"
    r"(\d{3}[\dXx])"
    r"(?![0-9A-Za-z])"
)

_ID_CARD_KEY_TOKENS = (
    "id_card",
    "idcard",
    "id_no",
    "idno",
    "id_number",
    "cert_no",
    "cert_num",
    "identity_no",
    "identity_card",
    "身份证",
    "证件号",
    "证件号码",
)
_EXACT_TEL_KEYS = frozenset({"tel", "telephone", "tel_no", "tel_num"})
_URL_KEY_SUFFIXES = ("url", "href", "uri", "link")


def _is_phone_key(key: str) -> bool:
    k = str(key or "").strip()
    if not k:
        return False
    kl = k.lower()
    if "hash" in kl:
        return False
    if "phone" in kl or "mobile" in kl or "手机" in k or "电话" in k:
        return True
    if kl in _EXACT_TEL_KEYS or kl.endswith(("_tel", "_telephone")) or kl.startswith(("tel_", "telephone_")):
        return True
    return False


def _is_id_card_key(key: str) -> bool:
    k = str(key or "").strip()
    if not k:
        return False
    kl = k.lower()
    return any(tok in kl or tok in k for tok in _ID_CARD_KEY_TOKENS)


def _is_url_key(key: str) -> bool:
    kl = str(key or "").strip().lower()
    return any(kl == suf or kl.endswith("_" + suf) for suf in _URL_KEY_SUFFIXES)


def mask_phone(value: Any) -> str:
    """脱敏中国大陆 11 位手机号为 `138****5678`（支持多号、+86/分隔符、幂等且不误伤 17 位 VIN/时间戳/座机）。"""
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    return _PHONE_RE.sub(r"\1****\2", raw)


def mask_id_card(value: Any) -> str:
    """脱敏 18 位中国大陆身份证号为前 6 后 4（`420101********123X`），严格幂等且不误伤 17 位 VIN。"""
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    if _MASKED_ID_CARD_RE.fullmatch(raw):
        return raw
    if _EXPLICIT_ID_CARD_RE.fullmatch(raw):
        return f"{raw[:6]}********{raw[-4:]}"
    compact = re.sub(r"[\s-]+", "", raw)
    if len(raw) <= 22 and _EXPLICIT_ID_CARD_RE.fullmatch(compact):
        return f"{compact[:6]}********{compact[-4:]}"
    # 混合文本兜底（先 18 位身份证，再 11 位手机号）
    return mask_sensitive_text(raw)


def mask_sensitive_text(value: Any) -> str:
    """对任意自由文本仅脱敏 18 位居民身份证号与 11 位中国大陆手机号，其余所有内容 100% 保持原样。"""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    text = _ID_CARD_TEXT_RE.sub(r"\1********\3", text)
    text = _PHONE_RE.sub(r"\1****\2", text)
    return text


def mask_sensitive_obj(obj: Any, *, skip_keys: Iterable[str] = ()) -> Any:
    """递归脱敏 dict/list/tuple 中的手机号与 18 位身份证号，保留其余全部字段与结构类型不变。"""
    skip_set = {str(k) for k in (skip_keys or ())}
    return _mask_obj_inner(obj, skip_set)


def _mask_obj_inner(obj: Any, skip_set: set[str]) -> Any:
    if isinstance(obj, str):
        return mask_sensitive_text(obj)
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks in skip_set:
                out[k] = v
            elif isinstance(v, str):
                if _is_url_key(ks) and v.startswith(("http://", "https://", "/")):
                    out[k] = mask_sensitive_text(v) if (_PHONE_RE.search(v) or _ID_CARD_TEXT_RE.search(v)) else v
                elif _is_id_card_key(ks):
                    out[k] = mask_id_card(v)
                elif _is_phone_key(ks):
                    out[k] = mask_phone(v)
                else:
                    out[k] = mask_sensitive_text(v)
            else:
                out[k] = _mask_obj_inner(v, skip_set)
        return out
    if isinstance(obj, list):
        return [_mask_obj_inner(item, skip_set) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_mask_obj_inner(item, skip_set) for item in obj)
    return obj


__all__ = [
    "mask_id_card",
    "mask_phone",
    "mask_sensitive_obj",
    "mask_sensitive_text",
]

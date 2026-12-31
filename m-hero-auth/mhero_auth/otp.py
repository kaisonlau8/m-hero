"""飞书登录验证码（OTP）安全存储、防刷限流与一次性消费引擎。

安全约束：
- 6 位安全随机数字码（secrets.randbelow），服务端仅存 HMAC-SHA256 摘要，绝不落盘或记录明文验证码；
- 5 分钟（300 秒）有效、单手机号 60 秒发送冷却、单手机号每小时上限 10 次、同 IP 每小时上限 30 次；
- 单码最多试错 5 次立即作废，验证成功用后即焚；
- 原子文件落盘（0600 权限 + fcntl.flock + mkstemp 替换），跨进程安全；未配置文件路径时支持内存模式（供单测）。
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from typing import Any, Callable

_RE_CN_MOBILE = re.compile(r"^1[3-9]\d{9}$")
_RE_CODE_6 = re.compile(r"^\d{6}$")


def normalize_cn_mobile(raw: Any) -> str:
    """将任意格式手机号归一化为纯 11 位中国大陆手机号；非法则返回空串。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    digits = re.sub(r"[\s\-()（）.+]", "", s)
    if len(digits) == 13 and digits.startswith("86"):
        digits = digits[2:]
    return digits if _RE_CN_MOBILE.fullmatch(digits) else ""


def otp_store_path(env: dict[str, str] | None = None, *, overrides_file: str | None = None) -> str:
    """解析 OTP 持久化文件路径：MHERO_AUTH_OTP_FILE -> 与 ROLE_OVERRIDES_FILE 同目录 auth-otp.json -> 空。"""
    e = os.environ if env is None else env
    explicit = (e.get("MHERO_AUTH_OTP_FILE") or "").strip()
    if explicit:
        return explicit
    ov = (overrides_file if overrides_file is not None else (e.get("MHERO_AUTH_ROLE_OVERRIDES_FILE") or "")).strip()
    if ov:
        return os.path.join(os.path.dirname(os.path.abspath(ov)), "auth-otp.json")
    return ""


def generate_otp_code() -> str:
    """生成 6 位密码学安全随机数字验证码。"""
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(secret: str, phone: str, code: str, *, purpose: str = "") -> str:
    """计算 HMAC-SHA256 摘要，避免明文验证码落盘；按用途隔离以防跨场景重放。"""
    if not secret:
        raise ValueError("OTP signing secret is required")
    p = str(purpose or "").strip()
    if not p or p == "login":
        raw = f"mhero-otp:{phone}:{code}"
    else:
        raw = f"mhero-otp:{p}:{phone}:{code}"
    return hmac.new(secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()


class OtpError(Exception):
    def __init__(
        self,
        message: str,
        *,
        code: str = "otp_error",
        status: int = 400,
        retry_after: int = 0,
        remaining_attempts: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.retry_after = int(retry_after)
        self.remaining_attempts = remaining_attempts


class OtpStore:
    """跨进程安全的飞书 OTP 挑战与限流存储（仅存 HMAC 摘要，不存明文码）。"""

    def __init__(
        self,
        secret: str,
        path: str = "",
        *,
        ttl_seconds: int = 300,
        cooldown_seconds: int = 60,
        max_phone_per_hour: int = 10,
        max_ip_per_hour: int = 30,
        max_attempts: int = 5,
        max_password_failures: int = 5,
        password_lock_seconds: int = 900,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not secret:
            raise ValueError("OtpStore requires non-empty secret")
        self.secret = secret
        self.path = str(path or "").strip()
        self.ttl_seconds = int(ttl_seconds)
        self.cooldown_seconds = int(cooldown_seconds)
        self.max_phone_per_hour = int(max_phone_per_hour)
        self.max_ip_per_hour = int(max_ip_per_hour)
        self.max_attempts = int(max_attempts)
        self.max_password_failures = int(max_password_failures)
        self.password_lock_seconds = int(password_lock_seconds)
        self.clock = clock
        self._lock = threading.RLock()
        self._mem: dict[str, Any] = {"challenges": {}, "phone_hits": {}, "ip_hits": {}, "pw_failures": {}, "pw_ip_hits": {}}

    @staticmethod
    def _empty_doc() -> dict[str, Any]:
        return {"challenges": {}, "phone_hits": {}, "ip_hits": {}, "pw_failures": {}, "pw_ip_hits": {}}

    @staticmethod
    def _pw_key(identifier: str) -> str:
        raw = str(identifier or "").strip()
        if not raw:
            return ""
        mob = normalize_cn_mobile(raw)
        return mob if mob else raw.lower()

    def _prune(self, doc: dict[str, Any], now: float) -> None:
        hour_ago = now - 3600.0
        ch = doc.get("challenges")
        if isinstance(ch, dict):
            for k in list(ch.keys()):
                rec = ch.get(k)
                if not isinstance(rec, dict):
                    ch.pop(k, None)
                    continue
                exp = float(rec.get("exp") or 0)
                sent_at = float(rec.get("sent_at") or 0)
                # 保留已过期记录 1 小时以便区分「验证码已过期」与「未获取」，超 1 小时后彻底清理
                if exp <= now and (now - sent_at) >= 3600.0:
                    ch.pop(k, None)
        else:
            doc["challenges"] = {}

        for bucket_key in ("phone_hits", "ip_hits"):
            bucket = doc.get(bucket_key)
            if not isinstance(bucket, dict):
                doc[bucket_key] = {}
                continue
            for k in list(bucket.keys()):
                ts_list = [float(t) for t in (bucket.get(k) or []) if float(t) > hour_ago]
                if ts_list:
                    bucket[k] = ts_list
                else:
                    bucket.pop(k, None)

        pw_window = float(self.password_lock_seconds)
        pw_fail = doc.get("pw_failures")
        if isinstance(pw_fail, dict):
            for k in list(pw_fail.keys()):
                rec = pw_fail.get(k)
                if not isinstance(rec, dict):
                    pw_fail.pop(k, None)
                    continue
                lock_until = float(rec.get("lock_until") or 0)
                last_fail = float(rec.get("last_fail") or 0)
                if lock_until <= now and (now - last_fail) >= pw_window:
                    pw_fail.pop(k, None)
        else:
            doc["pw_failures"] = {}

        pw_ip = doc.get("pw_ip_hits")
        if isinstance(pw_ip, dict):
            cutoff = now - pw_window
            for k in list(pw_ip.keys()):
                ts_list = [float(t) for t in (pw_ip.get(k) or []) if float(t) > cutoff]
                if ts_list:
                    pw_ip[k] = ts_list
                else:
                    pw_ip.pop(k, None)
        else:
            doc["pw_ip_hits"] = {}

    def _with_doc(self, fn: Callable[[dict[str, Any], float], Any], *, write: bool = True) -> Any:
        now = float(self.clock())
        with self._lock:
            if not self.path:
                doc = copy.deepcopy(self._mem)
                self._prune(doc, now)
                res = fn(doc, now)
                if write:
                    self._mem = doc
                return res

            abs_p = os.path.abspath(self.path)
            parent = os.path.dirname(abs_p)
            os.makedirs(parent, exist_ok=True)
            with open(abs_p + ".lock", "a", encoding="utf-8") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                try:
                    with open(abs_p, encoding="utf-8") as f:
                        raw = json.load(f)
                    doc = raw if isinstance(raw, dict) else self._empty_doc()
                except (FileNotFoundError, ValueError, OSError):
                    doc = self._empty_doc()
                self._prune(doc, now)
                res = fn(doc, now)
                if write:
                    fd, tmp = tempfile.mkstemp(prefix=".otp-", dir=parent)
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as f:
                            json.dump(doc, f, ensure_ascii=False, sort_keys=True)
                        os.chmod(tmp, 0o600)
                        os.replace(tmp, abs_p)
                    except BaseException:
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
                        raise
                return res

    @staticmethod
    def _challenge_key(clean_phone: str, purpose: str = "") -> str:
        p = str(purpose or "").strip()
        if not p or p == "login":
            return clean_phone
        return f"{p}:{clean_phone}"

    def check_can_send(self, phone: str, *, client_ip: str = "", purpose: str = "") -> str:
        """校验手机号合法性、60 秒冷却（按用途隔离）、单号每小时 10 次与同 IP 每小时 30 次限流；通过返回归一化 11 位手机号。"""
        clean = normalize_cn_mobile(phone)
        if not clean:
            raise OtpError("请输入有效的 11 位手机号", code="invalid_phone", status=400)
        ip = str(client_ip or "").strip()
        ch_key = self._challenge_key(clean, purpose)

        def _check(doc: dict[str, Any], now: float) -> str:
            rec = doc["challenges"].get(ch_key)
            if isinstance(rec, dict):
                sent_at = float(rec.get("sent_at") or 0)
                elapsed = now - sent_at
                if elapsed < self.cooldown_seconds:
                    rem = max(1, int(self.cooldown_seconds - elapsed + 0.999))
                    raise OtpError(
                        f"发送过于频繁，请 {rem} 秒后重试",
                        code="cooldown",
                        status=429,
                        retry_after=rem,
                    )
            phone_hits = doc["phone_hits"].get(clean) or []
            if len(phone_hits) >= self.max_phone_per_hour:
                raise OtpError(
                    "该手机号获取验证码次数已达上限，请 1 小时后再试",
                    code="phone_rate_limit",
                    status=429,
                    retry_after=3600,
                )
            if ip:
                ip_hits = doc["ip_hits"].get(ip) or []
                if len(ip_hits) >= self.max_ip_per_hour:
                    raise OtpError(
                        "当前网络请求过于频繁，请稍后再试",
                        code="ip_rate_limit",
                        status=429,
                        retry_after=600,
                    )
            return clean

        return self._with_doc(_check, write=False)

    def record_challenge(
        self,
        phone: str,
        code: str,
        *,
        client_ip: str = "",
        feishu_name: str = "",
        open_id: str = "",
        purpose: str = "",
    ) -> dict[str, Any]:
        """落盘保存验证码 HMAC 摘要（严禁落明文码）并累计限流计数。"""
        clean = normalize_cn_mobile(phone)
        if not clean:
            raise OtpError("请输入有效的 11 位手机号", code="invalid_phone", status=400)
        code_s = str(code or "").strip()
        if not _RE_CODE_6.fullmatch(code_s):
            raise OtpError("验证码格式不正确", code="invalid_code", status=400)
        digest = hash_otp(self.secret, clean, code_s, purpose=purpose)
        ch_key = self._challenge_key(clean, purpose)
        ip = str(client_ip or "").strip()
        clean_name = str(feishu_name or "").strip()[:60]
        clean_oid = str(open_id or "").strip()[:120]

        def _write(doc: dict[str, Any], now: float) -> dict[str, Any]:
            exp = now + self.ttl_seconds
            doc["challenges"][ch_key] = {
                "hmac": digest,
                "exp": exp,
                "sent_at": now,
                "attempts": 0,
                "feishu_name": clean_name,
                "open_id": clean_oid,
            }
            doc["phone_hits"].setdefault(clean, []).append(now)
            if ip:
                doc["ip_hits"].setdefault(ip, []).append(now)
            return {"phone": clean, "exp": exp, "cooldown": self.cooldown_seconds, "ttl_seconds": self.ttl_seconds}

        return self._with_doc(_write, write=True)

    def verify_challenge(self, phone: str, code: str, *, purpose: str = "") -> dict[str, Any]:
        """一次性校验验证码：通过立即作废并返回缓存的飞书姓名与 open_id；错误累计，满 5 次立即作废。"""
        clean = normalize_cn_mobile(phone)
        if not clean:
            raise OtpError("请输入有效的 11 位手机号", code="invalid_phone", status=400)
        code_s = re.sub(r"\s+", "", str(code or ""))
        if not _RE_CODE_6.fullmatch(code_s):
            raise OtpError("请输入 6 位数字验证码", code="invalid_code", status=400)
        got_digest = hash_otp(self.secret, clean, code_s, purpose=purpose)
        ch_key = self._challenge_key(clean, purpose)

        def _verify(doc: dict[str, Any], now: float) -> tuple[dict[str, Any] | None, OtpError | None]:
            rec = doc["challenges"].get(ch_key)
            if not isinstance(rec, dict) or not rec.get("hmac"):
                return None, OtpError("验证码已失效或尚未获取，请重新获取", code="missing", status=400)
            if float(rec.get("exp") or 0) <= now:
                # 过期保留 sent_at 仅用于冷却校验，抹除 hmac 防止重放
                rec["hmac"] = ""
                return None, OtpError("验证码已过期，请重新获取", code="expired", status=400)
            expected = str(rec.get("hmac") or "")
            if hmac.compare_digest(expected, got_digest):
                feishu_name = str(rec.get("feishu_name") or "")
                open_id = str(rec.get("open_id") or "")
                # 消费后立刻清除 hmac（保留 sent_at 仅防紧接绕过冷却重发，若超出冷却自然被 prune 清理）
                rec["hmac"] = ""
                rec["exp"] = 0
                return {"ok": True, "phone": clean, "feishu_name": feishu_name, "open_id": open_id}, None

            attempts = int(rec.get("attempts") or 0) + 1
            rec["attempts"] = attempts
            rem = max(0, self.max_attempts - attempts)
            if attempts >= self.max_attempts:
                rec["hmac"] = ""
                rec["exp"] = 0
                return None, OtpError(
                    "验证码输错次数过多，已失效，请重新获取",
                    code="max_attempts",
                    status=400,
                    remaining_attempts=0,
                )
            return None, OtpError(
                f"验证码不正确，还可重试 {rem} 次",
                code="wrong_code",
                status=400,
                remaining_attempts=rem,
            )

        res, err = self._with_doc(_verify, write=True)
        if err is not None:
            raise err
        assert res is not None
        return res

    # ------------------------------------------------------------------ 密码登录防爆破限流（连续错 5 次锁定 15 分钟）
    def check_password_rate_limit(self, identifier: str, ip: str = "") -> None:
        key = self._pw_key(identifier)
        client_ip = str(ip or "").strip()

        def _check(doc: dict[str, Any], now: float) -> None:
            if key:
                rec = doc["pw_failures"].get(key)
                if isinstance(rec, dict):
                    lock_until = float(rec.get("lock_until") or 0)
                    if lock_until > now:
                        rem_sec = max(1, int(lock_until - now + 0.999))
                        rem_min = max(1, (rem_sec + 59) // 60)
                        raise OtpError(
                            f"密码连续输错次数过多，账号已暂时锁定，请 {rem_min} 分钟后再试",
                            code="password_locked",
                            status=429,
                            retry_after=rem_sec,
                            remaining_attempts=0,
                        )
            if client_ip:
                ip_hits = doc["pw_ip_hits"].get(client_ip) or []
                if len(ip_hits) >= max(20, self.max_password_failures * 4):
                    raise OtpError(
                        "当前网络密码尝试过于频繁，请稍后再试",
                        code="password_ip_locked",
                        status=429,
                        retry_after=self.password_lock_seconds,
                    )

        self._with_doc(_check, write=False)

    def record_password_failure(self, identifier: str, ip: str = "") -> dict[str, Any]:
        key = self._pw_key(identifier)
        client_ip = str(ip or "").strip()

        def _record(doc: dict[str, Any], now: float) -> dict[str, Any]:
            if client_ip:
                doc["pw_ip_hits"].setdefault(client_ip, []).append(now)
            if not key:
                return {"locked": False, "remaining_attempts": self.max_password_failures, "retry_after": 0}
            rec = doc["pw_failures"].get(key)
            if not isinstance(rec, dict) or (float(rec.get("lock_until") or 0) <= now and (now - float(rec.get("last_fail") or 0)) >= self.password_lock_seconds):
                rec = {"count": 0, "lock_until": 0.0, "last_fail": now}
            # 若此前已锁定且锁期刚过，重新计数
            if float(rec.get("lock_until") or 0) > 0 and float(rec.get("lock_until") or 0) <= now:
                rec = {"count": 0, "lock_until": 0.0, "last_fail": now}
            count = int(rec.get("count") or 0) + 1
            rec["count"] = count
            rec["last_fail"] = now
            if count >= self.max_password_failures:
                rec["lock_until"] = now + self.password_lock_seconds
                doc["pw_failures"][key] = rec
                return {"locked": True, "remaining_attempts": 0, "retry_after": self.password_lock_seconds}
            doc["pw_failures"][key] = rec
            return {
                "locked": False,
                "remaining_attempts": max(0, self.max_password_failures - count),
                "retry_after": 0,
            }

        return self._with_doc(_record, write=True)

    def clear_password_failures(self, identifier: str) -> None:
        key = self._pw_key(identifier)
        if not key:
            return

        def _clear(doc: dict[str, Any], _now: float) -> None:
            doc["pw_failures"].pop(key, None)

        self._with_doc(_clear, write=True)

"""Server-side Casdoor admin API client, pinned to ONE organization (mhero).

Credential = a dedicated org-admin Casdoor user (`mhero/svc-accounts`, isAdmin in org mhero only) + a dedicated
application `mhero-account-admin` that has the `password` grant. Casdoor itself refuses anything outside the org
("Unauthorized operation" — verified against Casdoor 4.18), and this client additionally pins `owner` to the org.

The credential file is JSON {"client_id","client_secret","username","password"}; it MUST be mode 600 (we refuse to read it
otherwise) and it is never logged or returned. Used only by server code (hub account page, reportdb identity page).
"""
from __future__ import annotations

import base64
import json
import os
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .core import APP_IDS, APP_ROLE_PREFIX

ROLE_ADMIN, ROLE_SUPERVISOR, ROLE_STORE = "admin", "supervisor", "store"
ROLE_READONLY_ADMIN = "readonly-admin"


class CasdoorError(Exception):
    pass


def load_credential(path: str) -> dict:
    st = os.stat(path)
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise CasdoorError(f"credential file {path} must not be readable by group/others (chmod 600)")
    d = json.load(open(path, encoding="utf-8"))
    for k in ("client_id", "client_secret", "username", "password"):
        if not d.get(k):
            raise CasdoorError(f"credential file is missing {k}")
    return d


class CasdoorAdmin:
    def __init__(self, base_url: str, org: str, cred: dict, *, timeout: float = 8.0, clock=time.time):
        if not org:
            raise CasdoorError("org is required")
        self.base, self.org, self._cred, self.timeout, self.clock = base_url.rstrip("/"), org, cred, timeout, clock
        self._tok = ("", 0.0)
        self._lock = threading.RLock()       # role membership is read-modify-write: serialize writers in this process

    @classmethod
    def from_env(cls, env: dict | None = None) -> "CasdoorAdmin | None":
        e = os.environ if env is None else env
        path = e.get("MHERO_ADMIN_CRED_FILE", "")
        base = e.get("MHERO_ADMIN_API_BASE") or e.get("MHERO_AUTH_INTERNAL_ISSUER") or e.get("MHERO_AUTH_ISSUER", "")
        if not path or not base:
            return None
        return cls(base, e.get("MHERO_AUTH_ORG", "mhero"), load_credential(path))

    # -- http
    def _raw(
        self,
        method: str,
        path: str,
        *,
        query: dict | None = None,
        body=None,
        form: dict | None = None,
        token: str = "",
        basic_auth: tuple[str, str] | None = None,
    ) -> dict:
        url = self.base + path + (("?" + urllib.parse.urlencode(query)) if query else "")
        data, headers = None, {}
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        elif form is not None:
            data, headers["Content-Type"] = urllib.parse.urlencode(form).encode(), "application/x-www-form-urlencoded"
        if basic_auth is not None:
            raw_pair = f"{basic_auth[0]}:{basic_auth[1]}".encode("utf-8")
            headers["Authorization"] = "Basic " + base64.b64encode(raw_pair).decode("ascii")
        elif token:
            headers["Authorization"] = "Bearer " + token
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers, method=method), timeout=self.timeout) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            try:
                return json.loads(exc.read().decode())
            except Exception:
                raise CasdoorError(f"Casdoor HTTP {exc.code} on {path}")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise CasdoorError(f"Casdoor unreachable ({type(exc).__name__})")

    def _token(self) -> str:
        with self._lock:
            if self._tok[0] and self._tok[1] > self.clock() + 60:
                return self._tok[0]
            c = self._cred
            r = self._raw("POST", "/api/login/oauth/access_token", form={
                "grant_type": "password", "client_id": c["client_id"], "client_secret": c["client_secret"],
                "username": c["username"], "password": c["password"], "scope": "openid"})
            if not r.get("access_token"):
                raise CasdoorError("admin credential rejected by Casdoor")
            self._tok = (r["access_token"], self.clock() + float(r.get("expires_in") or 3600))
            return self._tok[0]

    def _api(self, method: str, path: str, *, query: dict | None = None, body=None, form: dict | None = None):
        r = self._raw(method, path, query=query, body=body, form=form, token=self._token())
        if r.get("status") != "ok":
            raise CasdoorError(str(r.get("msg") or "Casdoor error")[:200])
        return r.get("data")

    def _uid(self, name: str) -> str:
        if not name or "/" in name:
            raise CasdoorError("bad user name")
        return f"{self.org}/{name}"

    # -- reads
    def list_users(self) -> list[dict]:
        return self._api("GET", "/api/get-users", query={"owner": self.org}) or []

    def get_user(self, name: str) -> dict | None:
        return self._api("GET", "/api/get-user", query={"id": self._uid(name)})

    def list_roles(self) -> dict[str, dict]:
        return {r["name"]: r for r in (self._api("GET", "/api/get-roles", query={"owner": self.org}) or [])}

    def check_password(self, username: str, password: str) -> bool:
        """服务端校验用户密码（POST /api/check-user-password，HTTP Basic 鉴权，严禁记录密码明文）。"""
        uname = str(username or "").strip()
        pw = str(password or "")
        if not uname or "/" in uname or not pw:
            return False
        r = self._raw(
            "POST",
            "/api/check-user-password",
            body={"owner": self.org, "name": uname, "password": pw},
            basic_auth=(self._cred["client_id"], self._cred["client_secret"]),
        )
        return bool(isinstance(r, dict) and r.get("status") == "ok")

    # -- writes
    def ensure_role(self, role_name: str, display_name: str = "") -> bool:
        """Idempotently ensure a single Casdoor role exists in this org. Returns True if created."""
        with self._lock:
            have = self.list_roles()
            if role_name in have:
                return False
            self._api("POST", "/api/add-role", body={
                "owner": self.org, "name": role_name, "displayName": display_name or role_name,
                "users": [], "groups": [], "roles": [], "domains": [], "isEnabled": True,
            })
            return True

    def ensure_roles(self, prefix: str = "mhero-") -> list[str]:
        have, made = self.list_roles(), []
        want = {prefix + ROLE_ADMIN: "超级管理员", prefix + ROLE_READONLY_ADMIN: "只读管理员",
                prefix + ROLE_SUPERVISOR: "督导", prefix + ROLE_STORE: "门店",
                **{f"{prefix}{APP_ROLE_PREFIX}{a}": f"系统权限：{a}" for a in APP_IDS}}
        for name, disp in want.items():
            if name not in have:
                self._api("POST", "/api/add-role", body={"owner": self.org, "name": name, "displayName": disp, "users": [],
                                                        "groups": [], "roles": [], "domains": [], "isEnabled": True})
                made.append(name)
        return made

    def set_membership(self, role: str, user: str, present: bool) -> bool:
        """Idempotent. Returns True when something changed."""
        with self._lock:
            r = self.list_roles().get(role)
            if r is None:
                if role.endswith("-" + ROLE_STORE) or role == ROLE_STORE:
                    if not present:
                        return False
                    self.ensure_role(role, "门店")
                    r = self.list_roles().get(role)
                if r is None:
                    raise CasdoorError(f"role {role} does not exist (run the bootstrap)")
            uid = self._uid(user)
            users = list(r.get("users") or [])
            if present == (uid in users):
                return False
            r["users"] = [u for u in users if u != uid] + ([uid] if present else [])
            self._api("POST", "/api/update-role", query={"id": f"{self.org}/{role}"}, body=r)
            return True

    def add_user(
        self,
        name: str,
        display: str,
        password: str,
        *,
        need_update_password: bool = True,
        email: str = "",
        phone: str = "",
        country_code: str = "CN",
    ) -> None:
        body = {
            "owner": self.org,
            "name": name,
            "displayName": display or name,
            "password": password,
            "type": "normal-user",
            "email": email,
            "signupApplication": "mhero-sso",
            "needUpdatePassword": bool(need_update_password),
        }
        if phone:
            body["phone"] = phone
            if country_code:
                body["countryCode"] = country_code
        self._api("POST", "/api/add-user", body=body)

    def update_user_contact(
        self,
        name: str,
        *,
        phone: str | None = None,
        country_code: str | None = None,
        display_name: str | None = None,
    ) -> bool:
        """无损回填已有账号缺失的手机号、区号或姓名字段（绝不改动密码、角色或停用状态）。"""
        u = self.get_user(name)
        if u is None:
            return False
        cols: list[str] = []
        if phone is not None:
            u["phone"] = phone
            cols.append("phone")
        if country_code is not None:
            u["countryCode"] = country_code
            cols.append("country_code")
        if display_name is not None:
            u["displayName"] = display_name
            cols.append("display_name")
        if not cols:
            return False
        self._api("POST", "/api/update-user", query={"id": self._uid(name), "columns": ",".join(cols)}, body=u)
        return True

    def set_password(self, name: str, password: str, *, need_update_password: bool = True) -> None:
        """Admin-set password (old password blank is allowed for org admins) + force change at next login."""
        self._api("POST", "/api/set-password", form={"userOwner": self.org, "userName": name, "oldPassword": "", "newPassword": password})
        u = self.get_user(name)
        if u is not None:
            u["needUpdatePassword"] = bool(need_update_password)
            self._api("POST", "/api/update-user", query={"id": self._uid(name), "columns": "need_update_password"}, body=u)

    def set_forbidden(self, name: str, forbidden: bool) -> None:
        u = self.get_user(name)
        if u is None:
            raise CasdoorError("user not found")
        u["isForbidden"] = bool(forbidden)
        self._api("POST", "/api/update-user", query={"id": self._uid(name), "columns": "is_forbidden"}, body=u)

    def set_display(self, name: str, display: str) -> None:
        u = self.get_user(name)
        if u is None:
            raise CasdoorError("user not found")
        u["displayName"] = display
        self._api("POST", "/api/update-user", query={"id": self._uid(name), "columns": "display_name"}, body=u)

    def rename_user(
        self,
        old_name: str,
        new_name: str,
        *,
        phone: str | None = None,
        country_code: str = "CN",
    ) -> None:
        """原子重命名 Casdoor 用户并同步迁移其所有角色成员资格（绝不包含 password 列以保留原密码哈希）。"""
        with self._lock:
            old_n = str(old_name or "").strip()
            new_n = str(new_name or "").strip()
            old_uid = self._uid(old_n)
            new_uid = self._uid(new_n)
            u = self.get_user(old_n)
            if u is None:
                raise CasdoorError("user not found")
            if old_n == new_n:
                if phone is not None:
                    self.update_user_contact(old_n, phone=phone, country_code=country_code)
                return
            if self.get_user(new_n) is not None:
                raise CasdoorError("target user already exists")
            u["name"] = new_n
            if phone is not None:
                u["phone"] = phone
                u["countryCode"] = country_code
                cols = "name,phone,country_code"
            else:
                cols = "name"
            self._api("POST", "/api/update-user", query={"id": old_uid, "columns": cols}, body=u)
            if self.get_user(new_n) is None:
                raise CasdoorError("rename user verification failed")
            for role_name, role in self.list_roles().items():
                users = list(role.get("users") or [])
                if old_uid not in users:
                    continue
                dedup: list[str] = []
                seen: set[str] = set()
                for item in users:
                    mapped = new_uid if item == old_uid else item
                    if mapped not in seen:
                        seen.add(mapped)
                        dedup.append(mapped)
                role["users"] = dedup
                self._api("POST", "/api/update-role", query={"id": f"{self.org}/{role_name}"}, body=role)

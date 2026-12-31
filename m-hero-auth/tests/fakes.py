"""In-memory stand-in for CasdoorAdmin (same interface AccountService uses)."""
from mhero_auth.casdoor_admin import CasdoorError


class FakeCasdoor:
    org = "mhero"

    def __init__(self):
        self.users = {}          # name -> dict
        self.roles = {}          # role -> set(names)
        self.pw = {}             # never asserted on in logs
        self.calls = []

    def seed(self, name, level="", apps=(), disabled=False, display=None):
        self.users[name] = {"name": name, "displayName": display or name, "isForbidden": disabled, "needUpdatePassword": False, "email": ""}
        if level and level != "user":
            from mhero_auth.roles import LEVEL_ROLE_SUFFIX
            self.roles.setdefault(f"mhero-{LEVEL_ROLE_SUFFIX.get(level, level)}", set()).add(name)
        for a in apps:
            self.roles.setdefault(f"mhero-app-{a}", set()).add(name)

    def list_users(self): return [dict(u) for u in self.users.values()]
    def get_user(self, name): return dict(self.users[name]) if name in self.users else None
    def list_roles(self): return {r: {"name": r, "users": [f"mhero/{u}" for u in sorted(us)]} for r, us in self.roles.items()}

    def set_membership(self, role, user, present):
        self.calls.append(("member", role, user, present))
        s = self.roles.setdefault(role, set())
        before = user in s
        (s.add if present else s.discard)(user)
        return before != present

    def add_user(self, name, display, password, *, need_update_password=True, email="", phone="", country_code="CN"):
        self.calls.append(("add_user", name))
        if name in self.users:
            raise CasdoorError("exists")
        self.pw[name] = password
        self.users[name] = {"name": name, "displayName": display, "isForbidden": False, "needUpdatePassword": need_update_password, "email": email, "phone": phone, "countryCode": country_code}

    def check_password(self, name, password):
        return name in self.users and self.pw.get(name) == password

    def update_user_contact(self, name, *, phone=None, country_code=None, display_name=None):
        u = self.users.get(name)
        if u is None:
            return False
        if phone is not None:
            u["phone"] = phone
        if country_code is not None:
            u["countryCode"] = country_code
        if display_name is not None:
            u["displayName"] = display_name
        return True

    def rename_user(self, old_name, new_name, *, phone=None, country_code="CN"):
        if old_name not in self.users:
            raise CasdoorError("user not found")
        if old_name == new_name:
            if phone is not None:
                self.update_user_contact(old_name, phone=phone, country_code=country_code)
            return
        if new_name in self.users:
            raise CasdoorError("target user already exists")
        u = self.users.pop(old_name)
        u["name"] = new_name
        if phone is not None:
            u["phone"] = phone
            u["countryCode"] = country_code
        self.users[new_name] = u
        if old_name in self.pw:
            self.pw[new_name] = self.pw.pop(old_name)
        for members in self.roles.values():
            if old_name in members:
                members.discard(old_name)
                members.add(new_name)

    def set_password(self, name, password, *, need_update_password=True):
        self.pw[name] = password
        self.users[name]["needUpdatePassword"] = need_update_password

    def set_forbidden(self, name, forbidden):
        self.users[name]["isForbidden"] = forbidden

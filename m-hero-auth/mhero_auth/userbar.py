"""Tiny 'who am I' bar: user name/role + 「账号设置」(Casdoor personal center, change password) + 退出登录.

Framework-neutral: userbar_html(session, cfg, mode) -> str ('' when nothing to show). The Flask adapter injects it before </body>
of HTML responses when init_app(..., userbar=True) or MHERO_AUTH_USERBAR=1. Other apps can also call it from a template.
Hidden when auth is off, anonymous, or the caller is a service token / loopback / break-glass.

视觉：BoardUI 浅色下拉菜单，样式在没有设计系统的宿主页也可用。
<=860px 只留汉堡按钮，账号设置 / 账号管理 / 退出登录放进右侧抽屉，遮罩与抽屉都有进入和退出过渡。
图标为内联精简 sprite（仅本条用到的 symbol，id 加 i-ub- 前缀避免与宿主页全量 sprite 撞 id）。
"""
from __future__ import annotations

import re
from html import escape

from .ds import sprite_only
from . import policy as _policy
from .roles import ROLE_LABEL  # noqa: E402  五级角色中文名

_UB_ICONS = ("i-user", "i-caret-down", "i-setting", "i-team", "i-logout")
_RE_PHONE_PURE = re.compile(r"^(?:\+?86)?1[3-9]\d{9}$")
_RE_PHONE_MASKED = re.compile(r"^1[3-9]\d\*+\d{2,4}$")
_RE_NAME_WITH_PHONE = re.compile(r"^(.+?)\s*[(（]\s*(?:\+?86)?1[3-9]\d(?:\d{4}|\*{4})\d{4}\s*[)）]$")

# 断点 860px，与 antd-lite.css 顶栏汉堡一致。
_CSS = """
#mhero-userbar{
  --ub-surface:var(--color-background-primary-default,#fff);
  --ub-text:var(--color-text-primary,#0a0a0a);
  --ub-muted:var(--color-text-secondary,#737373);
  --ub-border:var(--color-border-button-default,#ebebeb);
  --ub-hover:var(--color-dropdown-item-hover-background,#f7f7f7);
  --ub-accent:var(--color-button-ghost-foreground,#1447e6);
  --ub-selection:var(--color-notification-information-background,#dbeafe);
  --ub-radius:var(--radius-2lg,10px);
  color:var(--ub-text);
  font:var(--type-body-medium,500 14px/20px system-ui,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif)
}
#mhero-userbar:not(.ub-docked){position:fixed;top:max(5px,calc((var(--ant-header-height,56px) - 36px) / 2));right:14px;z-index:2147483000}
#mhero-userbar.ub-docked{position:relative;margin-left:auto;padding-left:8px;flex:none;z-index:40}
#mhero-userbar .ai{width:1em;height:1em;fill:currentColor;display:block;flex:none}
#mhero-userbar .hb{display:none}
#mhero-userbar .mask{display:none}
#mhero-userbar .who{display:none}
#mhero-userbar .t{display:inline-flex;gap:8px;align-items:center;justify-content:center;background:var(--ub-surface);border:1px solid var(--ub-border);border-radius:var(--ub-radius);padding:0 10px 0 12px;height:36px;line-height:1;box-shadow:var(--shadow-xs,0 1px 2px rgb(0 0 0 / .05));cursor:pointer;font:inherit;color:var(--ub-text);max-width:60vw;white-space:nowrap}
#mhero-userbar.ub-docked .t{background:transparent;border-color:transparent;box-shadow:none}
#mhero-userbar.open :is(.t,.hb){background:var(--ub-selection);color:var(--ub-accent)}
#mhero-userbar :focus,#mhero-userbar :focus-visible{outline:0 none!important;outline-width:0!important;outline-offset:0!important}
#mhero-userbar .t .ico{width:22px;height:22px;border-radius:50%;background:var(--ub-selection);color:var(--ub-accent);display:inline-flex;align-items:center;justify-content:center;flex:none}
#mhero-userbar .t .ico .ai{font-size:12px}
#mhero-userbar .t .n{overflow:hidden;text-overflow:ellipsis;max-width:130px;line-height:1.2}
#mhero-userbar .r{background:var(--color-badge-neutral-background,#ebebeb);border-radius:999px;padding:0 9px;height:22px;line-height:1;font-size:12px;color:var(--ub-text);display:inline-flex;align-items:center;justify-content:center;flex:none}
#mhero-userbar .r.ra{background:var(--ub-selection);color:var(--ub-accent)}
#mhero-userbar .ub-scope{background:var(--color-background-secondary-default,#f7f7f7);border:1px solid var(--ub-border);border-radius:999px;padding:0 8px;height:22px;line-height:1;font-size:12px;color:var(--ub-muted);display:inline-flex;align-items:center;max-width:128px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:none}
#mhero-userbar .t .c{color:var(--ub-muted);font-size:14px;transition:transform .2s cubic-bezier(.23,1,.32,1),color .15s ease}
#mhero-userbar.open .t .c{transform:rotate(180deg);color:var(--ub-accent)}
#mhero-userbar .dd{display:none;position:absolute;right:0;top:calc(100% + 6px);padding:6px;min-width:196px;background:var(--ub-surface);border:1px solid var(--ub-border);border-radius:var(--radius-2xl,16px);box-shadow:var(--shadow-md,0 2px 6px rgb(0 0 0 / .10));z-index:45}
#mhero-userbar:hover .dd,#mhero-userbar.open .dd,#mhero-userbar:focus-within .dd{display:block}
#mhero-userbar .dd a{display:flex;align-items:center;gap:8px;padding:7px 12px;height:auto;min-height:36px;box-sizing:border-box;line-height:1.35;border-radius:var(--ub-radius);color:var(--ub-text);text-decoration:none;white-space:nowrap}
#mhero-userbar .dd a .ai{color:var(--ub-muted);font-size:14px}
@media (hover:hover){
  #mhero-userbar :is(.t,.hb,.dd a):hover{background:var(--ub-hover);text-decoration:none}
}
#mhero-userbar .dd::before{content:"";position:absolute;left:0;right:0;top:-8px;height:8px}
#mhero-userbar .dd hr{border:0;border-top:1px solid var(--ub-border);margin:4px 8px}
@media (min-width:861px) and (max-width:1180px){
  #mhero-userbar .t{gap:6px;padding:0 8px 0 10px}
  #mhero-userbar .t .n{max-width:96px}
  #mhero-userbar .ub-scope{max-width:92px}
}
#mhero-userbar .hb-ico{position:relative;display:block;width:18px;height:14px}
#mhero-userbar .hb-ico::before,#mhero-userbar .hb-ico::after{content:"";position:absolute;left:0;width:18px;height:2px;background:currentColor;border-radius:1px;transition:transform .3s cubic-bezier(.23,1,.32,1),top .3s cubic-bezier(.23,1,.32,1),box-shadow .3s}
#mhero-userbar .hb-ico::before{top:0;box-shadow:0 6px 0 currentColor}
#mhero-userbar .hb-ico::after{top:12px}
#mhero-userbar.open .hb-ico::before{top:6px;box-shadow:none;transform:rotate(45deg)}
#mhero-userbar.open .hb-ico::after{top:6px;transform:rotate(-45deg)}
@media (max-width:860px){
  #mhero-userbar:not(.ub-docked){top:calc(8px + env(safe-area-inset-top,0px));right:12px}
  #mhero-userbar.ub-docked{padding-left:0;order:999}
  :is(.ant-header,.topbar,.nav):has(#mhero-userbar.open){z-index:calc(var(--ant-z-nav-drawer,1001) + 1)}
  #mhero-userbar .t{display:none}
  #mhero-userbar .hb{position:relative;z-index:2;display:inline-flex;align-items:center;justify-content:center;width:40px;height:40px;min-height:40px;max-height:40px;padding:0;border:1px solid var(--ub-border);border-radius:var(--ub-radius);background:var(--ub-surface);color:var(--ub-text);cursor:pointer}
  #mhero-userbar .mask{display:block;position:fixed;inset:0;top:var(--ds-header-h,calc(56px + env(safe-area-inset-top,0px)));background:var(--color-overlay,rgba(0,0,0,.45));z-index:1000;opacity:0;visibility:hidden;pointer-events:none;transition:opacity .3s ease,visibility 0s linear .3s}
  #mhero-userbar.open .mask{opacity:1;visibility:visible;pointer-events:auto;transition:opacity .3s ease,visibility 0s}
  #mhero-userbar .dd,#mhero-userbar:hover .dd,#mhero-userbar:focus-within .dd{display:flex;flex-direction:column;position:fixed;top:var(--ds-header-h,calc(56px + env(safe-area-inset-top,0px)));right:0;bottom:0;left:auto;width:min(300px,82vw);min-width:0;margin:0;padding:12px 8px 16px;border-radius:0;border:0;border-left:1px solid var(--ub-border);z-index:1001;overflow:auto;transform:translateX(100%);visibility:hidden;pointer-events:none;transition:transform .3s cubic-bezier(.23,1,.32,1),visibility 0s linear .3s}
  #mhero-userbar.open .dd{transform:translateX(0);visibility:visible;pointer-events:auto;transition:transform .3s cubic-bezier(.23,1,.32,1),visibility 0s}
  #mhero-userbar .who{display:flex;align-items:center;gap:8px;padding:4px 12px 10px;font-weight:600}
  #mhero-userbar .who .n{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  #mhero-userbar .dd a{min-height:44px;padding:10px 12px}
  body:has(#mhero-userbar.open){overflow:hidden}
}
@media (prefers-reduced-motion:reduce){
  #mhero-userbar .dd,#mhero-userbar .mask,#mhero-userbar .hb-ico::before,#mhero-userbar .hb-ico::after{transition:none!important}
}
"""

_JS = """
(function(){
  var b=document.getElementById('mhero-userbar'); if(!b) return;
  if(!b.classList.contains('ub-docked')){
    var host=document.querySelector('body > .ant-header > .in, body > .topbar > .in, body > .nav > .in')||document.querySelector('body > .nav');
    if(host&&!host.contains(b)){
      var toggle=host.querySelector(':scope > .nav-toggle, :scope > .burger, :scope > [data-burger]');
      if(toggle) host.insertBefore(b, toggle); else host.appendChild(b);
      b.classList.add('ub-docked');
    }
  }
  var t=b.querySelector('.t'), hb=b.querySelector('.hb'), mask=b.querySelector('.mask');
  var mq=window.matchMedia('(max-width:860px)');
  function setOpen(o){
    b.classList.toggle('open', !!o);
    var v=o?'true':'false';
    if(t) t.setAttribute('aria-expanded', v);
    if(hb){ hb.setAttribute('aria-expanded', v); hb.setAttribute('aria-label', o?'关闭菜单':'打开菜单'); }
  }
  function toggle(e){ e.stopPropagation(); setOpen(!b.classList.contains('open')); }
  if(t) t.addEventListener('click', toggle);
  if(hb) hb.addEventListener('click', toggle);
  if(mask) mask.addEventListener('click', function(e){ e.stopPropagation(); setOpen(false); });
  document.addEventListener('click', function(e){ if(!b.contains(e.target)) setOpen(false); });
  document.addEventListener('keydown', function(e){ if(e.key==='Escape') setOpen(false); });
  if(mq.addEventListener) mq.addEventListener('change', function(){ if(!mq.matches) setOpen(false); });
})();
"""

_ICON = lambda name: f'<svg class="ai" aria-hidden="true"><use href="#i-ub-{name}"/></svg>'


def _is_phone_like(raw: str) -> bool:
    s = re.sub(r"[\s\-()（）]", "", str(raw or "").strip())
    return bool(_RE_PHONE_PURE.fullmatch(s) or _RE_PHONE_MASKED.fullmatch(s))


def _safe_display_name(session) -> str:
    """严禁展示明文或脱敏手机号：优先展示真实姓名，若为手机号则从猛士联络人反查姓名，否则回退非手机账号名或角色称谓。"""
    raw_disp = str(getattr(session, "display", "") or "").strip()
    raw_name = str(getattr(session, "name", "") or "").strip()
    for cand in (raw_disp, raw_name):
        m = _RE_NAME_WITH_PHONE.match(cand)
        if m:
            head = m.group(1).strip()
            if head and not _is_phone_like(head):
                return head
    if raw_disp and not _is_phone_like(raw_disp):
        return raw_disp
    for cand in (raw_disp, raw_name):
        if cand and _is_phone_like(cand):
            resolved = _policy.resolve_name_by_phone(cand)
            if resolved and not _is_phone_like(resolved):
                return resolved
    if raw_name and not _is_phone_like(raw_name):
        return raw_name
    return ROLE_LABEL.get(getattr(session, "role", ""), "已登录用户")


def _scope_badge(session) -> tuple[str, str]:
    """为督导/门店生成顶栏作用域徽章 (short_label, full_title)。"""
    role = getattr(session, "role", "")
    if role == "supervisor":
        regs = [str(r).strip() for r in (getattr(session, "regions", ()) or ()) if str(r).strip()]
        if regs:
            short = regs[0] if len(regs) == 1 else f"{regs[0]}等{len(regs)}区"
            return short, "、".join(regs)
    if role == "store":
        names = [str(n).strip() for n in (getattr(session, "store_names", ()) or ()) if str(n).strip()]
        codes = [str(c).strip() for c in (getattr(session, "store_codes", ()) or ()) if str(c).strip()]
        if names:
            if len(names) == 1:
                short = re.sub(r"^猛士汽车", "", names[0]).strip() or names[0]
                return short, names[0]
            return f"{len(names)}家门店", "、".join(names)
        if codes:
            short = codes[0] if len(codes) == 1 else f"{len(codes)}家门店"
            return short, "、".join(codes)
    return "", ""


def _resolve_account_url(cfg, account_url: str = "", host_header: str = "") -> str:
    if account_url:
        return account_url
    if getattr(cfg, "login_mode", "casdoor") == "feishu_otp":
        from .core import GATEWAY_HOST
        host = (host_header or "").split(",")[0].strip().split("/")[0].split(":")[0].lower()
        if host == GATEWAY_HOST:
            return f"https://{GATEWAY_HOST}/account"
        hub = str(getattr(cfg, "hub_url", "") or "").strip().rstrip("/")
        if hub:
            return hub + "/account"
        return f"https://{GATEWAY_HOST}/account"
    return str(getattr(cfg, "account_url", "") or "/account")


def userbar_html(session, cfg, mode: str, accounts_url: str = "", account_url: str = "", *, host_header: str = "") -> str:
    if not session or mode == "off" or getattr(session, "via", "session") != "session":
        return ""
    name = escape(_safe_display_name(session))
    role = escape(ROLE_LABEL.get(session.role, session.role))
    scope_short, scope_title = _scope_badge(session)
    scope_html = (
        f'<span class="ub-scope" title="{escape(scope_title, quote=True)}">{escape(scope_short)}</span>'
        if scope_short else ""
    )
    is_admin = session.role == "admin" and bool(getattr(session, "ga", False))   # 「账号管理」只给全局超级管理员
    eff_account_url = _resolve_account_url(cfg, account_url, host_header)
    items = (f'<a id="mhero-account-link" href="{escape(eff_account_url, quote=True)}">'
             f'{_ICON("setting")}账号设置</a>')
    if is_admin and getattr(session, "ga", False) and accounts_url:
        items += (f'<a id="accounts-link" href="{escape(accounts_url, quote=True)}">'
                  f'{_ICON("team")}账号管理（管理员）</a>')
    items += f'<hr><a id="mhero-logout-link" href="/_auth/logout">{_ICON("logout")}退出登录</a>'
    who = (f'<div class="who"><span class="n">{name}</span>'
           f'<span class="r{" ra" if is_admin else ""}">{role}</span>{scope_html}</div>')
    mini = sprite_only(_UB_ICONS)
    return (f'<style>{_CSS}</style><div id="mhero-userbar" data-mhero-userbar="1">{mini}'
            f'<button type="button" class="hb" aria-label="打开菜单" aria-expanded="false" aria-controls="mhero-userbar-drawer">'
            f'<span class="hb-ico" aria-hidden="true"></span></button>'
            f'<button type="button" class="t" aria-haspopup="true" aria-expanded="false">'
            f'<span class="ico">{_ICON("user")}</span>'
            f'<span class="n">{name}</span>'
            f'<span class="r{" ra" if is_admin else ""}">{role}</span>{scope_html}'
            f'<svg class="ai c" aria-hidden="true"><use href="#i-ub-caret-down"/></svg></button>'
            f'<div class="mask" aria-hidden="true"></div>'
            f'<div class="dd" id="mhero-userbar-drawer" role="menu">{who}{items}</div></div><script>{_JS}</script>')


_SKIP_BLOCKS_RE = re.compile(r"<(script|style|noscript)\b[^>]*>.*?</\1>|<!--.*?-->", re.I | re.S)
_HEADER_OPEN_RE = re.compile(
    r"<(?P<tag>header|nav)\b[^>]*\bclass=(?P<q>[\"'])[^\"']*\b(?:ant-header|topbar|nav)\b[^\"']*(?P=q)[^>]*>",
    re.I | re.S,
)
_IN_OPEN_RE = re.compile(r"<div\b[^>]*\bclass=(?P<q>[\"'])[^\"']*\bin\b[^\"']*(?P=q)[^>]*>", re.I | re.S)
_TOGGLE_OPEN_RE = re.compile(
    r"<button\b[^>]*(?:\bclass=(?P<q>[\"'])[^\"']*\b(?:nav-toggle|burger)\b[^\"']*(?P=q)|\bdata-burger\b)[^>]*>",
    re.I | re.S,
)
_STYLE_BLOCK_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.I | re.S)
_SCRIPT_BLOCK_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.I | re.S)
_HEAD_CLOSE_RE = re.compile(r"</head>", re.I)
_BODY_CLOSE_RE = re.compile(r"</body>", re.I)


def _mask_non_markup(html: str) -> str:
    return _SKIP_BLOCKS_RE.sub(lambda m: " " * len(m.group(0)), html)


def _find_matching_close(masked: str, tag: str, open_end: int) -> int | None:
    pat = re.compile(rf"<(/?){re.escape(tag)}\b[^>]*>", re.I | re.S)
    depth = 1
    for m in pat.finditer(masked, open_end):
        if m.group(1):
            depth -= 1
            if depth == 0:
                return m.start()
        elif not m.group(0).rstrip().endswith("/>"):
            depth += 1
    return None


def _find_header_slot(body: str) -> int | None:
    """Locate the server-side insertion offset inside the page's topbar flex container."""
    masked = _mask_non_markup(body)
    hm = _HEADER_OPEN_RE.search(masked)
    if not hm:
        return None
    h_end = _find_matching_close(masked, hm.group("tag"), hm.end())
    if h_end is None:
        return None
    c_start, c_end = hm.end(), h_end
    im = _IN_OPEN_RE.search(masked, c_start, c_end)
    if im:
        in_end = _find_matching_close(masked, "div", im.end())
        if in_end is not None and in_end <= c_end:
            c_start, c_end = im.end(), in_end
    tm = _TOGGLE_OPEN_RE.search(masked, c_start, c_end)
    return tm.start() if tm else c_end


def inject(body: str, bar: str) -> str:
    if not bar or 'data-mhero-userbar' in body:
        return body
    slot = _find_header_slot(body)
    if slot is not None:
        styles = "".join(m.group(0) for m in _STYLE_BLOCK_RE.finditer(bar))
        scripts = "".join(m.group(0) for m in _SCRIPT_BLOCK_RE.finditer(bar))
        el = _SCRIPT_BLOCK_RE.sub("", _STYLE_BLOCK_RE.sub("", bar))
        if 'id="mhero-userbar"' in el and 'ub-docked' not in el:
            el = el.replace('<div id="mhero-userbar"', '<div id="mhero-userbar" class="ub-docked"', 1)
        out = body[:slot] + el + body[slot:]
        if styles:
            hm = _HEAD_CLOSE_RE.search(out)
            out = (out[:hm.start()] + styles + out[hm.start():]) if hm else (styles + out)
        if scripts:
            bm = None
            for m in _BODY_CLOSE_RE.finditer(out):
                bm = m
            out = (out[:bm.start()] + scripts + out[bm.start():]) if bm else (out + scripts)
        return out
    i = body.lower().rfind("</body>")
    return body + bar if i < 0 else body[:i] + bar + body[i:]

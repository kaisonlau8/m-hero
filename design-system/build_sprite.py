#!/usr/bin/env python3
"""从 @ant-design/icons-svg（阿里 Ant Design 官方图标，MIT）生成本地 SVG sprite，零 CDN。
用法: npm i @ant-design/icons-svg && python3 build_sprite.py <node_modules/@ant-design/icons-svg 路径>
"""
import re, sys, pathlib
SRC = pathlib.Path(sys.argv[1]) / "inline-svg"
ICONS = {  # 图标名 -> 主题
 "download":"outlined","export":"outlined","info-circle":"outlined","search":"outlined","reload":"outlined","loading":"outlined","printer":"outlined",
 "down":"outlined","up":"outlined","left":"outlined","right":"outlined","plus":"outlined","check":"outlined","close":"outlined","user":"outlined",
 "logout":"outlined","setting":"outlined","team":"outlined","lock":"outlined","file-excel":"outlined","filter":"outlined","menu":"outlined",
 "warning":"outlined","exclamation-circle":"outlined","check-circle":"outlined","close-circle":"outlined","delete":"outlined","edit":"outlined",
 "eye":"outlined","home":"outlined","bar-chart":"outlined","shop":"outlined","safety":"outlined","table":"outlined","unordered-list":"outlined",
 "form":"outlined","audit":"outlined","file-text":"outlined","clock-circle":"outlined","arrow-left":"outlined","arrow-up":"outlined","arrow-down":"outlined",
 "caret-up":"filled","caret-down":"filled","appstore":"outlined","cloud-download":"outlined","robot":"outlined","car":"outlined","message":"outlined",
 "key":"outlined","save":"outlined","undo":"outlined","upload":"outlined","inbox":"outlined","dashboard":"outlined","apartment":"outlined","control":"outlined",
 "bell":"outlined","link":"outlined","more":"outlined","stop":"outlined","play-circle":"outlined","solution":"outlined","line-chart":"outlined","database":"outlined",
 "global":"outlined",
}
# 全站禁用实心倒三角/正三角及粗硬尖角箭头：所有方向折线箭头统一采用柔和 BoardUI 圆角线性 chevron
CUSTOM_SYMBOLS = {
    "down": '<symbol id="i-down" viewBox="0 0 20 20"><path fill-rule="evenodd" clip-rule="evenodd" d="M5.22 8.22a.75.75 0 0 1 1.06 0L10 11.94l3.72-3.72a.75.75 0 1 1 1.06 1.06l-4.25 4.25a.75.75 0 0 1-1.06 0L5.22 9.28a.75.75 0 0 1 0-1.06Z"/></symbol>',
    "up": '<symbol id="i-up" viewBox="0 0 20 20"><path fill-rule="evenodd" clip-rule="evenodd" d="M9.47 6.47a.75.75 0 0 1 1.06 0l4.25 4.25a.75.75 0 1 1-1.06 1.06L10 8.06l-3.72 3.72a.75.75 0 0 1-1.06-1.06l4.25-4.25Z"/></symbol>',
    "left": '<symbol id="i-left" viewBox="0 0 20 20"><path fill-rule="evenodd" clip-rule="evenodd" d="M11.78 5.22a.75.75 0 0 1 0 1.06L8.06 10l3.72 3.72a.75.75 0 1 1-1.06 1.06l-4.25-4.25a.75.75 0 0 1 0-1.06l4.25-4.25a.75.75 0 0 1 1.06 0Z"/></symbol>',
    "right": '<symbol id="i-right" viewBox="0 0 20 20"><path fill-rule="evenodd" clip-rule="evenodd" d="M8.22 5.22a.75.75 0 0 1 1.06 0l4.25 4.25a.75.75 0 0 1 0 1.06l-4.25 4.25a.75.75 0 0 1-1.06-1.06L11.94 10 8.22 6.28a.75.75 0 0 1 0-1.06Z"/></symbol>',
    "caret-down": '<symbol id="i-caret-down" viewBox="0 0 20 20"><path fill-rule="evenodd" clip-rule="evenodd" d="M5.22 8.22a.75.75 0 0 1 1.06 0L10 11.94l3.72-3.72a.75.75 0 1 1 1.06 1.06l-4.25 4.25a.75.75 0 0 1-1.06 0L5.22 9.28a.75.75 0 0 1 0-1.06Z"/></symbol>',
    "caret-up": '<symbol id="i-caret-up" viewBox="0 0 20 20"><path fill-rule="evenodd" clip-rule="evenodd" d="M9.47 6.47a.75.75 0 0 1 1.06 0l4.25 4.25a.75.75 0 1 1-1.06 1.06L10 8.06l-3.72 3.72a.75.75 0 0 1-1.06-1.06l4.25-4.25Z"/></symbol>',
    "global": '<symbol id="i-global" viewBox="0 0 24 24"><g fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9.5"/><ellipse cx="12" cy="12" rx="4.2" ry="9.5"/><path d="M3 9.2h18M3 14.8h18"/></g></symbol>',
}
out = ['<svg xmlns="http://www.w3.org/2000/svg" width="0" height="0" style="position:absolute" aria-hidden="true">']
for n, th in ICONS.items():
    if n in CUSTOM_SYMBOLS:
        out.append(CUSTOM_SYMBOLS[n]); continue
    f = SRC / th / f"{n}.svg"
    if not f.exists():
        print("missing", n, file=sys.stderr); continue
    s = f.read_text()
    vb = re.search(r'viewBox="([^"]+)"', s).group(1)
    inner = re.search(r'<svg[^>]*>(.*)</svg>', s, re.S).group(1).strip()
    out.append(f'<symbol id="i-{n}" viewBox="{vb}">{inner}</symbol>')
out.append("</svg>")
pathlib.Path(__file__).with_name("sprite.svg").write_text("".join(out))
print(len(out) - 2, "icons")

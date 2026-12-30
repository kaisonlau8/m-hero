"""移动端导航契约：断点 860px，抽屉 translateX + 遮罩 opacity，桌面规则仍在媒体查询之外。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DS = ROOT / "design-system"
AUTH_DS = ROOT / "m-hero-auth" / "mhero_auth" / "ds"


def test_shared_css_and_auth_copy_match():
    css = (DS / "antd-lite.css").read_text(encoding="utf-8")
    assert css == (AUTH_DS / "antd-lite.css").read_text(encoding="utf-8")
    assert (DS / "cards.js").read_text(encoding="utf-8") == (AUTH_DS / "cards.js").read_text(encoding="utf-8")
    assert (DS / "sprite.svg").read_text(encoding="utf-8") == (AUTH_DS / "sprite.svg").read_text(encoding="utf-8")


def test_boardui_collapse_arrow_and_standard_chevron_contract():
    css = (DS / "antd-lite.css").read_text(encoding="utf-8")
    js = (DS / "cards.js").read_text(encoding="utf-8")
    sprite = (DS / "sprite.svg").read_text(encoding="utf-8")
    # 所有方向 chevron 统一采用柔和 BoardUI 20x20 圆角线性路径，零实心倒三角
    for sym in ("i-down", "i-up", "i-left", "i-right", "i-caret-down", "i-caret-up"):
        assert f'<symbol id="{sym}" viewBox="0 0 20 20">' in sprite
    assert "▼" not in sprite and "▾" not in sprite
    assert "▼" not in css and "▾" not in css
    # 折叠面板箭头统一 22x22 圆角方块线性箭头 + 下拉垂直居中 + Modal 24px 留白 + ant-mb-3
    assert ".ds-collapse-arrow" in css
    assert "width: 22px;" in css and "border-radius: 6px;" in css
    assert "padding: 7px 38px 7px 12px;" in css and "line-height: 20px;" in css
    assert ".ant-modal-body {\n  padding: 24px;" in css
    # 原生 Ant Design 5.x React 弹窗（.ant-modal-root）不加 .is-open，避免出现动画结束后被 opacity:0 隐藏
    assert ".ant-modal-root .ant-modal-mask,\n.ant-modal-root .ant-modal {\n  opacity: 1;\n  transform: none;\n}" in css
    assert ".ant-mb-3 { margin-bottom: var(--ant-space-3); }" in css
    # 危险按钮不自动追加尾随右箭头，按钮内链图标清零额外左外边距
    assert "isDangerBtn" in js
    assert ":is(.ant-btn, .btn) > .ds-link-icon { margin-left: 0;" in css
    # 桌面顶栏品牌与标题禁止被导航挤压覆盖，全量顶栏默认顶部冻结
    assert ".ant-header > .in > h1, .topbar > .in > h1, .nav > .in > h1, .nav > h1 { flex: none; }" in css
    assert ".ant-header, .topbar, body > .nav {\n  position: sticky;\n  top: 0;" in css
    # 全局复选框/单选框与文字垂直居中契约（不直接对 th/td 设 flex）
    assert ".ds-check-inline," in css
    assert "label:has(> input[type=\"checkbox\"])" in css
    assert "th :is(.ds-check-inline, .ant-checkbox)" in css
    # 全系统统一版式变量与顶栏/容器/胶囊导航规范（1360px / 24px / 56px）
    assert "--ds-page-max: 1360px;" in css
    assert "--ds-page-pad: 24px;" in css
    assert "--ant-header-height: 56px;" in css
    assert "max-width: var(--ds-page-max, 1360px);" in css
    assert "padding: 0 var(--ds-page-pad, 24px);" in css
    assert "padding: 20px var(--ds-page-pad, 24px) 40px;" in css
    assert ".container-fluid {" in css
    assert ".ds-nav {" in css
    assert ":root { --ds-page-pad: 16px; }" in css


def test_mobile_drawer_breakpoint_and_motion():
    css = (DS / "antd-lite.css").read_text(encoding="utf-8")
    assert "@media (max-width: 860px)" in css
    assert "translateX(100%)" in css
    assert "rgba(0, 0, 0, .45)" in css
    assert "cubic-bezier(.23, 1, .32, 1)" in css
    assert ".topbar.open .menu, .topbar.open .ant-menu" in css
    assert ".ant-header.open .menu, .ant-header.open .ant-menu" in css
    assert ".hub-user.open .dd" in css
    assert "打开菜单" in (DS / "cards.js").read_text(encoding="utf-8")
    assert "关闭菜单" in (DS / "cards.js").read_text(encoding="utf-8")
    assert "prefers-reduced-motion: reduce" in css
    assert ".burger { display: none;" in css.replace("\n", " ") or ".burger {\n  display: none;" in css
    # 桌面水平菜单不放进 860px 查询：.menu { display: flex } 出现在媒体查询之前
    before = css.split("@media (max-width: 860px)", 1)[0]
    assert ".ant-menu, .menu {\n  display: flex;" in before
    menu = before.split("/* ---- 4.3 水平菜单 ---- */", 1)[1].split("/* ---- 4.4", 1)[0]
    assert "translateX" not in menu
    assert "@media" not in menu


def test_burger_api_and_auto_insert_contract():
    """页面级 API 与自动汉堡让位条件：data-burger 识别、幂等、遮罩/抽屉层级与抽屉规格。"""
    css = (DS / "antd-lite.css").read_text(encoding="utf-8")
    js = (DS / "cards.js").read_text(encoding="utf-8")
    # 页面级 API：class="burger" 或 data-burger 属性都能被识别为自带汉堡（桌面隐藏、移动 44px）
    assert "[data-burger]" in css
    assert ".burger, [data-burger]" in css.replace("\n", " ")
    # 自动汉堡仅在顶栏没有任何自带汉堡时插入：id/class 命名的汉堡与 data-no-auto-burger 都要让位
    assert '[id$="-burger"]' in js and "[class$=\"-burger\"]" in js
    assert "data-no-auto-burger" in js
    # 脚本双载幂等：window 标记保证只初始化一次
    assert "__mheroMobileNav" in js
    assert "data-mhero-burger" in js
    # 抽屉规格：宽 min(300px, 82vw)；层级 遮罩 1000 / 抽屉 1001 / 顶栏 >= 100
    assert "min(300px, 82vw)" in css
    assert "--ant-z-nav-mask: 1000" in css
    assert "--ant-z-nav-drawer: 1001" in css
    assert "--ant-z-topbar: 100" in css
    # 打开时锁滚动（ds 驱动与页面自管 body.nav-open 两条路）
    assert "body.nav-open { overflow: hidden; }" in css
    # 顶栏包含块防护：移动端剥离 transform/filter/backdrop-filter，fixed 抽屉不被裁剪
    mobile = css.split("@media (max-width: 860px)", 1)[1]
    assert "backdrop-filter: none !important" in mobile
    # 汉堡必须顶栏最右：移动端 margin-left:auto + order:999（不再靠品牌一侧）
    assert "margin-left: auto" in mobile
    assert "order: 999" in mobile
    assert "靠品牌一侧" not in mobile
    # 全系统模态弹窗背景物理锁与防滚轮/触控穿透守卫
    assert "__mheroModalScrollLock" in js
    assert "MheroModalLock" in js
    assert "body.style.position = 'fixed'" in js
    assert "passive: false" in js
    for sel in (".hc-modal-mask.is-open", ".hc-modal-backdrop.is-open", ".drawer-root.is-open", ".mg-modal-backdrop.is-open", ".nr-modal-backdrop.is-open", ".mc-modal-backdrop:not([hidden])"):
        assert sel in css and sel in js
    assert "overscroll-behavior: none !important;" in css

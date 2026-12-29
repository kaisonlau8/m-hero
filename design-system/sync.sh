#!/usr/bin/env bash
# 同步设计系统资源到各子系统（含事故车；区域控制台复用 reportdb 副本）。
# 用法：./sync.sh   —— 在 m-hero/design-system/ 目录下执行，或任意位置直接运行。
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SRC/.." && pwd)"
WORKSPACE="$(dirname "$ROOT")"
MID="$WORKSPACE/m-hero-Mid-platform- digitalization"

# 按真实多仓布局解析同步目标（兼容单仓与并列多仓）
resolve_target() {
  for cand in "$@"; do
    local parent
    parent="$(dirname "$cand")"
    if [[ -d "$cand" || -d "$parent" ]]; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  return 1
}

TARGETS=()
while IFS= read -r line; do
  [[ -n "$line" ]] && TARGETS+=("$line")
done < <(
  resolve_target "$MID/报表项目/reportdb/assets/ds" "$ROOT/mhero_district_form/reportdb/assets/ds" || true
  resolve_target "$WORKSPACE/m-hero-hub/ds" "$ROOT/m-hero-hub/ds" || true
  resolve_target "$ROOT/m-hero-auth/mhero_auth/ds" "$WORKSPACE/m-hero-auth/mhero_auth/ds" || true
  resolve_target "$WORKSPACE/NSS_Questionnaire_Reminder/ds" "$ROOT/NSS_Questionnaire_Reminder/ds" || true
  resolve_target "$MID/m-hero-vip-custom-alert/ds" "$ROOT/m-hero-vip-custom-alert/ds" || true
  resolve_target "$MID/store-timeout-cleaner/ds" "$ROOT/store-timeout-cleaner/ds" || true
  resolve_target "$WORKSPACE/accident-vehicle-reminder/static/ds" "$ROOT/accident-vehicle-reminder/static/ds" || true
  resolve_target "$WORKSPACE/m-hero-contacts/ds" "$ROOT/m-hero-contacts/ds" || true
  resolve_target "$WORKSPACE/m-hero-groups/ds" "$ROOT/m-hero-groups/ds" || true
  resolve_target "$WORKSPACE/m-hero-heroclaw/ds" "$ROOT/m-hero-heroclaw/ds" || true
)

BRAND_FILES="logo-white.png logo-white@2x.png logo-blue.png logo-blue@2x.png favicon.ico icon-16.png icon-32.png icon-48.png icon-180.png icon-192.png icon-512.png"

for t in "${TARGETS[@]}"; do
  mkdir -p "$t/brand"
  install -m 644 "$SRC/antd-lite.css" "$t/antd-lite.css"
  install -m 644 "$SRC/cards.js" "$t/cards.js"
  # linebreak.py 只给 Python 侧使用；auth 不需要，避免静态目录多一个可访问文件。
  case "$t" in
    */m-hero-auth/*) ;;
    *) install -m 644 "$SRC/linebreak.py" "$t/linebreak.py" ;;
  esac
  install -m 644 "$SRC/feedback.js" "$t/feedback.js"
  install -m 644 "$SRC/sprite.svg" "$t/sprite.svg"
  for f in $BRAND_FILES; do
    install -m 644 "$SRC/brand/$f" "$t/brand/$f"
  done
  echo "synced -> $t"
done

# 静态入口各自发布，只带共享令牌和浅色品牌素材。
BOARDUI_TOKENS="$(sed -n '/^\/\* BEGIN BOARDUI TOKENS \*\/$/,/^\/\* END BOARDUI TOKENS \*\/$/p' "$SRC/antd-lite.css")"
: "${BOARDUI_TOKENS:?antd-lite.css 中缺少 BoardUI 令牌}"
for target in m-hero/mhero_district_form/app/static m-hero-store-map m-hero-aftersales-net-com/docs TOP30_cities_map_heat m-hero-pages m-hero-pages/site; do
  site="$WORKSPACE/$target"
  [[ -f "$site/index.html" ]] || continue
  mkdir -p "$site/assets/brand"
  printf '%s\n' "$BOARDUI_TOKENS" > "$site/assets/boardui-tokens.css"
  for f in logo-blue.png logo-blue@2x.png favicon.ico; do
    install -m 644 "$SRC/brand/$f" "$site/assets/brand/$f"
  done
  echo "synced -> $site/assets (BoardUI tokens and brand)"
done

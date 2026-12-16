#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
DESKTOP_FILE="$DESKTOP_DIR/netload-studio.desktop"

chmod +x "$SCRIPT_DIR/run_manjaro.sh"
mkdir -p "$DESKTOP_DIR"

cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=NetLoad Studio
Comment=多设备网络带宽与占用实验台
Exec=$SCRIPT_DIR/run_manjaro.sh
Icon=$SCRIPT_DIR/assets/app_icon.png
Terminal=false
Categories=Network;Utility;Development;
StartupWMClass=NetLoad Studio
EOF

chmod +x "$DESKTOP_FILE"
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
fi

echo "[完成] 已在应用菜单创建图标入口: $DESKTOP_FILE"
echo "       现在可以在 Manjaro 应用启动器中搜索 NetLoad Studio 直接打开。"

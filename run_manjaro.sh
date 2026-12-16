#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

if ! command -v python3 >/dev/null 2>&1; then
  echo "[错误] 未找到 python3，请先安装: sudo pacman -S python"
  exit 1
fi

# 支持透传参数直接走 CLI（例如 ./run_manjaro.sh server 或 ./run_manjaro.sh client --host ...）
if [[ $# -gt 0 ]]; then
  exec python3 "$SCRIPT_DIR/net_load_study.py" "$@"
fi

# 无参数时启动图形界面
if ! python3 -c "import tkinter" >/dev/null 2>&1; then
  echo "[提示] 尚未安装 tkinter，图形界面需要 tk 包。"
  echo "       在 Manjaro 上执行: sudo pacman -S tk"
  echo "       （若只需无界面纯接收端，可直接运行: ./run_manjaro.sh server）"
  exit 1
fi

exec python3 "$SCRIPT_DIR/app_gui.py"

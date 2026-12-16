#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

print_firewall_hint() {
  echo "[防火墙提示] 如果 Manjaro 开启了防火墙，请放行 TCP/UDP 19888（数据传输）和 UDP 19889（局域网在线发现）："
  echo "  • ufw:       sudo ufw allow 19888/tcp && sudo ufw allow 19888/udp && sudo ufw allow 19889/udp"
  echo "  • firewalld: sudo firewall-cmd --add-port=19888/tcp --add-port=19888/udp --add-port=19889/udp"
  echo "  • 一键放行:  ./run_manjaro.sh --setup-firewall"
}

setup_firewall() {
  if command -v ufw >/dev/null 2>&1 && sudo ufw status 2>/dev/null | grep -qi "Status: active"; then
    echo "[ufw] 正在放行 TCP/UDP 19888 与 UDP 19889..."
    sudo ufw allow 19888/tcp
    sudo ufw allow 19888/udp
    sudo ufw allow 19889/udp
    echo "[完成] ufw 规则已添加。"
    return 0
  fi

  if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld 2>/dev/null; then
    echo "[firewalld] 正在放行 TCP/UDP 19888 与 UDP 19889（含持久化）..."
    sudo firewall-cmd --add-port=19888/tcp --add-port=19888/udp --add-port=19889/udp
    sudo firewall-cmd --permanent --add-port=19888/tcp --add-port=19888/udp --add-port=19889/udp
    sudo firewall-cmd --reload
    echo "[完成] firewalld 规则已添加并重载。"
    return 0
  fi

  echo "[提示] 未检测到运行中的 ufw 或 firewalld，无需额外配置。"
}

check_firewall_notice() {
  if command -v systemctl >/dev/null 2>&1; then
    if systemctl is-active --quiet ufw 2>/dev/null || systemctl is-active --quiet firewalld 2>/dev/null; then
      print_firewall_hint
    fi
  fi
}

if [[ "${1:-}" == "--setup-firewall" ]]; then
  setup_firewall
  exit 0
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "[错误] 未找到 python3，请先安装: sudo pacman -S python"
  exit 1
fi

# 提升进程最大打开文件数上限，确保 1024 模拟设备并发不触发 Too many open files
ulimit -n 8192 2>/dev/null || true

check_firewall_notice

# 支持透传参数直接走 CLI（例如 ./run_manjaro.sh agent / server / client ...）
if [[ $# -gt 0 ]]; then
  exec python3 "$SCRIPT_DIR/net_load_study.py" "$@"
fi

# 无参数时启动图形界面
if ! python3 -c "import tkinter" >/dev/null 2>&1; then
  echo "[提示] 尚未安装 tkinter，图形界面需要 tk 包。"
  echo "       在 Manjaro 上执行: sudo pacman -S --needed tk"
  echo "       （若只需无界面在线节点，可直接运行: ./run_manjaro.sh agent）"
  exit 1
fi

exec python3 "$SCRIPT_DIR/app_gui.py"

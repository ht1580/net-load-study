# Agent 一键部署说明 (NetLoad Studio)

当 AI Agent 或自动化脚本在 **Manjaro Linux / Arch Linux** 或 **Windows** 上部署、启动本仓库时，请务必按以下清单检查端口与依赖，确保局域网自动发现与双向带宽测试立即可用。

## 必须放行的局域网端口

| 端口 | 协议 | 用途 |
| :--- | :--- | :--- |
| `19888` | TCP + UDP | 上传 / 下载 / 双向带宽数据传输 |
| `19889` | UDP | 局域网在线状态广播与自动互发现 |

## Manjaro / Arch Linux 部署步骤

1. **安装可选 GUI 依赖**（无界面 `agent` 模式可跳过）：
   ```bash
   sudo pacman -S --needed tk
   ```
2. **检查并放行防火墙**（非常重要：未放行会导致其他设备看不到在线状态或连接超时）：
   - 自动检测并一键放行：
     ```bash
     ./run_manjaro.sh --setup-firewall
     ```
   - 若使用 **ufw**：
     ```bash
     sudo ufw allow 19888/tcp && sudo ufw allow 19888/udp && sudo ufw allow 19889/udp
     ```
   - 若使用 **firewalld**：
     ```bash
     sudo firewall-cmd --add-port=19888/tcp --add-port=19888/udp --add-port=19889/udp
     # 持久化（重启生效）：
     sudo firewall-cmd --permanent --add-port=19888/tcp --add-port=19888/udp --add-port=19889/udp && sudo firewall-cmd --reload
     ```
3. **启动**：
   - 图形界面：`./run_manjaro.sh`
   - 安装应用菜单图标：`./install_manjaro_desktop.sh`
   - 无界面在线节点：`./run_manjaro.sh agent`

## Windows 部署步骤

1. **放行 Windows Defender 专用网络防火墙**（管理员 PowerShell）：
   ```powershell
   .\setup_firewall_windows.ps1
   ```
   或手动执行：
   ```powershell
   New-NetFirewallRule -DisplayName "NetLoad Studio TCP 19888" -Direction Inbound -Protocol TCP -LocalPort 19888 -Action Allow -Profile Private
   New-NetFirewallRule -DisplayName "NetLoad Studio UDP 19888" -Direction Inbound -Protocol UDP -LocalPort 19888 -Action Allow -Profile Private
   New-NetFirewallRule -DisplayName "NetLoad Studio Discovery UDP 19889" -Direction Inbound -Protocol UDP -LocalPort 19889 -Action Allow -Profile Private
   ```
2. **启动**：运行 `dist\NetLoadStudio.exe` 或 `python app_gui.py`（若需重新打包：`.\build_exe.ps1`）。

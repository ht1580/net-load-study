# NetLoad Studio v2.1 — 跨平台局域网在线发现 & 上传/下载双向带宽实验台

支持 **Windows + Linux (Manjaro / Arch)**，单机最高可模拟 **`1024` 台并发设备**：
- **打开即在线**：任意局域网设备打开本软件（或运行 `./run_manjaro.sh agent`），会自动在局域网内标记为 **● 在线**，并同时启动双向测试服务端（TCP + UDP `19888`）与自动发现广播（UDP `19889`）。
- **互可见、一键连接**：所有开启工具的设备会自动出现在左侧 **「🌐 局域网在线设备」** 列表中，单击选中、双击立即开测。
- **真实占用上传 + 下载双向带宽**：支持 **上传 + 下载（双向全双工）**、**仅上传**、**仅下载** 三种方向，支持 **无上限满载** 与精确限速，实时绘制上传/下载双曲线并计算公平性指数（Jain's Fairness Index）与导出 CSV。

> **安全边界**：双端受控架构，客户端默认仅允许连接本机回环（`127.0.0.1`）或局域网私有地址（RFC1918 / Link-Local），不会向公网发包。

---

## 一、Windows ↔ Manjaro Linux 两台设备快速联机（无上限双向占满）

### 1. 在 Manjaro Linux 上拉取并启动

```bash
git clone https://github.com/ht1580/net-load-study.git
cd net-load-study
chmod +x run_manjaro.sh install_manjaro_desktop.sh

# 图形界面需要 tk（如已有可跳过）
sudo pacman -S --needed tk
```

- **图形界面启动（推荐，带图标、在线设备列表与实时上传/下载曲线）**：
  ```bash
  ./run_manjaro.sh
  # 可选：安装到 Manjaro 应用菜单（带软件图标）
  ./install_manjaro_desktop.sh
  ```
- **或无界面终端作为在线节点运行（零 GUI 依赖）**：
  ```bash
  ./run_manjaro.sh agent
  ```

> **防火墙提示（一键部署必看）**：如果 **Manjaro** 或 **Windows** 开启了防火墙，请放行 **TCP/UDP `19888`**（数据传输）和 **UDP `19889`**（局域网在线发现），否则其他设备可能看不到在线状态或无法连接：
> - **Manjaro (`ufw`)**：`sudo ufw allow 19888/tcp && sudo ufw allow 19888/udp && sudo ufw allow 19889/udp`
> - **Manjaro (`firewalld`)**：`sudo firewall-cmd --add-port=19888/tcp --add-port=19888/udp --add-port=19889/udp`（持久化可追加 `--permanent && sudo firewall-cmd --reload`）
> - **Manjaro 一键放行**：`./run_manjaro.sh --setup-firewall`
> - **Windows（管理员 PowerShell 一键放行）**：`.\setup_firewall_windows.ps1`
>
> 完整 Agent 自动部署清单见 [AGENTS.md](AGENTS.md)。

### 2. 在 Windows 上启动并连接 Manjaro

1. 双击 `dist\NetLoadStudio.exe`（或运行 `python app_gui.py`）。
2. 打开后本机自动标记为 **● 局域网在线**，1~2 秒内左侧 **「🌐 局域网在线设备」** 列表会自动显示你的 Manjaro 设备（含设备名、局域网 IP、`Manjaro Linux` 与在线状态）。
3. **单击选中 Manjaro 设备**（或直接 **双击**）：
   - 默认已是 **「上传 + 下载 (双向)」** + **「无上限(满载)」** + **「时长 0 持续运行」**。
   - 点击 **「▶ 开始占用上传/下载带宽」**，Windows 和 Manjaro 两台设备的界面都会同步亮起实时上传（青色）与下载（绿色）双曲线！
4. 如需研究不同并发设备数对上传/下载带宽和公平性的影响：
   - 切到 **「阶梯扫描 (Sweep)」**，保持目标 IP 为 Manjaro，阶梯填 `1,2,4,8,16,32`，跑完后点击 **「导出 CSV」** 即可作图分析。

---

## 二、Windows 打包独立软件（`.exe`）

```powershell
.\build_exe.ps1
```
将在 `dist\NetLoadStudio.exe` 生成带自定义图标的单文件绿色软件。

---

## 三、命令行模式速查（CLI）

```bash
# 1. 作为局域网在线节点运行（自动广播在线 + 响应上传/下载/双向测试）
python3 net_load_study.py agent

# 2. 扫描当前局域网所有在线设备
python3 net_load_study.py discover

# 3. 向目标在线设备发起无上限上传+下载双向满载占用（支持 1~1024 并发，持续直到 Ctrl+C）
python3 net_load_study.py client --host 192.168.1.50 -n 256 --direction both --duration 0

# 4. 设备数阶梯扫描（1~1024 并发满载对比并导出 CSV）
python3 net_load_study.py sweep --host 192.168.1.50 --direction both --device-steps 1,4,16,64,256,512,1024 --duration 15 --csv dual_sweep.csv

# 5. 本机一键回环测试
python3 net_load_study.py loopback -n 8 --direction both --duration 10
```

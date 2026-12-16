#!/usr/bin/env python3
"""
NetLoad Studio — 跨平台局域网自动发现 & 上传/下载双向带宽占用实验台
"""

from __future__ import annotations

import asyncio
import csv
import ctypes
import queue
import socket
import sys
import threading
import time
from collections import deque
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]
    HAS_PIL = False

from net_load_study import (
    DEFAULT_PORT,
    DEFAULT_TCP_CHUNK_KB,
    DEFAULT_UDP_PAYLOAD_BYTES,
    MAX_DEVICES,
    LanDiscoveryService,
    OnlinePeer,
    RunConfig,
    RunSummary,
    SamplePoint,
    SinkServer,
    get_friendly_os_name,
    get_local_lan_ips,
    is_private_or_local_host,
    mbps_from_bytes,
    run_load_experiment,
)


APP_NAME = "NetLoad Studio"
APP_SUBTITLE = "局域网多设备发现 · 上传/下载双向带宽占用实验台"
APP_VERSION = "v2.1"

FONT_UI = "Microsoft YaHei UI" if sys.platform == "win32" else "Sans"
FONT_MONO = "Consolas" if sys.platform == "win32" else "Monospace"

# 深蓝灰现代技术仪表盘配色
C_BG = "#0B1120"
C_CARD = "#131C31"
C_CARD_ALT = "#18233C"
C_INPUT = "#0F172A"
C_BORDER = "#24324D"
C_TEXT = "#F1F5F9"
C_MUTED = "#94A3B8"
C_CYAN = "#38BDF8"
C_CYAN_DARK = "#0284C7"
C_GREEN = "#34D399"
C_PURPLE = "#A78BFA"
C_AMBER = "#FBBF24"
C_RED = "#F43F5E"
C_RED_DARK = "#BE123C"
C_GRID = "#1E293B"


def resource_path(rel_path: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / rel_path


def enable_windows_dpi_and_appid() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "NetLoadStudio.Desktop.2.0"
        )
    except Exception:
        pass


class BandwidthChart(tk.Canvas):
    """自适应实时双曲线图：同时展示上传 (TX) 与下载 (RX) 带宽 (Mbps)。"""

    def __init__(self, master: tk.Widget, max_points: int = 60, **kwargs) -> None:
        super().__init__(
            master,
            bg=C_CARD,
            highlightthickness=1,
            highlightbackground=C_BORDER,
            **kwargs,
        )
        self.max_points = max_points
        self.tx_series: deque[float] = deque(maxlen=max_points)
        self.rx_series: deque[float] = deque(maxlen=max_points)
        self.target_mbps: float | None = None
        self.mode_label: str = "实时上传 / 下载带宽曲线 (Mbps)"
        self.bind("<Configure>", lambda _e: self.redraw())

    def clear(self) -> None:
        self.tx_series.clear()
        self.rx_series.clear()
        self.redraw()

    def set_target(self, target_mbps: float | None, mode_label: str | None = None) -> None:
        self.target_mbps = target_mbps if (target_mbps and target_mbps > 0) else None
        if mode_label:
            self.mode_label = mode_label
        self.redraw()

    def add_point(self, tx_mbps: float, rx_mbps: float) -> None:
        self.tx_series.append(max(0.0, tx_mbps))
        self.rx_series.append(max(0.0, rx_mbps))
        self.redraw()

    def redraw(self) -> None:
        self.delete("all")
        w = max(self.winfo_width(), 320)
        h = max(self.winfo_height(), 180)

        pad_l, pad_r, pad_t, pad_b = 64, 22, 34, 28
        plot_w = max(10, w - pad_l - pad_r)
        plot_h = max(10, h - pad_t - pad_b)

        self.create_text(
            pad_l,
            14,
            text=self.mode_label,
            fill=C_TEXT,
            font=(FONT_UI, 10, "bold"),
            anchor="w",
        )

        # 图例
        lx = w - pad_r
        self.create_text(lx, 14, text="下载 RX", fill=C_GREEN, font=(FONT_UI, 8, "bold"), anchor="e")
        self.create_line(lx - 58, 14, lx - 44, 14, fill=C_GREEN, width=2.4)

        self.create_text(lx - 72, 14, text="上传 TX", fill=C_CYAN, font=(FONT_UI, 8, "bold"), anchor="e")
        self.create_line(lx - 130, 14, lx - 116, 14, fill=C_CYAN, width=2.4)

        if self.target_mbps:
            self.create_text(
                lx - 144,
                14,
                text=f"单向目标 {self.target_mbps:.0f}M",
                fill=C_AMBER,
                font=(FONT_UI, 8),
                anchor="e",
            )
            self.create_line(lx - 235, 14, lx - 220, 14, fill=C_AMBER, width=1.5, dash=(4, 3))

        data_max = max(max(self.tx_series, default=0.0), max(self.rx_series, default=0.0))
        if self.target_mbps:
            data_max = max(data_max, self.target_mbps * 1.12)
        y_max = max(10.0, data_max * 1.15)
        if y_max <= 25:
            y_max = ((int(y_max) // 5) + 1) * 5
        elif y_max <= 150:
            y_max = ((int(y_max) // 25) + 1) * 25
        elif y_max <= 1200:
            y_max = ((int(y_max) // 100) + 1) * 100
        else:
            y_max = ((int(y_max) // 500) + 1) * 500

        for i in range(5):
            frac = i / 4
            y = pad_t + plot_h * (1.0 - frac)
            val = y_max * frac
            self.create_line(pad_l, y, pad_l + plot_w, y, fill=C_GRID, width=1)
            self.create_text(pad_l - 8, y, text=f"{val:.0f}", fill=C_MUTED, font=(FONT_MONO, 8), anchor="e")

        self.create_line(pad_l, pad_t + plot_h, pad_l + plot_w, pad_t + plot_h, fill=C_BORDER, width=1)
        self.create_text(pad_l, h - 10, text=f"最近 {self.max_points} 秒", fill=C_MUTED, font=(FONT_UI, 8), anchor="w")
        self.create_text(pad_l + plot_w, h - 10, text="最新 →", fill=C_MUTED, font=(FONT_UI, 8), anchor="e")

        if self.target_mbps and self.target_mbps <= y_max:
            ty = pad_t + plot_h * (1.0 - self.target_mbps / y_max)
            self.create_line(pad_l, ty, pad_l + plot_w, ty, fill=C_AMBER, width=1.5, dash=(5, 4))

        if not self.tx_series:
            self.create_text(
                pad_l + plot_w / 2,
                pad_t + plot_h / 2,
                text="本机已在线待命 · 点击左侧在线设备或「开始占用」即可实时观测上传与下载曲线",
                fill=C_MUTED,
                font=(FONT_UI, 9),
            )
            return

        n = len(self.tx_series)
        step_x = plot_w / max(self.max_points - 1, 1)
        offset = self.max_points - n

        def to_xy(idx: int, val: float) -> tuple[float, float]:
            x = pad_l + (offset + idx) * step_x
            y = pad_t + plot_h * (1.0 - min(max(val, 0.0), y_max) / y_max)
            return x, y

        # 绘制下载曲线 (RX - 绿色)
        pts_rx: list[float] = []
        for i, v in enumerate(self.rx_series):
            pts_rx.extend(to_xy(i, v))
        if len(pts_rx) >= 4:
            self.create_line(*pts_rx, fill=C_GREEN, width=2.3)

        # 绘制上传曲线 (TX - 青色)
        pts_tx: list[float] = []
        for i, v in enumerate(self.tx_series):
            pts_tx.extend(to_xy(i, v))
        if len(pts_tx) >= 4:
            poly = [pts_tx[0], pad_t + plot_h, *pts_tx, pts_tx[-2], pad_t + plot_h]
            self.create_polygon(*poly, fill="#0D2742", outline="")
            self.create_line(*pts_tx, fill=C_CYAN, width=2.4)

        # 最新点圆点
        tx_x, tx_y = to_xy(n - 1, self.tx_series[-1])
        rx_x, rx_y = to_xy(n - 1, self.rx_series[-1])
        self.create_oval(rx_x - 3.5, rx_y - 3.5, rx_x + 3.5, rx_y + 3.5, fill=C_GREEN, outline=C_BG, width=1.2)
        self.create_oval(tx_x - 3.5, tx_y - 3.5, tx_x + 3.5, tx_y + 3.5, fill=C_CYAN, outline=C_BG, width=1.2)


class NetLoadStudioApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_NAME} — {APP_SUBTITLE}")
        self.root.configure(bg=C_BG)
        self.root.geometry("1260x800")
        self.root.minsize(1080, 700)

        self._load_icons()
        self._configure_ttk_styles()

        # 线程间通信队列
        self.ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()

        # 后台常驻：局域网在线广播 + 双向响应服务端 (端口 19888)
        self.daemon_thread: threading.Thread | None = None
        self.daemon_loop: asyncio.AbstractEventLoop | None = None
        self.daemon_stop: asyncio.Event | None = None
        self.discovery_svc: LanDiscoveryService | None = None
        self.responder_srv: SinkServer | None = None
        self.online_peers: list[OnlinePeer] = []

        # 主动压测任务线程
        self.worker_thread: threading.Thread | None = None
        self.worker_loop: asyncio.AbstractEventLoop | None = None
        self.worker_stop: asyncio.Event | None = None
        self.is_running: bool = False
        self.recorded_samples: list[SamplePoint] = []
        self.lan_ips = get_local_lan_ips()

        # 表单状态（默认：局域网联机 + 上传下载双向 + 无上限满载 + 持续运行）
        self.var_mode = tk.StringVar(value="client")  # client | sweep | loopback
        self.var_host = tk.StringVar(value="127.0.0.1")
        self.var_port = tk.StringVar(value=str(DEFAULT_PORT))
        self.var_protocol = tk.StringVar(value="tcp")
        self.var_direction = tk.StringVar(value="both")  # both | upload | download
        self.var_devices = tk.IntVar(value=16)
        self.var_steps = tk.StringVar(value="1,4,16,64,256,512,1024")
        self.var_cooldown = tk.StringVar(value="1.5")
        self.var_embedded_srv = tk.BooleanVar(value=False)

        self.var_rate_mode = tk.StringVar(value="unlimited")  # unlimited | total | per_device
        self.var_rate_mbps = tk.StringVar(value="100")
        self.var_pattern = tk.StringVar(value="constant")
        self.var_burst_on = tk.StringVar(value="2.0")
        self.var_burst_off = tk.StringVar(value="2.0")
        self.var_duration = tk.StringVar(value="0")
        self.var_chunk_kb = tk.StringVar(value=str(DEFAULT_TCP_CHUNK_KB))
        self.var_udp_bytes = tk.StringVar(value=str(DEFAULT_UDP_PAYLOAD_BYTES))

        self._build_layout()
        self._on_mode_change()
        self._on_rate_mode_change()
        self._on_pattern_change()

        # 启动常驻局域网在线节点服务
        self._start_online_daemon()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll_queue)

    def _load_icons(self) -> None:
        self.header_logo_img: tk.PhotoImage | None = None
        ico_path = resource_path("assets/app_icon.ico")
        png_path = resource_path("assets/app_icon.png")
        png48_path = resource_path("assets/app_icon_48.png")

        if sys.platform == "win32" and ico_path.exists():
            try:
                self.root.iconbitmap(str(ico_path))
            except Exception:
                pass
        if HAS_PIL and png_path.exists():
            try:
                img = Image.open(png_path).convert("RGBA")
                self._win_icon = ImageTk.PhotoImage(img.resize((64, 64), Image.Resampling.LANCZOS))
                self.root.iconphoto(True, self._win_icon)
                self.header_logo_img = ImageTk.PhotoImage(img.resize((36, 36), Image.Resampling.LANCZOS))
            except Exception:
                pass
        elif png48_path.exists():
            try:
                self._win_icon = tk.PhotoImage(file=str(png48_path))
                self.root.iconphoto(True, self._win_icon)
                self.header_logo_img = self._win_icon
            except Exception:
                pass

    def _configure_ttk_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass

        style.configure("TNotebook", background=C_BG, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=C_CARD,
            foreground=C_MUTED,
            padding=(14, 7),
            font=(FONT_UI, 9, "bold"),
            borderwidth=0,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", C_CARD_ALT)],
            foreground=[("selected", C_CYAN)],
        )

        style.configure(
            "Dark.Treeview",
            background=C_CARD,
            foreground=C_TEXT,
            fieldbackground=C_CARD,
            borderwidth=0,
            rowheight=25,
            font=(FONT_MONO, 9),
        )
        style.configure(
            "Dark.Treeview.Heading",
            background=C_CARD_ALT,
            foreground=C_MUTED,
            borderwidth=0,
            font=(FONT_UI, 8, "bold"),
        )
        style.map("Dark.Treeview", background=[("selected", "#1D3557")])

    # ---------------- 布局构建 ----------------

    def _build_layout(self) -> None:
        # 顶部导航栏
        header = tk.Frame(self.root, bg=C_CARD, height=62, highlightthickness=1, highlightbackground=C_BORDER)
        header.pack(fill="x", side="top")
        header.pack_propagate(False)

        left_brand = tk.Frame(header, bg=C_CARD)
        left_brand.pack(side="left", padx=18, pady=8)

        if self.header_logo_img is not None:
            tk.Label(left_brand, image=self.header_logo_img, bg=C_CARD).pack(side="left", padx=(0, 12))

        title_box = tk.Frame(left_brand, bg=C_CARD)
        title_box.pack(side="left")
        tk.Label(
            title_box,
            text=f"{APP_NAME}  {APP_VERSION}",
            bg=C_CARD,
            fg=C_TEXT,
            font=(FONT_UI, 13, "bold"),
        ).pack(anchor="w")
        lan_ip_str = self.lan_ips[0] if self.lan_ips else "127.0.0.1"
        tk.Label(
            title_box,
            text=f"本机: {socket.gethostname()} ({get_friendly_os_name()}) · 局域网 IP: {lan_ip_str}:{DEFAULT_PORT}",
            bg=C_CARD,
            fg=C_MUTED,
            font=(FONT_UI, 8),
        ).pack(anchor="w")

        # 右侧在线状态胶囊
        right_hdr = tk.Frame(header, bg=C_CARD)
        right_hdr.pack(side="right", padx=18)

        self.lbl_online_badge = tk.Label(
            right_hdr,
            text="● 局域网在线 · 等待连接",
            bg="#0D3326",
            fg=C_GREEN,
            font=(FONT_UI, 9, "bold"),
            padx=10,
            pady=4,
        )
        self.lbl_online_badge.pack(side="left", padx=(0, 10))

        self.lbl_status = tk.Label(
            right_hdr,
            text="空闲",
            bg=C_CARD_ALT,
            fg=C_MUTED,
            font=(FONT_UI, 9, "bold"),
            padx=10,
            pady=4,
        )
        self.lbl_status.pack(side="left")

        # 主体容器
        body = tk.Frame(self.root, bg=C_BG)
        body.pack(fill="both", expand=True, padx=14, pady=12)

        # 左侧配置面板（带滚轮滚动）
        left_outer = tk.Frame(body, bg=C_CARD, width=410, highlightthickness=1, highlightbackground=C_BORDER)
        left_outer.pack(side="left", fill="y", padx=(0, 12))
        left_outer.pack_propagate(False)

        left_canvas = tk.Canvas(left_outer, bg=C_CARD, highlightthickness=0)
        left_scroll = tk.Scrollbar(left_outer, orient="vertical", command=left_canvas.yview)
        self.left_panel = tk.Frame(left_canvas, bg=C_CARD)
        self.left_panel.bind(
            "<Configure>", lambda _e: left_canvas.configure(scrollregion=left_canvas.bbox("all"))
        )
        left_win = left_canvas.create_window((0, 0), window=self.left_panel, anchor="nw")
        left_canvas.bind("<Configure>", lambda e: left_canvas.itemconfigure(left_win, width=e.width))
        left_canvas.configure(yscrollcommand=left_scroll.set)
        left_canvas.pack(side="left", fill="both", expand=True)
        left_scroll.pack(side="right", fill="y")

        def _on_mousewheel(event: tk.Event) -> None:
            if getattr(event, "num", None) == 4:
                left_canvas.yview_scroll(-1, "units")
            elif getattr(event, "num", None) == 5:
                left_canvas.yview_scroll(1, "units")
            elif event.delta:
                left_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        def _bind_wheel(_e: tk.Event) -> None:
            left_canvas.bind_all("<MouseWheel>", _on_mousewheel)
            left_canvas.bind_all("<Button-4>", _on_mousewheel)
            left_canvas.bind_all("<Button-5>", _on_mousewheel)

        def _unbind_wheel(_e: tk.Event) -> None:
            left_canvas.unbind_all("<MouseWheel>")
            left_canvas.unbind_all("<Button-4>")
            left_canvas.unbind_all("<Button-5>")

        left_canvas.bind("<Enter>", _bind_wheel)
        left_canvas.bind("<Leave>", _unbind_wheel)

        self._build_control_panel(self.left_panel)

        # 右侧实时监控区
        right_panel = tk.Frame(body, bg=C_BG)
        right_panel.pack(side="left", fill="both", expand=True)
        self._build_dashboard_panel(right_panel)

    def _section_title(self, parent: tk.Widget, text: str) -> None:
        tk.Label(
            parent,
            text=text,
            bg=C_CARD,
            fg=C_CYAN,
            font=(FONT_UI, 9, "bold"),
        ).pack(anchor="w", padx=14, pady=(10, 4))

    def _styled_entry(self, parent: tk.Widget, textvariable: tk.Variable, width: int = 14) -> tk.Entry:
        return tk.Entry(
            parent,
            textvariable=textvariable,
            width=width,
            bg=C_INPUT,
            fg=C_TEXT,
            insertbackground=C_CYAN,
            relief="flat",
            highlightthickness=1,
            highlightbackground=C_BORDER,
            highlightcolor=C_CYAN,
            font=(FONT_MONO, 10),
        )

    def _build_control_panel(self, parent: tk.Frame) -> None:
        # 0. 局域网在线设备列表（自动发现）
        hdr_peer = tk.Frame(parent, bg=C_CARD)
        hdr_peer.pack(fill="x", padx=14, pady=(10, 4))
        tk.Label(
            hdr_peer,
            text="🌐 局域网在线设备 (单击选中 · 双击开测)",
            bg=C_CARD,
            fg=C_GREEN,
            font=(FONT_UI, 9, "bold"),
        ).pack(side="left")
        self.lbl_peer_count = tk.Label(
            hdr_peer,
            text="0 台",
            bg=C_CARD,
            fg=C_MUTED,
            font=(FONT_MONO, 9),
        )
        self.lbl_peer_count.pack(side="right")

        peer_box = tk.Frame(parent, bg=C_INPUT, highlightthickness=1, highlightbackground=C_BORDER)
        peer_box.pack(fill="x", padx=14, pady=(0, 6))

        peer_cols = ("host", "ip", "os", "status")
        self.peer_tree = ttk.Treeview(
            peer_box, columns=peer_cols, show="headings", style="Dark.Treeview", height=4
        )
        for key, label, width in [
            ("host", "设备名", 95),
            ("ip", "IP 地址", 110),
            ("os", "系统", 98),
            ("status", "状态", 56),
        ]:
            self.peer_tree.heading(key, text=label)
            self.peer_tree.column(key, width=width, anchor="center")
        self.peer_tree.pack(fill="x", expand=True)
        self.peer_tree.bind("<<TreeviewSelect>>", self._on_peer_select)
        self.peer_tree.bind("<Double-1>", self._on_peer_double_click)

        # 本机信息条 + 复制 IP
        lan_ip_str = self.lan_ips[0] if self.lan_ips else "127.0.0.1"
        self.lan_bar = tk.Frame(parent, bg=C_CARD_ALT, highlightthickness=1, highlightbackground=C_BORDER)
        self.lan_bar.pack(fill="x", padx=14, pady=(0, 4))
        tk.Label(
            self.lan_bar,
            text=f"本机在线: {lan_ip_str}:{DEFAULT_PORT}",
            bg=C_CARD_ALT,
            fg=C_GREEN,
            font=(FONT_MONO, 8),
        ).pack(side="left", padx=8, pady=4)
        tk.Button(
            self.lan_bar,
            text="复制本机IP",
            command=lambda: self._copy_text(lan_ip_str),
            bg=C_INPUT,
            fg=C_CYAN,
            relief="flat",
            cursor="hand2",
            font=(FONT_UI, 8),
            padx=7,
            pady=1,
        ).pack(side="right", padx=6, pady=3)

        # 1. 快捷预设
        self._section_title(parent, "⚡ 快捷实验预设")
        preset_row = tk.Frame(parent, bg=C_CARD)
        preset_row.pack(fill="x", padx=14, pady=(0, 4))

        presets = [
            ("双向无上限", lambda: self._apply_preset("client", "both", 16, "unlimited", "0", "0")),
            ("阶梯满载", lambda: self._apply_preset("sweep", "both", 16, "unlimited", "0", "10")),
            ("100M·10设备", lambda: self._apply_preset("client", "both", 10, "total", "100", "0")),
            ("本机回环", lambda: self._apply_preset("loopback", "both", 8, "unlimited", "0", "10")),
        ]
        for label, cmd in presets:
            tk.Button(
                preset_row,
                text=label,
                command=cmd,
                bg=C_CARD_ALT,
                fg=C_TEXT,
                activebackground="#233354",
                activeforeground=C_CYAN,
                relief="flat",
                cursor="hand2",
                font=(FONT_UI, 8),
                padx=7,
                pady=4,
            ).pack(side="left", padx=(0, 5), pady=2)

        # 2. 连接与模式
        self._section_title(parent, "1. 测试模式与目标设备")
        mode_row = tk.Frame(parent, bg=C_CARD)
        mode_row.pack(fill="x", padx=14)
        for txt, val in [
            ("局域网联机 (Client)", "client"),
            ("阶梯扫描 (Sweep)", "sweep"),
            ("本机回环", "loopback"),
        ]:
            tk.Radiobutton(
                mode_row,
                text=txt,
                variable=self.var_mode,
                value=val,
                command=self._on_mode_change,
                bg=C_CARD,
                fg=C_TEXT,
                selectcolor=C_INPUT,
                activebackground=C_CARD,
                activeforeground=C_CYAN,
                font=(FONT_UI, 9),
            ).pack(side="left", padx=(0, 6))

        conn_grid = tk.Frame(parent, bg=C_CARD)
        conn_grid.pack(fill="x", padx=14, pady=(4, 0))
        tk.Label(conn_grid, text="目标 IP:", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).grid(
            row=0, column=0, sticky="w", pady=3
        )
        self.ent_host = self._styled_entry(conn_grid, self.var_host, width=16)
        self.ent_host.grid(row=0, column=1, sticky="w", padx=(6, 12), pady=3)

        tk.Label(conn_grid, text="端口:", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).grid(
            row=0, column=2, sticky="w", pady=3
        )
        self.ent_port = self._styled_entry(conn_grid, self.var_port, width=7)
        self.ent_port.grid(row=0, column=3, sticky="w", padx=(6, 0), pady=3)

        tk.Label(conn_grid, text="协议:", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).grid(
            row=1, column=0, sticky="w", pady=3
        )
        proto_box = tk.Frame(conn_grid, bg=C_CARD)
        proto_box.grid(row=1, column=1, columnspan=3, sticky="w", padx=(6, 0), pady=3)
        for p_text, p_val in [("TCP (推荐)", "tcp"), ("UDP", "udp")]:
            tk.Radiobutton(
                proto_box,
                text=p_text,
                variable=self.var_protocol,
                value=p_val,
                bg=C_CARD,
                fg=C_TEXT,
                selectcolor=C_INPUT,
                activebackground=C_CARD,
                activeforeground=C_CYAN,
                font=(FONT_MONO, 9, "bold"),
            ).pack(side="left", padx=(0, 14))

        self.chk_embedded = tk.Checkbutton(
            parent,
            text="阶梯扫描仅在本机回环运行 (127.0.0.1)",
            variable=self.var_embedded_srv,
            command=self._on_mode_change,
            bg=C_CARD,
            fg=C_MUTED,
            selectcolor=C_INPUT,
            activebackground=C_CARD,
            activeforeground=C_TEXT,
            font=(FONT_UI, 8),
        )

        # 3. 带宽方向、设备数与速率
        self.load_section = tk.Frame(parent, bg=C_CARD)
        self.load_section.pack(fill="x")

        self._section_title(self.load_section, "2. 带宽方向 (上传 / 下载)")
        dir_row = tk.Frame(self.load_section, bg=C_CARD)
        dir_row.pack(fill="x", padx=14, pady=(0, 4))
        for txt, val in [
            ("上传 + 下载 (双向)", "both"),
            ("仅上传", "upload"),
            ("仅下载", "download"),
        ]:
            tk.Radiobutton(
                dir_row,
                text=txt,
                variable=self.var_direction,
                value=val,
                bg=C_CARD,
                fg=C_TEXT,
                selectcolor=C_INPUT,
                activebackground=C_CARD,
                activeforeground=C_CYAN,
                font=(FONT_UI, 9, "bold" if val == "both" else "normal"),
            ).pack(side="left", padx=(0, 8))

        self._section_title(self.load_section, "3. 模拟设备数与速率上限")

        self.single_dev_frame = tk.Frame(self.load_section, bg=C_CARD)
        self.single_dev_frame.pack(fill="x", padx=14, pady=2)
        dev_top = tk.Frame(self.single_dev_frame, bg=C_CARD)
        dev_top.pack(fill="x")
        tk.Label(dev_top, text=f"并发连接/模拟设备数 (1~{MAX_DEVICES}):", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).pack(
            side="left"
        )
        self.ent_devices = self._styled_entry(dev_top, self.var_devices, width=8)
        self.ent_devices.pack(side="right")

        self.scale_devices = tk.Scale(
            self.single_dev_frame,
            from_=1,
            to=MAX_DEVICES,
            orient="horizontal",
            variable=self.var_devices,
            showvalue=False,
            bg=C_CARD,
            fg=C_CYAN,
            troughcolor=C_INPUT,
            activebackground=C_CYAN,
            highlightthickness=0,
            bd=0,
        )
        self.scale_devices.pack(fill="x", pady=(2, 3))

        dev_chips = tk.Frame(self.single_dev_frame, bg=C_CARD)
        dev_chips.pack(fill="x", pady=(0, 4))
        for d_cnt in (16, 64, 256, 512, 1024):
            tk.Button(
                dev_chips,
                text=f"{d_cnt}台",
                command=lambda n=d_cnt: self.var_devices.set(n),
                bg=C_INPUT,
                fg=C_GREEN if d_cnt == 1024 else C_CYAN,
                activebackground=C_CARD_ALT,
                activeforeground=C_TEXT,
                relief="flat",
                cursor="hand2",
                font=(FONT_MONO, 8, "bold"),
                padx=7,
                pady=2,
            ).pack(side="left", padx=(0, 5))

        self.sweep_dev_frame = tk.Frame(self.load_section, bg=C_CARD)
        tk.Label(self.sweep_dev_frame, text="设备阶梯:", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).grid(
            row=0, column=0, sticky="w", pady=2
        )
        self._styled_entry(self.sweep_dev_frame, self.var_steps, width=20).grid(
            row=0, column=1, sticky="w", padx=(8, 0), pady=2
        )
        tk.Label(self.sweep_dev_frame, text="阶梯冷却(秒):", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).grid(
            row=1, column=0, sticky="w", pady=2
        )
        self._styled_entry(self.sweep_dev_frame, self.var_cooldown, width=8).grid(
            row=1, column=1, sticky="w", padx=(8, 0), pady=2
        )

        self.rate_mode_row = tk.Frame(self.load_section, bg=C_CARD)
        self.rate_mode_row.pack(fill="x", padx=14, pady=(4, 2))
        for txt, val in [("无上限(满载)", "unlimited"), ("总带宽", "total"), ("单设备", "per_device")]:
            tk.Radiobutton(
                self.rate_mode_row,
                text=txt,
                variable=self.var_rate_mode,
                value=val,
                command=self._on_rate_mode_change,
                bg=C_CARD,
                fg=C_TEXT,
                selectcolor=C_INPUT,
                activebackground=C_CARD,
                activeforeground=C_CYAN,
                font=(FONT_UI, 9),
            ).pack(side="left", padx=(0, 8))

        self.rate_input_row = tk.Frame(self.load_section, bg=C_CARD)
        self.rate_input_row.pack(fill="x", padx=14, pady=2)
        tk.Label(
            self.rate_input_row, text="单向限速 (Mbps):", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)
        ).pack(side="left")
        self.ent_rate = self._styled_entry(self.rate_input_row, self.var_rate_mbps, width=10)
        self.ent_rate.pack(side="left", padx=(8, 0))

        self.rate_chips_row = tk.Frame(self.load_section, bg=C_CARD)
        self.rate_chips_row.pack(fill="x", padx=14, pady=(2, 4))
        for label, cmd in [
            ("无上限", lambda: self._set_unlimited()),
            ("50M", lambda: self._set_quick_rate("50")),
            ("100M", lambda: self._set_quick_rate("100")),
            ("300M", lambda: self._set_quick_rate("300")),
            ("1000M", lambda: self._set_quick_rate("1000")),
        ]:
            tk.Button(
                self.rate_chips_row,
                text=label,
                command=cmd,
                bg=C_INPUT,
                fg=C_CYAN,
                activebackground=C_CARD_ALT,
                activeforeground=C_TEXT,
                relief="flat",
                cursor="hand2",
                font=(FONT_MONO, 8, "bold"),
                padx=7,
                pady=2,
            ).pack(side="left", padx=(0, 5))

        # 4. 形态与时长
        self._section_title(self.load_section, "4. 流量形态与时长")
        pat_row = tk.Frame(self.load_section, bg=C_CARD)
        pat_row.pack(fill="x", padx=14, pady=2)
        for txt, val in [("恒定", "constant"), ("突发脉冲", "burst"), ("低速心跳", "idle-keepalive")]:
            tk.Radiobutton(
                pat_row,
                text=txt,
                variable=self.var_pattern,
                value=val,
                command=self._on_pattern_change,
                bg=C_CARD,
                fg=C_TEXT,
                selectcolor=C_INPUT,
                activebackground=C_CARD,
                activeforeground=C_CYAN,
                font=(FONT_UI, 9),
            ).pack(side="left", padx=(0, 8))

        self.burst_row = tk.Frame(self.load_section, bg=C_CARD)
        tk.Label(self.burst_row, text="发包(s):", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 8)).pack(side="left")
        self._styled_entry(self.burst_row, self.var_burst_on, width=6).pack(side="left", padx=(4, 10))
        tk.Label(self.burst_row, text="静默(s):", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 8)).pack(side="left")
        self._styled_entry(self.burst_row, self.var_burst_off, width=6).pack(side="left", padx=(4, 0))

        self.param_grid = tk.Frame(self.load_section, bg=C_CARD)
        self.param_grid.pack(fill="x", padx=14, pady=(4, 4))
        tk.Label(self.param_grid, text="时长(秒, 0=持续):", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).grid(
            row=0, column=0, sticky="w", pady=2
        )
        self._styled_entry(self.param_grid, self.var_duration, width=8).grid(row=0, column=1, sticky="w", padx=6, pady=2)

        tk.Label(self.param_grid, text="TCP块(KB):", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).grid(
            row=1, column=0, sticky="w", pady=2
        )
        self._styled_entry(self.param_grid, self.var_chunk_kb, width=8).grid(row=1, column=1, sticky="w", padx=6, pady=2)
        tk.Label(self.param_grid, text="UDP包(B):", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).grid(
            row=1, column=2, sticky="w", padx=(8, 0), pady=2
        )
        self._styled_entry(self.param_grid, self.var_udp_bytes, width=7).grid(row=1, column=3, sticky="w", padx=4, pady=2)

        # 5. 主控按钮
        self.action_box = tk.Frame(parent, bg=C_CARD)
        self.action_box.pack(fill="x", padx=14, pady=(10, 14))

        self.btn_start = tk.Button(
            self.action_box,
            text="▶  开始占用上传/下载带宽",
            command=self.start_run,
            bg=C_CYAN_DARK,
            fg="#FFFFFF",
            activebackground=C_CYAN,
            activeforeground="#0B1120",
            relief="flat",
            cursor="hand2",
            font=(FONT_UI, 10, "bold"),
            pady=9,
        )
        self.btn_start.pack(fill="x", pady=(0, 8))

        sub_btns = tk.Frame(self.action_box, bg=C_CARD)
        sub_btns.pack(fill="x")

        self.btn_stop = tk.Button(
            sub_btns,
            text="■  立即停止",
            command=self.stop_run,
            bg=C_CARD_ALT,
            fg=C_MUTED,
            activebackground=C_RED_DARK,
            activeforeground="#FFFFFF",
            relief="flat",
            cursor="hand2",
            state="disabled",
            font=(FONT_UI, 9, "bold"),
            pady=7,
        )
        self.btn_stop.pack(side="left", fill="x", expand=True, padx=(0, 6))

        tk.Button(
            sub_btns,
            text="导出 CSV",
            command=self.export_csv,
            bg=C_CARD_ALT,
            fg=C_TEXT,
            activebackground="#233354",
            activeforeground=C_CYAN,
            relief="flat",
            cursor="hand2",
            font=(FONT_UI, 9),
            padx=12,
            pady=7,
        ).pack(side="left", padx=(0, 6))

        tk.Button(
            sub_btns,
            text="清空",
            command=self.clear_views,
            bg=C_CARD_ALT,
            fg=C_MUTED,
            activebackground="#233354",
            activeforeground=C_TEXT,
            relief="flat",
            cursor="hand2",
            font=(FONT_UI, 9),
            padx=10,
            pady=7,
        ).pack(side="left")

    def _build_dashboard_panel(self, parent: tk.Frame) -> None:
        kpi_row = tk.Frame(parent, bg=C_BG)
        kpi_row.pack(fill="x", pady=(0, 10))
        for i in range(4):
            kpi_row.columnconfigure(i, weight=1, uniform="kpi")

        self.kpi_tx_val, self.kpi_tx_sub = self._make_kpi_card(
            kpi_row, 0, "实时上传 (TX)", "0.00 Mbps", "累计上传: 0.00 MiB", C_CYAN
        )
        self.kpi_rx_val, self.kpi_rx_sub = self._make_kpi_card(
            kpi_row, 1, "实时下载 (RX)", "0.00 Mbps", "累计下载: 0.00 MiB", C_GREEN
        )
        self.kpi_sum_val, self.kpi_sum_sub = self._make_kpi_card(
            kpi_row, 2, "双向总带宽 (TX+RX)", "0.00 Mbps", "在线模拟设备: 0 / 0", C_PURPLE
        )
        self.kpi_fair_val, self.kpi_fair_sub = self._make_kpi_card(
            kpi_row, 3, "公平性指数 J", "1.0000", "单设备均值 0.00M · 错 0", C_AMBER
        )

        self.chart = BandwidthChart(parent, max_points=60, height=280)
        self.chart.pack(fill="both", expand=True, pady=(0, 10))

        nb = ttk.Notebook(parent)
        nb.pack(fill="both", expand=True)

        tab_table = tk.Frame(nb, bg=C_CARD)
        nb.add(tab_table, text="  设备阶梯对比表  ")

        cols = ("step", "proto", "dir", "devices", "tx_mbps", "rx_mbps", "total_mbps", "fairness", "mib", "errors")
        self.tree = ttk.Treeview(tab_table, columns=cols, show="headings", style="Dark.Treeview", height=7)
        for key, title, width in [
            ("step", "阶段", 92),
            ("proto", "协议", 50),
            ("dir", "方向", 62),
            ("devices", "设备数", 56),
            ("tx_mbps", "上传(Mbps)", 96),
            ("rx_mbps", "下载(Mbps)", 96),
            ("total_mbps", "双向合计", 96),
            ("fairness", "公平性J", 72),
            ("mib", "总流量MiB", 86),
            ("errors", "错", 42),
        ]:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor="center")

        tree_scroll = tk.Scrollbar(tab_table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        tree_scroll.pack(side="right", fill="y")

        tab_log = tk.Frame(nb, bg=C_CARD)
        nb.add(tab_log, text="  实时采样日志  ")

        self.txt_log = tk.Text(
            tab_log,
            bg=C_INPUT,
            fg=C_TEXT,
            insertbackground=C_CYAN,
            relief="flat",
            font=(FONT_MONO, 9),
            height=8,
            state="disabled",
            padx=10,
            pady=8,
        )
        log_scroll = tk.Scrollbar(tab_log, orient="vertical", command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=log_scroll.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")

    def _make_kpi_card(
        self, parent: tk.Widget, col: int, title: str, value: str, sub: str, accent: str
    ) -> tuple[tk.Label, tk.Label]:
        padx = (0, 8) if col < 3 else (0, 0)
        card = tk.Frame(parent, bg=C_CARD, highlightthickness=1, highlightbackground=C_BORDER)
        card.grid(row=0, column=col, sticky="nsew", padx=padx)

        tk.Label(card, text=title, bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 8, "bold")).pack(
            anchor="w", padx=14, pady=(10, 2)
        )
        lbl_val = tk.Label(card, text=value, bg=C_CARD, fg=accent, font=(FONT_MONO, 17, "bold"))
        lbl_val.pack(anchor="w", padx=14)
        lbl_sub = tk.Label(card, text=sub, bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 8))
        lbl_sub.pack(anchor="w", padx=14, pady=(2, 10))
        return lbl_val, lbl_sub

    # ---------------- 常驻局域网在线节点与自动发现 ----------------

    def _start_online_daemon(self) -> None:
        def runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.daemon_loop = loop
            self.daemon_stop = asyncio.Event()
            try:
                loop.run_until_complete(self._coro_online_daemon())
            except Exception as exc:
                self.ui_queue.put(("log", f"[常驻在线服务警告] {exc}"))
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

        self.daemon_thread = threading.Thread(target=runner, daemon=True)
        self.daemon_thread.start()

    async def _coro_online_daemon(self) -> None:
        assert self.daemon_stop is not None
        srv = SinkServer("0.0.0.0", DEFAULT_PORT, "both", quiet=True)
        self.responder_srv = srv
        srv_ok = False
        try:
            await srv.start()
            srv_ok = True
            self.ui_queue.put(
                ("log", f"[本机已上线] 双向测试服务端已就绪 0.0.0.0:{DEFAULT_PORT} (TCP+UDP)，局域网其他设备可直接连接本机。")
            )
            self.ui_queue.put(
                (
                    "log",
                    "[防火墙提示] 若局域网其他设备看不到本机或无法连接，请放行 TCP/UDP 19888（数据传输）与 UDP 19889（在线发现）：\n"
                    "  • Manjaro (ufw):       sudo ufw allow 19888/tcp && sudo ufw allow 19888/udp && sudo ufw allow 19889/udp\n"
                    "  • Manjaro (firewalld): sudo firewall-cmd --add-port=19888/tcp --add-port=19888/udp --add-port=19889/udp\n"
                    "  • Windows (管理员PS):  .\\setup_firewall_windows.ps1",
                )
            )
        except OSError as exc:
            self.ui_queue.put(
                ("log", f"[提示] 端口 {DEFAULT_PORT} 已被占用（可能已运行另一实例），仅启用设备发现：{exc}")
            )

        disc = LanDiscoveryService(
            service_port=DEFAULT_PORT,
            on_peers_changed=lambda peers: self.ui_queue.put(("peers", peers)),
        )
        self.discovery_svc = disc
        await disc.start()

        prev_rx = 0
        prev_tx = 0
        prev_t = time.perf_counter()

        try:
            while not self.daemon_stop.is_set():
                try:
                    await asyncio.wait_for(self.daemon_stop.wait(), timeout=1.0)
                    break
                except asyncio.TimeoutError:
                    pass

                if srv_ok:
                    now = time.perf_counter()
                    dt = max(0.001, now - prev_t)
                    cur_rx = srv.stats.bytes_received
                    cur_tx = srv.stats.bytes_sent
                    rx_mbps = mbps_from_bytes(cur_rx - prev_rx, dt)
                    tx_mbps = mbps_from_bytes(cur_tx - prev_tx, dt)
                    prev_rx = cur_rx
                    prev_tx = cur_tx
                    prev_t = now
                    peers_cnt = srv.stats.active_tcp_clients + len(srv.stats.udp_peers)
                    # 当本机没有主动发起客户端任务、但有局域网其他设备连入本机时，实时展示被动压测流量
                    if peers_cnt > 0 or rx_mbps > 0.05 or tx_mbps > 0.05:
                        self.ui_queue.put(
                            (
                                "passive_sample",
                                {
                                    "peers": peers_cnt,
                                    "rx_mbps": rx_mbps,
                                    "tx_mbps": tx_mbps,
                                    "total_rx_mib": cur_rx / (1024.0 * 1024.0),
                                    "total_tx_mib": cur_tx / (1024.0 * 1024.0),
                                },
                            )
                        )
        finally:
            await disc.stop()
            if srv_ok:
                await srv.stop()

    # ---------------- UI 事件 ----------------

    def _copy_text(self, text: str) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self._append_log(f"[提示] 已复制本机局域网 IP: {text}")

    def _on_peer_select(self, _event: tk.Event) -> None:
        sel = self.peer_tree.selection()
        if not sel:
            return
        values = self.peer_tree.item(sel[0], "values")
        if not values:
            return
        ip_port = str(values[1])
        if ":" in ip_port:
            ip, port = ip_port.rsplit(":", 1)
        else:
            ip, port = ip_port, str(DEFAULT_PORT)
        self.var_host.set(ip)
        self.var_port.set(port)
        if self.var_mode.get() == "loopback":
            self.var_mode.set("client")
        elif self.var_mode.get() == "sweep":
            self.var_embedded_srv.set(False)
        self._on_mode_change()
        self._append_log(f"[已选定目标] {values[0]} ({ip}:{port} · {values[2]})")

    def _on_peer_double_click(self, event: tk.Event) -> None:
        self._on_peer_select(event)
        if not self.is_running:
            self.start_run()

    def _apply_preset(
        self, mode: str, direction: str, devices: int, rate_mode: str, rate_val: str, duration: str
    ) -> None:
        if self.is_running:
            return
        self.var_mode.set(mode)
        self.var_direction.set(direction)
        self.var_devices.set(devices)
        self.var_rate_mode.set(rate_mode)
        self.var_rate_mbps.set(rate_val)
        self.var_duration.set(duration)
        if mode == "sweep":
            self.var_embedded_srv.set(self.var_host.get().strip() in {"127.0.0.1", "localhost", ""})
        self._on_mode_change()
        self._on_rate_mode_change()

    def _set_unlimited(self) -> None:
        self.var_rate_mode.set("unlimited")
        self._on_rate_mode_change()

    def _set_quick_rate(self, val: str) -> None:
        if self.var_rate_mode.get() == "unlimited":
            self.var_rate_mode.set("total")
            self._on_rate_mode_change()
        self.var_rate_mbps.set(val)

    def _on_mode_change(self) -> None:
        mode = self.var_mode.get()
        is_sweep = mode == "sweep"
        is_loopback = mode == "loopback"

        if is_loopback:
            self.var_host.set("127.0.0.1")
            self.ent_host.configure(state="disabled")
            self.chk_embedded.pack_forget()
        elif is_sweep:
            if not self.chk_embedded.winfo_manager():
                self.chk_embedded.pack(anchor="w", padx=14, pady=(2, 0), before=self.load_section)
            if self.var_embedded_srv.get():
                self.var_host.set("127.0.0.1")
                self.ent_host.configure(state="disabled")
            else:
                self.ent_host.configure(state="normal")
        else:
            self.chk_embedded.pack_forget()
            self.ent_host.configure(state="normal")

        if is_sweep:
            self.single_dev_frame.pack_forget()
            if not self.sweep_dev_frame.winfo_manager():
                self.sweep_dev_frame.pack(fill="x", padx=14, pady=2, before=self.rate_mode_row)
            if self.var_duration.get().strip() == "0":
                self.var_duration.set("10")
        else:
            self.sweep_dev_frame.pack_forget()
            if not self.single_dev_frame.winfo_manager():
                self.single_dev_frame.pack(fill="x", padx=14, pady=2, before=self.rate_mode_row)

    def _on_rate_mode_change(self) -> None:
        state = "disabled" if self.var_rate_mode.get() == "unlimited" else "normal"
        self.ent_rate.configure(state=state)

    def _on_pattern_change(self) -> None:
        if self.var_pattern.get() == "burst":
            if not self.burst_row.winfo_manager():
                self.burst_row.pack(fill="x", padx=14, pady=(2, 4), before=self.param_grid)
        else:
            self.burst_row.pack_forget()

    def _append_log(self, msg: str) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", msg + "\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def clear_views(self) -> None:
        if self.is_running:
            return
        self.chart.clear()
        self.recorded_samples.clear()
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")
        self.kpi_tx_val.configure(text="0.00 Mbps")
        self.kpi_rx_val.configure(text="0.00 Mbps")
        self.kpi_sum_val.configure(text="0.00 Mbps")
        self.kpi_fair_val.configure(text="1.0000")

    def export_csv(self) -> None:
        if not self.recorded_samples:
            messagebox.showinfo("暂无数据", "当前还没有采样数据，请先运行一次实验后再导出 CSV。")
            return
        default_name = f"netload_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        file_path = filedialog.asksaveasfilename(
            title="导出实验采样 CSV",
            defaultextension=".csv",
            initialfile=default_name,
            filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")],
        )
        if not file_path:
            return
        try:
            with open(file_path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                writer.writerow(
                    [
                        "timestamp",
                        "step",
                        "protocol",
                        "direction",
                        "pattern",
                        "target_devices",
                        "active_devices",
                        "elapsed_sec",
                        "tx_total_mbps",
                        "rx_total_mbps",
                        "combined_mbps",
                        "avg_per_device_mbps",
                        "min_device_mbps",
                        "max_device_mbps",
                        "jain_fairness",
                        "cumulative_tx_bytes",
                        "cumulative_rx_bytes",
                        "errors",
                    ]
                )
                for s in self.recorded_samples:
                    writer.writerow(
                        [
                            s.timestamp,
                            s.step,
                            s.protocol,
                            s.direction,
                            s.pattern,
                            s.target_devices,
                            s.active_devices,
                            round(s.elapsed_sec, 3),
                            round(s.tx_total_mbps, 4),
                            round(s.rx_total_mbps, 4),
                            round(s.combined_mbps, 4),
                            round(s.avg_per_device_mbps, 4),
                            round(s.min_device_mbps, 4),
                            round(s.max_device_mbps, 4),
                            round(s.jain_fairness, 6),
                            s.cumulative_tx_bytes,
                            s.cumulative_rx_bytes,
                            s.errors,
                        ]
                    )
            self._append_log(f"[CSV] 已导出 {len(self.recorded_samples)} 条采样记录至: {file_path}")
            messagebox.showinfo("导出成功", f"已保存 {len(self.recorded_samples)} 条记录至:\n{file_path}")
        except OSError as exc:
            messagebox.showerror("导出失败", str(exc))

    # ---------------- 主动带宽占用任务 ----------------

    def _set_running_ui(self, running: bool, status_text: str, status_color: str) -> None:
        self.is_running = running
        self.lbl_status.configure(text=status_text, fg=status_color)
        if self.discovery_svc is not None:
            self.discovery_svc.set_status("testing" if running else "online")
        if running:
            self.btn_start.configure(state="disabled", bg=C_CARD_ALT, fg=C_MUTED)
            self.btn_stop.configure(state="normal", bg=C_RED, fg="#FFFFFF")
        else:
            self.btn_start.configure(state="normal", bg=C_CYAN_DARK, fg="#FFFFFF")
            self.btn_stop.configure(state="disabled", bg=C_CARD_ALT, fg=C_MUTED)

    def start_run(self) -> None:
        if self.is_running:
            return

        mode = self.var_mode.get()
        try:
            port = int(self.var_port.get().strip())
            if not (1 <= port <= 65535):
                raise ValueError("端口必须在 1 ~ 65535 之间")
        except ValueError as e:
            messagebox.showerror("参数错误", f"端口无效: {e}")
            return

        host = "127.0.0.1" if (mode == "loopback" or (mode == "sweep" and self.var_embedded_srv.get())) else self.var_host.get().strip()
        if not host:
            messagebox.showerror("参数错误", "请点击上方「局域网在线设备」列表选择目标，或输入目标局域网 IP。")
            return
        if not is_private_or_local_host(host):
            messagebox.showwarning(
                "安全限制",
                f"目标地址 '{host}' 不是本机回环或局域网私有地址。\n本软件仅允许在局域网或本机内开展带宽占用实验。",
            )
            return

        try:
            rate_mode = self.var_rate_mode.get()
            rate_val = float(self.var_rate_mbps.get().strip()) if rate_mode != "unlimited" else 0.0
            if rate_val < 0:
                raise ValueError("速率不能为负数")
            duration = float(self.var_duration.get().strip())
            if duration < 0:
                raise ValueError("时长不能为负数")
            chunk_kb = max(1, int(self.var_chunk_kb.get().strip()))
            udp_bytes = max(64, int(self.var_udp_bytes.get().strip()))
            burst_on = max(0.1, float(self.var_burst_on.get().strip()))
            burst_off = max(0.1, float(self.var_burst_off.get().strip()))

            if mode == "sweep":
                steps = [int(x.strip()) for x in self.var_steps.get().split(",") if x.strip()]
                if not steps or any(s <= 0 or s > MAX_DEVICES for s in steps):
                    raise ValueError(f"设备阶梯必须为 1~{MAX_DEVICES} 的正整数列表，例如 1,4,16,64,256,1024")
                if duration <= 0:
                    raise ValueError("阶梯扫描模式下每阶段时长必须大于 0 秒")
                cooldown = max(0.0, float(self.var_cooldown.get().strip()))
                devices = steps[0]
            else:
                devices = int(self.var_devices.get())
                if not (1 <= devices <= MAX_DEVICES):
                    raise ValueError(f"模拟设备数量必须在 1 ~ {MAX_DEVICES} 之间")
                steps = [devices]
                cooldown = 0.0
        except ValueError as e:
            messagebox.showerror("参数错误", str(e))
            return

        protocol = self.var_protocol.get()
        direction = self.var_direction.get()
        per_dev_mbps = rate_val if rate_mode == "per_device" else None
        total_mbps = rate_val if rate_mode == "total" else None
        target_hint = total_mbps if total_mbps is not None else (per_dev_mbps * devices if per_dev_mbps else None)

        dir_cn = {"both": "上传+下载双向", "upload": "仅上传", "download": "仅下载"}[direction]
        self.chart.clear()
        self.chart.set_target(target_hint, mode_label=f"实时带宽 ({protocol.upper()} · {dir_cn} · 目标 {host})")
        self._set_running_ui(True, f"{dir_cn}占用中", C_CYAN)

        params = dict(
            mode=mode,
            host=host,
            port=port,
            protocol=protocol,
            direction=direction,
            steps=steps,
            cooldown=cooldown,
            per_dev_mbps=per_dev_mbps,
            total_mbps=total_mbps,
            chunk_kb=chunk_kb,
            udp_bytes=udp_bytes,
            pattern=self.var_pattern.get(),
            burst_on=burst_on,
            burst_off=burst_off,
            duration=duration,
        )
        self._launch_worker(self._coro_load(params))

    def _launch_worker(self, coro) -> None:
        def runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.worker_loop = loop
            self.worker_stop = asyncio.Event()
            try:
                loop.run_until_complete(coro)
            except Exception as exc:
                self.ui_queue.put(("error", str(exc)))
            finally:
                self.ui_queue.put(("done", None))
                try:
                    loop.close()
                except Exception:
                    pass
                self.worker_loop = None
                self.worker_stop = None

        self.worker_thread = threading.Thread(target=runner, daemon=True)
        self.worker_thread.start()

    def stop_run(self) -> None:
        if not self.is_running:
            return
        self.lbl_status.configure(text="正在停止...", fg=C_AMBER)
        if self.worker_loop is not None and self.worker_stop is not None:
            self.worker_loop.call_soon_threadsafe(self.worker_stop.set)

    async def _coro_load(self, p: dict) -> None:
        steps: list[int] = p["steps"]
        for idx, dev_count in enumerate(steps):
            if self.worker_stop is not None and self.worker_stop.is_set():
                break
            step_label = f"阶梯{idx + 1}({dev_count}台)" if p["mode"] == "sweep" else f"{dev_count}设备"
            target_hint = (
                p["total_mbps"]
                if p["total_mbps"] is not None
                else (p["per_dev_mbps"] * dev_count if p["per_dev_mbps"] is not None else None)
            )
            self.ui_queue.put(("chart_target", target_hint))

            cfg = RunConfig(
                host=p["host"],
                port=p["port"],
                protocol=p["protocol"],
                direction=p["direction"],
                devices=dev_count,
                per_device_mbps=p["per_dev_mbps"],
                total_mbps=p["total_mbps"],
                chunk_kb=p["chunk_kb"],
                udp_payload_bytes=p["udp_bytes"],
                pattern=p["pattern"],
                burst_on_sec=p["burst_on"],
                burst_off_sec=p["burst_off"],
                duration=p["duration"],
                interval=1.0,
                csv_path=None,
                step_label=step_label,
            )
            summary = await run_load_experiment(
                cfg,
                external_stop=self.worker_stop,
                on_sample=lambda s: self.ui_queue.put(("sample", s)),
                on_log=lambda m: self.ui_queue.put(("log", m)),
                quiet=True,
            )
            self.ui_queue.put(("summary", (step_label, summary)))

            if idx < len(steps) - 1 and p["cooldown"] > 0:
                if self.worker_stop is not None:
                    try:
                        await asyncio.wait_for(self.worker_stop.wait(), timeout=p["cooldown"])
                        break
                    except asyncio.TimeoutError:
                        pass

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    self._append_log(str(payload))
                elif kind == "peers":
                    peers: list[OnlinePeer] = payload  # type: ignore[assignment]
                    self.online_peers = peers
                    self._refresh_peer_tree(peers)
                elif kind == "chart_target":
                    self.chart.set_target(payload)  # type: ignore[arg-type]
                elif kind == "sample":
                    s: SamplePoint = payload  # type: ignore[assignment]
                    self.recorded_samples.append(s)
                    self.chart.add_point(s.tx_total_mbps, s.rx_total_mbps)
                    self.kpi_tx_val.configure(text=f"{s.tx_total_mbps:.2f} Mbps")
                    self.kpi_tx_sub.configure(text=f"累计上传: {s.cumulative_tx_bytes / 1048576:.2f} MiB")
                    self.kpi_rx_val.configure(text=f"{s.rx_total_mbps:.2f} Mbps")
                    self.kpi_rx_sub.configure(text=f"累计下载: {s.cumulative_rx_bytes / 1048576:.2f} MiB")
                    self.kpi_sum_val.configure(text=f"{s.combined_mbps:.2f} Mbps")
                    self.kpi_sum_sub.configure(text=f"在线模拟设备: {s.active_devices} / {s.target_devices}")
                    self.kpi_fair_val.configure(text=f"{s.jain_fairness:.4f}")
                    self.kpi_fair_sub.configure(
                        text=f"单设备均值 {s.avg_per_device_mbps:.2f}M · 错 {s.errors}"
                    )
                    self._append_log(
                        f"[{s.elapsed_sec:6.1f}s] {s.step} | 在线 {s.active_devices}/{s.target_devices} | "
                        f"上传 {s.tx_total_mbps:7.2f}M | 下载 {s.rx_total_mbps:7.2f}M | "
                        f"合计 {s.combined_mbps:7.2f}M | J={s.jain_fairness:.4f} | 错={s.errors}"
                    )
                elif kind == "passive_sample":
                    if not self.is_running:
                        d: dict = payload  # type: ignore[assignment]
                        self.chart.set_target(None, mode_label="被动响应局域网对端压测 (实时上传/下载 Mbps)")
                        self.chart.add_point(d["tx_mbps"], d["rx_mbps"])
                        self.kpi_tx_val.configure(text=f"{d['tx_mbps']:.2f} Mbps")
                        self.kpi_tx_sub.configure(text=f"回发累计: {d['total_tx_mib']:.2f} MiB")
                        self.kpi_rx_val.configure(text=f"{d['rx_mbps']:.2f} Mbps")
                        self.kpi_rx_sub.configure(text=f"接收累计: {d['total_rx_mib']:.2f} MiB")
                        self.kpi_sum_val.configure(text=f"{d['tx_mbps'] + d['rx_mbps']:.2f} Mbps")
                        self.kpi_sum_sub.configure(text=f"当前连入对端连接数: {d['peers']}")
                        self.lbl_online_badge.configure(
                            text=f"● 被对端连接中 ({d['peers']} 连接)", bg="#1E3A5F", fg=C_CYAN
                        )
                elif kind == "summary":
                    step_label, sm = payload  # type: ignore[misc]
                    assert isinstance(sm, RunSummary)
                    dir_short = {"both": "双向", "upload": "上传", "download": "下载"}.get(sm.direction, sm.direction)
                    self.tree.insert(
                        "",
                        "end",
                        values=(
                            step_label,
                            sm.protocol.upper(),
                            dir_short,
                            sm.devices,
                            f"{sm.avg_tx_mbps:.2f}",
                            f"{sm.avg_rx_mbps:.2f}",
                            f"{sm.avg_total_mbps:.2f}",
                            f"{sm.jain_fairness:.4f}",
                            f"{sm.total_mib:.2f}",
                            sm.total_errors,
                        ),
                    )
                elif kind == "error":
                    self._append_log(f"[错误] {payload}")
                    messagebox.showerror("运行出错", str(payload))
                elif kind == "done":
                    self._set_running_ui(False, "空闲", C_MUTED)
                    self.lbl_online_badge.configure(text="● 局域网在线 · 等待连接", bg="#0D3326", fg=C_GREEN)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _refresh_peer_tree(self, peers: list[OnlinePeer]) -> None:
        selected_ips = {
            str(self.peer_tree.item(iid, "values")[1])
            for iid in self.peer_tree.selection()
            if self.peer_tree.item(iid, "values")
        }
        for iid in self.peer_tree.get_children():
            self.peer_tree.delete(iid)

        self.lbl_peer_count.configure(text=f"{len(peers)} 台在线")
        for p in peers:
            status_cn = "压测中" if p.status == "testing" else "● 在线"
            ip_port = f"{p.ip}:{p.port}"
            iid = self.peer_tree.insert("", "end", values=(p.hostname, ip_port, p.os_name, status_cn))
            if ip_port in selected_ips:
                self.peer_tree.selection_add(iid)

    def _on_close(self) -> None:
        if self.is_running and self.worker_loop is not None and self.worker_stop is not None:
            self.worker_loop.call_soon_threadsafe(self.worker_stop.set)
        if self.daemon_loop is not None and self.daemon_stop is not None:
            self.daemon_loop.call_soon_threadsafe(self.daemon_stop.set)
        if self.worker_thread is not None:
            self.worker_thread.join(timeout=1.5)
        if self.daemon_thread is not None:
            self.daemon_thread.join(timeout=1.5)
        self.root.destroy()


def main() -> None:
    enable_windows_dpi_and_appid()
    root = tk.Tk()
    NetLoadStudioApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()

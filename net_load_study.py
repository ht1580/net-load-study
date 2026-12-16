#!/usr/bin/env python3
"""
NetLoad Studio Core — 跨平台网络带宽与多设备占用引擎

核心能力：
1. 局域网自动发现（UDP 广播 19889 端口）：开启工具即标记为「在线」，局域网内所有开启工具的设备互可见并可直接连接。
2. 真实占用上传 / 下载 / 双向（上传+下载全双工）带宽，支持 TCP 与 UDP，支持无上限满载与精确限速。
3. 多设备并发模拟、阶梯设备数扫描（Sweep）、公平性指数（Jain's Fairness Index）与 CSV 导出。

安全说明：
- 双端受控架构（需要配对运行本工具的在线服务端/Agent）。
- 客户端默认仅允许连接本机回环或局域网私有地址（RFC1918 / Loopback / Link-Local）。
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import ipaddress
import json
import platform
import socket
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable


DEFAULT_PORT = 19888
DISCOVERY_PORT = 19889
DISCOVERY_MAGIC = "NETLOAD_STUDIO_V1"
DEFAULT_TCP_CHUNK_KB = 128
DEFAULT_UDP_PAYLOAD_BYTES = 1400
MAX_DEVICES = 1024
SOCKET_BUF_SIZE = 4 * 1024 * 1024  # 低并发下 4 MiB 内核缓冲（高并发自动降档防耗尽内核内存）

UDP_TAG_UP = b"NLUP"
UDP_TAG_DL = b"NLDL"
UDP_TAG_BI = b"NLBI"
UDP_TAG_STOP = b"NLST"


def ensure_fd_limit(target_fds: int = 8192) -> int | None:
    """在 Linux / macOS 下自动提高进程软文件描述符上限，确保 1024 并发连接不触发 Too many open files。"""
    try:
        import resource  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        desired = min(max(soft, target_fds), hard) if hard > 0 else max(soft, target_fds)
        if desired > soft:
            resource.setrlimit(resource.RLIMIT_NOFILE, (desired, hard))
            return desired
        return soft
    except (OSError, ValueError):
        return None


def _socket_buf_for_concurrency(concurrency: int) -> int:
    if concurrency <= 32:
        return SOCKET_BUF_SIZE
    if concurrency <= 128:
        return 512 * 1024
    return 64 * 1024


def _tune_socket_buffers(sock: socket.socket | None, concurrency: int = 1) -> None:
    if sock is None:
        return
    buf_sz = _socket_buf_for_concurrency(concurrency)
    for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, buf_sz)
        except OSError:
            pass


def get_friendly_os_name() -> str:
    sys_name = platform.system()
    if sys_name == "Linux":
        os_release = Path("/etc/os-release")
        if os_release.exists():
            try:
                for line in os_release.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("PRETTY_NAME="):
                        return line.split("=", 1)[1].strip().strip('"')
            except OSError:
                pass
        return "Linux"
    if sys_name == "Windows":
        return f"Windows {platform.release()}"
    return sys_name or "Unknown"


def is_private_or_local_host(host: str) -> bool:
    """检查目标主机是否解析为本机回环或局域网私有地址。"""
    if host.lower() in {"localhost"}:
        return True
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False

    if not infos:
        return False

    for info in infos:
        ip_str = info[4][0].split("%")[0]
        ip_obj = ipaddress.ip_address(ip_str)
        if not (ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local):
            return False
    return True


def get_local_lan_ips() -> list[str]:
    """获取本机可用的局域网 IPv4 地址列表。"""
    ips: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            primary = s.getsockname()[0]
            if primary and not primary.startswith("127."):
                ips.append(primary)
        finally:
            s.close()
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr not in ips and not addr.startswith("127.") and not addr.startswith("169.254."):
                ips.append(addr)
    except OSError:
        pass

    if not ips:
        ips.append("127.0.0.1")
    return ips


def _get_broadcast_targets() -> list[tuple[str | None, str]]:
    """返回 (绑定本地IP或None, 广播目标IP) 列表，确保多网卡 Windows/Linux 都能广播到真实局域网。"""
    targets: list[tuple[str | None, str]] = [(None, "255.255.255.255")]
    seen: set[tuple[str | None, str]] = {(None, "255.255.255.255")}
    for ip in get_local_lan_ips():
        if ip.startswith("127."):
            continue
        parts = ip.split(".")
        if len(parts) == 4:
            subnet_bcast = f"{parts[0]}.{parts[1]}.{parts[2]}.255"
            for item in ((ip, "255.255.255.255"), (ip, subnet_bcast)):
                if item not in seen:
                    seen.add(item)
                    targets.append(item)
    return targets


def calc_jain_fairness(values: Iterable[float]) -> float:
    """计算 Jain's Fairness Index (0~1，越接近 1 表示各设备带宽分配越均匀)。"""
    nums = [v for v in values if v >= 0.0]
    n = len(nums)
    if n == 0:
        return 0.0
    total = sum(nums)
    sq_total = sum(v * v for v in nums)
    if sq_total <= 0.0:
        return 1.0 if total == 0.0 else 0.0
    return (total * total) / (n * sq_total)


def mbps_from_bytes(num_bytes: int, seconds: float) -> float:
    if seconds <= 0:
        return 0.0
    return (num_bytes * 8.0) / (seconds * 1_000_000.0)


# ============================================================
# 1. 局域网在线设备发现服务 (UDP 19889)
# ============================================================

@dataclass
class OnlinePeer:
    node_id: str
    hostname: str
    ip: str
    port: int
    os_name: str
    status: str = "online"
    last_seen: float = field(default_factory=time.monotonic)


class _DiscoveryProtocol(asyncio.DatagramProtocol):
    def __init__(self, service: "LanDiscoveryService") -> None:
        self.service = service

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.service._handle_beacon(data, addr[0])

    def error_received(self, exc: Exception) -> None:
        pass


class LanDiscoveryService:
    """通过局域网 UDP 广播互相发现所有已打开本工具的在线设备。"""

    def __init__(
        self,
        service_port: int = DEFAULT_PORT,
        discovery_port: int = DISCOVERY_PORT,
        on_peers_changed: Callable[[list[OnlinePeer]], None] | None = None,
    ) -> None:
        self.node_id = uuid.uuid4().hex[:10]
        self.hostname = socket.gethostname()
        self.os_name = get_friendly_os_name()
        self.service_port = service_port
        self.discovery_port = discovery_port
        self.status = "online"
        self.on_peers_changed = on_peers_changed
        self.peers: dict[str, OnlinePeer] = {}
        self._transport: asyncio.DatagramTransport | None = None
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._last_snapshot: tuple = ()

    def set_status(self, status: str) -> None:
        self.status = status

    def get_peers(self) -> list[OnlinePeer]:
        now = time.monotonic()
        alive = [p for p in self.peers.values() if now - p.last_seen <= 7.5]
        alive.sort(key=lambda p: (p.hostname.lower(), p.ip))
        return alive

    def _emit_if_changed(self, force: bool = False) -> None:
        peers = self.get_peers()
        snap = tuple((p.node_id, p.ip, p.port, p.hostname, p.os_name, p.status) for p in peers)
        if force or snap != self._last_snapshot:
            self._last_snapshot = snap
            if self.on_peers_changed is not None:
                self.on_peers_changed(peers)

    def _handle_beacon(self, data: bytes, sender_ip: str) -> None:
        try:
            msg = json.loads(data.decode("utf-8"))
        except Exception:
            return
        if msg.get("magic") != DISCOVERY_MAGIC:
            return
        node_id = str(msg.get("node_id", ""))
        if not node_id or node_id == self.node_id:
            return
        if not is_private_or_local_host(sender_ip):
            return

        self.peers[node_id] = OnlinePeer(
            node_id=node_id,
            hostname=str(msg.get("hostname", sender_ip))[:48],
            ip=sender_ip,
            port=int(msg.get("port", DEFAULT_PORT)),
            os_name=str(msg.get("os", "Unknown"))[:40],
            status=str(msg.get("status", "online"))[:16],
            last_seen=time.monotonic(),
        )
        self._emit_if_changed()

    def _broadcast_once(self) -> None:
        payload = json.dumps(
            {
                "magic": DISCOVERY_MAGIC,
                "node_id": self.node_id,
                "hostname": self.hostname,
                "os": self.os_name,
                "port": self.service_port,
                "status": self.status,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        for bind_ip, target_ip in _get_broadcast_targets():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                if bind_ip:
                    sock.bind((bind_ip, 0))
                sock.sendto(payload, (target_ip, self.discovery_port))
            except OSError:
                pass
            finally:
                sock.close()

    async def _beacon_loop(self) -> None:
        while not self._stop_event.is_set():
            self._broadcast_once()
            # 清理超时离线的节点
            now = time.monotonic()
            expired = [nid for nid, p in self.peers.items() if now - p.last_seen > 7.5]
            for nid in expired:
                self.peers.pop(nid, None)
            self._emit_if_changed()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=1.5)
            except asyncio.TimeoutError:
                pass

    async def start(self) -> None:
        self._stop_event.clear()
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            sock.bind(("0.0.0.0", self.discovery_port))
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _DiscoveryProtocol(self),
                sock=sock,
            )
            self._transport = transport
        except OSError:
            sock.close()
            self._transport = None

        self._task = asyncio.create_task(self._beacon_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._transport is not None:
            self._transport.close()
            self._transport = None


# ============================================================
# 2. 双向全双工接收/响应服务端 (TCP + UDP, 支持 U/D/B)
# ============================================================

@dataclass
class DeviceStats:
    device_id: int
    bytes_sent: int = 0
    bytes_received: int = 0
    chunks_sent: int = 0
    errors: int = 0
    connected: bool = False
    last_sent: int = 0
    last_received: int = 0


@dataclass
class ServerStats:
    bytes_received: int = 0
    bytes_sent: int = 0
    packets_or_reads: int = 0
    active_tcp_clients: int = 0
    udp_peers: set[tuple[str, int]] = field(default_factory=set)


class SinkUDPProtocol(asyncio.DatagramProtocol):
    """支持 UDP 上传(NLUP)、下载(NLDL) 与 双向(NLBI) 的服务端协议。"""

    def __init__(self, server: "SinkServer") -> None:
        self.server = server
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        stats = self.server.stats
        stats.bytes_received += len(data)
        stats.packets_or_reads += 1
        stats.udp_peers.add(addr)

        if len(data) >= 4:
            tag = data[:4]
            if tag == UDP_TAG_STOP:
                self.server._stop_udp_pusher(addr)
            elif tag in (UDP_TAG_DL, UDP_TAG_BI):
                self.server._touch_udp_pusher(addr)

    def error_received(self, exc: Exception) -> None:
        pass


class ClientUDPProtocol(asyncio.DatagramProtocol):
    def __init__(self, device: DeviceStats) -> None:
        self.device = device

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.device.bytes_received += len(data)

    def error_received(self, exc: Exception) -> None:
        pass


class SinkServer:
    """
    双向测试服务端：
    - TCP 收到首字节 'U'：只接收并丢弃（供客户端测上传）
    - TCP 收到首字节 'D'：全速回发占位数据（供客户端测下载）
    - TCP 收到首字节 'B'：同时接收并全速回发（供客户端双向占满上传+下载）
    - UDP 收到 NLUP/NLDL/NLBI/NLST：自动匹配上传、下载或双向回发
    """

    def __init__(self, host: str, port: int, protocol: str = "both", quiet: bool = False) -> None:
        self.host = host
        self.port = port
        self.protocol = protocol
        self.quiet = quiet
        self.stats = ServerStats()
        self._tcp_server: asyncio.AbstractServer | None = None
        self._udp_transport: asyncio.DatagramTransport | None = None
        self._tcp_payload = bytes(DEFAULT_TCP_CHUNK_KB * 1024)
        self._tcp_payload_small = bytes(32 * 1024)
        self._udp_payload = UDP_TAG_DL + bytes(DEFAULT_UDP_PAYLOAD_BYTES - 4)
        self._udp_pushers: dict[tuple[str, int], tuple[float, asyncio.Task]] = {}
        self._stopping = False

    def _touch_udp_pusher(self, addr: tuple[str, int]) -> None:
        if self._stopping or self._udp_transport is None:
            return
        now = time.monotonic()
        existing = self._udp_pushers.get(addr)
        if existing is not None:
            self._udp_pushers[addr] = (now, existing[1])
            return
        task = asyncio.create_task(self._udp_push_loop(addr))
        self._udp_pushers[addr] = (now, task)

    def _stop_udp_pusher(self, addr: tuple[str, int]) -> None:
        entry = self._udp_pushers.pop(addr, None)
        if entry is not None:
            entry[1].cancel()

    async def _udp_push_loop(self, addr: tuple[str, int]) -> None:
        payload = self._udp_payload
        size = len(payload)
        cnt = 0
        try:
            while not self._stopping and self._udp_transport is not None:
                entry = self._udp_pushers.get(addr)
                if entry is None or (time.monotonic() - entry[0] > 2.0):
                    break
                self._udp_transport.sendto(payload, addr)
                self.stats.bytes_sent += size
                cnt += 1
                if cnt % 16 == 0:
                    await asyncio.sleep(0)
        except (asyncio.CancelledError, OSError):
            pass
        finally:
            self._udp_pushers.pop(addr, None)

    async def _tcp_blast(self, writer: asyncio.StreamWriter, done_ev: asyncio.Event) -> None:
        cnt = 0
        try:
            while not done_ev.is_set() and not self._stopping:
                high_conc = self.stats.active_tcp_clients > 128
                payload = self._tcp_payload_small if high_conc else self._tcp_payload
                writer.write(payload)
                await writer.drain()
                self.stats.bytes_sent += len(payload)
                cnt += 1
                if high_conc or (cnt % 8 == 0):
                    await asyncio.sleep(0)
        except (ConnectionResetError, BrokenPipeError, OSError, asyncio.CancelledError):
            pass

    async def _tcp_sink(self, reader: asyncio.StreamReader, done_ev: asyncio.Event) -> None:
        try:
            while not done_ev.is_set() and not self._stopping:
                read_sz = 65536 if self.stats.active_tcp_clients > 128 else 262144
                data = await reader.read(read_sz)
                if not data:
                    break
                self.stats.bytes_received += len(data)
                self.stats.packets_or_reads += 1
        except (ConnectionResetError, BrokenPipeError, OSError, asyncio.CancelledError):
            pass
        finally:
            done_ev.set()

    async def _handle_tcp_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.stats.active_tcp_clients += 1
        sock = writer.get_extra_info("socket")
        _tune_socket_buffers(sock, concurrency=self.stats.active_tcp_clients)
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass

        done_ev = asyncio.Event()
        try:
            first = await asyncio.wait_for(reader.read(1), timeout=10.0)
            if not first:
                return
            mode_byte = first[:1]
            if mode_byte == b"D":
                # 纯下载：服务端全速回发，同时监听对端关闭
                t_send = asyncio.create_task(self._tcp_blast(writer, done_ev))
                t_eof = asyncio.create_task(self._tcp_sink(reader, done_ev))
                await asyncio.gather(t_send, t_eof, return_exceptions=True)
            elif mode_byte == b"B":
                # 双向满载：服务端同时收+发
                t_send = asyncio.create_task(self._tcp_blast(writer, done_ev))
                t_recv = asyncio.create_task(self._tcp_sink(reader, done_ev))
                await asyncio.gather(t_send, t_recv, return_exceptions=True)
            else:
                # 'U' 或兼容旧客户端：纯接收丢弃
                if mode_byte != b"U":
                    self.stats.bytes_received += len(first)
                await self._tcp_sink(reader, done_ev)
        except (asyncio.TimeoutError, ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            done_ev.set()
            self.stats.active_tcp_clients = max(0, self.stats.active_tcp_clients - 1)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def start(self) -> None:
        ensure_fd_limit()
        self._stopping = False
        loop = asyncio.get_running_loop()
        if self.protocol in {"tcp", "both"}:
            self._tcp_server = await asyncio.start_server(
                self._handle_tcp_client, self.host, self.port, backlog=2048
            )
        if self.protocol in {"udp", "both"}:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: SinkUDPProtocol(self),
                local_addr=(self.host, self.port),
            )
            _tune_socket_buffers(transport.get_extra_info("socket"), concurrency=1)
            self._udp_transport = transport

        if not self.quiet:
            print(
                f"[Server] 已启动双向测试服务端 {self.host}:{self.port} "
                f"(协议: {self.protocol.upper()}，支持上传/下载/双向)，按 Ctrl+C 停止"
            )

    async def stop(self) -> None:
        self._stopping = True
        for addr in list(self._udp_pushers.keys()):
            self._stop_udp_pusher(addr)
        if self._tcp_server is not None:
            self._tcp_server.close()
            await self._tcp_server.wait_closed()
            self._tcp_server = None
        if self._udp_transport is not None:
            self._udp_transport.close()
            self._udp_transport = None

    async def run_forever(
        self,
        interval: float = 1.0,
        external_stop: asyncio.Event | None = None,
        on_sample: Callable[[dict], None] | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        await self.start()
        if on_log is not None:
            on_log(
                f"[在线服务端] 已监听 {self.host}:{self.port} (协议: {self.protocol.upper()}，支持上传/下载/双向)"
            )
        prev_rx = 0
        prev_tx = 0
        start_time = time.perf_counter()
        prev_time = start_time
        try:
            while True:
                if external_stop is not None:
                    if external_stop.is_set():
                        break
                    try:
                        await asyncio.wait_for(external_stop.wait(), timeout=interval)
                        break
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(interval)

                now = time.perf_counter()
                dt = max(0.001, now - prev_time)
                cur_rx = self.stats.bytes_received
                cur_tx = self.stats.bytes_sent
                rx_mbps = mbps_from_bytes(cur_rx - prev_rx, dt)
                tx_mbps = mbps_from_bytes(cur_tx - prev_tx, dt)
                prev_rx = cur_rx
                prev_tx = cur_tx
                prev_time = now

                total_rx_mib = cur_rx / (1024.0 * 1024.0)
                total_tx_mib = cur_tx / (1024.0 * 1024.0)
                peer_count = (
                    self.stats.active_tcp_clients
                    if self.protocol == "tcp"
                    else len(self.stats.udp_peers)
                    if self.protocol == "udp"
                    else self.stats.active_tcp_clients + len(self.stats.udp_peers)
                )
                msg = (
                    f"[Server] 活跃连接: {peer_count:4d} | "
                    f"入站(接收): {rx_mbps:8.2f} Mbps | "
                    f"出站(回发): {tx_mbps:8.2f} Mbps | "
                    f"累计收/发: {total_rx_mib:.1f}/{total_tx_mib:.1f} MiB"
                )
                if not self.quiet:
                    print(msg)
                if on_sample is not None:
                    on_sample(
                        {
                            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "elapsed_sec": now - start_time,
                            "peers": peer_count,
                            "rx_mbps": rx_mbps,
                            "tx_mbps": tx_mbps,
                            "total_rx_mib": total_rx_mib,
                            "total_tx_mib": total_tx_mib,
                        }
                    )
                if on_log is not None:
                    on_log(msg)
        except asyncio.CancelledError:
            pass
        finally:
            await self.stop()
            if on_log is not None:
                on_log("[在线服务端] 已停止。")


# ============================================================
# 3. 多设备并发负载生成器（支持上传 / 下载 / 双向）
# ============================================================

@dataclass
class RunConfig:
    host: str
    port: int
    protocol: str
    devices: int
    per_device_mbps: float | None
    total_mbps: float | None
    chunk_kb: int
    udp_payload_bytes: int
    pattern: str
    burst_on_sec: float
    burst_off_sec: float
    duration: float
    interval: float
    csv_path: Path | None
    direction: str = "both"  # both | upload | download
    step_label: str = ""

    def resolved_per_device_mbps(self) -> float:
        """返回每个设备的单向目标速率（Mbps）；0 表示不限速（无上限跑满）。"""
        if self.per_device_mbps is not None:
            return max(0.0, self.per_device_mbps)
        if self.total_mbps is not None and self.devices > 0:
            return max(0.0, self.total_mbps / self.devices)
        return 0.0


async def _pace_sleep(
    bytes_in_phase: int,
    phase_start: float,
    target_bytes_per_sec: float,
    stop_event: asyncio.Event,
) -> None:
    if target_bytes_per_sec <= 0.0:
        await asyncio.sleep(0)
        return

    expected_elapsed = bytes_in_phase / target_bytes_per_sec
    actual_elapsed = time.perf_counter() - phase_start
    wait_sec = expected_elapsed - actual_elapsed
    if wait_sec > 0.0005:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=min(wait_sec, 0.2))
        except asyncio.TimeoutError:
            pass


async def _run_tcp_device(
    device: DeviceStats,
    cfg: RunConfig,
    payload: bytes,
    stop_event: asyncio.Event,
    conn_sem: asyncio.Semaphore | None = None,
    go_event: asyncio.Event | None = None,
) -> None:
    target_mbps = cfg.resolved_per_device_mbps()
    if cfg.pattern == "idle-keepalive" and target_mbps == 0.0:
        target_mbps = 0.01

    target_bps = (target_mbps * 1_000_000.0) / 8.0 if target_mbps > 0 else 0.0
    unlimited = target_bps <= 0.0
    yield_every = 1 if cfg.devices > 128 else 8

    try:
        if conn_sem is not None:
            async with conn_sem:
                if stop_event.is_set():
                    return
                reader, writer = await asyncio.open_connection(cfg.host, cfg.port)
        else:
            reader, writer = await asyncio.open_connection(cfg.host, cfg.port)
    except OSError:
        device.errors += 1
        return

    sock = writer.get_extra_info("socket")
    _tune_socket_buffers(sock, concurrency=cfg.devices)
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    device.connected = True

    # 高并发时等所有设备建连完毕后再统一发包，防止先连上的流把后续建连饿死
    if go_event is not None and not go_event.is_set():
        done_wait = asyncio.create_task(go_event.wait())
        stop_wait = asyncio.create_task(stop_event.wait())
        _, pending = await asyncio.wait({done_wait, stop_wait}, return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
        if stop_event.is_set():
            device.connected = False
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return

    mode_tag = {"upload": b"U", "download": b"D", "both": b"B"}.get(cfg.direction, b"B")
    try:
        writer.write(mode_tag)
        await writer.drain()
    except OSError:
        device.errors += 1
        device.connected = False
        writer.close()
        return

    async def send_loop() -> None:
        phase_start = time.perf_counter()
        phase_bytes = 0
        burst_cycle_start = phase_start
        iter_cnt = 0
        try:
            while not stop_event.is_set():
                if cfg.pattern == "burst":
                    cycle = cfg.burst_on_sec + cfg.burst_off_sec
                    if cycle > 0:
                        pos = (time.perf_counter() - burst_cycle_start) % cycle
                        if pos >= cfg.burst_on_sec:
                            try:
                                await asyncio.wait_for(stop_event.wait(), timeout=min(cycle - pos, 0.2))
                            except asyncio.TimeoutError:
                                pass
                            phase_start = time.perf_counter()
                            phase_bytes = 0
                            continue

                data = payload[:64] if cfg.pattern == "idle-keepalive" else payload
                writer.write(data)
                await writer.drain()
                sent = len(data)
                device.bytes_sent += sent
                device.chunks_sent += 1
                phase_bytes += sent
                if unlimited and cfg.pattern != "idle-keepalive":
                    iter_cnt += 1
                    if iter_cnt % yield_every == 0:
                        await asyncio.sleep(0)
                else:
                    await _pace_sleep(phase_bytes, phase_start, target_bps, stop_event)
        except (ConnectionResetError, BrokenPipeError, OSError, asyncio.CancelledError):
            if not stop_event.is_set():
                device.errors += 1

    async def recv_loop() -> None:
        phase_start = time.perf_counter()
        phase_bytes = 0
        burst_cycle_start = phase_start
        if unlimited:
            read_sz = 65536 if cfg.devices > 128 else 262144
        else:
            read_sz = min(65536, max(4096, len(payload)))
        try:
            while not stop_event.is_set():
                if cfg.pattern == "burst":
                    cycle = cfg.burst_on_sec + cfg.burst_off_sec
                    if cycle > 0:
                        pos = (time.perf_counter() - burst_cycle_start) % cycle
                        if pos >= cfg.burst_on_sec:
                            try:
                                await asyncio.wait_for(stop_event.wait(), timeout=min(cycle - pos, 0.2))
                            except asyncio.TimeoutError:
                                pass
                            phase_start = time.perf_counter()
                            phase_bytes = 0
                            continue

                data = await reader.read(read_sz)
                if not data:
                    break
                got = len(data)
                device.bytes_received += got
                phase_bytes += got
                if not unlimited or cfg.pattern == "idle-keepalive":
                    await _pace_sleep(phase_bytes, phase_start, target_bps, stop_event)
        except (ConnectionResetError, BrokenPipeError, OSError, asyncio.CancelledError):
            if not stop_event.is_set():
                device.errors += 1

    subtasks: list[asyncio.Task] = []
    if cfg.direction in {"upload", "both"}:
        subtasks.append(asyncio.create_task(send_loop()))
    if cfg.direction in {"download", "both"}:
        subtasks.append(asyncio.create_task(recv_loop()))

    try:
        await stop_event.wait()
    finally:
        device.connected = False
        for t in subtasks:
            t.cancel()
        writer.close()
        await asyncio.gather(*subtasks, return_exceptions=True)
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def _run_udp_device(
    device: DeviceStats,
    cfg: RunConfig,
    payload: bytes,
    stop_event: asyncio.Event,
    conn_sem: asyncio.Semaphore | None = None,
    go_event: asyncio.Event | None = None,
) -> None:
    target_mbps = cfg.resolved_per_device_mbps()
    if cfg.pattern == "idle-keepalive" and target_mbps == 0.0:
        target_mbps = 0.01

    target_bps = (target_mbps * 1_000_000.0) / 8.0 if target_mbps > 0 else 0.0
    unlimited = target_bps <= 0.0
    yield_every = 2 if cfg.devices > 128 else 16
    loop = asyncio.get_running_loop()

    try:
        if conn_sem is not None:
            async with conn_sem:
                if stop_event.is_set():
                    return
                transport, _ = await loop.create_datagram_endpoint(
                    lambda: ClientUDPProtocol(device),
                    remote_addr=(cfg.host, cfg.port),
                )
        else:
            transport, _ = await loop.create_datagram_endpoint(
                lambda: ClientUDPProtocol(device),
                remote_addr=(cfg.host, cfg.port),
            )
    except OSError:
        device.errors += 1
        return

    _tune_socket_buffers(transport.get_extra_info("socket"), concurrency=cfg.devices)
    device.connected = True
    phase_start = time.perf_counter()
    phase_bytes = 0
    burst_cycle_start = phase_start
    iter_cnt = 0

    body = payload[4:] if len(payload) > 4 else bytes(60)
    up_pkt = (UDP_TAG_BI if cfg.direction == "both" else UDP_TAG_UP) + body
    small_up_pkt = (UDP_TAG_BI if cfg.direction == "both" else UDP_TAG_UP) + bytes(60)

    try:
        if cfg.direction == "download":
            # 纯下载：定时发轻量心跳让服务端全速推送 UDP 下行包
            while not stop_event.is_set():
                transport.sendto(UDP_TAG_DL)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass
        else:
            while not stop_event.is_set():
                if cfg.pattern == "burst":
                    cycle = cfg.burst_on_sec + cfg.burst_off_sec
                    if cycle > 0:
                        pos = (time.perf_counter() - burst_cycle_start) % cycle
                        if pos >= cfg.burst_on_sec:
                            try:
                                await asyncio.wait_for(stop_event.wait(), timeout=min(cycle - pos, 0.2))
                            except asyncio.TimeoutError:
                                pass
                            phase_start = time.perf_counter()
                            phase_bytes = 0
                            continue

                data = small_up_pkt if cfg.pattern == "idle-keepalive" else up_pkt
                transport.sendto(data)
                sent = len(data)
                device.bytes_sent += sent
                device.chunks_sent += 1
                phase_bytes += sent
                if unlimited and cfg.pattern != "idle-keepalive":
                    iter_cnt += 1
                    if iter_cnt % yield_every == 0:
                        await asyncio.sleep(0)
                else:
                    await _pace_sleep(phase_bytes, phase_start, target_bps, stop_event)
    except OSError:
        device.errors += 1
    finally:
        device.connected = False
        try:
            if cfg.direction in {"download", "both"}:
                transport.sendto(UDP_TAG_STOP)
        except OSError:
            pass
        transport.close()


@dataclass
class SamplePoint:
    timestamp: str
    step: str
    protocol: str
    direction: str
    pattern: str
    target_devices: int
    active_devices: int
    elapsed_sec: float
    tx_total_mbps: float
    rx_total_mbps: float
    combined_mbps: float
    avg_per_device_mbps: float
    min_device_mbps: float
    max_device_mbps: float
    jain_fairness: float
    cumulative_tx_bytes: int
    cumulative_rx_bytes: int
    errors: int


@dataclass
class RunSummary:
    devices: int
    protocol: str
    direction: str
    pattern: str
    target_per_device_mbps: float
    duration_sec: float
    avg_tx_mbps: float
    avg_rx_mbps: float
    avg_total_mbps: float
    avg_per_device_mbps: float
    min_device_mbps: float
    max_device_mbps: float
    jain_fairness: float
    total_tx_mib: float
    total_rx_mib: float
    total_mib: float
    total_errors: int


async def run_load_experiment(
    cfg: RunConfig,
    csv_writer: csv.writer | None = None,
    external_stop: asyncio.Event | None = None,
    on_sample: Callable[[SamplePoint], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    quiet: bool = False,
) -> RunSummary:
    """运行单次多设备负载实验（支持上传 / 下载 / 双向）。"""
    def emit(msg: str) -> None:
        if not quiet:
            print(msg)
        if on_log is not None:
            on_log(msg)

    ensure_fd_limit()
    cfg.devices = max(1, min(cfg.devices, MAX_DEVICES))

    if cfg.protocol == "tcp":
        eff_chunk_kb = min(cfg.chunk_kb, 32) if cfg.devices > 256 else cfg.chunk_kb
        payload_size = max(64, eff_chunk_kb * 1024)
    else:
        payload_size = max(64, min(cfg.udp_payload_bytes, 65000))

    payload = bytes(payload_size)
    devices = [DeviceStats(device_id=i + 1) for i in range(cfg.devices)]
    stop_event = asyncio.Event()
    conn_sem = asyncio.Semaphore(128) if cfg.devices > 128 else None
    go_event = asyncio.Event() if (cfg.protocol == "tcp" and cfg.devices > 32) else None

    target_per_dev = cfg.resolved_per_device_mbps()
    dir_cn = {"both": "上传+下载(双向)", "upload": "仅上传", "download": "仅下载"}.get(cfg.direction, cfg.direction)
    rate_desc = f"{target_per_dev:.2f} Mbps/设备" if target_per_dev > 0 else "无上限 (跑满链路)"
    dur_desc = f"{cfg.duration:.1f}s" if cfg.duration > 0 else "持续运行(手动停止)"

    emit(
        f"[实验开始] 目标={cfg.host}:{cfg.port} | 协议={cfg.protocol.upper()} | 方向={dir_cn} | "
        f"设备数={cfg.devices} | 模式={cfg.pattern} | 目标速率={rate_desc} | 时长={dur_desc}"
    )

    worker_fn = _run_tcp_device if cfg.protocol == "tcp" else _run_udp_device
    tasks = [
        asyncio.create_task(worker_fn(dev, cfg, payload, stop_event, conn_sem, go_event))
        for dev in devices
    ]

    if go_event is not None:
        # 最多等待 6 秒让所有高并发 TCP 连接建连就绪，再齐发流量
        wait_deadline = time.perf_counter() + 6.0
        while time.perf_counter() < wait_deadline:
            if external_stop is not None and external_stop.is_set():
                break
            ready = sum(1 for d in devices if d.connected or d.errors > 0)
            if ready >= cfg.devices:
                break
            await asyncio.sleep(0.05)
        go_event.set()
        ready_ok = sum(1 for d in devices if d.connected)
        emit(f"[建连就绪] 已完成 {ready_ok}/{cfg.devices} 台模拟设备 TCP 握手，开始统一发包...")

    if not quiet:
        print(
            f"{'时间(s)':>7} | {'在线':>5} | {'上传(Mbps)':>10} | {'下载(Mbps)':>10} | "
            f"{'合计(Mbps)':>10} | {'单设备均值':>10} | {'公平性J':>7} | {'错':>3}"
        )
        print("-" * 82)

    start_time = time.perf_counter()
    prev_time = start_time
    infinite_mode = cfg.duration <= 0
    end_time = start_time + cfg.duration if not infinite_mode else float("inf")

    try:
        while True:
            if external_stop is not None and external_stop.is_set():
                break
            now = time.perf_counter()
            if not infinite_mode:
                remaining = end_time - now
                if remaining <= 0.05:
                    break
                sleep_dur = min(cfg.interval, remaining)
            else:
                sleep_dur = cfg.interval

            if external_stop is not None:
                try:
                    await asyncio.wait_for(external_stop.wait(), timeout=sleep_dur)
                    break
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(sleep_dur)

            sample_time = time.perf_counter()
            dt = max(0.001, sample_time - prev_time)
            prev_time = sample_time
            elapsed = sample_time - start_time

            per_dev_rates: list[float] = []
            interval_tx = 0
            interval_rx = 0
            active_count = 0
            total_errors = 0

            for dev in devices:
                cur_tx = dev.bytes_sent
                cur_rx = dev.bytes_received
                d_tx = cur_tx - dev.last_sent
                d_rx = cur_rx - dev.last_received
                dev.last_sent = cur_tx
                dev.last_received = cur_rx
                interval_tx += d_tx
                interval_rx += d_rx
                per_dev_rates.append(mbps_from_bytes(d_tx + d_rx, dt))
                if dev.connected:
                    active_count += 1
                total_errors += dev.errors

            tx_mbps = mbps_from_bytes(interval_tx, dt)
            rx_mbps = mbps_from_bytes(interval_rx, dt)
            combined_mbps = tx_mbps + rx_mbps
            avg_dev_mbps = combined_mbps / cfg.devices if cfg.devices > 0 else 0.0
            min_dev = min(per_dev_rates) if per_dev_rates else 0.0
            max_dev = max(per_dev_rates) if per_dev_rates else 0.0
            fairness = calc_jain_fairness(per_dev_rates)

            sample = SamplePoint(
                timestamp=time.strftime("%Y-%m-%d %H:%M:%S"),
                step=cfg.step_label or str(cfg.devices),
                protocol=cfg.protocol,
                direction=cfg.direction,
                pattern=cfg.pattern,
                target_devices=cfg.devices,
                active_devices=active_count,
                elapsed_sec=elapsed,
                tx_total_mbps=tx_mbps,
                rx_total_mbps=rx_mbps,
                combined_mbps=combined_mbps,
                avg_per_device_mbps=avg_dev_mbps,
                min_device_mbps=min_dev,
                max_device_mbps=max_dev,
                jain_fairness=fairness,
                cumulative_tx_bytes=sum(d.bytes_sent for d in devices),
                cumulative_rx_bytes=sum(d.bytes_received for d in devices),
                errors=total_errors,
            )

            if not quiet:
                print(
                    f"{elapsed:7.1f} | {active_count:5d} | {tx_mbps:10.2f} | {rx_mbps:10.2f} | "
                    f"{combined_mbps:10.2f} | {avg_dev_mbps:10.2f} | {fairness:7.4f} | {total_errors:3d}"
                )

            if on_sample is not None:
                on_sample(sample)

            if csv_writer is not None:
                csv_writer.writerow(
                    [
                        sample.timestamp,
                        sample.step,
                        sample.protocol,
                        sample.direction,
                        sample.pattern,
                        sample.target_devices,
                        sample.active_devices,
                        round(sample.elapsed_sec, 3),
                        round(sample.tx_total_mbps, 4),
                        round(sample.rx_total_mbps, 4),
                        round(sample.combined_mbps, 4),
                        round(sample.avg_per_device_mbps, 4),
                        round(sample.min_device_mbps, 4),
                        round(sample.max_device_mbps, 4),
                        round(sample.jain_fairness, 6),
                        sample.cumulative_tx_bytes,
                        sample.cumulative_rx_bytes,
                        sample.errors,
                    ]
                )
    except asyncio.CancelledError:
        pass
    finally:
        stop_event.set()
        await asyncio.gather(*tasks, return_exceptions=True)

    actual_duration = max(0.001, time.perf_counter() - start_time)
    total_tx = sum(d.bytes_sent for d in devices)
    total_rx = sum(d.bytes_received for d in devices)
    overall_rates = [mbps_from_bytes(d.bytes_sent + d.bytes_received, actual_duration) for d in devices]
    avg_tx = mbps_from_bytes(total_tx, actual_duration)
    avg_rx = mbps_from_bytes(total_rx, actual_duration)
    avg_total = avg_tx + avg_rx

    summary = RunSummary(
        devices=cfg.devices,
        protocol=cfg.protocol,
        direction=cfg.direction,
        pattern=cfg.pattern,
        target_per_device_mbps=target_per_dev,
        duration_sec=actual_duration,
        avg_tx_mbps=avg_tx,
        avg_rx_mbps=avg_rx,
        avg_total_mbps=avg_total,
        avg_per_device_mbps=avg_total / cfg.devices if cfg.devices > 0 else 0.0,
        min_device_mbps=min(overall_rates) if overall_rates else 0.0,
        max_device_mbps=max(overall_rates) if overall_rates else 0.0,
        jain_fairness=calc_jain_fairness(overall_rates),
        total_tx_mib=total_tx / (1024.0 * 1024.0),
        total_rx_mib=total_rx / (1024.0 * 1024.0),
        total_mib=(total_tx + total_rx) / (1024.0 * 1024.0),
        total_errors=sum(d.errors for d in devices),
    )

    emit(
        f"[本轮汇总] 时长={summary.duration_sec:.2f}s | 上传={summary.avg_tx_mbps:.2f} Mbps | "
        f"下载={summary.avg_rx_mbps:.2f} Mbps | 合计={summary.avg_total_mbps:.2f} Mbps | "
        f"公平性J={summary.jain_fairness:.4f} | 总流量={summary.total_mib:.2f} MiB | 错误={summary.total_errors}"
    )
    return summary


# ============================================================
# 4. CLI 入口
# ============================================================

def validate_target_host(host: str) -> None:
    if not is_private_or_local_host(host):
        raise SystemExit(
            f"[拒绝执行] 目标地址 '{host}' 不是本机回环或局域网私有地址。\n"
            "本工具仅限用于本机回环 (127.0.0.1) 或局域网私有地址实验。"
        )


def open_csv(path: Path | None):
    if path is None:
        return None, None
    path.parent.mkdir(parents=True, exist_ok=True)
    f = path.open("w", newline="", encoding="utf-8-sig")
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
    return f, writer


def add_common_load_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--protocol", choices=["tcp", "udp"], default="tcp", help="传输协议 (默认: tcp)")
    parser.add_argument(
        "--direction",
        choices=["both", "upload", "download"],
        default="both",
        help="带宽占用方向: both(上传+下载双向, 默认) / upload(仅上传) / download(仅下载)",
    )
    parser.add_argument("--per-device-mbps", type=float, default=None, help="单设备速率(Mbps)；0或不填=无上限")
    parser.add_argument("--total-mbps", type=float, default=None, help="总速率(Mbps)，均分给每个设备")
    parser.add_argument("--chunk-kb", type=int, default=DEFAULT_TCP_CHUNK_KB, help=f"TCP 块大小 KB (默认: {DEFAULT_TCP_CHUNK_KB})")
    parser.add_argument(
        "--udp-payload-bytes",
        type=int,
        default=DEFAULT_UDP_PAYLOAD_BYTES,
        help=f"UDP 载荷字节数 (默认: {DEFAULT_UDP_PAYLOAD_BYTES})",
    )
    parser.add_argument(
        "--pattern",
        choices=["constant", "burst", "idle-keepalive"],
        default="constant",
        help="流量形态: constant(恒定) / burst(突发) / idle-keepalive(心跳占连接)",
    )
    parser.add_argument("--burst-on", type=float, default=2.0, help="burst 发包秒数 (默认: 2.0)")
    parser.add_argument("--burst-off", type=float, default=2.0, help="burst 静默秒数 (默认: 2.0)")
    parser.add_argument("--duration", type=float, default=15.0, help="持续秒数，0=一直运行直到 Ctrl+C (默认: 15.0)")
    parser.add_argument("--interval", type=float, default=1.0, help="采样间隔秒数 (默认: 1.0)")
    parser.add_argument("--csv", type=Path, default=None, help="导出采样 CSV 路径")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="NetLoad Studio — 局域网自动发现 & 双向带宽占用实验引擎")
    sub = parser.add_subparsers(dest="command", required=True)

    # agent / server
    for cmd_name, help_txt in [
        ("agent", "作为局域网在线节点运行（自动广播在线状态 + 自动接受上传/下载/双向测试）"),
        ("server", "启动双向测试服务端（同时广播局域网在线状态）"),
    ]:
        p_srv = sub.add_parser(cmd_name, help=help_txt)
        p_srv.add_argument("--host", default="0.0.0.0", help="监听地址 (默认: 0.0.0.0)")
        p_srv.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"端口 (默认: {DEFAULT_PORT})")
        p_srv.add_argument("--protocol", choices=["tcp", "udp", "both"], default="both", help="协议 (默认: both)")
        p_srv.add_argument("--interval", type=float, default=1.0, help="统计间隔秒数 (默认: 1.0)")

    # discover
    p_disc = sub.add_parser("discover", help="扫描局域网中所有已开启本工具的在线设备")
    p_disc.add_argument("--timeout", type=float, default=4.0, help="扫描等待秒数 (默认: 4.0)")

    # client
    p_cli = sub.add_parser("client", help="向局域网在线设备发起上传/下载/双向带宽占用")
    p_cli.add_argument("--host", default="127.0.0.1", help="目标在线设备 IP (默认: 127.0.0.1)")
    p_cli.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"端口 (默认: {DEFAULT_PORT})")
    p_cli.add_argument("-n", "--devices", type=int, default=8, help="模拟设备数量 (默认: 8)")
    add_common_load_args(p_cli)

    # loopback
    p_loop = sub.add_parser("loopback", help="本机一键实验模式（内嵌双向服务端 + 模拟多设备）")
    p_loop.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"本机端口 (默认: {DEFAULT_PORT})")
    p_loop.add_argument("-n", "--devices", type=int, default=8, help="模拟设备数量 (默认: 8)")
    add_common_load_args(p_loop)

    # sweep
    p_sweep = sub.add_parser("sweep", help="阶梯设备数扫描模式")
    p_sweep.add_argument("--host", default="127.0.0.1", help="目标在线设备 IP")
    p_sweep.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"端口 (默认: {DEFAULT_PORT})")
    p_sweep.add_argument("--embedded-server", action="store_true", help="使用内嵌服务端 (127.0.0.1)")
    p_sweep.add_argument("--device-steps", default="1,2,4,8,16", help="设备数阶梯 (默认: 1,2,4,8,16)")
    p_sweep.add_argument("--cooldown", type=float, default=1.5, help="阶梯冷却秒数 (默认: 1.5)")
    add_common_load_args(p_sweep)

    return parser


def make_run_config(args: argparse.Namespace, host: str, devices: int, step_label: str = "") -> RunConfig:
    return RunConfig(
        host=host,
        port=args.port,
        protocol=args.protocol,
        devices=devices,
        per_device_mbps=args.per_device_mbps,
        total_mbps=args.total_mbps,
        chunk_kb=args.chunk_kb,
        udp_payload_bytes=args.udp_payload_bytes,
        pattern=args.pattern,
        burst_on_sec=args.burst_on,
        burst_off_sec=args.burst_off,
        duration=args.duration,
        interval=args.interval,
        csv_path=args.csv,
        direction=args.direction,
        step_label=step_label,
    )


async def async_main(args: argparse.Namespace) -> None:
    if args.command in {"server", "agent"}:
        discovery = LanDiscoveryService(service_port=args.port)
        await discovery.start()
        lan_ips = ", ".join(get_local_lan_ips())
        print(f"[在线广播] 本机 ({socket.gethostname()} · {get_friendly_os_name()}) 已在局域网标记为在线，IP: {lan_ips}:{args.port}")
        print(
            f"[防火墙提示] 若局域网其他设备看不到本机或连不上，请放行 TCP/UDP {args.port} 与 UDP {DISCOVERY_PORT}：\n"
            f"  • Manjaro (ufw):       sudo ufw allow {args.port}/tcp && sudo ufw allow {args.port}/udp && sudo ufw allow {DISCOVERY_PORT}/udp\n"
            f"  • Manjaro (firewalld): sudo firewall-cmd --add-port={args.port}/tcp --add-port={args.port}/udp --add-port={DISCOVERY_PORT}/udp\n"
            f"  • Windows (管理员PS):  .\\setup_firewall_windows.ps1"
        )
        srv = SinkServer(args.host, args.port, args.protocol)
        try:
            await srv.run_forever(interval=args.interval)
        finally:
            await discovery.stop()
        return

    if args.command == "discover":
        print(f"[扫描] 正在扫描局域网在线设备 ({args.timeout:.1f}s)...")
        discovery = LanDiscoveryService()
        await discovery.start()
        try:
            await asyncio.sleep(args.timeout)
            peers = discovery.get_peers()
            if not peers:
                print(
                    "[扫描结果] 暂未发现其他在线设备。请确认另一台设备已开启本工具并放行防火墙：\n"
                    f"  • Manjaro (ufw):       sudo ufw allow {DEFAULT_PORT}/tcp && sudo ufw allow {DEFAULT_PORT}/udp && sudo ufw allow {DISCOVERY_PORT}/udp\n"
                    f"  • Manjaro (firewalld): sudo firewall-cmd --add-port={DEFAULT_PORT}/tcp --add-port={DEFAULT_PORT}/udp --add-port={DISCOVERY_PORT}/udp\n"
                    f"  • Windows (管理员PS):  .\\setup_firewall_windows.ps1"
                )
            else:
                print(f"[扫描结果] 发现 {len(peers)} 台在线设备：")
                for p in peers:
                    print(f"  ● {p.hostname} | {p.ip}:{p.port} | {p.os_name} | 状态: {p.status}")
        finally:
            await discovery.stop()
        return

    if args.command == "client":
        validate_target_host(args.host)
        f, writer = open_csv(args.csv)
        try:
            cfg = make_run_config(args, host=args.host, devices=max(1, args.devices))
            await run_load_experiment(cfg, csv_writer=writer)
        finally:
            if f:
                f.close()
                print(f"[CSV] 已保存采样数据: {args.csv}")
        return

    if args.command == "loopback":
        srv = SinkServer("127.0.0.1", args.port, args.protocol, quiet=True)
        await srv.start()
        f, writer = open_csv(args.csv)
        try:
            cfg = make_run_config(args, host="127.0.0.1", devices=max(1, args.devices))
            await run_load_experiment(cfg, csv_writer=writer)
        finally:
            if f:
                f.close()
                print(f"[CSV] 已保存采样数据: {args.csv}")
            await srv.stop()
        return

    if args.command == "sweep":
        host = "127.0.0.1" if args.embedded_server else args.host
        validate_target_host(host)
        steps = [int(x.strip()) for x in args.device_steps.split(",") if x.strip()]
        if not steps or any(s <= 0 for s in steps):
            raise SystemExit("[参数错误] --device-steps 必须为正整数列表，例如: 1,2,4,8,16")

        srv: SinkServer | None = None
        if args.embedded_server:
            srv = SinkServer("127.0.0.1", args.port, args.protocol, quiet=True)
            await srv.start()

        f, writer = open_csv(args.csv)
        summaries: list[RunSummary] = []
        try:
            for idx, dev_count in enumerate(steps):
                cfg = make_run_config(
                    args,
                    host=host,
                    devices=dev_count,
                    step_label=f"step{idx + 1}_{dev_count}dev",
                )
                summary = await run_load_experiment(cfg, csv_writer=writer)
                summaries.append(summary)
                if idx < len(steps) - 1 and args.cooldown > 0:
                    await asyncio.sleep(args.cooldown)
        finally:
            if f:
                f.close()
                print(f"\n[CSV] 已保存全阶梯采样数据: {args.csv}")
            if srv is not None:
                await srv.stop()

        print("\n================ 设备数阶梯扫描总表 ================")
        print(
            f"{'设备数':>6} | {'上传(Mbps)':>10} | {'下载(Mbps)':>10} | "
            f"{'合计(Mbps)':>10} | {'单设备均值':>10} | {'公平性J':>7} | {'错误':>4}"
        )
        print("-" * 76)
        for s in summaries:
            print(
                f"{s.devices:6d} | {s.avg_tx_mbps:10.2f} | {s.avg_rx_mbps:10.2f} | "
                f"{s.avg_total_mbps:10.2f} | {s.avg_per_device_mbps:10.2f} | "
                f"{s.jain_fairness:7.4f} | {s.total_errors:4d}"
            )


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        asyncio.run(async_main(args))
    except KeyboardInterrupt:
        print("\n[已中断] 程序已安全停止。")


if __name__ == "__main__":
    main()

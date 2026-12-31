"""TNTCloud-极速版 独立控制与外联巡检插件（供 agy-feishu-bridge 调用）。

职责：
1. `/tnt status`：检查进程、本地代理端口 7890、系统代理与真实外网连通性。
2. `/tnt on`：若未就绪则启动 TNTCloud 并轮询等待最多 60s（依赖 clients 端 autoRun）。
3. `/tnt off`：结束 TNTCloud / ApexCore 并关闭 Windows 系统代理（刷新 WinINet）。
4. `/tnt watch` + 后台只读巡检线程：监控 ApexCore 公网外联（黑名单 IP、重试堆积、陌生端口）。
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request

from plugins import PluginRegistry, build_action_button

if os.name == "nt":
    import ctypes
    import winreg

logger = logging.getLogger("agy-feishu-bridge.tnt")

DEFAULT_TNT_EXE = r"D:\TNTCloud-极速版\TNTCloud.exe"
TNT_PROXY_HOST = "127.0.0.1"
TNT_PROXY_PORT = 7890
TNT_TEST_URL = "http://cp.cloudflare.com/generate_204"
TNT_START_TIMEOUT = 60.0
DEFAULT_TNT_BLOCKED_IPS: set[str] = set()
DEFAULT_TNT_EXPECTED_PORTS = {80, 443, 853, 11147}
INTERNET_SETTINGS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


class TntGuard:
    """TNTCloud 启停控制与只读外联预警模块。"""

    def __init__(
        self,
        *,
        reply_card: Callable[..., str | None],
        patch_card: Callable[..., bool],
        send_card_to_chat: Callable[..., bool],
        get_alert_chat_id: Callable[[], str],
    ) -> None:
        self._reply_card = reply_card
        self._patch_card = patch_card
        self._send_card_to_chat = send_card_to_chat
        self._get_alert_chat_id = get_alert_chat_id
        self._watch_interval = max(30, int(os.getenv("TNT_WATCH_INTERVAL", "180").strip() or "180"))
        self._probe_interval = max(20, int(os.getenv("TNT_PROBE_INTERVAL", "60").strip() or "60"))
        self._alert_cooldown = max(60, int(os.getenv("TNT_ALERT_COOLDOWN", "1800").strip() or "1800"))
        self._last_sent: dict[str, float] = {}
        self._probe_fail_count = 0
        self._probe_down_alerted = False
        self._last_peer_check = 0.0
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start_watch(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._watch_loop,
            name="tnt-watch",
            daemon=True,
        )
        self._thread.start()

    def stop_watch(self) -> None:
        self._stop_event.set()

    def register(self, registry: PluginRegistry) -> None:
        registry.register_command(
            "/tnt",
            lambda _chat_id, msg_id, arg: self.handle_command(msg_id, arg),
            help_text="- `/tnt [on|off|status|watch]`：直接检查/开启/关闭 TNTCloud 与查看外联巡检（不经过大模型）",
            lock_free=True,
        )
        registry.register_card_action("tnt:off", self._on_card_action_off)
        registry.register_card_action("tnt:on", self._on_card_action_on)
        registry.register_card_action("tnt:status", self._on_card_action_status)
        registry.register_lifecycle(on_start=self.start_watch, on_stop=self.stop_watch)

    @staticmethod
    def _alert_actions() -> list[dict[str, Any]]:
        return [
            build_action_button("关闭 TNT", "tnt:off", button_type="danger"),
            build_action_button("立即复查", "tnt:status", button_type="primary"),
        ]

    @staticmethod
    def _status_actions(connected: bool) -> list[dict[str, Any]]:
        if connected:
            return [
                build_action_button("关闭 TNT", "tnt:off", button_type="danger"),
                build_action_button("刷新状态", "tnt:status", button_type="default"),
            ]
        return [
            build_action_button("开启并连接", "tnt:on", button_type="primary"),
            build_action_button("刷新状态", "tnt:status", button_type="default"),
        ]

    def _on_card_action_off(self, chat_id: str, message_id: str, value: dict[str, Any]) -> str:
        self.handle_command(message_id, "off")
        return "已执行关闭 TNT"

    def _on_card_action_on(self, chat_id: str, message_id: str, value: dict[str, Any]) -> str:
        self.handle_command(message_id, "on")
        return "已触发启动 TNT"

    def _on_card_action_status(self, chat_id: str, message_id: str, value: dict[str, Any]) -> str:
        self.handle_command(message_id, "status")
        return "已复查 TNT 状态"

    def _get_exe_path(self) -> Path:
        return Path(os.getenv("TNT_EXE_PATH", DEFAULT_TNT_EXE).strip() or DEFAULT_TNT_EXE)

    def _get_blocked_ips(self) -> set[str]:
        raw = os.getenv("TNT_BLOCKED_IPS", "").strip()
        extra = {x.strip() for x in raw.split(",") if x.strip()} if raw else set()
        return DEFAULT_TNT_BLOCKED_IPS | extra

    def _get_expected_ports(self) -> set[int]:
        raw = os.getenv("TNT_EXPECTED_PORTS", "").strip()
        if not raw:
            return set(DEFAULT_TNT_EXPECTED_PORTS)
        ports = {int(item.strip()) for item in raw.split(",") if item.strip().isdigit()}
        return ports or set(DEFAULT_TNT_EXPECTED_PORTS)

    def _is_process_running(self, image_name: str) -> bool:
        if os.name != "nt":
            return False
        try:
            proc = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return image_name.lower() in (proc.stdout or "").lower()
        except Exception:
            return False

    def _is_tcp_port_open(self, host: str, port: int, timeout: float = 0.5) -> bool:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            return False

    def _get_system_proxy(self) -> tuple[int, str]:
        if os.name != "nt":
            return 0, ""
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, INTERNET_SETTINGS_KEY) as key:
                try:
                    enable, _ = winreg.QueryValueEx(key, "ProxyEnable")
                except FileNotFoundError:
                    enable = 0
                try:
                    server, _ = winreg.QueryValueEx(key, "ProxyServer")
                except FileNotFoundError:
                    server = ""
                return int(enable), str(server)
        except OSError:
            return 0, ""

    def _disable_system_proxy(self) -> bool:
        if os.name != "nt":
            return False
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                INTERNET_SETTINGS_KEY,
                0,
                winreg.KEY_SET_VALUE,
            ) as key:
                winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 0)
            internet_set_option = ctypes.windll.wininet.InternetSetOptionW
            internet_set_option(0, 39, 0, 0)  # INTERNET_OPTION_SETTINGS_CHANGED
            internet_set_option(0, 37, 0, 0)  # INTERNET_OPTION_REFRESH
            return True
        except Exception as exc:
            logger.warning("关闭系统代理失败: %s", exc)
            return False

    def _probe_connectivity(self, timeout: float = 3.0) -> tuple[bool, str]:
        """通过本地代理请求测试地址，验证当前节点是否真正可通外网。"""
        proxy_url = f"http://{TNT_PROXY_HOST}:{TNT_PROXY_PORT}"
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
        req = urllib.request.Request(TNT_TEST_URL, method="GET")
        t0 = time.monotonic()
        try:
            with opener.open(req, timeout=timeout) as resp:
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                code = getattr(resp, "status", 200)
                ok = 200 <= int(code) < 400
                return ok, f"HTTP {code} / {elapsed_ms}ms"
        except urllib.error.HTTPError as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            return False, f"HTTP {exc.code} / {elapsed_ms}ms"
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            reason = str(exc).strip()
            if len(reason) > 60:
                reason = reason[:57] + "..."
            return False, f"{reason}（{elapsed_ms}ms）"

    def inspect(self, check_internet: bool = True) -> dict[str, Any]:
        gui_running = self._is_process_running("TNTCloud.exe")
        core_running = self._is_process_running("ApexCore.exe")
        port_open = self._is_tcp_port_open(TNT_PROXY_HOST, TNT_PROXY_PORT)
        proxy_enable, proxy_server = self._get_system_proxy()
        local_ready = gui_running and core_running and port_open and proxy_enable == 1
        internet_ok: bool | None = None
        internet_detail = "未检测（本地未就绪）"
        if check_internet and port_open:
            internet_ok, internet_detail = self._probe_connectivity()
        connected = local_ready and (internet_ok is True if check_internet else True)
        return {
            "gui_running": gui_running,
            "core_running": core_running,
            "port_open": port_open,
            "proxy_enable": proxy_enable,
            "proxy_server": proxy_server,
            "local_ready": local_ready,
            "internet_ok": internet_ok,
            "internet_detail": internet_detail,
            "connected": connected,
        }

    def format_status(self, st: dict[str, Any]) -> str:
        proxy_desc = (
            f"已开启（`{st['proxy_server'] or '-'}`）"
            if st["proxy_enable"] == 1
            else "已关闭"
        )
        if st["internet_ok"] is True:
            net_desc = f"✅ 正常（`{st['internet_detail']}`）"
        elif st["internet_ok"] is False:
            net_desc = f"❌ 不通（`{st['internet_detail']}`）"
        else:
            net_desc = f"⚪ {st['internet_detail']}"
        return (
            f"- **TNTCloud.exe**：{'✅ 运行中' if st['gui_running'] else '⚪ 未运行'}\n"
            f"- **ApexCore.exe**：{'✅ 运行中' if st['core_running'] else '⚪ 未运行'}\n"
            f"- **代理端口 `{TNT_PROXY_HOST}:{TNT_PROXY_PORT}`**：{'✅ 已监听' if st['port_open'] else '⚪ 未监听'}\n"
            f"- **系统代理**：{proxy_desc}\n"
            f"- **外网连通性**：{net_desc}"
        )

    def inspect_peers(self) -> list[dict[str, Any]]:
        """读取 ApexCore.exe 当前的公网 TCP 外联记录（只读，不改防火墙）。"""
        if os.name != "nt" or not self._is_process_running("ApexCore.exe"):
            return []
        ps_cmd = (
            "$p = (Get-Process -Name ApexCore -ErrorAction SilentlyContinue).Id; "
            "if ($p) { "
            "Get-NetTCPConnection -OwningProcess $p -ErrorAction SilentlyContinue | "
            "Where-Object { $_.RemoteAddress -notin @('0.0.0.0','::','127.0.0.1','::1') } | "
            "Select-Object RemoteAddress,RemotePort,@{N='State';E={$_.State.ToString()}} | "
            "ConvertTo-Json -Compress }"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            raw = (proc.stdout or "").strip()
            if not raw:
                return []
            data = json.loads(raw)
            if isinstance(data, dict):
                return [data]
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
        except Exception as exc:
            logger.debug("巡检 ApexCore 外联失败: %s", exc)
        return []

    def _is_expected_port(self, port: int, expected_ports: set[int]) -> bool:
        return port in expected_ports or (11100 <= port <= 11199)

    def analyze_peers(self, peers: list[dict[str, Any]]) -> list[tuple[str, str]]:
        """返回异常列表：[(alert_key, 中文描述), ...]。"""
        blocked_ips = self._get_blocked_ips()
        expected_ports = self._get_expected_ports()
        closing_states = {"CloseWait", "Closing", "LastAck"}
        is_speedtest_burst = len(peers) > 80

        findings: list[tuple[str, str]] = []
        synsent_counts: dict[str, int] = {}
        closing_counts: dict[str, int] = {}
        established_counts: dict[str, int] = {}
        unusual_ports: set[tuple[str, int]] = set()
        hit_blocked: set[tuple[str, int]] = set()

        for row in peers:
            ip = str(row.get("RemoteAddress") or "").strip()
            port = int(row.get("RemotePort") or 0)
            state = str(row.get("State") or "").strip()
            if not ip:
                continue
            if ip in blocked_ips:
                hit_blocked.add((ip, port))
            if state == "SynSent":
                synsent_counts[ip] = synsent_counts.get(ip, 0) + 1
            elif state in closing_states:
                closing_counts[ip] = closing_counts.get(ip, 0) + 1
            elif state == "Established":
                established_counts[ip] = established_counts.get(ip, 0) + 1
            if port and not self._is_expected_port(port, expected_ports):
                unusual_ports.add((ip, port))

        for ip, port in sorted(hit_blocked):
            findings.append((f"blocked:{ip}:{port}", f"🚨 命中黑名单目标：`{ip}:{port}`"))
        if not is_speedtest_burst:
            for ip, cnt in sorted(synsent_counts.items()):
                if cnt >= 2:
                    findings.append(
                        (f"synsent:{ip}", f"⚠️ 疑似连接失败/被拦截重试：`{ip}`（{cnt} 条 `SynSent`）")
                    )
        for ip, cnt in sorted(closing_counts.items()):
            if cnt >= 6 and established_counts.get(ip, 0) == 0:
                findings.append(
                    (f"stuck:{ip}", f"⚠️ 疑似节点断开/异常连接堆积：`{ip}`（{cnt} 条 `CloseWait`，无正常长连接）")
                )
        for ip, port in sorted(unusual_ports):
            findings.append((f"port:{ip}:{port}", f"🔎 出现非预期高位/陌生端口：`{ip}:{port}`"))
        return findings

    def _watch_loop(self) -> None:
        logger.info(
            "TNTCloud 巡检线程已启动 | 连通探测=%ss | 外联巡检=%ss | 冷却=%ss | 黑名单=%s | 正常端口=%s",
            self._probe_interval,
            self._watch_interval,
            self._alert_cooldown,
            sorted(self._get_blocked_ips()),
            sorted(self._get_expected_ports()),
        )
        if self._stop_event.wait(30.0):
            return
        while not self._stop_event.is_set():
            try:
                now = time.monotonic()
                core_running = self._is_process_running("ApexCore.exe")
                if not core_running:
                    self._probe_fail_count = 0
                    self._probe_down_alerted = False
                else:
                    # 1) 轻量外网连通性探测（默认每 60s，纯 Python 无子进程）
                    if self._is_tcp_port_open(TNT_PROXY_HOST, TNT_PROXY_PORT):
                        ok, detail = self._probe_connectivity(timeout=3.0)
                        if ok:
                            if self._probe_down_alerted:
                                chat_id = self._get_alert_chat_id()
                                if chat_id:
                                    self._send_card_to_chat(
                                        chat_id,
                                        "✅ TNTCloud 外网已恢复",
                                        f"通过本地代理 `{TNT_PROXY_HOST}:{TNT_PROXY_PORT}` 探测恢复正常：`{detail}`",
                                        template="green",
                                        footer=f"探测间隔 {self._probe_interval}s",
                                    )
                                logger.info("TNTCloud 外网连通性已恢复: %s", detail)
                            self._probe_fail_count = 0
                            self._probe_down_alerted = False
                        else:
                            self._probe_fail_count += 1
                            last_down = self._last_sent.get("net:down", 0.0)
                            should_alert = self._probe_fail_count >= 2 and (
                                not self._probe_down_alerted or (now - last_down) >= self._alert_cooldown
                            )
                            if should_alert:
                                self._last_sent["net:down"] = now
                                self._probe_down_alerted = True
                                chat_id = self._get_alert_chat_id()
                                if chat_id:
                                    self._send_card_to_chat(
                                        chat_id,
                                        "⚠️ TNTCloud 节点断网/不可用",
                                        f"连续 `{self._probe_fail_count}` 次通过 `{TNT_PROXY_HOST}:{TNT_PROXY_PORT}` 探测外网失败：\n\n"
                                        f"- **详情**：`{detail}`\n\n"
                                        "> 建议：请切换节点，或发送 `/tnt status` 复查 / `/tnt off` 关闭。",
                                        template="orange",
                                        footer=f"探测间隔 {self._probe_interval}s | 同类告警冷却 {self._alert_cooldown // 60} 分钟",
                                        actions=self._alert_actions(),
                                    )
                                logger.warning("已推送 TNTCloud 断网预警 (连续失败=%d): %s", self._probe_fail_count, detail)

                    # 2) TCP 外联安全巡检（默认每 180s，按需调用 PowerShell）
                    if self._last_peer_check == 0.0 or (now - self._last_peer_check) >= self._watch_interval:
                        self._last_peer_check = now
                        peers = self.inspect_peers()
                        if peers:
                            findings = self.analyze_peers(peers)
                            to_alert: list[str] = []
                            for key, desc in findings:
                                last = self._last_sent.get(key, 0.0)
                                if last == 0.0 or (now - last) >= self._alert_cooldown:
                                    self._last_sent[key] = now
                                    to_alert.append(desc)
                            if to_alert:
                                chat_id = self._get_alert_chat_id()
                                if chat_id:
                                    lines = "\n".join(f"- {item}" for item in to_alert)
                                    body = (
                                        f"检测到 **ApexCore.exe** 存在以下需关注外联（当前活跃连接 `{len(peers)}` 条）：\n\n"
                                        f"{lines}\n\n"
                                        "> 建议：若该 IP/端口异常，请及时切换节点或发送 `/tnt off` 关闭，避免触发公司防火墙告警。"
                                    )
                                    self._send_card_to_chat(
                                        chat_id,
                                        "⚠️ TNTCloud 外联异常预警",
                                        body,
                                        template="orange",
                                        footer=f"巡检间隔 {self._watch_interval}s | 同类告警冷却 {self._alert_cooldown // 60} 分钟",
                                        actions=self._alert_actions(),
                                    )
                                    logger.warning("已推送 TNTCloud 外联预警: %s", to_alert)
            except Exception:
                logger.exception("TNTCloud 巡检周期发生异常")
            if self._stop_event.wait(self._probe_interval):
                break

    def handle_command(self, message_id: str, action: str) -> None:
        """无锁直接处理 /tnt 指令（绕过大模型，避免代理关闭时死锁）。"""
        tnt_exe = self._get_exe_path()
        act = (action or "status").strip().lower()

        if act in ("watch", "peers", "check-peers"):
            peers = self.inspect_peers()
            if not peers:
                self._reply_card(
                    message_id,
                    "TNTCloud 外联巡检",
                    "当前未检测到 `ApexCore.exe` 公网外联（可能未启动或暂无线路连接）。\n\n"
                    f"后台巡检间隔：`{self._watch_interval}s` | 黑名单：`{', '.join(sorted(self._get_blocked_ips()))}`",
                    template="blue",
                )
                return
            findings = self.analyze_peers(peers)
            grouped: dict[tuple[str, int], int] = {}
            for row in peers:
                k = (str(row.get("RemoteAddress") or ""), int(row.get("RemotePort") or 0))
                grouped[k] = grouped.get(k, 0) + 1
            peer_lines = "\n".join(
                f"- `{ip}:{port}`（{cnt} 条）" for (ip, port), cnt in sorted(grouped.items())[:20]
            )
            if findings:
                warn_lines = "\n".join(f"- {desc}" for _, desc in findings)
                body = f"**发现异常信号**\n{warn_lines}\n\n**当前外联端点（共 {len(peers)} 条）**\n{peer_lines}"
                self._reply_card(message_id, "TNTCloud 外联巡检：发现异常", body, template="orange")
            else:
                body = (
                    f"未命中黑名单或异常重连（当前共 `{len(peers)}` 条活跃外联）。\n\n"
                    f"**当前外联端点**\n{peer_lines}"
                )
                self._reply_card(message_id, "TNTCloud 外联巡检：正常", body, template="green")
            return

        if act in ("status", "check", ""):
            st = self.inspect()
            title = "TNTCloud 状态：已连接" if st["connected"] else "TNTCloud 状态：未完全就绪"
            template = "green" if st["connected"] else "orange"
            self._reply_card(
                message_id,
                title,
                self.format_status(st)
                + "\n\n可用：`/tnt on` 开启并连接 | `/tnt off` 关闭并清理系统代理 | `/tnt watch` 查看当前外联端点",
                template=template,
                actions=self._status_actions(st["connected"]),
            )
            return

        if act in ("on", "start", "open", "connect"):
            st = self.inspect()
            if st["connected"]:
                self._reply_card(
                    message_id,
                    "TNTCloud 已开启并连接",
                    self.format_status(st),
                    template="green",
                )
                return

            if not tnt_exe.is_file():
                self._reply_card(
                    message_id,
                    "未找到 TNTCloud",
                    f"路径不存在：`{tnt_exe}`\n\n可在 `.env` 中通过 `TNT_EXE_PATH` 指定实际路径。",
                    template="red",
                )
                return

            placeholder_id = self._reply_card(
                message_id,
                "正在启动并连接 TNTCloud...",
                f"正在拉起 `{tnt_exe}`，最多等待 `{int(TNT_START_TIMEOUT)}s` 检测内核、代理端口 `{TNT_PROXY_PORT}` 与外网连通性（依赖已开启“自动运行/autoRun”）。",
                template="wathet",
            )
            try:
                if not st["gui_running"]:
                    creationflags = 0
                    if os.name == "nt":
                        creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                    subprocess.Popen(
                        [str(tnt_exe)],
                        cwd=str(tnt_exe.parent),
                        creationflags=creationflags,
                        close_fds=True,
                    )
            except Exception as exc:
                err_body = f"启动 `{tnt_exe}` 失败：`{exc}`"
                if placeholder_id:
                    self._patch_card(placeholder_id, "TNTCloud 启动失败", err_body, template="red")
                else:
                    self._reply_card(message_id, "TNTCloud 启动失败", err_body, template="red")
                return

            deadline = time.time() + TNT_START_TIMEOUT
            while time.time() < deadline:
                st = self.inspect(check_internet=False)
                if st["local_ready"]:
                    st = self.inspect(check_internet=True)
                    if st["connected"]:
                        break
                time.sleep(1.5)
            else:
                st = self.inspect(check_internet=True)

            if st["connected"]:
                title = "TNTCloud 已开启并连接"
                template = "green"
                body = self.format_status(st)
            elif st["local_ready"] and st["internet_ok"] is False:
                title = "TNTCloud 已启动，但节点暂不可通外网"
                template = "orange"
                body = (
                    self.format_status(st)
                    + "\n\n> 提示：本地代理已就绪，但探测外网失败（可能当前节点断开或被拦截），请检查/切换节点后发 `/tnt status` 复查。"
                )
            else:
                title = f"TNTCloud 已启动，但未在 {int(TNT_START_TIMEOUT)}s 内完成连接"
                template = "orange"
                body = (
                    self.format_status(st)
                    + "\n\n> 提示：请确认客户端设置中已开启「启动时自动运行（autoRun）」，或稍后发送 `/tnt status` 复查。"
                )

            if placeholder_id:
                self._patch_card(placeholder_id, title, body, template=template)
            else:
                self._reply_card(message_id, title, body, template=template)
            return

        if act in ("off", "stop", "close", "disconnect"):
            for img in ("TNTCloud.exe", "ApexCore.exe"):
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/IM", img],
                        capture_output=True,
                        timeout=8,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    )
                except Exception as exc:
                    logger.warning("结束进程 %s 失败: %s", img, exc)

            proxy_cleared = self._disable_system_proxy()
            time.sleep(0.5)
            st = self.inspect(check_internet=False)
            all_stopped = (not st["gui_running"]) and (not st["core_running"]) and (st["proxy_enable"] == 0)
            title = "TNTCloud 已彻底关闭" if all_stopped else "TNTCloud 关闭指令已执行（请复查）"
            template = "green" if all_stopped else "orange"
            extra = "\n- **清理系统代理**：" + ("✅ 已设为关闭并刷新" if proxy_cleared else "⚠️ 清理失败")
            self._reply_card(
                message_id,
                title,
                self.format_status(st) + extra,
                template=template,
            )
            return

        self._reply_card(
            message_id,
            "TNTCloud 指令用法",
            "- `/tnt status`（或 `/tnt`）：检查进程、端口 `7890`、系统代理与外网连通性\n"
            "- `/tnt on`：若未开启/未连接则启动 TNTCloud 并等待自动连接（最多 60s）\n"
            "- `/tnt off`：彻底结束 TNTCloud / ApexCore 并关闭 Windows 系统代理\n"
            "- `/tnt watch`：立即查看 `ApexCore.exe` 当前外联 IP/端口与异常信号",
            template="blue",
        )

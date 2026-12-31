"""轻量 Windows 本机状态监控与远程截屏插件（供 agy-feishu-bridge 调用）。

命令：
- /sys（或 /sys status）：查看开机时长、内存、磁盘、CPU 与关键进程状态
- /sys shot：截取当前 Windows 桌面截图并回传飞书（仅白名单私聊/群可用）

零第三方强依赖（内存/运行时间走 Win32 ctypes，截屏复用已安装的 Pillow）。
"""

from __future__ import annotations

import ctypes
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from typing import Any

from plugins import BridgeContext, PluginRegistry, build_action_button

logger = logging.getLogger("agy-feishu-bridge.sys")

DEFAULT_KEY_PROCESSES = ("Antigravity.exe", "TNTCloud.exe", "ApexCore.exe", "idea64.exe", "pythonw.exe")


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class SysGuard:
    """本机健康概览与截屏插件。"""

    def __init__(self, ctx: BridgeContext) -> None:
        self._ctx = ctx

    def register(self, registry: PluginRegistry) -> None:
        registry.register_command(
            "/sys",
            self._cmd_sys,
            help_text="- `/sys [status|shot]`：查看本机 CPU/内存/磁盘/关键进程，或远程截屏回传飞书",
            lock_free=True,
        )
        registry.register_card_action("sys:refresh", self._on_card_refresh)
        registry.register_card_action("sys:shot", self._on_card_shot)

    @staticmethod
    def _get_memory_info() -> tuple[int, float, float]:
        if os.name != "nt":
            return 0, 0.0, 0.0
        stat = _MemoryStatusEx()
        stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
        total_gb = stat.ullTotalPhys / (1024 ** 3)
        used_gb = (stat.ullTotalPhys - stat.ullAvailPhys) / (1024 ** 3)
        return int(stat.dwMemoryLoad), used_gb, total_gb

    @staticmethod
    def _get_uptime_str() -> str:
        if os.name != "nt":
            return "-"
        ms = ctypes.windll.kernel32.GetTickCount64()
        td = timedelta(seconds=int(ms // 1000))
        days = td.days
        hours, rem = divmod(td.seconds, 3600)
        minutes, _ = divmod(rem, 60)
        return f"{days}天 {hours}小时 {minutes}分" if days else f"{hours}小时 {minutes}分"

    @staticmethod
    def _get_cpu_percent() -> str:
        if os.name != "nt":
            return "-"
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            val = (proc.stdout or "").strip()
            return f"{float(val):.0f}%" if val else "-"
        except Exception:
            return "-"

    @staticmethod
    def _get_disk_lines() -> list[str]:
        lines: list[str] = []
        for drive in ("C:\\", "D:\\", "F:\\"):
            p = Path(drive)
            if not p.exists():
                continue
            try:
                usage = shutil.disk_usage(p)
                total_gb = usage.total / (1024 ** 3)
                free_gb = usage.free / (1024 ** 3)
                used_pct = (usage.used / usage.total * 100) if usage.total else 0.0
                lines.append(f"`{drive[0]}:` 已用 `{used_pct:.0f}%`（剩余 `{free_gb:.1f} / {total_gb:.0f} GB`）")
            except OSError:
                pass
        return lines

    @staticmethod
    def _get_key_processes() -> list[str]:
        if os.name != "nt":
            return []
        raw_env = os.getenv("SYS_WATCH_PROCS", "").strip()
        targets = (
            [x.strip() for x in raw_env.split(",") if x.strip()]
            if raw_env
            else list(DEFAULT_KEY_PROCESSES)
        )
        try:
            proc = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            out_low = (proc.stdout or "").lower()
            lines = []
            for img in targets:
                cnt = sum(1 for ln in out_low.splitlines() if ln.startswith(f'"{img.lower()}"'))
                mark = f"✅ 运行中（{cnt}）" if cnt else "⚪ 未运行"
                lines.append(f"  - `{img}`：{mark}")
            return lines
        except Exception:
            return []

    def build_status_card_body(self) -> str:
        mem_pct, used_gb, total_gb = self._get_memory_info()
        cpu_str = self._get_cpu_percent()
        uptime = self._get_uptime_str()
        disk_lines = " | ".join(self._get_disk_lines()) or "-"
        proc_lines = "\n".join(self._get_key_processes()) or "  - （读取失败）"
        return (
            f"- **开机时长**：`{uptime}`\n"
            f"- **CPU 负载**：`{cpu_str}`\n"
            f"- **内存占用**：`{mem_pct}%`（`{used_gb:.1f} / {total_gb:.1f} GB`）\n"
            f"- **磁盘空间**：{disk_lines}\n"
            f"- **关键进程**：\n{proc_lines}"
        )

    @staticmethod
    def status_buttons() -> list[dict[str, Any]]:
        return [
            build_action_button("刷新状态", "sys:refresh", button_type="primary"),
            build_action_button("远程截屏", "sys:shot", button_type="default"),
        ]

    def _capture_and_send(self, chat_id: str, message_id: str) -> bool:
        try:
            from PIL import ImageGrab
        except Exception as exc:
            self._ctx.reply_card(
                message_id,
                "截屏不可用",
                f"未检测到 Pillow（`{exc}`），无法截屏。",
                template="red",
            )
            return False

        tmp_path = Path(tempfile.gettempdir()) / f"agy_shot_{int(time.time())}.png"
        try:
            img = ImageGrab.grab(all_screens=False)
            img.save(tmp_path, format="PNG")
            ok = self._ctx.send_image_to_chat(chat_id, tmp_path)
            if not ok:
                self._ctx.reply_card(
                    message_id,
                    "截屏上传失败",
                    "本机截图成功，但上传飞书图片失败（请确认应用已开通 `im:resource` 权限）。",
                    template="red",
                )
            return ok
        except Exception as exc:
            logger.exception("截屏失败")
            self._ctx.reply_card(
                message_id,
                "截屏失败",
                f"执行截屏时异常：`{exc}`\n\n> 提示：若电脑处于锁屏或远程桌面断开状态，Windows 可能拒绝截取画面。",
                template="orange",
            )
            return False
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass

    def _cmd_sys(self, chat_id: str, message_id: str, arg: str) -> None:
        act = (arg or "status").strip().lower()
        if act in ("shot", "screen", "screenshot", "cap"):
            self._capture_and_send(chat_id, message_id)
            return
        self._ctx.reply_card(
            message_id,
            "本机运行状态",
            self.build_status_card_body(),
            template="blue",
            actions=self.status_buttons(),
        )

    def _on_card_refresh(self, chat_id: str, message_id: str, value: dict[str, Any]) -> str:
        body = self.build_status_card_body()
        self._ctx.patch_card(
            message_id,
            "本机运行状态（已刷新）",
            body,
            template="blue",
            actions=self.status_buttons(),
        )
        return "已刷新本机状态"

    def _on_card_shot(self, chat_id: str, message_id: str, value: dict[str, Any]) -> str:
        ok = self._capture_and_send(chat_id, message_id)
        return "已发送桌面截图" if ok else "截屏失败，请查看消息提示"

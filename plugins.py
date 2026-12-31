"""agy-feishu-bridge 轻量插件注册表与上下文接口。

设计原则：
- bridge.py 只保留飞书 WS 收发、agy 调用、会话存储与分发器核心职责；
- 所有扩展能力（TNTCloud、会话浏览/导出、系统监控、附件处理等）独立成模块；
- 插件通过 PluginContext 与核心通信，避免循环依赖。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("agy-feishu-bridge.plugins")


@dataclass
class CommandSpec:
    """单个内置斜杠命令的注册描述。"""

    handler: Callable[[str, str, str], None]  # (chat_id, message_id, arg)
    help_text: str = ""
    lock_free: bool = False  # True 时不等待当前会话 agy 锁，立即在后台线程执行


@dataclass
class BridgeContext:
    """暴露给插件的最小核心能力集合。"""

    base_dir: Path
    reply_card: Callable[..., str | None]
    patch_card: Callable[..., bool]
    send_card_to_chat: Callable[..., bool]
    send_file_to_chat: Callable[[str, Path, str], bool]
    send_image_to_chat: Callable[[str, Path], bool]
    run_prompt_and_reply: Callable[..., None]
    get_session: Callable[[str], dict[str, Any]]
    update_session: Callable[..., dict[str, Any]]
    get_alert_chat_id: Callable[[], str]


class PluginRegistry:
    """统一管理内置命令、帮助文档、卡片按钮回调与生命周期钩子。"""

    def __init__(self) -> None:
        self._commands: dict[str, CommandSpec] = {}
        self._help_lines: list[str] = []
        self._card_actions: dict[str, Callable[[str, str, dict[str, Any]], str | None]] = {}
        self._start_hooks: list[Callable[[], None]] = []
        self._stop_hooks: list[Callable[[], None]] = []

    def register_command(
        self,
        names: str | list[str] | tuple[str, ...],
        handler: Callable[[str, str, str], None],
        *,
        help_text: str = "",
        lock_free: bool = False,
    ) -> None:
        name_list = [names] if isinstance(names, str) else list(names)
        spec = CommandSpec(handler=handler, help_text=help_text, lock_free=lock_free)
        for name in name_list:
            key = name.strip().lower()
            if not key.startswith("/"):
                key = f"/{key}"
            self._commands[key] = spec
        if help_text:
            self._help_lines.append(help_text)

    def register_card_action(
        self,
        action_name: str,
        handler: Callable[[str, str, dict[str, Any]], str | None],
    ) -> None:
        """注册卡片按钮回调：handler(chat_id, message_id, value) -> toast 文案或 None。"""
        self._card_actions[action_name.strip()] = handler

    def register_lifecycle(
        self,
        *,
        on_start: Callable[[], None] | None = None,
        on_stop: Callable[[], None] | None = None,
    ) -> None:
        if on_start is not None:
            self._start_hooks.append(on_start)
        if on_stop is not None:
            self._stop_hooks.append(on_stop)

    def get_command(self, cmd: str) -> CommandSpec | None:
        return self._commands.get(cmd.strip().lower())

    def get_card_action(
        self, action_name: str
    ) -> Callable[[str, str, dict[str, Any]], str | None] | None:
        return self._card_actions.get(action_name.strip())

    def help_lines(self) -> list[str]:
        return list(self._help_lines)

    def start_all(self) -> None:
        for hook in self._start_hooks:
            try:
                hook()
            except Exception:
                logger.exception("插件启动钩子执行异常")

    def stop_all(self) -> None:
        for hook in self._stop_hooks:
            try:
                hook()
            except Exception:
                logger.exception("插件停止钩子执行异常")


def build_action_button(
    text: str,
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    button_type: str = "default",
) -> dict[str, Any]:
    """构造飞书 Schema 2.0 卡片回调按钮元素。"""
    value = {"action": action}
    if payload:
        value.update(payload)
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": text},
        "type": button_type,
        "behaviors": [
            {
                "type": "callback",
                "value": value,
            }
        ],
    }

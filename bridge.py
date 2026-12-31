"""飞书 ↔ Antigravity CLI (agy) 免 GEMINI_API_KEY 双向桥接服务。

基于飞书开放平台 WebSocket 长连接 (lark-oapi) 与本地 Antigravity CLI (`agy`) 无头模式，
直接复用本地 Antigravity Google OAuth 登录态，无需 GEMINI_API_KEY。
"""

from __future__ import annotations

import argparse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from dotenv import load_dotenv
from media_handler import MediaHandler
from plugins import BridgeContext, PluginRegistry
from session_browser import SessionBrowser
from sys_guard import SysGuard
from tnt_guard import TntGuard
import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    P2ImMessageReceiveV1,
    PatchMessageRequest,
    PatchMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    CallBackToast,
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

BASE_DIR = Path(__file__).resolve().parent
SESSIONS_FILE = BASE_DIR / "sessions.json"
MAX_CARD_CHARS = 24000
MAX_DEDUP_IDS = 500
PROGRESS_PATCH_INTERVAL = 3.5
PROGRESS_PREVIEW_CHARS = 3000

logger = logging.getLogger("agy-feishu-bridge")


@dataclass
class BridgeConfig:
    """桥接服务配置。"""

    lark_app_id: str
    lark_app_secret: str
    default_work_dir: Path
    agy_bin: str
    agy_mode: str = "auto"
    agy_model: str = ""
    agy_timeout: int = 600
    group_require_mention: bool = True
    allowed_chat_ids: set[str] = field(default_factory=set)
    allowed_open_ids: set[str] = field(default_factory=set)
    dir_aliases: dict[str, Path] = field(default_factory=dict)
    model_aliases: dict[str, str] = field(default_factory=dict)
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, work_dir_override: str | None = None) -> "BridgeConfig":
        app_id = os.getenv("LARK_APP_ID", "").strip()
        app_secret = os.getenv("LARK_APP_SECRET", "").strip()
        if not app_id or not app_secret:
            raise ValueError(
                "请在 .env 或环境变量中配置 LARK_APP_ID 与 LARK_APP_SECRET"
            )

        raw_work_dir = (
            work_dir_override
            or os.getenv("DEFAULT_WORK_DIR", "").strip()
            or str(Path.cwd())
        )
        default_work_dir = Path(raw_work_dir).expanduser().resolve()
        if not default_work_dir.is_dir():
            raise ValueError(f"默认工作目录不存在: {default_work_dir}")

        agy_bin = resolve_agy_bin(os.getenv("AGY_BIN", "").strip() or None)
        if not agy_bin:
            raise ValueError(
                "未找到 agy 可执行文件，请确认已安装 Antigravity CLI 或在 .env 中设置 AGY_BIN"
            )

        def _parse_set(env_name: str) -> set[str]:
            raw = os.getenv(env_name, "").strip()
            if not raw:
                return set()
            return {item.strip() for item in raw.split(",") if item.strip()}

        def _parse_kv(env_name: str) -> dict[str, str]:
            raw = os.getenv(env_name, "").strip()
            mapping: dict[str, str] = {}
            if not raw:
                return mapping
            for item in re.split(r"[,;]", raw):
                item = item.strip()
                if not item or "=" not in item:
                    continue
                key, val = item.split("=", 1)
                key = key.strip().lower()
                val = val.strip()
                if key and val:
                    mapping[key] = val
            return mapping

        dir_aliases = {
            k: Path(v).expanduser().resolve() for k, v in _parse_kv("DIR_ALIASES").items()
        }
        model_aliases = _parse_kv("MODEL_ALIASES")

        return cls(
            lark_app_id=app_id,
            lark_app_secret=app_secret,
            default_work_dir=default_work_dir,
            agy_bin=agy_bin,
            agy_mode=os.getenv("AGY_MODE", "auto").strip(),
            agy_model=os.getenv("AGY_MODEL", "").strip(),
            agy_timeout=max(30, int(os.getenv("AGY_TIMEOUT", "600").strip() or "600")),
            group_require_mention=os.getenv("GROUP_REQUIRE_MENTION", "true")
            .strip()
            .lower()
            not in ("0", "false", "no"),
            allowed_chat_ids=_parse_set("ALLOWED_CHAT_IDS"),
            allowed_open_ids=_parse_set("ALLOWED_OPEN_IDS"),
            dir_aliases=dir_aliases,
            model_aliases=model_aliases,
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
        )


def resolve_agy_bin(explicit: str | None = None) -> str | None:
    """定位 agy 可执行文件路径。"""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return str(p)
        found = shutil.which(explicit)
        if found:
            return found

    found = shutil.which("agy")
    if found:
        return found

    d_candidate = Path(r"D:\tools\agy\bin\agy.exe")
    if d_candidate.is_file():
        return str(d_candidate)

    local_appdata = os.environ.get("LOCALAPPDATA", "")
    if local_appdata:
        candidate = Path(local_appdata) / "agy" / "bin" / "agy.exe"
        if candidate.is_file():
            return str(candidate)

    unix_candidate = Path.home() / ".local" / "bin" / "agy"
    if unix_candidate.is_file():
        return str(unix_candidate)

    return None


class SessionStore:
    """按飞书 chat_id 持久化 Antigravity 会话 ID、工作目录与模型设置。"""

    def __init__(self, path: Path, default_work_dir: Path, default_model: str = ""):
        self.path = path
        self.default_work_dir = str(default_work_dir)
        self.default_model = default_model
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = raw
        except Exception as exc:
            logger.warning("读取会话文件 %s 失败，将使用空会话表: %s", self.path, exc)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def get(self, chat_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._data.get(chat_id)
            if not isinstance(entry, dict):
                entry = {
                    "conversation_id": "",
                    "work_dir": self.default_work_dir,
                    "model": self.default_model,
                }
                self._data[chat_id] = entry
                self._save()
            return dict(entry)

    def update(self, chat_id: str, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            entry = self._data.get(chat_id)
            if not isinstance(entry, dict):
                entry = {
                    "conversation_id": "",
                    "work_dir": self.default_work_dir,
                    "model": self.default_model,
                }
            entry.update(kwargs)
            entry["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._data[chat_id] = entry
            self._save()
            return dict(entry)

    def reset_conversation(self, chat_id: str) -> dict[str, Any]:
        return self.update(chat_id, conversation_id="")


def parse_agy_json_output(stdout: str) -> dict[str, Any] | None:
    """从 agy --output-format json 的标准输出中提取最后一个有效 JSON 对象。"""
    text = stdout.strip()
    if not text:
        return None

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def _format_tool_step(tool_name: str, tool_info: dict[str, Any]) -> str:
    """将 stream-json 工具事件格式化为简短的单行中文进度说明。"""
    params = tool_info.get("parameters")
    if not isinstance(params, dict):
        return tool_name

    target = ""
    for key in ("Path", "path", "file_path", "TargetFile", "Directory"):
        val = params.get(key)
        if val:
            name = Path(str(val)).name or str(val)
            target = name[:60]
            break

    if not target:
        for key in ("CommandLine", "command", "Pattern", "Query", "query", "SearchQuery", "Url", "url"):
            val = params.get(key)
            if val:
                compact = " ".join(str(val).split())
                target = compact[:57] + "..." if len(compact) > 60 else compact
                break

    return f"{tool_name}({target})" if target else tool_name


def _build_progress_body(tool_steps: OrderedDict[int, str], streamed_text: str) -> str:
    """组装流式执行期间的飞书占位卡片正文。"""
    sections: list[str] = []
    if tool_steps:
        lines = "\n".join(f"- {item}" for item in tool_steps.values())
        sections.append(f"**执行步骤（最近 {len(tool_steps)} 步）**\n{lines}")

    preview = streamed_text.strip()
    if preview:
        if len(preview) > PROGRESS_PREVIEW_CHARS:
            preview = "...（前文已折叠）\n" + preview[-PROGRESS_PREVIEW_CHARS:]
        sections.append(f"**输出预览**\n{preview}")

    return "\n\n".join(sections) if sections else "正在思考中，请稍候..."


def extract_feishu_text(message_type: str, raw_content: str) -> str:
    """解析飞书文本或富文本消息内容。"""
    if not raw_content:
        return ""
    try:
        payload = json.loads(raw_content)
    except json.JSONDecodeError:
        return raw_content.strip()

    if message_type == "text":
        text = str(payload.get("text", ""))
    elif message_type == "post":
        parts: list[str] = []
        title = payload.get("title")
        if title:
            parts.append(str(title))
        for block in payload.get("content", []):
            if not isinstance(block, list):
                continue
            line_parts: list[str] = []
            for elem in block:
                if not isinstance(elem, dict):
                    continue
                tag = elem.get("tag")
                if tag in ("text", "a"):
                    line_parts.append(str(elem.get("text", "")))
                elif tag == "code_block":
                    line_parts.append(f"\n```\n{elem.get('text', '')}\n```\n")
            if line_parts:
                parts.append("".join(line_parts))
        text = "\n".join(parts)
    else:
        return ""

    # 去除飞书群聊 @机器人 的占位符（如 @_user_1）
    text = re.sub(r"@_user_\d+\s*", "", text)
    return text.strip()


def build_card_json(
    title: str,
    markdown_body: str,
    template: str = "blue",
    footer: str = "",
    actions: list[dict[str, Any]] | None = None,
) -> str:
    """构造飞书 Schema 2.0 交互卡片 JSON（可选回调按钮行）。"""
    elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": markdown_body or "（空回复）",
        }
    ]
    if actions:
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "small",
                "columns": [
                    {
                        "tag": "column",
                        "width": "auto",
                        "elements": [btn],
                    }
                    for btn in actions
                ],
            }
        )
    if footer:
        elements.append(
            {
                "tag": "markdown",
                "content": f"<font color='grey'>{footer}</font>",
            }
        )

    card = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "body": {"elements": elements},
    }
    return json.dumps(card, ensure_ascii=False)


class AgyFeishuBridge:
    """飞书长连接 ↔ Antigravity CLI 双向桥接器。"""

    def __init__(self, config: BridgeConfig):
        self.config = config
        self.sessions = SessionStore(
            SESSIONS_FILE,
            default_work_dir=config.default_work_dir,
            default_model=config.agy_model,
        )
        self.client = (
            lark.Client.builder()
            .app_id(config.lark_app_id)
            .app_secret(config.lark_app_secret)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )
        self._dedup_lock = threading.Lock()
        self._seen_messages: OrderedDict[str, float] = OrderedDict()
        self._chat_locks_guard = threading.Lock()
        self._chat_locks: dict[str, threading.Lock] = {}
        self._active_procs_guard = threading.Lock()
        self._active_procs: dict[str, tuple[subprocess.Popen[str], threading.Event]] = {}
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="agy-worker")
        self.media = MediaHandler(self.client)
        self.plugins = PluginRegistry()
        ctx = BridgeContext(
            base_dir=BASE_DIR,
            reply_card=self._reply_card,
            patch_card=self._patch_card,
            send_card_to_chat=self._send_card_to_chat,
            send_file_to_chat=self._send_file_to_chat,
            send_image_to_chat=self._send_image_to_chat,
            run_prompt_and_reply=self._run_prompt_and_reply,
            get_session=self.sessions.get,
            update_session=self.sessions.update,
            get_alert_chat_id=self._resolve_alert_chat_id,
        )
        self.tnt_guard = TntGuard(
            reply_card=self._reply_card,
            patch_card=self._patch_card,
            send_card_to_chat=self._send_card_to_chat,
            get_alert_chat_id=self._resolve_alert_chat_id,
        )
        self.session_browser = SessionBrowser(ctx)
        self.sys_guard = SysGuard(ctx)
        self.tnt_guard.register(self.plugins)
        self.session_browser.register(self.plugins)
        self.sys_guard.register(self.plugins)

    def _resolve_alert_chat_id(self) -> str:
        explicit = os.getenv("TNT_ALERT_CHAT_ID", "").strip()
        if explicit:
            return explicit
        if self.config.allowed_chat_ids:
            return next(iter(sorted(self.config.allowed_chat_ids)))
        if self.sessions._data:
            return next(iter(self.sessions._data.keys()))
        return ""

    def _is_duplicate(self, message_id: str) -> bool:
        if not message_id:
            return False
        with self._dedup_lock:
            if message_id in self._seen_messages:
                return True
            self._seen_messages[message_id] = time.time()
            while len(self._seen_messages) > MAX_DEDUP_IDS:
                self._seen_messages.popitem(last=False)
            return False

    def _get_chat_lock(self, chat_id: str) -> threading.Lock:
        with self._chat_locks_guard:
            lock = self._chat_locks.get(chat_id)
            if lock is None:
                lock = threading.Lock()
                self._chat_locks[chat_id] = lock
            return lock

    def _reply_card(
        self,
        message_id: str,
        title: str,
        body: str,
        template: str = "blue",
        footer: str = "",
        actions: list[dict[str, Any]] | None = None,
    ) -> str | None:
        req = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("interactive")
                .content(build_card_json(title, body, template=template, footer=footer, actions=actions))
                .build()
            )
            .build()
        )
        resp = self.client.im.v1.message.reply(req)
        if not resp.success():
            logger.error("回复飞书卡片失败: code=%s msg=%s", resp.code, resp.msg)
            return None
        return resp.data.message_id if resp.data else None

    def _patch_card(
        self,
        message_id: str,
        title: str,
        body: str,
        template: str = "blue",
        footer: str = "",
        actions: list[dict[str, Any]] | None = None,
    ) -> bool:
        req = (
            PatchMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                PatchMessageRequestBody.builder()
                .content(build_card_json(title, body, template=template, footer=footer, actions=actions))
                .build()
            )
            .build()
        )
        resp = self.client.im.v1.message.patch(req)
        if not resp.success():
            logger.warning("更新飞书卡片失败: code=%s msg=%s", resp.code, resp.msg)
            return False
        return True

    def _send_card_to_chat(
        self,
        chat_id: str,
        title: str,
        body: str,
        template: str = "blue",
        footer: str = "",
        actions: list[dict[str, Any]] | None = None,
    ) -> bool:
        req = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("interactive")
                .content(build_card_json(title, body, template=template, footer=footer, actions=actions))
                .build()
            )
            .build()
        )
        resp = self.client.im.v1.message.create(req)
        if not resp.success():
            logger.error("发送飞书卡片失败: code=%s msg=%s", resp.code, resp.msg)
            return False
        return True

    def _send_file_to_chat(self, chat_id: str, file_path: Path, file_name: str = "") -> bool:
        if not file_path.is_file():
            return False
        display_name = file_name or file_path.name
        try:
            with file_path.open("rb") as f:
                up_req = (
                    CreateFileRequest.builder()
                    .request_body(
                        CreateFileRequestBody.builder()
                        .file_type("stream")
                        .file_name(display_name)
                        .file(f)
                        .build()
                    )
                    .build()
                )
                up_resp = self.client.im.v1.file.create(up_req)
            if not up_resp.success() or not up_resp.data or not up_resp.data.file_key:
                logger.error("上传飞书文件失败: code=%s msg=%s", up_resp.code, up_resp.msg)
                return False
            send_req = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type("file")
                    .content(json.dumps({"file_key": up_resp.data.file_key}))
                    .build()
                )
                .build()
            )
            send_resp = self.client.im.v1.message.create(send_req)
            if not send_resp.success():
                logger.error("发送飞书文件消息失败: code=%s msg=%s", send_resp.code, send_resp.msg)
                return False
            return True
        except Exception:
            logger.exception("上传并发送飞书文件异常")
            return False

    def _send_image_to_chat(self, chat_id: str, image_path: Path) -> bool:
        if not image_path.is_file():
            return False
        try:
            with image_path.open("rb") as f:
                up_req = (
                    CreateImageRequest.builder()
                    .request_body(
                        CreateImageRequestBody.builder()
                        .image_type("message")
                        .image(f)
                        .build()
                    )
                    .build()
                )
                up_resp = self.client.im.v1.image.create(up_req)
            if not up_resp.success() or not up_resp.data or not up_resp.data.image_key:
                logger.error("上传飞书图片失败: code=%s msg=%s", up_resp.code, up_resp.msg)
                return False
            send_req = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type("image")
                    .content(json.dumps({"image_key": up_resp.data.image_key}))
                    .build()
                )
                .build()
            )
            send_resp = self.client.im.v1.message.create(send_req)
            if not send_resp.success():
                logger.error("发送飞书图片消息失败: code=%s msg=%s", send_resp.code, send_resp.msg)
                return False
            return True
        except Exception:
            logger.exception("上传并发送飞书图片异常")
            return False

    def _check_agy_auth(self) -> tuple[bool, str]:
        try:
            proc = subprocess.run(
                [self.config.agy_bin, "login", "--status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            output = (proc.stdout or proc.stderr or "").strip()
            return proc.returncode == 0, output or f"exit={proc.returncode}"
        except Exception as exc:
            return False, str(exc)

    def _terminate_process(self, proc: subprocess.Popen[str]) -> None:
        """强制结束 agy 进程及其子进程。"""
        if proc.poll() is not None:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _stop_active_run(self, chat_id: str, message_id: str) -> None:
        """无锁立即停止指定飞书会话当前正在运行的 agy 任务。"""
        with self._active_procs_guard:
            entry = self._active_procs.get(chat_id)
        if entry is None:
            self._reply_card(
                message_id,
                "当前没有运行中的任务",
                "当前会话没有正在执行的 Antigravity 任务。",
                template="blue",
            )
            return

        proc, stopped_event = entry
        stopped_event.set()
        logger.info("收到 /stop 指令，正在终止任务 | chat_id=%s pid=%s", chat_id, proc.pid)
        self._terminate_process(proc)
        self._reply_card(
            message_id,
            "正在停止当前任务",
            "已发送停止信号并终止当前 Antigravity 执行。",
            template="orange",
        )

    def _run_agy(
        self,
        chat_id: str,
        prompt: str,
        progress_cb: Callable[[str, str], None] | None = None,
    ) -> tuple[bool, str, str]:
        """调用本地 agy 无头流式模式并返回 (成功标志, 回复文本, 页脚信息)。"""
        session = self.sessions.get(chat_id)
        work_dir = session.get("work_dir") or str(self.config.default_work_dir)
        if not Path(work_dir).is_dir():
            work_dir = str(self.config.default_work_dir)
            self.sessions.update(chat_id, work_dir=work_dir)

        cmd = [
            self.config.agy_bin,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--print-timeout",
            f"{self.config.agy_timeout}s",
        ]
        if self.config.agy_mode and self.config.agy_mode.lower() != "default":
            cmd.extend(["--mode", self.config.agy_mode])

        model = session.get("model") or self.config.agy_model
        if model:
            cmd.extend(["--model", model])

        conversation_id = session.get("conversation_id") or ""
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])

        logger.info(
            "执行 agy | chat_id=%s work_dir=%s model=%s resume=%s",
            chat_id,
            work_dir,
            model or "default",
            conversation_id[:8] if conversation_id else "NEW",
        )
        start_ts = time.time()
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=work_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as exc:
            return False, f"启动 `agy` 失败：{exc}", f"工作目录: {work_dir}"

        stderr_chunks: list[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                for chunk in iter(lambda: proc.stderr.read(4096), ""):
                    stderr_chunks.append(chunk)
            except Exception:
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        timed_out = threading.Event()
        stopped_by_user = threading.Event()
        with self._active_procs_guard:
            self._active_procs[chat_id] = (proc, stopped_by_user)

        def _on_hard_timeout() -> None:
            timed_out.set()
            logger.warning("agy 超过硬超时 %ss，强制终止进程", self.config.agy_timeout + 15)
            self._terminate_process(proc)

        hard_timer = threading.Timer(self.config.agy_timeout + 15, _on_hard_timeout)
        hard_timer.daemon = True
        hard_timer.start()

        new_conv_id = ""
        init_model = ""
        result_obj: dict[str, Any] | None = None
        tool_steps: OrderedDict[int, str] = OrderedDict()
        streamed_parts: list[str] = []
        raw_stdout_lines: list[str] = []
        last_patch_ts = 0.0

        try:
            if proc.stdout is not None:
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    raw_stdout_lines.append(line)
                    if len(raw_stdout_lines) > 50:
                        raw_stdout_lines.pop(0)

                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(evt, dict):
                        continue

                    evt_type = evt.get("event")
                    if evt_type == "init":
                        cid = str(evt.get("conversation_id") or "").strip()
                        if cid:
                            new_conv_id = cid
                        init_info = evt.get("init")
                        if isinstance(init_info, dict):
                            init_model = str(init_info.get("model") or "").strip()
                        continue

                    if evt_type == "step_update":
                        su = evt.get("step_update")
                        if not isinstance(su, dict):
                            continue
                        if not new_conv_id:
                            cid = str(su.get("conversation_id") or "").strip()
                            if cid:
                                new_conv_id = cid

                        step_type = str(su.get("step_type") or "")
                        state = str(su.get("state") or "").upper()
                        step_idx = su.get("step_index")
                        has_activity = False

                        if step_type == "tool":
                            tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                            tool_name = str(su.get("tool_name") or tool_info.get("name") or "tool")
                            if state == "ACTIVE":
                                icon = "⏳"
                            elif tool_info.get("error"):
                                icon = "❌"
                            else:
                                icon = "✅"
                            idx_key = int(step_idx) if isinstance(step_idx, int) else len(tool_steps)
                            tool_steps[idx_key] = f"{icon} {_format_tool_step(tool_name, tool_info)}"
                            while len(tool_steps) > 6:
                                tool_steps.popitem(last=False)
                            has_activity = True
                        elif step_type == "agent_response":
                            delta = su.get("text_delta") or ""
                            if delta:
                                streamed_parts.append(str(delta))
                                has_activity = True

                        if progress_cb and has_activity and not stopped_by_user.is_set():
                            now = time.monotonic()
                            elapsed_now = time.time() - start_ts
                            if (last_patch_ts == 0.0 and elapsed_now >= 1.0) or (
                                now - last_patch_ts >= PROGRESS_PATCH_INTERVAL
                            ):
                                last_patch_ts = now
                                active_model = model or init_model or "默认"
                                progress_footer = f"已耗时 {elapsed_now:.0f}s | 模型 {active_model} | 目录 {Path(work_dir).name}"
                                try:
                                    progress_cb(
                                        _build_progress_body(tool_steps, "".join(streamed_parts)),
                                        progress_footer,
                                    )
                                except Exception:
                                    logger.debug("刷新流式进度卡片失败", exc_info=True)
                        continue

                    if evt_type == "result":
                        res = evt.get("result")
                        result_obj = res if isinstance(res, dict) else evt
                        continue

                    if "status" in evt and "response" in evt:
                        result_obj = evt

            proc.wait()
        finally:
            hard_timer.cancel()
            with self._active_procs_guard:
                current = self._active_procs.get(chat_id)
                if current is not None and current[0] is proc:
                    self._active_procs.pop(chat_id, None)
            stderr_thread.join(timeout=3)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

        elapsed = time.time() - start_ts
        raw_err = "".join(stderr_chunks).strip()
        streamed_text = "".join(streamed_parts).strip()

        if stopped_by_user.is_set():
            if new_conv_id:
                self.sessions.update(chat_id, conversation_id=new_conv_id)
            conv_short = (new_conv_id or conversation_id)[:8] or "-"
            footer = f"已手动停止 | 耗时 {elapsed:.1f}s | 会话 {conv_short} | 目录 {Path(work_dir).name}"
            partial = f"\n\n**停止前已输出：**\n{streamed_text[:2000]}" if streamed_text else ""
            return False, f"已根据 `/stop` 指令停止当前执行。{partial}", footer

        if timed_out.is_set():
            partial = f"\n\n**已产出片段：**\n{streamed_text[:2000]}" if streamed_text else ""
            return (
                False,
                f"执行超时（超过 {self.config.agy_timeout} 秒）。可发送 `/new` 重置会话或在 `.env` 中调大 `AGY_TIMEOUT`。{partial}",
                f"工作目录: {work_dir}",
            )

        if result_obj:
            cid = str(result_obj.get("conversation_id") or new_conv_id).strip()
            if cid:
                self.sessions.update(chat_id, conversation_id=cid)

            status = str(result_obj.get("status") or "").upper()
            response_text = str(result_obj.get("response") or "").strip() or streamed_text
            duration = result_obj.get("duration_seconds")
            duration_str = f"{float(duration):.1f}s" if duration is not None else f"{elapsed:.1f}s"
            conv_short = (cid or conversation_id)[:8] or "-"
            footer = f"耗时 {duration_str} | 会话 {conv_short} | 目录 {Path(work_dir).name}"

            if status == "SUCCESS" or (proc.returncode == 0 and response_text):
                if response_text:
                    return True, response_text, footer
                if raw_err:
                    return (
                        False,
                        f"Antigravity 未返回正文输出，CLI 提示如下：\n```\n{raw_err[:3000]}\n```",
                        footer,
                    )
                return True, "（Antigravity 执行完成，无文本输出）", footer

            err_detail = (
                result_obj.get("error")
                or result_obj.get("message")
                or raw_err
                or f"status={status}, exit={proc.returncode}"
            )
            partial = f"\n\n**中断前已输出：**\n{response_text[:2000]}" if response_text else ""
            return False, f"Antigravity 返回异常：\n```\n{err_detail}\n```{partial}", footer

        if new_conv_id:
            self.sessions.update(chat_id, conversation_id=new_conv_id)

        conv_short = (new_conv_id or conversation_id)[:8] or "-"
        footer = f"耗时 {elapsed:.1f}s | 会话 {conv_short} | 目录 {Path(work_dir).name}"
        if proc.returncode == 0 and streamed_text:
            return True, streamed_text, footer

        raw_out = "\n".join(raw_stdout_lines).strip()
        if proc.returncode == 0 and raw_out:
            return True, raw_out, footer

        combined = raw_err or raw_out or f"agy 退出码 {proc.returncode}"
        hint = "\n\n> 提示：若原会话已过期，可发送 `/new` 开启新对话；若登录失效，请在终端运行 `agy login`。"
        return False, f"执行失败（exit={proc.returncode}）：\n```\n{combined[:3000]}\n```{hint}", footer

    def _handle_command(self, chat_id: str, message_id: str, text: str) -> bool:
        """处理内置斜杠命令；若是内置命令返回 True。"""
        stripped = text.strip()
        if not stripped.startswith("/"):
            return False

        parts = stripped.split(maxsplit=1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/help":
            alias_lines = "\n".join(
                f"  - `{k}` → `{v}`" for k, v in self.config.dir_aliases.items()
            )
            alias_section = f"\n**已配置目录别名**\n{alias_lines}\n" if alias_lines else ""
            model_lines = "\n".join(
                f"  - `{k}` → `{v}`" for k, v in self.config.model_aliases.items()
            )
            model_section = f"\n**已配置模型别名**\n{model_lines}\n" if model_lines else ""
            plugin_help = "\n".join(self.plugins.help_lines())
            plugin_section = f"\n**扩展插件命令**\n{plugin_help}\n" if plugin_help else ""
            body = (
                "**可用内置命令（免 GEMINI_API_KEY，直接走本地 `agy` 登录态）**\n\n"
                "- `/new`：清空当前飞书会话的 Antigravity 上下文，开启新对话\n"
                "- `/stop`（或 `stop`）：立即停止当前正在执行的会话任务\n"
                "- `/pwd`：查看当前工作目录、会话 ID 与模型\n"
                "- `/cd <别名或路径>`：切换工作目录并开启新对话（直接输入 `/cd` 查看别名列表）\n"
                "- `/model [别名或模型名]`：查看或切换模型（`/model default` 恢复默认）\n"
                "- `/status`：查看 `agy` 登录状态与桥接配置\n"
                "- `/help`：显示本帮助\n"
                f"{plugin_section}{alias_section}{model_section}\n"
                "支持直接发送文本、图片截图或文件附件；其他任意消息会发送给本地 Antigravity CLI 执行并回传结果。"
            )
            self._reply_card(message_id, "Antigravity 飞书桥接帮助", body, template="indigo")
            return True

        if cmd == "/new":
            self.sessions.reset_conversation(chat_id)
            self._reply_card(
                message_id,
                "已开启新对话",
                "当前飞书会话已重置，下一条消息将创建全新的 Antigravity 对话上下文。",
                template="green",
            )
            return True

        if cmd == "/pwd":
            session = self.sessions.get(chat_id)
            effective_model = session.get("model") or self.config.agy_model or "（跟随 agy 默认）"
            body = (
                f"- **工作目录**：`{session.get('work_dir')}`\n"
                f"- **会话 ID**：`{session.get('conversation_id') or '（尚未创建）'}`\n"
                f"- **模型**：`{effective_model}`\n"
                f"- **执行模式**：`{self.config.agy_mode}`\n"
                f"- **超时时间**：`{self.config.agy_timeout}s`"
            )
            self._reply_card(message_id, "当前会话信息", body, template="blue")
            return True

        if cmd == "/cd":
            if not arg:
                alias_lines = "\n".join(
                    f"- `{k}` → `{v}`" for k, v in self.config.dir_aliases.items()
                )
                tips = (
                    f"**快捷别名（直接发 `/cd 别名`）：**\n{alias_lines}\n\n"
                    if alias_lines
                    else ""
                )
                self._reply_card(
                    message_id,
                    "用法提示",
                    f"{tips}也可传入完整路径，例如：`/cd D:\\workspace\\my-project`",
                    template="orange",
                )
                return True
            alias_key = arg.strip().lower()
            matched_alias = self.config.dir_aliases.get(alias_key)
            if matched_alias is not None:
                target = matched_alias
            else:
                target = Path(arg).expanduser()
                if not target.is_absolute():
                    cur = Path(self.sessions.get(chat_id).get("work_dir") or self.config.default_work_dir)
                    target = (cur / target).resolve()
            if not target.is_dir():
                alias_hint = (
                    f"\n\n可用别名：{', '.join(f'`{k}`' for k in self.config.dir_aliases)}"
                    if self.config.dir_aliases
                    else ""
                )
                self._reply_card(
                    message_id,
                    "目录不存在",
                    f"目标路径不是有效目录：`{target}`{alias_hint}",
                    template="red",
                )
                return True
            self.sessions.update(chat_id, work_dir=str(target), conversation_id="")
            alias_badge = f"（别名 `{alias_key}`）" if matched_alias is not None else ""
            self._reply_card(
                message_id,
                "工作目录已切换",
                f"已切换至{alias_badge}：`{target}`\n\n（已同步重置会话上下文，下一条消息将在新目录启动对话）",
                template="green",
            )
            return True

        if cmd == "/model":
            if not arg:
                cur_model = (
                    self.sessions.get(chat_id).get("model")
                    or self.config.agy_model
                    or "（跟随 agy 默认）"
                )
                alias_lines = "\n".join(
                    f"- `{k}` → `{v}`" for k, v in self.config.model_aliases.items()
                )
                alias_tips = (
                    f"\n\n**快捷别名（直接发 `/model 别名`）：**\n{alias_lines}"
                    if alias_lines
                    else ""
                )
                self._reply_card(
                    message_id,
                    "当前模型",
                    f"当前会话模型：`{cur_model}`{alias_tips}\n\n也支持完整模型名或 `/model default` 恢复默认。",
                    template="blue",
                )
                return True
            if arg.lower() == "default":
                new_model = ""
                alias_badge = ""
            else:
                alias_key = arg.strip().lower()
                matched_model = self.config.model_aliases.get(alias_key)
                if matched_model:
                    new_model = matched_model
                    alias_badge = f"（别名 `{alias_key}`）"
                else:
                    new_model = arg
                    alias_badge = ""
            self.sessions.update(chat_id, model=new_model)
            fallback_desc = f"（跟随全局默认：{self.config.agy_model}）" if self.config.agy_model else "（跟随 agy 默认）"
            self._reply_card(
                message_id,
                "模型已更新",
                f"当前会话模型已设为{alias_badge}：`{new_model or fallback_desc}`",
                template="green",
            )
            return True

        if cmd == "/status":
            ok, auth_msg = self._check_agy_auth()
            session = self.sessions.get(chat_id)
            effective_model = session.get("model") or self.config.agy_model or "（跟随 agy 默认）"
            body = (
                f"- **agy 路径**：`{self.config.agy_bin}`\n"
                f"- **登录状态**：{'✅ 正常' if ok else '❌ 未登录'}（`{auth_msg}`）\n"
                f"- **工作目录**：`{session.get('work_dir')}`\n"
                f"- **模型 / 模式**：`{effective_model}` / `{self.config.agy_mode}`\n"
                f"- **超时时间**：`{self.config.agy_timeout}s`\n"
                f"- **会话 ID**：`{session.get('conversation_id') or '（尚未创建）'}`\n"
                f"- **chat_id**：`{chat_id}`"
            )
            self._reply_card(
                message_id,
                "桥接运行状态",
                body,
                template="green" if ok else "red",
            )
            return True

        spec = self.plugins.get_command(cmd)
        if spec is not None and not spec.lock_free:
            spec.handler(chat_id, message_id, arg)
            return True

        return False

    def _run_prompt_and_reply(
        self,
        chat_id: str,
        message_id: str,
        prompt: str,
        *,
        placeholder_title: str = "Antigravity 正在处理...",
        placeholder_body: str = "已收到消息，正在调用本地 Antigravity CLI 思考与执行，请稍候。",
        reply_title_ok: str = "Antigravity 回复",
    ) -> None:
        """复用占位卡片、流式进度刷新、_run_agy 执行与超长分段回复逻辑。"""
        placeholder_id = self._reply_card(
            message_id,
            placeholder_title,
            placeholder_body,
            template="wathet",
        )

        def _on_progress(progress_body: str, progress_footer: str) -> None:
            if placeholder_id:
                self._patch_card(
                    placeholder_id,
                    "Antigravity 正在分析...",
                    progress_body,
                    template="wathet",
                    footer=progress_footer,
                )

        ok, reply_text, footer = self._run_agy(
            chat_id,
            prompt,
            progress_cb=_on_progress if placeholder_id else None,
        )
        title = reply_title_ok if ok else "Antigravity 执行异常"
        template = "blue" if ok else "red"

        # 超长回复自动分段发送
        chunks = [
            reply_text[i : i + MAX_CARD_CHARS]
            for i in range(0, len(reply_text), MAX_CARD_CHARS)
        ] or ["（空回复）"]

        first_chunk = chunks[0]
        first_footer = footer if len(chunks) == 1 else f"第 1/{len(chunks)} 段 | {footer}"
        patched = False
        if placeholder_id:
            patched = self._patch_card(
                placeholder_id,
                title,
                first_chunk,
                template=template,
                footer=first_footer,
            )
        if not patched:
            self._reply_card(
                message_id,
                title,
                first_chunk,
                template=template,
                footer=first_footer,
            )

        for idx, chunk in enumerate(chunks[1:], start=2):
            self._send_card_to_chat(
                chat_id,
                f"{title}（续 {idx}/{len(chunks)}）",
                chunk,
                template=template,
                footer=footer if idx == len(chunks) else f"第 {idx}/{len(chunks)} 段",
            )

    def _process_message(self, chat_id: str, message_id: str, text: str) -> None:
        lock = self._get_chat_lock(chat_id)
        if lock.locked():
            self._reply_card(
                message_id,
                "已加入排队",
                "当前会话上一条任务仍在执行中，本条消息将在其完成后自动开始。\n\n> 可发送 `/stop` 立即中断当前任务。",
                template="grey",
            )
        with lock:
            if self._handle_command(chat_id, message_id, text):
                return
            self._run_prompt_and_reply(chat_id, message_id, text)

    def _process_media_message(
        self, chat_id: str, message_id: str, msg_type: str, raw_content: str
    ) -> None:
        local_path, err = self.media.download_resource(message_id, msg_type, raw_content)
        if err or local_path is None:
            self._reply_card(
                message_id,
                "附件接收失败",
                err or "下载飞书附件失败。",
                template="red",
            )
            return
        prompt = self.media.build_prompt(msg_type, local_path)
        self._process_message(chat_id, message_id, prompt)

    def on_card_action(self, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        """飞书交互卡片按钮回调（支持一键关闭 TNT、刷新系统状态、远程截屏等）。"""
        resp = P2CardActionTriggerResponse()
        toast = CallBackToast()
        try:
            event = data.event
            if not event or not event.action or not event.context:
                return resp
            open_id = event.operator.open_id if event.operator else ""
            chat_id = event.context.open_chat_id or ""
            message_id = event.context.open_message_id or ""
            if self.config.allowed_chat_ids and chat_id not in self.config.allowed_chat_ids:
                toast.type = "warning"
                toast.content = "当前会话不在白名单"
                resp.toast = toast
                return resp
            if self.config.allowed_open_ids and open_id not in self.config.allowed_open_ids:
                toast.type = "warning"
                toast.content = "无权限操作"
                resp.toast = toast
                return resp

            value = event.action.value if isinstance(event.action.value, dict) else {}
            action_name = str(value.get("action") or "").strip()
            handler = self.plugins.get_card_action(action_name)
            if handler is None:
                toast.type = "warning"
                toast.content = f"未知按钮动作: {action_name}"
                resp.toast = toast
                return resp

            logger.info("收到卡片按钮回调 | action=%s chat_id=%s operator=%s", action_name, chat_id, open_id)
            self._executor.submit(handler, chat_id, message_id, value)
            toast.type = "info"
            toast.content = "已收到指令，正在处理..."
            resp.toast = toast
            return resp
        except Exception:
            logger.exception("处理飞书卡片按钮回调异常")
            toast.type = "error"
            toast.content = "处理按钮指令失败"
            resp.toast = toast
            return resp

    def on_message_receive(self, data: P2ImMessageReceiveV1) -> None:
        """飞书 im.message.receive_v1 事件回调（非阻塞，立即投递后台线程）。"""
        try:
            event = data.event
            if not event or not event.message:
                return

            msg = event.message
            message_id = msg.message_id or ""
            chat_id = msg.chat_id or ""
            chat_type = msg.chat_type or ""
            msg_type = msg.message_type or ""
            sender_open_id = (
                event.sender.sender_id.open_id
                if event.sender and event.sender.sender_id
                else ""
            )

            if self._is_duplicate(message_id):
                logger.debug("忽略重复消息: %s", message_id)
                return

            if self.config.allowed_chat_ids and chat_id not in self.config.allowed_chat_ids:
                logger.info("忽略非白名单会话: chat_id=%s", chat_id)
                return

            if (
                self.config.allowed_open_ids
                and sender_open_id not in self.config.allowed_open_ids
            ):
                logger.info("忽略非白名单发送者: open_id=%s", sender_open_id)
                return

            if chat_type == "group" and self.config.group_require_mention:
                mentions = msg.mentions or []
                if not mentions:
                    logger.debug("群聊未 @机器人，已忽略: chat_id=%s", chat_id)
                    return

            if msg_type in ("image", "file"):
                logger.info(
                    "收到飞书附件 | chat_id=%s type=%s msg_type=%s sender=%s",
                    chat_id,
                    chat_type,
                    msg_type,
                    sender_open_id,
                )
                self._executor.submit(
                    self._process_media_message, chat_id, message_id, msg_type, msg.content or ""
                )
                return

            if msg_type not in ("text", "post"):
                self._executor.submit(
                    self._reply_card,
                    message_id,
                    "暂不支持该消息类型",
                    f"当前桥接支持文本、富文本、图片与文件消息（收到类型：`{msg_type}`）。",
                    "orange",
                    "",
                )
                return

            text = extract_feishu_text(msg_type, msg.content or "")
            if not text:
                return

            logger.info(
                "收到飞书消息 | chat_id=%s type=%s sender=%s preview=%s",
                chat_id,
                chat_type,
                sender_open_id,
                text[:60].replace("\n", " "),
            )
            if text.strip().lower() in ("/stop", "stop"):
                self._executor.submit(self._stop_active_run, chat_id, message_id)
                return
            if text.strip().startswith("/"):
                cmd_parts = text.strip().split(maxsplit=1)
                cmd_name = cmd_parts[0].lower()
                cmd_arg = cmd_parts[1].strip() if len(cmd_parts) > 1 else ""
                spec = self.plugins.get_command(cmd_name)
                if spec is not None and spec.lock_free:
                    self._executor.submit(spec.handler, chat_id, message_id, cmd_arg)
                    return
            self._executor.submit(self._process_message, chat_id, message_id, text)
        except Exception:
            logger.exception("处理飞书消息事件时发生未捕获异常")

    def run(self) -> None:
        ok, auth_msg = self._check_agy_auth()
        if not ok:
            logger.warning(
                "agy 当前可能未登录（%s），请先在终端执行 `agy login` 完成 Google OAuth 登录！",
                auth_msg,
            )
        else:
            logger.info("agy 登录校验通过: %s", auth_msg)

        logger.info(
            "启动飞书长连接桥接 | 工作目录=%s | 模式=%s | 模型=%s | 超时=%ss | agy=%s",
            self.config.default_work_dir,
            self.config.agy_mode,
            self.config.agy_model or "default",
            self.config.agy_timeout,
            self.config.agy_bin,
        )
        event_handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self.on_message_receive)
            .register_p2_card_action_trigger(self.on_card_action)
            .build()
        )
        ws_client = lark.ws.Client(
            self.config.lark_app_id,
            self.config.lark_app_secret,
            event_handler=event_handler,
            log_level=lark.LogLevel.INFO,
        )
        self.plugins.start_all()
        try:
            ws_client.start()
        finally:
            self.plugins.stop_all()
            self._executor.shutdown(wait=False)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="飞书 ↔ Antigravity CLI (agy) 免 GEMINI_API_KEY 双向桥接服务"
    )
    parser.add_argument(
        "-w",
        "--work-dir",
        help="覆盖默认工作目录（默认读取 .env 中的 DEFAULT_WORK_DIR）",
    )
    parser.add_argument(
        "--env-file",
        default=str(BASE_DIR / ".env"),
        help=f"指定 .env 文件路径（默认: {BASE_DIR / '.env'}）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="仅检查 agy 与配置是否就绪，不启动长连接",
    )
    args = parser.parse_args()

    env_path = Path(args.env_file)
    if env_path.is_file():
        load_dotenv(env_path, override=True)

    log_level = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
    log_handlers: list[logging.Handler] = [
        RotatingFileHandler(
            BASE_DIR / "bridge.log",
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
    ]
    if sys.stderr is not None:
        log_handlers.append(logging.StreamHandler(sys.stderr))
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=log_handlers,
        force=True,
    )

    if args.check:
        agy_bin = resolve_agy_bin(os.getenv("AGY_BIN", "").strip() or None)
        print(f"agy_bin: {agy_bin or 'NOT FOUND'}")
        print(f"env_file: {env_path} (exists={env_path.is_file()})")
        print(f"LARK_APP_ID set: {bool(os.getenv('LARK_APP_ID', '').strip())}")
        print(f"LARK_APP_SECRET set: {bool(os.getenv('LARK_APP_SECRET', '').strip())}")
        if agy_bin:
            proc = subprocess.run(
                [agy_bin, "login", "--status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            print(f"agy_auth: {(proc.stdout or proc.stderr).strip()} (exit={proc.returncode})")
        return 0

    try:
        config = BridgeConfig.from_env(work_dir_override=args.work_dir)
    except ValueError as exc:
        logger.error("配置校验失败: %s", exc)
        return 1

    bridge = AgyFeishuBridge(config)
    bridge.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())

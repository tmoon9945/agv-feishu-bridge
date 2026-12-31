"""飞书图片/文件附件下载与 Prompt 构造模块（供 agy-feishu-bridge 调用）。

职责：
- 通过 im.v1.message_resource.get 下载用户发送的图片（image）与文件（file）到本地临时目录；
- 自动清理超过 TTL（默认 24 小时）的旧临时文件；
- 生成包含本地绝对路径的 Prompt，交给 agy CLI 的 read_file 工具分析。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
import re
import tempfile
import time
from typing import Any

from lark_oapi.api.im.v1 import GetMessageResourceRequest

logger = logging.getLogger("agy-feishu-bridge.media")

MEDIA_TEMP_DIR = Path(tempfile.gettempdir()) / "agy_feishu_media"
DEFAULT_TTL_SECONDS = 24 * 3600


class MediaHandler:
    """飞书附件下载与临时文件管理器。"""

    def __init__(self, lark_client: Any, temp_dir: Path | None = None, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        self._client = lark_client
        self._temp_dir = temp_dir or MEDIA_TEMP_DIR
        self._ttl_seconds = ttl_seconds

    def cleanup_expired(self) -> int:
        """清理过期的临时附件文件，返回删除数量。"""
        if not self._temp_dir.is_dir():
            return 0
        now = time.time()
        removed = 0
        for p in self._temp_dir.iterdir():
            if not p.is_file():
                continue
            try:
                if now - p.stat().st_mtime > self._ttl_seconds:
                    p.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                pass
        return removed

    @staticmethod
    def _sanitize_filename(name: str, fallback: str) -> str:
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (name or "").strip())
        return cleaned[:120] if cleaned else fallback

    def download_resource(
        self,
        message_id: str,
        msg_type: str,
        raw_content: str,
    ) -> tuple[Path | None, str | None]:
        """下载飞书图片/文件并返回 (本地文件路径, 错误信息)。"""
        self.cleanup_expired()
        try:
            payload = json.loads(raw_content or "{}")
        except json.JSONDecodeError:
            return None, "无法解析附件消息 JSON。"

        if msg_type == "image":
            file_key = str(payload.get("image_key") or "").strip()
            res_type = "image"
            filename = f"feishu_img_{message_id[-8:]}.png"
        elif msg_type == "file":
            file_key = str(payload.get("file_key") or "").strip()
            res_type = "file"
            orig_name = str(payload.get("file_name") or "")
            filename = self._sanitize_filename(
                orig_name, f"feishu_file_{message_id[-8:]}.bin"
            )
            filename = f"{int(time.time())}_{filename}"
        else:
            return None, f"暂不支持该附件类型：`{msg_type}`"

        if not file_key:
            return None, f"附件消息缺少 `{res_type}_key`。"

        req = (
            GetMessageResourceRequest.builder()
            .message_id(message_id)
            .file_key(file_key)
            .type(res_type)
            .build()
        )
        try:
            resp = self._client.im.v1.message_resource.get(req)
        except Exception as exc:
            logger.exception("调用飞书下载附件接口失败")
            return None, f"下载附件异常：`{exc}`"

        if not resp.success():
            logger.error("下载飞书附件失败: code=%s msg=%s", resp.code, resp.msg)
            return None, f"飞书下载附件失败（code={resp.code}）：{resp.msg}"

        data_stream = getattr(resp, "file", None)
        if data_stream is None:
            return None, "飞书接口返回空文件流。"

        self._temp_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._temp_dir / filename
        try:
            content = data_stream.read()
            if not content:
                return None, "下载到的附件内容为空。"
            out_path.write_bytes(content)
            logger.info("已下载飞书附件: type=%s path=%s size=%d", msg_type, out_path, len(content))
            return out_path, None
        except Exception as exc:
            logger.exception("保存飞书附件失败")
            return None, f"保存附件到本机失败：`{exc}`"

    @staticmethod
    def build_prompt(msg_type: str, local_path: Path) -> str:
        if msg_type == "image":
            return (
                f"用户通过飞书发送了一张图片，已保存到本地路径：`{local_path}`。\n"
                "请使用 `read_file` 工具查看该图片，简洁准确地识别内容、说明问题或给出排查建议。"
            )
        return (
            f"用户通过飞书发送了一个文件，已保存到本地路径：`{local_path}`。\n"
            "请使用 `read_file` 工具读取该文件（若是大文件可分段或先看关键部分），总结要点或排查其中问题。"
        )

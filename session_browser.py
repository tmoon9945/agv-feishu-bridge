"""只读聚合桌面版与 CLI 会话浏览器插件（供 agy-feishu-bridge 调用）。

命令：
- /sessions [数量|desktop|cli]（别名 /list）：合并查看桌面版与 CLI 最近会话
- /show <短ID> [条数]：只读查看指定会话最近消息
- /resume <短ID>：直接续聊指定的 [CLI] 会话
- /import <短ID> [附加指令]：提取最近 10 条上下文并开启新 CLI 会话接力
- /export <短ID> [条数|full]：导出会话记录为 Markdown 文件并发送到当前飞书会话

约束：全程对桌面版目录只读（SQLite ?mode=ro），绝不修改桌面版文件或使用软链接。
"""

from __future__ import annotations

from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from typing import Any
from urllib.parse import quote, unquote, urlparse

from plugins import BridgeContext, PluginRegistry

logger = logging.getLogger("agy-feishu-bridge.sessions")

DESKTOP_DATA_DIR = Path.home() / ".gemini" / "antigravity"
CLI_DATA_DIR = Path.home() / ".gemini" / "antigravity-cli"
MAX_SHOW_TURN_CHARS = 1500
MAX_IMPORT_TURN_CHARS = 2500


class SessionBrowser:
    """桌面版 + CLI 只读会话聚合与导出/接力插件。"""

    def __init__(self, ctx: BridgeContext) -> None:
        self._ctx = ctx

    def register(self, registry: PluginRegistry) -> None:
        registry.register_command(
            ["/sessions", "/list"],
            self._cmd_sessions,
            help_text="- `/sessions [数量|desktop|cli]`（别名 `/list`）：合并查看桌面版与 CLI 最近会话（默认 15，上限 30）",
        )
        registry.register_command(
            "/show",
            self._cmd_show,
            help_text="- `/show <短ID> [条数]`：只读查看指定会话最近的消息记录（默认 6，上限 16）",
        )
        registry.register_command(
            "/resume",
            self._cmd_resume,
            help_text="- `/resume <短ID>`：直接续聊指定的 `[CLI]` 会话（桌面版请改用 `/import`）",
        )
        registry.register_command(
            "/import",
            self._cmd_import,
            help_text="- `/import <短ID> [附加指令]`：提取桌面版/CLI 会话最近 10 条上下文并开启新 CLI 会话接力",
        )
        registry.register_command(
            "/export",
            self._cmd_export,
            help_text="- `/export <短ID> [条数|full]`：将指定会话导出为 Markdown 附件发回飞书（默认最近 30 条）",
        )

    @staticmethod
    def parse_workspace_uri(raw_uris: str) -> str:
        """解析 workspace_uris JSON 字段为本地目录路径。"""
        if not raw_uris:
            return ""
        try:
            items = json.loads(raw_uris)
        except (json.JSONDecodeError, TypeError):
            return ""
        if not isinstance(items, list) or not items:
            return ""
        first = str(items[0] or "").strip()
        if not first:
            return ""
        if first.startswith("file://"):
            parsed = urlparse(first)
            path_str = unquote(parsed.path or "")
            if os.name == "nt" and re.match(r"^/[A-Za-z]:", path_str):
                path_str = path_str[1:]
            return str(Path(path_str)) if path_str else ""
        return first

    @staticmethod
    def parse_iso_to_local(raw_ts: str) -> tuple[float, str]:
        """将 SQLite 中的 UTC ISO 时间戳转为 (epoch, 本地时间字符串)。"""
        text = str(raw_ts or "").strip()
        if not text:
            return 0.0, "-"
        normalized = text.replace("Z", "+00:00")
        normalized = re.sub(r"(\.\d{6})\d+", r"\1", normalized)
        try:
            dt = datetime.fromisoformat(normalized)
            dt_local = dt.astimezone() if dt.tzinfo is not None else dt
            return dt.timestamp(), dt_local.strftime("%m-%d %H:%M")
        except ValueError:
            return 0.0, text[:16]

    def query_all_sessions(self, source_filter: str = "all") -> list[dict[str, Any]]:
        """只读聚合桌面版与 CLI 的 conversation_summaries.db 并按时间倒序去重返回。"""
        merged: dict[str, dict[str, Any]] = {}
        sources = (
            ("desktop", DESKTOP_DATA_DIR),
            ("cli", CLI_DATA_DIR),
        )
        for index_source, base_dir in sources:
            db_path = base_dir / "conversation_summaries.db"
            if not db_path.is_file():
                continue
            conn: sqlite3.Connection | None = None
            try:
                uri = f"file:{quote(db_path.as_posix(), safe='/:%')}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=5.0)
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """
                    SELECT conversation_id, title, preview, step_count,
                           last_modified_time, workspace_uris, status
                    FROM conversation_summaries
                    WHERE parent_conversation_id = '' OR parent_conversation_id IS NULL
                    ORDER BY last_modified_time DESC
                    """
                ).fetchall()
            except Exception as exc:
                logger.warning("只读查询会话索引 %s 失败: %s", db_path, exc)
                continue
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

            for row in rows:
                cid = str(row["conversation_id"] or "").strip()
                if not cid:
                    continue
                cli_db = CLI_DATA_DIR / "conversations" / f"{cid}.db"
                desk_db = DESKTOP_DATA_DIR / "conversations" / f"{cid}.db"
                if cli_db.is_file():
                    actual_source = "cli"
                    actual_base = CLI_DATA_DIR
                elif desk_db.is_file():
                    actual_source = "desktop"
                    actual_base = DESKTOP_DATA_DIR
                else:
                    actual_source = index_source
                    actual_base = base_dir

                ts, time_str = self.parse_iso_to_local(str(row["last_modified_time"] or ""))
                ws_path = self.parse_workspace_uri(str(row["workspace_uris"] or ""))
                entry = {
                    "conversation_id": cid,
                    "source": actual_source,
                    "base_dir": actual_base,
                    "title": str(row["title"] or "").strip(),
                    "preview": str(row["preview"] or "").strip(),
                    "step_count": int(row["step_count"] or 0),
                    "last_modified_time": str(row["last_modified_time"] or ""),
                    "last_modified_ts": ts,
                    "time_str": time_str,
                    "workspace_path": ws_path,
                    "status": str(row["status"] or ""),
                }
                existing = merged.get(cid)
                if existing is None or (
                    existing["source"] != "cli" and actual_source == "cli"
                ) or (
                    existing["source"] == actual_source
                    and ts >= existing["last_modified_ts"]
                ):
                    merged[cid] = entry

        results = list(merged.values())
        if source_filter in ("cli", "desktop"):
            results = [item for item in results if item["source"] == source_filter]
        results.sort(key=lambda x: x["last_modified_ts"], reverse=True)
        return results

    def resolve_session_by_ref(self, ref: str) -> tuple[dict[str, Any] | None, str | None]:
        """按完整 ID 或 >=4 位前缀查找会话。"""
        needle = ref.strip().lower()
        if len(needle) < 4:
            return None, "会话 ID 前缀至少需要 **4 位**，请先用 `/sessions` 查看短 ID。"
        sessions_list = self.query_all_sessions(source_filter="all")
        exact = [s for s in sessions_list if s["conversation_id"].lower() == needle]
        if exact:
            return exact[0], None
        matches = [s for s in sessions_list if s["conversation_id"].lower().startswith(needle)]
        if not matches:
            return None, f"未找到以 `{ref}` 开头的会话，请先发送 `/sessions` 确认短 ID。"
        if len(matches) > 1:
            hints = ", ".join(f"`{m['conversation_id'][:8]}`" for m in matches[:5])
            return None, f"前缀 `{ref}` 匹配到多个会话：{hints}，请提供更多字符。"
        return matches[0], None

    def read_transcript_turns(
        self, session: dict[str, Any], max_turns: int = 6
    ) -> list[dict[str, str]]:
        """只读解析会话 brain/<id>/.system_generated/logs/transcript_full.jsonl 的最近消息。"""
        cid = str(session.get("conversation_id") or "").strip()
        if not cid:
            return []
        candidates: list[Path] = []
        base_dir = session.get("base_dir")
        if isinstance(base_dir, Path):
            candidates.append(base_dir / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl")
        for fallback_dir in (CLI_DATA_DIR, DESKTOP_DATA_DIR):
            cand = fallback_dir / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
            if cand not in candidates:
                candidates.append(cand)

        log_path = next((p for p in candidates if p.is_file()), None)
        if log_path is None:
            return []

        turns: list[dict[str, str]] = []
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    rec_type = obj.get("type")
                    content = obj.get("content")
                    if not isinstance(content, str) or not content.strip():
                        continue
                    if rec_type == "USER_INPUT":
                        m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
                        extracted = (m.group(1) if m else content).strip()
                        if extracted:
                            turns.append(
                                {
                                    "role": "user",
                                    "text": extracted,
                                    "created_at": str(obj.get("created_at") or ""),
                                }
                            )
                    elif rec_type == "PLANNER_RESPONSE":
                        turns.append(
                            {
                                "role": "assistant",
                                "text": content.strip(),
                                "created_at": str(obj.get("created_at") or ""),
                            }
                        )
        except Exception as exc:
            logger.warning("只读解析会话日志 %s 失败: %s", log_path, exc)
            return []

        return turns[-max_turns:] if max_turns > 0 else turns

    def _cmd_sessions(self, chat_id: str, message_id: str, arg: str) -> None:
        limit = 15
        source_filter = "all"
        for tok in arg.split():
            low = tok.lower()
            if low in ("desktop", "cli", "all"):
                source_filter = low
            elif low.isdigit():
                limit = max(1, min(30, int(low)))
        sessions_list = self.query_all_sessions(source_filter=source_filter)
        if not sessions_list:
            self._ctx.reply_card(
                message_id,
                "未找到会话记录",
                "未在桌面版或 CLI 的 `conversation_summaries.db` 中读取到符合条件的会话。",
                template="orange",
            )
            return
        cur_conv_id = self._ctx.get_session(chat_id).get("conversation_id") or ""
        shown = sessions_list[:limit]
        lines: list[str] = []
        for item in shown:
            cid = item["conversation_id"]
            short_id = cid[:8]
            tag = "[CLI]" if item["source"] == "cli" else "[桌面]"
            label = (item["title"] or item["preview"] or "（无标题）").replace("\n", " ").strip()
            if len(label) > 40:
                label = label[:37] + "..."
            ws_name = Path(item["workspace_path"]).name if item["workspace_path"] else "-"
            cur_mark = " 👈 **当前**" if cur_conv_id and cid == cur_conv_id else ""
            lines.append(
                f"- `{short_id}` **{tag}** {label}{cur_mark}\n"
                f"  <font color='grey'>{item['time_str']} | `{ws_name}` | {item['step_count']} 步</font>"
            )
        filter_label = {"all": "全部", "cli": "仅 CLI", "desktop": "仅桌面版"}[source_filter]
        body = (
            f"共找到 `{len(sessions_list)}` 个会话（筛选：{filter_label}，显示前 `{len(shown)}` 条）：\n\n"
            + "\n".join(lines)
            + "\n\n> 用法：`/show <短ID>` 查看 | `/resume <短ID>` 续聊 CLI | `/import <短ID>` 接力 | `/export <短ID>` 导出"
        )
        self._ctx.reply_card(message_id, "最近会话列表（只读聚合）", body, template="blue")

    def _cmd_show(self, chat_id: str, message_id: str, arg: str) -> None:
        toks = arg.split()
        if not toks:
            self._ctx.reply_card(
                message_id,
                "用法提示",
                "请提供会话短 ID 或完整 ID，例如：`/show 72308fd5` 或 `/show 72308fd5 10`",
                template="orange",
            )
            return
        ref = toks[0]
        max_turns = 6
        if len(toks) >= 2 and toks[1].isdigit():
            max_turns = max(1, min(16, int(toks[1])))
        target_session, err = self.resolve_session_by_ref(ref)
        if err or target_session is None:
            self._ctx.reply_card(message_id, "无法查看会话", err or "未找到对应会话。", template="orange")
            return
        turns = self.read_transcript_turns(target_session, max_turns=max_turns)
        if not turns:
            self._ctx.reply_card(
                message_id,
                "未读取到消息记录",
                f"会话 `{target_session['conversation_id'][:8]}` 未找到可读的用户/助手消息。",
                template="orange",
            )
            return
        tag = "[CLI]" if target_session["source"] == "cli" else "[桌面]"
        title_text = target_session["title"] or target_session["preview"] or "（无标题）"
        blocks: list[str] = []
        for turn in turns:
            role_label = "🧑 用户" if turn["role"] == "user" else "🤖 助手"
            content = turn["text"]
            if len(content) > MAX_SHOW_TURN_CHARS:
                content = content[:MAX_SHOW_TURN_CHARS] + "\n...（已截断）"
            blocks.append(f"**{role_label}**\n{content}")
        body = (
            f"- **会话**：`{target_session['conversation_id'][:8]}` **{tag}** {title_text[:60]}\n"
            f"- **目录**：`{target_session['workspace_path'] or '-'}`\n"
            f"- **显示**：最近 `{len(turns)}` 条消息\n\n---\n\n"
            + "\n\n---\n\n".join(blocks)
        )
        self._ctx.reply_card(message_id, "会话消息预览（只读）", body, template="indigo")

    def _cmd_resume(self, chat_id: str, message_id: str, arg: str) -> None:
        if not arg:
            self._ctx.reply_card(
                message_id,
                "用法提示",
                "请提供要续聊的 CLI 会话短 ID，例如：`/resume 72308fd5`",
                template="orange",
            )
            return
        ref = arg.split()[0]
        target_session, err = self.resolve_session_by_ref(ref)
        if err or target_session is None:
            self._ctx.reply_card(message_id, "无法续聊会话", err or "未找到对应会话。", template="orange")
            return
        cid = target_session["conversation_id"]
        short_id = cid[:8]
        if target_session["source"] != "cli":
            self._ctx.reply_card(
                message_id,
                "桌面版会话不支持直接续聊",
                f"会话 `{short_id}` 属于 **[桌面]**（仅只读索引），CLI 无法直接 `resume`。\n\n"
                f"请改用接力命令：\n- `/import {short_id}`\n- 或 `/import {short_id} 请接着分析...`",
                template="orange",
            )
            return
        updates: dict[str, Any] = {"conversation_id": cid}
        ws_note = ""
        ws_path = target_session["workspace_path"]
        if ws_path and Path(ws_path).is_dir():
            updates["work_dir"] = ws_path
            ws_note = f"\n- **工作目录**：已同步切换为 `{ws_path}`"
        elif ws_path:
            ws_note = f"\n- **工作目录**：原路径不存在（`{ws_path}`），保持当前目录"
        self._ctx.update_session(chat_id, **updates)
        label = (target_session["title"] or target_session["preview"] or "（无标题）")[:60]
        self._ctx.reply_card(
            message_id,
            "已切换续聊会话",
            f"- **会话**：`{short_id}` **[CLI]** {label}{ws_note}\n\n"
            "下一条消息将直接在该 CLI 会话中继续对话。",
            template="green",
        )

    def _cmd_import(self, chat_id: str, message_id: str, arg: str) -> None:
        if not arg:
            self._ctx.reply_card(
                message_id,
                "用法提示",
                "请提供要接力的会话短 ID（可选附加指令），例如：\n"
                "- `/import 018ef392`\n"
                "- `/import 018ef392 请总结当前进展并继续处理`",
                template="orange",
            )
            return
        imp_parts = arg.split(maxsplit=1)
        ref = imp_parts[0]
        extra_instruction = imp_parts[1].strip() if len(imp_parts) > 1 else ""
        target_session, err = self.resolve_session_by_ref(ref)
        if err or target_session is None:
            self._ctx.reply_card(message_id, "无法接力会话", err or "未找到对应会话。", template="orange")
            return
        turns = self.read_transcript_turns(target_session, max_turns=10)
        if not turns:
            self._ctx.reply_card(
                message_id,
                "未读取到可导入上下文",
                f"会话 `{target_session['conversation_id'][:8]}` 中没有可导入的用户/助手消息。",
                template="orange",
            )
            return
        updates: dict[str, Any] = {"conversation_id": ""}
        ws_path = target_session["workspace_path"]
        if ws_path and Path(ws_path).is_dir():
            updates["work_dir"] = ws_path
        self._ctx.update_session(chat_id, **updates)

        tag = "[CLI]" if target_session["source"] == "cli" else "[桌面]"
        short_id = target_session["conversation_id"][:8]
        label = (target_session["title"] or target_session["preview"] or "（无标题）").replace("\n", " ").strip()
        transcript_lines: list[str] = []
        for idx, turn in enumerate(turns, start=1):
            role_name = "用户" if turn["role"] == "user" else "助手"
            content = turn["text"]
            if len(content) > MAX_IMPORT_TURN_CHARS:
                content = content[:MAX_IMPORT_TURN_CHARS] + "\n...（该条消息已截断）"
            transcript_lines.append(f"[{idx}] {role_name}：\n{content}")
        tail_prompt = (
            f"用户附加指令：\n{extra_instruction}"
            if extra_instruction
            else "请先简要回顾上述上下文、确认已掌握当前进度和待办，并等待我的下一步指令。"
        )
        relay_prompt = (
            f"下面是来自本地历史会话（{tag} `{short_id}`：{label}）的最近 {len(turns)} 条对话上下文，请在当前新 CLI 会话中无缝接力：\n\n"
            + "\n\n".join(transcript_lines)
            + f"\n\n---\n\n{tail_prompt}"
        )
        self._ctx.run_prompt_and_reply(
            chat_id,
            message_id,
            relay_prompt,
            placeholder_title="正在接力历史会话...",
            placeholder_body=f"已从 {tag} `{short_id}` 读取最近 `{len(turns)}` 条消息，正在启动新 CLI 会话接力，请稍候。",
            reply_title_ok=f"会话接力回复（来源 `{short_id}`）",
        )

    def _cmd_export(self, chat_id: str, message_id: str, arg: str) -> None:
        toks = arg.split()
        if not toks:
            self._ctx.reply_card(
                message_id,
                "用法提示",
                "请提供要导出的会话短 ID，例如：\n- `/export 018ef392`\n- `/export 018ef392 full`\n- `/export 018ef392 20`",
                template="orange",
            )
            return
        ref = toks[0]
        max_turns = 30
        if len(toks) >= 2:
            if toks[1].lower() == "full":
                max_turns = 0
            elif toks[1].isdigit():
                max_turns = max(1, min(200, int(toks[1])))

        target_session, err = self.resolve_session_by_ref(ref)
        if err or target_session is None:
            self._ctx.reply_card(message_id, "无法导出会话", err or "未找到对应会话。", template="orange")
            return

        turns = self.read_transcript_turns(target_session, max_turns=max_turns)
        if not turns:
            self._ctx.reply_card(
                message_id,
                "未读取到可导出消息",
                f"会话 `{target_session['conversation_id'][:8]}` 中没有可导出的用户/助手消息。",
                template="orange",
            )
            return

        short_id = target_session["conversation_id"][:8]
        tag = "CLI" if target_session["source"] == "cli" else "Desktop"
        title = (target_session["title"] or target_session["preview"] or short_id).replace("\n", " ").strip()
        lines = [
            f"# {title}",
            "",
            f"- **会话 ID**：`{target_session['conversation_id']}`",
            f"- **来源**：`{tag}`",
            f"- **工作目录**：`{target_session['workspace_path'] or '-'}`",
            f"- **消息条数**：`{len(turns)}`",
            f"- **导出时间**：`{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`",
            "",
            "---",
            "",
        ]
        for idx, turn in enumerate(turns, start=1):
            role = "用户" if turn["role"] == "user" else "助手"
            ts_str = f" ({turn['created_at'][:19]})" if turn.get("created_at") else ""
            lines.append(f"## {idx}. {role}{ts_str}\n")
            lines.append(turn["text"])
            lines.append("")

        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", short_id) or "session"
        filename = f"session-{tag.lower()}-{safe_id}.md"
        tmp_path = Path(tempfile.gettempdir()) / filename
        try:
            tmp_path.write_text("\n".join(lines), encoding="utf-8")
            sent = self._ctx.send_file_to_chat(chat_id, tmp_path, filename)
            if sent:
                self._ctx.reply_card(
                    message_id,
                    "会话导出成功",
                    f"已将 `{short_id}`（`{len(turns)}` 条消息）导出为 `{filename}` 并发送至当前会话。",
                    template="green",
                )
            else:
                self._ctx.reply_card(
                    message_id,
                    "会话导出发送失败",
                    "生成 Markdown 成功，但上传飞书文件失败（请检查应用是否有 `im:resource` 文件上传权限）。",
                    template="red",
                )
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass

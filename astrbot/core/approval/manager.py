"""Approval gate for sensitive computer-use tools.

Flow:
1. A gated tool call reaches ``FunctionToolExecutor.execute``.
2. Whitelisted senders (or callers with a recent grant) pass immediately.
3. Otherwise the framework privately asks the administrator and waits.
4. The administrator replies ``yes`` / ``no`` (``yes 3`` when several are
   pending); the reply is consumed by ``try_handle_reply`` before the LLM.

Uploading a host file that is not an attachment of the current message always
needs a fresh approval unless the caller is the administrator.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrbot.core import logger
from astrbot.core.message.components import (
    File,
    Image,
    Record,
    Reply,
    Video,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.message_type import MessageType
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

CONFIG_FILENAME = "code_approval.json"

GATED_TOOLS: frozenset[str] = frozenset(
    {
        "astrbot_execute_shell",
        "astrbot_shell_session",
        "astrbot_execute_python",
        "astrbot_execute_ipython",
        "astrbot_file_write_tool",
        "astrbot_file_edit_tool",
        "astrbot_upload_file",
        "astrbot_download_file",
        "astrbot_execute_browser",
        "astrbot_execute_browser_batch",
        "astrbot_run_browser_skill",
        "astrbot_cua_screenshot",
        "astrbot_cua_mouse_click",
        "astrbot_cua_keyboard_type",
    }
)
UPLOAD_TOOL = "astrbot_upload_file"
PREVIEW_LIMIT = 300

_REPLY_PATTERN = re.compile(r"^\s*(yes|no)(?:\s*#?\s*(\d+))?\s*$", re.IGNORECASE)


@dataclass
class ApprovalConfig:
    """Settings loaded from ``data/code_approval.json``.

    Attributes:
        enabled: Whether the gate is active. When disabled, the original
            admin-only checks apply unchanged.
        admin_id: Sender ID that receives and answers approval requests.
        whitelist: Sender IDs that run gated tools without approval.
        timeout: Seconds to wait for the administrator before denying.
        grant_ttl: Seconds an approval stays valid for the same sender and
            conversation.
    """

    enabled: bool = False
    admin_id: str = ""
    whitelist: list[str] = field(default_factory=list)
    timeout: int = 60
    grant_ttl: int = 600

    @classmethod
    def load(cls, path: Path | None = None) -> ApprovalConfig:
        """Read the config file, falling back to a disabled gate.

        Args:
            path: Optional explicit config path (used by tests).

        Returns:
            Parsed configuration.
        """
        path = path or Path(get_astrbot_data_path()) / CONFIG_FILENAME
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[Approval] Failed to read {path}: {exc}")
            return cls()
        if not isinstance(raw, dict):
            return cls()
        return cls(
            enabled=bool(raw.get("enabled", False)),
            admin_id=str(raw.get("admin_id", "") or ""),
            whitelist=[str(x) for x in raw.get("whitelist", []) or []],
            timeout=max(1, int(raw.get("timeout", 60))),
            grant_ttl=max(0, int(raw.get("grant_ttl", 600))),
        )


@dataclass
class PendingApproval:
    request_id: int
    platform_id: str
    sender_id: str
    umo: str
    tool_name: str
    future: asyncio.Future[bool]
    created_at: float = field(default_factory=time.time)


def _preview(text: Any, limit: int = PREVIEW_LIMIT) -> str:
    text = str(text)
    return text if len(text) <= limit else text[:limit] + f"…(共 {len(text)} 字)"


def describe_tool_call(tool_name: str, tool_args: dict[str, Any]) -> str:
    """Summarize a tool call for the administrator.

    Args:
        tool_name: Tool being called.
        tool_args: Arguments supplied by the model.

    Returns:
        Short human readable description.
    """
    if "command" in tool_args:
        return f"Shell 命令：\n{_preview(tool_args['command'])}"
    if "code" in tool_args:
        return f"Python 代码：\n{_preview(tool_args['code'])}"
    if tool_name == UPLOAD_TOOL:
        return f"复制服务器文件进沙箱：{tool_args.get('local_path', '')}"
    if tool_name == "astrbot_download_file":
        return f"从沙箱取回文件：{tool_args.get('remote_path', '')}"
    if "path" in tool_args:
        extra = tool_args.get("content", tool_args.get("new", ""))
        return f"写入文件：{tool_args['path']}\n{_preview(extra)}"
    return _preview(json.dumps(tool_args, ensure_ascii=False))


def collect_attachment_paths(event: AstrMessageEvent) -> set[str]:
    """Return real paths of media attached to the current or quoted message.

    Args:
        event: Message event that triggered the agent.

    Returns:
        Resolved absolute paths.
    """
    paths: set[str] = set()
    try:
        components = list(event.get_messages())
    except Exception:  # noqa: BLE001
        return paths
    for comp in list(components):
        if isinstance(comp, Reply) and comp.chain:
            components.extend(comp.chain)
    for comp in components:
        if not isinstance(comp, (File, Image, Record, Video)):
            continue
        raw = getattr(comp, "file_", None) or getattr(comp, "file", None)
        if not raw or not isinstance(raw, str):
            continue
        if raw.startswith("file://"):
            raw = raw[len("file://") :]
        if raw.startswith(("http://", "https://", "base64://")):
            continue
        paths.add(os.path.realpath(raw))
    return paths


class ApprovalManager:
    """Coordinates approval requests and administrator replies."""

    def __init__(self, config_path: Path | None = None) -> None:
        self._config_path = config_path
        self._pending: dict[int, PendingApproval] = {}
        self._grants: dict[tuple[str, str], float] = {}
        self._ids = itertools.count(1)

    # ------------------------------------------------------------------ config
    def config(self) -> ApprovalConfig:
        return ApprovalConfig.load(self._config_path)

    # ------------------------------------------------------------------ checks
    def is_gated(self, tool_name: str) -> bool:
        return tool_name in GATED_TOOLS

    def _has_grant(self, sender_id: str, umo: str) -> bool:
        expiry = self._grants.get((sender_id, umo))
        if expiry is None:
            return False
        if expiry < time.time():
            self._grants.pop((sender_id, umo), None)
            return False
        return True

    def _requires_fresh_upload_approval(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        event: AstrMessageEvent,
    ) -> bool:
        if tool_name != UPLOAD_TOOL:
            return False
        local_path = tool_args.get("local_path")
        if not isinstance(local_path, str) or not local_path:
            return True
        return os.path.realpath(local_path) not in collect_attachment_paths(event)

    async def check(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        event: AstrMessageEvent | None,
        plugin_context: Any,
    ) -> tuple[bool, str | None]:
        """Decide whether a tool call may run.

        Args:
            tool_name: Tool being called.
            tool_args: Arguments supplied by the model.
            event: Message event that triggered the agent.
            plugin_context: Star ``Context`` used to message the administrator.

        Returns:
            ``(granted, error)``. ``granted`` is True when the gate explicitly
            allowed the call (legacy admin checks should then be skipped).
            ``error`` is a tool result explaining a denial, or None.
        """
        if not self.is_gated(tool_name) or event is None:
            return False, None
        cfg = self.config()
        if not cfg.enabled or not cfg.admin_id:
            return False, None

        sender_id = str(event.get_sender_id())
        umo = event.unified_msg_origin
        if sender_id == cfg.admin_id:
            return True, None

        fresh_upload = self._requires_fresh_upload_approval(tool_name, tool_args, event)
        if not fresh_upload:
            if sender_id in cfg.whitelist or self._has_grant(sender_id, umo):
                return True, None

        approved = await self._request(
            cfg, tool_name, tool_args, event, plugin_context, fresh_upload
        )
        if approved:
            if not fresh_upload and cfg.grant_ttl > 0:
                self._grants[(sender_id, umo)] = time.time() + cfg.grant_ttl
            return True, None
        return False, (
            "error: Permission denied. The administrator did not approve this "
            f"`{tool_name}` call (rejected or timed out). Do not retry the same "
            "operation; tell the user it was not approved."
        )

    async def _request(
        self,
        cfg: ApprovalConfig,
        tool_name: str,
        tool_args: dict[str, Any],
        event: AstrMessageEvent,
        plugin_context: Any,
        fresh_upload: bool,
    ) -> bool:
        request_id = next(self._ids)
        loop = asyncio.get_running_loop()
        pending = PendingApproval(
            request_id=request_id,
            platform_id=event.get_platform_id(),
            sender_id=str(event.get_sender_id()),
            umo=event.unified_msg_origin,
            tool_name=tool_name,
            future=loop.create_future(),
        )
        self._pending[request_id] = pending

        group_id = event.get_group_id()
        where = f"群 {group_id}" if group_id else "私聊"
        sender_name = event.get_sender_name() or ""
        scope = (
            "（仅本次，非附件文件）"
            if fresh_upload
            else f"（通过后 {cfg.grant_ttl // 60} 分钟内该用户在此会话免审）"
        )
        admin_text = (
            f"【审批 #{request_id}】{where} 中的 {sender_name}({pending.sender_id}) "
            f"请求调用 {tool_name}{scope}\n"
            f"{describe_tool_call(tool_name, tool_args)}\n"
            f"{cfg.timeout} 秒内回复 yes 放行 / no 拒绝"
            f"（多条待审时回复 yes {request_id}）"
        )
        admin_umo = (
            f"{pending.platform_id}:{MessageType.FRIEND_MESSAGE.value}:{cfg.admin_id}"
        )
        try:
            await plugin_context.send_message(
                admin_umo, MessageChain().message(admin_text)
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[Approval] Failed to notify administrator: {exc}")
            self._pending.pop(request_id, None)
            return False

        try:
            await event.send(
                MessageChain().message(
                    f"该操作需要管理员审批（#{request_id}），请稍候…"
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Approval] Failed to notify requester: {exc}")

        logger.info(
            f"[Approval] #{request_id} waiting: {pending.sender_id} -> {tool_name}"
        )
        try:
            approved = await asyncio.wait_for(
                asyncio.shield(pending.future), timeout=cfg.timeout
            )
        except TimeoutError:
            approved = False
            try:
                await plugin_context.send_message(
                    admin_umo,
                    MessageChain().message(f"【审批 #{request_id}】已超时，自动拒绝"),
                )
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._pending.pop(request_id, None)
        logger.info(f"[Approval] #{request_id} result: {approved}")
        return approved

    # ------------------------------------------------------------------ replies
    async def try_handle_reply(self, event: AstrMessageEvent) -> bool:
        """Consume an administrator's yes/no reply.

        Args:
            event: Incoming message event.

        Returns:
            True when the message was an approval reply and must not reach
            plugins or the LLM.
        """
        if not self._pending:
            return False
        if event.get_message_type() != MessageType.FRIEND_MESSAGE:
            return False
        cfg = self.config()
        if not cfg.enabled or str(event.get_sender_id()) != cfg.admin_id:
            return False
        match = _REPLY_PATTERN.match(event.get_message_str() or "")
        if not match:
            return False

        decision = match.group(1).lower() == "yes"
        raw_id = match.group(2)
        candidates = [
            p
            for p in self._pending.values()
            if p.platform_id == event.get_platform_id()
        ]
        if raw_id is not None:
            target = self._pending.get(int(raw_id))
            reply = (
                None
                if target is None or target.platform_id != event.get_platform_id()
                else target
            )
            if reply is None:
                await self._reply(event, f"没有待处理的审批 #{raw_id}")
                return True
        elif len(candidates) == 1:
            reply = candidates[0]
        elif not candidates:
            return False
        else:
            ids = "、".join(f"#{p.request_id}" for p in candidates)
            await self._reply(
                event, f"有多条待审批（{ids}），请回复 yes 编号 或 no 编号"
            )
            return True

        if not reply.future.done():
            reply.future.set_result(decision)
        await self._reply(
            event, f"审批 #{reply.request_id} 已{'放行' if decision else '拒绝'}"
        )
        return True

    @staticmethod
    async def _reply(event: AstrMessageEvent, text: str) -> None:
        try:
            await event.send(MessageChain().message(text))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[Approval] Failed to reply to administrator: {exc}")


approval_manager = ApprovalManager()

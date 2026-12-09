"""Tests for the code execution approval gate."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.approval.manager import ApprovalManager
from astrbot.core.approval.state import APPROVAL_GRANTED
from astrbot.core.message.components import File, Plain
from astrbot.core.platform.message_type import MessageType

ADMIN = "1361371152"
FRIEND = "1733064202"
STRANGER = "999"


class FakeEvent:
    def __init__(
        self,
        sender: str,
        text: str = "",
        msg_type: MessageType = MessageType.GROUP_MESSAGE,
        group: str = "42",
        components=None,
        platform: str = "napcat",
    ) -> None:
        self._sender = sender
        self._text = text
        self._type = msg_type
        self._group = group if msg_type == MessageType.GROUP_MESSAGE else ""
        self._components = components or [Plain(text)]
        self._platform = platform
        self.sent: list[str] = []
        self.unified_msg_origin = (
            f"{platform}:{msg_type.value}:{self._group or sender}"
        )

    def get_sender_id(self):
        return self._sender

    def get_sender_name(self):
        return "nick"

    def get_group_id(self):
        return self._group

    def get_platform_id(self):
        return self._platform

    def get_message_type(self):
        return self._type

    def get_message_str(self):
        return self._text

    def get_messages(self):
        return self._components

    async def send(self, chain):
        self.sent.append(chain.get_plain_text())


@pytest.fixture
def manager(tmp_path):
    def make(**overrides):
        cfg = {
            "enabled": True,
            "admin_id": ADMIN,
            "whitelist": [ADMIN, FRIEND],
            "timeout": 2,
            "grant_ttl": 600,
        }
        cfg.update(overrides)
        path = tmp_path / "code_approval.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return ApprovalManager(config_path=path)

    return make


def ctx():
    return SimpleNamespace(send_message=AsyncMock())


@pytest.mark.asyncio
async def test_ungated_tool_skips_gate(manager):
    m = manager()
    assert await m.check("astrbot_file_read_tool", {}, FakeEvent(STRANGER), ctx()) == (
        False,
        None,
    )


@pytest.mark.asyncio
async def test_disabled_gate_keeps_legacy_behavior(manager):
    m = manager(enabled=False)
    granted, err = await m.check(
        "astrbot_execute_python", {"code": "1"}, FakeEvent(STRANGER), ctx()
    )
    assert (granted, err) == (False, None)


@pytest.mark.asyncio
async def test_whitelist_passes(manager):
    m = manager()
    c = ctx()
    granted, err = await m.check(
        "astrbot_execute_ipython", {"code": "1"}, FakeEvent(FRIEND), c
    )
    assert granted and err is None
    c.send_message.assert_not_called()


async def _approve_later(m, text, delay=0.05):
    await asyncio.sleep(delay)
    reply = FakeEvent(ADMIN, text, msg_type=MessageType.FRIEND_MESSAGE)
    handled = await m.try_handle_reply(reply)
    return handled, reply


@pytest.mark.asyncio
async def test_stranger_approved_then_grant_reused(manager):
    m = manager()
    c = ctx()
    ev = FakeEvent(STRANGER)
    check = asyncio.create_task(
        m.check("astrbot_execute_shell", {"command": "ls"}, ev, c)
    )
    handled, reply = await _approve_later(m, "yes")
    assert handled
    assert await check == (True, None)
    admin_umo, chain = c.send_message.call_args.args
    assert admin_umo == f"napcat:FriendMessage:{ADMIN}"
    assert "ls" in chain.get_plain_text()
    assert any("审批" in s for s in ev.sent)
    assert "放行" in reply.sent[-1]

    # Grant reused within TTL, no new request.
    c.send_message.reset_mock()
    assert await m.check("astrbot_execute_shell", {"command": "pwd"}, ev, c) == (
        True,
        None,
    )
    c.send_message.assert_not_called()


@pytest.mark.asyncio
async def test_stranger_rejected(manager):
    m = manager()
    check = asyncio.create_task(
        m.check("astrbot_execute_python", {"code": "x"}, FakeEvent(STRANGER), ctx())
    )
    await _approve_later(m, "NO")
    granted, err = await check
    assert not granted and "not approve" in err


@pytest.mark.asyncio
async def test_timeout_denies(manager):
    m = manager(timeout=1)
    granted, err = await m.check(
        "astrbot_execute_python", {"code": "x"}, FakeEvent(STRANGER), ctx()
    )
    assert not granted and err


@pytest.mark.asyncio
async def test_multiple_pending_need_id(manager):
    m = manager()
    a = asyncio.create_task(
        m.check("astrbot_execute_python", {"code": "a"}, FakeEvent(STRANGER), ctx())
    )
    b = asyncio.create_task(
        m.check(
            "astrbot_execute_python",
            {"code": "b"},
            FakeEvent("888", group="43"),
            ctx(),
        )
    )
    await asyncio.sleep(0.05)
    handled, reply = await _approve_later(m, "yes", delay=0)
    assert handled and "多条" in reply.sent[-1]
    await _approve_later(m, "yes 2", delay=0)
    await _approve_later(m, "no #1", delay=0)
    assert (await a)[0] is False
    assert (await b)[0] is True


@pytest.mark.asyncio
async def test_non_attachment_upload_needs_fresh_approval_even_for_whitelist(
    manager, tmp_path
):
    m = manager()
    secret = tmp_path / "cmd_config.json"
    secret.write_text("{}")
    c = ctx()
    check = asyncio.create_task(
        m.check(
            "astrbot_upload_file", {"local_path": str(secret)}, FakeEvent(FRIEND), c
        )
    )
    await _approve_later(m, "yes")
    assert await check == (True, None)
    assert "非附件" in c.send_message.call_args.args[1].get_plain_text()
    # Fresh approvals never create a reusable grant.
    assert not m._grants


@pytest.mark.asyncio
async def test_attachment_upload_follows_normal_rules(manager, tmp_path):
    m = manager()
    data = tmp_path / "sales.csv"
    data.write_text("a,b")
    ev = FakeEvent(FRIEND, components=[File(name="sales.csv", file=str(data))])
    assert await m.check("astrbot_upload_file", {"local_path": str(data)}, ev, ctx()) == (
        True,
        None,
    )


@pytest.mark.asyncio
async def test_admin_always_passes_even_for_arbitrary_upload(manager):
    m = manager(whitelist=[])
    assert await m.check(
        "astrbot_upload_file",
        {"local_path": "/etc/passwd"},
        FakeEvent(ADMIN, msg_type=MessageType.FRIEND_MESSAGE),
        ctx(),
    ) == (True, None)


@pytest.mark.asyncio
async def test_reply_ignored_when_nothing_pending_or_not_admin(manager):
    m = manager()
    assert not await m.try_handle_reply(
        FakeEvent(ADMIN, "yes", msg_type=MessageType.FRIEND_MESSAGE)
    )
    task = asyncio.create_task(
        m.check("astrbot_execute_python", {"code": "x"}, FakeEvent(STRANGER), ctx())
    )
    await asyncio.sleep(0.05)
    # Non-admin "yes" and admin "yes" in a group are not approvals.
    assert not await m.try_handle_reply(
        FakeEvent(STRANGER, "yes", msg_type=MessageType.FRIEND_MESSAGE)
    )
    assert not await m.try_handle_reply(FakeEvent(ADMIN, "yes"))
    assert not await m.try_handle_reply(
        FakeEvent(ADMIN, "yes please", msg_type=MessageType.FRIEND_MESSAGE)
    )
    await _approve_later(m, "no", delay=0)
    await task


@pytest.mark.asyncio
async def test_notify_failure_denies(manager):
    m = manager()
    c = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("down")))
    granted, err = await m.check(
        "astrbot_execute_python", {"code": "x"}, FakeEvent(STRANGER), c
    )
    assert not granted and err and not m._pending


def test_approval_flag_bypasses_admin_check():
    from astrbot.core.astr_agent_runtime.tools.computer_tools.util import (
        check_admin_permission,
    )

    config = {"provider_settings": {"computer_use_require_admin": True}}
    event = SimpleNamespace(
        unified_msg_origin="napcat:GroupMessage:1",
        role="member",
        get_sender_id=lambda: STRANGER,
    )
    wrapper = SimpleNamespace(
        context=SimpleNamespace(
            context=SimpleNamespace(get_config=lambda umo=None: config),
            event=event,
        )
    )
    assert check_admin_permission(wrapper, "X") is not None
    token = APPROVAL_GRANTED.set(True)
    try:
        assert check_admin_permission(wrapper, "X") is None
    finally:
        APPROVAL_GRANTED.reset(token)


def test_sandbox_runtime_execution_honors_approval():
    """Sandbox mode delegates execution checks to check_admin_permission."""
    from astrbot.core.astr_agent_runtime.tools.computer_tools.util import (
        check_local_execution_permission,
    )

    config = {
        "provider_settings": {
            "computer_use_runtime": "sandbox",
            "computer_use_require_admin": True,
        }
    }
    event = SimpleNamespace(
        unified_msg_origin="napcat:GroupMessage:1",
        role="member",
        get_sender_id=lambda: STRANGER,
    )
    wrapper = SimpleNamespace(
        context=SimpleNamespace(
            context=SimpleNamespace(get_config=lambda umo=None: config),
            event=event,
        )
    )
    policy, err = check_local_execution_permission(wrapper, "Running Python")
    assert policy is None and err is not None
    token = APPROVAL_GRANTED.set(True)
    try:
        policy, err = check_local_execution_permission(wrapper, "Running Python")
        assert policy is None and err is None
    finally:
        APPROVAL_GRANTED.reset(token)


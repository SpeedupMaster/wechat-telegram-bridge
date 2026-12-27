"""Tests for WeChat incoming/outgoing calls, WebApp Mini App, and call media WebSocket."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx
from telethon import errors, types

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.wechat import WeChatClient
from tests.fakes import (
    ACC,
    FakeBot,
    FakeDaemon,
    FakeUser,
    _CallbackEvent,
    _FakeCallsSocket,
    _button_texts,
    _init_data,
    tg_event,
)


class CallBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(WeChatConfig(token="secret-token"), TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
                     BridgeConfig(), Path(self.tmp.name) / "config.toml")
        self.daemon = FakeDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b._create_interval_seconds = 0.0
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(transport=httpx.MockTransport(self.daemon.handler),
                                           headers={"Authorization": "Bearer secret-token"})
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b._create_interval_seconds = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.b.tg_ready.set()
        self.b.owner_id = 999
        await self.b.wx.resolve_account()

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_pending_offered_and_one_click_reject_from_pending(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        sock = _FakeCallsSocket()
        self.b._calls_sock = sock

        async def handle_cmd(cmd: dict):
            if cmd["type"] == "call.ready" and cmd.get("ready"):
                # Daemon transitions pending offer to offered asynchronously after scoped call.ready
                async def push_offered():
                    await asyncio.sleep(0.01)
                    await self.b.handle_call_event({
                        "type": "call.offered",
                        "offer": {
                            "callId": "call-1",
                            "revision": 3,
                            "kind": "direct",
                            "callType": "video",
                            "callerId": "wxid_alice",
                        },
                    })
                    await self.b.handle_call_event({"type": "call.pending", "offer": None})
                asyncio.create_task(push_offered())
                return {"type": "command.result", "requestId": "req-ready", "status": "accepted"}
            return {"type": "command.result", "requestId": "req-cmd", "status": "accepted"}

        sock.on_command = handle_cmd

        await self.b.handle_call_event({
            "type": "hello",
            "protocolVersion": 3,
            "clientId": "c1",
            "conferenceInvitations": [],
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
            "currentPendingOffer": {
                "callId": "call-1",
                "revision": 1,
                "kind": "direct",
                "callType": "video",
                "callerId": "wxid_alice",
                "phase": "waiting_for_ready",
            },
        })

        call_msg = self.b.bot.sent[-1]
        self.assertIn("微信视频来电", call_msg.text)
        self.assertIn("Alice", call_msg.text)
        self.assertIn("响铃中", call_msg.text)
        buttons = call_msg.kwargs["buttons"]
        self.assertEqual(len(buttons), 1)
        btn = buttons[0][0]
        cb_data = btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data
        self.assertTrue(cb_data.startswith(b"callrej:"))

        # Unauthorized click is rejected cleanly
        unauth = _CallbackEvent(111, cb_data)
        await self.b.on_bot_callback(unauth)
        self.assertEqual(unauth.answers, [("只有桥接账号本人可以操作", True)])
        self.assertEqual(sock.commands, [])

        # Authorized click sends scoped call.ready -> call.reject(revision=3) -> call.ready(false)
        auth = _CallbackEvent(999, cb_data)
        await self.b.on_bot_callback(auth)
        self.assertEqual([c["type"] for c in sock.commands], ["call.ready", "call.reject", "call.ready"])
        self.assertEqual(sock.commands[0]["scope"], {"kind": "offer", "callId": "call-1", "expectedRevision": 1})
        self.assertEqual(sock.commands[1]["callId"], "call-1")
        self.assertEqual(sock.commands[1]["expectedRevision"], 3)
        self.assertFalse(sock.commands[2]["ready"])

        self.assertIn("已在 Telegram 拒接", call_msg.text)
        self.assertIsNone(call_msg.kwargs["buttons"])

        # Subsequent ended state keeps the rejected status rather than overwriting with missed
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-1", "revision": 5, "kind": "direct", "callType": "voice",
                     "direction": "incoming", "state": "ended", "ownedByThisClient": False},
        })
        self.assertIn("已在 Telegram 拒接", call_msg.text)

    async def test_call_command_needs_voip_account(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -700, "Alice")
        self.b.wx_ready = True
        self.assertFalse(self.b.voip_ready)
        await self.b.on_tg_message(tg_event(-700, 10, "/call"))
        self.assertIn("/voip", self.b.bot.sent[-1].text)

    async def test_call_lifecycle_updates_and_pending_cancelled(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        sock = _FakeCallsSocket()
        self.b._calls_sock = sock

        # 1) Pending call cancelled before ready/offered
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "c-cancel", "revision": 1, "kind": "direct", "callType": "voice",
                      "callerId": "wxid_bob", "phase": "waiting_for_ready"},
        })
        msg1 = self.b.bot.sent[-1]
        self.assertIn("微信语音来电", msg1.text)
        self.assertIsNotNone(msg1.kwargs["buttons"])
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.assertIn("已取消", msg1.text)
        self.assertIsNone(msg1.kwargs["buttons"])

        # 2) Direct offered call answered elsewhere -> connected -> ended
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "c-ans", "revision": 3, "kind": "direct", "callType": "voice",
                      "callerId": "wxid_bob"},
        })
        msg2 = self.b.bot.sent[-1]
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "c-ans", "revision": 4, "kind": "direct", "callType": "voice",
                     "direction": "incoming", "state": "connected", "ownedByThisClient": False},
        })
        self.assertIn("通话中", msg2.text)
        self.assertIsNone(msg2.kwargs["buttons"])
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "c-ans", "revision": 5, "kind": "direct", "callType": "voice",
                     "direction": "incoming", "state": "ended", "ownedByThisClient": False},
        })
        self.assertIn("通话已结束", msg2.text)

    async def test_incoming_peer_status_left_names_who_ended_the_call(self):
        self.b._calls_sock = _FakeCallsSocket()

        async def offer_and_state(call_id: str, *states: str) -> object:
            await self.b.handle_call_event({"type": "call.offered", "offer": {
                "callId": call_id, "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_bob"}})
            msg = self.b.bot.sent[-1]
            for i, state in enumerate(states):
                await self.b.handle_call_event({"type": "call.state", "call": {
                    "callId": call_id, "revision": i + 2, "kind": "direct", "callType": "voice",
                    "direction": "incoming", "state": state, "ownedByThisClient": False}})
            return msg

        def left(call_id: str, pid: str = "wxid_bob") -> dict:
            return {"type": "call.peer_status", "callId": call_id, "participantId": pid,
                    "status": {"code": 4, "kind": "left"}}

        # The caller hangs up during the call
        msg = await offer_and_state("c-ps1", "connected")
        await self.b.handle_call_event(left("c-ps1"))
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-ps1", "revision": 9, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "ended", "ownedByThisClient": False}})
        self.assertIn("通话已结束（对方已挂断）", msg.text)

        # The caller gives up before anyone answers
        msg = await offer_and_state("c-ps2")
        await self.b.handle_call_event(left("c-ps2"))
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-ps2", "revision": 9, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "ended", "ownedByThisClient": False}})
        self.assertIn("来电已结束（对方已取消）", msg.text)

        # No peer status (older daemon) or only our own status: the generic text stays
        msg = await offer_and_state("c-ps3", "connected")
        self.b._self_wxid = "wxid_me"
        await self.b.handle_call_event(left("c-ps3", pid="wxid_me"))
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-ps3", "revision": 9, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "ended", "ownedByThisClient": False}})
        self.assertIn("状态：⚪ 通话已结束", msg.text)
        self.assertNotIn("对方已挂断", msg.text)

    async def test_call_card_names_by_remark_and_shows_connect_time(self):
        from bridge import tghtml
        # An older profile: the thread still reports the nickname, the contact record has the remark.
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_contact("wxid_bob", "Bob", remark="林示例", nickname="Bob")
        self.b._calls_sock = _FakeCallsSocket()

        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "c-rm", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_bob"},
        })
        msg = self.b.bot.sent[-1]
        self.assertIn("<blockquote>来电人：<b>林示例</b>\n状态：🔔 响铃中…</blockquote>", msg.text)
        self.assertIs(msg.kwargs["parse_mode"], tghtml.HTML)
        self.assertEqual(self.b._link_title("wxid_bob"), "林示例")  # the Telegram chat is named by the remark too

        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-rm", "revision": 2, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "connected", "ownedByThisClient": False}})
        self.assertIn('接通：<tg-time unix="', msg.text)
        text, entities = tghtml.HTML.parse(msg.text)
        dates = [e for e in entities if isinstance(e, types.MessageEntityFormattedDate)]
        self.assertEqual(len(dates), 1)
        self.assertTrue(dates[0].short_time)
        self.assertNotIn("<", text)

        self.b._active_calls["c-rm"]["connected_at"] -= 192
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-rm", "revision": 3, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "ended", "ownedByThisClient": False}})
        self.assertIn("状态：⚪ 通话已结束\n时长：<b>3:12</b>（<tg-time", msg.text)

    async def test_call_card_drops_date_entity_telegram_refuses(self):
        from bridge import tghtml
        self.daemon.add_thread("wxid_bob", "Bob")
        self.b._calls_sock = _FakeCallsSocket()
        edit = self.b.bot.edit_message

        async def picky_edit(chat, msg_id, text, **kw):
            if kw.get("parse_mode") is tghtml.HTML and "<tg-time" in text:
                raise errors.BadRequestError(None, "ENTITY_BOUNDS_INVALID")
            return await edit(chat, msg_id, text, **kw)

        self.b.bot.edit_message = picky_edit
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "c-old", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_bob"},
        })
        msg = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.state", "call": {
            "callId": "c-old", "revision": 2, "kind": "direct", "callType": "voice",
            "direction": "incoming", "state": "connected", "ownedByThisClient": False}})
        self.assertIn("接通：", msg.text)
        self.assertNotIn("<tg-time", msg.text)
        self.assertEqual(msg.kwargs["parse_mode"], "html")
        self.assertFalse(self.b._tg_time_ok)

    async def test_group_sender_named_by_remark_and_follows_changes(self):
        self.daemon.add_thread("room@chatroom", "Team", kind="group")
        self.daemon.group_members["room@chatroom"] = [
            {"id": "wxid_x", "username": "wxid_x", "displayName": "Xavier", "roomDisplayName": "X in group",
             "nickname": "Xavier", "mentionName": "X in group"},
        ]
        self.daemon.add_contact("wxid_x", "Xavier", remark="小夏", nickname="Xavier")
        self.daemon.add_message("gx1", "room@chatroom", "hi", sender="wxid_x")
        await self.b.handle_event({"cursor": "1", "kind": "message.committed", "data": {
            "messageId": "gx1", "threadId": "room@chatroom", "origin": "live", "direction": "incoming"}})
        self.assertIn("<b>小夏</b>", self.b.bot.sent[-1].text)

        self.daemon.contacts["wxid_x"]["remark"] = "夏老师"
        await self.b.handle_event({
            "cursor": "2", "kind": "contact.updated",
            "data": {"contactId": "wxid_x", "origin": "live", "source": "remote_sync"},
        })
        self.daemon.add_message("gx2", "room@chatroom", "again", sender="wxid_x")
        await self.b.handle_event({"cursor": "1", "kind": "message.committed", "data": {
            "messageId": "gx2", "threadId": "room@chatroom", "origin": "live", "direction": "incoming"}})
        self.assertIn("<b>夏老师</b>", self.b.bot.sent[-1].text)

    async def test_conference_invitation_notifies_and_clears(self):
        self.daemon.add_thread("123@chatroom", "Team", kind="group")
        await self.b.handle_call_event({
            "type": "conference.invitations",
            "invitations": [{"invitationId": "inv-1", "revision": 1, "groupId": "123@chatroom", "callerId": "wxid_a"}],
        })
        msg = self.b.bot.sent[-1]
        self.assertIn("微信群语音通话邀请", msg.text)
        self.assertIn("Alice in group", msg.text)
        self.assertIn("邀请中", msg.text)
        self.assertIsNone(msg.kwargs.get("buttons"))

        await self.b.handle_call_event({"type": "conference.invitations", "invitations": []})
        self.assertIn("已结束或已过期", msg.text)

    async def test_offered_direct_reject_and_expired_error_and_loop_unavailable(self):
        from bridge.wechat import WeChatError
        self.daemon.add_thread("wxid_alice", "Alice")
        sock = _FakeCallsSocket()
        self.b._calls_sock = sock

        # Direct offered reject with stale retry -> accepted
        sock.responses = [
            {"type": "command.result", "requestId": "r1", "status": "error", "code": "stale"},
            {"type": "command.result", "requestId": "r2", "status": "accepted"},
        ]
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-dir", "revision": 3, "kind": "direct", "callType": "voice",
                      "callerId": "wxid_alice"},
        })
        msg = self.b.bot.sent[-1]
        b1 = msg.kwargs["buttons"][0][0]
        cb = _CallbackEvent(999, b1.type.data if hasattr(b1, "type") and hasattr(b1.type, "data") else b1.data)
        await self.b.on_bot_callback(cb)
        self.assertEqual([c["type"] for c in sock.commands], ["call.reject", "call.reject"])
        self.assertIn("已在 Telegram 拒接", msg.text)
        self.assertIsNone(msg.kwargs["buttons"])

        # Offered call whose reject returns offer_expired clears button & marks ended
        sock.commands.clear()
        sock.responses = [{"type": "command.result", "requestId": "r3", "status": "error", "code": "offer_expired"}]
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-exp", "revision": 3, "kind": "direct", "callType": "voice",
                      "callerId": "wxid_alice"},
        })
        msg_exp = self.b.bot.sent[-1]
        b2 = msg_exp.kwargs["buttons"][0][0]
        cb_exp = _CallbackEvent(999, b2.type.data if hasattr(b2, "type") and hasattr(b2.type, "data") else b2.data)
        await self.b.on_bot_callback(cb_exp)
        self.assertIn("已结束或已过期", msg_exp.text)
        self.assertIsNone(msg_exp.kwargs["buttons"])

        # calls_loop handles 404 unsupported daemon gracefully without crashing
        async def fail_calls():
            raise WeChatError(404, "not_found", False)

        self.b.wx.calls_socket = fail_calls
        self.b._calls_retry_sleep = 60.0
        task = asyncio.create_task(self.b.calls_loop())
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_v44_call_record_silence_and_live_card_merging(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -600, "Alice")

        # 1) Standalone missed incoming call record -> forwarded with notification (silent=False)
        self.daemon.add_message(
            "cr_missed", "wxid_alice", "[Voice Call]", type_=50, server="7001",
            summary={"kind": "call", "media": "voice", "outcome": "canceled_by_peer", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "10", "kind": "message.committed",
            "data": {"messageId": "cr_missed", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        m_missed = self.b.bot.sent[-1]
        self.assertIn("语音通话", m_missed.text)
        self.assertIn("对方已取消", m_missed.text)
        self.assertFalse(m_missed.kwargs.get("silent"))

        # 2) Standalone already-handled incoming call record -> forwarded silently (silent=True)
        self.daemon.add_message(
            "cr_elsewhere", "wxid_alice", "[Video Call]", type_=50, server="7002",
            summary={"kind": "call", "media": "video", "outcome": "answered_elsewhere", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "11", "kind": "message.committed",
            "data": {"messageId": "cr_elsewhere", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        m_else = self.b.bot.sent[-1]
        self.assertIn("视频通话", m_else.text)
        self.assertIn("已在其他设备接听", m_else.text)
        self.assertTrue(m_else.kwargs.get("silent"))

        # 3) Live incoming call card cleared ambiguously -> merged & upgraded by type-50 record (no duplicate)
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-m1", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card1 = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.assertIn("来电已取消或已在其他设备处理", card1.text)

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_merge1", "wxid_alice", "[Voice Call]", type_=50, server="7003",
            summary={"kind": "call", "media": "voice", "outcome": "answered_elsewhere", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "12", "kind": "message.committed",
            "data": {"messageId": "cr_merge1", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("已在其他设备接听", card1.text)
        # Replaying the same committed event stays deduplicated via msgmap
        await self.b.handle_event({
            "cursor": "12", "kind": "message.committed",
            "data": {"messageId": "cr_merge1", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

        # 4) Call answered on phone later finishes with duration -> merged into card1 when elapsed matches duration;
        # a subsequent unassociated duration record is forwarded cleanly as a silent duration message
        self.b._active_calls["call-m1"]["terminal_at"] -= 125.0
        self.daemon.add_message(
            "cr_phone_dur", "wxid_alice", "[Voice Call]", type_=50, server="7004",
            summary={"kind": "call", "media": "voice", "outcome": "connected", "durationSeconds": 125},
        )
        await self.b.handle_event({
            "cursor": "13", "kind": "message.committed",
            "data": {"messageId": "cr_phone_dur", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("⚪ 已在其他设备接听 · 通话时长 2:05", card1.text)
        # Replaying the duration record stays deduplicated, and a second distinct record is not swallowed
        await self.b.handle_event({
            "cursor": "13", "kind": "message.committed",
            "data": {"messageId": "cr_phone_dur", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

        self.daemon.add_message(
            "cr_phone_dur_extra", "wxid_alice", "[Voice Call]", type_=50, server="7004b",
            summary={"kind": "call", "media": "voice", "outcome": "connected", "durationSeconds": 125},
        )
        await self.b.handle_event({
            "cursor": "13b", "kind": "message.committed",
            "data": {"messageId": "cr_phone_dur_extra", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        m_dur = self.b.bot.sent[-1]
        self.assertIn("通话时长 2:05", m_dur.text)
        self.assertTrue(m_dur.kwargs.get("silent"))

        # 5) Live incoming call explicitly rejected on Telegram -> merged without overwriting explicit TG status
        sock = _FakeCallsSocket()
        sock.responses = [{"type": "command.result", "requestId": "r1", "status": "accepted"}]
        self.b._calls_sock = sock
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-m2", "revision": 2, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card2 = self.b.bot.sent[-1]
        btn = card2.kwargs["buttons"][0][0]
        cb = _CallbackEvent(999, btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data)
        await self.b.on_bot_callback(cb)
        self.assertIn("已在 Telegram 拒接", card2.text)

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_merge2", "wxid_alice", "[Voice Call]", type_=50, server="7005", direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": "declined", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "14", "kind": "message.committed",
            "data": {"messageId": "cr_merge2", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("已在 Telegram 拒接", card2.text)

        # 6) Connected direct call on Telegram -> matching connected record absorbed without duplicate
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-m3", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-m3", "revision": 2, "kind": "direct", "callType": "voice", "state": "connected"},
        })
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-m3", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_merge3", "wxid_alice", "[Voice Call]", type_=50, server="7006",
            summary={"kind": "call", "media": "voice", "outcome": "connected", "durationSeconds": 42},
        )
        await self.b.handle_event({
            "cursor": "15", "kind": "message.committed",
            "data": {"messageId": "cr_merge3", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

    async def test_connected_call_absorbs_empty_or_unknown_outcome_bubble(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -600, "Alice")

        # 1) Incoming connected call hung up in Telegram -> outcome=None "通话中断" bubble is absorbed
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-int1", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card1 = self.b.bot.sent[-1]
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int1", "revision": 2, "kind": "direct", "callType": "voice", "state": "connected"},
        })
        entry1 = self.b._active_calls["call-int1"]
        entry1["hungup_by_tg"] = True
        entry1["status_text"] = "📴 已在 Telegram 挂断"
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int1", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        self.assertIn("已在 Telegram 挂断", card1.text)

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_int_none", "wxid_alice", "[Voice call]\n通话中断", type_=50, server="7101",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话中断", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "20", "kind": "message.committed",
            "data": {"messageId": "cr_int_none", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("已在 Telegram 挂断", card1.text)
        self.assertNotIn("通话中断", card1.text)
        # Replaying the same event remains deduplicated via msgmap
        await self.b.handle_event({
            "cursor": "20", "kind": "message.committed",
            "data": {"messageId": "cr_int_none", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

        # 2) Connected call ended -> outcome="unknown" "通话中断" bubble is also absorbed without altering card
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-int2", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card2 = self.b.bot.sent[-1]
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int2", "revision": 2, "kind": "direct", "callType": "voice", "state": "connected"},
        })
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int2", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_int_unk", "wxid_alice", "[Voice call]\n通话中断", type_=50, server="7102",
            summary={"kind": "call", "media": "voice", "outcome": "unknown", "displayText": "通话中断", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "21", "kind": "message.committed",
            "data": {"messageId": "cr_int_unk", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("通话已结束", card2.text)
        self.assertNotIn("通话中断", card2.text)

        # 3) Outgoing connected call -> matching outgoing outcome=None bubble is absorbed
        out_entry = self.b._new_call_entry(
            "call-out-int", kind="direct", call_type="voice", caller_id="wxid_alice", caller_name="Alice",
            thread_id="wxid_alice", stage="connected", revision=2,
        )
        out_entry.update(direction="outgoing", chat_id=-600, msg_id=9901, was_connected=True,
                         hungup_by_tg=True, status_text="📴 已在 Telegram 挂断")
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-out-int", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        sent_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_out_int", "wxid_alice", "[Voice call]\n通话中断", type_=50, server="7103", direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话中断", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "22", "kind": "message.committed",
            "data": {"messageId": "cr_out_int", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertEqual(len(self.b.user.sent), user_before)
        self.assertTrue(out_entry.get("_record_merged"))
        self.assertTrue(self.b.store.seen_wx_msg("cr_out_int"))

        # 4) Connected call card does NOT swallow a known unconnected outcome (e.g. a later missed call)
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-int3", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int3", "revision": 2, "kind": "direct", "callType": "voice", "state": "connected"},
        })
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-int3", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_after_missed", "wxid_alice", "[Voice Call]", type_=50, server="7104",
            summary={"kind": "call", "media": "voice", "outcome": "canceled_by_peer", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "23", "kind": "message.committed",
            "data": {"messageId": "cr_after_missed", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("对方已取消", self.b.bot.sent[-1].text)

        # 5) Newer unconnected call blocks an older unmerged connected call from stealing an outcome-less bubble;
        # and an unconnected card does NOT swallow an outcome-less phone-answered duration bubble
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-unconn-newer", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_newer_cancel", "wxid_alice", "[Voice call]\n对方已取消", type_=50, server="7105",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "对方已取消", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "24", "kind": "message.committed",
            "data": {"messageId": "cr_newer_cancel", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("对方已取消", self.b.bot.sent[-1].text)

        self.daemon.add_message(
            "cr_phone_dur_none", "wxid_alice", "[Voice call]\n通话时长 02:05", type_=50, server="7106",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 02:05", "durationSeconds": 125},
        )
        await self.b.handle_event({
            "cursor": "25", "kind": "message.committed",
            "data": {"messageId": "cr_phone_dur_none", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 2)
        self.assertIn("通话时长 02:05", self.b.bot.sent[-1].text)

    async def test_phone_answered_call_merges_duration_into_incoming_card(self):
        self.daemon.add_thread("wxid_alice", "宝子")
        self.b.store.link("wxid_alice", -600, "宝子")

        # 1) Incoming video call answered on phone (call.pending -> None), then 7m35s later
        # WeChat commits a type-50 VoIP bubble with outcome=None and displayText="通话时长 07:35".
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-phone-1", "revision": 1, "kind": "direct", "callType": "video", "callerId": "wxid_alice"},
        })
        card1 = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.assertIn("来电已取消或已在其他设备处理", card1.text)
        self.b._active_calls["call-phone-1"]["terminal_at"] -= 455.0

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_vid1", "wxid_alice", "[Video call]\n通话时长 07:35", type_=50, server="7201",
            summary={"kind": "call", "media": "video", "outcome": None, "displayText": "通话时长 07:35", "durationSeconds": 455},
        )
        await self.b.handle_event({
            "cursor": "30", "kind": "message.committed",
            "data": {"messageId": "cr_phone_vid1", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("⚪ 已在其他设备接听 · 通话时长 07:35", card1.text)
        self.assertNotIn("来电已取消或已在其他设备处理", card1.text)
        # Replaying the same event stays deduplicated
        await self.b.handle_event({
            "cursor": "30", "kind": "message.committed",
            "data": {"messageId": "cr_phone_vid1", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

        # 2) Long call (>1h) where summary omits durationSeconds and only carries displayText,
        # and video offer was switched to voice on phone -> still merges cleanly
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-phone-2", "revision": 1, "kind": "direct", "callType": "video", "callerId": "wxid_alice"},
        })
        card2 = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.b._active_calls["call-phone-2"]["terminal_at"] -= 3915.0  # 1:05:10 + 5s sync latency

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_long", "wxid_alice", "[Voice call]\n通话时长 01:05:10", type_=50, server="7202",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 01:05:10", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "31", "kind": "message.committed",
            "data": {"messageId": "cr_phone_long", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("⚪ 已在其他设备接听 · 通话时长 01:05:10", card2.text)

        # 3) Mismatched elapsed time (stale card from 10 minutes ago vs 30s call) -> NOT absorbed
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-phone-stale", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card_stale = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.b._active_calls["call-phone-stale"]["terminal_at"] -= 600.0

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_mismatch", "wxid_alice", "[Voice call]\n通话时长 00:30", type_=50, server="7203",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 00:30", "durationSeconds": 30},
        )
        await self.b.handle_event({
            "cursor": "32", "kind": "message.committed",
            "data": {"messageId": "cr_phone_mismatch", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("通话时长 00:30", self.b.bot.sent[-1].text)
        self.assertIn("来电已取消或已在其他设备处理", card_stale.text)

        # 4) Peer-canceled incoming card (peer_status="left") -> NOT overwritten by a duration bubble
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-phone-peerleft", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card_left = self.b.bot.sent[-1]
        await self.b.handle_call_event({
            "type": "call.peer_status",
            "callId": "call-phone-peerleft",
            "participantId": "wxid_alice",
            "status": {"kind": "left"},
        })
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.assertIn("对方已取消", card_left.text)
        self.b._active_calls["call-phone-peerleft"]["terminal_at"] -= 25.0

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_after_left", "wxid_alice", "[Voice call]\n通话时长 00:25", type_=50, server="7204",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 00:25", "durationSeconds": 25},
        )
        await self.b.handle_event({
            "cursor": "33", "kind": "message.committed",
            "data": {"messageId": "cr_phone_after_left", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("对方已取消", card_left.text)
        self.assertNotIn("已在其他设备接听", card_left.text)

        # 5) Card explicitly rejected on Telegram -> NOT overwritten by a duration bubble
        sock = _FakeCallsSocket()
        sock.responses = [{"type": "command.result", "requestId": "r-rej", "status": "accepted"}]
        self.b._calls_sock = sock
        await self.b.handle_call_event({
            "type": "call.offered",
            "offer": {"callId": "call-phone-rej", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card_rej = self.b.bot.sent[-1]
        btn = card_rej.kwargs["buttons"][0][0]
        cb = _CallbackEvent(999, btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data)
        await self.b.on_bot_callback(cb)
        self.assertIn("已在 Telegram 拒接", card_rej.text)
        self.b._active_calls["call-phone-rej"]["terminal_at"] -= 20.0

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_after_rej", "wxid_alice", "[Voice call]\n通话时长 00:20", type_=50, server="7205",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 00:20", "durationSeconds": 20},
        )
        await self.b.handle_event({
            "cursor": "34", "kind": "message.committed",
            "data": {"messageId": "cr_phone_after_rej", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("已在 Telegram 拒接", card_rej.text)

        # 6) Card that already absorbed a non-answered_elsewhere outcome (canceled_by_peer) -> NOT overwritten
        await self.b.handle_call_event({
            "type": "call.pending",
            "offer": {"callId": "call-phone-canceled", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
        })
        card_can = self.b.bot.sent[-1]
        await self.b.handle_call_event({"type": "call.pending", "offer": None})
        self.daemon.add_message(
            "cr_can_first", "wxid_alice", "[Voice call]", type_=50, server="7206",
            summary={"kind": "call", "media": "voice", "outcome": "canceled_by_peer", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "35", "kind": "message.committed",
            "data": {"messageId": "cr_can_first", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertIn("对方已取消", card_can.text)
        self.b._active_calls["call-phone-canceled"]["terminal_at"] -= 15.0

        sent_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_phone_after_can", "wxid_alice", "[Voice call]\n通话时长 00:15", type_=50, server="7207",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "通话时长 00:15", "durationSeconds": 15},
        )
        await self.b.handle_event({
            "cursor": "36", "kind": "message.committed",
            "data": {"messageId": "cr_phone_after_can", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        self.assertIn("对方已取消", card_can.text)

    async def test_outgoing_unconnected_call_absorbs_empty_or_unknown_outcome_bubble(self):
        self.daemon.add_thread("wxid_alice", "宝子")
        self.b.store.link("wxid_alice", -600, "宝子")

        # 1) Outgoing video call canceled in Telegram -> modern server VoIP bubble with outcome=None
        # and displayText="已取消" is absorbed without forwarding a duplicate mobile message
        entry1 = self.b._new_call_entry(
            "call-out-can-1", kind="direct", call_type="video", caller_id="wxid_alice", caller_name="宝子",
            thread_id="wxid_alice", stage="ringing", revision=2,
        )
        entry1.update(
            direction="outgoing", chat_id=-600, msg_id=9911,
            hungup_by_tg=True, status_text="📴 已在 Telegram 取消呼叫",
        )
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-out-can-1", "revision": 3, "kind": "direct", "callType": "video", "state": "ended"},
        })
        user_card1 = self.b.user.sent[-1]
        self.assertIn("已在 Telegram 取消呼叫", user_card1.text)

        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_out_can_none", "wxid_alice", "[Video call]\n已取消", type_=50, server="7301", direction="outgoing",
            summary={"kind": "call", "media": "video", "outcome": None, "displayText": "已取消", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "40", "kind": "message.committed",
            "data": {"messageId": "cr_out_can_none", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before)
        self.assertIn("已在 Telegram 取消呼叫", user_card1.text)
        self.assertTrue(self.b.store.seen_wx_msg("cr_out_can_none"))

        # 2) Race: message.committed arrives after hungup_by_tg=True but BEFORE call.state(ended)
        entry2 = self.b._new_call_entry(
            "call-out-can-race", kind="direct", call_type="video", caller_id="wxid_alice", caller_name="宝子",
            thread_id="wxid_alice", stage="ringing", revision=2,
        )
        entry2.update(
            direction="outgoing", chat_id=-600, msg_id=9912,
            hungup_by_tg=True, status_text="📴 已在 Telegram 取消呼叫",
        )
        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_out_can_race", "wxid_alice", "[Video call]\n已取消", type_=50, server="7302", direction="outgoing",
            summary={"kind": "call", "media": "video", "outcome": "unknown", "displayText": "已取消", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "41", "kind": "message.committed",
            "data": {"messageId": "cr_out_can_race", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before)
        self.assertTrue(self.b.store.seen_wx_msg("cr_out_can_race"))

        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-out-can-race", "revision": 3, "kind": "direct", "callType": "video", "state": "ended"},
        })
        user_card2 = self.b.user.sent[-1]
        self.assertEqual(len(self.b.user.sent), user_before + 1)
        self.assertEqual(
            self.b.store.tg_for_wx("wxid_alice", "cr_out_can_race", "7302", side="user", tg_chat=-600),
            (-600, user_card2.id),
        )

        # 3) Peer-declined outgoing call with outcome=None upgrades the vague status on the user card in place
        entry3 = self.b._new_call_entry(
            "call-out-rej", kind="direct", call_type="voice", caller_id="wxid_alice", caller_name="宝子",
            thread_id="wxid_alice", stage="ringing", revision=2,
        )
        entry3.update(direction="outgoing", chat_id=-600, msg_id=9913)
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-out-rej", "revision": 3, "kind": "direct", "callType": "voice", "state": "ended"},
        })
        user_card3 = self.b.user.sent[-1]
        self.assertIn("呼叫未接通", user_card3.text)

        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_out_rej_none", "wxid_alice", "[Voice call]\n对方已拒绝", type_=50, server="7303", direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": None, "displayText": "对方已拒绝", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "42", "kind": "message.committed",
            "data": {"messageId": "cr_out_rej_none", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before)
        self.assertIn("⚪ 对方已拒绝", user_card3.text)

        # 4) Canceled outgoing TG card does NOT swallow a later connected mobile call with positive duration
        entry4 = self.b._new_call_entry(
            "call-out-can-4", kind="direct", call_type="video", caller_id="wxid_alice", caller_name="宝子",
            thread_id="wxid_alice", stage="ringing", revision=2,
        )
        entry4.update(
            direction="outgoing", chat_id=-600, msg_id=9914,
            hungup_by_tg=True, status_text="📴 已在 Telegram 取消呼叫",
        )
        await self.b.handle_call_event({
            "type": "call.state",
            "call": {"callId": "call-out-can-4", "revision": 3, "kind": "direct", "callType": "video", "state": "ended"},
        })
        user_before = len(self.b.user.sent)
        bot_before = len(self.b.bot.sent)
        self.daemon.add_message(
            "cr_out_phone_dur", "wxid_alice", "[Video call]\n通话时长 00:15", type_=50, server="7304", direction="outgoing",
            summary={"kind": "call", "media": "video", "outcome": None, "displayText": "通话时长 00:15", "durationSeconds": 15},
        )
        await self.b.handle_event({
            "cursor": "43", "kind": "message.committed",
            "data": {"messageId": "cr_out_phone_dur", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.user.sent) + len(self.b.bot.sent), user_before + bot_before + 1)

    async def test_mobile_outgoing_call_record_sent_as_user_card(self):
        self.daemon.add_thread("wxid_alice", "宝子")
        self.b.store.link("wxid_alice", -600, "宝子")

        # 1) Mobile-initiated video call ended with duration -> right-aligned user card matching TG call card
        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_mob_vid", "wxid_alice", "[Video call]\n通话时长 27:35", type_=50, server="7401",
            direction="outgoing", createdAt="2026-12-21T14:41:00Z",
            summary={"kind": "call", "media": "video", "outcome": None, "displayText": "通话时长 27:35", "durationSeconds": 1655},
        )
        await self.b.handle_event({
            "cursor": "50", "kind": "message.committed",
            "data": {"messageId": "cr_mob_vid", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before + 1)
        m1 = self.b.user.sent[-1]
        self.assertEqual(m1.chat, -600)
        self.assertIn("📹 <b>微信视频通话</b>", m1.text)
        self.assertIn("呼叫：<b>宝子</b>", m1.text)
        self.assertIn("状态：⚪ 通话已结束（手机端）", m1.text)
        self.assertIn("时长：<b>27:35</b>", m1.text)
        self.assertIn("接通）", m1.text)
        self.assertEqual(
            self.b.store.tg_for_wx("wxid_alice", "cr_mob_vid", "7401", side="user", tg_chat=-600),
            (-600, m1.id),
        )

        # 2) Mobile-initiated canceled voice call -> right-aligned user card with canceled status and no duration
        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_mob_can", "wxid_alice", "[Voice call]\n已取消", type_=50, server="7402",
            direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": "canceled", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "51", "kind": "message.committed",
            "data": {"messageId": "cr_mob_can", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before + 1)
        m2 = self.b.user.sent[-1]
        self.assertIn("📞 <b>微信语音通话</b>", m2.text)
        self.assertIn("呼叫：<b>宝子</b>", m2.text)
        self.assertIn("状态：⚪ 已取消（手机端）", m2.text)
        self.assertNotIn("时长：", m2.text)

        # 3) Mobile-initiated unanswered call -> right-aligned user card with peer status
        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_mob_noans", "wxid_alice", "[Voice call]", type_=50, server="7403",
            direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": "not_answered_by_peer", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "52", "kind": "message.committed",
            "data": {"messageId": "cr_mob_noans", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.bot.sent), bot_before)
        self.assertEqual(len(self.b.user.sent), user_before + 1)
        self.assertIn("状态：⚪ 对方无应答", self.b.user.sent[-1].text)

        # 4) Incoming-only outcome with direction="outgoing" (e.g. declined an incoming call on phone)
        # stays on the bot/left side rather than being mislabeled as an outgoing "呼叫：" card
        bot_before = len(self.b.bot.sent)
        user_before = len(self.b.user.sent)
        self.daemon.add_message(
            "cr_mob_inc_declined", "wxid_alice", "[Voice call]", type_=50, server="7404",
            direction="outgoing",
            summary={"kind": "call", "media": "voice", "outcome": "declined", "durationSeconds": None},
        )
        await self.b.handle_event({
            "cursor": "53", "kind": "message.committed",
            "data": {"messageId": "cr_mob_inc_declined", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
        })
        self.assertEqual(len(self.b.user.sent), user_before)
        self.assertEqual(len(self.b.bot.sent), bot_before + 1)
        self.assertIn("已拒绝", self.b.bot.sent[-1].text)

        # 5) When self.user is unavailable, falls back to the bot/left message cleanly
        saved_user = self.b.user
        self.b.user = None
        try:
            bot_before = len(self.b.bot.sent)
            user_before = len(saved_user.sent)
            self.daemon.add_message(
                "cr_mob_nouser", "wxid_alice", "[Video call]\n通话时长 01:05", type_=50, server="7405",
                direction="outgoing",
                summary={"kind": "call", "media": "video", "outcome": "connected", "durationSeconds": 65},
            )
            await self.b.handle_event({
                "cursor": "54", "kind": "message.committed",
                "data": {"messageId": "cr_mob_nouser", "threadId": "wxid_alice", "origin": "live", "direction": "outgoing"},
            })
            self.assertEqual(len(saved_user.sent), user_before)
            self.assertEqual(len(self.b.bot.sent), bot_before + 1)
            self.assertIn("通话时长 1:05", self.b.bot.sent[-1].text)
        finally:
            self.b.user = saved_user

    async def test_calls_websocket_handshake_ping_pong_and_commands(self):
        import base64
        import hashlib
        import struct

        received_client_msgs: list[dict] = []
        pong_received = asyncio.Event()

        def ws_frame(opcode: int, payload: bytes) -> bytes:
            head = bytearray([0x80 | opcode])
            n = len(payload)
            if n < 126:
                head.append(n)
            else:
                head.append(126)
                head.extend(struct.pack("!H", n))
            return bytes(head) + payload

        async def read_client_frame(reader: asyncio.StreamReader) -> tuple[int, bytes] | None:
            try:
                hdr = await reader.readexactly(2)
            except asyncio.IncompleteReadError:
                return None
            opcode = hdr[0] & 0x0F
            masked = (hdr[1] & 0x80) != 0
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", await reader.readexactly(2))[0]
            mask = await reader.readexactly(4) if masked else b""
            data = await reader.readexactly(length) if length else b""
            if masked and data:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            return opcode, data

        async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            try:
                req = await reader.readuntil(b"\r\n\r\n")
                lines = req.decode("latin-1").split("\r\n")
                hdrs = {k.strip().lower(): v.strip() for ln in lines[1:] if ":" in ln for k, _, v in [ln.partition(":")]}
                if "forbidden" in lines[0]:
                    body = b'{"error":{"code":"forbidden"}}'
                    writer.write(
                        f"HTTP/1.1 403 Forbidden\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
                    )
                    await writer.drain()
                    return
                accept = base64.b64encode(
                    hashlib.sha1((hdrs["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                ).decode()
                writer.write((
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode())
                await writer.drain()

                op, hello_bytes = await read_client_frame(reader)
                self.assertEqual(op, 0x1)
                received_client_msgs.append(json.loads(hello_bytes))
                writer.write(ws_frame(0x1, json.dumps({
                    "type": "hello",
                    "protocolVersion": 3,
                    "clientId": "c-ws",
                    "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                }).encode()))
                # Send Ping immediately followed by an offered call
                writer.write(ws_frame(0x9, b"hb"))
                writer.write(ws_frame(0x1, json.dumps({
                    "type": "call.offered",
                    "offer": {"callId": "ws-call", "revision": 3, "kind": "direct",
                              "callType": "voice", "callerId": "wxid_bob"},
                }).encode()))
                await writer.drain()

                while (frame := await read_client_frame(reader)) is not None:
                    fop, fdata = frame
                    if fop == 0x8:
                        break
                    if fop == 0xA:
                        if fdata == b"hb":
                            pong_received.set()
                        continue
                    if fop == 0x1:
                        msg = json.loads(fdata)
                        received_client_msgs.append(msg)
                        if msg.get("type") == "call.reject":
                            writer.write(ws_frame(0x1, json.dumps({
                                "type": "command.result",
                                "requestId": msg["requestId"],
                                "status": "accepted",
                            }).encode()))
                            await writer.drain()
                            writer.write(ws_frame(0x8, b"\x03\xe8"))
                            await writer.drain()
                            break
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_server(handle_conn, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            wx = WeChatClient(f"http://127.0.0.1:{port}", "secret-token", ACC)
            try:
                sock, hello = await wx.calls_socket()
                try:
                    self.assertEqual(hello["protocolVersion"], 3)
                    self.assertEqual(received_client_msgs[0]["supportedProtocolVersions"], [3, 4, 5])
                    events_iter = sock.events()
                    ev = await anext(events_iter)
                    self.assertEqual(ev["type"], "call.offered")
                    await asyncio.wait_for(pong_received.wait(), timeout=2.0)
                    res = await sock.command({"type": "call.reject", "callId": "ws-call", "expectedRevision": 3})
                    self.assertEqual(res["status"], "accepted")
                    # Close frame from server terminates sock.events() cleanly
                    rest = [e async for e in events_iter]
                    self.assertEqual(rest, [])
                finally:
                    await sock.close()
                self.assertEqual([m["type"] for m in received_client_msgs], ["call.hello", "call.reject"])
            finally:
                await wx.close()

            # 403 forbidden error parsing
            wx_bad = WeChatClient(f"http://127.0.0.1:{port}", "secret-token", "forbidden")
            try:
                from bridge.wechat import WeChatError
                with self.assertRaises(WeChatError) as ctx:
                    await wx_bad.calls_socket()
                self.assertEqual((ctx.exception.status, ctx.exception.code), (403, "forbidden"))
            finally:
                await wx_bad.close()
        finally:
            server.close()
            await server.wait_closed()


class CallMediaSocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_call_media_attach_and_audio_roundtrip(self):
        from aiohttp import WSMsgType, web
        from bridge.wechat import (
            WXCM_KIND_PCM_S16LE,
            WeChatError,
            decode_wxcm_frame,
            encode_wxcm_frame,
        )
        seen: list[dict] = []
        auth: list[str] = []

        async def media(request):
            auth.append(request.headers.get("Authorization", ""))
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            attach = await ws.receive_json()
            seen.append(attach)
            if request.match_info["call"] == "v2-call":
                await ws.send_json({"type": "media.ready", "protocolVersion": 2, "sendTracks": [], "receiveTracks": []})
                await ws.close()
                return ws
            if attach.get("ownerToken") != "own-1":
                await ws.send_json({"type": "call.error", "code": "not_owner"})
                await ws.close()
                return ws
            await ws.send_json({"type": "media.ready", "protocolVersion": 3,
                                "sendTracks": [{"media": "audio", "id": 1, "generation": 1, "direction": "send",
                                                "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20}}],
                                "receiveTracks": []})
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    seen.append(json.loads(msg.data))
                elif msg.type == WSMsgType.BINARY:
                    frame = decode_wxcm_frame(msg.data)
                    assert frame is not None
                    await ws.send_bytes(encode_wxcm_frame(
                        2, 1, frame["payload"], kind=WXCM_KIND_PCM_S16LE, sequence=1, timestamp_micros=0,
                    ))
                    await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/v1/accounts/acc1/calls/{call}/media", media)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        wx = WeChatClient(f"http://127.0.0.1:{port}", "tok", "acc1")
        try:
            sock, ready = await wx.call_media("c1", "ctl-1", "own-1")
            self.assertEqual(ready["sendTracks"][0]["id"], 1)
            await sock.send_json({"type": "track.start", "trackId": 1, "generation": 1})
            pcm = bytes(range(256)) * 5  # > 125 bytes: exercises the 16-bit length + masking paths
            await sock.send_bytes(encode_wxcm_frame(1, 1, pcm, sequence=1, timestamp_micros=0))
            events = [ev async for ev in sock.events()]
            await sock.close()
            self.assertEqual(auth[0], "Bearer tok")
            self.assertEqual(seen[0], {"type": "media.attach", "supportedProtocolVersions": [3, 4, 5],
                                       "clientId": "ctl-1", "ownerToken": "own-1"})
            self.assertEqual([m["type"] for m in seen[1:]], ["track.start"])
            self.assertEqual(events[0]["pcm"], pcm)

            with self.assertRaises(WeChatError) as cm:
                await wx.call_media("c1", "ctl-1", "wrong")
            self.assertEqual(cm.exception.code, "not_owner")

            with self.assertRaises(WeChatError) as v2_cm:
                await wx.call_media("v2-call", "ctl-1", "own-1")
            self.assertEqual(v2_cm.exception.code, "unsupported_protocol_version")
        finally:
            await wx.close()
            await runner.cleanup()

    async def test_calls_socket_active_ping_keepalive_and_dead_peer_timeout(self):
        import base64
        import hashlib
        import struct
        from bridge.wechat import CallsSocket

        client_pings = 0
        answer_pings = True

        def ws_frame(opcode: int, payload: bytes) -> bytes:
            return bytes([0x80 | opcode, len(payload)]) + payload

        async def read_client_frame(reader: asyncio.StreamReader):
            try:
                hdr = await reader.readexactly(2)
            except asyncio.IncompleteReadError:
                return None
            opcode = hdr[0] & 0x0F
            masked = (hdr[1] & 0x80) != 0
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", await reader.readexactly(2))[0]
            mask = await reader.readexactly(4) if masked else b""
            data = await reader.readexactly(length) if length else b""
            if masked and data:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            return opcode, data

        async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            nonlocal client_pings
            try:
                req = await reader.readuntil(b"\r\n\r\n")
                lines = req.decode("latin-1").split("\r\n")
                hdrs = {k.strip().lower(): v.strip() for ln in lines[1:] if ":" in ln for k, _, v in [ln.partition(":")]}
                accept = base64.b64encode(
                    hashlib.sha1((hdrs["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                ).decode()
                writer.write((
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode())
                await writer.drain()
                op, _ = await read_client_frame(reader)
                self.assertEqual(op, 0x1)
                writer.write(ws_frame(0x1, json.dumps({"type": "hello", "protocolVersion": 3, "clientId": "kp"}).encode()))
                await writer.drain()

                while (frame := await read_client_frame(reader)) is not None:
                    fop, fdata = frame
                    if fop == 0x8:
                        break
                    if fop == 0x9:
                        client_pings += 1
                        if answer_pings:
                            writer.write(ws_frame(0xA, fdata))
                            if client_pings == 2:
                                writer.write(ws_frame(0x1, json.dumps({"type": "call.pending", "offer": None}).encode()))
                            await writer.drain()
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        server = await asyncio.start_server(handle_conn, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            # 1) Quiet server that answers Pings stays connected across multiple idle intervals and delivers events
            sock = await CallsSocket.connect(f"http://127.0.0.1:{port}/v1/accounts/acc1/calls/socket", "tok")
            sock.idle_ping_seconds = 0.04
            sock.pong_timeout_seconds = 0.08
            await sock.handshake()
            it = sock.events()
            ev = await asyncio.wait_for(anext(it), timeout=1.0)
            self.assertEqual(ev["type"], "call.pending")
            self.assertGreaterEqual(client_pings, 2)
            await sock.close()

            # 2) Half-open dead server that stops answering Pings raises TimeoutError cleanly
            answer_pings = False
            sock2 = await CallsSocket.connect(f"http://127.0.0.1:{port}/v1/accounts/acc1/calls/socket", "tok")
            sock2.idle_ping_seconds = 0.04
            sock2.pong_timeout_seconds = 0.04
            await sock2.handshake()
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(anext(sock2.events()), timeout=1.0)
            await sock2.close()
        finally:
            server.close()
            await server.wait_closed()


class CallsLoopHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.daemon.add_thread("wxid_alice", "Alice")
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
            BridgeConfig(),
            Path(self.tmp.name) / "config.toml",
        )
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b._create_interval_seconds = 0.0
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        await self.b.wx.resolve_account()
        self.b.bot_me = SimpleNamespace(username="mybot", id=1)
        self.b.owner_id = 999

    async def asyncTearDown(self):
        await self.b.close()
        self.tmp.cleanup()

    async def test_calls_loop_backoff_does_not_reset_on_immediate_drop(self):
        from unittest import mock

        sleeps: list[float] = []
        connects = 0
        stop = asyncio.Event()

        class ImmediateDropSock(_FakeCallsSocket):
            def __init__(self, emit_event: bool = False):
                super().__init__()
                self._emit_event = emit_event

            async def events(self):
                if self._emit_event:
                    yield {"type": "call.error", "code": "noop"}
                return

        async def fake_calls_socket():
            nonlocal connects
            connects += 1
            # Connects 1 & 2 drop immediately after hello; connect 3 receives a post-hello event
            return ImmediateDropSock(emit_event=(connects == 3)), {"type": "hello", "clientId": f"c{connects}"}

        orig_sleep = asyncio.sleep

        async def capture_sleep(delay: float):
            sleeps.append(delay)
            if len(sleeps) >= 3:
                stop.set()
            await orig_sleep(0)

        self.b.wx.calls_socket = fake_calls_socket
        with mock.patch("bridge.calls.asyncio.sleep", side_effect=capture_sleep), \
             mock.patch("bridge.calls.random.uniform", return_value=0.1):
            task = asyncio.create_task(self.b.calls_loop())
            try:
                await asyncio.wait_for(stop.wait(), timeout=2.0)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        # Drop 1: 1.0 + 0.1; Drop 2 (immediate, no post-hello): 2.0 + 0.1 (NOT reset!); Drop 3 (post-hello): reset to 1.0 + 0.1
        self.assertAlmostEqual(sleeps[0], 1.1, places=3)
        self.assertAlmostEqual(sleeps[1], 2.1, places=3)
        self.assertAlmostEqual(sleeps[2], 1.1, places=3)

    async def test_calls_loop_does_not_block_on_slow_ensure_chat(self):
        class PushableCallsSock(_FakeCallsSocket):
            def __init__(self):
                super().__init__()
                self._q: asyncio.Queue[dict | None] = asyncio.Queue()

            def push(self, ev: dict) -> None:
                self._q.put_nowait(ev)

            async def events(self):
                while True:
                    ev = await self._q.get()
                    if ev is None:
                        return
                    yield ev

        sock = PushableCallsSock()
        ensure_entered = asyncio.Event()
        ensure_release = asyncio.Event()
        track_seen = asyncio.Event()
        tracks_received: list[dict] = []

        async def slow_ensure_chat(thread: dict):
            ensure_entered.set()
            await ensure_release.wait()
            self.b.store.link(thread["id"], -700, thread.get("displayName") or thread["id"])
            return -700

        async def on_track(ev: dict):
            tracks_received.append(ev)
            track_seen.set()

        self.b.ensure_chat = slow_ensure_chat
        self.b.on_wx_track_event_voip = on_track

        async def fake_calls_socket():
            return sock, {"type": "hello", "clientId": "c-slow"}

        self.b.wx.calls_socket = fake_calls_socket
        loop_task = asyncio.create_task(self.b.calls_loop())
        try:
            await asyncio.sleep(0.02)
            # 1) Incoming offer triggers slow ensure_chat
            sock.push({
                "type": "call.offered",
                "offer": {"callId": "slow-c1", "revision": 1, "kind": "direct", "callType": "voice", "callerId": "wxid_alice"},
            })
            await asyncio.wait_for(ensure_entered.wait(), timeout=1.0)

            # 2) While ensure_chat is blocked, track.* and call.state(ended) MUST still be processed immediately!
            sock.push({"type": "track.added", "callId": "other-call", "track": {"trackId": 9}})
            await asyncio.wait_for(track_seen.wait(), timeout=1.0)
            self.assertEqual(len(tracks_received), 1)

            sock.push({
                "type": "call.state",
                "call": {
                    "callId": "slow-c1", "revision": 2, "kind": "direct", "callType": "voice",
                    "direction": "incoming", "state": "ended",
                },
            })
            for _ in range(50):
                if self.b._active_calls.get("slow-c1", {}).get("terminal"):
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(self.b._active_calls["slow-c1"]["terminal"])

            # 3) Release ensure_chat -> card is sent with final ended status (no stale ringing button)
            ensure_release.set()
            for _ in range(50):
                if self.b.bot.sent:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(self.b.bot.sent), 1)
            self.assertIn("已结束", self.b.bot.sent[0].text)
            self.assertIsNone(self.b.bot.sent[0].kwargs.get("buttons"))
        finally:
            loop_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await loop_task

    async def test_dial_requests_eviction_cancels_expire_task_and_marks_not_live(self):
        old_tasks: list[asyncio.Task] = []
        old_reqs: list[dict] = []
        for i in range(51):
            t = asyncio.create_task(asyncio.sleep(60))
            req = {
                "dial_id": f"old-{i}",
                "kind": "direct",
                "call_type": "voice",
                "contact_id": "wxid_alice",
                "thread_id": "wxid_alice",
                "name": "Alice",
                "chat_id": -500,
                "msg_id": i + 1,
                "status_text": "ready",
                "live": True,
                "dialing": False,
                "call_id": None,
                "expire_task": t,
            }
            self.b._dial_requests[req["dial_id"]] = req
            old_reqs.append(req)
            old_tasks.append(t)

        new_req = {
            "dial_id": "new-52",
            "kind": "direct",
            "call_type": "voice",
            "contact_id": "wxid_alice",
            "thread_id": "wxid_alice",
            "name": "Alice",
            "chat_id": -500,
            "msg_id": None,
            "status_text": "ready",
            "live": True,
            "dialing": False,
            "call_id": None,
            "expire_task": None,
        }
        await self.b._post_dial_request(new_req, None)
        await asyncio.sleep(0)
        self.assertNotIn("old-0", self.b._dial_requests)
        self.assertFalse(old_reqs[0]["live"])
        self.assertTrue(old_tasks[0].cancelled())
        self.assertIsNone(old_reqs[0]["expire_task"])
        for t in old_tasks[1:]:
            t.cancel()
        await asyncio.gather(*old_tasks, return_exceptions=True)


class VoipDialCommandAndCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tests.test_voip import FakeVoipClient, make_fake_ntgcalls_module

        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="123:abc"),
            BridgeConfig(),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
        self.voip_client = FakeVoipClient(authorized=True, me_id=778, need_2fa=False)
        self.voip_client.entities[999] = types.InputPeerUser(user_id=999, access_hash=555000999)
        ntg_mod, _ = make_fake_ntgcalls_module()
        self.b = Bridge(
            cfg,
            user_client=FakeUser(),
            bot_client=FakeBot(),
            voip_client=self.voip_client,
            ntg_module=ntg_mod,
        )
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b._create_interval_seconds = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot", id=10)
        self.b.tg_ready.set()
        self.b.owner_id = 999
        await self.b.wx.resolve_account()
        await self.b.start_voip_if_authorized()
        self.sock = _FakeCallsSocket()
        self.b._calls_sock = self.sock
        await self.b.handle_call_event({
            "type": "hello", "protocolVersion": 3, "clientId": "ctl-1", "conferenceInvitations": [],
            "capabilities": {"directAudio": True, "conferenceJoin": True, "conferenceAudio": True},
            "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
        })

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    def _link_alice(self) -> int:
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -700, "Alice")
        self.b.wx_ready = True
        return -700

    def _team(self) -> int:
        self.b._calls_caps = {**self.b._calls_caps, "conferenceCreate": True}
        self.b.wx_ready = True
        self.daemon.add_thread("123@chatroom", "Team", kind="group")
        self.b.store.link("123@chatroom", -900, "Team")
        self.daemon.group_members["123@chatroom"] = (
            [{"id": "wxid_me", "displayName": "Me"},
             {"id": "wxid_a", "displayName": "Alice"},
             {"id": "wxid_b", "displayName": "Bob", "alias": "bobby"},
             {"id": "wxid_c", "displayName": "Carol"}]
            + [{"id": f"wxid_m{i:02}", "displayName": f"Member {i:02}"} for i in range(1, 12)]
        )
        return -900

    async def _press(self, msg, label: str, user: int = 999):
        data = next(
            d for row in msg.kwargs["buttons"] for b in row
            if label in b.text and (d := getattr(getattr(b, "type", None), "data", None) or getattr(b, "data", None))
        )
        ev = _CallbackEvent(user, data)
        await self.b.on_bot_callback(ev)
        return ev

    def test_verify_init_data(self):
        from bridge.webapp import verify_init_data
        good = _init_data("123:abc", 999)
        self.assertEqual(verify_init_data(good, "123:abc"), 999)
        self.assertIsNone(verify_init_data(good, "123:other"))
        self.assertIsNone(verify_init_data(good.replace("999", "998"), "123:abc"))
        self.assertIsNone(verify_init_data(_init_data("123:abc", 999, auth_date=1000), "123:abc"))
        self.assertIsNone(verify_init_data("", "123:abc"))
        self.assertIsNone(verify_init_data("hash=abc&hash=def", "123:abc"))

    async def test_group_dial_no_match_and_empty(self):
        chat = self._team()
        await self.b.on_tg_message(tg_event(chat, 10, "/call nobody"))
        self.assertIn("没有匹配「nobody」的群成员", self.b.bot.sent[-1].text)
        await self.b.on_tg_message(tg_event(chat, 11, "/call"))
        msg = self.b.bot.sent[-1]
        self.assertIn("邀请：尚未选择", msg.text)
        self.assertNotIn("原生群语音呼叫", " ".join(_button_texts(msg)))
        self.daemon.group_members["123@chatroom"] = []
        await self.b.on_tg_message(tg_event(chat, 12, "/call"))
        self.assertIn("没有拿到群成员", self.b.bot.sent[-1].text)

    async def test_call_command_refused_when_unavailable(self):
        chat = self._link_alice()
        self.daemon.add_thread("123@chatroom", "Team", kind="group")
        self.b.store.link("123@chatroom", -701, "Team")
        await self.b.on_tg_message(tg_event(-701, 10, "/call"))
        self.assertIn("不支持发起微信群语音通话", self.b.bot.sent[-1].text)

        self.daemon.add_thread("filehelper", "文件传输助手")
        self.b.store.link("filehelper", -702, "文件传输助手")
        await self.b.on_tg_message(tg_event(-702, 10, "/call"))
        self.assertIn("文件传输助手和公众号不能接听微信电话", self.b.bot.sent[-1].text)

        self.b._calls_caps = {}
        await self.b.on_tg_message(tg_event(chat, 11, "/call"))
        self.assertIn("不支持发起微信语音通话", self.b.bot.sent[-1].text)

        self.b._calls_caps = {"directAudio": True}
        self.b._calls_sock = None
        await self.b.on_tg_message(tg_event(chat, 12, "/call"))
        self.assertIn("通话信令未连接", self.b.bot.sent[-1].text)

        self.b._calls_sock = self.sock
        self.b.wx_ready = False
        await self.b.on_tg_message(tg_event(chat, 13, "/call"))
        self.assertIn("微信尚未登录", self.b.bot.sent[-1].text)
        self.assertEqual(self.sock.commands, [])
        self.assertEqual(self.b._dial_requests, {})

    async def test_dial_cancel_deletes_command_and_card(self):
        chat = self._link_alice()
        self.b._calls_caps = {
            **self.b._calls_caps,
            "directVideo": True, "conferenceCreate": True, "conferenceVideo": True, "conferenceInvite": True,
        }
        await self.b.on_tg_message(tg_event(chat, 30, "/call"))
        card = self.b.bot.sent[-1]
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        await self._press(card, "取消")
        self.assertEqual(self.b.user.deleted[user_del_before:], [30])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [card.id])

        team_chat = self._team()
        await self.b.on_tg_message(tg_event(team_chat, 31, "/call"))
        picker = self.b.bot.sent[-1]
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        await self._press(picker, "取消")
        self.assertEqual(self.b.user.deleted[user_del_before:], [31])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [picker.id])

        self.b._record_user_bot_pair(chat, 32, 432)
        await self.b.on_tg_message(tg_event(chat, 32, "/call"))
        card_fb = self.b.bot.sent[-1]
        orig_user_del = self.b.user.delete_messages

        async def fail_user_del(c, ids):
            raise RuntimeError("user delete failed")

        self.b.user.delete_messages = fail_user_del
        bot_del_before = len(self.b.bot.deleted)
        await self._press(card_fb, "取消")
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [432, card_fb.id])
        self.b.user.delete_messages = orig_user_del

        await self.b.on_tg_message(tg_event(chat, 34, "/call"))
        card_err = self.b.bot.sent[-1]
        orig_bot_del = self.b.bot.delete_messages

        async def fail_bot_del(c, ids):
            raise RuntimeError("bot delete failed")

        self.b.bot.delete_messages = fail_bot_del
        await self._press(card_err, "取消")
        self.assertIn("已取消", card_err.text)
        self.assertIsNone(card_err.kwargs["buttons"])
        self.b.bot.delete_messages = orig_bot_del

    async def test_outgoing_call_end_deletes_command_and_reposts_as_user(self):
        from bridge import tghtml

        chat = self._link_alice()
        self.daemon.threads["wxid_alice"]["displayName"] = "<Alice>"
        self.daemon.sends.clear()

        entry = self.b._new_call_entry(
            "out-v1", kind="direct", call_type="video", caller_id="wxid_me",
            caller_name="<Alice>", thread_id="wxid_alice", stage="connected", revision=1,
        )
        entry["direction"] = "outgoing"
        entry["answered_by_voip"] = True
        entry["was_connected"] = True
        entry["connected_at"] = 1700000000.0
        entry["cmd_msg_id"] = 40
        card1 = await self.b.bot.send_message(chat, "dialing", parse_mode="html")
        entry["chat_id"] = chat
        entry["msg_id"] = card1.id
        entry["status_text"] = "📴 已在 Telegram 挂断"
        entry["hungup_by_tg"] = True
        entry["ended_at"] = 1700000065.0

        concurrent_echoes: list[int] = []

        async def _concurrent_echo(sent):
            plain, _ = tghtml.HTML.parse(sent.text)
            concurrent_echoes.append(sent.id)
            await self.b.on_tg_message(tg_event(sent.chat, sent.id, plain))

        self.b.user.on_send = _concurrent_echo
        user_sent_before = len(self.b.user.sent)
        user_del_before = len(self.b.user.deleted)
        bot_del_before = len(self.b.bot.deleted)
        try:
            await self.b.handle_call_event({"type": "call.state", "call": {
                "callId": "out-v1", "revision": 3, "kind": "direct", "callType": "video",
                "direction": "outgoing", "state": "ended", "ownedByThisClient": True}})
        finally:
            self.b.user.on_send = None

        self.assertEqual(self.b.user.deleted[user_del_before:], [40])
        self.assertEqual(self.b.bot.deleted[bot_del_before:], [card1.id])
        self.assertEqual(len(self.b.user.sent) - user_sent_before, 1)
        rec1 = self.b.user.sent[-1]
        self.assertEqual(rec1.chat, chat)
        self.assertTrue(rec1.kwargs.get("silent"))
        self.assertIn("📹 <b>微信视频通话</b>", rec1.text)
        self.assertIn("呼叫：<b>&lt;Alice&gt;</b>", rec1.text)
        self.assertIn("已在 Telegram 挂断", rec1.text)
        self.assertIn("时长：<b>1:05</b>", rec1.text)
        self.assertEqual(concurrent_echoes, [rec1.id])
        plain1, _ = tghtml.HTML.parse(rec1.text)
        await self.b.on_tg_message(tg_event(chat, rec1.id, plain1))
        self.assertEqual(self.daemon.sends, [])



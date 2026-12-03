"""Tests for WeChat 49/19 chat-history cards, Mini App viewer, and /fwd forwarding."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import aiohttp
import httpx
from PIL import Image

from bridge import cards
from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.formatting import (
    format_chat_history_chunks,
    parse_chat_history,
    quote_inline_text,
    quote_msg_summary,
)
from bridge.wechat import can_combine_message, can_forward_message
from tests.fakes import AVATAR, FakeBot, FakeDaemon, FakeUser, _CallbackEvent, _png, tg_event


def _make_init_data(bot_token: str, user_id: int, *, auth_date: int | None = None) -> str:
    params = {
        "auth_date": str(int(time.time()) if auth_date is None else auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(params)


class ChatHistoryParsingAndCardTests(unittest.TestCase):
    def test_parse_nested_media_multiline_and_emoji_history(self):
        raw = (
            "[Chat History] 群聊的聊天记录\n"
            "东莞华毅LED车灯跟单（小蒋）: 这个8-9月份的也是没有含税的[微笑]\n"
            "第二行补充说明 https://example.com:8080/a\n"
            "东莞华毅LED车灯跟单（小蒋）: [media]\n"
            "淡淡定定有钱剩: [Chat History] 约瑟夫和淡淡定定的聊天记录\n"
            "  约瑟夫: 我看推上很多人发自己tele账号\n"
            "  淡淡定定有钱剩: 直接搜就行\n"
            "  [Nested chat history omitted: depth limit]\n"
            "淡淡定定有钱剩: 要开的\n"
            "[Chat History truncated]"
        )
        parsed = parse_chat_history(raw, 19)
        self.assertEqual(parsed.title, "群聊的聊天记录")
        self.assertFalse(parsed.unavailable)
        self.assertTrue(parsed.truncated)
        self.assertEqual(len(parsed.items), 4)

        self.assertEqual(parsed.items[0].sender, "东莞华毅LED车灯跟单（小蒋）")
        self.assertIn("第二行补充说明 https://example.com:8080/a", parsed.items[0].body)
        self.assertTrue(parsed.items[1].is_media)
        self.assertEqual(parsed.items[2].nested_title, "约瑟夫和淡淡定定的聊天记录")
        self.assertEqual(len(parsed.items[2].nested_items), 2)
        self.assertIn("层级上限", parsed.items[2].nested_note)
        self.assertEqual(parsed.items[3].body, "要开的")

        previews = parsed.preview_lines(max_items=4)
        self.assertEqual(len(previews), 4)
        self.assertIn("🙂", previews[0])
        self.assertEqual(previews[1], "东莞华毅LED车灯跟单（小蒋）: [图片/媒体]")
        self.assertEqual(previews[2], "淡淡定定有钱剩: [聊天记录] 约瑟夫和淡淡定定的聊天记录")

    def test_render_chat_history_card_png(self):
        with mock.patch("bridge.cards._font_paths", return_value=(None, None, None, False)):
            # CJK text without CJK font returns None so caller falls back to compact HTML + Mini App button
            self.assertIsNone(cards.render_chat_history_card(
                title="群聊的聊天记录",
                preview_lines=["张三: 你好"],
                item_count=1,
            ))
            # Pure-ASCII chat history renders cleanly even on hosts without CJK fonts
            ascii_png = cards.render_chat_history_card(
                title="Project Chat History",
                preview_lines=["Alice: first line", "Bob: second line"],
                item_count=2,
            )
            self.assertIsNotNone(ascii_png)
            im_ascii = Image.open(io.BytesIO(ascii_png))
            self.assertEqual(im_ascii.width, cards.CARD_WIDTH)

        if cards._font_paths()[3]:
            png = cards.render_chat_history_card(
                title="约瑟夫·朱加什维利和淡淡定定有钱剩的聊天记录",
                preview_lines=[
                    "约瑟夫·朱加什维利: 我看推上很多人发自己tele账号的但是不知道咋加",
                    "淡淡定定有钱剩: 直接搜就行",
                    "约瑟夫·朱加什维利: 嗯我研究下",
                    "淡淡定定有钱剩: [图片/媒体]",
                    "约瑟夫·朱加什维利: 多余第五条",
                ],
                item_count=5,
            )
            self.assertIsNotNone(png)
            im = Image.open(io.BytesIO(png))
            self.assertEqual(im.format, "PNG")
            self.assertEqual(im.width, cards.CARD_WIDTH)
            self.assertGreater(im.height, 180)

    def test_expandable_blockquote_chunks_balance_html_tags(self):
        lines = ["[Chat History] 超长群聊记录"] + [f"成员{i}: {'内容' * 40}" for i in range(60)]
        parsed = parse_chat_history("\n".join(lines), 19)
        chunks = format_chat_history_chunks(parsed, header="<b>张三</b>：\n", limit=1200)
        self.assertGreater(len(chunks), 2)
        for chunk in chunks:
            self.assertIn("<blockquote expandable>", chunk)
            self.assertIn("</blockquote>", chunk)
            self.assertNotIn("[Chat History]", chunk)
            self.assertEqual(chunk.count("<blockquote expandable>"), 1)
            self.assertEqual(chunk.count("</blockquote>"), 1)

    def test_quote_summaries_strip_chat_history_prefix(self):
        self.assertEqual(
            quote_inline_text({"embeddedText": "[Chat History] 群聊的聊天记录\n张三: 你好"}),
            "📜 群聊的聊天记录",
        )
        self.assertEqual(
            quote_msg_summary({
                "type": 49,
                "appMessageType": 19,
                "body": "[Chat History] 约瑟夫和淡淡定定的聊天记录\n约瑟夫: 你好",
            }),
            "📜 聊天记录 · 约瑟夫和淡淡定定的聊天记录",
        )


class ForwardAndMiniAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.http: aiohttp.ClientSession | None = None
        await self.make_bridge(
            call_web_url="http://127.0.0.1/wxcall",
            call_web_listen="127.0.0.1:0",
            call_web_app="app",
        )

    async def make_bridge(self, **bridge_kw):
        if getattr(self, "b", None) is not None:
            if self.b.call_web is not None:
                await self.b.call_web.stop()
            await self.b.close()
            self.b.store.db.close()
        self.bot_token = "123456:secret-bot-tok"
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token=self.bot_token),
            BridgeConfig(create_interval_seconds=0, sync_avatar=False, **bridge_kw),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FakeDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.owner_id = 999
        self.b._self_wxid = "wxid_self"
        self.b._native_fwd_debounce = 0.03
        self.b._native_fwd_max_wait = 0.2
        self.b.wx_ready = True
        self.b.tg_ready.set()
        await self.b.wx.resolve_account()
        if self.b.call_web is not None:
            await self.b.call_web.start()
            if self.http is None:
                self.http = aiohttp.ClientSession()
            self.base = f"http://127.0.0.1:{self.b.call_web.bound_port}/wxcall"

    async def asyncTearDown(self):
        if self.http is not None:
            await self.http.close()
        if self.b.call_web is not None:
            await self.b.call_web.stop()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def click(self, chat_id: int, msg_id: int, buttons, label: str):
        btn = next(b for row in buttons for b in row if label in b.text)
        data = btn.type.data if hasattr(btn, "type") else btn.data
        cb = _CallbackEvent(999, data, chat_id=chat_id, msg_id=msg_id)
        cb.edit_target = (self.b.bot, chat_id, msg_id)
        orig_edit = cb.edit

        async def edit_and_record(text, **kw):
            await orig_edit(text, **kw)
            for s in self.b.bot.sent:
                if s.id == msg_id:
                    s.text = text
                    if "buttons" in kw:
                        s.kwargs["buttons"] = kw["buttons"]

        cb.edit = edit_and_record
        await self.b.on_bot_callback(cb)
        return cb

    def test_forwardability_predicates_match_v390_rules(self):
        self.assertTrue(can_forward_message({"type": 1, "body": "hi"}))
        self.assertTrue(can_combine_message({"type": 1, "body": "hi"}))
        self.assertTrue(can_combine_message({"type": 3}))
        self.assertTrue(can_combine_message({"type": 48}))
        self.assertTrue(can_combine_message({"type": 49, "appMessageType": 19}))
        self.assertFalse(can_forward_message({"type": 34}))  # voice
        self.assertFalse(can_forward_message({"type": 50}))  # call
        self.assertFalse(can_forward_message({"type": 1, "recall": True}))
        self.assertFalse(can_forward_message({"type": 10000}))
        # Personal card: forwardable separately, not combinable
        card = {"type": 42, "summary": {"kind": "contact_card", "cardKind": "personal"}}
        self.assertTrue(can_forward_message(card))
        self.assertFalse(can_combine_message(card))
        # WeCom card: neither
        wecom = {"type": 42, "summary": {"kind": "contact_card", "cardKind": "wecom"}}
        self.assertFalse(can_forward_message(wecom))
        self.assertFalse(can_forward_message({"type": 66}))

    async def test_incoming_49_19_renders_card_and_miniapp_viewer_serves_auth_data_and_avatars(self):
        room = "led@chatroom"
        self.daemon.add_thread(room, "华毅对账群", kind="group")
        self.daemon.add_contact("wxid_self", "淡淡定定有钱剩", nickname="淡淡定定有钱剩")
        self.daemon.group_members[room] = [
            {"id": "wxid_jiang", "displayName": "东莞华毅LED车灯跟单（小蒋）"},
            {"id": "wxid_self", "displayName": "淡淡定定有钱剩"},
        ]
        self.daemon.avatar_refreshed.extend(["wxid_jiang", "wxid_self"])
        self.b.store.link(room, -801, "华毅对账群")

        self.daemon.add_message(
            "m_hist_1",
            room,
            (
                "[Chat History] 群聊的聊天记录\n"
                "东莞华毅LED车灯跟单（小蒋）: 这个8-9月份的也是没有含税的\n"
                "东莞华毅LED车灯跟单（小蒋）: [media]\n"
                "淡淡定定有钱剩: 要开的"
            ),
            type_=49,
            appMessageType=19,
            sender="wxid_jiang",
            server="5001",
            createdAt="2026-12-03T11:47:00+08:00",
        )
        fake_card = _png(800, 220, (255, 255, 255))
        with mock.patch("bridge.cards.render_chat_history_card", return_value=fake_card) as card_mock:
            await self.b.handle_event({
                "cursor": "1",
                "kind": "message.committed",
                "data": {"messageId": "m_hist_1", "threadId": room, "origin": "live", "direction": "incoming"},
            })
        card_mock.assert_called_once()

        sent = self.b.bot.sent[-1]
        self.assertIsNotNone(sent.file)
        buttons = sent.kwargs.get("buttons")
        self.assertTrue(buttons)
        btn = buttons[0][0]
        self.assertIn("📜 查看聊天记录（3 条）", btn.text)
        url = btn.url if hasattr(btn, "url") else btn.type.url
        self.assertIn("https://t.me/mybot/app?startapp=h_", url)
        hid = url.split("startapp=h_", 1)[1]

        # Shell page via Mini App start param
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=h_{hid}") as resp:
            self.assertEqual(resp.status, 200)
            html_page = await resp.text()
            self.assertIn("聊天记录", html_page)

        # Missing initData rejected with 403
        async with self.http.post(f"{self.base}/history/{hid}/data", json={}) as resp:
            self.assertEqual(resp.status, 403)

        # Wrong Telegram user rejected with 403
        bad_init = _make_init_data(self.bot_token, 111)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": bad_init}) as resp:
            self.assertEqual(resp.status, 403)

        # Owner initData succeeds and resolves real avatar URLs
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()
        self.assertEqual(payload["title"], "群聊的聊天记录")
        self.assertEqual(payload["dateText"], "2026年12月3日")
        self.assertEqual(len(payload["items"]), 3)
        self.assertEqual(payload["items"][0]["senderId"], "wxid_jiang")
        self.assertTrue(payload["items"][1]["isMedia"])
        av_url = payload["items"][0]["avatarUrl"]
        self.assertTrue(av_url.startswith("/wxcall/history/"))

        # Avatar proxy serves image bytes for participant and rejects unknown wxid
        async with self.http.get(f"http://127.0.0.1:{self.b.call_web.bound_port}{av_url}") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.read(), AVATAR)

        ticket = payload["ticket"]
        async with self.http.get(f"{self.base}/history/{hid}/avatar/wxid_stranger?ticket={ticket}") as resp:
            self.assertEqual(resp.status, 403)

    async def test_history_viewer_refreshes_uncached_avatars_and_resolves_remark_friends(self):
        """Regression test: in Topics / filehelper chats where avatars were never pre-synced and a friend has
        `remark != nickname`, `/history/{hid}/data` resolves `nickname` -> `wxid` and `/avatar/{uid}` refreshes on miss."""
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.daemon.add_contact("wxid_self", "淡淡定定有钱剩", nickname="淡淡定定有钱剩")
        self.daemon.add_contact(
            "wxid_joseph", "董适存", remark="董适存", nickname="约瑟夫·朱加什维利", relation="friend",
        )
        # Note: avatar_refreshed is intentionally EMPTY so GET /avatars/{uid} initially returns 404!
        self.assertEqual(self.daemon.avatar_refreshed, [])
        self.b.store.link("filehelper", -805, "文件传输助手")

        orig_search = self.b.wx.search_contacts

        async def summary_only_search(text: str, limit: int = 20, *, relation: str | None = None):
            # Real agent-wechat GET /contacts list summaries return id + displayName (= remark) without nickname
            rows = await orig_search(text, limit=limit, relation=relation)
            return [{"id": r["id"], "displayName": r["displayName"], "relation": r.get("relation")} for r in rows]

        self.daemon.add_message(
            "m_hist_fh",
            "filehelper",
            (
                "[Chat History] 淡淡定定有钱剩和约瑟夫·朱加什维利的聊天记录\n"
                "约瑟夫·朱加什维利: 最近一期脚本改完了，正在完善大纲\n"
                "淡淡定定有钱剩: ?\n"
                "淡淡定定有钱剩: 搞基大纲？"
            ),
            type_=49,
            appMessageType=19,
            direction="outgoing",
            sender="wxid_self",
            server="5099",
            createdAt="2026-12-03T15:01:00+08:00",
        )
        with mock.patch.object(self.b.wx, "search_contacts", side_effect=summary_only_search):
            await self.b.handle_event({
                "cursor": "5",
                "kind": "message.committed",
                "data": {"messageId": "m_hist_fh", "threadId": "filehelper", "origin": "live", "direction": "outgoing"},
            })

        sent = self.b.bot.sent[-1]
        btn = sent.kwargs["buttons"][0][0]
        url = btn.url if hasattr(btn, "url") else btn.type.url
        hid = url.split("startapp=h_", 1)[1]

        good_init = _make_init_data(self.bot_token, 999)
        with mock.patch.object(self.b.wx, "search_contacts", side_effect=summary_only_search):
            async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
                self.assertEqual(resp.status, 200)
                payload = await resp.json()

        self.assertEqual(payload["items"][0]["senderId"], "wxid_joseph")
        self.assertEqual(payload["items"][1]["senderId"], "wxid_self")
        av_joseph = payload["items"][0]["avatarUrl"]
        av_self = payload["items"][1]["avatarUrl"]
        self.assertTrue(av_joseph and av_self)

        # First fetch triggers POST /avatars/{uid}/refresh automatically and serves 200 PNG
        for av_path in (av_joseph, av_self):
            async with self.http.get(f"http://127.0.0.1:{self.b.call_web.bound_port}{av_path}") as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(await resp.read(), AVATAR)
        self.assertEqual(set(self.daemon.avatar_refreshed), {"wxid_joseph", "wxid_self"})

        # Second fetch is served from CallWeb's in-memory avatar cache without hitting daemon again
        refreshes_before = len(self.daemon.avatar_refreshed)
        async with self.http.get(f"http://127.0.0.1:{self.b.call_web.bound_port}{av_joseph}") as resp:
            self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.daemon.avatar_refreshed), refreshes_before)

    async def test_bigxml_49_40_upgrades_to_card_when_miniapp_configured(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -802, "Alice")
        self.daemon.add_message(
            "m_big",
            "wxid_alice",
            "[Chat History] Alice和我的聊天记录\n[Chat History unavailable]",
            type_=49,
            appMessageType=40,
            server="6001",
        )
        await self.b.handle_event({
            "cursor": "1",
            "kind": "message.committed",
            "data": {"messageId": "m_big", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        stub = self.b.bot.sent[-1]
        self.assertIsNone(stub.file)
        self.assertIn("暂不可用", stub.text)

        self.daemon.add_message(
            "m_big",
            "wxid_alice",
            "[Chat History] Alice和我的聊天记录\nAlice: 第一条\n我: 第二条",
            type_=49,
            appMessageType=19,
            server="6001",
        )
        fake_card = _png(800, 200, (255, 255, 255))
        with mock.patch("bridge.cards.render_chat_history_card", return_value=fake_card):
            await self.b.handle_event({
                "cursor": "2",
                "kind": "message.updated",
                "data": {"messageId": "m_big", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
            })
        upgraded = self.b.bot.sent[-1]
        self.assertNotEqual(upgraded.id, stub.id)
        self.assertIsNotNone(upgraded.file)
        self.assertIn(stub.id, self.b.bot.deleted)
        self.assertIn("2 条", upgraded.kwargs["buttons"][0][0].text)

    async def test_without_miniapp_falls_back_to_expandable_blockquote(self):
        await self.make_bridge()  # no call_web_url
        self.daemon.add_thread("wxid_bob", "Bob")
        self.b.store.link("wxid_bob", -803, "Bob")
        self.daemon.add_message(
            "m_plain",
            "wxid_bob",
            "[Chat History] 聊天记录\nBob: 第一句\nBob: [media]",
            type_=49,
            appMessageType=19,
            server="7001",
        )
        await self.b.handle_event({
            "cursor": "1",
            "kind": "message.committed",
            "data": {"messageId": "m_plain", "threadId": "wxid_bob", "origin": "live", "direction": "incoming"},
        })
        sent = self.b.bot.sent[-1]
        self.assertIsNone(sent.file)
        self.assertIn("<blockquote expandable>", sent.text)
        self.assertIn("[图片/媒体]", sent.text)
        self.assertNotIn("[Chat History]", sent.text)

    async def test_fwd_reply_shortcut_and_batch_combine_with_inline_media_in_miniapp(self):
        room = "proj@chatroom"
        self.daemon.add_thread(room, "项目群", kind="group")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.daemon.group_members[room] = [{"id": "wxid_alice", "displayName": "Alice"}]
        self.b.store.link(room, -810, "项目群")
        self.b.store.link("filehelper", -811, "文件传输助手")
        self.b._fwd_notice_ttl = 0.01

        sheet_png = _png(200, 120, (240, 250, 240))
        self.daemon.add_message(
            "m1", room, "对账单见下图", type_=1, sender="wxid_alice", server="1001",
            createdAt="2026-12-03T11:47:00+08:00",
        )
        self.daemon.add_message(
            "m2", room, "", type_=3, sender="wxid_alice", server="1002",
            createdAt="2026-12-03T11:48:00+08:00",
        )
        self.daemon.media["m2"] = [{
            "id": "asset-sheet", "state": "available", "variant": "original",
            "actualVariant": "original", "contentType": "image/png", "byteLength": len(sheet_png),
        }]
        self.daemon.media_bytes["asset-sheet"] = (sheet_png, "image/png")
        self.daemon.add_message(
            "m3", room, "收到，马上安排", type_=1, sender="wxid_self", direction="outgoing", server="1003",
            createdAt="2026-12-03T11:50:00+08:00",
        )
        self.b.store.map_message(-810, "user", 501, room, "m1", "1001")

        # 1) Reply shortcut: `/fwd 文件传输助手 | 请核对` -> separate single-message forward to filehelper
        self.daemon.add_message(
            "local-fwd-1-0", "filehelper", "对账单见下图", type_=1, direction="outgoing",
            sender="wxid_self", server="960010", createdAt="2026-12-03T11:50:30+08:00",
        )
        self.daemon.add_message(
            "local-note-1", "filehelper", "请核对", type_=1, direction="outgoing",
            sender="wxid_self", server="97001", createdAt="2026-12-03T11:50:31+08:00",
        )
        await self.b.on_tg_message(tg_event(-810, 601, "/fwd 文件传输助手 | 请核对", reply_to=501))
        self.assertEqual(len(self.daemon.forwards), 1)
        fbody, _ = self.daemon.forwards[-1]
        self.assertEqual(fbody["destination"], "filehelper")
        self.assertEqual(fbody["mode"], "separate")
        self.assertEqual(fbody["messageIds"], ["m1"])
        self.assertEqual(fbody["note"], "请核对")
        src_notice_1 = [s for s in self.b.bot.sent if s.chat == -810][-1]
        self.assertIn("逐条转发", src_notice_1.text)
        self.assertIsNone(src_notice_1.kwargs.get("buttons"))
        self.assertIn(601, self.b.user.deleted)
        fh_msgs_1 = [s for s in self.b.bot.sent if s.chat == -811]
        self.assertEqual(len(fh_msgs_1), 2)
        self.assertIn("<b>我</b>（转发）：", fh_msgs_1[0].text)
        self.assertIn("对账单见下图", fh_msgs_1[0].text)
        self.assertIn("请核对", fh_msgs_1[1].text)
        await asyncio.sleep(0.05)
        self.assertIn(src_notice_1.id, self.b.bot.deleted)

        # 2) Batch combine shortcut: `/fwd 3 filehelper | 汇总` -> card renders in filehelper, NOT in source chat!
        self.daemon.add_message(
            "local-comb-2",
            "filehelper",
            "[Chat History] 群聊的聊天记录\nAlice: 对账单见下图\nAlice: [media]\n淡淡定定有钱剩: 收到，马上安排",
            type_=49,
            appMessageType=19,
            direction="outgoing",
            sender="wxid_self",
            server="95002",
            createdAt="2026-12-03T11:51:00+08:00",
        )
        self.daemon.add_message(
            "local-note-2", "filehelper", "汇总", type_=1, direction="outgoing",
            sender="wxid_self", server="97002", createdAt="2026-12-03T11:51:01+08:00",
        )
        await self.b.on_tg_message(tg_event(-810, 602, "/fwd 3 filehelper | 汇总"))
        self.assertEqual(len(self.daemon.forwards), 2)
        cbody, _ = self.daemon.forwards[-1]
        self.assertEqual(cbody["mode"], "combine")
        self.assertEqual(cbody["messageIds"], ["m1", "m2", "m3"])

        # Source chat (-810) only gets a temporary text notice with NO chat-history button, and /fwd (602) is deleted
        src_notice_2 = [s for s in self.b.bot.sent if s.chat == -810][-1]
        self.assertIn("合并转发", src_notice_2.text)
        self.assertIsNone(src_notice_2.kwargs.get("buttons"))
        self.assertIn(602, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertIn(src_notice_2.id, self.b.bot.deleted)

        # Target chat (-811, filehelper) receives the rendered WeChat-style PNG card + Mini App button + note!
        fh_new = [s for s in self.b.bot.sent if s.chat == -811][2:]
        self.assertEqual(len(fh_new), 2)
        card_msg, note_msg = fh_new
        self.assertIsNotNone(card_msg.file)
        self.assertEqual(getattr(card_msg.file, "name", ""), "chat-history-card.png")
        self.assertIn("<b>我</b>（转发）：", card_msg.kwargs.get("caption") or "")
        self.assertIn("汇总", note_msg.text)
        btn = card_msg.kwargs["buttons"][0][0]
        self.assertIn("查看聊天记录（3 条）", btn.text)
        url = btn.url if hasattr(btn, "url") else btn.type.url
        hid = url.split("startapp=h_", 1)[1]

        # Subsequent SSE `local_send` echo for the same message must NOT duplicate it in filehelper
        fh_before = len([s for s in self.b.bot.sent if s.chat == -811])
        await self.b.handle_event({
            "cursor": "20",
            "kind": "message.committed",
            "data": {"messageId": "local-comb-2", "threadId": "filehelper", "origin": "local_send", "direction": "outgoing"},
        })
        self.assertEqual(len([s for s in self.b.bot.sent if s.chat == -811]), fh_before)

        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()
        self.assertEqual(payload["items"][0]["timeText"], "11:47")
        self.assertEqual(payload["items"][1]["timeText"], "11:48")
        media_url = payload["items"][1]["mediaUrl"]
        self.assertTrue(media_url.startswith("/wxcall/history/"))

        async with self.http.get(f"http://127.0.0.1:{self.b.call_web.bound_port}{media_url}") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.read(), sheet_png)

    async def test_interactive_fwd_picker_contact_card_guard_and_needs_review_inspection(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("wxid_bob", "Bob")
        self.b.store.link("wxid_alice", -820, "Alice")
        self.b.store.link("wxid_bob", -821, "Bob")
        self.b._fwd_notice_ttl = 0.01

        self.daemon.add_message("c1", "wxid_alice", "第一条消息", type_=1, server="2001")
        self.daemon.add_message(
            "c2", "wxid_alice", "", type_=42, server="2002",
            summary={"kind": "contact_card", "cardKind": "personal", "nickname": "王五"},
        )
        self.daemon.add_message("c3", "wxid_alice", "第三条消息", type_=1, server="2003")

        await self.b.on_tg_message(tg_event(-820, 701, "/fwd"))
        panel = self.b.bot.sent[-1]
        self.assertIn("转发微信消息", panel.text)

        # Toggle c1 and c3 -> auto-switches to combine
        await self.click(-820, panel.id, panel.kwargs["buttons"], "第一条消息")
        await self.click(-820, panel.id, panel.kwargs["buttons"], "第三条消息")
        self.assertIn("合并转发", panel.text)

        # Selecting contact card c2 forces separate mode and blocks switching back to combine
        await self.click(-820, panel.id, panel.kwargs["buttons"], "王五")
        self.assertIn("逐条原样转发", panel.text)
        cb_mode = await self.click(-820, panel.id, panel.kwargs["buttons"], "切换为：📦 合并")
        self.assertIn("仅支持逐条转发", cb_mode.answers[0][0] or "")

        # Deselect contact card -> automatically restores combine mode (2 combinable messages selected); test needs_review -> inspect flow
        await self.click(-820, panel.id, panel.kwargs["buttons"], "王五")
        self.assertIn("合并转发", panel.text)

        await self.click(-820, panel.id, panel.kwargs["buttons"], "选目标会话")
        self.daemon.forward_op_override = {"state": "needs_review", "result": {"partial": False, "items": []}}
        await self.click(-820, panel.id, panel.kwargs["buttons"], "Bob")
        self.assertEqual(len(self.daemon.forwards), 1)
        _, submitted_key = self.daemon.forwards[-1]
        self.assertIn("查看转发结果", panel.kwargs["buttons"][0][0].text)
        self.assertNotIn(701, self.b.user.deleted)  # not deleted while still needs_review

        # Daemon later settles operation as succeeded; clicking "查看转发结果" inspects by key without re-posting
        self.daemon.forward_ops_by_key[submitted_key] = {
            "id": "fwdop1",
            "kind": "message_forward",
            "state": "succeeded",
            "result": {
                "destination": "wxid_bob",
                "mode": "combine",
                "messageIds": ["c1", "c3"],
                "partial": False,
                "items": [{
                    "index": 0,
                    "kind": "combined_record",
                    "sourceMessageIds": ["c1", "c3"],
                    "state": "accepted",
                    "serverId": "98001",
                    "localMessageId": "local-c13",
                }],
            },
        }
        await self.click(-820, panel.id, panel.kwargs["buttons"], "查看转发结果")
        self.assertEqual(len(self.daemon.forwards), 1)  # no duplicate POST /forwards
        self.assertIn("✅ 已<b>合并转发</b> 2 条消息至 <b>Bob</b>", panel.text)
        self.assertIsNone(panel.kwargs.get("buttons"))
        self.assertIn(701, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertIn(panel.id, self.b.bot.deleted)

        # When daemon commits `local-c13` via SSE (`origin="local_send"`), it renders in Bob's Telegram chat (-821)
        self.daemon.add_message(
            "local-c13", "wxid_bob", "[Chat History] Alice的聊天记录\nAlice: 第一条消息\nAlice: 第三条消息",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="98001",
        )
        await self.b.handle_event({
            "cursor": "21",
            "kind": "message.committed",
            "data": {"messageId": "local-c13", "threadId": "wxid_bob", "origin": "local_send", "direction": "outgoing"},
        })
        bob_sent = [s for s in self.b.bot.sent if s.chat == -821]
        self.assertEqual(len(bob_sent), 1)
        self.assertIsNotNone(bob_sent[0].file)
        self.assertIn("查看聊天记录（2 条）", bob_sent[0].kwargs["buttons"][0][0].text)

    async def test_browser_sig_fallback_and_same_thread_delivery_dedup(self):
        # Without call_web_app, history_link uses HMAC-signed /history/{hid}?sig=...
        await self.make_bridge(
            call_web_url="http://127.0.0.1/wxcall",
            call_web_listen="127.0.0.1:0",
            call_web_app="",
        )
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -830, "Alice")
        self.daemon.add_message("s1", "wxid_alice", "一条消息", type_=1, server="3001")
        self.daemon.add_message("s2", "wxid_alice", "二条消息", type_=1, server="3002")
        self.daemon.add_message(
            "local-comb-1",
            "wxid_alice",
            "[Chat History] 聊天记录\nAlice: 一条消息\nAlice: 二条消息",
            type_=49,
            appMessageType=19,
            direction="outgoing",
            sender="wxid_self",
            server="95001",
        )

        await self.b.on_tg_message(tg_event(-830, 801, "/fwd 2 here"))
        self.assertEqual(len(self.daemon.forwards), 1)
        # /fwd command (801) and temporary "正在转发" panel are auto-deleted; real card renders in place
        self.assertIn(801, self.b.user.deleted)
        panel_sent = next(s for s in self.b.bot.sent if s.chat == -830 and s.file is None)
        self.assertIn(panel_sent.id, self.b.bot.deleted)
        card = next(s for s in self.b.bot.sent if s.chat == -830 and s.file is not None)
        self.assertEqual(getattr(card.file, "name", ""), "chat-history-card.png")
        btn = card.kwargs["buttons"][0][0]
        url = btn.url if hasattr(btn, "url") else btn.type.url
        self.assertIn("/history/", url)
        self.assertIn("?sig=", url)
        hid_part, sig = url.rsplit("/history/", 1)[1].split("?sig=", 1)

        # Forged sig rejected, valid sig accepted
        async with self.http.post(f"{self.base}/history/{hid_part}/data", json={"sig": "bad"}) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(f"{self.base}/history/{hid_part}/data", json={"sig": sig}) as r:
            self.assertEqual(r.status, 200)

        # Outgoing SSE echo on the same thread (both local_send and live) is deduplicated via seen_wx_msg
        before = len(self.b.bot.sent)
        for origin in ("local_send", "live"):
            await self.b.handle_event({
                "cursor": "10",
                "kind": "message.committed",
                "data": {"messageId": "local-comb-1", "threadId": "wxid_alice", "origin": origin, "direction": "outgoing"},
            })
        self.assertEqual(len(self.b.bot.sent), before)

    async def test_cross_thread_fwd_local_send_sse_bot_only_and_forward_outgoing_false(self):
        """Regression test: cross-thread `/fwd` to filehelper must render in filehelper even when
        `origin='local_send'`, `forward_outgoing=False`, and the message commits asynchronously via SSE;
        `/fwd@mybot` is auto-deleted via bot in bot-only mode; unrelated `local_send` echoes stay blocked."""
        await self.make_bridge(
            call_web_url="http://127.0.0.1/wxcall",
            call_web_listen="127.0.0.1:0",
            call_web_app="wxcall",
            forward_outgoing=False,
        )
        self.b.bot_only = True
        self.b.user = None
        self.b._fwd_notice_ttl = 0.01

        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("wxid_alice", -1009990001, "Alice")
        self.b.store.link("filehelper", -1009990002, "文件传输助手")
        self.daemon.add_message("a1", "wxid_alice", "上午好", type_=1, server="4001")
        self.daemon.add_message("a2", "wxid_alice", "文档发你了", type_=1, server="4002")

        # User sends `/fwd@mybot` in Alice's chat, picks 2 messages, clicks "📁 发文件助手"
        await self.b.on_tg_message(tg_event(-1009990001, 901, "/fwd@mybot"))
        panel = self.b.bot.sent[-1]
        await self.click(-1009990001, panel.id, panel.kwargs["buttons"], "上午好")
        await self.click(-1009990001, panel.id, panel.kwargs["buttons"], "文档发你了")
        # Deliberately do NOT add `local-comb-1` to daemon yet -> direct fetch misses, SSE delivers later
        await self.click(-1009990001, panel.id, panel.kwargs["buttons"], "发文件助手")

        # Command `/fwd@mybot` (901) auto-deleted immediately via bot; source notice has no button and auto-deletes
        self.assertIn(901, self.b.bot.deleted)
        self.assertIn("合并转发", panel.text)
        self.assertIsNone(panel.kwargs.get("buttons"))
        await asyncio.sleep(0.05)
        self.assertIn(panel.id, self.b.bot.deleted)

        # Now agent-wechat commits the forwarded 49/19 message with `origin="local_send"`
        self.daemon.add_message(
            "local-comb-1",
            "filehelper",
            "[Chat History] Alice的聊天记录\nAlice: 上午好\nAlice: 文档发你了",
            type_=49,
            appMessageType=19,
            direction="outgoing",
            sender="wxid_self",
            server="95001",
        )
        await self.b.handle_event({
            "cursor": "30",
            "kind": "message.committed",
            "data": {"messageId": "local-comb-1", "threadId": "filehelper", "origin": "local_send", "direction": "outgoing"},
        })
        fh_sent = [s for s in self.b.bot.sent if s.chat == -1009990002]
        self.assertEqual(len(fh_sent), 1)
        self.assertIsNotNone(fh_sent[0].file)
        self.assertEqual(getattr(fh_sent[0].file, "name", ""), "chat-history-card.png")
        self.assertIn("<b>我</b>（转发）：", fh_sent[0].kwargs.get("caption") or "")
        self.assertIn("查看聊天记录（2 条）", fh_sent[0].kwargs["buttons"][0][0].text)

        # Unrelated `origin="local_send"` outgoing message without `/fwd` registration must still be dropped
        self.daemon.add_message(
            "local-unrelated", "filehelper", "should not echo", type_=1,
            direction="outgoing", sender="wxid_self", server="99999",
        )
        await self.b.handle_event({
            "cursor": "31",
            "kind": "message.committed",
            "data": {"messageId": "local-unrelated", "threadId": "filehelper", "origin": "local_send", "direction": "outgoing"},
        })
        self.assertEqual(len([s for s in self.b.bot.sent if s.chat == -1009990002]), 1)

    async def test_cancel_fwd_deletes_command_and_panel_messages(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -840, "Alice")
        self.daemon.add_message("x1", "wxid_alice", "hello", type_=1, server="5001")

        # 1) User+bot mode: cancelling deletes both `/fwd` command (via user client) and picker panel (via bot)
        await self.b.on_tg_message(tg_event(-840, 910, "/fwd@mybot"))
        panel = self.b.bot.sent[-1]
        cb = await self.click(-840, panel.id, panel.kwargs["buttons"], "取消")
        self.assertIn("已取消", cb.answers[0][0] or "")
        self.assertIn(910, self.b.user.deleted)
        self.assertIn(panel.id, self.b.bot.deleted)
        self.assertEqual(len(self.daemon.forwards), 0)

        # 2) Bot-only mode (e.g. topics / bot-only group): cancelling deletes both `/fwd` command and panel via bot
        self.b.bot_only = True
        self.b.user = None
        self.b.store.link("wxid_alice", -1009990009, "Alice")
        await self.b.on_tg_message(tg_event(-1009990009, 912, "/fwd@mybot"))
        panel2 = self.b.bot.sent[-1]
        cb2 = await self.click(-1009990009, panel2.id, panel2.kwargs["buttons"], "取消")
        self.assertIn("已取消", cb2.answers[0][0] or "")
        self.assertIn(912, self.b.bot.deleted)
        self.assertIn(panel2.id, self.b.bot.deleted)

        # 3) Expired panel: clicking cancel still deletes the stale panel cleanly
        await self.b.on_tg_message(tg_event(-1009990009, 913, "/fwd@mybot"))
        panel3 = self.b.bot.sent[-1]
        self.b._fwd_picks.clear()
        cb3 = await self.click(-1009990009, panel3.id, panel3.kwargs["buttons"], "取消")
        self.assertIn("已取消", cb3.answers[0][0] or "")
        self.assertIn(panel3.id, self.b.bot.deleted)

    async def _wait_native_fwd_idle(self, chat_id: int, thread_id: str) -> None:
        """Let the debounce timer fire naturally, then wait until the serialized flush task finishes."""
        key = (chat_id, thread_id)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            batch = self.b._native_fwd_batches.get(key)
            inflight = self.b._native_fwd_inflight.get(key)
            if batch is None and (inflight is None or inflight.done()):
                return
            if inflight is not None and not inflight.done():
                await inflight
            else:
                await asyncio.sleep(0.01)

    async def test_native_tg_forward_multi_select_auto_combines_and_replaces_with_card(self):
        """Selecting multiple bridged messages and using Telegram's native Forward auto-combines them into 49/19,
        deletes the individual forwarded Telegram bubbles, renders the WeChat-style card in the target chat,
        and preserves inline image previews in the Mini App."""
        from datetime import datetime, timezone
        from telethon import types as tl_types

        room = "team@chatroom"
        self.daemon.add_thread(room, "产品群", kind="group")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.daemon.group_members[room] = [{"id": "wxid_alice", "displayName": "Alice"}]
        self.b.store.link(room, -850, "产品群")
        self.b.store.link("filehelper", -851, "文件传输助手")

        pic_png = _png(160, 100, (230, 240, 255))
        # 1) Two incoming WeChat messages relayed to Telegram (-850) + one user-sent message (-850 -> WeChat)
        self.daemon.add_message(
            "nf1", room, "方案见下图", type_=1, sender="wxid_alice", server="6001",
            createdAt="2026-12-03T16:10:00+08:00",
        )
        self.daemon.add_message(
            "nf2", room, "", type_=3, sender="wxid_alice", server="6002",
            createdAt="2026-12-03T16:11:00+08:00",
        )
        self.daemon.media["nf2"] = [{
            "id": "asset-nf2", "state": "available", "variant": "original",
            "actualVariant": "original", "contentType": "image/png", "byteLength": len(pic_png),
        }]
        self.daemon.media_bytes["asset-nf2"] = (pic_png, "image/png")

        await self.b.handle_event({
            "cursor": "1", "kind": "message.committed",
            "data": {"messageId": "nf1", "threadId": room, "origin": "live", "direction": "incoming"},
        })
        tg_nf1 = self.b.bot.sent[-1]
        await self.b.handle_event({
            "cursor": "2", "kind": "message.committed",
            "data": {"messageId": "nf2", "threadId": room, "origin": "live", "direction": "incoming"},
        })
        tg_nf2 = self.b.bot.sent[-1]

        # User sends a message from Telegram (-850) to WeChat (`sends` returns serverMessageId="901", localMessageId="local1")
        user_msg_ts = 1700001234
        self.daemon.add_message(
            "local1", room, "收到，我转给文件助手", type_=1, direction="outgoing",
            sender="wxid_self", server="901", createdAt="2026-12-03T16:12:00+08:00",
        )
        await self.b.on_tg_message(tg_event(-850, 700, "收到，我转给文件助手", date=user_msg_ts))

        # Prepare the combined 49/19 message that agent-wechat commits in `filehelper`
        self.daemon.add_message(
            "local-comb-1",
            "filehelper",
            "[Chat History] 群聊的聊天记录\nAlice: 方案见下图\nAlice: [media]\n我: 收到，我转给文件助手",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="95001",
            createdAt="2026-12-03T16:15:00+08:00",
        )

        # 2) User natively multi-selects all 3 messages in Telegram and forwards them into filehelper (-851)!
        await self.b.on_tg_message(tg_event(
            -851, 801, tg_nf1.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_nf1.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -851, 802, tg_nf2.message,
            media=tl_types.MessageMediaDocument(),
            media_uid=tg_nf2._media_uid,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_nf2.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        # Third message uses `hidden_user` (user has Telegram forward-privacy enabled)
        await self.b.on_tg_message(tg_event(
            -851, 803, "收到，我转给文件助手",
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(user_msg_ts, tz=timezone.utc),
                from_name="Me",
            ),
        ))

        # Before debounce finishes, nothing sent yet; wait for debounce timer + card rendering to settle
        await self._wait_native_fwd_idle(-851, "filehelper")

        # Must invoke POST /forwards ONCE in `combine` mode with all 3 WeChat message IDs in order!
        self.assertEqual(len(self.daemon.forwards), 1)
        fbody, _ = self.daemon.forwards[0]
        self.assertEqual(fbody["destination"], "filehelper")
        self.assertEqual(fbody["mode"], "combine")
        self.assertEqual(fbody["sourceThreadId"], room)
        self.assertEqual(fbody["messageIds"], ["nf1", "nf2", "local1"])
        # No extra re-upload via POST /sends (only the earlier user send `local1`)
        self.assertEqual(len(self.daemon.sends), 1)

        # The 3 temporary natively-forwarded Telegram bubbles are deleted; combined card renders in filehelper (-851)!
        self.assertEqual(self.b.user.deleted[-3:], [801, 802, 803])
        fh_sent = [s for s in self.b.bot.sent if s.chat == -851]
        self.assertEqual(len(fh_sent), 1)
        card = fh_sent[0]
        self.assertEqual(getattr(card.file, "name", ""), "chat-history-card.png")
        self.assertIn("<b>我</b>（转发）：", card.kwargs.get("caption") or "")
        btn = card.kwargs["buttons"][0][0]
        self.assertIn("查看聊天记录（3 条）", btn.text)

        # Mini App serves inline image for nf2 & exact timestamps from saved history sources!
        url = btn.url if hasattr(btn, "url") else btn.type.url
        hid = url.split("startapp=h_", 1)[1]
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/history/{hid}/data", json={"initData": good_init}) as resp:
            self.assertEqual(resp.status, 200)
            payload = await resp.json()
        self.assertEqual(payload["items"][0]["timeText"], "16:10")
        self.assertEqual(payload["items"][1]["timeText"], "16:11")
        media_url = payload["items"][1]["mediaUrl"]
        self.assertTrue(media_url.startswith("/wxcall/history/"))
        async with self.http.get(f"http://127.0.0.1:{self.b.call_web.bound_port}{media_url}") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(await resp.read(), pic_png)

        # SSE `local_send` echo for `local-comb-1` does NOT duplicate the card
        await self.b.handle_event({
            "cursor": "99", "kind": "message.committed",
            "data": {"messageId": "local-comb-1", "threadId": "filehelper", "origin": "local_send", "direction": "outgoing"},
        })
        self.assertEqual(len([s for s in self.b.bot.sent if s.chat == -851]), 1)

    async def test_native_tg_forward_single_separate_followup_flush_contact_card_and_external_fallback(self):
        """Test single native forward (`separate`, keeps bubble & suppresses echo), immediate flush when followed by
        typed text, contact-card guard falling back to `separate`, and external Telegram forward regular send."""
        from datetime import datetime, timezone
        from telethon import types as tl_types

        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("wxid_bob", "Bob")
        self.b.store.link("wxid_alice", -860, "Alice")
        self.b.store.link("wxid_bob", -861, "Bob")

        self.daemon.add_message("m_txt", "wxid_alice", "原消息内容", type_=1, server="7001")
        self.daemon.add_message(
            "m_card", "wxid_alice", "", type_=42, server="7002",
            summary={"kind": "contact_card", "cardKind": "personal", "nickname": "赵六"},
        )
        await self.b.handle_event({
            "cursor": "1", "kind": "message.committed",
            "data": {"messageId": "m_txt", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        tg_txt = self.b.bot.sent[-1]
        await self.b.handle_event({
            "cursor": "2", "kind": "message.committed",
            "data": {"messageId": "m_card", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        tg_card = self.b.bot.sent[-1]

        # 1) Single native forward + immediate typed follow-up comment -> flushes forward BEFORE sending typed text!
        self.b._native_fwd_debounce = 5.0  # long debounce proves typed comment triggers immediate ordered flush
        await self.b.on_tg_message(tg_event(
            -861, 901, tg_txt.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_txt.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        self.assertEqual(len(self.daemon.forwards), 0)
        await self.b.on_tg_message(tg_event(-861, 902, "你看这条"))
        # Forward flushed first (separate mode), THEN "你看这条" sent via POST /sends!
        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "separate")
        self.assertEqual(self.daemon.forwards[0][0]["messageIds"], ["m_txt"])
        self.assertEqual(self.daemon.sends[-1][0]["text"], "你看这条")
        # Single separate forward keeps the user's bubble (not deleted) and suppresses SSE echo via add_sent
        self.assertNotIn(901, self.b.user.deleted)
        self.assertTrue(self.b.store.is_sent("wxid_bob", "960010"))

        # 2) Multi-select containing a contact card -> automatically switches to `separate` mode (never fails combine)
        self.b._native_fwd_debounce = 0.03
        await self.b.on_tg_message(tg_event(
            -861, 903, tg_txt.message,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_txt.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -861, 904, tg_card.message,
            media=tl_types.MessageMediaDocument(),
            media_uid=tg_card._media_uid,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_card.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self._wait_native_fwd_idle(-861, "wxid_bob")
        self.assertEqual(len(self.daemon.forwards), 2)
        self.assertEqual(self.daemon.forwards[1][0]["mode"], "separate")
        self.assertEqual(self.daemon.forwards[1][0]["messageIds"], ["m_txt", "m_card"])

        # 3) External Telegram forward (unrelated Telegram user id=55555) -> immediately falls back to normal send
        sends_before = len(self.daemon.sends)
        await self.b.on_tg_message(tg_event(
            -861, 905, "/not_a_cmd external tg post",
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(1700009999, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=55555),
            ),
        ))
        self.assertEqual(len(self.daemon.sends), sends_before + 1)
        self.assertEqual(self.daemon.sends[-1][0]["text"], "/not_a_cmd external tg post")
        self.assertEqual(len(self.daemon.forwards), 2)

    async def test_botapi_forward_origin_and_bot_only_native_combine_and_404_fallback(self):
        """Verify Bot API `BotIncomingMessage` / `BotSentMessage` forward_origin + file_unique_id parsing,
        bot-only native multi-forward combine + bubble cleanup, and 404 fallback for pre-3.9.0 daemons."""
        from bridge.botapi import BotApiClient, BotMessageEvent, BotSentMessage

        bot_api = BotApiClient("123:tok")
        sent_photo = BotSentMessage({
            "message_id": 50,
            "date": 1733220000,
            "chat": {"id": -1009001},
            "caption": "合同扫描件",
            "photo": [{"file_id": "f1", "file_unique_id": "UQ_CONTRACT", "width": 100, "height": 100}],
        })
        self.assertEqual(sent_photo.date, 1733220000)
        self.assertEqual(sent_photo._media_uid, "uid:UQ_CONTRACT")

        ev_fwd_user = BotMessageEvent(bot_api, {
            "message_id": 60,
            "date": 1733220100,
            "chat": {"id": -1009002, "type": "supergroup", "title": "文件传输助手"},
            "from": {"id": 999, "is_bot": False},
            "caption": "合同扫描件",
            "photo": [{"file_id": "f2", "file_unique_id": "UQ_CONTRACT", "width": 100, "height": 100}],
            "forward_origin": {
                "type": "user",
                "date": 1733220000,
                "sender_user": {"id": 777, "is_bot": True, "username": "mybot"},
            },
        })
        self.assertEqual(ev_fwd_user.message.fwd_from.origin_type, "user")
        self.assertEqual(ev_fwd_user.message.fwd_from.from_user_id, 777)
        self.assertEqual(ev_fwd_user.message.fwd_from.date, 1733220000)
        self.assertEqual(ev_fwd_user.message._media_uid, "uid:UQ_CONTRACT")

        # Wire into bot-only bridge and forward 2 messages via Bot API events
        self.b.bot_only = True
        self.b.user = None
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("wxid_alice", -1009001, "Alice")
        self.b.store.link("filehelper", -1009002, "文件传输助手")
        self.daemon.add_message("b1", "wxid_alice", "请查收合同", type_=1, server="8001")
        self.daemon.add_message("b2", "wxid_alice", "", type_=3, server="8002")

        self.b._index_tg_fwd_msg(-1009001, "bot", BotSentMessage({
            "message_id": 49, "date": 1733219999, "chat": {"id": -1009001}, "text": "请查收合同",
        }), "wxid_alice", "b1", "8001", sender_kind="bot")
        self.b._index_tg_fwd_msg(-1009001, "bot", sent_photo, "wxid_alice", "b2", "8002", sender_kind="bot")

        self.daemon.add_message(
            "local-comb-1", "filehelper", "[Chat History] Alice的聊天记录\nAlice: 请查收合同\nAlice: [media]",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="95001",
        )

        ev_fwd_text = BotMessageEvent(bot_api, {
            "message_id": 59,
            "date": 1733220099,
            "chat": {"id": -1009002, "type": "supergroup", "title": "文件传输助手"},
            "from": {"id": 999, "is_bot": False},
            "text": "请查收合同",
            "forward_origin": {
                "type": "user",
                "date": 1733219999,
                "sender_user": {"id": 777, "is_bot": True, "username": "mybot"},
            },
        })

        await self.b.on_tg_message(ev_fwd_text)
        await self.b.on_tg_message(ev_fwd_user)
        await self._wait_native_fwd_idle(-1009002, "filehelper")

        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "combine")
        self.assertEqual(self.daemon.forwards[0][0]["messageIds"], ["b1", "b2"])
        self.assertIn(59, self.b.bot.deleted)
        self.assertIn(60, self.b.bot.deleted)
        fh_cards = [s for s in self.b.bot.sent if s.chat == -1009002]
        self.assertEqual(len(fh_cards), 1)
        self.assertEqual(getattr(fh_cards[0].file, "name", ""), "chat-history-card.png")

        # Pre-3.9.0 daemon returning 404 on POST /forwards falls back seamlessly to regular send without deleting bubble
        self.daemon.forward_error = (404, "not_found")
        sends_before = len(self.daemon.sends)
        ev_fwd_404 = BotMessageEvent(bot_api, {
            "message_id": 61,
            "date": 1733220200,
            "chat": {"id": -1009002, "type": "supergroup", "title": "文件传输助手"},
            "from": {"id": 999, "is_bot": False},
            "text": "请查收合同",
            "forward_origin": {
                "type": "user",
                "date": 1733219999,
                "sender_user": {"id": 777, "is_bot": True, "username": "mybot"},
            },
        })
        await self.b.on_tg_message(ev_fwd_404)
        await self._wait_native_fwd_idle(-1009002, "filehelper")
        self.assertEqual(len(self.daemon.sends), sends_before + 1)
        self.assertEqual(self.daemon.sends[-1][0]["text"], "请查收合同")
        self.assertNotIn(61, self.b.bot.deleted)
        await bot_api.disconnect()

    async def test_native_tg_forward_single_history_card_restores_button_and_disambiguates_text(self):
        """Forwarding a single 49/19 chat-history card natively restores its Mini App button in the target chat;
        identical text sent at the same second in two chats is disambiguated by sibling messages in the same batch."""
        from datetime import datetime, timezone
        from telethon import types as tl_types

        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_thread("wxid_charlie", "Charlie")
        self.daemon.add_thread("filehelper", "文件传输助手", kind="direct")
        self.b.store.link("wxid_alice", -870, "Alice")
        self.b.store.link("wxid_charlie", -871, "Charlie")
        self.b.store.link("filehelper", -872, "文件传输助手")

        # 1) Single 49/19 chat-history card natively forwarded to filehelper restores its Mini App button
        self.daemon.add_message(
            "m_hist_orig", "wxid_alice",
            "[Chat History] 讨论记录\nAlice: 第一点\nBob: 第二点",
            type_=49, appMessageType=19, sender="wxid_alice", server="8101",
        )
        await self.b.handle_event({
            "cursor": "1", "kind": "message.committed",
            "data": {"messageId": "m_hist_orig", "threadId": "wxid_alice", "origin": "live", "direction": "incoming"},
        })
        tg_hist_card = self.b.bot.sent[-1]
        self.daemon.add_message(
            "local-fwd-1-0", "filehelper",
            "[Chat History] 讨论记录\nAlice: 第一点\nBob: 第二点",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="960010",
        )
        await self.b.on_tg_message(tg_event(
            -872, 950, tg_hist_card.message,
            media=tl_types.MessageMediaDocument(),
            media_uid=tg_hist_card._media_uid,
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(tg_hist_card.date, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self._wait_native_fwd_idle(-872, "filehelper")
        self.assertEqual(len(self.daemon.forwards), 1)
        self.assertEqual(self.daemon.forwards[0][0]["mode"], "separate")
        self.assertIn(950, self.b.user.deleted)
        fh_card = [s for s in self.b.bot.sent if s.chat == -872][-1]
        self.assertEqual(getattr(fh_card.file, "name", ""), "chat-history-card.png")
        self.assertIn("查看聊天记录（2 条）", fh_card.kwargs["buttons"][0][0].text)

        # 2) Same text "收到" sent at identical timestamp in Alice & Charlie -> disambiguated by Alice sibling!
        same_ts = 1733229999
        self.daemon.add_message("m_dup_a", "wxid_alice", "收到", type_=1, server="8201")
        self.daemon.add_message("m_dup_c", "wxid_charlie", "收到", type_=1, server="8202")
        self.daemon.add_message("m_uniq_a", "wxid_alice", "周三下午三点开会", type_=1, server="8203")
        from bridge.forwards import _normalize_fwd_text_hash
        self.b.store.index_tg_forward(
            -870, "bot", 301, tg_date=same_ts, sender_kind="bot",
            text_hash=_normalize_fwd_text_hash("收到"), wx_thread="wxid_alice", wx_msg="m_dup_a", wx_server="8201",
        )
        self.b.store.index_tg_forward(
            -871, "bot", 302, tg_date=same_ts, sender_kind="bot",
            text_hash=_normalize_fwd_text_hash("收到"), wx_thread="wxid_charlie", wx_msg="m_dup_c", wx_server="8202",
        )
        self.b.store.index_tg_forward(
            -870, "bot", 303, tg_date=same_ts + 1, sender_kind="bot",
            text_hash=_normalize_fwd_text_hash("周三下午三点开会"), wx_thread="wxid_alice", wx_msg="m_uniq_a", wx_server="8203",
        )
        self.daemon.add_message(
            "local-comb-2", "filehelper",
            "[Chat History] Alice的聊天记录\nAlice: 收到\nAlice: 周三下午三点开会",
            type_=49, appMessageType=19, direction="outgoing", sender="wxid_self", server="95002",
        )
        await self.b.on_tg_message(tg_event(
            -872, 951, "收到",
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(same_ts, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self.b.on_tg_message(tg_event(
            -872, 952, "周三下午三点开会",
            fwd_from=tl_types.MessageFwdHeader(
                date=datetime.fromtimestamp(same_ts + 1, tz=timezone.utc),
                from_id=tl_types.PeerUser(user_id=777),
            ),
        ))
        await self._wait_native_fwd_idle(-872, "filehelper")
        self.assertEqual(len(self.daemon.forwards), 2)
        self.assertEqual(self.daemon.forwards[1][0]["mode"], "combine")
        self.assertEqual(self.daemon.forwards[1][0]["messageIds"], ["m_dup_a", "m_uniq_a"])


if __name__ == "__main__":
    unittest.main()

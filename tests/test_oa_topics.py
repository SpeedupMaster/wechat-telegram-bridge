"""Tests for official-accounts-only forum topics and strict OA vs normal-group isolation."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from bridge.config import ENV, BridgeConfig, Config, TelegramConfig, WeChatConfig, load_config
from bridge.core import Bridge
from tests.fakes import (
    OA_FORUM,
    OWNER,
    FakeDaemon,
    FakeForumBot,
    FakeUser,
    _CallbackEvent,
    forum_event,
    tg_event,
)


class OfficialAccountConfigAndIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.b = await self.make_bridge(bridge_official_accounts=True, official_accounts_forum_chat=OA_FORUM)

    async def make_bridge(self, **bridge_kw):
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
            BridgeConfig(create_interval_seconds=0, sync_avatar=True, **bridge_kw),
            Path(self.tmp.name) / "config.toml",
        )
        b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeForumBot())
        await b.wx.http.aclose()
        b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        b.wx._poll_initial_delay = 0.0
        b.wx._avatar_poll_interval = 0.0
        b.bot_me = SimpleNamespace(username="mybot", id=1)
        b.bot_input = "bot_in"
        b.owner_id = OWNER
        b.tg_ready.set()
        b.wx_ready = True
        await b.wx.resolve_account()
        return b

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def event(self, mid, tid, direction="incoming"):
        await self.b.handle_event({
            "cursor": "1",
            "kind": "message.committed",
            "data": {"messageId": mid, "threadId": tid, "origin": "live", "direction": direction},
        })

    def test_global_topics_mode_and_forum_chat_removed_from_config(self):
        self.assertNotIn("BRIDGE_MODE", ENV)
        self.assertNotIn("TG_FORUM_CHAT", ENV)
        self.assertFalse(hasattr(BridgeConfig(), "mode"))
        self.assertFalse(hasattr(BridgeConfig(), "forum_chat"))
        base_env = {"TG_API_ID": "1", "TG_API_HASH": "h", "TG_BOT_TOKEN": "1:b", "WECHAT_TOKEN": "wx"}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            for key, val in (("mode", '"topics"'), ("forum_chat", "-100123456")):
                p = Path(td) / f"{key}.toml"
                p.write_text(f"[bridge]\n{key} = {val}\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "unknown keys"):
                    load_config(p, base_env)

    async def test_unset_oa_forum_never_falls_back_to_normal_groups(self):
        await self.b.close()
        self.b.store.db.close()
        self.b = await self.make_bridge(bridge_official_accounts=True, official_accounts_forum_chat=0)
        self.assertIsNone(self.b.oa_forum_chat)

        # Even if a legacy `threads` row exists for gh_legacy, OA never resolves to a normal group
        self.b.store.link("gh_legacy", -599, "Legacy OA Group")
        self.assertIsNone(self.b._dest_for_thread("gh_legacy"))
        self.assertNotIn("gh_legacy", dict((wx, where) for wx, _, where in self.b._link_rows()))

        self.daemon.add_thread("gh_news", "Daily News")
        self.daemon.threads["gh_news"]["classification"] = {"category": "business"}
        self.daemon.add_thread("newsapp", "Tencent News")
        self.daemon.threads["newsapp"]["classification"] = {"category": "business"}
        self.daemon.add_message("o1", "gh_news", "morning brief")
        self.daemon.add_message("o2", "newsapp", "breaking")

        await self.event("o1", "gh_news")
        await self.event("o2", "newsapp")

        # Zero normal groups created; owner notified once (rate-limited) to set /oaforum
        self.assertEqual(self.b.user.created, [])
        self.assertIsNone(self.b.store.chat_for_thread("gh_news"))
        self.assertIsNone(self.b.store.chat_for_thread("newsapp"))
        self.assertIsNone(self.b.store.topic_for_thread("gh_news"))
        warnings = [s for s in self.b.bot.sent if s.chat == OWNER]
        self.assertEqual(len(warnings), 1)
        self.assertIn("/oaforum", warnings[0].text)

        # /open and /find open_wx callback on an official account when oa_forum_chat is unset never create a normal group
        replies = []
        reply_kws = []

        async def reply(t, **kw):
            replies.append(t)
            reply_kws.append(kw)

        await self.b.on_bot_command(SimpleNamespace(raw_text="/open gh_news", reply=reply))
        self.assertEqual(self.b.user.created, [])
        self.assertIsNone(self.b.store.chat_for_thread("gh_news"))
        self.assertIn("无法建立 Telegram 话题", replies[-1])

        await self.b.on_bot_command(SimpleNamespace(raw_text="/find gh_news", reply=reply))
        btn = reply_kws[-1]["buttons"][0][0]
        btn_data = btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data
        cb = _CallbackEvent(OWNER, btn_data)
        await self.b.on_bot_callback(cb)
        self.assertEqual(self.b.user.created, [])
        self.assertIsNone(self.b.store.chat_for_thread("gh_news"))
        self.assertIn("无法建立 Telegram 话题", cb.edits[-1][0])

    async def test_link_strictly_separates_official_accounts_and_normal_chats(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_thread("gh_news", "Daily News")
        self.daemon.threads["gh_news"]["classification"] = {"category": "business"}

        # 1) Normal group /link rejects official account
        await self.b.on_tg_unlinked_command(tg_event(-501, 8100, "/link gh_news"))
        self.assertIsNone(self.b.store.chat_for_thread("gh_news"))
        self.assertIn("/oaforum", self.b.bot.sent[-1].text)

        # 2) Private `/link gh_news -501` rejects binding OA to a standalone group
        replies = []

        async def reply(t, **kw):
            replies.append(t)

        await self.b.on_bot_command(SimpleNamespace(raw_text="/link gh_news -501", reply=reply))
        self.assertIsNone(self.b.store.chat_for_thread("gh_news"))
        self.assertIn("/oaforum", replies[-1])

        # 3) OA forum topic `/link wxid_bob` rejects binding a normal chat into OA_FORUM
        await self.b.on_forum_message(forum_event(OA_FORUM, 8101, "/link wxid_bob", topic=777))
        self.assertIsNone(self.b.store.topic_for_thread("wxid_bob"))
        self.assertIn("专用话题群", self.b.bot.sent[-1].text)

        # 4) Valid bindings still succeed on their respective sides
        await self.b.on_tg_unlinked_command(tg_event(-501, 8102, "/link wxid_bob"))
        self.assertEqual(self.b.store.chat_for_thread("wxid_bob"), -501)
        await self.b.on_forum_message(forum_event(OA_FORUM, 8103, "/link gh_news", topic=777))
        self.assertEqual(self.b.store.topic_for_thread("gh_news"), (OA_FORUM, 777))

    async def test_groups_mode_routes_official_accounts_to_dedicated_forum_topics(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_thread("gh_news", "Daily News")
        self.daemon.threads["gh_news"]["classification"] = {"category": "business"}
        self.daemon.add_thread("newsapp", "Tencent News")
        self.daemon.threads["newsapp"]["classification"] = {"category": "business"}
        self.daemon.add_message("m1", "wxid_bob", "hi bob")
        self.daemon.add_message("o1", "gh_news", "morning brief")
        self.daemon.add_message("o2", "newsapp", "breaking")

        await self.event("m1", "wxid_bob")
        await self.event("o1", "gh_news")
        await self.event("o2", "newsapp")

        self.assertEqual(self.b.user.created, ["Bob"])
        bob_chat = self.b.store.chat_for_thread("wxid_bob")
        self.assertIsNotNone(bob_chat)
        self.assertIsNone(self.b.store.chat_for_thread("gh_news"))
        self.assertIsNone(self.b.store.chat_for_thread("newsapp"))

        news_dest = self.b.store.topic_for_thread("gh_news")
        app_dest = self.b.store.topic_for_thread("newsapp")
        self.assertIsNotNone(news_dest)
        self.assertIsNotNone(app_dest)
        self.assertEqual(news_dest[0], OA_FORUM)
        self.assertEqual(app_dest[0], OA_FORUM)
        self.assertNotEqual(news_dest[1], app_dest[1])
        self.assertEqual(
            self.b.bot.topics,
            {news_dest[1]: ("Daily News", 0xFFD67E), app_dest[1]: ("Tencent News", 0xFFD67E)},
        )
        self.assertNotIn("gh_news", self.daemon.avatar_refreshed)
        self.assertNotIn("newsapp", self.daemon.avatar_refreshed)

        oa_msgs = [(s.text, s.kwargs.get("reply_to")) for s in self.b.bot.sent if s.chat == OA_FORUM]
        self.assertEqual(oa_msgs, [("morning brief", news_dest[1]), ("breaking", app_dest[1])])
        self.assertNotIn(news_dest[1], self.b.bot.deleted)
        self.assertNotIn(app_dest[1], self.b.bot.deleted)

        rows = dict((wx, where) for wx, _, where in self.b._link_rows())
        self.assertEqual(rows["wxid_bob"], str(bob_chat))
        self.assertEqual(rows["gh_news"], f"{OA_FORUM}#{news_dest[1]}")
        self.assertEqual(rows["newsapp"], f"{OA_FORUM}#{app_dest[1]}")
        replies = []

        async def reply(t, **kw):
            replies.append(t)

        await self.b.on_bot_command(SimpleNamespace(raw_text="/status", reply=reply))
        self.assertIn(f"公众号话题群：<code>{OA_FORUM}</code>", replies[-1])

    async def test_oa_topic_reply_commands_rename_delete_and_no_double_link(self):
        self.daemon.add_thread("gh_news", "Daily News")
        self.daemon.threads["gh_news"]["classification"] = {"category": "business"}
        self.daemon.add_message("o1", "gh_news", "push 1", server="501")
        await self.event("o1", "gh_news")
        topic = self.b.store.topic_for_thread("gh_news")[1]
        bridged = self.b.bot.sent[-1].id

        await self.b.on_forum_message(forum_event(OA_FORUM, 9500, "关键词", topic=topic))
        self.assertEqual(self.daemon.sends[-1][0]["threadId"], "gh_news")
        self.assertEqual(self.daemon.sends[-1][0]["text"], "关键词")
        await self.b.on_forum_message(forum_event(OA_FORUM, 9501, "回复", topic=topic, reply_to=bridged))
        self.assertEqual(self.daemon.sends[-1][0]["quote"], {"messageId": "o1", "serverId": "501"})

        self.b._cmd_notice_ttl = 0.01
        await self.b.on_forum_message(forum_event(OA_FORUM, 9502, "/avatar", topic=topic))
        refused_avatar = self.b.bot.sent[-1]
        self.assertIn("话题不支持设置头像", refused_avatar.text)
        self.assertNotIn(9502, self.b.user.deleted)
        self.assertNotIn(9502, self.b.bot.deleted)
        await asyncio.sleep(0.05)
        self.assertNotIn(refused_avatar.id, self.b.bot.deleted)

        self.daemon.threads["gh_news"]["displayName"] = "Daily News Pro"
        await self.b.on_forum_message(forum_event(OA_FORUM, 9503, "/rename", topic=topic))
        self.assertEqual(self.b.bot.topic_edits, [(topic, "Daily News Pro")])
        self.assertIn(self.b.bot.service_msg_ids[-1], self.b.bot.deleted)
        self.assertIn(9503, self.b.user.deleted)
        oa_rename_reply = self.b.bot.sent[-1]
        self.assertIn("已更新话题标题", oa_rename_reply.text)
        self.assertEqual(oa_rename_reply.kwargs.get("reply_to"), topic)
        await asyncio.sleep(0.05)
        self.assertIn(oa_rename_reply.id, self.b.bot.deleted)

        before = len(self.b.bot.sent)
        await self.b.on_tg_unlinked_command(forum_event(OA_FORUM, 9504, "/link gh_news", topic=topic))
        self.assertEqual(len(self.b.bot.sent), before)

        self.b.bot.deleted_topics.add(topic)
        self.daemon.add_message("o2", "gh_news", "push 2")
        await self.event("o2", "gh_news")
        new_topic = self.b.store.topic_for_thread("gh_news")[1]
        self.assertNotEqual(new_topic, topic)
        self.assertEqual((self.b.bot.sent[-1].text, self.b.bot.sent[-1].kwargs["reply_to"]), ("push 2", new_topic))

        await self.b.on_forum_message(forum_event(OA_FORUM, 9505, "/unlink", topic=new_topic))
        self.assertIsNone(self.b.store.topic_for_thread("gh_news"))
        await self.b.on_forum_message(forum_event(OA_FORUM, 9506, "/link gh_news", topic=777))
        self.assertEqual(self.b.store.topic_for_thread("gh_news"), (OA_FORUM, 777))
        self.assertIsNone(self.b.store.chat_for_thread("gh_news"))

    async def test_oaforum_command_and_open_noun(self):
        await self.b.on_forum_message(forum_event(-1009000000003, 9600, "/oaforum"))
        self.assertIn("TG_OA_FORUM_CHAT", self.b.bot.sent[-1].text)

        self.b.cfg.bridge.official_accounts_forum_chat = 0
        self.b.cfg.bridge.bridge_official_accounts = False
        await self.b.on_forum_message(forum_event(-1009000000003, 9601, "/oaforum", is_forum=False))
        self.assertIn("还没有开启「话题」", self.b.bot.sent[-1].text)
        await self.b.on_forum_message(forum_event(-1009000000003, 9602, "/oaforum"))
        self.assertEqual(
            (self.b.oa_forum_chat, self.b.store.get("oa_forum_chat")),
            (-1009000000003, "-1009000000003"),
        )
        self.assertIn("BRIDGE_OFFICIAL_ACCOUNTS=true", self.b.bot.sent[-1].text)

        # Reject /oaforum inside a chat already bound to a normal WeChat conversation
        self.b.store.link("wxid_bound", -603, "Bound Chat")
        await self.b.on_forum_message(forum_event(-603, 9604, "/oaforum", is_forum=True))
        self.assertIn("当前已绑定到一个普通微信会话", self.b.bot.sent[-1].text)

        self.daemon.add_thread("gh_news", "Daily News")
        self.daemon.threads["gh_news"]["classification"] = {"category": "business"}
        self.daemon.add_thread("wxid_bob", "Bob")
        replies = []

        async def reply(t, **kw):
            replies.append(t)

        await self.b.on_bot_command(SimpleNamespace(raw_text="/open gh_news", reply=reply))
        self.assertIn("已建话题", replies[-1])
        self.assertEqual(self.b.store.topic_for_thread("gh_news")[0], -1009000000003)
        await self.b.on_bot_command(SimpleNamespace(raw_text="/open wxid_bob", reply=reply))
        self.assertIn("已建群", replies[-1])
        self.assertIsNotNone(self.b.store.chat_for_thread("wxid_bob"))

        await self.b.on_forum_message(forum_event(-1009000000003, 9603, "/oaforum off"))
        self.assertIsNone(self.b.oa_forum_chat)
        self.assertEqual(self.b.store.get("oa_forum_chat"), "")

    async def test_non_gh_business_account_fail_closed_and_legacy_threads_ignored(self):
        await self.b.close()
        self.b.store.db.close()
        self.b = await self.make_bridge(bridge_official_accounts=True, official_accounts_forum_chat=0)

        # 1) Legacy `threads` row for non-gh_* business account `newsapp` must be ignored by /find and /open
        self.b.store.link("newsapp", -588, "Legacy News Group")
        self.daemon.add_thread("newsapp", "Tencent News")
        self.daemon.threads["newsapp"]["classification"] = {"category": "business"}

        replies, reply_kws = [], []

        async def reply(t, **kw):
            replies.append(t)
            reply_kws.append(kw)

        await self.b.on_bot_command(SimpleNamespace(raw_text="/find newsapp", reply=reply))
        self.assertNotIn("已建", replies[-1])
        btn = reply_kws[-1]["buttons"][0][0]
        self.assertIn("➕ 建话题", btn.text)

        await self.b.on_bot_command(SimpleNamespace(raw_text="/open newsapp", reply=reply))
        self.assertEqual(self.b.user.created, [])
        self.assertIn("无法建立 Telegram 话题", replies[-1])

        # 2) Contact-only non-gh_* business account `wxid_biz_svc` (no /threads/{id} entry) must not open or link as normal group
        self.daemon.contacts["wxid_biz_svc"] = {
            "id": "wxid_biz_svc",
            "displayName": "Service Account",
            "classification": {"category": "business"},
        }
        await self.b.on_bot_command(SimpleNamespace(raw_text="/open wxid_biz_svc", reply=reply))
        self.assertEqual(self.b.user.created, [])
        self.assertIsNone(self.b.store.chat_for_thread("wxid_biz_svc"))
        self.assertIn("无法建立 Telegram 话题", replies[-1])

        await self.b.on_tg_unlinked_command(tg_event(-501, 9701, "/link wxid_biz_svc"))
        self.assertIsNone(self.b.store.chat_for_thread("wxid_biz_svc"))
        self.assertIn("/oaforum", self.b.bot.sent[-1].text)

        await self.b.on_bot_command(SimpleNamespace(raw_text="/link wxid_biz_svc -501", reply=reply))
        self.assertIsNone(self.b.store.chat_for_thread("wxid_biz_svc"))
        self.assertIn("/oaforum", replies[-1])

        # 3) Unverifiable non-gh_* ID (404 in both threads and contacts) fails closed on /link
        self.daemon.missing_contacts.add("unknown_acct")
        await self.b.on_bot_command(SimpleNamespace(raw_text="/link unknown_acct -501", reply=reply))
        self.assertIsNone(self.b.store.chat_for_thread("unknown_acct"))

    async def test_oa_forum_help_uses_dedicated_oa_topic_help(self):
        self.daemon.add_thread("gh_news", "Daily News")
        self.daemon.threads["gh_news"]["classification"] = {"category": "business"}
        self.daemon.add_message("o1", "gh_news", "hello oa")
        await self.event("o1", "gh_news")
        topic = self.b.store.topic_for_thread("gh_news")[1]

        # Bound OA topic /help
        await self.b.on_forum_message(forum_event(OA_FORUM, 9801, "/help", topic=topic))
        bound_help = self.b.bot.sent[-1].text
        self.assertIn("公众号/服务号专用话题群", bound_help)
        self.assertIn("/oaforum off", bound_help)
        self.assertIn("/rename", bound_help)
        self.assertNotIn("/jielong", bound_help)
        self.assertNotIn("/invite", bound_help)

        # Unbound OA topic /help
        await self.b.on_forum_message(forum_event(OA_FORUM, 9802, "/help", topic=888))
        unbound_help = self.b.bot.sent[-1].text
        self.assertIn("公众号/服务号专用话题群", unbound_help)
        self.assertIn("/oaforum off", unbound_help)
        self.assertNotIn("/jielong", unbound_help)


if __name__ == "__main__":
    unittest.main()

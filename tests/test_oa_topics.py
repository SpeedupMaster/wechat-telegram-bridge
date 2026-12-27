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
)


class OfficialAccountConfigAndIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.b = await self.make_bridge(official_accounts_forum_chat=OA_FORUM)

    async def make_bridge(self, **bridge_kw):
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
            BridgeConfig(**bridge_kw),
            Path(self.tmp.name) / "config.toml",
        )
        b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeForumBot())
        b._create_interval_seconds = 0.0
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
        self.b = await self.make_bridge(official_accounts_forum_chat=0)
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

        # open_wx callback on an official account when oa_forum_chat is unset never creates a normal group
        tok = self.b._make_ui_token({
            "action": "open_wx", "wx_id": "gh_news", "name": "Daily News",
            "kind": "direct", "classification": {"category": "business"},
        })
        cb = _CallbackEvent(OWNER, tok)
        await self.b.on_bot_callback(cb)
        self.assertEqual(self.b.user.created, [])
        self.assertIsNone(self.b.store.chat_for_thread("gh_news"))
        self.assertIn("无法建立 Telegram 话题", cb.edits[-1][0])

    async def test_link_strictly_separates_official_accounts_and_normal_chats(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_thread("gh_news", "Daily News")
        self.daemon.threads["gh_news"]["classification"] = {"category": "business"}

        replies = []

        async def reply(t, **kw):
            replies.append(t)

        # 1) Private `/link gh_news -501` rejects binding OA to a standalone group
        await self.b.on_bot_command(SimpleNamespace(raw_text="/link gh_news -501", reply=reply))
        self.assertIsNone(self.b.store.chat_for_thread("gh_news"))
        self.assertIn("/oaforum", replies[-1])

        # 2) Private `/link wxid_bob <OA_FORUM>` rejects binding a normal chat to the OA forum chat
        await self.b.on_bot_command(SimpleNamespace(raw_text=f"/link wxid_bob {OA_FORUM}", reply=reply))
        self.assertIsNone(self.b.store.chat_for_thread("wxid_bob"))
        self.assertIn("公众号话题群", replies[-1])

        # 3) Valid private `/link wxid_bob -501` succeeds
        await self.b.on_bot_command(SimpleNamespace(raw_text="/link wxid_bob -501", reply=reply))
        self.assertEqual(self.b.store.chat_for_thread("wxid_bob"), -501)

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

        self.b.bot.deleted_topics.add(topic)
        self.daemon.add_message("o2", "gh_news", "push 2")
        await self.event("o2", "gh_news")
        new_topic = self.b.store.topic_for_thread("gh_news")[1]
        self.assertNotEqual(new_topic, topic)
        self.assertEqual((self.b.bot.sent[-1].text, self.b.bot.sent[-1].kwargs["reply_to"]), ("push 2", new_topic))

        await self.b.on_forum_message(forum_event(OA_FORUM, 9505, "/unlink", topic=new_topic))
        self.assertIsNone(self.b.store.topic_for_thread("gh_news"))
        self.assertIsNone(self.b.store.chat_for_thread("gh_news"))

    async def test_oaforum_command_and_open_noun(self):
        await self.b.on_forum_message(forum_event(-1009000000003, 9600, "/oaforum"))
        self.assertIn("official_accounts_forum_chat", self.b.bot.sent[-1].text)

        self.b.cfg.bridge.official_accounts_forum_chat = 0
        await self.b.on_forum_message(forum_event(-1009000000003, 9601, "/oaforum", is_forum=False))
        self.assertIn("还没有开启「话题」", self.b.bot.sent[-1].text)
        await self.b.on_forum_message(forum_event(-1009000000003, 9602, "/oaforum"))
        self.assertEqual(
            (self.b.oa_forum_chat, self.b.store.get("oa_forum_chat")),
            (-1009000000003, "-1009000000003"),
        )
        self.assertIn("公众号/服务号专用话题群", self.b.bot.sent[-1].text)

        # Reject /oaforum inside a chat already bound to a normal WeChat conversation
        self.b.store.link("wxid_bound", -603, "Bound Chat")
        await self.b.on_forum_message(forum_event(-603, 9604, "/oaforum", is_forum=True))
        self.assertIn("当前已绑定到一个普通微信会话", self.b.bot.sent[-1].text)

        self.daemon.add_thread("gh_news", "Daily News")
        self.daemon.threads["gh_news"]["classification"] = {"category": "business"}
        self.daemon.add_thread("wxid_bob", "Bob")

        cb_oa = _CallbackEvent(OWNER, self.b._make_ui_token({
            "action": "open_wx", "wx_id": "gh_news", "name": "Daily News",
            "kind": "direct", "classification": {"category": "business"},
        }))
        await self.b.on_bot_callback(cb_oa)
        self.assertIn("已建立 Telegram 话题", cb_oa.edits[-1][0])
        self.assertEqual(self.b.store.topic_for_thread("gh_news")[0], -1009000000003)

        cb_bob = _CallbackEvent(OWNER, self.b._make_ui_token({
            "action": "open_wx", "wx_id": "wxid_bob", "name": "Bob", "kind": "direct",
        }))
        await self.b.on_bot_callback(cb_bob)
        self.assertIn("已建立 Telegram 群", cb_bob.edits[-1][0])
        self.assertIsNotNone(self.b.store.chat_for_thread("wxid_bob"))

        await self.b.on_forum_message(forum_event(-1009000000003, 9603, "/oaforum off"))
        self.assertIsNone(self.b.oa_forum_chat)
        self.assertEqual(self.b.store.get("oa_forum_chat"), "")

    async def test_non_gh_business_account_fail_closed_and_legacy_threads_ignored(self):
        await self.b.close()
        self.b.store.db.close()
        self.b = await self.make_bridge(official_accounts_forum_chat=0)

        # 1) Legacy `threads` row for non-gh_* business account `newsapp` must be ignored by _dest_for_thread & open_wx
        self.b.store.link("newsapp", -588, "Legacy News Group")
        self.daemon.add_thread("newsapp", "Tencent News")
        self.daemon.threads["newsapp"]["classification"] = {"category": "business"}

        replies = []

        async def reply(t, **kw):
            replies.append(t)

        self.assertIsNone(self.b._dest_for_thread("newsapp", self.daemon.threads["newsapp"]))
        self.assertEqual(self.b._thread_noun("newsapp", self.daemon.threads["newsapp"]), "话题")

        cb_news = _CallbackEvent(OWNER, self.b._make_ui_token({
            "action": "open_wx", "wx_id": "newsapp", "name": "Tencent News",
            "kind": "direct", "classification": {"category": "business"},
        }))
        await self.b.on_bot_callback(cb_news)
        self.assertEqual(self.b.user.created, [])
        self.assertIn("无法建立 Telegram 话题", cb_news.edits[-1][0])

        # 2) Contact-only non-gh_* business account `wxid_biz_svc` (no /threads/{id} entry) must not open or link as normal group
        self.daemon.contacts["wxid_biz_svc"] = {
            "id": "wxid_biz_svc",
            "displayName": "Service Account",
            "classification": {"category": "business"},
        }
        cb_biz = _CallbackEvent(OWNER, self.b._make_ui_token({
            "action": "open_wx", "wx_id": "wxid_biz_svc", "name": "Service Account", "kind": "direct",
        }))
        await self.b.on_bot_callback(cb_biz)
        self.assertEqual(self.b.user.created, [])
        self.assertIsNone(self.b.store.chat_for_thread("wxid_biz_svc"))
        self.assertIn("无法建立 Telegram 话题", cb_biz.edits[-1][0])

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

    async def test_oa_article_push_uses_raw_official_cover_photo_and_native_caption(self):
        import io
        from unittest import mock
        from PIL import Image
        from bridge.wechat import APP

        def _make_img(w: int, h: int, color: tuple[int, int, int], fmt: str = "PNG") -> bytes:
            im = Image.new("RGB", (w, h), color)
            buf = io.BytesIO()
            im.save(buf, fmt)
            return buf.getvalue()

        wide_official_jpg = _make_img(900, 383, (22, 165, 108), "JPEG")
        wide_official_webp = _make_img(900, 383, (30, 110, 210), "WEBP")
        wide_local_thumb = _make_img(470, 200, (240, 120, 40), "PNG")
        small_square_thumb = _make_img(120, 120, (120, 120, 120), "PNG")

        self.daemon.add_thread("gh_gzbdb", "广州本地宝")
        self.daemon.threads["gh_gzbdb"]["classification"] = {"category": "business"}
        self.daemon.add_thread("wxid_friend", "Alice")
        self.b.store.link("wxid_friend", -701, "Alice")

        # 1) OA push carrying summary.items[0].coverUrl sends raw JPEG cover + native Telegram HTML caption
        self.daemon.add_message(
            "oa_push_1",
            "gh_gzbdb",
            "[Link] 广州一批好岗位正在招人！",
            type_=APP,
            appMessageType=5,
            link={
                "title": "广州一批好岗位正在招人！",
                "description": "好岗推荐！",
                "url": "https://mp.weixin.qq.com/s/gz-job-1",
            },
            summary={
                "kind": "official_account_articles",
                "accountName": "广州本地宝",
                "accountId": "gh_gzbdb",
                "items": [{
                    "index": 0,
                    "title": "广州一批好岗位正在招人！",
                    "digest": "好岗推荐！",
                    "url": "https://mp.weixin.qq.com/s/gz-job-1",
                    "coverUrl": "https://mmbiz.qpic.cn/sz_mmbiz_jpg/demo-cover-1/0?wx_fmt=jpeg",
                }],
            },
        )
        with (
            mock.patch.object(self.b, "_fetch_oa_cover_bytes", new=mock.AsyncMock(return_value=wide_official_jpg)) as mock_fetch,
            mock.patch("bridge.cards.render_link_card", return_value=_make_img(800, 240, (255, 255, 255))) as mock_link_card,
        ):
            await self.event("oa_push_1", "gh_gzbdb")
            mock_fetch.assert_awaited_once_with(
                "https://mmbiz.qpic.cn/sz_mmbiz_jpg/demo-cover-1/0?wx_fmt=jpeg",
                referer="https://mp.weixin.qq.com/s/gz-job-1",
            )
            mock_link_card.assert_not_called()

        sent1 = self.b.bot.sent[-1]
        self.assertIsNotNone(sent1.file)
        self.assertEqual(getattr(sent1.file, "name", ""), "oa-cover.jpg")
        self.assertEqual(sent1.file.getvalue(), wide_official_jpg)
        cap1 = sent1.kwargs.get("caption") or ""
        self.assertIn("<b>广州一批好岗位正在招人！</b>", cap1)
        self.assertIn("好岗推荐！", cap1)
        self.assertIsNotNone(sent1.kwargs.get("buttons"))

        # 2) WebP official cover from official_accounts_feed transcodes to JPEG photo (never sent as sticker),
        #    and multi-article push renders title + digest + blank line + secondary articles in one native caption.
        self.daemon.add_message(
            "oa_push_2",
            "gh_gzbdb",
            "[Link] 12月28日起，广州坐高铁有新变化！",
            type_=APP,
            appMessageType=5,
            link={
                "title": "12月28日起，广州坐高铁有新变化！",
                "description": "关注最新调图",
                "url": "https://mp.weixin.qq.com/s/gz-rail-2",
            },
            summary={
                "kind": "official_account_articles",
                "accountName": "广州本地宝",
                "accountId": "gh_gzbdb",
                "totalCount": 2,
                "items": [
                    {
                        "index": 0,
                        "title": "12月28日起，广州坐高铁有新变化！",
                        "digest": "关注最新调图",
                        "url": "https://mp.weixin.qq.com/s/gz-rail-2",
                    },
                    {
                        "index": 1,
                        "title": "次条：飘雪打卡地",
                        "url": "https://mp.weixin.qq.com/s/gz-snow-2",
                    },
                ],
            },
        )
        feed_payload = {
            "items": [{
                "messageId": "oa_push_2",
                "accountId": "gh_gzbdb",
                "articles": [{
                    "index": 0,
                    "title": "12月28日起，广州坐高铁有新变化！",
                    "url": "https://mp.weixin.qq.com/s/gz-rail-2",
                    "coverUrl": "https://mmbiz.qpic.cn/sz_mmbiz_jpg/demo-rail-2/0?wx_fmt=webp",
                }],
            }],
            "nextCursor": None,
        }
        with (
            mock.patch.object(self.b.wx, "official_accounts_feed", new=mock.AsyncMock(return_value=feed_payload)) as mock_feed,
            mock.patch.object(self.b, "_fetch_oa_cover_bytes", new=mock.AsyncMock(return_value=wide_official_webp)),
            mock.patch("bridge.cards.render_link_card") as mock_link_card2,
        ):
            await self.event("oa_push_2", "gh_gzbdb")
            mock_feed.assert_awaited_once()
            mock_link_card2.assert_not_called()

        sent2 = self.b.bot.sent[-1]
        self.assertEqual(getattr(sent2.file, "name", ""), "oa-cover.jpg")
        self.assertTrue(sent2.file.getvalue().startswith(b"\xff\xd8\xff"))
        cap2 = sent2.kwargs.get("caption") or ""
        self.assertIn("<b>12月28日起，广州坐高铁有新变化！</b>\n关注最新调图\n\n📰 <b>本期同推（共 2 篇）</b>", cap2)
        self.assertIn("次条：飘雪打卡地", cap2)

        # 3) When remote coverUrl fetch fails:
        #    (a) wide local thumbnail still sends as raw photo + native caption;
        #    (b) tiny/square local thumbnail falls back to compact render_link_card.
        self.daemon.add_message(
            "oa_push_3",
            "gh_gzbdb",
            "[Link] 飘雪打卡地",
            type_=APP,
            appMessageType=5,
            link={
                "title": "飘雪打卡地",
                "description": "太好玩了！",
                "url": "https://mp.weixin.qq.com/s/gz-snow-3",
                "coverUrl": "https://mmbiz.qpic.cn/sz_mmbiz_jpg/broken-cover/0",
            },
            summary={
                "kind": "official_account_articles",
                "accountName": "广州本地宝",
                "accountId": "gh_gzbdb",
                "items": [],
            },
        )
        with (
            mock.patch.object(self.b, "_fetch_oa_cover_bytes", new=mock.AsyncMock(return_value=None)),
            mock.patch.object(self.b.wx, "download_link_thumbnail", new=mock.AsyncMock(return_value=wide_local_thumb)),
            mock.patch("bridge.cards.render_link_card") as mock_link_card3,
        ):
            await self.event("oa_push_3", "gh_gzbdb")
            mock_link_card3.assert_not_called()
        sent3 = self.b.bot.sent[-1]
        self.assertEqual(getattr(sent3.file, "name", ""), "oa-cover.png")
        self.assertEqual(sent3.file.getvalue(), wide_local_thumb)
        self.assertIn("<b>飘雪打卡地</b>", sent3.kwargs.get("caption") or "")

        self.daemon.add_message(
            "oa_push_4",
            "gh_gzbdb",
            "[Link] 小方图回退测试",
            type_=APP,
            appMessageType=5,
            link={
                "title": "小方图回退测试",
                "description": "测试回退",
                "url": "https://mp.weixin.qq.com/s/gz-sq-4",
            },
            summary={
                "kind": "official_account_articles",
                "accountName": "广州本地宝",
                "accountId": "gh_gzbdb",
                "items": [],
            },
        )
        with (
            mock.patch.object(self.b.wx, "official_accounts_feed", new=mock.AsyncMock(return_value={"items": []})),
            mock.patch.object(self.b, "_fetch_oa_article_cover_url", new=mock.AsyncMock(return_value="")),
            mock.patch.object(self.b.wx, "download_link_thumbnail", new=mock.AsyncMock(return_value=small_square_thumb)),
            mock.patch("bridge.cards.render_link_card", return_value=_make_img(800, 220, (255, 255, 255))) as mock_sq_fb,
        ):
            await self.event("oa_push_4", "gh_gzbdb")
            mock_sq_fb.assert_called_once()
        sent4 = self.b.bot.sent[-1]
        self.assertEqual(getattr(sent4.file, "name", ""), "link-card.png")

        # 4) Forwarded WeChat Official Account article in an ordinary 1-on-1 chat ALSO resolves official
        #    cover via article HTML metadata and sends raw cover photo + native caption (with source label).
        self.daemon.add_message(
            "friend_oa_1",
            "wxid_friend",
            "[Link] 朋友转发的公众号文章",
            type_=APP,
            appMessageType=5,
            link={
                "title": "朋友转发的公众号文章",
                "description": "值得一看",
                "url": "https://mp.weixin.qq.com/s/friend-share-oa",
                "sourceName": "量子位",
            },
        )
        with (
            mock.patch.object(
                self.b,
                "_fetch_oa_article_cover_url",
                new=mock.AsyncMock(return_value="https://mmbiz.qpic.cn/sz_mmbiz_jpg/friend-oa/0?wx_fmt=jpeg"),
            ) as mock_meta,
            mock.patch.object(
                self.b,
                "_fetch_oa_cover_bytes",
                new=mock.AsyncMock(return_value=wide_official_jpg),
            ) as mock_cov,
            mock.patch("bridge.cards.render_link_card") as mock_compact_unused,
        ):
            await self.event("friend_oa_1", "wxid_friend")
            mock_meta.assert_awaited_once_with("https://mp.weixin.qq.com/s/friend-share-oa")
            mock_cov.assert_awaited_once_with(
                "https://mmbiz.qpic.cn/sz_mmbiz_jpg/friend-oa/0?wx_fmt=jpeg",
                referer="https://mp.weixin.qq.com/s/friend-share-oa",
            )
            mock_compact_unused.assert_not_called()
        sent_friend_oa = self.b.bot.sent[-1]
        self.assertEqual(getattr(sent_friend_oa.file, "name", ""), "oa-cover.jpg")
        self.assertEqual(sent_friend_oa.file.getvalue(), wide_official_jpg)
        cap_foa = sent_friend_oa.kwargs.get("caption") or ""
        self.assertIn("<b>朋友转发的公众号文章</b>", cap_foa)
        self.assertIn("值得一看", cap_foa)
        self.assertIn("<i>量子位</i>", cap_foa)

        # 5) Ordinary non-OA link and Mini Program card in 1-on-1 chat stay on compact render_link_card
        self.daemon.add_message(
            "friend_link_1",
            "wxid_friend",
            "[Link] GitHub Repo",
            type_=APP,
            appMessageType=5,
            link={
                "title": "GitHub Repo",
                "description": "Code repository",
                "url": "https://github.com/octocat/Hello-World",
            },
        )
        self.daemon.add_message(
            "friend_mp_1",
            "wxid_friend",
            "[Mini Program] 瑞幸咖啡",
            type_=APP,
            appMessageType=36,
            link={
                "title": "瑞幸咖啡",
                "description": "点单",
                "url": "https://mp.weixin.qq.com/mp/waerrpage?appid=wx112233",
            },
            summary={"kind": "mini_program", "title": "瑞幸咖啡"},
        )
        with (
            mock.patch.object(self.b, "_fetch_oa_article_cover_url") as mock_meta_unused,
            mock.patch("bridge.cards.render_link_card", return_value=_make_img(800, 220, (255, 255, 255))) as mock_compact,
        ):
            await self.event("friend_link_1", "wxid_friend")
            await self.event("friend_mp_1", "wxid_friend")
            mock_meta_unused.assert_not_called()
            self.assertEqual(mock_compact.call_count, 2)
        self.assertEqual(getattr(self.b.bot.sent[-1].file, "name", ""), "link-card.png")


if __name__ == "__main__":
    unittest.main()

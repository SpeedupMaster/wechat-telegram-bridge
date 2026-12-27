"""Tests for agent-wechat v4.16.0 - v4.18.0 P0 synchronizations:
- `message.updated` (`change="security_checked"`) and `NativeMessage.security` (#1545)
- WeChat ClawBot (`*@weclaw`) chat restrictions, normal video downgrade, album/forward fallbacks & 64 KiB text split (#1558)
- `template_notification`, `reminder` jump buttons, and multi-article `official_account_articles` rendering (#1493, #1520)
"""
from __future__ import annotations

from types import SimpleNamespace
import unittest
from unittest import mock

from telethon import types

from bridge.formatting import (
    MEDIA_REASONS,
    format_due_reminder_footer,
    format_oa_secondary_articles,
    format_summary_quote,
    format_wx_body,
    format_wx_security_notice,
)
from bridge.wechat import (
    APP,
    CLAWBOT_MAX_FILE_BYTES,
    IMAGE,
    LOCATION,
    STICKER,
    TEXT,
    VIDEO,
    WX_MAX_TEXT_BYTES,
    can_forward_to_clawbot,
    is_clawbot_id,
)
from tests.fakes import (
    FORUM,
    OWNER,
    BridgeTestMixin,
    FakeForumBot,
    _button_texts,
    _button_urls,
    _png,
    _webp,
    tg_event,
)


def _tg_media_msg(
    msg_id: int,
    *,
    text: str = "",
    data: bytes = b"payload",
    mime: str = "application/octet-stream",
    name: str = "doc.bin",
    ext: str = ".bin",
    size: int | None = None,
    photo: bool = False,
    video: bool = False,
    sticker: bool = False,
    gif: bool = False,
    voice: bool = False,
    reply_to: int | None = None,
    grouped_id: int | None = None,
):
    eff_size = len(data) if size is None else size
    reply_obj = SimpleNamespace(reply_to_msg_id=reply_to, quote=False, quote_text=None, quote_offset=None) if reply_to else None

    async def download_media(file=bytes):
        if file is bytes:
            return data
        if isinstance(file, str):
            with open(file, "wb") as fp:
                fp.write(data)
            return file
        return data

    return SimpleNamespace(
        id=msg_id,
        message=text,
        raw_text=text,
        date=1700000000 + msg_id,
        fwd_from=None,
        action=None,
        via_bot_id=None,
        media=object(),
        entities=[],
        grouped_id=grouped_id,
        photo=object() if photo else None,
        video=object() if video else None,
        video_note=None,
        sticker=object() if sticker else None,
        gif=object() if gif else None,
        voice=object() if voice else None,
        file=SimpleNamespace(size=eff_size, mime_type=mime, name=name, ext=ext),
        download_media=download_media,
        reply_to=reply_obj,
    )


class SecurityCheckSyncTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    def test_format_wx_security_notice_ignores_fold_reduce_and_cleared_flags(self):
        self.assertEqual(format_wx_security_notice(None), "")
        self.assertEqual(format_wx_security_notice({}), "")
        self.assertEqual(format_wx_security_notice({"foldReduce": 1}), "")
        self.assertEqual(format_wx_security_notice({"foldReduce": 1, "blockRange": 2, "riskFileFlag": 0}), "")
        self.assertEqual(format_wx_security_notice({"riskWarningUrl": "   "}), "")

        file_warn = format_wx_security_notice({
            "riskFileFlag": 4,
            "riskWarningUrl": "https://weixin110.qq.com/security/readtemplate?t=risk",
        })
        self.assertIn("微信安全提示", file_warn)
        self.assertIn("存在风险", file_warn)
        self.assertIn('href="https://weixin110.qq.com/security/readtemplate?t=risk"', file_warn)

    async def test_benign_fold_reduce_security_checked_never_touches_rendered_link_card(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_message(
            "m_link",
            "wxid_alice",
            "[Link] Tech Post",
            type_=APP,
            appMessageType=5,
            server="9001",
            link={
                "title": "Tech Post",
                "description": "Deep dive",
                "url": "https://example.com/post",
                "sourceName": "Example",
            },
        )
        await self.event("m_link", "wxid_alice")
        self.assertEqual(len(self.b.bot.sent), 1)
        card_sent = self.b.bot.sent[0]
        orig_caption = card_sent.kwargs.get("caption")
        orig_buttons = _button_urls(card_sent)
        self.assertEqual(orig_buttons, ["https://example.com/post"])

        # WeChat later sends <sysmsg type="secmsg"> with foldReduce=1 -> must be a complete no-op on Telegram
        self.daemon.messages["m_link"]["security"] = {"foldReduce": 1, "riskFileFlag": 0}
        await self.b.handle_event({
            "cursor": "2",
            "kind": "message.updated",
            "data": {
                "messageId": "m_link",
                "threadId": "wxid_alice",
                "direction": "incoming",
                "origin": "live",
                "change": "security_checked",
            },
        })
        self.assertEqual(self.b.bot.edited, [])
        self.assertEqual(len(self.b.bot.sent), 1)
        self.assertEqual(card_sent.kwargs.get("caption"), orig_caption)
        self.assertEqual(_button_urls(card_sent), orig_buttons)

    async def test_actionable_risk_file_security_checked_replies_once_without_corrupting_file(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_message(
            "m_file",
            "wxid_alice",
            "[File] setup.exe",
            type_=APP,
            appMessageType=6,
            server="9002",
            link={"title": "setup.exe"},
        )
        self.daemon.media["m_file"] = [{"id": "a_file", "kind": "file", "state": "available", "byteLength": 6}]
        self.daemon.media_bytes["a_file"] = (b"binary", "application/octet-stream")
        await self.event("m_file", "wxid_alice")
        self.assertEqual(len(self.b.bot.sent), 1)
        file_msg = self.b.bot.sent[0]

        self.daemon.messages["m_file"]["security"] = {
            "riskFileFlag": 4,
            "riskWarningUrl": "https://weixin110.qq.com/warn",
        }
        upd_ev = {
            "cursor": "3",
            "kind": "message.updated",
            "data": {
                "messageId": "m_file",
                "threadId": "wxid_alice",
                "direction": "incoming",
                "origin": "live",
                "change": "security_checked",
            },
        }
        await self.b.handle_event(upd_ev)
        self.assertEqual(self.b.bot.edited, [])
        self.assertEqual(len(self.b.bot.sent), 2)
        warn_msg = self.b.bot.sent[1]
        self.assertEqual(warn_msg.kwargs.get("reply_to"), file_msg.id)
        self.assertIn("微信安全提示", warn_msg.text)
        self.assertIn("https://weixin110.qq.com/warn", warn_msg.text)

        # Duplicate security_checked delivery is idempotent, and both TG messages map to m_file for recall
        await self.b.handle_event(upd_ev)
        self.assertEqual(len(self.b.bot.sent), 2)
        mapped = self.b.store.tg_msgs_for_wx("wxid_alice", "m_file", "9002")
        self.assertIsNotNone(mapped)
        self.assertEqual(mapped[1], [file_msg.id, warn_msg.id])

    async def test_plain_text_security_checked_edits_in_place_and_initial_security_inlines(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.daemon.add_message("m_txt", "wxid_alice", "Click https://phish.invalid", server="9003")
        await self.event("m_txt", "wxid_alice")
        self.assertEqual(len(self.b.bot.sent), 1)

        self.daemon.messages["m_txt"]["security"] = {"riskWarningUrl": "https://weixin110.qq.com/url-risk"}
        await self.b.handle_event({
            "cursor": "4",
            "kind": "message.updated",
            "data": {
                "messageId": "m_txt",
                "threadId": "wxid_alice",
                "direction": "incoming",
                "origin": "live",
                "change": "security_checked",
            },
        })
        self.assertEqual(len(self.b.bot.edited), 1)
        self.assertIn("微信安全提示", self.b.bot.edited[0][2])
        self.assertEqual(len(self.b.bot.sent), 1)

        # Initial commit already carrying security check inlines it and ignores follow-up security_checked
        self.daemon.add_message(
            "m_init_sec",
            "wxid_alice",
            "Suspicious message",
            server="9004",
            security={"riskFileFlag": 1},
        )
        await self.event("m_init_sec", "wxid_alice")
        self.assertIn("微信安全提示", self.b.bot.sent[-1].text)
        edits_before = len(self.b.bot.edited)
        sent_before = len(self.b.bot.sent)
        await self.b.handle_event({
            "cursor": "5",
            "kind": "message.updated",
            "data": {
                "messageId": "m_init_sec",
                "threadId": "wxid_alice",
                "direction": "incoming",
                "origin": "live",
                "change": "security_checked",
            },
        })
        self.assertEqual(len(self.b.bot.edited), edits_before)
        self.assertEqual(len(self.b.bot.sent), sent_before)


class ClawBotAndTextLimitTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    def test_clawbot_helpers_and_error_codes(self):
        self.assertTrue(is_clawbot_id("helper_01@weclaw"))
        self.assertFalse(is_clawbot_id("wxid_alice"))
        self.assertFalse(is_clawbot_id("123@openim"))
        self.assertIn("clawbot_send_unsupported", MEDIA_REASONS)
        self.assertIn("media_storage_unsafe", MEDIA_REASONS)
        self.assertIn("article_item_not_found", MEDIA_REASONS)

        self.assertTrue(can_forward_to_clawbot({"type": TEXT, "body": "hi"}))
        self.assertTrue(can_forward_to_clawbot({"type": IMAGE}))
        self.assertTrue(can_forward_to_clawbot({"type": VIDEO}))
        self.assertTrue(can_forward_to_clawbot({"type": APP, "appMessageType": 57, "body": "quoted"}))
        self.assertTrue(can_forward_to_clawbot({
            "type": APP, "appMessageType": 6, "summary": {"kind": "file_upload", "size": 1024},
        }))
        self.assertFalse(can_forward_to_clawbot({
            "type": APP, "appMessageType": 6, "summary": {"kind": "file_upload", "size": CLAWBOT_MAX_FILE_BYTES + 1},
        }))
        self.assertFalse(can_forward_to_clawbot({"type": STICKER}))
        self.assertFalse(can_forward_to_clawbot({"type": LOCATION}))
        self.assertFalse(can_forward_to_clawbot({"type": APP, "appMessageType": 5}))

    async def test_clawbot_strips_quotes_and_downgrades_video_to_normal_quality(self):
        claw_tid = "assistant@weclaw"
        self.daemon.add_thread(claw_tid, "ClawBot")
        self.daemon.add_message("cb_in", claw_tid, "Hello from ClawBot", server="7001")
        await self.event("cb_in", claw_tid)
        chat_id = self.b.store.chat_for_thread(claw_tid)
        bridged_tg_id = self.b.bot.sent[-1].id

        # 1) Replying with text in Telegram omits `quote` when sending to *@weclaw
        await self.b._send_tg_to_wx(
            chat_id, claw_tid, tg_event(chat_id, 50, "Reply without quote", reply_to=bridged_tg_id).message,
            tg_side="bot",
        )
        sent_body, _ = self.daemon.sends[-1]
        self.assertEqual(sent_body["threadId"], claw_tid)
        self.assertEqual(sent_body["text"], "Reply without quote")
        self.assertNotIn("quote", sent_body)

        # 2) Sending a video to *@weclaw uses videoQuality="normal" (vs "original" on regular chats)
        vid_msg = _tg_media_msg(
            51, data=b"\x00\x00\x00\x18ftypmp42video", mime="video/mp4", name="clip.mp4", ext=".mp4",
            video=True, reply_to=bridged_tg_id,
        )
        await self.b._send_tg_to_wx(chat_id, claw_tid, vid_msg, tg_side="bot")
        vid_body, _ = self.daemon.sends[-1]
        self.assertEqual(vid_body["kind"], "video")
        self.assertEqual(vid_body["videoQuality"], "normal")
        self.assertNotIn("quote", vid_body)

        # Regular chat still sends videoQuality="original"
        self.daemon.add_thread("wxid_friend", "Friend")
        self.daemon.add_message("fr_in", "wxid_friend", "hi", server="7002")
        await self.event("fr_in", "wxid_friend")
        fr_chat = self.b.store.chat_for_thread("wxid_friend")
        await self.b._send_tg_to_wx(
            fr_chat, "wxid_friend",
            _tg_media_msg(52, data=b"\x00\x00\x00\x18ftypmp42video", mime="video/mp4", name="c.mp4", ext=".mp4", video=True),
            tg_side="bot",
        )
        self.assertEqual(self.daemon.sends[-1][0]["videoQuality"], "original")

    async def test_clawbot_album_bypasses_media_batch_and_sends_individually(self):
        claw_tid = "assistant@weclaw"
        self.daemon.add_thread(claw_tid, "ClawBot")
        self.daemon.add_message("cb_1", claw_tid, "Ready", server="7100")
        await self.event("cb_1", claw_tid)
        chat_id = self.b.store.chat_for_thread(claw_tid)
        self.daemon.sends.clear()

        img_bytes = _png()
        m1 = _tg_media_msg(61, data=img_bytes, mime="image/png", name="1.png", ext=".png", photo=True, grouped_id=999)
        m2 = _tg_media_msg(62, data=img_bytes, mime="image/png", name="2.png", ext=".png", photo=True, grouped_id=999)
        m3 = _tg_media_msg(63, data=img_bytes, mime="image/png", name="3.png", ext=".png", photo=True, grouped_id=999)
        batch = {
            "items": [
                {"msg": m1, "tg_side": "bot"},
                {"msg": m2, "tg_side": "bot"},
                {"msg": m3, "tg_side": "bot"},
            ]
        }
        await self.b._flush_tg_album_batch(chat_id, claw_tid, batch)
        kinds = [body["kind"] for body, _ in self.daemon.sends]
        self.assertEqual(kinds, ["image", "image", "image"])

    async def test_clawbot_rejects_sticker_location_oversized_file_and_pat_cleanly(self):
        claw_tid = "assistant@weclaw"
        self.daemon.add_thread(claw_tid, "ClawBot")
        self.daemon.add_message("cb_2", claw_tid, "Ready", server="7200")
        await self.event("cb_2", claw_tid)
        chat_id = self.b.store.chat_for_thread(claw_tid)
        self.daemon.sends.clear()

        # Sticker -> rejected locally with ClawBot explanation
        st_msg = _tg_media_msg(71, data=_webp(), mime="image/webp", name="s.webp", ext=".webp", sticker=True)
        await self.b._send_tg_to_wx(chat_id, claw_tid, st_msg, tg_side="bot")
        self.assertEqual(self.daemon.sends, [])
        self.assertIn("ClawBot", self.b.bot.sent[-1].text)

        # Location -> rejected locally with ClawBot explanation
        loc_ev = tg_event(chat_id, 72, "", media=types.MessageMediaGeo(geo=types.GeoPoint(long=116.4, lat=39.9, access_hash=1)))
        await self.b._send_tg_to_wx(chat_id, claw_tid, loc_ev.message, tg_side="bot")
        self.assertEqual(self.daemon.sends, [])
        self.assertIn("ClawBot", self.b.bot.sent[-1].text)

        # File > 25 MiB -> rejected before upload
        big_msg = _tg_media_msg(
            73, data=b"x", size=CLAWBOT_MAX_FILE_BYTES + 1024,
            mime="application/pdf", name="huge.pdf", ext=".pdf",
        )
        await self.b._send_tg_to_wx(chat_id, claw_tid, big_msg, tg_side="bot")
        self.assertEqual(self.daemon.sends, [])
        self.assertIn("25 MB", self.b.bot.sent[-1].text)

        # /pat & call checks
        self.b.wx_ready = True
        await self.b.cmd_pat(chat_id, None, tg_event(chat_id, 74, "/pat").message, claw_tid, "", tg_side="bot")
        self.assertIn("不支持拍一拍", self.b.bot.sent[-1].text)
        self.assertIn("ClawBot", self.b._dial_unavailable(claw_tid))

    async def test_clawbot_multi_message_native_forward_uses_separate_mode(self):
        self.daemon.add_thread("wxid_src", "Source")
        self.daemon.add_thread("assistant@weclaw", "ClawBot")
        self.daemon.add_message("f1", "wxid_src", "first line", server="7301")
        self.daemon.add_message("f2", "wxid_src", "second line", server="7302")
        await self.event("f1", "wxid_src")
        await self.event("f2", "wxid_src")
        await self.b.ensure_chat(self.daemon.threads["assistant@weclaw"])
        claw_chat = self.b.store.chat_for_thread("assistant@weclaw")

        entries = [
            {"wx_msg": self.daemon.messages["f1"], "src_thread": "wxid_src", "tg_items": [{"msg": SimpleNamespace(id=81), "tg_side": "bot"}]},
            {"wx_msg": self.daemon.messages["f2"], "src_thread": "wxid_src", "tg_items": [{"msg": SimpleNamespace(id=82), "tg_side": "bot"}]},
        ]
        await self.b._execute_native_fwd_segment(claw_chat, "assistant@weclaw", "wxid_src", entries)
        self.assertEqual(len(self.daemon.forwards), 1)
        fwd_body, _ = self.daemon.forwards[0]
        self.assertEqual(fwd_body["destination"], "assistant@weclaw")
        self.assertEqual(fwd_body["mode"], "separate")

    async def test_outbound_text_over_64kib_splits_cleanly_within_utf8_limit(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message("b1", "wxid_bob", "hi", server="7401")
        await self.event("b1", "wxid_bob")
        chat_id = self.b.store.chat_for_thread("wxid_bob")
        self.daemon.sends.clear()

        # Construct ~75 KiB of multi-byte UTF-8 Chinese lines (> 64 KiB)
        line = "这是一行用于测试六十四千字节上限的中文长消息文本。" * 10 + "\n"
        huge_text = line * 110
        self.assertGreater(len(huge_text.encode("utf-8")), WX_MAX_TEXT_BYTES)

        await self.b._send_tg_to_wx(chat_id, "wxid_bob", tg_event(chat_id, 90, huge_text).message, tg_side="bot")
        self.assertGreaterEqual(len(self.daemon.sends), 2)
        reconstructed = []
        for body, _ in self.daemon.sends:
            chunk = body["text"]
            self.assertLessEqual(len(chunk.encode("utf-8")), WX_MAX_TEXT_BYTES)
            reconstructed.append(chunk)
        self.assertEqual("\n".join(reconstructed).strip(), huge_text.strip())


class TemplateReminderAndMultiArticleTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    async def test_template_notification_renders_structured_fields_instead_of_blank_link_card(self):
        self.daemon.add_thread("gh_pay", "微信支付", kind="direct")
        self.daemon.add_message(
            "m_pay",
            "gh_pay",
            "支付成功通知",
            type_=APP,
            appMessageType=5,
            server="8001",
            link={"title": "支付成功通知", "url": "https://pay.weixin.qq.com/receipt/1"},
            summary={
                "kind": "template_notification",
                "title": "支付成功通知",
                "accountName": "微信支付",
                "fields": [
                    {"label": "付款金额", "value": "￥128.00"},
                    {"label": "收款商户", "value": "瑞幸咖啡"},
                ],
                "url": "https://pay.weixin.qq.com/receipt/1",
            },
        )
        await self.event("m_pay", "gh_pay")
        sent = self.b.bot.sent[-1]
        # Sent as structured rich text with URL button, NOT a PNG photo stripping the fields!
        self.assertIsNone(sent.file)
        self.assertIn("微信支付", sent.text)
        self.assertIn("支付成功通知", sent.text)
        self.assertIn("付款金额：￥128.00", sent.text)
        self.assertIn("收款商户：瑞幸咖啡", sent.text)
        self.assertEqual(_button_urls(sent), ["https://pay.weixin.qq.com/receipt/1"])

        self.assertEqual(
            format_summary_quote(self.daemon.messages["m_pay"]["summary"]),
            "[服务通知] 微信支付 · 支付成功通知",
        )

    async def test_due_message_reminder_adds_target_chat_and_forum_deep_link_button(self):
        # Switch bridge to forum mode so bridged messages live in a `-100...` supergroup with `t.me/c/...` deep links
        self.b.cfg.bridge.forum_group = FORUM
        self.b.forum_chat = FORUM
        self.b.topics = True
        self.b.bot = FakeForumBot()
        self.b.store.set("owner_id", str(OWNER))

        self.daemon.add_thread("wxid_boss", "王总")
        self.daemon.add_message("m_orig", "wxid_boss", "下午三点开会提交周报", server="8101")
        await self.event("m_orig", "wxid_boss")
        orig_sent = self.b.bot.sent[-1]
        topic_id = self.b._topic_for(FORUM, "wxid_boss")
        self.assertIsNotNone(topic_id)

        self.daemon.add_thread("notifymessage", "服务通知", kind="system")
        self.daemon.add_message(
            "m_rem",
            "notifymessage",
            "消息提醒",
            type_=APP,
            appMessageType=5,
            server="8102",
            summary={
                "kind": "template_notification",
                "title": "消息提醒",
                "fields": [{"label": "提醒内容", "value": "下午三点开会提交周报"}],
            },
            reminder={
                "threadId": "wxid_boss",
                "serverId": "8101",
                "messageId": "m_orig",
                "scheduledTime": "2026-12-27 15:00",
                "text": "下午三点开会提交周报",
            },
        )
        await self.event("m_rem", "notifymessage")
        rem_sent = self.b.bot.sent[-1]
        self.assertIn("消息提醒", rem_sent.text)
        self.assertIn("下午三点开会提交周报", rem_sent.text)
        self.assertIn("王总", rem_sent.text)
        self.assertIn("2026-12-27 15:00", rem_sent.text)
        chan_num = abs(FORUM) - 1000000000000
        expected_jump = f"https://t.me/c/{chan_num}/{topic_id}/{orig_sent.id}"
        self.assertIn(expected_jump, _button_urls(rem_sent))
        self.assertIn("⏰ 定位原消息", _button_texts(rem_sent))

        # Verify standalone footer helper deduplicates already-shown text
        footer = format_due_reminder_footer(
            self.daemon.messages["m_rem"]["reminder"],
            summary=self.daemon.messages["m_rem"]["summary"],
            resolve_name=lambda uid: "王总" if uid == "wxid_boss" else uid,
        )
        self.assertIn("王总", footer)
        self.assertNotIn("下午三点开会提交周报", footer)

    async def test_multi_article_official_account_push_lists_secondary_articles_under_cover_card(self):
        self.daemon.add_thread("gh_tech", "每日科技", kind="direct")
        summary = {
            "kind": "official_account_articles",
            "accountName": "每日科技",
            "accountId": "gh_tech",
            "totalCount": 3,
            "items": [
                {
                    "index": 0,
                    "title": "头条：AI 芯片新突破",
                    "digest": "性能翻倍功耗减半",
                    "url": "https://mp.weixin.qq.com/s?mid=1&idx=1",
                    "articleReadable": True,
                },
                {
                    "index": 1,
                    "title": "次条：开源生态周报",
                    "url": "https://mp.weixin.qq.com/s?mid=1&idx=2",
                    "articleReadable": True,
                },
                {
                    "index": 2,
                    "title": "第三条：周末极客指南",
                    "url": "https://mp.weixin.qq.com/s?mid=1&idx=3",
                    "articleReadable": True,
                },
            ],
        }
        self.daemon.add_message(
            "m_oa_multi",
            "gh_tech",
            "[Link] 头条：AI 芯片新突破",
            type_=APP,
            appMessageType=5,
            server="8201",
            link={
                "title": "头条：AI 芯片新突破",
                "description": "性能翻倍功耗减半",
                "url": "https://mp.weixin.qq.com/s?mid=1&idx=1",
            },
            summary=summary,
        )
        from tests.fakes import AVATAR

        with (
            mock.patch.object(self.b, "_fetch_oa_article_cover_url", new=mock.AsyncMock(return_value="")),
            mock.patch("bridge.cards.render_link_card", return_value=AVATAR),
        ):
            await self.event("m_oa_multi", "gh_tech")
        sent = self.b.bot.sent[-1]
        self.assertIsNotNone(sent.file)
        cap = sent.kwargs.get("caption") or ""
        self.assertIn("本期同推（共 3 篇）", cap)
        self.assertIn("2. ", cap)
        self.assertIn("次条：开源生态周报", cap)
        self.assertIn("https://mp.weixin.qq.com/s?mid=1&amp;idx=2", cap)
        self.assertIn("3. ", cap)
        self.assertIn("第三条：周末极客指南", cap)
        self.assertEqual(_button_urls(sent), ["https://mp.weixin.qq.com/s?mid=1&idx=1"])

        # Fontless CI / card fallback path renders all 3 articles cleanly in text message too
        self.daemon.add_message(
            "m_oa_multi_text",
            "gh_tech",
            "[Link] 头条：AI 芯片新突破",
            type_=APP,
            appMessageType=5,
            server="8202",
            link={
                "title": "头条：AI 芯片新突破",
                "description": "性能翻倍功耗减半",
                "url": "https://mp.weixin.qq.com/s?mid=1&idx=1",
            },
            summary=summary,
        )
        with (
            mock.patch.object(self.b, "_fetch_oa_article_cover_url", new=mock.AsyncMock(return_value="")),
            mock.patch("bridge.cards.render_link_card", return_value=None),
        ):
            await self.event("m_oa_multi_text", "gh_tech")
        sent_txt = self.b.bot.sent[-1]
        self.assertIsNone(sent_txt.file)
        self.assertIn("次条：开源生态周报", sent_txt.text or "")
        self.assertIn("第三条：周末极客指南", sent_txt.text or "")

        # Pure-text body fallback and quote summary include all articles / article count
        body_html = format_wx_body(self.daemon.messages["m_oa_multi"])
        self.assertIn("头条：AI 芯片新突破", body_html)
        self.assertIn("次条：开源生态周报", body_html)
        self.assertIn("第三条：周末极客指南", body_html)
        self.assertEqual(format_summary_quote(summary), "[公众号图文] 头条：AI 芯片新突破（共 3 篇）")
        self.assertEqual(format_oa_secondary_articles({"kind": "official_account_articles", "items": summary["items"][:1]}), "")


if __name__ == "__main__":
    unittest.main()

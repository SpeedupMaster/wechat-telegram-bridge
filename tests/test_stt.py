"""Tests for WeChat native voice transcription (agent-wechat >= 4.15.0) button & callback flow."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from telethon import errors

from bridge import tghtml
from bridge.config import load_config
from bridge.wechat import WeChatError
from tests.fakes import OWNER, BridgeTestMixin, _button_texts, _CallbackEvent

FAKE_OGG = b"OggS\x00\x02fake-opus-voice-bytes"


class _FakeVoiceMessage:
    def __init__(self, msg_id: int, message: str = "", entities=None):
        self.id = msg_id
        self.message = message
        self.entities = list(entities or [])
        self.voice = True


class VoiceSttConfigCleanupTests(unittest.TestCase):
    def test_removed_cf_stt_toml_keys_rejected_and_env_ignored_in_slim(self):
        base_env = {
            "TG_API_ID": "12345",
            "TG_API_HASH": "abc123",
            "TG_BOT_TOKEN": "123:tok",
            "WECHAT_TOKEN": "wx-tok",
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.toml"
            cfg_path.write_text("", encoding="utf-8")
            cfg = load_config(cfg_path, {
                **base_env,
                "CF_ACCOUNT_ID": "env_acc",
                "CF_API_TOKEN": "env_tok",
                "VOICE_STT_MODEL": "ignored",
            })
            self.assertFalse(hasattr(cfg.bridge, "cf_account_id"))
            self.assertFalse(hasattr(cfg.bridge, "cf_api_token"))
            self.assertFalse(hasattr(cfg.bridge, "voice_stt_enabled"))
            self.assertFalse(hasattr(cfg.bridge, "voice_stt_model"))

            # slim strictly rejects removed Cloudflare STT keys in config.toml
            legacy_path = Path(tmp) / "legacy.toml"
            legacy_path.write_text('[bridge]\ncf_account_id = "legacy_acc"\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(legacy_path, base_env)


class VoiceTranscribeBridgeTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.b.owner_id = OWNER
        self.b.tg_ready.set()
        self.b.wx_ready = True

    def _seed_voice(self, mid: str, tid: str, *, kind: str = "direct", sender: str | None = None,
                    sender_name: str = "张三", transcript: dict | None = None):
        self.daemon.add_thread(tid, "测试群" if kind == "group" else sender_name, kind=kind)
        if kind == "group" and sender:
            self.daemon.add_contact(sender, sender_name)
        extra = {}
        if transcript is not None:
            extra["transcript"] = transcript
        self.daemon.add_message(mid, tid, body="", type_=34, sender=sender or tid, server=f"srv-{mid}", **extra)
        aid = f"asset-{mid}"
        self.daemon.media[mid] = [{
            "id": aid, "state": "available", "variant": "normal", "actualVariant": "normal",
            "kind": "voice", "contentType": "audio/ogg", "byteLength": len(FAKE_OGG), "filename": "voice.ogg",
        }]
        self.daemon.media_bytes[aid] = (FAKE_OGG, "audio/ogg")

    async def test_wechat_client_transcribe_voice_endpoint_and_errors(self):
        self._seed_voice("mv_api", "wxid_alice")
        self.daemon.transcript_results["mv_api"] = {
            "provider": "wechat", "status": "done", "text": "微信原生转写",
        }
        res = await self.b.wx.transcribe_voice("mv_api")
        self.assertEqual(res, {"provider": "wechat", "status": "done", "text": "微信原生转写"})
        self.assertEqual(self.daemon.transcript_calls, ["mv_api"])

        # Non-voice message returns voice_message_required
        self.daemon.add_message("txt1", "wxid_alice", body="hello", type_=1)
        with self.assertRaises(WeChatError) as ctx:
            await self.b.wx.transcribe_voice("txt1")
        self.assertEqual(ctx.exception.code, "voice_message_required")

    async def test_voice_button_attached_by_default_including_retry_and_presaved_transcript(self):
        # 1. Default voice message always gets the native transcribe button (zero config)
        self._seed_voice("mv1", "wxid_alice")
        self.b.store.link("wxid_alice", -1001, "Alice")
        await self.event("mv1", "wxid_alice")
        voice_sent = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(voice_sent), ["📝 转文字"])
        b0 = voice_sent.kwargs["buttons"][0][0]
        b0_data = getattr(getattr(b0, "type", None), "data", None) or getattr(b0, "data", None)
        self.assertEqual(b0_data, b"vtt:run")

        # 2. Failed voice retry via _on_wx_voice_updated also attaches button
        self.daemon.add_message("mv3", "wxid_alice", body="", type_=34, sender="wxid_alice", server="srv-mv3")
        self.daemon.media["mv3"] = [{
            "id": "asset-mv3", "state": "failed", "variant": "normal", "kind": "voice",
            "contentType": "audio/ogg", "byteLength": 0, "filename": "voice.ogg",
            "lastFailureReason": "cdn_failed",
        }]
        self.daemon.transfer_fail_reasons["normal"] = "cdn_failed"
        await self.event("mv3", "wxid_alice")
        self.assertIn("mv3", self.b._failed_voice_msgs)
        self.daemon.transfer_fail_reasons.pop("normal", None)
        self.daemon.media["mv3"] = [{
            "id": "asset-mv3", "state": "available", "variant": "normal", "actualVariant": "normal",
            "kind": "voice", "contentType": "audio/ogg", "byteLength": len(FAKE_OGG), "filename": "voice.ogg",
        }]
        self.daemon.media_bytes["asset-mv3"] = (FAKE_OGG, "audio/ogg")
        await self.b.handle_event({"cursor": "2", "kind": "message.updated",
                                   "data": {"messageId": "mv3", "threadId": "wxid_alice"}})
        retry_sent = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(retry_sent), ["📝 转文字"])

        # 3. Pre-saved done transcript renders directly in caption and omits button
        self._seed_voice(
            "mv_saved", "wxid_alice",
            transcript={"provider": "wechat", "status": "done", "text": "官方端已转写 <ok>"},
        )
        await self.event("mv_saved", "wxid_alice")
        saved_sent = self.b.bot.sent[-1]
        self.assertIsNone(saved_sent.kwargs.get("buttons"))
        self.assertEqual(saved_sent.kwargs.get("caption"), "<blockquote>📝 官方端已转写 &lt;ok&gt;</blockquote>")

        # 4. Pre-saved failed transcript (empty text) still attaches button so user can retry
        self._seed_voice(
            "mv_failed_saved", "wxid_alice",
            transcript={"provider": "wechat", "status": "failed", "text": ""},
        )
        await self.event("mv_failed_saved", "wxid_alice")
        failed_saved_sent = self.b.bot.sent[-1]
        self.assertEqual(_button_texts(failed_saved_sent), ["📝 转文字"])

        # 5. Pre-saved done transcript exceeding 1024 UTF-16 code units sends voice without button + reply
        long_saved = "😀" * 520
        self._seed_voice(
            "mv_saved_long", "wxid_alice",
            transcript={"provider": "wechat", "status": "done", "text": long_saved},
        )
        before = len(self.b.bot.sent)
        await self.event("mv_saved_long", "wxid_alice")
        new_msgs = self.b.bot.sent[before:]
        self.assertEqual(len(new_msgs), 2)
        self.assertIsNone(new_msgs[0].kwargs.get("buttons"))
        self.assertIsNone(new_msgs[0].kwargs.get("caption"))
        self.assertEqual(new_msgs[1].kwargs.get("reply_to"), new_msgs[0].id)
        self.assertIn(long_saved, new_msgs[1].text)

    async def test_direct_and_group_voice_caption_edit_in_place(self):
        # 1. Direct chat voice (empty caption)
        self._seed_voice("mv_dir", "wxid_bob")
        self.b.store.link("wxid_bob", -2001, "Bob")
        await self.event("mv_dir", "wxid_bob")
        sent = self.b.bot.sent[-1]

        # Non-owner blocked
        bad_ev = _CallbackEvent(999999, b"vtt:run", chat_id=-2001, msg_id=sent.id,
                                msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(bad_ev)
        self.assertEqual(bad_ev.answers, [("只有桥接账号本人可以操作", True)])
        self.assertEqual(self.daemon.transcript_calls, [])

        # Owner triggers native WeChat transcription
        ev = _CallbackEvent(OWNER, b"vtt:run", chat_id=-2001, msg_id=sent.id,
                            msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev)
        self.assertEqual(self.daemon.transcript_calls, ["mv_dir"])
        self.assertEqual(len(self.b.bot.edited), 2)
        self.assertIsNone(self.b.bot.edited[0][2])
        self.assertEqual(self.b.bot.edited[0][3]["buttons"][0][0].text, "⏳ 转写中…")
        self.assertEqual(self.b.bot.edited[1][2], "<blockquote>📝 你好，明天见。</blockquote>")
        self.assertEqual(self.b.bot.edited[1][3]["parse_mode"], "html")
        self.assertIsNone(self.b.bot.edited[1][3]["buttons"])

        # 2. Group chat voice with HTML special chars in bold sender name
        self._seed_voice("mv_grp", "123@chatroom", kind="group", sender="wxid_ab", sender_name="A&B <1>")
        self.daemon.transcript_results["mv_grp"] = {
            "provider": "wechat", "status": "done", "text": "收到 <ok> & 马上来",
        }
        self.b.store.link("123@chatroom", -2002, "测试群")
        await self.event("mv_grp", "123@chatroom")
        grp_sent = self.b.bot.sent[-1]
        self.b.bot.edited.clear()

        plain_hdr, ents_hdr = tghtml.HTML.parse("<b>A&amp;B &lt;1&gt;</b>：")
        ev_grp = _CallbackEvent(
            OWNER, b"vtt:run", chat_id=-2002, msg_id=grp_sent.id,
            msg=_FakeVoiceMessage(grp_sent.id, plain_hdr, ents_hdr),
        )
        await self.b.on_bot_callback(ev_grp)
        self.assertEqual(self.daemon.transcript_calls[-1], "mv_grp")
        self.assertEqual(
            self.b.bot.edited[-1][2],
            "<b>A&amp;B &lt;1&gt;</b>：\n<blockquote>📝 收到 &lt;ok&gt; &amp; 马上来</blockquote>",
        )
        self.assertIsNone(self.b.bot.edited[-1][3]["buttons"])

    async def test_overflow_over_1024_utf16_and_caption_too_long_fallback_reply(self):
        # 520 non-BMP emoji = 1040 UTF-16 code units (> 1024 even though len() == 520!)
        emoji_text = "😀" * 520
        self._seed_voice("mv_long", "wxid_long")
        self.daemon.transcript_results["mv_long"] = {
            "provider": "wechat", "status": "done", "text": emoji_text,
        }
        self.b.store.link("wxid_long", -3001, "Long")
        await self.event("mv_long", "wxid_long")
        sent = self.b.bot.sent[-1]
        before_count = len(self.b.bot.sent)

        ev = _CallbackEvent(OWNER, b"vtt:run", chat_id=-3001, msg_id=sent.id,
                            msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev)

        self.assertIsNone(self.b.bot.edited[-1][2])
        self.assertIsNone(self.b.bot.edited[-1][3]["buttons"])
        self.assertEqual(len(self.b.bot.sent), before_count + 1)
        reply = self.b.bot.sent[-1]
        self.assertEqual(reply.kwargs.get("reply_to"), sent.id)
        self.assertTrue(reply.kwargs.get("silent"))
        self.assertIn(emoji_text, reply.text)

        # Explicit MediaCaptionTooLongError fallback
        self.daemon.transcript_results["mv_long"] = {
            "provider": "wechat", "status": "done", "text": "短文本但服务端拒收",
        }
        orig_edit = self.b.bot.edit_message

        async def flaky_edit(chat, msg_id, text=None, **kw):
            if text is not None:
                raise errors.MediaCaptionTooLongError(request=None)
            return await orig_edit(chat, msg_id, text, **kw)

        self.b.bot.edit_message = flaky_edit
        before_count2 = len(self.b.bot.sent)
        ev2 = _CallbackEvent(OWNER, b"vtt:run", chat_id=-3001, msg_id=sent.id,
                             msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev2)
        self.assertEqual(len(self.b.bot.sent), before_count2 + 1)
        self.assertEqual(self.b.bot.sent[-1].kwargs.get("reply_to"), sent.id)
        self.assertIn("短文本但服务端拒收", self.b.bot.sent[-1].text)

        # Very long (>4000 chars) transcript splits into multiple replies targeting the voice msg
        self.b.bot.edit_message = orig_edit
        self.daemon.transcript_results["mv_long"] = {
            "provider": "wechat", "status": "done", "text": "测" * 4500,
        }
        before_count3 = len(self.b.bot.sent)
        ev3 = _CallbackEvent(OWNER, b"vtt:run", chat_id=-3001, msg_id=sent.id,
                             msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev3)
        replies = self.b.bot.sent[before_count3:]
        self.assertGreaterEqual(len(replies), 2)
        for rep in replies:
            self.assertEqual(rep.kwargs.get("reply_to"), sent.id)
        self.assertEqual("".join(r.text for r in replies).count("测"), 4500)

    async def test_failed_status_api_errors_old_daemon_unmapped_and_double_click_dedup(self):
        self._seed_voice("mv_err", "wxid_err")
        self.b.store.link("wxid_err", -4001, "Err")
        await self.event("mv_err", "wxid_err")
        sent = self.b.bot.sent[-1]

        # 1. WeChat reports status=failed (no speech heard) -> restores button & notifies user
        self.daemon.transcript_results["mv_err"] = {"provider": "wechat", "status": "failed", "text": ""}
        ev_empty = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=sent.id,
                                  msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev_empty)
        self.assertEqual(self.b.bot.edited[-1][3]["buttons"][0][0].text, "📝 转文字")
        self.assertEqual(ev_empty.answers[-1], ("未识别到有效语音内容", False))

        # 2. WeChatError (voice_transcription_timeout) -> restores button & localized alert
        self.daemon.transcript_error = (504, "voice_transcription_timeout")
        ev_err = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=sent.id,
                                msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev_err)
        self.assertEqual(self.b.bot.edited[-1][3]["buttons"][0][0].text, "📝 转文字")
        self.assertTrue(ev_err.answers[-1][1])
        self.assertIn("超时", ev_err.answers[-1][0])

        # 3. Older agent-wechat (< 4.15.0) returns bare 404 -> friendly upgrade hint
        self.daemon.transcript_error = (404, None)
        ev_old = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=sent.id,
                                msg=_FakeVoiceMessage(sent.id, ""))
        await self.b.on_bot_callback(ev_old)
        self.assertEqual(self.b.bot.edited[-1][3]["buttons"][0][0].text, "📝 转文字")
        self.assertTrue(ev_old.answers[-1][1])
        self.assertIn("v4.15.0", ev_old.answers[-1][0])

        # 4. Unmapped Telegram message -> alerts without hitting daemon
        self.daemon.transcript_error = None
        calls_before = len(self.daemon.transcript_calls)
        ev_unmapped = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=99999,
                                     msg=_FakeVoiceMessage(99999, ""))
        await self.b.on_bot_callback(ev_unmapped)
        self.assertEqual(len(self.daemon.transcript_calls), calls_before)
        self.assertTrue(ev_unmapped.answers[-1][1])
        self.assertIn("找不到该语音对应的微信消息", ev_unmapped.answers[-1][0])

        # 5. Clicking busy button directly
        ev_busy = _CallbackEvent(OWNER, b"vtt:busy", chat_id=-4001, msg_id=sent.id)
        await self.b.on_bot_callback(ev_busy)
        self.assertEqual(ev_busy.answers, [("正在转写中，请稍候…", False)])

        # 6. Concurrent double-click on same voice issues only 1 daemon request
        gate = asyncio.Event()
        entered = asyncio.Event()
        slow_calls = 0

        async def slow_transcribe(mid: str, *, timeout: float = 90.0) -> dict:
            nonlocal slow_calls
            slow_calls += 1
            entered.set()
            await gate.wait()
            return {"provider": "wechat", "status": "done", "text": "并发只转一次"}

        self.b.wx.transcribe_voice = slow_transcribe
        ev_a = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=sent.id,
                              msg=_FakeVoiceMessage(sent.id, ""))
        ev_b = _CallbackEvent(OWNER, b"vtt:run", chat_id=-4001, msg_id=sent.id,
                              msg=_FakeVoiceMessage(sent.id, ""))
        t1 = asyncio.create_task(self.b.on_bot_callback(ev_a))
        await entered.wait()
        await self.b.on_bot_callback(ev_b)
        self.assertEqual(ev_b.answers, [("正在转写中，请稍候…", False)])
        gate.set()
        await t1
        self.assertEqual(slow_calls, 1)
        self.assertEqual(self.b.bot.edited[-1][2], "<blockquote>📝 并发只转一次</blockquote>")


if __name__ == "__main__":
    unittest.main()

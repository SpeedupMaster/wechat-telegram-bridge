"""Tests for agent-wechat v4.16.0 - v4.18.0 P1 synchronizations:
- Call Protocol v5 negotiation and `CallVideoFormat.rotationDegrees` outgoing video orientation (#1508)
- Favorites native `?starred=true` filter & `?search=` local search in Mini App and `/fav` (#1516, #1531)
- Refused/failed send `serviceCode` diagnostics across text, media, `/pat`, album batches, and forwards
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.formatting import extract_send_service_code, format_send_reason_display
from bridge.stickers import find_ffmpeg
from bridge.voip_media import (
    FFmpegVideoDecoder,
    FFmpegVideoEncoder,
    ffmpeg_supports_libx264,
)
from bridge.web import load_text
from bridge.webapp.calls import CallSession
from bridge.wechat import (
    CALL_PROTOCOL_VERSIONS,
    TEXT,
    WXCM_KIND_H264,
    WeChatClient,
)
from tests.fakes import (
    BridgeTestMixin,
    FakeBot,
    FakeUser,
    _CallbackEvent,
    _png,
    tg_event,
)
from tests.test_favorites import FavDaemon


def _make_init_data(bot_token: str, user_id: int = 999) -> str:
    pairs = {
        "auth_date": str(int(time.time())),
        "query_id": "AAEAAAE",
        "user": json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


def _solid_i420(width: int, height: int) -> bytes:
    y_size = width * height
    uv_size = (width // 2) * (height // 2)
    return (b"\x90" * y_size) + (b"\x80" * uv_size) + (b"\x80" * uv_size)


def _tg_photo_msg(msg_id: int, *, data: bytes | None = None, grouped_id: int | None = None, text: str = ""):
    raw = data if data is not None else _png()

    async def download_media(file=bytes):
        if file is bytes:
            return raw
        if isinstance(file, str):
            with open(file, "wb") as fp:
                fp.write(raw)
            return file
        return raw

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
        photo=object(),
        video=None,
        video_note=None,
        sticker=None,
        gif=None,
        voice=None,
        file=SimpleNamespace(size=len(raw), mime_type="image/png", name="pic.png", ext=".png"),
        download_media=download_media,
        reply_to=None,
    )


class CallProtocolV5Tests(unittest.IsolatedAsyncioTestCase):
    async def test_protocol_v5_negotiation_and_rotation_degrees_in_webapp_call_session(self):
        self.assertEqual(CALL_PROTOCOL_VERSIONS, (3, 4, 5))
        control_seen: list[dict] = []
        media_seen: list[dict] = []

        async def control(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            hello = await ws.receive_json()
            control_seen.append(hello)
            versions = hello.get("supportedProtocolVersions") or []
            picked = 5 if 5 in versions else 4
            await ws.send_json({
                "type": "hello",
                "protocolVersion": picked,
                "clientId": "ctl-v5",
                "capabilities": {"directAudio": True, "directVideo": True},
                "audioFormat": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
            })
            await ws.close()
            return ws

        async def media(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            attach = await ws.receive_json()
            media_seen.append(attach)
            versions = attach.get("supportedProtocolVersions") or []
            picked = 5 if 5 in versions else 4
            await ws.send_json({
                "type": "media.ready",
                "protocolVersion": picked,
                "sendTracks": [
                    {
                        "media": "audio",
                        "id": 1,
                        "generation": 1,
                        "direction": "send",
                        "format": {"sampleRate": 16000, "channels": 1, "frameMs": 20},
                    },
                    {
                        "media": "video",
                        "id": 65537,
                        "generation": 1,
                        "direction": "send",
                        "active": True,
                        "format": {
                            "codec": "h264",
                            "mode": "passthrough",
                            "maxWidth": 640,
                            "maxHeight": 480,
                            "maxFps": 15,
                            "rotationDegrees": 0,
                        },
                    },
                ],
                "receiveTracks": [],
            })
            await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/v1/accounts/acc1/calls/socket", control)
        app.router.add_get("/v1/accounts/acc1/calls/{call}/media", media)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        wx = WeChatClient(f"http://127.0.0.1:{port}", "tok", "acc1")
        try:
            ctl_sock, hello = await wx.calls_socket()
            self.assertEqual(control_seen[0]["supportedProtocolVersions"], [3, 4, 5])
            self.assertEqual(hello["protocolVersion"], 5)
            self.assertEqual(ctl_sock.protocol_version, 5)
            await ctl_sock.close()

            msock, ready = await wx.call_media("c1", "ctl-v5", "own-1")
            self.assertEqual(media_seen[0]["supportedProtocolVersions"], [3, 4, 5])
            self.assertEqual(ready["protocolVersion"], 5)
            self.assertEqual(msock.protocol_version, 5)
            self.assertEqual(ready["sendTracks"][1]["format"]["rotationDegrees"], 0)
            await msock.close()
        finally:
            await wx.close()
            await runner.cleanup()

        # CallSession.video_send_state forwards rotationDegrees (0 for desktop peer, 90 for mobile, omitted on v3/v4)
        sess = CallSession(SimpleNamespace(), {"call_id": "c1", "terminal": False}, "own-1", True)
        sess.video_send_track = 65537
        sess.video_send_gen = 1
        sess.video_send_active = True
        sess.video_send_format = {
            "codec": "h264",
            "mode": "passthrough",
            "maxWidth": 640,
            "maxHeight": 480,
            "rotationDegrees": 0,
        }
        self.assertEqual(sess.video_send_state()["rotationDegrees"], 0)

        sess.video_send_format["rotationDegrees"] = 90
        self.assertEqual(sess.video_send_state()["rotationDegrees"], 90)

        del sess.video_send_format["rotationDegrees"]
        self.assertNotIn("rotationDegrees", sess.video_send_state())

        call_html = load_text("call.html")
        self.assertIn("vs.rotationDegrees !== 0", call_html)

    async def test_ffmpeg_video_encoder_honors_target_rotation_degrees_for_desktop_and_mobile_peers(self):
        ffmpeg = find_ffmpeg()
        if not ffmpeg or not ffmpeg_supports_libx264(ffmpeg):
            self.skipTest("ffmpeg with libx264 is required for H.264 orientation test")

        async def encode_and_probe(
            in_w: int,
            in_h: int,
            in_rot: int,
            target_rot: int | None,
        ) -> tuple[int, tuple[int, int]]:
            pkts: list[tuple[int, int, bytes]] = []

            async def on_pkt(kind: int, flags: int, payload: bytes) -> None:
                pkts.append((kind, flags, payload))

            enc = FFmpegVideoEncoder(
                codec="h264",
                max_width=640,
                max_height=480,
                max_fps=15,
                target_rotation_deg=target_rot,
                on_packet=on_pkt,
                ffmpeg_path=ffmpeg,
            )
            decoded_dims: list[tuple[int, int, int]] = []

            async def on_dec(i420: bytes, w: int, h: int, rot: int) -> None:
                decoded_dims.append((w, h, rot))

            dec = FFmpegVideoDecoder(on_frame=on_dec, ffmpeg_path=ffmpeg)
            try:
                frame = _solid_i420(in_w, in_h)
                for _ in range(5):
                    await enc.push_i420(frame, in_w, in_h, rotation_deg=in_rot)
                    await asyncio.sleep(0.06)
                for _ in range(40):
                    if len(pkts) >= 3:
                        break
                    await asyncio.sleep(0.04)
                self.assertGreaterEqual(len(pkts), 3)
                self.assertEqual(pkts[0][0], WXCM_KIND_H264)
                for kind, flags, payload in pkts:
                    await dec.push_packet(kind, flags, payload)
                for _ in range(40):
                    if decoded_dims:
                        break
                    await asyncio.sleep(0.04)
                self.assertTrue(decoded_dims)
                return pkts[0][1] & 0x0C, (decoded_dims[0][0], decoded_dims[0][1])
            finally:
                await enc.close()
                await dec.close()

        # 1) Mobile TG portrait (320x180, rot=90) -> Desktop WeChat peer (rotationDegrees=0):
        #    transposes pixels upright to 180x320 and emits WXCM rotation flag 0x00 (0 deg)
        rot_flags_desktop, dims_desktop = await encode_and_probe(320, 180, 90, 0)
        self.assertEqual(rot_flags_desktop, 0x00)
        self.assertEqual(dims_desktop, (180, 320))

        # 2) Mobile TG portrait (320x180, rot=90) -> Mobile WeChat peer (rotationDegrees=90):
        #    zero pixel transpose (stays 320x180) and emits WXCM rotation flag 0x04 (90 deg)
        rot_flags_mobile, dims_mobile = await encode_and_probe(320, 180, 90, 90)
        self.assertEqual(rot_flags_mobile, 0x04)
        self.assertEqual(dims_mobile, (320, 180))

        # 3) Desktop TG landscape (320x180, rot=0) -> Mobile WeChat peer (rotationDegrees=90):
        #    pre-rotates 270 CW (180x320) with WXCM rotation flag 0x04 (90 deg) so 90 CW display is upright 320x180
        rot_flags_desk_to_mob, dims_desk_to_mob = await encode_and_probe(320, 180, 0, 90)
        self.assertEqual(rot_flags_desk_to_mob, 0x04)
        self.assertEqual(dims_desk_to_mob, (180, 320))

        # 4) Legacy v3/v4 daemon (rotationDegrees=None): preserves input rotation metadata without transposing
        rot_flags_legacy, dims_legacy = await encode_and_probe(320, 180, 90, None)
        self.assertEqual(rot_flags_legacy, 0x04)
        self.assertEqual(dims_legacy, (320, 180))


class FavoritesStarredAndSearchSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.bot_token = "123456:ABCDEF_test_token_value"
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token=self.bot_token),
            BridgeConfig(
                web_app_url="https://wx.example.com/app",
                web_app_listen="127.0.0.1:0",
                web_app_name="app",
            ),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FavDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.tg_ready.set()
        self.b._self_wxid = "wxid_me"
        await self.b.wx.resolve_account()

        self.daemon.add_fav_tag(1, "技术", 2)
        self.daemon.add_fav(101, "link", title="架构设计指南", description="分布式共识", tags=[{"id": 1, "name": "技术"}])
        self.daemon.fav_by_id[101]["starred"] = False
        self.daemon.add_fav(102, "text", title="星标备忘录", description="季度重点目标", tags=[{"id": 1, "name": "技术"}])
        self.daemon.fav_by_id[102]["starred"] = True
        self.daemon.add_fav(103, "file", title="深层归档报告.pdf", description="2026 年度总结")
        self.daemon.fav_by_id[103]["starred"] = True

        await self.b.web_app.start()
        port = self.b.web_app._runner.addresses[0][1]
        self.base = f"http://127.0.0.1:{port}/app"
        self.http = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.web_app.stop()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def private(self, text: str):
        box: list[tuple[str, dict]] = []

        async def reply(msg_text, **kw):
            box.append((msg_text, kw))
            return SimpleNamespace(id=len(box))

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def test_utf8_search_trim_and_native_favorites_starred_and_search_with_legacy_fallback(self):
        # UTF-8 256-byte trimming never splits multi-byte characters
        long_zh = "搜" * 100  # 300 UTF-8 bytes
        trimmed = WeChatClient._trim_search_query(long_zh, max_bytes=256)
        self.assertTrue(trimmed)
        self.assertLessEqual(len(trimmed.encode("utf-8")), 256)
        self.assertEqual(len(trimmed), 85)  # 85 * 3 = 255 bytes

        good_init = _make_init_data(self.bot_token, 999)
        data_url = f"{self.base}/favorites/list/data"

        # 1) Mini App native starred=true query and empty-window scanComplete=False continuation
        self.daemon.calls.clear()
        async with self.http.post(data_url, json={"initData": good_init, "action": "list", "type": "starred"}) as r:
            self.assertEqual(r.status, 200)
            st_data = await r.json()
        self.assertEqual([it["id"] for it in st_data["items"]], [102, 103])
        get_fav_calls = [c for c in self.daemon.calls if c[0] == "GET" and c[1] == "favorites"]
        self.assertEqual(get_fav_calls[0][3].get("starred"), "true")

        # Simulate bounded scan windows where item 103 is in window #3 and local details are still syncing
        self.daemon.search_scan_window = 1
        self.daemon.fav_synced = False
        self.daemon.fav_pending_details = 7
        try:
            async with self.http.post(
                data_url,
                json={"initData": good_init, "action": "search", "query": "年度总结"},
            ) as r:
                self.assertEqual(r.status, 200)
                s_data = await r.json()
            self.assertEqual([it["id"] for it in s_data["items"]], [103])
            self.assertIs(s_data["synced"], False)
            self.assertEqual(s_data["pendingDetailsCount"], 7)
        finally:
            self.daemon.search_scan_window = None
            self.daemon.fav_synced = True
            self.daemon.fav_pending_details = 0

        # 2) Pre-v4.17 daemon HTTP 400 fallback for both Mini App starred list & search and Telegram /fav
        self.daemon.legacy_pre_417 = True
        try:
            async with self.http.post(data_url, json={"initData": good_init, "action": "list", "type": "starred"}) as r:
                self.assertEqual(r.status, 200)
                fb_star = await r.json()
            self.assertEqual([it["id"] for it in fb_star["items"]], [102, 103])

            async with self.http.post(
                data_url,
                json={"initData": good_init, "action": "search", "query": "季度重点"},
            ) as r:
                self.assertEqual(r.status, 200)
                fb_search = await r.json()
            self.assertEqual([it["id"] for it in fb_search["items"]], [102])

            tg_search_txt, _ = await self.private("/fav 分布式共识")
            self.assertIn("架构设计指南", tg_search_txt)
        finally:
            self.daemon.legacy_pre_417 = False

        # 3) Telegram /fav starred, /fav star <id>, /fav unstar <id>, and fv_star callback button
        star_list_txt, star_list_kw = await self.private("/fav starred")
        self.assertIn("星标", star_list_txt)
        self.assertIn("星标备忘录", star_list_txt)
        self.assertNotIn("架构设计指南", star_list_txt)
        self.assertEqual(self.b._favorites_web_url(fav_type="starred"), "https://t.me/mybot/app?startapp=f_k_starred")
        self.assertEqual(self.b._favorites_web_url(starred=True), "https://t.me/mybot/app?startapp=f_k_starred")
        btn_labels = [b.text for row in (star_list_kw.get("buttons") or []) for b in row]
        self.assertTrue(any("星标" in t for t in btn_labels))

        star_res_txt, _ = await self.private("/fav star 101")
        self.assertIn("🌟 已标星该收藏", star_res_txt)
        self.assertIs(self.daemon.fav_by_id[101]["starred"], True)

        detail_txt, detail_kw = await self.private("/fav 101")
        self.assertIn("🌟 已标星", detail_txt)
        star_cb_btn = next(b for row in detail_kw["buttons"] for b in row if "取消星标" in b.text)
        cb_data = star_cb_btn.type.data if hasattr(star_cb_btn, "type") else star_cb_btn.data
        cb_ev = _CallbackEvent(999, cb_data)
        await self.b.on_bot_callback(cb_ev)
        self.assertIs(self.daemon.fav_by_id[101]["starred"], False)
        self.assertTrue(any("正在取消星标" in a[0] for a in cb_ev.answers))
        self.assertTrue(any("已取消星标" in e[0] for e in cb_ev.edits))

        # Incomplete sync & pending-details hints in Telegram /fav search
        self.daemon.fav_synced = False
        try:
            sync_txt, _ = await self.private("/fav 季度重点")
            self.assertIn("星标备忘录", sync_txt)
            self.assertIn("首次同步中", sync_txt)
        finally:
            self.daemon.fav_synced = True

        self.daemon.fav_pending_details = 3
        try:
            pend_txt, _ = await self.private("/fav 季度重点")
            self.assertIn("星标备忘录", pend_txt)
            self.assertIn("3 条", pend_txt)
        finally:
            self.daemon.fav_pending_details = 0


class RefusedSendServiceCodeTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    def test_extract_and_format_send_service_code_helpers(self):
        self.assertIsNone(extract_send_service_code(None))
        self.assertIsNone(extract_send_service_code({"serviceCode": True}))
        self.assertEqual(extract_send_service_code({"serviceCode": -44}), -44)
        self.assertEqual(extract_send_service_code({"result": {"serviceCode": -3200}}), -3200)
        self.assertEqual(
            format_send_reason_display({"state": "refused", "code": "not_friend", "serviceCode": -44}),
            "not_friend（微信错误码 -44）",
        )
        self.assertEqual(
            format_send_reason_display({"state": "refused", "code": "not_friend"}),
            "not_friend",
        )
        self.assertEqual(
            format_send_reason_display({"state": "failed", "reason": "media_service_rejected", "serviceCode": -5103059}),
            "微信媒体服务拒绝请求（media_service_rejected）（微信错误码 -5103059）",
        )

    async def test_refused_text_media_pat_album_and_forward_surface_service_code(self):
        from datetime import datetime, timezone
        from telethon import types as tl_types

        self.b.wx_ready = True
        self.b._panel_notice_ttl = 0.01
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -500, "Alice")

        # 1) Refused text send surfaces serviceCode; absent serviceCode preserves exact legacy message
        self.daemon.send_state_override = {"state": "refused", "code": "not_friend", "serviceCode": -44}
        try:
            await self.b.on_tg_message(tg_event(-500, 10, "你好"))
            self.assertIn("not_friend（微信错误码 -44）", self.b.bot.sent[-1].text)
        finally:
            self.daemon.send_state_override = None

        self.daemon.send_state_override = {"state": "refused", "code": "not_friend"}
        try:
            await self.b.on_tg_message(tg_event(-500, 11, "再试一次"))
            self.assertIn("not_friend", self.b.bot.sent[-1].text)
            self.assertNotIn("微信错误码", self.b.bot.sent[-1].text)
        finally:
            self.daemon.send_state_override = None

        # 2) Failed/refused media send surfaces result.serviceCode alongside localized reason
        self.daemon.media_job_override = {
            "state": "failed",
            "reason": "rejected_by_peer",
            "result": {"serviceCode": -24},
        }
        try:
            await self.b.on_tg_message(SimpleNamespace(chat_id=-500, sender_id=999, is_private=False,
                                                       message=_tg_photo_msg(12)))
            self.assertIn("微信错误码 -24", self.b.bot.sent[-1].text)
        finally:
            self.daemon.media_job_override = None

        # 3) /pat command refused NativeSendIntent surfaces serviceCode
        self.daemon.send_state_override = {"state": "refused", "code": "pat_rejected", "serviceCode": -3200}
        try:
            await self.b.on_tg_message(tg_event(-500, 13, "/pat"))
            self.assertIn("pat_rejected（微信错误码 -3200）", self.b.bot.sent[-1].text)
        finally:
            self.daemon.send_state_override = None

        # 4) Failed media_batch item surfaces per-item serviceCode in album failure report
        self.b._tg_album_debounce = 0.02
        self.b._tg_album_max_wait = 0.1
        self.daemon.media_batch_override = {
            "state": "partial",
            "result": {
                "messageIds": ["local-b0"],
                "items": [
                    {
                        "index": 0,
                        "state": "accepted",
                        "messageId": "local-b0",
                        "serverMessageId": "9900",
                        "retryable": False,
                    },
                    {
                        "index": 1,
                        "state": "failed",
                        "reason": "rejected_by_peer",
                        "serviceCode": -88,
                        "retryable": False,
                    },
                ],
            },
        }
        try:
            await self.b.on_tg_message(SimpleNamespace(
                chat_id=-500, sender_id=999, is_private=False,
                message=_tg_photo_msg(20, grouped_id=777),
            ))
            await self.b.on_tg_message(SimpleNamespace(
                chat_id=-500, sender_id=999, is_private=False,
                message=_tg_photo_msg(21, grouped_id=777),
            ))
            for _ in range(40):
                if any("微信错误码 -88" in m.text for m in self.b.bot.sent):
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(any("微信错误码 -88" in m.text for m in self.b.bot.sent))
        finally:
            self.daemon.media_batch_override = None

        # 5) Failed native forward operation surfaces serviceCode
        self.daemon.add_thread("wxid_bob", "Bob")
        self.b.store.link("wxid_bob", -501, "Bob")
        self.daemon.add_message("m_src_1", "wxid_bob", "原文内容", type_=TEXT, sender="wxid_bob", server="62001")
        t0 = 1764811000
        self.b._index_tg_fwd_msg(
            -501,
            "bot",
            SimpleNamespace(id=300, date=datetime.fromtimestamp(t0, tz=timezone.utc), message="原文内容", media=None),
            "wxid_bob",
            "m_src_1",
            "62001",
            sender_kind="bot",
        )
        self.b._native_fwd_debounce = 0.02

        self.daemon.forward_op_override = {
            "state": "failed",
            "error": {"code": "forward_refused"},
            "serviceCode": -105,
            "result": {
                "partial": False,
                "serviceCode": -105,
                "items": [
                    {
                        "sourceMessageId": "m_src_1",
                        "state": "failed",
                        "errorCode": "forward_refused",
                        "serviceCode": -105,
                    },
                ],
            },
        }
        try:
            await self.b.on_tg_message(tg_event(
                -500,
                30,
                "原文内容",
                date=datetime.fromtimestamp(t0 + 60, tz=timezone.utc),
                fwd_from=tl_types.MessageFwdHeader(
                    date=datetime.fromtimestamp(t0, tz=timezone.utc),
                    from_id=tl_types.PeerUser(777),
                ),
            ))
            for _ in range(40):
                if any("微信错误码 -105" in m.text for m in self.b.bot.sent):
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(any("微信错误码 -105" in m.text for m in self.b.bot.sent))
        finally:
            self.daemon.forward_op_override = None


if __name__ == "__main__":
    unittest.main()

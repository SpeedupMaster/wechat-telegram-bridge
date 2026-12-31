"""Tests covering anti-risk-control hardening across deployment, pacing, login, typing, search, and webapp."""
from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from telethon import types

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import WX_MEDIA_DOWNLOAD_CONCURRENCY, Bridge
from bridge.login import _RISK_BLOCK_RENEWAL_CODES, _classify_renewal, _describe_renewal
from bridge.pacing import (
    AsyncPacer,
    is_risk_or_rate_limit_error,
    jittered_delay,
    pace_sleep,
    pacing_scale,
)
from bridge.typing import (
    TYPING_ERROR_BACKOFF_SECONDS,
    TYPING_REFRESH_MIN_SECONDS,
    _classify_tg_action,
)
from bridge.webapp.directory import _DIR_AVATAR_REFRESH_MAX
from bridge.webapp.moments import (
    _MOMENTS_PREWARM_FULL_MAX,
    _MOMENTS_PREWARM_POSTS,
    _MOMENTS_PREWARM_THUMBS_MAX,
)
from bridge.wechat import WeChatClient, WeChatError
from tests.fakes import ACC, OWNER, FakeBot, FakeDaemon, FakeUser


def _make_bridge(tmp: str, daemon: FakeDaemon, **bridge_kw) -> Bridge:
    cfg = Config(
        wechat=WeChatConfig(base_url="http://daemon", token="secret-token", account=ACC),
        telegram=TelegramConfig(api_id=12345, api_hash="hash", bot_token="123:tok"),
        bridge=BridgeConfig(data_dir=tmp, mode="groups", **bridge_kw),
        path=Path(tmp) / "config.toml",
    )
    b = Bridge(cfg, bot_client=FakeBot(), user_client=FakeUser())
    b.bot_me = SimpleNamespace(id=777, username="mybot")
    b.me = SimpleNamespace(id=OWNER)
    b.owner_id = OWNER
    b._self_wxid = "wxid_me"
    b._bot_pair_wait = 0.0
    b.tg_ready.set()
    b.wx_ready = True
    return b


class RiskControlHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.daemon.add_thread("wxid_alice", "Alice", kind="direct")
        self.daemon.add_thread("wxid_bob", "Bob", kind="direct")
        self.b = _make_bridge(self.tmp.name, self.daemon)
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._read_retry_delays = ()
        await self.b.wx.resolve_account()

    async def asyncTearDown(self) -> None:
        while True:
            pending = [t for t in list(self.b._bg_tasks) if not t.done()]
            if not pending:
                break
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        await self.b.wx.http.aclose()
        self.b.store.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------------ R1
    def test_r1_compose_does_not_hardcode_shared_device_name(self):
        root = Path(__file__).resolve().parents[1]
        compose_text = (root / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn("AGENT_WECHAT_COMPUTER_NAME: ${AGENT_WECHAT_COMPUTER_NAME:-}", compose_text)
        self.assertNotIn("AGENT_WECHAT_COMPUTER_NAME:-ubuntu-desktop", compose_text)

    # ------------------------------------------------------------------ R2 pacing module
    async def test_r2_pacing_helpers_and_error_classification(self):
        self.assertTrue(is_risk_or_rate_limit_error(WeChatError(429, "rate_limited")))
        self.assertTrue(is_risk_or_rate_limit_error(WeChatError(401, "auth_required")))
        self.assertTrue(is_risk_or_rate_limit_error(WeChatError(403, "forbidden")))
        self.assertTrue(is_risk_or_rate_limit_error(WeChatError(400, "account_restricted")))
        self.assertFalse(is_risk_or_rate_limit_error(WeChatError(404, "not_found")))
        self.assertFalse(is_risk_or_rate_limit_error(WeChatError(500, "internal_error")))

        with pacing_scale(0.0):
            self.assertEqual(jittered_delay(0.5, 1.0), 0.0)
            self.assertEqual(await pace_sleep(0.5, 1.0), 0.0)

        with pacing_scale(1.0):
            d = jittered_delay(0.4, 0.9)
            self.assertGreaterEqual(d, 0.4)
            self.assertLessEqual(d, 0.9)

        # AsyncPacer runs first slot immediately and staggers subsequent calls
        sleeps: list[float] = []

        async def fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        pacer = AsyncPacer(0.3, 0.6, concurrency=1)
        with mock.patch("bridge.pacing.asyncio.sleep", side_effect=fake_sleep):
            async with pacer.slot(scale=1.0) as w1:
                self.assertEqual(w1, 0.0)
            async with pacer.slot(scale=1.0) as w2:
                self.assertGreater(w2, 0.0)
                self.assertLessEqual(w2, 0.6)
        self.assertEqual(len(sleeps), 1)

    async def test_r2_split_text_and_sync_names_are_paced(self):
        sleeps: list[float] = []

        async def fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        # Multi-chunk text send sleeps between chunks
        long_text = "a" * (70 * 1024)
        with mock.patch("bridge.pacing.asyncio.sleep", side_effect=fake_sleep):
            res = await self.b._send_wx_text_with_optional_quote(
                "wxid_alice", long_text, "k-split", None, None,
            )
        self.assertEqual(res.get("state"), "accepted")
        paced = [s for s in sleeps if s > 0]
        self.assertEqual(len(paced), 1)
        self.assertGreaterEqual(paced[0], 0.45)
        self.assertLessEqual(paced[0], 1.1)

        # Multi-round cmd_sync_names sleeps 3.0-6.0s between rounds
        sleeps.clear()
        rounds = [
            {"state": "succeeded", "result": {"complete": False, "resumeAvailable": True}},
            {"state": "succeeded", "result": {"complete": True, "resumeAvailable": False}},
        ]
        replies: list[str] = []

        class _FakeEvt:
            async def reply(self, text: str, **_kw):
                replies.append(text)

        with (
            mock.patch.object(self.b.wx, "sync_contacts", side_effect=rounds),
            mock.patch("bridge.pacing.asyncio.sleep", side_effect=fake_sleep),
        ):
            await self.b.cmd_sync_names(_FakeEvt())
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 3.0)
        self.assertLessEqual(sleeps[0], 6.0)

    # ------------------------------------------------------------------ R3 bounds & caps
    def test_r3_tightened_prewarm_and_concurrency_constants(self):
        self.assertEqual(WX_MEDIA_DOWNLOAD_CONCURRENCY, 2)
        self.assertLessEqual(_DIR_AVATAR_REFRESH_MAX, 20)
        self.assertLessEqual(_MOMENTS_PREWARM_POSTS, 3)
        self.assertLessEqual(_MOMENTS_PREWARM_THUMBS_MAX, 6)
        self.assertLessEqual(_MOMENTS_PREWARM_FULL_MAX, 1)

    async def test_r3_sync_avatar_skips_when_signed_out_and_serializes(self):
        self.b.wx_state = "signed_out"
        why = await self.b.sync_avatar(-501, "wxid_alice")
        self.assertEqual(why, "signed_out")

        self.b.wx_state = "online"
        self.b.wx_ready = True
        in_flight = 0
        peak = 0

        async def slow_fetch(_uid: str, **_kw):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            return None, "missing"

        self.b.wx._pacing_scale = 0.0
        with (
            mock.patch.object(self.b.wx, "avatar", new=mock.AsyncMock(return_value=None)),
            mock.patch.object(self.b.wx, "fetch_avatar", side_effect=slow_fetch),
        ):
            await asyncio.gather(
                self.b.sync_avatar(-501, "wxid_alice"),
                self.b.sync_avatar(-502, "wxid_bob"),
            )
        self.assertEqual(peak, 1)

    # ------------------------------------------------------------------ R4 login & risk codes
    async def test_r4_renewal_risk_codes_block_auto_relogin_and_persist_startup_guard(self):
        for code in (-2023, -106, -140, -205, -2017, -2018, -2021, -2022, -3, -4, -301, -3002, -3003):
            self.assertIn(code, _RISK_BLOCK_RENEWAL_CODES)
            block_auto, is_risk, note = _classify_renewal({"outcome": "rejected", "serviceCode": code})
            self.assertTrue(block_auto, f"code {code} must block auto-relogin")
            self.assertTrue(is_risk, f"code {code} must be classified as risk block")
            self.assertIn(str(code), note)

        # -100 remains takeover (blocks auto_relogin, not a risk-ban startup lock)
        block_auto, is_risk, note = _classify_renewal({"outcome": "rejected", "serviceCode": -100})
        self.assertTrue(block_auto)
        self.assertFalse(is_risk)
        self.assertIn("-100", note)
        self.assertEqual(_describe_renewal({"outcome": "rejected", "serviceCode": -100}), (True, note))

        # Triggering _on_wx_signed_out with -2023 blocks auto-relogin and persists wx_login_blocked_reason
        self.b.cfg.bridge.auto_relogin = True
        self.b.wx_state = "signed_out"
        await self.b._on_wx_signed_out(renewal={"outcome": "rejected", "serviceCode": -2023})
        self.assertIsNone(self.b._wx_auto_relogin_task)
        self.assertIn("-2023", self.b._get_wx_login_blocked())

        # _mark_wx_online clears the persisted risk block
        self.b._mark_wx_online()
        self.assertEqual(self.b._get_wx_login_blocked(), "")

    async def test_r4_start_login_silent_mode_disables_auto_qr_refresh(self):
        captured: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json
            if request.url.path.endswith("/auth/login"):
                captured.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"id": "op-1", "state": "awaiting_approval"})
            return httpx.Response(200, json={})

        wx = WeChatClient("http://daemon", "tok", account=ACC, poll_initial_delay=0.0)
        await wx.http.aclose()
        wx.http = httpx.AsyncClient(base_url="http://daemon/v1/", transport=httpx.MockTransport(handler))
        try:
            await wx.start_login("k-silent", force_qr=False, silent=True, timeout_seconds=45)
            await wx.start_login("k-interactive", force_qr=True)
        finally:
            await wx.http.aclose()

        self.assertEqual(captured[0]["timeoutSeconds"], 45)
        self.assertIs(captured[0]["allowQr"], False)
        self.assertEqual(captured[0]["qrRefresh"], {"mode": "manual", "maxRefreshes": 0})
        self.assertEqual(captured[1]["timeoutSeconds"], 600)
        self.assertNotIn("allowQr", captured[1])
        self.assertEqual(captured[1]["qrRefresh"], {"mode": "auto", "maxRefreshes": 3})

    # ------------------------------------------------------------------ R5 typing & mark_read
    async def test_r5_typing_ignores_non_wechat_actions_and_backs_off_on_rate_limit(self):
        self.assertGreaterEqual(TYPING_REFRESH_MIN_SECONDS, 6.0)
        self.assertEqual(_classify_tg_action(types.SendMessageTypingAction()), (True, "typing"))
        self.assertEqual(_classify_tg_action(types.SendMessageRecordAudioAction()), (True, "recording"))
        self.assertIsNone(_classify_tg_action(types.SendMessageChooseStickerAction()))
        self.assertIsNone(_classify_tg_action(types.SendMessageUploadPhotoAction(progress=50)))
        self.assertIsNone(_classify_tg_action(types.SendMessageUploadDocumentAction(progress=50)))
        self.assertIsNone(_classify_tg_action(types.SendMessageUploadVideoAction(progress=50)))

        # 429 rate-limit response triggers circuit-breaker backoff
        self.b.store.link("wxid_alice", -501, "Alice")
        self.b._typing_refresh_seconds = 0.0
        self.daemon.typing_error = (429, "rate_limited")
        upd = types.UpdateChatUserTyping(
            chat_id=501, from_id=types.PeerUser(OWNER), action=types.SendMessageTypingAction(),
        )
        await self.b.on_tg_typing(upd)
        self.assertEqual(len(self.daemon.typing_calls), 1)
        self.assertGreater(self.b._typing_backoff_until, time.monotonic() + TYPING_ERROR_BACKOFF_SECONDS - 5.0)

        # Subsequent typing update during backoff makes zero daemon calls
        self.daemon.typing_error = None
        await self.b.on_tg_typing(upd)
        self.assertEqual(len(self.daemon.typing_calls), 1)

    async def test_r5_mark_read_cooldown_coalesces_burst_and_resets_on_incoming(self):
        self.daemon.threads["wxid_alice"]["unreadCount"] = 2
        await self.b.wx.mark_read("wxid_alice")
        self.assertEqual(self.daemon.marked_read, ["wxid_alice"])

        # Immediate second mark_read for same thread is coalesced within cooldown
        self.daemon.threads["wxid_alice"]["unreadCount"] = 1
        await self.b.wx.mark_read("wxid_alice")
        self.assertEqual(self.daemon.marked_read, ["wxid_alice"])

        # Incoming message resets cooldown immediately
        self.b.wx.note_incoming_message("wxid_alice")
        await self.b.wx.mark_read("wxid_alice")
        self.assertEqual(self.daemon.marked_read, ["wxid_alice", "wxid_alice"])

    # ------------------------------------------------------------------ R6 discover_contact
    async def test_r6_discover_contact_caches_and_paces_consecutive_lookups(self):
        calls: list[dict] = []
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json
            if request.url.path.endswith("/search/contacts"):
                payload = json.loads(request.content.decode("utf-8"))
                calls.append(payload)
                return httpx.Response(200, json={"recipientRef": f"ref:{payload['query']}", "source": "search"})
            return httpx.Response(200, json={})

        async def fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        wx = WeChatClient("http://daemon", "tok", account=ACC, poll_initial_delay=0.0)
        await wx.http.aclose()
        wx.http = httpx.AsyncClient(base_url="http://daemon/v1/", transport=httpx.MockTransport(handler))
        try:
            with mock.patch("bridge.pacing.asyncio.sleep", side_effect=fake_sleep):
                r1 = await wx.discover_contact("alice_id")
                # Identical query within 60s hits cache (0 extra CGI calls, 0 sleep)
                r2 = await wx.discover_contact("alice_id")
                # Different query triggers pacing delay [1.5, 2.5]
                r3 = await wx.discover_contact("bob_id")
        finally:
            await wx.http.aclose()

        self.assertEqual(r1["recipientRef"], "ref:alice_id")
        self.assertEqual(r2["recipientRef"], "ref:alice_id")
        self.assertEqual(r3["recipientRef"], "ref:bob_id")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 1.5)
        self.assertLessEqual(sleeps[0], 2.5)

    # ------------------------------------------------------------------ R7 OA cover cache & proxy
    async def test_r7_oa_article_cover_uses_cache_and_article_proxy(self):
        self.b.cfg.bridge.article_proxy = "socks5://127.0.0.1:1080"
        self.b.wx._pacing_scale = 0.0
        seen_proxies: list[str] = []

        async def fake_fetch(url: str, *, proxy: str = "", **_kw):
            seen_proxies.append(proxy)
            html = '<meta property="og:image" content="https://mmbiz.qpic.cn/cover.jpg">'
            return html.encode("utf-8"), "text/html", url

        url = "https://mp.weixin.qq.com/s?__biz=MzA1&mid=100&idx=1&sn=abc"
        with mock.patch("bridge.webapp.moments._fetch_public_bytes", side_effect=fake_fetch):
            c1 = await self.b._fetch_oa_article_cover_url(url)
            c2 = await self.b._fetch_oa_article_cover_url(url)

        self.assertEqual(c1, "https://mmbiz.qpic.cn/cover.jpg")
        self.assertEqual(c2, "https://mmbiz.qpic.cn/cover.jpg")
        self.assertEqual(seen_proxies, ["socks5://127.0.0.1:1080"])

    async def test_r2_batch_label_and_fav_mutations_serialize_and_abort_on_rate_limit(self):
        from aiohttp.test_utils import make_mocked_request
        from bridge.webapp.server import WebApp

        self.b.web_app = WebApp(self.b, "https://example.test", "127.0.0.1:0")
        app = self.b.web_app
        self.b.wx._pacing_scale = 0.0

        # 1) label_set_members aborts remaining contacts immediately upon 429 rate_limited
        called_labels: list[str] = []

        async def fake_contact(uid: str) -> dict:
            return {"id": uid, "privacyVersion": "v1", "labels": []}

        async def fake_set_labels(uid: str, desired: list[int], ver: str, key: str) -> dict:
            called_labels.append(uid)
            if len(called_labels) == 2:
                raise WeChatError(429, "rate_limited")
            return {"state": "succeeded"}

        req = make_mocked_request("POST", "/directory/main/data")
        eid = "main"
        ticket = "ok-ticket"
        with (
            mock.patch.object(app, "_resolve_directory_entry", return_value="main"),
            mock.patch.object(app, "_authorize_directory", return_value=""),
            mock.patch.object(app, "_build_directory_state", new=mock.AsyncMock(return_value={})),
            mock.patch.object(self.b.wx, "contact", side_effect=fake_contact),
            mock.patch.object(self.b.wx, "set_contact_labels", side_effect=fake_set_labels),
            mock.patch("bridge.webapp.directory.read_json_payload", new=mock.AsyncMock(return_value=(
                {"action": "label_set_members", "ticket": ticket, "labelId": 5, "addIds": ["u1", "u2", "u3", "u4"]},
                None,
            ))),
        ):
            req.match_info["eid"] = eid
            resp = await app._directory_data(req)
        self.assertEqual(resp.status, 200)
        # u3 and u4 must NOT be called after u2 hit 429 rate_limited
        self.assertEqual(called_labels, ["u1", "u2"])

        # 2) batch_delete_fav aborts remaining items immediately upon 429 rate_limited
        called_del: list[int] = []

        async def fake_del_fav(fid: int) -> dict:
            called_del.append(fid)
            if len(called_del) == 2:
                raise WeChatError(429, "rate_limited")
            return {"outcome": "applied"}

        req2 = make_mocked_request("POST", "/favorites/main/data")
        req2.match_info["eid"] = "main"
        with (
            mock.patch.object(app, "_authorize_favorites", return_value=""),
            mock.patch.object(self.b.wx, "delete_favorite", side_effect=fake_del_fav),
            mock.patch.object(self.b.wx, "favorite_tags", new=mock.AsyncMock(return_value=[])),
            mock.patch("bridge.webapp.favorites.read_json_payload", new=mock.AsyncMock(return_value=(
                {"action": "batch_delete_fav", "ticket": ticket, "favIds": [101, 102, 103, 104]},
                None,
            ))),
        ):
            resp2 = await app._favorites_data(req2)
        self.assertEqual(resp2.status, 200)
        self.assertEqual(called_del, [101, 102])

    async def test_r3_webapp_upstream_avatar_negative_caches_failed_fetch(self):
        from bridge.webapp.server import WebApp

        self.b.web_app = WebApp(self.b, "https://example.test", "127.0.0.1:0")
        app = self.b.web_app
        self.b.wx._pacing_scale = 0.0
        calls = 0

        async def fake_fetch_avatar(uid: str, **_kw):
            nonlocal calls
            calls += 1
            return None, "refresh failed: not_found"

        with (
            mock.patch.object(self.b.wx, "avatar", new=mock.AsyncMock(return_value=None)),
            mock.patch.object(self.b.wx, "fetch_avatar", side_effect=fake_fetch_avatar),
        ):
            self.assertIsNone(await app._get_history_avatar("wxid_no_avatar"))
            # Second call hits _avatar_upstream_missing negative cache without calling fetch_avatar again
            self.assertIsNone(await app._get_history_avatar("wxid_no_avatar"))
        self.assertEqual(calls, 1)
        self.assertIn("wxid_no_avatar", app._avatar_upstream_missing)

    async def test_r4_ensure_wechat_pauses_auto_login_when_risk_blocked(self):
        self.b.wx_ready = False
        self.b._set_wx_login_blocked("微信风控或安全策略拒绝了会话续期（错误码 -2023）")
        self.b.wx_idle_auth_check_interval = 0.05
        login_started = False

        async def fail_if_called(*_a, **_kw):
            nonlocal login_started
            login_started = True
            return False

        # First account_info reports unauthenticated; second reports authenticated so ensure_wechat exits cleanly.
        infos = [
            {"authenticated": False, "connection": "disconnected"},
            {"authenticated": True, "connection": "online"},
        ]
        with (
            mock.patch.object(self.b.wx, "resolve_account", new=mock.AsyncMock(return_value=ACC)),
            mock.patch.object(self.b.wx, "account_info", side_effect=infos),
            mock.patch.object(self.b, "wechat_login", side_effect=fail_if_called),
            mock.patch.object(self.b, "_sync_self_wxid", new=mock.AsyncMock(return_value="wxid_me")),
        ):
            await asyncio.wait_for(self.b.ensure_wechat(), timeout=2.0)

        self.assertFalse(login_started, "ensure_wechat must not auto-start login when wx_login_blocked_reason is set")
        self.assertTrue(any("安全/风控保护" in m.text for m in self.b.bot.sent))

    async def test_r4_sse_risk_code_cancels_pending_monitor_auto_relogin(self):
        # Simulate wechat_monitor noticing signed_out first (no renewal metadata -> schedules auto-relogin),
        # followed by SSE account.connection auth_required carrying risk-control code -2023.
        self.b.cfg.bridge.auto_relogin = True
        self.b.cfg.bridge.auto_relogin_delay_min = 60.0
        self.b.cfg.bridge.auto_relogin_delay_max = 60.0
        self.b.wx_state = "signed_out"
        await self.b._on_wx_signed_out(renewal=None)
        self.assertEqual(self.b._wx_auto_relogin_phase, "waiting")

        await self.b.on_wx_connection_event(
            {"state": "auth_required", "renewal": {"outcome": "rejected", "serviceCode": -2023}},
        )
        self.assertTrue(self.b._wx_auto_relogin_cancel.is_set())
        self.assertIn("-2023", self.b._get_wx_login_blocked())
        if self.b._wx_auto_relogin_task is not None:
            await asyncio.gather(self.b._wx_auto_relogin_task, return_exceptions=True)

    async def test_r6_search_official_account_caches_and_paces(self):
        calls: list[dict] = []
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            import json
            if request.url.path.endswith("/official-accounts/search"):
                payload = json.loads(request.content.decode("utf-8"))
                calls.append(payload)
                return httpx.Response(200, json={"account": {"id": f"gh_{payload['query']}"}})
            return httpx.Response(200, json={})

        async def fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        wx = WeChatClient("http://daemon", "tok", account=ACC, poll_initial_delay=0.0)
        await wx.http.aclose()
        wx.http = httpx.AsyncClient(base_url="http://daemon/v1/", transport=httpx.MockTransport(handler))
        try:
            with mock.patch("bridge.pacing.asyncio.sleep", side_effect=fake_sleep):
                r1 = await wx.search_official_account("oa_one")
                r2 = await wx.search_official_account("oa_one")
                r3 = await wx.search_official_account("oa_two")
        finally:
            await wx.http.aclose()

        self.assertEqual(r1["account"]["id"], "gh_oa_one")
        self.assertEqual(r2["account"]["id"], "gh_oa_one")
        self.assertEqual(r3["account"]["id"], "gh_oa_two")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 1.5)
        self.assertLessEqual(sleeps[0], 2.5)


if __name__ == "__main__":
    unittest.main()

"""Tests for agent-wechat v4.17.0 - v4.18.0 P2 sync:
- Native Official Accounts endpoints, non-gh_ /oaforum routing, custom menu clicks, follow/unfollow & feed
- Me Mini App 24-hour personal text status (GET/PUT/DELETE /profile/status & /profile/status/icons)
- Mini Program card copyable metadata (GET /messages/{id} miniProgram: appId, appUsername, pagePath)
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.formatting import format_mini_program_meta, format_wx_body
from bridge.webapp import WebApp
from tests.fakes import ACC, AVATAR, OWNER, BridgeTestMixin, FakeBot, FakeDaemon, FakeUser, _init_data

BOT_TOKEN = "123456:TEST_P2_BOT_TOKEN"


class OfficialAccountsAndMeStatusWebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.daemon.self_wxid = "wxid_self_p2"
        self.daemon.own_avatar = (AVATAR, "image/png")
        self.daemon.add_contact("wxid_alice", "Alice", relation="friend")
        # Non-gh_ verified system/enterprise Official Account present in both GET /official-accounts and GET /contacts
        self.daemon.add_contact("cmbchina_95555", "招商银行", relation="friend")
        self.daemon.add_official_account(
            "cmbchina_95555",
            "招商银行",
            alias="cmb95555",
            kind="service",
            verified=True,
            verifyInfo="招商银行股份有限公司",
            signature="因您而变",
            starred=True,
            buttons=[
                {
                    "name": "我的账户",
                    "kind": "group",
                    "subItems": [
                        {"id": "101", "name": "账单查询", "kind": "click", "key": "BILL_QUERY"},
                        {"id": "102", "name": "官网首页", "kind": "view", "url": "https://mp.weixin.qq.com/s/cmb_home"},
                    ],
                },
            ],
        )
        self.daemon.add_official_account(
            "gh_daily_tech",
            "科技早报",
            alias="daily_tech",
            kind="subscription",
            verified=False,
            signature="每日科技资讯精选",
        )
        cfg = Config(
            wechat=WeChatConfig(base_url="http://daemon", token="secret-token", account=ACC),
            telegram=TelegramConfig(api_id=12345, api_hash="hash", bot_token=BOT_TOKEN),
            bridge=BridgeConfig(
                data_dir=self.tmp.name,
                mode="topics",
                web_app_url="https://bridge.example",
                web_app_listen="127.0.0.1:0",
                web_app_name="app",
            ),
            path=Path(self.tmp.name) / "config.toml",
        )
        self.b = Bridge(cfg, bot_client=FakeBot(), user_client=FakeUser())
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.me = SimpleNamespace(id=OWNER)
        self.b.owner_id = OWNER
        self.b.forum_chat = -1001111111111
        self.b.oa_forum_chat = -1002222222222
        self.b.tg_ready.set()
        self.b.wx_ready = True
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.wa = WebApp(self.b, "https://bridge.example", "127.0.0.1:0", "app")
        self.b.web_app = self.wa
        await self.wa.start()
        self.base = f"http://127.0.0.1:{self.wa.bound_port}"
        self.http = aiohttp.ClientSession()
        self.init_data = _init_data(BOT_TOKEN, OWNER)

    async def asyncTearDown(self):
        await self.http.close()
        await self.wa.stop()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def test_native_official_accounts_classification_and_oaforum_routing(self):
        url = f"{self.base}/directory/main/data"
        async with self.http.post(url, json={"initData": self.init_data}) as r:
            self.assertEqual(r.status, 200)
            snap = await r.json()

        friend_ids = {f["id"] for f in snap["friends"]}
        oa_by_id = {o["id"]: o for o in snap["officialAccounts"]}
        self.assertIn("wxid_alice", friend_ids)
        # Non-gh_ verified Official Account must be classified under officialAccounts and excluded from friends
        self.assertNotIn("cmbchina_95555", friend_ids)
        self.assertIn("cmbchina_95555", oa_by_id)
        self.assertIn("gh_daily_tech", oa_by_id)

        cmb = oa_by_id["cmbchina_95555"]
        self.assertEqual(cmb["kind"], "service")
        self.assertTrue(cmb["verified"])
        self.assertEqual(cmb["verifyInfo"], "招商银行股份有限公司")
        self.assertTrue(cmb["starred"])
        self.assertTrue(cmb["hasMenu"])
        self.assertEqual(cmb["menuItemCount"], 1)

        # Bridge now tracks cmbchina_95555 as a known OA and routes it to oa_forum_chat instead of forum_chat
        self.assertTrue(self.b._is_oa("cmbchina_95555"))
        self.assertEqual(self.b._target_forum("cmbchina_95555"), -1002222222222)
        self.assertEqual(self.b._target_forum("wxid_alice"), -1001111111111)

        # _wx_search_candidates (/find) tags known OAs as business and discovers pure native OAs via GET /official-accounts?q=...
        self.daemon.add_official_account("service_95599", "中国农业银行", kind="service", verified=True)
        hits = await self.b._wx_search_candidates("招商")
        hits_by_id = {c["id"]: c for c in hits}
        self.assertIn("cmbchina_95555", hits_by_id)
        self.assertEqual(hits_by_id["cmbchina_95555"]["classification"], {"category": "business"})
        self.assertTrue(self.b._is_oa(hits_by_id["cmbchina_95555"]))

        abc_hits = await self.b._wx_search_candidates("农业银行")
        abc_by_id = {c["id"]: c for c in abc_hits}
        self.assertIn("service_95599", abc_by_id)
        self.assertEqual(abc_by_id["service_95599"]["classification"], {"category": "business"})
        self.assertTrue(self.b._is_oa("service_95599"))

    async def test_legacy_daemon_without_official_accounts_api_falls_back_to_contacts_search(self):
        self.daemon.legacy_no_oa_api = True
        self.daemon.add_contact("gh_legacy_news", "旧版早报", relation="non_contact")
        self.wa.invalidate_all_caches()
        self.b.store.set("directory:v1", "")

        url = f"{self.base}/directory/main/data"
        async with self.http.post(url, json={"initData": self.init_data}) as r:
            self.assertEqual(r.status, 200)
            snap = await r.json()

        oa_ids = {o["id"] for o in snap["officialAccounts"]}
        self.assertIn("gh_legacy_news", oa_ids)

    async def test_directory_oa_detail_menu_click_star_follow_unfollow_and_feed(self):
        url = f"{self.base}/directory/main/data"
        async with self.http.post(url, json={"initData": self.init_data}) as r:
            self.assertEqual(r.status, 200)
            snap = await r.json()
        ticket = snap["ticket"]

        # 1) oa_detail + menu tree serialization (with built-in readerUrl for view buttons)
        async with self.http.post(
            url, json={"ticket": ticket, "action": "oa_detail", "uid": "cmbchina_95555", "refresh": True},
        ) as r:
            self.assertEqual(r.status, 200)
            det = (await r.json())["oa"]
        self.assertEqual(det["id"], "cmbchina_95555")
        self.assertEqual(len(det["buttons"]), 1)
        subs = det["buttons"][0]["subItems"]
        self.assertEqual(subs[0]["kind"], "click")
        self.assertEqual(subs[0]["key"], "BILL_QUERY")
        self.assertTrue(subs[1]["readerUrl"])

        # 2) oa_menu_click triggers POST /official-accounts/{id}/menu-clicks with Idempotency-Key
        async with self.http.post(
            url,
            json={
                "ticket": ticket,
                "action": "oa_menu_click",
                "uid": "cmbchina_95555",
                "buttonId": "101",
                "key": "BILL_QUERY",
            },
        ) as r:
            self.assertEqual(r.status, 200)
            click_res = await r.json()
        self.assertTrue(click_res["ok"])
        self.assertEqual(len(self.daemon.oa_menu_clicks), 1)
        c_uid, c_body, c_idem = self.daemon.oa_menu_clicks[0]
        self.assertEqual(c_uid, "cmbchina_95555")
        self.assertEqual(c_body, {"buttonId": 101, "key": "BILL_QUERY"})
        self.assertTrue(c_idem)

        # 3) oa_star toggles star via PUT /official-accounts/{id}/star (without Idempotency-Key)
        async with self.http.post(
            url, json={"ticket": ticket, "action": "oa_star", "uid": "gh_daily_tech", "starred": True},
        ) as r:
            self.assertEqual(r.status, 200)
            star_res = await r.json()
        self.assertTrue(star_res["starred"])
        self.assertTrue(self.daemon.official_accounts["gh_daily_tech"]["starred"])

        # 4) oa_search + oa_follow + oa_unfollow
        self.daemon.oa_search_results["wechat_sec"] = {
            "displayName": "微信安全中心",
            "alias": "wechat_sec",
            "kind": "service",
            "verified": True,
            "verifyInfo": "深圳市腾讯计算机系统有限公司",
            "signature": "守护账号安全",
            "hasMenu": False,
            "menuItemCount": 0,
            "followed": False,
            "targetRef": "oaref_sec_001",
            "_accountId": "wxsec_official",
            "expiresAt": 1900000000,
        }
        async with self.http.post(
            url, json={"ticket": ticket, "action": "oa_search", "query": "wechat_sec"},
        ) as r:
            self.assertEqual(r.status, 200)
            sr = (await r.json())["result"]
        self.assertEqual(sr["targetRef"], "oaref_sec_001")
        self.assertFalse(sr["followed"])

        async with self.http.post(
            url, json={"ticket": ticket, "action": "oa_follow", "targetRef": "oaref_sec_001"},
        ) as r:
            self.assertEqual(r.status, 200)
            fol = await r.json()
        self.assertEqual(fol["followedId"], "wxsec_official")
        self.assertTrue(self.b._is_oa("wxsec_official"))
        self.assertIn("wxsec_official", {o["id"] for o in fol["officialAccounts"]})

        async with self.http.post(
            url, json={"ticket": ticket, "action": "oa_unfollow", "uid": "wxsec_official"},
        ) as r:
            self.assertEqual(r.status, 200)
            unf = await r.json()
        self.assertEqual(unf["unfollowedId"], "wxsec_official")
        self.assertFalse(self.b._is_oa("wxsec_official"))
        self.assertNotIn("wxsec_official", {o["id"] for o in unf["officialAccounts"]})

        # 5) oa_feed advances across empty scanComplete=False search windows and attaches readerUrl
        self.daemon.oa_feed_pages = [
            {"items": [], "nextCursor": "1", "scanComplete": False},
            {
                "items": [
                    {
                        "messageId": "m-oa-1",
                        "accountId": "cmbchina_95555",
                        "accountName": "招商银行",
                        "accountKind": "service",
                        "createdAt": "2026-12-27T01:30:00Z",
                        "articles": [
                            {
                                "index": 0,
                                "title": "年度账单出炉",
                                "digest": "点击查看 2026 年度收支报告",
                                "url": "https://mp.weixin.qq.com/s/annual_2026",
                                "articleReadable": True,
                            },
                        ],
                    },
                ],
                "nextCursor": None,
                "scanComplete": True,
            },
        ]
        async with self.http.post(
            url, json={"ticket": ticket, "action": "oa_feed", "search": "年度账单"},
        ) as r:
            self.assertEqual(r.status, 200)
            feed = await r.json()
        self.assertTrue(feed["scanComplete"])
        self.assertEqual(len(feed["items"]), 1)
        art0 = feed["items"][0]["articles"][0]
        self.assertEqual(art0["title"], "年度账单出炉")
        self.assertTrue(art0["readerUrl"])

    async def test_me_24h_personal_status_lifecycle_and_legacy_fallback(self):
        self.wa._labels_cache = (
            ([{"id": 3, "name": "家人", "sortOrder": 1}, {"id": 5, "name": "死党", "sortOrder": 2}], False, ""),
            1e12,
        )
        url = f"{self.base}/me/self/data"

        # 1) Initial load reports statusSupported=True and status=None
        async with self.http.post(url, json={"initData": self.init_data}) as r:
            self.assertEqual(r.status, 200)
            init_res = await r.json()
        self.assertTrue(init_res["statusSupported"])
        self.assertIsNone(init_res["status"])
        ticket = init_res["ticket"]

        # 2) status_icons returns WeChat status icon groups + contact labels
        async with self.http.post(url, json={"ticket": ticket, "action": "status_icons"}) as r:
            self.assertEqual(r.status, 200)
            cat = await r.json()
        self.assertEqual(cat["groups"][0]["id"], "mood")
        self.assertTrue(any(ic["id"] == "userdefine" and ic["customLabelAllowed"] for ic in cat["groups"][0]["icons"]))
        self.assertEqual([lb["name"] for lb in cat["labels"]], ["家人", "死党"])

        # 3) Validation: userdefine without iconLabel & visible_to without audience are rejected (400)
        async with self.http.post(
            url,
            json={
                "ticket": ticket,
                "action": "set_status",
                "iconId": "userdefine",
                "text": "出发看海",
                "visibility": {"kind": "everyone"},
            },
        ) as r:
            self.assertEqual(r.status, 400)

        async with self.http.post(
            url,
            json={
                "ticket": ticket,
                "action": "set_status",
                "iconId": "1080",
                "text": "周末愉快",
                "visibility": {"kind": "visible_to", "users": [], "labelIds": []},
            },
        ) as r:
            self.assertEqual(r.status, 400)

        # 4) Publish custom userdefine status with label-scoped visibility
        async with self.http.post(
            url,
            json={
                "ticket": ticket,
                "action": "set_status",
                "iconId": "userdefine",
                "iconLabel": "去看海",
                "text": "海风正好 [太阳]",
                "visibility": {"kind": "visible_to", "users": [], "labelIds": [3, 5]},
            },
        ) as r:
            self.assertEqual(r.status, 200)
            pub = await r.json()
        st = pub["status"]
        self.assertEqual(st["iconId"], "userdefine")
        self.assertEqual(st["iconLabel"], "去看海")
        self.assertIn("☀️", st["textRendered"])
        self.assertEqual(st["visibility"], {"kind": "visible_to", "users": [], "labelIds": [3, 5]})

        # Subsequent GET reflects active status
        async with self.http.post(url, json={"ticket": ticket}) as r:
            self.assertEqual(r.status, 200)
            reloaded = await r.json()
        self.assertEqual(reloaded["status"]["iconLabel"], "去看海")

        # 5) Clear active status
        async with self.http.post(url, json={"ticket": ticket, "action": "clear_status"}) as r:
            self.assertEqual(r.status, 200)
            clr = await r.json()
        self.assertTrue(clr["cleared"])
        self.assertIsNone(clr["status"])

        # 6) Legacy < 4.17.0 daemon without /profile/status degrades gracefully with statusSupported=False
        self.daemon.legacy_no_status_api = True
        async with self.http.post(url, json={"ticket": ticket}) as r:
            self.assertEqual(r.status, 200)
            leg = await r.json()
        self.assertFalse(leg["statusSupported"])
        self.assertIsNone(leg["status"])
        self.assertIn("profile", leg)

    async def test_me_status_english_daemon_catalog_localized_to_official_wechat_zh(self):
        url = f"{self.base}/me/self/data"
        self.daemon.own_status_icon_groups = [
            {
                "id": "g_feelings",
                "name": "Feelings",
                "icons": [
                    {"id": "1000", "label": "Happy"},
                    {"id": "1001", "label": "Broken"},
                    {"id": "1002", "label": "Luck Come to Me"},
                    {"id": "1003", "label": "We Got This"},
                    {"id": "1004", "label": "Exhausted"},
                    {"id": "1005", "label": "Zoning Out"},
                    {"id": "1006", "label": "Fighting"},
                    {"id": "1007", "label": "Low Mood"},
                    {"id": "1008", "label": "Thinking"},
                    {"id": "1009", "label": "Energetic"},
                    {"id": "1010", "label": "bot"},
                ],
            },
            {
                "id": "g_work",
                "name": "Work & Study",
                "icons": [
                    {"id": "1021", "label": "Working"},
                    {"id": "1022", "label": "Studying"},
                    {"id": "1023", "label": "Busy"},
                    {"id": "1024", "label": "Slacking"},
                    {"id": "1025", "label": "Business Trip"},
                    {"id": "1026", "label": "Heading Home"},
                    {"id": "1027", "label": "Do Not Disturb"},
                ],
            },
            {
                "id": "g_act",
                "name": "Activities",
                "icons": [
                    {"id": "1050", "label": "Hanging Out"},
                    {"id": "1051", "label": "Check-in"},
                    {"id": "1052", "label": "Working Out"},
                    {"id": "1053", "label": "Coffee"},
                    {"id": "1054", "label": "Milk Tea"},
                    {"id": "1055", "label": "Eating"},
                    {"id": "1056", "label": "Parenting"},
                    {"id": "1057", "label": "Saving the World"},
                    {"id": "1058", "label": "Selfie"},
                ],
            },
            {
                "id": "g_breaks",
                "name": "Breaks",
                "icons": [
                    {"id": "1060", "label": "Meditating"},
                    {"id": "1061", "label": "Staying Home"},
                    {"id": "1062", "label": "Sleeping"},
                    {"id": "1063", "label": "Petting Cat"},
                    {"id": "1064", "label": "Walking Dog"},
                    {"id": "1065", "label": "Gaming"},
                    {"id": "1066", "label": "Listening to Music"},
                ],
            },
            {
                "id": "g_more",
                "name": "More",
                "icons": [
                    {"id": "userdefine", "label": "(Unknown)", "customLabelAllowed": True},
                ],
            },
        ]
        self.daemon.own_status_data = {
            "statusId": "st_en_1",
            "iconId": "1002",
            "iconLabel": "Luck Come to Me",
            "text": "好运来",
            "visibility": {"kind": "everyone"},
        }

        async with self.http.post(url, json={"initData": self.init_data}) as r:
            self.assertEqual(r.status, 200)
            init_res = await r.json()
        self.assertEqual(init_res["status"]["iconLabel"], "求锦鲤")
        self.assertEqual(init_res["status"]["iconKey"], "koi")
        ticket = init_res["ticket"]

        async with self.http.post(url, json={"ticket": ticket, "action": "status_icons"}) as r:
            self.assertEqual(r.status, 200)
            cat = await r.json()

        groups = cat["groups"]
        self.assertEqual(
            [g["name"] for g in groups],
            ["心情想法", "工作学习", "活动", "休息", "更多"],
        )
        self.assertEqual(
            [ic["label"] for ic in groups[0]["icons"]],
            ["美滋滋", "裂开", "求锦鲤", "等天晴", "疲惫", "发呆", "冲", "emo", "胡思乱想", "元气满满", "bot"],
        )
        self.assertEqual(
            [ic["label"] for ic in groups[1]["icons"]],
            ["搬砖", "沉迷学习", "忙", "摸鱼", "出差", "飞奔回家", "勿扰模式"],
        )
        self.assertEqual(
            [ic["label"] for ic in groups[2]["icons"]],
            ["浪", "打卡", "运动", "喝咖啡", "喝奶茶", "干饭", "带娃", "拯救世界", "自拍"],
        )
        self.assertEqual(
            [ic["label"] for ic in groups[3]["icons"]],
            ["闭关", "宅", "睡觉", "吸猫", "遛狗", "玩游戏", "听歌"],
        )
        self.assertEqual(groups[4]["icons"][0]["label"], "(未知)")
        # Original daemon icon IDs are never mutated
        self.assertEqual(groups[0]["icons"][0]["id"], "1000")
        self.assertEqual(groups[0]["icons"][0]["iconKey"], "happy")
        self.assertEqual(groups[0]["icons"][2]["iconKey"], "koi")
        self.assertEqual(groups[3]["icons"][3]["iconKey"], "cat")

        # userdefine custom English label is preserved verbatim (not force-translated)
        self.daemon.own_status_data = {
            "statusId": "st_custom",
            "iconId": "userdefine",
            "iconLabel": "Happy Coding",
            "text": "",
            "visibility": {"kind": "everyone"},
        }
        async with self.http.post(url, json={"ticket": ticket}) as r:
            self.assertEqual(r.status, 200)
            cust = await r.json()
        self.assertEqual(cust["status"]["iconLabel"], "Happy Coding")
        self.assertEqual(cust["status"]["iconKey"], "custom")

    def test_me_status_live_english_daemon_variants_localized(self):
        from bridge.webapp.me import _resolve_status_icon_display

        cases = [
            ("1021", "Hardworking", ("搬砖", "brick")),
            ("1021", "Hardworker", ("搬砖", "brick")),
            ("1024", "Slackin'", ("摸鱼", "slack")),
            ("1024", "Slackin’", ("摸鱼", "slack")),
            ("1025", "Work Trip", ("出差", "trip")),
            ("1051", "Checking-in", ("打卡", "checkin")),
            ("1051", "Checking In", ("打卡", "checkin")),
            ("1051", "Checking Out", ("打卡", "checkin")),
            ("1056", "Super Parent", ("带娃", "kids")),
            ("1058", "Taking Selfie", ("自拍", "selfie")),
            ("1058", "Taking Selfies", ("自拍", "selfie")),
            ("1061", "Chillin' at Home", ("宅", "stayhome")),
            ("1061", "Chillin’ at Home", ("宅", "stayhome")),
            ("1063", "Playing with Cat", ("吸猫", "cat")),
            ("1063", "Playing with Cats", ("吸猫", "cat")),
            ("1063", "Playing with a Cat", ("吸猫", "cat")),
            ("1064", "Walking the Dog", ("遛狗", "dog")),
            ("1064", "Playing with Dog", ("遛狗", "dog")),
            ("1065", "Playing Games", ("玩游戏", "game")),
            ("1066", "Listening to Music", ("听歌", "music")),
        ]
        for icon_id, raw_label, expected in cases:
            self.assertEqual(
                _resolve_status_icon_display(icon_id, raw_label),
                expected,
                f"Mismatch for {raw_label!r}",
            )

    def test_directory_and_me_inline_js_syntax(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        for rel_path, sample_cfg in (
            ("bridge/web/directory.html", '{"base":"","eid":"main","sig":"s","initialTab":"main"}'),
            ("bridge/web/me.html", '{"base":"","eid":"self","sig":"s"}'),
        ):
            html = Path(rel_path).read_text("utf-8")
            match = re.search(r"<script[^>]*>([\s\S]*?)</script>", html)
            self.assertIsNotNone(match, rel_path)
            code = match.group(1).replace("__CFG__", sample_cfg)
            fd, tmp_path = tempfile.mkstemp(suffix=".js")
            os.close(fd)
            try:
                Path(tmp_path).write_text(code, "utf-8")
                proc = subprocess.run([node, "--check", tmp_path], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, msg=f"{rel_path}: {proc.stderr or proc.stdout}")
            finally:
                os.unlink(tmp_path)


class MiniProgramCardDetailsTests(BridgeTestMixin, unittest.IsolatedAsyncioTestCase):
    def test_format_mini_program_meta_and_wx_body(self):
        self.assertEqual(format_mini_program_meta(None), "")
        self.assertEqual(format_mini_program_meta({"hasShareToken": True}), "")

        mp = {
            "appId": "wx9f1234567890abcd",
            "appUsername": "gh_a1b2c3d4e5f6@app",
            "pagePath": "pages/detail/index.html?id=42&scene=share",
            "hasShareToken": True,
        }
        msg_summary_only = {
            "id": "mp-1",
            "type": 49,
            "appMessageType": 33,
            "summary": {"kind": "mini_program", "title": "顺丰速运+", "sourceName": "顺丰速运"},
            "miniProgram": mp,
        }
        rendered = format_wx_body(msg_summary_only)
        self.assertIn("顺丰速运+", rendered)
        self.assertIn("<blockquote expandable>", rendered)
        self.assertIn("AppID：<code>wx9f1234567890abcd</code>", rendered)
        self.assertIn("原始ID：<code>gh_a1b2c3d4e5f6@app</code>", rendered)
        self.assertIn("路径：<code>pages/detail/index.html?id=42&amp;scene=share</code>", rendered)

    async def test_forward_to_tg_fetches_message_mini_program_and_appends_to_rendered_card_caption(self):
        self.daemon.add_thread("wxid_alice", "Alice")
        self.b.store.link("wxid_alice", -100999888, "Alice")
        # Full message stored on daemon (GET /messages/mp-card-1) carries miniProgram metadata
        self.daemon.add_message(
            "mp-card-1",
            "wxid_alice",
            body="",
            type_=49,
            appMessageType=36,
            link={
                "title": "瑞幸咖啡点单",
                "description": "生椰拿铁限时优惠",
                "url": "https://mp.weixin.qq.com/mp/waerrpage?appid=wx1122334455",
                "sourceName": "瑞幸咖啡",
            },
            summary={"kind": "mini_program", "title": "瑞幸咖啡点单", "sourceName": "瑞幸咖啡"},
            miniProgram={
                "appId": "wx1122334455",
                "appUsername": "gh_luckin@app",
                "pagePath": "pages/menu/index.html?shopId=88",
                "hasShareToken": False,
            },
        )
        # Simulate incoming payload without inline miniProgram -> forward_to_tg fetches GET /messages/mp-card-1
        from unittest import mock

        slim_msg = dict(self.daemon.messages["mp-card-1"])
        slim_msg.pop("miniProgram", None)

        # 1) Rendered PNG link-card path
        with mock.patch("bridge.cards.render_link_card", return_value=AVATAR):
            ok = await self.b.forward_to_tg(-100999888, self.daemon.threads["wxid_alice"], slim_msg)
        self.assertTrue(ok)
        sent = self.b.bot.sent[-1]
        self.assertIsNotNone(sent.file)
        cap = sent.kwargs.get("caption") or ""
        self.assertIn("AppID：<code>wx1122334455</code>", cap)
        self.assertIn("原始ID：<code>gh_luckin@app</code>", cap)
        self.assertIn("路径：<code>pages/menu/index.html?shopId=88</code>", cap)

        # 2) Pure-text fallback path (e.g. headless host without CJK fonts where render_link_card returns None)
        slim_msg_txt = {**slim_msg, "id": "mp-card-1"}
        with mock.patch("bridge.cards.render_link_card", return_value=None):
            ok_txt = await self.b.forward_to_tg(-100999888, self.daemon.threads["wxid_alice"], slim_msg_txt)
        self.assertTrue(ok_txt)
        sent_txt = self.b.bot.sent[-1]
        self.assertIsNone(sent_txt.file)
        txt = sent_txt.text or ""
        self.assertIn("瑞幸咖啡点单", txt)
        self.assertIn("AppID：<code>wx1122334455</code>", txt)
        self.assertIn("原始ID：<code>gh_luckin@app</code>", txt)
        self.assertIn("路径：<code>pages/menu/index.html?shopId=88</code>", txt)


if __name__ == "__main__":
    unittest.main()

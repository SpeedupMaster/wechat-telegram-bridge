"""WeChat Moments timeline, album, detail, and media viewing (agent-wechat >= 4.1.0)."""
from __future__ import annotations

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
import httpx

from bridge.callweb import CallWeb
from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.moments import _format_location
from tests.fakes import AVATAR, FakeBot, FakeDaemon, FakeUser, _CallbackEvent, tg_event

BOB = "wxid_bob"
ALICE = "wxid_alice"
ALICE2 = "wxid_alice2"
ROOM = "room@chatroom"


class MomentsDaemon(FakeDaemon):
    def __init__(self):
        super().__init__()
        self.posts: list[dict] = []
        self.posts_by_id: dict[str, dict] = {}
        self.album_notices: dict[str, str] = {}
        self.media_blobs: dict[tuple[str, int], tuple[bytes, str]] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.http_error: tuple[int, str] | None = None
        self.media_error: tuple[int, str] | None = None

    def add_post(
        self,
        pid: str,
        author: str,
        *,
        author_name: str | None = None,
        text: str = "",
        kind: str = "text",
        created_at: int | None = None,
        media: list[dict] | None = None,
        share: dict | None = None,
        location: dict | None = None,
        likes: list[dict] | None = None,
        comments: list[dict] | None = None,
        liked_by_me: bool = False,
    ) -> dict:
        post = {
            "id": pid,
            "author": author,
            "authorName": author_name,
            "createdAt": int(time.time()) - 600 if created_at is None else created_at,
            "text": text,
            "kind": kind,
            "media": media or [],
            "share": share,
            "location": location,
            "likes": likes or [],
            "comments": comments or [],
            "likedByMe": liked_by_me,
        }
        self.posts.append(post)
        self.posts_by_id[pid] = post
        return post

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        rest = path.split("/")[2:]
        if not rest:
            return super().handler(request)
        m = request.method
        params = dict(request.url.params)

        if rest == ["moments"] and m == "GET":
            self.calls.append((m, "moments", params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            items = list(self.posts)
            author = params.get("author")
            if author:
                items = [p for p in items if p["author"] == author]
            before = params.get("before")
            if before:
                ids = [p["id"] for p in items]
                items = items[ids.index(before) + 1:] if before in ids else []
            limit = int(params.get("limit") or 20)
            page = items[:limit]
            nxt = page[-1]["id"] if len(items) > limit and page else None
            notice = self.album_notices.get(author) if (author and nxt is None) else None
            return httpx.Response(200, json={"items": page, "next": nxt, "notice": notice})

        if len(rest) == 2 and rest[0] == "moments" and m == "GET":
            pid = rest[1]
            self.calls.append((m, f"moments/{pid}", params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            post = self.posts_by_id.get(pid)
            if post is None:
                return httpx.Response(404, json={"error": {"code": "moment_not_found"}})
            return httpx.Response(200, json=post)

        if len(rest) == 5 and rest[0] == "moments" and rest[2] == "media" and rest[4] == "content" and m == "GET":
            pid, idx = rest[1], int(rest[3])
            self.calls.append((m, f"moments/{pid}/media/{idx}/content", params))
            if self.media_error:
                st, code = self.media_error
                return httpx.Response(st, json={"error": {"code": code}})
            blob = self.media_blobs.get((pid, idx))
            if blob is None:
                return httpx.Response(404, json={"error": {"code": "moment_media_unavailable"}})
            return httpx.Response(200, content=blob[0], headers={"content-type": blob[1]})

        if rest == ["contacts"] and m == "GET":
            q = (params.get("search") or "").strip().lower()
            items = [
                c for c in self.contacts.values()
                if not q or q in " ".join(str(c.get(k) or "") for k in ("id", "displayName", "nickname", "remark")).lower()
            ]
            return httpx.Response(200, json={"items": items})

        return super().handler(request)


class MomentsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
            BridgeConfig(create_interval_seconds=0, sync_avatar=False),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = MomentsDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._read_retry_delays = ()
        self.b.wx._poll_initial_delay = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.tg_ready.set()
        self.b._self_wxid = "wxid_me"
        await self.b.wx.resolve_account()

        self.daemon.add_thread(BOB, "小王", kind="direct")
        self.daemon.add_contact(
            BOB, "小王", nickname="Wang", remark="小王", relation="friend",
            privacy={"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": False},
            privacyVersion="v1",
        )
        self.b.store.link(BOB, -600, "小王")

        self.daemon.add_contact(ALICE, "陈明", remark="陈明", relation="friend")
        self.daemon.add_contact(ALICE2, "陈小敏", remark="陈小敏", relation="friend")

        self.daemon.add_thread(ROOM, "读书群", kind="group")
        self.b.store.link(ROOM, -602, "👥 读书群")

        self.daemon.album_notices[BOB] = "朋友仅展示最近三天的朋友圈"
        self.daemon.add_post(
            "10000000000001", BOB,
            author_name="Wang",
            text="西湖散步真舒服[呲牙]",
            kind="images",
            location={"city": "杭州", "name": "西湖景区", "address": "杭州市西湖区", "latitude": 30.25, "longitude": 120.15},
            media=[
                {"index": 0, "kind": "image", "width": 1200, "height": 900, "durationSeconds": None},
                {"index": 1, "kind": "image", "width": 1200, "height": 900, "durationSeconds": None},
            ],
            likes=[{"user": ALICE, "name": "Chen", "at": 1700000100}, {"user": "wxid_me", "name": "Me", "at": 1700000200}],
            comments=[
                {"id": "1", "user": ALICE, "name": "Chen", "text": "风景真好", "replyTo": None, "at": 1700000300,
                 "imageCount": 0, "stickers": []},
                {"id": "2", "user": BOB, "name": "Wang", "text": "下次一起", "replyTo": {"id": "1", "user": ALICE},
                 "at": 1700000400, "imageCount": 1, "stickers": [{"md5": "abc", "width": 100, "height": 100}]},
            ],
            liked_by_me=True,
        )
        self.daemon.media_blobs[("10000000000001", 0)] = (b"\xff\xd8\xffFAKEJPG0", "image/jpeg")
        self.daemon.media_blobs[("10000000000001", 1)] = (b"\xff\xd8\xffFAKEJPG1", "image/jpeg")

        self.daemon.add_post(
            "10000000000002", ALICE,
            text="好文推荐",
            kind="article",
            share={"kind": "article", "title": "深入理解微信协议", "source": "技术周刊", "url": "https://mp.weixin.qq.com/s/demo"},
        )
        self.daemon.add_post(
            "10000000000003", "wxid_me",
            text="我的旅行视频",
            kind="video",
            media=[{"index": 0, "kind": "video", "width": 720, "height": 1280, "durationSeconds": 15.0}],
        )
        self.daemon.media_blobs[("10000000000003", 0)] = (b"\x00\x00\x00\x18ftypmp42FAKE", "video/mp4")
        self.msg_id = 80

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    @staticmethod
    def labels(buttons) -> list[str]:
        return [b.text for row in (buttons or []) for b in row]

    async def send(self, text: str, chat: int):
        self.msg_id += 1
        await self.b.on_tg_message(tg_event(chat, self.msg_id, text))
        return self.b.bot.sent[-1]

    async def private(self, text: str) -> tuple[str, dict]:
        box: list[tuple[str, dict]] = []

        async def reply(msg, **kw):
            box.append((msg, kw))

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def click(self, buttons, label: str, *, chat_id: int | None = None, msg_id: int | None = None):
        btn = next(b for row in buttons for b in row if label in b.text)
        raw = btn.type.data if hasattr(btn, "type") else btn.data
        cb = _CallbackEvent(999, raw, chat_id=chat_id, msg_id=msg_id)
        await self.b.on_bot_callback(cb)
        return cb

    async def test_feed_pagination_refresh_and_author_lookup(self):
        # Add extra posts so feed exceeds page size (6)
        for i in range(4, 10):
            self.daemon.add_post(f"1000000000000{i}", ALICE, text=f"日常动态 {i}")

        txt, kw = await self.private("/pyq")
        self.assertIn("微信朋友圈", txt)
        self.assertIn("小王", txt)
        self.assertIn("🖼 2图", txt)
        self.assertIn("下一页 ➡️", self.labels(kw["buttons"]))
        self.assertIn("👤 我的朋友圈", self.labels(kw["buttons"]))

        # Next -> Prev pagination uses `before` cursor
        cb_p2 = await self.click(kw["buttons"], "下一页")
        self.assertIn("第 2 页", cb_p2.edits[-1][0])
        self.assertTrue(self.daemon.calls[-1][2].get("before"))
        cb_p1 = await self.click(cb_p2.edits[-1][1]["buttons"], "上一页")
        self.assertIn("西湖散步真舒服😁", cb_p1.edits[-1][0])

        # Refresh button passes refresh=true
        await self.click(kw["buttons"], "刷新")
        self.assertEqual(self.daemon.calls[-1][2].get("refresh"), "true")

        # `/moments me` opens own album
        me_txt, _ = await self.private("/moments me")
        self.assertIn("我的朋友圈", me_txt)
        self.assertIn("我的旅行视频", me_txt)

        # Single-match friend search opens album directly with notice
        bob_txt, _ = await self.private("/moments 小王")
        self.assertIn("小王的朋友圈", bob_txt)
        self.assertIn("朋友仅展示最近三天的朋友圈", bob_txt)

        # Ambiguous friend search shows picker
        amb_txt, amb_kw = await self.private("/moments 陈")
        self.assertIn("找到 2 位", amb_txt)
        cb_pick = await self.click(amb_kw["buttons"], "陈明")
        self.assertIn("陈明的朋友圈", cb_pick.edits[-1][0])

    async def test_detail_rendering_and_media_delivery_photos_and_video(self):
        # Direct post ID lookup -> renders emoji, location, likes, comments with replyTo/image/sticker
        txt, kw = await self.private("/moments 10000000000001")
        self.assertIn("小王", txt)
        self.assertIn("西湖散步真舒服😁", txt)
        self.assertIn("📍 杭州 · 西湖景区 · 杭州市西湖区", txt)
        self.assertIn("❤️ 陈明、我", txt)
        self.assertIn("陈明</b>：风景真好", txt)
        self.assertIn("小王</b> 回复 <b>陈明</b>：下次一起 [图片] [表情]", txt)
        self.assertIn("🖼 查看全部图片（2 张）", self.labels(kw["buttons"]))

        # Download & send both photos
        sent_before = len(self.b.bot.sent)
        await self.click(kw["buttons"], "查看全部图片", chat_id=999, msg_id=55)
        new_msgs = self.b.bot.sent[sent_before:]
        self.assertEqual(len(new_msgs), 2)
        self.assertEqual(new_msgs[0].file.name, "moment-10000000000001-0.jpg")
        self.assertEqual(new_msgs[0].file.read(), b"\xff\xd8\xffFAKEJPG0")
        self.assertIn("1/2", new_msgs[0].kwargs["caption"])
        self.assertIn("2/2", new_msgs[1].kwargs["caption"])

        # Shared article detail has clickable URL button
        art_txt, art_kw = await self.private("/moments 10000000000002")
        self.assertIn("公众号文章", art_txt)
        self.assertIn("深入理解微信协议", art_txt)
        url_btn = art_kw["buttons"][0][0]
        self.assertEqual(getattr(url_btn, "url", None) or getattr(url_btn.type, "url", None), "https://mp.weixin.qq.com/s/demo")

        # Video post delivers mp4 with supports_streaming=True
        vid_txt, vid_kw = await self.private("/moments 10000000000003")
        self.assertIn("🎬 <b>视频动态</b>（0:15）", vid_txt)
        sent_before_v = len(self.b.bot.sent)
        await self.click(vid_kw["buttons"], "发送视频", chat_id=999, msg_id=56)
        vmsg = self.b.bot.sent[-1]
        self.assertEqual(len(self.b.bot.sent), sent_before_v + 1)
        self.assertEqual(vmsg.file.name, "moment-10000000000003-0.mp4")
        self.assertTrue(vmsg.kwargs.get("supports_streaming"))

    async def test_bridged_chat_shortcut_contact_card_entry_and_errors(self):
        # Group chat /moments refused cleanly
        grp = await self.send("/moments", -602)
        self.assertIn("微信群聊", grp.text)

        # Direct chat /moments opens BOB's album
        bob_album = await self.send("/moments", -600)
        self.assertIn("小王的朋友圈", bob_album.text)

        # /contact card 📸 朋友圈 button opens album with ↩️ 返回资料卡
        card = await self.send("/contact", -600)
        cb_mm = await self.click(card.kwargs["buttons"], "📸 朋友圈")
        self.assertIn("小王的朋友圈", cb_mm.edits[-1][0])
        self.assertIn("↩️ 返回资料卡", self.labels(cb_mm.edits[-1][1]["buttons"]))
        cb_back = await self.click(cb_mm.edits[-1][1]["buttons"], "返回资料卡")
        self.assertIn("微信好友", cb_back.edits[-1][0])

        # Error translation on moments_rejected & media_error
        self.daemon.http_error = (403, "moments_rejected")
        err_txt, _ = await self.private("/moments")
        self.assertIn("微信拒绝读取朋友圈", err_txt)

        self.daemon.http_error = None
        _, vid_kw = await self.private("/moments 10000000000003")
        self.daemon.media_error = (502, "moments_media_download_failed")
        cb_merr = await self.click(vid_kw["buttons"], "发送视频", chat_id=999, msg_id=60)
        self.assertIn("朋友圈媒体下载失败", cb_merr.edits[-1][0])

    def test_location_dedup(self):
        self.assertEqual(_format_location({"city": "上海", "name": "上海外滩", "address": "上海"}), "上海 · 上海外滩")
        self.assertEqual(_format_location(None), "")


def _make_init_data(bot_token: str, user_id: int) -> str:
    pairs = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


class MomentsMiniAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.bot_token = "123456:TEST_BOT_TOKEN"
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token=self.bot_token),
            BridgeConfig(
                create_interval_seconds=0,
                sync_avatar=False,
                call_web_url="https://example.com/wxcall",
                call_web_listen="127.0.0.1:0",
                call_web_app="app",
            ),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = MomentsDaemon()
        self.daemon.avatar_refreshed.extend([BOB, "wxid_me"])
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._read_retry_delays = ()
        self.b.wx._poll_initial_delay = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.tg_ready.set()
        self.b._self_wxid = "wxid_me"
        await self.b.wx.resolve_account()

        self.daemon.add_thread(BOB, "小王", kind="direct")
        self.daemon.add_contact(
            BOB, "小王", nickname="Wang", remark="小王", relation="friend",
            privacy={"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": False},
            privacyVersion="v1",
        )
        self.daemon.add_contact("wxid_me", "淡淡定定有钱剩", nickname="淡淡定定有钱剩", relation="friend")
        self.b.store.link(BOB, -600, "小王")

        self.daemon.add_post(
            "10000000000001", BOB,
            text="九宫格测试[呲牙]",
            kind="images",
            media=[{"index": 0, "kind": "image", "width": 800, "height": 600, "durationSeconds": None}],
            likes=[{"user": "wxid_me", "name": "Me", "at": 1700000100}],
            comments=[{"id": "1", "user": "wxid_me", "name": "Me", "text": "好看[玫瑰]", "replyTo": None,
                       "at": 1700000200, "imageCount": 0, "stickers": []}],
        )
        self.daemon.media_blobs[("10000000000001", 0)] = (b"\xff\xd8\xff\xe0FAKE_JPEG_DATA", "image/jpeg")

        self.daemon.add_post(
            "10000000000003", BOB,
            text="短视频",
            kind="video",
            media=[{"index": 0, "kind": "video", "width": 720, "height": 1280, "durationSeconds": 12.0}],
        )
        self.daemon.media_blobs[("10000000000003", 0)] = (b"0123456789ABCDEFVIDEO", "video/mp4")

        await self.b.call_web.start()
        self.base = f"http://127.0.0.1:{self.b.call_web.bound_port}/wxcall"
        self.http = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.call_web.stop()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def private(self, text: str) -> tuple[str, dict]:
        box: list[tuple[str, dict]] = []

        async def reply(msg, **kw):
            box.append((msg, kw))

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def test_moments_mini_app_links_auth_data_avatar_and_range_media(self):
        # 1) /moments and /contact attach Mini App URL buttons
        _, kw = await self.private("/moments")
        btn0 = kw["buttons"][0][0]
        self.assertIn("Mini App", btn0.text)
        url = getattr(btn0, "url", None) or getattr(btn0.type, "url", None)
        self.assertEqual(url, "https://t.me/mybot/app?startapp=m_feed")

        await self.b.on_tg_message(tg_event(-600, 10, "/contact"))
        contact_card = self.b.bot.sent[-1]
        mm_btn = next(b for row in contact_card.kwargs["buttons"] for b in row if "朋友圈" in b.text and "📸" in b.text)
        mm_url = getattr(mm_btn, "url", None) or getattr(mm_btn.type, "url", None)
        self.assertEqual(mm_url, f"https://t.me/mybot/app?startapp=m_a_{BOB}")

        # 2) Shell page served via tgWebAppStartParam=m_feed & m_a_<wxid>
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=m_feed") as r:
            self.assertEqual(r.status, 200)
            html_page = await r.text()
            self.assertIn("朋友圈", html_page)
            self.assertIn('"eid": "feed"', html_page)

        async with self.http.get(f"{self.base}/?tgWebAppStartParam=m_a_{BOB}") as r:
            self.assertEqual(r.status, 200)
            album_html = await r.text()
            self.assertIn(f'"initialAuthor": "{BOB}"', album_html)

        # 3) Missing or foreign initData rejected with 403
        async with self.http.post(f"{self.base}/moments/feed/data", json={}) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"initData": _make_init_data(self.bot_token, 111)},
        ) as r:
            self.assertEqual(r.status, 403)

        # 4) Owner initData returns enriched posts, profile, emoji conversion, and ticket
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": good_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        self.assertEqual(data["mode"], "feed")
        self.assertEqual(data["profile"]["name"], "淡淡定定有钱剩")
        self.assertEqual(len(data["items"]), 2)
        p0 = data["items"][0]
        self.assertEqual(p0["authorName"], "小王")
        self.assertEqual(p0["text"], "九宫格测试😁")
        self.assertEqual(p0["comments"][0]["text"], "好看🌹")
        ticket = data["ticket"]

        # 5) Avatar proxy serves BOB's avatar and rejects unauthorized uid
        async with self.http.get(f"http://127.0.0.1:{self.b.call_web.bound_port}{p0['authorAvatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), AVATAR)
        async with self.http.get(f"{self.base}/moments/feed/avatar/wxid_stranger?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)

        # 6) Media proxy serves full JPEG image and supports Range 206 for video streaming
        async with self.http.get(f"http://127.0.0.1:{self.b.call_web.bound_port}{p0['media'][0]['fullUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.content_type, "image/jpeg")
            self.assertEqual(await r.read(), b"\xff\xd8\xff\xe0FAKE_JPEG_DATA")

        vid_url = data["items"][1]["media"][0]["fullUrl"]
        async with self.http.get(
            f"http://127.0.0.1:{self.b.call_web.bound_port}{vid_url}",
            headers={"Range": "bytes=0-9"},
        ) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers["Content-Range"], "bytes 0-9/21")
            self.assertEqual(await r.read(), b"0123456789")

        # 7) Unauthorized post ID rejected with 403
        async with self.http.get(f"{self.base}/moments/feed/media/99999999999999/0?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)

        # 8) Plain HTTPS signed URL mode when call_web_app is empty
        plain_cw = CallWeb(self.b, "https://example.com/wxcall", "127.0.0.1:0", "")
        signed_url = plain_cw.moments_link()
        self.assertIn("https://example.com/wxcall/moments/feed?sig=", signed_url)
        sig = signed_url.split("sig=", 1)[1]
        self.b.call_web.app_name = ""
        async with self.http.post(f"{self.base}/moments/feed/data", json={"sig": sig}) as r:
            self.assertEqual(r.status, 200)


if __name__ == "__main__":
    unittest.main()

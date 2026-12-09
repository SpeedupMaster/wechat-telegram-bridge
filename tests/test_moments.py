"""WeChat Moments Mini App entry commands, hiding without WEB_APP_URL, and Mini App server (agent-wechat >= 4.1.0)."""
from __future__ import annotations

import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

import aiohttp
import httpx
from telethon import types

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.moments import _format_location
from bridge.webapp import WebApp
from tests.fakes import AVATAR, FakeBot, FakeDaemon, FakeUser, forum_event, tg_event

BOB = "wxid_bob"
ALICE = "wxid_alice"
ALICE2 = "wxid_alice2"
DUP1 = "wxid_dup1"
DUP2 = "wxid_dup2"
ROOM = "room@chatroom"


def _btn_url(btn) -> str | None:
    return getattr(btn, "url", None) or getattr(getattr(btn, "type", None), "url", None)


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
        self.notices: list[dict] = []
        self.moment_ops: dict[str, dict] = {}
        self.comment_op_override: dict | None = None
        self._next_cid = 100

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

        if len(rest) == 3 and rest[0] == "moments" and rest[2] == "like" and m in ("PUT", "DELETE"):
            pid = rest[1]
            self.calls.append((m, f"moments/{pid}/like", {}))
            post = self.posts_by_id.get(pid)
            if post is None:
                return httpx.Response(404, json={"error": {"code": "moment_not_found"}})
            if m == "PUT":
                if not any(lk.get("user") == "wxid_me" for lk in post["likes"]):
                    post["likes"].append({"user": "wxid_me", "name": "我", "at": int(time.time())})
                post["likedByMe"] = True
            else:
                post["likes"] = [lk for lk in post["likes"] if lk.get("user") != "wxid_me"]
                post["likedByMe"] = False
            return httpx.Response(200, json=post)

        if len(rest) == 3 and rest[0] == "moments" and rest[2] == "comments" and m == "POST":
            pid = rest[1]
            body = json.loads(request.content) if request.content else {}
            self.calls.append((m, f"moments/{pid}/comments", {**body, "_key": request.headers.get("idempotency-key")}))
            post = self.posts_by_id.get(pid)
            if post is None:
                return httpx.Response(404, json={"error": {"code": "moment_not_found"}})
            if self.comment_op_override is not None:
                op = dict(self.comment_op_override)
                self.moment_ops[op["id"]] = op
                return httpx.Response(202, json={"id": op["id"], "kind": "moment_comment", "state": "queued"})
            self._next_cid += 1
            cid = str(self._next_cid)
            rt_id = body.get("replyTo")
            rt_obj = None
            if rt_id:
                target = next((c for c in post["comments"] if str(c.get("id")) == str(rt_id)), None)
                if target is None:
                    return httpx.Response(404, json={"error": {"code": "moment_comment_not_found"}})
                rt_obj = {"id": str(target["id"]), "user": target["user"]}
            post["comments"].append({
                "id": cid, "user": "wxid_me", "name": "我", "text": body["text"],
                "replyTo": rt_obj, "at": int(time.time()), "imageCount": 0, "stickers": [],
            })
            op_id = f"mcmop_{cid}"
            self.moment_ops[op_id] = {
                "id": op_id, "kind": "moment_comment", "state": "succeeded",
                "result": {"momentId": pid, "replyTo": rt_id, "commentId": cid, "comment": None,
                           "remoteOutcome": "accepted", "code": None},
            }
            return httpx.Response(202, json={"id": op_id, "kind": "moment_comment", "state": "queued"})

        if len(rest) == 4 and rest[0] == "moments" and rest[2] == "comments" and m == "DELETE":
            pid, cid = rest[1], rest[3]
            self.calls.append((m, f"moments/{pid}/comments/{cid}", {}))
            post = self.posts_by_id.get(pid)
            if post is None:
                return httpx.Response(404, json={"error": {"code": "moment_not_found"}})
            target = next((c for c in post["comments"] if str(c.get("id")) == cid), None)
            if target is None:
                return httpx.Response(404, json={"error": {"code": "moment_comment_not_found"}})
            if target.get("user") != "wxid_me":
                return httpx.Response(403, json={"error": {"code": "moment_comment_not_own"}})
            post["comments"] = [c for c in post["comments"] if str(c.get("id")) != cid]
            return httpx.Response(200, json=post)

        if rest == ["moment-notices"] and m == "GET":
            self.calls.append((m, "moment-notices", params))
            items = list(self.notices)
            if params.get("unread") == "true":
                items = [n for n in items if n.get("unread")]
            before = params.get("before")
            if before:
                ids = [str(n["id"]) for n in items]
                items = items[ids.index(before) + 1:] if before in ids else []
            limit = int(params.get("limit") or 20)
            page = items[:limit]
            nxt = str(page[-1]["id"]) if len(items) > limit and page else None
            return httpx.Response(200, json={"items": page, "next": nxt})

        if len(rest) == 2 and rest[0] == "operations" and rest[1] in self.moment_ops and m == "GET":
            return httpx.Response(200, json=self.moment_ops[rest[1]])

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


class MomentsHiddenWithoutWebAppTests(unittest.IsolatedAsyncioTestCase):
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
        self.msg_id = 80

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def private(self, text: str) -> tuple[str, dict]:
        box: list[tuple[str, dict]] = []

        async def reply(msg, **kw):
            box.append((msg, kw))

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def test_moments_hidden_from_menus_help_and_contact_card_without_web_app(self):
        await self.b.sync_bot_commands()
        scopes = {s: [c for c, _ in cmds] for s, cmds in self.b.bot.commands}
        self.assertNotIn("moments", scopes[types.BotCommandScopeDefault])
        self.assertNotIn("moments", scopes[types.BotCommandScopeUsers])
        self.assertNotIn("moments", scopes[types.BotCommandScopeChats])

        help_txt, _ = await self.private("/help")
        self.assertNotIn("/moments", help_txt)

        await self.b.on_tg_message(tg_event(-600, 81, "/help"))
        self.assertNotIn("/moments", self.b.bot.sent[-1].text)

        # /contact card hides the Moments button when WEB_APP_URL is unset
        await self.b.on_tg_message(tg_event(-600, 82, "/contact"))
        card = self.b.bot.sent[-1]
        labels = [b.text for row in card.kwargs["buttons"] for b in row]
        self.assertNotIn("📸 朋友圈", labels)

        # Manual /moments or /pyq tells user WEB_APP_URL is required (and never fetches feed)
        txt, kw = await self.private("/moments")
        self.assertIn("WEB_APP_URL", txt)
        self.assertNotIn("buttons", kw)

        await self.b.on_tg_message(tg_event(-600, 83, "/pyq"))
        self.assertIn("WEB_APP_URL", self.b.bot.sent[-1].text)
        self.assertEqual(self.daemon.calls, [])

    async def test_moments_hidden_in_topics_mode_and_unbound_topic(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        try:
            cfg = Config(
                WeChatConfig(token="secret-token"),
                TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
                BridgeConfig(mode="topics", forum_chat=-1009000000001, create_interval_seconds=0, sync_avatar=False),
                Path(tmp.name) / "config.toml",
            )
            b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
            b.bot_me = SimpleNamespace(id=777, username="mybot")
            b.owner_id = 999
            b.tg_ready.set()
            await b.sync_bot_commands()
            scopes = {s: [c for c, _ in cmds] for s, cmds in b.bot.commands}
            self.assertNotIn("moments", scopes[types.BotCommandScopeUsers])
            self.assertNotIn("moments", scopes[types.BotCommandScopeChats])

            # Unbound topic ignores /moments silently instead of asking to /link
            sent_before = len(b.bot.sent)
            await b.on_forum_message(forum_event(-1009000000001, 10, "/moments", topic=42))
            self.assertEqual(len(b.bot.sent), sent_before)

            await b.on_forum_message(forum_event(-1009000000001, 11, "/help", topic=42))
            self.assertNotIn("/moments", b.bot.sent[-1].text)
            await b.close()
            b.store.db.close()
        finally:
            tmp.cleanup()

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
                web_app_url="https://example.com/wxcall",
                web_app_listen="127.0.0.1:0",
                web_app_name="app",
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
        self.daemon.add_contact(ALICE, "陈明", remark="陈明", relation="friend")
        self.daemon.add_contact(ALICE2, "陈小敏", remark="陈小敏", relation="friend")
        self.daemon.add_contact(DUP1, "张伟", remark="张伟", relation="friend")
        self.daemon.add_contact(DUP2, "张伟", remark="张伟", relation="friend")
        self.daemon.add_contact("wxid_me", "淡淡定定有钱剩", nickname="淡淡定定有钱剩", relation="friend")
        self.b.store.link(BOB, -600, "小王")

        self.daemon.add_thread(ROOM, "读书群", kind="group")
        self.b.store.link(ROOM, -602, "👥 读书群")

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

        await self.b.web_app.start()
        self.base = f"http://127.0.0.1:{self.b.web_app.bound_port}/wxcall"
        self.http = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.web_app.stop()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def private(self, text: str) -> tuple[str, dict]:
        box: list[tuple[str, dict]] = []

        async def reply(msg, **kw):
            box.append((msg, kw))

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def test_moments_commands_only_show_mini_app_buttons_and_register_menus(self):
        # Menus and /help include /moments when WEB_APP_URL is configured
        await self.b.sync_bot_commands()
        scopes = {s: [c for c, _ in cmds] for s, cmds in self.b.bot.commands}
        self.assertIn("moments", scopes[types.BotCommandScopeUsers])
        self.assertIn("moments", scopes[types.BotCommandScopeChats])

        help_txt, _ = await self.private("/help")
        self.assertIn("/moments", help_txt)

        # Bare /moments & /pyq: single "朋友圈" button, no text feed fetched
        for cmd in ("/moments", "/pyq"):
            txt, kw = await self.private(cmd)
            self.assertNotIn("九宫格测试", txt)
            self.assertEqual(len(kw["buttons"]), 1)
            self.assertEqual(len(kw["buttons"][0]), 1)
            btn = kw["buttons"][0][0]
            self.assertEqual(btn.text, "朋友圈")
            self.assertEqual(_btn_url(btn), "https://t.me/mybot/app?startapp=m_feed")
        self.assertEqual(self.daemon.calls, [])

        # /moments <friend>: single "<friend>的朋友圈" button with consistent prompt width
        bob_txt, bob_kw = await self.private("/moments 小王")
        self.assertEqual(bob_txt, txt)
        self.assertEqual(len(bob_kw["buttons"]), 1)
        self.assertEqual(len(bob_kw["buttons"][0]), 1)
        bob_btn = bob_kw["buttons"][0][0]
        self.assertEqual(bob_btn.text, "小王的朋友圈")
        self.assertEqual(_btn_url(bob_btn), f"https://t.me/mybot/app?startapp=m_a_{BOB}")

        # /moments <wxid>: direct Mini App button
        _, wxid_kw = await self.private(f"/moments {BOB}")
        self.assertEqual(wxid_kw["buttons"][0][0].text, "小王的朋友圈")
        self.assertEqual(_btn_url(wxid_kw["buttons"][0][0]), f"https://t.me/mybot/app?startapp=m_a_{BOB}")

        # /moments <ambiguous>: direct Mini App URL buttons for each match
        amb_txt, amb_kw = await self.private("/moments 陈")
        self.assertIn("找到 2 位", amb_txt)
        self.assertEqual([row[0].text for row in amb_kw["buttons"]], ["陈明的朋友圈", "陈小敏的朋友圈"])
        self.assertEqual(
            [_btn_url(row[0]) for row in amb_kw["buttons"]],
            [f"https://t.me/mybot/app?startapp=m_a_{ALICE}", f"https://t.me/mybot/app?startapp=m_a_{ALICE2}"],
        )

        # Duplicate display names include wxid disambiguation in button labels
        _, dup_kw = await self.private("/moments 张伟")
        self.assertEqual(
            [row[0].text for row in dup_kw["buttons"]],
            [f"张伟 ({DUP1})的朋友圈", f"张伟 ({DUP2})的朋友圈"],
        )

        # /moments me -> own album button
        _, me_kw = await self.private("/moments me")
        self.assertEqual(me_kw["buttons"][0][0].text, "我的朋友圈")
        self.assertEqual(_btn_url(me_kw["buttons"][0][0]), "https://t.me/mybot/app?startapp=m_a_wxid_me")

        # /moments <post_id> -> single post Mini App button
        _, post_kw = await self.private("/moments 10000000000001")
        self.assertEqual(post_kw["buttons"][0][0].text, "查看朋友圈动态")
        self.assertEqual(_btn_url(post_kw["buttons"][0][0]), "https://t.me/mybot/app?startapp=m_p_10000000000001")

        # /moments not found
        miss_txt, miss_kw = await self.private("/moments 不存在的好友")
        self.assertIn("没有找到匹配", miss_txt)
        self.assertNotIn("buttons", miss_kw)

        # Direct bridged chat /moments -> single friend Mini App button; group chat refused
        await self.b.on_tg_message(tg_event(-600, 11, "/moments"))
        direct_msg = self.b.bot.sent[-1]
        self.assertEqual(len(direct_msg.kwargs["buttons"]), 1)
        self.assertEqual(direct_msg.kwargs["buttons"][0][0].text, "小王的朋友圈")
        self.assertEqual(_btn_url(direct_msg.kwargs["buttons"][0][0]), f"https://t.me/mybot/app?startapp=m_a_{BOB}")

        await self.b.on_tg_message(tg_event(-602, 12, "/moments"))
        self.assertIn("微信群聊", self.b.bot.sent[-1].text)
        self.assertEqual(self.daemon.calls, [])

    async def test_moments_mini_app_links_auth_data_avatar_and_range_media(self):
        # 1) /moments and /contact attach Mini App URL buttons
        _, kw = await self.private("/moments")
        btn0 = kw["buttons"][0][0]
        self.assertEqual(btn0.text, "朋友圈")
        self.assertEqual(_btn_url(btn0), "https://t.me/mybot/app?startapp=m_feed")

        await self.b.on_tg_message(tg_event(-600, 10, "/contact"))
        contact_msg = self.b.bot.sent[-1]
        self.assertEqual(contact_msg.text, "点击下方按钮在 Mini App 中打开")
        ct_btn = contact_msg.kwargs["buttons"][0][0]
        self.assertEqual(ct_btn.text, "好友资料")
        self.assertEqual(_btn_url(ct_btn), f"https://t.me/mybot/app?startapp=c_u_{BOB}")
        # Contact Mini App payload exposes this friend's Moments Mini App link
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"initData": _make_init_data(self.bot_token, 999)},
        ) as r:
            self.assertEqual(r.status, 200)
            ct_data = await r.json()
        self.assertEqual(ct_data["contact"]["momentsUrl"], f"https://t.me/mybot/app?startapp=m_a_{BOB}")
        self.assertEqual(
            ct_data["contact"]["momentsPageUrl"],
            f"/wxcall/?tgWebAppStartParam=m_a_{BOB}&back=1",
        )

        # 2) Shell page served via tgWebAppStartParam=m_feed & m_a_<wxid>
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=m_feed") as r:
            self.assertEqual(r.status, 200)
            html_page = await r.text()
            self.assertIn("朋友圈", html_page)
            self.assertIn('"eid": "feed"', html_page)
            self.assertNotIn('id="refreshBtn"', html_page)
            self.assertIn('id="ptrIndicator"', html_page)
            self.assertIn('id="navSentinel"', html_page)
            self.assertIn("web_app_setup_swipe_behavior", html_page)
            self.assertNotIn("backdrop-filter", html_page)
            self.assertIn("decoding = 'async'", html_page)
            self.assertNotIn('id="videoModal"', html_page)
            self.assertIn("startInlineVideo", html_page)
            self.assertIn("webkit-playsinline", html_page)
            self.assertNotIn("刷新动态", html_page)
            self.assertNotIn("查看相册", html_page)
            self.assertIn("onMomentLike", html_page)
            self.assertIn("onMomentComment", html_page)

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
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{p0['authorAvatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), AVATAR)
        async with self.http.get(f"{self.base}/moments/feed/avatar/wxid_stranger?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)

        # 6) Media proxy serves full JPEG image and supports Range 206 for video streaming
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{p0['media'][0]['fullUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.content_type, "image/jpeg")
            self.assertEqual(await r.read(), b"\xff\xd8\xff\xe0FAKE_JPEG_DATA")

        vid_url = data["items"][1]["media"][0]["fullUrl"]
        async with self.http.get(
            f"http://127.0.0.1:{self.b.web_app.bound_port}{vid_url}",
            headers={"Range": "bytes=0-9"},
        ) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers["Content-Range"], "bytes 0-9/21")
            self.assertEqual(await r.read(), b"0123456789")

        # Video thumb falling back to video/mp4 extracts a JPEG poster frame when ffmpeg succeeds
        vid_thumb_url = data["items"][1]["media"][0]["thumbUrl"]
        with patch(
            "bridge.webapp.moments.stickers.extract_video_meta_and_thumb",
            return_value=(720, 1280, 12.0, b"\xff\xd8\xff\xe0POSTER"),
        ):
            async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{vid_thumb_url}") as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.content_type, "image/jpeg")
                self.assertEqual(await r.read(), b"\xff\xd8\xff\xe0POSTER")

        # 7) Unauthorized post ID rejected with 403
        async with self.http.get(f"{self.base}/moments/feed/media/99999999999999/0?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)

        # 8) Plain HTTPS signed URL mode when web_app_name is empty
        plain_wa = WebApp(self.b, "https://example.com/wxcall", "127.0.0.1:0", "")
        signed_url = plain_wa.moments_link()
        self.assertIn("https://example.com/wxcall/moments/feed?sig=", signed_url)
        sig = signed_url.split("sig=", 1)[1]
        self.b.web_app.app_name = ""
        async with self.http.post(f"{self.base}/moments/feed/data", json={"sig": sig}) as r:
            self.assertEqual(r.status, 200)

    async def test_v42_moments_like_comment_delete_notices_and_new_share_cards(self):
        from bridge.web import load_text

        # Add a music-share post (no URL, with subtitle/album/audioUrl) & a live-stream share post
        self.daemon.add_post(
            "10000000000009", ALICE,
            text="深夜听歌",
            kind="music",
            share={
                "kind": "music",
                "title": "晴天",
                "subtitle": "周杰伦",
                "album": "叶惠美",
                "source": "QQ音乐",
                "url": None,
                "audioUrl": "https://music.example/qingtian.mp3",
                "coverUrl": "https://music.example/cover.jpg",
                "appId": "wx_qqmusic",
                "itemId": None,
            },
            comments=[
                {"id": "55", "user": BOB, "name": "Wang", "text": "经典老歌", "replyTo": None,
                 "at": 1700000500, "imageCount": 0, "stickers": []},
            ],
        )
        self.daemon.notices = [
            {
                "id": "9002", "kind": "reply", "momentId": "10000000000009",
                "from": BOB, "fromName": "Wang", "text": "我也喜欢这首",
                "commentId": "55", "replyTo": {"id": "1", "user": "wxid_me"},
                "at": int(time.time()) - 120, "unread": True, "relatedToMe": True,
            },
            {
                "id": "9001", "kind": "like", "momentId": "10000000000001",
                "from": ALICE, "fromName": "Alice", "text": "",
                "commentId": None, "replyTo": None,
                "at": int(time.time()) - 3600, "unread": False, "relatedToMe": True,
            },
        ]

        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": good_init}) as r:
            self.assertEqual(r.status, 200)
            feed = await r.json()
        ticket = feed["ticket"]
        self.assertTrue(feed["noticesSupported"])
        self.assertEqual(feed["unreadNotices"], 1)
        self.assertIn(BOB, feed["latestNoticeAvatarUrl"])
        music_post = next(p for p in feed["items"] if p["id"] == "10000000000009")
        self.assertEqual(music_post["share"]["kind"], "music")
        self.assertEqual(music_post["share"]["icon"], "🎵")
        self.assertEqual(music_post["share"]["kindLabel"], "音乐")
        self.assertEqual(music_post["share"]["subtitle"], "周杰伦")
        self.assertEqual(music_post["share"]["album"], "叶惠美")
        self.assertEqual(music_post["share"]["audioUrl"], "https://music.example/qingtian.mp3")
        self.assertFalse(music_post["comments"][0]["isOwn"])
        self.assertFalse(music_post["comments"][0]["canDelete"])

        # 1) Like & Unlike
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "like", "momentId": "10000000000009"},
        ) as r:
            self.assertEqual(r.status, 200)
            liked = await r.json()
        self.assertTrue(liked["post"]["likedByMe"])
        self.assertTrue(any(lk["user"] == "wxid_me" for lk in liked["post"]["likes"]))

        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "unlike", "momentId": "10000000000009"},
        ) as r:
            self.assertEqual(r.status, 200)
            unliked = await r.json()
        self.assertFalse(unliked["post"]["likedByMe"])

        # 2) Comment (reply to BOB's comment #55) with Idempotency-Key -> polls op & returns refreshed post
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={
                "ticket": ticket, "action": "comment", "momentId": "10000000000009",
                "text": "确实好听", "replyTo": "55", "idempotencyKey": "k-cm-1",
            },
        ) as r:
            self.assertEqual(r.status, 200)
            cm_res = await r.json()
        new_cid = cm_res["commentId"]
        self.assertTrue(new_cid.isdigit())
        my_cm = next(c for c in cm_res["post"]["comments"] if c["id"] == new_cid)
        self.assertTrue(my_cm["isOwn"])
        self.assertTrue(my_cm["canDelete"])
        self.assertEqual(my_cm["replyToUser"], BOB)
        self.assertEqual(my_cm["replyToName"], "小王")

        # 3) Delete own comment succeeds; deleting BOB's comment returns 403 with Chinese message
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "delete_comment", "momentId": "10000000000009", "commentId": new_cid},
        ) as r:
            self.assertEqual(r.status, 200)
            del_res = await r.json()
        self.assertFalse(any(c["id"] == new_cid for c in del_res["post"]["comments"]))

        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "delete_comment", "momentId": "10000000000009", "commentId": "55"},
        ) as r:
            self.assertEqual(r.status, 403)
            err_own = await r.json()
        self.assertIn("只能删除自己发表的评论", err_own["error"])

        # 4) Comment returning needs_review surfaces 409 without retrying
        self.daemon.comment_op_override = {
            "id": "mcm_nr", "kind": "moment_comment", "state": "needs_review",
            "result": {"momentId": "10000000000009", "replyTo": None, "commentId": None, "comment": None,
                       "remoteOutcome": "unknown", "code": None},
        }
        try:
            async with self.http.post(
                f"{self.base}/moments/feed/data",
                json={"ticket": ticket, "action": "comment", "momentId": "10000000000009", "text": "试试"},
            ) as r:
                self.assertEqual(r.status, 409)
                nr = await r.json()
            self.assertIn("不会自动重试", nr["error"])
        finally:
            self.daemon.comment_op_override = None

        # 5) Notices RPC (unread & all)
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "notices", "unread": True},
        ) as r:
            self.assertEqual(r.status, 200)
            n_unread = await r.json()
        self.assertEqual(len(n_unread["items"]), 1)
        self.assertEqual(n_unread["items"][0]["fromName"], "小王")
        self.assertEqual(n_unread["items"][0]["replyToName"], "我")

        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "notices", "unread": False},
        ) as r:
            self.assertEqual(r.status, 200)
            n_all = await r.json()
        self.assertEqual(len(n_all["items"]), 2)

        # 6) moments.html constraints remain intact (including refined custom video player & collapse controls)
        html_src = load_text("moments.html")
        self.assertNotIn("backdrop-filter", html_src)
        self.assertIn("delete_comment", html_src)
        self.assertIn("channels_live", html_src)
        self.assertIn("ting_listen", html_src)
        self.assertIn("fitPlayingVideoBox", html_src)
        self.assertIn("video.controls = false", html_src)
        self.assertIn("收起视频", html_src)
        self.assertIn("vp-progress-wrap", html_src)
        self.assertIn("audio-only", html_src)


if __name__ == "__main__":
    unittest.main()

"""WeChat Favorites browsing, search, details, tag editing, and deletion (agent-wechat >= 4.1.0)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.favorites import _fmt_bytes, validate_fav_tag_name
from tests.fakes import FakeBot, FakeDaemon, FakeUser, _CallbackEvent

BOB = "wxid_bob"
ROOM = "room@chatroom"


class FavDaemon(FakeDaemon):
    def __init__(self):
        super().__init__()
        self.fav_items: list[dict] = []
        self.fav_by_id: dict[int, dict] = {}
        self.fav_tags: list[dict] = []
        self.usage: dict | None = {"usedBytes": 128 * 1024 * 1024, "totalBytes": 2 * 1024 * 1024 * 1024}
        self.calls: list[tuple[str, str, dict | None, dict]] = []
        self.change_override: dict | None = None
        self.http_error: tuple[int, str] | None = None
        self._next_tag_id: int = 50

    def add_fav_tag(self, tid: int, name: str, count: int = 1) -> dict:
        t = {"id": tid, "name": name, "itemCount": count}
        self.fav_tags.append(t)
        return t

    def add_fav(
        self,
        fid: int,
        ftype: str,
        *,
        title: str | None = None,
        description: str | None = None,
        tags: list[dict] | None = None,
        source: dict | None = None,
        created_at: int = 1_733_000_000,
        updated_at: int = 1_733_000_000,
        status: str = "complete",
        link: dict | None = None,
        location: dict | None = None,
        data_items: list[dict] | None = None,
        chat_history: list[dict] | None = None,
    ) -> dict:
        item = {
            "id": fid,
            "type": ftype,
            "typeCode": 1,
            "title": title,
            "description": description,
            "tags": tags or [],
            "source": source or {"from": None, "chat": None, "sourceId": None},
            "createdAt": created_at,
            "updatedAt": updated_at,
            "status": status,
            "link": link,
            "location": location,
            "dataItems": data_items or [],
            "chatHistory": chat_history,
        }
        self.fav_items.append(item)
        self.fav_by_id[fid] = item
        return item

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        rest = path.split("/")[2:]
        if not rest:
            return super().handler(request)
        m = request.method
        body = json.loads(request.content) if request.content else None
        params = dict(request.url.params)

        if rest == ["favorites"] and m == "GET":
            self.calls.append((m, "favorites", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            items = list(self.fav_items)
            if "type" in params:
                items = [it for it in items if it["type"] == params["type"]]
            if "tag" in params:
                tid = int(params["tag"])
                items = [it for it in items if any(t.get("id") == tid for t in it.get("tags") or [])]
            offset = int(params["cursor"]) if params.get("cursor") else 0
            limit = int(params.get("limit") or 50)
            page = items[offset:offset + limit]
            nxt = str(offset + limit) if offset + limit < len(items) else None
            return httpx.Response(200, json={"items": page, "nextCursor": nxt, "usage": self.usage})

        if len(rest) == 2 and rest[0] == "favorites" and m == "GET":
            fid = int(rest[1])
            self.calls.append((m, f"favorites/{fid}", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            item = self.fav_by_id.get(fid)
            if item is None:
                return httpx.Response(404, json={"error": {"code": "favorite_not_found"}})
            return httpx.Response(200, json=item)

        if len(rest) == 2 and rest[0] == "favorites" and m == "PATCH":
            fid = int(rest[1])
            self.calls.append((m, f"favorites/{fid}", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            item = self.fav_by_id.get(fid)
            if item is None:
                return httpx.Response(404, json={"error": {"code": "favorite_not_found"}})
            edits = []
            cur = list(item.get("tags") or [])
            for ref in (body or {}).get("addTags") or []:
                if isinstance(ref, int):
                    tg = next((t for t in self.fav_tags if t["id"] == ref), None)
                    if tg and not any(x["id"] == tg["id"] for x in cur):
                        cur.append({"id": tg["id"], "name": tg["name"]})
                    edits.append({"id": ref, "name": tg["name"] if tg else str(ref), "action": "add", "outcome": "applied"})
                else:
                    tg = next((t for t in self.fav_tags if t["name"] == ref), None)
                    if tg is None:
                        self._next_tag_id += 1
                        tg = self.add_fav_tag(self._next_tag_id, str(ref), 1)
                    if not any(x["id"] == tg["id"] for x in cur):
                        cur.append({"id": tg["id"], "name": tg["name"]})
                    edits.append({"id": tg["id"], "name": tg["name"], "action": "add", "outcome": "applied"})
            for ref in (body or {}).get("removeTags") or []:
                if isinstance(ref, int):
                    cur = [x for x in cur if x["id"] != ref]
                    edits.append({"id": ref, "name": str(ref), "action": "remove", "outcome": "applied"})
                else:
                    cur = [x for x in cur if x["name"] != ref]
                    edits.append({"id": None, "name": str(ref), "action": "remove", "outcome": "applied"})
            item["tags"] = cur
            return httpx.Response(200, json={"id": fid, "tags": edits, "profileError": None})

        if len(rest) == 2 and rest[0] == "favorites" and m == "DELETE":
            fid = int(rest[1])
            self.calls.append((m, f"favorites/{fid}", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.change_override is not None:
                return httpx.Response(200, json={"id": fid, **self.change_override})
            if fid not in self.fav_by_id:
                return httpx.Response(404, json={"error": {"code": "favorite_not_found"}})
            self.fav_by_id.pop(fid, None)
            self.fav_items = [it for it in self.fav_items if it["id"] != fid]
            return httpx.Response(200, json={"id": fid, "outcome": "applied", "serviceCode": None, "profileError": None})

        if rest == ["favorite-tags"] and m == "GET":
            self.calls.append((m, "favorite-tags", body, params))
            return httpx.Response(200, json={"tags": list(self.fav_tags)})

        if len(rest) == 2 and rest[0] == "favorite-tags" and m == "PATCH":
            tid = int(rest[1])
            self.calls.append((m, f"favorite-tags/{tid}", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            tg = next((t for t in self.fav_tags if t["id"] == tid), None)
            if tg is None:
                return httpx.Response(404, json={"error": {"code": "favorite_tag_not_found"}})
            tg["name"] = (body or {}).get("name", tg["name"])
            return httpx.Response(200, json={"id": tid, "outcome": "applied", "serviceCode": None, "profileError": None})

        if len(rest) == 2 and rest[0] == "favorite-tags" and m == "DELETE":
            tid = int(rest[1])
            self.calls.append((m, f"favorite-tags/{tid}", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            self.fav_tags = [t for t in self.fav_tags if t["id"] != tid]
            return httpx.Response(200, json={"id": tid, "outcome": "applied", "serviceCode": None, "profileError": None})

        return super().handler(request)


class FavoritesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
            BridgeConfig(create_interval_seconds=0, sync_avatar=False),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FavDaemon()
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

        self.daemon.add_contact(BOB, "小王", remark="小王", relation="friend")
        self.daemon.add_thread(ROOM, "读书群", kind="group")
        self.b.store.link(ROOM, -602, "👥 读书群")

        self.daemon.add_fav_tag(1, "工作", 2)
        self.daemon.add_fav_tag(2, "稍后看", 1)

        self.daemon.add_fav(
            101, "link",
            title="Rust 异步编程实战",
            description="深入理解 Tokio",
            tags=[{"id": 1, "name": "工作"}],
            source={"from": BOB, "chat": ROOM, "sourceId": None},
            link={"url": "https://example.com/rust", "title": "Rust 异步编程实战", "description": "深入理解 Tokio"},
        )
        self.daemon.add_fav(
            102, "location",
            title="西湖景区",
            location={"poiName": "断桥残雪", "label": "杭州市西湖区", "latitude": 30.259123, "longitude": 120.151456},
        )
        self.daemon.add_fav(
            103, "chat_history",
            title="项目评审记录",
            tags=[{"id": 1, "name": "工作"}, {"id": 2, "name": "稍后看"}],
            chat_history=[
                {"type": "text", "senderName": "小王", "time": "10:00", "sentAt": None, "description": "周三发布 v4.1"},
                {"type": "image", "senderName": "老李", "time": "10:02", "sentAt": None, "description": None},
            ],
        )
        self.daemon.add_fav(
            104, "note",
            title="旅行清单",
            description="护照、充电器",
            data_items=[
                {"type": "file", "typeCode": 8, "title": "行程单.pdf", "description": None, "format": "pdf", "size": 2_500_000},
            ],
        )

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    @staticmethod
    def labels(buttons) -> list[str]:
        return [b.text for row in (buttons or []) for b in row]

    async def private(self, text: str) -> tuple[str, dict]:
        box: list[tuple[str, dict]] = []

        async def reply(msg, **kw):
            box.append((msg, kw))

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def click(self, buttons, label: str):
        btn = next(b for row in buttons for b in row if label in b.text)
        raw = btn.type.data if hasattr(btn, "type") else btn.data
        cb = _CallbackEvent(999, raw)
        await self.b.on_bot_callback(cb)
        return cb

    async def test_browse_pagination_filters_and_search(self):
        # Add extra items to test pagination (> 8)
        for fid in range(200, 207):
            self.daemon.add_fav(fid, "text", description=f"备忘条 {fid}")

        txt, kw = await self.private("/fav")
        self.assertIn("微信收藏夹", txt)
        self.assertIn("128.0 MB / 2.00 GB", txt)
        self.assertIn("Rust 异步编程实战", txt)
        self.assertIn("下一页 ➡️", self.labels(kw["buttons"]))

        # Next page -> Prev page
        cb_p2 = await self.click(kw["buttons"], "下一页")
        self.assertIn("第 2 页", cb_p2.edits[-1][0])
        self.assertIn("⬅️ 上一页", self.labels(cb_p2.edits[-1][1]["buttons"]))
        cb_p1 = await self.click(cb_p2.edits[-1][1]["buttons"], "上一页")
        self.assertIn("Rust 异步编程实战", cb_p1.edits[-1][0])

        # Filter by tag via UI
        cb_tags = await self.click(kw["buttons"], "按标签")
        self.assertIn("工作", cb_tags.edits[-1][0])
        cb_tag_list = await self.click(cb_tags.edits[-1][1]["buttons"], "工作")
        self.assertIn("🏷 工作", cb_tag_list.edits[-1][0])
        self.assertIn("Rust 异步编程实战", cb_tag_list.edits[-1][0])
        self.assertNotIn("旅行清单", cb_tag_list.edits[-1][0])

        # Filter by type via command & UI
        link_txt, _ = await self.private("/fav 链接")
        self.assertIn("🔗 链接", link_txt)
        self.assertIn("Rust 异步编程实战", link_txt)
        self.assertNotIn("西湖景区", link_txt)

        cb_types = await self.click(kw["buttons"], "按类型")
        cb_note = await self.click(cb_types.edits[-1][1]["buttons"], "笔记")
        self.assertIn("旅行清单", cb_note.edits[-1][0])

        # Keyword search across recent items
        s_txt, _ = await self.private("/fav Tokio")
        self.assertIn("搜索收藏「Tokio」", s_txt)
        self.assertIn("Rust 异步编程实战", s_txt)

    async def test_detail_rendering_for_link_location_chat_history_and_attachments(self):
        # Link detail with resolved source & URL button
        txt, kw = await self.private("/fav 101")
        self.assertIn("Rust 异步编程实战", txt)
        self.assertIn("来源：小王 · 群「读书群」", txt)
        self.assertIn("标签：工作", txt)
        self.assertIn("https://example.com/rust", txt)
        url_btn = kw["buttons"][0][0]
        self.assertIn("打开链接", url_btn.text)
        self.assertEqual(getattr(url_btn, "url", None) or getattr(url_btn.type, "url", None), "https://example.com/rust")

        # Location detail
        loc_txt, _ = await self.private("/fav 102")
        self.assertIn("断桥残雪 — 杭州市西湖区", loc_txt)
        self.assertIn("30.259123, 120.151456", loc_txt)

        # Chat history detail
        ch_txt, _ = await self.private("/fav 103")
        self.assertIn("聊天记录（共 2 条）", ch_txt)
        self.assertIn("周三发布 v4.1", ch_txt)

        # Note with file attachment metadata
        note_txt, _ = await self.private("/fav 104")
        self.assertIn("行程单.pdf", note_txt)
        self.assertIn("PDF · 2.4 MB", note_txt)
        self.assertIn("暂不支持直接下载原文件", note_txt)

    async def test_item_tag_picker_cli_tag_ops_and_delete(self):
        # Interactive tag picker on detail card
        _, kw = await self.private("/fav 101")
        cb_tp = await self.click(kw["buttons"], "编辑标签")
        self.assertIn("✅ 工作", self.labels(cb_tp.edits[-1][1]["buttons"]))
        self.assertIn("⬜ 稍后看", self.labels(cb_tp.edits[-1][1]["buttons"]))

        # Toggle 稍后看 on and 工作 off, then save -> sends both addTags and removeTags
        cb_t1 = await self.click(cb_tp.edits[-1][1]["buttons"], "稍后看")
        cb_t2 = await self.click(cb_t1.edits[-1][1]["buttons"], "工作")
        cb_save = await self.click(cb_t2.edits[-1][1]["buttons"], "保存标签")
        method, path, body, _ = self.daemon.calls[-2]
        self.assertEqual((method, path, body), ("PATCH", "favorites/101", {"addTags": [2], "removeTags": [1]}))
        self.assertIn("已更新收藏标签", cb_save.edits[-1][0])
        self.assertIn("标签：稍后看", cb_save.edits[-1][0])

        # CLI tag add (creates new tag), rename, and delete with confirmation
        add_txt, _ = await self.private("/fav tag add 101 精选")
        self.assertIn("添加标签「<b>精选</b>」", add_txt)
        ren_txt, _ = await self.private("/fav tag rename 精选 | 长期置顶")
        self.assertIn("重命名为「长期置顶」", ren_txt)
        del_ask_txt, del_ask_kw = await self.private("/fav tag del 长期置顶")
        self.assertIn("确定要删除收藏标签", del_ask_txt)
        cb_tdel = await self.click(del_ask_kw["buttons"], "确认删除")
        self.assertIn("删除收藏标签「长期置顶」已完成", cb_tdel.edits[-1][0])

        # Delete favorite via detail card two-step confirmation
        cb_del_ask = await self.click(cb_save.edits[-1][1]["buttons"], "删除收藏")
        self.assertIn("确定要删除收藏 <code>101</code>", cb_del_ask.edits[-1][0])
        cb_del = await self.click(cb_del_ask.edits[-1][1]["buttons"], "确认删除")
        self.assertEqual(self.daemon.calls[-1][:2], ("DELETE", "favorites/101"))
        self.assertIn("删除收藏 <code>101</code>已完成", cb_del.edits[-1][0])
        self.assertNotIn(101, self.daemon.fav_by_id)

        # Error translation (403 forbidden)
        self.daemon.http_error = (403, "forbidden")
        err_txt, _ = await self.private("/fav tag add 102 测试")
        self.assertIn("admin 权限", err_txt)

    def test_helpers_validate_and_format(self):
        self.assertEqual(validate_fav_tag_name("  笔记  "), ("笔记", None))
        self.assertIsNotNone(validate_fav_tag_name("")[1])
        self.assertIsNotNone(validate_fav_tag_name("a" * 29)[1])
        self.assertEqual(_fmt_bytes(512), "512 B")
        self.assertEqual(_fmt_bytes(2048), "2.0 KB")


if __name__ == "__main__":
    unittest.main()

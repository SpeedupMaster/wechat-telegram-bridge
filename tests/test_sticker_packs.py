"""Tests for WeChat -> Telegram Sticker Pack conversion, storage, API, and commands."""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
from PIL import Image
from telethon import errors

from bridge import stickers
from bridge.config import BridgeConfig, load_config
from bridge.store import Store


class StickerPackConfigTests(unittest.TestCase):
    def test_defaults_and_valid_auto_modes(self):
        cfg = BridgeConfig()
        self.assertEqual(cfg.sticker_pack_auto, "off")
        self.assertEqual(cfg.sticker_pack_title_prefix, "微信表情")
        self.assertEqual(cfg.sticker_pack_emoji, "😊")

        self.assertEqual(BridgeConfig(sticker_pack_auto="direct").sticker_pack_auto, "direct")
        self.assertEqual(BridgeConfig(sticker_pack_auto="ALL").sticker_pack_auto, "all")
        self.assertEqual(BridgeConfig(sticker_pack_auto=True).sticker_pack_auto, "all")
        self.assertEqual(BridgeConfig(sticker_pack_auto=False).sticker_pack_auto, "off")
        self.assertEqual(BridgeConfig(sticker_pack_auto="dm").sticker_pack_auto, "direct")

    def test_invalid_config_values_rejected(self):
        with self.assertRaises(ValueError):
            BridgeConfig(sticker_pack_auto="groups_only")
        with self.assertRaises(ValueError):
            BridgeConfig(sticker_pack_auto=123)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            BridgeConfig(sticker_pack_title_prefix="   ")
        with self.assertRaises(ValueError):
            BridgeConfig(sticker_pack_title_prefix="x" * 41)
        with self.assertRaises(ValueError):
            BridgeConfig(sticker_pack_emoji="")
        with self.assertRaises(ValueError):
            BridgeConfig(sticker_pack_emoji="😊" * 20)
        with self.assertRaises(ValueError):
            BridgeConfig(sticker_pack_emoji="abc")
        with self.assertRaises(ValueError):
            BridgeConfig(sticker_pack_emoji="猫猫")
        with self.assertRaises(ValueError):
            BridgeConfig(sticker_pack_emoji="★")
        self.assertEqual(BridgeConfig(sticker_pack_emoji="👍🏻").sticker_pack_emoji, "👍🏻")
        self.assertEqual(BridgeConfig(sticker_pack_emoji="❤️").sticker_pack_emoji, "❤️")

    def test_load_config_from_toml(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.toml"
            cfg_path.write_text(
                '[bridge]\n'
                'sticker_pack_auto = "direct"\n'
                'sticker_pack_title_prefix = "我的表情"\n'
                'sticker_pack_emoji = "🐱"\n',
                encoding="utf-8",
            )
            cfg = load_config(
                cfg_path,
                environ={"TG_BOT_TOKEN": "123:abc", "WECHAT_TOKEN": "wx-tok"},
            )
            self.assertEqual(cfg.bridge.sticker_pack_auto, "direct")
            self.assertEqual(cfg.bridge.sticker_pack_title_prefix, "我的表情")
            self.assertEqual(cfg.bridge.sticker_pack_emoji, "🐱")


class StaticWebpSizeCapTests(unittest.TestCase):
    def test_high_entropy_image_stays_within_telegram_512kb_cap(self):
        raw = os.urandom(512 * 512 * 4)
        im = Image.frombytes("RGBA", (512, 512), raw)
        payload, w, h = stickers.wechat_image_to_tg_webp(im)
        self.assertEqual((w, h), (512, 512))
        self.assertLessEqual(len(payload), stickers.TG_STATIC_STICKER_MAX_BYTES)
        with Image.open(io.BytesIO(payload)) as out:
            self.assertEqual(out.format, "WEBP")
            self.assertEqual(out.size, (512, 512))

    def test_quality_steps_down_when_initial_webp_exceeds_limit(self):
        im = Image.new("RGBA", (128, 128), (10, 20, 30, 255))
        seen_qualities: list[int] = []
        orig_save = Image.Image.save

        def fake_save(self_im, fp, fmt=None, **kw):
            q = kw.get("quality")
            seen_qualities.append(int(q))
            if q and q > 70:
                fp.write(b"x" * (stickers.TG_STATIC_STICKER_MAX_BYTES + 10))
            else:
                orig_save(self_im, fp, fmt, **kw)

        with mock.patch.object(Image.Image, "save", fake_save):
            payload, w, h = stickers.wechat_image_to_tg_webp(im)
        self.assertEqual((w, h), (512, 512))
        self.assertEqual(seen_qualities, [92, 82, 70])
        self.assertLessEqual(len(payload), stickers.TG_STATIC_STICKER_MAX_BYTES)


class StickerPackStoreTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._td.name) / "bridge.db")

    def tearDown(self):
        self.store.close()
        self._td.cleanup()

    def test_pack_crud_cross_volume_dedupe_and_delete(self):
        self.store.upsert_sticker_pack(
            short_name="wx_auto_1_by_testbot",
            kind="auto",
            alias="__auto__",
            volume=1,
            title="微信表情 #1",
            count=120,
            is_full=True,
        )
        self.store.upsert_sticker_pack(
            short_name="wx_auto_2_by_testbot",
            kind="auto",
            alias="__auto__",
            volume=2,
            title="微信表情 #2",
            count=3,
            is_full=False,
        )
        self.store.upsert_sticker_pack(
            short_name="wx_p_cats_by_testbot",
            kind="manual",
            alias="cats",
            volume=1,
            title="cats",
            count=1,
            is_full=False,
        )

        latest = self.store.get_latest_sticker_pack("auto", "__auto__")
        self.assertIsNotNone(latest)
        assert latest is not None
        self.assertEqual(latest["short_name"], "wx_auto_2_by_testbot")
        self.assertEqual(latest["volume"], 2)

        self.store.put_sticker_pack_item(
            short_name="wx_auto_1_by_testbot",
            content_hash="hash_a",
            file_id="fid_a",
            file_unique_id="uid_a",
            tg_doc_id=9001,
            sticker_format="static",
            emoji="😊",
        )
        # Cross-volume dedupe finds item in volume 1 when querying group ('auto', '__auto__').
        hit = self.store.find_sticker_item_in_group("auto", "__auto__", "hash_a")
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit["short_name"], "wx_auto_1_by_testbot")
        self.assertEqual(hit["file_id"], "fid_a")
        self.assertEqual(hit["tg_doc_id"], 9001)

        # Manual group is isolated from auto group.
        self.assertIsNone(self.store.find_sticker_item_in_group("manual", "cats", "hash_a"))

        # Lookup by file_unique_id / doc_id / content_hash
        self.assertEqual(len(self.store.find_sticker_items_by_unique_id("uid_a")), 1)
        self.assertEqual(len(self.store.find_sticker_items_by_doc_id(9001)), 1)
        self.assertEqual(len(self.store.find_sticker_items_by_hash("hash_a")), 1)

        # Update tg_doc_id, title, count, and delete item
        self.store.update_sticker_pack_item_doc_id("wx_auto_1_by_testbot", "hash_a", 9999)
        self.assertEqual(self.store.find_sticker_items_by_doc_id(9999)[0]["file_id"], "fid_a")

        self.store.update_sticker_pack_title("wx_p_cats_by_testbot", "猫猫合集")
        self.assertEqual(self.store.get_sticker_pack("wx_p_cats_by_testbot")["title"], "猫猫合集")

        removed = self.store.delete_sticker_pack_item("wx_auto_1_by_testbot", file_id="fid_a")
        self.assertEqual(removed, 1)
        self.assertIsNone(self.store.find_sticker_item_in_group("auto", "__auto__", "hash_a"))

        # Delete entire pack cascades its items
        self.store.put_sticker_pack_item(
            short_name="wx_p_cats_by_testbot",
            content_hash="hash_b",
            file_id="fid_b",
            file_unique_id="uid_b",
            tg_doc_id=0,
            sticker_format="video",
            emoji="🐱",
        )
        self.store.delete_sticker_pack("wx_p_cats_by_testbot")
        self.assertIsNone(self.store.get_sticker_pack("wx_p_cats_by_testbot"))
        self.assertEqual(self.store.find_sticker_items_by_unique_id("uid_b"), [])


if __name__ == "__main__":
    unittest.main()


class BotApiStickerExtensionTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply_message_and_sticker_metadata(self):
        from bridge.botapi import BotApiClient, BotIncomingMessage, BotSentMessage

        calls: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            calls.append((method, body))
            if method == "sendSticker":
                return httpx.Response(200, json={
                    "ok": True,
                    "result": {
                        "message_id": 77,
                        "date": 1700000000,
                        "chat": {"id": body["chat_id"]},
                        "sticker": {
                            "file_id": body["sticker"],
                            "file_unique_id": "uniq_77",
                            "set_name": "wx_auto_1_by_mybot",
                        },
                    },
                })
            if method == "getStickerSet":
                return httpx.Response(429, json={
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests: retry after 45",
                    "parameters": {"retry_after": 45},
                })
            return httpx.Response(200, json={"ok": True, "result": True})

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = BotApiClient("123:tok", http_client=http, flood_sleep_threshold=60)
        try:
            raw = {
                "message_id": 10,
                "date": 1700000001,
                "chat": {"id": -100123456, "type": "supergroup"},
                "text": "/addsticker",
                "reply_to_message": {
                    "message_id": 9,
                    "date": 1700000000,
                    "chat": {"id": -100123456, "type": "supergroup"},
                    "sticker": {
                        "file_id": "fid_9",
                        "file_unique_id": "uid_9",
                        "set_name": "wx_auto_1_by_mybot",
                        "emoji": "🐱",
                        "is_video": True,
                        "is_animated": False,
                        "file_size": 12345,
                    },
                },
            }
            msg = BotIncomingMessage(client, raw)
            rep = await msg.get_reply_message()
            self.assertIsNotNone(rep)
            assert rep is not None
            self.assertTrue(rep.sticker)
            self.assertEqual(rep.sticker_file_id, "fid_9")
            self.assertEqual(rep.sticker_unique_id, "uid_9")
            self.assertEqual(rep.sticker_set_name, "wx_auto_1_by_mybot")
            self.assertEqual(rep.sticker_emoji, "🐱")
            self.assertEqual(rep.sticker_format, "video")

            sent = await client.send_sticker_by_file_id(-100123456, "fid_pack_1", reply_to=5, silent=True)
            self.assertIsInstance(sent, BotSentMessage)
            self.assertEqual(sent.id, 77)
            self.assertEqual(sent._sticker_file_id, "fid_pack_1")
            self.assertEqual(sent._sticker_unique_id, "uniq_77")
            self.assertEqual(sent._sticker_set_name, "wx_auto_1_by_mybot")
            self.assertEqual(calls[0][0], "sendSticker")
            self.assertEqual(calls[0][1]["sticker"], "fid_pack_1")
            self.assertTrue(calls[0][1]["disable_notification"])

            # max_flood_wait=15 aborts immediately on retry_after=45 instead of sleeping 45s.
            with self.assertRaises(errors.FloodWaitError) as ctx:
                await client._api("getStickerSet", json_body={"name": "x"}, max_flood_wait=15)
            self.assertEqual(ctx.exception.seconds, 45)
        finally:
            await http.aclose()


class StickerPackHelpersTests(unittest.TestCase):
    def test_short_name_and_title_generation(self):
        from bridge.sticker_packs import (
            AUTO_ALIAS,
            DEFAULT_MANUAL_ALIAS,
            build_sticker_set_short_name,
            build_sticker_set_title,
        )

        valid_re = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*$")
        for bot_user in ("my_wx_bot", "a" * 28 + "_bot"):
            cases = [
                ("auto", AUTO_ALIAS, 1, ""),
                ("auto", AUTO_ALIAS, 2, "ab12"),
                ("manual", DEFAULT_MANUAL_ALIAS, 1, ""),
                ("manual", DEFAULT_MANUAL_ALIAS, 3, ""),
                ("manual", "cats", 1, ""),
                ("manual", "My Cool__Pack!!", 2, ""),
                ("manual", "猫猫表情", 1, ""),
                ("manual", "猫猫表情", 2, "ff01"),
                ("manual", "a" * 80, 1, ""),
                ("manual", "12345", 1, ""),
            ]
            for kind, alias, vol, nonce in cases:
                name = build_sticker_set_short_name(kind, alias, vol, bot_user, nonce=nonce)
                self.assertLessEqual(len(name), 64, name)
                self.assertTrue(name.lower().endswith(f"_by_{bot_user.lower()}"), name)
                self.assertNotIn("__", name, name)
                self.assertRegex(name, valid_re, name)

        self.assertEqual(build_sticker_set_title("auto", AUTO_ALIAS, 1, prefix="微信表情"), "微信表情 #1")
        self.assertEqual(build_sticker_set_title("manual", DEFAULT_MANUAL_ALIAS, 1, prefix="微信表情"), "微信表情收藏")
        self.assertEqual(build_sticker_set_title("manual", DEFAULT_MANUAL_ALIAS, 2, prefix="微信表情"), "微信表情收藏 #2")
        self.assertEqual(build_sticker_set_title("manual", "猫猫", 1, prefix="微信表情"), "猫猫")
        self.assertEqual(build_sticker_set_title("manual", "猫猫", 2, prefix="微信表情"), "猫猫 #2")
        self.assertLessEqual(len(build_sticker_set_title("manual", "长" * 80, 2, prefix="微信表情")), 64)

    def test_parse_addsticker_args(self):
        from bridge.sticker_packs import parse_addsticker_args

        cases = [
            ("", (None, None)),
            ("   ", (None, None)),
            ("😂", (None, "😂")),
            ("🤦‍♂️", (None, "🤦‍♂️")),
            ("👍🏻", (None, "👍🏻")),
            ("1️⃣", (None, "1️⃣")),
            ("❤️", (None, "❤️")),
            ("猫猫", ("猫猫", None)),
            ("cats", ("cats", None)),
            ("123", ("123", None)),
            ("猫猫 😂", ("猫猫", "😂")),
            ("my cats 🐱", ("my cats", "🐱")),
            ("my cats", ("my cats", None)),
            ("猫猫 👍🏻❤️", ("猫猫", "👍🏻❤️")),
            ("猫猫 ❤️‍🔥", ("猫猫", "❤️‍🔥")),
            ("猫猫 👨‍👩‍👧‍👦", ("猫猫", "👨‍👩‍👧‍👦")),
            ("猫猫 ⭐", ("猫猫", "⭐")),
            ("版权 ©️", ("版权", "©️")),
            # Non-emoji symbols & bare text-presentation symbols stay part of the pack alias
            ("猫猫 ★", ("猫猫 ★", None)),
            ("猫猫 ☆", ("猫猫 ☆", None)),
            ("音乐 ♪", ("音乐 ♪", None)),
            ("已选 ✓", ("已选 ✓", None)),
            ("快捷 ⌘", ("快捷 ⌘", None)),
            ("版权 ©", ("版权 ©", None)),
            ("注册 ®", ("注册 ®", None)),
            ("商标 ™", ("商标 ™", None)),
        ]
        for raw, expected in cases:
            self.assertEqual(parse_addsticker_args(raw), expected, raw)


class FakeStickerBotApi:
    """In-memory Telegram Bot API sticker set simulator for unit/integration tests."""

    def __init__(self, *, max_per_set: int = 120):
        self.max_per_set = max_per_set
        self.sets: dict[str, dict] = {}
        self.occupied_names: set[str] = set()
        self.calls: list[tuple[str, dict]] = []
        self._seq = 0
        self.stale_file_ids: set[str] = set()
        self.fail_next_add: Exception | None = None

    def _next_sticker(self, fmt: str, emoji_list: list[str]) -> dict:
        self._seq += 1
        return {
            "file_id": f"fid_{self._seq}",
            "file_unique_id": f"uid_{self._seq}",
            "is_video": fmt == "video",
            "is_animated": fmt == "animated",
            "emoji": emoji_list[0] if emoji_list else "😊",
        }

    async def get_sticker_set(self, name: str, *, max_flood_wait: int | None = None) -> dict:
        self.calls.append(("getStickerSet", {"name": name}))
        s = self.sets.get(name)
        if s is None:
            raise errors.BadRequestError(request=None, message="Bad Request: STICKERSET_INVALID")
        return {"name": name, "title": s["title"], "stickers": list(s["stickers"])}

    async def create_new_sticker_set(
        self, user_id: int, name: str, title: str, *,
        payload: bytes, filename: str, mime: str, fmt: str, emoji_list: list[str],
        max_flood_wait: int | None = None,
    ) -> bool:
        self.calls.append(("createNewStickerSet", {
            "user_id": user_id, "name": name, "title": title, "fmt": fmt, "emoji_list": list(emoji_list),
        }))
        if name in self.occupied_names or name in self.sets:
            raise errors.BadRequestError(request=None, message="Bad Request: sticker set name is already occupied")
        await asyncio.sleep(0)
        self.sets[name] = {"title": title, "user_id": user_id, "stickers": [self._next_sticker(fmt, emoji_list)]}
        return True

    async def add_sticker_to_set(
        self, user_id: int, name: str, *,
        payload: bytes, filename: str, mime: str, fmt: str, emoji_list: list[str],
        max_flood_wait: int | None = None,
    ) -> bool:
        self.calls.append(("addStickerToSet", {
            "user_id": user_id, "name": name, "fmt": fmt, "emoji_list": list(emoji_list),
        }))
        if self.fail_next_add is not None:
            err, self.fail_next_add = self.fail_next_add, None
            raise err
        s = self.sets.get(name)
        if s is None:
            raise errors.BadRequestError(request=None, message="Bad Request: STICKERSET_INVALID")
        if len(s["stickers"]) >= self.max_per_set:
            raise errors.BadRequestError(request=None, message="Bad Request: STICKERS_TOO_MUCH")
        await asyncio.sleep(0)
        s["stickers"].append(self._next_sticker(fmt, emoji_list))
        return True

    async def delete_sticker_from_set(self, sticker_file_id: str, *, max_flood_wait: int | None = None) -> bool:
        self.calls.append(("deleteStickerFromSet", {"sticker": sticker_file_id}))
        if sticker_file_id in self.stale_file_ids:
            raise errors.BadRequestError(request=None, message="Bad Request: STICKER_ID_INVALID")
        for s in self.sets.values():
            for i, st in enumerate(s["stickers"]):
                if st["file_id"] == sticker_file_id:
                    s["stickers"].pop(i)
                    return True
        raise errors.BadRequestError(request=None, message="Bad Request: STICKER_ID_INVALID")

    async def set_sticker_set_title(self, name: str, title: str, *, max_flood_wait: int | None = None) -> bool:
        self.calls.append(("setStickerSetTitle", {"name": name, "title": title}))
        s = self.sets.get(name)
        if s is None:
            raise errors.BadRequestError(request=None, message="Bad Request: STICKERSET_INVALID")
        s["title"] = title
        return True

    async def send_sticker_file_id(self, chat_id: int, file_id: str, **kw):
        from bridge.botapi import BotSentMessage
        self.calls.append(("sendSticker", {"chat_id": chat_id, "sticker": file_id, **kw}))
        self._seq += 1
        return BotSentMessage({
            "message_id": 500 + self._seq,
            "date": 1700000100,
            "chat": {"id": chat_id},
            "sticker": {"file_id": file_id, "file_unique_id": f"sent_{file_id}"},
        })

    async def close(self) -> None:
        pass


class StickerPackManagerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from bridge.config import Config, TelegramConfig, WeChatConfig
        from bridge.sticker_packs import StickerPacksMixin

        self._td = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._td.name) / "bridge.db")
        self.api = FakeStickerBotApi(max_per_set=2)

        class _Host(StickerPacksMixin):
            def __init__(self, store: Store, api: FakeStickerBotApi, td: str):
                self.cfg = Config(
                    wechat=WeChatConfig(token="wx"),
                    telegram=TelegramConfig(bot_token="123:tok"),
                    bridge=BridgeConfig(data_dir=td),
                    path=Path(td) / "config.toml",
                )
                self.store = store
                self.owner_id = 42
                self.bot_me = SimpleNamespace(id=100, username="my_bridge_bot")
                self.bot = None
                self._init_sticker_packs(api=api)

        self.host = _Host(self.store, self.api, self._td.name)

    def tearDown(self):
        self.store.close()
        self._td.cleanup()

    async def test_create_add_mixed_dedupe_and_rollover(self):
        item1, existed1 = await self.host.add_sticker_to_pack_group(
            kind="auto", alias="__auto__", payload=b"webp1", fmt="static", emoji="😊",
        )
        self.assertFalse(existed1)
        self.assertEqual(item1["short_name"], "wx_auto_1_by_my_bridge_bot")

        # Duplicate hits SQLite cache with no extra API calls.
        calls_before = len(self.api.calls)
        item1_dup, existed_dup = await self.host.add_sticker_to_pack_group(
            kind="auto", alias="__auto__", payload=b"webp1", fmt="static", emoji="😊",
        )
        self.assertTrue(existed_dup)
        self.assertEqual(item1_dup["file_id"], item1["file_id"])
        self.assertEqual(len(self.api.calls), calls_before)

        # Second sticker (video) goes into same pack (mixed static + video).
        item2, existed2 = await self.host.add_sticker_to_pack_group(
            kind="auto", alias="__auto__", payload=b"webm2", fmt="video", emoji="😂",
        )
        self.assertFalse(existed2)
        self.assertEqual(item2["short_name"], "wx_auto_1_by_my_bridge_bot")

        # Third sticker rolls over to volume 2 because FakeStickerBotApi max_per_set=2 triggers STICKERS_TOO_MUCH.
        item3, existed3 = await self.host.add_sticker_to_pack_group(
            kind="auto", alias="__auto__", payload=b"webp3", fmt="static", emoji="😊",
        )
        self.assertFalse(existed3)
        self.assertEqual(item3["short_name"], "wx_auto_2_by_my_bridge_bot")
        vol1 = self.store.get_sticker_pack("wx_auto_1_by_my_bridge_bot")
        assert vol1 is not None
        self.assertTrue(vol1["is_full"])

    async def test_occupied_name_and_invalid_pack_recovery_and_concurrency(self):
        self.api.occupied_names.add("wx_p_cats_by_my_bridge_bot")
        item, _ = await self.host.add_sticker_to_pack_group(
            kind="manual", alias="cats", payload=b"cat1", fmt="static", emoji="🐱",
        )
        self.assertNotEqual(item["short_name"], "wx_p_cats_by_my_bridge_bot")
        self.assertTrue(item["short_name"].startswith("wx_p_cats_"))

        # Externally deleted pack (STICKERSET_INVALID) recovers by recreating.
        del self.api.sets[item["short_name"]]
        item2, _ = await self.host.add_sticker_to_pack_group(
            kind="manual", alias="cats", payload=b"cat2", fmt="static", emoji="🐱",
        )
        self.assertIn(item2["short_name"], self.api.sets)

        # Concurrent unseen stickers get serialized and receive distinct file_ids.
        self.api.max_per_set = 120
        results = await asyncio.gather(*(
            self.host.add_sticker_to_pack_group(
                kind="manual", alias="batch", payload=f"p{i}".encode(), fmt="static", emoji="😊",
            )
            for i in range(5)
        ))
        fids = [r[0]["file_id"] for r in results]
        self.assertEqual(len(set(fids)), 5)

    async def test_delete_with_stale_file_id_refresh_rename_and_sync(self):
        self.api.max_per_set = 1
        it1, _ = await self.host.add_sticker_to_pack_group(
            kind="manual", alias="猫猫", payload=b"m1", fmt="static", emoji="🐱",
        )
        it2, _ = await self.host.add_sticker_to_pack_group(
            kind="manual", alias="猫猫", payload=b"m2", fmt="static", emoji="🐱",
        )
        # Rename by alias updates both volumes.
        renamed = await self.host.rename_sticker_pack("猫猫", "小猫合集")
        self.assertEqual(len(renamed), 2)
        self.assertEqual(self.api.sets[it1["short_name"]]["title"], "小猫合集")
        self.assertEqual(self.api.sets[it2["short_name"]]["title"], "小猫合集 #2")

        # Rename by exact short_name updates only that volume.
        renamed_one = await self.host.rename_sticker_pack(it2["short_name"], "小猫特别版")
        self.assertEqual(len(renamed_one), 1)
        self.assertEqual(self.api.sets[it2["short_name"]]["title"], "小猫特别版")
        self.assertEqual(self.api.sets[it1["short_name"]]["title"], "小猫合集")

        # Stale file_id refreshes from getStickerSet using file_unique_id.
        self.api.stale_file_ids.add(it1["file_id"])
        self.api.sets[it1["short_name"]]["stickers"][0]["file_id"] = "fid_refreshed_1"
        deleted_pack = await self.host.remove_sticker_from_managed_packs(
            set_name=it1["short_name"],
            file_unique_id=it1["file_unique_id"],
        )
        self.assertIsNotNone(deleted_pack)
        self.assertEqual(self.api.sets[it1["short_name"]]["stickers"], [])

        # Sync prunes externally deleted packs.
        del self.api.sets[it2["short_name"]]
        synced, pruned = await self.host.sync_sticker_packs()
        self.assertEqual(synced, 1)
        self.assertEqual(pruned, 1)
        self.assertIsNone(self.store.get_sticker_pack(it2["short_name"]))


class StickerPackApiHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_standalone_http_transport_multipart_and_flood_cap(self):
        from bridge.sticker_packs import StickerPackApi

        seen: list[tuple[str, str, bytes]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            ctype = request.headers.get("content-type", "")
            seen.append((method, ctype, request.content))
            if method == "createNewStickerSet":
                return httpx.Response(200, json={"ok": True, "result": True})
            if method == "addStickerToSet":
                return httpx.Response(200, json={"ok": True, "result": True})
            if method == "getStickerSet":
                return httpx.Response(200, json={
                    "ok": True,
                    "result": {"name": "wx_auto_1_by_b", "title": "微信表情 #1", "stickers": [{"file_id": "f1", "file_unique_id": "u1"}]},
                })
            if method == "setStickerSetTitle":
                return httpx.Response(429, json={
                    "ok": False,
                    "error_code": 429,
                    "description": "Too Many Requests: retry after 40",
                    "parameters": {"retry_after": 40},
                })
            return httpx.Response(200, json={"ok": True, "result": True})

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        api = StickerPackApi(bot_token="123:tok", http_client=http, flood_sleep_threshold=30)
        try:
            ok = await api.create_new_sticker_set(
                42, "wx_auto_1_by_b", "微信表情 #1",
                payload=b"RIFFwebp", filename="sticker.webp", mime="image/webp",
                fmt="static", emoji_list=["😊"],
            )
            self.assertTrue(ok)
            self.assertEqual(seen[0][0], "createNewStickerSet")
            self.assertIn("multipart/form-data", seen[0][1])
            self.assertIn(b'"format":"static"', seen[0][2])
            self.assertIn(b'"sticker":"attach://sticker_0"', seen[0][2])

            ok2 = await api.add_sticker_to_set(
                42, "wx_auto_1_by_b",
                payload=b"webmdata", filename="sticker.webm", mime="video/webm",
                fmt="video", emoji_list=["😂"],
            )
            self.assertTrue(ok2)
            self.assertIn(b'"format":"video"', seen[1][2])

            sset = await api.get_sticker_set("wx_auto_1_by_b")
            self.assertEqual(sset["stickers"][0]["file_id"], "f1")

            with self.assertRaises(errors.FloodWaitError) as ctx:
                await api.set_sticker_set_title("wx_auto_1_by_b", "New", max_flood_wait=15)
            self.assertEqual(ctx.exception.seconds, 40)
        finally:
            await http.aclose()


class StickerPackForwardingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from bridge.config import Config, TelegramConfig, WeChatConfig
        from bridge.core import Bridge
        from tests.fakes import FakeBot, FakeDaemon, FakeUser, _png

        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.user = FakeUser()
        self.bot = FakeBot()
        self.cfg = Config(
            wechat=WeChatConfig(token="secret-token"),
            telegram=TelegramConfig(api_id=1, api_hash="h", bot_token="123:tok"),
            bridge=BridgeConfig(data_dir=self._td.name, sticker_pack_auto="off"),
            path=Path(self._td.name) / "config.toml",
        )
        self.b = Bridge(self.cfg, user_client=self.user, bot_client=self.bot)
        self.b._create_interval_seconds = 0.0
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.owner_id = 1
        self.b.bot_me = SimpleNamespace(id=2, username="my_bridge_bot")
        self.b.me = SimpleNamespace(id=1, username="me")
        self.b.bot_input = object()
        self.b.tg_ready.set()
        await self.b.wx.resolve_account()
        self.api = FakeStickerBotApi(max_per_set=120)
        self.b._sticker_pack_api_override = self.api
        self._png = _png

    async def asyncTearDown(self):
        await self.b.close()
        self._td.cleanup()

    async def _deliver_sticker(self, msg_id: str, thread_id: str, color: tuple[int, int, int], *, group: bool = False):
        if thread_id not in self.daemon.threads:
            self.daemon.add_thread(thread_id, "Team" if group else "Bob", kind="group" if group else "direct")
        self.daemon.add_message(msg_id, thread_id, None, type_=47, sender="wxid_alice" if group else None)
        png = self._png(240, 240, color)
        self.daemon.media[msg_id] = [{
            "id": f"asset-{msg_id}", "kind": "sticker", "state": "available",
            "variant": "original", "actualVariant": "original",
            "contentType": "image/png", "byteLength": len(png),
        }]
        self.daemon.media_bytes[f"asset-{msg_id}"] = (png, "image/png")
        await self.b.handle_event({
            "cursor": msg_id,
            "kind": "message.committed",
            "data": {"messageId": msg_id, "threadId": thread_id, "origin": "live", "direction": "incoming"},
        })

    async def test_off_mode_sends_standalone_without_touching_pack_api(self):
        await self._deliver_sticker("s_off", "wxid_bob", (255, 0, 0))
        self.assertEqual(self.api.calls, [])
        self.assertEqual(self.bot.sent[-1].file.name, "sticker.webp")

    async def test_direct_mode_collects_dm_and_skips_group_and_dedupes(self):
        self.b._set_sticker_pack_auto_override("direct")

        # DM sticker -> auto-collected and sent via fallback HTTP sendSticker
        await self._deliver_sticker("s_dm1", "wxid_bob", (10, 200, 30))
        self.assertEqual(len(self.api.sets), 1)
        pack_name = "wx_auto_1_by_my_bridge_bot"
        self.assertIn(pack_name, self.api.sets)
        self.assertEqual(len(self.api.sets[pack_name]["stickers"]), 1)
        self.assertTrue(any(m == "sendSticker" for m, _ in self.api.calls))

        # Same DM sticker again -> hits SQLite cache (no createNewStickerSet / addStickerToSet call).
        add_calls_before = sum(1 for m, _ in self.api.calls if m in ("createNewStickerSet", "addStickerToSet"))
        await self._deliver_sticker("s_dm2", "wxid_bob", (10, 200, 30))
        add_calls_after = sum(1 for m, _ in self.api.calls if m in ("createNewStickerSet", "addStickerToSet"))
        self.assertEqual(add_calls_after, add_calls_before)

        # Group sticker in `direct` mode -> skipped from auto-collect, sent as standalone sticker.
        await self._deliver_sticker("s_grp", "123@chatroom", (200, 50, 10), group=True)
        self.assertEqual(len(self.api.sets[pack_name]["stickers"]), 1)
        self.assertEqual(self.bot.sent[-1].file.name, "sticker.webp")

    async def test_all_mode_collects_group_and_falls_back_on_api_error(self):
        self.b._set_sticker_pack_auto_override("all")
        await self._deliver_sticker("s_all1", "123@chatroom", (100, 100, 250), group=True)
        pack_name = "wx_auto_1_by_my_bridge_bot"
        self.assertEqual(len(self.api.sets[pack_name]["stickers"]), 1)

        # If Bot API addStickerToSet fails, gracefully falls back to standalone sticker without failing delivery.
        self.api.fail_next_add = errors.FloodWaitError(request=None, capture=120)
        sent_before = len(self.bot.sent)
        await self._deliver_sticker("s_all2", "123@chatroom", (250, 200, 10), group=True)
        self.assertGreater(len(self.bot.sent), sent_before)
        self.assertEqual(self.bot.sent[-1].file.name, "sticker.webp")

    async def test_mtproto_native_document_send_and_doc_id_caching(self):
        from telethon import functions
        from tests.fakes import FakeBot

        self.b._set_sticker_pack_auto_override("all")
        fake_doc = SimpleNamespace(id=777001, access_hash=1, file_reference=b"ref")

        orig_call = FakeBot.__call__

        async def _mtproto_call(bot_self, req):
            if isinstance(req, functions.messages.GetStickerSetRequest):
                return SimpleNamespace(documents=[fake_doc])
            return await orig_call(bot_self, req)

        with mock.patch.object(FakeBot, "__call__", _mtproto_call):
            await self._deliver_sticker("s_mt1", "wxid_bob", (33, 66, 99))
        # Sent natively via Telethon send_file(chat_id, fake_doc), NOT HTTP sendSticker!
        self.assertIs(self.bot.sent[-1].file, fake_doc)
        self.assertFalse(any(m == "sendSticker" for m, _ in self.api.calls))
        # tg_doc_id persisted in SQLite for future dedupe & /delsticker lookups.
        self.assertEqual(len(self.b.store.find_sticker_items_by_doc_id(777001)), 1)

    async def test_topics_botapi_client_sends_sticker_by_file_id(self):
        from bridge.botapi import BotApiClient
        from bridge.config import Config, TelegramConfig, WeChatConfig
        from bridge.core import Bridge

        sent_payloads: list[tuple[str, dict]] = []

        def tg_handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            if method == "sendSticker":
                body = json.loads(request.content.decode("utf-8"))
                sent_payloads.append((method, body))
                return httpx.Response(200, json={
                    "ok": True,
                    "result": {
                        "message_id": 88,
                        "date": 1700000200,
                        "chat": {"id": body["chat_id"]},
                        "sticker": {"file_id": body["sticker"], "file_unique_id": "u_88", "set_name": "wx_auto_1_by_tbot"},
                    },
                })
            if method == "createForumTopic":
                return httpx.Response(200, json={"ok": True, "result": {"message_thread_id": 55, "name": "Bob"}})
            return httpx.Response(200, json={"ok": True, "result": True})

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            http = httpx.AsyncClient(transport=httpx.MockTransport(tg_handler))
            bot_api = BotApiClient("123:tok", http_client=http)
            cfg = Config(
                wechat=WeChatConfig(token="secret-token"),
                telegram=TelegramConfig(bot_token="123:tok"),
                bridge=BridgeConfig(data_dir=td, mode="topics", forum_chat=-100999, sticker_pack_auto="all"),
                path=Path(td) / "config.toml",
            )
            br = Bridge(cfg, bot_client=bot_api)
            br._create_interval_seconds = 0.0
            await br.wx.http.aclose()
            br.wx.http = httpx.AsyncClient(
                transport=httpx.MockTransport(self.daemon.handler),
                headers={"Authorization": "Bearer secret-token"},
            )
            br.wx._poll_initial_delay = 0.0
            br.wx._avatar_poll_interval = 0.0
            br.owner_id = 1
            br.bot_me = SimpleNamespace(id=2, username="tbot")
            br.forum_chat = -100999
            br.tg_ready.set()
            await br.wx.resolve_account()
            api = FakeStickerBotApi(max_per_set=120)
            br._sticker_pack_api_override = api
            try:
                self.daemon.add_thread("wxid_t", "TopicBob")
                self.daemon.add_message("st_t1", "wxid_t", None, type_=47)
                png = self._png(200, 200, (12, 34, 56))
                self.daemon.media["st_t1"] = [{
                    "id": "asset-st_t1", "kind": "sticker", "state": "available",
                    "variant": "original", "actualVariant": "original",
                    "contentType": "image/png", "byteLength": len(png),
                }]
                self.daemon.media_bytes["asset-st_t1"] = (png, "image/png")
                await br.handle_event({
                    "cursor": "st_t1",
                    "kind": "message.committed",
                    "data": {"messageId": "st_t1", "threadId": "wxid_t", "origin": "live", "direction": "incoming"},
                })
                self.assertEqual(len(sent_payloads), 1)
                self.assertEqual(sent_payloads[0][1]["sticker"], "fid_1")
                self.assertEqual(sent_payloads[0][1]["message_thread_id"], 55)
            finally:
                await br.close()
                await http.aclose()


class StickerPackCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from bridge.config import Config, TelegramConfig, WeChatConfig
        from bridge.core import Bridge
        from tests.fakes import FakeBot, FakeDaemon, FakeUser, _webp

        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.user = FakeUser()
        self.bot = FakeBot()
        self.cfg = Config(
            wechat=WeChatConfig(token="secret-token"),
            telegram=TelegramConfig(api_id=1, api_hash="h", bot_token="123:tok"),
            bridge=BridgeConfig(data_dir=self._td.name, sticker_pack_auto="off"),
            path=Path(self._td.name) / "config.toml",
        )
        self.b = Bridge(self.cfg, user_client=self.user, bot_client=self.bot)
        self.b._create_interval_seconds = 0.0
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.owner_id = 1
        self.b.bot_me = SimpleNamespace(id=2, username="my_bridge_bot")
        self.b.me = SimpleNamespace(id=1, username="me")
        self.b.bot_input = object()
        self.b.tg_ready.set()
        self.b.wx_ready = True
        self.b.wx.account = "acc1"
        self.api = FakeStickerBotApi(max_per_set=120)
        self.b._sticker_pack_api_override = self.api
        self._webp = _webp

        self.chat_id = -100111222
        self.b.store.link("wxid_bob", self.chat_id, "Bob")

    async def asyncTearDown(self):
        await self.b.close()
        self._td.cleanup()

    def _make_sticker_reply(
        self,
        payload: bytes,
        *,
        mime: str = "image/webp",
        alt: str = "😂",
        set_name: str | None = None,
        doc_id: int = 555,
    ):
        from telethon import types

        sset = types.InputStickerSetShortName(short_name=set_name) if set_name else types.InputStickerSetEmpty()
        doc = SimpleNamespace(
            id=doc_id,
            mime_type=mime,
            attributes=[types.DocumentAttributeSticker(alt=alt, stickerset=sset)],
        )

        class _ReplySticker:
            sticker = doc
            file = SimpleNamespace(mime_type=mime)

            async def download_media(self_inner, file=bytes):
                return payload

        return _ReplySticker()

    def _make_cmd_event(self, text: str, *, chat_id: int | None = None, is_private: bool = False, reply_msg=None):
        cid = self.b.owner_id if is_private else (chat_id or self.chat_id)
        replies: list[tuple[str, dict]] = []

        class _Msg:
            id = 301
            message = text
            action = None
            via_bot_id = None
            media = None
            reply_to = None
            grouped_id = None
            fwd_from = None
            entities = None
            date = 1700000000

            async def get_reply_message(self_inner):
                return reply_msg

        class _Event:
            sender_id = 1
            raw_text = text
            message = _Msg()

            def __init__(self_inner):
                self_inner.chat_id = cid
                self_inner.is_private = is_private
                self_inner.replies = replies

            async def reply(self_inner, body: str, **kw):
                replies.append((body, kw))
                return await self.bot.send_message(cid, body, **kw)

        return _Event()

    async def test_group_addsticker_delsticker_and_non_sticker_guard(self):
        # Calling /addsticker without replying to a sticker gives a hint and does NOT forward to WeChat.
        ev_no_reply = self._make_cmd_event("/addsticker")
        await self.b.on_tg_message(ev_no_reply)
        self.assertEqual(self.daemon.sends, [])
        self.assertIn("回复一条贴纸", self.bot.sent[-1].text)

        # Reply to a static WebP sticker with custom Chinese alias (no emoji -> inherits sticker's 😂).
        webp = self._webp()
        rep = self._make_sticker_reply(webp, alt="😂", doc_id=7001)
        ev_add = self._make_cmd_event("/addsticker 猫猫", reply_msg=rep)
        await self.b.on_tg_message(ev_add)
        self.assertEqual(self.daemon.sends, [])
        self.assertIn("已添加到贴纸包", self.bot.sent[-1].text)
        self.assertIn("😂", self.bot.sent[-1].text)
        packs = self.b.store.list_sticker_packs(kind="manual", alias="猫猫")
        self.assertEqual(len(packs), 1)
        sname = packs[0]["short_name"]

        # Duplicate /addsticker tells user it is already in the pack.
        ev_dup = self._make_cmd_event("/addsticker 猫猫", reply_msg=rep)
        await self.b.on_tg_message(ev_dup)
        self.assertIn("已经在", self.bot.sent[-1].text)

        # Reply to the sticker with /delsticker removes it from the managed pack.
        rep_in_pack = self._make_sticker_reply(webp, alt="😂", set_name=sname, doc_id=7001)
        ev_del = self._make_cmd_event("/delsticker", reply_msg=rep_in_pack)
        await self.b.on_tg_message(ev_del)
        self.assertIn("移除", self.bot.sent[-1].text)
        self.assertEqual(self.api.sets[sname]["stickers"], [])

        # Deleting again reports it is not in any managed pack.
        ev_del2 = self._make_cmd_event("/delsticker", reply_msg=rep_in_pack)
        await self.b.on_tg_message(ev_del2)
        self.assertIn("不在本机器人管理", self.bot.sent[-1].text)

    async def test_private_stickerpacks_subcommands_callbacks_and_auth_guard(self):
        # Add a sticker via private chat /addsticker with explicit emoji
        webp = self._webp()
        ev_priv_add = self._make_cmd_event(
            "/addsticker 🐱", is_private=True, reply_msg=self._make_sticker_reply(webp, alt="😊"),
        )
        await self.b.on_bot_command(ev_priv_add)
        self.assertIn("已添加到贴纸包", self.bot.sent[-1].text)
        self.assertIn("🐱", self.bot.sent[-1].text)

        # /stickerpacks opens management panel with inline buttons
        ev_panel = self._make_cmd_event("/stickerpacks", is_private=True)
        await self.b.on_bot_command(ev_panel)
        panel_msg = self.bot.sent[-1]
        self.assertIn("贴纸包管理", panel_msg.text)
        self.assertIsNotNone(panel_msg.kwargs.get("buttons"))

        # /stickerpacks auto direct -> updates runtime override
        await self.b.on_bot_command(self._make_cmd_event("/stickerpacks auto direct", is_private=True))
        self.assertEqual(self.b._effective_sticker_pack_auto(), "direct")

        # /status includes sticker pack summary line
        ev_status = self._make_cmd_event("/status", is_private=True)
        await self.b.on_bot_command(ev_status)
        self.assertIn("贴纸包自动归集：仅私聊", ev_status.replies[-1][0])

        # /stickerpacks default 猫猫 & rename
        await self.b.on_bot_command(self._make_cmd_event("/stickerpacks default 猫猫", is_private=True))
        self.assertEqual(self.b._default_manual_sticker_alias(), "猫猫")
        await self.b.on_bot_command(self._make_cmd_event("/stickerpacks rename default 我的收藏", is_private=True))
        self.assertIn("我的收藏", self.bot.sent[-1].text)

        # Callback: unauthorized sender is rejected!
        answers: list[tuple[str | None, bool]] = []
        edits: list[str] = []

        class _CbEvent:
            def __init__(self_inner, sender_id: int, data: bytes):
                self_inner.sender_id = sender_id
                self_inner.data = data

            async def answer(self_inner, msg=None, *, alert=False):
                answers.append((msg, alert))

            async def edit(self_inner, text, **kw):
                edits.append(text)

        await self.b.on_bot_callback(_CbEvent(999, b"sp:auto:all"))
        self.assertEqual(self.b._effective_sticker_pack_auto(), "direct")
        self.assertTrue(answers[-1][1])

        # Callback: owner toggles auto mode to `all`
        await self.b.on_bot_callback(_CbEvent(1, b"sp:auto:all"))
        self.assertEqual(self.b._effective_sticker_pack_auto(), "all")
        self.assertTrue(edits and "全部会话" in edits[-1])

        # /stickerpacks auto reset restores config.toml default ("off")
        await self.b.on_bot_command(self._make_cmd_event("/stickerpacks auto reset", is_private=True))
        self.assertEqual(self.b._effective_sticker_pack_auto(), "off")


class StickerPackReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from bridge.config import Config, TelegramConfig, WeChatConfig
        from bridge.core import Bridge
        from tests.fakes import FakeBot, FakeDaemon, FakeUser, _png, _webp

        self._td = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.daemon = FakeDaemon()
        self.user = FakeUser()
        self.bot = FakeBot()
        self.cfg = Config(
            wechat=WeChatConfig(token="secret-token"),
            telegram=TelegramConfig(api_id=1, api_hash="h", bot_token="123:tok"),
            bridge=BridgeConfig(data_dir=self._td.name, sticker_pack_auto="all"),
            path=Path(self._td.name) / "config.toml",
        )
        self.b = Bridge(self.cfg, user_client=self.user, bot_client=self.bot)
        self.b._create_interval_seconds = 0.0
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.owner_id = 1
        self.b.bot_me = SimpleNamespace(id=2, username="my_bridge_bot")
        self.b.me = SimpleNamespace(id=1, username="me")
        self.b.bot_input = object()
        self.b.tg_ready.set()
        await self.b.wx.resolve_account()
        self.api = FakeStickerBotApi(max_per_set=120)
        self.b._sticker_pack_api_override = self.api
        self._png = _png
        self._webp = _webp

    async def asyncTearDown(self):
        await self.b.close()
        self._td.cleanup()

    async def test_concurrent_mtproto_auto_collect_sends_exact_document_per_sticker(self):
        """Critical #1: concurrent unseen stickers in MTProto mode must never swap documents or corrupt tg_doc_id."""
        from telethon import functions
        from tests.fakes import FakeBot

        orig_call = FakeBot.__call__
        pack_name = "wx_auto_1_by_my_bridge_bot"

        async def _mtproto_call(bot_self, req):
            if isinstance(req, functions.messages.GetStickerSetRequest):
                # Mirror current Bot API pack contents as MTProto documents with deterministic ids.
                st_list = self.api.sets.get(pack_name, {}).get("stickers", [])
                docs = [
                    SimpleNamespace(id=10000 + int(st["file_id"].split("_")[-1]), access_hash=1, file_reference=b"r")
                    for st in st_list
                ]
                return SimpleNamespace(documents=docs)
            return await orig_call(bot_self, req)

        # Force Task A to yield right after add_sticker_to_pack_group so Task B appends before Task A sends.
        orig_add = self.b.add_sticker_to_pack_group

        async def _staggered_add(*args, **kwargs):
            res = await orig_add(*args, **kwargs)
            await asyncio.sleep(0.02)
            return res

        with (
            mock.patch.object(FakeBot, "__call__", _mtproto_call),
            mock.patch.object(self.b, "add_sticker_to_pack_group", side_effect=_staggered_add),
        ):
            r1, r2 = await asyncio.gather(
                self.b._maybe_send_wechat_sticker_via_pack(
                    -1001, "wxid_a", ("static", b"webp_A", {"w": 512, "h": 512}), reply_to=None, silent=False,
                ),
                self.b._maybe_send_wechat_sticker_via_pack(
                    -1002, "wxid_b", ("static", b"webp_B", {"w": 512, "h": 512}), reply_to=None, silent=False,
                ),
            )
        self.assertIsNotNone(r1)
        self.assertIsNotNone(r2)
        sent_by_chat = {m.chat: m.file.id for m in self.bot.sent}
        self.assertNotEqual(sent_by_chat[-1001], sent_by_chat[-1002])
        items = self.b.store.find_sticker_items_by_doc_id(sent_by_chat[-1001])
        self.assertEqual(len(items), 1)
        items2 = self.b.store.find_sticker_items_by_doc_id(sent_by_chat[-1002])
        self.assertEqual(len(items2), 1)

    async def test_delsticker_on_unmanaged_third_party_pack_does_not_delete_managed_copy(self):
        """Important #1: /delsticker on a sticker from someone_elses_pack must NOT delete same-hash managed sticker."""
        it, _ = await self.b.add_sticker_to_pack_group(
            kind="manual", alias="cats", payload=b"shared_webp", fmt="static", emoji="🐱",
        )
        res = await self.b.remove_sticker_from_managed_packs(
            set_name="someone_elses_pack",
            file_unique_id="third_party_uid",
            content_hash=it["content_hash"],
        )
        self.assertIsNone(res)
        self.assertEqual(len(self.api.sets[it["short_name"]]["stickers"]), 1)

    async def test_get_sticker_set_failure_after_create_does_not_orphan_pack(self):
        """Important #2: if getStickerSet fails right after createNewStickerSet, the pack row is still tracked."""
        orig_get = self.api.get_sticker_set
        fail_once = {"flag": True}

        async def _flaky_get(name: str, **kw):
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise errors.RPCError(request=None, message="timeout", code=504)
            return await orig_get(name, **kw)

        with mock.patch.object(self.api, "get_sticker_set", side_effect=_flaky_get):
            with self.assertRaises(errors.RPCError):
                await self.b.add_sticker_to_pack_group(
                    kind="auto", alias="__auto__", payload=b"first_webp", fmt="static", emoji="😊",
                )
        # Pack row must already be recorded so the next sticker adds to it instead of rotating/orphaning!
        pack = self.b.store.get_latest_sticker_pack("auto", "__auto__")
        self.assertIsNotNone(pack)
        assert pack is not None
        self.assertEqual(pack["short_name"], "wx_auto_1_by_my_bridge_bot")
        item2, _ = await self.b.add_sticker_to_pack_group(
            kind="auto", alias="__auto__", payload=b"second_webp", fmt="static", emoji="😊",
        )
        self.assertEqual(item2["short_name"], "wx_auto_1_by_my_bridge_bot")
        self.assertEqual(len(self.api.sets), 1)

    async def test_auto_collect_flood_wait_does_not_sleep_and_send_sticker_429_does_not_double_sleep(self):
        """Important #3: auto-collect aborts immediately even on small FloodWait (e.g. 10s) without sleeping."""
        from bridge.botapi import BotApiClient

        sleeps: list[float] = []

        async def _fake_sleep(sec: float):
            sleeps.append(sec)

        def tg_handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.rsplit("/", 1)[-1]
            if method == "createNewStickerSet":
                return httpx.Response(429, json={
                    "ok": False, "error_code": 429, "description": "Too Many Requests",
                    "parameters": {"retry_after": 10},
                })
            return httpx.Response(200, json={"ok": True, "result": True})

        http = httpx.AsyncClient(transport=httpx.MockTransport(tg_handler))
        bot_api = BotApiClient("123:tok", http_client=http, flood_sleep_threshold=60)
        self.b.bot = bot_api
        self.b._sticker_pack_api_override = None
        self.b._sticker_pack_api = None
        try:
            with mock.patch("bridge.botapi.asyncio.sleep", side_effect=_fake_sleep):
                sent = await self.b._maybe_send_wechat_sticker_via_pack(
                    -1001, "wxid_bob", ("static", b"webp_fw", {"w": 512, "h": 512}),
                    reply_to=None, silent=False,
                )
            self.assertIsNone(sent)
            self.assertEqual(sleeps, [])
        finally:
            await http.aclose()

    async def test_mtproto_lazy_doc_id_recovery_and_fallback_clears_mismatched_uid(self):
        """Important #4: item with tg_doc_id=0 lazily recovers doc_id on MTProto, and HTTP fallback clears uid."""
        from telethon import functions
        from tests.fakes import FakeBot

        it, _ = await self.b.add_sticker_to_pack_group(
            kind="auto", alias="__auto__", payload=b"lazy_webp", fmt="static", emoji="😊",
        )
        # Simulate migrated/fallback item with tg_doc_id == 0
        self.b.store.db.execute("UPDATE sticker_pack_items SET tg_doc_id=0")
        self.b._sticker_mtproto_docs.clear()

        # First call: MTProto GetStickerSetRequest fails -> HTTP fallback returns message with empty _media_uid
        sent_fb = await self.b._maybe_send_wechat_sticker_via_pack(
            -1001, "wxid_bob", ("static", b"lazy_webp", {"w": 512, "h": 512}), reply_to=None, silent=False,
        )
        self.assertIsNotNone(sent_fb)
        self.assertEqual(getattr(sent_fb, "_media_uid", ""), "")

        # Next call: MTProto GetStickerSetRequest succeeds -> lazily recovers tg_doc_id and sends native Document!
        fake_doc = SimpleNamespace(id=888123, access_hash=1, file_reference=b"r")
        orig_call = FakeBot.__call__

        async def _mtproto_call(bot_self, req):
            if isinstance(req, functions.messages.GetStickerSetRequest):
                return SimpleNamespace(documents=[fake_doc])
            return await orig_call(bot_self, req)

        with mock.patch.object(FakeBot, "__call__", _mtproto_call):
            sent_mt = await self.b._maybe_send_wechat_sticker_via_pack(
                -1001, "wxid_bob", ("static", b"lazy_webp", {"w": 512, "h": 512}), reply_to=None, silent=False,
            )
        self.assertIsNotNone(sent_mt)
        self.assertIs(self.bot.sent[-1].file, fake_doc)
        self.assertEqual(len(self.b.store.find_sticker_items_by_doc_id(888123)), 1)

    async def test_alias_normalization_and_panel_ttl_and_botapi_incoming_commands(self):
        """Important #5, #6 & #7: unified alias normalization, 60s panel TTL, and BotIncomingMessage end-to-end."""
        from bridge.botapi import BotApiClient, BotIncomingMessage
        from bridge.sticker_packs import DEFAULT_MANUAL_ALIAS, normalize_manual_alias

        self.assertEqual(normalize_manual_alias("默认"), DEFAULT_MANUAL_ALIAS)
        self.assertEqual(normalize_manual_alias("default"), DEFAULT_MANUAL_ALIAS)
        self.assertEqual(normalize_manual_alias("  Cats  "), "cats")
        with self.assertRaises(ValueError):
            normalize_manual_alias("__auto__")

        # Linked group /addsticker uses panel_notice_ttl (60s), not 5s cmd_notice_ttl
        self.b.store.link("wxid_bob", -100555, "Bob")
        delays: list[float | None] = []
        orig_cleanup = self.b._reply_and_cleanup_cmd

        async def _spy_cleanup(*args, **kwargs):
            delays.append(kwargs.get("delay"))
            return await orig_cleanup(*args, **kwargs)

        # End-to-end BotIncomingMessage /addsticker + /delsticker
        webp = self._webp()

        def tg_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/getFile"):
                return httpx.Response(200, json={"ok": True, "result": {"file_path": "stickers/s1.webp"}})
            if "/file/bot" in path:
                return httpx.Response(200, content=webp)
            return httpx.Response(200, json={
                "ok": True, "result": {"message_id": 901, "date": 1700000000, "chat": {"id": -100555}, "text": "ok"},
            })

        http = httpx.AsyncClient(transport=httpx.MockTransport(tg_handler))
        bot_api = BotApiClient("123:tok", http_client=http)
        self.b.bot = bot_api
        try:
            raw_add = {
                "message_id": 50,
                "date": 1700000001,
                "chat": {"id": -100555, "type": "supergroup"},
                "text": "/addsticker 默认",
                "reply_to_message": {
                    "message_id": 49,
                    "date": 1700000000,
                    "chat": {"id": -100555, "type": "supergroup"},
                    "sticker": {
                        "file_id": "fid_in_1",
                        "file_unique_id": "uid_in_1",
                        "emoji": "😆",
                        "is_video": False,
                        "is_animated": False,
                    },
                },
            }
            msg_add = BotIncomingMessage(bot_api, raw_add)
            with mock.patch.object(self.b, "_reply_and_cleanup_cmd", side_effect=_spy_cleanup):
                await self.b.cmd_add_sticker(-100555, 50, msg_add, "默认", is_private=False, thread_id="wxid_bob")
            self.assertEqual(delays[-1], self.b._panel_notice_ttl)
            # "默认" normalized to DEFAULT_MANUAL_ALIAS, NOT literal alias="默认"!
            self.assertEqual(len(self.b.store.list_sticker_packs(kind="manual", alias=DEFAULT_MANUAL_ALIAS)), 1)
            self.assertEqual(self.b.store.list_sticker_packs(kind="manual", alias="默认"), [])
        finally:
            await http.aclose()

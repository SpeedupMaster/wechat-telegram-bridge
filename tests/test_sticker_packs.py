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

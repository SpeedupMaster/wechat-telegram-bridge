"""Tests for WeChat -> Telegram Sticker Pack conversion, storage, API, and commands."""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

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

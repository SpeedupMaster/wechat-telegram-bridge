"""Telegram Sticker Pack management for WeChat stickers (auto-collection + manual commands)."""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import secrets
from collections import OrderedDict
from typing import Any

import httpx
from telethon import Button, errors, functions, types

from . import stickers
from .botapi import (
    _ALWAYS_RETRYABLE_HTTP_ERRORS,
    _RETRYABLE_HTTP_ERRORS,
    OFFICIAL_BOT_API_URL,
    BotApiClient,
    BotSentMessage,
    _encode_multipart_fields,
    _is_idempotent_bot_method,
    _make_http_client,
    _map_bot_api_error,
)
from .config import STICKER_PACK_AUTO_MODES
from .formatting import _esc
from .wechat import is_group_id

log = logging.getLogger("bridge.sticker_packs")

AUTO_ALIAS = "__auto__"
DEFAULT_MANUAL_ALIAS = "__default__"
STICKER_PACK_MAX_ITEMS = 120
AUTO_COLLECT_MAX_FLOOD_WAIT = 0
_MAX_OCCUPIED_RETRIES = 3
_DOC_CACHE_MAX = 64
_ALIAS_TOKEN_MAX = 256

_FMT_FILE_INFO: dict[str, tuple[str, str]] = {
    "static": ("sticker.webp", "image/webp"),
    "video": ("sticker.webm", "video/webm"),
    "animated": ("sticker.tgs", "application/x-tgsticker"),
}

_AUTO_MODE_LABELS: dict[str, str] = {
    "off": "关闭 (off)",
    "direct": "仅私聊 (direct)",
    "all": "全部会话 (all)",
}

_SKIN_TONE_RANGE = range(0x1F3FB, 0x1F400)
_REGIONAL_RANGE = range(0x1F1E6, 0x1F200)
_KEYCAP_BASES = frozenset("0123456789#*")


def _is_emoji_base_cp(cp: int) -> bool:
    """True for standalone Unicode emoji base codepoints (excludes plain ASCII letters/digits & CJK ideographs)."""
    return (
        0x1F300 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or 0x2B00 <= cp <= 0x2BFF
        or 0x1F000 <= cp <= 0x1F02F
        or 0x1F0A0 <= cp <= 0x1F0FF
        or cp in (
            0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139,
            0x2194, 0x2195, 0x2196, 0x2197, 0x2198, 0x2199,
            0x21A9, 0x21AA, 0x25AA, 0x25AB, 0x25B6, 0x25C0,
            0x25FB, 0x25FC, 0x25FD, 0x25FE, 0x2934, 0x2935,
            0x3030, 0x303D, 0x3297, 0x3299,
        )
    )


def split_emoji_clusters(text: str) -> list[str] | None:
    """Split a pure-emoji string into individual emoji clusters (≤ 20), or return None if non-emoji text is present."""
    s = (text or "").strip()
    if not s:
        return None
    clusters: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch.isspace():
            i += 1
            continue
        cp = ord(ch)
        # Keycap sequence: [0-9#*] + optional U+FE0F + U+20E3
        if ch in _KEYCAP_BASES:
            j = i + 1
            if j < n and ord(s[j]) == 0xFE0F:
                j += 1
            if j < n and ord(s[j]) == 0x20E3:
                clusters.append(s[i:j + 1])
                i = j + 1
                continue
            return None
        # Regional indicator flag pair (two regional indicators)
        if cp in _REGIONAL_RANGE:
            if i + 1 < n and ord(s[i + 1]) in _REGIONAL_RANGE:
                clusters.append(s[i:i + 2])
                i += 2
                continue
            return None
        if not _is_emoji_base_cp(cp):
            return None
        start = i
        i += 1
        while i < n:
            nxt = ord(s[i])
            if nxt in (0xFE0F, 0xFE0E) or nxt in _SKIN_TONE_RANGE or 0xE0020 <= nxt <= 0xE007F:
                i += 1
                continue
            if nxt == 0x200D and i + 1 < n:  # ZWJ sequence
                i += 1
                nxt_base = ord(s[i])
                if _is_emoji_base_cp(nxt_base) or nxt_base in _SKIN_TONE_RANGE or nxt_base in _REGIONAL_RANGE:
                    i += 1
                    continue
                return None
            break
        clusters.append(s[start:i])
    return clusters[:20] if clusters else None


def is_emoji_token(text: str) -> bool:
    return split_emoji_clusters(text) is not None


def extract_emoji_list(raw: str | None, fallback: str = "😊") -> list[str]:
    """Return a non-empty list of 1..20 emoji strings suitable for Telegram Bot API `emoji_list`."""
    if raw:
        clusters = split_emoji_clusters(raw)
        if clusters:
            return clusters
    fb = split_emoji_clusters(fallback)
    return fb if fb else ["😊"]


def normalize_manual_alias(raw: str | None) -> str:
    """Normalize a manual sticker pack alias; rejects reserved auto-collect aliases."""
    cleaned = " ".join((raw or "").strip().split())
    low = cleaned.lower()
    if not cleaned or low in ("default", "默认", "__default__"):
        return DEFAULT_MANUAL_ALIAS
    if low in ("auto", "自动", "__auto__"):
        raise ValueError("reserved_auto_alias")
    if all(ord(ch) < 128 for ch in cleaned):
        return low
    return cleaned


def parse_addsticker_args(raw: str) -> tuple[str | None, str | None]:
    """Parse `/addsticker [alias] [emoji]` into `(alias, emoji)`. Both parts are optional."""
    text = (raw or "").strip()
    if not text:
        return None, None
    parts = text.split()
    if len(parts) == 1:
        tok = parts[0]
        if is_emoji_token(tok):
            return None, tok
        return tok, None
    if is_emoji_token(parts[-1]):
        alias = " ".join(parts[:-1]).strip() or None
        return alias, parts[-1]
    return " ".join(parts).strip() or None, None


def _sanitize_bot_username(bot_username: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "", (bot_username or "").strip()).lower()
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    return cleaned or "bot"


def _clean_short_stem(stem: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", stem).lower()
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"wx_{cleaned}" if cleaned else "wx"
    return cleaned


def build_sticker_set_short_name(
    kind: str,
    alias: str,
    volume: int,
    bot_username: str,
    *,
    nonce: str = "",
) -> str:
    """Build a Telegram-valid sticker set `short_name` (<= 64 chars, ending with `_by_<bot_username>`)."""
    bot = _sanitize_bot_username(bot_username)
    suffix = f"_by_{bot}"
    vol = max(1, int(volume))
    nonce_part = re.sub(r"[^a-z0-9]", "", (nonce or "").lower())[:6]
    tail = f"_{nonce_part}" if nonce_part else ""
    max_stem = max(4, 64 - len(suffix) - len(tail))

    if kind == "auto" or alias == AUTO_ALIAS:
        stem = f"wx_auto_{vol}"
    elif alias == DEFAULT_MANUAL_ALIAS:
        stem = f"wx_fav_{vol}"
    else:
        raw_alias = (alias or "").strip()
        is_ascii = all(ord(ch) < 128 for ch in raw_alias)
        ascii_slug = re.sub(r"[^a-z0-9]+", "_", raw_alias.lower()).strip("_") if is_ascii else ""
        vol_tag = f"_{vol}" if vol > 1 else ""
        alias_hash = hashlib.sha256(raw_alias.encode("utf-8")).hexdigest()[:10]
        if ascii_slug:
            candidate = f"wx_p_{ascii_slug}{vol_tag}"
            if len(candidate) <= max_stem:
                stem = candidate
            else:
                keep = max(1, max_stem - len("wx_p_") - len(vol_tag) - 7)
                stem = f"wx_p_{ascii_slug[:keep].rstrip('_')}_{alias_hash[:6]}{vol_tag}"
        else:
            stem = f"wx_p_{alias_hash}{vol_tag}"

    stem = _clean_short_stem(stem)
    if len(stem) > max_stem:
        vol_tag = f"_{vol}" if vol > 1 else ""
        h6 = hashlib.sha256(f"{kind}:{alias}:{vol}".encode("utf-8")).hexdigest()[:6]
        keep = max(2, max_stem - len(vol_tag) - len(h6) - 1)
        stem = _clean_short_stem(f"{stem[:keep].rstrip('_')}_{h6}{vol_tag}")[:max_stem].rstrip("_")
    return f"{stem}{tail}{suffix}"


def build_sticker_set_title(
    kind: str,
    alias: str,
    volume: int,
    *,
    prefix: str = "微信表情",
    custom_base: str | None = None,
) -> str:
    """Build a Telegram-valid sticker set display title (1..64 chars)."""
    vol = max(1, int(volume))
    pfx = (prefix or "微信表情").strip() or "微信表情"
    if custom_base is not None:
        base = custom_base.strip() or pfx
        vol_suffix = f" #{vol}" if vol > 1 else ""
    elif kind == "auto" or alias == AUTO_ALIAS:
        base = pfx
        vol_suffix = f" #{vol}"
    elif alias == DEFAULT_MANUAL_ALIAS:
        base = f"{pfx}收藏"
        vol_suffix = f" #{vol}" if vol > 1 else ""
    else:
        base = (alias or "").strip() or f"{pfx}收藏"
        vol_suffix = f" #{vol}" if vol > 1 else ""
    max_base = max(1, 64 - len(vol_suffix))
    return f"{base[:max_base].rstrip()}{vol_suffix}"


def _format_pack_link(short_name: str, title: str) -> str:
    return f'<a href="https://t.me/addstickers/{_esc(short_name)}">{_esc(title)}</a>'


def _is_occupied_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "stickerset_name_occupied" in msg or "name is already occupied" in msg


def _is_too_much_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "stickers_too_much" in msg or "too many stickers" in msg


def _is_set_invalid_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "stickerset_invalid" in msg or "sticker set is invalid" in msg


def _is_sticker_id_invalid_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "sticker_id_invalid" in msg or "wrong file identifier" in msg or "invalid file id" in msg


def _is_invalid_emojis_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "invalid_emojis" in msg or "sticker_emoji_invalid" in msg or "emoji" in msg and "invalid" in msg


class StickerPackApi:
    """Telegram Bot API client for Sticker Set operations, compatible with both BotApiClient and MTProto modes."""

    def __init__(
        self,
        *,
        bot_client: Any = None,
        bot_token: str = "",
        api_url: str = OFFICIAL_BOT_API_URL,
        proxy: str = "",
        flood_sleep_threshold: int = 30,
        http_client: httpx.AsyncClient | None = None,
    ):
        self._bot_api: BotApiClient | None = bot_client if isinstance(bot_client, BotApiClient) else None
        self._token = (bot_token or "").strip()
        self._base_url = (api_url or OFFICIAL_BOT_API_URL).strip().rstrip("/")
        self._proxy = (proxy or "").strip()
        self._flood_cap = max(0, int(flood_sleep_threshold))
        self._api_prefix = f"{self._base_url}/bot{self._token}/"
        self._external_http = http_client is not None
        self._http: httpx.AsyncClient | None = http_client

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = _make_http_client(self._proxy, httpx.Timeout(60.0, connect=15.0))
        return self._http

    async def close(self) -> None:
        if self._http is not None and not self._external_http:
            http, self._http = self._http, None
            await http.aclose()

    async def _call(
        self,
        method: str,
        *,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        timeout: httpx.Timeout | float | None = None,
        max_flood_wait: int | None = None,
    ) -> Any:
        if self._bot_api is not None:
            return await self._bot_api._api(
                method,
                json_body=json_body,
                data=data,
                files=files,
                timeout=timeout,
                max_flood_wait=max_flood_wait,
            )
        if not self._token:
            raise RuntimeError("TG_BOT_TOKEN is required for StickerPackApi")
        http = self._ensure_http()
        url = self._api_prefix + method
        req_kw: dict[str, Any] = {}
        if timeout is not None:
            req_kw["timeout"] = timeout
        flood_cap = self._flood_cap if max_flood_wait is None else max(0, int(max_flood_wait))

        for attempt in range(3):
            try:
                if files is not None:
                    resp = await http.post(url, data=_encode_multipart_fields(data or {}), files=files, **req_kw)
                else:
                    clean_json = {k: v for k, v in (json_body or {}).items() if v is not None}
                    resp = await http.post(url, json=clean_json, **req_kw)
            except _RETRYABLE_HTTP_ERRORS as exc:
                can_retry = isinstance(exc, _ALWAYS_RETRYABLE_HTTP_ERRORS) or _is_idempotent_bot_method(method)
                if attempt < 2 and can_retry:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise

            try:
                payload = resp.json()
            except ValueError:
                raise errors.RPCError(
                    request=None, message=f"Invalid Bot API response ({resp.status_code})", code=resp.status_code,
                ) from None

            if isinstance(payload, dict) and payload.get("ok") is True:
                return payload.get("result")

            code = int(payload.get("error_code") or resp.status_code or 400) if isinstance(payload, dict) else resp.status_code
            desc = str(payload.get("description") or "") if isinstance(payload, dict) else ""
            params = payload.get("parameters") if isinstance(payload, dict) else None
            err = _map_bot_api_error(code, desc, params if isinstance(params, dict) else None)
            if isinstance(err, errors.FloodWaitError) and attempt < 2 and err.seconds <= flood_cap:
                log.warning("StickerPackApi rate-limited %s; sleeping %ds", method, err.seconds)
                await asyncio.sleep(max(1, err.seconds))
                continue
            raise err
        raise AssertionError("unreachable")

    async def get_sticker_set(self, name: str, *, max_flood_wait: int | None = None) -> dict[str, Any]:
        res = await self._call("getStickerSet", json_body={"name": name}, max_flood_wait=max_flood_wait)
        return res if isinstance(res, dict) else {}

    async def create_new_sticker_set(
        self,
        user_id: int,
        name: str,
        title: str,
        *,
        payload: bytes,
        filename: str,
        mime: str,
        fmt: str,
        emoji_list: list[str],
        max_flood_wait: int | None = None,
    ) -> bool:
        input_sticker = {
            "sticker": "attach://sticker_0",
            "format": fmt,
            "emoji_list": list(emoji_list),
        }
        res = await self._call(
            "createNewStickerSet",
            data={
                "user_id": int(user_id),
                "name": name,
                "title": title,
                "stickers": [input_sticker],
            },
            files={"sticker_0": (filename, payload, mime)},
            timeout=httpx.Timeout(120.0, connect=15.0),
            max_flood_wait=max_flood_wait,
        )
        return bool(res)

    async def add_sticker_to_set(
        self,
        user_id: int,
        name: str,
        *,
        payload: bytes,
        filename: str,
        mime: str,
        fmt: str,
        emoji_list: list[str],
        max_flood_wait: int | None = None,
    ) -> bool:
        input_sticker = {
            "sticker": "attach://sticker_0",
            "format": fmt,
            "emoji_list": list(emoji_list),
        }
        res = await self._call(
            "addStickerToSet",
            data={
                "user_id": int(user_id),
                "name": name,
                "sticker": input_sticker,
            },
            files={"sticker_0": (filename, payload, mime)},
            timeout=httpx.Timeout(120.0, connect=15.0),
            max_flood_wait=max_flood_wait,
        )
        return bool(res)

    async def delete_sticker_from_set(self, sticker_file_id: str, *, max_flood_wait: int | None = None) -> bool:
        res = await self._call(
            "deleteStickerFromSet",
            json_body={"sticker": sticker_file_id},
            max_flood_wait=max_flood_wait,
        )
        return bool(res)

    async def set_sticker_set_title(self, name: str, title: str, *, max_flood_wait: int | None = None) -> bool:
        res = await self._call(
            "setStickerSetTitle",
            json_body={"name": name, "title": title},
            max_flood_wait=max_flood_wait,
        )
        return bool(res)

    async def send_sticker_file_id(
        self,
        chat_id: int,
        file_id: str,
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        disable_notification: bool = False,
        max_flood_wait: int | None = None,
    ) -> BotSentMessage:
        body: dict[str, Any] = {
            "chat_id": int(chat_id),
            "sticker": file_id,
            "disable_notification": True if disable_notification else None,
            "message_thread_id": int(message_thread_id) if message_thread_id else None,
            "reply_parameters": (
                {"message_id": int(reply_to_message_id), "allow_sending_without_reply": True}
                if reply_to_message_id else None
            ),
        }
        res = await self._call("sendSticker", json_body=body, max_flood_wait=max_flood_wait)
        return BotSentMessage(res)


class StickerPacksMixin:
    """Mixin on Bridge managing WeChat -> Telegram Sticker Packs (auto-collect + manual commands)."""

    def _init_sticker_packs(self, *, api: Any = None) -> None:
        self._sticker_pack_lock = asyncio.Lock()
        self._sticker_pack_api_override = api
        self._sticker_pack_api: StickerPackApi | None = None
        self._sticker_mtproto_docs: OrderedDict[str, list[Any]] = OrderedDict()
        self._sp_alias_tokens: OrderedDict[str, str] = OrderedDict()

    def _get_sticker_pack_api(self) -> Any:
        if self._sticker_pack_api_override is not None:
            return self._sticker_pack_api_override
        if self._sticker_pack_api is None:
            tg = self.cfg.telegram
            self._sticker_pack_api = StickerPackApi(
                bot_client=self.bot,
                bot_token=tg.bot_token,
                api_url=tg.api_url,
                proxy=tg.proxy,
            )
        return self._sticker_pack_api

    async def _close_sticker_packs(self) -> None:
        api = self._sticker_pack_api
        self._sticker_pack_api = None
        if api is not None:
            await api.close()

    def _effective_sticker_pack_auto(self) -> str:
        override = (self.store.get("sticker_pack_auto_override") or "").strip().lower()
        if override in ("off", "direct", "all"):
            return override
        return self.cfg.bridge.sticker_pack_auto

    def _set_sticker_pack_auto_override(self, mode: str) -> str:
        low = (mode or "").strip().lower()
        if low in ("reset", "default"):
            self.store.set("sticker_pack_auto_override", "")
            return self.cfg.bridge.sticker_pack_auto
        norm = STICKER_PACK_AUTO_MODES.get(low)
        if norm is None:
            raise ValueError(f"invalid auto mode: {mode!r}")
        self.store.set("sticker_pack_auto_override", norm)
        return norm

    def _default_manual_sticker_alias(self) -> str:
        val = (self.store.get("sticker_pack_default_alias") or "").strip()
        return val or DEFAULT_MANUAL_ALIAS

    def _set_default_manual_sticker_alias(self, alias: str) -> str:
        norm = normalize_manual_alias(alias)
        self.store.set("sticker_pack_default_alias", norm)
        return norm

    def _sticker_pack_status_line(self) -> str:
        mode = self._effective_sticker_pack_auto()
        packs = self.store.list_sticker_packs()
        if mode == "off" and not packs:
            return ""
        total_items = self.store.count_sticker_pack_items()
        label = _AUTO_MODE_LABELS.get(mode, mode)
        return f"\n贴纸包自动归集：{label}（共 {len(packs)} 个包 · {total_items} 张）"

    def _alias_display_name(self, kind: str, alias: str) -> str:
        if kind == "auto" or alias == AUTO_ALIAS:
            return f"{self.cfg.bridge.sticker_pack_title_prefix}（自动归集）"
        if alias == DEFAULT_MANUAL_ALIAS:
            return f"{self.cfg.bridge.sticker_pack_title_prefix}收藏"
        return alias

    def _token_for_alias(self, alias: str) -> str:
        if alias == DEFAULT_MANUAL_ALIAS:
            return "default"
        for tok, existing in self._sp_alias_tokens.items():
            if existing == alias:
                self._sp_alias_tokens.move_to_end(tok)
                return tok
        tok = hashlib.sha256(alias.encode("utf-8")).hexdigest()[:10]
        self._sp_alias_tokens[tok] = alias
        self._sp_alias_tokens.move_to_end(tok)
        while len(self._sp_alias_tokens) > _ALIAS_TOKEN_MAX:
            self._sp_alias_tokens.popitem(last=False)
        return tok

    def _alias_for_token(self, token: str) -> str | None:
        if token == "default":
            return DEFAULT_MANUAL_ALIAS
        if alias := self._sp_alias_tokens.get(token):
            return alias
        for p in self.store.list_sticker_packs(kind="manual"):
            if hashlib.sha256(p["alias"].encode("utf-8")).hexdigest()[:10] == token:
                self._sp_alias_tokens[token] = p["alias"]
                return p["alias"]
        return None

    async def add_sticker_to_pack_group(
        self,
        *,
        kind: str,
        alias: str,
        payload: bytes,
        fmt: str,
        emoji: str | None = None,
        content_hash: str | None = None,
        max_flood_wait: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Add a sticker to a logical pack group (`kind`, `alias`), creating/rolling volumes as needed.

        Returns `(item_dict, already_existed)`.
        """
        owner_id = getattr(self, "owner_id", None)
        bot_username = getattr(getattr(self, "bot_me", None), "username", None)
        if not owner_id:
            raise RuntimeError("owner_id_unavailable")
        if not bot_username:
            raise RuntimeError("bot_username_unavailable")
        if fmt not in _FMT_FILE_INFO:
            raise ValueError(f"Unsupported sticker format: {fmt!r}")

        filename, mime = _FMT_FILE_INFO[fmt]
        emoji_list = extract_emoji_list(emoji, fallback=self.cfg.bridge.sticker_pack_emoji)
        primary_emoji = emoji_list[0]
        chash = content_hash or hashlib.sha256(f"{fmt}:".encode("ascii") + payload).hexdigest()
        api = self._get_sticker_pack_api()

        async with self._sticker_pack_lock:
            existing = self.store.find_sticker_item_in_group(kind, alias, chash)
            if existing is not None:
                return existing, True

            pack = self.store.get_latest_sticker_pack(kind, alias)
            created_new = False
            short_name = ""
            volume = 1
            title = ""

            if pack is not None and not pack["is_full"] and pack["count"] < STICKER_PACK_MAX_ITEMS:
                short_name = pack["short_name"]
                volume = pack["volume"]
                title = pack["title"]
                try:
                    await api.add_sticker_to_set(
                        owner_id,
                        short_name,
                        payload=payload,
                        filename=filename,
                        mime=mime,
                        fmt=fmt,
                        emoji_list=emoji_list,
                        max_flood_wait=max_flood_wait,
                    )
                    # Record monotonic count immediately so a subsequent getStickerSet failure never leaves count stale.
                    next_cnt = pack["count"] + 1
                    self.store.update_sticker_pack_count(
                        short_name, next_cnt, is_full=(next_cnt >= STICKER_PACK_MAX_ITEMS),
                    )
                except errors.RPCError as exc:
                    if _is_too_much_error(exc):
                        self.store.update_sticker_pack_count(short_name, STICKER_PACK_MAX_ITEMS, is_full=True)
                        volume = pack["volume"] + 1
                        created_new = True
                    elif _is_set_invalid_error(exc):
                        log.info("Sticker set %s vanished on Telegram; recreating", short_name)
                        self.store.delete_sticker_pack(short_name)
                        volume = pack["volume"]
                        created_new = True
                    else:
                        raise
            else:
                volume = (pack["volume"] + 1) if pack is not None else 1
                created_new = True

            if created_new:
                title = build_sticker_set_title(
                    kind, alias, volume, prefix=self.cfg.bridge.sticker_pack_title_prefix,
                )
                last_err: Exception | None = None
                for attempt in range(_MAX_OCCUPIED_RETRIES + 1):
                    nonce = "" if attempt == 0 else secrets.token_hex(2)
                    cand_name = build_sticker_set_short_name(
                        kind, alias, volume, bot_username, nonce=nonce,
                    )
                    try:
                        await api.create_new_sticker_set(
                            owner_id,
                            cand_name,
                            title,
                            payload=payload,
                            filename=filename,
                            mime=mime,
                            fmt=fmt,
                            emoji_list=emoji_list,
                            max_flood_wait=max_flood_wait,
                        )
                        short_name = cand_name
                        last_err = None
                        # Persist pack row right after creation so getStickerSet failure never orphans the set.
                        self.store.upsert_sticker_pack(
                            short_name=short_name,
                            kind=kind,
                            alias=alias,
                            volume=volume,
                            title=title,
                            count=1,
                            is_full=False,
                        )
                        break
                    except errors.RPCError as exc:
                        if _is_occupied_error(exc) and attempt < _MAX_OCCUPIED_RETRIES:
                            last_err = exc
                            continue
                        raise
                if last_err is not None or not short_name:
                    raise last_err or RuntimeError("failed to allocate sticker set short_name")

            sset = await api.get_sticker_set(short_name, max_flood_wait=max_flood_wait)
            stickers_list = sset.get("stickers") if isinstance(sset, dict) else None
            if not isinstance(stickers_list, list) or not stickers_list:
                raise RuntimeError(f"getStickerSet({short_name}) returned no stickers")
            added = stickers_list[-1]
            fid = str(added.get("file_id") or "")
            fuid = str(added.get("file_unique_id") or "")
            if not fid:
                raise RuntimeError(f"getStickerSet({short_name}) missing file_id")
            count = len(stickers_list)
            actual_title = str(sset.get("title") or title)

            # While still holding _sticker_pack_lock, resolve MTProto Document.id so concurrent adds cannot race.
            resolved_doc_id = 0
            self._sticker_mtproto_docs.pop(short_name, None)
            bot_client = getattr(self, "bot", None)
            if bot_client is not None and not isinstance(bot_client, BotApiClient) and callable(bot_client):
                try:
                    res = await bot_client(functions.messages.GetStickerSetRequest(
                        stickerset=types.InputStickerSetShortName(short_name=short_name),
                        hash=0,
                    ))
                    docs = list(getattr(res, "documents", None) or ())
                    if len(docs) == count and docs:
                        self._sticker_mtproto_docs[short_name] = docs
                        self._sticker_mtproto_docs.move_to_end(short_name)
                        while len(self._sticker_mtproto_docs) > _DOC_CACHE_MAX:
                            self._sticker_mtproto_docs.popitem(last=False)
                        resolved_doc_id = int(getattr(docs[-1], "id", 0) or 0)
                except Exception as exc:
                    log.debug("MTProto GetStickerSet(%s) inside lock failed: %s", short_name, exc)

            with self.store._tx():
                self.store.upsert_sticker_pack(
                    short_name=short_name,
                    kind=kind,
                    alias=alias,
                    volume=volume,
                    title=actual_title,
                    count=count,
                    is_full=(count >= STICKER_PACK_MAX_ITEMS),
                )
                self.store.put_sticker_pack_item(
                    short_name=short_name,
                    content_hash=chash,
                    file_id=fid,
                    file_unique_id=fuid,
                    tg_doc_id=resolved_doc_id,
                    sticker_format=fmt,
                    emoji=primary_emoji,
                )
            item = self.store.find_sticker_item_in_group(kind, alias, chash)
            assert item is not None
            return item, False

    async def remove_sticker_from_managed_packs(
        self,
        *,
        set_name: str | None = None,
        file_id: str | None = None,
        file_unique_id: str | None = None,
        tg_doc_id: int = 0,
        content_hash: str | None = None,
    ) -> dict[str, Any] | None:
        """Delete a sticker from its bot-managed pack. Returns updated pack dict, or None if not managed."""
        api = self._get_sticker_pack_api()
        async with self._sticker_pack_lock:
            target_pack: dict[str, Any] | None = None
            target_item: dict[str, Any] | None = None

            if set_name:
                target_pack = self.store.get_sticker_pack(set_name)
                if target_pack is None:
                    # Explicitly belongs to a third-party/unmanaged sticker pack; never delete from another pack.
                    return None

            candidates: list[dict[str, Any]] = []
            if file_unique_id:
                candidates.extend(self.store.find_sticker_items_by_unique_id(file_unique_id))
            if not candidates and tg_doc_id:
                candidates.extend(self.store.find_sticker_items_by_doc_id(tg_doc_id))
            if not candidates and content_hash:
                candidates.extend(self.store.find_sticker_items_by_hash(content_hash))

            if target_pack is not None:
                for cand in candidates:
                    if cand["short_name"] == target_pack["short_name"]:
                        target_item = cand
                        break
            elif candidates:
                for cand in candidates:
                    if (p := self.store.get_sticker_pack(cand["short_name"])) is not None:
                        target_pack = p
                        target_item = cand
                        break

            if target_pack is None:
                return None

            sname = target_pack["short_name"]
            del_fid = (target_item["file_id"] if target_item else "") or (file_id or "")
            uid_match = (target_item["file_unique_id"] if target_item else "") or (file_unique_id or "")

            async def _refresh_fid() -> str | None:
                sset = await api.get_sticker_set(sname)
                for st in sset.get("stickers") or ():
                    if uid_match and st.get("file_unique_id") == uid_match and st.get("file_id"):
                        return str(st["file_id"])
                return None

            if not del_fid and uid_match:
                del_fid = await _refresh_fid() or ""
            if not del_fid:
                return None

            try:
                await api.delete_sticker_from_set(del_fid)
            except errors.RPCError as exc:
                if _is_sticker_id_invalid_error(exc) and uid_match:
                    refreshed = await _refresh_fid()
                    if not refreshed:
                        return None
                    del_fid = refreshed
                    await api.delete_sticker_from_set(del_fid)
                elif _is_set_invalid_error(exc):
                    self.store.delete_sticker_pack(sname)
                    return None
                else:
                    raise

            # Sync authoritative count from Telegram after deletion.
            new_count = max(0, target_pack["count"] - 1)
            try:
                sset = await api.get_sticker_set(sname)
                if isinstance(sset.get("stickers"), list):
                    new_count = len(sset["stickers"])
            except Exception:
                pass

            with self.store._tx():
                if target_item is not None:
                    self.store.delete_sticker_pack_item(sname, content_hash=target_item["content_hash"])
                else:
                    self.store.delete_sticker_pack_item(sname, file_unique_id=uid_match or None, file_id=del_fid)
                self.store.update_sticker_pack_count(
                    sname, new_count, is_full=(new_count >= STICKER_PACK_MAX_ITEMS),
                )
            self._sticker_mtproto_docs.pop(sname, None)
            return self.store.get_sticker_pack(sname)

    async def rename_sticker_pack(self, target: str, new_title: str) -> list[dict[str, Any]]:
        """Rename a pack by exact `short_name` (single volume) or by logical `alias` (all volumes)."""
        key = (target or "").strip()
        clean_title = (new_title or "").strip()[:64]
        if not key or not clean_title:
            raise ValueError("target and new_title are required")
        api = self._get_sticker_pack_api()
        async with self._sticker_pack_lock:
            exact = self.store.get_sticker_pack(key)
            if exact is not None:
                packs = [exact]
                by_short_name = True
            else:
                low = key.lower()
                if low in ("auto", "自动", "__auto__"):
                    alias = AUTO_ALIAS
                else:
                    try:
                        alias = normalize_manual_alias(key)
                    except ValueError:
                        alias = AUTO_ALIAS
                packs = self.store.list_sticker_packs(alias=alias)
                by_short_name = False
            if not packs:
                return []
            updated: list[dict[str, Any]] = []
            for pack in packs:
                title = clean_title if by_short_name else build_sticker_set_title(
                    pack["kind"], pack["alias"], pack["volume"], custom_base=clean_title,
                )
                await api.set_sticker_set_title(pack["short_name"], title)
                self.store.update_sticker_pack_title(pack["short_name"], title)
                refreshed = self.store.get_sticker_pack(pack["short_name"])
                if refreshed is not None:
                    updated.append(refreshed)
            return updated

    async def sync_sticker_packs(self) -> tuple[int, int]:
        """Reconcile all local packs against Telegram `getStickerSet`. Returns `(synced_count, pruned_count)`."""
        api = self._get_sticker_pack_api()
        synced = 0
        pruned = 0
        async with self._sticker_pack_lock:
            for pack in self.store.list_sticker_packs():
                sname = pack["short_name"]
                try:
                    sset = await api.get_sticker_set(sname)
                except errors.RPCError as exc:
                    if _is_set_invalid_error(exc):
                        self.store.delete_sticker_pack(sname)
                        self._sticker_mtproto_docs.pop(sname, None)
                        pruned += 1
                        continue
                    raise
                stickers_list = sset.get("stickers") if isinstance(sset, dict) else []
                cnt = len(stickers_list) if isinstance(stickers_list, list) else pack["count"]
                title = str(sset.get("title") or pack["title"])
                with self.store._tx():
                    self.store.update_sticker_pack_count(sname, cnt, is_full=(cnt >= STICKER_PACK_MAX_ITEMS))
                    if title != pack["title"]:
                        self.store.update_sticker_pack_title(sname, title)
                synced += 1
        return synced, pruned

    # --- WeChat -> Telegram auto-collect send path -----------------------
    async def _send_mtproto_pack_sticker(
        self,
        chat_id: int,
        item: dict[str, Any],
        *,
        reply_to: int | None,
        silent: bool,
    ) -> Any | None:
        short_name = item["short_name"]
        doc_id = int(item.get("tg_doc_id") or 0)
        fuid = str(item.get("file_unique_id") or "")

        def _find_by_id(docs: list[Any], target_id: int) -> Any | None:
            if not target_id:
                return None
            for d in docs:
                if getattr(d, "id", 0) == target_id:
                    return d
            return None

        docs = self._sticker_mtproto_docs.get(short_name)
        doc = _find_by_id(docs, doc_id) if docs else None
        if doc is None:
            try:
                res = await self.bot(functions.messages.GetStickerSetRequest(
                    stickerset=types.InputStickerSetShortName(short_name=short_name),
                    hash=0,
                ))
                docs = list(getattr(res, "documents", None) or ())
                if docs:
                    self._sticker_mtproto_docs[short_name] = docs
                    self._sticker_mtproto_docs.move_to_end(short_name)
                    while len(self._sticker_mtproto_docs) > _DOC_CACHE_MAX:
                        self._sticker_mtproto_docs.popitem(last=False)
                doc = _find_by_id(docs, doc_id)
                if doc is None and not doc_id and fuid and docs:
                    # Lazy recovery for items persisted with tg_doc_id=0: match exact index via Bot API getStickerSet.
                    sset = await self._get_sticker_pack_api().get_sticker_set(
                        short_name, max_flood_wait=AUTO_COLLECT_MAX_FLOOD_WAIT,
                    )
                    bot_stickers = sset.get("stickers") if isinstance(sset, dict) else None
                    if isinstance(bot_stickers, list) and len(bot_stickers) == len(docs):
                        for idx, st in enumerate(bot_stickers):
                            if st.get("file_unique_id") == fuid:
                                doc = docs[idx]
                                break
            except Exception as exc:
                log.info("MTProto GetStickerSet(%s) failed (%s); will try Bot API fallback", short_name, exc)
                return None

        if doc is None:
            return None
        try:
            sent = await self.bot.send_file(chat_id, doc, reply_to=reply_to, silent=silent)
            actual_did = int(getattr(doc, "id", 0) or 0)
            if actual_did and actual_did != doc_id:
                self.store.update_sticker_pack_item_doc_id(short_name, item["content_hash"], actual_did)
            return sent
        except Exception as exc:
            self._sticker_mtproto_docs.pop(short_name, None)
            log.info("MTProto send_file(pack doc) failed (%s); will try Bot API fallback", exc)
            return None

    async def _maybe_send_wechat_sticker_via_pack(
        self,
        chat_id: int,
        thread_id: str,
        sticker: tuple[str, bytes, dict],
        *,
        reply_to: int | None,
        silent: bool,
    ) -> Any | None:
        """Auto-collect a converted WeChat sticker into the rolling auto pack and send it via pack reference.

        Returns the sent Telegram message on success, or None to fall back to standalone sticker sending.
        """
        mode = self._effective_sticker_pack_auto()
        if mode == "off":
            return None
        if mode == "direct" and is_group_id(thread_id):
            return None
        if not getattr(self, "owner_id", None) or not getattr(getattr(self, "bot_me", None), "username", None):
            return None

        sk_kind, sk_bytes, _ = sticker
        fmt = "static" if sk_kind == "static" else "video"
        try:
            item, _ = await self.add_sticker_to_pack_group(
                kind="auto",
                alias=AUTO_ALIAS,
                payload=sk_bytes,
                fmt=fmt,
                emoji=self.cfg.bridge.sticker_pack_emoji,
                max_flood_wait=AUTO_COLLECT_MAX_FLOOD_WAIT,
            )
        except Exception as exc:
            log.warning("Auto-collect WeChat sticker failed (%s); falling back to standalone sticker", exc)
            return None

        if isinstance(self.bot, BotApiClient):
            try:
                return await self.bot.send_sticker_by_file_id(
                    chat_id,
                    item["file_id"],
                    reply_to=reply_to,
                    silent=silent,
                    max_flood_wait=AUTO_COLLECT_MAX_FLOOD_WAIT,
                )
            except errors.FloodWaitError:
                raise
            except Exception as exc:
                log.warning("BotApi sendSticker(file_id) failed (%s); falling back to standalone sticker", exc)
                return None

        # Telethon MTProto path: prefer native Document so msgmap & native forward index keep doc:<id>.
        sent = await self._send_mtproto_pack_sticker(
            chat_id, item, reply_to=reply_to, silent=silent,
        )
        if sent is not None:
            return sent

        # Secondary fallback: Bot API HTTP sendSticker by file_id.
        try:
            top = self._topic_for(chat_id, thread_id) if hasattr(self, "_topic_for") else None
            thread_msg_id = top if top is not None else None
            reply_msg_id = reply_to if (reply_to is not None and reply_to != top) else None
            fb_sent = await self._get_sticker_pack_api().send_sticker_file_id(
                chat_id,
                item["file_id"],
                message_thread_id=thread_msg_id,
                reply_to_message_id=reply_msg_id,
                disable_notification=silent,
                max_flood_wait=AUTO_COLLECT_MAX_FLOOD_WAIT,
            )
            # Clear Bot API uid: in MTProto mode so bot-side tg_fwd_index does not store an unmatchable uid:.
            fb_sent._media_uid = ""
            return fb_sent
        except Exception as exc:
            log.warning("Fallback Bot API sendSticker(file_id) failed (%s); falling back to standalone sticker", exc)
            return None

    # --- Manual Telegram commands & inline panel -------------------------
    async def _extract_replied_sticker(self, msg: Any) -> dict[str, Any] | None:
        """Inspect `msg`'s replied-to message and return sticker info + downloaded bytes, or None if not a sticker."""
        reply_msg = None
        if hasattr(msg, "get_reply_message"):
            try:
                reply_msg = await msg.get_reply_message()
            except Exception as exc:
                log.debug("get_reply_message failed: %s", exc)
                reply_msg = None
        if reply_msg is None or not getattr(reply_msg, "sticker", False):
            return None

        # BotApiClient path
        if hasattr(reply_msg, "sticker_format") and getattr(reply_msg, "sticker_format", None):
            raw_bytes = await reply_msg.download_media(bytes)
            if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
                return None
            return {
                "payload": bytes(raw_bytes),
                "fmt": str(reply_msg.sticker_format),
                "emoji": getattr(reply_msg, "sticker_emoji", None) or None,
                "set_name": getattr(reply_msg, "sticker_set_name", None) or None,
                "file_id": getattr(reply_msg, "sticker_file_id", None) or None,
                "file_unique_id": getattr(reply_msg, "sticker_unique_id", None) or None,
                "tg_doc_id": 0,
            }

        # Telethon MTProto path
        doc = getattr(reply_msg, "sticker", None)
        if isinstance(doc, bool):
            doc = getattr(getattr(reply_msg, "media", None), "document", None)
        mime = str(getattr(doc, "mime_type", None) or getattr(getattr(reply_msg, "file", None), "mime_type", None) or "").lower()
        if mime == "application/x-tgsticker":
            fmt = "animated"
        elif mime == "video/webm":
            fmt = "video"
        else:
            fmt = "static"
        emoji: str | None = None
        set_name: str | None = None
        for attr in getattr(doc, "attributes", None) or ():
            if isinstance(attr, types.DocumentAttributeSticker):
                if getattr(attr, "alt", None):
                    emoji = str(attr.alt)
                sset = getattr(attr, "stickerset", None)
                if isinstance(sset, types.InputStickerSetShortName) and getattr(sset, "short_name", None):
                    set_name = str(sset.short_name)
                break
        tg_doc_id = int(getattr(doc, "id", 0) or 0)
        raw_bytes = await reply_msg.download_media(bytes)
        if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
            return None
        return {
            "payload": bytes(raw_bytes),
            "fmt": fmt,
            "emoji": emoji,
            "set_name": set_name,
            "file_id": None,
            "file_unique_id": None,
            "tg_doc_id": tg_doc_id,
        }

    def _normalize_manual_sticker_payload(self, payload: bytes, fmt: str) -> tuple[bytes, str]:
        """Ensure static stickers conform to Telegram's 512px <= 512 KB WebP requirement."""
        if fmt != "static":
            return payload, fmt
        stickers._ensure_pil()
        try:
            with stickers.Image.open(io.BytesIO(payload)) as im:
                w, h = im.size
                is_valid_webp = (
                    im.format == "WEBP"
                    and max(w, h) == stickers.TG_STICKER_SIZE
                    and min(w, h) <= stickers.TG_STICKER_SIZE
                    and len(payload) <= stickers.TG_STATIC_STICKER_MAX_BYTES
                )
                if is_valid_webp:
                    return payload, "static"
                im.load()
                normalized, _, _ = stickers.wechat_image_to_tg_webp(im)
                return normalized, "static"
        except Exception:
            return payload, "static"

    async def _send_sticker_cmd_reply(
        self,
        chat_id: int,
        reply_to: int | None,
        text: str,
        *,
        is_private: bool = False,
        thread_id: str | None = None,
        cmd_msg_id: int | None = None,
        buttons: Any = None,
        label: str = "stickerpack reply",
    ) -> None:
        if not is_private and thread_id and cmd_msg_id and buttons is None and hasattr(self, "_reply_and_cleanup_cmd"):
            await self._reply_and_cleanup_cmd(
                chat_id, thread_id, cmd_msg_id, text, parse_mode="html",
                delay=getattr(self, "_panel_notice_ttl", 60.0), label=label,
            )
            return
        await self.bot.send_message(
            chat_id, text, parse_mode="html", reply_to=reply_to, buttons=buttons, link_preview=False,
        )

    async def cmd_add_sticker(
        self,
        chat_id: int,
        reply_to: int | None,
        msg: Any,
        arg: str,
        *,
        is_private: bool = False,
        thread_id: str | None = None,
    ) -> None:
        if not getattr(self, "owner_id", None):
            await self._send_sticker_cmd_reply(
                chat_id, reply_to, "请先私聊机器人发送 <code>/start</code> 完成初始化。",
                is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
            )
            return

        info = await self._extract_replied_sticker(msg)
        if info is None:
            await self._send_sticker_cmd_reply(
                chat_id, reply_to,
                "请<b>回复一条贴纸消息</b>再发送 <code>/addsticker [包名] [emoji]</code>。",
                is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
            )
            return

        alias_arg, emoji_arg = parse_addsticker_args(arg)
        if alias_arg is not None:
            try:
                alias = normalize_manual_alias(alias_arg)
            except ValueError:
                await self._send_sticker_cmd_reply(
                    chat_id, reply_to,
                    "⚠️ <code>auto / 自动</code> 为自动归集保留名称，请换一个自定义包名（或留空使用默认收藏包）。",
                    is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
                )
                return
        else:
            alias = self._default_manual_sticker_alias()
        emoji = emoji_arg or info["emoji"] or self.cfg.bridge.sticker_pack_emoji
        payload, fmt = await stickers.run_in_media_executor(
            self._normalize_manual_sticker_payload, info["payload"], info["fmt"],
        )

        if fmt == "video" and len(payload) > stickers.TG_VIDEO_STICKER_MAX_BYTES:
            await self._send_sticker_cmd_reply(
                chat_id, reply_to,
                f"⚠️ 该视频贴纸大小 {len(payload) // 1024} KB 超过 Telegram 256 KB 上限，无法加入贴纸包。",
                is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
            )
            return

        try:
            item, already_existed = await self.add_sticker_to_pack_group(
                kind="manual",
                alias=alias,
                payload=payload,
                fmt=fmt,
                emoji=emoji,
            )
        except errors.RPCError as exc:
            if _is_invalid_emojis_error(exc):
                text = f"⚠️ Emoji <code>{_esc(emoji)}</code> 无效，请换一个标准 Unicode Emoji（或留空使用默认 Emoji）。"
            else:
                text = f"⚠️ 添加到贴纸包失败：<code>{_esc(str(exc))}</code>"
            await self._send_sticker_cmd_reply(
                chat_id, reply_to, text,
                is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
            )
            return
        except Exception as exc:
            await self._send_sticker_cmd_reply(
                chat_id, reply_to, f"⚠️ 添加到贴纸包失败：<code>{_esc(str(exc))}</code>",
                is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
            )
            return

        pack = self.store.get_sticker_pack(item["short_name"])
        title = pack["title"] if pack else item["short_name"]
        count = pack["count"] if pack else 1
        link = _format_pack_link(item["short_name"], title)
        if already_existed:
            text = f"ℹ️ 这张贴纸已经在 {link} 里了（{count}/{STICKER_PACK_MAX_ITEMS}）。"
        else:
            text = f"✅ 已添加到贴纸包 {link}（{count}/{STICKER_PACK_MAX_ITEMS} · {_esc(item['emoji'])}）"
        await self._send_sticker_cmd_reply(
            chat_id, reply_to, text,
            is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
            label="/addsticker reply",
        )

    async def cmd_del_sticker(
        self,
        chat_id: int,
        reply_to: int | None,
        msg: Any,
        *,
        is_private: bool = False,
        thread_id: str | None = None,
    ) -> None:
        info = await self._extract_replied_sticker(msg)
        if info is None:
            await self._send_sticker_cmd_reply(
                chat_id, reply_to,
                "请<b>回复一条贴纸消息</b>再发送 <code>/delsticker</code>。",
                is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
            )
            return

        payload, fmt = await stickers.run_in_media_executor(
            self._normalize_manual_sticker_payload, info["payload"], info["fmt"],
        )
        chash = hashlib.sha256(f"{fmt}:".encode("ascii") + payload).hexdigest()
        raw_hash = hashlib.sha256(f"{info['fmt']}:".encode("ascii") + info["payload"]).hexdigest()

        try:
            updated = await self.remove_sticker_from_managed_packs(
                set_name=info["set_name"],
                file_id=info["file_id"],
                file_unique_id=info["file_unique_id"],
                tg_doc_id=info["tg_doc_id"],
                content_hash=chash,
            )
            if updated is None and raw_hash != chash:
                updated = await self.remove_sticker_from_managed_packs(
                    set_name=info["set_name"],
                    file_id=info["file_id"],
                    file_unique_id=info["file_unique_id"],
                    tg_doc_id=info["tg_doc_id"],
                    content_hash=raw_hash,
                )
        except Exception as exc:
            await self._send_sticker_cmd_reply(
                chat_id, reply_to, f"⚠️ 删除贴纸失败：<code>{_esc(str(exc))}</code>",
                is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
            )
            return

        if updated is None:
            await self._send_sticker_cmd_reply(
                chat_id, reply_to, "这张贴纸不在本机器人管理的贴纸包中。",
                is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
            )
            return

        link = _format_pack_link(updated["short_name"], updated["title"])
        await self._send_sticker_cmd_reply(
            chat_id, reply_to,
            f"🗑 已从贴纸包 {link} 移除（剩余 {updated['count']}/{STICKER_PACK_MAX_ITEMS}）。",
            is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
            label="/delsticker reply",
        )

    def _render_sticker_packs_panel(self) -> tuple[str, list[list[Any]]]:
        mode = self._effective_sticker_pack_auto()
        mode_label = _AUTO_MODE_LABELS.get(mode, mode)
        default_alias = self._default_manual_sticker_alias()
        default_display = self._alias_display_name("manual", default_alias)
        packs = self.store.list_sticker_packs()

        lines = [
            "🎨 <b>Telegram 贴纸包管理</b>",
            f"自动归集：<b>{_esc(mode_label)}</b>",
            f"默认收藏包：<b>{_esc(default_display)}</b>（回复贴纸发 <code>/addsticker [包名] [emoji]</code>）",
        ]
        auto_packs = [p for p in packs if p["kind"] == "auto"]
        manual_packs = [p for p in packs if p["kind"] == "manual"]

        if auto_packs:
            lines.append("\n<b>自动归集卷包</b>")
            for p in auto_packs:
                full_tag = " · 已满" if p["is_full"] else ""
                lines.append(
                    f"• {_format_pack_link(p['short_name'], p['title'])} "
                    f"({p['count']}/{STICKER_PACK_MAX_ITEMS}{full_tag})"
                )

        if manual_packs:
            lines.append("\n<b>手动收藏包</b>")
            for p in manual_packs:
                is_def = p["alias"] == default_alias
                def_tag = " ⭐默认" if is_def else ""
                full_tag = " · 已满" if p["is_full"] else ""
                alias_note = "" if p["alias"] == DEFAULT_MANUAL_ALIAS else f" <code>{_esc(p['alias'])}</code>"
                lines.append(
                    f"• {_format_pack_link(p['short_name'], p['title'])}{alias_note} "
                    f"({p['count']}/{STICKER_PACK_MAX_ITEMS}{full_tag}){def_tag}"
                )

        if not packs:
            lines.append("\n<i>暂无已创建的贴纸包。开启自动归集或回复任意贴纸发 <code>/addsticker</code> 即可自动创建。</i>")

        lines.append(
            "\n<i>命令：<code>/stickerpacks auto off|direct|all|reset</code> · "
            "<code>/stickerpacks default 包名</code> · "
            "<code>/stickerpacks rename 包名 新标题</code> · "
            "<code>/stickerpacks sync</code></i>"
        )

        # Inline buttons: auto-collect switcher row
        auto_row = [
            Button.inline(
                f"{'✓ ' if mode == m else ''}{lbl}",
                f"sp:auto:{m}".encode("utf-8"),
            )
            for m, lbl in (("off", "关闭"), ("direct", "仅私聊"), ("all", "全部"))
        ]
        rows: list[list[Any]] = [auto_row]

        # Quick switcher for manual aliases (up to 6)
        manual_aliases: list[str] = []
        seen_aliases: set[str] = set()
        for a in (DEFAULT_MANUAL_ALIAS, *(p["alias"] for p in manual_packs)):
            if a not in seen_aliases:
                seen_aliases.add(a)
                manual_aliases.append(a)
        if len(manual_aliases) > 1:
            alias_btns = [
                Button.inline(
                    f"{'⭐ ' if a == default_alias else ''}{self._alias_display_name('manual', a)[:16]}",
                    f"sp:def:{self._token_for_alias(a)}".encode("utf-8"),
                )
                for a in manual_aliases[:6]
            ]
            for i in range(0, len(alias_btns), 2):
                rows.append(alias_btns[i:i + 2])

        rows.append([Button.inline("🔄 刷新", b"sp:refresh")])
        return "\n".join(lines), rows

    async def cmd_sticker_packs(
        self,
        chat_id: int,
        reply_to: int | None,
        arg: str,
        *,
        is_private: bool = False,
        thread_id: str | None = None,
        cmd_msg_id: int | None = None,
    ) -> None:
        raw = (arg or "").strip()
        if not raw:
            text, buttons = self._render_sticker_packs_panel()
            await self.bot.send_message(
                chat_id, text, parse_mode="html", reply_to=reply_to, buttons=buttons, link_preview=False,
            )
            return

        sub, _, rest = raw.partition(" ")
        sub_l = sub.lower()
        rest = rest.strip()

        if sub_l == "auto":
            if not rest:
                mode = self._effective_sticker_pack_auto()
                await self._send_sticker_cmd_reply(
                    chat_id, reply_to,
                    f"当前自动归集模式：<b>{_esc(_AUTO_MODE_LABELS.get(mode, mode))}</b>\n"
                    "用法：<code>/stickerpacks auto off|direct|all|reset</code>",
                    is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
                )
                return
            try:
                new_mode = self._set_sticker_pack_auto_override(rest)
            except ValueError:
                await self._send_sticker_cmd_reply(
                    chat_id, reply_to,
                    "⚠️ 无效模式，可选值：<code>off</code>、<code>direct</code>、<code>all</code> 或 <code>reset</code>。",
                    is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
                )
                return
            note = "（已恢复跟随 config.toml）" if rest.lower() in ("reset", "default") else ""
            await self._send_sticker_cmd_reply(
                chat_id, reply_to,
                f"✅ 贴纸包自动归集已切换为：<b>{_esc(_AUTO_MODE_LABELS.get(new_mode, new_mode))}</b>{note}",
                is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
            )
            return

        if sub_l in ("default", "use"):
            if not rest:
                cur = self._alias_display_name("manual", self._default_manual_sticker_alias())
                await self._send_sticker_cmd_reply(
                    chat_id, reply_to,
                    f"当前默认手动收藏包：<b>{_esc(cur)}</b>\n用法：<code>/stickerpacks default 包名</code>（传 <code>default</code> 恢复默认包）",
                    is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
                )
                return
            try:
                alias = self._set_default_manual_sticker_alias(rest)
            except ValueError:
                await self._send_sticker_cmd_reply(
                    chat_id, reply_to,
                    "⚠️ <code>auto / 自动</code> 为自动归集保留名称，不能设为默认手动收藏包。",
                    is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
                )
                return
            disp = self._alias_display_name("manual", alias)
            await self._send_sticker_cmd_reply(
                chat_id, reply_to,
                f"✅ 默认手动收藏包已设为：<b>{_esc(disp)}</b>",
                is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
            )
            return

        if sub_l == "rename":
            parts = rest.split(None, 1)
            if len(parts) < 2 or not parts[1].strip():
                await self._send_sticker_cmd_reply(
                    chat_id, reply_to,
                    "用法：<code>/stickerpacks rename &lt;包名或short_name&gt; &lt;新标题&gt;</code>",
                    is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
                )
                return
            try:
                updated = await self.rename_sticker_pack(parts[0], parts[1].strip())
            except Exception as exc:
                await self._send_sticker_cmd_reply(
                    chat_id, reply_to, f"⚠️ 修改标题失败：<code>{_esc(str(exc))}</code>",
                    is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
                )
                return
            if not updated:
                await self._send_sticker_cmd_reply(
                    chat_id, reply_to, f"找不到名为 <code>{_esc(parts[0])}</code> 的受管贴纸包。",
                    is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
                )
                return
            links = "、".join(_format_pack_link(p["short_name"], p["title"]) for p in updated)
            await self._send_sticker_cmd_reply(
                chat_id, reply_to, f"✅ 已更新贴纸包标题：{links}",
                is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
            )
            return

        if sub_l == "sync":
            try:
                synced, pruned = await self.sync_sticker_packs()
            except Exception as exc:
                await self._send_sticker_cmd_reply(
                    chat_id, reply_to, f"⚠️ 同步贴纸包失败：<code>{_esc(str(exc))}</code>",
                    is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
                )
                return
            extra = f"，清理已删除的无效包 {pruned} 个" if pruned else ""
            await self._send_sticker_cmd_reply(
                chat_id, reply_to, f"✅ 已同步 {synced} 个贴纸包状态{extra}。",
                is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
            )
            return

        await self._send_sticker_cmd_reply(
            chat_id, reply_to,
            "未知子命令。可用：<code>/stickerpacks</code>、<code>/stickerpacks auto off|direct|all|reset</code>、"
            "<code>/stickerpacks default 包名</code>、<code>/stickerpacks rename 包名 新标题</code>、<code>/stickerpacks sync</code>。",
            is_private=is_private, thread_id=thread_id, cmd_msg_id=cmd_msg_id,
        )

    async def _handle_sticker_pack_callback(self, event: Any, data: str) -> None:
        if getattr(event, "sender_id", None) != getattr(self, "owner_id", None):
            await event.answer("无权操作", alert=True)
            return
        if data == "sp:refresh":
            text, buttons = self._render_sticker_packs_panel()
            try:
                await event.edit(text, parse_mode="html", buttons=buttons, link_preview=False)
            except errors.MessageNotModifiedError:
                pass
            await event.answer("已刷新")
            return

        if data.startswith("sp:auto:"):
            target_mode = data[len("sp:auto:"):]
            try:
                new_mode = self._set_sticker_pack_auto_override(target_mode)
            except ValueError:
                await event.answer("无效模式", alert=True)
                return
            text, buttons = self._render_sticker_packs_panel()
            try:
                await event.edit(text, parse_mode="html", buttons=buttons, link_preview=False)
            except errors.MessageNotModifiedError:
                pass
            await event.answer(f"已切换：{_AUTO_MODE_LABELS.get(new_mode, new_mode)}")
            return

        if data.startswith("sp:def:"):
            tok = data[len("sp:def:"):]
            alias = self._alias_for_token(tok)
            if alias is None:
                await event.answer("该贴纸包已失效，请刷新面板", alert=True)
                return
            self._set_default_manual_sticker_alias(alias)
            text, buttons = self._render_sticker_packs_panel()
            try:
                await event.edit(text, parse_mode="html", buttons=buttons, link_preview=False)
            except errors.MessageNotModifiedError:
                pass
            await event.answer(f"默认包：{self._alias_display_name('manual', alias)}")
            return

        await event.answer()

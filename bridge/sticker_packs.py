"""Telegram Sticker Pack conversion for WeChat stickers (config auto-collect + /addsticker)."""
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
from .emojis import split_emoji_clusters
from .formatting import _esc
from .wechat import is_group_id

log = logging.getLogger("bridge.sticker_packs")

AUTO_ALIAS = "__auto__"
DEFAULT_MANUAL_ALIAS = "__default__"
STICKER_PACK_MAX_ITEMS = 120
AUTO_COLLECT_MAX_FLOOD_WAIT = 0
_MAX_OCCUPIED_RETRIES = 3
_DOC_CACHE_MAX = 64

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
) -> str:
    """Build a Telegram-valid sticker set display title (1..64 chars)."""
    vol = max(1, int(volume))
    pfx = (prefix or "微信表情").strip() or "微信表情"
    if kind == "auto" or alias == AUTO_ALIAS:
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


def _pack_url(short_name: str) -> str:
    return f"https://t.me/addstickers/{short_name}"


def _is_occupied_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "stickerset_name_occupied" in msg or "name is already occupied" in msg


def _is_too_much_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "stickers_too_much" in msg or "too many stickers" in msg


def _is_set_invalid_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "stickerset_invalid" in msg or "sticker set is invalid" in msg


def _is_invalid_emojis_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "invalid_emojis" in msg or "sticker_emoji_invalid" in msg or ("emoji" in msg and "invalid" in msg)


class StickerPackApi:
    """Telegram Bot API client for Sticker Set creation/addition, compatible with both BotApiClient and MTProto modes."""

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
    """Mixin on Bridge managing WeChat -> Telegram Sticker Packs (config auto-collect + /addsticker)."""

    def _init_sticker_packs(self, *, api: Any = None) -> None:
        self._sticker_pack_lock = asyncio.Lock()
        self._sticker_pack_api_override = api
        self._sticker_pack_api: StickerPackApi | None = None
        self._sticker_mtproto_docs: OrderedDict[str, list[Any]] = OrderedDict()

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
        return self.cfg.bridge.sticker_pack_auto

    def _sticker_pack_status_line(self) -> str:
        mode = self._effective_sticker_pack_auto()
        packs = self.store.list_sticker_packs()
        if mode == "off" and not packs:
            return ""
        total_items = self.store.count_sticker_pack_items()
        label = _AUTO_MODE_LABELS.get(mode, mode)
        return f"\n贴纸包自动归集：{label}（共 {len(packs)} 个包 · {total_items} 张）"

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

        sent = await self._send_mtproto_pack_sticker(
            chat_id, item, reply_to=reply_to, silent=silent,
        )
        if sent is not None:
            return sent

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
            fb_sent._media_uid = ""
            return fb_sent
        except Exception as exc:
            log.warning("Fallback Bot API sendSticker(file_id) failed (%s); falling back to standalone sticker", exc)
            return None

    # --- Manual /addsticker command --------------------------------------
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

        if hasattr(reply_msg, "sticker_format") and getattr(reply_msg, "sticker_format", None):
            raw_bytes = await reply_msg.download_media(bytes)
            if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
                return None
            return {
                "payload": bytes(raw_bytes),
                "fmt": str(reply_msg.sticker_format),
                "emoji": getattr(reply_msg, "sticker_emoji", None) or None,
            }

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
        for attr in getattr(doc, "attributes", None) or ():
            if isinstance(attr, types.DocumentAttributeSticker):
                if getattr(attr, "alt", None):
                    emoji = str(attr.alt)
                break
        raw_bytes = await reply_msg.download_media(bytes)
        if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
            return None
        return {
            "payload": bytes(raw_bytes),
            "fmt": fmt,
            "emoji": emoji,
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
        if not is_private and thread_id and cmd_msg_id and hasattr(self, "_reply_and_cleanup_cmd"):
            await self._reply_and_cleanup_cmd(
                chat_id, thread_id, cmd_msg_id, text, parse_mode="html",
                buttons=buttons, link_preview=False,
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
            alias = DEFAULT_MANUAL_ALIAS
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
        buttons = [[Button.url("🎨 查看贴纸包", _pack_url(item["short_name"]))]]
        if already_existed:
            text = f"ℹ️ 已存在于贴纸包「<b>{_esc(title)}</b>」（{count}/{STICKER_PACK_MAX_ITEMS} · {_esc(item['emoji'])}）"
        else:
            text = f"✅ 已添加到贴纸包「<b>{_esc(title)}</b>」（{count}/{STICKER_PACK_MAX_ITEMS} · {_esc(item['emoji'])}）"
        await self._send_sticker_cmd_reply(
            chat_id, reply_to, text,
            is_private=is_private, thread_id=thread_id, cmd_msg_id=getattr(msg, "id", None),
            buttons=buttons, label="/addsticker reply",
        )

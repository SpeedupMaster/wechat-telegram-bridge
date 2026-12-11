"""WeChat Favorites Mini App viewer, search, detail enrichment, and tag/deletion RPC."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from aiohttp import web

from ..emojis import replace_wx_emojis
from ..favorites import (
    FAV_TEXT_MAX_BYTES,
    _describe_fav_add,
    _describe_fav_change,
    _fav_api_error,
    _fav_preview_title,
    _fav_type_meta,
    extract_fav_note_info,
    fav_note_abstract,
    fav_note_html_byte_len,
    validate_fav_note_text,
    validate_fav_tag_name,
)
from ..favorites import _fmt_bytes as _fmt_fav_bytes
from ..web import load_text
from ..wechat import WeChatError
from .auth import (
    FAVORITES_PREFIX,
    make_favorites_sig,
    make_handoff_ticket,
    verify_favorites_sig,
    verify_handoff_ticket,
    verify_init_data,
)
from .reader import extract_markdown_urls

log = logging.getLogger(__name__)

_FAV_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_FAV_TYPE_RE = re.compile(r"^[a-z_]{1,24}$")
_FAV_CAT_ORDER = (
    "mini_program",
    "media",
    "link",
    "note",
    "file",
    "chat_history",
    "location",
    "music",
    "voice",
    "channels",
)
_FAV_CAT_SET = frozenset(_FAV_CAT_ORDER)
_FAV_NOTE_CAP_TTL = 60.0
_FAV_JSON_MAX_BYTES = 768 * 1024
_FAV_NOTE_SUMMARY_CACHE_MAX = 256
_FAV_NOTE_FULL_TEXT_CACHE_MAX = 64
_FAV_NOTE_HYDRATE_MAX = 20


def _fav_cat_id(ftype: str | None) -> str:
    t = str(ftype or "").strip()
    if t in ("image", "video", "sight"):
        return "media"
    return t if t in _FAV_CAT_SET else ""


def _format_fav_cn_date(ts: object, *, include_time: bool = False) -> str:
    try:
        val = int(ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    dt = datetime.fromtimestamp(val, tz=timezone(timedelta(hours=8)))
    if include_time:
        return f"{dt.year}年{dt.month}月{dt.day}日 {dt.hour:02d}:{dt.minute:02d}"
    return f"{dt.year}年{dt.month}月{dt.day}日"


class FavoritesWebMixin:
    """WeChat Favorites Mini App routes mixed into `WebApp`."""

    def favorites_link(self, *, fav_id: int | None = None, tag: int | None = None, fav_type: str = "") -> str:
        """Mini App link (`?startapp=f_<eid>`) or signed browser URL for WeChat Favorites."""
        if fav_id is not None:
            eid = f"i_{int(fav_id)}"
        elif tag is not None:
            eid = f"t_{int(tag)}"
        elif fav_type and _FAV_TYPE_RE.fullmatch(fav_type):
            eid = f"k_{fav_type}"
        else:
            eid = "list"
        me = getattr(self.bridge, "bot_me", None)
        if self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={FAVORITES_PREFIX}{eid}"
        sig = make_favorites_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/favorites/{quote(eid)}?sig={sig}"

    @staticmethod
    def _resolve_favorites_entry(eid: str) -> tuple[int | None, int | None, str] | None:
        if not eid or not _FAV_ENTRY_RE.fullmatch(eid):
            return None
        if eid == "list":
            return None, None, ""
        if eid.startswith("i_") and eid[2:].isdigit():
            return int(eid[2:]), None, ""
        if eid.startswith("t_") and eid[2:].isdigit():
            return None, int(eid[2:]), ""
        if eid.startswith("k_") and _FAV_TYPE_RE.fullmatch(eid[2:]):
            return None, None, eid[2:]
        return None

    def _favorites_shell(self, eid: str, *, sig: str = "") -> web.Response:
        nonce = secrets.token_urlsafe(12)
        resolved = self._resolve_favorites_entry(eid)
        safe_eid = eid if resolved is not None else ""
        init_fid, init_tag, init_type = resolved if resolved is not None else (None, None, "")
        cfg = json.dumps(
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialFavId": init_fid,
                "initialTag": init_tag,
                "initialType": init_type,
            },
            ensure_ascii=False,
        ).replace("<", "\\u003c").replace(">", "\\u003e")
        body = FAVORITES_HTML.replace("__NONCE__", nonce).replace("__CFG__", cfg)
        return web.Response(
            text=body,
            content_type="text/html",
            charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; "
                    f"script-src 'nonce-{nonce}' 'self'; "
                    "style-src 'unsafe-inline'; "
                    "connect-src 'self'; "
                    "img-src 'self' data: blob:; "
                    "base-uri 'none'; "
                    "form-action 'none'"
                ),
            },
        )

    async def _favorites_page(self, request: web.Request) -> web.Response:
        return self._favorites_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def _authorize_favorites(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if self._resolve_favorites_entry(eid) is None:
            return "收藏夹链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is None:
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            if self.bridge.owner_id and uid != self.bridge.owner_id:
                return "只有桥接账号本人可以浏览收藏夹"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"f:{eid}", bot_token):
            return ""
        if not self.app_name and sig and verify_favorites_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开收藏夹"

    async def _favorites_note_supported(self) -> bool:
        """Detect whether the daemon supports v4.4.0 native Favorites note creation & editing."""
        now = time.monotonic()
        cached = self._favorites_note_supported_cache
        if cached is not None and now - cached[1] < _FAV_NOTE_CAP_TTL:
            return cached[0]
        ver = await self.bridge.wx.daemon_version()
        supported = bool(ver is not None and ver >= (4, 4, 0))
        self._favorites_note_supported_cache = (supported, now)
        return supported

    def _cache_fav_note_summary(self, fid: int, updated_at: int, text: str) -> None:
        if fid <= 0 or not text:
            return
        key = (int(fid), int(updated_at))
        self._fav_note_summary_cache[key] = text
        self._fav_note_summary_cache.move_to_end(key)
        while len(self._fav_note_summary_cache) > _FAV_NOTE_SUMMARY_CACHE_MAX:
            self._fav_note_summary_cache.popitem(last=False)

    def _cache_fav_note_full_text(self, fid: int, text: str) -> None:
        if fid <= 0 or not text:
            return
        key = int(fid)
        self._fav_note_full_text[key] = (fav_note_html_byte_len(text), text)
        self._fav_note_full_text.move_to_end(key)
        while len(self._fav_note_full_text) > _FAV_NOTE_FULL_TEXT_CACHE_MAX:
            self._fav_note_full_text.popitem(last=False)

    def _lookup_fav_note_full_text(
        self, fid: int, *, body_size: int | None, abstract_text: str,
    ) -> str | None:
        entry = self._fav_note_full_text.get(int(fid))
        if entry is None:
            return None
        expected_size, full_text = entry
        if body_size is not None and expected_size != body_size:
            return None
        if abstract_text and fav_note_abstract(full_text) != abstract_text.strip():
            return None
        self._fav_note_full_text.move_to_end(int(fid))
        return full_text

    async def _hydrate_fav_note_summaries(self, raw_items: list[dict]) -> dict[int, str]:
        """Populate preview text for untitled v4.4.0 native notes whose summary omits `dataItems`."""
        summaries: dict[int, str] = {}
        to_fetch: list[tuple[int, int]] = []
        for it in raw_items:
            if not isinstance(it, dict) or it.get("type") != "note":
                continue
            if str(it.get("title") or "").strip() or str(it.get("description") or "").strip():
                continue
            if str(it.get("status") or "complete") == "pending":
                continue
            try:
                fid = int(it.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if fid <= 0:
                continue
            if "dataItems" in it:
                txt = extract_fav_note_info(it)["note_text"]
                if txt:
                    summaries[fid] = txt
                continue
            try:
                upd = int(it.get("updatedAt") or it.get("createdAt") or 0)
            except (TypeError, ValueError):
                upd = 0
            cached = self._fav_note_summary_cache.get((fid, upd))
            if cached is not None:
                self._fav_note_summary_cache.move_to_end((fid, upd))
                summaries[fid] = cached
            elif len(to_fetch) < _FAV_NOTE_HYDRATE_MAX:
                to_fetch.append((fid, upd))

        if not to_fetch:
            return summaries

        sem = asyncio.Semaphore(6)

        async def _fetch_one(fid: int, upd: int) -> None:
            async with sem:
                try:
                    detail = await self.bridge.wx.favorite(fid)
                except WeChatError:
                    return
                txt = extract_fav_note_info(detail)["note_text"]
                if txt:
                    summaries[fid] = txt
                    self._cache_fav_note_summary(fid, upd, txt)

        await asyncio.gather(*(_fetch_one(fid, upd) for fid, upd in to_fetch))
        return summaries

    async def _enrich_fav_item(
        self,
        item: dict,
        *,
        detail: bool = False,
        note_summary: str = "",
        note_supported: bool = False,
    ) -> dict:
        ftype = str(item.get("type") or "other")
        _, type_label = _fav_type_meta(ftype)
        fid = int(item.get("id") or 0)
        raw_title = str(item.get("title") or "").strip()
        raw_desc = str(item.get("description") or "").strip()
        title = replace_wx_emojis(raw_title)
        desc = replace_wx_emojis(raw_desc)
        note_info = extract_fav_note_info(item) if ftype == "note" else None
        raw_note_text = ""
        abstract_truncated = False
        if note_info is not None:
            raw_note_text = note_info["note_text"] or (note_summary.strip() if note_summary else "")
            abstract_truncated = bool(note_info["abstract_truncated"])
            if detail and note_info["has_body_file"]:
                full_cached = self._lookup_fav_note_full_text(
                    fid, body_size=note_info["body_size"], abstract_text=note_info["note_text"],
                )
                if full_cached is not None:
                    raw_note_text = full_cached
                    abstract_truncated = False
        note_text_display = replace_wx_emojis(raw_note_text) if raw_note_text else ""

        preview_title = replace_wx_emojis(_fav_preview_title(item))
        preview_sub = desc if (title and desc and desc != title) else ""
        if ftype == "note" and not raw_title and not raw_desc and raw_note_text:
            note_lines = [ln.strip() for ln in raw_note_text.splitlines() if ln.strip()]
            if note_lines:
                preview_title = replace_wx_emojis(note_lines[0])
                preview_sub = replace_wx_emojis("  ".join(note_lines[1:])) if len(note_lines) > 1 else ""
        elif ftype == "note" and raw_title and not raw_desc and raw_note_text:
            preview_sub = note_text_display

        src_name = await self.bridge._resolve_fav_source(item.get("source"))
        ts = item.get("updatedAt") or item.get("createdAt")
        tags = [
            {"id": int(t["id"]), "name": str(t.get("name") or f"#{t['id']}")}
            for t in (item.get("tags") or [])
            if isinstance(t, dict) and t.get("id") is not None
        ]
        file_ext = ""
        if ftype == "file" and "." in raw_title:
            file_ext = raw_title.rsplit(".", 1)[-1].strip()[:6]
        out: dict = {
            "id": fid,
            "type": ftype,
            "typeLabel": type_label,
            "title": title,
            "description": desc,
            "noteText": note_text_display,
            "previewTitle": preview_title,
            "previewSub": preview_sub,
            "sourceName": src_name,
            "dateText": _format_fav_cn_date(ts),
            "fullDateText": _format_fav_cn_date(item.get("createdAt") or ts, include_time=True),
            "tags": tags,
            "status": str(item.get("status") or "complete"),
            "fileExt": file_ext,
        }
        if not detail:
            return out

        link = item.get("link") if isinstance(item.get("link"), dict) else None
        if link:
            raw_url = str(link.get("url") or "").strip()
            safe_url = raw_url if raw_url.startswith(("http://", "https://")) else ""
            out["link"] = {
                "url": safe_url,
                "readerUrl": self.reader_page_url(safe_url, back=True) if safe_url else "",
                "title": replace_wx_emojis(str(link.get("title") or "").strip()),
                "description": replace_wx_emojis(str(link.get("description") or "").strip()),
            }
        else:
            out["link"] = None

        md_urls = [*extract_markdown_urls(title), *extract_markdown_urls(desc)]
        if note_text_display:
            md_urls.extend(extract_markdown_urls(note_text_display))
        out["readerLinks"] = self.reader_links_for_urls(md_urls, back=True) if md_urls else {}

        loc = item.get("location") if isinstance(item.get("location"), dict) else None
        out["location"] = {
            "poiName": str(loc.get("poiName") or "").strip(),
            "label": str(loc.get("label") or "").strip(),
            "latitude": loc.get("latitude"),
            "longitude": loc.get("longitude"),
        } if loc else None

        data_items_src = note_info["visible_data_items"] if note_info is not None else (item.get("dataItems") or [])
        data_items_out: list[dict] = []
        for d in data_items_src:
            if not isinstance(d, dict):
                continue
            dt = str(d.get("type") or "other")
            _, dlabel = _fav_type_meta(dt)
            data_items_out.append({
                "type": dt,
                "typeLabel": dlabel,
                "dataId": str(d.get("dataId") or "").strip(),
                "htmlId": str(d.get("htmlId") or "").strip(),
                "title": replace_wx_emojis(str(d.get("title") or "").strip()),
                "description": replace_wx_emojis(str(d.get("description") or "").strip()),
                "format": str(d.get("format") or "").strip(),
                "sizeText": _fmt_fav_bytes(d.get("size")) if d.get("size") is not None else "",
            })
        out["dataItems"] = data_items_out

        ch_out: list[dict] = []
        for m in item.get("chatHistory") or []:
            if not isinstance(m, dict):
                continue
            mt = str(m.get("type") or "other")
            _, mlabel = _fav_type_meta(mt)
            ch_out.append({
                "type": mt,
                "typeLabel": mlabel,
                "senderName": str(m.get("senderName") or "").strip(),
                "timeText": str(m.get("time") or "").strip() or _format_fav_cn_date(m.get("sentAt"), include_time=True),
                "description": replace_wx_emojis(str(m.get("description") or "").strip()),
            })
        out["chatHistory"] = ch_out

        can_edit_note = bool(note_supported and note_info is not None and note_info["is_plain_editable"])
        out["canEditNote"] = can_edit_note
        out["noteAbstractTruncated"] = bool(abstract_truncated)
        out["editableNoteText"] = raw_note_text if can_edit_note else ""
        return out

    async def _favorites_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        buf = bytearray()
        async for chunk in request.content.iter_chunked(64 * 1024):
            if not chunk:
                continue
            if len(buf) + len(chunk) > _FAV_JSON_MAX_BYTES:
                return web.json_response(
                    {"error": "请求内容过大"}, status=413, headers={"Cache-Control": "no-store"},
                )
            buf.extend(chunk)
        try:
            payload = json.loads(buf.decode("utf-8")) if buf else {}
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        err = self._authorize_favorites(
            eid,
            init_data=str(payload.get("initData") or ""),
            ticket=str(payload.get("ticket") or ""),
            sig=str(payload.get("sig") or ""),
        )
        if err:
            return web.json_response(
                {"error": err},
                status=404 if "无效" in err or "过期" in err else 403,
                headers={"Cache-Control": "no-store"},
            )
        if not self.bridge.wx_ready:
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /wxlogin 登录后重试"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )

        ticket = make_handoff_ticket(f"f:{eid}", self.bridge.cfg.telegram.bot_token)
        action = str(payload.get("action") or "list").strip()

        async def _safe_tags() -> list[dict]:
            try:
                return await self.bridge.wx.favorite_tags()
            except WeChatError:
                return []

        try:
            if action == "tags":
                tags = await self.bridge.wx.favorite_tags()
                return web.json_response({"ticket": ticket, "tags": tags}, headers={"Cache-Control": "no-store"})

            if action == "detail":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                fav = await self.bridge.wx.favorite(fid)
                tags = await _safe_tags()
                note_supported = await self._favorites_note_supported()
                enriched = await self._enrich_fav_item(fav, detail=True, note_supported=note_supported)
                if enriched.get("link") and enriched["link"].get("url"):
                    enriched["canShareToMoments"] = await self._moments_share_post_supported([])
                else:
                    enriched["canShareToMoments"] = False
                return web.json_response(
                    {"ticket": ticket, "item": enriched, "tags": tags, "noteSupported": note_supported},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "share_to_moments":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                fav = await self.bridge.wx.favorite(fid)
                link = fav.get("link") if isinstance(fav.get("link"), dict) else None
                raw_url = str(link.get("url") or "").strip() if link else ""
                if not raw_url.startswith(("http://", "https://")):
                    return web.json_response(
                        {"error": "该收藏条目不包含可分享的网页链接"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                title = str((link.get("title") if link else "") or fav.get("title") or "").strip()
                did = self.create_moments_share_draft(
                    url=raw_url,
                    title=title,
                    auto_resolve=True,
                )
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "draftId": did,
                        "pageUrl": self.moments_share_page_url(did, back=True),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "search":
                kw = str(payload.get("query") or "").strip().lower()
                page = await self.bridge.wx.favorites(limit=200)
                raw_items = page.get("items") or []
                note_summaries = await self._hydrate_fav_note_summaries(raw_items)
                enriched_all = [
                    await self._enrich_fav_item(
                        it, detail=False, note_summary=note_summaries.get(int(it.get("id") or 0), ""),
                    )
                    for it in raw_items
                ]
                if kw:
                    hits = []
                    for it in enriched_all:
                        t_txt = " ".join(t["name"] for t in it.get("tags") or [])
                        hay = " ".join((
                            it["title"], it["description"], it.get("noteText", ""),
                            it["sourceName"], it["typeLabel"], t_txt, str(it["id"]),
                        )).lower()
                        if kw in hay:
                            hits.append(it)
                else:
                    hits = enriched_all
                return web.json_response(
                    {"ticket": ticket, "items": hits[:80]},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "add_note":
                note_text, v_err = validate_fav_note_text(str(payload.get("text") or ""))
                if v_err:
                    return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                res = await self.bridge.wx.add_favorite(note_text=note_text)
                ok, desc_msg = _describe_fav_add(res, "新建收藏笔记")
                if not ok:
                    plain_err = re.sub(r"<[^>]+>", "", desc_msg)
                    return web.json_response({"error": plain_err}, status=400, headers={"Cache-Control": "no-store"})
                fav_raw = res.get("favorite") if isinstance(res.get("favorite"), dict) else None
                fid_val = res.get("id")
                outcome = str(res.get("outcome") or "applied")
                if outcome == "applied" and fid_val is not None:
                    new_fid = int(fid_val)
                    self._cache_fav_note_full_text(new_fid, note_text)
                    if fav_raw is not None:
                        try:
                            upd = int(fav_raw.get("updatedAt") or fav_raw.get("createdAt") or 0)
                        except (TypeError, ValueError):
                            upd = 0
                        self._cache_fav_note_summary(new_fid, upd, note_text)
                enriched = (
                    await self._enrich_fav_item(fav_raw, detail=False, note_summary=note_text)
                    if fav_raw else None
                )
                plain = "已保存微信笔记" if outcome == "applied" else "笔记已提交，下次同步后显示"
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "outcome": outcome,
                        "id": fid_val,
                        "item": enriched,
                        "message": plain,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "edit_note":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                if fid <= 0:
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                note_text, v_err = validate_fav_note_text(str(payload.get("text") or ""))
                if v_err:
                    return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                res = await self.bridge.wx.edit_favorite_note(fid, note_text)
                outcome = str(res.get("outcome") or "").strip()
                if outcome == "applied":
                    self._cache_fav_note_full_text(fid, note_text)
                    enriched = None
                    try:
                        fav = await self.bridge.wx.favorite(fid)
                    except WeChatError:
                        fav = None
                    if isinstance(fav, dict) and fav:
                        try:
                            upd = int(fav.get("updatedAt") or fav.get("createdAt") or 0)
                        except (TypeError, ValueError):
                            upd = 0
                        self._cache_fav_note_summary(fid, upd, note_text)
                        enriched = await self._enrich_fav_item(fav, detail=True, note_supported=True)
                    return web.json_response(
                        {
                            "ticket": ticket,
                            "ok": True,
                            "outcome": "applied",
                            "id": fid,
                            "item": enriched,
                            "message": "已保存笔记修改",
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                if outcome == "conflict_copy":
                    copy_id = res.get("conflictCopyId")
                    if copy_id is not None:
                        try:
                            self._cache_fav_note_full_text(int(copy_id), note_text)
                        except (TypeError, ValueError):
                            pass
                    enriched = None
                    try:
                        fav = await self.bridge.wx.favorite(fid)
                    except WeChatError:
                        fav = None
                    if isinstance(fav, dict) and fav:
                        enriched = await self._enrich_fav_item(fav, detail=True, note_supported=True)
                    msg = (
                        f"原笔记已在其他设备修改，你的修改已另存为冲突副本（#{copy_id}）"
                        if copy_id is not None
                        else "原笔记已在其他设备修改，你的修改已另存为冲突副本"
                    )
                    return web.json_response(
                        {
                            "ticket": ticket,
                            "ok": True,
                            "outcome": "conflict_copy",
                            "id": fid,
                            "conflictCopyId": copy_id,
                            "item": enriched,
                            "message": msg,
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                if outcome == "unconfirmed":
                    return web.json_response(
                        {
                            "ticket": ticket,
                            "ok": True,
                            "outcome": "unconfirmed",
                            "id": fid,
                            "item": None,
                            "message": "笔记修改已提交给微信，下次同步后显示最新内容",
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                code = res.get("serviceCode")
                suffix = f"（错误码 {code}）" if code is not None else ""
                return web.json_response(
                    {"error": f"微信拒绝了修改收藏笔记{suffix}"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )

            if action == "add_text":
                text = str(payload.get("text") or "").strip()
                if not text:
                    return web.json_response(
                        {"error": "收藏内容不能为空"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                if len(text.encode("utf-8")) > FAV_TEXT_MAX_BYTES:
                    return web.json_response(
                        {"error": "收藏文本超过大小限制（最大 512 KiB）"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                res = await self.bridge.wx.add_favorite(text=text)
                ok, desc_msg = _describe_fav_add(res, "新建文字收藏")
                if not ok:
                    return web.json_response({"error": desc_msg}, status=400, headers={"Cache-Control": "no-store"})
                fav_raw = res.get("favorite") if isinstance(res.get("favorite"), dict) else None
                enriched = await self._enrich_fav_item(fav_raw, detail=False) if fav_raw else None
                plain = "已添加到微信收藏" if res.get("outcome") == "applied" else "已提交收藏，下次同步后显示"
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "outcome": str(res.get("outcome") or "applied"),
                        "id": res.get("id"),
                        "item": enriched,
                        "message": plain,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "edit_tags":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                add_raw = payload.get("addTags") or []
                rem_raw = payload.get("removeTags") or []
                add_tags: list[int | str] = []
                for x in add_raw:
                    if isinstance(x, int) and not isinstance(x, bool):
                        add_tags.append(x)
                    elif isinstance(x, str):
                        name, v_err = validate_fav_tag_name(x)
                        if v_err:
                            return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                        add_tags.append(name)
                remove_tags: list[int | str] = [
                    x for x in rem_raw if (isinstance(x, int) and not isinstance(x, bool)) or (isinstance(x, str) and x.strip())
                ]
                res = await self.bridge.wx.update_favorite_tags(
                    fid, add_tags=add_tags or None, remove_tags=remove_tags or None,
                )
                edits = res.get("tags") or []
                unconfirmed = any(isinstance(e, dict) and e.get("outcome") == "unconfirmed" for e in edits)
                msg = "标签修改已提交，下次同步后更新" if unconfirmed else "已保存收藏标签"
                fav = await self.bridge.wx.favorite(fid)
                tags = await _safe_tags()
                note_supported = await self._favorites_note_supported()
                enriched = await self._enrich_fav_item(fav, detail=True, note_supported=note_supported)
                if enriched.get("link") and enriched["link"].get("url"):
                    enriched["canShareToMoments"] = await self._moments_share_post_supported([])
                else:
                    enriched["canShareToMoments"] = False
                return web.json_response(
                    {"ticket": ticket, "ok": True, "item": enriched, "tags": tags, "message": msg},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_fav":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                res = await self.bridge.wx.delete_favorite(fid)
                ok, desc_msg = _describe_fav_change(res, "删除收藏")
                if not ok:
                    return web.json_response({"error": desc_msg}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                plain = "已删除收藏" if res.get("outcome") == "applied" else "已提交删除，下次同步后生效"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": plain, "tags": tags},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "batch_edit_tags":
                raw_ids = payload.get("favIds")
                if not isinstance(raw_ids, list):
                    return web.json_response({"error": "请选择至少一条收藏"}, status=400, headers={"Cache-Control": "no-store"})
                fav_ids: list[int] = []
                for x in raw_ids:
                    if isinstance(x, bool):
                        continue
                    try:
                        fid = int(x)
                    except (TypeError, ValueError):
                        continue
                    if fid > 0 and fid not in fav_ids:
                        fav_ids.append(fid)
                    if len(fav_ids) >= 50:
                        break
                if not fav_ids:
                    return web.json_response({"error": "请选择至少一条有效收藏"}, status=400, headers={"Cache-Control": "no-store"})
                add_raw = payload.get("addTags") or []
                rem_raw = payload.get("removeTags") or []
                add_tags: list[int | str] = []
                for x in add_raw:
                    if isinstance(x, int) and not isinstance(x, bool):
                        add_tags.append(x)
                    elif isinstance(x, str):
                        name, v_err = validate_fav_tag_name(x)
                        if v_err:
                            return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                        add_tags.append(name)
                remove_tags: list[int | str] = [
                    x for x in rem_raw if (isinstance(x, int) and not isinstance(x, bool)) or (isinstance(x, str) and x.strip())
                ]
                if not add_tags and not remove_tags:
                    return web.json_response(
                        {
                            "ticket": ticket,
                            "ok": True,
                            "updatedIds": [],
                            "failedCount": 0,
                            "tags": await _safe_tags(),
                            "message": "标签没有变化",
                        },
                        headers={"Cache-Control": "no-store"},
                    )
                updated_ids: list[int] = []
                failed_count = 0
                last_err = "批量更新标签失败"
                for fid in fav_ids:
                    try:
                        await self.bridge.wx.update_favorite_tags(
                            fid, add_tags=add_tags or None, remove_tags=remove_tags or None,
                        )
                        updated_ids.append(fid)
                    except WeChatError as e:
                        failed_count += 1
                        last_err = _fav_api_error(e)
                if not updated_ids and failed_count:
                    return web.json_response({"error": last_err}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                msg = (
                    f"已更新 {len(updated_ids)} 条收藏标签"
                    + (f"（{failed_count} 条失败）" if failed_count else "")
                )
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "updatedIds": updated_ids,
                        "failedCount": failed_count,
                        "tags": tags,
                        "message": msg,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "batch_delete_fav":
                raw_ids = payload.get("favIds")
                if not isinstance(raw_ids, list):
                    return web.json_response({"error": "请选择至少一条收藏"}, status=400, headers={"Cache-Control": "no-store"})
                fav_ids: list[int] = []
                for x in raw_ids:
                    if isinstance(x, bool):
                        continue
                    try:
                        fid = int(x)
                    except (TypeError, ValueError):
                        continue
                    if fid > 0 and fid not in fav_ids:
                        fav_ids.append(fid)
                    if len(fav_ids) >= 50:
                        break
                if not fav_ids:
                    return web.json_response({"error": "请选择至少一条有效收藏"}, status=400, headers={"Cache-Control": "no-store"})
                deleted_ids: list[int] = []
                failed_count = 0
                last_err = "批量删除收藏失败"
                for fid in fav_ids:
                    try:
                        res = await self.bridge.wx.delete_favorite(fid)
                        ok, desc_msg = _describe_fav_change(res, "删除收藏")
                        if ok:
                            deleted_ids.append(fid)
                        else:
                            failed_count += 1
                            last_err = desc_msg
                    except WeChatError as e:
                        failed_count += 1
                        last_err = _fav_api_error(e)
                if not deleted_ids and failed_count:
                    return web.json_response({"error": last_err}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                msg = (
                    f"已删除 {len(deleted_ids)} 条收藏"
                    + (f"（{failed_count} 条失败）" if failed_count else "")
                )
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "deletedIds": deleted_ids,
                        "failedCount": failed_count,
                        "tags": tags,
                        "message": msg,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "rename_tag":
                try:
                    tid = int(payload.get("tagId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "标签 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                new_name, v_err = validate_fav_tag_name(str(payload.get("name") or ""))
                if v_err:
                    return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                res = await self.bridge.wx.rename_favorite_tag(tid, new_name)
                ok, desc_msg = _describe_fav_change(res, "重命名标签")
                if not ok:
                    return web.json_response({"error": desc_msg}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": f"已重命名为「{new_name}」", "tags": tags},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_tag":
                try:
                    tid = int(payload.get("tagId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "标签 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                res = await self.bridge.wx.delete_favorite_tag(tid)
                ok, desc_msg = _describe_fav_change(res, "删除标签")
                if not ok:
                    return web.json_response({"error": desc_msg}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已删除收藏标签", "tags": tags},
                    headers={"Cache-Control": "no-store"},
                )

            # Default: "list"
            cursor = str(payload.get("cursor") or "").strip() or None
            tag_val = payload.get("tag")
            tag_int = int(tag_val) if isinstance(tag_val, int) and not isinstance(tag_val, bool) else None
            ftype = str(payload.get("type") or "").strip()
            try:
                limit = max(1, min(100, int(payload.get("limit") or 20)))
            except (TypeError, ValueError):
                limit = 20

            if ftype == "media":
                page = await self.bridge.wx.favorites(limit=100, cursor=cursor, tag=tag_int)
                raw_items = [it for it in (page.get("items") or []) if it.get("type") in ("image", "video", "sight")]
            else:
                page = await self.bridge.wx.favorites(
                    limit=limit, cursor=cursor, tag=tag_int, fav_type=ftype or None,
                )
                raw_items = page.get("items") or []

            note_summaries = await self._hydrate_fav_note_summaries(raw_items)
            items = [
                await self._enrich_fav_item(
                    it, detail=False, note_summary=note_summaries.get(int(it.get("id") or 0), ""),
                )
                for it in raw_items
            ]
            usage_raw = page.get("usage")
            usage = None
            if isinstance(usage_raw, dict) and usage_raw.get("totalBytes"):
                used_s = _fmt_fav_bytes(int(usage_raw.get("usedBytes") or 0))
                tot_s = _fmt_fav_bytes(int(usage_raw.get("totalBytes") or 0))
                usage = {"text": f"{used_s} / {tot_s}"}
            tags = await _safe_tags() if cursor is None else None
            avail_types: list[str] | None = None
            if cursor is None:
                scan_items = raw_items
                if page.get("nextCursor") or ftype or tag_int is not None:
                    try:
                        scan_page = await self.bridge.wx.favorites(limit=200)
                        scan_items = scan_page.get("items") or raw_items
                    except WeChatError:
                        scan_items = raw_items
                avail_set = {cid for it in scan_items if (cid := _fav_cat_id(it.get("type")))}
                avail_types = [c for c in _FAV_CAT_ORDER if c in avail_set]
            note_supported = await self._favorites_note_supported()
            resp_body: dict = {
                "ticket": ticket,
                "items": items,
                "nextCursor": page.get("nextCursor"),
                "usage": usage,
                "noteSupported": note_supported,
            }
            if tags is not None:
                resp_body["tags"] = tags
            if avail_types is not None:
                resp_body["availableTypes"] = avail_types
            return web.json_response(resp_body, headers={"Cache-Control": "no-store"})
        except WeChatError as e:
            return web.json_response(
                {"error": _fav_api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )


FAVORITES_HTML = load_text("favorites.html")

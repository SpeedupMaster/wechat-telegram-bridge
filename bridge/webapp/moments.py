"""WeChat Moments Mini App viewer, feed/album enrichment, posting, deletion, and Range media proxy."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from aiohttp import web

from .. import stickers
from ..contacts import _CARD_SYSTEM_IDS
from ..emojis import replace_wx_emojis
from ..formatting import MEDIA_REASONS, _is_official_account, _is_openim
from ..moments import MOMENT_ERRORS
from ..moments import _format_location as _format_moment_location
from ..moments import _moment_api_error
from ..moments import _share_meta as _moment_share_meta
from ..web import load_text
from ..wechat import OP_OK, Media, WeChatError, is_group_id
from .auth import (
    MOMENTS_PREFIX,
    make_handoff_ticket,
    make_moments_sig,
    verify_handoff_ticket,
    verify_init_data,
    verify_moments_sig,
)
from .media import _parse_single_range, _sniff_web_image_mime

log = logging.getLogger(__name__)

_MOMENT_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_MOMENT_ID_RE = re.compile(r"^[0-9]{1,32}$")
_MOMENT_AUTHOR_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,56}$")
_MOMENT_POST_TEXT_MAX_BYTES = 64 * 1024
_MOMENT_POST_MAX_PHOTOS = 9
_MOMENT_POST_MAX_MENTIONS = 10
_MOMENT_POST_MAX_AUDIENCE = 5000
_MOMENT_UPLOAD_IMG_MAX = 25 * 1024 * 1024
_MOMENT_UPLOAD_VID_MAX = 80 * 1024 * 1024
_MOMENT_UPLOAD_MEM_MAX = 4 * 1024 * 1024
_MOMENT_POST_CAP_TTL = 60.0
_MOMENTS_MEDIA_CACHE_MAX_ITEMS = 160
_MOMENTS_MEDIA_CACHE_MAX_BYTES = 64 * 1024 * 1024
_MOMENTS_MEDIA_CACHE_ITEM_MAX_BYTES = 10 * 1024 * 1024
_MOMENTS_MEDIA_CACHE_TTL = 1800.0
_MOMENTS_TICKET_BUCKET_SECS = 600
_MOMENTS_TICKET_MIN_REMAIN = 600.0
_MOMENTS_PREWARM_POSTS = 6
_MOMENTS_PREWARM_THUMBS_MAX = 18
_MOMENTS_PREWARM_FULL_MAX = 2


def _safe_http_url(raw: object) -> str:
    s = str(raw or "").strip()
    return s if s.startswith(("http://", "https://")) else ""


def _is_ordinary_wx_user(uid: str) -> bool:
    if not uid or len(uid) > 128:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in uid):
        return False
    if is_group_id(uid) or _is_openim(uid) or _is_official_account(uid) or uid in _CARD_SYSTEM_IDS:
        return False
    return True


def _has_disallowed_control_chars(text: str) -> bool:
    return any((ord(c) < 32 or ord(c) == 127) and c not in ("\n", "\t") for c in text)


def _prepare_moment_image_upload(raw: bytes, filename: str, mime: str) -> tuple[bytes, str, str] | None:
    """Pass JPEG/PNG/BMP through unchanged; transcode other image formats (e.g. WebP/GIF) to JPEG."""
    stem = Path(filename or "photo").stem[:60] or "photo"
    if raw[:3] == b"\xff\xd8\xff":
        return raw, f"{stem}.jpg", "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return raw, f"{stem}.png", "image/png"
    if raw[:2] == b"BM":
        return raw, f"{stem}.bmp", "image/bmp"
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im)
            buf = io.BytesIO()
            stickers.on_white(im).save(buf, "JPEG", quality=92)
            return buf.getvalue(), f"{stem}.jpg", "image/jpeg"
    except Exception:
        return None


def _check_moment_video_upload(head: bytes, filename: str, mime: str) -> tuple[str, str] | None:
    """Validate MP4 / MOV / 3GP container signature (`ftyp` box) and return `(mime, ext)`."""
    if len(head) < 12 or head[4:8] != b"ftyp":
        return None
    brand = head[8:12].lower()
    ext = Path(filename or "").suffix.lower()
    m_l = (mime or "").split(";")[0].strip().lower()
    if brand == b"qt  " or ext == ".mov" or m_l == "video/quicktime":
        return "video/quicktime", ".mov"
    if brand.startswith((b"3gp", b"3g2")) or ext == ".3gp" or m_l == "video/3gpp":
        return "video/3gpp", ".3gp"
    return "video/mp4", ".mp4"


def _moment_op_error(op: dict, *, kind: str = "comment") -> str:
    state = str(op.get("state") or "unknown")
    if state == "needs_review":
        if kind == "post":
            return "动态已提交但结果未知，为避免重复发送不会自动重试，请刷新朋友圈确认"
        return MOMENT_ERRORS["needs_review"]
    if state == "expired":
        return "操作已过期，请刷新朋友圈确认后再试"
    result = op.get("result") if isinstance(op.get("result"), dict) else {}
    err = op.get("error") if isinstance(op.get("error"), dict) else {}
    code = str(result.get("code") or op.get("reason") or err.get("code") or state)
    return MOMENT_ERRORS.get(code) or MEDIA_REASONS.get(code) or code


def _format_wx_moment_rel_time(ts: object, *, now: float | None = None) -> str:
    """WeChat Moments style timestamp: `刚刚` / `15分钟前` / `13小时前` / `7天前` / `2025年11月3日`."""
    try:
        val = int(ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    cur = time.time() if now is None else float(now)
    diff = max(0, int(cur - val))
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{diff // 60}分钟前"
    if diff < 86400:
        return f"{diff // 3600}小时前"
    if diff < 30 * 86400:
        return f"{diff // 86400}天前"
    dt = datetime.fromtimestamp(val, tz=timezone(timedelta(hours=8)))
    now_dt = datetime.fromtimestamp(cur, tz=timezone(timedelta(hours=8)))
    if dt.year == now_dt.year:
        return f"{dt.month}月{dt.day}日"
    return f"{dt.year}年{dt.month}月{dt.day}日"


class MomentsWebMixin:
    """WeChat Moments Mini App routes mixed into `WebApp`."""

    def moments_link(self, *, author: str = "", moment_id: str = "") -> str:
        """Mini App link (`?startapp=m_<eid>`) or signed browser URL for WeChat Moments browsing."""
        mid_s = str(moment_id or "").strip()
        auth_s = str(author or "").strip()
        if mid_s and _MOMENT_ID_RE.fullmatch(mid_s):
            eid = f"p_{mid_s}"
        elif auth_s:
            if _MOMENT_AUTHOR_SAFE_RE.fullmatch(auth_s):
                eid = f"a_{auth_s}"
            else:
                eid = f"x_{secrets.token_hex(8)}"
                while len(self._moments_entries) >= 500:
                    self._moments_entries.popitem(last=False)
                self._moments_entries[eid] = (auth_s, "")
        else:
            eid = "feed"
        me = getattr(self.bridge, "bot_me", None)
        if self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={MOMENTS_PREFIX}{eid}"
        sig = make_moments_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/moments/{quote(eid)}?sig={sig}"

    def _resolve_moments_entry(self, eid: str) -> tuple[str, str] | None:
        if not eid or not _MOMENT_ENTRY_RE.fullmatch(eid):
            return None
        if eid == "feed":
            return "", ""
        if eid.startswith("p_") and _MOMENT_ID_RE.fullmatch(eid[2:]):
            return "", eid[2:]
        if eid.startswith("a_") and _MOMENT_AUTHOR_SAFE_RE.fullmatch(eid[2:]):
            return eid[2:], ""
        if eid in self._moments_entries:
            self._moments_entries.move_to_end(eid)
            return self._moments_entries[eid]
        return None

    def _moments_shell(self, eid: str, *, sig: str = "") -> web.Response:
        nonce = secrets.token_urlsafe(12)
        resolved = self._resolve_moments_entry(eid)
        safe_eid = eid if resolved is not None else ""
        init_author, init_mid = resolved if resolved is not None else ("", "")
        cfg = json.dumps(
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialAuthor": init_author,
                "initialMomentId": init_mid,
            },
            ensure_ascii=False,
        ).replace("<", "\\u003c").replace(">", "\\u003e")
        body = MOMENTS_HTML.replace("__NONCE__", nonce).replace("__CFG__", cfg)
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
                    "media-src 'self' blob:; "
                    "base-uri 'none'; "
                    "form-action 'none'"
                ),
            },
        )

    async def _moments_page(self, request: web.Request) -> web.Response:
        return self._moments_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def _authorize_moments(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if self._resolve_moments_entry(eid) is None:
            return "朋友圈链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is None:
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            if self.bridge.owner_id and uid != self.bridge.owner_id:
                return "只有桥接账号本人可以浏览朋友圈"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return ""
        if not self.app_name and sig and verify_moments_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开朋友圈"

    def _note_moments_allowed(self, eid: str, uids: set[str], pids: set[str]) -> None:
        av = self._moments_allowed_avatars.get(eid)
        if av is None:
            while len(self._moments_allowed_avatars) >= 80:
                self._moments_allowed_avatars.popitem(last=False)
            av = set()
            self._moments_allowed_avatars[eid] = av
        else:
            self._moments_allowed_avatars.move_to_end(eid)
        av.update(u for u in uids if u)
        if len(av) > 2000:
            self._moments_allowed_avatars[eid] = set(list(av)[-1000:])

        ps = self._moments_allowed_posts.get(eid)
        if ps is None:
            while len(self._moments_allowed_posts) >= 80:
                self._moments_allowed_posts.popitem(last=False)
            ps = set()
            self._moments_allowed_posts[eid] = ps
        else:
            self._moments_allowed_posts.move_to_end(eid)
        ps.update(p for p in pids if p)
        if len(ps) > 2000:
            self._moments_allowed_posts[eid] = set(list(ps)[-1000:])

    def _note_moments_upload(self, eid: str, source_id: str) -> None:
        ups = self._moments_allowed_uploads.get(eid)
        if ups is None:
            while len(self._moments_allowed_uploads) >= 80:
                self._moments_allowed_uploads.popitem(last=False)
            ups = set()
            self._moments_allowed_uploads[eid] = ups
        else:
            self._moments_allowed_uploads.move_to_end(eid)
        ups.add(source_id)
        if len(ups) > 200:
            self._moments_allowed_uploads[eid] = set(list(ups)[-100:])

    async def _moments_post_supported(self, posts: list[dict]) -> bool:
        """Detect whether the daemon supports v4.3.0 Moments posting & own-post deletion."""
        if any(isinstance(p, dict) and "deleted" in p for p in posts):
            self._moments_post_supported_cache = (True, time.monotonic())
            return True
        now = time.monotonic()
        cached = self._moments_post_supported_cache
        if cached is not None and now - cached[1] < _MOMENT_POST_CAP_TTL:
            return cached[0]
        ver = await self.bridge.wx.daemon_version()
        supported = bool(ver is not None and ver >= (4, 3, 0))
        self._moments_post_supported_cache = (supported, now)
        return supported

    def _stable_moments_ticket(self, eid: str, incoming: str = "") -> str:
        """Keep Moments media URLs cache-stable across reloads/actions within a 10-minute bucket."""
        bot_token = self.bridge.cfg.telegram.bot_token
        token = f"m:{eid}"
        now = time.time()
        if incoming and verify_handoff_ticket(incoming, token, bot_token, now=now):
            exp_s, _, _ = incoming.partition(".")
            if exp_s.isdigit() and int(exp_s) - now >= _MOMENTS_TICKET_MIN_REMAIN:
                return incoming
        bucket_now = float((int(now) // _MOMENTS_TICKET_BUCKET_SECS) * _MOMENTS_TICKET_BUCKET_SECS)
        return make_handoff_ticket(token, bot_token, ttl=1800.0, now=bucket_now)

    def _get_cached_moment_media(self, key: tuple[str, int, str]) -> tuple[bytes, str, str] | None:
        entry = self._moments_media_cache.get(key)
        if entry is None:
            return None
        raw, mime, etag, exp = entry
        if time.monotonic() >= exp:
            self._moments_media_cache.pop(key, None)
            self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(raw))
            return None
        self._moments_media_cache.move_to_end(key)
        return raw, mime, etag

    def _put_cached_moment_media(self, key: tuple[str, int, str], raw: bytes, mime: str, etag: str) -> None:
        if not raw or len(raw) > _MOMENTS_MEDIA_CACHE_ITEM_MAX_BYTES:
            return
        if prev := self._moments_media_cache.pop(key, None):
            self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(prev[0]))
        self._moments_media_cache[key] = (raw, mime, etag, time.monotonic() + _MOMENTS_MEDIA_CACHE_TTL)
        self._moments_media_cache_bytes += len(raw)
        self._moments_media_cache.move_to_end(key)
        while (
            len(self._moments_media_cache) > _MOMENTS_MEDIA_CACHE_MAX_ITEMS
            or self._moments_media_cache_bytes > _MOMENTS_MEDIA_CACHE_MAX_BYTES
        ):
            _, evicted = self._moments_media_cache.popitem(last=False)
            self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(evicted[0]))

    def _evict_moment_media(self, pid: str) -> None:
        if not pid:
            return
        for key in [k for k in self._moments_media_cache if k[0] == pid]:
            evicted = self._moments_media_cache.pop(key, None)
            if evicted is not None:
                self._moments_media_cache_bytes = max(0, self._moments_media_cache_bytes - len(evicted[0]))

    async def _fetch_moment_media(self, pid: str, idx: int, variant: str) -> tuple[bytes, str, str]:
        """Fetch, transcode (WXGF/video poster), ETag-hash, and LRU-cache Moments media with singleflight dedup."""
        key = (pid, idx, variant)
        if cached := self._get_cached_moment_media(key):
            return cached

        task = self._moments_media_inflight.get(key)
        if task is None:
            async def _run() -> tuple[bytes, str, str]:
                fell_back_to_full = False
                try:
                    raw, mime = await self.bridge.wx.moment_media(pid, idx, variant=variant)
                except WeChatError as thumb_err:
                    if variant != "thumb":
                        raise
                    try:
                        raw, mime = await self.bridge.wx.moment_media(pid, idx, variant="full")
                    except WeChatError as full_err:
                        if full_err.code == "moment_media_full_not_offered":
                            raise thumb_err from None
                        raise
                    fell_back_to_full = True

                if mime == "image/x-wxgf":
                    ffmpeg = stickers.find_ffmpeg()
                    if ffmpeg:
                        try:
                            def _decode_wxgf_jpeg(data: bytes, ff: str) -> bytes:
                                im = stickers.wxgf_to_image(data, ff)
                                buf = io.BytesIO()
                                stickers.on_white(im).save(buf, "JPEG", quality=88, progressive=True)
                                return buf.getvalue()

                            raw = await stickers.run_in_media_executor(_decode_wxgf_jpeg, raw, ffmpeg)
                            mime = "image/jpeg"
                        except Exception:
                            pass
                elif mime.startswith("video/") and variant == "thumb":
                    meta = await stickers.run_in_media_executor(stickers.extract_video_meta_and_thumb, raw)
                    if meta and meta[3]:
                        raw = meta[3]
                        mime = "image/jpeg"
                elif not mime.startswith("video/"):
                    mime = _sniff_web_image_mime(raw, mime)

                etag = f'"{hashlib.sha256(raw).hexdigest()[:20]}"'
                self._put_cached_moment_media(key, raw, mime, etag)
                if fell_back_to_full and not mime.startswith("video/"):
                    self._put_cached_moment_media((pid, idx, "full"), raw, mime, etag)
                return raw, mime, etag

            task = asyncio.create_task(_run())
            self._moments_media_inflight[key] = task

            def _cleanup(t: asyncio.Task, k: tuple[str, int, str] = key) -> None:
                if self._moments_media_inflight.get(k) is t:
                    self._moments_media_inflight.pop(k, None)
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def prewarm_moments_media(self, posts: list[dict], *, single_post: bool = False) -> None:
        """Warm top visible Moments thumbnails (and first single-photo full images) with bounded concurrency."""
        targets: list[tuple[str, int, str]] = []
        seen: set[tuple[str, int, str]] = set()
        thumb_count = 0
        full_count = 0

        def _add(pid: str, idx: int, variant: str) -> None:
            k = (pid, idx, variant)
            if k not in seen and self._get_cached_moment_media(k) is None:
                seen.add(k)
                targets.append(k)

        for p_idx, post in enumerate(posts[:_MOMENTS_PREWARM_POSTS]):
            if not isinstance(post, dict) or post.get("deleted"):
                continue
            pid = str(post.get("id") or "").strip()
            if not pid:
                continue
            media_list = [m for m in (post.get("media") or []) if isinstance(m, dict)]
            photos = [m for m in media_list if m.get("kind") != "video"]
            for m in media_list:
                if thumb_count >= _MOMENTS_PREWARM_THUMBS_MAX:
                    break
                idx = int(m.get("index", 0))
                _add(pid, idx, "thumb")
                thumb_count += 1
            full_photos = [m for m in photos if m.get("full") is not False]
            if full_photos and full_count < _MOMENTS_PREWARM_FULL_MAX:
                if single_post:
                    for ph in full_photos[:_MOMENTS_PREWARM_FULL_MAX - full_count]:
                        _add(pid, int(ph.get("index", 0)), "full")
                        full_count += 1
                elif p_idx < 2 and len(photos) == 1:
                    idx0 = int(full_photos[0].get("index", 0))
                    _add(pid, idx0, "full")
                    full_count += 1

        if not targets:
            return

        async def _warm_one(pid: str, idx: int, variant: str) -> None:
            async with self._moments_prewarm_sem:
                try:
                    await self._fetch_moment_media(pid, idx, variant)
                except Exception:
                    return

        await asyncio.gather(*(_warm_one(p, i, v) for p, i, v in targets), return_exceptions=True)

    def _maybe_prewarm_moments_media(self, posts: list[dict], *, single_post: bool = False) -> None:
        if self._bg_prewarm_enabled and posts and getattr(self.bridge, "wx_ready", False):
            self._spawn(self.prewarm_moments_media(posts, single_post=single_post))

    async def _enrich_moment_for_web(
        self, post: dict, eid: str, ticket: str, seen_uids: set[str], seen_pids: set[str],
        *, post_supported: bool = False, name_cache: dict[str, str] | None = None,
    ) -> dict:
        pid = str(post.get("id") or "")
        deleted = bool(post.get("deleted"))
        if pid and not deleted:
            seen_pids.add(pid)
        author_id = str(post.get("author") or "").strip()
        if author_id:
            seen_uids.add(author_id)

        async def _name(uid: str | None, fallback: str | None = None) -> str:
            uid_s = str(uid or "").strip()
            if name_cache is not None and uid_s and uid_s in name_cache:
                return name_cache[uid_s]
            resolved = await self.bridge._moment_person_name(uid, fallback)
            if name_cache is not None and uid_s:
                name_cache[uid_s] = resolved
            return resolved

        author_name = await _name(author_id, post.get("authorName"))
        avatar_url = (
            f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(author_id, safe='')}?ticket={quote(ticket, safe='')}"
            if author_id else ""
        )

        media_out: list[dict] = []
        if not deleted:
            for pos, item in enumerate(post.get("media") or []):
                if not isinstance(item, dict):
                    continue
                idx = int(item.get("index", pos))
                mkind = str(item.get("kind") or "image")
                has_full = item.get("full") is not False
                base_m = f"{self.prefix}/moments/{quote(eid)}/media/{quote(pid, safe='')}/{idx}"
                t_q = quote(ticket, safe="")
                media_out.append({
                    "index": idx,
                    "kind": mkind,
                    "full": has_full,
                    "width": item.get("width"),
                    "height": item.get("height"),
                    "durationSeconds": item.get("durationSeconds"),
                    "thumbUrl": f"{base_m}?variant=thumb&ticket={t_q}",
                    "fullUrl": f"{base_m}?variant=full&ticket={t_q}" if has_full else "",
                })

        share_out = None
        if not deleted and isinstance(post.get("share"), dict):
            sh = post["share"]
            s_icon, s_label, safe_url = _moment_share_meta(sh)
            audio_url = _safe_http_url(sh.get("audioUrl") or sh.get("lowAudioUrl"))
            open_target = safe_url or audio_url
            share_out = {
                "kind": str(sh.get("kind") or "link"),
                "icon": s_icon,
                "kindLabel": s_label,
                "title": replace_wx_emojis(str(sh.get("title") or "").strip()),
                "subtitle": replace_wx_emojis(str(sh.get("subtitle") or "").strip()),
                "album": replace_wx_emojis(str(sh.get("album") or "").strip()),
                "source": str(sh.get("source") or "").strip(),
                "url": safe_url,
                "readerUrl": self.reader_page_url(open_target, back=True) if open_target else "",
                "audioUrl": audio_url,
                "coverUrl": _safe_http_url(sh.get("coverUrl")),
                "appId": str(sh.get("appId") or "").strip(),
                "itemId": str(sh.get("itemId") or "").strip(),
            }

        loc_label = _format_moment_location(post.get("location"))
        loc_out = {"label": loc_label} if loc_label else None

        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()

        likes_out: list[dict] = []
        for lk in post.get("likes") or []:
            if not isinstance(lk, dict):
                continue
            lu = str(lk.get("user") or "").strip()
            if lu:
                seen_uids.add(lu)
            likes_out.append({"user": lu, "name": await _name(lu, lk.get("name"))})

        comments_out: list[dict] = []
        for cm in post.get("comments") or []:
            if not isinstance(cm, dict):
                continue
            cid = str(cm.get("id") or "").strip()
            cu = str(cm.get("user") or "").strip()
            if cu:
                seen_uids.add(cu)
            rt = cm.get("replyTo") if isinstance(cm.get("replyTo"), dict) else None
            rt_user = str(rt.get("user") or "").strip() if rt else ""
            rt_id = str(rt.get("id") or "").strip() if rt else ""
            if rt_user:
                seen_uids.add(rt_user)
            rt_name = await _name(rt_user) if rt_user else ""
            is_own = bool(self_id and cu == self_id)
            can_delete = bool(is_own and cid.isdigit() and int(cid) > 0)
            comments_out.append({
                "id": cid,
                "user": cu,
                "name": await _name(cu, cm.get("name")),
                "isOwn": is_own,
                "canDelete": can_delete,
                "replyToId": rt_id,
                "replyToUser": rt_user,
                "replyToName": rt_name,
                "text": replace_wx_emojis(str(cm.get("text") or "").strip()),
                "timeText": _format_wx_moment_rel_time(cm.get("at")),
                "imageCount": int(cm.get("imageCount") or 0),
                "stickerCount": len(cm.get("stickers") or []),
            })

        liked_by_me = bool(post.get("likedByMe")) or (
            bool(self_id) and any(lk["user"] == self_id for lk in likes_out)
        )
        is_own_post = bool(self_id and author_id == self_id)
        can_delete_post = bool(is_own_post and not deleted and (post_supported or "deleted" in post))

        return {
            "id": pid,
            "author": author_id,
            "authorName": author_name,
            "authorAvatarUrl": avatar_url,
            "createdAt": post.get("createdAt"),
            "timeText": _format_wx_moment_rel_time(post.get("createdAt")),
            "text": "" if deleted else replace_wx_emojis(str(post.get("text") or "")),
            "kind": str(post.get("kind") or "text"),
            "media": media_out,
            "share": share_out,
            "location": None if deleted else loc_out,
            "likes": [] if deleted else likes_out,
            "comments": [] if deleted else comments_out,
            "likedByMe": False if deleted else liked_by_me,
            "deleted": deleted,
            "isOwn": is_own_post,
            "canDelete": can_delete_post,
        }

    async def _enrich_notice_for_web(
        self, notice: dict, eid: str, ticket: str, seen_uids: set[str], seen_pids: set[str],
    ) -> dict:
        nid = str(notice.get("id") or "").strip()
        mid = str(notice.get("momentId") or "").strip()
        if mid:
            seen_pids.add(mid)
        frm = str(notice.get("from") or "").strip()
        if frm:
            seen_uids.add(frm)
        from_name = await self.bridge._moment_person_name(frm, notice.get("fromName"))
        rt = notice.get("replyTo") if isinstance(notice.get("replyTo"), dict) else None
        rt_user = str(rt.get("user") or "").strip() if rt else ""
        rt_id = str(rt.get("id") or "").strip() if rt else ""
        if rt_user:
            seen_uids.add(rt_user)
        rt_name = await self.bridge._moment_person_name(rt_user) if rt_user else ""
        avatar_url = (
            f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(frm, safe='')}?ticket={quote(ticket, safe='')}"
            if frm else ""
        )
        return {
            "id": nid,
            "kind": str(notice.get("kind") or "other"),
            "momentId": mid,
            "from": frm,
            "fromName": from_name,
            "fromAvatarUrl": avatar_url,
            "text": replace_wx_emojis(str(notice.get("text") or "").strip()),
            "commentId": str(notice.get("commentId") or "").strip(),
            "replyToId": rt_id,
            "replyToUser": rt_user,
            "replyToName": rt_name,
            "at": notice.get("at"),
            "timeText": _format_wx_moment_rel_time(notice.get("at")),
            "unread": bool(notice.get("unread")),
            "relatedToMe": bool(notice.get("relatedToMe")),
        }

    async def _moments_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        err = self._authorize_moments(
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

        ticket = self._stable_moments_ticket(eid, str(payload.get("ticket") or ""))
        seen_uids: set[str] = set()
        seen_pids: set[str] = set()
        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        if self_id:
            seen_uids.add(self_id)

        action = str(payload.get("action") or "").strip()
        author = str(payload.get("author") or "").strip()
        moment_id = str(payload.get("momentId") or "").strip()
        before = str(payload.get("before") or "").strip() or None
        refresh = bool(payload.get("refresh"))
        try:
            limit = max(1, min(30, int(payload.get("limit") or 12)))
        except (TypeError, ValueError):
            limit = 12

        async def _build_profile(uid: str, fallback_name: str = "朋友圈") -> dict:
            uid_s = (uid or "").strip()
            if uid_s:
                seen_uids.add(uid_s)
                if uid_s == self_id:
                    remark, nick = await self.bridge._contact_names(uid_s)
                    pname = remark or nick or "我"
                else:
                    pname = await self.bridge._moment_person_name(uid_s)
                av_url = f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(uid_s, safe='')}?ticket={quote(ticket, safe='')}"
                return {"id": uid_s, "name": pname, "avatarUrl": av_url}
            return {"id": "", "name": fallback_name, "avatarUrl": ""}

        try:
            if action in ("like", "unlike"):
                if not _MOMENT_ID_RE.fullmatch(moment_id):
                    return web.json_response(
                        {"error": "朋友圈动态 ID 无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                raw_post = (
                    await self.bridge.wx.like_moment(moment_id)
                    if action == "like" else await self.bridge.wx.unlike_moment(moment_id)
                )
                if not raw_post.get("id"):
                    raw_post = await self.bridge.wx.moment(moment_id)
                enriched = await self._enrich_moment_for_web(raw_post, eid, ticket, seen_uids, seen_pids)
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "post": enriched},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "comment":
                if not _MOMENT_ID_RE.fullmatch(moment_id):
                    return web.json_response(
                        {"error": "朋友圈动态 ID 无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                text = str(payload.get("text") or "").strip()
                if not text:
                    return web.json_response(
                        {"error": "评论内容不能为空"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                if len(text) > 2000:
                    return web.json_response(
                        {"error": "评论内容过长（最多 2000 字）"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                reply_to = str(payload.get("replyTo") or "").strip() or None
                if reply_to and not _MOMENT_ID_RE.fullmatch(reply_to):
                    return web.json_response(
                        {"error": "被回复的评论 ID 无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                idem_key = str(payload.get("idempotencyKey") or "").strip()[:200] or f"m-cm-{secrets.token_hex(8)}"
                op = await self.bridge.wx.comment_moment(moment_id, text, reply_to=reply_to, key=idem_key)
                if op.get("state") not in OP_OK:
                    status_code = 409 if op.get("state") == "needs_review" else 502
                    return web.json_response(
                        {"error": _moment_op_error(op), "state": op.get("state")},
                        status=status_code,
                        headers={"Cache-Control": "no-store"},
                    )
                raw_post = await self.bridge.wx.moment(moment_id)
                enriched = await self._enrich_moment_for_web(raw_post, eid, ticket, seen_uids, seen_pids)
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                res_obj = op.get("result") if isinstance(op.get("result"), dict) else {}
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "post": enriched,
                        "commentId": str(res_obj.get("commentId") or ""),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_comment":
                comment_id = str(payload.get("commentId") or "").strip()
                if not _MOMENT_ID_RE.fullmatch(moment_id) or not _MOMENT_ID_RE.fullmatch(comment_id):
                    return web.json_response(
                        {"error": "朋友圈动态或评论 ID 无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                raw_post = await self.bridge.wx.delete_moment_comment(moment_id, comment_id)
                if not raw_post.get("id"):
                    raw_post = await self.bridge.wx.moment(moment_id)
                enriched = await self._enrich_moment_for_web(raw_post, eid, ticket, seen_uids, seen_pids)
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "post": enriched},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "composer_audience":
                snap = await self._fetch_directory_raw(force=False)
                t_q = quote(ticket, safe="")
                friends_out: list[dict] = []
                for f in snap.get("friends") or []:
                    cid = str(f.get("id") or "").strip()
                    if not cid or cid == self_id or not _is_ordinary_wx_user(cid):
                        continue
                    seen_uids.add(cid)
                    friends_out.append({
                        "id": cid,
                        "name": f.get("name") or cid,
                        "nameRendered": f.get("nameRendered") or f.get("name") or cid,
                        "letter": f.get("letter") or "#",
                        "py": f.get("py") or "",
                        "labelIds": list(f.get("labelIds") or []),
                        "avatarUrl": f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(cid, safe='')}?ticket={t_q}",
                    })
                labels_out = [
                    {"id": lb["id"], "name": lb["name"], "count": lb.get("count", 0)}
                    for lb in (snap.get("labels") or [])
                ]
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "friends": friends_out,
                        "labels": labels_out,
                        "labelsSupported": bool(snap.get("labelsSupported")),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "create_post":
                raw_content = payload.get("content")
                if not isinstance(raw_content, dict):
                    return web.json_response(
                        {"error": MOMENT_ERRORS["invalid_moment_post"]},
                        status=400, headers={"Cache-Control": "no-store"},
                    )
                ckind = str(raw_content.get("kind") or "").strip()
                raw_text = str(raw_content.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")
                if len(raw_text.encode("utf-8")) > _MOMENT_POST_TEXT_MAX_BYTES:
                    return web.json_response(
                        {"error": "正文内容过长（最多 64 KB）"},
                        status=400, headers={"Cache-Control": "no-store"},
                    )
                if _has_disallowed_control_chars(raw_text):
                    return web.json_response(
                        {"error": "正文包含不支持的控制字符"},
                        status=400, headers={"Cache-Control": "no-store"},
                    )

                allowed_ups = self._moments_allowed_uploads.get(eid) or set()
                used_sources: list[str] = []
                if ckind == "text":
                    if not raw_text.strip():
                        return web.json_response(
                            {"error": "发表文字内容不能为空"},
                            status=400, headers={"Cache-Control": "no-store"},
                        )
                    content_out: dict = {"kind": "text", "text": raw_text}
                elif ckind == "images":
                    raw_srcs = raw_content.get("sources")
                    if not isinstance(raw_srcs, list) or not (1 <= len(raw_srcs) <= _MOMENT_POST_MAX_PHOTOS):
                        return web.json_response(
                            {"error": f"请选择 1 至 {_MOMENT_POST_MAX_PHOTOS} 张图片"},
                            status=400, headers={"Cache-Control": "no-store"},
                        )
                    clean_srcs: list[str] = []
                    for s in raw_srcs:
                        sid = str(s or "").strip()
                        if not sid or sid not in allowed_ups or sid in clean_srcs:
                            return web.json_response(
                                {"error": "图片上传已失效或重复，请重新选择图片"},
                                status=400, headers={"Cache-Control": "no-store"},
                            )
                        clean_srcs.append(sid)
                    used_sources = clean_srcs
                    content_out = {"kind": "images", "text": raw_text, "sources": clean_srcs}
                elif ckind == "video":
                    sid = str(raw_content.get("source") or "").strip()
                    if not sid or sid not in allowed_ups:
                        return web.json_response(
                            {"error": "视频上传已失效，请重新选择视频"},
                            status=400, headers={"Cache-Control": "no-store"},
                        )
                    used_sources = [sid]
                    content_out = {"kind": "video", "text": raw_text, "source": sid}
                else:
                    return web.json_response(
                        {"error": MOMENT_ERRORS["invalid_moment_post"]},
                        status=400, headers={"Cache-Control": "no-store"},
                    )

                raw_vis = payload.get("visibility")
                vis_kind = "everyone"
                vis_out: dict | None = None
                if isinstance(raw_vis, dict):
                    vis_kind = str(raw_vis.get("kind") or "everyone").strip()
                    if vis_kind == "everyone":
                        vis_out = {"kind": "everyone"}
                    elif vis_kind == "only_me":
                        vis_out = {"kind": "only_me"}
                    elif vis_kind in ("visible_to", "hidden_from"):
                        v_users: list[str] = []
                        for u in (raw_vis.get("users") or []):
                            us = str(u or "").strip()
                            if not _is_ordinary_wx_user(us):
                                return web.json_response(
                                    {"error": "可见范围仅支持普通微信好友"},
                                    status=400, headers={"Cache-Control": "no-store"},
                                )
                            if us not in v_users:
                                v_users.append(us)
                        v_labels: list[int] = []
                        for lid in (raw_vis.get("labelIds") or []):
                            try:
                                iv = int(lid)
                            except (TypeError, ValueError):
                                return web.json_response(
                                    {"error": "可见范围标签 ID 无效"},
                                    status=400, headers={"Cache-Control": "no-store"},
                                )
                            if iv <= 0:
                                return web.json_response(
                                    {"error": "可见范围标签 ID 无效"},
                                    status=400, headers={"Cache-Control": "no-store"},
                                )
                            if iv not in v_labels:
                                v_labels.append(iv)
                        if (
                            len(v_users) > _MOMENT_POST_MAX_AUDIENCE
                            or len(v_labels) > _MOMENT_POST_MAX_AUDIENCE
                            or (not v_users and not v_labels)
                        ):
                            return web.json_response(
                                {"error": "请至少选择 1 位好友或 1 个标签"},
                                status=400, headers={"Cache-Control": "no-store"},
                            )
                        vis_out = {"kind": vis_kind, "users": v_users, "labelIds": v_labels}
                    else:
                        return web.json_response(
                            {"error": MOMENT_ERRORS["invalid_moment_post"]},
                            status=400, headers={"Cache-Control": "no-store"},
                        )

                raw_mentions = payload.get("mentions")
                mentions_out: list[str] = []
                if isinstance(raw_mentions, list):
                    for u in raw_mentions:
                        us = str(u or "").strip()
                        if not _is_ordinary_wx_user(us):
                            return web.json_response(
                                {"error": "提醒谁看仅支持普通微信好友"},
                                status=400, headers={"Cache-Control": "no-store"},
                            )
                        if us not in mentions_out:
                            mentions_out.append(us)
                if len(mentions_out) > _MOMENT_POST_MAX_MENTIONS:
                    return web.json_response(
                        {"error": f"最多只能提醒 {_MOMENT_POST_MAX_MENTIONS} 位好友"},
                        status=400, headers={"Cache-Control": "no-store"},
                    )
                if vis_kind == "only_me" and mentions_out:
                    return web.json_response(
                        {"error": "设为「私密（仅自己可见）」时不能提醒他人"},
                        status=400, headers={"Cache-Control": "no-store"},
                    )

                idem_key = str(payload.get("idempotencyKey") or "").strip()[:200] or f"m-post-{secrets.token_hex(8)}"
                op = await self.bridge.wx.post_moment(
                    content_out,
                    visibility=vis_out,
                    mentions=mentions_out or None,
                    key=idem_key,
                )
                if op.get("state") not in OP_OK:
                    status_code = 409 if op.get("state") == "needs_review" else 502
                    return web.json_response(
                        {"error": _moment_op_error(op, kind="post"), "state": op.get("state")},
                        status=status_code,
                        headers={"Cache-Control": "no-store"},
                    )
                if used_sources and eid in self._moments_allowed_uploads:
                    for sid in used_sources:
                        self._moments_allowed_uploads[eid].discard(sid)
                res_obj = op.get("result") if isinstance(op.get("result"), dict) else {}
                new_mid = str(res_obj.get("momentId") or "").strip()
                prof_err = str(res_obj.get("profileError") or "").strip()
                new_post_out = None
                if new_mid and _MOMENT_ID_RE.fullmatch(new_mid):
                    try:
                        raw_new = await self.bridge.wx.moment(new_mid)
                        if raw_new.get("id"):
                            new_post_out = await self._enrich_moment_for_web(
                                raw_new, eid, ticket, seen_uids, seen_pids, post_supported=True,
                            )
                    except WeChatError:
                        new_post_out = None
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "momentId": new_mid,
                        "post": new_post_out,
                        "profileError": prof_err,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_post":
                if not _MOMENT_ID_RE.fullmatch(moment_id):
                    return web.json_response(
                        {"error": "朋友圈动态 ID 无效"}, status=400, headers={"Cache-Control": "no-store"},
                    )
                res = await self.bridge.wx.delete_moment(moment_id)
                if eid in self._moments_allowed_posts:
                    self._moments_allowed_posts[eid].discard(moment_id)
                self._evict_moment_media(moment_id)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "id": str(res.get("id") or moment_id),
                        "profileError": str(res.get("profileError") or ""),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "notices":
                unread_only = bool(payload.get("unread"))
                try:
                    n_limit = max(1, min(100, int(payload.get("limit") or 20)))
                except (TypeError, ValueError):
                    n_limit = 20
                n_page = await self.bridge.wx.moment_notices(
                    unread=unread_only, before=before, limit=n_limit,
                )
                n_items = [
                    await self._enrich_notice_for_web(n, eid, ticket, seen_uids, seen_pids)
                    for n in (n_page.get("items") or [])
                ]
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {"ticket": ticket, "items": n_items, "next": n_page.get("next")},
                    headers={"Cache-Control": "no-store"},
                )

            if moment_id:
                if not _MOMENT_ID_RE.fullmatch(moment_id):
                    return web.json_response({"error": "朋友圈动态 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                raw_post = await self.bridge.wx.moment(moment_id, refresh=refresh)
                post_sup = await self._moments_post_supported([raw_post])
                name_cache: dict[str, str] = {}
                enriched = await self._enrich_moment_for_web(
                    raw_post, eid, ticket, seen_uids, seen_pids, post_supported=post_sup, name_cache=name_cache,
                )
                profile = await _build_profile(str(raw_post.get("author") or self_id), "动态详情")
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                self._maybe_prewarm_moments_media([enriched], single_post=True)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "mode": "single",
                        "selfId": self_id,
                        "profile": profile,
                        "post": enriched,
                        "canPost": post_sup,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            page = await self.bridge.wx.moments(
                author=author or None, before=before, limit=limit, refresh=refresh,
            )
            raw_items = page.get("items") or []
            post_sup = await self._moments_post_supported(raw_items)
            name_cache = {}
            items = list(await asyncio.gather(*(
                self._enrich_moment_for_web(
                    p, eid, ticket, seen_uids, seen_pids, post_supported=post_sup, name_cache=name_cache,
                )
                for p in raw_items
            )))
            profile = await _build_profile(author or self_id, "朋友圈")

            unread_notices = 0
            latest_notice_avatar = ""
            notices_supported = False
            if not author and not before:
                try:
                    u_page = await self.bridge.wx.moment_notices(unread=True, limit=20)
                    notices_supported = True
                    u_items = u_page.get("items") or []
                    unread_notices = len(u_items)
                    if u_items:
                        u_from = str(u_items[0].get("from") or "").strip()
                        if u_from:
                            seen_uids.add(u_from)
                            latest_notice_avatar = (
                                f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(u_from, safe='')}"
                                f"?ticket={quote(ticket, safe='')}"
                            )
                except WeChatError:
                    notices_supported = False

            self._note_moments_allowed(eid, seen_uids, seen_pids)
            self._maybe_prewarm_moments_media(items, single_post=False)
            return web.json_response(
                {
                    "ticket": ticket,
                    "mode": "album" if author else "feed",
                    "selfId": self_id,
                    "profile": profile,
                    "items": items,
                    "next": page.get("next"),
                    "notice": page.get("notice") or "",
                    "noticesSupported": notices_supported,
                    "unreadNotices": unread_notices,
                    "latestNoticeAvatarUrl": latest_notice_avatar,
                    "canPost": post_sup,
                },
                headers={"Cache-Control": "no-store"},
            )
        except WeChatError as e:
            return web.json_response(
                {"error": _moment_api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

    async def _moments_upload(self, request: web.Request) -> web.Response:
        """Stream an image or video from the Moments Mini App composer into daemon `POST /uploads`."""
        eid = request.match_info["eid"]
        err = self._authorize_moments(
            eid,
            init_data=str(request.headers.get("X-Moments-Init-Data") or ""),
            ticket=str(request.headers.get("X-Moments-Ticket") or request.query.get("ticket") or ""),
            sig=str(request.headers.get("X-Moments-Sig") or request.query.get("sig") or ""),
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

        kind = str(request.query.get("kind") or "image").strip().lower()
        if kind not in ("image", "video"):
            return web.json_response(
                {"error": MOMENT_ERRORS["moment_post_media_unsupported"]},
                status=400, headers={"Cache-Control": "no-store"},
            )
        max_bytes = _MOMENT_UPLOAD_VID_MAX if kind == "video" else _MOMENT_UPLOAD_IMG_MAX
        cl_hdr = request.headers.get("Content-Length")
        if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > max_bytes:
            return web.json_response(
                {"error": MOMENT_ERRORS["moment_post_media_too_large"]},
                status=413, headers={"Cache-Control": "no-store"},
            )

        filename = str(request.query.get("filename") or ("video.mp4" if kind == "video" else "photo.jpg")).strip()
        filename = Path(filename).name[:120] or ("video.mp4" if kind == "video" else "photo.jpg")
        req_mime = str(request.headers.get("Content-Type") or "application/octet-stream").split(";")[0].strip().lower()

        buf = bytearray()
        tmp_path: Path | None = None
        tmp_fp = None
        total = 0
        head = bytearray()
        try:
            async for chunk in request.content.iter_chunked(256 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    return web.json_response(
                        {"error": MOMENT_ERRORS["moment_post_media_too_large"]},
                        status=413, headers={"Cache-Control": "no-store"},
                    )
                if len(head) < 32:
                    head.extend(chunk[: 32 - len(head)])
                if tmp_fp is None and total > _MOMENT_UPLOAD_MEM_MAX:
                    fd, path_s = tempfile.mkstemp(prefix="wx_moment_up_")
                    tmp_path = Path(path_s)
                    tmp_fp = os.fdopen(fd, "wb")
                    tmp_fp.write(buf)
                    buf.clear()
                if tmp_fp is not None:
                    tmp_fp.write(chunk)
                else:
                    buf.extend(chunk)
            if tmp_fp is not None:
                tmp_fp.close()
                tmp_fp = None

            if total == 0:
                return web.json_response(
                    {"error": "上传的文件为空"},
                    status=400, headers={"Cache-Control": "no-store"},
                )

            if kind == "image":
                raw_bytes = tmp_path.read_bytes() if tmp_path is not None else bytes(buf)
                prep = await stickers.run_in_media_executor(
                    _prepare_moment_image_upload, raw_bytes, filename, req_mime,
                )
                if prep is None:
                    return web.json_response(
                        {"error": MOMENT_ERRORS["moment_post_media_unsupported"]},
                        status=400, headers={"Cache-Control": "no-store"},
                    )
                img_bytes, out_name, out_mime = prep
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
                    tmp_path = None
                media = Media(data=img_bytes, filename=out_name, mime=out_mime)
                out_size = len(img_bytes)
            else:
                vcheck = _check_moment_video_upload(bytes(head), filename, req_mime)
                if vcheck is None:
                    return web.json_response(
                        {"error": MOMENT_ERRORS["moment_post_media_unsupported"]},
                        status=400, headers={"Cache-Control": "no-store"},
                    )
                out_mime, out_ext = vcheck
                stem = Path(filename).stem[:60] or "video"
                out_name = f"{stem}{out_ext}"
                if tmp_path is not None:
                    media = Media(path=tmp_path, filename=out_name, mime=out_mime, byte_size=total)
                else:
                    media = Media(data=bytes(buf), filename=out_name, mime=out_mime)
                out_size = total

            up = await self.bridge.wx.upload_media(media)
            src_id = str(up.get("id") or "").strip()
            if not src_id:
                return web.json_response(
                    {"error": "上传媒体失败，未返回文件 ID"},
                    status=502, headers={"Cache-Control": "no-store"},
                )
            self._note_moments_upload(eid, src_id)
            ticket = self._stable_moments_ticket(
                eid, str(request.headers.get("X-Moments-Ticket") or request.query.get("ticket") or ""),
            )
            return web.json_response(
                {"ticket": ticket, "ok": True, "sourceId": src_id, "kind": kind, "size": out_size},
                headers={"Cache-Control": "no-store"},
            )
        except WeChatError as e:
            return web.json_response(
                {"error": _moment_api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )
        finally:
            if tmp_fp is not None:
                try:
                    tmp_fp.close()
                except Exception:
                    pass
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass

    async def _moments_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        uid = request.match_info["uid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        allowed = self._moments_allowed_avatars.get(eid)
        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        if (allowed is None or uid not in allowed) and (not self_id or uid != self_id):
            return web.Response(status=403, text="forbidden")
        got = await self._get_history_avatar(uid)
        if got is None:
            return web.Response(status=404, text="not found")
        raw, content_type = got
        return web.Response(
            body=raw,
            content_type=content_type,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def _moments_media(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        pid = request.match_info["pid"]
        idx_s = request.match_info["index"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        if not _MOMENT_ID_RE.fullmatch(pid) or not idx_s.isdigit():
            return web.Response(status=404, text="not found")
        allowed_posts = self._moments_allowed_posts.get(eid)
        if allowed_posts is None or pid not in allowed_posts:
            return web.Response(status=403, text="forbidden")
        variant = request.query.get("variant", "full")
        if variant not in ("thumb", "full"):
            variant = "full"
        idx = int(idx_s)
        try:
            raw, mime, etag = await self._fetch_moment_media(pid, idx, variant)
        except WeChatError as e:
            return web.json_response(
                {"error": _moment_api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

        headers = {
            "Cache-Control": "private, max-age=1800, immutable",
            "ETag": etag,
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
        }
        inm = (request.headers.get("If-None-Match") or "").strip()
        if inm and not request.headers.get("Range") and (inm == etag or inm == "*"):
            return web.Response(status=304, headers=headers)

        total = len(raw)
        rng = _parse_single_range(request.headers.get("Range"), total)
        if rng == "invalid":
            return web.Response(
                status=416,
                headers={"Content-Range": f"bytes */{total}", "Cache-Control": "no-store"},
            )
        if rng is not None:
            start, end = rng
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            return web.Response(status=206, body=raw[start:end + 1], content_type=mime, headers=headers)
        return web.Response(status=200, body=raw, content_type=mime, headers=headers)


MOMENTS_HTML = load_text("moments.html")

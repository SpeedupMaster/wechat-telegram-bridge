"""WeChat Favorites Mini App viewer, search, detail enrichment, and tag/deletion RPC."""
from __future__ import annotations

import json
import logging
import re
import secrets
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

    async def _enrich_fav_item(self, item: dict, *, detail: bool = False) -> dict:
        ftype = str(item.get("type") or "other")
        _, type_label = _fav_type_meta(ftype)
        raw_title = str(item.get("title") or "").strip()
        raw_desc = str(item.get("description") or "").strip()
        title = replace_wx_emojis(raw_title)
        desc = replace_wx_emojis(raw_desc)
        preview_title = replace_wx_emojis(_fav_preview_title(item))
        preview_sub = desc if (title and desc and desc != title) else ""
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
            "id": int(item.get("id") or 0),
            "type": ftype,
            "typeLabel": type_label,
            "title": title,
            "description": desc,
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
        out["readerLinks"] = self.reader_links_for_urls(md_urls, back=True) if md_urls else {}

        loc = item.get("location") if isinstance(item.get("location"), dict) else None
        out["location"] = {
            "poiName": str(loc.get("poiName") or "").strip(),
            "label": str(loc.get("label") or "").strip(),
            "latitude": loc.get("latitude"),
            "longitude": loc.get("longitude"),
        } if loc else None

        data_items_out: list[dict] = []
        for d in item.get("dataItems") or []:
            if not isinstance(d, dict):
                continue
            dt = str(d.get("type") or "other")
            _, dlabel = _fav_type_meta(dt)
            data_items_out.append({
                "type": dt,
                "typeLabel": dlabel,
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
        return out

    async def _favorites_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        try:
            payload = await request.json()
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
                enriched = await self._enrich_fav_item(fav, detail=True)
                if enriched.get("link") and enriched["link"].get("url"):
                    enriched["canShareToMoments"] = await self._moments_share_post_supported([])
                else:
                    enriched["canShareToMoments"] = False
                return web.json_response(
                    {"ticket": ticket, "item": enriched, "tags": tags},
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
                enriched_all = [await self._enrich_fav_item(it, detail=False) for it in (page.get("items") or [])]
                if kw:
                    hits = []
                    for it in enriched_all:
                        t_txt = " ".join(t["name"] for t in it.get("tags") or [])
                        hay = " ".join((
                            it["title"], it["description"], it["sourceName"], it["typeLabel"], t_txt, str(it["id"]),
                        )).lower()
                        if kw in hay:
                            hits.append(it)
                else:
                    hits = enriched_all
                return web.json_response(
                    {"ticket": ticket, "items": hits[:80]},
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
                enriched = await self._enrich_fav_item(fav, detail=True)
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

            items = [await self._enrich_fav_item(it, detail=False) for it in raw_items]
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
            resp_body: dict = {
                "ticket": ticket,
                "items": items,
                "nextCursor": page.get("nextCursor"),
                "usage": usage,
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

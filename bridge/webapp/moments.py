"""WeChat Moments Mini App viewer, feed/album enrichment, and Range media proxy."""
from __future__ import annotations

import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from aiohttp import web

from .. import stickers
from ..emojis import replace_wx_emojis
from ..formatting import MEDIA_REASONS
from ..moments import MOMENT_ERRORS
from ..moments import _format_location as _format_moment_location
from ..moments import _moment_api_error
from ..moments import _share_meta as _moment_share_meta
from ..web import load_text
from ..wechat import OP_OK, WeChatError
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


def _safe_http_url(raw: object) -> str:
    s = str(raw or "").strip()
    return s if s.startswith(("http://", "https://")) else ""


def _moment_op_error(op: dict) -> str:
    state = str(op.get("state") or "unknown")
    if state == "needs_review":
        return MOMENT_ERRORS["needs_review"]
    if state == "expired":
        return "评论操作已过期，请刷新朋友圈确认后再试"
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

    async def _enrich_moment_for_web(
        self, post: dict, eid: str, ticket: str, seen_uids: set[str], seen_pids: set[str],
    ) -> dict:
        pid = str(post.get("id") or "")
        if pid:
            seen_pids.add(pid)
        author_id = str(post.get("author") or "").strip()
        if author_id:
            seen_uids.add(author_id)

        async def _name(uid: str | None, fallback: str | None = None) -> str:
            return await self.bridge._moment_person_name(uid, fallback)

        author_name = await _name(author_id, post.get("authorName"))
        avatar_url = (
            f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(author_id, safe='')}?ticket={quote(ticket, safe='')}"
            if author_id else ""
        )

        media_out: list[dict] = []
        for pos, item in enumerate(post.get("media") or []):
            if not isinstance(item, dict):
                continue
            idx = int(item.get("index", pos))
            mkind = str(item.get("kind") or "image")
            base_m = f"{self.prefix}/moments/{quote(eid)}/media/{quote(pid, safe='')}/{idx}"
            t_q = quote(ticket, safe="")
            media_out.append({
                "index": idx,
                "kind": mkind,
                "width": item.get("width"),
                "height": item.get("height"),
                "durationSeconds": item.get("durationSeconds"),
                "thumbUrl": f"{base_m}?variant=thumb&ticket={t_q}",
                "fullUrl": f"{base_m}?variant=full&ticket={t_q}",
            })

        share_out = None
        if isinstance(post.get("share"), dict):
            sh = post["share"]
            s_icon, s_label, safe_url = _moment_share_meta(sh)
            share_out = {
                "kind": str(sh.get("kind") or "link"),
                "icon": s_icon,
                "kindLabel": s_label,
                "title": replace_wx_emojis(str(sh.get("title") or "").strip()),
                "subtitle": replace_wx_emojis(str(sh.get("subtitle") or "").strip()),
                "album": replace_wx_emojis(str(sh.get("album") or "").strip()),
                "source": str(sh.get("source") or "").strip(),
                "url": safe_url,
                "audioUrl": _safe_http_url(sh.get("audioUrl") or sh.get("lowAudioUrl")),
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

        return {
            "id": pid,
            "author": author_id,
            "authorName": author_name,
            "authorAvatarUrl": avatar_url,
            "createdAt": post.get("createdAt"),
            "timeText": _format_wx_moment_rel_time(post.get("createdAt")),
            "text": replace_wx_emojis(str(post.get("text") or "")),
            "kind": str(post.get("kind") or "text"),
            "media": media_out,
            "share": share_out,
            "location": loc_out,
            "likes": likes_out,
            "comments": comments_out,
            "likedByMe": liked_by_me,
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

        ticket = make_handoff_ticket(f"m:{eid}", self.bridge.cfg.telegram.bot_token)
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
                enriched = await self._enrich_moment_for_web(raw_post, eid, ticket, seen_uids, seen_pids)
                profile = await _build_profile(str(raw_post.get("author") or self_id), "动态详情")
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {"ticket": ticket, "mode": "single", "selfId": self_id, "profile": profile, "post": enriched},
                    headers={"Cache-Control": "no-store"},
                )

            page = await self.bridge.wx.moments(
                author=author or None, before=before, limit=limit, refresh=refresh,
            )
            items = [
                await self._enrich_moment_for_web(p, eid, ticket, seen_uids, seen_pids)
                for p in (page.get("items") or [])
            ]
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
                },
                headers={"Cache-Control": "no-store"},
            )
        except WeChatError as e:
            return web.json_response(
                {"error": _moment_api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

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
            raw, mime = await self.bridge.wx.moment_media(pid, idx, variant=variant)
        except WeChatError as e:
            if variant == "thumb":
                try:
                    raw, mime = await self.bridge.wx.moment_media(pid, idx, variant="full")
                except WeChatError as e2:
                    return web.json_response(
                        {"error": _moment_api_error(e2)},
                        status=e2.status if 400 <= e2.status < 600 else 502,
                        headers={"Cache-Control": "no-store"},
                    )
            else:
                return web.json_response(
                    {"error": _moment_api_error(e)},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )

        if mime == "image/x-wxgf":
            ffmpeg = stickers.find_ffmpeg()
            if ffmpeg:
                try:
                    im = await stickers.run_in_media_executor(stickers.wxgf_to_image, raw, ffmpeg)
                    import io as _io
                    buf = _io.BytesIO()
                    stickers.on_white(im).save(buf, "JPEG", quality=90)
                    raw = buf.getvalue()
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

        total = len(raw)
        rng = _parse_single_range(request.headers.get("Range"), total)
        if rng == "invalid":
            return web.Response(
                status=416,
                headers={"Content-Range": f"bytes */{total}", "Cache-Control": "no-store"},
            )
        headers = {
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
        }
        if rng is not None:
            start, end = rng
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            return web.Response(status=206, body=raw[start:end + 1], content_type=mime, headers=headers)
        return web.Response(status=200, body=raw, content_type=mime, headers=headers)


MOMENTS_HTML = load_text("moments.html")

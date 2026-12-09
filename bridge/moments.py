"""WeChat Moments browsing: timeline feed, per-contact album, post details, and media viewing (agent-wechat >= 4.1.0)."""
from __future__ import annotations

import io
import logging
import secrets
from datetime import datetime

from telethon import Button, errors

from .botapi import BotApiFileTooBigError
from .contacts import ago
from .formatting import MEDIA_REASONS, _esc, _fmt_wx_text, _format_duration, _short
from .wechat import _CHINA_TZ, WeChatError, _ext, is_group_id

log = logging.getLogger("moments")

MOMENTS_PAGE_SIZE = 6
_SELF_TOKENS = frozenset({"me", "self", "我", "自己"})

MOMENT_ERRORS = {
    "forbidden": "daemon 令牌缺少读取朋友圈所需的 read 或 media 权限",
    "insufficient_scope": "daemon 令牌缺少读取朋友圈所需的 read 或 media 权限",
    "invalid_moments_request": "朋友圈查询参数无效",
    "moment_not_found": "找不到该条朋友圈动态",
    "moment_media_unavailable": "该朋友圈媒体不可用或尚未缓存",
    "moments_media_download_failed": "朋友圈媒体下载失败，请稍后重试",
    "moments_media_integrity_failed": "朋友圈媒体校验失败",
    "moments_media_key_missing": "缺少朋友圈媒体解密密钥",
    "moments_media_source_invalid": "朋友圈媒体地址无效",
    "moments_media_source_not_allowed": "朋友圈媒体地址不在允许的服务器上",
    "moments_media_too_large": "朋友圈媒体超出大小限制",
    "moments_rejected": "微信拒绝读取朋友圈（对方可能设置了权限限制）",
    "moments_reply_invalid": "朋友圈响应解析失败",
    "moments_request_failed": "读取朋友圈失败，请稍后重试",
    "auth_required": "微信尚未登录，请先完成登录再试",
    "not_found": "找不到该朋友圈记录（或当前 agent-wechat 版本不支持朋友圈接口）",
}


def _moment_api_error(e: WeChatError) -> str:
    if e.status == 403 and e.code not in MOMENT_ERRORS:
        return MOMENT_ERRORS["forbidden"]
    if e.status == 404 and e.code not in MOMENT_ERRORS:
        return MOMENT_ERRORS["not_found"]
    return MOMENT_ERRORS.get(e.code) or MEDIA_REASONS.get(e.code) or e.code


def _cb_msg_id(event) -> int | None:
    mid = (
        getattr(event, "message_id", None)
        or getattr(event, "msg_id", None)
        or getattr(getattr(event, "original_update", None), "msg_id", None)
    )
    return mid if isinstance(mid, int) else None


def _fmt_moment_time(ts: object) -> str:
    try:
        val = int(ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    return datetime.fromtimestamp(val, tz=_CHINA_TZ).strftime("%Y-%m-%d %H:%M")


def _format_location(loc: dict | None) -> str:
    if not isinstance(loc, dict):
        return ""
    parts: list[str] = []
    for key in ("city", "name", "address"):
        val = str(loc.get(key) or "").strip()
        if val and all(val != p and val not in p for p in parts):
            parts.append(val)
    return " · ".join(parts)


def _share_meta(share: dict | None) -> tuple[str, str, str]:
    """Return `(icon, label, safe_http_url)` for a `MomentShare`."""
    if not isinstance(share, dict):
        return "🔗", "分享", ""
    kind = str(share.get("kind") or "")
    icon, label = {
        "article": ("📄", "公众号文章"),
        "channels": ("📺", "视频号"),
        "link": ("🔗", "分享链接"),
    }.get(kind, ("🔗", "分享"))
    raw_url = str(share.get("url") or "").strip()
    url = raw_url if raw_url.startswith(("http://", "https://")) else ""
    return icon, label, url


def _moment_summary_badge(post: dict) -> str:
    """Compact media/share badge shown on each feed item line."""
    media = [m for m in (post.get("media") or []) if isinstance(m, dict)]
    share = post.get("share") if isinstance(post.get("share"), dict) else None
    if media:
        videos = sum(1 for m in media if m.get("kind") == "video")
        if videos:
            return "🎬 视频"
        return f"🖼 {len(media)}图"
    if share:
        icon, label, _ = _share_meta(share)
        return f"{icon} {label}"
    return "💬 文字"


def _moment_snippet(post: dict, limit: int = 36) -> str:
    text = " ".join(str(post.get("text") or "").split())
    if text:
        return _short(text, limit)
    share = post.get("share") if isinstance(post.get("share"), dict) else None
    if share and (stitle := str(share.get("title") or "").strip()):
        return _short(stitle, limit)
    media = [m for m in (post.get("media") or []) if isinstance(m, dict)]
    if media:
        if any(m.get("kind") == "video" for m in media):
            return "[视频]"
        return f"[{len(media)} 张图片]"
    return "[动态]"


class MomentsMixin:
    """WeChat Moments timeline & album browsing. Mixed into Bridge."""

    def _new_moment_session(
        self, *, author: str = "", author_label: str = "", from_contact: str = "",
    ) -> str:
        while len(self._moment_sessions) >= 40:
            self._moment_sessions.pop(next(iter(self._moment_sessions)))
        sid = secrets.token_hex(6)
        self._moment_sessions[sid] = {
            "author": author,
            "author_label": author_label,
            "from_contact": from_contact,
            "cursors": [None],
            "page": 0,
        }
        return sid

    def _moments_web_url(self, *, author: str = "", moment_id: str = "") -> str | None:
        cw = getattr(self, "call_web", None)
        if cw is None:
            return None
        return cw.moments_link(author=author, moment_id=moment_id)

    async def _moment_person_name(self, uid: str | None, fallback: str | None = None) -> str:
        uid_s = str(uid or "").strip()
        fb = str(fallback or "").strip()
        if uid_s and uid_s == self._self_wxid:
            return "我"
        if uid_s and not is_group_id(uid_s):
            remark, nick = await self._contact_names(uid_s)
            if remark or nick:
                return remark or nick
        return fb or uid_s or "未知用户"

    # --- list & detail views ------------------------------------------------------
    async def _render_moments_list(
        self, sid: str, *, page: int | None = None, refresh: bool = False, note: str = "",
    ) -> tuple[str, list]:
        st = self._moment_sessions.get(sid)
        if not st:
            sid = self._new_moment_session()
            st = self._moment_sessions[sid]

        if page is not None:
            st["page"] = max(0, min(int(page), len(st["cursors"]) - 1))
        cur_page = int(st["page"])
        before = st["cursors"][cur_page] if cur_page < len(st["cursors"]) else None
        author = str(st.get("author") or "")
        author_label = str(st.get("author_label") or "")
        from_contact = str(st.get("from_contact") or "")

        data = await self.wx.moments(
            author=author or None,
            before=before,
            limit=MOMENTS_PAGE_SIZE,
            refresh=refresh,
        )
        items: list[dict] = data.get("items") or []
        nxt = data.get("next")
        notice = str(data.get("notice") or "").strip()
        if nxt:
            if len(st["cursors"]) == cur_page + 1:
                st["cursors"].append(nxt)
            else:
                st["cursors"][cur_page + 1] = nxt
        else:
            del st["cursors"][cur_page + 1:]

        if author:
            who = author_label or await self._moment_person_name(author)
            st["author_label"] = who
            header = f"📸 <b>{_esc(who)}的朋友圈</b>"
        else:
            header = "🌸 <b>微信朋友圈</b>"
        if cur_page > 0:
            header += f"（第 {cur_page + 1} 页）"

        lines = [header]
        buttons: list = []
        if web_url := self._moments_web_url(author=author):
            buttons.append([Button.url("📸 在 Mini App 浏览相册" if author else "🌸 在 Mini App 浏览朋友圈", web_url)])
        if not items:
            lines += ["", "暂无可展示的朋友圈动态。"]
        else:
            lines.append("")
            for idx, post in enumerate(items, 1):
                pid = str(post.get("id") or "")
                pname = await self._moment_person_name(post.get("author"), post.get("authorName"))
                when = ago(post.get("createdAt")) or _fmt_moment_time(post.get("createdAt"))
                badge = _moment_summary_badge(post)
                likes_n = len(post.get("likes") or [])
                comments_n = len(post.get("comments") or [])
                stats = []
                if likes_n:
                    stats.append(f"❤️ {likes_n}")
                if comments_n:
                    stats.append(f"💬 {comments_n}")
                meta = " · ".join(x for x in (when, badge, *stats) if x)
                snip = _moment_snippet(post, 42)
                lines.append(f"{idx}. <b>{_esc(pname)}</b> · {meta}")
                lines.append(f"   {_fmt_wx_text(snip)}")
                if pid:
                    btn_who = f"{_short(pname, 8)}：" if not author else ""
                    buttons.append([Button.inline(
                        f"{idx}. {btn_who}{_short(snip, 20)}",
                        self._make_ui_token({"action": "mm_view", "mid": pid, "sid": sid}),
                    )])

        if notice:
            lines += ["", f"<i>{_esc(notice)}</i>"]
        if note:
            lines += ["", note]

        nav: list = []
        if cur_page > 0:
            nav.append(Button.inline("⬅️ 上一页", self._make_ui_token({"action": "mm_list", "sid": sid, "page": cur_page - 1})))
        if nxt:
            nav.append(Button.inline("下一页 ➡️", self._make_ui_token({"action": "mm_list", "sid": sid, "page": cur_page + 1})))
        if nav:
            buttons.append(nav)

        ctrl = [Button.inline("🔄 刷新", self._make_ui_token({
            "action": "mm_list", "sid": sid, "page": cur_page, "refresh": True,
        }))]
        if from_contact:
            ctrl.append(Button.inline("↩️ 返回资料卡", self._make_ui_token({"action": "ct_refresh", "wx_id": from_contact})))
        elif author:
            ctrl.append(Button.inline("🌸 全部动态", self._make_ui_token({"action": "mm_feed"})))
        elif self._self_wxid:
            ctrl.append(Button.inline("👤 我的朋友圈", self._make_ui_token({"action": "mm_mine"})))
        buttons.append(ctrl)
        return "\n".join(lines), buttons

    async def _render_moment_detail(
        self, moment_id: str, *, sid: str = "", refresh: bool = False, note: str = "",
    ) -> tuple[str, list]:
        post = await self.wx.moment(moment_id, refresh=refresh)
        pid = str(post.get("id") or moment_id)
        author_id = str(post.get("author") or "")
        author_name = await self._moment_person_name(author_id, post.get("authorName"))
        when_abs = _fmt_moment_time(post.get("createdAt"))
        when_rel = ago(post.get("createdAt"))
        time_line = f"{when_abs}（{when_rel}）" if (when_abs and when_rel) else (when_abs or when_rel)

        lines = [f"🌸 <b>{_esc(author_name)}</b>"]
        if time_line:
            lines.append(f"🕒 {time_line}")

        text = str(post.get("text") or "").strip()
        if text:
            clipped = text if len(text) <= 1500 else text[:1500] + "…"
            lines += ["", _fmt_wx_text(clipped)]

        if loc_str := _format_location(post.get("location")):
            lines += ["", f"📍 {_esc(loc_str)}"]

        share_url = ""
        share = post.get("share") if isinstance(post.get("share"), dict) else None
        if share:
            sicon, slabel, share_url = _share_meta(share)
            stitle = str(share.get("title") or "").strip()
            ssrc = str(share.get("source") or "").strip()
            sline = f"{sicon} <b>{slabel}</b>" + (f"：{_fmt_wx_text(_short(stitle, 160))}" if stitle else "")
            if ssrc:
                sline += f"\n来源：{_esc(ssrc)}"
            if share_url:
                sline += f"\n<code>{_esc(_short(share_url, 160))}</code>"
            lines += ["", sline]

        media = [m for m in (post.get("media") or []) if isinstance(m, dict)]
        has_video = any(m.get("kind") == "video" for m in media)
        if media:
            if has_video:
                dur = next((m.get("durationSeconds") for m in media if m.get("durationSeconds")), None)
                dur_str = f"（{_format_duration(int(round(float(dur))))}）" if dur else ""
                lines += ["", f"🎬 <b>视频动态</b>{dur_str}"]
            else:
                lines += ["", f"🖼 <b>共 {len(media)} 张图片</b>"]

        likes = [lk for lk in (post.get("likes") or []) if isinstance(lk, dict)]
        if likes:
            like_names = [await self._moment_person_name(lk.get("user"), lk.get("name")) for lk in likes[:15]]
            tail = f" 等 {len(likes)} 人" if len(likes) > 15 else (f"（共 {len(likes)} 人）" if len(likes) > 3 else "")
            lines += ["", f"❤️ {'、'.join(_esc(n) for n in like_names)}{tail}"]

        comments = [cm for cm in (post.get("comments") or []) if isinstance(cm, dict)]
        if comments:
            lines += ["", f"💬 <b>评论（{len(comments)} 条）</b>"]
            for cm in comments[:15]:
                who = await self._moment_person_name(cm.get("user"), cm.get("name"))
                reply_to = cm.get("replyTo") if isinstance(cm.get("replyTo"), dict) else None
                if reply_to and reply_to.get("user"):
                    target = await self._moment_person_name(reply_to.get("user"))
                    head = f"<b>{_esc(who)}</b> 回复 <b>{_esc(target)}</b>"
                else:
                    head = f"<b>{_esc(who)}</b>"
                body_parts: list[str] = []
                if ctext := str(cm.get("text") or "").strip():
                    body_parts.append(_fmt_wx_text(_short(ctext, 180)))
                if img_n := int(cm.get("imageCount") or 0):
                    body_parts.append(f"[图片×{img_n}]" if img_n > 1 else "[图片]")
                if cm.get("stickers"):
                    body_parts.append("[表情]")
                body = " ".join(body_parts) or "…"
                lines.append(f"• {head}：{body}")
            if len(comments) > 15:
                lines.append(f"（仅展示前 15 条，共 {len(comments)} 条）")

        if note:
            lines += ["", note]

        buttons: list = []
        if web_url := self._moments_web_url(moment_id=pid):
            buttons.append([Button.url("🌸 在 Mini App 查看动态", web_url)])
        if share_url:
            buttons.append([Button.url("🔗 打开链接", share_url)])
        if media:
            media_label = "🎬 发送视频" if has_video else f"🖼 查看全部图片（{len(media)} 张）"
            buttons.append([Button.inline(media_label, self._make_ui_token({
                "action": "mm_media", "mid": pid, "sid": sid,
            }))])

        nav_row = [Button.inline("🔄 刷新", self._make_ui_token({
            "action": "mm_view", "mid": pid, "sid": sid, "refresh": True,
        }))]
        if sid:
            nav_row.append(Button.inline("⬅️ 返回列表", self._make_ui_token({"action": "mm_list", "sid": sid})))
        else:
            nav_row.append(Button.inline("🌸 朋友圈列表", self._make_ui_token({"action": "mm_feed"})))
        buttons.append(nav_row)
        return "\n".join(lines), buttons

    async def _send_moment_media(self, chat_id: int, reply_to: int | None, moment_id: str) -> tuple[int, str]:
        """Download and deliver a post's photos or video into `chat_id`. Returns `(sent_count, error_note)`."""
        post = await self.wx.moment(moment_id)
        media = [m for m in (post.get("media") or []) if isinstance(m, dict)]
        if not media:
            return 0, "这条动态没有图片或视频。"
        author_name = await self._moment_person_name(post.get("author"), post.get("authorName"))
        total = len(media)
        sent = 0
        errs: list[str] = []
        max_bytes = getattr(self, "_wx_to_tg_max_media", 50 * 1024 * 1024)

        for pos, item in enumerate(media, 1):
            idx = int(item.get("index", pos - 1))
            kind = str(item.get("kind") or "image")
            try:
                data, mime = await self.wx.moment_media(moment_id, idx, variant="full")
            except WeChatError as e:
                errs.append(f"第 {pos} 项：{_moment_api_error(e)}")
                continue
            if len(data) > max_bytes:
                errs.append(f"第 {pos} 项超出传输大小限制")
                continue
            ext = _ext(mime)
            if ext == ".bin":
                ext = ".mp4" if kind == "video" else ".jpg"
            buf = io.BytesIO(data)
            buf.name = f"moment-{moment_id}-{idx}{ext}"
            cap = f"🌸 <b>{_esc(author_name)}</b> 的朋友圈" + (f"（{pos}/{total}）" if total > 1 else "")
            kw: dict = {
                "caption": cap,
                "parse_mode": "html",
                "reply_to": reply_to,
            }
            if kind == "video" or mime.startswith("video/"):
                kw["supports_streaming"] = True
                if mime.startswith("video/"):
                    kw["mime_type"] = mime
            try:
                await self.bot.send_file(chat_id, buf, **kw)
                sent += 1
            except BotApiFileTooBigError:
                errs.append(f"第 {pos} 项超过 Bot API 上传大小限制")
            except errors.RPCError:
                buf2 = io.BytesIO(data)
                buf2.name = buf.name
                kw["force_document"] = True
                kw.pop("supports_streaming", None)
                try:
                    await self.bot.send_file(chat_id, buf2, **kw)
                    sent += 1
                except Exception as e2:
                    errs.append(f"第 {pos} 项发送失败：{type(e2).__name__}")
        return sent, "；".join(errs)

    # --- commands -----------------------------------------------------------------
    async def cmd_moments(self, event, arg: str = "") -> None:
        """Private `/moments [好友名 | wxid | me | 动态ID]` command (alias `/pyq`)."""
        raw = (arg or "").strip()
        try:
            if not raw:
                sid = self._new_moment_session()
                text, buttons = await self._render_moments_list(sid)
                await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
                return

            low = raw.lower()
            if low in ("help", "?", "帮助"):
                await event.reply(
                    "🌸 <b>微信朋友圈浏览说明</b>\n\n"
                    "• <code>/moments</code> — 浏览朋友圈最新动态（别名 <code>/pyq</code>）\n"
                    "• <code>/moments me</code> — 查看我自己的朋友圈相册\n"
                    "• <code>/moments 好友名或微信号</code> — 查看指定好友的朋友圈相册\n"
                    "• <code>/moments 动态ID</code> — 查看指定动态的完整内容、点赞与评论\n\n"
                    "💡 在好友单聊中直接发送 <code>/moments</code> 或点 <code>/contact</code> 卡片上的「📸 朋友圈」也能直接查看 TA 的相册。",
                    parse_mode="html",
                )
                return

            if raw.isdigit() and len(raw) >= 10:
                text, buttons = await self._render_moment_detail(raw)
                await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
                return

            if low in _SELF_TOKENS:
                self_id = await self._resolve_self_wxid()
                if not self_id:
                    await event.reply("⚠️ 暂时还不知道你自己的微信号，发一条消息后再试 <code>/moments me</code>。", parse_mode="html")
                    return
                sid = self._new_moment_session(author=self_id, author_label="我")
                text, buttons = await self._render_moments_list(sid)
                await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
                return

            # Direct wxid / contact lookup
            if raw.startswith("wxid_"):
                name = await self._moment_person_name(raw)
                sid = self._new_moment_session(author=raw, author_label=name)
                text, buttons = await self._render_moments_list(sid)
                await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
                return

            cands = await self.wx.search_contacts(raw, limit=8, relation="friend")
            cands = [c for c in cands if isinstance(c, dict) and c.get("id") and not is_group_id(str(c["id"]))]
            if not cands:
                await event.reply(
                    f"没有找到匹配「<b>{_esc(raw)}</b>」的微信好友。\n\n"
                    "💡 发送 <code>/moments</code> 浏览全部动态，或换个好友备注/昵称重试。",
                    parse_mode="html",
                )
                return
            if len(cands) == 1:
                cid = str(cands[0]["id"])
                cname = cands[0].get("displayName") or cands[0].get("remark") or cands[0].get("nickname") or cid
                sid = self._new_moment_session(author=cid, author_label=cname)
                text, buttons = await self._render_moments_list(sid)
                await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
                return

            lines = [f"🔍 找到 {len(cands)} 位匹配「<b>{_esc(raw)}</b>」的好友，请选择要查看谁的朋友圈：", ""]
            buttons = []
            for c in cands:
                cid = str(c["id"])
                cname = c.get("displayName") or c.get("remark") or c.get("nickname") or cid
                lines.append(f"• <b>{_esc(cname)}</b> — <code>{_esc(cid)}</code>")
                buttons.append([Button.inline(
                    f"📸 {_short(cname, 22)}",
                    self._make_ui_token({"action": "mm_album", "author": cid, "label": cname}),
                )])
            await event.reply("\n".join(lines), parse_mode="html", buttons=buttons, link_preview=False)
        except WeChatError as e:
            await event.reply(f"⚠️ 读取朋友圈失败：{_esc(_moment_api_error(e))}", parse_mode="html")

    async def cmd_chat_moments(self, chat_id: int, reply_to: int | None, wx_id: str) -> None:
        """`/moments` (alias `/pyq`) inside a bridged chat: open that friend's Moments album."""
        async def say(text: str, buttons=None) -> None:
            await self.bot.send_message(
                chat_id, text, parse_mode="html", buttons=buttons, reply_to=reply_to, link_preview=False,
            )

        if not self.wx_ready:
            await say("🔐 微信尚未登录，登录后再查看朋友圈。")
            return
        if is_group_id(wx_id):
            await say("👥 这是微信群聊，没有群朋友圈。请私聊机器人发送 <code>/moments</code> 浏览朋友圈，或在好友单聊里使用。")
            return
        try:
            name = await self._moment_person_name(wx_id)
            sid = self._new_moment_session(author=wx_id, author_label=name)
            text, buttons = await self._render_moments_list(sid)
        except WeChatError as e:
            await say(f"⚠️ 读取朋友圈失败：{_esc(_moment_api_error(e))}")
            return
        await say(text, buttons)

    # --- UI callbacks (`mm_*`) ----------------------------------------------------
    async def on_moment_ui(self, event, payload: dict) -> None:
        if not self.wx_ready:
            await event.answer("微信还没有登录，请先 /wxlogin", alert=True)
            return
        action = str(payload.get("action") or "")
        handler = {
            "mm_feed": self._ui_mm_feed,
            "mm_mine": self._ui_mm_mine,
            "mm_album": self._ui_mm_album,
            "mm_list": self._ui_mm_list,
            "mm_view": self._ui_mm_view,
            "mm_media": self._ui_mm_media,
        }.get(action)
        if handler is None:
            await event.answer()
            return
        try:
            await handler(event, payload)
        except WeChatError as e:
            await self._edit_ui_msg(event, f"⚠️ 读取朋友圈失败：{_esc(_moment_api_error(e))}")
            await event.answer("操作失败")
        except Exception as e:
            log.exception("Moments action %s failed", action)
            await self._edit_ui_msg(event, f"⚠️ 读取朋友圈失败：{_esc(type(e).__name__)}")
            await event.answer("操作失败")

    async def _ui_mm_feed(self, event, _p: dict) -> None:
        await event.answer()
        sid = self._new_moment_session()
        text, buttons = await self._render_moments_list(sid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_mm_mine(self, event, _p: dict) -> None:
        self_id = await self._resolve_self_wxid()
        if not self_id:
            await event.answer("暂时无法识别自己的微信号", alert=True)
            return
        await event.answer()
        sid = self._new_moment_session(author=self_id, author_label="我")
        text, buttons = await self._render_moments_list(sid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_mm_album(self, event, p: dict) -> None:
        await event.answer("正在读取朋友圈…")
        author = str(p["author"])
        label = str(p.get("label") or "") or await self._moment_person_name(author)
        from_contact = str(p.get("from_contact") or "")
        sid = self._new_moment_session(author=author, author_label=label, from_contact=from_contact)
        text, buttons = await self._render_moments_list(sid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_mm_list(self, event, p: dict) -> None:
        refresh = bool(p.get("refresh"))
        await event.answer("正在刷新…" if refresh else None)
        sid = str(p.get("sid") or "")
        page = p.get("page")
        text, buttons = await self._render_moments_list(
            sid, page=int(page) if page is not None else None, refresh=refresh,
        )
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_mm_view(self, event, p: dict) -> None:
        refresh = bool(p.get("refresh"))
        await event.answer("正在刷新…" if refresh else None)
        text, buttons = await self._render_moment_detail(
            str(p["mid"]), sid=str(p.get("sid") or ""), refresh=refresh,
        )
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_mm_media(self, event, p: dict) -> None:
        await event.answer("正在获取朋友圈媒体…")
        mid = str(p["mid"])
        sid = str(p.get("sid") or "")
        chat_id = getattr(event, "chat_id", None) or self.owner_id
        reply_to = _cb_msg_id(event)
        if chat_id is None:
            await self._edit_ui_msg(event, "⚠️ 无法确定发送目标，请重新打开动态。")
            return
        sent, err = await self._send_moment_media(int(chat_id), reply_to, mid)
        if err:
            note = f"⚠️ 已发送 {sent} 项；部分失败：{_esc(err)}" if sent else f"⚠️ 获取媒体失败：{_esc(err)}"
            text, buttons = await self._render_moment_detail(mid, sid=sid, note=note)
            await self._edit_ui_msg(event, text, buttons)

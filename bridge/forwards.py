"""Forwarding WeChat messages from Telegram (`POST /v1/accounts/{a}/forwards` in agent-wechat >= 3.9.0).

Supports `/fwd` (alias `/forward`) inside any bridged Telegram group or forum topic:
- Reply to a message with `/fwd` to open the picker pre-selecting that message (1 tap to forward, or check more).
- Reply with `/fwd <target> [| 留言]` (e.g. `/fwd 文件传输助手 | 请核对`) to forward immediately when unambiguous.
- Send `/fwd [N] [target] [| 留言]` without replying to pick from recent messages (or pre-select the latest `N`).
- Toggle between `📦 合并转发` (`49/19` chat-history record) and `📤 逐条转发` (`separate`), with safe idempotency keys.
"""
from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict
from datetime import datetime
import hashlib
import html
import logging
import secrets
import time

from telethon import Button, types, utils

from .contacts import CONTACT_ERRORS
from .emojis import replace_wx_emojis
from .formatting import MEDIA_REASONS, _clip_text, _is_official_account, _is_openim, quote_msg_summary
from .groups import GROUP_ERRORS
from .store import Store
from .wechat import (
    APP,
    APP_BIG_XML,
    APP_FORWARDED,
    CONTACT_CARD,
    KEFU_CARD,
    OP_DONE,
    OP_OK,
    WeChatError,
    can_combine_message,
    can_forward_message,
    is_group_id,
)

log = logging.getLogger("forwards")

FWD_MSG_PAGE = 8
FWD_DEST_PAGE = 8
FWD_MAX_ITEMS = 100
_SKIP_DEST_IDS = frozenset({"weixin", "fmessage", "medianote", "floatbottle", "newsapp", "qqmail", "qmessage"})
_FILEHELPER_ALIASES = frozenset({"filehelper", "fh", "文件传输助手", "传输助手", "助手"})
_HERE_ALIASES = frozenset({"here", "current", ".", "本群", "当前", "当前会话", "本会话"})


def _esc(s: object) -> str:
    return html.escape(str(s or ""), quote=False)


def _digest(*parts: object) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def _normalize_fwd_text_hash(text: str | None) -> str:
    s = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not s:
        return ""
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:32]


def _extract_tg_msg_date(obj: object) -> int:
    d = getattr(obj, "date", None)
    if isinstance(d, datetime):
        return int(d.timestamp())
    if isinstance(d, (int, float)) and not isinstance(d, bool):
        return int(d)
    return 0


def _extract_tg_media_uid(msg: object) -> str:
    """Stable cross-forward Telegram media identifier (`file_unique_id` for Bot API, `photo/doc` id for Telethon)."""
    if uid := getattr(msg, "_media_uid", ""):
        return str(uid)
    media = getattr(msg, "media", None)
    if media is None:
        return ""
    if isinstance(media, types.MessageMediaPhoto):
        photo = getattr(media, "photo", None)
        pid = getattr(photo, "id", None)
        if pid is not None:
            return f"photo:{pid}"
    if isinstance(media, types.MessageMediaDocument):
        doc = getattr(media, "document", None)
        did = getattr(doc, "id", None)
        if did is not None:
            return f"doc:{did}"
    if uid := getattr(media, "unique_id", None):
        return f"uid:{uid}"
    return ""


def _extract_tg_fwd_info(msg: object) -> dict | None:
    """Extract normalized Telegram native-forward metadata from Telethon `MessageFwdHeader` or Bot API `fwd_from`."""
    fwd = getattr(msg, "fwd_from", None)
    if fwd is None:
        return None
    fwd_date = _extract_tg_msg_date(fwd)
    origin_type = str(getattr(fwd, "origin_type", "") or "")
    from_user_id = getattr(fwd, "from_user_id", None)
    from_chat_id = getattr(fwd, "from_chat_id", None)
    direct_msg_id = getattr(fwd, "saved_from_msg_id", None) or getattr(fwd, "channel_post", None)
    from_name = getattr(fwd, "from_name", None)

    if from_user_id is None and from_chat_id is None:
        from_id = getattr(fwd, "from_id", None)
        if isinstance(from_id, types.PeerUser):
            from_user_id = int(from_id.user_id)
        elif isinstance(from_id, (types.PeerChannel, types.PeerChat)):
            from_chat_id = int(utils.get_peer_id(from_id))
        elif isinstance(from_id, int):
            from_user_id = from_id
    if from_chat_id is None:
        saved_peer = getattr(fwd, "saved_from_peer", None)
        if saved_peer is not None:
            try:
                from_chat_id = int(utils.get_peer_id(saved_peer))
            except Exception:
                from_chat_id = None

    if not origin_type:
        if from_user_id is not None:
            origin_type = "user"
        elif from_name:
            origin_type = "hidden_user"
        elif from_chat_id is not None:
            origin_type = "channel" if direct_msg_id else "chat"
        else:
            origin_type = "unknown"

    return {
        "date": fwd_date,
        "origin_type": origin_type,
        "from_user_id": int(from_user_id) if from_user_id is not None else None,
        "from_chat_id": int(from_chat_id) if from_chat_id is not None else None,
        "direct_msg_id": int(direct_msg_id) if direct_msg_id is not None else None,
        "from_name": str(from_name) if from_name else None,
    }


def _msg_ts(val: object) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        f = float(val)
        return f / 1000.0 if f > 10_000_000_000 else f
    if isinstance(val, str) and val.strip():
        s = val.strip()
        if s.isdigit():
            f = float(s)
            return f / 1000.0 if f > 10_000_000_000 else f
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _chronological_messages(items: list[dict]) -> list[dict]:
    """Order `thread_messages` oldest -> newest regardless of whether daemon returned newest-first."""
    if len(items) < 2:
        return list(items)
    t0 = _msg_ts(items[0].get("createdAt"))
    tn = _msg_ts(items[-1].get("createdAt"))
    seq = list(reversed(items)) if (t0 > 0 and tn > 0 and t0 > tn) else list(items)
    if any(_msg_ts(m.get("createdAt")) > 0 for m in seq):
        seq = [m for _, m in sorted(enumerate(seq), key=lambda p: (_msg_ts(p[1].get("createdAt")), p[0]))]
    return seq


def _why_unforwardable(msg: dict | None) -> str:
    if not isinstance(msg, dict):
        return "找不到对应的微信消息记录"
    if msg.get("recall"):
        return "该消息已被撤回，无法转发"
    t = msg.get("type")
    if t == 34:
        return "微信不支持原样转发语音条消息"
    if t == 50:
        return "通话记录不支持转发"
    if t == 66 or (
        t in (CONTACT_CARD, KEFU_CARD)
        and isinstance(msg.get("summary"), dict)
        and msg["summary"].get("cardKind") == "wecom"
    ):
        return "企业微信名片不支持转发"
    if isinstance(t, int) and t >= 10000:
        return "系统提示消息不支持转发"
    return "该类型微信消息暂不支持转发"


def _forward_err_text(code: str | None) -> str:
    c = str(code or "unknown").strip() or "unknown"
    zh = MEDIA_REASONS.get(c) or GROUP_ERRORS.get(c) or CONTACT_ERRORS.get(c)
    if zh and zh != c:
        return f"{zh}（{c}）"
    return zh or c


def parse_fwd_arg(arg: str) -> dict:
    """Parse `[combine|separate|合并|逐条] [N] [target_query] [| note]`."""
    raw = (arg or "").strip()
    if "|" in raw:
        left, _, note = raw.partition("|")
    elif "｜" in raw:
        left, _, note = raw.partition("｜")
    else:
        left, note = raw, ""
    tokens = left.strip().split()
    forced_mode: str | None = None
    count: int | None = None

    if tokens and tokens[0].lower() in ("combine", "merge", "合并", "合并转发"):
        forced_mode = "combine"
        tokens = tokens[1:]
    elif tokens and tokens[0].lower() in ("separate", "single", "逐条", "逐条转发", "原样"):
        forced_mode = "separate"
        tokens = tokens[1:]

    if tokens and tokens[0].isdigit():
        n = int(tokens[0])
        if 1 <= n <= FWD_MAX_ITEMS:
            count = n
            tokens = tokens[1:]

    return {
        "mode": forced_mode,
        "count": count,
        "target": " ".join(tokens).strip(),
        "note": note.strip(),
    }


class ForwardsMixin:
    """Interactive & shortcut WeChat message forwarding (`/fwd`, `/forward`). Mixed into `Bridge`."""

    def _fwd_store(self) -> OrderedDict[str, dict]:
        store = getattr(self, "_fwd_picks", None)
        if store is None:
            store = OrderedDict()
            self._fwd_picks = store
        return store

    def _new_fwd_pick(self, data: dict) -> str:
        picks = self._fwd_store()
        while len(picks) >= 100:
            picks.popitem(last=False)
        pid = secrets.token_hex(5)
        while pid in picks:
            pid = secrets.token_hex(5)
        picks[pid] = data
        return pid

    async def _self_display_name(self) -> str:
        if self._self_wxid:
            if cached := self._known_remark(self._self_wxid):
                return cached
            try:
                ct = await self.wx.contact(self._self_wxid)
                name = str(ct.get("nickname") or ct.get("displayName") or "").strip()
                if name:
                    return name
            except Exception:
                pass
        return "我"

    async def _fwd_sender_name(self, thread_id: str, thread_title: str, msg: dict, self_name: str) -> tuple[str, str]:
        """Return `(ui_label, card_sender_name)` for a stored WeChat message."""
        sender_id = str(msg.get("senderId") or "").strip()
        outgoing = msg.get("direction") == "outgoing" or (bool(self._self_wxid) and sender_id == self._self_wxid)
        if outgoing:
            return "我", (self_name or "我")
        if is_group_id(thread_id) and sender_id:
            name = self.names.get((thread_id, sender_id)) or self._known_remark(sender_id) or ""
            if not name:
                try:
                    for m in await self.wx.group_members(thread_id):
                        uid = str(m.get("id") or m.get("username") or "").strip()
                        if uid:
                            lbl = (
                                str(m.get("remark") or "").strip()
                                or str(m.get("roomDisplayName") or "").strip()
                                or str(m.get("displayName") or "").strip()
                                or str(m.get("nickname") or "").strip()
                            )
                            if lbl and lbl != uid:
                                self.names.setdefault((thread_id, uid), lbl)
                    name = self.names.get((thread_id, sender_id)) or ""
                except Exception:
                    name = ""
            resolved = name or sender_id
            return resolved, resolved
        name = self._known_remark(thread_id) or thread_title or sender_id or thread_id
        return name, name

    async def _load_fwd_messages(
        self, thread_id: str, thread_title: str, *, anchor_msg: dict | None = None, limit: int = 32,
    ) -> list[dict]:
        try:
            raw_list = await self.wx.thread_messages(thread_id, limit=limit)
        except WeChatError:
            raw_list = []
        ordered = _chronological_messages([m for m in raw_list if isinstance(m, dict)])
        seen_ids = {str(m.get("id") or "") for m in ordered if m.get("id")}
        if anchor_msg and anchor_msg.get("id") and str(anchor_msg["id"]) not in seen_ids:
            ordered = _chronological_messages([anchor_msg, *ordered])

        self_name = await self._self_display_name()
        entries: list[dict] = []
        for m in ordered:
            mid = str(m.get("id") or "").strip()
            if not mid or not can_forward_message(m):
                continue
            ui_sender, card_sender = await self._fwd_sender_name(thread_id, thread_title, m, self_name)
            summary_txt = replace_wx_emojis(quote_msg_summary(m)).strip()
            one_line = " ".join(summary_txt.split()) or "[消息]"
            entries.append({
                "id": mid,
                "serverId": Store._norm_id(m.get("serverId")) or "",
                "senderId": str(m.get("senderId") or (self._self_wxid if m.get("direction") == "outgoing" else "")),
                "uiSender": ui_sender,
                "senderName": card_sender,
                "preview": one_line,
                "combinable": can_combine_message(m),
                "type": m.get("type"),
                "appMessageType": m.get("appMessageType"),
                "createdAt": m.get("createdAt"),
            })
        return entries

    def _is_valid_fwd_dest(self, tid: str, raw: dict | None = None) -> bool:
        if not tid or len(tid) > 256 or any(ch.isspace() for ch in tid):
            return False
        if tid in _SKIP_DEST_IDS or tid.endswith("@stranger"):
            return False
        if tid == "filehelper":
            return True
        if _is_official_account(raw or tid):
            return False
        cls = (raw or {}).get("classification") or {}
        if cls.get("category") == "system":
            return False
        return True

    async def _resolve_exact_fwd_dest(self, target_q: str, source_thread: str, source_title: str) -> dict | None:
        q = target_q.strip()
        if not q:
            return None
        ql = q.lower()
        if ql in _FILEHELPER_ALIASES or q in _FILEHELPER_ALIASES:
            return {"id": "filehelper", "name": "文件传输助手", "kind": "direct"}
        if ql in _HERE_ALIASES or q in _HERE_ALIASES:
            return {
                "id": source_thread,
                "name": source_title or source_thread,
                "kind": "group" if is_group_id(source_thread) else "direct",
            }
        if " " not in q and (q.startswith("wxid_") or is_group_id(q) or _is_openim(q)):
            if not self._is_valid_fwd_dest(q):
                return None
            name = self._link_title(q) or self._known_remark(q)
            if not name:
                try:
                    th = await self.wx.thread(q)
                    name = str(th.get("displayName") or "").strip()
                except WeChatError:
                    if not is_group_id(q):
                        try:
                            ct = await self.wx.contact(q)
                            name = str(ct.get("displayName") or ct.get("remark") or ct.get("nickname") or "").strip()
                        except WeChatError:
                            pass
            return {"id": q, "name": name or q, "kind": "group" if is_group_id(q) else "direct"}
        return None

    async def _fwd_dest_candidates(
        self, query: str, source_thread: str, source_title: str, *, limit: int = 24,
    ) -> list[dict]:
        q = query.strip()
        ql = q.lower()
        out: list[dict] = []
        seen: set[str] = set()

        def push(tid: str, name: str, kind: str, raw: dict | None = None) -> None:
            if not tid or tid in seen or not self._is_valid_fwd_dest(tid, raw):
                return
            seen.add(tid)
            out.append({"id": tid, "name": (name or tid).strip(), "kind": kind})

        if not q:
            push("filehelper", "文件传输助手", "direct")
            push(source_thread, f"当前会话：{source_title or source_thread}", "group" if is_group_id(source_thread) else "direct")
            try:
                for t in await self.wx.list_threads(limit=30):
                    tid = str(t.get("id") or "").strip()
                    name = self._known_remark(tid) or str(t.get("displayName") or tid).strip()
                    push(tid, name, t.get("kind") or ("group" if is_group_id(tid) else "direct"), t)
                    if len(out) >= limit:
                        return out
            except WeChatError:
                pass
            try:
                for c in await self.wx.search_contacts("", limit=12, relation="friend"):
                    cid = str(c.get("id") or "").strip()
                    name = self._known_remark(cid) or str(c.get("displayName") or c.get("remark") or c.get("nickname") or cid)
                    push(cid, name, "direct", c)
                    if len(out) >= limit:
                        break
            except WeChatError:
                pass
            return out[:limit]

        if ql in "filehelper" or q in "文件传输助手":
            push("filehelper", "文件传输助手", "direct")
        for c in await self._wx_search_candidates(q, limit=limit):
            if c.get("relation") == "non_contact":
                continue
            push(c["id"], c["name"], c.get("kind") or ("group" if is_group_id(c["id"]) else "direct"), c)
        return out[:limit]

    def _sync_auto_mode(self, pick: dict) -> None:
        selected_msgs = [m for m in pick["messages"] if m["id"] in pick["selected"]]
        if any(not m["combinable"] for m in selected_msgs):
            pick["mode"] = "separate"
            return
        if not pick.get("mode_manual"):
            pick["mode"] = "combine" if len(selected_msgs) > 1 else "separate"

    def _render_fwd_msgs_panel(self, pid: str, pick: dict) -> tuple[str, list[list]]:
        msgs: list[dict] = pick["messages"]
        sel: set[str] = pick["selected"]
        selected_msgs = [m for m in msgs if m["id"] in sel]
        mode = pick["mode"]
        mode_label = "📦 合并转发（聊天记录）" if mode == "combine" else "📤 逐条原样转发"

        lines = [
            f"📨 <b>转发微信消息</b>（来源：<b>{_esc(pick['source_title'])}</b>）",
            f"模式：<b>{mode_label}</b> · 已选 <b>{len(selected_msgs)}</b> 条",
        ]
        if pick.get("pre_dest"):
            lines.append(f"目标：<b>{_esc(pick['pre_dest']['name'])}</b>")
        elif pick.get("target_query"):
            lines.append(f"目标筛选：<code>{_esc(pick['target_query'])}</code>")
        if pick.get("note"):
            lines.append(f"附言：{_esc(_clip_text(pick['note'], 80))}")

        if selected_msgs:
            preview_rows = [
                f"  {idx}. {_esc(m['uiSender'])}: {_esc(_clip_text(m['preview'], 34))}"
                for idx, m in enumerate(selected_msgs[:5], 1)
            ]
            if len(selected_msgs) > 5:
                preview_rows.append(f"  … 共 {len(selected_msgs)} 条")
            lines.append("<blockquote>" + "\n".join(preview_rows) + "</blockquote>")
        else:
            lines.append("\n<i>请点按下方消息勾选要转发的内容：</i>")

        total_pages = max(1, (len(msgs) + FWD_MSG_PAGE - 1) // FWD_MSG_PAGE)
        page = max(0, min(int(pick.get("msg_page", total_pages - 1)), total_pages - 1))
        pick["msg_page"] = page
        start = page * FWD_MSG_PAGE
        page_items = list(enumerate(msgs[start:start + FWD_MSG_PAGE], start=start))

        buttons: list[list] = []
        for idx, m in page_items:
            mark = "☑️" if m["id"] in sel else "⬜"
            lbl = _clip_text(f"{mark} {m['uiSender']}: {m['preview']}", 38)
            buttons.append([Button.inline(lbl, f"fwdp:{pid}:t:{idx}".encode())])

        if total_pages > 1:
            nav_row = []
            if page > 0:
                nav_row.append(Button.inline("⬅️ 更早", f"fwdp:{pid}:mp:{page - 1}".encode()))
            nav_row.append(Button.inline(f"{page + 1}/{total_pages} 页", f"fwdp:{pid}:noop".encode()))
            if page + 1 < total_pages:
                nav_row.append(Button.inline("更新 ➡️", f"fwdp:{pid}:mp:{page + 1}".encode()))
            buttons.append(nav_row)

        toggle_label = "🔄 切换为：📤 逐条" if mode == "combine" else "🔄 切换为：📦 合并"
        ctrl_row = [Button.inline(toggle_label, f"fwdp:{pid}:mode".encode())]
        page_all_selected = bool(page_items) and all(m["id"] in sel for _, m in page_items)
        ctrl_row.append(Button.inline("🧹 取消本页" if page_all_selected else "☑️ 本页全选", f"fwdp:{pid}:all".encode()))
        if sel:
            ctrl_row.append(Button.inline("清空", f"fwdp:{pid}:clr".encode()))
        buttons.append(ctrl_row)

        n_sel = len(selected_msgs)
        if pick.get("pre_dest") and n_sel > 0:
            dname = _clip_text(pick["pre_dest"]["name"], 14)
            buttons.append([
                Button.inline(f"🚀 发送给 {dname}（{n_sel} 条）", f"fwdp:{pid}:go".encode()),
                Button.inline("🎯 换目标", f"fwdp:{pid}:next".encode()),
            ])
            buttons.append([Button.inline("❌ 取消", f"fwdp:{pid}:x".encode())])
        elif n_sel > 0:
            buttons.append([
                Button.inline(f"🎯 选目标会话（{n_sel} 条）", f"fwdp:{pid}:next".encode()),
                Button.inline("📁 发文件助手", f"fwdp:{pid}:fh".encode()),
            ])
            buttons.append([Button.inline("❌ 取消", f"fwdp:{pid}:x".encode())])
        else:
            buttons.append([Button.inline("❌ 取消", f"fwdp:{pid}:x".encode())])

        return "\n".join(lines), buttons

    def _render_fwd_dest_panel(self, pid: str, pick: dict) -> tuple[str, list[list]]:
        selected_msgs = [m for m in pick["messages"] if m["id"] in pick["selected"]]
        mode_label = "📦 合并转发" if pick["mode"] == "combine" else "📤 逐条转发"
        dests: list[dict] = pick.get("dests") or []

        lines = [
            "🎯 <b>选择转发目标会话</b>",
            f"已选 <b>{len(selected_msgs)}</b> 条 · 模式：<b>{mode_label}</b>",
        ]
        if pick.get("note"):
            lines.append(f"附言：{_esc(_clip_text(pick['note'], 80))}")
        if pick.get("target_query"):
            lines.append(f"筛选关键词：<code>{_esc(pick['target_query'])}</code>")
        if not dests:
            lines.append("\n⚠️ 没有找到匹配的可转发微信会话（可发 <code>/fwd 关键词</code> 重新搜索）。")
        else:
            lines.append("\n点选下方目标会话立即发送：")

        total_pages = max(1, (len(dests) + FWD_DEST_PAGE - 1) // FWD_DEST_PAGE)
        page = max(0, min(int(pick.get("dest_page", 0)), total_pages - 1))
        pick["dest_page"] = page
        start = page * FWD_DEST_PAGE
        page_dests = list(enumerate(dests[start:start + FWD_DEST_PAGE], start=start))

        buttons: list[list] = []
        for idx, d in page_dests:
            if d["id"] == "filehelper":
                icon = "📁"
            elif d["id"] == pick["source_thread"]:
                icon = "📍"
            elif d.get("kind") == "group" or is_group_id(d["id"]):
                icon = "👥"
            else:
                icon = "👤"
            buttons.append([Button.inline(f"{icon} {_clip_text(d['name'], 26)}", f"fwdp:{pid}:d:{idx}".encode())])

        if total_pages > 1:
            nav = []
            if page > 0:
                nav.append(Button.inline("⬅️ 上一页", f"fwdp:{pid}:dp:{page - 1}".encode()))
            nav.append(Button.inline(f"{page + 1}/{total_pages} 页", f"fwdp:{pid}:noop".encode()))
            if page + 1 < total_pages:
                nav.append(Button.inline("下一页 ➡️", f"fwdp:{pid}:dp:{page + 1}".encode()))
            buttons.append(nav)

        buttons.append([
            Button.inline("⬅️ 重选消息", f"fwdp:{pid}:back".encode()),
            Button.inline("❌ 取消", f"fwdp:{pid}:x".encode()),
        ])
        return "\n".join(lines), buttons

    async def cmd_forward(
        self,
        chat_id: int,
        reply_to: int | None,
        user_msg_id: int | None,
        reply_tg_id: int | None,
        thread_id: str,
        arg: str,
    ) -> None:
        """Handle `/fwd` and `/forward` inside a bridged Telegram group or forum topic."""
        async def say(text: str, buttons=None):
            return await self.bot.send_message(
                chat_id, text, parse_mode="html", reply_to=reply_to, buttons=buttons, link_preview=False,
            )

        if not self.wx_ready:
            await say("🔐 微信尚未登录，登录后再转发消息。")
            return

        parsed_arg = parse_fwd_arg(arg)
        source_title = self._link_title(thread_id)
        if not source_title:
            try:
                th = await self.wx.thread(thread_id)
                source_title = str(th.get("displayName") or "").strip()
            except WeChatError:
                pass
        source_title = source_title or thread_id

        anchor_msg: dict | None = None
        anchor_id = ""
        if reply_tg_id is not None:
            tg_side = "bot" if self.bot_only else "user"
            entry = self.store.wx_entry_for_tg(chat_id, reply_tg_id, side=tg_side)
            if not entry:
                await say("⚠️ 找不到被回复消息对应的微信记录（仅支持转发已同步到微信的消息）。")
                return
            r_thread, r_wx_msg, r_server = entry
            resolved = await self._resolve_wx_msg_id(chat_id, reply_tg_id, r_thread, r_wx_msg, r_server)
            if not resolved:
                await say("⚠️ 这条消息尚未拿到微信本地消息 ID，请稍后再试。")
                return
            try:
                anchor_msg = await self.wx.message(resolved)
            except WeChatError as e:
                await say(f"⚠️ 无法读取该微信消息：{_esc(_forward_err_text(e.code))}")
                return
            if not can_forward_message(anchor_msg):
                await say(f"⚠️ {_esc(_why_unforwardable(anchor_msg))}。")
                return
            anchor_id = str(anchor_msg["id"])

        exact_dest = await self._resolve_exact_fwd_dest(parsed_arg["target"], thread_id, source_title)

        # Direct 1-step shortcut: reply to a message + `/fwd <exact_dest> [| note]` (no count override)
        if anchor_msg is not None and exact_dest is not None and parsed_arg["count"] is None:
            mode = parsed_arg["mode"] or "separate"
            if mode == "combine" and not can_combine_message(anchor_msg):
                await say("⚠️ 微信名片仅支持逐条转发，不支持合并转发。")
                return
            entries = await self._load_fwd_messages(thread_id, source_title, anchor_msg=anchor_msg, limit=10)
            chosen = [m for m in entries if m["id"] == anchor_id]
            if not chosen:
                self_name = await self._self_display_name()
                ui_s, card_s = await self._fwd_sender_name(thread_id, source_title, anchor_msg, self_name)
                chosen = [{
                    "id": anchor_id,
                    "serverId": Store._norm_id(anchor_msg.get("serverId")) or "",
                    "senderId": str(anchor_msg.get("senderId") or ""),
                    "uiSender": ui_s,
                    "senderName": card_s,
                    "preview": replace_wx_emojis(quote_msg_summary(anchor_msg)).strip() or "[消息]",
                    "combinable": can_combine_message(anchor_msg),
                    "type": anchor_msg.get("type"),
                    "appMessageType": anchor_msg.get("appMessageType"),
                    "createdAt": anchor_msg.get("createdAt"),
                }]
            pick = {
                "chat_id": chat_id,
                "cmd_msg_id": user_msg_id,
                "cmd_bot_msg_id": reply_to,
                "panel_msg_id": None,
                "source_thread": thread_id,
                "source_title": source_title,
                "messages": chosen,
                "selected": {anchor_id},
                "mode": mode,
                "mode_manual": parsed_arg["mode"] is not None,
                "note": parsed_arg["note"],
                "target_query": "",
                "pre_dest": exact_dest,
                "dests": [exact_dest],
                "stage": "msgs",
                "idem_key": "",
                "idem_sig": "",
            }
            pid = self._new_fwd_pick(pick)
            sent = await say("⏳ 正在转发消息到微信…")
            pick["panel_msg_id"] = getattr(sent, "id", None)
            await self._execute_fwd_pick(
                pid, exact_dest, chat_id=chat_id, panel_msg_id=pick["panel_msg_id"], event=None,
            )
            return

        fetch_limit = max(32, min(FWD_MAX_ITEMS, (parsed_arg["count"] or 0) + 12))
        entries = await self._load_fwd_messages(thread_id, source_title, anchor_msg=anchor_msg, limit=fetch_limit)
        if not entries:
            await say("⚠️ 当前微信会话暂无可转发的消息记录（语音条、系统消息与已撤回消息不支持原样转发）。")
            return

        selected: set[str] = set()
        if anchor_id:
            selected.add(anchor_id)
            if parsed_arg["count"] and parsed_arg["count"] > 1:
                # Select anchor + up to count-1 subsequent messages (or latest if anchor is at the end)
                ids = [m["id"] for m in entries]
                if anchor_id in ids:
                    idx = ids.index(anchor_id)
                    window = ids[idx:idx + parsed_arg["count"]]
                    if len(window) < parsed_arg["count"]:
                        start_i = max(0, idx + 1 - parsed_arg["count"])
                        window = ids[start_i:idx + 1]
                    selected.update(window)
        elif parsed_arg["count"]:
            for m in entries[-parsed_arg["count"]:]:
                selected.add(m["id"])

        pre_dest = exact_dest
        dests: list[dict] = []
        if pre_dest is None and parsed_arg["target"]:
            dests = await self._fwd_dest_candidates(parsed_arg["target"], thread_id, source_title)
            if len(dests) == 1:
                pre_dest = dests[0]

        initial_page = (len(entries) - 1) // FWD_MSG_PAGE
        if anchor_id:
            for idx, m in enumerate(entries):
                if m["id"] == anchor_id:
                    initial_page = idx // FWD_MSG_PAGE
                    break

        forced_mode = parsed_arg["mode"]
        if forced_mode == "combine" and any(not m["combinable"] for m in entries if m["id"] in selected):
            forced_mode = "separate"

        pick = {
            "chat_id": chat_id,
            "cmd_msg_id": user_msg_id,
            "cmd_bot_msg_id": reply_to,
            "panel_msg_id": None,
            "source_thread": thread_id,
            "source_title": source_title,
            "messages": entries,
            "selected": selected,
            "mode": forced_mode or ("combine" if len(selected) > 1 else "separate"),
            "mode_manual": forced_mode is not None,
            "msg_page": initial_page,
            "dest_page": 0,
            "note": parsed_arg["note"],
            "target_query": "" if pre_dest else parsed_arg["target"],
            "pre_dest": pre_dest,
            "dests": dests,
            "stage": "msgs",
            "idem_key": "",
            "idem_sig": "",
        }
        self._sync_auto_mode(pick)
        pid = self._new_fwd_pick(pick)

        # Shortcut: `/fwd <N> <exact_dest> [| note]` -> execute immediately!
        if parsed_arg["count"] and exact_dest is not None and selected:
            sent = await say("⏳ 正在转发消息到微信…")
            pick["panel_msg_id"] = getattr(sent, "id", None)
            await self._execute_fwd_pick(
                pid, exact_dest, chat_id=chat_id, panel_msg_id=pick["panel_msg_id"], event=None,
            )
            return

        # If replied to a message AND passed a fuzzy target with multiple matches, jump straight to dest picker!
        if selected and parsed_arg["target"] and pre_dest is None and len(dests) > 1:
            pick["stage"] = "dest"
            text, buttons = self._render_fwd_dest_panel(pid, pick)
        else:
            text, buttons = self._render_fwd_msgs_panel(pid, pick)
        panel = await say(text, buttons=buttons)
        pick["panel_msg_id"] = getattr(panel, "id", None)

    async def _edit_fwd_panel(
        self, event, chat_id: int | None, panel_msg_id: int | None, text: str, buttons=None,
        *, source_thread: str | None = None,
    ) -> int | None:
        if event is not None and hasattr(event, "edit"):
            await self._edit_ui_msg(event, text, buttons=buttons)
            return panel_msg_id
        if chat_id is not None and panel_msg_id is not None:
            try:
                await self.bot.edit_message(chat_id, panel_msg_id, text, parse_mode="html",
                                            buttons=buttons, link_preview=False)
                return panel_msg_id
            except Exception:
                pass
        if chat_id is not None:
            top = self._topic_for(chat_id, source_thread) if source_thread else None
            sent = await self.bot.send_message(
                chat_id, text, parse_mode="html", buttons=buttons, link_preview=False,
                **({"reply_to": top} if top else {}),
            )
            return getattr(sent, "id", None)
        return None

    async def _delete_fwd_cmd_msg(self, chat_id: int | None, pick: dict) -> None:
        """Delete the user's `/fwd` command message after a successful forward."""
        if chat_id is None:
            return
        user_mid = pick.pop("cmd_msg_id", None)
        bot_mid = pick.pop("cmd_bot_msg_id", None)
        if not self.bot_only and user_mid is not None:
            user_client = getattr(self, "user", None)
            if user_client is not None and hasattr(user_client, "delete_messages"):
                try:
                    await user_client.delete_messages(chat_id, [user_mid])
                    return
                except Exception as e:
                    log.debug("Could not delete /fwd command %s via user client in %s: %s", user_mid, chat_id, e)
        del_mid = (
            bot_mid
            if bot_mid is not None
            else (user_mid if (self.bot_only or chat_id < -1000000000000) else None)
        )
        if del_mid is not None:
            try:
                await self.bot.delete_messages(chat_id, [del_mid])
            except Exception as e:
                log.info("Could not auto-delete /fwd command %s in %s: %s", del_mid, chat_id, e)

    async def _delete_fwd_panel(self, chat_id: int | None, panel_msg_id: int | None) -> bool:
        if chat_id is None or panel_msg_id is None:
            return False
        try:
            await self.bot.delete_messages(chat_id, [panel_msg_id])
            return True
        except Exception as e:
            log.debug("Could not delete /fwd panel %s in %s: %s", panel_msg_id, chat_id, e)
            return False

    async def _deliver_fwd_targets(self, dest_id: str, steps: list[dict]) -> int:
        """Deliver accepted `/fwd` messages directly to the destination Telegram chat (deduplicated with SSE)."""
        delivered = 0
        for step in steps:
            loc = Store._norm_id(step.get("localMessageId")) or ""
            if not loc:
                continue
            if self.store.seen_wx_msg(loc) or loc in self._delivering_wx_msgs:
                delivered += 1
                continue
            try:
                msg = await self.wx.message(loc)
            except WeChatError as e:
                log.debug("Forwarded message %s in %s not ready for direct fetch (%s); waiting for SSE", loc, dest_id, e.code)
                continue
            except Exception as e:
                log.debug("Could not fetch forwarded message %s in %s: %s", loc, dest_id, e)
                continue
            try:
                if await self._maybe_forward(msg, "local_send") or self.store.seen_wx_msg(loc):
                    delivered += 1
            except Exception as e:
                log.warning("Could not deliver forwarded message %s to target chat for %s: %s", loc, dest_id, e)
        return delivered

    def _apply_forward_result(
        self,
        pick: dict,
        dest: dict,
        ordered_msgs: list[dict],
        op: dict,
        *,
        chat_id: int | None,
        panel_msg_id: int | None,
    ) -> tuple[str, str, list[list] | None, list[dict]]:
        """Return `(status_kind, html_text, buttons, deliver_steps)` for a settled or pending `message_forward` op."""
        state = str(op.get("state") or "unknown")
        res = op.get("result") if isinstance(op.get("result"), dict) else {}
        err = op.get("error") if isinstance(op.get("error"), dict) else {}
        partial = bool(res.get("partial"))
        items_out = [x for x in (res.get("items") or []) if isinstance(x, dict)]
        dest_id = dest["id"]
        dest_name = dest.get("name") or dest_id
        same_thread = dest_id == pick["source_thread"]
        mode = pick["mode"]

        if state in OP_OK and not partial:
            pick["idem_key"] = ""
            pick["idem_sig"] = ""
            first_srv = ""
            first_loc = ""
            comb_hid: str | None = None
            deliver_steps: list[dict] = []
            for step in items_out:
                if step.get("state") not in (None, "", "accepted"):
                    continue
                srv = Store._norm_id(step.get("serverId")) or ""
                loc = Store._norm_id(step.get("localMessageId")) or ""
                if not first_srv and srv:
                    first_srv = srv
                if not first_loc and loc:
                    first_loc = loc
                if loc or srv:
                    self._note_fwd_expected(dest_id, local_id=loc, server_id=srv)
                    deliver_steps.append({"localMessageId": loc, "serverId": srv, "kind": step.get("kind")})
                if mode == "combine" and step.get("kind") == "combined_record" and (loc or srv):
                    comb_hid = self.store.save_history_sources(
                        dest_id, wx_msg=loc, wx_server=srv, sources=ordered_msgs,
                    )
            if mode == "combine" and comb_hid is None and (first_loc or first_srv):
                self.store.save_history_sources(
                    dest_id, wx_msg=first_loc, wx_server=first_srv, sources=ordered_msgs,
                )

            if self.cfg.bridge.mark_read_on_reply and same_thread:
                self._spawn_mark_read(dest_id)

            action_desc = "合并转发" if mode == "combine" else "逐条转发"
            note_tail = f"\n💬 附言：{_esc(_clip_text(pick['note'], 80))}" if pick.get("note") else ""
            done_text = (
                f"✅ 已<b>{action_desc}</b> {len(ordered_msgs)} 条消息至 <b>{_esc(dest_name)}</b>。{note_tail}"
            )
            return "ok", done_text, None, deliver_steps

        code = str(
            res.get("code")
            or op.get("reason")
            or err.get("code")
            or next((it.get("errorCode") for it in items_out if it.get("errorCode")), "")
            or state
        )
        # Definitive pre-acceptance failure (`partial == False`): safe to reset key and let user retry/edit.
        if state in ("failed", "cancelled", "rejected", "expired") and not partial:
            pick["idem_key"] = ""
            pick["idem_sig"] = ""
            why = _esc(_forward_err_text(code))
            pid = pick.get("pid", "")
            retry_btns = [
                [
                    Button.inline("🔁 重试", f"fwdp:{pid}:retry".encode()),
                    Button.inline("⬅️ 返回修改", f"fwdp:{pid}:back".encode()),
                ],
                [Button.inline("❌ 关闭", f"fwdp:{pid}:x".encode())],
            ] if pid else None
            return "failed", f"⚠️ 转发到 <b>{_esc(dest_name)}</b> 失败：{why}", retry_btns, []

        # Uncertain (`needs_review`, `partial == True`, or still running after timeout): keep idem_key!
        pid = pick.get("pid", "")
        accepted_cnt = sum(1 for it in items_out if it.get("state") == "accepted" and it.get("kind") != "note")
        deliver_steps = []
        for step in items_out:
            if step.get("state") != "accepted":
                continue
            srv = Store._norm_id(step.get("serverId")) or ""
            loc = Store._norm_id(step.get("localMessageId")) or ""
            if loc or srv:
                self._note_fwd_expected(dest_id, local_id=loc, server_id=srv)
                deliver_steps.append({"localMessageId": loc, "serverId": srv, "kind": step.get("kind")})
            if mode == "combine" and step.get("kind") == "combined_record" and (loc or srv):
                self.store.save_history_sources(dest_id, wx_msg=loc, wx_server=srv, sources=ordered_msgs)
        if partial:
            detail = (
                f"⚠️ 转发到 <b>{_esc(dest_name)}</b> 仅部分完成"
                f"（已成功 {accepted_cnt}/{len(ordered_msgs)} 步，原因：{_esc(_forward_err_text(code))}）。\n"
                "请先在手机微信确认目标会话收到的消息，避免盲目重复转发。"
            )
        elif state not in OP_DONE:
            detail = (
                f"⏳ 转发到 <b>{_esc(dest_name)}</b> 仍在后台处理中（当前状态：<code>{_esc(state)}</code>）。\n"
                "可点击下方按钮查询最新结果，切勿重复提交。"
            )
        else:
            detail = (
                f"❔ 转发到 <b>{_esc(dest_name)}</b> 结果未确认（{_esc(_forward_err_text('needs_review'))}）。"
            )
        chk_btns = [[
            Button.inline("🔍 查看转发结果", f"fwdp:{pid}:chk".encode()),
            Button.inline("关闭", f"fwdp:{pid}:x".encode()),
        ]] if pid else None
        return "review", detail, chk_btns, deliver_steps

    async def _complete_fwd_ui(
        self,
        pid: str,
        pick: dict,
        dest: dict,
        kind: str,
        html_txt: str,
        btns: list[list] | None,
        deliver_steps: list[dict],
        *,
        chat_id: int | None,
        panel_msg_id: int | None,
        event=None,
    ) -> None:
        panel_msg_id = panel_msg_id or pick.get("panel_msg_id")
        delivered = 0
        if deliver_steps:
            delivered = await self._deliver_fwd_targets(dest["id"], deliver_steps)
        if kind == "ok":
            self._fwd_store().pop(pid, None)
            await self._delete_fwd_cmd_msg(chat_id, pick)
            same_thread = dest["id"] == pick["source_thread"]
            if same_thread and delivered > 0 and chat_id is not None and panel_msg_id is not None:
                if await self._delete_fwd_panel(chat_id, panel_msg_id):
                    return
            notice_id = await self._edit_fwd_panel(
                event, chat_id, panel_msg_id, html_txt, buttons=btns, source_thread=pick.get("source_thread"),
            )
            if chat_id is not None and notice_id is not None and getattr(self, "_fwd_notice_ttl", 5.0) >= 0:
                self._schedule_delete_notice(
                    chat_id, notice_id, getattr(self, "_fwd_notice_ttl", 5.0), label="forward notice",
                )
            return
        await self._edit_fwd_panel(
            event, chat_id, panel_msg_id, html_txt, buttons=btns, source_thread=pick.get("source_thread"),
        )

    def _spawn_mark_read(self, thread_id: str) -> None:
        import asyncio

        async def _go() -> None:
            try:
                await self.wx.mark_read(thread_id)
            except Exception:
                pass

        try:
            task = asyncio.create_task(_go())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except RuntimeError:
            pass

    async def _execute_fwd_pick(
        self,
        pid: str,
        dest: dict,
        *,
        chat_id: int | None,
        panel_msg_id: int | None,
        event=None,
    ) -> None:
        pick = self._fwd_store().get(pid)
        if not pick:
            return
        pick["pid"] = pid
        pick["last_dest"] = dest
        ordered_msgs = [m for m in pick["messages"] if m["id"] in pick["selected"]][:FWD_MAX_ITEMS]
        if not ordered_msgs:
            await self._edit_fwd_panel(event, chat_id, panel_msg_id, "⚠️ 请至少勾选 1 条要转发的消息。")
            return
        if pick["mode"] == "combine" and any(not m["combinable"] for m in ordered_msgs):
            pick["mode"] = "separate"

        msg_ids = [m["id"] for m in ordered_msgs]
        sig = _digest(dest["id"], pick["mode"], ",".join(msg_ids), pick.get("note") or "")
        if pick.get("idem_sig") != sig or not pick.get("idem_key"):
            pick["idem_sig"] = sig
            pick["idem_key"] = f"tg-fwd-{pid}-{sig}-{secrets.token_hex(3)}"
        key = pick["idem_key"]

        dest_id = dest["id"]
        panel_msg_id = panel_msg_id or pick.get("panel_msg_id")
        self.pending_sends[dest_id] += 1
        try:
            try:
                op = await self.wx.forward_messages(
                    dest_id,
                    msg_ids,
                    pick["mode"],
                    key,
                    source_thread_id=pick["source_thread"],
                    note=pick.get("note") or None,
                )
            except WeChatError as e:
                if e.status in (404, 405) and e.code in ("not_found", "request_failed", "method_not_allowed"):
                    msg_txt = "⚠️ 当前 agent-wechat 版本暂不支持消息转发（请升级至 v3.9.0 及以上）。"
                    pick["idem_key"] = ""
                    await self._edit_fwd_panel(event, chat_id, panel_msg_id, msg_txt)
                    return
                if 400 <= e.status < 500 and e.status not in (408, 429) and e.code not in (
                    "idempotency_conflict", "operation_in_progress",
                ):
                    pick["idem_key"] = ""
                    pick["idem_sig"] = ""
                    retry_btns = [
                        [
                            Button.inline("⬅️ 返回修改", f"fwdp:{pid}:back".encode()),
                            Button.inline("❌ 关闭", f"fwdp:{pid}:x".encode()),
                        ]
                    ]
                    await self._edit_fwd_panel(
                        event, chat_id, panel_msg_id,
                        f"⚠️ 转发请求失败：{_esc(_forward_err_text(e.code))}",
                        buttons=retry_btns,
                    )
                    return
                chk_btns = [[
                    Button.inline("🔍 查看转发结果", f"fwdp:{pid}:chk".encode()),
                    Button.inline("关闭", f"fwdp:{pid}:x".encode()),
                ]]
                await self._edit_fwd_panel(
                    event, chat_id, panel_msg_id,
                    f"❔ 转发请求响应异常（{_esc(_forward_err_text(e.code))}），请先点「查看转发结果」或在手机微信确认。",
                    buttons=chk_btns,
                )
                return
            kind, html_txt, btns, deliver_steps = self._apply_forward_result(
                pick, dest, ordered_msgs, op, chat_id=chat_id, panel_msg_id=panel_msg_id,
            )
        finally:
            self.pending_sends[dest_id] -= 1

        await self._complete_fwd_ui(
            pid, pick, dest, kind, html_txt, btns, deliver_steps,
            chat_id=chat_id, panel_msg_id=panel_msg_id, event=event,
        )

    async def _on_fwd_callback(self, event, raw_payload: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        parts = raw_payload.split(":")
        pid = parts[0] if parts else ""
        act = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else ""

        if act == "noop":
            await event.answer()
            return

        chat_id = getattr(event, "chat_id", None)
        panel_msg_id = (
            getattr(event, "message_id", None)
            or getattr(event, "msg_id", None)
            or getattr(getattr(event, "message", None), "id", None)
        )

        pick = self._fwd_store().get(pid)
        if not pick:
            if act == "x":
                await event.answer("已取消")
                if not await self._delete_fwd_panel(chat_id, panel_msg_id):
                    await self._edit_ui_msg(event, "已取消转发。")
                return
            await event.answer("该转发面板已过期，请重新发送 /fwd", alert=True)
            await self._edit_ui_msg(event, "<i>（转发面板已过期，请重新发送 <code>/fwd</code>）</i>")
            return

        chat_id = chat_id or pick.get("chat_id")
        panel_msg_id = panel_msg_id or pick.get("panel_msg_id")

        if act == "x":
            self._fwd_store().pop(pid, None)
            await event.answer("已取消")
            await self._delete_fwd_cmd_msg(chat_id, pick)
            if not await self._delete_fwd_panel(chat_id, panel_msg_id):
                await self._edit_ui_msg(event, "已取消转发。")
            return

        if not self.wx_ready:
            await event.answer("微信还没有登录，请先 /wxlogin", alert=True)
            return

        if act == "t" and arg.isdigit():
            idx = int(arg)
            msgs = pick["messages"]
            if 0 <= idx < len(msgs):
                mid = msgs[idx]["id"]
                if mid in pick["selected"]:
                    pick["selected"].discard(mid)
                else:
                    if len(pick["selected"]) >= FWD_MAX_ITEMS:
                        await event.answer(f"单次最多选择 {FWD_MAX_ITEMS} 条消息", alert=True)
                        return
                    pick["selected"].add(mid)
                    if pick["mode"] == "combine" and not msgs[idx]["combinable"]:
                        pick["mode"] = "separate"
                        await event.answer("名片消息仅支持逐条转发，已自动切换为逐条模式")
                self._sync_auto_mode(pick)
            text, buttons = self._render_fwd_msgs_panel(pid, pick)
            await self._edit_ui_msg(event, text, buttons=buttons)
            await event.answer()
            return

        if act == "mp" and arg.isdigit():
            pick["msg_page"] = int(arg)
            text, buttons = self._render_fwd_msgs_panel(pid, pick)
            await self._edit_ui_msg(event, text, buttons=buttons)
            await event.answer()
            return

        if act == "all":
            msgs = pick["messages"]
            start = int(pick.get("msg_page", 0)) * FWD_MSG_PAGE
            page_msgs = msgs[start:start + FWD_MSG_PAGE]
            if page_msgs and all(m["id"] in pick["selected"] for m in page_msgs):
                for m in page_msgs:
                    pick["selected"].discard(m["id"])
            else:
                for m in page_msgs:
                    if len(pick["selected"]) >= FWD_MAX_ITEMS:
                        break
                    pick["selected"].add(m["id"])
            self._sync_auto_mode(pick)
            text, buttons = self._render_fwd_msgs_panel(pid, pick)
            await self._edit_ui_msg(event, text, buttons=buttons)
            await event.answer()
            return

        if act == "clr":
            pick["selected"].clear()
            self._sync_auto_mode(pick)
            text, buttons = self._render_fwd_msgs_panel(pid, pick)
            await self._edit_ui_msg(event, text, buttons=buttons)
            await event.answer("已清空选择")
            return

        if act == "mode":
            selected_msgs = [m for m in pick["messages"] if m["id"] in pick["selected"]]
            if pick["mode"] == "separate":
                if any(not m["combinable"] for m in selected_msgs):
                    await event.answer("所选消息包含微信名片，名片仅支持逐条转发", alert=True)
                    return
                pick["mode"] = "combine"
                pick["mode_manual"] = True
                await event.answer("已切换为：合并转发（聊天记录）")
            else:
                pick["mode"] = "separate"
                pick["mode_manual"] = True
                await event.answer("已切换为：逐条原样转发")
            text, buttons = self._render_fwd_msgs_panel(pid, pick)
            await self._edit_ui_msg(event, text, buttons=buttons)
            return

        if act == "next":
            if not pick["selected"]:
                await event.answer("请至少勾选 1 条消息", alert=True)
                return
            pick["stage"] = "dest"
            pick["dests"] = await self._fwd_dest_candidates(
                pick.get("target_query") or "", pick["source_thread"], pick["source_title"],
            )
            pick["dest_page"] = 0
            text, buttons = self._render_fwd_dest_panel(pid, pick)
            await self._edit_ui_msg(event, text, buttons=buttons)
            await event.answer()
            return

        if act == "back":
            pick["stage"] = "msgs"
            text, buttons = self._render_fwd_msgs_panel(pid, pick)
            await self._edit_ui_msg(event, text, buttons=buttons)
            await event.answer()
            return

        if act == "dp" and arg.isdigit():
            pick["dest_page"] = int(arg)
            text, buttons = self._render_fwd_dest_panel(pid, pick)
            await self._edit_ui_msg(event, text, buttons=buttons)
            await event.answer()
            return

        if act == "fh":
            if not pick["selected"]:
                await event.answer("请至少勾选 1 条消息", alert=True)
                return
            await event.answer("正在转发至文件传输助手…")
            await self._edit_ui_msg(event, "⏳ 正在转发至 <b>文件传输助手</b>…")
            await self._execute_fwd_pick(
                pid, {"id": "filehelper", "name": "文件传输助手", "kind": "direct"},
                chat_id=chat_id, panel_msg_id=panel_msg_id, event=event,
            )
            return

        if act == "go" and pick.get("pre_dest"):
            dest = pick["pre_dest"]
            await event.answer("正在转发…")
            await self._edit_ui_msg(event, f"⏳ 正在转发至 <b>{_esc(dest['name'])}</b>…")
            await self._execute_fwd_pick(pid, dest, chat_id=chat_id, panel_msg_id=panel_msg_id, event=event)
            return

        if act == "retry" and pick.get("last_dest"):
            dest = pick["last_dest"]
            await event.answer("正在重试转发…")
            await self._edit_ui_msg(event, f"⏳ 正在重试转发至 <b>{_esc(dest['name'])}</b>…")
            await self._execute_fwd_pick(pid, dest, chat_id=chat_id, panel_msg_id=panel_msg_id, event=event)
            return

        if act == "d" and arg.isdigit():
            dests = pick.get("dests") or []
            idx = int(arg)
            if not (0 <= idx < len(dests)):
                await event.answer("目标选项已变更，请重新选择", alert=True)
                return
            dest = dests[idx]
            await event.answer("正在转发…")
            await self._edit_ui_msg(event, f"⏳ 正在转发至 <b>{_esc(dest['name'])}</b>…")
            await self._execute_fwd_pick(pid, dest, chat_id=chat_id, panel_msg_id=panel_msg_id, event=event)
            return

        if act == "chk":
            key = pick.get("idem_key") or ""
            dest = pick.get("last_dest") or {"id": pick["source_thread"], "name": pick["source_title"]}
            if not key:
                await event.answer("没有待查询的转发操作", alert=True)
                return
            try:
                op = await self.wx.forward_by_key(key)
            except WeChatError as e:
                await event.answer(f"查询失败：{_forward_err_text(e.code)}", alert=True)
                return
            ordered_msgs = [m for m in pick["messages"] if m["id"] in pick["selected"]][:FWD_MAX_ITEMS]
            kind, html_txt, btns, deliver_steps = self._apply_forward_result(
                pick, dest, ordered_msgs, op, chat_id=chat_id, panel_msg_id=panel_msg_id,
            )
            await self._complete_fwd_ui(
                pid, pick, dest, kind, html_txt, btns, deliver_steps,
                chat_id=chat_id, panel_msg_id=panel_msg_id, event=event,
            )
            await event.answer("转发已完成" if kind == "ok" else "已刷新状态")
            return

        await event.answer()

    # ======================================================================
    # Native Telegram Forward recognition & auto-combine batching
    # ======================================================================
    def _index_tg_fwd_msg(
        self,
        chat_id: int,
        side: str,
        tg_msg_obj: object,
        wx_thread: str,
        wx_msg: str | None,
        wx_server: str | None,
        *,
        sender_kind: str,
    ) -> None:
        """Record fingerprint metadata for a bridged Telegram message so native Telegram Forwards resolve back to WeChat."""
        tg_msg_id = getattr(tg_msg_obj, "id", None)
        if tg_msg_id is None:
            return
        tg_date = _extract_tg_msg_date(tg_msg_obj)
        if tg_date <= 0:
            return
        media_uid = _extract_tg_media_uid(tg_msg_obj)
        text_hash = _normalize_fwd_text_hash(getattr(tg_msg_obj, "message", None))
        if not (media_uid or text_hash):
            return
        self.store.index_tg_forward(
            chat_id, side, int(tg_msg_id),
            tg_date=tg_date,
            sender_kind=sender_kind,
            media_uid=media_uid,
            text_hash=text_hash,
            wx_thread=wx_thread,
            wx_msg=wx_msg,
            wx_server=wx_server,
        )

    def _lookup_native_fwd_candidates(self, msg: object) -> list[tuple[int, int, str, str | None, str | None]]:
        """Resolve a natively-forwarded Telegram message to candidate `(src_chat, src_tg_msg, wx_thread, wx_msg, wx_server)`."""
        info = _extract_tg_fwd_info(msg)
        if not info:
            return []

        # Tier 0: direct source chat + message id (channel posts / Saved Messages forwards)
        if info["from_chat_id"] is not None and info["direct_msg_id"] is not None:
            for side in ("bot", "user"):
                entry = self.store.wx_entry_for_tg(info["from_chat_id"], info["direct_msg_id"], side=side)
                if entry:
                    return [(info["from_chat_id"], info["direct_msg_id"], entry[0], entry[1], entry[2])]

        if info["date"] <= 0:
            return []

        otype = info["origin_type"]
        bot_id = getattr(getattr(self, "bot_me", None), "id", None)
        owner_id = getattr(self, "owner_id", None)

        if otype == "user":
            uid = info["from_user_id"]
            if uid is None:
                return []
            if bot_id is not None and uid == bot_id:
                sender_kind = "bot"
            elif owner_id is not None and uid == owner_id:
                sender_kind = "user"
            else:
                # Forwarded from an unrelated Telegram user: never hijack as a WeChat forward.
                return []
        elif otype == "hidden_user":
            # Bots cannot enable forward-privacy hiding; only human user messages appear as hidden_user.
            sender_kind = "user"
        else:
            # External Telegram channel or non-bridged chat.
            return []

        return self.store.lookup_native_forward(
            tg_date=info["date"],
            sender_kind=sender_kind,
            media_uid=_extract_tg_media_uid(msg),
            text_hash=_normalize_fwd_text_hash(getattr(msg, "message", None)),
        )

    async def _delete_tg_msgs(self, chat_id: int, items: list[dict]) -> None:
        """Quietly delete temporary natively-forwarded Telegram messages once collapsed into a combined card."""
        if not items:
            return
        user_ids = [int(it["msg"].id) for it in items if getattr(it.get("msg"), "id", None) is not None]
        if not self.bot_only and user_ids:
            user_client = getattr(self, "user", None)
            if user_client is not None and hasattr(user_client, "delete_messages"):
                try:
                    await user_client.delete_messages(chat_id, user_ids)
                    return
                except Exception as e:
                    log.debug("Could not delete forwarded TG messages %s via user client in %s: %s", user_ids, chat_id, e)
        bot_ids: list[int] = []
        for it in items:
            bid = it.get("bot_msg_id")
            if bid is None and (self.bot_only or chat_id < -1000000000000):
                bid = getattr(it.get("msg"), "id", None)
            if bid is not None:
                bot_ids.append(int(bid))
        if bot_ids:
            try:
                await self.bot.delete_messages(chat_id, bot_ids)
            except Exception as e:
                log.info("Could not auto-delete forwarded TG messages %s in %s: %s", bot_ids, chat_id, e)

    async def _maybe_intercept_native_forward(
        self,
        event,
        chat_id: int,
        thread_id: str,
        msg,
        *,
        is_topic: bool,
        noun: str,
        tg_side: str,
    ) -> bool:
        """Intercept a natively-forwarded Telegram message when it matches a bridged WeChat message.

        Multiple bridged messages forwarded together are debounced into one batch and auto-combined (`49/19`).
        Unmatched (external Telegram) forwards return `False` immediately for normal Telegram -> WeChat sending.
        """
        if not self.wx_ready:
            return False
        candidates = self._lookup_native_fwd_candidates(msg)
        if not candidates:
            return False

        key = (chat_id, thread_id)
        bot_mid = await self._bot_reply_id(chat_id, msg.id, wait=False)
        item = {
            "event": event,
            "msg": msg,
            "bot_msg_id": bot_mid,
            "candidates": candidates,
            "is_topic": is_topic,
            "noun": noun,
            "tg_side": tg_side,
        }
        now = time.monotonic()
        batch = self._native_fwd_batches.get(key)
        if batch is None:
            batch = {"items": [], "started_at": now, "timer": None}
            self._native_fwd_batches[key] = batch
        batch["items"].append(item)

        old_timer = batch.get("timer")
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()
        batch["timer"] = None

        if len(batch["items"]) >= FWD_MAX_ITEMS:
            self._spawn_native_fwd_flush(key, batch)
            return True

        debounce = max(0.0, float(getattr(self, "_native_fwd_debounce", 0.8)))
        max_wait = max(debounce, float(getattr(self, "_native_fwd_max_wait", 3.5)))
        remaining = max(0.0, max_wait - (now - batch["started_at"]))
        delay = min(debounce, remaining)

        async def _delayed(b: dict = batch, d: float = delay) -> None:
            try:
                if d > 0:
                    await asyncio.sleep(d)
                if self._native_fwd_batches.get(key) is b:
                    self._native_fwd_batches.pop(key, None)
                    b["timer"] = None
                    await self._run_native_fwd_batch_serialized(key, b)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Native Telegram forward batch failed for %s -> %s", chat_id, thread_id)

        timer = asyncio.create_task(_delayed())
        batch["timer"] = timer
        self._bg_tasks.add(timer)
        timer.add_done_callback(self._bg_tasks.discard)
        return True

    def _spawn_native_fwd_flush(self, key: tuple[int, str], batch: dict) -> asyncio.Task:
        if self._native_fwd_batches.get(key) is batch:
            self._native_fwd_batches.pop(key, None)
        old_timer = batch.get("timer")
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()
        batch["timer"] = None
        return self._spawn_bg(self._run_native_fwd_batch_serialized(key, batch))

    async def _flush_pending_native_fwd(self, chat_id: int, thread_id: str) -> None:
        """Flush any buffered or in-flight native-forward batch for `(chat_id, thread_id)` before sending new messages."""
        key = (chat_id, thread_id)
        batch = self._native_fwd_batches.pop(key, None)
        if batch is not None:
            old_timer = batch.get("timer")
            if old_timer is not None and not old_timer.done():
                old_timer.cancel()
            batch["timer"] = None
            await self._run_native_fwd_batch_serialized(key, batch)
            return
        inflight = self._native_fwd_inflight.get(key)
        if inflight is not None and not inflight.done():
            await asyncio.shield(inflight)

    async def _run_native_fwd_batch_serialized(self, key: tuple[int, str], batch: dict) -> None:
        prev = self._native_fwd_inflight.get(key)
        task = asyncio.current_task()
        if task is not None:
            self._native_fwd_inflight[key] = task
        try:
            if prev is not None and prev is not task and not prev.done():
                try:
                    await prev
                except Exception:
                    pass
            await self._flush_native_fwd_batch(key[0], key[1], batch)
        finally:
            if self._native_fwd_inflight.get(key) is task:
                self._native_fwd_inflight.pop(key, None)

    async def _build_fwd_entry_meta(self, src_thread: str, wx_msg: dict, self_name: str) -> dict:
        src_title = self._link_title(src_thread) or src_thread
        ui_sender, card_sender = await self._fwd_sender_name(src_thread, src_title, wx_msg, self_name)
        summary_txt = replace_wx_emojis(quote_msg_summary(wx_msg)).strip()
        one_line = " ".join(summary_txt.split()) or "[消息]"
        return {
            "id": str(wx_msg["id"]),
            "serverId": Store._norm_id(wx_msg.get("serverId")) or "",
            "senderId": str(wx_msg.get("senderId") or (self._self_wxid if wx_msg.get("direction") == "outgoing" else "")),
            "uiSender": ui_sender,
            "senderName": card_sender,
            "preview": one_line,
            "combinable": can_combine_message(wx_msg),
            "type": wx_msg.get("type"),
            "appMessageType": wx_msg.get("appMessageType"),
            "createdAt": wx_msg.get("createdAt"),
        }

    async def _fallback_send_native_items(self, chat_id: int, thread_id: str, items: list[dict]) -> None:
        for it in items:
            await self._send_tg_to_wx(
                chat_id, thread_id, it["msg"],
                tg_side=it["tg_side"],
            )

    async def _flush_native_fwd_batch(self, chat_id: int, dest_thread_id: str, batch: dict) -> None:
        items: list[dict] = batch.get("items") or []
        if not items:
            return

        # 1) Disambiguate multi-candidate items using unambiguous siblings in the same forward batch.
        unambig_threads = Counter(
            it["candidates"][0][2] for it in items if len(it["candidates"]) == 1
        )
        dominant_thread = unambig_threads.most_common(1)[0][0] if unambig_threads else ""

        resolved_seq: list[tuple[str, object]] = []  # ("wx", {src_thread, wx_msg, tg_items}) | ("fallback", item)
        seen_wx_entries: dict[str, dict] = {}

        for it in items:
            cands = it["candidates"]
            chosen = None
            if len(cands) == 1:
                chosen = cands[0]
            elif dominant_thread:
                filtered = [c for c in cands if c[2] == dominant_thread]
                if len(filtered) == 1:
                    chosen = filtered[0]
            if chosen is None:
                resolved_seq.append(("fallback", it))
                continue

            src_chat, src_tg_msg, src_thread, r_wx_msg, r_server = chosen
            wx_mid = await self._resolve_wx_msg_id(src_chat, src_tg_msg, src_thread, r_wx_msg, r_server)
            wx_msg_obj = None
            if wx_mid:
                try:
                    wx_msg_obj = await self.wx.message(wx_mid)
                except WeChatError:
                    wx_msg_obj = None
            if not wx_msg_obj or not can_forward_message(wx_msg_obj):
                resolved_seq.append(("fallback", it))
                continue

            wid = str(wx_msg_obj["id"])
            if wid in seen_wx_entries:
                # Duplicate chunk of the same split WeChat message: track TG bubble for cleanup, don't duplicate on WeChat.
                seen_wx_entries[wid]["tg_items"].append(it)
                continue
            entry = {"src_thread": src_thread, "wx_msg": wx_msg_obj, "tg_items": [it]}
            seen_wx_entries[wid] = entry
            resolved_seq.append(("wx", entry))

        # 2) Group contiguous forwardable items from the same source thread while preserving exact relative order.
        segments: list[tuple[str, object]] = []
        for kind, obj in resolved_seq:
            if kind == "fallback":
                segments.append(("fallback", obj))
            else:
                entry = obj
                if segments and segments[-1][0] == "wx" and segments[-1][1]["src_thread"] == entry["src_thread"]:
                    segments[-1][1]["entries"].append(entry)
                else:
                    segments.append(("wx", {"src_thread": entry["src_thread"], "entries": [entry]}))

        for seg_kind, seg in segments:
            if seg_kind == "fallback":
                await self._fallback_send_native_items(chat_id, dest_thread_id, [seg])
            else:
                await self._execute_native_fwd_segment(
                    chat_id, dest_thread_id, seg["src_thread"], seg["entries"],
                )

    async def _execute_native_fwd_segment(
        self,
        chat_id: int,
        dest_id: str,
        src_thread: str,
        entries: list[dict],
    ) -> None:
        if not entries:
            return
        entries = entries[:FWD_MAX_ITEMS]
        tg_items = [it for e in entries for it in e["tg_items"]]
        msg_ids = [str(e["wx_msg"]["id"]) for e in entries]
        combinable = all(can_combine_message(e["wx_msg"]) for e in entries)
        mode = "combine" if (len(entries) >= 2 and combinable) else "separate"
        is_single_history_card = (
            mode == "separate"
            and len(entries) == 1
            and entries[0]["wx_msg"].get("type") == APP
            and entries[0]["wx_msg"].get("appMessageType") in (APP_FORWARDED, APP_BIG_XML)
            and self.call_web is not None
        )
        should_replace_tg = mode == "combine" or is_single_history_card

        ordered_meta: list[dict] = []
        if mode == "combine":
            self_name = await self._self_display_name()
            for e in entries:
                ordered_meta.append(await self._build_fwd_entry_meta(src_thread, e["wx_msg"], self_name))

        first_tg_id = tg_items[0]["msg"].id
        sig = _digest(dest_id, mode, ",".join(msg_ids), first_tg_id)
        key = f"tg-nfwd-{chat_id}-{first_tg_id}-{sig}"

        self.pending_sends[dest_id] += 1
        deliver_steps: list[dict] = []
        fallback_all = False
        err_report = ""
        settled_ok = False
        try:
            try:
                op = await self.wx.forward_messages(
                    dest_id, msg_ids, mode, key, source_thread_id=src_thread,
                )
            except WeChatError as e:
                if e.status in (404, 405) or (400 <= e.status < 500 and e.status not in (408, 429)):
                    log.info("Native Telegram forward %s -> %s fell back to regular send (%s)",
                             msg_ids, dest_id, e.code)
                    fallback_all = True
                else:
                    err_report = f"转发到微信失败：{_forward_err_text(e.code)}"
                op = None

            if isinstance(op, dict):
                state = str(op.get("state") or "unknown")
                res = op.get("result") if isinstance(op.get("result"), dict) else {}
                err = op.get("error") if isinstance(op.get("error"), dict) else {}
                partial = bool(res.get("partial"))
                items_out = [x for x in (res.get("items") or []) if isinstance(x, dict)]
                code = str(
                    res.get("code")
                    or op.get("reason")
                    or err.get("code")
                    or next((it.get("errorCode") for it in items_out if it.get("errorCode")), "")
                    or state
                )

                if state in OP_OK and not partial:
                    settled_ok = True
                    if should_replace_tg:
                        first_loc = ""
                        first_srv = ""
                        comb_hid = None
                        for step in items_out:
                            if step.get("state") not in (None, "", "accepted"):
                                continue
                            srv = Store._norm_id(step.get("serverId")) or ""
                            loc = Store._norm_id(step.get("localMessageId")) or ""
                            if not first_loc and loc:
                                first_loc = loc
                            if not first_srv and srv:
                                first_srv = srv
                            if loc or srv:
                                self._note_fwd_expected(dest_id, local_id=loc, server_id=srv)
                                deliver_steps.append({"localMessageId": loc, "serverId": srv, "kind": step.get("kind")})
                            if mode == "combine" and step.get("kind") == "combined_record" and (loc or srv):
                                comb_hid = self.store.save_history_sources(
                                    dest_id, wx_msg=loc, wx_server=srv, sources=ordered_meta,
                                )
                        if mode == "combine" and comb_hid is None and (first_loc or first_srv):
                            self.store.save_history_sources(
                                dest_id, wx_msg=first_loc, wx_server=first_srv, sources=ordered_meta,
                            )
                    else:
                        # Keep the user's natively-forwarded Telegram bubble(s): suppress echo & map for quote/recall.
                        accepted_steps = [s for s in items_out if s.get("state") in (None, "", "accepted")]
                        by_src: dict[str, dict] = {}
                        for step in accepted_steps:
                            for sid in (step.get("sourceMessageIds") or []):
                                by_src.setdefault(str(sid), step)
                        for idx, e in enumerate(entries):
                            step = by_src.get(str(e["wx_msg"]["id"])) or (
                                accepted_steps[idx] if idx < len(accepted_steps) else None
                            )
                            if not step:
                                continue
                            res_like = {
                                "serverId": step.get("serverId"),
                                "localMessageId": step.get("localMessageId"),
                            }
                            for it in e["tg_items"]:
                                self._record_send(
                                    chat_id, it["msg"].id, dest_id, res_like, tg_msg_obj=it["msg"],
                                )
                elif state in ("failed", "cancelled", "rejected", "expired") and not partial:
                    if code in ("message_not_found", "unsupported_message_type", "forward_unsupported_message_type", "not_found"):
                        fallback_all = True
                    else:
                        err_report = f"转发到微信失败：{_forward_err_text(code)}"
                else:
                    # Partial or needs_review: preserve accepted outputs and warn user.
                    for step in items_out:
                        if step.get("state") != "accepted":
                            continue
                        srv = Store._norm_id(step.get("serverId")) or ""
                        loc = Store._norm_id(step.get("localMessageId")) or ""
                        if should_replace_tg:
                            if loc or srv:
                                self._note_fwd_expected(dest_id, local_id=loc, server_id=srv)
                                deliver_steps.append({"localMessageId": loc, "serverId": srv, "kind": step.get("kind")})
                            if mode == "combine" and step.get("kind") == "combined_record" and (loc or srv):
                                self.store.save_history_sources(
                                    dest_id, wx_msg=loc, wx_server=srv, sources=ordered_meta,
                                )
                        elif srv:
                            self.store.add_sent(dest_id, srv)
                    err_report = (
                        f"转发到微信仅部分完成（{_forward_err_text(code)}），请在手机微信确认。"
                        if partial
                        else f"转发结果未确认（{_forward_err_text(code)}），请在手机微信确认，勿重复转发。"
                    )
        finally:
            self.pending_sends[dest_id] -= 1

        if fallback_all:
            await self._fallback_send_native_items(chat_id, dest_id, tg_items)
            return

        if deliver_steps:
            await self._deliver_fwd_targets(dest_id, deliver_steps)

        if settled_ok:
            if should_replace_tg:
                await self._delete_tg_msgs(chat_id, tg_items)
            if self.cfg.bridge.mark_read_on_reply:
                self._spawn_mark_read(dest_id)
            return

        if err_report:
            reply_id = await self._bot_reply_id(chat_id, first_tg_id)
            await self._report(chat_id, reply_id, err_report, topic=self._topic_for(chat_id, dest_id))

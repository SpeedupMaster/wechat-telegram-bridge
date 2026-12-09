"""WeChat Contact Profile & Label Editor Mini App routes and RPC."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from urllib.parse import quote

from aiohttp import web

from ..contacts import (
    CHATS_ONLY,
    PRIVACY_FIELDS,
    _esc,
    extract_wecom_profile,
    format_contact_added_at,
    format_contact_region,
    format_contact_source,
    friendly,
    op_error,
)
from ..emojis import replace_wx_emojis
from ..formatting import _is_official_account, _is_openim
from ..labels import _sort_labels, validate_label_name
from ..web import load_text
from ..wechat import OP_OK, WeChatError, is_group_id
from .auth import (
    CONTACT_PREFIX,
    make_contact_sig,
    make_handoff_ticket,
    verify_contact_sig,
    verify_handoff_ticket,
    verify_init_data,
)

log = logging.getLogger(__name__)

_CONTACT_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_CONTACT_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,54}$")

_CONTACT_CACHE_MAX = 1000
_CONTACT_CACHE_TTL = 300.0
_CONTACT_CACHE_SOFT_TTL = 60.0
_LABELS_CACHE_TTL = 300.0
_LABELS_CACHE_SOFT_TTL = 60.0
_LABELS_PENDING_TTL = 5.0

_RELATION_LABELS = {
    "friend": "微信好友",
    "non_contact": "非好友",
    "unknown": "好友关系未知",
}


def _op_code(op: dict) -> str:
    result = op.get("result") if isinstance(op.get("result"), dict) else {}
    err = op.get("error") if isinstance(op.get("error"), dict) else {}
    return str(result.get("code") or op.get("reason") or err.get("code") or "")


def _clean_region(contact: dict, fallback: str = "") -> str:
    return format_contact_region(contact, fallback)


def _clean_gender(contact: dict) -> str:
    raw = contact.get("gender")
    if raw is None:
        raw = contact.get("sex")
    if raw in (1, "1", "male", "m", "M"):
        return "male"
    if raw in (2, "2", "female", "f", "F"):
        return "female"
    return ""


class ContactsWebMixin:
    """Single-contact profile & label editor Mini App routes mixed into `WebApp`."""

    def contact_link(self, wx_id: str, *, tab: str = "") -> str:
        """Mini App link (`?startapp=c_<eid>`) or signed browser URL for a WeChat contact."""
        uid = str(wx_id or "").strip()
        tab_norm = "labels" if tab == "labels" else ""
        if uid and _CONTACT_ID_SAFE_RE.fullmatch(uid):
            eid = f"l_{uid}" if tab_norm == "labels" else f"u_{uid}"
        else:
            eid = f"x_{secrets.token_hex(8)}"
            while len(self._contact_entries) >= 500:
                self._contact_entries.popitem(last=False)
            self._contact_entries[eid] = (uid, tab_norm)
        me = getattr(self.bridge, "bot_me", None)
        if self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={CONTACT_PREFIX}{eid}"
        sig = make_contact_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/contact/{quote(eid)}?sig={sig}"

    def _resolve_contact_entry(self, eid: str) -> tuple[str, str] | None:
        if not eid or not _CONTACT_ENTRY_RE.fullmatch(eid):
            return None
        if eid.startswith("u_") and _CONTACT_ID_SAFE_RE.fullmatch(eid[2:]):
            uid = eid[2:]
            return None if is_group_id(uid) else (uid, "")
        if eid.startswith("l_") and _CONTACT_ID_SAFE_RE.fullmatch(eid[2:]):
            uid = eid[2:]
            return None if is_group_id(uid) else (uid, "labels")
        if eid in self._contact_entries:
            self._contact_entries.move_to_end(eid)
            uid, tab = self._contact_entries[eid]
            return None if (not uid or is_group_id(uid)) else (uid, tab)
        return None

    def _contact_shell(self, eid: str, *, sig: str = "") -> web.Response:
        nonce = secrets.token_urlsafe(12)
        resolved = self._resolve_contact_entry(eid)
        safe_eid = eid if resolved is not None else ""
        init_tab = resolved[1] if resolved is not None else ""
        cfg = json.dumps(
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialTab": init_tab,
            },
            ensure_ascii=False,
        ).replace("<", "\\u003c").replace(">", "\\u003e")
        body = CONTACT_HTML.replace("__NONCE__", nonce).replace("__CFG__", cfg)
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

    async def _contact_page(self, request: web.Request) -> web.Response:
        return self._contact_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def _authorize_contact(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if self._resolve_contact_entry(eid) is None:
            return "好友资料链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is None:
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            if self.bridge.owner_id and uid != self.bridge.owner_id:
                return "只有桥接账号本人可以查看或管理好友资料"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"c:{eid}", bot_token):
            return ""
        if not self.app_name and sig and verify_contact_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开好友资料"

    def _build_moments_urls(self, wx_id: str) -> tuple[str, str]:
        """Return `(moments_link_url, same_origin_page_url)` for opening a contact's Moments album."""
        url = self.moments_link(author=wx_id)
        if "?startapp=" in url:
            start_param = url.split("?startapp=", 1)[1]
            return url, f"{self.prefix}/?tgWebAppStartParam={start_param}&back=1"
        if url.startswith(self.base_url):
            rel = url[len(self.base_url):]
            sep = "&" if "?" in rel else "?"
            return url, f"{self.prefix}{rel}{sep}back=1"
        return url, ""

    def _seed_contact_cache(self, wx_id: str, contact: dict, *, only_complete: bool = False) -> None:
        """Store a contact record in the in-memory LRU cache."""
        uid = str(wx_id or "").strip()
        if not uid or not isinstance(contact, dict) or is_group_id(uid):
            return
        if only_complete:
            # Directory list items are only seeded when they carry privacy metadata so profile editing stays accurate
            has_meta = bool(
                contact.get("privacyVersion")
                or contact.get("privacyUnavailable")
                or contact.get("relation") == "non_contact"
            )
            if not has_meta:
                return
        rec = dict(contact)
        prev_entry = self._contact_cache.get(uid)
        if prev_entry is not None:
            prev_data = prev_entry[0]
            for k in ("_threadMuted", "_threadPinned"):
                if k not in rec and k in prev_data:
                    rec[k] = prev_data[k]
        self._contact_cache[uid] = (rec, time.monotonic())
        self._contact_cache.move_to_end(uid)
        while len(self._contact_cache) > _CONTACT_CACHE_MAX:
            self._contact_cache.popitem(last=False)

    async def _refresh_contact_bg(self, wx_id: str) -> None:
        try:
            await self._get_contact_cached(wx_id, force=True)
        except Exception:
            log.debug("Background contact refresh failed for %s", wx_id, exc_info=True)

    async def _get_contact_cached(self, wx_id: str, *, force: bool = False) -> dict:
        """Read a contact profile using TTL cache, stale-while-revalidate, and singleflight coalescing."""
        now = time.monotonic()
        if not force:
            cached = self._contact_cache.get(wx_id)
            if cached is not None:
                data, ts = cached
                age = now - ts
                if age < _CONTACT_CACHE_TTL:
                    self._contact_cache.move_to_end(wx_id)
                    if age >= _CONTACT_CACHE_SOFT_TTL and wx_id not in self._contact_inflight:
                        self._spawn(self._refresh_contact_bg(wx_id))
                    return dict(data)

        task = None if force else self._contact_inflight.get(wx_id)
        if task is None:
            async def _fetch() -> dict:
                async def _safe_thread() -> dict:
                    try:
                        return await self.bridge.wx.thread(wx_id)
                    except WeChatError:
                        return {}

                c, th = await asyncio.gather(
                    self.bridge.wx.contact(wx_id),
                    _safe_thread(),
                )
                rec = dict(c)
                if isinstance(th, dict):
                    if isinstance(th.get("muted"), bool):
                        rec["_threadMuted"] = th["muted"]
                    if isinstance(th.get("pinned"), bool):
                        rec["_threadPinned"] = th["pinned"]
                self._seed_contact_cache(wx_id, rec)
                return rec

            task = asyncio.create_task(_fetch())
            self._contact_inflight[wx_id] = task

            def _cleanup(t: asyncio.Task, k: str = wx_id) -> None:
                if self._contact_inflight.get(k) is t:
                    self._contact_inflight.pop(k, None)
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_cleanup)
        return dict(await asyncio.shield(task))

    async def _refresh_labels_bg(self) -> None:
        try:
            await self._fetch_all_contact_labels(force=True)
        except Exception:
            log.debug("Background labels refresh failed", exc_info=True)

    async def _fetch_all_contact_labels(self, *, force: bool = False) -> tuple[list[dict], bool, bool, str]:
        """Return `(sorted_labels, refresh_pending, supported, error_text)` with TTL caching & singleflight."""
        now = time.monotonic()
        if not force and self._labels_cache is not None:
            val, ts = self._labels_cache
            items_c, pending_c, supported_c, err_c = val
            ttl = _LABELS_PENDING_TTL if pending_c else _LABELS_CACHE_TTL
            age = now - ts
            if age < ttl:
                if not pending_c and age >= _LABELS_CACHE_SOFT_TTL and self._labels_inflight is None:
                    self._spawn(self._refresh_labels_bg())
                return [dict(lb) for lb in items_c], pending_c, supported_c, err_c

        task = None if force else self._labels_inflight
        if task is None:
            async def _fetch() -> tuple[list[dict], bool, bool, str]:
                try:
                    data = await self.bridge.wx.contact_labels()
                except WeChatError as e:
                    if e.status == 404:
                        res: tuple[list[dict], bool, bool, str] = ([], False, False, "")
                        self._labels_cache = (res, time.monotonic())
                        return res
                    return [], False, True, friendly(e.code)
                raw_items = _sort_labels(data.get("items") or [])
                items = [
                    {
                        "id": int(lb["id"]),
                        "name": str(lb.get("name") or f"#{lb['id']}"),
                        "sortOrder": int(lb.get("sortOrder") or 0),
                    }
                    for lb in raw_items
                ]
                res = (items, bool(data.get("refreshPending")), True, "")
                self._labels_cache = (res, time.monotonic())
                return res

            task = asyncio.create_task(_fetch())
            self._labels_inflight = task

            def _cleanup(t: asyncio.Task) -> None:
                if self._labels_inflight is t:
                    self._labels_inflight = None
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_cleanup)
        items_r, pending_r, supported_r, err_r = await asyncio.shield(task)
        return [dict(lb) for lb in items_r], pending_r, supported_r, err_r

    async def prewarm_contact(self, wx_id: str, *, with_avatar: bool = False) -> None:
        """Warm contact profile, labels, and optionally avatar into RAM without blocking callers."""
        uid = str(wx_id or "").strip()
        if not uid or is_group_id(uid) or not getattr(self.bridge, "wx_ready", False):
            return
        coros = [self._get_contact_cached(uid), self._fetch_all_contact_labels()]
        if with_avatar:
            coros.append(self._get_history_avatar(uid))
        await asyncio.gather(*coros, return_exceptions=True)

    def maybe_prewarm_contact(self, wx_id: str) -> None:
        """Trigger background contact prewarm when live background caching is enabled."""
        if self._bg_prewarm_enabled and getattr(self.bridge, "wx_ready", False) and wx_id and not is_group_id(wx_id):
            self._spawn(self.prewarm_contact(wx_id, with_avatar=True))

    async def _build_contact_state(
        self,
        wx_id: str,
        eid: str,
        ticket: str,
        *,
        contact: dict | None = None,
        labels_override: list[dict] | None = None,
        remark_override: tuple[bool, str | None] = (False, None),
        force_contact: bool = False,
        force_labels: bool = False,
    ) -> dict:
        if contact is None:
            contact, labels_tuple = await asyncio.gather(
                self._get_contact_cached(wx_id, force=force_contact),
                self._fetch_all_contact_labels(force=force_labels),
            )
        else:
            labels_tuple = await self._fetch_all_contact_labels(force=force_labels)
        all_labels, labels_refresh_pending, labels_supported, labels_error = labels_tuple

        nickname = str(contact.get("nickname") or "")
        raw_remark = str(contact.get("remark") or "")
        remark_pending = bool(contact.get("remarkPending"))
        if remark_override[0]:
            wanted = str(remark_override[1] or "")
            if raw_remark != wanted:
                raw_remark = wanted
                remark_pending = True

        display_name = (
            raw_remark
            or (str(contact.get("displayName") or "") if not remark_override[0] else "")
            or nickname
            or wx_id
        )
        relation = str(contact.get("relation") or "")
        alias = str(contact.get("alias") or "")
        cached_regions = getattr(self.bridge, "_contact_card_regions", {})
        region = _clean_region(contact, cached_regions.get(wx_id, "") if isinstance(cached_regions, dict) else "")
        signature = str(contact.get("signature") or "").strip()
        gender = _clean_gender(contact)
        source_label = format_contact_source(contact)
        added_at = format_contact_added_at(contact)
        wecom_info = extract_wecom_profile(contact)

        raw_labels = contact.get("labels")
        contact_labels = [
            {"id": int(lb["id"]), "name": str(lb.get("name") or "")}
            for lb in (raw_labels if isinstance(raw_labels, list) else [])
            if isinstance(lb, dict) and lb.get("id") is not None and lb.get("name")
        ]
        shown_labels = labels_override if labels_override is not None else contact_labels
        labels_syncing = bool(
            labels_override is not None
            and {lb["id"] for lb in labels_override} != {lb["id"] for lb in contact_labels}
        )

        privacy_out: dict | None = None
        version = ""
        privacy_why = ""
        if relation != "non_contact":
            raw_priv = contact.get("privacy")
            if isinstance(raw_priv, dict):
                privacy_out = {k: bool(raw_priv.get(k)) for k in PRIVACY_FIELDS}
            version = str(contact.get("privacyVersion") or "")
            if not privacy_out and contact.get("privacyUnavailable"):
                privacy_why = friendly(contact["privacyUnavailable"])
        else:
            version = str(contact.get("privacyVersion") or "")

        moments_url = ""
        moments_page_url = ""
        if relation != "non_contact":
            moments_url, moments_page_url = self._build_moments_urls(wx_id)

        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        is_self = bool(self_id and wx_id == self_id)
        is_wecom = _is_openim(wx_id)
        can_chat_settings = bool(relation != "non_contact" and not is_self)
        can_message = bool(relation != "non_contact" and not is_self)
        can_call = bool(
            relation != "non_contact"
            and not is_self
            and not is_group_id(wx_id)
            and wx_id != "filehelper"
            and not _is_official_account(wx_id)
        )
        dial_err = self.bridge._dial_unavailable(wx_id) if can_call else ""
        can_voice_now = bool(can_call and not dial_err)
        can_video_now = bool(can_voice_now and self.can_dial(False, video=True))
        raw_muted = contact.get("_threadMuted")
        if not isinstance(raw_muted, bool):
            raw_muted = contact.get("muted")
        raw_pinned = contact.get("_threadPinned")
        if not isinstance(raw_pinned, bool):
            raw_pinned = contact.get("pinned")
        avatar_url = (
            f"{self.prefix}/contact/{quote(eid)}/avatar/{quote(wx_id, safe='')}?ticket={quote(ticket, safe='')}"
        )

        return {
            "contact": {
                "id": wx_id,
                "isWecom": is_wecom,
                "displayName": display_name,
                "displayNameRendered": replace_wx_emojis(display_name),
                "nickname": nickname,
                "nicknameRendered": replace_wx_emojis(nickname),
                "remark": raw_remark,
                "remarkPending": remark_pending,
                "alias": alias,
                "region": region,
                "signature": replace_wx_emojis(signature),
                "gender": gender,
                "source": source_label,
                "addedAt": added_at,
                "wecomInfo": wecom_info,
                "relation": relation,
                "relationLabel": _RELATION_LABELS.get(relation, relation),
                "avatarUrl": avatar_url,
                "muted": bool(raw_muted) if can_chat_settings else None,
                "pinned": bool(raw_pinned) if can_chat_settings else None,
                "canEditChatSettings": can_chat_settings,
                "canMessage": can_message,
                "canCall": can_call,
                "canVideoCall": bool(can_call and (can_video_now or not can_voice_now)),
                "privacy": privacy_out,
                "privacyVersion": version,
                "privacyUnavailable": privacy_why,
                "canEditRemark": bool(version),
                "canEditLabels": bool(relation != "non_contact" and version and labels_supported and not is_wecom),
                "canRemove": bool(relation == "friend"),
                "labels": shown_labels,
                "labelsSyncing": labels_syncing,
                "momentsUrl": moments_url,
                "momentsPageUrl": moments_page_url,
                "autoRename": bool(self.bridge.cfg.bridge.auto_rename),
            },
            "allLabels": all_labels,
            "labelsSupported": labels_supported,
            "labelsRefreshPending": labels_refresh_pending,
            "labelsError": labels_error,
        }

    async def _follow_remark_rename(self, wx_id: str, remark: str | None) -> None:
        try:
            await self.bridge._await_remark(wx_id, remark, wait=4.0)
            try:
                cur = await self.bridge.wx.contact(wx_id)
                if cur.get("remarkPending") or (cur.get("remark") or None) != remark:
                    await self.bridge.wx.refresh_contact(wx_id)
                    cur = await self.bridge.wx.contact(wx_id)
                self._seed_contact_cache(wx_id, cur)
                self.invalidate_directory()
            except WeChatError:
                self.invalidate_contact(wx_id)
            self.bridge._forget_names(wx_id)
            await self.bridge.on_wx_profile_changed(wx_id, asked=True)
        except Exception:
            log.debug("Background remark rename follow failed for %s", wx_id, exc_info=True)

    async def _contact_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        err = self._authorize_contact(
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

        resolved = self._resolve_contact_entry(eid)
        assert resolved is not None
        wx_id, _ = resolved
        ticket = make_handoff_ticket(f"c:{eid}", self.bridge.cfg.telegram.bot_token)
        action = str(payload.get("action") or "get").strip()

        try:
            if action == "set_remark":
                remark_raw = str(payload.get("remark") or "").strip()
                remark = remark_raw or None
                contact = await self.bridge.wx.contact(wx_id)
                current = str(contact.get("remark") or "")
                if (remark or "") == current:
                    self._seed_contact_cache(wx_id, contact)
                    state = await self._build_contact_state(wx_id, eid, ticket)
                    return web.json_response(
                        {"ticket": ticket, "ok": True, "message": "备注没有变化", **state},
                        headers={"Cache-Control": "no-store"},
                    )
                key = f"ct-remark-{secrets.token_hex(8)}"
                op: dict = {}
                for attempt in range(2):
                    version = str(contact.get("privacyVersion") or "")
                    if not version:
                        why = contact.get("privacyUnavailable")
                        msg = friendly(why) if why else "暂时读不到资料版本，无法修改备注"
                        return web.json_response({"error": msg}, status=400, headers={"Cache-Control": "no-store"})
                    try:
                        op = await self.bridge.wx.set_contact_remark(wx_id, remark, version, key)
                    except WeChatError as e:
                        if e.code != "stale_contact_privacy" or attempt:
                            return web.json_response(
                                {"error": friendly(e.code)},
                                status=e.status if 400 <= e.status < 600 else 502,
                                headers={"Cache-Control": "no-store"},
                            )
                        key = f"ct-remark-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    if op.get("state") in OP_OK:
                        break
                    if _op_code(op) == "stale_contact_privacy" and not attempt:
                        key = f"ct-remark-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.bridge._forget_names(wx_id)
                self.invalidate_contact(wx_id)
                self._spawn(self._follow_remark_rename(wx_id, remark))
                state = await self._build_contact_state(
                    wx_id, eid, ticket, remark_override=(True, remark), force_contact=True,
                )
                msg = "已保存备注" if remark else "已清除备注"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_mute":
                muted = bool(payload.get("muted"))
                op = await self.bridge.wx.set_thread_muted(wx_id, muted, f"ct-mute-{secrets.token_hex(8)}")
                if op.get("state") not in OP_OK:
                    res_op = op.get("result") if isinstance(op.get("result"), dict) else {}
                    err_msg = (
                        "没有收到微信回执，结果不确定，请稍后重试"
                        if res_op.get("remoteOutcome") == "unknown" and res_op.get("retryable") is True
                        else op_error(op)
                    )
                    return web.json_response(
                        {"error": err_msg},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_contact(wx_id)
                state = await self._build_contact_state(wx_id, eid, ticket, force_contact=True)
                msg = "已开启消息免打扰" if muted else "已关闭消息免打扰"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_pin":
                pinned = bool(payload.get("pinned"))
                op = await self.bridge.wx.set_thread_pinned(wx_id, pinned, f"ct-pin-{secrets.token_hex(8)}")
                if op.get("state") not in OP_OK:
                    res_op = op.get("result") if isinstance(op.get("result"), dict) else {}
                    err_msg = (
                        "没有收到微信回执，结果不确定，请稍后重试"
                        if res_op.get("remoteOutcome") == "unknown" and res_op.get("retryable") is True
                        else op_error(op)
                    )
                    return web.json_response(
                        {"error": err_msg},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_contact(wx_id)
                state = await self._build_contact_state(wx_id, eid, ticket, force_contact=True)
                msg = "已置顶该聊天" if pinned else "已取消置顶"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_privacy":
                field = str(payload.get("field") or "").strip()
                raw_priv_in = payload.get("privacy")
                if field and field not in PRIVACY_FIELDS:
                    return web.json_response(
                        {"error": "无效的权限字段"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                if not field and not isinstance(raw_priv_in, dict):
                    return web.json_response(
                        {"error": "缺少权限修改参数"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                contact = await self.bridge.wx.contact(wx_id)
                key = f"ct-privacy-{secrets.token_hex(8)}"
                op = {}
                for attempt in range(2):
                    cur_priv = contact.get("privacy")
                    version = str(contact.get("privacyVersion") or "")
                    if not isinstance(cur_priv, dict) or not version:
                        why = contact.get("privacyUnavailable")
                        msg = friendly(why) if why else "暂时读不到和 TA 的权限设置"
                        return web.json_response({"error": msg}, status=400, headers={"Cache-Control": "no-store"})
                    if field:
                        desired = {k: bool(cur_priv.get(k)) for k in PRIVACY_FIELDS}
                        desired[field] = bool(payload.get("value"))
                    else:
                        desired = {k: bool(raw_priv_in.get(k, cur_priv.get(k))) for k in PRIVACY_FIELDS}
                    if desired["chatsOnly"]:
                        desired = dict(CHATS_ONLY)
                    try:
                        op = await self.bridge.wx.update_contact_privacy(wx_id, desired, version, key)
                    except WeChatError as e:
                        if e.code != "stale_contact_privacy" or attempt:
                            return web.json_response(
                                {"error": friendly(e.code)},
                                status=e.status if 400 <= e.status < 600 else 502,
                                headers={"Cache-Control": "no-store"},
                            )
                        key = f"ct-privacy-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    if op.get("state") in OP_OK:
                        break
                    if _op_code(op) == "stale_contact_privacy" and not attempt:
                        key = f"ct-privacy-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_contact(wx_id)
                state = await self._build_contact_state(wx_id, eid, ticket, force_contact=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已更新朋友权限", **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "save_labels":
                if _is_openim(wx_id):
                    return web.json_response(
                        {"error": friendly("wecom_labels_unsupported")},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                raw_ids = payload.get("labelIds")
                if not isinstance(raw_ids, list):
                    return web.json_response(
                        {"error": "标签列表参数无效"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                label_ids: list[int] = []
                seen_ids: set[int] = set()
                for x in raw_ids:
                    if isinstance(x, bool) or not isinstance(x, int):
                        return web.json_response(
                            {"error": "标签 ID 无效"},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    if x not in seen_ids:
                        seen_ids.add(x)
                        label_ids.append(x)

                contact = await self.bridge.wx.contact(wx_id)
                key = f"ct-labels-{secrets.token_hex(8)}"
                op = {}
                for attempt in range(2):
                    version = str(contact.get("privacyVersion") or "")
                    if contact.get("relation") == "non_contact" or not version:
                        why = contact.get("privacyUnavailable")
                        msg = friendly(why) if why else "暂不支持修改该联系人的标签"
                        return web.json_response({"error": msg}, status=400, headers={"Cache-Control": "no-store"})
                    try:
                        op = await self.bridge.wx.set_contact_labels(wx_id, label_ids, version, key)
                    except WeChatError as e:
                        if e.code != "stale_contact_privacy" or attempt:
                            return web.json_response(
                                {"error": friendly(e.code)},
                                status=e.status if 400 <= e.status < 600 else 502,
                                headers={"Cache-Control": "no-store"},
                            )
                        key = f"ct-labels-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    if op.get("state") in OP_OK:
                        break
                    if _op_code(op) == "stale_contact_privacy" and not attempt:
                        key = f"ct-labels-{secrets.token_hex(8)}"
                        contact = await self.bridge.wx.contact(wx_id)
                        continue
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )

                self.invalidate_contact(wx_id)
                all_labels, _, _, _ = await self._fetch_all_contact_labels()
                by_id = {lb["id"]: lb["name"] for lb in all_labels}
                saved_labels = [{"id": lid, "name": by_id.get(lid, f"#{lid}")} for lid in label_ids]
                state = await self._build_contact_state(
                    wx_id, eid, ticket, labels_override=saved_labels, force_contact=True,
                )
                msg = "已更新好友标签" if saved_labels else "已清空好友标签"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "refresh_labels":
                op = await self.bridge.wx.refresh_contact_labels()
                notice = ""
                if op.get("state") not in OP_OK:
                    notice = f"刷新未完成：{op_error(op)}"
                self.invalidate_labels()
                state = await self._build_contact_state(wx_id, eid, ticket, force_labels=True)
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": not notice,
                        "message": notice or "已从微信刷新标签",
                        **state,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "create_label":
                name, v_err = validate_label_name(str(payload.get("name") or ""))
                if v_err:
                    return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                op = await self.bridge.wx.create_contact_label(name)
                if op.get("state") not in OP_OK:
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                res = op.get("result") if isinstance(op.get("result"), dict) else {}
                created_id = res.get("id")
                created_name = str(res.get("name") or name)
                reused = bool(res.get("reused"))
                self.invalidate_labels()
                state = await self._build_contact_state(wx_id, eid, ticket, force_labels=True)
                if created_id is None:
                    hit = next((lb for lb in state["allLabels"] if lb["name"] == created_name), None)
                    created_id = hit["id"] if hit else None
                msg = f"标签「{created_name}」已存在" if reused else f"已新建标签「{created_name}」"
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "message": msg,
                        "createdLabel": (
                            {"id": int(created_id), "name": created_name, "reused": reused}
                            if created_id is not None else None
                        ),
                        **state,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "rename_label":
                raw_lid = payload.get("labelId")
                if isinstance(raw_lid, bool) or not isinstance(raw_lid, int):
                    return web.json_response({"error": "标签 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                new_name, v_err = validate_label_name(str(payload.get("name") or ""))
                if v_err:
                    return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                op = await self.bridge.wx.rename_contact_label(raw_lid, new_name)
                if op.get("state") not in OP_OK:
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_labels()
                self.invalidate_contact(None)
                state = await self._build_contact_state(wx_id, eid, ticket, force_contact=True, force_labels=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": f"已重命名为「{new_name}」", **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_label":
                raw_lid = payload.get("labelId")
                if isinstance(raw_lid, bool) or not isinstance(raw_lid, int):
                    return web.json_response({"error": "标签 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                op = await self.bridge.wx.delete_contact_label(raw_lid)
                if op.get("state") not in OP_OK:
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_labels()
                self.invalidate_contact(None)
                state = await self._build_contact_state(wx_id, eid, ticket, force_contact=True, force_labels=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已删除标签", **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "open_chat":
                existed = self.bridge._dest_for_thread(wx_id) is not None
                fallback_name = str(payload.get("name") or "").strip() or wx_id
                if not existed:
                    try:
                        thread = await self.bridge.wx.thread(wx_id)
                    except WeChatError:
                        thread = {
                            "id": wx_id,
                            "kind": "direct",
                            "displayName": fallback_name,
                        }
                        if _is_official_account(wx_id):
                            thread["classification"] = {"category": "business"}
                    chat = await self.bridge.ensure_chat(thread)
                    if chat is None:
                        if getattr(self.bridge, "_needs_manual_group_bind", lambda _t: False)(thread):
                            owner_id = self.bridge.owner_id
                            title_hint = self.bridge._title(await self.bridge._named_thread(thread))
                            if owner_id is not None:
                                bind_text = (
                                    f"➕ <b>为「{_esc(title_hint)}」绑定 Telegram 群</b>\n<code>{_esc(wx_id)}</code>\n\n"
                                    "请点击下方按钮新建或选择一个 Telegram 群（选定后会自动改群名并同步微信头像）："
                                )
                                await self.bridge.bot.send_message(
                                    owner_id,
                                    bind_text,
                                    parse_mode="html",
                                    buttons=self.bridge._bind_group_buttons(wx_id, title_hint),
                                )
                                await self.bridge._prompt_request_chat(owner_id, wx_id, title_hint, thread)
                            return web.json_response(
                                {
                                    "ticket": ticket,
                                    "needsBind": True,
                                    "message": "已把建群/绑群按钮发到机器人私聊，请返回私聊选择群组",
                                },
                                headers={"Cache-Control": "no-store"},
                            )
                        noun = self.bridge._thread_noun(wx_id, thread)
                        return web.json_response(
                            {"error": f"暂时无法自动建立 Telegram {noun}"},
                            status=502,
                            headers={"Cache-Control": "no-store"},
                        )
                jump = await self.bridge._chat_jump_url(wx_id)
                noun = self.bridge._thread_noun(wx_id)
                title = self.bridge._link_title(wx_id) or fallback_name
                return web.json_response(
                    {
                        "ticket": ticket,
                        "chatUrl": jump or "",
                        "existed": existed,
                        "title": title,
                        "message": (
                            f"已打开 {title}" if jump
                            else f"已建立 Telegram {noun}「{title}」，请在 Telegram 聊天列表中打开"
                        ),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "start_call":
                call_type = "video" if str(payload.get("callType") or "").strip().lower() == "video" else "voice"
                is_video = call_type == "video"
                if why := self.bridge._dial_unavailable(wx_id):
                    plain = re.sub(r"<[^>]+>", "", why)
                    return web.json_response(
                        {"error": plain},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                if is_video and not self.can_dial(False, video=True):
                    return web.json_response(
                        {"error": "当前 agent-wechat 不支持发起微信视频通话，请改用语音通话"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                name = str(payload.get("name") or "").strip() or self.bridge._link_title(wx_id) or wx_id
                try:
                    name = await self.bridge._thread_name(wx_id)
                except Exception:
                    pass
                for old in list(self.bridge._dial_requests.values()):
                    if (
                        old.get("live")
                        and old.get("thread_id") == wx_id
                        and not old.get("dialing")
                        and not old.get("invite_call")
                    ):
                        await self.bridge._close_dial_request(old, "⚪ 已发起新的呼叫，此链接已失效")
                while len(self.bridge._dial_requests) > 50:
                    self.bridge._dial_requests.pop(next(iter(self.bridge._dial_requests)))
                req = {
                    "dial_id": secrets.token_hex(6),
                    "kind": "direct",
                    "call_type": call_type,
                    "contact_id": wx_id,
                    "thread_id": wx_id,
                    "name": name,
                    "chat_id": None,
                    "msg_id": None,
                    "cmd_msg_id": None,
                    "bot_cmd_msg_id": None,
                    "status_text": "点击下方按钮，在通话页面授权设备后拨出",
                    "live": True,
                    "dialing": False,
                    "call_id": None,
                    "expire_task": None,
                }
                self.bridge._dial_requests[req["dial_id"]] = req
                exp_task = asyncio.create_task(self.bridge._expire_dial(req))
                req["expire_task"] = exp_task
                self.bridge._notice_tasks.add(exp_task)
                exp_task.add_done_callback(self.bridge._notice_tasks.discard)
                call_token = self.token_for_dial(req, video=is_video)
                page_url = f"{self.prefix}/call/{quote(call_token, safe='')}"
                if self.app_name:
                    handoff = make_handoff_ticket(call_token, self.bridge.cfg.telegram.bot_token)
                    page_url = f"{page_url}?h={quote(handoff, safe='')}"
                return web.json_response(
                    {
                        "ticket": ticket,
                        "ok": True,
                        "callType": call_type,
                        "pageUrl": page_url,
                        "callUrl": self.link(call_token),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "remove_contact":
                key = f"ct-remove-{secrets.token_hex(8)}"
                op = await self.bridge.wx.remove_contact(wx_id, key)
                if op.get("state") not in OP_OK:
                    return web.json_response(
                        {"error": op_error(op)},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.bridge._forget_names(wx_id)
                self.invalidate_contact(wx_id)
                state = await self._build_contact_state(wx_id, eid, ticket, force_contact=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已删除微信好友", **state},
                    headers={"Cache-Control": "no-store"},
                )

            # Default: "get" (with optional live refresh or pending-sync reconciliation)
            notice = ""
            want_refresh = bool(payload.get("refresh"))
            want_reconcile = bool(payload.get("reconcile"))
            if want_refresh:
                try:
                    op = await self.bridge.wx.refresh_contact(wx_id)
                    if op.get("state") not in OP_OK:
                        notice = f"向微信刷新未完成：{op_error(op)}"
                except WeChatError as e:
                    notice = f"向微信刷新失败：{friendly(e.code)}"
                self.bridge._forget_names(wx_id)
                self.invalidate_contact(wx_id)
                self.invalidate_labels()
            if want_reconcile and not want_refresh:
                contact_obj = await self._get_contact_cached(wx_id, force=True)
                if contact_obj.get("remarkPending"):
                    try:
                        await self.bridge.wx.refresh_contact(wx_id)
                        self.bridge._forget_names(wx_id)
                        self.invalidate_contact(wx_id)
                        contact_obj = await self._get_contact_cached(wx_id, force=True)
                    except WeChatError:
                        pass
                state = await self._build_contact_state(wx_id, eid, ticket, contact=contact_obj)
            else:
                state = await self._build_contact_state(
                    wx_id, eid, ticket, force_contact=want_refresh, force_labels=want_refresh,
                )
            resp: dict = {"ticket": ticket, **state}
            if notice:
                resp["notice"] = notice
            elif want_refresh:
                resp["message"] = "已从微信刷新资料"
            return web.json_response(resp, headers={"Cache-Control": "no-store"})
        except WeChatError as e:
            return web.json_response(
                {"error": friendly(e.code)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

    async def _contact_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        uid = request.match_info["uid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        resolved = self._resolve_contact_entry(eid)
        if resolved is None:
            return web.Response(status=404, text="not found")
        if not verify_handoff_ticket(ticket, f"c:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        if uid != resolved[0]:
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


CONTACT_HTML = load_text("contact.html")
